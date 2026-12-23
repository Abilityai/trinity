"""An agent's key is rated by whose key it is, on a real database
(trinity-enterprise#1844).

`test_ent1844_agent_key_viewer_tier.py` proves the rule row by row with the
lookups stubbed. This file stubs none of them: real users, real agents and
their recorded owners, real agent keys, real call permissions, the real
`get_current_user` and the real routes, on the unit conftest's SQLite. Only
Docker is pinned (unit tests have none): each agent has a container, and it is
stopped, so every route reaches its tier check and none reaches an agent.

The world is the reported one. An agent is shared with a teammate. The teammate
owns an agent of their own and gives it a permission to call the shared agent.
That agent's key then read everything the shared agent holds: every caller's
chat text, the live activity, the raw log, every run. An admin's agent did the
same on any agent, by its owner's role.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from database import db
from db.write_params import TaskExecutionFields
from db_models import UserCreate
from dependencies import create_access_token
from routers import agents as agents_router
from routers import chat as chat_router
from routers import executions as executions_router
from routers import schedules as schedules_router

pytestmark = pytest.mark.unit

SCHEDULE = {"name": "brief", "cron_expression": "0 9 * * 1", "message": "Weekly brief", "timezone": "UTC"}


@pytest.fixture
def client(monkeypatch):
    stopped = SimpleNamespace(status="stopped", logs=lambda tail: b"line")
    monkeypatch.setattr(chat_router, "get_agent_container", lambda name: stopped)
    monkeypatch.setattr(chat_router, "is_pull_pilot_agent", lambda name: False)
    monkeypatch.setattr(agents_router, "get_agent_container", lambda name: stopped)
    app = FastAPI()
    for router in (executions_router, schedules_router, chat_router, agents_router):
        app.include_router(router.router)
    return TestClient(app)


def _person(role, tag):
    username = f"p1844-{tag}-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(UserCreate(username=username, email=username, role=role, password="x"))
    user = db.get_user_by_username(username)
    return SimpleNamespace(username=username, id=user["id"], token=create_access_token({"sub": username}))


def _agent(tag, owner, *, calls=None):
    """An agent recorded to `owner`, its own key, and a permission to call `calls`."""
    name = f"a1844-{tag}-{uuid.uuid4().hex[:8]}"
    db.register_agent_owner(name, owner.username)
    key = db.create_agent_mcp_api_key(name, owner.username).api_key
    if calls:
        db.add_agent_permission(name, calls, owner.username)
    return SimpleNamespace(name=name, token=key)


def _run(agent, started_by, text):
    """A FINISHED run. A running one would put a shared person's turn on the
    agent's ledger, and every key on that agent would read as that person
    (ent#926), which is not what these tests are about."""
    run_id = db.create_task_execution(
        agent, text, triggered_by="user", fields=TaskExecutionFields(source_user_id=started_by.id)).id
    assert db.update_execution_status(run_id, "success")
    return run_id


@pytest.fixture
def world(monkeypatch):
    owner, mate, admin = _person("creator", "owner"), _person("operator", "mate"), _person("admin", "admin")
    target = _agent("target", owner)
    db.share_agent(target.name, owner.username, mate.username)
    w = SimpleNamespace(
        owner=owner, mate=mate, admin=admin, target=target,
        own=target,                                             # the shared agent's own key
        sibling=_agent("sibling", owner, calls=target.name),    # same owner, may call
        mates=_agent("mates", mate, calls=target.name),         # its owner is only shared on the target
        admins=_agent("admins", admin, calls=target.name),      # its owner is an admin, not the recorded owner
    )
    w.runs = {who: _run(target.name, getattr(w, who), f"{who}'s codeword") for who in ("owner", "mate", "admin")}
    # The roster the fleet lists narrow by is read from Docker; every agent here
    # has a container. Set on the globals of the function the fleet route holds.
    containers = [{"name": a.name} for a in (w.target, w.sibling, w.mates, w.admins)]
    monkeypatch.setitem(executions_router.viewer_own_rows.__globals__, "list_all_agents_fast", lambda: containers)
    return w


def get(client, who, path):
    return client.get(path, headers={"Authorization": f"Bearer {who.token}"})


FULL, RATED_AS_SHARED = ["own", "sibling"], ["mates", "admins"]

#: route -> the answer right after the tier check, on a stopped agent
SHARED_STATE = {"/chat/history": 503, "/activity": 200, "/logs": 200}


@pytest.mark.parametrize("route", SHARED_STATE)
@pytest.mark.parametrize("key", RATED_AS_SHARED)
def test_a_key_whose_owner_does_not_own_the_agent_is_refused_its_shared_state(client, world, key, route):
    resp = get(client, getattr(world, key), f"/api/agents/{world.target.name}{route}")
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["code"] == "owner_tier_path"


@pytest.mark.parametrize("route", SHARED_STATE)
@pytest.mark.parametrize("key", FULL)
def test_the_agents_own_key_and_a_key_of_the_same_owner_still_read_it(client, world, key, route):
    resp = get(client, getattr(world, key), f"/api/agents/{world.target.name}{route}")
    assert resp.status_code == SHARED_STATE[route], resp.text


@pytest.mark.parametrize("key,sees", [
    ("own", {"owner", "mate", "admin"}), ("sibling", {"owner", "mate", "admin"}),
    ("mates", {"mate"}), ("admins", {"admin"}),
])
def test_the_execution_list_holds_the_runs_the_keys_owner_started(client, world, key, sees):
    rows = get(client, getattr(world, key), f"/api/agents/{world.target.name}/executions").json()
    assert {r["id"] for r in rows} == {world.runs[who] for who in sees}
    fleet = get(client, getattr(world, key), "/api/executions").json()
    assert {r["id"] for r in fleet if r["agent_name"] == world.target.name} == {world.runs[who] for who in sees}


@pytest.mark.parametrize("key", RATED_AS_SHARED)
def test_another_persons_run_is_the_uniform_404_and_its_own_is_read(client, world, key):
    base = f"/api/agents/{world.target.name}/executions"
    resp = get(client, getattr(world, key), f"{base}/{world.runs['owner']}")
    assert resp.status_code == 404, "another person's run was read"
    assert resp.json()["detail"] == "Execution not found"
    mine = "mate" if key == "mates" else "admin"
    assert get(client, getattr(world, key), f"{base}/{world.runs[mine]}").status_code == 200


def test_a_key_of_the_same_owner_reads_anyones_run(client, world):
    resp = get(client, world.sibling, f"/api/agents/{world.target.name}/executions/{world.runs['mate']}")
    assert resp.status_code == 200


@pytest.mark.parametrize("key,named", [("own", True), ("sibling", True), ("mates", False), ("admins", False)])
def test_who_created_a_schedule_is_named_only_to_the_full_view(client, world, key, named):
    made = client.post(f"/api/agents/{world.target.name}/schedules", json=SCHEDULE,
                       headers={"Authorization": f"Bearer {world.owner.token}"})
    assert made.status_code == 201, made.text
    row = next(r for r in get(client, getattr(world, key), f"/api/agents/{world.target.name}/schedules").json()
               if r["id"] == made.json()["id"])
    assert row["created_by"] == (world.owner.username if named else None)


def test_without_the_call_permission_the_key_does_not_reach_the_agent_at_all(client, world):
    """The rule sits behind the reach gate (ent#629), which is unchanged."""
    stranger = _agent("stranger", world.mate)
    assert get(client, stranger, f"/api/agents/{world.target.name}/activity").status_code == 404


def test_a_pull_pilot_agent_answers_the_history_with_the_keys_owners_own_conversation_only(
        client, world, monkeypatch):
    """A pull-pilot agent answers `chat/history` from the caller's own chat
    session before the tier is asked. For a key at the share tier that is its
    owner's conversation with the agent: never the owner's, never anyone else's."""
    monkeypatch.setattr(chat_router, "is_pull_pilot_agent", lambda name: True)
    for person, text in ((world.owner, "the owner's codeword"), (world.mate, "the teammate's own words")):
        session = db.get_or_create_chat_session(world.target.name, person.id, person.username)
        db.add_chat_message(session.id, world.target.name, person.id, person.username, "user", text)
    path = f"/api/agents/{world.target.name}/chat/history"
    mates = get(client, world.mates, path)
    assert mates.status_code == 200
    assert [m["content"] for m in mates.json()] == ["the teammate's own words"]
    admins = get(client, world.admins, path)
    assert admins.status_code == 200
    assert admins.json() == [], "the admin has no conversation with the agent"


# ---- a chat session read by id ---------------------------------------------------------

def test_an_admins_agent_does_not_read_another_persons_chat_session_by_id(client, world):
    """The session gate read the admin role an agent's key carries: the session's
    id was all it took."""
    session = db.get_or_create_chat_session(world.target.name, world.mate.id, world.mate.username)
    path = f"/api/agents/{world.target.name}/chat/sessions/{session.id}"
    refused = get(client, world.admins, path)
    assert refused.status_code == 403, "an agent's key read another person's session"
    assert refused.json()["detail"] == "You don't have access to this session"
    for who in (world.mate, world.admin):       # the person it belongs to, and an admin person
        assert get(client, who, path).status_code == 200
