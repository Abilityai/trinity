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

_AGENT_SERVICE = Path(__file__).resolve().parents[2] / "src" / "backend" / "services" / "agent_service"
_LAUNCHERS = {"_create_agent_container", "_provision_folders_and_run_agent_container"}
# containers_run callers that start a helper container, never an agent.
_HELPERS = {
    "_shared_folder_mounts": "transient helper for a shared-folder volume",
    "_public_volume_mount": "transient helper for the public volume",
    "_copy_volume": "transient helper copying a volume on rename",
    "_read_template_yaml_from_volume": "transient helper reading template.yaml",
}
_SEAM = {"apply_claude_auth_env", "_apply_persisted_auth_env", "_create_env_with_model_source"}


def _call_graph():
    calls = {}
    for path in _AGENT_SERVICE.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names = set()
                for c in ast.walk(node):
                    if isinstance(c, ast.Call):
                        f = c.func
                        names.add(f.id if isinstance(f, ast.Name) else getattr(f, "attr", None))
                calls.setdefault(node.name, set()).update(names)
    return calls


def test_every_agent_container_launch_builds_its_env_through_the_seam():
    calls = _call_graph()
    runners = {f for f, c in calls.items() if "containers_run" in c}
    assert runners == _LAUNCHERS | set(_HELPERS), (
        "a new containers_run caller: route its env through the model source seam, "
        "or list it as a helper with a reason")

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
