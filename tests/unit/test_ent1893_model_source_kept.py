"""abilityai/trinity-enterprise#1893: an agent on the managed model source keeps
it on every path that builds its container.

The defect: a recreate run in a process that never ran the app's startup
(a standalone ``python3`` script against the backend modules) has no provider
registered. The seam read "no provider" as "the agent left the source" and
stripped the source names. OpenCode then got a bare level as its model and
every turn failed.

The rule pinned here: when the edition package is present and no provider is
registered, the seam refuses to build the env (409 code
``model_source_not_loaded``) BEFORE the old container is stopped, so the
running agent keeps serving. With the edition absent the old leave stands, and
with a provider registered every path carries the source.

Related flow: docs/memory/feature-flows/agent-lifecycle.md
"""
from __future__ import annotations

import ast
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `_ent1350_harness`

import pytest  # noqa: E402

from _ent1350_harness import (  # noqa: E402
    REAL_MODULES,
    Provider,
    create_env,
    opencode_managed_env,
    real_lifecycle,
    rebuild_env,
    recreate_env,
    settings,
    msp,
)

pytestmark = pytest.mark.unit

_NAMES = ("TRINITY_MODEL_SOURCE", "TRINITY_MODEL_SOURCE_MODEL")


@pytest.fixture(autouse=True)
def _pinned(monkeypatch):
    for name, module in REAL_MODULES.items():
        monkeypatch.setitem(sys.modules, name, module)
    msp.clear_provider()
    settings(monkeypatch)
    yield
    msp.clear_provider()


def _edition(monkeypatch, present: bool):
    monkeypatch.setattr(msp, "_edition_present", lambda: present)


def _carries_source(env: dict) -> bool:
    return env.get("TRINITY_MODEL_SOURCE") == "managed" and bool(env.get("TRINITY_MODEL_SOURCE_MODEL"))


def _on_source_container(runtime="opencode") -> dict:
    return dict(opencode_managed_env(), AGENT_RUNTIME=runtime, KEEP="1")


# --------------------------------------------------------------------------- #
# Every path carries the source when the provider is registered (criterion 5)
# --------------------------------------------------------------------------- #

def test_create_carries_the_source(monkeypatch):
    msp.register_provider(Provider())
    env, _ = create_env(monkeypatch, "scout", "opencode")
    assert _carries_source(env)


def test_recreate_carries_the_source(monkeypatch):
    msp.register_provider(Provider())
    env = recreate_env(monkeypatch, "scout", _on_source_container())
    assert _carries_source(env)
    assert env["KEEP"] == "1"


def test_rebuild_from_nothing_carries_the_source(monkeypatch):
    msp.register_provider(Provider())
    env = rebuild_env(monkeypatch, "scout", "opencode")
    assert _carries_source(env)


# --------------------------------------------------------------------------- #
# The defect: no provider in this process, edition present
# --------------------------------------------------------------------------- #

def test_recreate_without_the_provider_refuses_before_stopping(monkeypatch):
    _edition(monkeypatch, True)
    with pytest.raises(msp.ModelSourceUnavailable) as err:
        recreate_env(monkeypatch, "scout", _on_source_container())
    assert err.value.code == "model_source_not_loaded"
    # The old container was never stopped: the agent keeps serving.
    assert real_lifecycle.container_stop.await_count == 0
    # The sentence names no model and no key.
    assert "managed" not in str(err.value) and "level" not in str(err.value)


def test_claude_recreate_without_the_provider_refuses_too(monkeypatch):
    _edition(monkeypatch, True)
    with pytest.raises(msp.ModelSourceUnavailable):
        recreate_env(monkeypatch, "scout", _on_source_container("claude-code"), platform=False)
    assert real_lifecycle.container_stop.await_count == 0


def test_rebuild_from_nothing_without_the_provider_refuses(monkeypatch):
    _edition(monkeypatch, True)
    with pytest.raises(msp.ModelSourceUnavailable) as err:
        rebuild_env(monkeypatch, "scout", "opencode")
    assert err.value.code == "model_source_not_loaded"


