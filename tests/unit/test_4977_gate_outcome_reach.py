"""
The one who asked for a gated skill gets the outcome (trinity#4977).

Three requesters were told less than the gate promised, or nothing:

(a) An AGENT that asked from its own room turn was woken with the outcome under
    the room's stamp, and nothing posted that wake's reply (or the outcome)
    into the room. Now the ending wake is a room turn through the room engine
    (the ask return's seam), on a room-safe outcome (never the rejection's
    reason, an execution id or a raw error), and the room reads one line per
    decision that names who asked, never the agent asked or the skill. A turn
    the agent's own gate holds is continued by that hold, not by a second wake.

(b) A Slack/Telegram request was told "Nothing will be sent back", then the
    approved run's reply was posted into its chat, while a rejection or expiry
    was told nowhere. Now the pending text is one conditional sentence for
    every Slack/Telegram request; each decision is one post in the chat/thread
    (room wording, the decider never named, no reason) when the chat accepts
    the agent's posts at the decision; a run lifted to its approver (no channel
    stamp) has its ending posted once.

(c) A run the lease reaper failed, whose own late result then won the row as a
    success, was reported failed and never again. Now the record follows the
    row: a separate `failed -> succeeded` compare-and-set tells the requester
    once more, as a success, through the same delivery; the sweep finds a
    correction whose terminal hook never ran, and records an old one silently.

Harness: the real per-test database, the real gate, ask sink, `resolve`, room
engine, terminal fan-out, generic completion report, lease reaper park and
sweep. Stubbed only: the agent's HTTP turn, capacity, the background run, the
gate map and fingerprint read, and the Slack/Telegram sends (recorded) with
the consent/token reads where no row helper exists.

Requirement: docs/memory/requirements/security.md (gated skills)
Related flow: docs/memory/feature-flows/skill-gate.md
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

_UNIT = Path(__file__).resolve().parent
if str(_UNIT) not in sys.path:
    sys.path.insert(0, str(_UNIT))
_BACKEND = _UNIT.parents[1] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from db_harness import db_backend, run as _hrun  # noqa: E402,F401
from test_ent751_gate_entries import FIN, OWNER, OWNER_EMAIL, REQ, world  # noqa: E402,F401
from test_4549_room_gate_outcome import (  # noqa: E402,F401 — the room world
    REPLY, RAW_ERROR, _agent_rows, _lines, _rows, _top, env,
)
from test_ent751_gate_dispatch import FIN as DFIN, OWNER_EMAIL as DOWNER_EMAIL, gate  # noqa: E402,F401 — the channel world
from test_3520_gate_completion_notice import run, _completions  # noqa: E402,F401

import services.ask_service as _ASK  # noqa: E402
import services.skill_gate_service as _GATE  # noqa: E402
from database import db  # noqa: E402
from db.write_params import ExecutionResult, TaskExecutionFields  # noqa: E402
from models import TaskExecutionStatus  # noqa: E402

pytestmark = pytest.mark.unit
# The worlds this file builds on; pytest finds a fixture by its name here.
_FIXTURES = (db_backend, world, env, gate, run)

REASON = "Not this quarter, ask SECRET-REASON-4977 first"
GATE_LEAD = "A request you made in this room for a skill that needs approval has an outcome"


async def _drain():
    from services import channel_completion_report as ccr
    for _ in range(50):
        pending = [t for t in set(_GATE._inflight) | set(ccr._inflight) if not t.done()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)


def _go(coro):
    """Run `coro` and every task it spawned, in one loop."""
    async def _main():
        out = await coro
        await _drain()
        return out
    return asyncio.run(_main())


def _decide(agent, rid, response, *, by=OWNER_EMAIL, reason=None):
    row = db.get_operator_queue_item_for_agent_by_request_id(agent, rid)
    _ASK.answer(row, response=response, response_text=reason, actor=_ASK.Actor(email=by))
    return _go(_GATE.resolve(rid))


def _terminal(eid, agent=FIN):
    """The run's terminal as production drives it: the fan-out, then the
    generic channel completion report."""
    from services import channel_completion_report
    from services.event_dispatch_service import _terminal_side_effects

    row = db.get_execution(eid)
    status = getattr(row.status, "value", row.status)

    async def _both():
        await _terminal_side_effects(eid)
        await channel_completion_report.report_completion(
            execution_id=eid, agent_name=agent, status=status,
            summary_or_error=row.response if status == "success" else row.error)
    _go(_both())


def _set_dispatch(rid, dispatch):
    """The record as an install before this change stored it."""
    _hrun("UPDATE skill_gate_requests SET dispatch = :d WHERE request_id = :r",
          d=json.dumps(dispatch, sort_keys=True), r=rid)


# ===========================================================================
# (a) An agent that asked from its own room turn
# ===========================================================================

TURN = "exec-req-room-turn-4977"
CHILD = "gate-child-4977"


def _room_turn(env, agent=REQ, eid=TURN):
    """The requester's own room turn, still running, stamped as the engine stamps it."""
    db.create_task_execution(agent_name=agent, message="room turn", triggered_by="room",
                             fields=TaskExecutionFields(source_channel="room",
                                                        source_channel_chat_id=env.room),
                             execution_id=eid)
    db.update_execution_status(execution_id=eid, status=TaskExecutionStatus.RUNNING)


