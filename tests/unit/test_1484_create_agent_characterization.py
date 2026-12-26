"""
Characterization tests for `create_agent_internal` (#1484).

This suite pins the CURRENT observable behavior of
`services.agent_service.crud.create_agent_internal` BEFORE it is decomposed
into named phase-helpers, so the pure-move refactor can be proven
byte-identical. Every case asserts a *real, observable* effect — the exact
kwargs handed to `containers_run`, which `db.*` / ephemeral-service mocks were
and were NOT called, the mutated `config.name` — never merely "did not raise"
(a mocked-unit test pins call-sequence, not runtime behavior).

Case map (→ plan §3b of .plan/issue-1484.md):
  1  local-template happy path (network/security kwargs + bind mounts)
  2  github-template happy path (predefined + dynamic; full env key-set)
  3  system-agent / Cornelius `request=None` (no NameError)
  4  no-template path (no github env, no git reservation)
  5  Claude-runtime subscription auto-assign (+ non-Claude skip)
  6  ephemeral SUCCESS end-to-end — cross-phase name mutation + ordering
  7  ephemeral gate ORDER (earliest-wins under overlap)
  8  per-agent PAT tier persistence (global / per_user / fork)
  9  volume-base guard #1664 ordering (precedes the #1667 probe)
  10 leftover-volume adopt #1667 (refuse vs adopt)
  11 existence guard (three truthy sources)
  12 role quota (429)
  13 runtime validation (propagates before container)
  14 non-fatal side-effect failures still return 200
  15-18 rollback matrix (fail-after-container; each guard exercised alone)
  19 MCP-key leak on ephemeral 429  — PINS A KNOWN LEAK
  20 docker-unavailable else leak    — PINS A KNOWN LEAK
  21 fork destination race (inline rollback)

Harness: copied + extended from `test_fork_to_own.py::_load_crud` (D6 — NOT
shared cross-file; that reintroduces a documented sys.modules/services.* leak).

Target: src/backend/services/agent_service/crud.py
Issue:  abilityai/trinity#1484
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Env prerequisites before any backend import (repo test convention).
os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")
os.environ.setdefault("AGENT_AUTH_SECRET", "0" * 64)
_TMP_DB = Path(tempfile.gettempdir()) / "trinity_test_1484_create_agent.db"
os.environ.setdefault("TRINITY_DB_PATH", str(_TMP_DB))

_PROJECT_ROOT = Path(__file__).resolve().parents[2]
_BACKEND = str(_PROJECT_ROOT / "src" / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

from models import AgentConfig  # noqa: E402


class _NotFound(Exception):
    """Stand-in for docker.errors.NotFound (the mocked docker module)."""


class _FakeRepoInfo:
    def __init__(self, exists=True, default_branch="main", private=True):
        self.exists = exists
        self.default_branch = default_branch
        self.private = private


# ---------------------------------------------------------------------------
# Harness — import crud with every heavy dep mocked.
#
# Extends test_fork_to_own.py::_load_crud to cover the paths that harness never
# touched (crud drifted past it): the tuple-returning `resolve_github_pat`
# (#162), the ephemeral pre-gates/reserve (ent#69), entitlement + rate-limiter,
# and pull-mode. All mocks go in via `patch.dict("sys.modules", ...)`
# (auto-restored, lint-clean #1446); the whole `db` object is swapped, never
# `setattr(database.db, ...)` (the #test_904 trap).
# ---------------------------------------------------------------------------


def _load_crud(monkeypatch, docker_available=True):
    docker_mod = MagicMock()
    docker_mod.errors.NotFound = _NotFound

    docker_service = MagicMock()
    docker_service.get_docker_client = MagicMock(
        return_value=MagicMock() if docker_available else None)
    docker_service.get_agent_by_name = MagicMock(return_value=None)
    docker_service.get_next_available_port = MagicMock(return_value=2222)
    docker_service.get_agent_status_from_container = MagicMock(
        return_value=MagicMock())

    docker_utils = MagicMock()
    # NotFound is the truthful default for the fresh names these tests create
    # (a bare AsyncMock would answer "volume exists" → #1667 refuses every
    # create). A test that wants a pre-existing volume overrides this.
    docker_utils.volume_get = AsyncMock(side_effect=_NotFound("no such volume"))
    docker_utils.volume_create = AsyncMock()
    docker_utils.containers_run = AsyncMock(return_value=MagicMock())
    # ent#313: the failed-creation rollback now removes the container.
    docker_utils.container_remove = AsyncMock()

    template_service = MagicMock()
    template_service.generate_credential_files = MagicMock(return_value={})
    # Dynamic-vs-predefined dispatch keys on this: a truthy return picks the
    # predefined branch. Default None ⇒ dynamic github:owner/repo path.
    template_service.get_github_template = MagicMock(return_value=None)
    # #3545: catalog membership is its own question — an unstubbed MagicMock
    # would answer "catalog" for every repo.
    template_service.is_catalog_github_template = MagicMock(return_value=False)
    # ent#14 S2: the creation path reads `template.yaml` through the
    # reason-preserving form and UNPACKS the pair — the `fork_to_own` gate
    # decides on the reason, so it can no longer be dropped. An unstubbed
    # MagicMock iterates empty and fails the unpack, which is the loud failure
    # we want rather than a Mock silently standing in for a security decision.
    template_service.fetch_template_metadata_result_for_create = MagicMock(
        return_value=({}, None)
    )
    # ent#14 S2: the `fork_to_own` gate calls this classifier, which crud
    # imports FROM this module — an unstubbed MagicMock returns a truthy Mock,
    # so every github create would 503 TEMPLATE_METADATA_UNAVAILABLE. Mirrored
    # faithfully (real: services/template_service.py::metadata_reason_is_unreadable
    # — a clean 404 is absence, everything else is unreadable) rather than
    # pinned to False, so a case that DOES script an unreadable reason still
    # exercises the refusal.
    template_service.metadata_reason_is_unreadable = MagicMock(
        side_effect=lambda reason: bool(reason) and not reason.startswith("HTTP 404")
    )
    # ent#128: `_resolve_local_template` reads the template's declared MCP servers
    # through this tolerant accessor instead of reaching through `credentials:`
    # raw (a null/list/string block raised AttributeError, and that read sits
    # FIRST in a run of `config` mutations under one broad `except` — so it cost
    # the agent its `runtime:` and `shared_folders:` too). This harness MagicMocks
    # the whole module, so an unstubbed call returns a truthy Mock that lands in
    # `config.mcp_servers` and later blows up in a `yaml.dump`. Stubbed with a
    # faithful mirror rather than a fixed `[]` so a fixture that DOES declare
    # credentials cannot be silently masked.
    def _mcp_server_names(block):
        servers = block.get("mcp_servers") if isinstance(block, dict) else None
        return [str(n) for n in servers] if isinstance(servers, dict) else []

    template_service.credential_mcp_server_names = MagicMock(
        side_effect=_mcp_server_names
    )

    git_service = MagicMock()
    git_service.DEFAULT_PERSISTENT_STATE = ["memory/"]
    git_service.DEFAULT_DATA_PATHS = []
    git_service.reserve_and_generate_instance_id = AsyncMock(
        return_value=("iid-1", "main"))
    git_service.materialize_persistent_state = AsyncMock()
    git_service.materialize_data_paths = AsyncMock()
    # crud writes the DB auto-sync flag (#3010) and gates the push probe (#2107)
    # on this predicate, so the mock must answer it (a bare MagicMock attribute
    # is truthy for every agent).
    # Same shape as services/git_service/gitignore_clone.py::_git_auto_sync_baked.
    git_service._git_auto_sync_baked = MagicMock(
        side_effect=lambda config, repo, pat, fork: (
            bool(repo) and bool(pat) and (not config.source_mode or bool(fork))
        )
    )
    # #2107: the push-access probe the create path runs for auto-pushing agents.
    git_service.probe_push_access = AsyncMock(return_value=("ok", ""))

    settings_service = MagicMock()
    settings_service.get_anthropic_api_key = MagicMock(return_value="sk-ant-key")
    # #162 (17d0c8ef): crud now calls resolve_github_pat(owner_id=...) which
    # returns a (pat, tier) 2-tuple — the retired get_github_pat stub the fork
    # harness carried would ValueError on unpack. Default = global tier.
    settings_service.resolve_github_pat = MagicMock(
        return_value=("platform-pat", "global"))
    settings_service.get_agent_full_capabilities = MagicMock(return_value=False)
    settings_service.get_agent_quota_for_role = MagicMock(return_value=0)
    settings_service.get_agent_default_resources = MagicMock(
        return_value={"cpu": "2", "memory": "4g"})
    settings_service.get_agent_default_require_email = MagicMock(return_value=False)
    settings_service.get_ephemeral_agent_quota = MagicMock(return_value=5)
    settings_service.get_ephemeral_ttl_ceiling_seconds = MagicMock(
        return_value=86400)

    entitlement_mod = MagicMock()
    # Real OSS entitlement_service also returns False on an empty registry; the
    # un-entitled 403 is the correct default. Entitled cases override per-test.
    entitlement_mod.entitlement_service.is_entitled = MagicMock(return_value=False)

    rate_limiter_mod = MagicMock()
    rate_limiter_mod.enforce = MagicMock()

    ephemeral_mod = MagicMock()
    ephemeral_mod.try_reserve_ephemeral_slot = MagicMock(return_value=True)
    ephemeral_mod.release_ephemeral_slot = MagicMock()

    pull_mode_mod = MagicMock()
    pull_mode_mod.pull_mode_env_vars = MagicMock(return_value={})

    runtime_state_mod = MagicMock()
    runtime_state_mod.clear_agent_breakers = MagicMock()
    # ent#313: cleared on the failed-creation path (async).
    runtime_state_mod.clear_agent_runtime_state = AsyncMock()

    helpers_mod = MagicMock()
    helpers_mod.validate_base_image = MagicMock()
    helpers_mod.is_claude_runtime = MagicMock(return_value=False)  # skip sub assign
    helpers_mod.validate_runtime = MagicMock()

    lifecycle_mod = MagicMock()
    lifecycle_mod.RESTRICTED_CAPABILITIES = []
    lifecycle_mod.FULL_CAPABILITIES = []

    capabilities_mod = MagicMock()
    capabilities_mod.AGENT_TMPFS_MOUNT = {"/tmp": "size=512m"}
    capabilities_mod.AGENT_DEFAULT_TMPDIR = "/home/developer/.tmp"
    # #2541. Like AGENT_TMPFS_MOUNT above, this is a stand-in: the assertion it
    # serves proves the create site PLUMBS the shared constant into
    # containers_run. The constant's own value is pinned in
    # tests/unit/test_2541_restart_policy_parity.py, which reads the real module.
    capabilities_mod.AGENT_RESTART_POLICY = {"Name": "unless-stopped"}
    capabilities_mod.normalize_cpu = MagicMock(side_effect=lambda v, d: v or d)
    capabilities_mod.normalize_memory = MagicMock(side_effect=lambda v, d: v or d)

    agent_auth = MagicMock()
    agent_auth.derive_agent_token = MagicMock(return_value="agent-auth-token")

    database_mod = MagicMock()
    db = database_mod.db
    db.get_agent_owner.return_value = None
    db.is_agent_name_reserved.return_value = False
    db.is_volume_base_reserved.return_value = False
    db.get_agents_by_owner.return_value = []
    db.get_guardrails_config.return_value = None
    db.create_agent_mcp_api_key.return_value = MagicMock(
        api_key="trinity_mcp_test", key_prefix="trinity_mcp_te")
    db.get_git_config_agent_names_for_repo.return_value = []
    db.set_agent_github_pat.return_value = True
    db.get_shared_folder_config.return_value = None
    db.get_file_sharing_enabled.return_value = False
    db.grant_default_permissions.return_value = 0
    db.register_agent_owner.return_value = None
    # Ephemeral / registration / rollback stubs (crud drifted past the fork
    # harness — an unstubbed MagicMock attr is a truthy auto-child, which reads
    # wrong on the ephemeral-recursion + owner-resolution paths).
    db.get_agent_ephemeral_info.return_value = None
    db.get_user_by_username.return_value = {"id": 7}
    db.get_agent_mcp_api_key.return_value = None
    db.list_assignable_subscriptions.return_value = []  # skip auto-assign (#2409)
    db.get_subscription_token.return_value = None
    db.add_agent_permission.return_value = None
    db.assign_subscription_to_agent.return_value = None
    db.set_default_avatar.return_value = None
    db.set_avatar_identity.return_value = None
    db.set_git_auto_sync_enabled.return_value = None
    db.delete_git_config.return_value = None
    db.delete_agent_mcp_api_key.return_value = None
    db.upsert_shared_folder_config.return_value = None

    pkg = "services.agent_service"
    sibling_mocks = {}
    # `ephemeral` + `pull_mode` are NOT imported by the package __init__ (crud
    # imports them directly), but they must be mocked or the ephemeral paths hit
    # real Redis / the deferred pull_mode import resolves real.
    for sib in ["api_key", "autonomy", "dashboard", "deploy", "file_sharing",
                "files", "folders", "helpers", "lifecycle", "mcp_tool_names",
                "metrics", "permissions", "queue", "read_only", "stats",
                "terminal", "capabilities", "ephemeral", "pull_mode"]:
        mod = {
            "helpers": helpers_mod, "lifecycle": lifecycle_mod,
            "capabilities": capabilities_mod, "ephemeral": ephemeral_mod,
            "pull_mode": pull_mode_mod,
        }.get(sib, MagicMock())
        sibling_mocks[f"{pkg}.{sib}"] = mod

    mocks = {
        "docker": docker_mod,
        "docker.errors": docker_mod.errors,
        "redis": MagicMock(),
        "redis.asyncio": MagicMock(),
        "database": database_mod,
        "services.docker_service": docker_service,
        "services.docker_utils": docker_utils,
        "services.template_service": template_service,
        "services.git_service": git_service,
        "services.settings_service": settings_service,
        "services.entitlement_service": entitlement_mod,
        "services.rate_limiter": rate_limiter_mod,
        "services.agent_runtime_state": runtime_state_mod,
        "services.agent_auth": agent_auth,
        **sibling_mocks,
    }

    patcher = patch.dict("sys.modules", mocks)
    patcher.start()
    # Purge every real `services*` module not explicitly mocked so crud's
    # `from services import git_service` resolves the sys.modules mock, not a
    # stale attribute of a previously-imported real package. `monkeypatch.delitem`
    # (not a bare `del sys.modules[...]`, tests/lint_sys_modules.py) so the removal
    # is undone at teardown; `patch.dict.stop()` also restores the full snapshot,
    # so both finalizers converge on the pristine dict.
    for key in list(sys.modules.keys()):
        if (key == "services" or key.startswith("services.")) and key not in mocks:
            monkeypatch.delitem(sys.modules, key, raising=False)
    import services.agent_service.crud as crud

    # #1793: an unresolvable `local:` template is now a 404 instead of a
    # silent templateless creation. These cases exercise the local-template
    # HAPPY path with `local:scout`, and passed previously only because the
    # unit env has no template roots on disk — the missing template.yaml was
    # tolerated. Point the roots at a tmp dir carrying a minimal `scout` so
    # the fixture supplies the template the cases always assumed. Deliberately
    # minimal (no `resources`, no `avatar_prompt`) so the pinned container
    # kwargs — mem_limit 4g / nano_cpus 2 — are unchanged, and so
    # set_default_avatar stays unreached for every case but the one that
    # builds its own root. Cases that monkeypatch `_LOCAL_TEMPLATE_ROOTS`
    # themselves still win: their setattr runs after this.
    # `.resolve()` is required, not cosmetic: on macOS `tempfile.mkdtemp()`
    # returns `/var/folders/...`, but `/var` is a symlink to `/private/var`, so
    # `_safe_local_template_path`'s `(root / name).resolve()` yields
    # `/private/var/...` and `is_relative_to(root)` fails — every local: case
    # 400s `INVALID_LOCAL_TEMPLATE_NAME`. Linux CI has no such symlink, which is
    # why #1793 shipped green while these 11 cases were red on every Mac.
    _tpl_root = Path(tempfile.mkdtemp(prefix="trinity_1484_templates_")).resolve()
    _scout = _tpl_root / "scout"
    _scout.mkdir()
    (_scout / "template.yaml").write_text("type: business-assistant\n")
    monkeypatch.setattr(crud, "_LOCAL_TEMPLATE_ROOTS", (_tpl_root, _tpl_root))

    return crud, {
        "patcher": patcher,
        "db": db,
        "docker_service": docker_service,
        "docker_utils": docker_utils,
        "template_service": template_service,
        "git_service": git_service,
        "settings_service": settings_service,
        "ephemeral": ephemeral_mod,
        "rate_limiter": rate_limiter_mod,
        "runtime_state": runtime_state_mod,
    }


@pytest.fixture
def crud_env(monkeypatch):
    crud, ctx = _load_crud(monkeypatch, docker_available=True)
    from unit._offline_network import stub_github_reads
    stub_github_reads(monkeypatch, crud)
    try:
        yield crud, ctx
    finally:
        # Let patch.dict own the restoration (see the fork harness comment on
        # why manual deletion strands sibling modules for later files).
        ctx["patcher"].stop()


@pytest.fixture
def crud_env_no_docker(monkeypatch):
    crud, ctx = _load_crud(monkeypatch, docker_available=False)
    from unit._offline_network import stub_github_reads
    stub_github_reads(monkeypatch, crud)
    try:
        yield crud, ctx
    finally:
        ctx["patcher"].stop()


# ---------------------------------------------------------------------------
# Config / user builders
# ---------------------------------------------------------------------------


def _user(agent_name=None, uid=7, username="eugene", role="creator"):
    u = MagicMock()
    u.id = uid
    u.username = username
    u.role = role
    u.agent_name = agent_name  # explicit None ⇒ spawn-provenance branches skip
    # A person's session: a MagicMock scope would read as an unknown machine
    # scope, which the template-source bound (ent#591) holds to the allowlist.
    u.mcp_scope = None
    return u


def _local_config(name="loc-agent", **kw):
    return AgentConfig(name=name, template="local:scout", **kw)


def _github_config(name="gh-agent", template="github:Abilityai/cornelius", **kw):
    return AgentConfig(name=name, template=template, **kw)


def _script_github_template(ctx, fork_to_own_meta=None):
    """Make get_github_template return a predefined template (truthy)."""
    ctx["template_service"].get_github_template.return_value = {
        "github_repo": "Abilityai/cornelius",
        "resources": {"cpu": "2", "memory": "4g"},
        "mcp_servers": [],
        "fork_to_own": fork_to_own_meta,
    }
    ctx["template_service"].is_catalog_github_template.return_value = True


def _patch_repo_validation(monkeypatch, crud, default_branch="main",
                           login=("valid", "eugene-gh")):
    """crud re-validates the repo via GitHubService(pat).check_repo_exists —
    services.github_service is NOT mocked, so without this every github case
    makes a real (silently-swallowed) network call and half-exercises the path.
    `login` is what `validate_token_detailed` answers: the ent#705 default asks
    whose token it is before granting a working branch.
    """
    class _CrudFakeGH:
        def __init__(self, pat):
            self.pat = pat

        async def check_repo_exists(self, owner, name):
            return _FakeRepoInfo(True, default_branch)

        async def validate_token_detailed(self):
            return login

    monkeypatch.setattr(crud, "GitHubService", _CrudFakeGH)


def _agent_run_kwargs(ctx):
    """The kwargs of the containers_run call that created the AGENT container
    (detach=True) — never the throwaway alpine chown runs."""
    for call in ctx["docker_utils"].containers_run.call_args_list:
        if call.kwargs.get("detach"):
            return call.kwargs
    raise AssertionError("agent container was never created")


# ===========================================================================
# Case 1 — local template happy path
# ===========================================================================


@pytest.mark.asyncio
async def test_case1_local_template_happy_path(crud_env):
    crud, ctx = crud_env
    await crud.create_agent_internal(_local_config("loc-happy"), _user(), None)

    kw = _agent_run_kwargs(ctx)
    # AC #5 + security kwargs are byte-identical
    assert kw["network"] == "trinity-agent-network"
    assert kw["cap_drop"] == ["ALL"]
    assert kw["tmpfs"] == {"/tmp": "size=512m"}
    assert kw["detach"] is True
    assert kw["name"] == "agent-loc-happy"
    assert kw["mem_limit"] == "4g"
    assert kw["nano_cpus"] == 2 * 1_000_000_000

    # S8: the config + credential binds AND the workspace mount survive
    binds = {v["bind"] for v in kw["volumes"].values()}
    assert {"/config/agent-config.yaml", "/config/credentials.json",
            "/home/developer"} <= binds
    assert "agent-loc-happy-workspace" in kw["volumes"]

    # Durable side effects fired
    ctx["docker_utils"].volume_create.assert_awaited()  # workspace volume
    ctx["db"].register_agent_owner.assert_called_once()
    ctx["git_service"].materialize_persistent_state.assert_awaited_once()
    ctx["git_service"].materialize_data_paths.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_builds_consume_mounts_with_the_creators_authority(crud_env, monkeypatch):
    """core-agent.md §9.3 FR-1: the ownership row is written after the container
    is built, so `create_agent_internal` hands the creator to the mount rule."""
    from types import SimpleNamespace
    crud, ctx = crud_env
    ctx["db"].get_shared_folder_config.return_value = SimpleNamespace(
        expose_enabled=False, consume_enabled=True)
    asked = []
    monkeypatch.setattr(crud, "consumed_shared_folders",
                        lambda name, owner=None: asked.append((name, owner)) or [])
    await crud.create_agent_internal(
        _local_config("loc-consumer"), _user(username="the-creator"), None)

    assert asked == [("loc-consumer", "the-creator")]
    _agent_run_kwargs(ctx)  # the agent container was built after the mounts


@pytest.mark.asyncio
async def test_create_sets_unless_stopped_restart_policy(crud_env):
    """#2541 — every user agent is born with restart_policy=unless-stopped, so
    it survives a host reboot / daemon restart / non-graceful exit, exactly like
    `trinity-system` always did.

    Without the fix this raises KeyError: Docker's default is `no`, and the
    2026-09-04 power-off left 8 of 19 agents Exited for ~42 hours.

    This pins the PLUMBING — that the create site hands the shared constant to
    containers_run (the harness stubs `capabilities`, so the value here is the
    fixture's). That the constant is `unless-stopped` and not `always`, which
    would resurrect an agent an operator deliberately stopped (RESTART-002), is
    pinned against the real module in test_2541_restart_policy_parity.py.
    """
    crud, ctx = crud_env
    await crud.create_agent_internal(_local_config("rp-agent"), _user(), None)

    kw = _agent_run_kwargs(ctx)
    assert kw["restart_policy"] == {"Name": "unless-stopped"}


# ===========================================================================
# Case 2 — github template happy path (predefined + dynamic), full env key-set
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("predefined", [True, False])
async def test_case2_github_template_full_env(crud_env, monkeypatch, predefined):
    crud, ctx = crud_env
    if predefined:
        _script_github_template(ctx)
        template = "github:Abilityai/cornelius"
    else:
        # dynamic: get_github_template default None ⇒ owner/repo path
        template = "github:someowner/somerepo"
    _patch_repo_validation(monkeypatch, crud)

    # trinity-enterprise#705: a DEPLOYMENT keeps the pull-only shape pinned below
    # (an agent is the default now — see the ent705 tests at the end of this file).
    await crud.create_agent_internal(
        _github_config("gh-full", template=template, kind="deployment"), _user(uid=7), None)

    # PAT resolver keyed on ownership only; git branch reserved
    ctx["settings_service"].resolve_github_pat.assert_called_once_with(owner_id=7)
    ctx["git_service"].reserve_and_generate_instance_id.assert_awaited_once()

    # S8: assert base AND github env keys simultaneously (a subset assertion
    # would miss an env sub-phase ordering/aliasing bug).
    env = _agent_run_kwargs(ctx)["environment"]
    for key in ("AGENT_NAME", "AGENT_RUNTIME", "TMPDIR",
                "TRINITY_AGENT_AUTH_TOKEN", "TRINITY_MCP_API_KEY",
                "GITHUB_REPO", "GITHUB_PAT", "GH_TOKEN", "GITHUB_TOKEN",
                "GIT_SYNC_ENABLED"):
        assert key in env, f"missing env key {key}"
    assert env["GITHUB_PAT"] == "platform-pat"
    assert env["GH_TOKEN"] == "platform-pat"
    assert env["GITHUB_TOKEN"] == "platform-pat"
    assert env["GIT_SYNC_ENABLED"] == "true"
    # a deployment ⇒ source mode, no working-branch autopush heartbeat
    assert env["GIT_SOURCE_MODE"] == "true"
    ctx["db"].set_git_auto_sync_enabled.assert_not_called()


@pytest.mark.asyncio
async def test_case2_github_non_source_mode_enables_autosync(crud_env, monkeypatch):
    crud, ctx = crud_env
    _script_github_template(ctx)
    _patch_repo_validation(monkeypatch, crud)

    await crud.create_agent_internal(
        _github_config("gh-legacy", source_mode=False), _user(), None)

    env = _agent_run_kwargs(ctx)["environment"]
    assert env["GIT_SYNC_AUTO"] == "true"
    assert env["GIT_WORKING_BRANCH"] == "main"
    assert "GIT_SOURCE_MODE" not in env
    ctx["db"].set_git_auto_sync_enabled.assert_called_once_with("gh-legacy", True)


@pytest.mark.asyncio
async def test_2107_auto_pushing_agent_probes_push_access(crud_env, monkeypatch):
    crud, ctx = crud_env
    _script_github_template(ctx)
    _patch_repo_validation(monkeypatch, crud)

    await crud.create_agent_internal(
        _github_config("gh-push", source_mode=False), _user(), None)

    ctx["git_service"].probe_push_access.assert_awaited_once_with(
        "Abilityai/cornelius", "platform-pat")


@pytest.mark.asyncio
async def test_2107_a_token_that_cannot_push_fails_creation_before_any_container(
        crud_env, monkeypatch):
    """#2107: the observed agent failed 64 syncs from the moment it was created.
    A refused push now fails the create — broken before the agent ever ran."""
    from fastapi import HTTPException

    crud, ctx = crud_env
    _script_github_template(ctx)
    _patch_repo_validation(monkeypatch, crud)
    ctx["git_service"].probe_push_access = AsyncMock(
        return_value=("denied", "remote: Write access to repository not granted."))

    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(
            _github_config("gh-ro", source_mode=False), _user(), None)

    assert exc.value.status_code == 400
    assert "can read 'Abilityai/cornelius' but is not allowed to push" in exc.value.detail
    assert "Write access to repository not granted" in exc.value.detail
    assert "Contents: Read and write" in exc.value.detail
    assert not any(c.kwargs.get("detach")
                   for c in ctx["docker_utils"].containers_run.call_args_list)
    ctx["git_service"].reserve_and_generate_instance_id.assert_not_awaited()


@pytest.mark.asyncio
async def test_2107_transient_probe_does_not_block(crud_env, monkeypatch):
    crud, ctx = crud_env
    _script_github_template(ctx)
    _patch_repo_validation(monkeypatch, crud)
    ctx["git_service"].probe_push_access = AsyncMock(return_value=("transient", "timed out"))

    await crud.create_agent_internal(
        _github_config("gh-flaky", source_mode=False), _user(), None)

    assert _agent_run_kwargs(ctx)["environment"]["GIT_SYNC_AUTO"] == "true"


@pytest.mark.asyncio
async def test_2107_pull_only_source_mode_is_not_probed(crud_env, monkeypatch):
    crud, ctx = crud_env
    _script_github_template(ctx)
    _patch_repo_validation(monkeypatch, crud)

    await crud.create_agent_internal(
        _github_config("gh-src", kind="deployment"), _user(), None)

    ctx["git_service"].probe_push_access.assert_not_awaited()


# ===========================================================================
# Case 3 — system-agent / Cornelius seed (request=None)
# ===========================================================================


@pytest.mark.asyncio
async def test_case3_request_none_does_not_break(crud_env):
    crud, ctx = crud_env
    # Cornelius seeder + systems deploy call with request=None (no live request).
    await crud.create_agent_internal(_local_config("sys-seed"), _user(), request=None)
    assert _agent_run_kwargs(ctx)["name"] == "agent-sys-seed"


# ===========================================================================
# Case 4 — no template
# ===========================================================================


@pytest.mark.asyncio
async def test_case4_no_template_no_github_env(crud_env):
    crud, ctx = crud_env
    await crud.create_agent_internal(
        AgentConfig(name="bare"), _user(), None)

    env = _agent_run_kwargs(ctx)["environment"]
    assert "GITHUB_REPO" not in env
    assert "GITHUB_PAT" not in env
    assert "GIT_SYNC_ENABLED" not in env
    ctx["git_service"].reserve_and_generate_instance_id.assert_not_awaited()


# ===========================================================================
# Case 5 — Claude-runtime subscription auto-assign (+ non-Claude skip)
# ===========================================================================


@pytest.mark.asyncio
async def test_case5_claude_subscription_auto_assign(crud_env, monkeypatch):
    crud, ctx = crud_env
    monkeypatch.setattr(crud, "is_claude_runtime", lambda runtime: True)
    ctx["db"].list_assignable_subscriptions.return_value = [MagicMock(
        id="sub-1", name="sub-a")]
    ctx["db"].get_subscription_token.return_value = "oauth-tok"

    await crud.create_agent_internal(_local_config("claude-a"), _user(), None)

    env = _agent_run_kwargs(ctx)["environment"]
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-tok"
    assert "ANTHROPIC_API_KEY" not in env  # popped when a subscription is assigned
    ctx["db"].assign_subscription_to_agent.assert_called_once_with(
        "claude-a", "sub-1")


@pytest.mark.asyncio
async def test_case5_non_claude_runtime_skips_subscription(crud_env):
    crud, ctx = crud_env  # is_claude_runtime defaults False
    await crud.create_agent_internal(_local_config("gem-a"), _user(), None)

    env = _agent_run_kwargs(ctx)["environment"]
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-key"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    ctx["db"].assign_subscription_to_agent.assert_not_called()


# ===========================================================================
# Case 6 — ephemeral SUCCESS end-to-end: cross-phase name mutation + ordering
# ===========================================================================


@pytest.mark.asyncio
async def test_case6_ephemeral_success_name_mutation_and_ordering(
        crud_env, monkeypatch):
    crud, ctx = crud_env
    monkeypatch.setattr(crud.entitlement_service, "is_entitled", lambda feat: True)
    monkeypatch.setattr(crud.secrets, "token_hex", lambda n: "deadbeef")

    # Record clear_agent_breakers-vs-containers_run ordering (#1560).
    order = []
    monkeypatch.setattr(
        crud, "clear_agent_breakers", lambda n: order.append(("clear", n)))

    async def _run(*a, **k):
        order.append("run")
        return MagicMock()
    ctx["docker_utils"].containers_run.side_effect = _run

    cfg = AgentConfig(name="ghost", template=None, ephemeral={"max_executions": 5})
    await crud.create_agent_internal(cfg, _user(), None)

    # The suffixed name threads to every downstream sink.
    assert cfg.name == "ghost-deadbeef"
    ctx["db"].create_agent_mcp_api_key.assert_called_once()
    assert ctx["db"].create_agent_mcp_api_key.call_args.kwargs[
        "agent_name"] == "ghost-deadbeef"
    reg = ctx["db"].register_agent_owner.call_args
    assert reg.args[0] == "ghost-deadbeef"
    assert reg.kwargs["is_ephemeral"] is True
    assert reg.kwargs["max_parallel_tasks"] == 1

    # Ghost is volume-less: the #1664 gate is never consulted and no workspace
    # volume is created.
    ctx["db"].is_volume_base_reserved.assert_not_called()
    ctx["docker_utils"].volume_create.assert_not_awaited()

    # Breakers cleared (under the suffixed name) BEFORE the container exists.
    assert order == [("clear", "ghost-deadbeef"), "run"]


@pytest.mark.asyncio
async def test_ent754_create_drops_a_recycled_names_skills_listing(crud_env, monkeypatch):
    """trinity-enterprise#754: the create path drops the name's last-known
    skills listing beside the breakers, BEFORE the container exists. Teardown
    already cleared it, but a live read in flight during the predecessor's
    delete could have written it back; without this the new agent's Skills tab
    would show its predecessor's skills as "last known" (#1560 class)."""
    crud, ctx = crud_env
    order = []
    monkeypatch.setattr(
        crud, "clear_agent_breakers", lambda n: order.append(("clear", n)))
    listing = MagicMock()
    listing.forget.side_effect = lambda n: order.append(("forget", n))
    monkeypatch.setitem(sys.modules, "services.agent_skills_listing", listing)

    async def _run(*a, **k):
        order.append("run")
        return MagicMock()
    ctx["docker_utils"].containers_run.side_effect = _run

    await crud.create_agent_internal(_local_config("recycled"), _user(), None)

    assert order[:2] == [("clear", "recycled"), ("forget", "recycled")]
    assert "run" in order and order.index("run") == 2


@pytest.mark.asyncio
async def test_ent165_create_drops_a_recycled_names_guardrail_reporter(crud_env, monkeypatch):
    """trinity-enterprise#165: the create path drops the name's guardrail
    reporter record BEFORE the container exists. A predecessor's record that
    survived its teardown (the Redis clear is fail-open, and an ingest in
    flight can write it back) carries a `first_report_at` from before this
    agent existed, which would read its unreported history as covered."""
    crud, ctx = crud_env
    from services import guardrail_event_service

    order = []
    monkeypatch.setattr(
        crud, "clear_agent_breakers", lambda n: order.append(("clear", n)))
    monkeypatch.setattr(
        guardrail_event_service, "clear_reporter", lambda n: order.append(("reporter", n)))

    async def _run(*a, **k):
        order.append("run")
        return MagicMock()
    ctx["docker_utils"].containers_run.side_effect = _run

    await crud.create_agent_internal(_local_config("recycled"), _user(), None)

    assert ("reporter", "recycled") in order
    assert order.index(("reporter", "recycled")) < order.index("run")


# ===========================================================================
# Case 7 — ephemeral gate ORDER (earliest wins under overlap)
# ===========================================================================


def _entitle(monkeypatch, crud, value=True):
    monkeypatch.setattr(crud.entitlement_service, "is_entitled", lambda feat: value)


@pytest.mark.asyncio
async def test_case7_gate_unentitled_403(crud_env):
    crud, ctx = crud_env  # is_entitled default False
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(
            AgentConfig(name="g", ephemeral={"ttl_seconds": 60}), _user(), None)
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "ephemeral_not_entitled"


@pytest.mark.asyncio
async def test_case7_gate_fork_conflict_400(crud_env, monkeypatch):
    crud, ctx = crud_env
    _entitle(monkeypatch, crud)
    cfg = AgentConfig(
        name="g", template="github:x/y",
        fork_to_own={"destination_repo": "a/b", "github_pat": "ghp_x"},
        ephemeral={"ttl_seconds": 60})
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(cfg, _user(), None)
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "ephemeral_fork_to_own_conflict"


@pytest.mark.asyncio
async def test_case7_gate_spawn_recursion_403(crud_env, monkeypatch):
    crud, ctx = crud_env
    _entitle(monkeypatch, crud)
    ctx["db"].get_agent_ephemeral_info.return_value = {"is_ephemeral": True}
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(
            AgentConfig(name="g", ephemeral={"ttl_seconds": 60}),
            _user(agent_name="parent-ghost"), None)
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "ephemeral_spawn_recursion"


@pytest.mark.asyncio
async def test_case7_gate_spawn_rate_limit_429(crud_env, monkeypatch):
    crud, ctx = crud_env
    _entitle(monkeypatch, crud)
    ctx["db"].get_agent_ephemeral_info.return_value = {"is_ephemeral": False}
    from fastapi import HTTPException
    ctx["rate_limiter"].enforce.side_effect = HTTPException(
        status_code=429, detail="rate")
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(
            AgentConfig(name="g", ephemeral={"ttl_seconds": 60}),
            _user(agent_name="parent-durable"), None)
    assert exc.value.status_code == 429


@pytest.mark.asyncio
async def test_case7_gate_ttl_exceeds_ceiling_400(crud_env, monkeypatch):
    crud, ctx = crud_env
    _entitle(monkeypatch, crud)
    ctx["settings_service"].get_ephemeral_ttl_ceiling_seconds.return_value = 100
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(
            AgentConfig(name="g", ephemeral={"ttl_seconds": 200}), _user(), None)
    assert exc.value.status_code == 400
    assert exc.value.detail["code"] == "ephemeral_ttl_exceeds_ceiling"


@pytest.mark.asyncio
async def test_case7_gate_ordering_unentitled_beats_fork(crud_env):
    """Overlap: un-entitled AND fork_to_own scripted ⇒ the earlier gate wins."""
    crud, ctx = crud_env  # is_entitled default False (un-entitled)
    cfg = AgentConfig(
        name="g", template="github:x/y",
        fork_to_own={"destination_repo": "a/b", "github_pat": "ghp_x"},
        ephemeral={"ttl_seconds": 60})
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(cfg, _user(), None)
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "ephemeral_not_entitled"


# ===========================================================================
# Case 8 — per-agent PAT tier persistence (#162 Decision 2)
# ===========================================================================


@pytest.mark.asyncio
async def test_case8_pat_global_tier_not_persisted(crud_env, monkeypatch):
    crud, ctx = crud_env
    _script_github_template(ctx)
    _patch_repo_validation(monkeypatch, crud)
    # default resolve_github_pat ⇒ ("platform-pat", "global")
    await crud.create_agent_internal(
        _github_config("gh-global"), _user(), None)
    ctx["db"].set_agent_github_pat.assert_not_called()


@pytest.mark.asyncio
async def test_case8_pat_per_user_tier_persisted(crud_env, monkeypatch):
    """The case a fork test can't cover — fork forces tier='fork'."""
    crud, ctx = crud_env
    _script_github_template(ctx)
    _patch_repo_validation(monkeypatch, crud)
    monkeypatch.setattr(
        crud, "resolve_github_pat", lambda owner_id: ("mypat", "per_user"))
    await crud.create_agent_internal(
        _github_config("gh-peruser"), _user(), None)
    ctx["db"].set_agent_github_pat.assert_called_once_with("gh-peruser", "mypat")


@pytest.mark.asyncio
async def test_case8_pat_fork_tier_persisted(crud_env, monkeypatch):
    crud, ctx = crud_env
    _script_github_template(ctx, fork_to_own_meta="required")
    _patch_repo_validation(monkeypatch, crud)
    from services.agent_service.fork_to_own import ForkToOwnResult
    monkeypatch.setattr(
        crud, "fork_template_to_own_repo",
        AsyncMock(return_value=ForkToOwnResult("alice/brain", "main", False)))
    cfg = _github_config(
        "gh-fork",
        fork_to_own={"destination_repo": "alice/brain",
                     "github_pat": "ghp_userpat", "private": True})
    await crud.create_agent_internal(cfg, _user(), None)
    ctx["db"].set_agent_github_pat.assert_called_once_with("gh-fork", "ghp_userpat")


# ===========================================================================
# Case 9 — volume-base guard #1664 ordering (precedes the #1667 probe)
# ===========================================================================


@pytest.mark.asyncio
async def test_case9_volume_base_reserved_409_before_1667_probe(crud_env):
    crud, ctx = crud_env
    ctx["db"].is_volume_base_reserved.return_value = True
    ctx["db"].get_volume_base_holder.return_value = None  # #4889: holder not named
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(_local_config("renamed"), _user(), None)
    assert exc.value.status_code == 409
    # #4889: a holder the caller cannot see gets the uniform refusal.
    assert "reserved by an agent you cannot manage" in exc.value.detail
    # The #1664 gate (line 298) precedes the #1667 volume probe (line 336).
    ctx["docker_utils"].volume_get.assert_not_awaited()


@pytest.mark.asyncio
async def test_case9_volume_base_reserved_409_even_with_adopt(crud_env):
    crud, ctx = crud_env
    ctx["db"].is_volume_base_reserved.return_value = True
    ctx["db"].get_volume_base_holder.return_value = None  # #4889: holder not named
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(
            _local_config("renamed2"), _user(), None,
            adopt_existing_workspace=True)
    assert exc.value.status_code == 409
    assert "reserved by an agent you cannot manage" in exc.value.detail


# ===========================================================================
# Case 10 — leftover-volume adopt #1667
# ===========================================================================


@pytest.mark.asyncio
async def test_case10_leftover_volume_refused(crud_env):
    crud, ctx = crud_env
    # volume_get succeeds ⇒ a leftover exists and nothing claims it. Mutate the
    # existing mock in place — crud bound `volume_get` as a name at import, so
    # reassigning the module attribute would not reach crud's reference.
    ctx["docker_utils"].volume_get.side_effect = None
    ctx["docker_utils"].volume_get.return_value = MagicMock()
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(_local_config("orphan-vol"), _user(), None)
    assert exc.value.status_code == 409
    assert "already exists and no agent" in exc.value.detail
    ctx["docker_utils"].containers_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_case10_leftover_volume_adopted(crud_env):
    crud, ctx = crud_env
    # Only the WORKSPACE pre-exists: adopt covers that one volume and nothing
    # else (#4889 — a leftover public/shared volume is refused, case10b).
    async def _workspace_only(name):
        if name.endswith("-workspace"):
            return MagicMock()
        raise _NotFound(name)

    ctx["docker_utils"].volume_get.side_effect = _workspace_only
    await crud.create_agent_internal(
        _local_config("adopt-vol"), _user(), None,
        adopt_existing_workspace=True)
    # Adopt proceeds to create the container; the pre-existing workspace volume
    # is mounted, not re-created (public/shared are created fresh).
    ctx["docker_utils"].containers_run.assert_awaited()
    created = [c.kwargs.get("name") or (c.args[0] if c.args else None)
               for c in ctx["docker_utils"].volume_create.await_args_list]
    assert "agent-adopt-vol-workspace" not in created


@pytest.mark.asyncio
async def test_case10b_adopt_never_covers_a_leftover_public_volume(crud_env):
    """#4889: adopt names the workspace deploy-local just wrote; a leftover
    public/shared volume of an earlier agent is refused for every caller."""
    crud, ctx = crud_env
    ctx["docker_utils"].volume_get.side_effect = None
    ctx["docker_utils"].volume_get.return_value = MagicMock()
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(
            _local_config("adopt-vol"), _user(), None,
            adopt_existing_workspace=True)
    assert exc.value.status_code == 409 and "agent-adopt-vol-public" in exc.value.detail
    ctx["docker_utils"].containers_run.assert_not_awaited()


@pytest.mark.asyncio
async def test_case10_docker_returning_mid_create_does_not_adopt(crud_env):
    """#4406: `get_docker_client()` can answer None and then the client while
    Docker reconnects. Create reads it once, so the #1667 guard and the build
    agree: no client means 503, never a build that adopts a leftover volume."""
    crud, ctx = crud_env
    ctx["docker_utils"].volume_get.side_effect = None
    ctx["docker_utils"].volume_get.return_value = MagicMock()
    ctx["docker_service"].get_docker_client.return_value = None
    ctx["docker_service"].get_docker_client.side_effect = (
        [None] + [MagicMock()] * 20)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(_local_config("back-mid"), _user(), None)
    assert exc.value.status_code == 503
    ctx["docker_utils"].containers_run.assert_not_awaited()


# ===========================================================================
# Case 11 — existence guard (three truthy sources)
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["get_agent_by_name", "get_agent_owner",
                                    "is_agent_name_reserved"])
