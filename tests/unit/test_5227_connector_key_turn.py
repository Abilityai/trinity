"""A connector key's turn is a visitor's, whoever minted the key (#5227).

A connector key is one secret its owner hands to anyone who should reach one
agent from an MCP client, so the platform cannot tell who is using it. Its
turn therefore records no person: not the user who minted the key, whose
ownership or admin role used to rate every holder's turn at the owner's tier.
The row carries the key (id and name) and the `mcp` trigger, whatever headers
the request sends, and is rated as a visitor's: the shell follows the owner's
`visitor_shell` switch, standing work is refused, the agent is not told the
minting user is the caller, the gate's frozen request, the queued item and the
`chat_started` audit row name no person, and each turn starts a fresh
conversation.

The owner's own session, own user-scoped key and own sign-in from an app are
unchanged: their turn records them, is rated as them, and is not made a fresh
conversation.

Real database; the real `get_current_user` builds every principal from a real
minted key or a real session token; the real `/chat` admission and row setup
(`admit_chat_request`, `prepare_chat_execution`, `build_chat_payload`), the
real turn-tier route and the real standing-work fence. The gate-entry harness
(`test_ent751_gate_entries.world`) stubs the skill-gate map, the capacity
manager and the agent dispatch; the sign-in case stands in for the sign-in
module only (`mcp_sign_in_gate.register_provider`).
"""
from __future__ import annotations

import asyncio
import re
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

_UNIT = Path(__file__).resolve().parent
if str(_UNIT) not in sys.path:
    sys.path.insert(0, str(_UNIT))

from db_harness import db_backend, run as _hrun  # noqa: E402,F401 - `db_backend` backs `world`
from test_ent751_gate_entries import FIN, OWNER, OWNER_EMAIL, world  # noqa: E402,F401 - `world` is a fixture
# The chat route with its three service calls replaced (the connector answer's harness).
from test_ent1681_connector_chat_answer import (  # noqa: E402,F401 - `chat_route` is a fixture
    CONNECTOR, RUN, _chat, _principal as _route_principal, world as chat_route)

import dependencies as dep  # noqa: E402
import services.chat_execution_service as _CE  # noqa: E402
import services.dispatch_admission_service as _DISPATCH  # noqa: E402
import services.skill_gate_service as _GATE  # noqa: E402
from database import db  # noqa: E402
from db_models import McpApiKeyCreate, UserCreate  # noqa: E402
from dependencies import create_access_token, get_current_user  # noqa: E402
from models import ChatMessageRequest  # noqa: E402
from services import chat_conversation  # noqa: E402
from services import connector_service, mcp_sign_in_gate, memory_subject  # noqa: E402
from services import turn_tier_service as T  # noqa: E402
from services.platform_audit_service import PlatformAuditService  # noqa: E402
from utils.sign_in_token import grant_ref, new_sign_in_token  # noqa: E402

pytestmark = pytest.mark.unit

ADMIN, ADMIN_EMAIL = "c5227-admin", "admin-5227@example.com"
SIGN_IN_SECRET = "c5227-internal-secret"
SIGN_IN_GRANT = "5227" * 8
SIGN_IN_ADDRESS = "https://trinity.example.com/mcp"
TURN = "X-Trinity-Execution-Id"
VISITOR = ("share", "visitor", None)
HEADERS = pytest.mark.parametrize("via", ["true", None], ids=["mcp-header", "no-header"])
MINTERS = pytest.mark.parametrize("minter", ["owner", "admin"], ids=["owner-minted", "admin-minted"])
SWITCH = pytest.mark.parametrize("visitor_shell", [True, False], ids=["visitor_shell-on", "visitor_shell-off"])


# ---------------------------------------------------------------------------
# The world: the gate harness's agent, its owner able to drive it, an admin
# ---------------------------------------------------------------------------

