"""A person signed in from an app is held to the Workspace chat limits
(abilityai/trinity-enterprise#1752).

A sign-in opens `POST /api/agents/{name}/chat`. The Workspace chat door holds
each person to a burst and an hourly limit per agent; that route had none, so a
person who came in through an app had none either. Now both doors count in one
place (`services/person_chat_limit`), on the same keys: one budget per person
and agent, whichever door the turn came through.

The sign-in's requests are real ones: FastAPI, the real `get_current_user`, the
real access check and the real chat handler, with the three calls the handler
makes past the limit replaced so they can be counted. The module is a stand-in.
The Workspace door is driven through its own handler. The limiter runs on its
in-process path (Redis forced off), which is production code and has the same
accept and refuse boundary.
"""
from __future__ import annotations

import asyncio
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[2]
_BACKEND = _REPO / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from fastapi import Depends, FastAPI, HTTPException  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

pytestmark = pytest.mark.unit

SECRET = "the-internal-secret"
GRANT = "0123456789abcdef0123456789abcdef"
AGENT, OTHER_AGENT = "atlas", "borealis"
RESOURCE = "https://trinity.example.com/mcp"
EMAIL = "ana@example.com"
RUN = "exec-1"
CODE = "too_many_messages"
DOOR_WORDS = r"Too many messages to this agent\. Try again in \d+ seconds\."


class Module:
    """What a sign-in module answers the core."""

    def __init__(self):
        from services.mcp_sign_in_gate import Address, SignIn
        self.addresses = [Address(RESOURCE)]
        self.signed_in = SignIn(user_id=7, grant_id=GRANT, client_host="claude.ai",
                                resource=RESOURCE, permissions=frozenset({"agents:use"}))

    def offer(self):
        return self.addresses

    def resolve(self, value):
        return self.signed_in

    def end_for_user(self, user_id):
        return 0


class _Body:
    """The fields of a Workspace chat request that its handler reads."""

    def __init__(self):
        self.message, self.session_id, self.new_thread, self.model = "hi", None, False, None
        self.voice_call_id = None


def _facades(*functions):
    """The database facade each of these functions reads. Taken from the
    functions, not from an import: other files in this suite drop `database`
    from `sys.modules`, and a fresh import is then a different object."""
    import database
    found = {id(database.db): database.db}
    for fn in functions:
        facade = fn.__globals__.get("db")
        if facade is not None:
            found[id(facade)] = facade
    return list(found.values())


