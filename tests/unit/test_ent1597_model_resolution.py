"""trinity-enterprise#1597 — the managed model source seam: which model a turn runs on.

Checkpoint 2 of the seam. With a provider registered, a Claude Code agent on
the managed source picks a level, not a model:

T-M1  The resolver (`agent_model_service.resolve_default_model`) answers the
      provider's level for a managed agent; an explicit level passes the
      dispatch gate unchanged.
T-M2  A value the source refuses is refused at the dispatch gate with the
      provider's sentence, as a 422, before the turn is admitted — on /chat,
      /task and the session route.
T-M3  A stored pin (schedule, loop, reminder) naming a model runs at the
      level the provider answers for a stored value (ruling T-3 A), at the
      task execution path.
T-M4  With no provider registered, the gate, the resolver and the stored-pin
      path answer exactly as today.
T-M5  Non-Claude runtimes and the system agent never consult the provider.
T-M6  A provider that fails while checking a value lets the value through
      (the source stays the authority); it never 500s the request.
T-S7  Assigning a subscription and changing the platform-key setting tell the
      provider the agent was given another way to pay.

Related flow: docs/memory/feature-flows/agent-lifecycle.md
"""
from __future__ import annotations

import asyncio
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import services.chat_execution_service as _CE
import services.dispatch_admission_service as _DISPATCH
import services.model_source_provider as msp
import services.task_execution_service as _TES
from models import ChatMessageRequest, ParallelTaskRequest, SessionMessageRequest
from routers.chat import chat_with_agent as CHAT_ENDPOINT
from routers.chat import execute_parallel_task as TASK_ENDPOINT
from routers.sessions import send_session_message as SESSION_ENDPOINT
from services.agent_model_service import SOURCE_AGENT, resolve_default_model
from services.chat_signals import ChatAdmissionReplay
from services.model_catalog import InvalidModelError, validate_dispatch_model

pytestmark = pytest.mark.unit

_CHAT_MOD = sys.modules[TASK_ENDPOINT.__module__]
_SESSION_MOD = sys.modules[SESSION_ENDPOINT.__module__]

LEVELS = ("level-a", "level-b")
REFUSED = "This agent picks a level, not a model."


class _Provider:
    def __init__(self, managed=("agent1",), *, agent_level="level-b", fail=False):
        self.managed = set(managed)
        self.agent_level = agent_level
        self.fail = fail
        self.calls = []
        self.other_choice = []

    def agent_env(self, agent_name, runtime):
        return None

    def is_managed(self, agent_name):
        self.calls.append(("is_managed", agent_name))
        return agent_name in self.managed

    def resolve_model(self, agent_name, requested, *, stored, owner_tier):
        self.calls.append(("resolve_model", agent_name, requested, stored))
        if self.fail:
            raise RuntimeError("source cache unreadable")
        if agent_name not in self.managed:
            return None
        if requested in LEVELS:
            return requested
        if requested is None or stored:
            return self.agent_level
        raise InvalidModelError(REFUSED)

    def on_other_choice(self, agent_name):
        self.other_choice.append(agent_name)


@pytest.fixture(autouse=True)
def _inert():
    msp.clear_provider()
    yield
    msp.clear_provider()


def _admin():
    u = MagicMock()
    u.id = 1
    u.email = None
    u.username = "admin"
    u.role = "admin"
    u.agent_name = None
    u.mcp_key_id = None
    u.mcp_key_name = None
    return u


def _settings(default="claude-sonnet-4-6"):
    return SimpleNamespace(get_platform_default_model=lambda: default,
                           platform_default_model_is_saved=lambda: True)


def _db(stored=None):
    return SimpleNamespace(get_default_model_raw=lambda name: stored)


# --------------------------------------------------------------------------- #
# The dispatch gate, at the seam
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("raw,runtime", [
    (None, "claude-code"), ("", "claude-code"), ("  ", None), ("claude-sonnet-5", "claude-code"),
    ("sonnet[1m]", None), ("gpt-5.1-codex", "codex"), ("ollama/qwen3.6:27b", "opencode"),
])
def test_gate_without_provider_is_todays(raw, runtime):
    """T-M4: the seam's gate answers exactly what the catalog's gate answers."""
    assert msp.validate_dispatch("agent1", raw, runtime) == validate_dispatch_model(raw, runtime=runtime)


@pytest.mark.parametrize("raw,runtime", [("admin", "claude-code"), ("qwen", "opencode")])
def test_gate_without_provider_refuses_as_today(raw, runtime):
    with pytest.raises(InvalidModelError) as want:
        validate_dispatch_model(raw, runtime=runtime)
    with pytest.raises(InvalidModelError) as got:
        msp.validate_dispatch("agent1", raw, runtime)
    assert str(got.value) == str(want.value)