@pytest.fixture
def w(world, monkeypatch):
    # The sign-in case: the MCP server's secret, which a sign-in token needs.
    monkeypatch.setenv("INTERNAL_API_SECRET", SIGN_IN_SECRET)
    # The harness's owner is a Workspace-only account; the agent's own key would
    # meet the operator floor before the standing-work fence. An operator owner.
    _hrun("UPDATE users SET role = 'creator' WHERE username = :u", u=OWNER)
    db.create_user(UserCreate(username=ADMIN, role="admin", email=ADMIN_EMAIL))
    monkeypatch.setattr(_CE.activity_service, "track_activity", AsyncMock(return_value="act-5227"))
    ids = {"owner": world.owner_id, "admin": db.get_user_by_username(ADMIN)["id"]}
    emails = {"owner": OWNER_EMAIL, "admin": ADMIN_EMAIL}
    agent_key = db.create_agent_mcp_api_key(FIN, OWNER).api_key
    yield SimpleNamespace(world=world, ids=ids, emails=emails, agent_key=agent_key)
    mcp_sign_in_gate.clear_provider()


_seen = []
_auth_app = FastAPI()


@_auth_app.post("/api/agents/{name}/chat")
@_auth_app.post("/api/agents/{name}/task")
def _chat_route(name: str, current_user=Depends(get_current_user)):
    """The connector key's own route, and one it may not reach: the principal
    `get_current_user` builds."""
    _seen.append(current_user)
    return {}


def _principal(token, headers=None):
    _seen.clear()
    resp = TestClient(_auth_app).post(f"/api/agents/{FIN}/chat",
                                      headers={"Authorization": f"Bearer {token}", **(headers or {})})
    assert resp.status_code == 200, resp.text
    return _seen[-1]


def _connector(w, minter="owner"):
    """The principal of a connector key `minter` minted for the agent."""
    principal = _principal(db.regenerate_connector_key(FIN, w.ids[minter])["api_key"])
    assert (principal.connector_agent, principal.mcp_scope) == (FIN, "connector")
    assert principal.id == w.ids[minter]
    return principal


def _owners_session(w):
    return _principal(create_access_token({"sub": OWNER}))


def _owners_user_key(w):
    key = db.create_mcp_api_key(OWNER, McpApiKeyCreate(name="mine-5227")).api_key
    principal = _principal(key)
    assert principal.mcp_scope == "user"
    return principal


class _SignInModule:
    """A stand-in for the sign-in module: the owner signed in from an app."""

    def __init__(self, user_id):
        self.signed_in = mcp_sign_in_gate.SignIn(
            user_id=user_id, grant_id=SIGN_IN_GRANT, client_host="claude.ai",
            resource=SIGN_IN_ADDRESS, permissions=frozenset({"agents:use"}))

    def offer(self):
        return [mcp_sign_in_gate.Address(SIGN_IN_ADDRESS)]

    def resolve(self, _token):
        return self.signed_in

    def end_for_user(self, _user_id):
        return 0


def _owners_sign_in(w):
    """The principal of the owner signed in from an app (trinity-enterprise#1752):
    it uses the connector's four routes like a connector key, but it is a person."""
    db.upsert_connector_config(FIN, enabled=True)
    mcp_sign_in_gate.register_provider(_SignInModule(w.ids["owner"]))
    principal = _principal(new_sign_in_token("access", SIGN_IN_GRANT),
                           headers={"X-Internal-Secret": SIGN_IN_SECRET})
    assert principal.mcp_scope == "oauth" and not principal.connector_agent
    assert connector_service.is_connector_principal(principal)
    return principal


def _prepare(principal, *, via="true", message="hello"):
    return asyncio.run(_CE.prepare_chat_execution(
        name=FIN, request=ChatMessageRequest(message=message), current_user=principal,
        x_source_agent=None, x_via_mcp=via, idem=SimpleNamespace(enabled=False, replay=False),
        chat_execution_id=f"q-{uuid.uuid4().hex[:10]}",
        capacity_result=SimpleNamespace(state="admitted"), queue_result="admitted"))


def _admit(principal, *, via="true", message="hello", idem=None):
    return asyncio.run(_DISPATCH.admit_chat_request(
        name=FIN, request=ChatMessageRequest(message=message), current_user=principal,
        x_source_agent=None, x_via_mcp=via, idempotency_key=idem or f"i-{uuid.uuid4().hex[:8]}"))


# ---------------------------------------------------------------------------
# 1. The row names the key and nobody else
# ---------------------------------------------------------------------------

@MINTERS
@HEADERS
def test_a_connector_key_puts_nobody_on_the_row(w, minter, via):
    principal = _connector(w, minter)
    row = db.get_execution(_prepare(principal, via=via).task_execution_id)
    assert (row.source_user_id, row.source_user_email) == (None, None)
    assert row.triggered_by == "mcp"
    assert row.source_matched_user_id is None and row.source_agent_name is None