async def test_case11_existence_guard_409(crud_env, monkeypatch, source):
    crud, ctx = crud_env
    if source == "get_agent_by_name":
        monkeypatch.setattr(
            crud, "get_agent_by_name", MagicMock(return_value={"name": "x"}))
    elif source == "get_agent_owner":
        ctx["db"].get_agent_owner.return_value = {"owner": "someone"}
    else:
        # #4889: a reserved-only name is a soft-deleted agent's; one this
        # caller cannot manage stays refused, and the refusal says so.
        ctx["db"].is_agent_name_reserved.return_value = True
        ctx["db"].get_name_holder.return_value = {
            "agent_name": "dupe", "owner_id": -1, "owner_username": "someone",
            "deleted_at": "2026-12-01T10:00:00Z", "is_system": 0, "is_ephemeral": 0,
            "volume_base_name": None}
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(_local_config("dupe"), _user(), None)
    assert exc.value.status_code == 409
    if source == "get_agent_owner":
        assert "already exists" in exc.value.detail  # the caller manages it
    else:
        # #4889: a container or deleted agent the caller cannot manage gets
        # the uniform refusal (ent#695), which never says whose it is.
        assert "reserved by an agent you cannot manage" in exc.value.detail


# ===========================================================================
# Case 12 — role quota (429)
# ===========================================================================