@pytest.fixture
def world(monkeypatch):
    """Both doors on one limiter. `seen` counts what a sign-in's turn reached."""
    import routers.chat as chat_router
    import routers.connector as connector_router
    from client_portal import router as portal_router
    from client_portal import service as portal_service
    from client_portal.portal_auth import PortalPrincipal
    from services import connector_service, mcp_sign_in_gate as gate, person_chat_limit, rate_limiter
    from services.chat_signals import ChatExecutionContext
    from utils.sign_in_token import new_sign_in_token

    w = SimpleNamespace(limits=person_chat_limit, limiter=rate_limiter, gate=gate, router=chat_router,
                        seen={"container": 0, "admitted": 0, "ran": 0, "other": 0, "door": 0},
                        account={"id": 7, "username": EMAIL, "email": EMAIL, "role": "user",
                                 "suspended_at": None},
                        connector={"enabled": True, "exposed_playbooks": None}, access=True, sent=0)

    monkeypatch.setenv("INTERNAL_API_SECRET", SECRET)
    monkeypatch.setattr(rate_limiter, "_get_redis", lambda: None)
    rate_limiter.clear_inprocess()

    facades = _facades(chat_router.get_current_user, chat_router.get_authorized_agent,
                       connector_router.list_connector_playbooks, connector_service.chat_answer)
    for db in facades:
        monkeypatch.setattr(db, "get_user_by_id", lambda uid: w.account if uid == 7 else None)
        monkeypatch.setattr(db, "get_connector_config", lambda _a: w.connector)
        monkeypatch.setattr(db, "can_user_access_agent", lambda *_a: w.access)
        monkeypatch.setattr(db, "get_agent_owner", lambda _a: "owner")
        monkeypatch.setattr(db, "get_execution", lambda _r: SimpleNamespace(
            id=RUN, agent_name=AGENT, started_at="2026-12-18T10:00:00Z", completed_at="2026-12-18T10:00:04Z"))
    facades[0].set_setting("terms_required", "false")
    w.module = Module()
    gate.register_provider(w.module)

    # The chat handler, with what it does past the limit counted.
    def _container(name):
        w.seen["container"] += 1
        return SimpleNamespace(status="running")

    async def _admit(**_):
        w.seen["admitted"] += 1
        return SimpleNamespace(idem=None, execution_id=RUN, capacity_result=None, capacity=None,
                               queue_result="admitted", chat_timeout=60, chain_depth=None, gate=None)

    async def _prepare(**_):
        return ChatExecutionContext(
            execution=SimpleNamespace(id=RUN), task_execution_id=RUN, triggered_by="mcp",
            subscription_id=None, collaboration_activity_id=None, chat_activity_id=None,
            session=None, is_queued=False)

    async def _run(**_):
        w.seen["ran"] += 1
        return {"response": "the reply", "execution": {"id": RUN, "task_execution_id": RUN}}

    monkeypatch.setattr(chat_router, "get_agent_container", _container)
    monkeypatch.setattr(chat_router, "get_agent_runtime", lambda name: "claude-code")
    monkeypatch.setattr(chat_router.model_source_provider, "validate_dispatch",
                        lambda name, model, runtime=None, **_: model)
    monkeypatch.setattr(chat_router, "check_requested_project", lambda *a, **k: None)
    monkeypatch.setattr(chat_router.dispatch_admission_service, "admit_chat_request", _admit)
    monkeypatch.setattr(chat_router.chat_execution_service, "prepare_chat_execution", _prepare)
    monkeypatch.setattr(chat_router.chat_execution_service, "run_chat_turn", _run)

    # The other three routes a sign-in opens: two real handlers, and the
    # edition's result read as a stand-in behind the real door.
    async def _playbooks(_agent):
        w.seen["other"] += 1
        return []

    def _receipt(_scope, _key):
        w.seen["other"] += 1
        raise HTTPException(status_code=404, detail="No run for this key")

    monkeypatch.setattr(connector_router, "fetch_live_playbooks", _playbooks)
    monkeypatch.setattr(connector_router, "claim_receipt", _receipt)

    async def _result(user=Depends(chat_router.get_current_user)):
        w.seen["other"] += 1
        return {"status": "finished"}

    app = FastAPI()
    app.include_router(chat_router.router)
    app.include_router(connector_router.router)
    app.add_api_route("/api/agents/{name}/connector/result", _result, methods=["GET"])
    client = TestClient(app)
    bearer = new_sign_in_token("access", GRANT)

    def headers():
        w.sent += 1
        return {"Authorization": f"Bearer {bearer}", "X-Internal-Secret": SECRET,
                "X-Via-MCP": "true", "Idempotency-Key": f"key-{w.sent}"}

    w.send = lambda agent=AGENT: client.post(
        f"/api/agents/{agent}/chat", json={"message": "hi"}, headers=headers())
    w.read = lambda tail, agent=AGENT: client.get(
        f"/api/agents/{agent}/connector/{tail}", headers=headers())

    # The Workspace chat door, through its own handler.
    async def _door_turn(agent_name, message, email, **_):
        w.seen["door"] += 1
        return {"response": "ok", "session_id": "s1", "cost": 0.0}

    monkeypatch.setattr(portal_service, "agent_on_roster", lambda *a, **k: True)
    monkeypatch.setattr(portal_service, "portal_chat", _door_turn)
    w.door = lambda email=EMAIL, agent=AGENT: asyncio.run(portal_router.portal_chat(
        agent, _Body(), principal=PortalPrincipal(email=email, is_platform=True)))
    w.portal_router = portal_router
    w.streaming_door = lambda: asyncio.run(portal_router.portal_chat_stream(
        AGENT, _Body(), request=SimpleNamespace(headers={}),
        principal=PortalPrincipal(email=EMAIL, is_platform=True)))

    w.buckets = lambda: sorted(rate_limiter._inprocess_buckets)
    try:
        yield w
    finally:
        gate.clear_provider()
        rate_limiter.clear_inprocess()
        facades[0].delete_setting("terms_required")


def _door_refusal(world, **who):
    with pytest.raises(HTTPException) as refused:
        world.door(**who)
    assert refused.value.status_code == 429
    return refused.value


