"""What an agent's key reads while a turn runs whose reply other people read.

In a room, and in a group thread of a channel, the reply is read by everybody
there. The key then lists and opens none of the person's runs that started
elsewhere. The turn's own run and the runs it started stay readable by id, and
so does the result of a run the same person started from the same room. Work the
agent hands on answers where the turn it came from answers. Where nobody can
tell who reads the reply, the key reads the same nothing. In a one-to-one
conversation the key reads what it read before.

Real rows on a real database, the real `get_current_user`, real agent keys, the
real routes, the room's own person rule and the real channel router.
Related flow: docs/memory/feature-flows/executions-dashboard.md
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ent1625_door_match_tier as DOOR  # noqa: E402 - the channel router's harness
from test_agent_key_conversations import (  # noqa: E402,F401 - fixtures
    NARROWED, TURN, _run_of, db_backend, rooms,
)
from test_agent_key_run_reads import (  # noqa: E402,F401 - fixtures
    BY_ID, FULL, NONE, _finish, _live, _schedule, _scheduled, _started, _workspace, desk, manages,
    statements,
)
from test_ent1625_door_match_tier import _real_routers_auth, channel, world  # noqa: E402,F401 - fixtures

import dependencies  # noqa: E402
from database import db  # noqa: E402
from db.engine import get_engine  # noqa: E402
from db.write_params import ExecutionSource, TaskExecutionFields  # noqa: E402
from db_models import McpApiKeyCreate, ScheduleCreate  # noqa: E402
from models import ActivityCreate  # noqa: E402
from routers import agent_config, chat, executions, schedules  # noqa: E402
from services import turn_tier_service as T  # noqa: E402
from services.agent_service import queue  # noqa: E402
from shared_sessions import service as room_service  # noqa: E402
from utils.read_narrowing import ReadNarrowedMiddleware  # noqa: E402

pytestmark = pytest.mark.unit

PEOPLE = ("shared", "member", "seated")
SHARED_REPLY = "shared_reply"
# The detail read alone answers, and not in the list, the log or the stream.
RESULT = (False, 200, 404, 404)


# ---------------------------------------------------------------------------
# A room
# ---------------------------------------------------------------------------

def _room(d, who, entry="signed in", room="room-1", **fields):
    """A room turn of `who`, stamped by the room's own rule for who it is for."""
    user = SimpleNamespace(id=d.ids[who], email=d.mail[who], agent_name=None, is_portal=entry == "Workspace")
    user_id, email = room_service._turn_person(user, d.mail[who], d.agent)
    assert (user_id is None) is (entry == "Workspace") and email == d.mail[who]
    return db.create_task_execution(
        agent_name=d.agent, message="work", triggered_by="room", fields=TaskExecutionFields(
            source_user_id=user_id, source_user_email=email, source_channel="room",
            source_channel_chat_id=room, source_channel_client=email, **fields)).id


def _running(run):
    db.update_execution_status(run, "running")
    return run


def _room_turn(d, who, entry="signed in", room="room-1"):
    return _running(_room(d, who, entry, room))


THEIRS = {
    "chat": lambda d, who: _run_of(d, "chat", who),
    "session": lambda d, who: _run_of(d, "session", who),
    "chat tab task": lambda d, who: _run_of(d, "manual", who),
    "own MCP call": lambda d, who: _run_of(d, "mcp", who),
    "called for them": lambda d, who: _run_of(d, "agent", who, source_agent_name=d.caller),
    "own schedule": lambda d, who: _scheduled(d, who)[0],
    "Workspace": lambda d, who: _workspace(d, who),
    "earlier room turn": lambda d, who: _room(d, who),
    "owner's chat": lambda d, who: _run_of(d, "chat", "owner"),
    "owner's schedule": lambda d, who: _scheduled(d, "owner")[0],
}


@pytest.mark.parametrize("entry", ("signed in", "Workspace"))
@pytest.mark.parametrize("who", PEOPLE)
@pytest.mark.parametrize("kind", THEIRS)
def test_a_rooms_turn_reads_none_of_the_persons_runs(desk, kind, who, entry):  # noqa: F811
    run = _finish(THEIRS[kind](desk, who))
    turn = _room_turn(desk, who, entry)
    assert {"named": desk.reads(run, turn), "not named": desk.reads(run)} == {"named": NONE, "not named": NONE}


@pytest.mark.parametrize("who", PEOPLE)
def test_a_rooms_turn_reads_its_own_run_and_the_runs_it_started_by_id(desk, who):  # noqa: F811
    turn = _room_turn(desk, who)
    here, there = _started(desk, turn, who, trigger="self_task"), _started(desk, turn, who, desk.callee)
    assert desk.reads(turn, turn) == BY_ID and desk.reads(here, turn) == BY_ID
    assert desk.reads(there, turn, desk.callee) == BY_ID
    assert set(desk.listed(turn, query="&include_started_by_turn=true")) == {here}
    assert set(desk.listed(turn, desk.callee, query="&include_started_by_turn=true")) == {there}


@pytest.mark.parametrize("who", PEOPLE)
def test_a_one_to_one_conversation_reads_what_it_read_before(desk, who):  # noqa: F811
    run = _finish(_run_of(desk, "chat", who))
    turn = _live(desk, who)
    assert desk.reads(run, turn) == FULL and desk.reads(run) == FULL


# ---------------------------------------------------------------------------
# Every other turn that is rated for a person: who reads its reply
# ---------------------------------------------------------------------------

def _sent(d, who, parent, trigger="self_task", **fields):
    """A run the agent itself starts for `who` while `parent` runs."""
    return _run_of(d, trigger, who, source_agent_name=d.agent, continues_execution_id=parent, **fields)