@pytest.mark.asyncio
async def test_case12_role_quota_exceeded_429(crud_env):
    crud, ctx = crud_env
    ctx["settings_service"].get_agent_quota_for_role.return_value = 1
    ctx["db"].get_agents_by_owner.return_value = ["existing-1"]
    # get_agent_owner default None ⇒ the owned agent counts as non-system.
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(_local_config("over-quota"), _user(), None)
    assert exc.value.status_code == 429
    assert exc.value.detail["code"] == "QUOTA_EXCEEDED"


# ===========================================================================
# Case 13 — runtime validation propagates before the container
# ===========================================================================


@pytest.mark.asyncio
async def test_case13_runtime_validation_propagates(crud_env, monkeypatch):
    crud, ctx = crud_env
    from fastapi import HTTPException
    monkeypatch.setattr(
        crud, "validate_runtime",
        MagicMock(side_effect=HTTPException(status_code=400, detail="bad runtime")))
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(
            _local_config("bad-rt", runtime="nope"), _user(), None)
    assert exc.value.status_code == 400
    ctx["docker_utils"].containers_run.assert_not_awaited()


# ===========================================================================
# Case 14 — non-fatal side-effect failures still return 200
# ===========================================================================


@pytest.mark.asyncio
@pytest.mark.parametrize("sink", [
    "materialize_persistent_state", "materialize_data_paths",
    "grant_default_permissions",
])
async def test_case14_nonfatal_side_effects_still_succeed(crud_env, sink):
    crud, ctx = crud_env
    if sink in ("materialize_persistent_state", "materialize_data_paths"):
        getattr(ctx["git_service"], sink).side_effect = Exception("boom")
    else:
        getattr(ctx["db"], sink).side_effect = Exception("boom")
    # Container was created; a failed non-fatal step must not regress 200→500.
    await crud.create_agent_internal(_local_config("nf-agent"), _user(), None)
    ctx["docker_utils"].containers_run.assert_awaited()


