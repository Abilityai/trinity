"""
A gated request made in a room is answered in that room (trinity#4549).

A room wake that names a gated skill is held, and its record is a `channel`
requester whose frozen dispatch says `source_channel = room` and which room.
Before this fix the room heard nothing after the held line: `outcome_delivery`
mapped every channel requester to "none", so no decision reached the room, the
approved run's reply was posted nowhere (no completion leg posts into a room),
and the approved run carried none of the room's audience framing.

Now a room requester's delivery is `room`: every decision is one system line in
the room (who decided is named only by a seated participant identity, else
"the agent's approver"; never a rejection reason, an execution id or an
internal error), the approved run is framed for the room at approval time, and
its ending is posted into the room — a successful reply as the agent's own
message, any other ending as one person-safe line — at most once.

Harness: a real room (engine, transcript, holds), the real gate, the real ask
sink, the real `resolve` -> `_approve` -> `_dispatch_approved` over the real
schema, the real terminal fan-out (`event_dispatch_service._terminal_side_effects`)
AND the generic channel completion report, both driven for every ending.
Stubbed: the agent's HTTP turn (`_admission_gate`), capacity, the background run
(`chat_execution_service.run_async_task`, which writes the terminal row), the
gate map and the in-container fingerprint read.

Requirement: docs/memory/requirements/security.md (gated skills)
Related flow: docs/memory/feature-flows/skill-gate.md
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from db_harness import db_backend, run as _hrun  # noqa: E402,F401

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ent751_gate_entries import FIN, OWNER, OWNER_EMAIL, REQ, world  # noqa: E402,F401

import services.ask_service as _ASK  # noqa: E402
import services.skill_gate_service as _GATE  # noqa: E402
from database import db  # noqa: E402
from db.write_params import ExecutionResult  # noqa: E402
from models import TaskExecutionStatus, User  # noqa: E402
from services.execution_envelope import TaskExecutionResult  # noqa: E402

pytestmark = pytest.mark.unit

REQUEST = f"@{FIN} /pay-invoice INV-7"
REPLY = "Paid invoice INV-7 for 100 EUR."
RAW_ERROR = "Subscription sk-live-trail exhausted: Tried: acct-a (auth) -> acct-b (rate limit)"
CLIENT = "client-4549@example.com"
MATE, MATE_EMAIL = "gate-mate-4549", "mate-4549@example.com"
NO_REPLY = f"{FIN} could not complete the approved request: The agent couldn't finish this."
RUN_LINE = ("This run carries out a request that was made in a room and approved. Your final "
            "reply is posted into that room as your message, where every participant reads it.")


# ---------------------------------------------------------------------------
# The world
# ---------------------------------------------------------------------------

@pytest.fixture
def env(world, monkeypatch):  # noqa: F811 — the imported `world` fixture
    import dependencies
    import services.capacity_manager as _CM
    import services.chat_execution_service as _CE
    import services.task_execution_service as tes
    from shared_sessions import service

    monkeypatch.setattr(dependencies, "assert_agent_access", lambda *a, **k: None)
    monkeypatch.setattr(tes, "dispatch_breaker_active", lambda _n: False)
    monkeypatch.setattr(_ASK, "_observers", [])
    monkeypatch.delenv("PULL_MODE_PILOT_AGENTS", raising=False)

    state = SimpleNamespace(turns=[], spawned=[], admissions=[], admit="admitted",
                            admit_raises=None, block=None,
                            ending=(TaskExecutionStatus.SUCCESS, REPLY, None),
                            replies={FIN: f"{FIN} ordinary reply", REQ: f"{REQ} ordinary reply"})

    async def _answer(self, **kw):           # an ordinary room turn
        state.turns.append(kw)
        if state.block is not None and kw["agent_name"] == REQ:
            await state.block.wait()
        return False, TaskExecutionResult(
            execution_id=kw["execution_id"], status="success",
            response=state.replies[kw["agent_name"]], session_id=f"sess-{kw['agent_name']}")

    monkeypatch.setattr(tes.TaskExecutionService, "_admission_gate", _answer)

    class _Cap:
        async def acquire(self, **kw):
            state.admissions.append(kw)
            if state.admit_raises is not None:
                raise state.admit_raises
            return SimpleNamespace(state=state.admit, queue_position=None)

    monkeypatch.setattr(_CM, "get_capacity_manager", lambda: _Cap())

    async def _run_async_task(**kw):          # the approved run writes its own terminal row
        state.spawned.append(kw)
        status, response, error = state.ending
        db.update_execution_status(execution_id=kw["execution_id"], status=status,
                                   result=ExecutionResult(response=response, error=error))

    monkeypatch.setattr(_CE, "run_async_task", _run_async_task)

    person = User(id=world.owner_id, username=OWNER, email=OWNER_EMAIL, role="user")
    room = service.create_room(person, "Ops", [FIN, REQ])
    state.service, state.room, state.person, state.world = service, room["id"], person, world
    return state


async def _drain():
    """Every task the gate spawned (approved runs, the room post) — awaited in
    the loop that spawned them."""
    for _ in range(50):
        pending = [t for t in list(_GATE._inflight) if not t.done()]
        if not pending:
            return
        await asyncio.gather(*pending, return_exceptions=True)


def _run(coro):
    async def _main():
        out = await coro
        await _drain()
        return out
    return asyncio.run(_main())


def _rows(env, since=0):
    from shared_sessions import db as room_db
    return [m for m in room_db.get_messages(env.room) if m["seq"] > since]


def _top(env):
    return max((m["seq"] for m in _rows(env)), default=0)


def _lines(rows):
    return [m["content"] for m in rows if m["sender_kind"] == "system"]


def _agent_rows(rows, agent=FIN):
    return [m for m in rows if m["sender_kind"] == "agent" and m["sender_identity"] == agent]


def _hold(env, poster=None, text=REQUEST):
    _run(env.service.post_message(poster or env.person, env.room, text))
    (record,) = db.list_pending_gate_requests(FIN)
    return record


def _decide(rid, response=_GATE.APPROVE, *, by=OWNER_EMAIL, reason=None, user=None,
            responded_by_id=None):
    row = db.get_operator_queue_item_for_agent_by_request_id(FIN, rid)
    _ASK.answer(row, response=response, response_text=reason,
                actor=_ASK.Actor(email=by, user=user), responded_by_id=responded_by_id)
    return _run(_GATE.resolve(rid))


def _eid(rid):
    return db.get_gate_request(rid)["dispatched_execution_id"]


def _terminal(eid, status="success", summary=REPLY):
    """The run's terminal as production drives it: the fan-out (whose gate
    reporter posts into the room) and then the generic channel completion
    report (which must post nothing for a room run)."""
    from services import channel_completion_report
    from services.event_dispatch_service import _terminal_side_effects

    async def _go():
        await _terminal_side_effects(eid)
        await channel_completion_report.report_completion(
            execution_id=eid, agent_name=FIN, status=status, summary_or_error=summary)
    _run(_go())


def _approved_line(rid, who=OWNER):
    return (f"Approved — the request {rid} to run the skill pay-invoice on {FIN} was "
            f"approved by {who}; {FIN} will run it now.")


# ---------------------------------------------------------------------------
# The approved run's reply lands in the room as the agent, once
# ---------------------------------------------------------------------------

def test_an_approved_requests_reply_is_posted_into_the_room_as_the_agent(env):
    record = _hold(env)
    rid, before = record["request_id"], _top(env)
    assert _decide(rid) == "dispatched"
    eid = _eid(rid)
    _terminal(eid)

    new = _rows(env, before)
    (reply,) = _agent_rows(new)
    assert reply["content"] == REPLY
    assert reply["execution_id"] == eid
    assert _lines(new) == [_approved_line(rid)]
    assert db.get_gate_request(rid)["state"] == "succeeded"


def test_the_reply_and_the_decision_line_are_posted_once(env):
    record = _hold(env)
    rid, before = record["request_id"], _top(env)
    _decide(rid)
    eid = _eid(rid)
    _terminal(eid)
    _terminal(eid)
    _run(_GATE.sweep())

    new = _rows(env, before)
    assert len(_agent_rows(new)) == 1
    assert _lines(new) == [_approved_line(rid)]


def test_two_reporters_reading_one_snapshot_post_once(env, monkeypatch):
    """Two terminal reporters can both read the record as `dispatched` before
    either moves it; the state compare-and-set is the only thing that decides."""
    record = _hold(env)
    rid, before = record["request_id"], _top(env)
    _decide(rid)
    eid = _eid(rid)
    snapshot = dict(db.get_gate_request(rid))
    monkeypatch.setattr(db, "get_gate_request_by_dispatched_execution", lambda e: dict(snapshot))

    async def _both():
        return [await _GATE.report_completion_on_terminal(eid),
                await _GATE.report_completion_on_terminal(eid)]
    assert _run(_both()) == ["succeeded", None]
    assert len(_agent_rows(_rows(env, before))) == 1


def test_no_completion_channel_posts_a_room_run():
    """The gate's reporter is the room's one writer: a `room` resolver here
    would post the reply a second time (and every room-stamped child's)."""
    from services import channel_completion_report
    assert "room" not in channel_completion_report._CHANNEL_RESOLVERS


# ---------------------------------------------------------------------------
# Any other ending is one person-safe line, and no agent message
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("ending, line", [
    ((TaskExecutionStatus.FAILED, None, RAW_ERROR), NO_REPLY),
    ((TaskExecutionStatus.CANCELLED, None, "cancelled by user"),
     f"{FIN}'s approved run was stopped."),
    ((TaskExecutionStatus.SKIPPED, None, "skipped: queue overflow at redis://10.0.0.5"), NO_REPLY),
    ((TaskExecutionStatus.SUCCESS, "   ", None),
     f"{FIN} could not complete the approved request (no response)."),
], ids=["failed", "cancelled", "skipped", "empty_success"])
def test_a_run_that_did_not_reply_is_one_person_safe_line(env, ending, line):
    env.ending = ending
    record = _hold(env)
    rid, before = record["request_id"], _top(env)
    _decide(rid)
    status = getattr(ending[0], "value", ending[0])
    _terminal(_eid(rid), status=status, summary=ending[2])

    new = _rows(env, before)
    assert _agent_rows(new) == []
    assert _lines(new) == [_approved_line(rid), line]
    assert "sk-live" not in " ".join(_lines(new)) and "10.0.0.5" not in " ".join(_lines(new))


def test_a_run_ended_while_the_backend_was_down_is_reported_by_the_sweep_once(env, monkeypatch):
    """The shutdown cancel writes FAILED without the terminal fan-out; the
    sweep's ended-unreported pass is what tells the room."""
    import services.chat_execution_service as _CE

    async def _never_finishes(**kw):
        env.spawned.append(kw)
    monkeypatch.setattr(_CE, "run_async_task", _never_finishes)
    record = _hold(env)
    rid, before = record["request_id"], _top(env)
    _decide(rid)
    db.update_execution_status(execution_id=_eid(rid), status=TaskExecutionStatus.FAILED,
                               result=ExecutionResult(error=RAW_ERROR))
    _run(_GATE.sweep())
    _run(_GATE.sweep())

    new = _rows(env, before)
    assert _lines(new) == [_approved_line(rid), NO_REPLY]
    assert RAW_ERROR not in " ".join(_lines(new))


# ---------------------------------------------------------------------------
# Every decision is one line; who decided only by a seated identity
# ---------------------------------------------------------------------------

def _stale(env, monkeypatch):
    async def _changed(agent, names):
        return {n: {"fingerprint": "fp-changed", "kind": "own"} for n in names}
    monkeypatch.setattr(_GATE, "read_skill_fingerprints", _changed)


def _unreachable(env, monkeypatch):
    async def _none(agent, names):
        return None
    monkeypatch.setattr(_GATE, "read_skill_fingerprints", _none)


def _admission_raises(env, monkeypatch):
    env.admit_raises = RuntimeError("redis://10.0.0.5:6379 refused: capacity backend down")


def _expire(rid):
    _hrun("UPDATE operator_queue SET expires_at = '2000-01-01T00:00:00Z' WHERE request_id = :r",
          r=rid)
    _ASK.expire()
    _run(_GATE.resolve(rid))


def _cancel(rid):
    row = db.get_operator_queue_item_for_agent_by_request_id(FIN, rid)
    _ASK.cancel(row["id"], actor=_ASK.Actor(email=OWNER_EMAIL), reason="SECRET-REASON")
    _run(_GATE.resolve(rid))


_HEAD = "the request {rid} to run the skill pay-invoice on {fin}"
_DECISIONS = {
    "rejected": (lambda rid: _decide(rid, _GATE.REJECT, reason="SECRET-REASON: vendor is fraud"),
                 None, "Rejected — " + _HEAD + " was rejected by {who}; nothing was run."),
    "expired": (_expire, None,
                "Expired — " + _HEAD + " expired before anyone decided; nothing was run."),
    "cancelled": (_cancel, None,
                  "Cancelled — " + _HEAD + " was cancelled by {who}; nothing was run."),
    "stale": (_decide, _stale,
              "Not run — " + _HEAD + " was approved by {who}, but the skill changed on {fin} "
              "after it was asked for, so nothing was run. Ask again."),
    "not_run": (_decide, _unreachable,
                "Not run — " + _HEAD + " was approved by {who}, but it could not run."),
    "admission_error": (_decide, _admission_raises,
                        "Not run — " + _HEAD + " was approved by {who}, but it could not run."),
}


@pytest.mark.parametrize("seated", [True, False], ids=["seated", "not_seated"])
@pytest.mark.parametrize("case", list(_DECISIONS))
def test_each_decision_is_one_line_in_the_room(env, monkeypatch, case, seated):
    from shared_sessions import db as room_db
    from utils.helpers import utc_now_iso

    end, setup, expected = _DECISIONS[case]
    record = _hold(env)
    rid = record["request_id"]
    if setup:
        setup(env, monkeypatch)
    if not seated:   # the decider (the owner, the room's creator) has left
        room_db.remove_participant(env.room, "user", OWNER, utc_now_iso())
    before = _top(env)
    end(rid)

    who = OWNER if seated else "the agent's approver"
    new = _rows(env, before)
    assert _lines(new) == [expected.format(rid=rid, fin=FIN, who=who)]
    text = " ".join(_lines(new))
    assert OWNER_EMAIL not in text and "SECRET-REASON" not in text
    assert "10.0.0.5" not in text and "is it running" not in text
    assert _agent_rows(new) == []


def test_a_decision_line_is_posted_once_however_often_it_is_sent(env):
    record = _hold(env)
    rid = record["request_id"]
    db.transition_gate_request(rid, "denied", detail="answered")
    before = _top(env)
    _run(_GATE._notify(record, "denied", decider=OWNER_EMAIL))
    _run(_GATE._notify(record, "denied", decider=OWNER_EMAIL))
    assert len(_lines(_rows(env, before))) == 1


def test_an_unconfirmed_run_reads_as_not_confirmed(env):
    record = _hold(env)
    before = _top(env)
    _run(_GATE._notify(record, "unknown", decider=OWNER_EMAIL))
    assert _lines(_rows(env, before)) == [
        f"Not confirmed — the request {record['request_id']} to run the skill pay-invoice on "
        f"{FIN} was approved by {OWNER}, but the run could not be confirmed to have started. "
        "It was not retried."]


# ---------------------------------------------------------------------------
# The held line says what will come back
# ---------------------------------------------------------------------------

def test_the_held_line_says_the_decision_and_the_reply_will_be_posted_here(env):
    record = _hold(env)
    rid = record["request_id"]
    held = [line for line in _lines(_rows(env)) if rid in line]
    assert held == [
        f"Not run: the skill pay-invoice on {FIN} needs approval before it can run. Request "
        f"{rid} is waiting for a decision. The decision will be posted here, and if it is "
        f"approved, {FIN}'s reply will be posted here when it finishes."]
    assert _GATE._pending_from_record(record, "primary").detail()["outcome_delivery"] == "room"


# ---------------------------------------------------------------------------
# The run is framed for the room as it is at approval
# ---------------------------------------------------------------------------

def _prompt(env):
    (run,) = env.spawned
    return run["request"].system_prompt or ""


def test_a_client_seated_after_the_hold_frames_the_run_for_a_person(env):
    from shared_sessions import db as room_db
    from services.platform_prompt_service import build_user_facing_room_prompt
    from utils.helpers import utc_now_iso

    record = _hold(env)
    room_db.seat_person(env.room, "workspace_user", CLIENT, "collaborator", 0, utc_now_iso())
    _decide(record["request_id"])
    assert build_user_facing_room_prompt() in _prompt(env)
    assert RUN_LINE in _prompt(env)


def test_a_client_who_left_before_approval_does_not_frame_the_run(env):
    from shared_sessions import db as room_db
    from utils.helpers import utc_now_iso

    room_db.seat_person(env.room, "workspace_user", CLIENT, "collaborator", 0, utc_now_iso())
    record = _hold(env)
    room_db.remove_participant(env.room, "workspace_user", CLIENT, utc_now_iso())
    _decide(record["request_id"])
    assert _prompt(env) == RUN_LINE


def test_an_unreadable_roster_at_approval_frames_the_run_for_a_person(env, monkeypatch):
    from shared_sessions import db as room_db
    from services.platform_prompt_service import build_user_facing_room_prompt

    record = _hold(env)

    def _boom(room_id):
        raise RuntimeError("db down")
    monkeypatch.setattr(room_db, "list_participants", _boom)
    _decide(record["request_id"])
    assert build_user_facing_room_prompt() in _prompt(env)
    assert RUN_LINE in _prompt(env)


def test_a_queued_run_keeps_its_room_framing_and_is_not_said_to_be_running(env):
    env.admit = "queued"
    record = _hold(env)
    rid, before = record["request_id"], _top(env)
    assert _decide(rid) == "dispatched"
    assert env.spawned == []
    payload = env.admissions[-1]["overflow_payload"]
    assert RUN_LINE in (payload.request.system_prompt or "")
    (line,) = _lines(_rows(env, before))
    assert line == _approved_line(rid)
    assert "running" not in line


def test_a_room_gone_at_approval_gives_the_run_no_room_framing(env):
    """Nothing will be posted, so the run is not told its reply goes there."""
    record = _hold(env)
    _hrun("DELETE FROM enterprise_room_messages WHERE room_id = :r", r=env.room)
    _hrun("DELETE FROM enterprise_room_participants WHERE room_id = :r", r=env.room)
    _hrun("DELETE FROM enterprise_rooms WHERE id = :r", r=env.room)
    _decide(record["request_id"])
    assert RUN_LINE not in _prompt(env)
    assert _prompt(env) == ""


# ---------------------------------------------------------------------------
# A run lifted to its approver (trinity-enterprise#1437) reaches the room
# ---------------------------------------------------------------------------

def test_a_shared_persons_request_approved_by_the_owner_replies_in_the_room(env):
    """Real lift eligibility: a shared person (no shell) posts the request, the
    agent's owner approves by account."""
    from db_models import UserCreate
    from shared_sessions import db as room_db
    from utils.helpers import utc_now_iso

    db.create_user(UserCreate(username=MATE, role="user", email=MATE_EMAIL))
    db.share_agent(FIN, OWNER, MATE_EMAIL)
    room_db.seat_person(env.room, "user", MATE, "collaborator", 0, utc_now_iso())
    mate = User(id=db.get_user_by_username(MATE)["id"], username=MATE, email=MATE_EMAIL,
                role="user")
    record = _hold(env, poster=mate)
    rid, before = record["request_id"], _top(env)
    _decide(rid, user=env.person, responded_by_id=str(env.world.owner_id))
    eid = _eid(rid)
    assert db.get_execution(eid).triggered_by == "approved_action"     # lifted for real
    assert _GATE.approver_run_service.GATE_REPLY_LINE in _prompt(env)
    assert RUN_LINE in _prompt(env)
    _terminal(eid)

    (reply,) = _agent_rows(_rows(env, before))
    assert reply["content"] == REPLY and reply["execution_id"] == eid


# ---------------------------------------------------------------------------
# The room changed while the run ran
# ---------------------------------------------------------------------------

def test_an_agent_removed_before_the_end_gets_a_line_not_a_message(env):
    record = _hold(env)
    rid = record["request_id"]
    _decide(rid)
    env.service.remove_participant(env.person, env.room, FIN)
    before = _top(env)
    _terminal(_eid(rid))
    new = _rows(env, before)
    assert _agent_rows(new) == []
    assert _lines(new) == [f"{FIN}'s approved run finished, but {FIN} has left the room; "
                           "its reply was not posted."]


@pytest.mark.parametrize("how", ["closed", "expired_but_open"])
def test_a_room_closed_before_the_end_gets_the_closed_line(env, how):
    from shared_sessions import db as room_db
    from utils.helpers import utc_now_iso

    record = _hold(env)
    rid = record["request_id"]
    _decide(rid)
    if how == "closed":
        room_db.close_room(env.room, "user_closed", utc_now_iso())
    else:
        _hrun("UPDATE enterprise_rooms SET expires_at = '2000-01-01T00:00:00Z' WHERE id = :r",
              r=env.room)
    before = _top(env)
    _terminal(_eid(rid))
    new = _rows(env, before)
    assert _agent_rows(new) == []
    assert _lines(new) == [f"{FIN}'s reply arrived after the room closed and was not posted."]


def test_a_room_that_is_gone_gets_nothing_and_the_record_stands(env):
    record = _hold(env)
    rid = record["request_id"]
    _decide(rid)
    _hrun("DELETE FROM enterprise_room_messages WHERE room_id = :r", r=env.room)
    _hrun("DELETE FROM enterprise_room_participants WHERE room_id = :r", r=env.room)
    _hrun("DELETE FROM enterprise_rooms WHERE id = :r", r=env.room)
    _terminal(_eid(rid))
    assert _rows(env) == []
    assert db.get_gate_request(rid)["state"] == "succeeded"


def test_a_failed_post_leaves_the_record_and_says_so(env, monkeypatch):
    record = _hold(env)
    rid = record["request_id"]
    _decide(rid)

    async def _boom(*a, **k):
        raise RuntimeError("insert failed")
    monkeypatch.setattr(env.service, "post_message", _boom)
    before = _top(env)
    assert _run(_GATE.report_completion_on_terminal(_eid(rid))) == "succeeded"
    assert _lines(_rows(env, before)) == [f"{FIN}'s reply could not be posted (RuntimeError)."]
    assert db.get_gate_request(rid)["state"] == "succeeded"


# ---------------------------------------------------------------------------
# The stored record decides, and only a room record
# ---------------------------------------------------------------------------

def test_a_request_held_before_the_upgrade_is_answered_in_its_room(env):
    """A record written before this change has the same shape (nothing new is
    stored): its delivery is read off the stored dispatch when it is decided."""
    template = _hold(env)
    rid = "gate-pre-upgrade-4549"
    db.create_gate_request(
        request_id=rid, agent_name=FIN, skills=template["skills"],
        request_text=template["request_text"], fingerprints=template["fingerprints"],
        requester_kind="channel", requester_key=template["requester_key"],
        requester_email=template.get("requester_email"), triggered_by="room",
        dispatch=dict(template["dispatch"]))
    receipt = _GATE._raise_ask(FIN, {
        "request_id": rid, "type": "approval", "priority": "high",
        "title": "Approve pay-invoice", "question": "A room conversation asked.",
        "options": list(_GATE.OPTIONS), "to": "primary"})
    db.attach_gate_ask(rid, receipt["id"])
    before = _top(env)
    assert _decide(rid) == "dispatched"
    _terminal(_eid(rid))
    new = _rows(env, before)
    assert _lines(new) == [_approved_line(rid)]
    assert [m["content"] for m in _agent_rows(new)] == [REPLY]


def test_a_messaging_channel_request_never_touches_the_room(env):
    """A Slack or Telegram request is told in its own chat, each post under
    that chat's consent when it is made (trinity#4977), never in a room, even
    when its chat id equals a room's id."""
    rec, _ = db.create_gate_request(
        request_id="gate-slack-4549", agent_name=FIN, skills=["pay-invoice"],
        request_text="/pay-invoice", requester_kind="channel", requester_key="channel:slack:x",
        dispatch={"triggered_by": "slack", "source_channel": "slack",
                  "source_channel_chat_id": env.room})
    assert _GATE._pending_from_record(rec, "primary").detail()["outcome_delivery"] == "channel"
    before = _top(env)
    _run(_GATE._notify(rec, "denied", decider=OWNER_EMAIL))
    assert _rows(env, before) == []


# ---------------------------------------------------------------------------
# The reply is part of the room
# ---------------------------------------------------------------------------

def test_the_agents_next_wake_shows_its_reply_and_never_the_held_post(env):
    record = _hold(env)
    rid = record["request_id"]
    _decide(rid)
    _terminal(_eid(rid))
    env.turns.clear()
    _run(env.service.post_message(env.person, env.room, f"@{FIN} what did you do?"))
    (turn,) = [t for t in env.turns if t["agent_name"] == FIN]
    assert REPLY in turn["message"]
    assert "/pay-invoice INV-7" not in turn["message"]


MENTION = f"{REPLY} @{REQ} please file the receipt."


def test_a_reachable_mention_in_the_reply_wakes_that_agent(env):
    env.ending = (TaskExecutionStatus.SUCCESS, MENTION, None)
    record = _hold(env)
    _decide(record["request_id"])
    env.turns.clear()
    _terminal(_eid(record["request_id"]))
    assert [t["agent_name"] for t in env.turns] == [REQ]


def test_an_unreachable_mention_wakes_nobody_and_the_room_says_so(env, monkeypatch):
    env.ending = (TaskExecutionStatus.SUCCESS, MENTION, None)
    record = _hold(env)
    _decide(record["request_id"])
    monkeypatch.setattr(env.service, "_reach_principal", lambda room_id: None)
    env.turns.clear()
    before = _top(env)
    _terminal(_eid(record["request_id"]))
    assert env.turns == []
    assert (f"{REQ} could not be reached (no longer shared with the sender)."
            in _lines(_rows(env, before)))


def test_a_self_mention_wakes_nothing(env):
    env.ending = (TaskExecutionStatus.SUCCESS, f"{REPLY} (@{FIN} done)", None)
    record = _hold(env)
    _decide(record["request_id"])
    env.turns.clear()
    _terminal(_eid(record["request_id"]))
    assert env.turns == []
    assert len(_agent_rows(_rows(env))) == 1


def test_the_rooms_wake_cap_holds_for_the_reply(env, monkeypatch):
    """The reply path runs the room's wake cap. The limiter answers with its
    real result type (#4980): the cap reads `.allowed`."""
    from services import rate_limiter as rl

    env.ending = (TaskExecutionStatus.SUCCESS, MENTION, None)
    record = _hold(env)
    _decide(record["request_id"])
    monkeypatch.setattr(rl, "check", lambda key, *a, **k: rl.RateLimitResult(not key.startswith("room_wake:"), 0, 0, 0))
    env.turns.clear()
    before = _top(env)
    _terminal(_eid(record["request_id"]))
    assert env.turns == []
    assert any("reached the wake limit" in line for line in _lines(_rows(env, before)))


def test_the_terminal_report_does_not_wait_for_the_mention_chain(env):
    env.ending = (TaskExecutionStatus.SUCCESS, MENTION, None)
    record = _hold(env)
    _decide(record["request_id"])
    eid = _eid(record["request_id"])

    async def _go():
        env.block = asyncio.Event()
        out = await asyncio.wait_for(_GATE.report_completion_on_terminal(eid), timeout=5)
        # Let the post land and the woken turn start. The wake reads who the turn is
        # for on a worker thread, so the turn starts after a wall-clock wait, not after
        # a count of loop turns: wait for it, bounded.
        deadline = asyncio.get_running_loop().time() + 5
        while not env.turns and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.01)
        started = [t["agent_name"] for t in env.turns]
        env.block.set()
        return out, started
    env.turns.clear()
    out, started = _run(_go())
    assert out == "succeeded"
    assert started == [REQ]           # blocked inside its turn while the report returned
    assert len(_agent_rows(_rows(env))) == 1
