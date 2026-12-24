"""abilityai/trinity-enterprise#1893: a turn of an agent on the managed model
source whose running container lost the source is refused before dispatch,
in a sentence the owner can act on.

Without this, the agent got the source's bare level as its model and the
runtime answered with a shape error that names a provider prefix, and the
Workspace showed "couldn't respond, try again", which cannot work.

Driven at each surface's own layer: the seam (`validate_dispatch`,
`stored_pin_model`, `managed_default_model`), the real chat route (422
detail) and the real `execute_task` (the run ends failed with the sentence
as its row text, nothing sent to the agent). The Workspace reads the run's
`refusal_sentence` for the owner (`client_portal.service`, #1865), so the
sentence that reaches the result's `error` is the one the owner reads.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import services.model_source_provider as msp
from models import ChatMessageRequest, TaskExecutionStatus
from services.model_catalog import InvalidModelError
from unit.test_2328_per_task_max_turns_wire import _wire, chat_layer  # noqa: F401
from unit.test_ent1597_model_resolution import _CHAT_MOD, _DISPATCH, _call_chat

pytestmark = pytest.mark.unit

SENTENCE = ("This agent lost its connection to the included models after an update. "
            "Restart the agent to fix it.")
ON_SOURCE = {"TRINITY_MODEL_SOURCE": "managed", "TRINITY_MODEL_SOURCE_MODEL": "level-b"}
STRIPPED = {"AGENT_RUNTIME": "opencode"}


class _Provider:
    def __init__(self, managed=("agent1", "agent-2328")):
        self.managed = set(managed)

    def agent_env(self, agent_name, runtime):
        return None

    def is_managed(self, agent_name):
        return agent_name in self.managed

    def resolve_model(self, agent_name, requested, *, stored, owner_tier):
        return "level-b" if agent_name in self.managed else None

    def on_other_choice(self, agent_name):
        pass

    def describe_refusal(self, agent_name, refusal):
        # As the real provider does for a code it has no words for.
        return "The model source refused this call."


@pytest.fixture(autouse=True)
def _provider(monkeypatch):
    msp.clear_provider()
    msp.register_provider(_Provider())
    yield
    msp.clear_provider()


def _container(monkeypatch, env):
    seen = []

    def _reader(name):
        seen.append(name)
        return env

    monkeypatch.setattr(msp, "container_env_reader", _reader)
    return seen


# --------------------------------------------------------------------------- #
# The seam
# --------------------------------------------------------------------------- #

def _check(name="agent1", runtime="opencode", **kw):
    return asyncio.run(msp.check_turn(name, runtime, **kw))


@pytest.fixture(autouse=True)
def _restart_fixes_it(monkeypatch):
    """Default: a restart would put the agent back on the source."""
    monkeypatch.setattr(msp, "restart_carries_source", lambda name, runtime: True)


def test_a_stripped_container_refuses_the_turn(monkeypatch):
    _container(monkeypatch, STRIPPED)
    with pytest.raises(InvalidModelError) as err:
        _check()
    assert str(err.value) == SENTENCE
    assert err.value.row_text == f"{msp.REFUSED_TAG} {SENTENCE}"


@pytest.mark.parametrize("call", [
    lambda: msp.validate_dispatch("agent1", None, "opencode"),
    lambda: msp.validate_dispatch("agent1", "level-b", "opencode"),
    lambda: msp.stored_pin_model("agent1", "opencode", "level-b"),
    lambda: msp.managed_default_model("agent1", "opencode", None),
])
def test_the_model_resolvers_never_read_the_container(monkeypatch, call):
    """Review finding 4: a settings read of the agent's model resolves the
    level and touches no Docker, so it never answers the refusal (or a 500)."""
    seen = _container(monkeypatch, STRIPPED)
    assert call() == "level-b"
    assert seen == []


def test_the_sentence_names_no_model_and_no_provider_prefix():
    assert "level" not in SENTENCE and "/" not in SENTENCE and "prefix" not in SENTENCE
    assert msp.SOURCE_NOT_IN_CONTAINER == SENTENCE


def test_a_container_on_the_source_runs(monkeypatch):
    _container(monkeypatch, dict(STRIPPED, **ON_SOURCE))
    _check()


def test_an_unreadable_container_lets_the_turn_go_on(monkeypatch):
    """No container or Docker unreadable: the agent's own error stands."""
    _container(monkeypatch, None)
    _check()


def test_an_agent_off_the_source_is_never_read(monkeypatch):
    seen = _container(monkeypatch, STRIPPED)
    _check("other")
    assert seen == []


# --------------------------------------------------------------------------- #
# Review finding 2: refuse only where a restart can fix it
# --------------------------------------------------------------------------- #