def _ask_from_room_turn(agent=REQ, eid=TURN):
    key = type("K", (), {"agent_name": agent, "mcp_key_id": "k-" + agent, "username": "u"})()
    requester = _GATE.requester_from_principal(key, execution_id=eid)

    async def _ask():
        try:
            await _GATE.enforce(FIN, request_text="/pay-invoice INV-7", requester=requester,
                                triggered_by="agent",
                                dispatch={"triggered_by": "agent", "source_agent_name": agent})
        except _GATE.SkillApprovalRequired as e:
            return e
        raise AssertionError("expected an approval")
    return _go(_ask())


def _turns_of(env, agent=REQ):
    return [t for t in env.turns if t["agent_name"] == agent]


def _row_of(turn):
    return db.get_execution(turn["execution_id"])


def _gate_wakes(agent=REQ):
    from sqlalchemy import text
    from db.engine import get_engine
    with get_engine().connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(
            "SELECT id, source_channel FROM schedule_executions "
            "WHERE agent_name = :a AND triggered_by = 'skill_gate'"), {"a": agent})]


def test_a_rejection_continues_the_agent_in_its_room_and_its_reply_lands_there(env):
    """The record is stored in the #3653 shape only (the room is read off
    `REQUESTER_CHAT`), so a request held before this change is continued too."""
    _room_turn(env)
    pending = _ask_from_room_turn()
    rid, before = pending.request_id, _top(env)
    assert db.get_gate_request(rid)["dispatch"][_GATE.REQUESTER_CHAT]["source_channel"] == "room"

    _decide(FIN, rid, _GATE.REJECT, reason=REASON)

    (turn,) = _turns_of(env)
    row = _row_of(turn)
    assert row.triggered_by == "room" and row.source_channel_chat_id == env.room
    assert turn["message"].count(GATE_LEAD) == 1
    assert "Your reply is posted to the room, where every participant reads it" in turn["message"]
    assert f"Rejected — the request {rid} to run the skill pay-invoice on {FIN}" in turn["message"]
    assert "SECRET-REASON-4977" not in turn["message"]
    assert _gate_wakes() == []                                  # no out-of-room wake
    new = _rows(env, before)
    (reply,) = _agent_rows(new, REQ)
    assert reply["content"] == env.replies[REQ]
    line = (f"Rejected — a request {REQ} made for a skill that needs approval was rejected "
            f"by {OWNER}; nothing was run.")
    assert line in _lines(new)
    assert not any(FIN in m or "pay-invoice" in m or "SECRET" in m for m in _lines(new))


def test_the_room_turn_names_no_person(env):
    """Rated by the room rule as a turn that names nobody (fail closed), not
    as the requesting turn's continuation and not as the decider."""
    _room_turn(env)
    rid = _ask_from_room_turn().request_id
    _decide(FIN, rid, _GATE.REJECT)
    (turn,) = _turns_of(env)
    row = _row_of(turn)
    assert row.source_user_id is None and row.source_user_email is None
    assert not getattr(row, "continues_execution_id", None)


def test_the_approved_wake_stays_out_and_the_runs_success_continues_it_in_the_room(env):
    _room_turn(env)
    rid = _ask_from_room_turn().request_id
    before = _top(env)
    _decide(FIN, rid, _GATE.APPROVE)
    (approved,) = _turns_of(env)
    row = _row_of(approved)
    assert row.triggered_by == "skill_gate" and row.source_channel is None
    assert (f"Approved — a request {REQ} made for a skill that needs approval was approved "
            f"by {OWNER} and is running now.") in _lines(_rows(env, before))

    eid = db.get_gate_request(rid)["dispatched_execution_id"]
    _terminal(eid)
    # The caller wake and the room turn start in no fixed order (the room wake
    # reads who the turn is for on a worker thread): pick the room turn by its
    # trigger, as the next test does, not by its place in the list.
    (ending,) = [t for t in _turns_of(env) if _row_of(t).triggered_by == "room"]
    assert GATE_LEAD in ending["message"] and REPLY in ending["message"]
    assert eid not in ending["message"]
    assert len(_agent_rows(_rows(env, before), REQ)) == 1