@pytest.mark.asyncio
async def test_case14_nonfatal_subscription_persist_failure(crud_env, monkeypatch):
    crud, ctx = crud_env
    monkeypatch.setattr(crud, "is_claude_runtime", lambda runtime: True)
    ctx["db"].list_assignable_subscriptions.return_value = [MagicMock(
        id="sub-1", name="sub-a")]
    ctx["db"].get_subscription_token.return_value = "oauth-tok"
    ctx["db"].assign_subscription_to_agent.side_effect = Exception("boom")
    await crud.create_agent_internal(_local_config("nf-sub"), _user(), None)
    ctx["docker_utils"].containers_run.assert_awaited()


@pytest.mark.asyncio
async def test_case14_nonfatal_spawn_edge_failure(crud_env):
    crud, ctx = crud_env
    ctx["db"].add_agent_permission.side_effect = Exception("boom")
    # agent_name set ⇒ the spawn permission edge is attempted (and tolerated).
    await crud.create_agent_internal(
        _local_config("nf-spawn"), _user(agent_name="parent"), None)
    ctx["docker_utils"].containers_run.assert_awaited()


@pytest.mark.asyncio
async def test_case14_nonfatal_avatar_seed_failure(crud_env, monkeypatch, tmp_path):
    """set_default_avatar is only reached with a template.yaml carrying an
    avatar_prompt — build one on a monkeypatched local-template root."""
    crud, ctx = crud_env
    tpl = tmp_path / "avtpl"
    tpl.mkdir()
    (tpl / "template.yaml").write_text("type: business-assistant\navatar_prompt: a wizard\n")
    monkeypatch.setattr(crud, "_LOCAL_TEMPLATE_ROOTS", (tmp_path, tmp_path))
    ctx["db"].set_default_avatar.side_effect = Exception("boom")

    await crud.create_agent_internal(
        AgentConfig(name="nf-avatar", template="local:avtpl"), _user(), None)
    ctx["db"].set_default_avatar.assert_called_once()
    ctx["docker_utils"].containers_run.assert_awaited()


def _png_bytes(size=64):
    import io
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (size, size), (40, 90, 160)).save(buf, format="PNG")
    return buf.getvalue()


@pytest.mark.asyncio
async def test_4750_bundled_avatar_installed_as_kept(crud_env, monkeypatch, tmp_path):
    """#2693: a template's bundled avatar lands in the avatar store as WebP.
    #4750: the row is written as a KEPT avatar (`set_avatar_identity`,
    is_default_avatar=0), never a default — a shipped image is the author's
    choice, so Generate Default Avatars must not overwrite it."""
    crud, ctx = crud_env
    tpl = tmp_path / "tpls" / "avtpl"
    tpl.mkdir(parents=True)
    (tpl / "template.yaml").write_text("type: business-assistant\navatar_prompt: a wizard\n")
    (tpl / "avatar.png").write_bytes(_png_bytes())
    monkeypatch.setattr(crud, "_LOCAL_TEMPLATE_ROOTS", (tmp_path / "tpls", tmp_path / "tpls"))
    monkeypatch.setattr(crud.avatar_paths, "AVATAR_DIR", tmp_path / "avatars")

    await crud.create_agent_internal(
        AgentConfig(name="bundled-av", template="local:avtpl"), _user(), None)

    installed = (tmp_path / "avatars" / "bundled-av.webp").read_bytes()
    assert installed[:4] == b"RIFF" and installed[8:12] == b"WEBP"
    ctx["db"].set_avatar_identity.assert_called_once()
    assert ctx["db"].set_avatar_identity.call_args.args[:2] == ("bundled-av", "a wizard")
    ctx["db"].set_default_avatar.assert_not_called()


@pytest.mark.asyncio
async def test_4750_prompt_only_template_still_seeds_a_default(crud_env, monkeypatch, tmp_path):
    """#4750: a template that declares `avatar_prompt` but ships no image keeps
    today's behaviour — a DEFAULT seed. Stamping it as kept would hand every
    surface a URL to a file that was never written."""
    crud, ctx = crud_env
    tpl = tmp_path / "tpls" / "avtpl"
    tpl.mkdir(parents=True)
    (tpl / "template.yaml").write_text("type: business-assistant\navatar_prompt: a wizard\n")
    monkeypatch.setattr(crud, "_LOCAL_TEMPLATE_ROOTS", (tmp_path / "tpls", tmp_path / "tpls"))
    monkeypatch.setattr(crud.avatar_paths, "AVATAR_DIR", tmp_path / "avatars")

    await crud.create_agent_internal(
        AgentConfig(name="prompt-only", template="local:avtpl"), _user(), None)

    assert not (tmp_path / "avatars" / "prompt-only.webp").exists()
    ctx["db"].set_default_avatar.assert_called_once()
    assert ctx["db"].set_default_avatar.call_args.args[:2] == ("prompt-only", "a wizard")
    ctx["db"].set_avatar_identity.assert_not_called()


@pytest.mark.asyncio
async def test_4750_oversized_bundled_avatar_seeds_a_default(crud_env, monkeypatch, tmp_path):
    """#4750: a bundled image over the 2 MB cap installs nothing, so the row stays
    a DEFAULT seed — kept is reserved for a file that is actually on disk."""
    crud, ctx = crud_env
    tpl = tmp_path / "tpls" / "avtpl"
    tpl.mkdir(parents=True)
    (tpl / "template.yaml").write_text("type: business-assistant\navatar_prompt: a wizard\n")
    (tpl / "avatar.png").write_bytes(b"\0" * (crud._BUNDLED_AVATAR_MAX_BYTES + 1))
    monkeypatch.setattr(crud, "_LOCAL_TEMPLATE_ROOTS", (tmp_path / "tpls", tmp_path / "tpls"))
    monkeypatch.setattr(crud.avatar_paths, "AVATAR_DIR", tmp_path / "avatars")

    await crud.create_agent_internal(
        AgentConfig(name="big-av", template="local:avtpl"), _user(), None)

    assert not (tmp_path / "avatars" / "big-av.webp").exists()
    ctx["db"].set_default_avatar.assert_called_once()
    ctx["db"].set_avatar_identity.assert_not_called()


@pytest.mark.asyncio
async def test_4750_nonfatal_kept_stamp_failure(crud_env, monkeypatch, tmp_path):
    """The kept stamp is log-and-continue like the default seed it replaces."""
    crud, ctx = crud_env
    tpl = tmp_path / "tpls" / "avtpl"
    tpl.mkdir(parents=True)
    (tpl / "template.yaml").write_text("type: business-assistant\navatar_prompt: a wizard\n")
    (tpl / "avatar.png").write_bytes(_png_bytes())
    monkeypatch.setattr(crud, "_LOCAL_TEMPLATE_ROOTS", (tmp_path / "tpls", tmp_path / "tpls"))
    monkeypatch.setattr(crud.avatar_paths, "AVATAR_DIR", tmp_path / "avatars")
    ctx["db"].set_avatar_identity.side_effect = Exception("boom")

    await crud.create_agent_internal(
        AgentConfig(name="nf-kept", template="local:avtpl"), _user(), None)
    ctx["db"].set_avatar_identity.assert_called_once()
    ctx["docker_utils"].containers_run.assert_awaited()


def _make_reencode_fail(monkeypatch):
    """A header that decodes but a re-encode that raises — the window where the
    destination used to be opened (and truncated to 0 bytes) before the bytes
    to write existed."""
    import utils.image_optimize as image_optimize

    def _boom(data):
        raise OSError("re-encode failed")

    monkeypatch.setattr(image_optimize, "optimize_avatar", _boom)


@pytest.mark.asyncio
async def test_4750_failed_reencode_leaves_no_empty_local_avatar(crud_env, monkeypatch, tmp_path):
    """#4750 (2b): a re-encode failure must not leave a 0-byte `{name}.webp`
    behind — the file is written only after `optimize_avatar` returned."""
    crud, ctx = crud_env
    tpl = tmp_path / "tpls" / "avtpl"
    tpl.mkdir(parents=True)
    (tpl / "template.yaml").write_text("type: business-assistant\navatar_prompt: a wizard\n")
    (tpl / "avatar.png").write_bytes(_png_bytes())
    monkeypatch.setattr(crud, "_LOCAL_TEMPLATE_ROOTS", (tmp_path / "tpls", tmp_path / "tpls"))
    monkeypatch.setattr(crud.avatar_paths, "AVATAR_DIR", tmp_path / "avatars")
    _make_reencode_fail(monkeypatch)

    await crud.create_agent_internal(
        AgentConfig(name="empty-av", template="local:avtpl"), _user(), None)

    assert not (tmp_path / "avatars" / "empty-av.webp").exists()
    ctx["db"].set_default_avatar.assert_called_once()
    ctx["db"].set_avatar_identity.assert_not_called()
    ctx["docker_utils"].containers_run.assert_awaited()


@pytest.mark.asyncio
async def test_2693_corrupt_bundled_avatar_keeps_prompt_seed(crud_env, monkeypatch, tmp_path):
    crud, ctx = crud_env
    tpl = tmp_path / "tpls" / "avtpl"
    tpl.mkdir(parents=True)
    (tpl / "template.yaml").write_text("type: business-assistant\navatar_prompt: a wizard\n")
    (tpl / "avatar.webp").write_bytes(b"not an image")
    monkeypatch.setattr(crud, "_LOCAL_TEMPLATE_ROOTS", (tmp_path / "tpls", tmp_path / "tpls"))
    monkeypatch.setattr(crud.avatar_paths, "AVATAR_DIR", tmp_path / "avatars")

    await crud.create_agent_internal(
        AgentConfig(name="bad-av", template="local:avtpl"), _user(), None)

    assert not (tmp_path / "avatars" / "bad-av.webp").exists()
    ctx["db"].set_default_avatar.assert_called_once()
    ctx["db"].set_avatar_identity.assert_not_called()
    ctx["docker_utils"].containers_run.assert_awaited()


async def _create_github_with_bundled_avatar(crud, ctx, monkeypatch, tmp_path, name,
                                             metadata, avatar_bytes):
    """#4570: drive a `github:` create whose repo ships `avatar.png`. The fetch
    is the only network edge stubbed; the install and the DB stamp are real crud."""
    _patch_repo_validation(monkeypatch, crud)
    ctx["template_service"].fetch_template_metadata_result_for_create.return_value = (
        metadata, None)

    def _fake_fetch(repo, pat, ref, filename, max_bytes):
        return avatar_bytes if filename == "avatar.png" else None

    monkeypatch.setattr(crud, "_fetch_github_file_bytes", _fake_fetch)
    monkeypatch.setattr(crud.avatar_paths, "AVATAR_DIR", tmp_path / "avatars")
    await crud.create_agent_internal(
        _github_config(name, template="github:someowner/somerepo@v1.2.0"), _user(), None)


@pytest.mark.asyncio
async def test_4570_github_bundled_avatar_is_stamped_as_kept(crud_env, monkeypatch, tmp_path):
    """#4570: the bundled file was installed but nothing pointed at it, so
    `avatar_url` stayed null and every surface showed initials. The install must
    be followed by a stamp seeded with the template's own `avatar_prompt` —
    #4750: a KEPT stamp (is_default_avatar=0), the same one a `local:` shipped
    image gets, so Generate Default Avatars leaves it alone."""
    crud, ctx = crud_env
    await _create_github_with_bundled_avatar(
        crud, ctx, monkeypatch, tmp_path, "gh-av", {"avatar_prompt": "a small owl"}, _png_bytes())

    installed = (tmp_path / "avatars" / "gh-av.webp").read_bytes()
    assert installed[:4] == b"RIFF" and installed[8:12] == b"WEBP"
    ctx["db"].set_avatar_identity.assert_called_once()
    assert ctx["db"].set_avatar_identity.call_args.args[:2] == ("gh-av", "a small owl")
    ctx["db"].set_default_avatar.assert_not_called()


@pytest.mark.asyncio
async def test_4570_github_bundled_avatar_without_prompt_still_stamped(crud_env, monkeypatch, tmp_path):
    """A template may ship the file without an `avatar_prompt`. `get_avatar_identity`
    drops a row whose prompt is empty, so the stamp needs a non-empty prompt or
    `avatar_url` stays null all the same."""
    crud, ctx = crud_env
    await _create_github_with_bundled_avatar(
        crud, ctx, monkeypatch, tmp_path, "gh-noprompt", {}, _png_bytes())

    assert (tmp_path / "avatars" / "gh-noprompt.webp").exists()
    ctx["db"].set_avatar_identity.assert_called_once()
    ctx["db"].set_default_avatar.assert_not_called()
    name, prompt = ctx["db"].set_avatar_identity.call_args.args[:2]
    assert name == "gh-noprompt"
    assert isinstance(prompt, str) and prompt.strip()


