"""abilityai/trinity-enterprise#1916: the message the backend posts to an agent.

`agent_post_with_retry` is the one sender of a chat or task message. These tests
drive the real function, and the real `execute_task` above it, down to the HTTP
client, and read the body that would reach the agent.
"""
from __future__ import annotations

import asyncio
import copy
import sys
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import services.task_execution_service as tes  # noqa: E402
from unit.test_2328_per_task_max_turns_wire import (  # noqa: E402,F401
    AGENT, EXEC, _SWITCHED, _resp_200, _resp_429, _resp_reader_race_502, _wire, chat_layer)

pytestmark = pytest.mark.unit

RAW = "see @notes.txt"
SAFE = "see \\@notes.txt"
COMMAND = "/report @notes.txt"
SAFE_COMMAND = "/report \\\\@notes.txt"


def _row(who, trigger="chat", **kw):
    base = dict(id=EXEC, agent_name=AGENT, status="running", triggered_by=trigger, message=RAW,
                source_user_id=who, schedule_id=None, source_channel=None, source_user_email=None,
                source_agent_name=None, continues_execution_id=None, source_mcp_key_id=None,
                source_matched_user_id=None)
    base.update(kw)
    return SimpleNamespace(**base)


OWNER_ID, MATE_ID = 1, 2


def _db(row):
    db = MagicMock()
    db.get_execution.return_value = row
    db.get_user_by_id.side_effect = lambda uid: {
        OWNER_ID: {"id": OWNER_ID, "username": "owner", "role": "creator"},
        MATE_ID: {"id": MATE_ID, "username": "mate", "role": "creator"}}.get(uid)
    db.can_user_share_agent.side_effect = lambda name, agent: name == "owner"
    db.restamp_execution_dispatch.return_value = False
    return db


@contextmanager
def _agent(db, outcomes=None):
    """The HTTP client replaced by a recorder; `outcomes` are exceptions or responses."""
    bodies, queue = [], list(outcomes or [])

    class Client:
        async def post(self, url, json=None):
            bodies.append((url, copy.deepcopy(json)))
            result = queue.pop(0) if queue else _resp_200()
            if isinstance(result, Exception):
                raise result
            return result

    @asynccontextmanager
    async def client(*_a, **_k):
        yield Client()

    @asynccontextmanager
    async def slot(*_a, **_k):
        yield

    with patch.object(tes, "db", db), patch.object(tes, "agent_httpx_client", client), \
         patch.object(tes, "acquire_agent_call_slot", slot):
        yield bodies


def _post(payload, endpoint="/api/task", execution_id=EXEC, **kw):
    return asyncio.run(tes.agent_post_with_retry(
        AGENT, endpoint, payload, retry_delay=0, execution_id=execution_id, **kw))


@pytest.mark.parametrize("endpoint", ["/api/task", "/api/chat"])
@pytest.mark.parametrize("row, sent", [
    pytest.param(_row(OWNER_ID), RAW, id="owner"),
    pytest.param(_row(MATE_ID), SAFE, id="shared"),
    pytest.param(_row(None, "public"), SAFE, id="visitor"),
    pytest.param(_row(OWNER_ID, "room"), SAFE, id="room-the-owner-started"),
    pytest.param(None, SAFE, id="no-such-run"),
])
def test_only_the_owners_own_text_keeps_its_mentions(endpoint, row, sent):
    with _agent(_db(row)) as bodies:
        _post({"message": RAW, "model": "m"}, endpoint)
    assert bodies == [(f"http://agent-{AGENT}:8000{endpoint}", {"message": sent, "model": "m"})]


def test_an_unreadable_run_and_a_call_without_a_run_id_have_none():
    db = _db(None)
    db.get_execution.side_effect = RuntimeError("db down")
    with _agent(db) as bodies:
        _post({"message": RAW})
        _post({"message": RAW}, execution_id=None)
    assert [b["message"] for _u, b in bodies] == [SAFE, SAFE]


def test_a_connect_retry_sends_the_same_text_and_the_callers_payload_is_untouched():
    payload = {"message": COMMAND}
    with _agent(_db(_row(MATE_ID)), [httpx.ConnectError("starting"), httpx.ConnectError("starting")]) as bodies:
        _post(payload)
    assert [b["message"] for _u, b in bodies] == [SAFE_COMMAND] * 3
    assert payload == {"message": COMMAND}


def test_a_message_with_no_mention_costs_no_lookup():
    db = _db(_row(MATE_ID))
    with _agent(db) as bodies:
        _post({"message": "write to anna@example.com"})
        _post({"message": ""})
        _post({"other": 1})
    assert [b for _u, b in bodies] == [{"message": "write to anna@example.com"}, {"message": ""}, {"other": 1}]
    db.get_execution.assert_not_called()


def _run_task(ce, row, responses=None, switch=None, message=COMMAND):
    """The real `execute_task` through the real sender. Returns the bodies and the db."""
    sender = tes.agent_post_with_retry
    with _wire(ce, responses=responses, switch_result=switch):
        seams = type(ce.get_task_execution_service()).execute_task.__globals__
        db = seams["db"]
        for name in ("get_execution", "get_user_by_id", "can_user_share_agent"):
            setattr(db, name, getattr(_db(row), name))
        # `/report` is not a script playbook here: that question is asked of a container.
        with _agent(db, responses) as bodies, patch.dict(seams, {"agent_post_with_retry": sender}), \
             patch.object(seams["script_playbook_service"], "dispatch", AsyncMock(return_value=None)):
            result = asyncio.run(ce.get_task_execution_service().execute_task(
                agent_name=AGENT, message=message, triggered_by=row.triggered_by,
                source_user_id=row.source_user_id, execution_id=EXEC, timeout_seconds=900))
    assert bodies, f"nothing was sent: {result}"
    return [b for _u, b in bodies], db, result


def test_a_shared_persons_task_reaches_the_agent_escaped_and_nothing_is_written_back(chat_layer):  # noqa: F811
    row = _row(MATE_ID, "manual", message=COMMAND)
    bodies, db, _ = _run_task(chat_layer, row)
    assert [b["message"] for b in bodies] == [SAFE_COMMAND]
    assert row.message == COMMAND
    # No write carries the escaped form: history shows what the person wrote.
    assert SAFE_COMMAND not in repr(db.mock_calls)


def test_the_owners_task_reaches_the_agent_as_written(chat_layer):  # noqa: F811
    bodies, _db_, _ = _run_task(chat_layer, _row(OWNER_ID, "manual", message=COMMAND))
    assert [b["message"] for b in bodies] == [COMMAND]


@pytest.mark.parametrize("responses, switch", [
    pytest.param([_resp_reader_race_502(), _resp_200()], None, id="reader-race-retry"),
    pytest.param([_resp_429(), _resp_200()], _SWITCHED, id="subscription-switch"),
])
def test_both_reissues_escape_the_message_exactly_once(chat_layer, responses, switch):  # noqa: F811
    bodies, _db_, _ = _run_task(chat_layer, _row(MATE_ID, "manual", message=COMMAND), responses, switch)
    assert [b["message"] for b in bodies] == [SAFE_COMMAND] * 2, "the re-issue never fired, or escaped twice"
