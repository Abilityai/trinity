"""Which runs an agent's key reads while a member's or a delegated turn runs.

The key reads what that turn's person may see: in the lists their own runs and
their own Workspace turns, by id also the turn's own run and the runs it
started. In a member's turn the agent's scheduled runs are listed with their
status and times. In the owner's own turn the key reads every run, as before,
and people who sign in are unchanged.

Real rows on a real database, the real `get_current_user`, real agent keys and
the real routes. Related flow: docs/memory/feature-flows/executions-dashboard.md
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_agent_key_conversations import (  # noqa: E402,F401 - fixtures
    NARROWED, TURN, _run_of, db_backend, rooms,
)

import dependencies  # noqa: E402
from database import db  # noqa: E402
from db.write_params import ExecutionResult, ExecutionSource, TaskExecutionFields  # noqa: E402
from db_models import McpApiKeyCreate, ScheduleCreate, UserCreate  # noqa: E402
from routers import activities, agents, chat, executions, fan_out, schedules  # noqa: E402
from services import turn_tier_service as T  # noqa: E402
from utils.read_narrowing import ReadNarrowedMiddleware  # noqa: E402

pytestmark = pytest.mark.unit

TURNS = ("member", "delegated")
PERSON = {"member": "member", "delegated": "outsider", "shared": "shared", "owner": "owner"}
FULL, NONE = (True, 200, 200, 200), (False, 404, 404, 404)
BY_ID = (False, 200, 200, 200)
# What a scheduled run shows in a member's turn; everything else is empty.
STATUS_FIELDS = {"id", "schedule_id", "agent_name", "status", "started_at", "completed_at", "duration_ms",
                 "triggered_by"}


@pytest.fixture
def desk(rooms, monkeypatch):  # noqa: F811
    """`rooms`, the routes that read runs, and a second agent of the owner that
    the key's agent may call and nobody else can open."""
    r = rooms
    app = FastAPI()
    app.add_middleware(ReadNarrowedMiddleware)
    for module in (chat, schedules, fan_out, executions, activities, agents):
        app.include_router(module.router)
    client = TestClient(app, raise_server_exceptions=False)
    monkeypatch.setattr(chat, "get_agent_container", lambda name: None)
    callee = f"callee-{uuid.uuid4().hex[:8]}"
    db.register_agent_owner(callee, r.mail["owner"])
    db.add_agent_permission(r.agent, callee, r.mail["owner"])

    def get(path, turn=None, token=None):
        headers = {"Authorization": f"Bearer {token or r.key}", **({TURN: turn} if turn else {})}
        return client.get(path, headers=headers)

    def listed(turn=None, agent=None, query="", token=None):
        answer = get(f"/api/agents/{agent or r.agent}/executions?limit=200{query}", turn, token)
        assert answer.status_code == 200, answer.text
        return {row["id"]: row for row in answer.json()}

    def reads(run, turn=None, agent=None, token=None):
        """(in the list, one run, its log, its stream); a stream that passed the
        rule meets the missing container, and counts as 200."""
        at = f"/api/agents/{agent or r.agent}/executions"
        stream = get(f"{at}/{run}/stream", turn, token)
        past = stream.json() == {"detail": "Agent not found"}
        return (run in listed(turn, agent, token=token), get(f"{at}/{run}", turn, token).status_code,
                get(f"{at}/{run}/log", turn, token).status_code, 200 if past else stream.status_code)

    return SimpleNamespace(**{**vars(r), "client": client}, callee=callee, get=get, listed=listed, reads=reads)


def _finish(run):
    db.update_execution_status(run, "success", ExecutionResult(
        response="ANSWER", execution_log='[{"type": "result"}]', claude_session_id="kept", cost=0.5))
    return run


def _live(d, who, trigger="chat", **fields):
    run = _run_of(d, trigger, who, **fields)
    db.update_execution_status(run, "running")
    return run


def _called(d, who):
    """A running turn another agent sent from `who`'s own chat with it."""
    chat_there = db.create_task_execution(
        agent_name=d.caller, message="work", triggered_by="chat",
        fields=TaskExecutionFields(source_user_id=d.ids[who])).id
    return _live(d, who, "agent", source_agent_name=d.caller, continues_execution_id=chat_there)


def _turn(d, name):
    if name == "delegated":
        run = _called(d, "outsider")
    elif name == "visitor":
        run = _live(d, None, "telegram")
    else:
        run = _live(d, name)
    return run


def _workspace(d, who, channel="portal", **fields):
    return _run_of(d, "public", source_channel=channel, source_user_email=d.mail.get(who, who), **fields)


def _schedule(d, who="owner", deliver_to=None):
    return db.create_schedule(d.agent, d.mail[who], ScheduleCreate(
        name=f"s-{uuid.uuid4().hex[:6]}", cron_expression="0 9 * * 1", message="PROMPT",
        deliver_to_workspace_email=deliver_to)).id


def _scheduled(d, who="owner", trigger="schedule", deliver_to=None):
    schedule = _schedule(d, who, deliver_to)
    return _finish(db.create_schedule_execution(schedule, d.agent, "PROMPT", triggered_by=trigger).id), schedule


def _started(d, turn, who, agent=None, trigger="agent", **fields):
    return _finish(db.create_task_execution(
        agent_name=agent or d.agent, message="work", triggered_by=trigger, fields=TaskExecutionFields(
            source_user_id=d.ids[who], source_agent_name=d.agent, continues_execution_id=turn, **fields)).id)