@HEADERS
def test_the_row_keeps_the_key_the_result_read_decides_by(w, via):
    """The long-run result read serves a run to the connector key whose id is on
    the row (`source_mcp_key_id`), started by `mcp`, with no calling agent. It
    never reads the person, so removing the person keeps it working."""
    principal = _connector(w)
    row = db.get_execution(_prepare(principal, via=via).task_execution_id)
    assert row.source_mcp_key_id == principal.mcp_key_id
    assert row.source_mcp_key_name == principal.mcp_key_name == f"connector-{FIN}-key"


# ---------------------------------------------------------------------------
# 2. The rating (acceptance 5)
# ---------------------------------------------------------------------------

@MINTERS
@HEADERS
def test_a_connector_key_turn_is_rated_a_visitor(w, minter, via):
    principal = _connector(w, minter)
    run = _prepare(principal, via=via).task_execution_id
    assert T.turn_actor(db, FIN, run) == VISITOR
    assert T.turn_person(db, FIN, db.get_execution(run)) is None


# ---------------------------------------------------------------------------
# 3. The shell follows the owner's visitor switch, through the real route
# ---------------------------------------------------------------------------

@SWITCH
def test_the_shell_follows_the_visitor_switch(w, visitor_shell):
    """The answer the guard hook and the Gemini, Codex and OpenCode runtimes act on."""
    from routers import agents as agents_router
    assert db.set_guardrails_config(FIN, {"visitor_shell": visitor_shell})
    run = _prepare(_connector(w)).task_execution_id
    request = SimpleNamespace(headers={"Authorization": f"Bearer {w.agent_key}"})
    answer = asyncio.run(agents_router.agent_execution_turn_tier(FIN, run, request))
    assert (answer["tier"], answer["kind"], answer["shell"]) == ("share", "visitor", visitor_shell)


# ---------------------------------------------------------------------------
# 4. Standing work is refused in that turn and while it runs
# ---------------------------------------------------------------------------

@pytest.fixture
def schedules_client():
    from routers import schedules as schedules_router
    app = FastAPI()
    app.include_router(schedules_router.router)
    return TestClient(app)


def _create_schedule(client, w, turn):
    headers = {"Authorization": f"Bearer {w.agent_key}"}
    if turn:
        headers[TURN] = turn
    return client.post(f"/api/agents/{FIN}/schedules", headers=headers, json={})


@SWITCH
def test_a_connector_key_turn_sets_up_no_schedule(w, schedules_client, visitor_shell):
    """The agent's key acting in the connector key's turn (the header names it).
    The body is empty on purpose: a request the fence lets through stops at
    validation (422), never at a 403 with this code."""
    assert db.set_guardrails_config(FIN, {"visitor_shell": visitor_shell})
    run = _prepare(_connector(w)).task_execution_id
    resp = _create_schedule(schedules_client, w, run)
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == {"code": "standing_work_refused",
                                      "message": dep.STANDING_WORK_REFUSED}


def test_while_it_runs_no_key_call_sets_up_a_schedule(w, schedules_client):
    """The ledger arm: the key leaves the header off."""
    assert db.set_guardrails_config(FIN, {"visitor_shell": True})
    _prepare(_connector(w))
    resp = _create_schedule(schedules_client, w, None)
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == {"code": "standing_work_turn_running",
                                      "message": dep.STANDING_WORK_REFUSED_RUNNING_TURN}


# ---------------------------------------------------------------------------
# 5. The owner's own session and own key are unchanged (acceptance 3)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("who", [_owners_session, _owners_user_key, _owners_sign_in],
                         ids=["session", "user-key", "sign-in"])
@HEADERS
def test_the_owners_own_key_and_session_are_unchanged(w, who, via):
    """Their turn records them, is rated as them and keeps the shell; it is not
    made a fresh conversation and its chat session is theirs. A sign-in from an
    app is told apart from a connector key although both use the same routes."""
    principal = who(w)
    ctx = _prepare(principal, via=via)
    row = db.get_execution(ctx.task_execution_id)
    assert (row.source_user_id, row.source_user_email) == (w.ids["owner"], OWNER_EMAIL)
    assert row.triggered_by == ("mcp" if via else "chat")
    tier, kind, _ = T.turn_actor(db, FIN, ctx.task_execution_id)
    assert tier == "owner" and T.shell_allowed(db, FIN, tier, kind) is True
    assert ctx.isolated_session is False
    assert ctx.session.user_id == w.ids["owner"]


