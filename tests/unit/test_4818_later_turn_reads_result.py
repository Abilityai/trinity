"""A later turn of a person reads, by id, the RESULT of a run an earlier turn of theirs started (#4818).

#4173 lets a turn read, by id, the runs it started. A person's next message is a
new turn: it could not read the run its earlier turn started on an agent the
person cannot open (the trinity-enterprise#1148 fence), so the agent could only
say "still running" to "is it done?".

The ruling (#4818): an agent key acting in a RUNNING turn for
a person with an account reads, by id, the result only of a run its own agent
dispatched for that same person:

  * on the detail read only, answered with an explicit allowlist of result
    fields (id, schedule id, agent, status, timing, response, error, trigger),
    never the transcript, tool calls, submitted message, source identities,
    session, cost or model;
  * `/log`, `/stream` and the fan-out batch read refuse it; the lists stay
    narrowed; `terminate` keeps its rule; an owner turn's id opens nothing;
  * Gate 1 (#4173) holds: while another person's share turn runs, nothing opens.

Only the person's own conversations count as the READING turn:
their agent chat (`chat`, the Chat tab's `/task` = `manual`, neither
schedule-backed nor stamped with a channel), their Session tab (`session`) and
their Workspace (`public` + `source_channel=portal`), each started by the person,
never by an MCP key: a row that records the key it came through
(`source_mcp_key_id`) is not one, whatever trigger the key's request produced. A wake or another
continuation counts as the turn it continues. Every other turn the platform
rates as the person (a room, a schedule run, a reminder, a loop, voice, the
person's own MCP call, a turn another agent dispatched, a channel) gets
nothing new.

Real routes, the real `get_current_user`, a real agent key and real rows on the
unit conftest's SQLite, as in `test_4173_turn_reads_own_runs.py`.
Related flow: docs/memory/feature-flows/executions-dashboard.md
"""
from __future__ import annotations

import ast
import logging
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event

import dependencies as dep
from database import db
from db.engine import get_engine
from db.write_params import ExecutionResult, ExecutionSource, TaskExecutionFields
from db_models import ScheduleCreate, UserCreate
from dependencies import create_access_token
from routers import chat as chat_router
from routers import fan_out as fan_out_router
from routers import schedules as schedules_router
from services import turn_tier_service
from utils import read_narrowing

pytestmark = pytest.mark.unit

HEADER = "X-Trinity-Read-Narrowed"
TURN = "X-Trinity-Execution-Id"
_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
NOT_FOUND = {"detail": "Execution not found"}

# What the result view may carry, and nothing else (`message` is a required
# string on the model and comes back empty).
RESULT_FIELDS = {"id", "schedule_id", "agent_name", "status", "started_at", "completed_at",
                 "duration_ms", "response", "error", "triggered_by"}


@pytest.fixture
def client():
    app = FastAPI()
    app.add_middleware(read_narrowing.ReadNarrowedMiddleware)
    for module in (chat_router, schedules_router, fan_out_router):
        app.include_router(module.router)
    return TestClient(app)


def _person(role):
    username = f"p4818-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(UserCreate(username=username, email=username, role=role, password="x"))
    user = db.get_user_by_username(username)
    return SimpleNamespace(username=username, id=user["id"], jwt=create_access_token({"sub": username}))


@pytest.fixture
def world():
    """Agent A is shared with `mate` (P); agent B is not. A may call B, and so
    may C (another agent of the owner). The key is A's."""
    owner, mate = _person("creator"), _person("operator")
    tag = uuid.uuid4().hex[:8]
    a, b, c = f"a4818-{tag}", f"b4818-{tag}", f"c4818-{tag}"
    for agent in (a, b, c):
        db.register_agent_owner(agent, owner.username)
    db.add_agent_permission(a, b, created_by=owner.username)
    db.add_agent_permission(c, b, created_by=owner.username)
    db.share_agent(a, owner.username, mate.username)
    made = db.create_agent_mcp_api_key(a, owner.username)
    return SimpleNamespace(a=a, b=b, c=c, owner=owner, mate=mate, key=made.api_key,
                           key_id=made.id, key_name=made.name)


def _row(agent, trigger="public", *, done=False, message="work", **fields):
    """An execution row, RUNNING unless `done`."""
    row = db.create_task_execution(agent, message, trigger, TaskExecutionFields(**fields))
    if done:
        assert db.update_execution_status(
            row.id, "success", ExecutionResult(response="done", execution_log='[{"type": "result"}]'))
    return row.id