@pytest.mark.asyncio
async def test_4570_failed_github_avatar_install_is_not_stamped(crud_env, monkeypatch, tmp_path):
    """No file, no stamp: a URL pointing at an avatar that was never written would
    break the image on every surface instead of falling back to initials."""
    crud, ctx = crud_env
    await _create_github_with_bundled_avatar(
        crud, ctx, monkeypatch, tmp_path, "gh-badav", {"avatar_prompt": "a small owl"},
        b"not an image")

    assert not (tmp_path / "avatars" / "gh-badav.webp").exists()
    ctx["db"].set_default_avatar.assert_not_called()
    ctx["db"].set_avatar_identity.assert_not_called()
    ctx["docker_utils"].containers_run.assert_awaited()


@pytest.mark.asyncio
async def test_4750_failed_reencode_leaves_no_empty_github_avatar(crud_env, monkeypatch, tmp_path):
    """#4750 (2b): the `github:` installer had the same open-before-encode
    order; a re-encode failure leaves no file and no stamp."""
    crud, ctx = crud_env
    _make_reencode_fail(monkeypatch)
    await _create_github_with_bundled_avatar(
        crud, ctx, monkeypatch, tmp_path, "gh-empty", {"avatar_prompt": "a small owl"},
        _png_bytes())

    assert not (tmp_path / "avatars" / "gh-empty.webp").exists()
    ctx["db"].set_avatar_identity.assert_not_called()
    ctx["db"].set_default_avatar.assert_not_called()


@pytest.mark.asyncio
async def test_4750_refused_github_avatar_path_is_not_stamped(crud_env, monkeypatch, tmp_path):
    """#4750 (review I2): when the avatar store's path barrier refuses the
    destination, `_install_bundled_avatar_bytes` writes nothing and says so, and
    the `github:` caller leaves the row unstamped. A kept stamp there would hand
    the Workspace card a URL to a file that was never written."""
    crud, ctx = crud_env
    monkeypatch.setattr(crud.avatar_paths, "avatar_path_or_none", lambda name, ext: None)
    await _create_github_with_bundled_avatar(
        crud, ctx, monkeypatch, tmp_path, "gh-refused", {"avatar_prompt": "a small owl"},
        _png_bytes())

    assert not (tmp_path / "avatars" / "gh-refused.webp").exists()
    ctx["db"].set_avatar_identity.assert_not_called()
    ctx["db"].set_default_avatar.assert_not_called()
    ctx["docker_utils"].containers_run.assert_awaited()


def test_4750_github_installer_reports_whether_it_wrote(monkeypatch, tmp_path):
    """The `github:` installer answers like its `local:` twin: True only when
    the file is on disk, False when the path barrier refused it."""
    crud, ctx = _load_crud(monkeypatch, docker_available=True)
    try:
        monkeypatch.setattr(crud.avatar_paths, "AVATAR_DIR", tmp_path / "avatars")
        assert crud._install_bundled_avatar_bytes("gh-ok", _png_bytes()) is True
        assert (tmp_path / "avatars" / "gh-ok.webp").exists()
        monkeypatch.setattr(crud.avatar_paths, "avatar_path_or_none", lambda name, ext: None)
        assert crud._install_bundled_avatar_bytes("gh-no", _png_bytes()) is False
        assert not (tmp_path / "avatars" / "gh-no.webp").exists()
    finally:
        ctx["patcher"].stop()


@pytest.mark.asyncio
async def test_4609_shipped_avatar_reaches_the_workspace_card(monkeypatch, tmp_path):
    """#4609 end to end: a template that ships an image, created through
    `create_agent_internal`, shows that image on the Workspace card.

    Nothing here picks the avatar writer. The harness's `db` is a mock, so its
    two avatar writers are bound to the REAL facade over a tmp sqlite; crud's
    own choice between them lands in a real `agent_ownership` row, and the real
    portal roster reads it back. Before #4750 crud chose `set_default_avatar`
    (is_default_avatar=1) and the card stayed an initials tile."""
    import db.connection as conn_mod
    from sqlalchemy import insert
    from db.engine import get_engine
    from db.tables import metadata as m, agent_sharing, agent_ownership, users, system_settings
    from database import db as real_db
    from client_portal import service as portal

    db_file = tmp_path / "trinity-4609.db"
    monkeypatch.setenv("TRINITY_DB_PATH", str(db_file))
    monkeypatch.setattr(conn_mod, "DB_PATH", str(db_file))
    m.create_all(get_engine(), tables=[agent_sharing, agent_ownership, users, system_settings])
    with get_engine().begin() as conn:
        conn.execute(insert(users).values(id=1, username="alice", role="creator",
                     email="alice@example.com", created_at="t", updated_at="t"))
        # The ownership row `register_agent_owner` writes in production (mocked here).
        conn.execute(insert(agent_ownership).values(
            agent_name="shipped-e2e", owner_id=1, created_at="t", is_system=0))
        conn.execute(insert(agent_sharing).values(
            agent_name="shipped-e2e", shared_with_email="bob@example.com", shared_by_id=1,
            created_at="2026-07-05T00:00:00Z"))

    crud, ctx = _load_crud(monkeypatch, docker_available=True)
    try:
        ctx["db"].set_avatar_identity.side_effect = real_db.set_avatar_identity
        ctx["db"].set_default_avatar.side_effect = real_db.set_default_avatar
        tpl = tmp_path / "tpls" / "avtpl"
        tpl.mkdir(parents=True)
        (tpl / "template.yaml").write_text("type: business-assistant\navatar_prompt: a wizard\n")
        (tpl / "avatar.png").write_bytes(_png_bytes())
        monkeypatch.setattr(crud, "_LOCAL_TEMPLATE_ROOTS", (tmp_path / "tpls", tmp_path / "tpls"))
        monkeypatch.setattr(crud.avatar_paths, "AVATAR_DIR", tmp_path / "avatars")
        await crud.create_agent_internal(
            AgentConfig(name="shipped-e2e", template="local:avtpl"), _user(), None)
    finally:
        ctx["patcher"].stop()

    assert (tmp_path / "avatars" / "shipped-e2e.webp").exists()

    async def _ready(names):
        return {n: "ready" for n in names}

    async def _one(name):
        return "ready"

    monkeypatch.setattr(portal, "_availability_map", _ready)
    monkeypatch.setattr(portal, "_agent_availability", _one)
    roster = await portal.get_roster("bob@example.com")
    card = {c.name: c for c in roster.agents}["shipped-e2e"]
    assert card.avatar_url is not None, "shipped image shown as initials (#4609)"
    assert card.avatar_url.startswith("/api/agents/shipped-e2e/avatar?v=")


def test_2693_first_run_fleet_ships_bundled_avatars():
    """AC4: every agent in the bundled first-run manifest carries both a bundled
    image and the `avatar_prompt` that makes it installable + regenerable."""
    import yaml
    from PIL import Image
    repo = Path(__file__).resolve().parents[2]
    manifest = yaml.safe_load((repo / "config/manifests/default-system.yaml").read_text())
    for spec in manifest["agents"].values():
        tpl = repo / "config/agent-templates" / spec["template"].removeprefix("local:")
        assert yaml.safe_load((tpl / "template.yaml").read_text()).get("avatar_prompt"), tpl
        image = tpl / "avatar.webp"
        assert image.stat().st_size <= 2 * 1024 * 1024, tpl
        Image.open(image).verify()


# ===========================================================================
# Cases 15-18 — rollback matrix (inject failure AFTER a successful container)
# ===========================================================================


def _fail_after_container(monkeypatch, crud):
    """Raise right after containers_run succeeds (inside the try-block), so the
    'container not removed' assertions aren't vacuous."""
    monkeypatch.setattr(
        crud, "get_agent_status_from_container",
        MagicMock(side_effect=RuntimeError("post-container boom")))


@pytest.mark.asyncio
async def test_case15_local_rollback_mcp_key_only(crud_env, monkeypatch):
    crud, ctx = crud_env
    container_mock = MagicMock()
    # Mutate the existing AsyncMock in place (crud bound `containers_run` as a
    # name at import) so crud actually returns THIS container mock.
    ctx["docker_utils"].containers_run.return_value = container_mock
    _fail_after_container(monkeypatch, crud)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(_local_config("rb-local"), _user(), None)
    assert exc.value.status_code == 500
    ctx["db"].delete_agent_mcp_api_key.assert_called_once_with("rb-local")
    ctx["db"].delete_git_config.assert_not_called()      # no git handle (local)
    ctx["ephemeral"].release_ephemeral_slot.assert_not_called()
    # ent#313: the container is now removed inline. This assertion used to read
    # `remove.assert_not_called()` with the comment "left for the cleanup
    # watchdog (PRESERVED)" — characterizing the leak, because no watchdog
    # covers a non-ephemeral orphan. `container_remove(force=True)` reaches
    # `.remove(force=True)`; the graceful stop is deliberately skipped (nothing
    # is running yet to shut down cleanly).
    ctx["docker_utils"].container_remove.assert_awaited_once_with(
        container_mock, force=True)
    ctx["runtime_state"].clear_agent_runtime_state.assert_awaited_once_with("rb-local")
    container_mock.stop.assert_not_called()  # nothing running yet to stop gracefully


@pytest.mark.asyncio
async def test_case16_github_rollback_gitconfig_and_mcp_key(crud_env, monkeypatch):
    crud, ctx = crud_env
    _script_github_template(ctx)
    _patch_repo_validation(monkeypatch, crud)
    _fail_after_container(monkeypatch, crud)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(_github_config("rb-gh"), _user(), None)
    assert exc.value.status_code == 500
    ctx["db"].delete_git_config.assert_called_once_with("rb-gh")
    ctx["db"].delete_agent_mcp_api_key.assert_called_once_with("rb-gh")
    ctx["ephemeral"].release_ephemeral_slot.assert_not_called()


@pytest.mark.asyncio
async def test_case17_ephemeral_rollback_slot_and_mcp_key(crud_env, monkeypatch):
    crud, ctx = crud_env
    _entitle(monkeypatch, crud)
    _fail_after_container(monkeypatch, crud)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(
            AgentConfig(name="rb-ghost", ephemeral={"max_executions": 3}),
            _user(), None)
    assert exc.value.status_code == 500
    ctx["ephemeral"].release_ephemeral_slot.assert_called_once_with(7)
    ctx["db"].delete_agent_mcp_api_key.assert_called_once()
    ctx["db"].delete_git_config.assert_not_called()      # no git handle


@pytest.mark.asyncio
async def test_case18_gitconfig_not_rolled_back_without_instance_id(
        crud_env, monkeypatch):
    """Pins the `and git_instance_id` half of the except guard: repo set but
    the instance-id handle stayed None ⇒ delete_git_config is NOT called."""
    crud, ctx = crud_env
    _script_github_template(ctx)
    _patch_repo_validation(monkeypatch, crud)
    ctx["git_service"].reserve_and_generate_instance_id = AsyncMock(
        return_value=(None, "main"))  # repo bound, but no instance id
    _fail_after_container(monkeypatch, crud)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(_github_config("rb-noiid"), _user(), None)
    assert exc.value.status_code == 500
    ctx["db"].delete_git_config.assert_not_called()
    ctx["db"].delete_agent_mcp_api_key.assert_called_once_with("rb-noiid")


# ===========================================================================
# Case 19 — MCP-key leak on ephemeral 429
# PINS A KNOWN LEAK (not desired) — follow-up not yet filed (see report).
# The 429 raises BEFORE the docker try-block, so the MCP key minted at line
# 836 is never rolled back. This test asserts the leak PERSISTS so a future
# fixer knows the assertion is intentional-until-then, not wrong.
# ===========================================================================


@pytest.mark.asyncio
async def test_case19_ephemeral_429_leaks_mcp_key(crud_env, monkeypatch):
    crud, ctx = crud_env
    _entitle(monkeypatch, crud)
    monkeypatch.setattr(
        crud.ephemeral_service, "try_reserve_ephemeral_slot",
        MagicMock(return_value=False))
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(
            AgentConfig(name="leak-ghost", ephemeral={"max_executions": 3}),
            _user(), None)
    assert exc.value.status_code == 429
    assert exc.value.detail["code"] == "ephemeral_quota_exceeded"
    ctx["db"].create_agent_mcp_api_key.assert_called_once()      # minted...
    ctx["db"].delete_agent_mcp_api_key.assert_not_called()        # ...never freed


# ===========================================================================
# Case 20 — docker-unavailable else-branch leak
# PINS A KNOWN LEAK (not desired) — follow-up not yet filed (see report).
# The else-branch (docker down) releases ONLY the ephemeral slot; the MCP key
# AND the git-config reservation (both minted before `if docker_client`) leak.
# ===========================================================================


@pytest.mark.asyncio
async def test_case20_no_docker_else_leaks_mcp_key_and_gitconfig(
        crud_env_no_docker, monkeypatch):
    crud, ctx = crud_env_no_docker
    _entitle(monkeypatch, crud)
    _script_github_template(ctx)            # ⇒ git_instance_id is reserved
    _patch_repo_validation(monkeypatch, crud)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(
            _github_config("leak-nodocker", ephemeral={"max_executions": 3}),
            _user(), None)
    assert exc.value.status_code == 503
    ctx["ephemeral"].release_ephemeral_slot.assert_called_once_with(7)
    ctx["db"].delete_agent_mcp_api_key.assert_not_called()   # leaked (preserved)
    ctx["db"].delete_git_config.assert_not_called()          # leaked (preserved)


# ===========================================================================
# Case 21 — fork destination race (inline rollback of the losing agent)
# ===========================================================================


@pytest.mark.asyncio
async def test_case21_fork_destination_race_loser_rolls_back(crud_env, monkeypatch):
    crud, ctx = crud_env
    _script_github_template(ctx)
    _patch_repo_validation(monkeypatch, crud)
    from services.agent_service.fork_to_own import ForkToOwnResult
    monkeypatch.setattr(
        crud, "fork_template_to_own_repo",
        AsyncMock(return_value=ForkToOwnResult("alice/brain", "main", False)))
    # Pre-check sees an empty binding; the post-reservation re-check sees a rival
    # whose name sorts before "z-loser" ⇒ the loser rolls back inline.
    ctx["db"].get_git_config_agent_names_for_repo.side_effect = [
        [], ["a-rival", "z-loser"]]
    cfg = _github_config(
        "z-loser",
        fork_to_own={"destination_repo": "alice/brain",
                     "github_pat": "ghp_userpat", "private": True})
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(cfg, _user(), None)
    assert exc.value.status_code == 409
    assert exc.value.detail["code"] == "FORK_DESTINATION_IN_USE"
    ctx["db"].delete_git_config.assert_called_once_with("z-loser")
    ctx["docker_utils"].containers_run.assert_not_awaited()


# ===========================================================================
# Case 22 — #2215: a raising allocator lands INSIDE the rollback fence
# ===========================================================================