def test_a_failed_run_reaches_the_room_turn_without_the_raw_error_or_the_execution_id(env):
    env.ending = (TaskExecutionStatus.FAILED, None, RAW_ERROR)
    _room_turn(env)
    rid = _ask_from_room_turn().request_id
    _decide(FIN, rid, _GATE.APPROVE)
    eid = db.get_gate_request(rid)["dispatched_execution_id"]
    _terminal(eid)
    # One room turn carries the ending. (The run's own delegation wake,
    # ent#1102, may also run when the caller's wake policy is on; it is not
    # posted to the room.)
    (ending,) = [t for t in _turns_of(env) if _row_of(t).triggered_by == "room"]
    assert "did not succeed: The agent couldn't finish this." in ending["message"]
    for leak in ("sk-live", "acct-a", "Tried:", eid):
        assert leak not in ending["message"]


ENDED = {
    "success": f"Finished successfully — a request {REQ} made for a skill that needs approval "
               "ran and finished.",
    "failed": f"Failed — a request {REQ} made for a skill that needs approval ran but did not "
              "succeed.",
}


@pytest.mark.parametrize("status", ["success", "failed"])
def test_the_runs_ending_is_one_room_line_naming_only_who_asked(env, status):
    if status == "failed":
        env.ending = (TaskExecutionStatus.FAILED, None, RAW_ERROR)
    _room_turn(env)
    rid = _ask_from_room_turn().request_id
    _decide(FIN, rid, _GATE.APPROVE)
    before = _top(env)
    _terminal(db.get_gate_request(rid)["dispatched_execution_id"])
    lines = _lines(_rows(env, before))
    assert lines.count(ENDED[status]) == 1
    assert not any(FIN in m or "pay-invoice" in m for m in lines)
    assert any(_row_of(t).triggered_by == "room" for t in _turns_of(env))   # the turn stays


@pytest.mark.parametrize("status", ["success", "failed"])
def test_the_ending_line_lands_when_the_continuation_turn_fails(env, monkeypatch, status):
    """The room's only other trace of a failed continuation is "could not
    respond": the line is what tells the room how the approved run ended."""
    import services.task_execution_service as tes
    if status == "failed":
        env.ending = (TaskExecutionStatus.FAILED, None, RAW_ERROR)
    _room_turn(env)
    rid = _ask_from_room_turn().request_id
    _decide(FIN, rid, _GATE.APPROVE)
    real = tes.TaskExecutionService._admission_gate

    async def _turn_fails(self, **kw):
        if kw["agent_name"] == REQ:
            raise RuntimeError("the turn failed")
        return await real(self, **kw)
    monkeypatch.setattr(tes.TaskExecutionService, "_admission_gate", _turn_fails)
    before = _top(env)
    _terminal(db.get_gate_request(rid)["dispatched_execution_id"])
    new = _rows(env, before)
    assert ENDED[status] in _lines(new)
    assert not _agent_rows(new, REQ)


def test_a_requester_that_left_continues_outside_the_room_unstamped(env):
    _room_turn(env)
    rid = _ask_from_room_turn().request_id
    env.service.remove_participant(env.person, env.room, REQ)
    before = _top(env)
    _decide(FIN, rid, _GATE.REJECT)
    assert f"{REQ} continues outside the room: {REQ} has left the room." in _lines(_rows(env, before))
    (wake,) = _gate_wakes()
    assert wake["source_channel"] is None
    assert not _agent_rows(_rows(env, before), REQ)


def test_a_room_closed_after_the_request_continues_outside_unstamped(env):
    _room_turn(env)
    rid = _ask_from_room_turn().request_id
    env.service.close_room(env.person, env.room)
    before = _top(env)
    _decide(FIN, rid, _GATE.REJECT)
    assert f"{REQ} continues outside the room: the room is closed." in _lines(_rows(env, before))
    (wake,) = _gate_wakes()
    assert wake["source_channel"] is None


def test_a_room_stamped_child_that_never_sat_there_gets_no_line_and_an_unstamped_wake(env):
    db.register_agent_owner(CHILD, OWNER)
    env.replies[CHILD] = f"{CHILD} reply"
    _room_turn(env, agent=CHILD, eid="exec-child-4977")
    rid = _ask_from_room_turn(agent=CHILD, eid="exec-child-4977").request_id
    before = _top(env)
    _decide(FIN, rid, _GATE.REJECT)
    assert _rows(env, before) == []
    (wake,) = _gate_wakes(CHILD)
    assert wake["source_channel"] is None


def _gates_on_both(monkeypatch):
    monkeypatch.setattr(_GATE, "list_skill_gates", lambda agent: (
        {"pay-invoice": _GATE.SkillGate()} if agent == FIN
        else {"send-wire": _GATE.SkillGate()} if agent == REQ else {}))


