"""An admin's role does not travel with their agents
(abilityai/trinity-enterprise#1857; completes #5377).

A turn an agent dispatches carries the id of the key's owner. When that owner
is an admin, the turn-tier rule read the role and rated the turn at the owner
tier on an agent somebody else owns, so the called agent read its owner's chat
and runs and answered with them. A row sent with an AGENT's key now counts only
the agent's RECORDED owner. The key decides (`source_mcp_key_id`), never the
name column: the caller can leave the name out, and event deliveries and a
person's reminder carry a name no agent's key sent.

Real users, agents, keys, permissions, the real `get_current_user`, the real
routes and the real `turn_actor` on the unit conftest's database. Doubles: the
capacity manager, Docker and the hop to the container.
"""
from __future__ import annotations

import ast
import asyncio
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select

import utils.admin_identity as admin_identity
from database import db
from db.engine import get_engine
from db.tables import schedule_executions as SE
from db.write_params import TaskExecutionFields
from db_models import McpApiKeyCreate, UserCreate
from dependencies import create_access_token, get_current_user
from routers import a2a as a2a_router
from routers import agent_brain_orb as orb_router
from routers import chat as chat_router
from routers import fan_out as fan_out_router
from routers import loops as loops_router
from routers import schedules as schedules_router
from routers import voip as voip_router
from services import agent_run_state, brain_orb_postprocess, caller_wake_service, skill_gate_service
from services import chat_execution_service as CE
from services import dispatch_admission_service as DA
from services import event_dispatch_service as ED
from services import fan_out_service as FO
from services import loop_service as LS
from services import turn_tier_service as T
from shared_sessions import service as rooms

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
OWNER = (T.OWNER, None, None)


def _person(role, tag):
    name = f"p1857-{tag}-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(UserCreate(username=name, email=name, role=role, password="x"))
    return SimpleNamespace(username=name, email=name, id=db.get_user_by_username(name)["id"],
                           token=create_access_token({"sub": name}))


def _agent(tag, owner):
    name = f"a1857-{tag}-{uuid.uuid4().hex[:8]}"
    db.register_agent_owner(name, owner.username)
    key = db.create_agent_mcp_api_key(name, owner.username)
    return SimpleNamespace(name=name, token=key.api_key, key_id=key.id, owner=owner)


@pytest.fixture(autouse=True)
def _no_providers():
    saved = T._person_tier_provider, T._seat_reach_provider
    T.clear_person_tier_providers()
    yield
    T._person_tier_provider, T._seat_reach_provider = saved


@pytest.fixture
def client(monkeypatch):
    capacity = SimpleNamespace(acquire=AsyncMock(
        return_value=SimpleNamespace(state="admitted", queue_position=None)))
    monkeypatch.setattr(DA, "get_capacity_manager", lambda: capacity)
    monkeypatch.setattr(DA, "dispatch_breaker_active", lambda _n: False)
    monkeypatch.setattr(CE, "_dispatch_async", AsyncMock(return_value={"status": "accepted"}))
    monkeypatch.setattr(CE, "_dispatch_sync", AsyncMock(return_value={"status": "success"}))
    monkeypatch.setattr(chat_router, "get_agent_container", lambda _n: SimpleNamespace(status="running"))
    monkeypatch.setattr(agent_run_state, "stopped_refusal", lambda _n: None)
    monkeypatch.setattr(LS, "_spawn", lambda coro: coro.close())
    app = FastAPI()

    @app.get("/whoami")
    def whoami(user=Depends(get_current_user)):
        app.state.principal = user
        return {}

    for router in (chat_router.router, schedules_router.router, fan_out_router.router,
                   loops_router.agent_router):
        app.include_router(router)
    return TestClient(app)


@pytest.fixture
def w():
    """`target` and `target2` belong to a creator, `hub` to an admin, `peer` to
    another creator. `hub` and `peer` may call `target`; `target` may call
    `target2`; `hub` may call `own`, which the admin owns."""
    admin, creator, other = _person("admin", "admin"), _person("creator", "creator"), _person("creator", "other")
    target, target2 = _agent("target", creator), _agent("target2", creator)
    hub, own, peer = _agent("hub", admin), _agent("own", admin), _agent("peer", other)
    db.share_agent(target.name, creator.username, other.username)
    for caller, callee in ((hub, target), (peer, target), (hub, own), (target, target2)):
        db.add_agent_permission(caller.name, callee.name, created_by=admin.username)
    return SimpleNamespace(admin=admin, creator=creator, other=other, target=target, target2=target2,
                           hub=hub, own=own, peer=peer)


def _headers(token, *, source=None, turn=None):
    headers = {"Authorization": f"Bearer {token}"}
    if source:
        headers.update({"X-Source-Agent": source, "X-Via-MCP": "true"})
    if turn:
        headers["X-Trinity-Execution-Id"] = turn
    return headers


def _row_for(agent, message):
    with get_engine().connect() as conn:
        found = conn.execute(select(SE.c.id).where(
            SE.c.agent_name == agent, SE.c.message.contains(message))).scalars().first()
    return db.get_execution(found) if found else None