@pytest.mark.asyncio
async def test_case22_allocator_raise_rolls_back_gitconfig_and_mcp_key(
        crud_env, monkeypatch):
    """#2215 made `get_next_available_port` fail LOUD on a Docker listing fault
    (it used to degrade to the empty set and hand out 2222). A raise there must
    reach the same rollback as any other in-try failure: `_resolve_template`
    has already written the `agent_git_config` reservation, and a stranded row
    makes every later create of that name fail `agent_git_config already
    exists` (Cornelius's next-boot retry included — a permanent seed failure
    by a new route). Pinned so the allocation call cannot drift back out of
    the docker try-block."""
    crud, ctx = crud_env
    _script_github_template(ctx)
    _patch_repo_validation(monkeypatch, crud)
    monkeypatch.setattr(
        crud, "get_next_available_port",
        MagicMock(side_effect=RuntimeError(
            "cannot allocate a port: Docker listing failed (read timed out)")))
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        await crud.create_agent_internal(_github_config("rb-alloc"), _user(), None)
    assert exc.value.status_code == 500
    ctx["db"].delete_git_config.assert_called_once_with("rb-alloc")
    ctx["db"].delete_agent_mcp_api_key.assert_called_once_with("rb-alloc")
    ctx["docker_utils"].containers_run.assert_not_awaited()


# ===========================================================================
# trinity-enterprise#705 — an agent created AS an agent owns its repository
# ===========================================================================
# The default (`kind` unset = "agent") takes a working branch + auto-sync +
# freeze-on-failure, but ONLY when the push probe says the token can push to
# that repo. Every other case stays pull-only with a stated reason — a template
# someone else owns must never receive an agent's branches (ent#162 class).

def _own_token(monkeypatch, crud, pat="user-pat"):
    """The creator's own PAT (tier per_user) — the only kind, with per_agent,
    that can earn the working-branch default. The harness default is the
    platform-wide token (tier global), which never does."""
    monkeypatch.setattr(crud, "resolve_github_pat", MagicMock(return_value=(pat, "per_user")))


async def _create_default(crud, ctx, monkeypatch, name, **kw):
    _script_github_template(ctx)
    _patch_repo_validation(monkeypatch, crud)
    return await crud.create_agent_internal(_github_config(name, **kw), _user(), None)


# The creator's OWN repository: a dynamic `github:alice/brain` (not the
# catalog) and a token that GitHub says is alice's.
_OWN_REPO = "alice/brain"


async def _create_own_repo(crud, ctx, monkeypatch, name, login=("valid", "alice"), **kw):
    # #3545: the production shape — the resolver builds a template for a repo
    # in no catalog, and the catalog predicate says so.
    ctx["template_service"].get_github_template.return_value = {
        "github_repo": _OWN_REPO,
        "resources": {"cpu": "2", "memory": "4g"},
        "mcp_servers": [],
        "fork_to_own": None,
    }
    ctx["template_service"].is_catalog_github_template.return_value = False
    _patch_repo_validation(monkeypatch, crud, login=login)
    return await crud.create_agent_internal(
        _github_config(name, template=f"github:{_OWN_REPO}", **kw), _user(), None)


@pytest.mark.asyncio
async def test_ent705_agent_default_on_the_creators_own_repo_gets_the_trio(crud_env, monkeypatch):
    crud, ctx = crud_env
    _own_token(monkeypatch, crud)
    result = await _create_own_repo(crud, ctx, monkeypatch, "gc-agent")

    env = _agent_run_kwargs(ctx)["environment"]
    assert "GIT_SOURCE_MODE" not in env
    assert env["GIT_WORKING_BRANCH"] == "main"  # the harness's reserved branch
    assert env["GIT_SYNC_AUTO"] == "true"
    ctx["db"].set_git_auto_sync_enabled.assert_called_once_with("gc-agent", True)
    # a PAT-tier create does not mark its row as created through the app
    reserve = ctx["git_service"].reserve_and_generate_instance_id.call_args
    assert "via_token_provider" not in reserve.kwargs
    ctx["db"].set_freeze_schedules_if_sync_failing.assert_called_once_with("gc-agent", True)
    # probed once — the default's probe stands in for validation's
    ctx["git_service"].probe_push_access.assert_awaited_once_with(_OWN_REPO, "user-pat")
    assert result.git_mode["source_mode"] is False
    assert result.git_mode["kind"] == "agent"
    assert "working branch" in result.git_mode["reason"]


@pytest.mark.asyncio
async def test_3545_catalog_membership_is_asked_about_the_bare_repo(crud_env, monkeypatch):
    """Not the `github:`-prefixed id, and not the `@branch` suffix: either
    would read every catalog repo as unlisted."""
    crud, ctx = crud_env
    _own_token(monkeypatch, crud)
    ctx["template_service"].get_github_template.return_value = {
        "github_repo": _OWN_REPO, "resources": {}, "mcp_servers": [], "fork_to_own": None,
    }
    _patch_repo_validation(monkeypatch, crud, login=("valid", "alice"))
    await crud.create_agent_internal(
        _github_config("gc-bare", template=f"github:{_OWN_REPO}@dev"), _user(), None)

    ctx["template_service"].is_catalog_github_template.assert_called_once_with(_OWN_REPO)


@pytest.mark.asyncio
async def test_ent705_repo_owner_matches_the_token_login_case_insensitively(crud_env, monkeypatch):
    crud, ctx = crud_env
    _own_token(monkeypatch, crud)
    result = await _create_own_repo(crud, ctx, monkeypatch, "gc-case", login=("valid", "Alice"))

    assert result.git_mode["source_mode"] is False


@pytest.mark.asyncio
async def test_ent705_a_shared_catalog_template_stays_pull_only_even_when_pushable(
        crud_env, monkeypatch):
    """PR #3020 review — a creator's own token that CAN push (a classic `repo`
    PAT, an org-wide fine-grained token) is still not ownership. Creating from
    the org's shared public template must not put a `trinity/<agent>/<id>`
    branch on it and auto-push the workspace there (the ent#162 class). A
    catalog template is shared by definition, so it never qualifies."""
    crud, ctx = crud_env
    _own_token(monkeypatch, crud)
    ctx["git_service"].probe_push_access = AsyncMock(return_value=("ok", ""))
    result = await _create_default(crud, ctx, monkeypatch, "gc-catalog")

    env = _agent_run_kwargs(ctx)["environment"]
    assert env["GIT_SOURCE_MODE"] == "true"
    assert "GIT_SYNC_AUTO" not in env
    ctx["git_service"].probe_push_access.assert_not_awaited()
    ctx["db"].set_git_auto_sync_enabled.assert_not_called()
    ctx["db"].set_freeze_schedules_if_sync_failing.assert_not_called()
    assert result.git_mode["source_mode"] is True
    assert "shared" in result.git_mode["reason"]
    assert "Fork it" in result.git_mode["reason"]