@pytest.mark.parametrize("second", [_GATE.APPROVE, _GATE.REJECT])
def test_a_room_turn_its_own_gate_holds_is_continued_by_that_hold_only(env, monkeypatch, second):
    """The requester's own gate holds the room turn (an unread post names its
    gated skill): no ordinary wake bypasses that gate, and the hold's own
    record carries the continuation — its approval runs the held post and
    lands the reply, its rejection is one room line."""
    _gates_on_both(monkeypatch)
    _room_turn(env)
    rid = _ask_from_room_turn().request_id
    _go(env.service.post_message(env.person, env.room, "/send-wire 5 EUR to ACME"))
    _decide(FIN, rid, _GATE.REJECT)
    assert _gate_wakes() == []                              # no gate-bypassing wake
    (held,) = db.list_pending_gate_requests(REQ)
    assert _turns_of(env) == []

    before = _top(env)
    _decide(REQ, held["request_id"], second)
    new = _rows(env, before)
    if second == _GATE.APPROVE:
        eid = db.get_gate_request(held["request_id"])["dispatched_execution_id"]
        _terminal(eid, agent=REQ)
        (reply,) = _agent_rows(_rows(env, before), REQ)
        assert reply["content"] == REPLY
    else:
        assert (f"Rejected — the request {held['request_id']} to run the skill send-wire on "
                f"{REQ} was rejected by {OWNER}; nothing was run.") in _lines(new)
    assert _gate_wakes() == []


def test_a_room_requesters_late_success_lands_after_its_failure_line(env):
    """(c) for a #4549 room requester: the failure line, then the reply."""
    from shared_sessions import service  # noqa: F401
    env.ending = (TaskExecutionStatus.FAILED, None, "lease expired")
    _go(env.service.post_message(env.person, env.room, f"@{FIN} /pay-invoice INV-7"))
    (record,) = db.list_pending_gate_requests(FIN)
    before = _top(env)
    _decide(FIN, record["request_id"], _GATE.APPROVE)
    eid = db.get_gate_request(record["request_id"])["dispatched_execution_id"]
    _terminal(eid)
    assert any("could not complete the approved request" in m for m in _lines(_rows(env, before)))
    assert db.update_execution_status(execution_id=eid, status=TaskExecutionStatus.SUCCESS,
                                      result=ExecutionResult(response=REPLY))
    _terminal(eid)
    (reply,) = _agent_rows(_rows(env, before), FIN)
    assert reply["content"] == REPLY
    assert db.get_gate_request(record["request_id"])["state"] == "succeeded"


# ===========================================================================
# (b) Slack and Telegram
# ===========================================================================

CHAT = {"source_channel": "slack", "source_channel_chat_id": "C123",
        "source_channel_thread": "171.5"}
TG_GROUP = "-100777"


@pytest.fixture
def chat(gate, monkeypatch):
    from adapters.telegram_adapter import TelegramAdapter
    from services import approver_run_service
    from services import channel_completion_report as ccr
    from services.slack_service import slack_service

    gate.consent = {"C123": True}
    gate.consent_raises = False
    gate.token = "xoxb-test"
    gate.tg_groups = {TG_GROUP: {"is_active": True, "allow_proactive": True}}
    gate.slack, gate.telegram, gate.lift = [], [], False

    def _consent(agent, channel):
        if gate.consent_raises:
            raise RuntimeError("binding table unreadable")
        if agent != DFIN or channel not in gate.consent:
            return False, None
        return gate.consent[channel], "T1"

    async def _send(**kw):
        gate.slack.append(kw)
        return True, None, "1.1"

    async def _tg_send(self, token, chat_id, text, **kw):
        gate.telegram.append({"chat_id": chat_id, "text": text, **kw})
        return {"message_id": 1}

    monkeypatch.setattr(ccr, "_channel_allows_proactive", _consent)
    monkeypatch.setattr(db, "get_slack_workspace_bot_token", lambda team: gate.token)
    monkeypatch.setattr(slack_service, "send_message_detailed", _send)
    monkeypatch.setattr(db, "get_telegram_binding", lambda agent: {"id": 7} if agent == DFIN else None)
    monkeypatch.setattr(db, "get_telegram_group_config", lambda bid, c: gate.tg_groups.get(c))
    monkeypatch.setattr(db, "get_telegram_chat_link", lambda bid, c: None)
    monkeypatch.setattr(db, "get_telegram_bot_token", lambda agent: "tg-token")
    monkeypatch.setattr(TelegramAdapter, "_send_message", _tg_send)

    async def _dispatch(record, execution_id):   # the approved run: stamped, or lifted
        frozen = record.get("dispatch") or {}
        if gate.lift:
            db.create_task_execution(agent_name=DFIN, message="/pay-invoice",
                                     triggered_by=approver_run_service.TRIGGER,
                                     execution_id=execution_id)
        else:
            stamp = {k: frozen[k] for k in CHAT if k in frozen}
            db.create_task_execution(agent_name=DFIN, message="/pay-invoice",
                                     triggered_by=frozen.get("triggered_by"),
                                     fields=TaskExecutionFields(**stamp),
                                     execution_id=execution_id)
        db.update_execution_status(execution_id=execution_id, status=TaskExecutionStatus.RUNNING)
        return "admitted"
    monkeypatch.setattr(_GATE, "_dispatch_approved", _dispatch)
    return gate