SOMEBODY_ELSES = {
    "owner chat": lambda d: _run_of(d, "chat", "owner"),
    "owner session": lambda d: _run_of(d, "session", "owner"),
    "owner task": lambda d: _run_of(d, "manual", "owner"),
    "shared person chat": lambda d: _run_of(d, "chat", "shared"),
    "shared person Workspace": lambda d: _workspace(d, "shared"),
    "visitor": lambda d: _run_of(d, "telegram"),
    "webhook": lambda d: _scheduled(d, trigger="webhook")[0],
    "event": lambda d: _run_of(d, "event"),
    "reminder": lambda d: _run_of(d, "reminder"),
    "called for the owner": lambda d: _run_of(d, "agent", "owner", source_agent_name=d.caller),
    "called for nobody": lambda d: _run_of(d, "agent", source_agent_name=d.caller),
    "loop": lambda d: _run_of(d, "loop", "owner"),
}


# ---------------------------------------------------------------------------
# 1. Runs that are not the turn's person's
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", TURNS)
@pytest.mark.parametrize("kind", SOMEBODY_ELSES)
def test_the_key_does_not_read_somebody_elses_run(desk, name, kind):
    run = _finish(SOMEBODY_ELSES[kind](desk))
    turn = _turn(desk, name)
    for named in (turn, None):
        assert desk.reads(run, named) == NONE, named


@pytest.mark.parametrize("name", TURNS)
def test_a_run_outside_the_view_and_a_missing_id_answer_alike(desk, name):
    run, scheduled = _finish(_run_of(desk, "chat", "owner")), _scheduled(desk)[0]
    turn = _turn(desk, name)
    for named, code in ((turn, "turn_person"), (None, "running_turn")):
        for tail in ("", "/log", "/stream"):
            answers = [desk.get(f"/api/agents/{desk.agent}/executions/{eid}{tail}", named)
                       for eid in (run, scheduled, "no-such-run")]
            assert {(a.status_code, a.text, a.headers.get(NARROWED)) for a in answers} == {
                (404, answers[2].text, code)}


@pytest.mark.parametrize("name", TURNS)
def test_the_lists_across_agents_and_a_schedules_runs_are_the_persons(desk, monkeypatch, name):
    monkeypatch.setitem(executions.viewer_own_rows.__globals__, "list_all_agents_fast",
                        lambda: [{"name": n} for n in (desk.agent, desk.caller, desk.callee)])
    owners, webhook = _finish(_run_of(desk, "chat", "owner")), _schedule(desk)
    _finish(db.create_schedule_execution(webhook, desk.agent, "PROMPT", triggered_by="webhook").id)
    mine = _finish(_run_of(desk, "chat", "member"))
    turn = _turn(desk, name)
    for named in (turn, None):
        fleet = {row["id"] for row in desk.get("/api/executions?hours=0&limit=200", named).json()}
        assert owners not in fleet and (mine in fleet) is (name == "member")
        assert desk.get(f"/api/agents/{desk.agent}/schedules/{webhook}/executions", named).json() == []


# ---------------------------------------------------------------------------
# 2. The person's own runs, the turn's own run and what it started
# ---------------------------------------------------------------------------

def test_a_members_own_runs_stay_whole(desk):
    runs = [_finish(_run_of(desk, "chat", "member")), _finish(_run_of(desk, "session", "member")),
            _finish(_run_of(desk, "agent", "member", source_agent_name=desk.caller))]
    turn = _turn(desk, "member")
    for run in (*runs, turn):
        for named in (turn, None):
            assert desk.reads(run, named) == FULL


@pytest.mark.parametrize("name", TURNS)
def test_the_turn_reads_its_own_run_and_the_runs_it_started_by_id(desk, name):
    turn, who = _turn(desk, name), PERSON[name]
    here, there = _started(desk, turn, who, trigger="self_task"), _started(desk, turn, who, desk.callee)
    batch = f"fo_{uuid.uuid4().hex[:16]}"
    _started(desk, turn, who, trigger="fan_out", fan_out_id=batch)
    whole = FULL if name == "member" else BY_ID
    assert desk.reads(turn, turn) == whole and desk.reads(here, turn) == whole
    assert desk.reads(there, turn, desk.callee) == BY_ID
    assert desk.get(f"/api/agents/{desk.agent}/fan-out/{batch}", turn).status_code == 200


@pytest.mark.parametrize("name", TURNS)
def test_a_wake_reads_what_the_turn_it_continues_started(desk, name):
    turn = _turn(desk, name)
    run = _started(desk, turn, PERSON[name], desk.callee)
    owners = _finish(_run_of(desk, "chat", "owner"))
    _finish(turn)
    wake = _live(desk, None, "caller_wake", continues_execution_id=turn)
    assert desk.reads(run, wake, desk.callee) == BY_ID
    assert desk.reads(owners, wake) == NONE


# ---------------------------------------------------------------------------
# 3. Two turns at once
# ---------------------------------------------------------------------------

def _second_delegated(d):
    mail = f"second-{uuid.uuid4().hex[:6]}@example.com"
    db.create_user(UserCreate(username=mail, email=mail, role="creator"))
    d.ids["second"] = db.get_user_by_username(mail)["id"]
    return _called(d, "second")