def test_gate_passes_a_level_for_a_managed_agent():
    """T-M1: a level is not a model id; the catalog alone would refuse it."""
    with pytest.raises(InvalidModelError):
        validate_dispatch_model("level-a", runtime="claude-code")
    msp.register_provider(_Provider())
    assert msp.validate_dispatch("agent1", " level-a ", "claude-code") == "level-a"


# Ruling 5 (2026-12-17 11:25Z) reverses the earlier assertion: a held row decides.
def test_gate_blank_asks_the_provider_for_a_managed_agent():
    p = _Provider()
    msp.register_provider(p)
    assert msp.validate_dispatch("agent1", "  ", "claude-code") == "level-b"
    assert [c for c in p.calls if c[0] == "resolve_model"]


def test_gate_refuses_a_model_for_a_managed_agent_with_the_providers_words():
    """T-M2: an interactive request naming a model is refused (ruling T-3 A)."""
    msp.register_provider(_Provider())
    with pytest.raises(InvalidModelError) as exc:
        msp.validate_dispatch("agent1", "claude-sonnet-5", "claude-code")
    assert str(exc.value) == REFUSED


def test_gate_asks_the_provider_about_an_interactive_value():
    p = _Provider()
    msp.register_provider(p)
    msp.validate_dispatch("agent1", "level-b", "claude-code")
    assert ("resolve_model", "agent1", "level-b", False) in p.calls


def test_gate_bounds_the_value_before_the_provider_sees_it():
    p = _Provider()
    msp.register_provider(p)
    with pytest.raises(InvalidModelError):
        msp.validate_dispatch("agent1", "z" * 5000, "claude-code")
    asked = [c for c in p.calls if c[0] == "resolve_model"]
    assert asked and len(asked[0][2]) <= 65


@pytest.mark.parametrize("agent,runtime", [("trinity-system", "claude-code")])
def test_gate_never_consults_the_provider_for_the_system_agent(agent, runtime):
    """T-M5 (the system agent only, since ruling 5)."""
    p = _Provider(managed=(agent,))
    msp.register_provider(p)
    raw = "ollama/qwen3.6:27b" if runtime == "opencode" else "claude-sonnet-5"
    if runtime in ("codex", "gemini-cli"):
        raw = "gpt-5.1-codex" if runtime == "codex" else "gemini-3-pro"
    assert msp.validate_dispatch(agent, raw, runtime) == validate_dispatch_model(raw, runtime=runtime)
    assert p.calls == []


# Ruling 5 (2026-12-17 11:25Z) reverses the earlier assertion: a held row decides.
@pytest.mark.parametrize("runtime,raw", [("codex", "gpt-5.1-codex"), ("gemini-cli", "gemini-3-pro"),
                                         ("opencode", "ollama/qwen3.6:27b")])
def test_gate_asks_the_provider_for_a_held_row_on_any_runtime(runtime, raw):
    p = _Provider(managed=("agent1",))
    msp.register_provider(p)
    with pytest.raises(InvalidModelError):
        msp.validate_dispatch("agent1", raw, runtime)
    assert [c for c in p.calls if c[0] == "resolve_model"]


# Ruling 5 (2026-12-17 11:25Z) reverses the earlier assertion: a held row decides.
def test_gate_refuses_when_the_provider_fails():
    """T-M6, reversed by ruling 5: a failed check refuses in a sentence."""
    msp.register_provider(_Provider(fail=True))
    with pytest.raises(InvalidModelError):
        msp.validate_dispatch("agent1", "level-a", "claude-code")


def test_gate_for_an_unmanaged_agent_with_a_provider_is_todays():
    p = _Provider(managed=())
    msp.register_provider(p)
    assert msp.validate_dispatch("agent1", "claude-sonnet-5", "claude-code") == "claude-sonnet-5"
    with pytest.raises(InvalidModelError):
        msp.validate_dispatch("agent1", "level-a", "claude-code")


# --------------------------------------------------------------------------- #
# The gate on the real routes
# --------------------------------------------------------------------------- #
def _call_chat(request):
    return asyncio.run(CHAT_ENDPOINT(
        request=request, name="agent1", current_user=_admin(),
        x_source_agent=None, x_via_mcp=None, idempotency_key="k1",
    ))


@contextmanager
def _chat_env():
    admit = AsyncMock(return_value=ChatAdmissionReplay(
        execution_id="exec1", in_flight=False, snapshot={"ok": True}))
    with patch.object(_CHAT_MOD, "get_agent_container", return_value=MagicMock(status="running")), \
         patch.object(_CHAT_MOD, "get_agent_runtime", return_value="claude-code"), \
         patch.object(_DISPATCH, "admit_chat_request", admit):
        yield admit