def _ask_from(channel="slack", chat_id="C123", thread="171.5"):
    requester = _GATE.requester_for_dispatch(triggered_by=channel, source_user_email="u@example.com",
                                             source_channel=channel, source_channel_chat_id=chat_id)
    dispatch = {"triggered_by": channel, "source_channel": channel,
                "source_channel_chat_id": chat_id, "source_user_email": "u@example.com"}
    if thread:
        dispatch["source_channel_thread"] = thread

    async def _ask():
        try:
            await _GATE.enforce(DFIN, request_text="/pay-invoice 100 EUR", requester=requester,
                                triggered_by=channel, dispatch=dispatch)
        except _GATE.SkillApprovalRequired as e:
            return e
        raise AssertionError("expected an approval")
    return _go(_ask()), dispatch


PROMISE = (f"The decision and, if it is approved, the run's ending will be posted here if this "
           f"chat lets {DFIN} post on its own when each is ready.")
NOTHING_BACK = (f"Nothing will be sent back when it is decided: if it is approved, it runs as a "
                f"new execution on {DFIN}; if not, nothing runs.")


def _bdecide(rid, response, *, reason=None):
    return _decide(DFIN, rid, response, by=DOWNER_EMAIL, reason=reason)


def _end(eid, response="Paid INV-7."):
    assert db.update_execution_status(execution_id=eid, status=TaskExecutionStatus.SUCCESS,
                                      result=ExecutionResult(response=response))


def test_a_slack_request_is_promised_both_posts_on_one_condition(chat):
    pending, _ = _ask_from()
    assert pending.outcome_delivery == "channel"
    assert pending.message.endswith(PROMISE)


def test_a_rejection_is_one_post_in_the_thread_with_no_reason_or_person(chat):
    pending, _ = _ask_from()
    rid = pending.request_id
    _bdecide(rid, _GATE.REJECT, reason=REASON)
    _go(_GATE.sweep())
    (post,) = chat.slack
    assert post["channel"] == "C123" and post["thread_ts"] == "171.5" and post["username"] == DFIN
    assert post["text"] == (f"Rejected — the request {rid} to run the skill pay-invoice on {DFIN} "
                            "was rejected by the agent's approver; nothing was run.")
    assert "SECRET" not in post["text"] and DOWNER_EMAIL not in post["text"]


def test_an_expiry_is_one_post(chat):
    pending, _ = _ask_from()
    rid = pending.request_id
    _hrun("UPDATE operator_queue SET expires_at = '2000-01-01T00:00:00Z' WHERE request_id = :r", r=rid)
    _ASK.expire()
    assert _go(_GATE.resolve(rid)) == "expired"
    (post,) = chat.slack
    assert post["text"].startswith(f"Expired — the request {rid}")


def test_an_approval_is_one_post_and_the_run_is_reported_once_in_total(chat):
    pending, _ = _ask_from()
    rid = pending.request_id
    assert _bdecide(rid, _GATE.APPROVE) == "dispatched"
    (approved,) = chat.slack
    assert approved["text"].startswith(f"Approved — the request {rid}")
    assert approved["text"].endswith(f"approved by the agent's approver; {DFIN} will run it now.")
    eid = db.get_gate_request(rid)["dispatched_execution_id"]
    _end(eid)
    _terminal(eid)
    _terminal(eid)
    assert [p["text"] for p in chat.slack[1:]] == ["✅ Task finished\n\nPaid INV-7."]


def test_a_lifted_approval_of_a_slack_request_posts_its_reply_once(chat):
    """The owner's approval of a request that would replay without the shell
    runs as their own turn, with no channel stamp: the completion report cannot
    post it, so the gate does, once."""
    chat.lift = True
    pending, _ = _ask_from()
    rid = pending.request_id
    _bdecide(rid, _GATE.APPROVE)
    eid = db.get_gate_request(rid)["dispatched_execution_id"]
    _end(eid)
    _terminal(eid)
    _terminal(eid)
    _go(_GATE.sweep())
    assert [p["text"] for p in chat.slack[1:]] == ["✅ Task finished\n\nPaid INV-7."]
    assert chat.slack[1]["thread_ts"] == "171.5" and chat.slack[1]["username"] == DFIN