def _principal(**fields):
    from models import User
    return User(**{"id": 7, "username": EMAIL, "email": EMAIL, "role": "user", **fields})


def _direct(world, principal, n=1):
    """Turns through the chat handler itself, as a principal no sign-in made."""
    from models import ChatMessageRequest
    for i in range(n):
        asyncio.run(world.router.chat_with_agent(
            request=ChatMessageRequest(message="hi"), name=AGENT, current_user=principal,
            x_source_agent=None, x_via_mcp=None, idempotency_key=f"direct-{i}",
            x_trinity_execution_id=None))


# --------------------------------------------------------------------------- #
# The limit
# --------------------------------------------------------------------------- #

def test_a_sign_in_is_refused_past_the_burst_limit_in_the_workspace_doors_words(world):
    limit = world.limits.PORTAL_CHAT_BURST_LIMIT
    for _ in range(limit):
        assert world.send().status_code == 200
    refused = world.send()
    assert refused.status_code == 429, refused.text
    assert re.fullmatch(DOOR_WORDS, refused.json()["detail"])
    assert 0 < int(refused.headers["retry-after"]) <= 61
    assert refused.headers["x-trinity-error-code"] == CODE
    # The Workspace door, refused on the same budget, says the same sentence.
    door = _door_refusal(world)
    assert re.fullmatch(DOOR_WORDS, door.detail)
    assert set(door.headers) == {"Retry-After"}, "the Workspace door's own answer is unchanged"


def test_a_sign_in_is_refused_past_the_hourly_limit(world, monkeypatch):
    monkeypatch.setattr(world.limits, "PORTAL_CHAT_HOURLY_LIMIT", 3)
    for _ in range(3):
        assert world.send().status_code == 200
    refused = world.send()
    assert refused.status_code == 429, refused.text
    assert re.fullmatch(DOOR_WORDS, refused.json()["detail"])
    assert int(refused.headers["retry-after"]) > 60, "the hourly wait is the long one"
    assert refused.headers["x-trinity-error-code"] == CODE


def test_a_refused_turn_creates_no_execution_and_reaches_no_agent(world):
    limit = world.limits.PORTAL_CHAT_BURST_LIMIT
    for _ in range(limit):
        world.send()
    reached = dict(world.seen)
    assert (reached["container"], reached["admitted"], reached["ran"]) == (limit, limit, limit)
    for _ in range(3):
        assert world.send().status_code == 429
    assert world.seen == reached


# --------------------------------------------------------------------------- #
# One budget for one person, whichever door
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("tier", ["PORTAL_CHAT_BURST_LIMIT", "PORTAL_CHAT_HOURLY_LIMIT"])
def test_the_two_doors_count_against_one_budget(world, monkeypatch, tier):
    monkeypatch.setattr(world.limits, tier, 4)
    world.door()
    assert world.send().status_code == 200
    world.door()
    assert world.send().status_code == 200
    assert world.send().status_code == 429, "the Workspace turns count on the sign-in"
    _door_refusal(world)
    assert (world.seen["door"], world.seen["ran"]) == (2, 2)


def test_the_workspace_streaming_door_counts_on_the_same_budget(world, monkeypatch):
    """That route starts a turn too. It counts before it reads the message, so
    each turn is stopped at that read: counted, and nothing else happens."""
    class Counted(Exception):
        pass

    def stop(_message):
        raise Counted

    monkeypatch.setattr(world.limits, "PORTAL_CHAT_BURST_LIMIT", 3)
    monkeypatch.setattr(world.portal_router, "_refuse_secret_in_message", stop)
    with pytest.raises(Counted):
        world.streaming_door()
    assert world.send().status_code == 200
    with pytest.raises(Counted):
        world.streaming_door()
    assert world.send().status_code == 429
    with pytest.raises(HTTPException) as refused:
        world.streaming_door()
    assert refused.value.status_code == 429 and re.fullmatch(DOOR_WORDS, refused.value.detail)


def test_the_budget_is_the_workspace_doors_own_keys(world):
    assert world.send().status_code == 200
    by_the_sign_in = world.buckets()
    world.limiter.clear_inprocess()
    world.door()
    assert world.buckets() == by_the_sign_in == [
        f"portal_chat:{EMAIL}:{AGENT}", f"portal_chat_hourly:{EMAIL}:{AGENT}"]