def _task(client, token, agent, **headers):
    """`/task` as the caller sends it; the stored row."""
    message = "m" + uuid.uuid4().hex
    resp = client.post(f"/api/agents/{agent}/task", json={"message": message, "async_mode": True},
                       headers=_headers(token, **headers))
    assert resp.status_code == 200, resp.text
    row = _row_for(agent, message)
    assert row is not None
    return row


def _rate(row):
    return T.turn_actor(db, row.agent_name, row.id)


def _row(agent, trigger="agent", **fields):
    return db.create_task_execution(agent, "work", trigger, TaskExecutionFields(**fields))


def _handoff(w, caller=None, *, person=None):
    """A running turn on `target` that `caller` handed over."""
    caller = caller or w.hub
    return _row(w.target.name, source_user_id=(person or caller.owner).id,
                source_agent_name=caller.name, source_mcp_key_id=caller.key_id)


def _principal(client, token, turn=None):
    """The principal the real auth entry point builds for this key."""
    assert client.get("/whoami", headers=_headers(token, turn=turn)).status_code == 200
    return client.app.state.principal


def _shared(person):
    return (T.SHARE, T.PERSON, person.id)


# --- a turn an agent hands over ---------------------------------------------------

@pytest.mark.parametrize("named", [True, False], ids=["source-agent-header", "no-header"])
@pytest.mark.parametrize("caller", ["hub", "peer"], ids=["an-admins-agent", "another-creators-agent"])
def test_a_call_to_another_owners_agent_is_share(client, w, caller, named):
    agent = getattr(w, caller)
    row = _task(client, agent.token, w.target.name, source=agent.name if named else None)
    assert row.source_agent_name == (agent.name if named else None)
    assert _rate(row) == _shared(agent.owner)


@pytest.mark.parametrize("named", [True, False], ids=["source-agent-header", "no-header"])
def test_the_called_agents_own_task_inside_that_turn_is_share(client, w, named):
    first = _task(client, w.hub.token, w.target.name, source=w.hub.name)
    second = _task(client, w.target.token, w.target.name,
                   source=w.target.name if named else None, turn=first.id)
    assert second.source_mcp_key_id == w.target.key_id
    assert _rate(second) == _shared(w.admin)


def test_an_admin_person_who_goes_through_their_own_agent_gets_share_there(client, w):
    turn = _row(w.hub.name, "chat", source_user_id=w.admin.id)
    assert _rate(turn) == OWNER
    assert _rate(_task(client, w.hub.token, w.target.name, source=w.hub.name, turn=turn.id)) == _shared(w.admin)


@pytest.mark.parametrize("caller", ["hub", "peer"], ids=["an-admins-agent", "another-creators-agent"])
def test_the_next_agent_of_the_same_owner_works_for_an_admins_chain_as_for_anyones(client, w, caller):
    """X -> T -> T2, T and T2 with one owner. Whoever owns X cannot open T2, so
    T2 does T's work at its own tier. An admin's role opens every agent; read
    here it would leave the admin's chain BELOW a stranger's."""
    agent = getattr(w, caller)
    first = _task(client, agent.token, w.target.name, source=agent.name)
    second = _task(client, w.target.token, w.target2.name, source=w.target.name, turn=first.id)
    assert _rate(second) == (T.OWNER, T.DELEGATED, agent.owner.id)


def test_an_admin_the_next_agent_is_shared_with_is_a_shared_person_there(client, w):
    db.share_agent(w.target2.name, w.creator.username, w.admin.username)
    first = _task(client, w.hub.token, w.target.name, source=w.hub.name)
    second = _task(client, w.target.token, w.target2.name, source=w.target.name, turn=first.id)
    assert _rate(second) == _shared(w.admin)


def test_a_fan_out_is_share(client, w, monkeypatch):
    monkeypatch.setattr(FO, "get_task_execution_service", lambda: SimpleNamespace(
        execute_task=AsyncMock(return_value=SimpleNamespace(status="success", error_code=None))))
    monkeypatch.setattr(FO, "wait_for_fan_out_batch", AsyncMock(return_value=None))
    resp = client.post(f"/api/agents/{w.target.name}/fan-out", headers=_headers(w.hub.token),
                       json={"tasks": [{"id": "x", "message": "one"}]})
    assert resp.status_code == 200, resp.text
    legs = db.get_fan_out_executions(w.target.name, resp.json()["fan_out_id"])
    assert [_rate(db.get_execution(leg["id"])) for leg in legs] == [_shared(w.admin)]


def _loop_run(client, token, agent):
    """The row of the first run of a loop this key starts."""
    message = "loop" + uuid.uuid4().hex
    resp = client.post(f"/api/agents/{agent}/loops", json={"message": message, "max_runs": 1},
                       headers=_headers(token))
    assert resp.status_code == 202, resp.text
    return _row_for(agent, message)


def test_a_loop_is_share(client, w):
    assert _rate(_loop_run(client, w.hub.token, w.target.name)) == _shared(w.admin)