@pytest.mark.asyncio
async def test_ent705_a_repo_someone_else_owns_stays_pull_only_even_when_pushable(
        crud_env, monkeypatch):
    """The same shared repo named directly (not via the catalog): the token's
    login is not the repo's owner, so no working branch — whatever the probe
    would say."""
    crud, ctx = crud_env
    _own_token(monkeypatch, crud)
    ctx["git_service"].probe_push_access = AsyncMock(return_value=("ok", ""))
    _script_github_template(ctx)
    ctx["template_service"].get_github_template.return_value["github_repo"] = "Abilityai/cornelius"
    ctx["template_service"].is_catalog_github_template.return_value = False
    _patch_repo_validation(monkeypatch, crud, login=("valid", "alice"))
    result = await crud.create_agent_internal(
        _github_config("gc-org", template="github:Abilityai/cornelius"), _user(), None)

    assert _agent_run_kwargs(ctx)["environment"]["GIT_SOURCE_MODE"] == "true"
    ctx["git_service"].probe_push_access.assert_not_awaited()
    ctx["db"].set_git_auto_sync_enabled.assert_not_called()
    assert result.git_mode["source_mode"] is True
    assert "owned by Abilityai" in result.git_mode["reason"]
    assert "alice" in result.git_mode["reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("login", [("invalid", None), ("unreachable", None), ("valid", None)])
async def test_ent705_an_unknown_token_login_stays_pull_only(crud_env, monkeypatch, login):
    crud, ctx = crud_env
    _own_token(monkeypatch, crud)
    result = await _create_own_repo(crud, ctx, monkeypatch, "gc-who", login=login)

    assert _agent_run_kwargs(ctx)["environment"]["GIT_SOURCE_MODE"] == "true"
    ctx["git_service"].probe_push_access.assert_not_awaited()
    assert result.git_mode["reason"] == (
        "could not confirm the repository is yours: pull-only")


@pytest.mark.asyncio
async def test_ent705_agent_default_without_push_access_stays_pull_only(crud_env, monkeypatch):
    """The creator's own repo but a token that cannot write it: no 400, no
    branches pushed — pull-only, and the response says why and what to do."""
    crud, ctx = crud_env
    _own_token(monkeypatch, crud)
    ctx["git_service"].probe_push_access = AsyncMock(
        return_value=("denied", "remote: Write access to repository not granted."))
    result = await _create_own_repo(crud, ctx, monkeypatch, "gc-readonly")

    env = _agent_run_kwargs(ctx)["environment"]
    assert env["GIT_SOURCE_MODE"] == "true"
    assert "GIT_SYNC_AUTO" not in env
    ctx["db"].set_git_auto_sync_enabled.assert_not_called()
    ctx["db"].set_freeze_schedules_if_sync_failing.assert_not_called()
    assert result.git_mode["source_mode"] is True
    assert f"cannot push to {_OWN_REPO}" in result.git_mode["reason"]


@pytest.mark.asyncio
async def test_ent705_the_platform_token_never_earns_a_working_branch(crud_env, monkeypatch):
    """PR #3020 ruling — being able to push is not owning the repo.

    The global PAT is the admin's credential for the whole install. Where it
    can write a shared template repo, granting on the probe alone pushed every
    creator's agent to a branch on that repo (the ent#162 class). With only
    that token the default is pull-only, and the probe is never even asked.
    """
    crud, ctx = crud_env
    # harness default: resolve_github_pat -> ("platform-pat", "global"); the
    # probe would say yes
    ctx["git_service"].probe_push_access = AsyncMock(return_value=("ok", ""))
    result = await _create_default(crud, ctx, monkeypatch, "gc-shared")

    env = _agent_run_kwargs(ctx)["environment"]
    assert env["GIT_SOURCE_MODE"] == "true"
    assert "GIT_SYNC_AUTO" not in env
    ctx["git_service"].probe_push_access.assert_not_awaited()
    ctx["db"].set_git_auto_sync_enabled.assert_not_called()
    ctx["db"].set_freeze_schedules_if_sync_failing.assert_not_called()
    assert result.git_mode["source_mode"] is True
    assert "platform-wide GitHub token" in result.git_mode["reason"]
    assert "your own GitHub token" in result.git_mode["reason"]


@pytest.mark.asyncio
async def test_ent705_an_agents_own_token_earns_it_like_the_creators(crud_env, monkeypatch):
    """No create path resolves the `per_agent` tier today (the resolver is
    called without an agent name); the helper accepts it for future callers."""
    crud, ctx = crud_env
    _patch_repo_validation(monkeypatch, crud, login=("valid", "alice"))
    config = _github_config("gc-own")
    decision = await crud._apply_agent_kind_default(
        config, _OWN_REPO, "agent-pat", None, github_pat_tier="per_agent")

    assert config.source_mode is False and decision["push_verified"] is True
    ctx["git_service"].probe_push_access.assert_awaited_once_with(_OWN_REPO, "agent-pat")


@pytest.mark.asyncio
async def test_ent705_unverifiable_push_access_stays_pull_only(crud_env, monkeypatch):
    crud, ctx = crud_env
    _own_token(monkeypatch, crud)
    ctx["git_service"].probe_push_access = AsyncMock(return_value=("transient", "timed out"))
    result = await _create_own_repo(crud, ctx, monkeypatch, "gc-flaky")

    assert _agent_run_kwargs(ctx)["environment"]["GIT_SOURCE_MODE"] == "true"
    assert result.git_mode["reason"] == "push access could not be verified: pull-only"


@pytest.mark.asyncio
@pytest.mark.parametrize("kw, reason", [
    ({"kind": "deployment"}, "a deployment of a codebase: pull-only"),
    ({"source_mode": True}, "source_mode set explicitly"),
])
async def test_ent705_deployment_and_explicit_source_mode_are_never_probed(
        crud_env, monkeypatch, kw, reason):
    crud, ctx = crud_env
    result = await _create_default(crud, ctx, monkeypatch, "gc-deploy", **kw)

    assert _agent_run_kwargs(ctx)["environment"]["GIT_SOURCE_MODE"] == "true"
    ctx["git_service"].probe_push_access.assert_not_awaited()
    ctx["db"].set_freeze_schedules_if_sync_failing.assert_not_called()
    assert result.git_mode["reason"] == reason


@pytest.mark.asyncio
async def test_ent705_explicit_working_branch_still_refuses_a_read_only_token(
        crud_env, monkeypatch):
    """An EXPLICIT source_mode=false is a request, not a default: #2107's 400 stands."""
    from fastapi import HTTPException

    crud, ctx = crud_env
    ctx["git_service"].probe_push_access = AsyncMock(
        return_value=("denied", "remote: Write access to repository not granted."))
    with pytest.raises(HTTPException) as exc:
        await _create_default(crud, ctx, monkeypatch, "gc-explicit", source_mode=False)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_ent705_tokenless_agent_default_is_pull_only_not_a_400(crud_env, monkeypatch):
    """Before #705 a tokenless create was admitted because the default was source
    mode; the agent default must not turn that into ent#123's 400."""
    crud, ctx = crud_env
    # crud binds the resolver at import, so patch it where crud looks it up
    monkeypatch.setattr(crud, "resolve_github_pat", MagicMock(return_value=("", "none")))
    # the tokenless path validates over the anonymous git transport (ent#123)
    ctx["git_service"].probe_anonymous_repo_access = AsyncMock(return_value="ok")
    ctx["git_service"].check_remote_branch_exists = AsyncMock(return_value=True)
    result = await _create_default(crud, ctx, monkeypatch, "gc-anon")

    assert _agent_run_kwargs(ctx)["environment"]["GIT_SOURCE_MODE"] == "true"
    ctx["git_service"].probe_push_access.assert_not_awaited()
    assert result.git_mode["reason"] == "no GitHub token: pull-only"



@pytest.mark.asyncio
async def test_ent705_an_ephemeral_ghost_never_takes_a_working_branch(crud_env):
    from models import EphemeralConfig

    crud, ctx = crud_env
    config = _github_config("gc-ghost", ephemeral=EphemeralConfig(max_executions=3))
    decision = await crud._apply_agent_kind_default(
        config, "Abilityai/cornelius", "platform-pat", None)

    assert config.source_mode is True
    ctx["git_service"].probe_push_access.assert_not_awaited()
    assert decision["reason"] == "ephemeral agents never auto-push (ent#69)"


def test_ent705_cornelius_is_pinned_pull_only():
    """Cornelius is built from a SHARED public upstream: the agent default must
    never give it a working branch there (ent#162)."""
    import ast
    src = (Path(__file__).resolve().parents[2]
           / "src/backend/services/cornelius_agent_service.py").read_text()
    calls = [n for n in ast.walk(ast.parse(src))
             if isinstance(n, ast.Call) and getattr(n.func, "id", None) == "AgentConfig"]
    assert calls, "Cornelius no longer builds an AgentConfig"
    kws = {k.arg: k.value for k in calls[0].keywords}
    assert ast.literal_eval(kws["kind"]) == "deployment"
    assert ast.literal_eval(kws["source_mode"]) is True


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, expected", [(None, "agent"), ("deployment", "deployment")])
async def test_ent705_a_fork_reports_the_kind_that_was_asked_for(crud_env, kind, expected):
    """The decision must name the kind the freeze write reads — a fork asked for
    as a deployment is reported as one, never silently relabelled an agent."""
    crud, ctx = crud_env
    config = _github_config("gc-fork", kind=kind)
    decision = await crud._apply_agent_kind_default(
        config, "alice/brain", "ghp_user", "Abilityai/cornelius")

    assert decision["kind"] == expected
    assert decision["reason"] == "fork-to-own: the agent owns its fork"
    ctx["git_service"].probe_push_access.assert_not_awaited()


@pytest.mark.asyncio
async def test_ent705_a_fork_is_reported_as_a_fork_after_fork_to_own_ran(crud_env):
    """PR #3022 review — `_apply_fork_to_own` ASSIGNS `config.source_mode`, and
    Pydantic v2 adds an assigned field to `model_fields_set`. The explicit-
    `source_mode` branch then fired first and every fork create was reported
    as "source_mode set explicitly"; the fork branch was unreachable."""
    crud, ctx = crud_env
    config = _github_config("gc-fork2")
    config.source_mode = True  # exactly what _apply_fork_to_own does
    assert "source_mode" in config.model_fields_set  # the trap
    decision = await crud._apply_agent_kind_default(
        config, "alice/brain", "ghp_user", "Abilityai/cornelius")

    assert decision["reason"] == "fork-to-own: the agent owns its fork"
    ctx["git_service"].probe_push_access.assert_not_awaited()


# ===========================================================================
# trinity-enterprise#703 — the container pulls origin on its own
# ===========================================================================

@pytest.mark.asyncio
@pytest.mark.parametrize("kw", [{}, {"kind": "deployment"}], ids=["agent", "deployment"])
async def test_ent703_a_github_create_turns_the_pull_cycle_on(crud_env, monkeypatch, kw):
    """Source mode included: a pull-only agent is exactly the one that needs a pull."""
    crud, ctx = crud_env
    await _create_default(crud, ctx, monkeypatch, "gc-pull", **kw)

    assert _agent_run_kwargs(ctx)["environment"]["GIT_SYNC_PULL"] == "true"
    ctx["db"].set_git_pull_sync_enabled.assert_called_once_with("gc-pull", True)


# ===========================================================================
# trinity-enterprise#704 — git_mode says whether the agent PUSHES
# ===========================================================================
# PR #3022 review: the UI read "pull-only" from `source_mode`, but fork-to-own
# is source-mode AND auto-pushes to its own fork. `pushes` is the
# `_git_auto_sync_baked` predicate the container env is baked from.


@pytest.mark.asyncio
async def test_ent704_git_mode_pushes_for_an_agent_on_its_own_repo(crud_env, monkeypatch):
    crud, ctx = crud_env
    _own_token(monkeypatch, crud)
    result = await _create_own_repo(crud, ctx, monkeypatch, "gm-own")
    assert result.git_mode["pushes"] is True


@pytest.mark.asyncio
async def test_ent704_git_mode_does_not_push_when_pull_only(crud_env, monkeypatch):
    crud, ctx = crud_env
    result = await _create_default(crud, ctx, monkeypatch, "gm-pull")
    assert result.git_mode["source_mode"] is True
    assert result.git_mode["pushes"] is False


@pytest.mark.asyncio
async def test_ent704_git_mode_pushes_for_fork_to_own(crud_env, monkeypatch):
    crud, ctx = crud_env
    _script_github_template(ctx, fork_to_own_meta="required")
    _patch_repo_validation(monkeypatch, crud)
    from services.agent_service.fork_to_own import ForkToOwnResult
    monkeypatch.setattr(
        crud, "fork_template_to_own_repo",
        AsyncMock(return_value=ForkToOwnResult("alice/brain", "main", False)))
    cfg = _github_config(
        "gm-fork",
        fork_to_own={"destination_repo": "alice/brain",
                     "github_pat": "ghp_userpat", "private": True})
    result = await crud.create_agent_internal(cfg, _user(), None)

    assert _agent_run_kwargs(ctx)["environment"]["GIT_SYNC_AUTO"] == "true"
    assert result.git_mode["source_mode"] is True
    assert result.git_mode["pushes"] is True
    assert result.git_mode["reason"] == "fork-to-own: the agent owns its fork"


# ===========================================================================
# trinity-enterprise#1279 — a create through the GitHub App, no PAT configured
# ===========================================================================
# AC1: a private template in an installed organization creates with no PAT.
# The installation token reads, validates and probes; the container gets the
# broker flag and no token; nothing is persisted.

_APP_TOKEN = "ghs_1279_create_token"


def _app_install(monkeypatch, crud, ctx, *, permissions=None, error=None, others=(),
                 selection="selected"):
    """Register a provider and route the resolver through it, with no PAT tier."""
    from services import github_token_provider as gtp

    class _P:
        async def token_for_repo(self, repo, perms=None):
            if error:
                raise error
            return gtp.RepoToken(
                _APP_TOKEN, "2026-11-25T12:00:00Z",
                permissions={"contents": "write", "metadata": "read"}
                if permissions is None else permissions,
                repository_selection=selection)

    gtp.register_provider(_P())
    monkeypatch.setattr(crud, "resolve_github_pat", MagicMock(return_value=("", "none")))

    async def _resolve(repo, agent_name=None, owner_id=None, permissions=None):
        if error:
            raise gtp.GithubTokenUnavailable("mint failed")
        return _APP_TOKEN, "app", "2026-11-25T12:00:00Z"

    ctx["settings_service"].resolve_github_token = _resolve
    ctx["db"].get_git_config_agent_names_for_repo = MagicMock(return_value=list(others))
    ctx["git_service"].probe_push_access = AsyncMock(return_value=("ok", ""))
    return gtp


@pytest.fixture
def _clear_provider():
    yield
    from services import github_token_provider as gtp
    gtp.clear_provider()


@pytest.mark.asyncio
async def test_ent1279_a_covered_private_repo_creates_with_no_pat(crud_env, monkeypatch, _clear_provider):
    crud, ctx = crud_env
    _app_install(monkeypatch, crud, ctx)
    result = await _create_own_repo(crud, ctx, monkeypatch, "app-agent")

    env = _agent_run_kwargs(ctx)["environment"]
    assert env["TRINITY_GIT_TOKEN_BROKER"] == "1"
    for key in ("GITHUB_PAT", "GH_TOKEN", "GITHUB_TOKEN"):
        assert key not in env
    assert _APP_TOKEN not in str(env)
    # the installation token read the template and probed the push
    reads = ctx["template_service"].fetch_template_metadata_result_for_create.call_args_list
    assert reads and all(c.kwargs.get("pat") == _APP_TOKEN for c in reads)
    ctx["git_service"].probe_push_access.assert_awaited_once_with(_OWN_REPO, _APP_TOKEN)
    # never persisted as a per-agent PAT
    ctx["db"].set_agent_github_pat.assert_not_called()
    assert result.git_mode["token_tier"] == "app"
    assert result.git_mode["source_mode"] is False
    assert env["GIT_SYNC_AUTO"] == "true"
    # the row is marked as created on the provider's credential
    reserve = ctx["git_service"].reserve_and_generate_instance_id.call_args
    assert reserve.kwargs.get("via_token_provider") is True


@pytest.mark.asyncio
async def test_ent1279_a_read_only_app_creates_a_pull_only_agent(crud_env, monkeypatch, _clear_provider):
    crud, ctx = crud_env
    _app_install(monkeypatch, crud, ctx, permissions={"contents": "read", "metadata": "read"})
    result = await _create_own_repo(crud, ctx, monkeypatch, "app-ro")

    env = _agent_run_kwargs(ctx)["environment"]
    assert env["TRINITY_GIT_TOKEN_BROKER"] == "1"
    assert env["GIT_SOURCE_MODE"] == "true" and "GIT_SYNC_AUTO" not in env
    assert result.git_mode["source_mode"] is True
    assert "Contents: Read and write" in result.git_mode["reason"]
    ctx["git_service"].probe_push_access.assert_not_awaited()


@pytest.mark.asyncio
async def test_ent1279_a_failed_mint_refuses_the_create_before_any_container(
        crud_env, monkeypatch, _clear_provider):
    from fastapi import HTTPException
    from services import github_token_provider as gtp

    crud, ctx = crud_env
    _app_install(monkeypatch, crud, ctx, error=gtp.GithubTokenUnavailable("suspended"))
    with pytest.raises(HTTPException) as raised:
        await _create_own_repo(crud, ctx, monkeypatch, "app-fail")
    assert raised.value.status_code == 503
    assert raised.value.detail["code"] == "GITHUB_APP_TOKEN_UNAVAILABLE"
    assert not any(c.kwargs.get("detach") for c in ctx["docker_utils"].containers_run.call_args_list)


@pytest.mark.asyncio
async def test_ent1279_an_app_on_all_repositories_creates_no_container(
        crud_env, monkeypatch, _clear_provider):
    from fastapi import HTTPException

    crud, ctx = crud_env
    _app_install(monkeypatch, crud, ctx, selection="all")
    with pytest.raises(HTTPException) as raised:
        await _create_own_repo(crud, ctx, monkeypatch, "app-all")
    assert raised.value.status_code == 400
    assert raised.value.detail["code"] == "GITHUB_APP_ALL_REPOSITORIES"
    ctx["template_service"].fetch_template_metadata_result_for_create.assert_not_called()
    assert not any(c.kwargs.get("detach") for c in ctx["docker_utils"].containers_run.call_args_list)


@pytest.mark.asyncio
async def test_ent1279_no_agent_key_refuses_the_create_and_bakes_nothing(
        crud_env, monkeypatch, _clear_provider):
    """Without the agent key the container cannot fetch its token, and baking
    the platform PAT instead would hand a working-branch agent the
    install-wide credential."""
    crud, ctx = crud_env
    _app_install(monkeypatch, crud, ctx)
    monkeypatch.setattr(crud, "_mint_agent_mcp_key", lambda config, user: (None, None))
    with pytest.raises(Exception) as raised:
        await _create_own_repo(crud, ctx, monkeypatch, "app-nokey")
    assert raised.value.status_code == 503
    assert raised.value.detail["code"] == "GITHUB_APP_AGENT_KEY_MISSING"
    ctx["db"].delete_git_config.assert_called()  # the reserved branch is rolled back
    assert not any(c.kwargs.get("detach") for c in ctx["docker_utils"].containers_run.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("others,catalog", [(["someone-else"], False), ([], True)])
async def test_ent1279_an_explicit_working_branch_on_a_shared_repo_is_refused(
        crud_env, monkeypatch, _clear_provider, others, catalog):
    """The app needs no credential from the creator, so `source_mode=false`
    still has to pass the shared-repository checks."""
    from fastapi import HTTPException

    crud, ctx = crud_env
    _app_install(monkeypatch, crud, ctx, others=others)
    # side_effect outranks the return_value `_create_own_repo` sets.
    ctx["template_service"].is_catalog_github_template.side_effect = lambda repo: catalog
    with pytest.raises(HTTPException) as raised:
        await _create_own_repo(crud, ctx, monkeypatch, "app-explicit", source_mode=False)
    assert raised.value.status_code == 400
    assert raised.value.detail["code"] == "GITHUB_APP_SHARED_REPO"
    assert "someone-else" not in raised.value.detail["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize("permissions", [{"contents": "read", "metadata": "read"}, {"metadata": "read"}])
async def test_ent1279_an_explicit_working_branch_needs_the_app_to_write(
        crud_env, monkeypatch, _clear_provider, permissions):
    """An unshared repo the installation can only read: `source_mode=false`
    would give a working branch whose every push fails, so it is refused."""
    from fastapi import HTTPException

    crud, ctx = crud_env
    _app_install(monkeypatch, crud, ctx, permissions=permissions)
    with pytest.raises(HTTPException) as raised:
        await _create_own_repo(crud, ctx, monkeypatch, "app-readonly", source_mode=False)
    assert raised.value.status_code == 400
    assert raised.value.detail["code"] == "GITHUB_APP_NO_WRITE"


@pytest.mark.asyncio
async def test_ent1279_an_explicit_working_branch_on_a_writable_unshared_repo_is_kept(
        crud_env, monkeypatch, _clear_provider):
    crud, ctx = crud_env
    _app_install(monkeypatch, crud, ctx)
    result = await _create_own_repo(crud, ctx, monkeypatch, "app-writable", source_mode=False)
    assert result.git_mode["source_mode"] is False


@pytest.mark.asyncio
async def test_ent1279_a_fork_never_asks_the_app(crud_env, monkeypatch, _clear_provider):
    """Fork-to-own is PAT-only: a failed app lookup must not block it."""
    from services import github_token_provider as gtp
    from services.agent_service.fork_to_own import ForkToOwnResult

    crud, ctx = crud_env
    _app_install(monkeypatch, crud, ctx, error=gtp.GithubTokenUnavailable("suspended"))
    _script_github_template(ctx, fork_to_own_meta="required")
    _patch_repo_validation(monkeypatch, crud)
    monkeypatch.setattr(
        crud, "fork_template_to_own_repo",
        AsyncMock(return_value=ForkToOwnResult("alice/brain", "main", False)))
    cfg = _github_config(
        "app-fork",
        fork_to_own={"destination_repo": "alice/brain",
                     "github_pat": "ghp_userpat", "private": True})
    result = await crud.create_agent_internal(cfg, _user(), None)
    assert result.git_mode["reason"] == "fork-to-own: the agent owns its fork"


# ===========================================================================
# #4387 — template `library_skills:` reach `_materialize_agent_files` only
# through the §21.3.1 `skills.manage` fence. Drives a whole creation so the
# CALL SITE is pinned: handing `tr.declared_library_skills` straight through
# would let an agent key without the grant obtain library skills by creating
# an agent from a template that names them, and the unit tests of the fence
# helper alone would stay green.
# ===========================================================================


_LIBRARY_SKILLS = ["user-research", "survey-setup"]


@pytest.fixture
def library_skills_env(crud_env, monkeypatch, tmp_path):
    crud, ctx = crud_env
    tpl = tmp_path / "libtpl"
    tpl.mkdir()
    (tpl / "template.yaml").write_text(
        "type: business-assistant\nlibrary_skills:\n"
        + "".join(f"  - {n}\n" for n in _LIBRARY_SKILLS)
    )
    monkeypatch.setattr(crud, "_LOCAL_TEMPLATE_ROOTS", (tmp_path, tmp_path))
    # The ent#591 template-source bound is its own suite's subject; held open
    # here so an agent-key creator reaches the library-skills fence.
    monkeypatch.setattr(crud.template_source_policy, "enforce", AsyncMock())

    # The fence reads the grant through `dependencies.db`: point it at this
    # harness's mocked db, whichever db that module was imported against.
    import dependencies
    monkeypatch.setattr(dependencies, "db", ctx["db"])
    ctx["db"].agent_has_capability.return_value = False
    audit = []

    async def _audit(request, user, action, capability, target, **details):
        audit.append({"action": action, "capability": capability,
                      "target": target, **details})
    monkeypatch.setattr(dependencies, "_audit_capability", _audit)

    materialized = []

    async def _spy(*args, **kwargs):
        materialized.append(kwargs)
    monkeypatch.setattr(crud, "_materialize_agent_files", _spy)
    return crud, ctx, audit, materialized


def _agent_key_user(agent="orchestrator"):
    u = _user(agent_name=agent)
    u.mcp_scope = "agent"
    return u


@pytest.mark.asyncio
async def test_4387_a_person_creating_from_the_template_gets_its_library_skills(
    library_skills_env,
):
    crud, ctx, audit, materialized = library_skills_env
    await crud.create_agent_internal(
        AgentConfig(name="lib-person", template="local:libtpl"), _user(), None)

    (kw,) = materialized
    assert kw["declared_library_skills"] == _LIBRARY_SKILLS
    assert kw["library_skills_assigned_by_agent"] is None
    assert audit == []


@pytest.mark.asyncio
async def test_4387_an_agent_key_without_skills_manage_gets_none(library_skills_env):
    crud, ctx, audit, materialized = library_skills_env
    status = await crud.create_agent_internal(
        AgentConfig(name="lib-nogrant", template="local:libtpl"),
        _agent_key_user(), None)

    assert status is not None  # the refusal costs the skills, never the creation
    (kw,) = materialized
    assert kw["declared_library_skills"] == []
    (row,) = audit
    assert row["action"] == "capability_refused"
    assert row["capability"] == "skills.manage"
    assert row["target"] == "lib-nogrant"
    assert row["library_skills"] == _LIBRARY_SKILLS


@pytest.mark.asyncio
async def test_4387_an_agent_key_holding_skills_manage_gets_them_attributed(
    library_skills_env,
):
    crud, ctx, audit, materialized = library_skills_env
    ctx["db"].agent_has_capability.return_value = True
    await crud.create_agent_internal(
        AgentConfig(name="lib-grant", template="local:libtpl"),
        _agent_key_user(), None)

    (kw,) = materialized
    assert kw["declared_library_skills"] == _LIBRARY_SKILLS
    assert kw["library_skills_assigned_by_agent"] == "orchestrator"
    ctx["db"].agent_has_capability.assert_any_call("orchestrator", "skills.manage")
    assert [r["action"] for r in audit] == ["capability_used"]


@pytest.mark.asyncio
@pytest.mark.parametrize("holds_grant", [False, True])
async def test_4387_an_ephemeral_creation_never_runs_the_library_skills_fence(
    library_skills_env, monkeypatch, holds_grant,
):
    """Nothing can be assigned to an ephemeral agent, so an agent key spawning
    one from a template that declares `library_skills` must leave neither a
    `capability_refused` nor a `capability_used` row. The real
    `_permitted_library_skills` and `capability_refusal` are in place — only
    the audit sink is captured — so a row here would mean the fence ran."""
    crud, ctx, audit, materialized = library_skills_env
    _entitle(monkeypatch, crud)
    ctx["db"].get_agent_ephemeral_info.return_value = {"is_ephemeral": False}
    ctx["db"].agent_has_capability.return_value = holds_grant
    config = AgentConfig(
        name="lib-ghost", template="local:libtpl", ephemeral={"max_executions": 3})
    await crud.create_agent_internal(config, _agent_key_user(), None)

    assert config.ephemeral  # the creation really took the ephemeral path
    (kw,) = materialized
    assert kw["declared_library_skills"] == []
    assert audit == []
    assert "skills.manage" not in [
        c.args[1] for c in ctx["db"].agent_has_capability.call_args_list
        if len(c.args) > 1
    ]


# ===========================================================================
# #4890 — instructions given at creation: delivered after the rollback fence,
# and the verdict rides the create answer
# ===========================================================================


@pytest.fixture
def instructions_delivery(crud_env, monkeypatch):
    crud, ctx = crud_env
    sent = []
    verdict = {"written": False, "reason": "agent_not_ready", "detail": "NOT written"}

    async def _deliver(name, text):
        sent.append((name, text))
        return verdict

    monkeypatch.setattr(crud.custom_instructions, "deliver_custom_instructions", _deliver)
    # A real AgentStatus, so the answer's shape is the one a caller receives.
    from datetime import datetime, timezone
    from models import AgentStatus
    monkeypatch.setattr(crud, "get_agent_status_from_container", lambda c: AgentStatus(
        name="briefed", status="running", port=2222,
        created=datetime(2026, 12, 3, tzinfo=timezone.utc), resources={}))
    return crud, ctx, sent, verdict


@pytest.mark.asyncio
async def test_4890_a_create_with_instructions_delivers_them_once_and_says_how_it_went(
    instructions_delivery,
):
    crud, _ctx, sent, verdict = instructions_delivery
    status = await crud.create_agent_internal(
        AgentConfig(name="briefed", custom_instructions="Be brief."), _user(), None)

    assert sent == [("briefed", "Be brief.")]
    # Not delivered is an answer, never a rolled-back creation.
    assert status is not None
    assert status.custom_instructions_delivery == verdict


@pytest.mark.asyncio
async def test_4890_a_create_without_instructions_waits_for_nothing(instructions_delivery):
    crud, _ctx, sent, _verdict = instructions_delivery
    await crud.create_agent_internal(AgentConfig(name="plain"), _user(), None)

    assert sent == []


@pytest.fixture
def ordered_delivery(instructions_delivery, monkeypatch):
    """Records, in order, the instructions delivery and the library-skills
    spawn. `_materialize_agent_files` is spied to report a delivery as owed
    when it was asked to defer it, as the real one does."""
    crud, ctx, sent, verdict = instructions_delivery
    order, materialized = [], []

    async def _materialize(*args, **kwargs):
        materialized.append(kwargs)
        if kwargs.get("defer_library_skill_delivery"):
            return True
        order.append("skills-spawned-inside-materialize")
        return False

    async def _deliver(name, text):
        order.append("instructions")
        return verdict

    monkeypatch.setattr(crud, "_materialize_agent_files", _materialize)
    monkeypatch.setattr(crud.custom_instructions, "deliver_custom_instructions", _deliver)
    monkeypatch.setattr(crud, "_spawn_library_skill_delivery",
                        lambda name: order.append(f"skills:{name}"))
    return crud, order, materialized


@pytest.mark.asyncio
async def test_4890_the_instructions_are_written_before_the_skill_delivery_starts(ordered_delivery):
    """validation z9dvuNP3tut: the library-skills delivery rewrites CLAUDE.md,
    so it starts only once the instructions are in it."""
    crud, order, materialized = ordered_delivery
    await crud.create_agent_internal(
        AgentConfig(name="briefed", custom_instructions="Be brief."), _user(), None)

    (kw,) = materialized
    assert kw["defer_library_skill_delivery"] is True
    assert order == ["instructions", "skills:briefed"]


@pytest.mark.asyncio
async def test_4890_without_instructions_the_skill_delivery_is_not_held_back(ordered_delivery):
    crud, order, materialized = ordered_delivery
    await crud.create_agent_internal(AgentConfig(name="plain"), _user(), None)

    (kw,) = materialized
    assert kw["defer_library_skill_delivery"] is False
    assert order == ["skills-spawned-inside-materialize"]


@pytest.mark.asyncio
async def test_4890_a_create_without_instructions_answers_in_the_old_shape(instructions_delivery):
    """No new key, null or otherwise, on a create that carried no instructions
    (nor on any other AgentStatus payload)."""
    from fastapi.encoders import jsonable_encoder

    crud, _ctx, _sent, verdict = instructions_delivery
    plain = await crud.create_agent_internal(AgentConfig(name="plain"), _user(), None)
    assert "custom_instructions_delivery" not in jsonable_encoder(plain)

    briefed = await crud.create_agent_internal(
        AgentConfig(name="briefed", custom_instructions="Be brief."), _user(), None)
    assert jsonable_encoder(briefed)["custom_instructions_delivery"] == verdict


@pytest.mark.asyncio
@pytest.mark.parametrize("defer", [True, False])
async def test_4890_materialize_defers_the_skill_delivery_only_when_asked(
    crud_env, monkeypatch, defer,
):
    """The real `_materialize_agent_files`: asked to defer, it starts no
    delivery and reports one owed; otherwise it starts it, as before."""
    crud, _ctx = crud_env
    spawned = []
    monkeypatch.setattr(crud, "_assign_declared_library_skills", AsyncMock(return_value=["a"]))
    monkeypatch.setattr(crud, "_spawn_library_skill_delivery", spawned.append)

    owed = await crud._materialize_agent_files(
        AgentConfig(name="lib-agent"), {}, None, None, None, None, "eugene", None, None,
        declared_library_skills=["a"], defer_library_skill_delivery=defer,
    )

    assert owed is defer
    assert spawned == ([] if defer else ["lib-agent"])


# ===========================================================================
# trinity-enterprise#1512 — run limits declared by the template / the caller
# ===========================================================================


def _person(**kw):
    """A real person's session: the MagicMock user reads every identity
    attribute as truthy, which the person predicate rightly refuses."""
    u = _user(**kw)
    u.connector_agent = None
    u.portal_delegate = False
    u.is_event_loopback = False
    u.vouched_source_agent = None
    return u


def _template_root_with(monkeypatch, crud, yaml_text):
    root = Path(tempfile.mkdtemp(prefix="trinity_1512_templates_")).resolve()
    (root / "scout").mkdir()
    (root / "scout" / "template.yaml").write_text(yaml_text)
    monkeypatch.setattr(crud, "_LOCAL_TEMPLATE_ROOTS", (root, root))


def _baked_guardrails(ctx):
    import json as _json
    raw = _agent_run_kwargs(ctx)["environment"].get("AGENT_GUARDRAILS")
    return _json.loads(raw) if raw else None


def _stored_guardrails(ctx):
    calls = ctx["db"].set_guardrails_config.call_args_list
    return calls[-1].args[1] if calls else None


_TEMPLATE_LIMITS = ("type: business-assistant\n"
                    "run_limits:\n  max_turns_task: 500\n  execution_timeout_sec: 7200\n")


@pytest.mark.asyncio
async def test_ent1512_template_run_limits_are_baked_and_stored(crud_env, monkeypatch):
    crud, ctx = crud_env
    _template_root_with(monkeypatch, crud, _TEMPLATE_LIMITS)
    await crud.create_agent_internal(_local_config("rl-tpl"), _person(), None)

    want = {"max_turns_task": 500, "execution_timeout_sec": 7200}
    assert _baked_guardrails(ctx) == want  # the first start runs with them
    stored = _stored_guardrails(ctx)
    assert {k: stored[k] for k in want} == want
    assert stored["run_limits_declared"] == want  # what was declared, for apply


@pytest.mark.asyncio
async def test_ent1512_caller_limits_win_field_by_field(crud_env, monkeypatch):
    crud, ctx = crud_env
    _template_root_with(monkeypatch, crud, _TEMPLATE_LIMITS)
    await crud.create_agent_internal(
        _local_config("rl-over", run_limits={"max_turns_task": 300}), _person(), None)
    assert _baked_guardrails(ctx) == {"max_turns_task": 300, "execution_timeout_sec": 7200}


@pytest.mark.asyncio
async def test_ent1512_caller_turn_limit_below_the_default_is_raised_and_said(crud_env):
    """Operator ruling 2026-12-05: a create never sets a turn limit below 200."""
    crud, ctx = crud_env
    status = await crud.create_agent_internal(
        _local_config("rl-low", run_limits={"max_turns_task": 50}), _person(), None)
    assert _baked_guardrails(ctx) == {"max_turns_task": 200}
    stored = _stored_guardrails(ctx)
    assert stored["max_turns_task"] == 200
    assert stored["run_limits_declared"] == {"max_turns_task": 200}
    assert status.run_limits_raised == [
        {"field": "max_turns_task", "declared": 50, "applied": 200}]


@pytest.mark.asyncio
async def test_ent1512_template_turn_limit_below_the_default_is_raised_and_said(
        crud_env, monkeypatch):
    crud, ctx = crud_env
    _template_root_with(monkeypatch, crud, "run_limits:\n  max_turns_chat: 40\n")
    status = await crud.create_agent_internal(_local_config("rl-tlow"), _person(), None)
    assert _baked_guardrails(ctx) == {"max_turns_chat": 200}
    assert _stored_guardrails(ctx)["max_turns_chat"] == 200
    assert status.run_limits_raised == [
        {"field": "max_turns_chat", "declared": 40, "applied": 200}]


@pytest.mark.asyncio
async def test_ent1512_template_out_of_range_refuses_before_any_container(crud_env, monkeypatch):
    crud, ctx = crud_env
    _template_root_with(monkeypatch, crud, "run_limits:\n  max_turns_task: 900\n")
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        await crud.create_agent_internal(_local_config("rl-bad"), _person(), None)
    assert e.value.status_code == 400
    assert "run_limits_out_of_range" in e.value.detail and "1 and 500" in e.value.detail
    assert not any(c.kwargs.get("detach")
                   for c in ctx["docker_utils"].containers_run.call_args_list)


def test_ent1512_caller_limits_out_of_range_are_a_named_validation_error():
    with pytest.raises(ValueError) as e:
        _local_config("rl-422", run_limits={"execution_timeout_sec": 10})
    assert "run_limits_out_of_range" in str(e.value)


@pytest.mark.asyncio
async def test_ent1512_agent_key_without_agents_manage_gets_the_defaults(crud_env, monkeypatch):
    crud, ctx = crud_env
    _template_root_with(monkeypatch, crud, _TEMPLATE_LIMITS)
    import dependencies
    monkeypatch.setattr(dependencies.db, "agent_has_capability", lambda a, c: False)
    # The ent#591 template-source bound is its own suite's subject.
    monkeypatch.setattr(crud.template_source_policy, "enforce", AsyncMock())
    caller = _person(agent_name="parent")
    caller.mcp_scope = "agent"
    caller.vouched_source_agent = None
    await crud.create_agent_internal(_local_config("rl-held"), caller, None)
    assert _baked_guardrails(ctx) is None
    assert _stored_guardrails(ctx) is None


@pytest.mark.asyncio
async def test_ent1512_no_declaration_changes_nothing(crud_env):
    crud, ctx = crud_env
    await crud.create_agent_internal(_local_config("rl-none"), _person(), None)
    assert _baked_guardrails(ctx) is None
    assert _stored_guardrails(ctx) is None