def test_a_refused_rebuild_mints_and_retires_no_key(monkeypatch):
    """Review finding 7: the real `recreate_missing_container` refuses before
    the old keys are deactivated and a new one minted, so a refused rebuild
    leaves no unused active key."""
    from unittest.mock import AsyncMock, MagicMock
    from _ent1350_harness import fake_db

    _edition(monkeypatch, True)
    mod = real_lifecycle
    db = fake_db()
    db.get_agent_owner.return_value = {"owner_username": "ada"}
    monkeypatch.setattr(mod, "db", db)
    monkeypatch.setattr(mod, "validate_base_image", MagicMock())
    monkeypatch.setattr(mod, "_read_template_yaml_from_volume", AsyncMock(return_value={}))
    monkeypatch.setattr(mod.agent_runtime_record, "runtime_for_rebuild",
                        lambda *a, **k: ("opencode", None, False))
    monkeypatch.setattr(mod, "get_agent_default_resources", lambda: {"cpu": "2", "memory": "4g"})
    monkeypatch.setattr(mod, "get_agent_full_capabilities", lambda: False)
    monkeypatch.setattr(mod, "get_next_available_port", lambda: 2299)
    monkeypatch.setattr(mod, "derive_agent_token", lambda name: f"tok-{name}")
    monkeypatch.setattr(mod, "_git_token_coverage", AsyncMock(return_value=False))
    run = AsyncMock()
    monkeypatch.setattr(mod, "_provision_folders_and_run_agent_container", run)
    with pytest.raises(msp.ModelSourceUnavailable):
        asyncio.run(mod.recreate_missing_container("scout"))
    db.create_agent_mcp_api_key.assert_not_called()
    db.deactivate_agent_mcp_keys.assert_not_called()
    run.assert_not_awaited()


@pytest.mark.parametrize("runtime,env,subscription,refuses", [
    ("opencode", {}, None, True),                       # rebuild from nothing
    ("opencode", opencode_managed_env(), None, True),   # recreate on the source
    ("claude-code", opencode_managed_env(), None, True),
    ("claude-code", opencode_managed_env(), "sub-1", False),  # subscription branch
    ("claude-code", {}, None, False),
])
def test_the_pre_mint_check_matches_the_auth_env(monkeypatch, runtime, env, subscription, refuses):
    """The start path asks this before `heal_agent_mcp_key_env` mints: the same
    answer `apply_claude_auth_env` gives later, so a refused recreate mints nothing."""
    from _ent1350_harness import fake_db

    _edition(monkeypatch, True)
    monkeypatch.setattr(real_lifecycle, "db", fake_db(subscription=subscription))
    rebuilding = not env
    if refuses:
        with pytest.raises(msp.ModelSourceUnavailable):
            real_lifecycle.require_model_source_loaded("scout", env, runtime, rebuilding=rebuilding)
        with pytest.raises(msp.ModelSourceUnavailable):
            real_lifecycle.apply_claude_auth_env("scout", dict(env), runtime,
                                                 non_claude_drops_api_key=rebuilding)
    else:
        real_lifecycle.require_model_source_loaded("scout", env, runtime, rebuilding=rebuilding)
        real_lifecycle.apply_claude_auth_env("scout", dict(env), runtime,
                                             non_claude_drops_api_key=rebuilding)


def test_a_start_with_key_drift_refuses_before_minting(monkeypatch):
    """Validation warning: drive the real `start_agent_internal` through the
    #1854 key-heal branch. With the edition present and no provider loaded, the
    start refuses BEFORE `heal_agent_mcp_key_env` mints a key, and the
    container is neither recreated nor started."""
    import inspect
    from unittest.mock import AsyncMock, MagicMock
    from _ent1350_harness import container as fake_container, fake_db
    import services.agent_mcp_key_service as key_svc

    _edition(monkeypatch, True)
    lc = real_lifecycle
    c = fake_container(opencode_managed_env())
    c.status = "exited"
    db = fake_db()
    db.get_agent_owner.return_value = {"owner_username": "ada"}
    db.get_agent_ephemeral_info.return_value = None
    monkeypatch.setattr(lc, "db", db)
    for name in ("check_shared_folder_mounts_match", "check_base_image_matches"):
        monkeypatch.setattr(lc, name, AsyncMock(return_value=True))
    for name in ("check_public_folder_mount_matches", "check_api_key_env_matches",
                 "check_github_pat_env_matches", "check_resource_limits_match",
                 "check_full_capabilities_match", "check_guardrails_env_matches",
                 "check_agent_auth_token_env_matches", "check_pull_mode_env_matches",
                 "check_agent_name_env_matches", "check_opencode_provider_env_matches"):
        monkeypatch.setattr(lc, name, MagicMock(return_value=True))
    monkeypatch.setattr(lc, "check_agent_mcp_key_matches", MagicMock(return_value=False))
    monkeypatch.setattr(lc, "_git_token_coverage", AsyncMock(return_value=None))
    monkeypatch.setattr(lc, "get_agent_container", MagicMock(return_value=c))
    monkeypatch.setattr(lc, "container_reload", AsyncMock())
    start = AsyncMock()
    monkeypatch.setattr(lc, "container_start", start)
    recreate = AsyncMock()
    monkeypatch.setattr(lc, "recreate_container_with_updated_config", recreate)
    monkeypatch.setattr(lc, "clear_agent_breakers", MagicMock(), raising=False)
    heal = AsyncMock(return_value={"TRINITY_MCP_API_KEY": "minted"})
    monkeypatch.setattr(key_svc, "heal_agent_mcp_key_env", heal)

    with pytest.raises(msp.ModelSourceUnavailable) as err:
        asyncio.run(inspect.unwrap(lc.start_agent_internal)("scout"))
    assert err.value.code == "model_source_not_loaded"
    heal.assert_not_awaited()
    recreate.assert_not_awaited()
    start.assert_not_awaited()