def test_a_loop_an_admin_started_keeps_owner_after_their_key_is_revoked(client, w):
    key = db.create_mcp_api_key(w.admin.username, McpApiKeyCreate(name="mine"))
    run = _loop_run(client, key.api_key, w.target.name)
    db.revoke_mcp_api_key(key.id, w.admin.username)
    assert _rate(run) == OWNER


def test_an_a2a_call_is_share(client, w):
    run = a2a_router._mint_a2a_execution(w.target.name, "hi", _principal(client, w.hub.token), model="m")
    assert _rate(db.get_execution(run)) == _shared(w.admin)


# --- the person behind an admin's agent (the clamp) --------------------------------

def test_a_person_who_comes_through_an_admins_agent_is_share(w):
    """Changed on purpose: the clamp used to read "owner or admin"."""
    guest = _person("operator", "guest")
    assert _rate(_handoff(w, person=guest)) == _shared(guest)


def test_a_person_who_comes_through_the_owners_agent_stays_delegated(w):
    guest = _person("operator", "guest")
    row = _row(w.target2.name, source_user_id=guest.id, source_agent_name=w.target.name,
               source_mcp_key_id=w.target.key_id)
    assert _rate(row) == (T.OWNER, T.DELEGATED, guest.id)


# --- what the called agent's own key reads in that turn ------------------------------

def test_the_called_agents_key_reads_only_that_persons_rows(client, w):
    others = _row(w.target.name, "chat", source_user_id=w.other.id)
    db.update_execution_status(others.id, "success")
    # Sent from that person's own chat with the calling agent: they alone read the answer.
    asked_in = _row(w.hub.name, "chat", source_user_id=w.hub.owner.id)
    turn = _task(client, w.hub.token, w.target.name, source=w.hub.name, turn=asked_in.id)
    headers = _headers(w.target.token, turn=turn.id)
    listed = client.get(f"/api/agents/{w.target.name}/executions", headers=headers)
    assert listed.status_code == 200, listed.text
    assert {r["id"] for r in listed.json()} == {turn.id}
    assert client.get(f"/api/agents/{w.target.name}/chat/history", headers=headers).status_code == 403


# --- the key behind the row -----------------------------------------------------------

def test_a_key_deleted_since_still_counts_as_an_agents(w):
    row = _handoff(w)
    db.delete_mcp_api_key(w.hub.key_id, w.admin.username)
    assert _rate(row) == _shared(w.admin)


def test_an_unreadable_key_counts_as_an_agents(w, monkeypatch):
    key = db.create_mcp_api_key(w.admin.username, McpApiKeyCreate(name="mine"))
    row = _row(w.target.name, "mcp", source_user_id=w.admin.id, source_mcp_key_id=key.id)
    assert _rate(row) == OWNER

    def boom(_key_id):
        raise RuntimeError("db down")
    monkeypatch.setattr(db, "get_mcp_key_scope", boom)
    assert _rate(row) == _shared(w.admin)


def test_an_admins_own_key_keeps_owner_after_it_is_revoked(client, w):
    """A run or a loop outlives the key that started it."""
    key = db.create_mcp_api_key(w.admin.username, McpApiKeyCreate(name="mine"))
    row = _task(client, key.api_key, w.target.name)
    assert _rate(row) == OWNER
    db.revoke_mcp_api_key(key.id, w.admin.username)
    assert _rate(row) == OWNER


def test_a_sign_in_is_not_an_agents_key(w):
    row = _row(w.target.name, "mcp", source_user_id=w.admin.id, source_mcp_key_id="signin:" + "a" * 32)
    assert _rate(row) == OWNER


def test_an_agent_with_no_owner_record_gives_an_agents_call_nothing(w):
    name = f"a1857-ownerless-{uuid.uuid4().hex[:8]}"
    row = _row(name, source_user_id=w.admin.id, source_agent_name=w.hub.name, source_mcp_key_id=w.hub.key_id)
    assert _rate(row) == _shared(w.admin)


# --- what does not change -------------------------------------------------------------

def test_an_admin_person_is_owner(client, w):
    key = db.create_mcp_api_key(w.admin.username, McpApiKeyCreate(name="mine"))
    assert _rate(_task(client, w.admin.token, w.target.name)) == OWNER
    assert _rate(_task(client, key.api_key, w.target.name)) == OWNER


def test_the_agents_own_task_in_an_admins_direct_turn_is_owner(client, w):
    turn = _row(w.target.name, "chat", source_user_id=w.admin.id)
    assert _rate(_task(client, w.target.token, w.target.name, source=w.target.name, turn=turn.id)) == OWNER


def test_an_admins_agent_on_an_agent_the_admin_owns_is_owner(client, w):
    assert _rate(_task(client, w.hub.token, w.own.name, source=w.hub.name)) == OWNER


def test_the_system_agent_is_owner(client, w):
    if db.get_agent_owner("trinity-system") is None:
        db.register_agent_owner("trinity-system", w.admin.username, is_system=True)
    key = db.create_agent_mcp_api_key("trinity-system", w.admin.username, scope="system")
    assert _rate(_task(client, key.api_key, w.target.name)) == OWNER