# ---------------------------------------------------------------------------
# 6. The agent and the gate are not told the minting user is the caller
# ---------------------------------------------------------------------------

def _triggered_by_line(prompt):
    lines = [ln for ln in prompt.splitlines() if "mcp key:" in ln]
    assert len(lines) == 1, prompt
    return lines[0]


@MINTERS
def test_the_agent_is_not_told_the_minting_user_is_the_caller(w, monkeypatch, minter):
    monkeypatch.setattr(_CE, "is_execution_context_enabled", lambda: True)
    principal = _connector(w, minter)
    ctx = _prepare(principal)
    payload = _CE.build_chat_payload(
        name=FIN, request=ChatMessageRequest(message="hello"), triggered_by=ctx.triggered_by,
        current_user=principal, x_source_agent=None, task_execution_id=ctx.task_execution_id,
        isolated_session=ctx.isolated_session)
    line = _triggered_by_line(payload["system_prompt"])
    assert f"connector-{FIN}-key" in line
    assert "user:" not in line and w.emails[minter] not in line


class _Spy:
    def __init__(self, monkeypatch):
        self.calls = []
        real = _GATE.enforce

        async def _enforce(*args, **kwargs):
            self.calls.append(kwargs)
            return await real(*args, **kwargs)
        monkeypatch.setattr(_GATE, "enforce", _enforce)


@MINTERS
@HEADERS
def test_the_gate_reads_the_key_and_freezes_nobody(w, monkeypatch, minter, via):
    """A gated skill's request from a connector key is held (a key never
    self-approves). The gate reads the requester text the agent would read, and
    freezes the row the approved run will write: no person, `mcp`."""
    spy = _Spy(monkeypatch)
    principal = _connector(w, minter)
    with pytest.raises(_GATE.SkillApprovalRequired) as held:
        _admit(principal, via=via, message="/pay-invoice 100 EUR")
    [call] = spy.calls
    assert f"connector-{FIN}-key" in call["context_text"]
    assert w.emails[minter] not in call["context_text"]
    frozen = db.get_gate_request(held.value.request_id)["dispatch"]
    assert (frozen.get("source_user_id"), frozen.get("source_user_email")) == (None, None)
    assert frozen.get("triggered_by") == "mcp"
    assert frozen.get("source_mcp_key_id") == principal.mcp_key_id


# ---------------------------------------------------------------------------
# 7. Claude's shared auto-memory stays off for the key's turn
# ---------------------------------------------------------------------------

def test_a_connector_key_turn_keeps_no_shared_auto_memory(w):
    """Neither Claude's auto-memory nor the agent's shared retrieval memory."""
    row = db.get_execution(_prepare(_connector(w)).task_execution_id)
    assert memory_subject.keeps_shared_auto_memory(row, OWNER_EMAIL, w.ids["owner"]) is False
    assert memory_subject.shared_memory_turn(row) == (False, None)


# ---------------------------------------------------------------------------
# 8. Each turn starts a fresh conversation
# ---------------------------------------------------------------------------

@HEADERS
def test_a_connector_key_turn_starts_a_fresh_conversation(w, via):
    """The turn is isolated, so it continues no earlier conversation."""
    principal = _connector(w)
    ctx = _prepare(principal, via=via)
    assert ctx.isolated_session is True
    payload = _CE.build_chat_payload(
        name=FIN, request=ChatMessageRequest(message="hello"), triggered_by=ctx.triggered_by,
        current_user=principal, x_source_agent=None, task_execution_id=ctx.task_execution_id,
        isolated_session=ctx.isolated_session)
    assert payload.get("isolated_session") is True