def test_chat_route_passes_a_level_for_a_managed_agent():
    msp.register_provider(_Provider())
    with _chat_env() as admit:
        _call_chat(ChatMessageRequest(message="hi", model="level-a"))
    assert admit.await_args.kwargs["request"].model == "level-a"


def test_chat_route_refuses_a_model_for_a_managed_agent_before_admission():
    msp.register_provider(_Provider())
    with _chat_env() as admit:
        with pytest.raises(Exception) as exc:
            _call_chat(ChatMessageRequest(message="hi", model="claude-sonnet-5"))
    assert getattr(exc.value, "status_code", None) == 422
    assert exc.value.detail == REFUSED
    admit.assert_not_awaited()


def _call_task(request):
    return asyncio.run(TASK_ENDPOINT(
        request=request, name="agent1", current_user=_admin(),
        x_source_agent=None, x_via_mcp=None, idempotency_key="k1",
        x_event_trigger=None, x_internal_secret=None,
    ))


def test_task_route_refuses_a_model_for_a_managed_agent():
    msp.register_provider(_Provider())
    begin = MagicMock()
    with patch.object(_CHAT_MOD, "get_agent_container", return_value=MagicMock(status="running")), \
         patch.object(_CHAT_MOD, "get_agent_runtime", return_value="claude-code"), \
         patch.object(_DISPATCH, "idempotency_service", MagicMock(begin=begin)), \
         patch.object(_CE, "idempotency_service", MagicMock(begin=begin)):
        with pytest.raises(Exception) as exc:
            _call_task(ParallelTaskRequest(message="hi", model="claude-sonnet-5"))
    assert getattr(exc.value, "status_code", None) == 422
    assert exc.value.detail == REFUSED
    begin.assert_not_called()


def test_session_route_refuses_a_model_for_a_managed_agent():
    msp.register_provider(_Provider())
    db = MagicMock()
    db.get_session.return_value = MagicMock(id="sess1", user_id=1, agent_name="agent1",
                                            subscription_id=None)
    with patch.object(_SESSION_MOD, "is_session_tab_enabled", return_value=True), \
         patch.object(_SESSION_MOD, "get_agent_runtime", return_value="claude-code"), \
         patch.object(_SESSION_MOD, "db", db):
        with pytest.raises(Exception) as exc:
            asyncio.run(SESSION_ENDPOINT(name="agent1", session_id="sess1",
                                         body=SessionMessageRequest(message="hi", model="claude-sonnet-5"),
                                         current_user=_admin()))
    assert getattr(exc.value, "status_code", None) == 422
    db.add_session_message.assert_not_called()


# --------------------------------------------------------------------------- #
# The resolver
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("stored", [None, "claude-opus-5", "nonsense"])
def test_resolver_without_provider_is_todays(stored):
    """T-M4: the resolver reads the stored default exactly as before."""
    got = resolve_default_model("agent1", runtime="claude-code", db_ops=_db(stored), settings=_settings())
    msp.register_provider(_Provider(managed=()))
    again = resolve_default_model("agent1", runtime="claude-code", db_ops=_db(stored), settings=_settings())
    assert got == again
    assert got.model == ("claude-opus-5" if stored == "claude-opus-5" else "claude-sonnet-4-6")


@pytest.mark.parametrize("stored", [None, "claude-opus-5", "level-a"])
def test_resolver_answers_the_providers_level_for_a_managed_agent(stored):
    """T-M1 / T-3 A: the agent's own default is a stored value; a model there
    runs at the agent's level, a level there is kept."""
    p = _Provider()
    msp.register_provider(p)
    got = resolve_default_model("agent1", runtime="claude-code", db_ops=_db(stored), settings=_settings())
    assert got.model == ("level-a" if stored == "level-a" else "level-b")
    assert got.source == SOURCE_AGENT  # so /chat sends it rather than leaving the agent's own
    assert got.refused_reason is None
    assert ("resolve_model", "agent1", stored, True) in p.calls


def test_resolver_never_consults_the_provider_off_claude():
    p = _Provider()
    msp.register_provider(p)
    got = resolve_default_model("agent1", runtime="codex", db_ops=_db(None), settings=_settings())
    assert got.model is None and p.calls == []


# Ruling 5 (2026-12-17 11:25Z) reverses the earlier assertion: a held row decides.
def test_resolver_refuses_when_the_provider_fails():
    msp.register_provider(_Provider(fail=True))
    with pytest.raises(InvalidModelError):
        resolve_default_model("agent1", runtime="claude-code", db_ops=_db(None), settings=_settings())