BESIDE = {"shared": lambda d: _turn(d, "shared"), "seated": lambda d: _live(d, "seated"),
          "another delegated": _second_delegated, "visitor": lambda d: _turn(d, "visitor")}


@pytest.mark.parametrize("name", TURNS)
@pytest.mark.parametrize("beside", BESIDE)
def test_beside_another_persons_turn_each_keeps_its_own_runs(desk, name, beside):
    turn = _turn(desk, name)
    run, owners = _started(desk, turn, PERSON[name], desk.callee), _finish(_run_of(desk, "session", "owner"))
    BESIDE[beside](desk)
    code = 404 if beside == "visitor" else 200
    assert desk.reads(turn, turn) == (False, code, code, code)
    assert desk.reads(run, turn, desk.callee) == (False, code, code, code)
    assert desk.reads(owners, turn) == NONE


@pytest.mark.parametrize("name", TURNS)
@pytest.mark.parametrize("other", ("shared", "visitor"))
def test_a_shared_persons_and_a_visitors_turn_open_nothing_beside_it(desk, name, other):
    turn = _turn(desk, other)
    assert desk.reads(turn, turn)[1] == 200
    _turn(desk, name)
    assert desk.reads(turn, turn) == NONE


@pytest.mark.parametrize("name", TURNS)
def test_the_owners_run_beside_such_a_turn_reads_narrowed_until_it_ends(desk, name):
    owners, before = _turn(desk, "owner"), _finish(_run_of(desk, "chat", "owner"))
    assert desk.reads(before, owners) == FULL
    turn = _turn(desk, name)
    assert desk.reads(before, owners) == NONE
    assert desk.reads(owners, owners) == (False, 200, 404, 404)  # its own status only (section 11)
    marked = desk.get(f"/api/agents/{desk.agent}/executions", owners)
    assert marked.headers[NARROWED] == "running_turn"
    _finish(turn)
    assert desk.reads(before, owners) == FULL


# ---------------------------------------------------------------------------
# 4. The person's own Workspace turns (the row carries an email and no user id)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ("member", "shared"))
def test_the_persons_earlier_workspace_turns_are_theirs(desk, name):
    earlier = _finish(_workspace(desk, name))
    spelled = _finish(_workspace(desk, desk.mail[name].upper()))
    for turn in (_turn(desk, name), None):
        for run in (earlier, spelled):
            assert desk.reads(run, turn) == FULL
        assert desk.listed(turn)[earlier]["message"] == "work"


def test_a_workspace_turn_reads_an_earlier_one_and_itself(desk):
    earlier, turn = _finish(_workspace(desk, "member")), _workspace(desk, "member")
    db.update_execution_status(turn, "running")
    assert desk.reads(earlier, turn) == FULL and desk.reads(turn, turn) == FULL


@pytest.mark.parametrize("row", ("a room", "a channel", "another person's email", "another person's id", "no email"))
def test_only_a_workspace_turn_of_the_person_counts(desk, row):
    run = _finish({
        "a room": lambda: _workspace(desk, "member", channel="room"),
        "a channel": lambda: _run_of(desk, "telegram", source_channel="telegram", source_user_email=desk.mail["member"]),
        "another person's email": lambda: _workspace(desk, "shared"),
        "another person's id": lambda: _workspace(desk, "member", source_user_id=desk.ids["owner"]),
        "no email": lambda: _run_of(desk, "public", source_channel="portal"),
    }[row]())
    assert desk.reads(run, _turn(desk, "member")) == NONE


# A turn that is the person's but not their own conversation with the agent.
NOT_THEIR_CONVERSATION = {
    "a room": lambda d, who: _workspace(d, who, channel="room"),
    "their schedule": lambda d, who: db.create_schedule_execution(
        _schedule(d, who), d.agent, "PROMPT", triggered_by="schedule").id,
    "a call to the agent": lambda d, who: _run_of(d, "mcp", who),
}


@pytest.mark.parametrize("name", ("member", "shared"))
@pytest.mark.parametrize("kind", NOT_THEIR_CONVERSATION)
def test_their_workspace_turns_are_read_in_their_own_conversation_only(desk, name, kind):
    """What a room's turn answers, every participant reads. A conversation of
    the same person running beside it changes nothing."""
    earlier = _finish(_workspace(desk, name))
    turn = NOT_THEIR_CONVERSATION[kind](desk, name)
    db.update_execution_status(turn, "running")
    assert T.running_reads_people(db, desk.agent) == {desk.ids[name]}
    assert desk.reads(earlier, turn) == NONE and desk.reads(earlier) == NONE
    own = _turn(desk, name)
    assert desk.reads(earlier, own) == NONE
    _finish(turn)
    assert desk.reads(earlier, own) == FULL


def test_a_wake_of_their_conversation_reads_them_and_a_wake_of_a_room_does_not(desk):
    earlier = _finish(_workspace(desk, "member"))
    for channel, sees in (("portal", FULL), ("room", NONE)):
        origin = _workspace(desk, "member", channel=channel)
        db.update_execution_status(origin, "running")
        wake = _live(desk, None, "caller_wake", continues_execution_id=origin)
        _finish(origin)
        assert desk.reads(earlier, wake) == sees, channel
        _finish(wake)


def test_the_scheduled_runs_status_does_not_depend_on_the_conversation(desk):
    """A call from their own client is no conversation here, and they alone read
    its answer. In a room nothing is listed (test_agent_key_reads_in_shared_turns.py)."""
    run, _ = _scheduled(desk)
    assert desk.reads(run, _live(desk, "member", "mcp")) == (True, 404, 404, 404)


