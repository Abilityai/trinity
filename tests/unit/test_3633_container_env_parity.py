"""#3633 — every agent-container env assembler agrees, driven at runtime.

Four sites build an agent container's environment: creation
(`crud._build_env_vars`), the config-drift recreate
(`lifecycle.recreate_container_with_updated_config`), the #1559 rebuild from
nothing (`lifecycle.recreate_missing_container`) and the orchestrator's own
create (`system_agent_service._create_system_agent`). A property added to one
and not the others has shipped green five times (#1811, #1871, ent#123, #2541,
#3590), because each guard pinned the one key that last bit, mostly by reading
source text.

This suite drives the real functions with Docker and the database faked and
compares what each would hand to Docker, for the same persisted state:

1. create and rebuild-from-nothing produce the same env;
2. a drift recreate of a freshly created container is a fixed point: it changes
   nothing, carries every key it does not own byte-identical (image ENV, keys an
   operator added, keys no code writes any more), and running it twice equals
   running it once;
3. every start-path drift predicate (`helpers.check_*_matches`) is satisfied by
   every site's output. A predicate a site cannot satisfy recreates the agent on
   every start; for the system agent that swaps its image mid-run.

Allowed differences are listed in `VALUE_DIFFERS`, each with its reason. A key
that is legitimately different by construction (a freshly minted MCP key, a
reconstructed template id) is compared by presence only.

Related flow: docs/memory/feature-flows/agent-lifecycle.md
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")
os.environ.setdefault("AGENT_AUTH_SECRET", "0" * 64)
os.environ.setdefault("SECRET_KEY", "x" * 32)
os.environ.setdefault("INTERNAL_API_SECRET", "y" * 32)
os.environ.setdefault("TRINITY_DB_PATH", str(Path(tempfile.gettempdir()) / "trinity-3633.db"))
os.environ.setdefault("LOG_ARCHIVE_PATH", str(Path(tempfile.gettempdir()) / "trinity-3633-logs"))

import pytest

_BACKEND_STR = str(Path(__file__).resolve().parents[2] / "src" / "backend")
if _BACKEND_STR not in sys.path:
    sys.path.insert(0, _BACKEND_STR)

pytest.importorskip("docker", reason="backend venv required (crud imports docker)")

pytestmark = pytest.mark.unit

PLATFORM_KEY = "sk-ant-platform"
GLOBAL_PAT = "ghp_global"
OWN_PAT = "ghp_own"
GEMINI_KEY = "gemini-key"
MCP_URL = "http://mcp-server:8080/mcp"

# Keys whose VALUE differs between create and rebuild by construction; compared
# by presence only.
VALUE_DIFFERS = {
    # The rebuild mints a new key: the old plaintext is unrecoverable (#1854).
    "TRINITY_MCP_API_KEY": "rebuild mints a fresh agent key",
    # Rebuild reconstructs the id from what survives (#1811): a github: agent
    # gets `github:repo@branch` back, a local one `local:<template.yaml name>`.
    "TEMPLATE_NAME": "rebuild reconstructs the template id",
}

# Image ENV, an operator-added key and a key no code writes any more. A drift
# recreate replays the old Config.Env, so all three must pass through untouched.
UNOWNED_PRIOR = {
    "PATH": "/usr/local/bin:/usr/bin:/bin",
    "HOME": "/home/developer",
    "LANG": "C.UTF-8",
    "OPERATOR_FLAG": "on",
    "RETIRED_KEY_FROM_2025": "1",
}


# ---------------------------------------------------------------------------
# One persisted state, read by every site
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Git:
    repo: str = "acme/agent-repo"
    source_mode: bool = True
    source_branch: str = "main"
    working_branch: str = "main"
    per_agent_pat: Optional[str] = None
    upstream: Optional[str] = None
    tokenless: bool = False


@dataclass(frozen=True)
class World:
    name: str = "alpha"
    runtime: str = "claude-code"
    runtime_model: str = ""
    subscription: Optional[tuple] = None  # (id, token)
    use_platform_key: bool = True
    git: Optional[Git] = None
    guardrails: Optional[dict] = None
    pilot: bool = False
    coverage: bool = False
    backend_env: dict = field(default_factory=dict)

    @property
    def effective_pat(self) -> Optional[str]:
        if not self.git or self.git.tokenless:
            return None
        return self.git.per_agent_pat or GLOBAL_PAT


class FakeDB:
    """The persisted rows each site reads. Unknown attributes raise, so a site
    that starts reading something new fails here instead of reading a Mock."""

    def __init__(self, world: World, created_flags: dict):
        self.w = world
        self.flags = created_flags

    # --- auth ---------------------------------------------------------------
    def get_agent_subscription_id(self, name):
        return self.w.subscription[0] if self.w.subscription else None

    def get_subscription_token(self, sub_id):
        return self.w.subscription[1] if self.w.subscription else None

    def get_use_platform_api_key(self, name):
        return self.w.use_platform_key

    # --- git ----------------------------------------------------------------
    def get_git_config(self, name):
        g = self.w.git
        if not g:
            return None
        return SimpleNamespace(
            github_repo=g.repo,
            working_branch=g.working_branch,
            source_branch=g.source_branch,
            source_mode=g.source_mode,
            auto_sync_enabled=self.flags.get("auto_sync", False),
            pull_sync_enabled=self.flags.get("pull_sync", False),
            upstream_repo=g.upstream,
        )

    def get_agent_github_pat(self, name):
        return self.w.git.per_agent_pat if self.w.git else None

    # --- misc ---------------------------------------------------------------
    def get_guardrails_config(self, name):
        return self.w.guardrails

    def get_resource_limits(self, name):
        return {}

    def get_agent_owner(self, name):
        return {"owner_username": "bob"}

    def deactivate_agent_mcp_keys(self, name):
        return 0

    def create_agent_mcp_api_key(self, *a, **k):
        return SimpleNamespace(api_key="trinity_mcp_minted", id="k1", key_prefix="trinity_mcp_m")

    def get_volume_base_name(self, name):
        return name

    def get_user_by_username(self, name):
        return SimpleNamespace(username=name)

    def get_agent_ephemeral_info(self, name):
        return None

    def __getattr__(self, item):
        raise AttributeError(f"FakeDB has no {item!r}: a site started reading it")


_SITE_MODULES = (
    "services.agent_service.crud",
    "services.agent_service.lifecycle",
    "services.agent_service.helpers",
    "services.agent_service.container_env",
    "services.system_agent_service",
)


def _modules():
    import importlib

    out = []
    for name in _SITE_MODULES:
        try:
            out.append(importlib.import_module(name))
        except ModuleNotFoundError:
            continue
    return out


def _patch_everywhere(monkeypatch, attr: str, value) -> None:
    """Set `attr` on every site module that binds it (names are imported by
    value, so patching the source module alone would detach)."""
    for mod in _modules():
        if hasattr(mod, attr):
            monkeypatch.setattr(mod, attr, value)


def _install_world(monkeypatch, world: World, flags: dict) -> None:
    import routers.git as git_router
    import services.github_token_provider as gtp
    import services.settings_service as ss

    for key in ("AGENT_TOOL_STALL_LIMIT_S", "AGENT_IDLE_FINALIZE_S", "TRINITY_GIT_BASE_URL",
                "TRINITY_BACKEND_URL", "TRINITY_MCP_URL", "OTEL_ENABLED"):
        monkeypatch.delenv(key, raising=False)
    for key, val in world.backend_env.items():
        monkeypatch.setenv(key, val)
    monkeypatch.setenv("TRINITY_MCP_URL", MCP_URL)
    monkeypatch.setenv("PULL_MODE_PILOT_AGENTS", world.name if world.pilot else "nobody")
    monkeypatch.setattr(ss, "get_effective_max_parallel_tasks", lambda name: 4)
    monkeypatch.setattr(ss, "get_gemini_api_key", lambda: GEMINI_KEY)
    monkeypatch.setattr(ss, "get_opencode_provider_env", lambda: {"OPENROUTER_API_KEY": "or-key"})

    fake = FakeDB(world, flags)
    _patch_everywhere(monkeypatch, "db", fake)
    _patch_everywhere(monkeypatch, "get_anthropic_api_key", lambda: PLATFORM_KEY)
    monkeypatch.setattr(git_router, "get_github_pat_for_agent", lambda name: world.effective_pat)
    monkeypatch.setattr(gtp, "coverage", AsyncMock(return_value=world.coverage))


# ---------------------------------------------------------------------------
# Drivers: each runs one real site and returns the env it hands to Docker
# ---------------------------------------------------------------------------

def _config_for(world: World):
    from models import AgentConfig

    g = world.git
    return AgentConfig(
        name=world.name,
        template=f"github:{g.repo}" if g else "local:demo",
        runtime=world.runtime,
        runtime_model=world.runtime_model or None,
        source_mode=g.source_mode if g else True,
        source_branch=g.source_branch if g else "main",
    )


def _created_flags(world: World) -> dict:
    """The DB flags creation writes from the same predicate that bakes the env
    (#3010, ent#703), so the persisted state the recreates read matches it."""
    from services import git_service

    g = world.git
    if not g:
        return {}
    pat = world.effective_pat
    return {
        "auto_sync": bool(git_service._git_auto_sync_baked(_config_for(world), g.repo, pat, g.upstream)),
        "pull_sync": True,
    }


def drive_create(monkeypatch, world: World) -> dict:
    from services.agent_service import crud
    import services.subscription_service as subs

    flags = _created_flags(world)
    _install_world(monkeypatch, world, flags)
    sub = (
        SimpleNamespace(id=world.subscription[0], name="sub")
        if world.subscription else None
    )
    monkeypatch.setattr(subs, "select_subscription_for_new_agent", lambda: sub)

    g = world.git
    tr = crud._TemplateResolution(
        github_repo_for_agent=g.repo if g else None,
        github_pat_for_agent=world.effective_pat,
        github_pat_tier=("none" if not g or g.tokenless else ("per_user" if g.per_agent_pat else "global")),
        git_token_broker=bool(g and world.coverage and not g.per_agent_pat and world.effective_pat),
        git_working_branch=(g.working_branch if g and not g.source_mode else None),
        fork_upstream_repo=g.upstream if g else None,
    )
    config = _config_for(world)
    if world.guardrails:
        config.run_limits = None
    env, _ = crud._build_env_vars(
        config, SimpleNamespace(api_key="trinity_mcp_created"), MCP_URL, tr
    )
    return env


def _capture_tail(monkeypatch):
    import services.agent_service.lifecycle as lc

    captured: dict = {}

    async def _provision(name, **kw):
        captured.update(kw)
        return SimpleNamespace(name=f"agent-{name}", status="created")

    monkeypatch.setattr(lc, "_provision_folders_and_run_agent_container", _provision)
    monkeypatch.setattr(lc, "validate_base_image", lambda image: None)
    monkeypatch.setattr(lc, "get_agent_full_capabilities", lambda: False)
    monkeypatch.setattr(lc, "get_agent_default_resources", lambda: {"cpu": "2", "memory": "4g"})
    return captured


def drive_rebuild(monkeypatch, world: World) -> dict:
    import services.agent_service.lifecycle as lc

    _install_world(monkeypatch, world, _created_flags(world))
    captured = _capture_tail(monkeypatch)
    tmpl = {"name": "demo", "runtime": {"type": world.runtime, "model": world.runtime_model or None}}
    monkeypatch.setattr(lc, "_read_template_yaml_from_volume", AsyncMock(return_value=tmpl))
    monkeypatch.setattr(lc, "get_next_available_port", lambda *a, **k: 2245)

    asyncio.run(lc.recreate_missing_container(world.name))
    return dict(captured["env_vars"])


def drive_drift(monkeypatch, world: World, prior_env: dict, *, env_overrides=None) -> dict:
    import services.agent_service.lifecycle as lc

    _install_world(monkeypatch, world, _created_flags(world))
    captured = _capture_tail(monkeypatch)

    async def _noop(*a, **k):
        return None

    async def _img(_i):
        return SimpleNamespace(labels={})

    monkeypatch.setattr(lc, "container_stop", _noop)
    monkeypatch.setattr(lc, "container_remove", _noop)
    monkeypatch.setattr(lc, "image_get", _img)
    old = SimpleNamespace(
        attrs={
            "Config": {
                "Env": [f"{k}={v}" for k, v in prior_env.items()],
                "Image": "trinity-agent-base:latest",
                "Labels": {"trinity.ssh-port": "2222", "trinity.agent-runtime": world.runtime},
            },
            "HostConfig": {"RestartPolicy": {}},
            "Mounts": [],
        },
        status="running",
    )
    asyncio.run(lc.recreate_container_with_updated_config(
        world.name, old, "bob", env_overrides=env_overrides,
    ))
    return dict(captured["env_vars"])


def drive_system(monkeypatch, world: World) -> dict:
    import services.system_agent_service as sas

    world = replace(world, name="trinity-system")
    _install_world(monkeypatch, world, {})
    # The bundled template is read relative to the repo root.
    monkeypatch.chdir(Path(__file__).resolve().parents[2])
    captured: dict = {}

    async def _run(image, **kw):
        captured.update(kw)
        return SimpleNamespace(name="agent-trinity-system", id="c1")

    async def _volume(*a, **k):
        return SimpleNamespace(name="v")

    monkeypatch.setattr(sas, "containers_run", _run)
    for name in ("volume_get", "volume_create"):
        if hasattr(sas, name):
            monkeypatch.setattr(sas, name, _volume)
    monkeypatch.setattr(sas, "get_next_available_port", lambda *a, **k: 2299)
    svc = sas.SystemAgentService()
    monkeypatch.setattr(svc, "_set_system_scope", lambda key_id: None)
    err = None
    try:
        asyncio.run(svc._create_system_agent())
    except Exception as exc:  # noqa: BLE001 — post-run bookkeeping is not under test
        err = exc
    assert "environment" in captured, f"the system create never reached containers_run: {err!r}"
    return dict(captured["environment"])


# ---------------------------------------------------------------------------
# The matrix
# ---------------------------------------------------------------------------

WORLDS = {
    "claude-platform-key": World(),
    "claude-subscription": World(subscription=("sub-1", "oauth-token")),
    "gemini": World(runtime="gemini-cli"),
    "opencode": World(runtime="opencode"),
    "codex": World(runtime="codex"),
    "git-source-mode-own-pat": World(git=Git(per_agent_pat=OWN_PAT)),
    "git-source-mode-global-pat": World(git=Git()),
    "git-working-branch": World(git=Git(source_mode=False, working_branch="trinity/alpha/abc")),
    "git-fork-to-own": World(git=Git(per_agent_pat=OWN_PAT, upstream="acme/template")),
    "git-tokenless": World(git=Git(tokenless=True)),
    "git-broker": World(git=Git(), coverage=True),
    "pull-pilot": World(pilot=True),
    "guardrails": World(guardrails={"max_turns": 40}),
    "run-limit-env": World(backend_env={"AGENT_TOOL_STALL_LIMIT_S": "900", "AGENT_IDLE_FINALIZE_S": "120"}),
    "self-hosted-git": World(git=Git(), backend_env={"TRINITY_GIT_BASE_URL": "http://gitea:3000"}),
}


def _diff(a: dict, b: dict) -> dict:
    out = {}
    for key in sorted(set(a) | set(b)):
        if key in VALUE_DIFFERS:
            if (key in a) != (key in b):
                out[key] = (a.get(key), b.get(key))
            continue
        if a.get(key) != b.get(key):
            out[key] = (a.get(key), b.get(key))
    return out


def _mask(d: dict) -> dict:
    return {k: ("<set>" if v is not None else None) for k, v in d.items()}


@pytest.mark.parametrize("case", sorted(WORLDS))
def test_create_and_rebuild_from_nothing_agree(monkeypatch, case):
    world = WORLDS[case]
    created = drive_create(monkeypatch, world)
    rebuilt = drive_rebuild(monkeypatch, world)

    diff = _diff(created, rebuilt)
    assert not diff, (
        f"[{case}] create and rebuild-from-nothing disagree on {sorted(diff)} "
        f"(create, rebuild): {diff if 'TOKEN' not in str(diff) else _mask(diff)}"
    )


@pytest.mark.parametrize("case", sorted(WORLDS))
def test_drift_recreate_of_a_fresh_container_is_a_fixed_point(monkeypatch, case):
    world = WORLDS[case]
    created = drive_create(monkeypatch, world)
    prior = {**UNOWNED_PRIOR, **created}

    once = drive_drift(monkeypatch, world, prior)
    twice = drive_drift(monkeypatch, world, once)

    assert not _diff(prior, once), f"[{case}] drift changed {sorted(_diff(prior, once))}"
    for key, val in UNOWNED_PRIOR.items():
        assert once.get(key) == val, f"[{case}] drift did not carry unowned {key}"
    assert once == twice, f"[{case}] drift is not idempotent: {sorted(_diff(once, twice))}"


def _container(env: dict, name: str):
    return SimpleNamespace(attrs={"Config": {
        "Env": [f"{k}={v}" for k, v in env.items()],
        "Labels": {"trinity.agent-name": name},
    }})


def _predicates_hold(world: World, env: dict, name: str) -> list:
    from services.agent_service import helpers

    c = _container(env, name)
    failing = []
    for pred in (
        helpers.check_api_key_env_matches,
        helpers.check_guardrails_env_matches,
        helpers.check_pull_mode_env_matches,
        helpers.check_agent_auth_token_env_matches,
        helpers.check_agent_name_env_matches,
    ):
        if not pred(c, name):
            failing.append(pred.__name__)
    if not helpers.check_github_pat_env_matches(c, name, coverage=world.coverage):
        failing.append("check_github_pat_env_matches")
    return failing


@pytest.mark.parametrize("case", sorted(WORLDS))
@pytest.mark.parametrize("site", ["create", "rebuild", "drift"])
def test_every_site_satisfies_every_drift_predicate(monkeypatch, case, site):
    world = WORLDS[case]
    if site == "create":
        env = drive_create(monkeypatch, world)
    elif site == "rebuild":
        env = drive_rebuild(monkeypatch, world)
    else:
        env = drive_drift(monkeypatch, world, {**UNOWNED_PRIOR, **drive_create(monkeypatch, world)})
    failing = _predicates_hold(world, env, world.name)
    assert not failing, f"[{case}/{site}] would recreate on every start: {failing}"


# ---------------------------------------------------------------------------
# The system agent
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("pilot", [False, True])
def test_system_agent_env_is_its_own_contract(monkeypatch, pilot):
    """#1816: no CREDENTIALS_FILE, no AGENT_RUNTIME, and TRINITY_BACKEND_URL only
    while piloted (#3814)."""
    monkeypatch.setattr("services.system_agent_service.SYSTEM_AGENT_NAME", "trinity-system", raising=False)
    world = World(name="trinity-system", pilot=pilot)
    env = drive_system(monkeypatch, world)

    assert "CREDENTIALS_FILE" not in env
    assert "AGENT_RUNTIME" not in env
    assert ("TRINITY_BACKEND_URL" in env) is pilot
    assert env["ENABLE_SSH"] == "false"
    assert env["AGENT_NAME"] == "trinity-system"


@pytest.mark.parametrize("pilot", [False, True])
def test_system_agent_create_and_drift_agree(monkeypatch, pilot):
    """The system agent's create must already be what its first drift recreate
    would produce, or that recreate is not a no-op."""
    world = World(
        name="trinity-system", pilot=pilot, guardrails={"max_turns": 40},
        backend_env={"AGENT_TOOL_STALL_LIMIT_S": "900", "AGENT_IDLE_FINALIZE_S": "120"},
    )
    created = drive_system(monkeypatch, world)
    drifted = drive_drift(monkeypatch, world, created)
    diff = _diff(created, drifted)
    assert not diff, f"system create vs drift: {sorted(diff)}"
    assert not _predicates_hold(world, created, "trinity-system")


# ---------------------------------------------------------------------------
# Drift-only rules that a fresh-container fixed point cannot reach
# ---------------------------------------------------------------------------

def test_drift_clears_the_whole_git_block_when_the_binding_is_gone(monkeypatch):
    bound = World(git=Git(source_mode=False, working_branch="trinity/alpha/abc", upstream="acme/t",
                          per_agent_pat=OWN_PAT))
    created = drive_create(monkeypatch, bound)
    out = drive_drift(monkeypatch, World(), created)
    for key in ("GITHUB_REPO", "GIT_SYNC_ENABLED", "GIT_SOURCE_MODE", "GIT_SYNC_AUTO",
                "GIT_SYNC_PULL", "GIT_WORKING_BRANCH", "GIT_UPSTREAM_REPO"):
        assert key not in out, f"{key} survived an unbind"


def test_drift_never_introduces_the_git_block(monkeypatch):
    """ent#109: a row the container never carried (`git/initialize` on the
    global PAT) must not gain GIT_SYNC_ENABLED without a token, or startup.sh
    scrubs the origin credential."""
    world = World(git=Git())  # global PAT only, no per-agent row
    out = drive_drift(monkeypatch, world, {**UNOWNED_PRIOR, "AGENT_NAME": "alpha"})
    assert "GITHUB_REPO" not in out
    assert "GIT_SYNC_ENABLED" not in out


def test_drift_keeps_a_carried_pat_that_no_longer_resolves(monkeypatch):
    """GITHUB_PAT is set-only while a repo is bound (ent#109)."""
    world = World(git=Git(tokenless=True))
    out = drive_drift(monkeypatch, world, {"GITHUB_REPO": "acme/agent-repo", "GITHUB_PAT": "ghp_old"})
    assert out["GITHUB_PAT"] == "ghp_old"
    assert out["GH_TOKEN"] == "ghp_old"


def test_drift_overrides_win_last(monkeypatch):
    """#1854: a freshly minted key forced onto the replacement wins."""
    created = drive_create(monkeypatch, World())
    out = drive_drift(monkeypatch, World(), created, env_overrides={"TRINITY_MCP_API_KEY": "rotated"})
    assert out["TRINITY_MCP_API_KEY"] == "rotated"


def test_drift_follows_the_backend_env_for_run_limits(monkeypatch):
    created = drive_create(monkeypatch, WORLDS["run-limit-env"])
    out = drive_drift(monkeypatch, World(), created)
    assert "AGENT_TOOL_STALL_LIMIT_S" not in out
    assert "AGENT_IDLE_FINALIZE_S" not in out


@pytest.mark.parametrize("runtime", ["claude-code", "gemini-cli", "codex"])
def test_drift_follows_the_platform_key_flag(monkeypatch, runtime):
    """A new agent is created with `use_platform_api_key` on, so turning it off
    is a drift case: every runtime then loses the platform key, which is what
    `check_api_key_env_matches` demands."""
    created = drive_create(monkeypatch, World(runtime=runtime))
    world = World(runtime=runtime, use_platform_key=False)
    out = drive_drift(monkeypatch, world, created)
    assert "ANTHROPIC_API_KEY" not in out
    assert not _predicates_hold(world, out, world.name)


def test_drift_unpilots(monkeypatch):
    created = drive_create(monkeypatch, WORLDS["pull-pilot"])
    out = drive_drift(monkeypatch, World(), created)
    assert "TRINITY_PULL_MODE" not in out


def test_guardrails_reach_every_site_as_the_same_json(monkeypatch):
    world = WORLDS["guardrails"]
    want = json.dumps(world.guardrails)
    assert drive_create(monkeypatch, world)["AGENT_GUARDRAILS"] == want
    assert drive_rebuild(monkeypatch, world)["AGENT_GUARDRAILS"] == want


def test_upstream_repo_column_round_trips():
    """#3633 G5: the column the rebuild reads is the one creation writes."""
    from database import db

    name = "t3633-upstream"
    db.delete_git_config(name)
    db.create_git_config(name, "alice/brain", "main", "i-3633", source_mode=True)
    try:
        assert db.get_git_config(name).upstream_repo is None
        assert db.set_git_upstream_repo(name, "acme/template") is True
        assert db.get_git_config(name).upstream_repo == "acme/template"
        assert db.set_git_upstream_repo("t3633-no-such-agent", "acme/template") is False
    finally:
        db.delete_git_config(name)