def test_an_ops_key_starts_no_turn(client, w):
    for scope in ("ops", "ops_write"):
        key = db.create_mcp_api_key(w.admin.username, McpApiKeyCreate(name=scope, scope=scope))
        resp = client.post(f"/api/agents/{w.target.name}/task", json={"message": "hi"},
                           headers=_headers(key.api_key))
        assert resp.status_code == 403, resp.text


def test_an_event_delivery_is_owner(client, w, monkeypatch):
    """The platform delivers it as the admin, under the emitter's name."""
    monkeypatch.setattr(admin_identity, "admin_username", lambda: w.admin.username)
    row = _task(client, ED._get_internal_token(w.peer.name, 1), w.target.name, source=w.peer.name)
    assert row.source_agent_name == w.peer.name
    assert _rate(row) == OWNER


def test_a_reminder_an_admin_person_set_is_owner(w):
    """The scheduler fills in the agent's own name; no agent's key sent it."""
    assert _rate(_row(w.target.name, "reminder", source_user_id=w.admin.id,
                      source_agent_name=w.target.name)) == OWNER


# --- a seated admin -------------------------------------------------------------------

def _seat(person, agent):
    T.register_seat_reach_provider(lambda _db, uid, name: uid == person.id and name == agent)


def test_an_admin_seated_on_the_target_has_their_seat_through_their_agent(client, w):
    _seat(w.admin, w.target.name)
    row = _task(client, w.hub.token, w.target.name, source=w.hub.name)
    assert _rate(row) == (T.OWNER, T.SEAT, w.admin.id)


# --- turns that follow a handed-off one ------------------------------------------------

def test_a_wake_with_no_link_does_not_give_the_role_back(w):
    """`target`, acting for the admin's agent, called `target2`; the ending wakes
    `target`. The wake used to be rated without the key and carried the admin."""
    callee = _row(w.target2.name, source_user_id=w.admin.id, source_agent_name=w.target.name,
                  source_mcp_key_id=w.target.key_id)
    assert caller_wake_service._standing_person(w.target.name, callee) is None


def test_a_wake_for_an_admins_own_run_still_carries_them(w):
    key = db.create_mcp_api_key(w.admin.username, McpApiKeyCreate(name="mine"))
    callee = _row(w.target2.name, source_user_id=w.admin.id, source_mcp_key_id=key.id)
    assert caller_wake_service._standing_person(w.target.name, callee) == w.admin.id


@pytest.mark.parametrize("admin_owns_emitter", [False, True])
def test_a_wake_after_an_event_delivery_carries_nobody(client, w, monkeypatch, admin_owns_emitter):
    """The platform delivers an event as its own admin: a carrier, not the person
    behind the run. The emitter is woken for nobody, also on an agent they own."""
    monkeypatch.setattr(admin_identity, "admin_username", lambda: w.admin.username)
    emitter = w.hub if admin_owns_emitter else w.peer
    row = _task(client, ED._get_internal_token(emitter.name, 1), w.target.name, source=emitter.name)
    assert (row.source_user_id, row.source_agent_name) == (w.admin.id, emitter.name)
    assert row.source_mcp_key_id is None and row.continues_execution_id is None
    assert caller_wake_service._standing_person(emitter.name, row) is None


def test_a_wake_for_the_platform_admins_own_key_still_carries_them(w, monkeypatch):
    """The key says a person sent it, so it is not an event delivery."""
    monkeypatch.setattr(admin_identity, "admin_username", lambda: w.admin.username)
    key = db.create_mcp_api_key(w.admin.username, McpApiKeyCreate(name="mine"))
    callee = _row(w.target2.name, source_user_id=w.admin.id, source_agent_name=w.hub.name,
                  source_mcp_key_id=key.id)
    assert caller_wake_service._standing_person(w.hub.name, callee) == w.admin.id


def test_a_wake_for_an_unreadable_platform_admin_carries_nobody(w, monkeypatch):
    def _broken():
        raise RuntimeError("unreadable")
    monkeypatch.setattr(admin_identity, "admin_username", _broken)
    callee = _row(w.target2.name, source_user_id=w.admin.id, source_agent_name=w.hub.name)
    assert caller_wake_service._standing_person(w.hub.name, callee) is None


def test_an_ask_from_a_handed_off_turn_is_not_the_admins_own(w):
    """The admin's yes starts a run as the admin; it does not lift this turn."""
    turn = _handoff(w)
    assert T.is_own_turn(db, w.target.name, turn.id, w.admin.id) is False


def test_a_held_request_is_predicted_as_its_replay_is_rated(w):
    frozen = skill_gate_service.frozen_dispatch(
        triggered_by="agent", source_user_id=w.admin.id, source_agent_name=w.hub.name,
        source_mcp_key_id=w.hub.key_id)
    predicted = T.turn_actor(db, w.target.name, execution=skill_gate_service._replay_actor(
        {"request_id": "r", "agent_name": w.target.name}, frozen))
    assert predicted == _rate(_handoff(w)) == _shared(w.admin)


# --- a schedule on another owner's agent ------------------------------------------------