def test_the_409_sentence_is_true_for_any_process(monkeypatch):
    """Review finding 5: a script beside the backend, or the backend itself
    after its edition failed to load; plain words, no internal names."""
    _edition(monkeypatch, True)
    with pytest.raises(msp.ModelSourceUnavailable) as err:
        msp.require_provider("scout", "opencode", {}, rebuilding=True)
    text = str(err.value)
    assert text == msp.NOT_LOADED_SENTENCE
    assert "standalone script" not in text and "process" not in text
    assert "restart Trinity's backend" in text and "Restart the agent" in text


def test_a_platform_alert_can_be_addressed_to_a_person(monkeypatch):
    """The checkpoint C alert reaches the owner's Workspace Inbox: `to_email`
    lands on the row as `addressed_to_email`."""
    from unittest.mock import MagicMock
    import services.platform_alerts as pa

    kind = "test_ent1893_addressed"
    monkeypatch.setitem(pa.KINDS, kind, pa.Kind(
        name=kind, prefix="test-ent1893-", lifetime=pa.LIFETIME_NET, clears=pa.CLEARS_HOOK))
    db = MagicMock()
    db.find_pending_operator_queue_by_subject.return_value = None
    db.find_person_ended_operator_queue_by_subject.return_value = None
    db.create_platform_operator_queue_item.return_value = {"outcome": "created", "changed": False}
    import database
    monkeypatch.setattr(database, "db", db)
    pa.observe("scout", kind, "scout", title="t", question="q", to_email="owner@example.com")
    item = db.create_platform_operator_queue_item.call_args.args[1]
    assert item["addressed_to_email"] == "owner@example.com"
    pa.observe("scout", kind, "scout", title="t", question="q")
    assert "addressed_to_email" not in db.create_platform_operator_queue_item.call_args.args[1]


def test_claude_rebuild_off_the_source_is_unchanged(monkeypatch):
    """A Claude Code agent rebuilt with no old env is never refused: the
    included models are offered on OpenCode only."""
    _edition(monkeypatch, True)
    env = rebuild_env(monkeypatch, "scout", "claude-code", platform=True)
    assert "TRINITY_MODEL_SOURCE" not in env


def test_recreate_off_the_source_is_unchanged(monkeypatch):
    """No marker in the old env: nothing to lose, nothing refused."""
    _edition(monkeypatch, True)
    env = recreate_env(monkeypatch, "scout", {"AGENT_RUNTIME": "opencode", "KEEP": "1"})
    assert env["KEEP"] == "1"


def test_the_system_agent_is_never_refused(monkeypatch):
    _edition(monkeypatch, True)
    msp.require_provider("trinity-system", "opencode", dict(opencode_managed_env()), rebuilding=True)


# --------------------------------------------------------------------------- #
# Real leaves are unchanged
# --------------------------------------------------------------------------- #

def test_a_registered_provider_that_says_left_still_strips(monkeypatch):
    _edition(monkeypatch, True)
    msp.register_provider(Provider(managed=()))
    env = recreate_env(monkeypatch, "scout", _on_source_container())
    assert not any(n in env for n in _NAMES)


def test_without_the_edition_no_provider_still_means_left(monkeypatch):
    """An install whose edition was removed: the strip is its only way off."""
    _edition(monkeypatch, False)
    env = recreate_env(monkeypatch, "scout", _on_source_container())
    assert not any(n in env for n in _NAMES)
    assert env["KEEP"] == "1"


def test_edition_probe_is_false_for_a_missing_package(monkeypatch):
    import importlib.util as iu

    def _missing(name):
        raise ModuleNotFoundError(name)

    monkeypatch.setattr(iu, "find_spec", _missing)
    assert msp._edition_present() is False