def test_the_keys_scope_alone_still_starts_fresh(w, monkeypatch):
    """#5355's conversation rule knows a connector key by `connector_agent`; the
    line that makes a connector key's turn fresh also reads the key's scope.
    The door refuses a key with no agent (below), so this principal is a copy."""
    principal = _connector(w).model_copy(update={"connector_agent": None})
    assert (principal.connector_agent, principal.mcp_scope) == (None, "connector")
    # An agent where the rule continues the agent's own conversation: the turn
    # may keep the agent's shared auto-memory.
    # (By name: the rule imports the module when it runs.)
    monkeypatch.setattr("services.task_execution_service.auto_memory_off_for_row",
                        lambda *_a, **_k: False)
    ctx = _prepare(principal)
    # The control: #5355's rule alone would continue the agent's conversation.
    assert chat_conversation.conversation_for(
        FIN, ctx.task_execution_id, principal) == chat_conversation.OWN
    assert ctx.isolated_session is True


@pytest.mark.parametrize("bound", [None, ""], ids=["null", "empty"])
@pytest.mark.parametrize("route", ["chat", "task"])
def test_a_connector_key_with_no_agent_is_refused_at_the_door(w, route, bound):
    """The four-route fence is built from the key's agent. A row with none was
    not fenced at all: it reached `/task`, where a row without `X-Via-MCP` is
    `manual` with nobody on it, which rates as the owner's. No mint writes such
    a row; the door refuses it on every route."""
    key = db.regenerate_connector_key(FIN, w.ids["owner"])["api_key"]
    _hrun("UPDATE mcp_api_keys SET agent_name = :a WHERE scope = 'connector'", a=bound)
    _seen.clear()
    resp = TestClient(_auth_app).post(f"/api/agents/{FIN}/{route}",
                                      headers={"Authorization": f"Bearer {key}"})
    assert (resp.status_code, _seen) == (403, []), resp.text
    assert resp.json()["detail"] == "This connector key is not bound to an agent"


# ---------------------------------------------------------------------------
# 8b. What the turn stores is not read into a person's later turn
# ---------------------------------------------------------------------------

OWN_WORDS, ASKED, ANSWERED = "the owner's own words", "the visitor's words", "the reply to the visitor"


@pytest.fixture
def stored(w, monkeypatch):
    """The minting user's own chat, then a connector key's turn: its message
    stored by the real row setup, its reply where every writer puts it (the
    turn's session)."""
    from routers import chat as chat_router
    monkeypatch.setattr(chat_router, "get_agent_container",
                        lambda _name: SimpleNamespace(status="running"))
    person = _owners_session(w)
    own = _prepare(person, message=OWN_WORDS).session
    key = _connector(w)
    ctx = _prepare(key, message=ASKED)
    db.add_chat_message(ctx.session.id, FIN, key.id, OWNER_EMAIL, "assistant", ANSWERED)
    return SimpleNamespace(person=person, own=own, key=key, ctx=ctx, router=chat_router)


def _contents(messages):
    return [m["content"] if isinstance(m, dict) else m.content for m in messages]


def test_the_chat_tab_does_not_open_a_connector_keys_turn(stored):
    """The Chat tab lists the person's sessions, opens the newest active one and
    puts its messages before the next one. No listed session holds the turn, and
    its own id opens nothing there."""
    from fastapi import HTTPException
    r = stored.router
    listed = asyncio.run(r.get_agent_chat_sessions(status=None, name=FIN, current_user=stored.person))
    assert [x["id"] for x in listed["sessions"]] == [stored.own.id]
    opened = asyncio.run(r.get_chat_session_detail(
        listed["sessions"][0]["id"], limit=100, name=FIN, current_user=stored.person))
    assert _contents(opened["messages"]) == [OWN_WORDS]
    with pytest.raises(HTTPException) as e:
        asyncio.run(r.get_chat_session_detail(
            stored.ctx.session.id, limit=100, name=FIN, current_user=stored.person))
    assert e.value.status_code == 404


def test_the_voice_summary_does_not_read_a_connector_keys_turn(stored):
    """A call with no session named continues the person's active one."""
    from routers import voice as voice_router
    active = db.get_or_create_chat_session(FIN, stored.person.id, OWNER_EMAIL)
    assert voice_router._build_context_summary(active.id) == f"User: {OWN_WORDS}"
    assert voice_router._build_context_summary(stored.ctx.session.id) == ""


def test_chat_history_on_a_pull_agent_does_not_read_a_connector_keys_turn(stored, monkeypatch):
    monkeypatch.setattr(stored.router, "is_pull_pilot_agent", lambda _name: True)
    history = asyncio.run(stored.router.get_agent_chat_history(name=FIN, current_user=stored.person))
    assert _contents(history) == [OWN_WORDS]