def test_a_telegram_group_with_consent_is_told_and_a_muted_one_is_not(chat):
    pending, _ = _ask_from("telegram", TG_GROUP, "42")
    assert pending.outcome_delivery == "channel"
    _bdecide(pending.request_id, _GATE.REJECT)
    (post,) = chat.telegram
    assert post["chat_id"] == TG_GROUP and post["reply_to_message_id"] == "42"
    assert "Rejected" in post["text"] and "the agent's approver" in post["text"]

    chat.tg_groups[TG_GROUP] = {"is_active": True, "allow_proactive": False}
    muted, _ = _ask_from("telegram", TG_GROUP, "43")
    assert muted.outcome_delivery == "channel" and muted.message.endswith(PROMISE)
    _bdecide(muted.request_id, _GATE.REJECT)
    assert len(chat.telegram) == 1


def test_a_slack_record_held_before_this_change_is_told_its_rejection(chat):
    pending, dispatch = _ask_from()
    _set_dispatch(pending.request_id, dispatch)
    _bdecide(pending.request_id, _GATE.REJECT)
    assert len(chat.slack) == 1


@pytest.mark.parametrize("held_before_this_change", [False, True])
@pytest.mark.parametrize("accepts_now", [True, False])
def test_a_retry_repeats_the_one_sentence_and_the_decision_follows_the_chat(
        chat, accepts_now, held_before_this_change):
    """The sentence is conditional, so it is true whatever the chat accepts
    when the request is retried; the decision is posted iff the chat accepts
    the agent's posts when it is made."""
    chat.consent["C123"] = not accepts_now
    pending, dispatch = _ask_from()
    if held_before_this_change:
        _set_dispatch(pending.request_id, dispatch)
    chat.consent["C123"] = accepts_now
    again = _GATE._pending_from_record(db.get_gate_request(pending.request_id), "primary")
    assert again.outcome_delivery == "channel" and again.message.endswith(PROMISE)
    _bdecide(pending.request_id, _GATE.REJECT)
    assert len(chat.slack) == (1 if accepts_now else 0)


def test_consent_revoked_before_the_decision_posts_nothing_and_raises_nothing(chat):
    pending, _ = _ask_from()
    assert pending.outcome_delivery == "channel"
    chat.consent["C123"] = False
    assert _bdecide(pending.request_id, _GATE.REJECT) == "denied"
    assert chat.slack == []


@pytest.mark.parametrize("flip", ["consent", "token"])
def test_a_chat_that_starts_accepting_posts_after_the_hold_is_told_the_decision(chat, flip):
    """Each post reads the chat when it is made: a chat that accepts the
    agent's posts by the decision is told it, as the run's ending already is."""
    if flip == "consent":
        chat.consent["C123"] = False
    else:
        chat.token = None
    pending, _ = _ask_from()
    assert pending.outcome_delivery == "channel" and pending.message.endswith(PROMISE)
    chat.consent["C123"], chat.token = True, "xoxb-test"
    _bdecide(pending.request_id, _GATE.REJECT)
    (post,) = chat.slack
    assert post["text"].startswith(f"Rejected — the request {pending.request_id}")


@pytest.mark.parametrize("shape", ["dm", "unreadable"])
def test_a_slack_dm_or_an_unreadable_consent_is_promised_on_the_condition_and_sent_nothing(
        chat, shape):
    """The sentence is conditional, so it is true here too: the chat does not
    accept the agent's posts (or cannot be read), and nothing is posted."""
    if shape == "unreadable":
        chat.consent_raises = True
    pending, _ = _ask_from(chat_id="D999" if shape == "dm" else "C123")
    assert pending.outcome_delivery == "channel" and pending.message.endswith(PROMISE)
    assert _bdecide(pending.request_id, _GATE.REJECT) == "denied"
    assert chat.slack == []


def test_whatsapp_keeps_nothing_will_be_sent_back(chat):
    pending, _ = _ask_from("whatsapp", "whatsapp:+100", None)
    assert pending.outcome_delivery == "none" and pending.message.endswith(NOTHING_BACK)


# ===========================================================================
# (c) A late success after a reaper failure
# ===========================================================================

LATE = "Paid invoice INV-7 for 100 EUR."
CORRECTED = "It finished after it was first reported as failed."


def _lease(eid, token):
    from sqlalchemy import update
    from db.engine import get_engine
    from db.tables import schedule_executions
    with get_engine().begin() as conn:
        conn.execute(update(schedule_executions).where(schedule_executions.c.id == eid)
                     .values(claim_token=token, lease_expires_at="2000-01-01T00:00:00Z",
                             claimed_by_worker="w1"))


def _fanout(eid):
    from services.event_dispatch_service import _terminal_side_effects
    _go(_terminal_side_effects(eid))


