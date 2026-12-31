"""An agent's key reads back, by id, a run its own agent dispatched with that
same key on an agent of another owner (trinity-enterprise#1844).

The tier rule of #1844 narrows an agent's key on an agent its owner does not
own to the runs its owner started. In a member's or a delegated turn the run
the agent dispatches records the turn's PERSON (`turn_origin_user_id`), not the
owner, so the agent could no longer read back what it had just started: detail,
result, log and stream answered 404.

The rule (operator ruling 2026-12-21): by id only, such a key also opens a row
whose `source_agent_name` is the key's agent AND whose `source_mcp_key_id` is
the key's own id. Both columns are written from the authenticated key
(`resolve_source_agent`, `getattr(current_user, "mcp_key_id")`); no header
takes part. It applies only to an agent-scoped key with an id, outside a
narrowed turn (`acting_turn_user_id` is None), on an agent where the new tier
rule made it the share tier, decided BEFORE the row is read. Lists do not
change. Name alone is not enough: a deleted agent's name can be taken by
another agent, and `source_agent_name` is never re-keyed.

Real routes, the real `get_current_user`, real agent keys and the real
dispatch writers (`/task` and the fan-out) on the unit conftest's SQLite. Only
the hop to a container and the capacity manager are doubles.
"""
from __future__ import annotations

import ast
import logging
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import event

import dependencies as dep
from database import db
from db.engine import get_engine
from db.write_params import ExecutionResult, TaskExecutionFields
from db_models import UserCreate
from dependencies import create_access_token
from routers import chat as chat_router
from routers import fan_out as fan_out_router
from routers import schedules as schedules_router
from services import chat_execution_service as _CE
from services import dispatch_admission_service as _DISPATCH
from services import fan_out_service as _FOS
from services import turn_tier_service

pytestmark = pytest.mark.unit

TURN = "X-Trinity-Execution-Id"
NOT_FOUND = {"detail": "Execution not found"}
PAST_THE_FENCE = {"detail": "Agent not found"}
_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"


@pytest.fixture
def client(monkeypatch):
    capacity = SimpleNamespace(acquire=AsyncMock(
        return_value=SimpleNamespace(state="admitted", queue_position=None)))
    monkeypatch.setattr(_DISPATCH, "get_capacity_manager", lambda: capacity)
    monkeypatch.setattr(_DISPATCH, "dispatch_breaker_active", lambda _n: False)
    monkeypatch.setattr(_CE, "_dispatch_async", AsyncMock(return_value={"status": "accepted"}))
    monkeypatch.setattr(_CE, "_dispatch_sync", AsyncMock(return_value={"status": "success"}))
    monkeypatch.setattr(chat_router, "get_agent_container", lambda _n: SimpleNamespace(status="running"))
    app = FastAPI()
    for module in (chat_router, schedules_router, fan_out_router):
        app.include_router(module.router)
    return TestClient(app)


def _person(role, tag):
    username = f"p1844r-{tag}-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(UserCreate(username=username, email=username, role=role, password="x"))
    user = db.get_user_by_username(username)
    return SimpleNamespace(username=username, id=user["id"], jwt=create_access_token({"sub": username}))


def _key(agent, owner):
    made = db.create_agent_mcp_api_key(agent, owner.username)
    return SimpleNamespace(token=made.api_key, id=made.id, agent=agent)


@pytest.fixture
def world():
    """A (the caller) and C belong to `owner`; T (the target) to `other`.
    T is shared with A's owner and A may call T; C is shared with `person` and
    may call A; A is shared with `mate`. `member` is a person a registered
    provider rates owner on A."""
    owner, other = _person("creator", "owner"), _person("creator", "other")
    person, mate, member = _person("operator", "person"), _person("operator", "mate"), _person("operator", "member")
    tag = uuid.uuid4().hex[:8]
    a, c, t = f"a1844r-{tag}", f"c1844r-{tag}", f"t1844r-{tag}"
    for agent, who in ((a, owner), (c, owner), (t, other)):
        db.register_agent_owner(agent, who.username)
    db.share_agent(t, other.username, owner.username)
    db.share_agent(c, owner.username, person.username)
    db.share_agent(a, owner.username, mate.username)
    db.add_agent_permission(a, t, created_by=owner.username)
    db.add_agent_permission(c, a, created_by=owner.username)
    return SimpleNamespace(a=a, c=c, t=t, owner=owner, other=other, person=person, mate=mate,
                           member=member, key=_key(a, owner), tag=tag)