def test_a_delegated_turns_person_has_no_workspace_turns_here(desk):
    run = _finish(_workspace(desk, "outsider"))
    assert desk.reads(run, _turn(desk, "delegated")) == NONE


# ---------------------------------------------------------------------------
# 5. Scheduled runs in a member's turn: status and times
# ---------------------------------------------------------------------------

def _filled(row):
    return {key for key, value in row.items() if value not in (None, "", False)}


def test_a_scheduled_run_is_listed_by_status_and_times_only(desk):
    run, schedule = _scheduled(desk)
    for turn in (_turn(desk, "member"), None):
        for row in (desk.listed(turn)[run],
                    desk.get(f"/api/agents/{desk.agent}/schedules/{schedule}/executions", turn).json()[0]):
            assert row["id"] == run and row["status"] == "success" and row["schedule_id"] == schedule
            assert _filled(row) <= STATUS_FIELDS and {"started_at", "completed_at"} <= _filled(row)
            assert "PROMPT" not in str(row) and "ANSWER" not in str(row)
        assert desk.reads(run, turn) == (True, 404, 404, 404)


def test_a_failed_scheduled_run_shows_no_reason(desk):
    run, schedule = _scheduled(desk)
    db.update_execution_status(_run_of(desk, "chat", "owner"), "failed")
    failed = db.create_schedule_execution(schedule, desk.agent, "PROMPT", triggered_by="schedule").id
    db.update_execution_status(failed, "failed", ExecutionResult(error="REASON"))
    row = desk.listed(_turn(desk, "member"))[failed]
    assert row["status"] == "failed" and _filled(row) <= STATUS_FIELDS


def test_a_run_delivered_to_somebody_else_is_not_listed(desk):
    theirs, their_schedule = _scheduled(desk, deliver_to=desk.mail["shared"])
    mine, _ = _scheduled(desk, deliver_to=desk.mail["member"])
    turn = _turn(desk, "member")
    listed = desk.listed(turn)
    assert theirs not in listed and mine in listed
    assert desk.get(f"/api/agents/{desk.agent}/schedules/{their_schedule}/executions", turn).json() == []


@pytest.mark.parametrize("name", ("delegated", "shared", "visitor"))
def test_no_other_turn_lists_the_scheduled_runs(desk, name):
    run, schedule = _scheduled(desk)
    turn = _turn(desk, name)
    assert run not in desk.listed(turn)
    assert desk.get(f"/api/agents/{desk.agent}/schedules/{schedule}/executions", turn).status_code in (200, 403)
    assert run not in desk.get(f"/api/agents/{desk.agent}/schedules/{schedule}/executions", turn).text


def test_on_another_agent_a_member_sees_no_scheduled_run(desk):
    db.share_agent(desk.callee, desk.mail["owner"], desk.mail["member"])
    schedule = db.create_schedule(desk.callee, desk.mail["owner"], ScheduleCreate(
        name="other", cron_expression="0 9 * * 1", message="PROMPT")).id
    run = _finish(db.create_schedule_execution(schedule, desk.callee, "PROMPT", triggered_by="schedule").id)
    assert run not in desk.listed(_turn(desk, "member"), desk.callee)


def test_a_schedule_the_member_created_keeps_its_run_list(desk):
    run, schedule = _scheduled(desk, "member")
    row = desk.get(f"/api/agents/{desk.agent}/schedules/{schedule}/executions", _turn(desk, "member")).json()[0]
    assert row["id"] == run and row["response"] == "ANSWER"


# ---------------------------------------------------------------------------
# 6. `include_started_by_turn`: a list that also holds what the turn started
# ---------------------------------------------------------------------------

FLAG = "&include_started_by_turn=true"


@pytest.mark.parametrize("name", TURNS)
def test_the_flag_adds_the_runs_the_turn_started(desk, name):
    turn, who = _turn(desk, name), PERSON[name]
    mine = _started(desk, turn, who, desk.callee)
    earlier = _started(desk, "an-earlier-turn", who, desk.callee)
    other = _finish(db.create_task_execution(
        agent_name=desk.callee, message="work", triggered_by="agent", fields=TaskExecutionFields(
            source_user_id=desk.ids[who], source_agent_name=desk.caller, continues_execution_id=turn)).id)
    assert desk.listed(turn, desk.callee) == {}
    listed = desk.listed(turn, desk.callee, FLAG)
    assert set(listed) == {mine} and listed[mine]["message"] == "work"
    assert {earlier, other}.isdisjoint(listed)
    assert desk.listed(None, desk.callee, FLAG) == {}
    _turn(desk, "visitor")
    assert desk.listed(turn, desk.callee, FLAG) == {}


def test_the_flag_changes_nothing_for_a_full_view_or_a_person(desk):
    for who in ("owner", "shared", "member"):
        _finish(_run_of(desk, "chat", who))
    signed_in = dependencies.create_access_token({"sub": desk.mail["shared"]})
    own_key = db.create_mcp_api_key(desk.mail["shared"], McpApiKeyCreate(name="mine")).api_key
    turn = _turn(desk, "owner")
    for named, token in ((turn, None), (None, None), (None, signed_in), (None, own_key)):
        plain = desk.listed(named, token=token)
        assert plain and desk.listed(named, query=FLAG, token=token) == plain