def test_an_admins_agent_holding_the_capability_cannot_schedule_there(client, w):
    db.grant_agent_capability(w.hub.name, "schedules.manage", w.admin.username)
    resp = client.post(f"/api/agents/{w.target.name}/schedules", headers=_headers(w.hub.token),
                       json={"name": "n", "cron_expression": "0 9 * * *", "message": "m"})
    assert resp.status_code in (403, 404), resp.text
    assert db.list_agent_schedules(w.target.name) == []


# --- rooms and phone calls ----------------------------------------------------------------

@pytest.fixture
def post(client, monkeypatch):
    """A post in a room with `agent`, by this key: the row the real wake makes."""
    import services.task_execution_service as TES
    sent = {}

    async def execute_task(**kwargs):
        sent.update(kwargs)
        return SimpleNamespace(status="success", response="ok", error=None, execution_id=None, session_id=None)

    async def quiet(*_a, **_k):
        return {}

    monkeypatch.setattr(TES, "get_task_execution_service", lambda: SimpleNamespace(execute_task=execute_task))
    monkeypatch.setattr(rooms.db, "get_participant",
                        lambda *a, **k: {"last_read_seq": 0, "cached_session_id": "s1"})
    monkeypatch.setattr(rooms.db, "get_room",
                        lambda *a, **k: {"id": "room-1", "name": "Room", "status": "open", "topic": None})
    monkeypatch.setattr(rooms.db, "get_messages", lambda *a, **k: [
        {"seq": 1, "sender_kind": "user", "sender_identity": "x", "content": "hi", "kind": "message"}])
    monkeypatch.setattr(rooms.db, "list_participants", lambda _room: [])
    monkeypatch.setattr(rooms.db, "advance_read_cursor", lambda *a, **k: None)
    for name in ("_mark_agent_working", "_clear_agent_working", "_broadcast", "_post_system"):
        monkeypatch.setattr(rooms, name, lambda *a, **k: None)
    monkeypatch.setattr(rooms, "post_message", quiet)

    def _post(agent, token, *, turn=None):
        sent.clear()
        asyncio.run(rooms._wake_agent(_principal(client, token, turn), "room-1", agent, 0))
        assert sent, "the post woke nobody"
        return _row(agent, sent["triggered_by"], **{k: sent.get(k) for k in (
            "source_user_id", "source_user_email", "source_channel", "source_agent_name", "source_mcp_key_id")})
    return _post


def test_an_admins_agents_post_wakes_the_agent_for_nobody(post, w):
    row = post(w.target.name, w.hub.token)
    assert (row.source_user_id, row.source_user_email) == (None, None)
    assert _rate(row) == (T.SHARE, T.PERSON, None)


def test_the_called_agents_own_post_in_that_turn_wakes_the_next_for_nobody(post, w):
    row = post(w.target2.name, w.target.token, turn=_handoff(w).id)
    assert _rate(row) == (T.SHARE, T.PERSON, None)


def test_a_seated_admins_agents_post_does_not_become_the_admins_own_turn(post, w):
    """The room row carries no key, so naming the admin would rate it by the
    role: the full view, wider than the seat (whose reads stay narrowed)."""
    _seat(w.admin, w.target.name)
    assert _rate(post(w.target.name, w.hub.token)) == (T.SHARE, T.PERSON, None)


def test_other_room_posts_name_the_person_they_did(post, w):
    assert _rate(post(w.own.name, w.hub.token)) == OWNER
    assert _rate(post(w.target.name, w.admin.token)) == OWNER
    assert _rate(post(w.target.name, w.peer.token)) == _shared(w.other)