def _ended(run):
    db.update_execution_status(run, "success", None)
    return run


def _schedule_run(d, who, trigger="schedule", deliver_to=None, schedule=None, **fields):
    source = ExecutionSource(**fields) if fields else None
    return db.create_schedule_execution(
        schedule or _schedule(d, who, deliver_to), d.agent, "PROMPT", triggered_by=trigger, source=source).id


def _mailed(d, who, to):
    schedule = _schedule(d, who)
    db.set_schedule_email_results(schedule, d.ids[to])
    return _schedule_run(d, who, schedule=schedule)


def _on(d, agent, trigger, who=None, **fields):
    """A run on another agent."""
    if who:
        fields["source_user_id"] = d.ids[who]
    return db.create_task_execution(agent_name=agent, message="work", triggered_by=trigger,
                                    fields=TaskExecutionFields(**fields)).id


def _through_another_agent(d, who):
    """A room's agent asks a second agent, which sends work back to the first."""
    there = _ended(_on(d, d.callee, "agent", who, source_agent_name=d.agent,
                       continues_execution_id=_ended(_room(d, who))))
    return _run_of(d, "agent", who, source_agent_name=d.callee, continues_execution_id=there)


def _with_the_agents_key(d, who, parent=None, trigger="manual"):
    """Sent with the agent's key and no agent named: only the key says so."""
    key = db.get_agent_mcp_api_key(d.agent)
    return _run_of(d, trigger, who, source_mcp_key_id=key.id, continues_execution_id=parent)


GROUP = {"source_channel": "telegram", "source_channel_chat_id": "-100"}
THEIR_CHAT = {"source_channel": "portal", "source_channel_chat_id": "chat-1"}
ANOTHER_CHAT = {"source_channel": "portal", "source_channel_chat_id": "chat-2"}
DIRECT = {"source_channel": "telegram", "source_channel_chat_id": "77"}


def _workspace_chat(d, who):
    return _workspace(d, who, source_channel_chat_id="chat-1")


def _direct_message(d, who):
    return _run_of(d, "telegram", source_matched_user_id=d.ids[who], **DIRECT)


def _schedule_run_in_their_chat(d, who):
    run = _schedule_run(d, who, deliver_to=d.mail[who])
    assert db.stamp_execution_channel_context(
        run, source_channel_thread=None, source_channel_agent=d.agent, source_channel_client=d.mail[who], **THEIR_CHAT)
    return run


OTHERS_READ = {
    "a task sent from a room": lambda d, who: _sent(d, who, _ended(_room(d, who))),
    "two hops from a room": lambda d, who: _sent(d, who, _ended(_sent(d, who, _ended(_room(d, who)))), "agent"),
    "a fan-out leg from a room": lambda d, who: _sent(d, who, _ended(_room(d, who)), "fan_out"),
    "a wake of a room": lambda d, who: _run_of(d, "caller_wake", continues_execution_id=_ended(_room(d, who))),
    "a task with no link": lambda d, who: _sent(d, who, None),
    "a task whose link is gone": lambda d, who: _sent(d, who, "no-such-run"),
    "an approved action": lambda d, who: _run_of(d, "approved_action", who),
    "a voice tool call": lambda d, who: _run_of(d, "voice", who),
    "a trigger nobody knows": lambda d, who: _run_of(d, "brand_new", who),
    "through another agent and back": _through_another_agent,
    "a task for another person's chat": lambda d, who: _sent(d, who, _ended(_run_of(d, "chat", "seated"))),
    "a run from a project steward's wake": lambda d, who: _sent(d, who, _ended(_run_of(d, "project_steward"))),
    "a task linked to itself and back": lambda d, who: _in_a_circle(d, who),
    "sent with the agent's key from a room": lambda d, who: _with_the_agents_key(d, who, _ended(_room(d, who))),
    "sent with the agent's key and no link": lambda d, who: _with_the_agents_key(d, who),
    "own schedule to a colleague": lambda d, who: _schedule_run(d, who, deliver_to=d.mail["seated"]),
    "own schedule to a colleague, retried": lambda d, who: _schedule_run(
        d, who, "retry", d.mail["seated"], source_user_id=d.ids[who]),
    "own schedule that mails a colleague": lambda d, who: _mailed(d, who, "seated"),
    "Run now on another person's schedule": lambda d, who: _schedule_run(
        d, "seated", "manual", source_user_id=d.ids[who]),
    "own MCP call reported to a group": lambda d, who: _run_of(d, "mcp", who, **GROUP),
    "chat tab task reported to another chat": lambda d, who: _run_of(d, "manual", who, **ANOTHER_CHAT),
    "a task sent from their chat, reported to a group": lambda d, who: _sent(
        d, who, _ended(_run_of(d, "chat", who)), **GROUP),
    "a task sent from their Workspace, reported to another chat": lambda d, who: _sent(
        d, who, _ended(_workspace_chat(d, who)), **ANOTHER_CHAT),
    "a task of such a task": lambda d, who: _sent(d, who, _ended(_sent(
        d, who, _ended(_direct_message(d, who)), **GROUP))),
}
ONE_TO_ONE = {
    "chat": lambda d, who: _run_of(d, "chat", who),
    "Session": lambda d, who: _run_of(d, "session", who),
    "chat tab task": lambda d, who: _run_of(d, "manual", who),
    "Workspace": lambda d, who: _workspace(d, who),
    "own MCP call": lambda d, who: _run_of(d, "mcp", who),
    "own MCP call with their key": lambda d, who: _run_of(d, "mcp", who, source_mcp_key_id=_own_key(d, who)),
    "own fan-out": lambda d, who: _run_of(d, "fan_out", who),
    "own fan-out with their key": lambda d, who: _run_of(
        d, "fan_out", who, source_mcp_key_id=_own_key(d, who)),
    "a loop": lambda d, who: _run_of(d, "loop", who),
    "a loop the agent started": lambda d, who: _run_of(d, "loop", who, source_agent_name=d.agent),
    "a reminder": lambda d, who: _run_of(d, "reminder", who, source_agent_name=d.agent),
    "a phone call's digest": lambda d, who: _run_of(d, "voip", who),
    "own schedule": lambda d, who: _schedule_run(d, who),
    "own schedule's webhook": lambda d, who: _schedule_run(d, who, "webhook"),
    "own schedule, retried": lambda d, who: _schedule_run(d, who, "retry", source_user_id=d.ids[who]),
    "own schedule, Run now": lambda d, who: _schedule_run(d, who, "manual", source_user_id=d.ids[who]),
    "own schedule to their Workspace": lambda d, who: _schedule_run(d, who, deliver_to=d.mail[who]),
    "own schedule that mails them": lambda d, who: _mailed(d, who, who),
    "a call for their schedule on another agent": lambda d, who: _called_for_a_schedule_elsewhere(d, who),
    "a task sent from their chat": lambda d, who: _sent(d, who, _ended(_run_of(d, "chat", who))),
    "a task sent from their Workspace": lambda d, who: _sent(d, who, _ended(_workspace(d, who))),
    "a wake of their chat": lambda d, who: _run_of(
        d, "caller_wake", continues_execution_id=_ended(_run_of(d, "chat", who))),
    "an answer to their chat's question, reported to their Workspace": lambda d, who: _run_of(
        d, "operator_response", continues_execution_id=_ended(_run_of(d, "chat", who)), **THEIR_CHAT),
    "a task sent from their Workspace, reported there": lambda d, who: _sent(
        d, who, _ended(_workspace_chat(d, who)), **THEIR_CHAT),
    "a task sent from their direct message, reported there": lambda d, who: _sent(
        d, who, _ended(_direct_message(d, who)), **DIRECT),
    "a task sent from their schedule, reported to their Workspace": lambda d, who: _sent(
        d, who, _ended(_schedule_run_in_their_chat(d, who)), **THEIR_CHAT),
}