def test_the_person_is_the_accounts_email_however_it_is_written(world, monkeypatch):
    monkeypatch.setattr(world.limits, "PORTAL_CHAT_BURST_LIMIT", 2)
    world.account["email"] = "Ana@Example.COM"
    world.door(email=EMAIL)        # the Workspace door lower-cases an account's email itself
    assert world.send().status_code == 200
    assert world.send().status_code == 429


def test_another_agent_and_another_person_have_their_own_budget(world, monkeypatch):
    monkeypatch.setattr(world.limits, "PORTAL_CHAT_BURST_LIMIT", 2)
    assert [world.send().status_code for _ in range(3)] == [200, 200, 429]
    assert world.send(OTHER_AGENT).status_code == 200
    world.door(email="bob@example.com")
    world.account["email"] = "bob@example.com"
    assert [world.send().status_code for _ in range(2)] == [200, 429]


@pytest.mark.parametrize("role", ["user", "operator", "creator", "admin"])
def test_every_sign_in_counts_whatever_its_role(world, monkeypatch, role):
    monkeypatch.setattr(world.limits, "PORTAL_CHAT_BURST_LIMIT", 2)
    world.account["role"] = role
    assert [world.send().status_code for _ in range(3)] == [200, 200, 429]


def test_an_account_without_an_email_counts_on_a_key_of_its_own(world, monkeypatch):
    monkeypatch.setattr(world.limits, "PORTAL_CHAT_BURST_LIMIT", 2)
    world.account["email"] = None
    assert [world.send().status_code for _ in range(3)] == [200, 200, 429]
    assert world.buckets() == [f"portal_chat:account:7:{AGENT}", f"portal_chat_hourly:account:7:{AGENT}"]


# --------------------------------------------------------------------------- #
# What is not counted
# --------------------------------------------------------------------------- #

def test_the_other_three_routes_of_a_sign_in_are_not_counted(world):
    limit = world.limits.PORTAL_CHAT_BURST_LIMIT
    for _ in range(limit + 2):
        answers = [world.read("playbooks"), world.read("receipt?key=k"), world.read("result")]
        assert [a.status_code for a in answers] == [200, 404, 200]
    assert world.seen["other"] == 3 * (limit + 2)
    assert world.buckets() == []
    assert [world.send().status_code for _ in range(limit)] == [200] * limit


def test_a_chat_the_fence_or_the_access_check_refuses_is_not_counted(world):
    limit = world.limits.PORTAL_CHAT_BURST_LIMIT
    world.connector = {"enabled": False, "exposed_playbooks": None}
    assert {world.send().status_code for _ in range(limit + 2)} == {404}
    world.connector, world.access = {"enabled": True, "exposed_playbooks": None}, False
    assert {world.send().status_code for _ in range(limit + 2)} == {404}
    assert world.buckets() == [] and world.seen["admitted"] == 0


@pytest.mark.parametrize("principal", [
    dict(),                                                        # a browser session (JWT)
    dict(mcp_scope="user", mcp_key_id="k-1", mcp_key_name="mine"),
    dict(mcp_scope="agent", mcp_key_id="k-2", agent_name="caller"),
    dict(mcp_scope="connector", mcp_key_id="k-3", connector_agent=AGENT),
    dict(mcp_scope="oauth", mcp_key_id="k-4"),                     # a key row that says "oauth"
], ids=["session", "user-key", "agent-key", "connector-key", "key-named-oauth"])
def test_a_session_or_a_key_on_the_chat_route_is_not_counted(world, principal):
    limit = world.limits.PORTAL_CHAT_BURST_LIMIT
    _direct(world, _principal(**principal), n=limit + 2)
    assert world.seen["ran"] == limit + 2
    assert world.buckets() == []


def test_a_sign_in_through_the_handler_itself_is_counted(world, monkeypatch):
    """The same direct call as above, for the one principal that does count."""
    monkeypatch.setattr(world.limits, "PORTAL_CHAT_BURST_LIMIT", 2)
    signed_in = _principal(mcp_scope="oauth", mcp_key_id=f"signin:{GRANT}", mcp_key_name="claude.ai")
    _direct(world, signed_in, n=2)
    with pytest.raises(HTTPException) as refused:
        _direct(world, signed_in)
    assert refused.value.status_code == 429 and world.seen["ran"] == 2
