"""abilityai/trinity-enterprise#1597 checkpoint 3: the agent server on a managed model source.

The backend marks a container on the managed source in its baseline
(``TRINITY_MODEL_SOURCE=managed``) and hands it the source's token as
``ANTHROPIC_AUTH_TOKEN``, with ``ANTHROPIC_BASE_URL`` pinned to the source. On
such a container any other Anthropic credential would travel to the source, so
the spawn env fails closed (amendment E3):

  * ``.env`` cannot set ``ANTHROPIC_AUTH_TOKEN``: the baseline value is kept;
  * ``ANTHROPIC_API_KEY`` and ``CLAUDE_CODE_OAUTH_TOKEN`` never reach a spawn,
    whatever ``.env``, a hot reload or a per-turn override says;
  * the per-turn credential override (#3470) is ignored and not reported as
    honoured (D6a);
  * the marker counts only from the baseline: ``.env`` cannot switch it on.

With no marker every case is today's behaviour. Also here: the sanitizer learns
extra secret prefixes from the baseline (amendment E11), and the carry from
checkpoint 2 — ``execute_task`` sends a saved pin through ``_model_for_turn``.

The env module and the sanitizer are loaded standalone by path, as
``test_ent1001_endpoint_env.py`` does.
"""
from __future__ import annotations

import importlib.util
import logging
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_AGENT = _ROOT / "docker" / "base-image" / "agent_server"
_ENV_MODULE = _AGENT / "services" / "execution_env.py"
_SANITIZER = _AGENT / "utils" / "credential_sanitizer.py"

pytestmark = pytest.mark.unit

_TOKEN = "source-token-baseline"
_MANAGED = {
    "AGENT_RUNTIME": "claude-code",
    "TRINITY_MODEL_SOURCE": "managed",
    "ANTHROPIC_AUTH_TOKEN": _TOKEN,
    "ANTHROPIC_API_KEY": "",
    "ANTHROPIC_BASE_URL": "https://source.example.com/route",
}
_CUSTOMER_KEY = "sk-ant-api03-" + "C" * 40
_AUTH_NAMES = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
               "TRINITY_MODEL_SOURCE", "ANTHROPIC_BASE_URL", "AGENT_RUNTIME")


@pytest.fixture(autouse=True)
def _isolate_environ():
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


