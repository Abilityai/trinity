"""abilityai/trinity-enterprise#1597 checkpoint 5: a managed model source's refusal on the backend.

The agent server answers a refusal of the managed model source 400
``error_code: "model_source_refused"`` with the message
``Model source refused the call (<status>, <code>): <sentence>`` (checkpoint 4,
addendum 08:20Z (b) for ``unreachable``). On the backend (amendment E9):

- it is never an auth failure: ``classify_switch_failure`` answers None, and
  ``failure_classifier.is_auth_failure`` (backend AND the scheduler's
  byte-identical copy) reads the ``[model_source_refused]`` tag, never the words;
- the task, chat, callback and pull paths code it ``MODEL_SOURCE_REFUSED``, never
  AUTH (so the dispatch breaker never counts it), and never start a
  subscription walk;
- the stored error text is always ``[model_source_refused] <sentence>``, where
  the sentence is the provider's, written at once for every code (ruling T-9:
  busy and rate-limited too, no hold-back);
- a managed agent is never offered the platform key as a per-turn override and
  its walk records nothing;
- the fleet auth report has a ``managed`` bucket only when a provider is
  registered;
- a provider can add secret prefixes to the backend sanitizer (E11).

With no provider registered every existing answer is unchanged. The codes here
are invented; the real set is the provider's.
"""
from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

import services.model_source_provider as msp
from services import failure_classifier
from services.execution_envelope import TaskExecutionErrorCode

pytestmark = pytest.mark.unit

# `test_792_subscription_retry` (the execute_task harness) sits beside this file.
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

_REPO = Path(__file__).resolve().parents[2]
_SCHEDULER_CLASSIFIER = _REPO / "src" / "scheduler" / "failure_classifier.py"

# What a current agent image sends (checkpoint 4's detail, this checkpoint's text).
AGENT_403 = ("Model source refused the call (403, level_missing): Failed to authenticate, "
             "this level is forbidden on the plan.")
AGENT_429 = "Model source refused the call (429, caller_busy): Calls are coming too fast."
AGENT_UNREACHABLE = ("Model source refused the call (503, unreachable): The model service "
                     "could not be reached. Try again in a minute.")
TAGGED = "[model_source_refused] Unauthorized: 403 forbidden words from a person's sentence"


def _typed(status_code: int, message: str, code: str = "level_missing", status: int = 403):
    return httpx.Response(400 if status_code is None else status_code, json={"detail": {
        "message": message, "error_code": "model_source_refused",
        "source_status": status, "source_code": code}})


class _Provider:
    def __init__(self, managed=("agent1",), prefixes=None):
        self.managed = set(managed)
        self.prefixes = prefixes
        self.described = []

    def agent_env(self, agent_name, runtime):
        return None

    def is_managed(self, agent_name):
        return agent_name in self.managed

    def resolve_model(self, agent_name, requested, *, stored, owner_tier):
        return None

    def on_other_choice(self, agent_name):
        pass

    def describe_refusal(self, agent_name, refusal):
        self.described.append((agent_name, dict(refusal)))
        return f"Words for {refusal.get('source_code')} ({refusal.get('source_status')})."

    def secret_prefixes(self):
        return list(self.prefixes or [])


@pytest.fixture(autouse=True)
def _no_provider():
    msp.clear_provider()
    yield
    msp.clear_provider()
    try:
        from utils import credential_sanitizer
        credential_sanitizer.clear_extra_secret_prefixes()
    except AttributeError:
        pass


@pytest.fixture
def provider():
    p = _Provider()
    msp.register_provider(p)
    return p


