"""Git env derivation is one owner across both rebuild paths — ent#109 PR 1.

`recreate_container_with_updated_config` seeds env from the OLD container and,
before this change, re-derived only `GITHUB_PAT` — replaying whatever
`GITHUB_REPO` / `GIT_SYNC_*` each container happened to carry. Its single
production caller is `start_agent_internal`, which fires on nine config-drift
predicates **and on base-image drift at cold start**, so a base-image rebuild
arms that replay for the entire fleet. The git block is now written once, by
the `_git` contributor of `container_env.build_agent_env`, with its inputs from
`container_env.git_inputs_from_db` — reached from both recreate paths through
`context_for_drift` / `context_for_rebuild` (#3633).

The five load-bearing behaviours, each with a named test:

  1. **The PAT gate is a parameter, never inherited** (`learnings.md` ent#162).
     A verbatim lift would have replaced the config-drift path's deliberate
     `#211` per-agent gate with the 2-tier per-agent -> GLOBAL resolver, baking
     the platform PAT into every tokenless container. `startup.sh`'s
     `configure_push_remote` then clears the push blackhole, and a tokenless
     agent (Cornelius) can push a private knowledge base to the shared public
     upstream.
  2. **`GIT_SYNC_AUTO` is the DB flag alone, derive-only (#3010).** It used
     to be `DB flag OR baked env`, which kept an owner's OFF from ever sticking
     (creation bakes both; a PUT clears only the DB; the OR re-armed it on every
     recreate). The column is still never written back — the recreate trigger
     (`POST .../start`, `AuthorizedAgentByName`) must not flip the owner-only
     flag (`PUT .../auto-sync`, `OwnedAgentByName`).
  3. **Correct, never introduce** (config-drift path only). The repo half is
     repo-gated (ent#123) while the PAT half keeps #211's narrower per-agent
     gate, and those two disagree for a real row shape — an agent bound via
     `POST /{agent}/git/initialize` on the GLOBAL platform PAT, whose only
     credential lives in the container's `.git/config`. Introducing
     `GIT_SYNC_ENABLED=true` with no `GITHUB_PAT` makes startup.sh's restart
     branch rewrite origin to the credential-less URL — destroying that token —
     and `configure_push_remote` blackhole the push remote.
  4. **Set-or-clear**, because the recreate writes into a carried-forward dict.
  5. **Idempotence** — two passes produce an identical dict, so the writer can
     never feed a config-drift matcher into an infinite recreate loop.

Plus the ent#123 invariant this must not regress: the gate is the REPO, not the
PAT, so a tokenless agent rebuilt after container loss still clones (the
#843/#1439 silent-empty class).

Harness: purge-and-mock shape copied from
`test_ent123_tokenless_clone.py::_load_lifecycle` — deliberately NOT shared
cross-file (see that module's D6 note on sys.modules leaks).

Issue: abilityai/trinity-enterprise#109 (Epic ent#122)
Target: src/backend/services/agent_service/container_env.py (#3633)
"""
from __future__ import annotations

import ast
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit

# Env prerequisites before any backend import (repo test convention).
os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")
os.environ.setdefault("AGENT_AUTH_SECRET", "0" * 64)
_TMP_DB = Path(tempfile.gettempdir()) / "trinity_test_ent109_git_env.db"
os.environ.setdefault("TRINITY_DB_PATH", str(_TMP_DB))

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_BACKEND = str(_PROJECT_ROOT / "src" / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

_AGENT_SERVICE = _PROJECT_ROOT / "src" / "backend" / "services" / "agent_service"
_CONTAINER_ENV_SRC = _AGENT_SERVICE / "container_env.py"
_SITE_SRCS = (
    _AGENT_SERVICE / "lifecycle.py",
    _AGENT_SERVICE / "crud.py",
    _PROJECT_ROOT / "src" / "backend" / "services" / "system_agent_service.py",
)

_GATE_FN = "git_inputs_from_db"


def _calls_by_function(src: Path, callee: str) -> dict:
    """`{enclosing function name: [Call]}` for every call to `callee` (bare or
    attribute) in `src`. AST, not a grep: a mention in a comment is not a call."""
    found: dict = {}
    for fn in ast.walk(ast.parse(src.read_text())):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and (
                (isinstance(node.func, ast.Name) and node.func.id == callee)
                or (isinstance(node.func, ast.Attribute) and node.func.attr == callee)
            ):
                found.setdefault(fn.name, []).append(node)
    return found


def _gate_call_sites() -> dict:
    """Every call to `git_inputs_from_db` in container_env.py, as
    `{enclosing function name: pat_gate literal}` (#3633: the env is built once
    there; the recreate sites reach it through the adapters).

    Fails LOUD on anything a static gate check cannot reason about — a
    non-literal `pat_gate`, a missing one, or a duplicate call inside one
    function — because each of those makes the guard silently vacuous, which
    is worse than the leak it guards.
    """
    found: dict = {}
    for name, calls in _calls_by_function(_CONTAINER_ENV_SRC, _GATE_FN).items():
        assert len(calls) == 1, (
            f"{name} calls {_GATE_FN} more than once; the gate mapping "
            "is ambiguous and this guard would only see one of them."
        )
        gate = next((kw.value for kw in calls[0].keywords if kw.arg == "pat_gate"), None)
        assert isinstance(gate, ast.Constant) and isinstance(gate.value, str), (
            f"{name} passes pat_gate as a non-literal (or omits it). The "
            "gate is a REQUIRED per-call-site parameter precisely so it is "
            "statically reviewable; a computed value defeats this guard."
        )
        found[name] = gate.value
    return found


def _apply(ce, agent_name: str, env: dict, *, pat_gate: str, coverage=False) -> None:
    """Drive the one builder (#3633) and project its result onto the git keys:
    `env` is the carried-forward dict, the builder runs with it as `prior_env`,
    and afterwards every `_GIT_KEYS` entry holds the builder's verdict while
    every other key is left as it was, so each property below is checked
    against the builder."""
    git = ce.git_inputs_from_db(agent_name, env, pat_gate=pat_gate, coverage=coverage)
    ctx = ce.AgentEnvContext(
        agent_name=agent_name,
        site="drift" if pat_gate == "per_agent_only" else "rebuild",
        prior_env=dict(env),
        use_platform_key=False,
        git=git,
    )
    out = ce.build_agent_env(ctx)
    for key in ce._GIT_KEYS:
        if key in out:
            env[key] = out[key]
        else:
            env.pop(key, None)


def _purge_real_services(monkeypatch, mocks):
    """Drop every real `services*` module not explicitly mocked so a fresh
    `from services import X` resolves the sys.modules mock, not a stale
    attribute of a previously-imported real package (1484 harness shape)."""
    for key in list(sys.modules.keys()):
        if (key == "services" or key.startswith("services.")) and key not in mocks:
            monkeypatch.delitem(sys.modules, key, raising=False)


def _load_lifecycle(monkeypatch):
    helpers = MagicMock()
    helpers.is_claude_runtime = MagicMock(return_value=False)

    routers_git = MagicMock()
    # Explicit None default: a bare MagicMock is TRUTHY, which would silently
    # satisfy every `if pat:` in the module under test.
    routers_git.get_github_pat_for_agent = MagicMock(return_value=None)

    agent_auth = MagicMock()
    agent_auth.derive_agent_token = MagicMock(return_value="tok")

    database_mod = MagicMock()
    database_mod.db.get_guardrails_config.return_value = None
    database_mod.db.get_git_config.return_value = None
    database_mod.db.get_agent_github_pat.return_value = None
    database_mod.db.set_git_auto_sync_enabled.return_value = True

    pkg = "services.agent_service"
    sibling_mocks = {
        f"{pkg}.{sib}": MagicMock()
        for sib in ["api_key", "autonomy", "dashboard", "deploy", "file_sharing",
                    "files", "folders", "mcp_tool_names", "metrics",
                    "permissions", "queue", "read_only", "stats", "terminal",
                    "capabilities", "ephemeral", "pull_mode", "crud"]
    }
    sibling_mocks[f"{pkg}.helpers"] = helpers

    mocks = {
        "docker": MagicMock(),
        "docker.errors": MagicMock(),
        "redis": MagicMock(),
        "redis.asyncio": MagicMock(),
        "database": database_mod,
        "routers.git": routers_git,
        "services.docker_service": MagicMock(),
        "services.docker_utils": MagicMock(),
        "services.template_service": MagicMock(),
        "services.git_service": MagicMock(),
        "services.settings_service": MagicMock(),
        "services.github_service": MagicMock(),
        "services.entitlement_service": MagicMock(),
        "services.rate_limiter": MagicMock(),
        "services.agent_runtime_state": MagicMock(),
        "services.agent_auth": agent_auth,
        **sibling_mocks,
    }

    patcher = patch.dict("sys.modules", mocks)
    patcher.start()
    _purge_real_services(monkeypatch, mocks)
    import services.agent_service.lifecycle  # noqa: F401 — must still import
    import services.agent_service.container_env as ce
    # `capabilities` is a sibling mock above; the builder's base contributor
    # needs a real string for its TMPDIR default.
    monkeypatch.setattr(ce, "AGENT_DEFAULT_TMPDIR", "/home/developer/.tmp")
    return ce, patcher, database_mod.db, routers_git


@pytest.fixture()
def lc_env(monkeypatch):
    # TRINITY_GIT_BASE_URL is read from the live backend env; pin it off so a
    # dev shell exporting the gitea override cannot flip these assertions.
    monkeypatch.delenv("TRINITY_GIT_BASE_URL", raising=False)
    ce, patcher, db, routers_git = _load_lifecycle(monkeypatch)
    try:
        yield ce, db, routers_git
    finally:
        patcher.stop()


def _carried(**overrides) -> dict:
    """A config-drift recreate seeds `env_vars` from the OLD container, so a
    git-bound agent always arrives carrying its baked git env. Tests that mean
    "an already-bound container" must say so — an empty dict now means "this
    container was never git-env-baked", which the introduce-guard treats
    differently on purpose."""
    env = {"GITHUB_REPO": "Abilityai/cornelius", "GIT_SYNC_ENABLED": "true"}
    env.update(overrides)
    return env


def _row(**overrides) -> dict:
    row = {
        "github_repo": "Abilityai/cornelius",
        "source_mode": True,
        "source_branch": "main",
        "auto_sync_enabled": False,
    }
    row.update(overrides)
    return row


# ---------------------------------------------------------------------------
# 1. The PAT gate is a parameter, never inherited (ent#162 / #211)
# ---------------------------------------------------------------------------
class TestPatGate:
    """learnings.md ent#162, verbatim: a tokenless agent plus a configured
    GLOBAL platform PAT must not come back with GITHUB_PAT baked."""

    def test_tokenless_agent_never_gets_global_platform_pat(self, lc_env):
        ce, db, rg = lc_env
        db.get_git_config.return_value = _row()
        db.get_agent_github_pat.return_value = None       # no per-agent PAT
        rg.get_github_pat_for_agent.return_value = "ghp_GLOBAL_PLATFORM"

        env = _carried()                                  # tokenless container
        _apply(ce, "cornelius", env, pat_gate="per_agent_only")

        assert "GITHUB_PAT" not in env, (
            "ent#162: the global platform PAT was injected into a tokenless "
            "container — configure_push_remote will clear the push blackhole "
            "and the agent can push a private KB to the shared upstream"
        )
        # #1574/#3633: the GH_TOKEN/GITHUB_TOKEN mirror is owned by the same
        # `_git` contributor and tracks the final GITHUB_PAT, so the ent#162
        # leak's second surface stays closed too.
        assert "GH_TOKEN" not in env
        assert "GITHUB_TOKEN" not in env
        # ent#123 preserved: the gate is the REPO, so the clone still happens.
        assert env["GITHUB_REPO"] == "Abilityai/cornelius"
        assert env["GIT_SYNC_ENABLED"] == "true"
        assert env["GIT_SOURCE_MODE"] == "true"

    def test_effective_gate_does_resolve_the_global_pat(self, lc_env):
        """Contrast case — proves the assertion above is the GATE doing work,
        not a dead resolver. `recreate_missing_container` rebuilds from nothing
        and has always used the 2-tier resolution."""
        ce, db, rg = lc_env
        db.get_git_config.return_value = _row()
        db.get_agent_github_pat.return_value = None
        rg.get_github_pat_for_agent.return_value = "ghp_GLOBAL_PLATFORM"

        env = {}
        _apply(ce, "cornelius", env, pat_gate="effective")

        assert env["GITHUB_PAT"] == "ghp_GLOBAL_PLATFORM"

    def test_per_agent_pat_row_opens_the_gate(self, lc_env):
        ce, db, rg = lc_env
        db.get_git_config.return_value = _row()
        db.get_agent_github_pat.return_value = "ghp_PER_AGENT"
        rg.get_github_pat_for_agent.return_value = "ghp_PER_AGENT"

        env = {}
        _apply(ce, "a1", env, pat_gate="per_agent_only")

        assert env["GITHUB_PAT"] == "ghp_PER_AGENT"

    def test_already_tokened_container_is_refreshed(self, lc_env):
        """The other arm of #211: a container that ALREADY carries a token has
        opted in, so the effective PAT keeps it current across rotations."""
        ce, db, rg = lc_env
        db.get_git_config.return_value = _row()
        db.get_agent_github_pat.return_value = None
        rg.get_github_pat_for_agent.return_value = "ghp_ROTATED"

        env = {"GITHUB_PAT": "ghp_STALE"}
        _apply(ce, "a1", env, pat_gate="per_agent_only")

        assert env["GITHUB_PAT"] == "ghp_ROTATED"

    def test_unknown_gate_is_rejected(self, lc_env):
        ce, db, _rg = lc_env
        db.get_git_config.return_value = _row()
        with pytest.raises(ValueError):
            _apply(ce, "a1", {}, pat_gate="whatever")

    def test_call_sites_pass_the_gate_they_need(self):
        """Static guard: the writers must keep their own gates, and there must
        be exactly TWO of them. Flipping the config-drift recreate to
        `effective` is the exact ent#162 credential leak, and no behavioural
        test of the helper alone would catch it.

        #3633: the git env is built once in container_env, so the gate is
        pinned on the adapters (`context_for_drift` -> per_agent_only,
        `context_for_rebuild` -> effective) and each recreate site is pinned to
        the adapter it must use. AST, not a source grep: a comment naming the
        helper is not a call site.
        """
        calls = _gate_call_sites()

        # The count is load-bearing, not decoration. The bug ent#109 fixes was
        # that git env had TWO writers and one of them was wrong; a third
        # writer added later — on any path that seeds env from an existing
        # container — re-opens exactly that hole, and pinning only the two
        # known sites would stay green through it.
        assert calls == {
            "context_for_drift": "per_agent_only",
            "context_for_rebuild": "effective",
        }, (
            "the git-env writer set changed. A config-drift-shaped path must "
            "pass 'per_agent_only' (#211 / ent#162: 'effective' resolves the "
            "GLOBAL platform PAT and bakes it into tokenless containers); only "
            f"a rebuild-from-nothing may pass 'effective'. Found: {calls}"
        )

        # ...and the recreate sites reach the gate only through those adapters.
        lifecycle_src = _SITE_SRCS[0]
        assert set(_calls_by_function(lifecycle_src, "context_for_drift")) == {
            "recreate_container_with_updated_config"
        }
        assert set(_calls_by_function(lifecycle_src, "context_for_rebuild")) == {
            "recreate_missing_container"
        }
        for src in _SITE_SRCS:
            assert not _calls_by_function(src, _GATE_FN), (
                f"{src.name} calls {_GATE_FN} directly; the gate belongs to "
                "the container_env adapters"
            )


# ---------------------------------------------------------------------------
# 2. GIT_SYNC_AUTO — the DB flag alone, derive-only (#3010)
# ---------------------------------------------------------------------------
class TestGitSyncAuto:
    def test_recreate_after_an_owner_off_stays_off(self, lc_env):
        """#3010: the case the old `DB OR baked env` could never honour.
        Creation baked GIT_SYNC_AUTO=true; the owner's PUT cleared the DB flag;
        the recreate must carry the OFF forward, not re-arm it from the env."""
        ce, db, _rg = lc_env
        db.get_git_config.return_value = _row(
            source_mode=False, auto_sync_enabled=False
        )

        env = _carried(GIT_SYNC_AUTO="true")
        _apply(ce, "a1", env, pat_gate="per_agent_only")

        assert "GIT_SYNC_AUTO" not in env, (
            "the baked env re-armed auto-sync over the owner's OFF"
        )

    def test_the_flag_is_never_written_back(self, lc_env):
        """Derive-only: the recreate trigger is AuthorizedAgentByName, the
        toggle is OwnedAgentByName — a write here would let a shared non-owner
        flip an owner-only flag."""
        ce, db, _rg = lc_env
        db.get_git_config.return_value = _row(
            source_mode=False, auto_sync_enabled=False
        )

        env = _carried(GIT_SYNC_AUTO="true")
        _apply(ce, "a1", env, pat_gate="per_agent_only")

        db.set_git_auto_sync_enabled.assert_not_called()

    def test_db_flag_alone_enables_auto_push(self, lc_env):
        ce, db, _rg = lc_env
        db.get_git_config.return_value = _row(
            source_mode=False, auto_sync_enabled=True
        )

        env = _carried()
        _apply(ce, "a1", env, pat_gate="per_agent_only")

        assert env["GIT_SYNC_AUTO"] == "true"
        db.set_git_auto_sync_enabled.assert_not_called()

    @pytest.mark.parametrize("flag, expected", [(True, "true"), (False, None)])
    def test_the_pull_env_follows_the_db_flag_alone(self, lc_env, flag, expected):
        """trinity-enterprise#703: GIT_SYNC_PULL is derived like GIT_SYNC_AUTO —
        the DB flag alone, never written back."""
        ce, db, _rg = lc_env
        db.get_git_config.return_value = _row(source_mode=True, pull_sync_enabled=flag)

        env = _carried(GIT_SYNC_PULL="true")
        _apply(ce, "a1", env, pat_gate="per_agent_only")

        assert env.get("GIT_SYNC_PULL") == expected
        db.set_git_pull_sync_enabled.assert_not_called()

    def test_neither_source_clears_a_stale_flag(self, lc_env):
        ce, db, _rg = lc_env
        db.get_git_config.return_value = _row(auto_sync_enabled=False)

        env = _carried(GIT_SYNC_AUTO="false")
        _apply(ce, "a1", env, pat_gate="per_agent_only")

        assert "GIT_SYNC_AUTO" not in env
        db.set_git_auto_sync_enabled.assert_not_called()


# ---------------------------------------------------------------------------
# 3. Correct, never introduce (config-drift path only)
# ---------------------------------------------------------------------------
class TestIntroduceGuard:
    """`POST /{agent}/git/initialize` (routers/git.py) writes an
    `agent_git_config` row and pushes with `get_github_pat_for_agent` — often
    the GLOBAL platform PAT — but never recreates the container, never bakes any
    git env, never persists a per-agent PAT row, and never writes the token into
    the workspace `.env` (so startup.sh's #1264 fallback does not cover it).
    Its only credential is the one embedded in `.git/config`'s origin URL.

    Repo-gating the block while per-agent-gating the PAT would hand startup.sh
    `GIT_SYNC_ENABLED=true` with no `GITHUB_PAT` — which it reads as
    "deliberately tokenless": `git remote set-url origin ${CLONE_URL}` installs
    the credential-less URL (destroying the token) and `configure_push_remote`
    blackholes the push remote. Silent, unrecoverable without a per-agent PAT,
    and armed fleet-wide by the same base-image drift this helper exists to fix.
    """

    def _init_sync_row(self):
        """The shape `initialize_github_sync` leaves behind: a reserved
        `trinity/<agent>/<id>` working branch, hence source_mode = 0."""
        return _row(source_mode=False, github_repo="acme/agent-repo")

    def test_never_introduces_the_block_for_an_unbaked_container(self, lc_env):
        ce, db, rg = lc_env
        db.get_git_config.return_value = self._init_sync_row()
        db.get_agent_github_pat.return_value = None          # global tier used
        rg.get_github_pat_for_agent.return_value = "ghp_GLOBAL_PLATFORM"

        env = {"AGENT_NAME": "kb"}                           # no git env baked
        _apply(ce, "kb", env, pat_gate="per_agent_only")

        assert "GIT_SYNC_ENABLED" not in env, (
            "startup.sh would rewrite origin to the credential-less URL and "
            "blackhole the push remote, destroying the only copy of this "
            "agent's working credential"
        )
        assert "GITHUB_REPO" not in env
        assert env == {"AGENT_NAME": "kb"}

    def test_a_carried_repo_is_still_corrected(self, lc_env):
        """The guard must not blunt the fix: a container that ALREADY carries
        the block gets it re-derived from the DB, stale value and all."""
        ce, db, _rg = lc_env
        db.get_git_config.return_value = _row(github_repo="owner/rebound")

        env = {"GITHUB_REPO": "owner/stale", "GIT_SYNC_ENABLED": "true"}
        _apply(ce, "a1", env, pat_gate="per_agent_only")

        assert env["GITHUB_REPO"] == "owner/rebound"

    def test_a_resolvable_pat_also_introduces_the_block(self, lc_env):
        """An agent whose PAT gate opens is writable by construction, so the
        blackhole hazard cannot apply — introduce and converge its env."""
        ce, db, rg = lc_env
        db.get_git_config.return_value = self._init_sync_row()
        db.get_agent_github_pat.return_value = "ghp_PER_AGENT"
        rg.get_github_pat_for_agent.return_value = "ghp_PER_AGENT"

        env = {}
        _apply(ce, "kb", env, pat_gate="per_agent_only")

        assert env["GIT_SYNC_ENABLED"] == "true"
        assert env["GITHUB_PAT"] == "ghp_PER_AGENT"

    def test_rebuild_from_nothing_is_exempt(self, lc_env):
        """`effective` MUST introduce the block: there is no old container to
        carry anything, and staying silent is the #843/#1439 silently-empty
        agent (green health, no clone)."""
        ce, db, rg = lc_env
        db.get_git_config.return_value = self._init_sync_row()
        db.get_agent_github_pat.return_value = None
        rg.get_github_pat_for_agent.return_value = "ghp_GLOBAL_PLATFORM"

        env = {}
        _apply(ce, "kb", env, pat_gate="effective")

        assert env["GITHUB_REPO"] == "acme/agent-repo"
        assert env["GIT_SYNC_ENABLED"] == "true"
        assert env["GITHUB_PAT"] == "ghp_GLOBAL_PLATFORM"

    def test_a_deleted_row_still_clears_an_unbaked_container(self, lc_env):
        """The guard sits AFTER the no-row clear sweep, so orphan cleanup is
        unaffected."""
        ce, db, _rg = lc_env
        db.get_git_config.return_value = None

        env = {"GITHUB_PAT": "ghp_ORPHANED"}
        _apply(ce, "a1", env, pat_gate="per_agent_only")

        assert env == {}


# ---------------------------------------------------------------------------
# 4. Set-or-clear — the recreate writes into a carried-forward dict
# ---------------------------------------------------------------------------
class TestSetOrClear:
    def test_no_git_config_row_pops_every_owned_var(self, lc_env):
        """A deleted `agent_git_config` row is reachable from the
        `routers/git.py` orphan cleanup and `_rollback_failed_creation`. The
        recreate seeds env from the old container, so set-only would strand
        every one of these."""
        ce, db, _rg = lc_env
        db.get_git_config.return_value = None

        env = {
            "GITHUB_REPO": "old/repo",
            "GITHUB_PAT": "ghp_STALE",
            "GIT_SYNC_ENABLED": "true",
            "GIT_SOURCE_MODE": "true",
            "GIT_SOURCE_BRANCH": "main",
            "GIT_SYNC_AUTO": "true",
            "TRINITY_GIT_BASE_URL": "http://trinity-gitea-dev:3000",
            "UNRELATED": "keep-me",
        }
        _apply(ce, "a1", env, pat_gate="per_agent_only")

        for key in ce._GIT_KEYS:
            assert key not in env, f"{key} survived a deleted git-config row"
        assert env == {"UNRELATED": "keep-me"}

    def test_source_mode_flip_clears_the_mode_branch_pair(self, lc_env):
        ce, db, _rg = lc_env
        db.get_git_config.return_value = _row(
            source_mode=False, github_repo="o/new"
        )

        env = {
            "GITHUB_REPO": "o/old",
            "GIT_SOURCE_MODE": "true",
            "GIT_SOURCE_BRANCH": "release",
        }
        _apply(ce, "a1", env, pat_gate="per_agent_only")

        assert env["GITHUB_REPO"] == "o/new"
        assert "GIT_SOURCE_MODE" not in env
        assert "GIT_SOURCE_BRANCH" not in env

    def test_git_base_url_refreshes_from_current_backend_env(
        self, lc_env, monkeypatch
    ):
        ce, db, _rg = lc_env
        db.get_git_config.return_value = _row()

        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "http://gitea:3000")
        env = _carried()
        _apply(ce, "a1", env, pat_gate="per_agent_only")
        assert env["TRINITY_GIT_BASE_URL"] == "http://gitea:3000"

        monkeypatch.delenv("TRINITY_GIT_BASE_URL")
        _apply(ce, "a1", env, pat_gate="per_agent_only")
        assert "TRINITY_GIT_BASE_URL" not in env

    def test_unbound_container_loses_its_orphaned_token(self, lc_env):
        """The one deliberate divergence from a verbatim lift, asserted so it
        is a decision and not an accident: the per-agent PAT is a column ON
        `agent_git_config`, so no row means no per-agent credential and no repo
        to push to. Previously that container had its token REFRESHED from the
        global platform PAT on every recreate."""
        ce, db, rg = lc_env
        db.get_git_config.return_value = None
        rg.get_github_pat_for_agent.return_value = "ghp_GLOBAL_PLATFORM"

        env = {"GITHUB_PAT": "ghp_ORPHANED"}
        _apply(ce, "a1", env, pat_gate="per_agent_only")

        assert "GITHUB_PAT" not in env

    def test_owned_key_set_is_complete(self, lc_env, monkeypatch):
        """`_GIT_KEYS` drives the clear sweep; a var the contributor writes but
        forgets to list would never be cleared. #3633: the set also owns the
        mutually exclusive pairs (GITHUB_PAT vs the broker flag, source mode vs
        GIT_WORKING_BRANCH), so one pass writes all but one of each pair."""
        ce, db, rg = lc_env
        # every owned var written: auto-sync and (trinity-enterprise#703) pull on
        db.get_git_config.return_value = _row(
            auto_sync_enabled=True, pull_sync_enabled=True, upstream_repo="acme/template"
        )
        db.get_agent_github_pat.return_value = "ghp_PER_AGENT"
        rg.get_github_pat_for_agent.return_value = "ghp_PER_AGENT"
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "http://gitea:3000")

        env = {}
        _apply(ce, "a1", env, pat_gate="per_agent_only")

        assert set(env) == set(ce._GIT_KEYS) - {"GIT_WORKING_BRANCH", "TRINITY_GIT_TOKEN_BROKER"}

        # The other half of each pair is written by the other arm.
        db.get_git_config.return_value = _row(source_mode=False, working_branch="trinity/a1/x")
        other = {}
        _apply(ce, "a1", other, pat_gate="effective", coverage=True)
        db.get_agent_github_pat.return_value = None
        _apply(ce, "a1", other, pat_gate="effective", coverage=True)
        assert other["GIT_WORKING_BRANCH"] == "trinity/a1/x"
        assert other["TRINITY_GIT_TOKEN_BROKER"] == "1"
        env.update(other)
        assert set(env) == set(ce._GIT_KEYS)
        db.get_git_config.return_value = _row(
            auto_sync_enabled=True, pull_sync_enabled=True, upstream_repo="acme/template"
        )
        # ...and every one of them is popped again when the row goes away, so
        # the owned set and the clear sweep can never drift apart.
        db.get_git_config.return_value = None
        _apply(ce, "a1", env, pat_gate="per_agent_only")
        assert env == {}