@pytest.fixture
def member_provider(world, monkeypatch):
    """The registered person-tier provider rates `member` owner on A."""
    monkeypatch.setattr(turn_tier_service, "_person_tier_provider",
                        lambda _db, uid, agent: uid == world.member.id and agent == world.a)


def _row(agent, trigger, *, done=False, **fields):
    row = db.create_task_execution(agent, "work", trigger, TaskExecutionFields(**fields))
    if done:
        assert db.update_execution_status(
            row.id, "success", ExecutionResult(response="done", execution_log='[{"type": "result"}]'))
    return row.id


def _delegated_turn(w):
    """A turn on A that C dispatched for `person`, who cannot open A: rated
    (owner, delegated, person) because C's owner owns A."""
    turn = _row(w.a, "agent", source_user_id=w.person.id, source_agent_name=w.c)
    assert turn_tier_service.turn_actor(db, w.a, turn) == (
        turn_tier_service.OWNER, turn_tier_service.DELEGATED, w.person.id)
    return turn


def _member_turn(w):
    turn = _row(w.a, "chat", source_user_id=w.member.id)
    assert turn_tier_service.turn_actor(db, w.a, turn) == (
        turn_tier_service.OWNER, turn_tier_service.MEMBER, w.member.id)
    return turn


def _headers(key, turn=None, *, source=True):
    headers = {"Authorization": f"Bearer {key.token}", "X-Via-MCP": "true"}
    if source:
        headers["X-Source-Agent"] = key.agent
    if turn:
        headers[TURN] = turn
    return headers


def _dispatch(client, w, turn, *, key=None, source=True, target=None):
    """The real `/task` writer, as the MCP server calls it: the agent's key,
    `X-Source-Agent`, the acting turn. Returns the row it wrote."""
    key = key or w.key
    message = f"dispatched {uuid.uuid4().hex}"
    resp = client.post(f"/api/agents/{target or w.t}/task", json={"message": message, "async_mode": True},
                       headers=_headers(key, turn, source=source))
    assert resp.status_code in (200, 202), resp.text
    with get_engine().connect() as conn:
        from db.tables import schedule_executions
        from sqlalchemy import select
        row_id = conn.execute(select(schedule_executions.c.id).where(
            schedule_executions.c.message == message)).scalar_one()
    return db.get_execution(row_id)


def get(client, key, path, *, turn=None):
    headers = {"Authorization": f"Bearer {key.token}"}
    if turn:
        headers[TURN] = turn
    return client.get(path, headers=headers)


def run_path(agent, run, suffix=""):
    return f"/api/agents/{agent}/executions/{run}{suffix}"


def _read(client, w, key, run, reader, *, turn=None, monkeypatch=None):
    """One by-id read. The stream's answer past its fence is the 404 for a
    missing container (unit tests have none); refused at the fence it is the
    uniform 'Execution not found'."""
    if reader == "/stream":
        monkeypatch.setattr(chat_router, "get_agent_container", lambda _n: None)
    return get(client, key, run_path(w.t, run, reader if reader.startswith("/") else ""), turn=turn)


def _finish(run_id):
    assert db.update_execution_status(
        run_id, "success", ExecutionResult(response="the answer", execution_log='[{"type": "result"}]'))


READERS = pytest.mark.parametrize("reader", ["detail", "/log", "/stream"])
OPENED = {"detail": 200, "/log": 200, "/stream": 404}


def _assert_opened(resp, reader):
    assert resp.status_code == OPENED[reader], resp.text
    if reader == "/stream":
        assert resp.json() == PAST_THE_FENCE
    elif reader == "/log":
        assert resp.json()["log"]
    else:
        assert resp.json()["execution_log"]