def test_the_flag_adds_the_keys_own_dispatch_on_another_owners_agent(desk):
    """The owner's turn there reads the owner's runs; the flag adds what this
    key sent for somebody else, which it already opens by id."""
    theirs = f"theirs-{uuid.uuid4().hex[:8]}"
    db.register_agent_owner(theirs, desk.mail["shared"])
    db.share_agent(theirs, desk.mail["shared"], desk.mail["owner"])
    db.add_agent_permission(desk.agent, theirs, desk.mail["owner"])
    key_id = db.validate_mcp_api_key(desk.key)["key_id"]

    def sent(who, **fields):
        return _finish(db.create_task_execution(
            agent_name=theirs, message="work", triggered_by="agent",
            fields=TaskExecutionFields(source_user_id=desk.ids[who], **fields)).id)
    owners = sent("owner")
    dispatched = sent("member", source_agent_name=desk.agent, source_mcp_key_id=key_id)
    other_key = sent("member", source_agent_name=desk.agent, source_mcp_key_id="another-key")
    turn = _turn(desk, "owner")
    assert set(desk.listed(turn, theirs)) == {owners}
    assert set(desk.listed(turn, theirs, FLAG)) == {owners, dispatched}
    assert desk.reads(dispatched, turn, theirs)[1] == 200 and desk.reads(other_key, turn, theirs)[1] == 404


@pytest.mark.parametrize("name", ("owner", "none"))
def test_the_keys_owner_is_not_a_turns_person(desk, name):
    """On another owner's agent the key reads what its owner started, in every
    turn; the owner's Workspace turns there are not the agent's to read."""
    theirs = f"theirs-{uuid.uuid4().hex[:8]}"
    db.register_agent_owner(theirs, desk.mail["shared"])
    db.share_agent(theirs, desk.mail["shared"], desk.mail["owner"])
    db.add_agent_permission(desk.agent, theirs, desk.mail["owner"])
    row = _finish(db.create_task_execution(
        agent_name=theirs, message="work", triggered_by="public", fields=TaskExecutionFields(
            source_channel="portal", source_user_email=desk.mail["owner"])).id)
    turn = _turn(desk, "owner") if name == "owner" else None
    assert desk.reads(row, turn, theirs) == NONE


def test_the_newest_rows_are_counted_after_the_rule(desk):
    """Newer runs of others do not push the person's off a short list."""
    turn = _turn(desk, "member")
    makers = (lambda: _started(desk, turn, "member"), lambda: _scheduled(desk)[0],
              lambda: _finish(_workspace(desk, "member")))
    for make in makers:
        run = make()
        for _ in range(3):
            _finish(_run_of(desk, "chat", "owner"))
        rows = desk.get(f"/api/agents/{desk.agent}/executions?limit=1{FLAG}", turn).json()
        assert [row["id"] for row in rows] == [run]


# ---------------------------------------------------------------------------
# 7. What does not change, and what fails closed
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ("owner", "admin", "none"))
def test_in_the_owners_own_turn_the_key_reads_every_run(desk, name):
    runs = [_finish(make(desk)) for make in SOMEBODY_ELSES.values()] + [_scheduled(desk)[0]]
    turn = None if name == "none" else _live(desk, name)
    for run in runs:
        assert desk.reads(run, turn) == FULL
    answer = desk.get(f"/api/agents/{desk.agent}/executions", turn)
    assert NARROWED not in answer.headers


@pytest.mark.parametrize("who", ("owner", "shared", "member"))
def test_a_signed_in_person_reads_the_same_while_such_a_turn_runs(desk, who):
    token = dependencies.create_access_token({"sub": desk.mail[who]})
    runs = [_finish(make(desk)) for make in SOMEBODY_ELSES.values()] + [
        _scheduled(desk)[0], _finish(_workspace(desk, "member"))]

    def seen():
        return [desk.reads(run, token=token) for run in runs]
    before = seen()
    turn = _turn(desk, "member")
    assert seen() == before
    assert (before[-1] == FULL) is (who == "owner")
    _finish(turn)


@pytest.mark.parametrize("broken", ("get_running_turn_attribution", "get_user_by_id"))
def test_what_cannot_be_read_shows_nothing_more(desk, monkeypatch, broken):
    turn = _turn(desk, "member")
    principal = SimpleNamespace(id=desk.ids["owner"], username=desk.mail["owner"], role="creator",
                                mcp_scope="agent", agent_name=desk.agent, mcp_key_id="k", _acting_execution_id=turn)

    def _raise(*_a, **_k):
        raise RuntimeError("no database")
    monkeypatch.setattr(db, broken, _raise, raising=False)
    scope = dependencies.viewer_row_scope(principal, desk.agent)
    assert scope == dependencies.NO_ROWS_USER_ID


def test_a_scope_that_is_not_the_running_turns_person_has_no_view(desk):
    """The scope was read before the member's turn began: nothing is added for it."""
    _turn(desk, "member")
    principal = SimpleNamespace(id=desk.ids["owner"], mcp_scope="agent", agent_name=desk.agent)
    assert dependencies.acting_person_view(principal, desk.agent, desk.ids["owner"]) == (None, None)
    assert dependencies.acting_person_view(principal, desk.agent, desk.ids["member"]) != (None, None)