def _own_key(d, who):
    return db.create_mcp_api_key(d.mail[who], McpApiKeyCreate(name=f"own-{who}")).id


def _in_a_circle(d, who):
    first = _sent(d, who, None)
    second = _sent(d, who, first)
    with get_engine().begin() as conn:
        conn.execute(text("UPDATE schedule_executions SET continues_execution_id = :b WHERE id = :a"),
                     {"a": first, "b": second})
    return second


def _called_for_a_schedule_elsewhere(d, who):
    """The person's schedule on a second agent, whose run calls this one: the
    schedule is read on the agent it belongs to."""
    db.share_agent(d.callee, d.mail["owner"], d.mail[who])
    schedule = db.create_schedule(d.callee, d.mail[who], ScheduleCreate(
        name="elsewhere", cron_expression="0 9 * * 1", message="PROMPT")).id
    there = _ended(db.create_schedule_execution(schedule, d.callee, "PROMPT", triggered_by="schedule").id)
    return _run_of(d, "agent", who, source_agent_name=d.callee, continues_execution_id=there)


@pytest.mark.parametrize("who", ("shared", "member"))
@pytest.mark.parametrize("door", OTHERS_READ)
def test_a_turn_others_may_read_reads_none_of_the_persons_runs(desk, door, who):  # noqa: F811
    run = _finish(_run_of(desk, "chat", who))
    turn = OTHERS_READ[door](desk, who)
    db.update_execution_status(turn, "running")
    assert desk.reads(run, turn) == NONE and desk.reads(run) == NONE


@pytest.mark.parametrize("who", ("shared", "member"))
@pytest.mark.parametrize("door", ONE_TO_ONE)
def test_a_turn_only_its_person_reads_keeps_their_runs(desk, door, who):  # noqa: F811
    run = _finish(_run_of(desk, "chat", who))
    turn = ONE_TO_ONE[door](desk, who)
    db.update_execution_status(turn, "running")
    assert desk.reads(run, turn) == FULL and desk.reads(run) == FULL


def test_work_handed_on_more_than_eight_times_has_no_known_reader(desk):  # noqa: F811
    run = _run_of(desk, "chat", "shared")
    for _ in range(8):
        run = _sent(desk, "shared", _ended(run))
    assert T.only_reader(db, desk.agent, db.get_turn_attribution(run)) == desk.ids["shared"]
    once_more = _sent(desk, "shared", _ended(run))
    assert T.only_reader(db, desk.agent, db.get_turn_attribution(once_more)) is None


def test_a_schedules_run_has_one_reader_only_when_its_creator_started_it(desk):  # noqa: F811
    """Somebody else's Run now is read by both."""
    def reader(who):
        run = _schedule_run(desk, "seated", "manual", source_user_id=desk.ids[who])
        return T.only_reader(db, desk.agent, db.get_turn_attribution(run))
    assert reader("seated") == desk.ids["seated"] and reader("shared") is None


# ---------------------------------------------------------------------------
# Two turns at once
# ---------------------------------------------------------------------------

def _own_status(who, run, turn):
    """A call that names the very run it asks for reads that run's status and
    times, no text, while only a member's turns run (an older rule, kept)."""
    return RESULT if who == "member" and run == turn else NONE


