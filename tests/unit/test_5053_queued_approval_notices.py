"""An approved run the executor queued is not reported as running (trinity#5053)."""
import asyncio
import sys
from pathlib import Path

import pytest
from sqlalchemy import text

_UNIT = Path(__file__).resolve().parent
if str(_UNIT) not in sys.path:
    sys.path.insert(0, str(_UNIT))
_BACKEND = _UNIT.parents[1] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from test_4977_gate_outcome_reach import (  # noqa: E402,F401 — the channel and room worlds
    DFIN, FIN, REQ, _ask_from, _ask_from_room_turn, _bdecide, _decide, _lines,
    _room_turn, _rows, _top, chat, db_backend, env, gate, world,
)
from test_4549_room_gate_outcome import _hold  # noqa: E402

import _gate_world as W  # noqa: E402
import services.ask_service as _ASK  # noqa: E402
import services.skill_gate_service as _GATE  # noqa: E402
from database import db  # noqa: E402
from db.engine import get_engine  # noqa: E402
from models import TaskExecutionStatus  # noqa: E402

pytestmark = pytest.mark.unit

CLAUSE = "is queued and will run when a slot frees"


def _notes():
    with get_engine().connect() as conn:
        return [dict(r._mapping) for r in conn.execute(
            text("SELECT addressed_to_email, question FROM operator_queue "
                 "WHERE agent_name = :a AND request_id LIKE :p"),
            {"a": W.FIN, "p": _GATE.NOTE_PREFIX + "%"})]


@pytest.fixture
def gate_world(db_backend, monkeypatch):
    return W.build(monkeypatch, owner_name="Dana Lee")


async def _queued(record, execution_id):
    """An approved run that found no free slot: the row is written `queued`."""
    db.create_task_execution(agent_name=record["agent_name"], message="/pay-invoice",
                             triggered_by="skill_gate", execution_id=execution_id)
    db.update_execution_status(execution_id=execution_id, status=TaskExecutionStatus.QUEUED)
    return "queued"


def test_a_requesting_agent_and_the_card_are_told_the_run_is_queued(gate_world, monkeypatch):
    world = gate_world
    import services.capacity_manager as _CM
    monkeypatch.setattr(_CM, "get_capacity_manager", lambda: world.capacity)
    world.capacity.acquire.return_value.state = "queued"
    with pytest.raises(_GATE.SkillApprovalRequired) as info:
        W.task(W.agent_key(world))
    rid = info.value.request_id

    async def _decide():
        _ASK.answer(W.card(rid), response=_GATE.APPROVE, response_text=None, actor=_ASK.Actor(email=W.OWNER_EMAIL))
        return await _GATE.resolve(rid)

    # the real dispatch, with no free slot; the backlog writes the row `queued`
    async def _acquire(**kw):
        db.update_execution_status(execution_id=kw["execution_id"],
                                   status=TaskExecutionStatus.QUEUED)
        return world.capacity.acquire.return_value
    world.capacity.acquire.side_effect = _acquire

    assert asyncio.run(_decide()) == "dispatched"
    (_, text), = world.woken
    assert text.startswith("[Trinity] Approved, queued") and CLAUSE in text
    assert _GATE.card_view(W.card(rid), viewer_email=W.OWNER_EMAIL)["state"] == "queued"


def test_a_queued_approved_run_is_told_as_queued_in_the_chat_and_the_status(chat, monkeypatch):
    monkeypatch.setattr(_GATE, "_dispatch_approved", _queued)

    pending, _ = _ask_from()
    rid = pending.request_id
    assert _bdecide(rid, _GATE.APPROVE) == "dispatched"
    (post,) = chat.slack
    assert CLAUSE in post["text"] and "run it now" not in post["text"]
    status = _GATE.request_status(rid, DFIN)
    assert status["state"] == "approved"
    assert status["text"].startswith("Approved, queued") and CLAUSE in status["text"]

    eid = db.get_gate_request(rid)["dispatched_execution_id"]
    db.update_execution_status(execution_id=eid, status=TaskExecutionStatus.RUNNING)
    assert "is running as execution" in _GATE.request_status(rid, DFIN)["text"]


def test_a_persons_inbox_notice_says_the_run_is_queued(gate_world, monkeypatch):
    monkeypatch.setattr(_GATE, "_dispatch_approved", _queued)
    asker = "asker@example.com"
    requester = _GATE.Requester(kind="person", key=f"person:{asker}", email=asker)

    async def _ask():
        await _GATE.enforce(W.FIN, request_text="/pay-invoice 2 EUR", requester=requester,
                            triggered_by="public", gates=gate_world.gates,
                            dispatch={"triggered_by": "public", "source_user_email": asker})
    with pytest.raises(_GATE.SkillApprovalRequired) as info:
        asyncio.run(_ask())
    rid = info.value.request_id
    _ASK.answer(W.card(rid), response=_GATE.APPROVE, response_text=None,
                actor=_ASK.Actor(email=W.OWNER_EMAIL))
    assert asyncio.run(_GATE.resolve(rid)) == "dispatched"

    (note,) = _notes()
    assert note["addressed_to_email"] == asker
    assert note["question"].startswith("Approved, queued") and CLAUSE in note["question"]


def test_a_persons_room_line_says_the_run_is_queued(env, monkeypatch):
    monkeypatch.setattr(_GATE, "_dispatch_approved", _queued)
    rid = _hold(env)["request_id"]
    before = _top(env)
    assert _decide(FIN, rid, _GATE.APPROVE) == "dispatched"
    (line,) = _lines(_rows(env, before))
    assert line.startswith("Approved") and CLAUSE in line and "run it now" not in line


def test_a_requesting_agents_room_line_says_the_run_is_queued(env, monkeypatch):
    monkeypatch.setattr(_GATE, "_dispatch_approved", _queued)
    _room_turn(env)
    rid = _ask_from_room_turn().request_id
    before = _top(env)
    assert _decide(FIN, rid, _GATE.APPROVE) == "dispatched"
    (line,) = [m for m in _lines(_rows(env, before)) if f"a request {REQ} made" in m]
    assert CLAUSE in line and "running now" not in line


@pytest.mark.parametrize("render", [
    lambda r: _GATE.outcome_text(r, _GATE.QUEUED, execution_id="e1"),
    lambda r: _GATE.room_outcome_text(r, _GATE.QUEUED, decider="Dana"),
    lambda r: _GATE.agent_room_outcome_text(r, _GATE.QUEUED, decider="Dana"),
])
def test_every_queued_notice_uses_one_wording(render):
    record = {"request_id": "gate-q", "agent_name": "fin", "source_agent": "mkt", "skills": ["pay"]}
    assert CLAUSE in render(record)