def test_the_refusal_is_the_apps_409(monkeypatch):
    """The app answers ModelSourceUnavailable with a 409 carrying the code."""
    from error_handlers import model_source_unavailable

    resp = asyncio.run(model_source_unavailable(
        None, msp.ModelSourceUnavailable("x", code=msp.NOT_LOADED_CODE)))
    assert resp.status_code == 409
    assert resp.headers["X-Trinity-Error-Code"] == "model_source_not_loaded"
    main_src = (Path(__file__).resolve().parents[2] / "src" / "backend" / "main.py").read_text()
    # Pin on top of the executed handler: the app registers it.
    assert "add_exception_handler(_ModelSourceUnavailable, _model_source_unavailable)" in main_src


# --------------------------------------------------------------------------- #
# Guard: a new path that launches an agent container must build its env
# through the seam.
# --------------------------------------------------------------------------- #

_SERVICES = Path(__file__).resolve().parents[2] / "src" / "backend" / "services"
_LAUNCHERS = {"_create_agent_container", "_provision_folders_and_run_agent_container"}
# Launches that start a helper container (or the system agent, which the seam
# excludes by name), never an agent on the source. Keyed `<module>.<function>`.
_HELPERS = {
    "_shared_folder_mounts": "transient helper for a shared-folder volume",
    "_public_volume_mount": "transient helper for the public volume",
    "_copy_volume": "transient helper copying a volume on rename",
    "_read_template_yaml_from_volume": "transient helper reading template.yaml",
    "docker_utils.containers_run": "the wrapper every launch goes through",
    "docker_utils._run": "the body of that wrapper",
    "system_agent_service._create_system_agent":
        "the system agent: the seam never consults the provider for it",
    "deploy._prepopulate_workspace_from_template":
        "transient helper container that pre-populates a workspace volume",
}
_SEAM = {"apply_claude_auth_env", "_apply_persisted_auth_env", "_create_env_with_model_source"}
_LAUNCH = "<launch>"  # a direct `<client>.containers.run/create(...)`


def _call_names(node):
    names = set()
    for c in ast.walk(node):
        if isinstance(c, ast.Call):
            f = c.func
            if isinstance(f, ast.Name):
                names.add(f.id)
            elif isinstance(f, ast.Attribute):
                names.add(f.attr)
                if f.attr in ("run", "create") and isinstance(f.value, ast.Attribute) \
                        and f.value.attr == "containers":
                    names.add(_LAUNCH)
    return names


def _call_graph(root=_SERVICES, *, qualified=False):
    calls = {}
    for path in root.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                key = f"{path.stem}.{node.name}" if qualified else node.name
                calls.setdefault(key, set()).update(_call_names(node))
    return calls


def _runners(calls):
    """Every launch: a call to the containers_run wrapper, or a direct
    `containers.run/create`. A name in _LAUNCHERS or the agent_service helpers
    is reported bare (those names are unique), anything else qualified."""
    out = set()
    for f, c in calls.items():
        if "containers_run" in c or _LAUNCH in c:
            bare = f.split(".", 1)[-1]
            out.add(bare if bare in _LAUNCHERS or bare in _HELPERS else f)
    return out


def test_the_guard_sees_a_direct_launch_anywhere_under_services(tmp_path):
    """Review finding 1: a direct `containers.run` outside agent_service counts."""
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "elsewhere.py").write_text(
        "def sneaky(client, env):\n    return client.containers.run('img', environment=env)\n"
        "def also(client):\n    client.containers.create('img')\n")
    assert _runners(_call_graph(tmp_path, qualified=True)) == {"elsewhere.sneaky", "elsewhere.also"}


def test_every_agent_container_launch_builds_its_env_through_the_seam():
    calls = _call_graph()
    runners = _runners(_call_graph(qualified=True))
    assert runners == _LAUNCHERS | set(_HELPERS), (
        "a new agent-container launch under services/: route its env through the "
        f"model source seam, or list it as a helper with a reason: {sorted(runners - _LAUNCHERS - set(_HELPERS))}")

    def ok(fn, seen=frozenset()):
        if calls[fn] & _SEAM:
            return True
        callers = {f for f, c in calls.items() if fn in c and f not in seen}
        return bool(callers) and all(ok(f, seen | {fn}) for f in callers)

    for launcher in _LAUNCHERS:
        callers = {f for f, c in calls.items() if launcher in c}
        assert callers, launcher
        for caller in callers:
            assert ok(caller), f"{caller} launches an agent container without the seam"