@pytest.mark.parametrize("broken", ("get_user_by_id", "get_running_turn_attribution"))
def test_a_view_that_cannot_be_read_is_empty(desk, monkeypatch, broken):
    """The turn's person is known and one of the view's own lookups fails."""
    member = desk.ids["member"]
    principal = SimpleNamespace(id=desk.ids["owner"], mcp_scope="agent", agent_name=desk.agent)
    monkeypatch.setattr(dependencies, "acting_turn_user_id", lambda _user: member)
    _turn(desk, "member")
    assert dependencies.acting_person_view(principal, desk.agent, member) == (desk.mail["member"],) * 2

    def _raise(*_a, **_k):
        raise RuntimeError("no database")
    monkeypatch.setattr(db, broken, _raise, raising=False)
    assert dependencies.acting_person_view(principal, desk.agent, member) == (None, None)


@pytest.mark.parametrize("tier, kind, narrowed", [
    (T.OWNER, None, False), (T.OWNER, T.MEMBER, True), (T.OWNER, T.DELEGATED, True), (T.OWNER, T.SEAT, True),
    (T.SHARE, T.PERSON, True), (T.SHARE, T.VISITOR, True), (T.UNKNOWN, None, False), (T.UNKNOWN, T.MEMBER, False)])
def test_whose_reads_are_a_persons(tier, kind, narrowed):
    """A rating nobody could make opens nothing by id: the answer also grants."""
    assert T.reads_as_person(tier, kind) is narrowed


@pytest.mark.parametrize("name", TURNS)
def test_what_else_such_a_turn_may_do_does_not_follow_the_run_reads(desk, name):
    """Waking a caller, standing work, the owner's routes and a workflow start
    keep their own rules."""
    turn = _turn(desk, name)
    tier, kind, _ = T.turn_actor(db, desk.agent, turn)
    assert not T.held_to_person(tier, kind)
    assert T.running_share_people(db, desk.agent) == set()
    assert T.running_turn_restricts(db, desk.agent) is False
    assert T.running_turn_restricts_standing_work(db, desk.agent) is False


# ---------------------------------------------------------------------------
# 8. The words of the refusal on the agent's shared state
# ---------------------------------------------------------------------------

@pytest.fixture
def container(desk, monkeypatch):
    """An ordinary agent that runs: `/chat/history` is the container's shared state."""
    monkeypatch.setattr(chat, "get_agent_container", lambda name: SimpleNamespace(status="running"))
    monkeypatch.setattr(chat, "is_pull_pilot_agent", lambda name: False)


def _shared_state(d, turn, agent=None):
    answer = d.get(f"/api/agents/{agent or d.agent}/chat/history", turn)
    assert answer.status_code == 403
    return answer.json()["detail"]


@pytest.mark.parametrize("name", TURNS)
def test_the_refusal_says_a_turn_is_running_when_that_is_why(desk, container, name):
    owners, turn = _turn(desk, "owner"), _turn(desk, name)
    for named in (owners, None):
        detail = _shared_state(desk, named)
        assert detail["code"] == "owner_tier_path" and "is running on this agent" in detail["message"]
    assert _shared_state(desk, turn) == dependencies.SHARED_STATE_OWNER_TIER_DETAIL


def test_the_refusal_does_not_promise_what_waiting_cannot_give(desk, container):
    """On an agent the key's owner does not own the answer stays the same when
    every turn has ended."""
    theirs = f"theirs-{uuid.uuid4().hex[:8]}"
    db.register_agent_owner(theirs, desk.mail["shared"])
    db.share_agent(theirs, desk.mail["shared"], desk.mail["owner"])
    db.add_agent_permission(desk.agent, theirs, desk.mail["owner"])
    _turn(desk, "member")
    for agent in (theirs, desk.callee):  # the turn runs on the key's own agent, not on these
        assert _shared_state(desk, None, agent) == dependencies.SHARED_STATE_OWNER_TIER_DETAIL


# ---------------------------------------------------------------------------
# 9. A schedule the agent triggers in such a turn
# ---------------------------------------------------------------------------

@pytest.fixture
def trigger(desk, monkeypatch):
    """The real trigger route; the scheduler's answer is the row its own writer
    leaves: the run's person and agent as sent, and no link to a turn."""
    sent = []

    class Scheduler:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_a):
            return False

        async def post(self, url, json=None, timeout=None):
            sent.append(json)
            schedule = db.get_schedule(url.split("/")[-2])
            run = db.create_schedule_execution(
                schedule.id, schedule.agent_name, "PROMPT", triggered_by="manual", source=ExecutionSource(
                    **{key: json[key] for key in ("source_user_id", "source_user_email", "source_agent_name",
                                                  "source_mcp_key_id", "source_mcp_key_name")}))
            db.update_execution_status(run.id, "running")
            return SimpleNamespace(status_code=200, text="", json=lambda: {
                "execution_id": run.id, "schedule_name": schedule.name, "agent_name": schedule.agent_name})

    monkeypatch.setattr(schedules.httpx, "AsyncClient", Scheduler)
    monkeypatch.setattr(schedules.agent_run_state, "stopped_refusal", lambda name: None)

    def start(schedule, turn=None):
        answer = desk.client.post(f"/api/agents/{desk.agent}/schedules/{schedule}/trigger", headers={
            "Authorization": f"Bearer {desk.key}", **({TURN: turn} if turn else {})})
        assert answer.status_code == 200, answer.text
        return answer

    return SimpleNamespace(start=start, sent=sent)