def test_what_such_a_call_reads_of_its_own_run_has_no_text(desk):  # noqa: F811
    private = _live(desk, "member")
    _room_turn(desk, "member")
    answer = desk.get(f"/api/agents/{desk.agent}/executions/{private}", private).json()
    assert {field for field, value in answer.items() if value} <= set(schedules.OWN_RUN_STATUS_FIELDS)


@pytest.mark.parametrize("who", PEOPLE)
def test_a_private_chat_beside_their_room_turn_waits_until_it_ends(desk, who):  # noqa: F811
    """The platform cannot tell which of the two turns asks, so neither id
    opens what is the private chat's."""
    earlier, private = _finish(_run_of(desk, "chat", who)), _live(desk, who)
    started = _started(desk, private, who, desk.callee)
    assert desk.reads(earlier, private) == FULL
    room = _room_turn(desk, who)
    for turn in (private, room, None):
        assert desk.reads(earlier, turn) == NONE and desk.reads(started, turn, desk.callee) == NONE
        assert desk.reads(private, turn) == _own_status(who, private, turn)
    assert desk.reads(room, room) == BY_ID
    _finish(room)
    assert desk.reads(earlier, private) == FULL and desk.reads(started, private, desk.callee)[1:] == (200, 200, 200)


@pytest.mark.parametrize("who", PEOPLE)
def test_two_rooms_of_one_person_do_not_read_each_other(desk, who):  # noqa: F811
    here, there = _room_turn(desk, who), _room_turn(desk, who, room="room-2")
    started = _started(desk, there, who, desk.callee)
    for turn in (here, there, None):
        assert desk.reads(there, turn) == _own_status(who, there, turn)
        assert desk.reads(started, turn, desk.callee) == NONE
    _finish(there)
    assert desk.reads(here, here) == BY_ID and desk.reads(started, here, desk.callee) == NONE


@pytest.mark.parametrize("who", PEOPLE)
def test_two_messages_of_one_room_keep_their_reads_by_id(desk, who):  # noqa: F811
    """Both are answered in the same room, so neither waits for the other."""
    first, second = _room_turn(desk, who), _room_turn(desk, who)
    started = _started(desk, first, who, desk.callee)
    assert desk.reads(first, first) == BY_ID and desk.reads(second, second) == BY_ID
    assert desk.reads(started, first, desk.callee) == BY_ID
    assert desk.reads(started, second, desk.callee) == RESULT


@pytest.mark.parametrize("who", PEOPLE)
def test_work_a_room_turn_started_here_does_not_close_the_room_turn(desk, who):  # noqa: F811
    room = _room_turn(desk, who)
    started = _running(_sent(desk, who, room))
    assert desk.reads(room, room) == BY_ID and desk.reads(started, room) == BY_ID
    assert desk.reads(started, started) == BY_ID


def test_work_with_no_way_back_opens_its_own_run_only_while_nothing_else_is_closed(desk):  # noqa: F811
    lost = _running(_sent(desk, "shared", "no-such-run"))
    assert desk.reads(lost, lost) == BY_ID
    room = _room_turn(desk, "shared")
    assert desk.reads(lost, lost) == NONE and desk.reads(room, room) == NONE
    _finish(room)
    assert desk.reads(lost, lost) == BY_ID


def test_another_persons_turn_opens_nothing_beside_a_room_turn(desk):  # noqa: F811
    """The member's own chat waits for the seated person's room turn as well."""
    private = _live(desk, "member")
    started = _started(desk, private, "member", desk.callee)
    assert desk.reads(started, private, desk.callee)[1:] == (200, 200, 200)
    _room_turn(desk, "seated")
    assert desk.get(f"/api/agents/{desk.agent}/executions/{private}/log", private).status_code == 404
    assert desk.reads(started, private, desk.callee) == NONE


@pytest.mark.parametrize("writer", ("guest@example.com", "another@example.com"))
def test_a_private_chat_waits_for_the_room_turn_of_a_writer_with_no_account(desk, writer):  # noqa: F811
    """Turns of people with no account are one group by id; a room's turn is
    not part of it, whoever wrote there."""
    private = _running(_workspace(desk, "guest@example.com", source_channel_chat_id="chat-1"))
    started = _finish(_on(desk, desk.callee, "agent", source_agent_name=desk.agent, continues_execution_id=private))
    assert desk.reads(private, private) == BY_ID and desk.reads(started, private, desk.callee) == BY_ID
    room, second = (_running(_run_of(desk, "room", source_user_email=writer, source_channel="room",
                                     source_channel_chat_id="room-1")) for _ in range(2))
    for turn in (private, room):
        assert desk.reads(private, turn) == NONE and desk.reads(started, turn, desk.callee) == NONE
    assert desk.reads(room, room) == BY_ID and desk.reads(second, second) == BY_ID
    _finish(room), _finish(second)
    assert desk.reads(private, private) == BY_ID


def test_a_finished_room_turns_id_opens_nothing(desk):  # noqa: F811
    """Named by a late call, also beside the person's own chat."""
    earlier, room = _finish(_run_of(desk, "chat", "shared")), _ended(_room(desk, "shared"))
    assert desk.reads(earlier, room) == NONE
    _live(desk, "shared")
    assert desk.reads(earlier, room) == NONE and desk.reads(earlier) == FULL