def test_the_persistent_history_does_not_read_a_connector_keys_turn(stored):
    answer = asyncio.run(stored.router.get_persistent_chat_history(
        limit=100, user_filter=True, name=FIN, current_user=stored.person))
    assert _contents(answer["messages"]) == [OWN_WORDS]


def test_a_public_links_past_chats_do_not_list_a_connector_keys_turn(stored, monkeypatch):
    from fastapi import HTTPException
    from routers import public as public_router
    monkeypatch.setattr(public_router, "_validate_public_link", lambda _token: {"agent_name": FIN})
    listed = asyncio.run(public_router.get_public_link_sessions("t", limit=20, current_user=stored.person))
    assert [x["id"] for x in listed["sessions"]] == [stored.own.id]
    with pytest.raises(HTTPException) as e:
        asyncio.run(public_router.get_public_link_session_detail(
            "t", stored.ctx.session.id, limit=100, current_user=stored.person))
    assert e.value.status_code == 404


def test_a_task_that_names_the_keys_session_writes_to_the_persons_own(stored):
    from models import ParallelTaskRequest
    from services import chat_persistence_service
    request = ParallelTaskRequest(message="x", chat_session_id=stored.ctx.session.id)
    session = chat_persistence_service._resolve_session(FIN, request, stored.person.id, OWNER_EMAIL)
    assert session.id == stored.own.id


def test_the_record_is_kept_and_opens_when_asked_for(stored):
    """`status=connector` lists the record and opens it; the run's row, read on
    the agent's Executions, holds the same question."""
    r = stored.router
    listed = asyncio.run(r.get_agent_chat_sessions(
        status="connector", name=FIN, current_user=stored.person))
    assert [x["id"] for x in listed["sessions"]] == [stored.ctx.session.id]
    opened = asyncio.run(r.get_chat_session_detail(
        stored.ctx.session.id, limit=100, status="connector", name=FIN, current_user=stored.person))
    assert _contents(opened["messages"]) == [ASKED, ANSWERED]
    row = db.get_execution(stored.ctx.task_execution_id)
    assert (row.message, row.source_mcp_key_id) == (ASKED, stored.key.mcp_key_id)


def test_a_recovered_reply_still_lands_in_the_record(stored):
    """The watchdog writes a reply it recovered into the session on the run's row."""
    from services import cleanup_service
    _hrun("UPDATE schedule_executions SET status = 'success', response = 'recovered' WHERE id = :i",
          i=stored.ctx.task_execution_id)
    assert cleanup_service._write_recovered_chat_reply(FIN, stored.ctx.task_execution_id) is True
    kept = db.get_chat_messages(stored.ctx.session.id, connector_record=True)
    assert _contents(kept) == [ASKED, ANSWERED, "recovered"]
    assert _contents(db.get_chat_messages(stored.own.id)) == [OWN_WORDS]


def test_the_next_ask_uses_the_same_record_and_the_person_keeps_their_own(stored):
    assert _prepare(stored.key).session.id == stored.ctx.session.id
    assert _prepare(stored.person).session.id == stored.own.id


# ---------------------------------------------------------------------------
# 9. The admission names no person: the queued item and the audit row
# ---------------------------------------------------------------------------

def test_the_queued_item_names_nobody(w):
    _admit(_connector(w))
    kwargs = w.world.capacity.acquire.call_args.kwargs
    assert (kwargs.get("source_user_id"), kwargs.get("source_user_email")) == (None, None)


def _audit_rows(action):
    from db.engine import get_engine
    from sqlalchemy import text
    with get_engine().connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(
            "SELECT actor_type, actor_id, actor_email, mcp_key_id, mcp_key_name, mcp_scope "
            "FROM audit_log WHERE event_action = :a"), {"a": action})]


@HEADERS
def test_the_chat_start_activity_says_mcp(w, via):
    """The activity's trigger is the row's, with or without `X-Via-MCP`."""
    ctx = _prepare(_connector(w), via=via)
    [call] = _CE.activity_service.track_activity.call_args_list
    assert call.kwargs["triggered_by"] == "mcp"
    assert db.get_execution(ctx.task_execution_id).triggered_by == "mcp"