@pytest.mark.parametrize("name", TURNS)
def test_the_answer_to_a_trigger_says_the_run_is_outside_the_view(desk, trigger, name):
    """The run starts, and while the turn runs it is in no list and does not
    open by id, so the answer that names it carries the marker."""
    schedule, turn = _schedule(desk), _turn(desk, name)
    answer = trigger.start(schedule, turn)
    run = answer.json()["execution_id"]
    assert "continues_execution_id" not in trigger.sent[0]
    assert desk.reads(run, turn) == NONE
    assert run not in desk.listed(turn, query="&include_started_by_turn=true")
    assert answer.headers[NARROWED] == "turn_person"
    _finish(turn)
    assert desk.reads(run) == FULL
    later = _turn(desk, name)
    assert desk.reads(run, later) == NONE


def test_the_answer_to_a_trigger_in_the_owners_own_turn_is_not_marked(desk, trigger):
    schedule, turn = _schedule(desk), _turn(desk, "owner")
    answer = trigger.start(schedule, turn)
    assert NARROWED not in answer.headers and desk.reads(answer.json()["execution_id"], turn) == FULL


def test_a_trigger_beside_such_a_turn_is_marked_until_it_ends(desk, trigger):
    schedule, owners, beside = _schedule(desk), _turn(desk, "owner"), _turn(desk, "member")
    answer = trigger.start(schedule, owners)
    assert answer.headers[NARROWED] == "running_turn"
    _finish(beside)
    assert desk.reads(answer.json()["execution_id"], owners) == FULL


# ---------------------------------------------------------------------------
# 10. A schedule's webhook in such a turn
# ---------------------------------------------------------------------------

@pytest.fixture
def manages(desk):
    db.grant_agent_capability(desk.agent, "schedules.manage", desk.mail["owner"])
    return desk


def _webhook(d, schedule, turn=None, method="POST"):
    return d.client.request(method, f"/api/agents/{d.agent}/schedules/{schedule}/webhook", headers={
        "Authorization": f"Bearer {d.key}", **({TURN: turn} if turn else {})})


def _shown(d, schedule, turn=None):
    rows = d.get(f"/api/agents/{d.agent}/schedules", turn).json()
    return next(row["can_manage_webhook"] for row in rows if row["id"] == schedule)


def test_the_webhook_of_the_members_own_schedule_is_theirs(manages):
    own, turn = _schedule(manages, "member"), _turn(manages, "member")
    assert _shown(manages, own, turn) is True
    minted = _webhook(manages, own, turn)
    assert minted.status_code == 200, minted.text
    assert _webhook(manages, own, turn, "GET").json()["webhook_url"] == minted.json()["webhook_url"]


@pytest.mark.parametrize("name, whose", [
    ("member", "owner"), ("member", "shared"), ("delegated", "owner"), ("delegated", "member")])
def test_the_webhook_of_somebody_elses_schedule_is_not(manages, name, whose):
    schedule, turn = _schedule(manages, whose), _turn(manages, name)
    assert _shown(manages, schedule, turn) is False
    for method in ("POST", "GET", "DELETE"):
        refused = _webhook(manages, schedule, turn, method)
        assert (refused.status_code, refused.json()["detail"]["code"]) == (403, "webhook_owner_or_creator")
    assert db.get_webhook_status(schedule)["has_token"] is False


@pytest.mark.parametrize("whose", ("owner", "member"))
def test_in_the_owners_own_turn_every_webhook_is_managed_as_before(manages, whose):
    schedule, turn = _schedule(manages, whose), _turn(manages, "owner")
    assert _shown(manages, schedule, turn) is True and _webhook(manages, schedule, turn).status_code == 200


def test_two_peoples_turns_manage_nobodys_webhook(manages):
    own, turn = _schedule(manages, "member"), _turn(manages, "member")
    _turn(manages, "delegated")
    assert _webhook(manages, own, turn).status_code == 403


@pytest.mark.parametrize("name", ("seated", "shared", "visitor"))
def test_a_turn_that_may_not_set_up_standing_work_gains_no_webhook(manages, name):
    own = _schedule(manages, "seated" if name == "visitor" else name)
    turn = _turn(manages, name)
    refused = _webhook(manages, own, turn)
    assert refused.status_code == 403 and refused.json()["detail"]["code"] != "webhook_owner_or_creator"
    assert db.get_webhook_status(own)["has_token"] is False


# ---------------------------------------------------------------------------
# 11. The owner's own run beside such a turn: its own status
# ---------------------------------------------------------------------------

OWN_STATUS_FIELDS = STATUS_FIELDS | {"retry_of_execution_id"}


def _retried(d):
    """A scheduled run of the owner's that is retried: (attempt 1, the retry, RUNNING)."""
    first, schedule = _scheduled(d)
    retry = db.create_schedule_execution(schedule, d.agent, "PROMPT", triggered_by="retry").id
    from sqlalchemy import text
    from db.engine import get_engine
    with get_engine().begin() as conn:
        conn.execute(text("UPDATE schedule_executions SET retry_of_execution_id = :first, status = 'running' "
                          "WHERE id = :retry"), {"first": first, "retry": retry})
    return first, retry


def _one(d, run, turn, agent=None, suffix=""):
    return d.get(f"/api/agents/{agent or d.agent}/executions/{run}{suffix}", turn)