def _assert_closed(resp):
    assert (resp.status_code, resp.json()) == (404, NOT_FOUND), resp.text


# ---- the regression this closes: the turn's own dispatch reads back -------------------

@READERS
@pytest.mark.parametrize("kind", ["delegated", "member"])
@pytest.mark.parametrize("header", ["the turn", "none"])
def test_a_run_dispatched_in_a_member_or_delegated_turn_is_read_back_by_id(
        client, world, member_provider, monkeypatch, kind, header, reader):
    turn = _delegated_turn(world) if kind == "delegated" else _member_turn(world)
    run = _dispatch(client, world, turn)
    person = world.person if kind == "delegated" else world.member
    # The premise: the real writer recorded the turn's person, the agent and the key.
    assert (run.source_user_id, run.source_agent_name, run.source_mcp_key_id) == (
        person.id, world.a, world.key.id)
    _finish(run.id)
    resp = _read(client, world, world.key, run.id, reader,
                 turn=turn if header == "the turn" else None, monkeypatch=monkeypatch)
    # While the turn runs, a call that does not name it opens nothing by id.
    if header == "the turn":
        _assert_opened(resp, reader)
    else:
        _assert_closed(resp)
    db.update_execution_status(turn, "success")
    _assert_opened(_read(client, world, world.key, run.id, reader, monkeypatch=monkeypatch), reader)


def test_a_fan_out_dispatched_in_a_delegated_turn_is_read_back(client, world, monkeypatch):
    """The real fan-out writer: the legs carry the agent and the key; the batch
    read opens them in its WHERE."""
    async def execute_task(**kw):
        _finish(kw["execution_id"])
        return SimpleNamespace(status="success", error_code=None)

    monkeypatch.setattr(_FOS, "get_task_execution_service", lambda: SimpleNamespace(execute_task=execute_task))
    monkeypatch.setattr(_FOS, "wait_for_fan_out_batch", AsyncMock(return_value=None))
    turn = _delegated_turn(world)
    resp = client.post(f"/api/agents/{world.t}/fan-out", headers=_headers(world.key, turn),
                       json={"tasks": [{"id": "x", "message": "one"}, {"id": "y", "message": "two"}]})
    assert resp.status_code == 200, resp.text
    fan_out_id = resp.json()["fan_out_id"]
    legs = [db.get_execution(r["id"]) for r in db.get_fan_out_executions(world.t, fan_out_id)]
    assert {(r.source_user_id, r.source_agent_name, r.source_mcp_key_id) for r in legs} == {
        (world.person.id, world.a, world.key.id)}
    read = get(client, world.key, f"/api/agents/{world.t}/fan-out/{fan_out_id}", turn=turn)
    assert read.status_code == 200, read.text
    assert read.json()["total"] == 2


def test_the_batch_opens_only_legs_that_name_the_agent_and_carry_its_key(client, world):
    """The fan-out batch matches in its WHERE: both columns, never one."""
    batch = f"fo_{uuid.uuid4().hex[:12]}"
    other_key = _key(world.c, world.owner).id
    legs = {
        "both": (world.a, world.key.id),
        "another key": (world.a, other_key),
        "no key": (world.a, None),
        "no agent": (None, world.key.id),
        "another agent": (world.c, world.key.id),
    }
    for task, (agent, key_id) in legs.items():
        _row(world.t, "agent", done=True, source_user_id=world.person.id, source_agent_name=agent,
             source_mcp_key_id=key_id, fan_out_id=batch, fan_out_task_id=task)
    read = get(client, world.key, f"/api/agents/{world.t}/fan-out/{batch}")
    assert read.status_code == 200, read.text
    assert [r["task_id"] for r in read.json()["results"]] == ["both"]


