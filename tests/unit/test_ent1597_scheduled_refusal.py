"""A scheduled task the managed model source refuses ends with the provider's
sentence (abilityai/trinity-enterprise#1597, rider 6).

Two ways a schedule names its model: a stored pin on the schedule (``model``
passed to ``execute_task``) and the agent's stored default (``model`` None,
resolved by ``_default_model_for``). For an agent holding a key row, both ask
the provider; when it refuses, the REAL ``TaskExecutionService.execute_task``
must end the run failed, in the provider's words, with nothing sent to the
agent — never raise out of the dispatch, never run on another model.

Harness: ``test_2328_per_task_max_turns_wire._wire`` (the seams of the real
``execute_task`` patched; every POST to the agent recorded).
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import services.model_source_provider as msp
from models import TaskExecutionStatus
from services.model_catalog import InvalidModelError
from unit.test_2328_per_task_max_turns_wire import _wire, chat_layer  # noqa: F401

pytestmark = pytest.mark.unit

AGENT = "agent-2328"
EXEC = "exec-2328"
SENTENCE = "This agent's included allowance is used up until 1 January."


class _Provider:
    def __init__(self):
        self.asked = []

    def agent_env(self, agent_name, runtime):
        return None

    def is_managed(self, agent_name):
        return agent_name == AGENT

    def resolve_model(self, agent_name, requested, *, stored, owner_tier):
        self.asked.append((requested, stored))
        raise InvalidModelError(SENTENCE)

    def on_other_choice(self, agent_name):
        pass


@pytest.fixture
def provider():
    msp.clear_provider()
    p = _Provider()
    msp.register_provider(p)
    yield p
    msp.clear_provider()


def _run(ce, model):
    """Run the real ``execute_task``. The refusal ends through the shared
    terminal writer ``_write_terminal_and_gate`` (#1804), which awaits the
    activity close and spawns the terminal event and the channel report; those
    three are recorded here so the test can assert what that writer did."""
    svc = ce.get_task_execution_service()
    tes = type(svc).execute_task.__globals__
    tes["db"].get_default_model_raw.return_value = "stored-default"
    activity = tes["activity_service"]
    activity.close_execution_activity = AsyncMock()
    events = MagicMock()
    report = MagicMock()
    with patch.dict(tes, {"_resolve_agent_runtime": lambda name: "claude-code"}), \
         patch.object(tes["event_dispatch_service"], "spawn_task_terminal_event", events), \
         patch.object(tes["channel_completion_report"], "spawn_completion_report", report):
        result = asyncio.run(svc.execute_task(
            agent_name=AGENT, message="weekly recon", triggered_by="schedule",
            model=model, execution_id=EXEC,
        ))
    return result, tes["db"], activity.close_execution_activity, events


@pytest.mark.parametrize("pin,asked", [
    ("claude-opus-5", ("claude-opus-5", True)),   # the schedule's stored pin
    (None, ("stored-default", True)),              # the agent's stored default
])
def test_a_refused_scheduled_task_ends_failed_with_the_sentence(chat_layer, provider, pin, asked):  # noqa: F811
    with _wire(chat_layer) as payloads:
        result, mock_db, closed, events = _run(chat_layer, pin)
    assert payloads == []                       # nothing reached the agent
    assert asked in provider.asked              # the provider was the one asked
    assert result.status == "failed"
    assert SENTENCE in (result.error or "")
    stored = [c for c in mock_db.update_execution_status.call_args_list
              if c.kwargs.get("status") == TaskExecutionStatus.FAILED]
    assert stored, "the execution row was not ended failed"
    assert any(SENTENCE in str(c) for c in stored)
    # The shared terminal writer (#1804): the CAS winner closes the paired
    # activity once, failed, with the sentence, and the terminal event goes
    # out once, for this agent and this execution.
    closed.assert_awaited_once()
    assert closed.await_args.args[:2] == (EXEC, TaskExecutionStatus.FAILED)
    assert SENTENCE in (closed.await_args.kwargs.get("error") or "")
    events.assert_called_once()
    assert events.call_args.args[:2] == (AGENT, EXEC)
    assert events.call_args.kwargs["terminal_status"] == TaskExecutionStatus.FAILED