@pytest.mark.parametrize("name", TURNS)
def test_the_owners_run_keeps_its_own_status_and_what_it_retries(desk, name):
    first, retry = _retried(desk)
    _turn(desk, name)
    answer = _one(desk, retry, retry)
    assert answer.status_code == 200 and answer.headers[NARROWED] == "running_turn"
    assert {field for field, value in answer.json().items() if value} <= OWN_STATUS_FIELDS
    assert (answer.json()["id"], answer.json()["retry_of_execution_id"]) == (retry, first)


@pytest.mark.parametrize("name", TURNS)
def test_nothing_else_opens_for_the_owners_run(desk, name):
    first, retry = _retried(desk)
    second, before = _turn(desk, "owner"), _finish(_run_of(desk, "chat", "owner"))
    turn = _turn(desk, name)
    for run in (second, before, first):
        assert _one(desk, run, retry).status_code == 404
    for suffix in ("/log", "/stream"):
        assert _one(desk, retry, retry, suffix=suffix).status_code == 404
    assert retry not in desk.listed(retry)
    # The person's turn does not open it by its own name, nor does a call that names none.
    assert _one(desk, retry, turn).status_code == _one(desk, retry, None).status_code == 404


@pytest.mark.parametrize("beside", ("shared", "seated", "visitor"))
def test_beside_a_turn_held_to_its_person_the_owners_run_stays_closed(desk, beside):
    """As before this rule: those turns narrowed it already."""
    _, retry = _retried(desk)
    _turn(desk, "member"), _turn(desk, beside)
    assert _one(desk, retry, retry).status_code == 404


def test_a_finished_run_and_another_agents_are_not_named(desk):
    first, retry = _retried(desk)
    foreign = _started(desk, None, "owner", desk.callee)
    db.update_execution_status(foreign, "running")
    _turn(desk, "member")
    assert _one(desk, first, first).status_code == 404
    assert _one(desk, foreign, foreign, desk.callee).status_code == 404
    assert _one(desk, foreign, foreign).status_code == 404


@pytest.mark.parametrize("name", TURNS)
def test_the_own_status_names_no_person_and_no_cost(desk, name):
    from sqlalchemy import text
    from db.engine import get_engine
    run = _live(desk, "owner", source_user_email=desk.mail["owner"])
    with get_engine().begin() as conn:
        conn.execute(text("UPDATE schedule_executions SET cost = 0.5 WHERE id = :run"), {"run": run})
    row = db.get_execution(run)
    assert row.status == "running" and row.source_user_id == desk.ids["owner"] and row.cost
    _turn(desk, name)
    answer = _one(desk, run, run)
    assert answer.status_code == 200
    assert {field for field, value in answer.json().items() if value} <= OWN_STATUS_FIELDS
    assert desk.mail["owner"] not in answer.text


@pytest.mark.parametrize("name", TURNS)
def test_the_own_status_opens_on_the_runs_own_agent_only(desk, name):
    _, retry = _retried(desk)
    _turn(desk, name)
    assert _one(desk, retry, retry).status_code == 200
    assert _one(desk, retry, retry, desk.callee).status_code == 404


def test_only_a_narrowed_agents_key_names_its_own_run(desk, monkeypatch):
    turn = _turn(desk, "owner")
    _turn(desk, "member")

    def asks(mcp_scope="agent", scope=1, run=turn):
        who = SimpleNamespace(mcp_scope=mcp_scope, agent_name=desk.agent, _acting_execution_id=turn)
        return dependencies.names_its_own_running_turn(who, run, scope)

    assert asks() is True
    assert not any((asks(mcp_scope="user"), asks(scope=None), asks(run="another")))

    def broken(*_a):
        raise RuntimeError("no ledger")

    monkeypatch.setattr(T, "running_share_people", broken)
    assert asks() is False


# ---------------------------------------------------------------------------
# 12. What a read costs while turns run
# ---------------------------------------------------------------------------

@pytest.fixture
def statements(db_backend):  # noqa: F811
    from sqlalchemy import event
    from db.engine import get_engine
    seen, engine = [], get_engine()

    def note(_conn, _cursor, statement, *_a):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", note)
    yield seen
    event.remove(engine, "before_cursor_execute", note)


@pytest.mark.parametrize("name", ("member", "owner"))
@pytest.mark.parametrize("path", (
    "executions/{run}", "executions/{run}/log", "executions/{run}/stream", "executions?include_started_by_turn=true",
    "schedules/{schedule}/executions", "fan-out/{batch}"))
def test_one_read_reads_and_rates_the_running_turns_once(desk, monkeypatch, statements, name, path):
    turn, schedule = _turn(desk, name), _schedule(desk)
    batch = "fo_" + "A" * 16
    _started(desk, turn, "member", fan_out_id=batch)
    for _ in range(3):
        _live(desk, "member"), _called(desk, "member"), _live(desk, "owner")
    reads, real = [], db.get_running_turn_attribution
    monkeypatch.setattr(db, "get_running_turn_attribution", lambda *a, **k: reads.append(a) or real(*a, **k))
    desk.get(f"/api/agents/{desk.agent}/executions", turn)
    reads.clear(), statements.clear()
    desk.get(f"/api/agents/{desk.agent}/{path.format(run=turn, schedule=schedule, batch=batch)}", turn)
    assert len(reads) == 1
    # Ten turns run: the person's part costs a few lookups, not another rating of every turn.
    assert len(statements) <= 50, len(statements)