def _chat_turn(w, *, done=False, person=None, **fields):
    """A turn of P (or `person`) in the agent chat on A."""
    return _row(w.a, "chat", done=done, source_user_id=(person or w.mate).id, **fields)


def _earlier_run(w, link, *, agent=None, person="__mate__", source="__a__", status="success", **fields):
    """A finished run on B (or `agent`) that A dispatched for P from turn
    `link`, with EVERY field the result view must leave out populated."""
    rid = db.create_task_execution(
        agent or w.b, "the submitted message: summarise the board minutes", "agent",
        TaskExecutionFields(
            source_user_id=w.mate.id if person == "__mate__" else person,
            source_user_email="mate-secret@example.com",
            source_agent_name=w.a if source == "__a__" else source,
            source_mcp_key_id="key-id-secret", source_mcp_key_name="key-name-secret",
            model_used="model-secret", continues_execution_id=link, **fields)).id
    assert db.update_execution_status(rid, status, ExecutionResult(
        response="the answer", error="the error" if status == "failed" else None,
        execution_log='[{"type": "transcript-secret"}]', tool_calls='[{"tool": "secret"}]',
        claude_session_id="session-secret", cost=1.25, context_used=1000, context_max=2000,
        compact_metadata='{"secret": true}', turn_integrity='{"secret": true}'))
    return rid


def get(client, w, path, *, turn=None, who="key"):
    headers = {"Authorization": f"Bearer {w.key if who == 'key' else getattr(w, who).jwt}"}
    if turn:
        headers[TURN] = turn
    return client.get(path, headers=headers)


def run_path(agent, run, suffix=""):
    return f"/api/agents/{agent}/executions/{run}{suffix}"