# ---------------------------------------------------------------------------
# "Is it done?" in a later message of the same room
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("entry", ("signed in", "Workspace"))
@pytest.mark.parametrize("who", PEOPLE)
def test_a_later_message_reads_the_result_of_a_run_from_this_room(desk, who, entry):  # noqa: F811
    runs = [(_started(desk, _ended(_room(desk, who, entry)), who, agent), agent)
            for agent in (desk.agent, desk.callee)]
    turn = _room_turn(desk, who, entry)
    for run, agent in runs:
        assert desk.reads(run, turn, agent) == RESULT
        answer = desk.get(f"/api/agents/{agent}/executions/{run}", turn).json()
        assert {field for field, value in answer.items() if value} <= set(schedules.LATER_TURN_RESULT_FIELDS)
        assert answer["response"] == "ANSWER"
        assert desk.reads(run, None, agent) == NONE


def test_a_wake_of_a_later_message_reads_it_too(desk):  # noqa: F811
    run = _started(desk, _ended(_room(desk, "shared")), "shared", desk.callee)
    wake = _running(_run_of(desk, "caller_wake", continues_execution_id=_ended(_room(desk, "shared"))))
    assert desk.reads(run, wake, desk.callee) == RESULT


NOT_FROM_THIS_ROOM = {
    "another room": lambda d: _started(d, _ended(_room(d, "shared", room="room-2")), "shared", d.callee),
    "another person here": lambda d: _started(d, _ended(_room(d, "member")), "member", d.callee),
    "another person here, recorded as theirs": lambda d: _started(
        d, _ended(_room(d, "member")), "shared", d.callee),
    "another person's account with this person's address": lambda d: _started(
        d, _ended(_run_of(d, "room", "member", source_user_email=d.mail["shared"], source_channel="room",
                          source_channel_chat_id="room-1")), "shared", d.callee),
    "their own chat": lambda d: _started(d, _ended(_run_of(d, "chat", "shared")), "shared", d.callee),
    "their own chat, later reported into this room": lambda d: _started(
        d, _ended(_run_of(d, "chat", "shared")), "shared", d.callee,
        source_channel="room", source_channel_chat_id="room-1"),
    "a channel chat of the same id": lambda d: _started(
        d, _ended(_run_of(d, "telegram", "shared", source_channel="telegram", source_channel_chat_id="room-1")),
        "shared", d.callee),
    "no link": lambda d: _started(d, None, "shared", d.callee),
    "a link that is gone": lambda d: _started(d, "no-such-run", "shared", d.callee),
    "another agent's room turn": lambda d: _started(d, _ended(_on(
        d, d.caller, "room", "shared", source_channel="room", source_channel_chat_id="room-1")), "shared", d.callee),
    "sent by another agent": lambda d: _finish(_on(
        d, d.callee, "agent", "shared", source_agent_name=d.caller,
        continues_execution_id=_ended(_room(d, "shared")))),
}


@pytest.mark.parametrize("kind", NOT_FROM_THIS_ROOM)
def test_only_a_run_the_same_person_started_from_this_room_is_read(desk, kind):  # noqa: F811
    run = NOT_FROM_THIS_ROOM[kind](desk)
    assert desk.reads(run, _room_turn(desk, "shared"), desk.callee) == NONE


@pytest.mark.parametrize("door", ("a task sent from a room", "a task with no link", "a voice tool call"))
def test_only_a_message_in_the_room_reads_earlier_results(desk, door):  # noqa: F811
    run = _started(desk, _ended(_room(desk, "shared")), "shared", desk.callee)
    turn = _running(OTHERS_READ[door](desk, "shared"))
    assert desk.reads(run, turn, desk.callee) == NONE


def test_a_room_with_no_id_is_no_room(desk):  # noqa: F811
    run = _started(desk, _ended(_room(desk, "shared", room=None)), "shared", desk.callee)
    turn = _room_turn(desk, "shared", room=None)
    assert desk.reads(run, turn, desk.callee) == NONE and desk.reads(turn, turn) == BY_ID


def test_a_refused_run_and_a_missing_id_cost_the_same_in_a_room(desk, statements):  # noqa: F811
    refused = NOT_FROM_THIS_ROOM["another room"](desk)
    turn, answers = _room_turn(desk, "shared"), []
    desk.get(f"/api/agents/{desk.callee}/executions/{refused}", turn)
    for run in (refused, "no-such-run"):
        statements.clear()
        answer = desk.get(f"/api/agents/{desk.callee}/executions/{run}", turn)
        answers.append((answer.status_code, answer.text, answer.headers[NARROWED], len(statements)))
    assert answers[0] == answers[1] and answers[0][0] == 404


# ---------------------------------------------------------------------------
# Work handed on, asked with the other agent's key
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("who", ("shared", "member"))
@pytest.mark.parametrize("parent, sees", ((_room, NONE), (lambda d, who: _run_of(d, "chat", who), FULL)),
                         ids=("a room", "their chat"))
def test_the_agent_that_was_asked_reads_by_the_turn_that_asked(desk, who, parent, sees):  # noqa: F811
    db.share_agent(desk.callee, desk.mail["owner"], desk.mail[who])
    token = db.create_agent_mcp_api_key(desk.callee, desk.mail["owner"]).api_key
    theirs = _finish(_on(desk, desk.callee, "chat", who))
    turn = _running(_on(desk, desk.callee, "agent", who, source_agent_name=desk.agent,
                        continues_execution_id=_running(parent(desk, who))))
    assert desk.reads(theirs, turn, desk.callee, token) == sees
    assert desk.reads(theirs, None, desk.callee, token) == sees


# ---------------------------------------------------------------------------
# The other readers: the lists over every agent, the live lists, a fan-out batch
# ---------------------------------------------------------------------------

@pytest.fixture
def fleet(desk, monkeypatch):  # noqa: F811
    monkeypatch.setitem(executions.viewer_own_rows.__globals__, "list_all_agents_fast",
                        lambda: [{"name": n} for n in (desk.agent, desk.caller, desk.callee)])
    return desk