def test_a_runtime_a_restart_cannot_put_on_the_source_is_not_refused(monkeypatch):
    """A Claude Code agent with a subscription, never taken off the record: a
    restart builds it on the subscription, so "Restart the agent" would be
    false. The turn goes on as before this change, and nothing is read."""
    monkeypatch.setattr(msp, "restart_carries_source", msp._restart_carries_source)
    import types, sys
    stub = types.SimpleNamespace(db=types.SimpleNamespace(get_agent_subscription_id=lambda n: "sub-1"))
    monkeypatch.setitem(sys.modules, "database", stub)
    seen = _container(monkeypatch, {})
    _check(runtime="claude-code")
    assert seen == []


@pytest.mark.parametrize("runtime,subscription,expected", [
    ("opencode", "sub-1", True),       # subscriptions are Claude-only
    ("claude-code", None, True),
    ("claude-code", "sub-1", False),
    ("claude", "sub-1", False),
    ("gemini", None, False),           # no env path for the source
])
def test_restart_carries_source(monkeypatch, runtime, subscription, expected):
    import types, sys
    stub = types.SimpleNamespace(db=types.SimpleNamespace(get_agent_subscription_id=lambda n: subscription))
    monkeypatch.setitem(sys.modules, "database", stub)
    assert msp._restart_carries_source("agent1", runtime) is expected


def test_an_unreadable_subscription_fails_open_to_the_old_behaviour(monkeypatch):
    import types, sys

    def boom(n):
        raise RuntimeError("db down")
    monkeypatch.setitem(sys.modules, "database", types.SimpleNamespace(
        db=types.SimpleNamespace(get_agent_subscription_id=boom)))
    assert msp._restart_carries_source("agent1", "claude-code") is False


# --------------------------------------------------------------------------- #
# Review finding 3: one read per turn, off the event loop's thread
# --------------------------------------------------------------------------- #

def test_the_read_runs_off_the_event_loop_thread(monkeypatch):
    import threading
    where = {}

    def reader(name):
        where["reader"] = threading.get_ident()
        return dict(ON_SOURCE)

    monkeypatch.setattr(msp, "container_env_reader", reader)

    async def turn():
        where["loop"] = threading.get_ident()
        await msp.check_turn("agent1", "opencode")

    asyncio.run(turn())
    assert where["reader"] != where["loop"]


def test_a_route_then_its_run_read_once(monkeypatch):
    seen = _container(monkeypatch, dict(ON_SOURCE))

    async def turn():
        await msp.check_turn("agent1", "opencode")                    # the route
        await msp.check_turn("agent1", "opencode", dispatching=True)  # the run it dispatches
        await msp.check_turn("agent1", "opencode", dispatching=True)  # a later run, same loop

    asyncio.run(turn())
    assert seen == ["agent1", "agent1"]   # route + the later run; the first run took the mark


def test_the_default_reader_survives_a_missing_docker(monkeypatch):
    import services.docker_service as ds

    monkeypatch.setattr(ds, "get_agent_container", lambda name: (_ for _ in ()).throw(RuntimeError()))
    assert msp._read_container_env("agent1") is None
    container = MagicMock()
    container.attrs = {"Config": {"Env": ["A=1", "TRINITY_MODEL_SOURCE=managed", "BAD"]}}
    monkeypatch.setattr(ds, "get_agent_container", lambda name: container)
    assert msp._read_container_env("agent1") == {"A": "1", "TRINITY_MODEL_SOURCE": "managed"}


# --------------------------------------------------------------------------- #
# The chat route: a 422 whose detail is the owner's sentence
# --------------------------------------------------------------------------- #

@contextmanager
def _chat_env():
    admit = AsyncMock()
    with patch.object(_CHAT_MOD, "get_agent_container", return_value=MagicMock(status="running")), \
         patch.object(_CHAT_MOD, "get_agent_runtime", return_value="opencode"), \
         patch.object(_DISPATCH, "admit_chat_request", admit):
        yield admit


def test_chat_route_answers_the_sentence_before_admission(monkeypatch):
    seen = _container(monkeypatch, STRIPPED)
    with _chat_env() as admit:
        with pytest.raises(Exception) as exc:
            _call_chat(ChatMessageRequest(message="hi"))
    assert getattr(exc.value, "status_code", None) == 422
    assert exc.value.detail == SENTENCE
    admit.assert_not_awaited()
    assert seen == ["agent1"]


# --------------------------------------------------------------------------- #
# The task path (schedule, loop, reminder, Workspace): the run ends failed in
# the sentence, nothing reaches the agent
# --------------------------------------------------------------------------- #