# ---------------------------------------------------------------------------
# 5. Idempotence — no writer/matcher feedback loop
# ---------------------------------------------------------------------------
class TestIdempotence:
    def test_two_passes_produce_an_identical_env_dict(self, lc_env):
        """`start_agent_internal` recreates whenever a config-drift predicate
        disagrees with the container. If pass 2 produced different env than
        pass 1, every cold start would recreate forever — the hazard
        lifecycle.py already documents for the guardrails/PAT matchers."""
        ce, db, rg = lc_env
        row = _row(source_mode=False, auto_sync_enabled=False)
        db.get_git_config.return_value = row
        db.get_agent_github_pat.return_value = "ghp_PER_AGENT"
        rg.get_github_pat_for_agent.return_value = "ghp_PER_AGENT"

        env = _carried(GIT_SYNC_AUTO="true", UNRELATED="keep-me")
        _apply(ce, "a1", env, pat_gate="per_agent_only")
        first = dict(env)

        _apply(ce, "a1", env, pat_gate="per_agent_only")

        assert env == first
        assert row["auto_sync_enabled"] is False   # the DB is never mutated

    def test_idempotent_for_the_tokenless_flagship(self, lc_env):
        ce, db, rg = lc_env
        db.get_git_config.return_value = _row()
        rg.get_github_pat_for_agent.return_value = "ghp_GLOBAL_PLATFORM"

        env = _carried()
        _apply(ce, "cornelius", env, pat_gate="per_agent_only")
        first = dict(env)
        _apply(ce, "cornelius", env, pat_gate="per_agent_only")

        assert env == first
        assert "GITHUB_PAT" not in env