@pytest.mark.parametrize("who", PEOPLE)
def test_the_lists_over_every_agent_are_empty_in_a_room(fleet, who):
    run = _finish(_run_of(fleet, "chat", who))
    activity = db.create_activity(ActivityCreate(
        agent_name=fleet.agent, activity_type="chat_start", activity_state="completed", user_id=fleet.ids[who],
        triggered_by="user", related_execution_id=run, details={"message_preview": "PRIVATE"}))
    private = _live(fleet, who)
    runs, timeline = "/api/executions?hours=0&limit=200", "/api/activities/timeline?limit=100"
    assert run in {row["id"] for row in fleet.get(runs, private).json()}
    assert activity in {row["id"] for row in fleet.get(timeline, private).json()["activities"]}
    _finish(private)
    turn = _room_turn(fleet, who)
    for named in (turn, None):
        answer = fleet.get(runs, named)
        assert (answer.json(), answer.headers[NARROWED]) == ([], SHARED_REPLY)
        answer = fleet.get(timeline, named)
        assert (answer.json()["activities"], answer.headers[NARROWED]) == ([], SHARED_REPLY)


@pytest.mark.parametrize("who", PEOPLE)
def test_the_live_lists_show_no_prompt_in_a_room(desk, monkeypatch, who):  # noqa: F811
    waiting = _run_of(desk, "chat", who)
    live = {"executions": [{"execution_id": waiting, "metadata": {"message": "PRIVATE"}}]}

    class Agent:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def get(self, _url):
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: live)

    async def slots(_agent, _cap):
        return SimpleNamespace(active_slots=1, available_slots=2, slots=[SimpleNamespace(
            slot_number=1, execution_id=waiting, started_at="t", message_preview="PRIVATE", duration_seconds=1)])

    running = lambda _name: SimpleNamespace(status="running")  # noqa: E731
    monkeypatch.setattr(chat, "get_agent_container", running)
    monkeypatch.setattr(chat, "agent_httpx_client", lambda *a, **k: Agent())
    monkeypatch.setattr(agent_config, "get_agent_container", running)
    monkeypatch.setattr("services.capacity_manager.get_capacity_manager", lambda: SimpleNamespace(get_slot_state=slots))
    desk.client.app.include_router(agent_config.router)

    def shown(turn):
        principal = SimpleNamespace(id=desk.ids["owner"], username=desk.mail["owner"], role="creator",
                                    mcp_scope="agent", agent_name=desk.agent, _acting_execution_id=turn)
        line = queue._narrow_queue_status({"current_execution": {"id": waiting}, "queued_executions": [
            {"id": "q", "source_user_id": str(desk.ids[who]), "message": "PRIVATE"}]}, desk.agent, principal)
        answers = [desk.get(f"/api/agents/{desk.agent}/{path}", turn) for path in ("executions/running", "capacity")]
        assert {answer.status_code for answer in answers} == {200}
        return [len(answers[0].json()["executions"]), len(answers[1].json()["slots"]),
                bool(line["current_execution"]), len(line["queued_executions"])]

    private = _live(desk, who)
    assert shown(private) == [1, 1, True, 1]
    _finish(private)
    assert shown(_room_turn(desk, who)) == [0, 0, False, 0]


@pytest.mark.parametrize("who", PEOPLE)
def test_a_room_turn_reads_the_batch_it_started_and_no_other(desk, who):  # noqa: F811
    turn = _room_turn(desk, who)
    other, own = "fo_" + "A" * 16, "fo_" + "B" * 16
    _finish(_run_of(desk, "fan_out", who, fan_out_id=other))
    _started(desk, turn, who, trigger="fan_out", fan_out_id=own)
    codes = [desk.get(f"/api/agents/{desk.agent}/fan-out/{batch}", turn).status_code for batch in (own, other)]
    assert codes == [200, 404]


@pytest.mark.parametrize("who", PEOPLE)
def test_a_schedules_runs_are_not_listed_in_a_room(desk, who):  # noqa: F811
    for whose in (who, "owner"):
        _, schedule = _scheduled(desk, whose)
        turn = _room_turn(desk, who)
        answer = desk.get(f"/api/agents/{desk.agent}/schedules/{schedule}/executions", turn)
        assert (answer.json(), answer.headers[NARROWED]) == ([], SHARED_REPLY)
        _finish(turn)


# ---------------------------------------------------------------------------
# The note
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("door", ("a room", "a wake of a room", "a task with no link", "a voice tool call"))
def test_one_code_says_why_whatever_id_is_asked_or_named(desk, door):  # noqa: F811
    run, owners = _finish(_run_of(desk, "chat", "shared")), _live(desk, "owner")
    turn = _room_turn(desk, "shared") if door == "a room" else _running(OTHERS_READ[door](desk, "shared"))
    for named in (turn, owners, run, "no-such-run", "manual", None):
        for tail in ("", "/log", "/stream"):
            answers = [desk.get(f"/api/agents/{desk.agent}/executions/{eid}{tail}", named)
                       for eid in (run, "no-such-run")]
            assert {(a.status_code, a.text, a.headers[NARROWED]) for a in answers} == {
                (404, answers[0].text, SHARED_REPLY)}, named
        assert desk.get(f"/api/agents/{desk.agent}/executions", named).headers[NARROWED] == SHARED_REPLY