# --------------------------------------------------------------------------- #
# A stored pin on the task path (schedule, loop, reminder) — T-M3
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("pin,want", [("claude-opus-5", "level-b"), ("level-a", "level-a")])
def test_stored_pin_runs_at_the_agents_level(pin, want):
    msp.register_provider(_Provider())
    assert msp.stored_pin_model("agent1", "claude-code", pin) == want


@pytest.mark.parametrize("pin", [None, "claude-opus-5", "level-a"])
def test_stored_pin_without_provider_is_kept(pin):
    assert msp.stored_pin_model("agent1", "claude-code", pin) == pin
    msp.register_provider(_Provider(managed=()))
    assert msp.stored_pin_model("agent1", "claude-code", pin) == pin


# Ruling 5 (2026-12-17 11:25Z) reverses the earlier assertion: a held row decides.
def test_stored_pin_refused_when_the_provider_fails():
    msp.register_provider(_Provider(fail=True))
    with pytest.raises(InvalidModelError):
        msp.stored_pin_model("agent1", "claude-code", "claude-opus-5")


def test_task_service_sends_the_level_for_a_stored_model_pin():
    """The production hand-off: execute_task's model reaches the agent through
    `_model_for_turn`, which applies the stored-pin rule."""
    msp.register_provider(_Provider())
    with patch.object(_TES, "_resolve_agent_runtime", return_value="claude-code"):
        assert _TES._model_for_turn("agent1", "claude-opus-5") == "level-b"
        assert _TES._model_for_turn("other", "claude-opus-5") == "claude-opus-5"
    msp.clear_provider()
    with patch.object(_TES, "_resolve_agent_runtime", return_value="claude-code"):
        assert _TES._model_for_turn("agent1", "claude-opus-5") == "claude-opus-5"


# --------------------------------------------------------------------------- #
# T-S7 — another way to pay takes the agent off the source
# --------------------------------------------------------------------------- #
def test_on_other_choice_is_inert_without_provider():
    msp.on_other_choice("agent1")  # no raise


def test_on_other_choice_failure_is_contained():
    p = _Provider()
    p.on_other_choice = MagicMock(side_effect=RuntimeError("down"))
    msp.register_provider(p)
    msp.on_other_choice("agent1")  # logged, never raised: the other choice already wins


def test_api_key_setting_tells_the_provider():
    from services.agent_service import api_key as api_key_mod

    p = _Provider()
    msp.register_provider(p)
    db = MagicMock()
    db.can_user_share_agent.return_value = True
    with patch.object(api_key_mod, "db", db), \
         patch.object(api_key_mod, "agent_may_reach", return_value=True), \
         patch.object(api_key_mod, "get_agent_container", return_value=MagicMock()):
        asyncio.run(api_key_mod.update_agent_api_key_setting_logic(
            "agent1", {"use_platform_api_key": True}, _admin(), MagicMock()))
    db.set_use_platform_api_key.assert_called_once_with("agent1", True)
    assert p.other_choice == ["agent1"]


def test_api_key_setting_refused_does_not_tell_the_provider():
    from services.agent_service import api_key as api_key_mod

    p = _Provider()
    msp.register_provider(p)
    db = MagicMock()
    db.can_user_share_agent.return_value = True
    with patch.object(api_key_mod, "db", db), \
         patch.object(api_key_mod, "agent_may_reach", return_value=True), \
         patch.object(api_key_mod, "get_agent_container", return_value=MagicMock()):
        with pytest.raises(Exception):
            asyncio.run(api_key_mod.update_agent_api_key_setting_logic(
                "agent1", {}, _admin(), MagicMock()))
    assert p.other_choice == []


def test_subscription_assign_tells_the_provider():
    import routers.subscriptions as subs
    import services.subscription_auto_switch as sas

    p = _Provider()
    msp.register_provider(p)
    db = MagicMock()
    db.get_subscription_by_name.return_value = SimpleNamespace(id="s1", name="team")
    db.get_agent_subscription_id.return_value = None

    class _Lock:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    class _Stop(Exception):
        pass

    async def _lock(name):
        return _Lock()

    # Stop at the first log line after the assignment, before the container work.
    with patch.object(subs, "db", db), \
         patch.object(subs, "assert_agent_owner", return_value=None), \
         patch.object(sas, "agent_switch_lock", _lock), \
         patch.object(subs, "logger", MagicMock(info=MagicMock(side_effect=_Stop))):
        with pytest.raises(Exception):
            asyncio.run(subs.assign_subscription_to_agent("agent1", subscription_name="team",
                                                          request=None, current_user=_admin()))
    db.assign_subscription_to_agent.assert_called_once_with("agent1", "s1")
    assert p.other_choice == ["agent1"]