def _load(baseline: dict):
    spec = importlib.util.spec_from_file_location(
        f"_execution_env_ent1597_{len(sys.modules)}", _ENV_MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.INITIAL_ENV = dict(baseline)
    for key in _AUTH_NAMES:
        if key in baseline:
            os.environ[key] = baseline[key]
        else:
            os.environ.pop(key, None)
    return mod


@pytest.fixture
def env_file(tmp_path):
    return tmp_path / ".env"


class _Override:
    def __init__(self, kind, secret="override-secret"):
        self._kind, self._secret = kind, secret

    def kind(self):
        return self._kind

    def secret(self):
        return self._secret


# --------------------------------------------------------------------------- #
# E3: the spawn env on a managed baseline
# --------------------------------------------------------------------------- #

def test_env_file_cannot_replace_the_source_token(env_file):
    mod = _load(_MANAGED)
    env_file.write_text("ANTHROPIC_AUTH_TOKEN=other-token\nCANARY=kept\n")

    env = mod.build_execution_env(env_file=env_file)

    assert env["ANTHROPIC_AUTH_TOKEN"] == _TOKEN
    assert env["CANARY"] == "kept"


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"])
def test_a_customer_credential_in_env_file_never_reaches_the_spawn(env_file, name):
    """With the route pinned to the source, this key would be sent there."""
    mod = _load(_MANAGED)
    env_file.write_text(f"{name}={_CUSTOMER_KEY}\n")

    env = mod.build_execution_env(env_file=env_file)

    assert name not in env
    assert _CUSTOMER_KEY not in env.values()
    assert env["ANTHROPIC_AUTH_TOKEN"] == _TOKEN


def test_a_hot_reloaded_token_and_an_extra_layer_are_removed_too(env_file):
    mod = _load(_MANAGED)
    mod.set_runtime_override("CLAUDE_CODE_OAUTH_TOKEN", "reloaded-oauth")

    env = mod.build_execution_env(
        extra={"ANTHROPIC_API_KEY": _CUSTOMER_KEY, "ANTHROPIC_AUTH_TOKEN": "x"},
        env_file=env_file)

    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert env["ANTHROPIC_AUTH_TOKEN"] == _TOKEN


def test_the_refusal_is_logged_by_name_never_value(env_file, caplog):
    mod = _load(_MANAGED)
    env_file.write_text(f"ANTHROPIC_AUTH_TOKEN={_CUSTOMER_KEY}\nANTHROPIC_API_KEY={_CUSTOMER_KEY}\n")

    with caplog.at_level(logging.WARNING):
        mod.build_execution_env(env_file=env_file)

    assert "ANTHROPIC_AUTH_TOKEN" in caplog.text and "ANTHROPIC_API_KEY" in caplog.text
    assert _CUSTOMER_KEY not in caplog.text


def test_env_file_cannot_switch_the_source_on(env_file):
    """The marker counts from the baseline only."""
    mod = _load({"AGENT_RUNTIME": "claude-code"})
    env_file.write_text(f"TRINITY_MODEL_SOURCE=managed\nANTHROPIC_API_KEY={_CUSTOMER_KEY}\n")

    assert mod.model_source_managed() is False
    assert mod.build_execution_env(env_file=env_file)["ANTHROPIC_API_KEY"] == _CUSTOMER_KEY


@pytest.mark.parametrize("baseline", [
    {"AGENT_RUNTIME": "claude-code"},
    {"AGENT_RUNTIME": "claude-code", "TRINITY_MODEL_SOURCE": "other"},
    {"AGENT_RUNTIME": "codex", "TRINITY_MODEL_SOURCE": "managed"},
])
def test_without_the_marker_on_claude_the_env_is_todays(env_file, baseline):
    mod = _load(baseline)
    env_file.write_text(
        f"ANTHROPIC_AUTH_TOKEN=t1\nANTHROPIC_API_KEY={_CUSTOMER_KEY}\nCLAUDE_CODE_OAUTH_TOKEN=o1\n")

    env = mod.build_execution_env(env_file=env_file)

    assert mod.model_source_managed() is False
    assert env["ANTHROPIC_AUTH_TOKEN"] == "t1"
    assert env["ANTHROPIC_API_KEY"] == _CUSTOMER_KEY
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "o1"


# --------------------------------------------------------------------------- #
# D6a: the per-turn credential override is ignored on the source
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("kind", ["api_key", "oauth_token"])
def test_the_override_is_ignored_on_a_managed_baseline(kind, caplog):
    mod = _load(_MANAGED)
    with caplog.at_level(logging.WARNING):
        assert mod.auth_override_env_layers(_Override(kind)) == ({}, ())
    assert "override-secret" not in caplog.text


@pytest.mark.parametrize("kind,extra_name", [
    ("api_key", "ANTHROPIC_API_KEY"), ("oauth_token", "CLAUDE_CODE_OAUTH_TOKEN")])
def test_the_override_is_applied_without_the_marker(kind, extra_name):
    mod = _load({"AGENT_RUNTIME": "claude-code"})
    extra, drop = mod.auth_override_env_layers(_Override(kind))
    assert extra == {extra_name: "override-secret"}
    assert drop


def test_the_chat_route_does_not_report_an_ignored_override(monkeypatch):
    """The backend reads the response header as "honoured"; on the source the
    override is not, so the route must not accept it (and must not stamp it)."""
    from agent_server.routers import chat as chat_router
    from agent_server.services import execution_env

    request = SimpleNamespace(auth_override=_Override("api_key"))
    runtime = SimpleNamespace(supports_auth_override=True)

    monkeypatch.setattr(execution_env, "INITIAL_ENV", dict(_MANAGED))
    assert chat_router._accept_auth_override(request, runtime) is None

    monkeypatch.setattr(execution_env, "INITIAL_ENV", {"AGENT_RUNTIME": "claude-code"})
    assert chat_router._accept_auth_override(request, runtime) is request.auth_override


# --------------------------------------------------------------------------- #
# E11: extra secret prefixes from the baseline
# --------------------------------------------------------------------------- #

def _sanitizer(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("TRINITY_EXTRA_SECRET_PREFIXES", raising=False)
    else:
        monkeypatch.setenv("TRINITY_EXTRA_SECRET_PREFIXES", value)
    spec = importlib.util.spec_from_file_location(
        f"_sanitizer_ent1597_{len(sys.modules)}", _SANITIZER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_SECRET = "zq_ak_" + "Ab3-_x" * 7 + "Q"


def test_a_prefix_from_the_baseline_is_redacted(monkeypatch):
    mod = _sanitizer(monkeypatch, "zq_ak_, yy_tok_")
    out = mod.sanitize_text(f"calling with {_SECRET} now; yy_tok_{'k' * 20}")
    assert _SECRET not in out and "yy_tok_kkk" not in out
    assert out.count(mod.REDACTION_PLACEHOLDER) == 2


def test_without_the_setting_the_shape_is_not_known(monkeypatch):
    mod = _sanitizer(monkeypatch, None)
    assert _SECRET in mod.sanitize_text(f"calling with {_SECRET} now")


@pytest.mark.parametrize("bad", ["", "a", "zz", "x*", "(", "a" * 40, " "])
def test_a_prefix_that_would_redact_too_much_is_ignored(monkeypatch, bad):
    mod = _sanitizer(monkeypatch, bad)
    text = "an ordinary sentence about agents and their tokens: abcdefghijklmnopqrstuvwxyz"
    assert mod.sanitize_text(text) == text


def test_a_short_tail_after_the_prefix_is_not_a_secret(monkeypatch):
    mod = _sanitizer(monkeypatch, "zq_ak_")
    assert mod.sanitize_text("the zq_ak_short field") == "the zq_ak_short field"


# --------------------------------------------------------------------------- #
# Carry from checkpoint 2: execute_task sends a saved pin through _model_for_turn
# --------------------------------------------------------------------------- #

def _drive_execute_task(model):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from test_792_subscription_retry import _await, _resp_200, _switch_db, _walk_seam
    from services.task_execution_service import TaskExecutionService

    payloads: list = []

    async def _agent_post(agent_name, endpoint, payload, **kwargs):
        payloads.append(payload)
        return _resp_200()

    mock_db = MagicMock()
    mock_db.get_max_parallel_tasks.return_value = 3
    mock_db.get_execution.return_value = MagicMock(id="exec-1597", status="running")
    mock_db.update_execution_status.return_value = True
    admitted = MagicMock(state="admitted")
    capacity = MagicMock(acquire=AsyncMock(return_value=admitted), release=AsyncMock())
    circuit = MagicMock()
    circuit.allow_request.return_value = True
    activity = MagicMock(track_activity=AsyncMock(return_value="act-1"), complete_activity=AsyncMock())

    with (
        patch("services.task_execution_service.db", mock_db),
        patch("services.task_execution_service.get_capacity_manager", return_value=capacity),
        patch("services.task_execution_service.activity_service", activity),
        patch("services.task_execution_service.CircuitState", return_value=circuit),
        patch("services.task_execution_service.agent_post_with_retry", side_effect=_agent_post),
        patch("services.task_execution_service.dispatch_breaker_active", return_value=False),
        patch("services.task_execution_service._record_dispatch_terminal", AsyncMock()),
        patch("services.task_execution_service.platform_audit_service", MagicMock(log=AsyncMock())),
        patch("services.task_execution_service._resolve_agent_runtime", return_value="claude-code"),
        patch("services.subscription_auto_switch.db", _switch_db()),
        patch("services.subscription_auto_switch.ensure_serviceable_subscription", AsyncMock(return_value=None)),
        patch("services.subscription_auto_switch.advance_subscription_walk", _walk_seam(None)),
        patch("services.subscription_auto_switch.commit_subscription_walk", AsyncMock(return_value=None)),
        patch("services.subscription_auto_switch.notify_pool_exhausted", MagicMock()),
    ):
        _await(TaskExecutionService().execute_task(
            agent_name="test-agent", message="hello", triggered_by="schedule",
            execution_id="exec-1597", timeout_seconds=300, model=model))
    return payloads


class _LevelProvider:
    def agent_env(self, agent_name, runtime):
        return None

    def is_managed(self, agent_name):
        return agent_name == "test-agent"

    def resolve_model(self, agent_name, requested, *, stored, owner_tier):
        return "level-b" if stored else requested

    def on_other_choice(self, agent_name):
        return None


def test_execute_task_sends_a_saved_pin_at_the_agents_level():
    from services import model_source_provider as msp

    msp.register_provider(_LevelProvider())
    try:
        payloads = _drive_execute_task("claude-opus-5")
    finally:
        msp.clear_provider()
    assert payloads and payloads[0]["model"] == "level-b"


def test_execute_task_keeps_the_pin_with_no_provider():
    payloads = _drive_execute_task("claude-opus-5")
    assert payloads and payloads[0]["model"] == "claude-opus-5"