@pytest.mark.parametrize("who", ("shared", "member"))
def test_a_one_to_one_turn_keeps_its_own_code(desk, who):  # noqa: F811
    turn = _live(desk, who)
    at = f"/api/agents/{desk.agent}/executions"
    assert [desk.get(at, named).headers[NARROWED] for named in (turn, None)] == ["turn_person", "running_turn"]


def test_the_code_is_one_the_mcp_server_knows():
    assert T.READ_NARROWED_SHARED_REPLY == SHARED_REPLY and SHARED_REPLY in T.READ_NARROWED_CODES


def test_a_ledger_that_cannot_be_read_still_says_so(desk, monkeypatch):  # noqa: F811
    turn = _room_turn(desk, "shared")

    def broken(*_a, **_k):
        raise RuntimeError("no ledger")

    monkeypatch.setattr(db, "get_running_turn_attribution", broken)
    answer = desk.get(f"/api/agents/{desk.agent}/executions", turn)
    assert (answer.json(), answer.headers[NARROWED]) == ([], "unverified")


@pytest.mark.parametrize("broken", ("get_turn_attribution", "get_schedule", "get_mcp_key_scope"))
def test_a_lookup_that_fails_reads_as_nobody(desk, monkeypatch, broken):  # noqa: F811
    run = _finish(_run_of(desk, "chat", "shared"))
    turn = _running({"get_turn_attribution": ONE_TO_ONE["a task sent from their chat"],
                     "get_schedule": ONE_TO_ONE["own schedule, Run now"],
                     "get_mcp_key_scope": ONE_TO_ONE["own MCP call with their key"]}[broken](desk, "shared"))
    assert desk.reads(run) == FULL

    def fails(*_a, **_k):
        raise RuntimeError("down")

    row = db.get_execution(turn)
    monkeypatch.setattr(db, broken, fails)
    assert desk.reads(run) == NONE and desk.reads(run, turn) == NONE
    assert T.only_reader(db, desk.agent, row) is None


# ---------------------------------------------------------------------------
# What is not a read of runs keeps its answer in a room
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("who", PEOPLE)
def test_a_room_turn_still_ends_a_run_of_its_person(desk, monkeypatch, who):  # noqa: F811
    ended = AsyncMock(return_value={"status": "terminated"})
    monkeypatch.setattr(chat.chat_execution_service, "terminate_execution", ended)
    turn = _room_turn(desk, who)
    mine, owners = _running(_sent(desk, who, turn)), _live(desk, "owner")

    def end(run):
        return desk.client.post(f"/api/agents/{desk.agent}/executions/{run}/terminate", headers={
            "Authorization": f"Bearer {desk.key}", TURN: turn})

    answer = end(mine)
    assert answer.status_code == 200 and answer.headers[NARROWED] == "turn_person"
    assert ended.await_args.kwargs["execution_id"] == mine
    assert end(owners).status_code == 404 and ended.await_count == 1


def test_a_schedule_switched_off_from_a_room_names_the_person(manages, monkeypatch):  # noqa: F811
    """The audit row and the creator's notice: the member switches off their
    own schedule, so nobody is told that somebody else did."""
    told = AsyncMock()
    monkeypatch.setattr(schedules.schedule_stop_notice, "tell_creator", told)
    monkeypatch.setattr(schedules.platform_audit_service, "log", AsyncMock())
    switched, real = [], db.switch_schedule
    monkeypatch.setattr(db, "switch_schedule", lambda *a, **k: switched.append(k["actor_id"]) or real(*a, **k))
    own, owners = _schedule(manages, "member"), _schedule(manages)
    turn = _room_turn(manages, "member")
    for schedule in (own, owners):
        answer = manages.client.post(f"/api/agents/{manages.agent}/schedules/{schedule}/disable", headers={
            "Authorization": f"Bearer {manages.key}", TURN: turn})
        assert answer.status_code == 200, answer.text
        assert answer.headers.get(NARROWED) != SHARED_REPLY
    assert switched == [manages.ids["member"]] * 2
    assert [call.kwargs["schedule_id"] for call in told.await_args_list] == [owners]


def test_a_members_own_webhook_is_managed_from_a_room_as_before(manages):  # noqa: F811
    own, owners, turn = _schedule(manages, "member"), _schedule(manages), _room_turn(manages, "member")
    rows = {row["id"]: row for row in manages.get(f"/api/agents/{manages.agent}/schedules", turn).json()}
    assert rows[own]["can_manage_webhook"] is True and rows[owners]["can_manage_webhook"] is False


def test_the_reminders_of_a_room_turn_follow_their_own_rule(desk):  # noqa: F811
    def scope(turn, agent):
        return dependencies.reminder_row_scope(SimpleNamespace(
            id=desk.ids["owner"], username=desk.mail["owner"], role="creator", mcp_scope="agent",
            agent_name=desk.agent, _acting_execution_id=turn), agent)

    db.share_agent(desk.callee, desk.mail["owner"], desk.mail["shared"])
    private = _live(desk, "shared")
    before = [scope(private, agent) for agent in (desk.agent, desk.callee)]
    _finish(private)
    turn = _room_turn(desk, "shared")
    assert [scope(turn, agent) for agent in (desk.agent, desk.callee)] == before == [desk.ids["shared"]] * 2


@pytest.mark.parametrize("who", ("owner", "admin"))
def test_the_owners_own_turn_in_a_room_reads_as_before(desk, who):  # noqa: F811
    """A limit that is known: the rule is about the people an agent acts for."""
    run = _finish(_run_of(desk, "chat", "owner"))
    turn = _room_turn(desk, who)
    assert desk.reads(run, turn) == FULL