def _late_success(eid, **kw):
    assert db.update_execution_status(execution_id=eid, status=TaskExecutionStatus.SUCCESS,
                                      result=ExecutionResult(response=LATE), **kw)


def _failed(gate):
    return [t for t in _completions(gate) if "did not succeed" in t]


def _succeeded(gate):
    return [t for t in _completions(gate) if "It finished successfully" in t]


def test_a_late_success_after_a_reaper_park_reaches_the_requester(run, monkeypatch):
    from services import lease_reaper_service, platform_alerts
    monkeypatch.setattr(platform_alerts, "observe",
                        lambda *a, **k: platform_alerts.OBSERVED_CREATED)
    rid, eid = run.approve()
    _lease(eid, "tok-1")
    report = lease_reaper_service.reap_expired_leases(db, max_redelivery=0)
    assert report.parked_execution_ids == [eid]
    _go(_GATE.sweep())
    assert db.get_gate_request(rid)["state"] == "failed" and len(_failed(run)) == 1

    _late_success(eid, claim_token="tok-1")
    _fanout(eid)
    (text,) = _succeeded(run)
    assert LATE in text and CORRECTED in text and eid in text
    assert db.get_gate_request(rid)["state"] == "succeeded"
    _fanout(eid)
    _go(_GATE.sweep())
    assert len(_succeeded(run)) == 1 and len(_failed(run)) == 1


def test_the_push_stale_slot_failure_then_a_late_callback_is_corrected(run):
    """#1083: the stale-slot cleanup writes FAILED and spawns the terminal; a
    late result callback's SUCCESS (no token) beats FAILED."""
    rid, eid = run.approve()
    run.end(eid, TaskExecutionStatus.FAILED, error="lease_expired")
    _fanout(eid)
    _late_success(eid)
    _fanout(eid)
    assert len(_failed(run)) == 1 and len(_succeeded(run)) == 1


def test_a_correction_whose_fan_out_was_lost_is_found_by_the_sweep(run):
    rid, eid = run.approve()
    run.end(eid, TaskExecutionStatus.FAILED, error="lease_expired")
    _fanout(eid)
    _late_success(eid)
    _go(_GATE.sweep())
    assert len(_succeeded(run)) == 1 and db.get_gate_request(rid)["state"] == "succeeded"
    _go(_GATE.sweep())
    assert len(_succeeded(run)) == 1


@pytest.mark.parametrize("ended", ["2000-01-01T00:00:00Z", None])
def test_a_correction_that_landed_long_ago_is_recorded_silently_by_the_sweep(run, monkeypatch,
                                                                              ended):
    """An upgraded install: a run told `failed` before this change whose row
    a late result overturned long ago. The sweep corrects the record (a person
    reads its state in the chat that asked) but announces only a success within
    `CORRECTION_WINDOW_HOURS`, so nobody is woken months later. Once: the
    correction's own compare-and-set, never a notice on a later terminal. A
    success row with no end time is corrected the same way."""
    rid, eid = run.approve()
    run.end(eid, TaskExecutionStatus.FAILED, error="lease_expired")
    _fanout(eid)
    _late_success(eid)
    _hrun("UPDATE schedule_executions SET completed_at = :t WHERE id = :e", t=ended, e=eid)
    real, landed = db.correct_gate_request_failure, []

    def _count(request_id):
        landed.append(real(request_id))
        return landed[-1]
    monkeypatch.setattr(db, "correct_gate_request_failure", _count)
    told = len(_completions(run))
    _go(_GATE.sweep())
    assert db.get_gate_request(rid)["state"] == "succeeded"
    _go(_GATE.sweep())
    _fanout(eid)
    assert landed == [True] and _succeeded(run) == [] and len(_completions(run)) == told


def test_two_reporters_of_one_correction_send_one_notice(run):
    rid, eid = run.approve()
    run.end(eid, TaskExecutionStatus.FAILED, error="lease_expired")
    _fanout(eid)
    _late_success(eid)

    async def _both():
        return await asyncio.gather(_GATE.report_completion_on_terminal(eid),
                                    _GATE.report_completion_on_terminal(eid))
    assert sorted(_go(_both()), key=str) == [None, "succeeded"]
    assert len(_succeeded(run)) == 1


@pytest.mark.parametrize("status", [TaskExecutionStatus.FAILED, TaskExecutionStatus.CANCELLED])
def test_a_run_that_stays_failed_or_was_cancelled_is_reported_once(run, status):
    rid, eid = run.approve()
    run.end(eid, status, error="boom")
    _fanout(eid)
    _fanout(eid)
    _go(_GATE.sweep())
    assert len(_completions(run)) == 1 and _succeeded(run) == []