def _run(ce, model):
    svc = ce.get_task_execution_service()
    tes = type(svc).execute_task.__globals__
    tes["db"].get_default_model_raw.return_value = None
    tes["activity_service"].close_execution_activity = AsyncMock()
    with patch.dict(tes, {"_resolve_agent_runtime": lambda name: "opencode"}), \
         patch.object(tes["event_dispatch_service"], "spawn_task_terminal_event", MagicMock()), \
         patch.object(tes["channel_completion_report"], "spawn_completion_report", MagicMock()):
        result = asyncio.run(svc.execute_task(
            agent_name="agent-2328", message="weekly recon", triggered_by="schedule",
            model=model, execution_id="exec-1893",
        ))
    return result, tes["db"]


@pytest.mark.parametrize("pin", ["level-b", None])
def test_a_task_ends_failed_with_the_sentence(chat_layer, monkeypatch, pin):  # noqa: F811
    seen = _container(monkeypatch, STRIPPED)
    with _wire(chat_layer) as payloads:
        result, mock_db = _run(chat_layer, pin)
    assert payloads == []
    assert result.status == "failed"
    assert result.error == SENTENCE
    assert result.error_code.value == "model_source_refused"
    stored = [c for c in mock_db.update_execution_status.call_args_list
              if c.kwargs.get("status") == TaskExecutionStatus.FAILED]
    assert any(f"{msp.REFUSED_TAG} {SENTENCE}" in str(c) for c in stored)
    assert seen == ["agent-2328"]   # one container read for the turn


# --------------------------------------------------------------------------- #
# The refusal tells the provider, so it can heal the agent at once
# --------------------------------------------------------------------------- #
class _HealingProvider(_Provider):
    def __init__(self, fail=False):
        super().__init__()
        self.told, self.fail = [], fail

    def source_not_in_container(self, agent_name):
        self.told.append(agent_name)
        if self.fail:
            raise RuntimeError("heal could not be scheduled")


def test_a_refusal_tells_the_provider_once(monkeypatch):
    provider = _HealingProvider()
    msp.register_provider(provider)
    _container(monkeypatch, STRIPPED)
    with pytest.raises(InvalidModelError) as e:
        _check()
    assert str(e.value) == SENTENCE
    assert provider.told == ["agent1"]


def test_a_container_carrying_the_source_tells_the_provider_nothing(monkeypatch):
    provider = _HealingProvider()
    msp.register_provider(provider)
    _container(monkeypatch, dict(ON_SOURCE))
    _check()
    assert provider.told == []


def test_a_provider_hook_that_raises_keeps_the_owners_sentence(monkeypatch):
    msp.register_provider(_HealingProvider(fail=True))
    _container(monkeypatch, STRIPPED)
    with pytest.raises(InvalidModelError) as e:
        _check()
    assert str(e.value) == SENTENCE


def test_a_provider_without_the_hook_still_refuses(monkeypatch):
    _container(monkeypatch, STRIPPED)          # the autouse _Provider has no hook
    with pytest.raises(InvalidModelError) as e:
        _check()
    assert str(e.value) == SENTENCE


# --------------------------------------------------------------------------- #
# Review finding 4: the public-channel model read and save in agent_config
# --------------------------------------------------------------------------- #

def test_public_channel_model_read_and_save_answer_for_a_stripped_agent(monkeypatch):
    import routers.agent_config as ac
    from models import PublicChannelModelUpdate

    seen = _container(monkeypatch, STRIPPED)
    monkeypatch.setattr(ac, "get_agent_container", lambda name: MagicMock(status="running"))
    monkeypatch.setattr(ac, "resolve_default_model",
                        lambda name, **kw: MagicMock(model=msp.managed_default_model(name, "opencode", None)))
    fake_db = MagicMock()
    fake_db.get_public_channel_model.return_value = None
    fake_db.set_public_channel_model.return_value = True
    monkeypatch.setattr(ac, "db", fake_db)
    monkeypatch.setattr(ac.settings_service, "get_platform_default_model", lambda *a, **k: "platform-x")
    monkeypatch.setattr(ac.platform_audit_service, "log", AsyncMock())
    monkeypatch.setattr(ac, "assert_agent_owner", lambda *a, **k: None)

    got = asyncio.run(ac.get_public_channel_model(agent_name="agent1"))
    assert got["resolved_model"] == "level-b"

    request = MagicMock()
    request.scope = {"path": "/api/agents/agent1/public-channel-model"}
    kwargs = dict(agent_name="agent1", body=PublicChannelModelUpdate(model=None),
                  request=request, current_user=MagicMock())
    import inspect
    params = inspect.signature(ac.set_public_channel_model).parameters
    saved = asyncio.run(ac.set_public_channel_model(**{k: v for k, v in kwargs.items() if k in params}))
    assert saved["resolved_model"] == "level-b"
    assert seen == []