@pytest.fixture
def room(client, monkeypatch):
    """A room with these agents and the real chain: `post_message`, the wake, the
    reply posted back and the next wake. Only the room's tables and the runner are
    stand-ins. Returns the row of every turn, in order."""
    import services.task_execution_service as TES
    from shared_sessions.router import WorkspacePrincipal
    replies, rows, messages, seated = {}, [], [], []

    async def execute_task(**kwargs):
        agent = kwargs["agent_name"]
        rows.append(_row(agent, kwargs["triggered_by"], **{k: kwargs.get(k) for k in (
            "source_user_id", "source_user_email", "source_channel", "source_agent_name",
            "source_mcp_key_id")}))
        said = replies.get(agent, [])
        return SimpleNamespace(status="success", response=said.pop(0) if said else "done", error=None,
                               execution_id=None, session_id=None)

    def append(message_id, room_id, kind, identity, content, *_a, **_k):
        messages.append({"seq": len(messages) + 1, "sender_kind": kind, "sender_identity": identity,
                         "content": content, "kind": "message"})
        return len(messages)

    open_room = {"id": "room-1", "name": "Room", "status": "open", "topic": None}
    monkeypatch.setattr(TES, "get_task_execution_service", lambda: SimpleNamespace(execute_task=execute_task))
    monkeypatch.setattr(rooms.db, "get_room", lambda *a, **k: dict(open_room))
    monkeypatch.setattr(rooms.db, "get_participant",
                        lambda *a, **k: {"last_read_seq": 0, "cached_session_id": "s1"})
    monkeypatch.setattr(rooms.db, "get_messages", lambda *a, **k: list(messages))
    monkeypatch.setattr(rooms.db, "gate_held_seqs", lambda *a, **k: set())
    monkeypatch.setattr(rooms.db, "list_participants", lambda _room: [
        {"kind": "agent", "identity": a, "role": "member", "left_at": None} for a in seated])
    monkeypatch.setattr(rooms.db, "append_message", append)
    monkeypatch.setattr(rooms.db, "advance_read_cursor", lambda *a, **k: None)
    monkeypatch.setattr(rooms, "_require_membership", lambda *a, **k: dict(open_room))
    monkeypatch.setattr(rooms, "_can_still_reach", lambda *a, **k: True)
    monkeypatch.setattr(rooms, "_apply_wake_cap", lambda _r, _k, _i, targets: targets)
    monkeypatch.setattr(rooms, "_budget_exceeded_reason", lambda _room: None)
    monkeypatch.setattr(rooms, "_with_seated_mentions", lambda _u, _c, _p, _s, tagger, tagged: (tagger, tagged))
    monkeypatch.setattr(rooms, "_deliver_tags", lambda *a, **k: [])
    for name in ("_enforce_budgets", "_join_mentioned_newcomers", "_mark_agent_working",
                 "_clear_agent_working", "_broadcast", "_post_system"):
        monkeypatch.setattr(rooms, name, lambda *a, **k: None)

    def _run(speaker, first, said, *, engine=False):
        """`speaker` names `first`; `said` maps an agent to the agents its replies name."""
        rows.clear(), messages.clear(), replies.clear()
        seated[:] = sorted({first, *said, *(n for names in said.values() for n in names)})
        replies.update({a: [f"@{n} please look" for n in names] for a, names in said.items()})
        if isinstance(speaker, str):
            speaker = _principal(client, speaker)
        if engine:
            asyncio.run(rooms.post_message(speaker, "room-1", f"@{first} go",
                                           _sender_override=("agent", "someone-else")))
        else:
            asyncio.run(rooms.post_message(speaker, "room-1", f"@{first} go"))
        return list(rows)

    def _again(said):
        """The same room, ready for another act; returns the live row list."""
        rows.clear()
        replies.update({a: [f"@{n} please look" for n in names] for a, names in said.items()})
        return rows

    _run.again = _again
    _run.workspace = lambda person: WorkspacePrincipal(email=person.email, is_platform=True)
    return _run


def _names_nobody(row):
    return (row.source_user_id, row.source_user_email) == (None, None) and _rate(row) == (T.SHARE, T.PERSON, None)


def test_an_agents_reply_in_an_admins_room_wakes_the_next_for_nobody(room, w):
    first, second = room(w.admin.token, w.hub.name, {w.hub.name: [w.target.name]})
    assert (first.agent_name, _rate(first)) == (w.hub.name, OWNER)
    assert second.agent_name == w.target.name and _names_nobody(second)


def test_an_admins_own_post_that_names_the_agent_is_theirs(room, w):
    (row,) = room(w.admin.token, w.target.name, {})
    assert row.source_user_id == w.admin.id and _rate(row) == OWNER


def test_every_later_reply_of_the_chain_is_asked_again(room, w):
    """The admin names the target (theirs); its reply names another agent of the
    same owner, whose reply names the target. Neither of those is the admin's."""
    first, second, third = room(w.admin.token, w.target.name, {
        w.target.name: [w.target2.name], w.target2.name: [w.target.name]})
    assert _rate(first) == OWNER
    assert _names_nobody(second) and _names_nobody(third)


def test_an_agents_reply_to_an_agent_the_admin_owns_stays_theirs(room, w):
    _, own, = room(w.admin.token, w.hub.name, {w.hub.name: [w.own.name]})
    assert own.source_user_id == w.admin.id and _rate(own) == OWNER


def test_an_agents_reply_for_a_person_who_is_no_admin_names_them(room, w):
    _, row = room(w.other.token, w.peer.name, {w.peer.name: [w.target.name]})
    assert row.source_user_id == w.other.id and _rate(row) == _shared(w.other)


def test_an_agents_reply_for_an_admin_in_the_workspace_names_nobody(room, w):
    """The row carries an email and no id; the rating reads it as the account."""
    first, second = room(room.workspace(w.admin), w.hub.name, {w.hub.name: [w.target.name]})
    assert first.source_user_email == w.admin.email and _rate(first) == OWNER
    assert _names_nobody(second)


def test_an_agents_reply_for_others_in_the_workspace_keeps_their_email(room, w):
    _, row = room(room.workspace(w.other), w.peer.name, {w.peer.name: [w.target.name]})
    assert row.source_user_email == w.other.email and _rate(row) == _shared(w.other)
    _, own = room(room.workspace(w.admin), w.hub.name, {w.hub.name: [w.own.name]})
    assert own.source_user_email == w.admin.email and _rate(own) == OWNER


def test_a_reply_of_a_turn_the_engine_started_does_not_lend_the_answerers_role(room, w):
    """An admin seated in the room ended the agent's ask: the engine's turn
    carries their email, and the reply it posts names the next agent."""
    waker = rooms.Waker(kind="ask", identity=w.hub.name, email=w.admin.email)
    (row,) = room(waker, w.target.name, {}, engine=True)
    assert _names_nobody(row)