def test_a_success_landing_after_the_failure_was_claimed_is_told_as_the_success_only(run, monkeypatch):
    """The failure's reporter re-reads the row before it notifies: the run has
    succeeded since, so the requester is told the success, never the failure."""
    rid, eid = run.approve()
    run.end(eid, TaskExecutionStatus.FAILED, error="lease_expired")
    real = db.transition_gate_request

    def _then_late(request_id, to_state, **kw):
        won = real(request_id, to_state, **kw)
        if won and to_state == "failed":
            _late_success(eid)
        return won
    monkeypatch.setattr(db, "transition_gate_request", _then_late)
    _fanout(eid)
    assert _failed(run) == [] and len(_succeeded(run)) == 1
    assert db.get_gate_request(rid)["state"] == "succeeded"


def test_a_reporter_that_lost_to_the_failure_tells_the_late_success(run, monkeypatch):
    """The late result's own reporter read the record while it still said
    `dispatched`; the failure was recorded first, so its success edge is
    refused — and it tells the correction instead of nothing."""
    rid, eid = run.approve()
    stale = db.get_gate_request(rid)
    run.end(eid, TaskExecutionStatus.FAILED, error="lease_expired")
    _fanout(eid)
    _late_success(eid)
    real = db.get_gate_request_by_dispatched_execution
    reads = []

    def _stale_once(execution_id):
        reads.append(execution_id)
        return dict(stale) if len(reads) == 1 else real(execution_id)
    monkeypatch.setattr(db, "get_gate_request_by_dispatched_execution", _stale_once)
    assert _go(_GATE.report_completion_on_terminal(eid)) == "succeeded"
    assert len(_failed(run)) == 1 and len(_succeeded(run)) == 1


def test_a_success_landing_while_the_failure_is_being_told_is_told_first(run, monkeypatch):
    """The documented limit: the row read just before notifying still said
    failed, and the late success's correction is sent while the failure notice
    is on its way — so the requester reads the success, then the failure."""
    rid, eid = run.approve()
    run.end(eid, TaskExecutionStatus.FAILED, error="lease_expired")
    real = _GATE._audit_outcome

    async def _late_while_telling(record, outcome, **kw):
        if outcome == "failed":
            _late_success(eid)
            await _GATE.report_completion_on_terminal(eid)
        return await real(record, outcome, **kw)
    monkeypatch.setattr(_GATE, "_audit_outcome", _late_while_telling)
    _fanout(eid)
    texts = _completions(run)
    assert len(texts) == 2
    assert "It finished successfully" in texts[0] and "did not succeed" in texts[1]


def test_a_person_requester_gets_a_second_inbox_notice(run):
    from test_3520_gate_completion_notice import _person_notes
    from test_ent751_gate_dispatch import _answer, _raise_request, _resolve
    asker = "asker-4977@example.com"
    rid = _raise_request(_GATE.Requester(kind="person", key=f"person:{asker}", email=asker,
                                         is_person=True))
    _answer(rid, _GATE.APPROVE)
    assert _resolve(rid) == "dispatched"
    eid = db.get_gate_request(rid)["dispatched_execution_id"]
    run.end(eid, TaskExecutionStatus.FAILED, error="lease_expired")
    _fanout(eid)
    _late_success(eid)
    _fanout(eid)
    notes = [n["question"] for n in _person_notes() if n["addressed_to_email"] == asker]
    assert [n for n in notes if "did not succeed" in n]
    (done,) = [n for n in notes if "It finished successfully" in n]
    assert LATE in done and CORRECTED in done


def test_a_lifted_workspace_run_posts_its_corrected_reply(run, monkeypatch):
    """A run lifted to its approver reports to the Workspace chat under a
    per-request key; the correction is posted under its own key."""
    from services import approver_run_service
    posts = []

    async def _post(agent, target, *, status, text, execution_id, body=None):
        posts.append((status, text))
        return True
    monkeypatch.setattr(approver_run_service, "_post", _post)

    async def _dispatch(record, execution_id):
        db.create_task_execution(agent_name=DFIN, message="/pay-invoice",
                                 triggered_by=approver_run_service.TRIGGER,
                                 execution_id=execution_id)
        db.update_execution_status(execution_id=execution_id, status=TaskExecutionStatus.RUNNING)
        return "admitted"
    monkeypatch.setattr(_GATE, "_dispatch_approved", _dispatch)
    rid, eid = run.approve()
    record = db.get_gate_request(rid)
    _set_dispatch(rid, {**(record.get("dispatch") or {}), "source_channel": "portal",
                        "source_channel_chat_id": "ws-session-4977",
                        "source_channel_client": "client-4977@example.com"})
    run.end(eid, TaskExecutionStatus.FAILED, error="lease_expired")
    _fanout(eid)
    _late_success(eid)
    _fanout(eid)
    assert posts == [("failed", "lease_expired"), ("success", LATE)]