@contextmanager
def query_count():
    seen = []
    engine = get_engine()

    def before(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(engine, "before_cursor_execute", before)
    try:
        yield seen
    finally:
        event.remove(engine, "before_cursor_execute", before)


def assert_result_view(client, w, run, body):
    """`body` is the run's result and nothing else: each allowlisted field as
    the owner's full read shows it, `message` empty, every other field empty."""
    full = get(client, w, run_path(w.b, run), who="owner").json()
    assert full["execution_log"] and full["tool_calls"] and full["message"]     # the premise
    assert {k: body[k] for k in RESULT_FIELDS} == {k: full[k] for k in RESULT_FIELDS}
    assert body["message"] == ""
    leaked = {k: v for k, v in body.items() if k not in RESULT_FIELDS | {"message"} and v not in (None, False)}
    assert leaked == {}
    for forbidden in ("execution_log", "tool_calls", "source_user_email", "source_user_id",
                      "source_agent_name", "source_mcp_key_id", "source_mcp_key_name",
                      "claude_session_id", "cost", "context_used", "context_max", "model_used",
                      "compact_metadata", "turn_integrity"):
        assert body[forbidden] is None, forbidden
    assert "secret" not in str(body)


# ---- what a later turn of the person reads now (red before #4818) ------------------------

def test_a_later_chat_turn_reads_the_result_of_a_run_an_earlier_turn_started(client, world):
    earlier = _chat_turn(world, done=True)
    run = _earlier_run(world, earlier)
    later = _chat_turn(world)
    assert db.can_user_access_agent(world.mate.username, world.b) is False      # the premise
    resp = get(client, world, run_path(world.b, run), turn=later)
    assert resp.status_code == 200, resp.text
    assert resp.json()["response"] == "the answer"
    assert_result_view(client, world, run, resp.json())
    # The view it was read under is still narrowed, and says so.
    assert resp.headers[HEADER] == "turn_person"


def test_a_failed_runs_error_is_part_of_the_result(client, world):
    run = _earlier_run(world, _chat_turn(world, done=True), status="failed")
    resp = get(client, world, run_path(world.b, run), turn=_chat_turn(world))
    assert resp.status_code == 200, resp.text
    assert (resp.json()["status"], resp.json()["error"]) == ("failed", "the error")
    assert_result_view(client, world, run, resp.json())


def _workspace_turn(w, *, done=False):
    return _row(w.a, "public", done=done, source_channel="portal", source_user_email=w.mate.username)


ALLOWED = {
    "agent chat": lambda w: _chat_turn(w),
    "the Chat tab's task": lambda w: _row(w.a, "manual", source_user_id=w.mate.id),
    "the Session tab": lambda w: _row(w.a, "session", source_user_id=w.mate.id),
    "the Workspace": lambda w: _workspace_turn(w),
}


@pytest.mark.parametrize("surface", list(ALLOWED))
def test_each_of_the_persons_own_conversations_reads_it(client, world, surface):
    """The person's own conversations: agent chat, the Session tab and the Workspace. The Workspace row
    carries the person's email and no user id; the run it dispatched records
    the account's id, so one compare covers it with no extra lookup."""
    run = _earlier_run(world, _workspace_turn(world, done=True))
    later = ALLOWED[surface](world)
    assert turn_tier_service.turn_actor(db, world.a, later) == (
        turn_tier_service.SHARE, turn_tier_service.PERSON, world.mate.id)     # rated as P
    resp = get(client, world, run_path(world.b, run), turn=later)
    assert resp.status_code == 200, resp.text
    assert_result_view(client, world, run, resp.json())


def test_a_run_recorded_before_the_link_existed_is_read_too(client, world):
    """Other shape, an upgraded install: a callee row written before
    `continues_execution_id` existed has no link. #4173 cannot read it; this
    rule keys on the dispatcher and the person, not the link."""
    run = _earlier_run(world, None)
    assert db.get_execution(run).continues_execution_id is None                # the premise
    resp = get(client, world, run_path(world.b, run), turn=_chat_turn(world))
    assert resp.status_code == 200, resp.text
    assert_result_view(client, world, run, resp.json())


def test_a_wake_of_the_later_turn_reads_it(client, world):
    """A continuation counts as the turn it continues: the wake of P's later
    chat turn reads the earlier turn's run, result only."""
    run = _earlier_run(world, _chat_turn(world, done=True))
    later = _chat_turn(world, done=True)
    wake = _row(world.a, "caller_wake", continues_execution_id=later)
    resp = get(client, world, run_path(world.b, run), turn=wake)
    assert resp.status_code == 200, resp.text
    assert_result_view(client, world, run, resp.json())


def test_a_run_the_acting_turn_started_itself_keeps_its_full_read(client, world):
    """The result view is only for a grant that comes from this rule alone:
    #4173's own reach (the turn's own runs) still answers in full."""
    turn = _chat_turn(world)
    mine = _earlier_run(world, turn)
    body = get(client, world, run_path(world.b, mine), turn=turn).json()
    assert body["execution_log"] == '[{"type": "transcript-secret"}]'
    assert body["message"].startswith("the submitted message")


def test_a_granted_read_is_logged_without_the_result(client, world, caplog):
    run = _earlier_run(world, _chat_turn(world, done=True))
    later = _chat_turn(world)
    with caplog.at_level(logging.DEBUG, logger=dep.logger.name):
        assert get(client, world, run_path(world.b, run), turn=later).status_code == 200
    records = [r for r in caplog.records if "#4818" in r.getMessage()]
    assert [r.levelno for r in records] == [logging.DEBUG]
    message = records[0].getMessage()
    assert all(part in message for part in (world.a, later, run, world.b))
    assert "the answer" not in message


# ---- the result only: the other by-id readers refuse ------------------------------------

@pytest.mark.parametrize("suffix", ["/log", "/stream"])
def test_the_log_and_the_stream_refuse(client, world, monkeypatch, suffix):
    monkeypatch.setattr(chat_router, "get_agent_container", lambda name: None)
    run = _earlier_run(world, _chat_turn(world, done=True))
    later = _chat_turn(world)
    assert get(client, world, run_path(world.b, run), turn=later).status_code == 200       # control
    resp = get(client, world, run_path(world.b, run, suffix), turn=later)
    assert (resp.status_code, resp.json()) == (404, NOT_FOUND)


def test_the_fan_out_batch_refuses(client, world):
    earlier = _chat_turn(world, done=True)
    fan_out_id = f"fo_{uuid.uuid4().hex[:12]}"
    legs = [_earlier_run(world, earlier, fan_out_id=fan_out_id, fan_out_task_id=f"t{i}") for i in range(2)]
    later = _chat_turn(world)
    resp = get(client, world, f"/api/agents/{world.b}/fan-out/{fan_out_id}", turn=later)
    assert (resp.status_code, resp.json()) == (404, {"detail": "Fan-out not found"})
    # A single leg is a run, and reads by id like any other.
    assert get(client, world, run_path(world.b, legs[0]), turn=later).status_code == 200


def test_the_list_stays_narrowed(client, world):
    _earlier_run(world, _chat_turn(world, done=True))
    resp = get(client, world, f"/api/agents/{world.b}/executions", turn=_chat_turn(world))
    assert (resp.status_code, resp.json(), resp.headers[HEADER]) == (200, [], "turn_person")


def test_terminate_keeps_its_rule(client, world):
    earlier = _chat_turn(world, done=True)
    running = _row(world.b, "agent", source_user_id=world.mate.id, source_agent_name=world.a,
                   continues_execution_id=earlier)
    later = _chat_turn(world)
    assert get(client, world, run_path(world.b, running), turn=later).status_code == 200     # it can read it
    resp = client.post(run_path(world.b, running, "/terminate"),
                       headers={"Authorization": f"Bearer {world.key}", TURN: later})
    assert (resp.status_code, resp.json()) == (404, {"detail": "Execution not found in agent"})


# ---- turns rated as the person that are not their own conversation ----------------

def _schedule_of_mate(w):
    data = ScheduleCreate(name=f"brief-{uuid.uuid4().hex[:4]}", cron_expression="0 9 * * 1",
                          message="Weekly brief", timezone="UTC")
    return db.create_schedule(w.a, w.mate.username, data)


EXCLUDED = {
    "a room": lambda w: _row(w.a, "room", source_channel="room", source_user_id=w.mate.id),
    "a room, as a Workspace participant": lambda w: _row(
        w.a, "room", source_channel="room", source_user_email=w.mate.username),
    "a schedule run": lambda w: db.create_schedule_execution(
        _schedule_of_mate(w).id, w.a, "Weekly brief", triggered_by="schedule").id,
    "a run-now of the person's schedule": lambda w: db.create_schedule_execution(
        _schedule_of_mate(w).id, w.a, "Weekly brief", triggered_by="manual",
        source=ExecutionSource(source_user_id=w.mate.id)).id,
    "a reminder": lambda w: _row(w.a, "reminder", source_user_id=w.mate.id),
    "a loop": lambda w: _row(w.a, "loop", source_user_id=w.mate.id),
    "voice": lambda w: _row(w.a, "voice", source_user_id=w.mate.id),
    "a phone call": lambda w: _row(w.a, "voip", source_user_id=w.mate.id),
    "the person's own MCP call": lambda w: _row(w.a, "mcp", source_user_id=w.mate.id),
    "a turn another agent dispatched": lambda w: _row(
        w.a, "agent", source_user_id=w.mate.id, source_agent_name=w.c),
    "a self-task": lambda w: _row(w.a, "self_task", source_user_id=w.mate.id, source_agent_name=w.a),
    "a Slack thread": lambda w: _row(w.a, "slack", source_channel="slack", source_user_id=w.mate.id),
    "a Workspace feedback filing (no channel)": lambda w: _row(
        w.a, "public", source_user_email=w.mate.username),
    "agent chat stamped with a channel": lambda w: _chat_turn(w, source_channel="telegram"),
    # No writer stamps `public` with a user id today; such a row would be rated
    # as the person, so only the Workspace's portal stamp keeps it out.
    "a public-link row carrying the person": lambda w: _row(w.a, "public", source_user_id=w.mate.id),
}


@pytest.mark.parametrize("producer", list(EXCLUDED))
def test_a_turn_rated_as_the_person_outside_their_own_conversations_reads_nothing_new(
        client, world, producer):
    """The premise is asserted per producer where the platform rates it as P:
    the refusal comes from the surface rule, not from the rating."""
    run = _earlier_run(world, _chat_turn(world, done=True))
    later = EXCLUDED[producer](world)
    actor = turn_tier_service.turn_actor(db, world.a, later)
    if producer.startswith("a Workspace feedback"):
        assert actor[1] == turn_tier_service.VISITOR                    # typed email: a visitor
    else:
        assert actor == (turn_tier_service.SHARE, turn_tier_service.PERSON, world.mate.id)
    resp = get(client, world, run_path(world.b, run), turn=later)
    assert (resp.status_code, resp.json()) == (404, NOT_FOUND)


# A turn the agent's own key started on the person's surfaces: the producers
# stamp the acting turn's person (`turn_origin_user_id`) and the key the
# request came through. `/task` with neither `X-Source-Agent` nor `X-Via-MCP`
# writes `manual`, `/chat` writes `chat`, a session message writes `session`.
KEY_WRITTEN = ["manual", "chat", "session"]


@pytest.mark.parametrize("trigger", KEY_WRITTEN)
def test_a_turn_the_agents_key_started_on_the_persons_surface_reads_nothing_new(client, world, trigger):
    """Own conversation means turns the PERSON started. A raw request with the agent's
    key, naming a turn of the person's (a room turn here, which the rule refuses),
    writes a row with the person on it and a trigger the rule lists: that row is
    refused, uniformly with an id that never existed."""
    run = _earlier_run(world, _chat_turn(world, done=True))
    _row(world.a, "room", done=True, source_channel="room", source_user_id=world.mate.id)
    minted = _row(world.a, trigger, source_user_id=world.mate.id,
                  source_mcp_key_id=world.key_id, source_mcp_key_name=world.key_name)
    assert turn_tier_service.turn_actor(db, world.a, minted) == (
        turn_tier_service.SHARE, turn_tier_service.PERSON, world.mate.id)                 # rated as P
    answers = []
    for rid in (run, "no-such-run"):
        with query_count() as queries:
            resp = get(client, world, run_path(world.b, rid), turn=minted)
        answers.append((resp.status_code, resp.json(), dict(resp.headers), len(queries)))
    assert answers[0][:2] == (404, NOT_FOUND)
    assert answers[0] == answers[1]


@pytest.fixture
def session_turn(world, monkeypatch):
    """The real session-message route, stopped at the dispatch so the kwargs
    the row is written from can be read."""
    from unittest.mock import AsyncMock, MagicMock
    from routers import sessions as sessions_router
    monkeypatch.setattr(sessions_router, "_enabled_or_404", lambda: None)
    monkeypatch.setattr(sessions_router, "_session_or_404",
                        lambda sid, user, name: SimpleNamespace(id=sid, subscription_id=None))
    monkeypatch.setattr(sessions_router.db, "add_session_message", MagicMock())
    turn = AsyncMock(side_effect=RuntimeError("stop after dispatch"))
    monkeypatch.setattr(sessions_router, "run_resumable_turn", turn)
    app = FastAPI()
    app.include_router(sessions_router.router)
    return SimpleNamespace(client=TestClient(app, raise_server_exceptions=False), turn=turn)


@pytest.mark.parametrize("who", ["key", "mate"])
def test_a_session_turn_records_the_key_it_came_through(world, session_turn, who):
    """The session producer records the key, as `/chat` and `/task` do, so a
    session turn the agent's key started is told apart from the person's."""
    token = world.key if who == "key" else world.mate.jwt
    agent = world.a
    session_turn.client.post(f"/api/agents/{agent}/sessions/s1/message", json={"message": "hi"},
                             headers={"Authorization": f"Bearer {token}"})
    kwargs = session_turn.turn.call_args.kwargs
    assert kwargs["triggered_by"] == "session"
    expected = (world.key_id, world.key_name) if who == "key" else (None, None)
    assert (kwargs.get("source_mcp_key_id"), kwargs.get("source_mcp_key_name")) == expected


def test_a_wake_of_a_room_turn_reads_nothing_new(client, world):
    """A continuation is judged by the turn it continues."""
    run = _earlier_run(world, _chat_turn(world, done=True))
    room = _row(world.a, "room", done=True, source_channel="room", source_user_id=world.mate.id)
    wake = _row(world.a, "caller_wake", continues_execution_id=room)
    assert get(client, world, run_path(world.b, run), turn=wake).status_code == 404


# ---- whose run: each conjunct alone ------------------------------------------------------

@pytest.mark.parametrize("case", ["another agent dispatched it for P", "A dispatched it for someone else",
                                  "A dispatched it for nobody", "A dispatched it with no dispatcher recorded"])
def test_a_run_that_is_not_this_agents_for_this_person_stays_not_found(client, world, case):
    other = _person("operator")
    earlier = _chat_turn(world, done=True)
    run = {
        "another agent dispatched it for P": lambda: _earlier_run(world, earlier, source=world.c),
        "A dispatched it for someone else": lambda: _earlier_run(world, earlier, person=other.id),
        "A dispatched it for nobody": lambda: _earlier_run(world, earlier, person=None),
        "A dispatched it with no dispatcher recorded": lambda: _earlier_run(world, earlier, source=None),
    }[case]()
    resp = get(client, world, run_path(world.b, run), turn=_chat_turn(world))
    assert (resp.status_code, resp.json()) == (404, NOT_FOUND)


def test_the_route_must_name_the_runs_agent(client, world):
    """B's run read through a route the key passes (its own agent A): the row is
    not the route's agent's, so it answers the uniform 404 and costs the same as
    an id that never existed. The path through C is refused earlier, by the
    route's agent gate."""
    run = _earlier_run(world, _chat_turn(world, done=True))
    later = _chat_turn(world)
    assert get(client, world, run_path(world.b, run), turn=later).status_code == 200          # control
    answers = []
    for rid in (run, "no-such-run"):
        with query_count() as queries:
            resp = get(client, world, run_path(world.a, rid), turn=later)
        answers.append((resp.status_code, resp.json(), dict(resp.headers), len(queries)))
    assert answers[0][:2] == (404, NOT_FOUND)
    assert answers[0] == answers[1]
    assert get(client, world, run_path(world.c, run), turn=later).status_code == 404


@pytest.mark.parametrize("value", [None, "", "not-a-number", "12abc", True])
def test_the_compare_fails_closed_on_an_unreadable_person(world, value):
    reach = dep.ActingTurnReach(world.a, "turn", "turn", world.mate.id)
    row = SimpleNamespace(id="r", agent_name=world.b, source_agent_name=world.a, source_user_id=value)
    assert dep.row_is_persons_earlier_run(reach, row) is False
    assert dep.row_is_persons_earlier_run(
        reach, SimpleNamespace(id="r", agent_name=world.b, source_agent_name=world.a,
                               source_user_id=str(world.mate.id))) is True   # the queue's string form


@pytest.mark.parametrize("person", [None, 0, -1, True])
def test_a_reach_with_no_person_matches_nothing(world, person):
    reach = dep.ActingTurnReach(world.a, "turn", "turn", person)
    row = SimpleNamespace(id="r", agent_name=world.b, source_agent_name=world.a, source_user_id=person)
    assert dep.row_is_persons_earlier_run(reach, row) is False
    assert dep.row_is_persons_earlier_run(None, row) is False


# ---- Gate 1 and the turn's own rating ----------------------------------------------------

def test_nothing_opens_while_another_persons_turn_runs(client, world):
    other = _person("operator")
    db.share_agent(world.a, world.owner.username, other.username)
    run = _earlier_run(world, _chat_turn(world, done=True))
    later = _chat_turn(world)
    theirs = _chat_turn(world, person=other)
    assert get(client, world, run_path(world.b, run), turn=later).status_code == 404
    assert db.update_execution_status(theirs, "success", ExecutionResult(response="done"))
    assert get(client, world, run_path(world.b, run), turn=later).status_code == 200         # control


def test_nothing_opens_while_a_visitors_turn_runs(client, world):
    run = _earlier_run(world, _chat_turn(world, done=True))
    later = _chat_turn(world)
    _row(world.a)                                                    # a visitor's turn, running
    assert get(client, world, run_path(world.b, run), turn=later).status_code == 404


def test_an_owner_turns_id_opens_nothing(client, world):
    run = _earlier_run(world, _chat_turn(world, done=True))
    _chat_turn(world)                                                # P's turn narrows the key
    owners = _row(world.a, "chat", source_user_id=world.owner.id)
    resp = get(client, world, run_path(world.b, run), turn=owners)
    assert (resp.status_code, resp.json(), resp.headers[HEADER]) == (404, NOT_FOUND, "running_turn")


def test_a_visitors_later_turn_opens_nothing(client, world):
    run = _earlier_run(world, _chat_turn(world, done=True))
    visitor = _row(world.a)
    assert get(client, world, run_path(world.b, run), turn=visitor).status_code == 404


def test_a_finished_turns_id_opens_nothing(client, world):
    run = _earlier_run(world, _chat_turn(world, done=True))
    _chat_turn(world)
    finished = _chat_turn(world, done=True)
    assert get(client, world, run_path(world.b, run), turn=finished).status_code == 404


def _key(w, turn):
    return SimpleNamespace(id=w.owner.id, username=w.owner.username, role="creator", mcp_scope="agent",
                           agent_name=w.a, connector_agent=None, portal_delegate=False,
                           is_event_loopback=False, vouched_source_agent=None, _acting_execution_id=turn)


def test_a_rating_that_failed_closed_names_no_person(client, world, monkeypatch):
    """`(share, person, None)` is what the platform answers when it could not
    read whose turn it is (an unreadable continuation root, schedule or
    Workspace email): it grants nothing here."""
    run = _earlier_run(world, _chat_turn(world, done=True))
    later = _chat_turn(world)
    assert get(client, world, run_path(world.b, run), turn=later).status_code == 200          # control
    monkeypatch.setattr(turn_tier_service, "acting_turn",
                        lambda *a, **k: (turn_tier_service.SHARE, turn_tier_service.PERSON, None))
    assert dep.acting_turn_reach(_key(world, later), dep.NO_ROWS_USER_ID).person is None
    assert get(client, world, run_path(world.b, run), turn=later).status_code == 404


def test_a_workspace_turn_whose_email_resolves_to_no_account_names_no_person(client, world, monkeypatch):
    """The Workspace rating's fail-closed answer (no account for the email, or
    a lookup that failed, which `_workspace_person` reads as no account) is
    `(share, person, None)`: nothing to compare a run's person with."""
    run = _earlier_run(world, _chat_turn(world, done=True))
    later = _workspace_turn(world)
    assert get(client, world, run_path(world.b, run), turn=later).status_code == 200          # control
    real = dep.db.get_user_by_email
    monkeypatch.setattr(dep.db, "get_user_by_email",
                        lambda email, *a, **k: None if email == world.mate.username else real(email, *a, **k))
    assert turn_tier_service.turn_actor(db, world.a, later) == (
        turn_tier_service.SHARE, turn_tier_service.PERSON, None)                          # the premise
    assert get(client, world, run_path(world.b, run), turn=later).status_code == 404


def test_a_wake_whose_root_is_pruned_opens_nothing(client, world):
    run = _earlier_run(world, None)
    wake = _row(world.a, "caller_wake", continues_execution_id=f"gone-{uuid.uuid4().hex[:8]}")
    assert get(client, world, run_path(world.b, run), turn=wake).status_code == 404


def test_the_reach_names_the_person_only_for_their_own_conversation(world):
    later = _chat_turn(world)
    assert dep.acting_turn_reach(_key(world, later), dep.NO_ROWS_USER_ID) == (
        world.a, later, later, world.mate.id, None)
    db.update_execution_status(later, "success", ExecutionResult(response="done"))
    room = _row(world.a, "room", source_channel="room", source_channel_chat_id="r1", source_user_id=world.mate.id)
    assert dep.acting_turn_reach(_key(world, room), dep.NO_ROWS_USER_ID) == (
        world.a, room, room, None, ("r1", world.mate.id, world.mate.username))


# ---- Invariant #8: a refused row and an id that never existed are one answer -------------

@pytest.mark.parametrize("refused", ["another agent's run for P", "a room turn reading it"])
def test_a_refused_run_and_a_missing_id_answer_the_same(client, world, refused):
    earlier = _chat_turn(world, done=True)
    if refused == "a room turn reading it":
        run = _earlier_run(world, earlier)
        header = _row(world.a, "room", source_channel="room", source_user_id=world.mate.id)
    else:
        run = _earlier_run(world, earlier, source=world.c)
        header = _chat_turn(world)
    answers = []
    for rid in (run, "no-such-run"):
        with query_count() as queries:
            resp = get(client, world, run_path(world.b, rid), turn=header)
        answers.append((resp.status_code, resp.json(), dict(resp.headers), len(queries)))
    assert answers[0][:2] == (404, NOT_FOUND)
    assert answers[0] == answers[1]


# ---- only the detail read may use it -----------------------------------------------------

def _callers(name):
    found = set()
    for path in sorted(_BACKEND.rglob("*.py")):
        rel = path.relative_to(_BACKEND).as_posix()
        if rel.startswith("enterprise/"):
            continue
        tree = ast.parse(path.read_text())
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if isinstance(node, ast.Call) and getattr(node.func, "id", getattr(node.func, "attr", None)) == name:
                    found.add((rel, fn.name))
    return found


def test_only_the_detail_read_uses_the_later_turn_rule():
    """`/log`, `/stream`, the fan-out batch or a list that started calling it
    would widen what the ruling left at the result: this fails first."""
    assert _callers("row_is_persons_earlier_run") == {("routers/schedules.py", "get_execution")}