def test_a_seated_admins_room_chain_does_not_become_the_full_view(room, w):
    """The same answer as for a post with the agent's key: the row would be rated
    by the role, wider than the seat."""
    _seat(w.admin, w.target.name)
    _, row = room(w.admin.token, w.hub.name, {w.hub.name: [w.target.name]})
    assert _names_nobody(row)


def test_an_admins_continue_is_their_own_act(room, client, w, monkeypatch):
    """A person presses Continue and wakes the named agents themselves; what
    those agents' replies then name is asked again."""
    room(w.admin.token, w.target.name, {w.target.name: [w.target2.name]})   # the room and its agents
    rows = room.again({w.target.name: [w.target2.name]})
    for name, answer in {"_is_room_person": True, "_present_next": [w.target.name]}.items():
        monkeypatch.setattr(rooms, name, lambda *a, _answer=answer, **k: _answer)
    monkeypatch.setattr(rooms.db, "latest_pause", lambda _room: {"seq": 1})
    monkeypatch.setattr(rooms.db, "offer_stands", lambda *a: True)
    monkeypatch.setattr(rooms.db, "append_continue_receipt", lambda *a: 9)
    asyncio.run(rooms.continue_chain(_principal(client, w.admin.token), "room-1", 1))
    first, second = rows
    assert first.source_user_id == w.admin.id and _rate(first) == OWNER
    assert _names_nobody(second)


def test_an_account_that_cannot_be_read_names_nobody_after_a_reply(room, w, monkeypatch):
    def _broken(*_a):
        raise RuntimeError("unreadable")
    monkeypatch.setattr(T, "admin_role_would_lift", _broken, raising=False)
    _, row = room(w.admin.token, w.hub.name, {w.hub.name: [w.target.name]})
    assert _names_nobody(row)


def _place_call(monkeypatch, principal, agent):
    from models import VoipCallRequest
    placed = AsyncMock(return_value={"call_id": "c", "status": "ringing", "to_number": "+14155550100"})
    monkeypatch.setattr(voip_router, "_require_enabled", lambda: None)
    monkeypatch.setattr(voip_router, "assert_tool_allowed", lambda *a, **k: None)
    monkeypatch.setattr(voip_router.voip_service, "place_outbound_call", placed)
    monkeypatch.setattr(voip_router.platform_audit_service, "log", AsyncMock())
    try:
        asyncio.run(voip_router.place_voip_call(
            VoipCallRequest(to_number="+14155550100"), agent, current_user=principal, idempotency_key=None))
    except HTTPException as refused:
        return refused, placed
    return None, placed


def test_a_phone_call_from_a_handed_off_turn_is_refused(client, w, monkeypatch):
    principal = _principal(client, w.target.token, _handoff(w).id)
    refused, placed = _place_call(monkeypatch, principal, w.target.name)
    assert refused is not None and refused.status_code == 403
    assert refused.detail["reason"] == "call_not_available_in_this_turn"
    placed.assert_not_awaited()


def test_a_phone_call_in_an_admins_direct_turn_is_placed(client, w, monkeypatch):
    turn = _row(w.target.name, "chat", source_user_id=w.admin.id)
    refused, placed = _place_call(monkeypatch, _principal(client, w.target.token, turn.id), w.target.name)
    assert refused is None
    placed.assert_awaited_once()


# --- post-processing of a voice transcript ---------------------------------------------------

@pytest.fixture
def transcript(client, monkeypatch):
    """Post a transcript action with a key and return the run it starts. Both
    actions, through the real route handlers and the real row writer."""
    monkeypatch.setattr(orb_router, "_require_write_enabled", lambda: None)
    monkeypatch.setattr(orb_router.rate_limiter, "enforce", lambda *a, **k: None)
    monkeypatch.setattr(orb_router, "_require_running_agent", AsyncMock())
    monkeypatch.setattr(orb_router, "_safe_audit", AsyncMock())
    monkeypatch.setattr(orb_router, "_agent_request", AsyncMock(return_value=SimpleNamespace(
        status_code=200, headers={}, content=b'{"ok": true, "saved": true, "path": "Brain/x.md"}')))
    monkeypatch.setattr(brain_orb_postprocess, "read_postprocess_config",
                        AsyncMock(return_value={"enabled": True, "prompt": "Extract decisions."}))
    monkeypatch.setattr(brain_orb_postprocess, "_spawn_bg", lambda coro: coro.close())
    client.app.include_router(orb_router.router)

    def run(action, token, agent, turn=None):
        body = {"process_transcript": {"action": action, "path": "Brain/x.md"},
                "capture_transcript": {"action": action, "process": True,
                                       "events": [{"event": "user_turn", "text": "hi"}]}}[action]
        answer = client.post(f"/api/agents/{agent}/brain-orb/action", json=body,
                             headers=_headers(token, turn=turn))
        assert answer.status_code == 200, answer.text
        out = answer.json()
        return db.get_execution(out.get("execution_id") or out["postprocess"]["execution_id"])
    return run