# ---------------------------------------------------------------------------
# Broker mode (trinity-enterprise#1278): the flag stands where the platform
# PAT would have been baked, and nowhere else.
# ---------------------------------------------------------------------------
_FLAG = "TRINITY_GIT_TOKEN_BROKER"


class TestBrokerMode:
    @pytest.fixture
    def bound(self, lc_env):
        ce, db, rg = lc_env
        db.get_git_config.return_value = _row()
        db.get_agent_github_pat.return_value = None
        rg.get_github_pat_for_agent.return_value = "ghp_GLOBAL_PLATFORM"
        return ce, db, rg

    def test_default_coverage_never_enters_broker_mode(self, bound):
        ce, _, _ = bound
        env = _carried(GITHUB_PAT="ghp_GLOBAL_PLATFORM")
        _apply(ce, "a1", env, pat_gate="per_agent_only")
        assert _FLAG not in env and env["GITHUB_PAT"] == "ghp_GLOBAL_PLATFORM"

    def test_covered_repo_swaps_the_baked_pat_for_the_flag(self, bound):
        ce, _, _ = bound
        env = _carried(GITHUB_PAT="ghp_GLOBAL_PLATFORM")
        _apply(ce, "a1", env, pat_gate="per_agent_only", coverage=True)
        assert env[_FLAG] == "1" and "GITHUB_PAT" not in env

    def test_tokenless_container_stays_tokenless_on_a_covered_repo(self, bound):
        ce, _, _ = bound
        env = _carried()
        _apply(ce, "a1", env, pat_gate="per_agent_only", coverage=True)
        assert _FLAG not in env and "GITHUB_PAT" not in env

    def test_unknown_coverage_keeps_the_carried_mode(self, bound):
        ce, _, _ = bound
        broker = _carried(**{_FLAG: "1"})
        _apply(ce, "a1", broker, pat_gate="per_agent_only", coverage=None)
        assert broker[_FLAG] == "1" and "GITHUB_PAT" not in broker

        pat = _carried(GITHUB_PAT="ghp_GLOBAL_PLATFORM")
        _apply(ce, "a1", pat, pat_gate="per_agent_only", coverage=None)
        assert _FLAG not in pat and pat["GITHUB_PAT"] == "ghp_GLOBAL_PLATFORM"

    def test_uncovered_repo_gets_its_platform_pat_back(self, bound):
        ce, _, _ = bound
        env = _carried(**{_FLAG: "1"})
        _apply(ce, "a1", env, pat_gate="per_agent_only", coverage=False)
        assert _FLAG not in env and env["GITHUB_PAT"] == "ghp_GLOBAL_PLATFORM"

    def test_a_per_agent_pat_outranks_the_provider(self, bound):
        ce, db, rg = bound
        db.get_agent_github_pat.return_value = "ghp_PER_AGENT"
        rg.get_github_pat_for_agent.return_value = "ghp_PER_AGENT"
        env = _carried(**{_FLAG: "1"})
        _apply(ce, "a1", env, pat_gate="per_agent_only", coverage=True)
        assert _FLAG not in env and env["GITHUB_PAT"] == "ghp_PER_AGENT"

    def test_rebuild_from_nothing_uses_the_broker_only_where_a_pat_resolves(self, bound):
        ce, _, rg = bound
        env = {}
        _apply(ce, "a1", env, pat_gate="effective", coverage=True)
        assert env[_FLAG] == "1" and "GITHUB_PAT" not in env

        rg.get_github_pat_for_agent.return_value = None  # no platform PAT at all
        env = {}
        _apply(ce, "a1", env, pat_gate="effective", coverage=True)
        assert _FLAG not in env and "GITHUB_PAT" not in env

    def test_flag_is_cleared_with_the_binding(self, bound):
        ce, db, _ = bound
        db.get_git_config.return_value = None
        env = _carried(**{_FLAG: "1"})
        _apply(ce, "a1", env, pat_gate="per_agent_only", coverage=True)
        assert env == {}