def test_the_list_holds_no_run_dispatched_for_the_turns_person(client, world):
    """By id only: outside such a turn the list on the target holds the key
    owner's runs, and in it none, for the person cannot open the target."""
    turn = _delegated_turn(world)
    run = _dispatch(client, world, turn)
    own = _dispatch(client, world, None)                       # outside a turn: the owner's own run
    assert own.source_user_id == world.owner.id
    for expected in (set(), {own.id}):
        rows = get(client, world.key, f"/api/agents/{world.t}/executions").json()
        assert {r["id"] for r in rows} == expected
        db.update_execution_status(turn, "success")
    assert run.id != own.id


# ---- what stays closed ----------------------------------------------------------------

@READERS
def test_another_agents_dispatch_on_the_same_target_stays_closed(client, world, monkeypatch, reader):
    third = _person("creator", "third")
    d = f"d1844r-{world.tag}"
    db.register_agent_owner(d, third.username)
    db.share_agent(world.t, world.other.username, third.username)
    db.add_agent_permission(d, world.t, created_by=third.username)
    theirs = _dispatch(client, world, None, key=_key(d, third))
    _finish(theirs.id)
    _assert_closed(_read(client, world, world.key, theirs.id, reader, monkeypatch=monkeypatch))


@READERS
def test_a_dispatch_that_names_no_source_agent_stays_closed(client, world, monkeypatch, reader):
    """A raw request with the agent's key and no `X-Source-Agent` writes no
    source agent: in a delegated turn its run records the person and is not
    read back (a stated limit; the MCP server always sends the header)."""
    turn = _delegated_turn(world)
    run = _dispatch(client, world, turn, source=False)
    assert (run.source_user_id, run.source_agent_name, run.source_mcp_key_id) == (
        world.person.id, None, world.key.id)
    _finish(run.id)
    _assert_closed(_read(client, world, world.key, run.id, reader, monkeypatch=monkeypatch))


@READERS
@pytest.mark.parametrize("key_id", ["another key", None])
def test_a_row_that_names_the_agent_with_another_key_or_none_stays_closed(
        client, world, monkeypatch, reader, key_id):
    """A writer that records an agent's name for work the agent's key did not
    send (a person running something as the agent) records another key or
    none. Name alone opens nothing."""
    other_key = _key(world.c, world.owner).id if key_id else None
    run = _row(world.t, "agent", done=True, source_user_id=world.person.id,
               source_agent_name=world.a, source_mcp_key_id=other_key)
    _assert_closed(_read(client, world, world.key, run, reader, monkeypatch=monkeypatch))


@READERS
def test_a_reused_name_does_not_open_the_old_agents_runs(client, world, monkeypatch, reader):
    """A is deleted, moved off its name, and a new agent of another owner takes
    the name. The old agent's dispatch on T still names A; the new key is not
    the key that sent it."""
    turn = _delegated_turn(world)
    old = _dispatch(client, world, turn)
    _finish(old.id)
    assert db.delete_agent_ownership(world.a)
    assert db.move_deleted_agent_to(world.a, f"{world.a}-archived")
    newcomer = _person("creator", "newcomer")
    db.register_agent_owner(world.a, newcomer.username)
    db.share_agent(world.t, world.other.username, newcomer.username)
    db.add_agent_permission(world.a, world.t, created_by=newcomer.username)
    new_key = _key(world.a, newcomer)
    assert db.get_execution(old.id).source_agent_name == world.a          # the name still matches
    _assert_closed(_read(client, world, new_key, old.id, reader, monkeypatch=monkeypatch))


@READERS
def test_a_run_sent_with_a_replaced_key_is_not_read_back(client, world, monkeypatch, reader):
    """The stated limit, pinned so that changing it is a decision: a recreate,
    a recovery or a regenerate gives the agent a new key, and a run the agent
    dispatched with the old key is no longer read back by id."""
    turn = _delegated_turn(world)
    run = _dispatch(client, world, turn)
    _finish(run.id)
    db.deactivate_agent_mcp_keys(world.a)
    replaced = _key(world.a, world.owner)
    _assert_closed(_read(client, world, replaced, run.id, reader, monkeypatch=monkeypatch))