def _scheduler_classifier():
    spec = importlib.util.spec_from_file_location("_sched_fc_1597", _SCHEDULER_CLASSIFIER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# --------------------------------------------------------------------------- #
# The classifier, both copies
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("copy", ["backend", "scheduler"])
@pytest.mark.parametrize("text", [TAGGED, AGENT_403, f"[auth] {AGENT_403}",
                                  f"[model_source_refused] {AGENT_403}"])
def test_a_refusal_is_never_auth(copy, text):
    fc = failure_classifier if copy == "backend" else _scheduler_classifier()
    assert fc.is_model_source_refusal(text)
    assert not fc.is_auth_failure(text)


@pytest.mark.parametrize("copy", ["backend", "scheduler"])
def test_quoting_the_words_elsewhere_keeps_auth(copy):
    fc = failure_classifier if copy == "backend" else _scheduler_classifier()
    quoted = "401 unauthorized: the log said Model source refused the call earlier"
    assert not fc.is_model_source_refusal(quoted)
    assert fc.is_auth_failure(quoted)


def test_classify_switch_failure():
    from services.execution_classification import classify_switch_failure

    assert classify_switch_failure(_typed(400, AGENT_403)) is None
    # A refusal text on a status the rule reads as auth (an older reading).
    assert classify_switch_failure(httpx.Response(503, json={"detail": AGENT_403})) is None
    assert classify_switch_failure(httpx.Response(403, json={"detail": AGENT_429})) is None
    # Today's answers are kept.
    assert classify_switch_failure(httpx.Response(503, json={"detail": "unavailable"})) == "auth"
    assert classify_switch_failure(httpx.Response(429, json={"detail": "rate"})) == "rate_limit"


# --------------------------------------------------------------------------- #
# The agent's text and the seam's parse agree (one contract, three paths)
# --------------------------------------------------------------------------- #

def test_the_agent_detail_parses_on_the_backend(monkeypatch):
    from agent_server.services import error_classifier, execution_env

    for k, v in {"AGENT_RUNTIME": "claude-code", "TRINITY_MODEL_SOURCE": "managed",
                 "TRINITY_MODEL_SOURCE_CODES": "caller_busy"}.items():
        monkeypatch.setitem(execution_env.INITIAL_ENV, k, v)
    refusal = error_classifier.model_source_refusal(
        None, "API Error: Request rejected (429) · Calls are coming too fast. [caller_busy]")
    detail = error_classifier.model_source_refusal_detail(refusal)
    parsed = msp.parse_refusal(detail["message"])
    assert parsed == {"source_status": 429, "source_code": "caller_busy",
                      "message": "Calls are coming too fast."}
    unreachable = error_classifier.model_source_refusal_detail(
        error_classifier.model_source_refusal(None, "API Error: Connection error."))
    assert msp.parse_refusal(unreachable["message"])["source_code"] == "unreachable"
    assert msp.parse_refusal(unreachable["message"])["source_status"] is None


def test_row_text_without_a_provider_is_the_sentence_tagged():
    assert msp.refusal_row_text("agent1", AGENT_429) == (
        "[model_source_refused] Calls are coming too fast.")
    # Idempotent: a stored text is not tagged twice.
    once = msp.refusal_row_text("agent1", AGENT_429)
    assert msp.refusal_row_text("agent1", once) == once


def test_row_text_is_the_providers_words_at_once_for_every_code(provider):
    """T-9: busy and rate-limited are described on the execution at once."""
    assert msp.refusal_row_text("agent1", AGENT_429) == (
        "[model_source_refused] Words for caller_busy (429).")
    assert provider.described[-1] == ("agent1", {
        "source_status": 429, "source_code": "caller_busy",
        "message": "Calls are coming too fast."})


def test_a_failing_provider_falls_back_to_the_sentence(provider, monkeypatch):
    monkeypatch.setattr(provider, "describe_refusal", MagicMock(side_effect=RuntimeError("x")))
    assert msp.refusal_row_text("agent1", AGENT_429) == (
        "[model_source_refused] Calls are coming too fast.")


# --------------------------------------------------------------------------- #
# Task path, end to end through execute_task
# --------------------------------------------------------------------------- #

def _resp_typed(message, code="caller_busy", status=429):
    from test_792_subscription_retry import _resp

    return _resp(400, {"detail": {"message": message, "error_code": "model_source_refused",
                                  "source_status": status, "source_code": code}})


def test_task_path_codes_it_and_never_walks(provider):
    from test_792_subscription_retry import _run

    from services.task_execution_service import TaskExecutionStatus

    fallback = AsyncMock(return_value={"switched": True})
    with patch("services.subscription_auto_switch.fallback_to_api_key", fallback):
        result, ctx = _run(responses=[_resp_typed(AGENT_429)],
                           switch_result={"switched": True, "new_subscription": "sub-b"})
    assert result.status == TaskExecutionStatus.FAILED
    assert ctx.agent_call_count == 1
    ctx.switch.assert_not_awaited()
    fallback.assert_not_awaited()
    assert result.error_code.value == "model_source_refused"
    assert result.error.startswith("[model_source_refused] Words for caller_busy (429).")


def test_task_path_an_older_reading_503_is_not_auth():
    """No provider: the text alone keeps it off the auth path."""
    from test_792_subscription_retry import _resp, _run

    handle = AsyncMock(return_value=None)
    with patch("services.subscription_auto_switch.handle_subscription_failure", handle):
        result, ctx = _run(responses=[_resp(503, {"detail": AGENT_403})],
                           switch_result={"switched": True, "new_subscription": "sub-b"})
    ctx.switch.assert_not_awaited()
    handle.assert_not_awaited()  # the except-handler's own SUB-003 gate (E9)
    assert result.error_code.value == "model_source_refused"
    assert result.error.startswith("[model_source_refused] ")


# --------------------------------------------------------------------------- #
# Chat path
# --------------------------------------------------------------------------- #

def test_chat_classifies_before_auth_and_billing():
    from services.chat_execution_service import _classify_agent_http_failure

    for status in (400, 403, 429, 503):
        assert _classify_agent_http_failure(status, AGENT_403, _typed(status, AGENT_403)) == (
            TaskExecutionErrorCode.MODEL_SOURCE_REFUSED)
    assert _classify_agent_http_failure(503, "unavailable") == TaskExecutionErrorCode.AUTH


@pytest.mark.asyncio
async def test_chat_answers_400_and_never_switches(monkeypatch):
    from services.chat_execution_service import (
        ERROR_CODE_HEADER,
        ChatDispatchError,
        _apply_sub003_autoswitch,
    )

    switch = AsyncMock(return_value={"new_subscription": "sub-b"})
    fake = SimpleNamespace(handle_subscription_failure=switch,
                           is_auth_failure=failure_classifier.is_auth_failure)
    monkeypatch.setitem(sys.modules, "services.subscription_auto_switch", fake)
    with pytest.raises(ChatDispatchError) as exc:
        await _apply_sub003_autoswitch("agent1", TAGGED, 400, response=_typed(400, TAGGED))
    switch.assert_not_awaited()
    assert exc.value.status_code == 400
    assert exc.value.headers == {ERROR_CODE_HEADER: "model_source_refused"}
    assert "[model_source_refused]" not in str(exc.value.detail)


def test_chat_task_result_answers_400():
    from services.chat_execution_service import ChatDispatchError, _map_task_failure

    result = SimpleNamespace(status="failed", error=TAGGED,
                             error_code=TaskExecutionErrorCode.MODEL_SOURCE_REFUSED)
    with patch("services.chat_execution_service.idempotency_service"):
        with pytest.raises(ChatDispatchError) as exc:
            _map_task_failure("agent1", result, idem=None)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_chat_row_is_tagged(provider):
    """The FAILED row of a chat turn carries the provider's words, tagged."""
    import services.chat_execution_service as ce

    resp = _typed(400, AGENT_429, code="caller_busy", status=429)
    err = httpx.HTTPStatusError("HTTP 400", request=MagicMock(), response=resp)
    mock_db = MagicMock()
    mock_db.get_execution.return_value = None
    mock_db.update_execution_status.return_value = True
    with (
        patch.object(ce, "db", mock_db),
        patch.object(ce, "activity_service", MagicMock(complete_activity=AsyncMock())),
        patch.object(ce, "_spawn_chat_terminal_report", MagicMock()),
    ):
        with pytest.raises(ce.ChatDispatchError) as exc:
            await ce._finalize_http_failure(
                name="agent1", e=err, task_execution_id="exec-1",
                chat_activity_id="act-1", collaboration_activity_id=None)
    assert exc.value.status_code == 400
    written = mock_db.update_execution_status.call_args.kwargs["result"].error
    assert written == "[model_source_refused] Words for caller_busy (429)."


# --------------------------------------------------------------------------- #
# Callback and pull paths
# --------------------------------------------------------------------------- #

def _payload(code, error):
    return SimpleNamespace(status="failed", error_code=code, terminal_reason="error",
                           error=error, response=None, metadata={}, execution_log=None,
                           session_id=None, cost=None, context_used=None, context_max=None)


@pytest.mark.parametrize("code", ["model_source_refused", "auth"])
def test_callback_codes_and_tags_it(code):
    from services.execution_envelope import terminal_from_callback_payload

    env = terminal_from_callback_payload(_payload(code, AGENT_429), "exec-1")
    assert env.error_code == TaskExecutionErrorCode.MODEL_SOURCE_REFUSED
    assert env.error == "[model_source_refused] Calls are coming too fast."


def test_callback_without_a_refusal_is_todays():
    from services.execution_envelope import terminal_from_callback_payload

    env = terminal_from_callback_payload(_payload("auth", "token expired"), "exec-1")
    assert env.error_code == TaskExecutionErrorCode.AUTH
    assert env.error == "token expired"


def test_pull_codes_it_and_never_switches():
    from models import PullTaskResultRequest
    from services.pull_coordination_service import (
        _recode_credential_independent_auth,
        _switch_failure_kind,
    )

    req = PullTaskResultRequest(claim_token="t", status="failed", error_code="model_source_refused")
    assert req.error_code == "model_source_refused"
    assert _switch_failure_kind("model_source_refused", AGENT_429) is None
    assert _switch_failure_kind("auth", f"[auth] {AGENT_403}") is None
    assert _switch_failure_kind("billing", AGENT_429) is None
    assert _recode_credential_independent_auth("auth", AGENT_403) == "model_source_refused"
    assert _switch_failure_kind("auth", "token expired") == "auth"


def test_pull_row_text_is_tagged_once(provider):
    from services.pull_coordination_service import _pull_error_text

    assert _pull_error_text("agent1", "model_source_refused", AGENT_429) == (
        "[model_source_refused] Words for caller_busy (429).")
    assert _pull_error_text("agent1", "auth", "token expired") == "[auth] token expired"


# --------------------------------------------------------------------------- #
# Walk and override guards
# --------------------------------------------------------------------------- #

def _rung_env():
    container = SimpleNamespace(labels={"trinity.agent-runtime": "claude-code"})
    return (
        patch("services.subscription_auto_switch.is_api_key_fallback_enabled", return_value=True),
        patch("services.docker_service.get_agent_container", return_value=container),
        patch("services.subscription_auto_switch.db", MagicMock(get_use_platform_api_key=MagicMock(return_value=True))),
        patch("services.settings_service.get_anthropic_api_key", return_value="sk-platform"),
        patch("services.subscription_auto_switch.is_api_key_recently_refused", return_value=False),
    )


def _with(patches, fn):
    for p in patches:
        p.start()
    try:
        return fn()
    finally:
        for p in reversed(patches):
            p.stop()


def test_the_platform_key_is_never_offered_to_a_managed_agent(provider):
    from services.subscription_auto_switch import api_key_rung

    assert _with(_rung_env(), lambda: api_key_rung("agent1")) is None
    # Another agent on the same instance is offered it as today.
    assert _with(_rung_env(), lambda: api_key_rung("agent2")).kind == "api_key"


def test_without_a_provider_the_key_is_offered_as_today():
    from services.subscription_auto_switch import api_key_rung

    assert _with(_rung_env(), lambda: api_key_rung("agent1")).kind == "api_key"


def test_a_managed_walk_records_nothing_and_stops(provider):
    import services.subscription_auto_switch as sas

    walk = sas.SubscriptionWalk(agent_name="agent1", interactive=False)
    walk.active = sas.Rung(kind="api_key", credential="sk-platform")
    sw_db = MagicMock()
    with (
        patch.object(sas, "db", sw_db),
        patch.object(sas, "record_api_key_refusal") as refusal,
    ):
        nxt = asyncio.run(sas.advance_subscription_walk(walk, failure_kind="auth"))
    assert nxt is None
    refusal.assert_not_called()
    sw_db.record_rate_limit_event.assert_not_called()
    assert walk.stop_reason == "managed"


# --------------------------------------------------------------------------- #
# Fleet auth report
# --------------------------------------------------------------------------- #

def _report():
    import routers.ops as ops

    agents = [SimpleNamespace(name="agent1", status="running", runtime="claude-code"),
              SimpleNamespace(name="agent2", status="running", runtime="claude-code")]
    ops_db = MagicMock()
    ops_db.get_agent_owner.return_value = {"is_system": False}
    ops_db.get_agent_subscription.return_value = None
    ops_db.get_use_platform_api_key.return_value = True
    ops_db.list_subscriptions_with_agents.return_value = []
    with (
        patch.object(ops, "assert_admin", MagicMock()),
        patch.object(ops, "list_all_agents_fast", return_value=agents),
        patch.object(ops, "db", ops_db),
    ):
        return asyncio.run(ops.get_auth_report(MagicMock(), MagicMock()))


def test_auth_report_without_a_provider_is_todays():
    report = _report()
    assert set(report["by_auth_mode"]) == {"subscription", "api_key", "not_configured"}
    assert set(report["summary"]) == {"total_agents", "using_subscription", "using_api_key",
                                      "not_configured", "subscription_count"}
    assert [a["name"] for a in report["by_auth_mode"]["api_key"]] == ["agent1", "agent2"]


def test_auth_report_has_a_managed_bucket_with_a_provider(provider):
    report = _report()
    assert [a["name"] for a in report["by_auth_mode"]["managed"]] == ["agent1"]
    assert [a["name"] for a in report["by_auth_mode"]["api_key"]] == ["agent2"]
    assert report["summary"]["using_managed"] == 1


# --------------------------------------------------------------------------- #
# E11, backend half: the provider's secret prefixes reach the sanitizer
# --------------------------------------------------------------------------- #

def test_provider_prefixes_are_redacted_on_the_backend():
    from utils.credential_sanitizer import sanitize_text

    secret = "zq_kx_" + "A1b2C3d4E5f6G7h8I9j0K1"
    assert secret in sanitize_text(f"key {secret} here")
    msp.register_provider(_Provider(prefixes=["zq_kx_", "x", ""]))
    out = sanitize_text(f"key {secret} here")
    assert secret not in out
    # A blank or one-letter prefix redacts nothing ordinary.
    assert sanitize_text("x marks the spot, xylophone") == "x marks the spot, xylophone"