def _the_key_as_actor(principal):
    return {"actor_type": "mcp_client", "actor_id": principal.mcp_key_id,
            "actor_email": None, "mcp_key_id": principal.mcp_key_id,
            "mcp_key_name": f"connector-{FIN}-key", "mcp_scope": "connector"}


@MINTERS
def test_the_audit_row_names_the_key_not_the_minting_user(w, monkeypatch, minter):
    monkeypatch.setattr(_DISPATCH, "platform_audit_service", PlatformAuditService())
    principal = _connector(w, minter)
    _admit(principal)
    rows = _audit_rows("chat_started")
    assert len(rows) == 1, rows
    assert rows[0] == _the_key_as_actor(principal)


@MINTERS
def test_a_replayed_request_names_the_key_not_the_minting_user(w, monkeypatch, minter):
    """The same Idempotency-Key again, while the first request holds it: the
    `idempotent_replay` row names the key, as `chat_started` does."""
    monkeypatch.setattr(_DISPATCH, "platform_audit_service", PlatformAuditService())
    principal = _connector(w, minter)
    _admit(principal, idem="replay-5227")
    replay = _admit(principal, idem="replay-5227")
    assert isinstance(replay, _DISPATCH.ChatAdmissionReplay), replay
    rows = _audit_rows("idempotent_replay")
    assert len(rows) == 1, rows
    assert rows[0] == _the_key_as_actor(principal)


# ---------------------------------------------------------------------------
# 10. A refused turn says so, in words a caller can act on
# ---------------------------------------------------------------------------

#: What a connector key or a person signed in from an app is answered when the
#: agent refuses the turn: the visitor switch is off on a runtime that cannot
#: limit a turn (Gemini CLI, Codex, OpenCode), so it does not run at all.
REFUSED_SENTENCE = ("This agent isn't taking conversations from connected apps right now. "
                    "Please contact its owner.")
FAILED_SENTENCE = "The run failed or did not finish in this call."
SIGNED_IN = _route_principal(mcp_scope="oauth", mcp_key_id=grant_ref(SIGN_IN_GRANT),
                             mcp_key_name="claude.ai")
CALLERS = pytest.mark.parametrize("caller", [CONNECTOR, SIGNED_IN], ids=["connector-key", "sign-in"])


def _route_error(chat_route, caller):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as e:
        _chat(chat_route, caller)
    return e.value


@CALLERS
def test_a_refused_turn_answers_that_the_agent_is_not_taking_connected_apps(chat_route, caller):
    """Status, headers and keys as before; only the sentence names the refusal."""
    from services.chat_signals import ChatDispatchError
    header = chat_route.router.ERROR_CODE_HEADER
    chat_route.state["raises"] = ChatDispatchError(
        403, {"error": "turn_refused", "message": "the agent's own words"},
        headers={header: "turn_refused"})
    err = _route_error(chat_route, caller)
    assert err.status_code == 403
    assert err.headers[header] == "turn_refused"
    assert err.detail == {"error": "turn_refused", "message": REFUSED_SENTENCE}


@CALLERS
def test_a_replayed_refusal_answers_the_same_sentence(chat_route, caller):
    from services import chat_execution_service
    from services.chat_signals import ChatAdmissionReplay
    snapshot = {chat_execution_service._STORED_ERROR_KEY: {
        "status_code": 403, "detail": {"error": "turn_refused"}, "error_code": "turn_refused"}}
    chat_route.state["admission"] = ChatAdmissionReplay(
        execution_id=RUN, in_flight=False, snapshot=snapshot)
    err = _route_error(chat_route, caller)
    assert err.status_code == 403
    assert err.headers["X-Idempotent-Replay"] == "true"
    assert err.detail == {"error": "turn_refused", "message": REFUSED_SENTENCE}


def test_every_other_failure_keeps_its_sentence(chat_route):
    """The change is the refusal alone: a turn that fails for another reason
    still answers the failure sentence."""
    from services.chat_signals import ChatDispatchError
    header = chat_route.router.ERROR_CODE_HEADER
    chat_route.state["raises"] = ChatDispatchError(
        504, {"error": "timeout"}, headers={header: "timeout"})
    assert _route_error(chat_route, CONNECTOR).detail == {"error": "timeout", "message": FAILED_SENTENCE}