# ---------------------------------------------------------------------------
# What a read costs
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", (
    "executions", "executions/{run}", "executions/{run}/log", "executions/{run}/stream",
    "executions?include_started_by_turn=true", "fan-out/{batch}", "executions/running", "capacity"))
def test_handed_on_runs_are_followed_once_each(desk, monkeypatch, statements, path):  # noqa: F811
    monkeypatch.setattr(agent_config, "get_agent_container", lambda _name: SimpleNamespace(status="running"))
    monkeypatch.setattr("services.capacity_manager.get_capacity_manager", lambda: SimpleNamespace(
        get_slot_state=AsyncMock(return_value=SimpleNamespace(active_slots=0, available_slots=3, slots=[]))))
    desk.client.app.include_router(agent_config.router)
    turn, batch = _live(desk, "member"), "fo_" + "A" * 16
    _started(desk, turn, "member", fan_out_id=batch)
    chats = [_ended(_run_of(desk, "chat", "member")) for _ in range(3)]
    for parent in (turn, *chats):
        _running(_sent(desk, "member", parent, "agent")), _running(_sent(desk, "member", parent, "fan_out"))
    reads, real, followed, by_id = [], db.get_running_turn_attribution, [], db.get_turn_attribution
    monkeypatch.setattr(db, "get_running_turn_attribution", lambda *a, **k: reads.append(a) or real(*a, **k))
    monkeypatch.setattr(db, "get_turn_attribution", lambda eid: followed.append(eid) or by_id(eid))
    desk.get(f"/api/agents/{desk.agent}/executions", turn)
    reads.clear(), followed.clear(), statements.clear()
    answer = desk.get(f"/api/agents/{desk.agent}/{path.format(run=turn, batch=batch)}", turn)
    assert answer.status_code in (200, 404) and len(reads) == 1
    assert [followed.count(chat) for chat in chats] == [1, 1, 1]
    assert len(statements) <= 60, len(statements)   # nine running turns


# ---------------------------------------------------------------------------
# A channel: a group thread and a one-to-one conversation
# ---------------------------------------------------------------------------

SLACK_CHANNEL = ("slack", "C0FAKE1", {"team_id": DOOR.TEAM, "is_dm": False})
TELEGRAM_GROUP = ("telegram", "-1001", {"agent_name": DOOR.AGENT, "is_group": True, "chat_type": "supergroup"})
SLACK_DM = ("slack", "D0FAKE1", {"team_id": DOOR.TEAM, "is_dm": True})
TELEGRAM_PRIVATE = ("telegram", DOOR.TG[DOOR.MATE], {"agent_name": DOOR.AGENT, "chat_type": "private"})


@pytest.fixture
def line(world, channel, monkeypatch):  # noqa: F811
    """A person who proved their address on Slack and Telegram, with a chat run
    of their own; `say` sends their message through the real router."""
    world.db.set_slack_sign_in(DOOR.TEAM, "U0FAKE1", DOOR.MATE_EMAIL)
    world.db.set_access_policy(DOOR.AGENT, require_email=False, open_access=True, group_auth_mode="any_verified")
    key = world.db.create_agent_mcp_api_key(DOOR.AGENT, DOOR.OWNER).api_key
    app = FastAPI()
    app.add_middleware(ReadNarrowedMiddleware)
    for module in (chat, schedules):
        app.include_router(module.router)
    client = TestClient(app, raise_server_exceptions=False)
    monkeypatch.setattr(chat, "get_agent_container", lambda name: None)
    own = _finish(world.db.create_task_execution(
        agent_name=DOOR.AGENT, message="work", triggered_by="chat",
        fields=TaskExecutionFields(source_user_id=world.ids[DOOR.MATE])).id)

    def say(where):
        kind, chat_id, metadata = where
        if kind == "slack":
            adapter, sender = DOOR._slack(monkeypatch, DOOR._slack_user(DOOR.MATE_EMAIL)), "U0FAKE1"
        else:
            adapter, sender = DOOR._telegram(), DOOR.TG[DOOR.MATE]
            adapter.is_group_verified = AsyncMock(return_value=True)
        run = DOOR._turn(channel, adapter, DOOR._message(sender, channel_id=chat_id, metadata=dict(metadata)))
        db.update_execution_status(run, "running")
        return run

    def reads(turn=None):
        headers = {"Authorization": f"Bearer {key}", **({TURN: turn} if turn else {})}
        at = f"/api/agents/{DOOR.AGENT}/executions"
        rows = client.get(f"{at}?limit=200", headers=headers)
        assert rows.status_code == 200, rows.text
        return own in {row["id"] for row in rows.json()}, client.get(f"{at}/{own}", headers=headers).status_code

    def code(turn=None):
        headers = {"Authorization": f"Bearer {key}", **({TURN: turn} if turn else {})}
        return client.get(f"/api/agents/{DOOR.AGENT}/executions", headers=headers).headers[NARROWED]

    return SimpleNamespace(say=say, reads=reads, code=code)


@pytest.mark.parametrize("where", (SLACK_CHANNEL, TELEGRAM_GROUP), ids=("Slack channel", "Telegram group"))
def test_a_group_thread_reads_none_of_the_persons_runs(line, where):
    turn = line.say(where)
    assert line.reads(turn) == (False, 404) and line.reads() == (False, 404)
    assert line.code(turn) == line.code() == SHARED_REPLY


@pytest.mark.parametrize("where", (SLACK_DM, TELEGRAM_PRIVATE), ids=("Slack direct message", "Telegram private chat"))
def test_a_one_to_one_channel_chat_reads_what_it_read_before(line, where):
    turn = line.say(where)
    assert line.reads(turn) == (True, 200) and line.reads() == (True, 200)