@READERS
def test_a_run_dispatched_before_a_rename_is_not_read_back(client, world, monkeypatch, reader):
    """The key moves with its agent on a rename; the run's source agent is
    audit-only and keeps the old name. The name compare closes that run: a
    second stated limit, pinned like the replaced key."""
    turn = _delegated_turn(world)
    run = _dispatch(client, world, turn)
    _finish(run.id)
    renamed = f"{world.a}-renamed"
    db.rename_agent(world.a, renamed)
    moved = SimpleNamespace(token=world.key.token, id=world.key.id, agent=renamed)
    assert db.get_execution(run.id).source_agent_name == world.a
    _assert_closed(_read(client, world, moved, run.id, reader, monkeypatch=monkeypatch))


@READERS
def test_while_a_shared_persons_turn_runs_the_rule_opens_nothing(client, world, monkeypatch, reader):
    """The run the agent dispatched in its owner's turn is the agent's own
    dispatch. While a shared person's turn runs on A the key reads as that
    person, and the new rule opens nothing (#4173 keeps its own rule)."""
    owners_turn = _row(world.a, "chat", done=True, source_user_id=world.owner.id)
    run = _dispatch(client, world, owners_turn)
    assert (run.source_user_id, run.source_agent_name, run.source_mcp_key_id) == (
        world.owner.id, world.a, world.key.id)
    _finish(run.id)
    _row(world.a, "chat", source_user_id=world.mate.id)                    # the mate's turn, running
    _assert_closed(_read(client, world, world.key, run.id, reader, monkeypatch=monkeypatch))


def test_a_header_naming_another_persons_finished_turn_changes_nothing(client, world, monkeypatch):
    """The header is no input to this rule: naming the mate's finished turn
    neither opens the mate's run on T (another agent's dispatch) by id nor
    puts it in the list."""
    mates_turn = _row(world.a, "chat", done=True, source_user_id=world.mate.id)
    third = _person("creator", "third")
    d = f"d1844r-{world.tag}"
    db.register_agent_owner(d, third.username)
    db.share_agent(world.t, world.other.username, third.username)
    db.add_agent_permission(d, world.t, created_by=third.username)
    mates_run = _row(world.t, "agent", done=True, source_user_id=world.mate.id, source_agent_name=d)
    for header in (mates_turn, None):
        _assert_closed(get(client, world.key, run_path(world.t, mates_run), turn=header))
        listed = get(client, world.key, f"/api/agents/{world.t}/executions", turn=header).json()
        assert mates_run not in {r["id"] for r in listed}


def test_the_full_view_asks_nothing(world):
    """The full view (no scope) never asks this rule."""
    reach = dep.own_dispatch_reach(
        SimpleNamespace(mcp_scope="agent", agent_name=world.a, mcp_key_id=world.key.id), world.a, None)
    assert reach is None


# ---- the helper: decided before the row, fails closed --------------------------------

def _principal(w, **kw):
    base = dict(id=w.owner.id, username=w.owner.username, role="creator", mcp_scope="agent",
                agent_name=w.a, mcp_key_id=w.key.id, connector_agent=None)
    base.update(kw)
    from models import User
    return User(email=None, **base)


def test_the_reach_is_the_agent_and_its_key(world):
    reach = dep.own_dispatch_reach(_principal(world), world.t, world.owner.id)
    assert (reach.agent, reach.key_id) == (world.a, world.key.id)


@pytest.mark.parametrize("change", [
    {"mcp_scope": "system", "agent_name": None},
    {"mcp_scope": "user", "agent_name": None},
    {"mcp_scope": None, "agent_name": None, "mcp_key_id": None},
    {"mcp_key_id": None},
    {"mcp_key_id": ""},
    {"agent_name": ""},
])
def test_no_agent_key_or_no_key_id_has_no_reach(world, change):
    assert dep.own_dispatch_reach(_principal(world, **change), world.t, world.owner.id) is None


def test_a_key_of_the_targets_owner_has_no_reach(world):
    """A key that the tier rule leaves at the full view gains nothing here."""
    sibling = f"s1844r-{world.tag}"
    db.register_agent_owner(sibling, world.other.username)
    db.add_agent_permission(sibling, world.t, created_by=world.other.username)
    key = _key(sibling, world.other)
    principal = _principal(world, id=world.other.id, username=world.other.username,
                           agent_name=sibling, mcp_key_id=key.id)
    assert dep.own_dispatch_reach(principal, world.t, world.other.id) is None