@pytest.mark.parametrize("action", ["process_transcript", "capture_transcript"])
@pytest.mark.parametrize("caller", ["hub", "peer"], ids=["an-admins-agent", "another-creators-agent"])
def test_a_transcript_run_from_a_delegated_turn_is_the_persons(client, w, transcript, caller, action):
    """`target` hands the chain on to `target2`, which works at its owner's level
    and may post a transcript. The run it starts names the person at the head of
    the chain: an admin there is rated as anyone else."""
    head = getattr(w, caller)
    turn = _row(w.target2.name, source_user_id=head.owner.id, source_agent_name=w.target.name,
                source_mcp_key_id=w.target.key_id)
    assert _rate(turn) == (T.OWNER, T.DELEGATED, head.owner.id)
    row = transcript(action, w.target2.token, w.target2.name, turn.id)
    assert row.source_user_id == head.owner.id
    assert _rate(row) == _shared(head.owner)


@pytest.mark.parametrize("action", ["process_transcript", "capture_transcript"])
def test_a_transcript_run_an_admin_starts_is_owner(w, transcript, action):
    assert _rate(transcript(action, w.admin.token, w.target2.name)) == OWNER


# --- a row that names a person also names the key -------------------------------------------
#
# A row with an admin's id and no key keeps the role. That is right for a person
# and silently wrong for an agent, so every call that hands on a person without
# the key is listed here with its reason.

#: Not a row being written: a read filter, a rating stand-in, an activity, a payload.
NOT_A_ROW = {
    "src/backend/database.py::get_schedule_executions": "read filter",
    "src/backend/database.py::get_agent_executions_summary": "read filter",
    "src/backend/database.py::get_fan_out_executions": "read filter",
    "src/backend/routers/schedules.py::get_schedule_executions": "read filter",
    "src/backend/routers/schedules.py::get_agent_executions": "read filter",
    "src/backend/routers/fan_out.py::get_fan_out_status": "a read's answer",
    "src/backend/services/capacity_manager.py::acquire": "queue item; the row exists already",
    "src/backend/services/capacity_manager.py::_mem_enqueue": "queue item; the row exists already",
    "src/backend/services/dispatch_admission_service.py::admit_chat_request": "queue item; the row exists already",
    "src/backend/services/chat_execution_service.py::run_async_task": "runs a row that exists already",
    "src/backend/services/pull_coordination_service.py::open_claim_activity": "an activity",
    "src/backend/services/task_execution_service.py::execute_task": "an activity and the pull payload; its row has the key",
    "src/scheduler/main.py::_trigger_handler": "validates the reviewer's id",
}
#: Writes a row with a person and no key, and why no agent's key can put an admin there.
NO_AGENT_KEY = {
    "src/backend/services/approver_run_service.py::create_run": "the approver, a person",
    "src/backend/services/operator_resume_service.py::_approver_run": "the approver, a person",
    "src/backend/services/caller_wake_service.py::_claimed_wake": "`_standing_person` rated them with the key",
    "src/backend/shared_sessions/service.py::_wake_agent_locked": "`_turn_person` drops an agent key's admin",
    "src/backend/services/gemini_voice.py::_execute_tool": "the call route refuses an agent key's admin",
    "src/backend/services/voip_service.py::process_call_transcript": "the call route refuses an agent key's admin",
}


def _names_a_person_without_the_key(source, rel):
    found = set()

    def visit(node, function):
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            names = {}
            if isinstance(child, ast.Call):
                names = {k.arg: k.value for k in child.keywords}
            elif isinstance(child, ast.Dict):
                names = {k.value: v for k, v in zip(child.keys, child.values) if isinstance(k, ast.Constant)}
            person = names.get("source_user_id")
            if (person is not None and not isinstance(person, ast.Constant)
                    and "source_mcp_key_id" not in names):
                found.add(f"{rel}::{function}")
            visit(child, inner)

    visit(ast.parse(source), "<module>")
    return found


def test_every_call_that_names_a_person_names_the_key_or_says_why_not():
    found = set()
    for root in ("src/backend", "src/scheduler"):
        for path in sorted((_REPO / root).rglob("*.py")):
            rel = path.relative_to(_REPO).as_posix()
            if not rel.startswith("src/backend/enterprise/") and "/migrations/" not in rel:
                found |= _names_a_person_without_the_key(path.read_text(encoding="utf-8"), rel)
    listed = set(NOT_A_ROW) | set(NO_AGENT_KEY)
    assert not sorted(found - listed), "names a person without source_mcp_key_id: an agent's admin keeps the role"
    assert not sorted(listed - found), "listed, but it no longer does"


@pytest.mark.parametrize("source, seen", [
    ("def f(u):\n    g(source_user_id=u.id)", {"x::f"}),
    ("def f(u):\n    return {'source_user_id': u.id}", {"x::f"}),
    ("def f(u):\n    g(source_user_id=u.id, source_mcp_key_id=u.key)", set()),
    ("def f(u):\n    g(source_user_id=None)", set()),
])
def test_the_scan_sees_it(source, seen):
    assert _names_a_person_without_the_key(source, "x") == seen