@pytest.mark.parametrize("seam", ["acting_turn_user_id", "agent_key_is_share_viewer"])
def test_a_lookup_that_fails_opens_nothing(world, monkeypatch, seam):
    def boom(*a, **k):
        raise RuntimeError("unreadable")
    monkeypatch.setattr(dep, seam, boom)
    assert dep.own_dispatch_reach(_principal(world), world.t, world.owner.id) is None


@pytest.mark.parametrize("row", [
    None,
    SimpleNamespace(source_agent_name=None, source_mcp_key_id=None),
    SimpleNamespace(source_agent_name="__a__", source_mcp_key_id=None),
    SimpleNamespace(source_agent_name=None, source_mcp_key_id="__key__"),
    SimpleNamespace(source_agent_name="__a__", source_mcp_key_id="__other__"),
    SimpleNamespace(source_agent_name="__other__", source_mcp_key_id="__key__"),
])
def test_the_row_compare_needs_both_columns(world, row):
    reach = dep.OwnDispatchReach(world.a, world.key.id)
    if row is not None:
        row.source_agent_name = world.a if row.source_agent_name == "__a__" else row.source_agent_name
        row.source_mcp_key_id = world.key.id if row.source_mcp_key_id == "__key__" else row.source_mcp_key_id
    assert dep.row_is_own_agents_dispatch(reach, row) is False
    assert dep.row_is_own_agents_dispatch(None, SimpleNamespace(
        source_agent_name=world.a, source_mcp_key_id=world.key.id)) is False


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


@pytest.mark.parametrize("suffix", ["", "/log"])
def test_a_refused_run_and_a_missing_id_answer_the_same(client, world, suffix):
    """Decided before the row (trinity-enterprise#978): a row the rule refuses
    and an id that does not exist cost the same and answer the same."""
    refused = _row(world.t, "agent", done=True, source_user_id=world.person.id,
                   source_agent_name=world.a, source_mcp_key_id=None)
    answers = []
    for rid in (refused, "no-such-run"):
        with query_count() as queries:
            resp = get(client, world.key, run_path(world.t, rid, suffix))
        answers.append((resp.status_code, resp.json(), len(queries)))
    assert answers[0][:2] == (404, NOT_FOUND)
    assert answers[0] == answers[1]


def _grant_records(caplog):
    return [r for r in caplog.records if "[ent#1844] by-id read" in r.getMessage()]


def test_a_granted_read_is_logged(client, world, caplog):
    """INFO when the answer carries the run's transcript, DEBUG before it has one."""
    turn = _delegated_turn(world)
    run = _dispatch(client, world, turn)
    db.update_execution_status(turn, "success")
    with caplog.at_level(logging.DEBUG, logger=dep.logger.name):
        assert get(client, world.key, run_path(world.t, run.id)).status_code == 200
        _finish(run.id)
        assert get(client, world.key, run_path(world.t, run.id)).status_code == 200
    records = _grant_records(caplog)
    assert [r.levelno for r in records] == [logging.DEBUG, logging.INFO]
    assert all(part in records[1].getMessage() for part in (world.a, world.t, run.id))


# ---- only the by-id readers use it -----------------------------------------------------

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


def test_only_the_by_id_readers_use_it():
    """The running list, `terminate` or a scope helper that started calling it
    would widen what the ruling leaves narrowed: this fails first. The agent's
    run list asks it only for `include_started_by_turn`."""
    readers = {("routers/schedules.py", "get_execution"), ("routers/schedules.py", "get_execution_log"),
               ("routers/chat.py", "stream_execution_log")}
    assert _callers("row_is_own_agents_dispatch") == readers
    assert _callers("own_dispatch_reach") == readers | {
        ("routers/fan_out.py", "get_fan_out_status"), ("routers/schedules.py", "get_agent_executions")}
