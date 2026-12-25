"""A sign-in token at the one door every credential passes
(abilityai/trinity-enterprise#1752, public half).

With no module registered nothing changes: such a token is refused like any
unknown bearer. With one, the core still decides everything that matters: the
MCP server's secret, the account, its suspension, the address the token is for,
and the four routes it opens.

Requests are real ones through FastAPI and the real `get_current_user`; the
module is a stand-in. Modules are imported inside each test, because the unit
conftest evicts `dependencies` between tests.
"""
from __future__ import annotations

import logging

import pytest
from fastapi import Depends, FastAPI
from starlette.testclient import TestClient

pytestmark = pytest.mark.unit

SECRET = "the-internal-secret"
GRANT = "0123456789abcdef0123456789abcdef"
AGENT = "atlas"
RESOURCE = "https://trinity.example.com/mcp"
ROUTES = [("POST", "/chat"), ("GET", "/connector/playbooks"),
          ("GET", "/connector/receipt"), ("GET", "/connector/result")]


def token(kind="access", grant=GRANT):
    from utils.sign_in_token import new_sign_in_token
    return new_sign_in_token(kind, grant)


class Module:
    """What a module answers. `asked` records the tokens the core showed it."""

    def __init__(self):
        from services.mcp_sign_in_gate import Address, SignIn
        self.asked, self.addresses = [], [Address(RESOURCE)]
        self.signed_in = SignIn(user_id=7, grant_id=GRANT, client_host="claude.ai",
                                resource=RESOURCE, permissions=frozenset({"agents:use"}))

    def offer(self):
        if isinstance(self.addresses, Exception):
            raise self.addresses
        return self.addresses

    def resolve(self, value):
        self.asked.append(value)
        if isinstance(self.signed_in, Exception):
            raise self.signed_in
        return self.signed_in

    def end_for_user(self, user_id):
        return 3


@pytest.fixture
def world(monkeypatch):
    """The real door on the four routes and on one other, a stand-in module, one account."""
    import database
    from dependencies import get_current_user
    from models import User
    from services import mcp_sign_in_gate as gate

    monkeypatch.setenv("INTERNAL_API_SECRET", SECRET)
    db, w = database.db, type("World", (), {})()
    w.account = {"id": 7, "username": "ana@example.com", "email": "ana@example.com",
                 "role": "user", "suspended_at": None}
    w.connector, w.access, w.key_reads = {"enabled": True}, True, []
    monkeypatch.setattr(db, "get_user_by_id", lambda uid: w.account if uid == 7 else None)
    monkeypatch.setattr(db, "get_connector_config", lambda _a: w.connector)
    monkeypatch.setattr(db, "can_user_access_agent", lambda *_a: w.access)
    monkeypatch.setattr(db, "validate_mcp_api_key", lambda t, *a, **k: w.key_reads.append(t))
    from client_portal import db as portal_db
    w.blocked = set()
    monkeypatch.setattr(portal_db, "is_client_blocked", lambda email: email in w.blocked)
    db.set_setting("terms_required", "false")
    w.db, w.gate, w.module = db, gate, Module()
    gate.register_provider(w.module)

    app = FastAPI()

    async def who(user: User = Depends(get_current_user)):
        return user.model_dump()
    for method, tail in ROUTES:
        app.add_api_route("/api/agents/{name}" + tail, who, methods=[method])
    app.add_api_route("/api/agents/{name}", who, methods=["GET", "DELETE"])
    client = TestClient(app)

    def call(method="POST", path=f"/api/agents/{AGENT}/chat", bearer=None, secret=SECRET):
        headers = {"Authorization": f"Bearer {bearer or token()}"}
        if secret is not None:
            headers["X-Internal-Secret"] = secret
        return client.request(method, path, headers=headers)
    w.call = call
    yield w
    gate.clear_provider()
    db.delete_setting("terms_required")


# --------------------------------------------------------------------------- #
# Who the token is
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("method,tail", ROUTES)
def test_the_four_routes_open_as_the_account(world, method, tail):
    answer = world.call(method, f"/api/agents/{AGENT}{tail}")
    assert answer.status_code == 200, answer.text
    user = answer.json()
    assert (user["id"], user["username"], user["role"]) == (7, "ana@example.com", "user")
    assert user["mcp_scope"] == "oauth"
    assert (user["mcp_key_id"], user["mcp_key_name"]) == (f"signin:{GRANT}", "claude.ai")
    assert not user["agent_name"] and not user["connector_agent"] and not user["interactive_session"]


def test_the_key_table_is_never_asked(world):
    world.call()
    world.module.signed_in = None
    world.call()
    world.gate.clear_provider()
    world.call()
    assert world.key_reads == []


# --------------------------------------------------------------------------- #
# Who is refused, and how
# --------------------------------------------------------------------------- #

def test_without_a_module_the_token_is_an_unknown_bearer(world):
    world.gate.clear_provider()
    assert world.call().status_code == 401


@pytest.mark.parametrize("secret", [None, "", "wrong", "secr\u00e9t".encode()])
def test_a_token_counts_only_with_the_mcp_servers_secret(world, secret):
    assert world.call(secret=secret).status_code == 401
    assert world.module.asked == []


@pytest.mark.parametrize("bearer", [
    "trinity_sit_", "trinity_sit_a_short", f"trinity_sit_a_{GRANT}_tooshort"])
def test_a_damaged_token_is_401_and_never_reaches_the_module(world, bearer):
    assert world.call(bearer=bearer).status_code == 401
    assert world.module.asked == []


def test_a_refresh_token_is_not_an_access_token(world):
    assert world.call(bearer=token("refresh")).status_code == 401
    assert world.module.asked == []


def test_a_token_the_module_does_not_know_is_401(world):
    world.module.signed_in = None
    assert world.call().status_code == 401


def test_a_module_that_cannot_say_is_503_not_signed_out(world):
    world.module.signed_in = RuntimeError("database is gone: trinity_sit_a_secret")
    answer = world.call()
    assert answer.status_code == 503
    assert answer.headers["Retry-After"]
    assert "database" not in answer.text and "trinity_sit" not in answer.text


def test_an_offer_that_cannot_be_read_is_503(world):
    world.module.addresses = RuntimeError("no")
    assert world.call().status_code == 503


def test_a_token_for_an_address_we_no_longer_use_is_401(world):
    from services.mcp_sign_in_gate import Address
    world.module.addresses = [Address("https://new.example.com/mcp")]
    assert world.call().status_code == 401


def test_a_token_ends_with_the_offer(world):
    world.module.addresses = []
    assert world.call().status_code == 401


def test_a_grant_the_module_names_must_be_the_tokens_own(world):
    other = "f" * 32
    assert world.call(bearer=token(grant=other)).status_code == 401


def test_a_suspended_or_deleted_account_is_401(world):
    world.account["suspended_at"] = "2026-12-17T00:00:00Z"
    assert world.call().status_code == 401
    world.account = None
    assert world.call().status_code == 401


# --------------------------------------------------------------------------- #
# What it opens
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("role", ["user", "operator", "creator", "admin"])
@pytest.mark.parametrize("method", ["GET", "DELETE"])
def test_any_other_route_is_refused_with_the_fences_own_code(world, role, method):
    world.account["role"] = role
    answer = world.call(method, f"/api/agents/{AGENT}")
    assert answer.status_code == 403
    assert answer.json()["detail"]["code"] == "sign_in_route_not_allowed"


@pytest.mark.parametrize("method,path", [
    ("GET", f"/api/agents/{AGENT}/chat"),
    ("POST", f"/api/agents/{AGENT}/connector/receipt"),
    ("POST", f"/api/agents/{AGENT}/chat/"),
    ("POST", f"/api/agents/{AGENT}/x/chat"),
    ("POST", f"/api/agents//chat"),
    ("POST", f"/x/api/agents/{AGENT}/chat"),
])
def test_the_fence_matches_whole_paths_and_methods(world, method, path):
    from starlette.requests import Request
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as refused:
        world.gate.enforce_routes(Request({"type": "http", "method": method, "path": path,
                                           "headers": []}),
                                  "ana@example.com", frozenset({"agents:use"}))
    assert refused.value.status_code == 403


@pytest.mark.parametrize("permissions", [frozenset(), frozenset({"agents:manage"})])
def test_a_permission_the_core_does_not_know_opens_nothing(world, permissions):
    world.module.signed_in = world.module.signed_in._replace(permissions=permissions)
    assert world.call().status_code == 403


@pytest.mark.parametrize("change", [
    lambda w: setattr(w, "connector", None),
    lambda w: setattr(w, "connector", {"enabled": False}),
    lambda w: setattr(w, "access", False),
])
def test_a_connector_that_is_off_reads_like_no_such_agent(world, change):
    change(world)
    answer = world.call("GET", f"/api/agents/{AGENT}/connector/playbooks")
    assert (answer.status_code, answer.json()) == (
        404, {"detail": {"code": "sign_in_no_access", "message": "Agent not found"}})


def test_the_workspace_only_refusal_is_skipped_for_this_scope_only(world, monkeypatch):
    """An MCP key whose free-text scope says `oauth` is not a sign-in."""
    monkeypatch.setattr(world.db, "validate_mcp_api_key", lambda *_a, **_k: {
        "scope": "oauth", "agent_name": None, "key_id": "k1", "key_name": "k",
        "user_id": "ana@example.com", "user_email": None})
    monkeypatch.setattr(world.db, "get_user_by_username", lambda *_a, **_k: world.account)
    answer = world.call(bearer="trinity_mcp_abc")
    assert answer.status_code in (401, 403)
    world.account["role"] = "admin"
    assert world.call("DELETE", f"/api/agents/{AGENT}", bearer="trinity_mcp_abc").status_code == 401


def test_terms_that_are_due_refuse_a_workspace_only_person(world):
    world.db.set_setting("terms_required", "true")
    answer = world.call()
    assert answer.status_code == 403 and answer.json()["detail"]["code"] == "terms_required"


# --------------------------------------------------------------------------- #
# The lists this scope is NOT in
# --------------------------------------------------------------------------- #

def test_a_signed_in_person_is_neither_interactive_nor_a_person_nor_an_admin(world):
    from fastapi import HTTPException
    import dependencies as deps
    from models import User
    from utils.sign_in_token import grant_ref
    user = User(id=1, username="root", role="admin", mcp_scope="oauth",
                mcp_key_id=grant_ref(GRANT), mcp_key_name="claude.ai")
    assert "oauth" not in deps.ADMIN_GATE_SCOPES and "oauth" not in deps.PERSON_SCOPES
    assert not deps.is_interactive_principal(user) and not deps.is_person_principal(user)
    assert deps._act_as_refusal(user)
    for gate in (deps.assert_admin, deps.require_admin, deps.reject_non_person_principal,
                 deps.reject_non_interactive_principal):
        with pytest.raises(HTTPException) as refused:
            gate(user)
        assert refused.value.status_code == 403


def test_a_signed_in_person_is_held_to_what_a_connector_may_send(world):
    from models import ChatMessageRequest, User
    from services import connector_service
    from utils.sign_in_token import grant_ref
    user = User(id=7, username="a", mcp_scope="oauth", mcp_key_id=grant_ref(GRANT))
    assert connector_service.is_connector_principal(user)
    for scope, key_id in (("user", "k1"), ("oauth", "k1"), ("user", grant_ref(GRANT))):
        assert not connector_service.is_connector_principal(
            User(id=7, username="a", mcp_scope=scope, mcp_key_id=key_id))
    assert connector_service.refused_chat_fields(ChatMessageRequest(message="x", wake=True))


def test_a_signed_in_person_cannot_arm_a_report_or_inherit_a_channel(world, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    import services.chat_execution_service as chat
    from models import User
    from utils.sign_in_token import grant_ref
    user = User(id=7, username="a", mcp_scope="oauth", mcp_key_id=grant_ref(GRANT))
    mine = SimpleNamespace(id="p1", agent_name=AGENT, source_agent_name=None, source_user_id=7,
                           status="running", source_channel="slack", source_channel_id="C1",
                           source_thread_id="t", source_channel_agent=AGENT, triggered_by="mcp")
    monkeypatch.setattr(world.db, "get_execution", lambda _id: mine)
    monkeypatch.setattr(world.db, "can_user_share_agent", lambda *_a: True)
    with pytest.raises(chat.ChatDispatchError) as refused:
        asyncio.run(chat.arm_chat_report_back(name=AGENT, execution_id="e1", request=None,
                                              current_user=user))
    assert refused.value.status_code == 403
    parent = SimpleNamespace(parent_execution_id="p1", inherit_channel_context=True)
    assert chat._inherited_channel_context(parent, current_user=user) == chat._NO_INHERITED_CONTEXT
    own_key = User(id=7, username="a", mcp_scope="user", mcp_key_id="k1")
    assert chat._inherited_channel_context(parent, current_user=own_key)[0] == "slack"


# --------------------------------------------------------------------------- #
# The addresses
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("url,resource,origin,metadata", [
    ("https://Trinity.Example.com:443/mcp/", "https://trinity.example.com/mcp",
     "https://trinity.example.com",
     "https://trinity.example.com/.well-known/oauth-protected-resource/mcp"),
    ("https://t.example.com:8443/a/mcp", "https://t.example.com:8443/a/mcp",
     "https://t.example.com:8443",
     "https://t.example.com:8443/.well-known/oauth-protected-resource/a/mcp"),
    # On this computer the pages come from the backend's own port.
    ("http://localhost:8080/mcp", "http://localhost:8080/mcp", "http://localhost:8000",
     "http://localhost:8000/.well-known/oauth-protected-resource/mcp"),
    ("http://127.0.0.1:8080/mcp", "http://127.0.0.1:8080/mcp", "http://127.0.0.1:8000",
     "http://127.0.0.1:8000/.well-known/oauth-protected-resource/mcp"),
    ("http://[::1]:8080/mcp", "http://[::1]:8080/mcp", "http://[::1]:8000",
     "http://[::1]:8000/.well-known/oauth-protected-resource/mcp"),
])
def test_an_address_and_where_its_pages_are(url, resource, origin, metadata):
    from services.mcp_sign_in_gate import Address
    address = Address.parse(url)
    assert (address.resource, address.origin, address.metadata_url) == (resource, origin, metadata)


@pytest.mark.parametrize("url", [
    "", None, "http://trinity.example.com/mcp", "http://10.0.0.5:8080/mcp", "ftp://x/mcp",
    "https:///mcp", "https://user:pw@x.example.com/mcp", "https://x.example.com/mcp?a=1",
    "https://x.example.com/mcp#f", "https://x.example.com/other", "https://x.example.com:bad/mcp",
    "https://x.example.com/mcp\r\nX: 1", "http://localhost.evil.example/mcp",
    'https://x.example.com/"/mcp',
])
def test_an_address_sign_in_cannot_use(url):
    from services.mcp_sign_in_gate import Address
    assert Address.parse(url) is None


@pytest.mark.parametrize("stored,frontend,chat,expected", [
    ("https://mcp.example.com/mcp", "https://t.example.com", "", "https://mcp.example.com/mcp"),
    (None, "https://t.example.com/", "https://c.example.com", "https://t.example.com/mcp"),
    (None, "", "https://c.example.com", "https://c.example.com/mcp"),
    (None, "http://localhost", "https://c.example.com", "https://c.example.com/mcp"),
    (None, "http://localhost", "", "http://localhost/mcp"),
    (None, "http://t.example.com", "", None),
    (None, "", "", None),
    # What an admin stored is the address people type. It is never swapped for another.
    ("http://t.example.com:8080/mcp", "https://t.example.com", "", None),
])
def test_the_main_address_comes_from_settings_never_from_a_request(
        world, monkeypatch, stored, frontend, chat, expected):
    import config
    from services.settings_service import settings_service
    if stored:
        world.db.set_setting("mcp_external_url", stored)
    monkeypatch.setattr(config, "FRONTEND_URL", frontend)
    monkeypatch.setattr(settings_service, "get_public_chat_url", lambda: chat)
    try:
        address = world.gate.main_address()
        assert (address and address.resource) == expected
    finally:
        world.db.delete_setting("mcp_external_url")


def test_a_request_host_only_chooses_from_the_offer(world):
    from services.mcp_sign_in_gate import Address
    a, b = Address("https://a.example.com/mcp"), Address("https://b.example.com/mcp")
    world.module.addresses = [a, b]
    assert world.gate.offered_at("B.example.com:443") == b
    assert world.gate.offered_at("a.example.com") == a
    for host in ("evil.example.com", "", None, "a.example.com.evil.test", "a.example.com/x"):
        assert world.gate.offered_at(host) is None


def test_two_addresses_on_one_host_name_are_one(world):
    from services.mcp_sign_in_gate import Address
    first, second = Address("https://a.example.com/mcp"), Address("https://a.example.com:8443/mcp")
    world.module.addresses = [first, second]
    assert world.gate.offer() == [first]


def test_no_module_no_secret_or_no_address_is_no_offer(world, monkeypatch, caplog):
    world.module.addresses = []
    with caplog.at_level(logging.WARNING):
        assert world.gate.offer() == []
    world.module.addresses = [world.gate.Address(RESOURCE)]
    monkeypatch.delenv("INTERNAL_API_SECRET")
    with caplog.at_level(logging.WARNING):
        assert world.gate.offer() == world.gate.offer() == []
    assert sum("INTERNAL_API_SECRET" in r.getMessage() for r in caplog.records) == 1
    world.gate.clear_provider()
    assert world.gate.offer() == []


# --------------------------------------------------------------------------- #
# What the MCP server asks
# --------------------------------------------------------------------------- #

@pytest.fixture
def api(world, monkeypatch):
    """The real validate and external-access routes."""
    import routers.internal as internal
    import routers.mcp_keys as keys
    from services import settings_service
    monkeypatch.setattr(settings_service, "is_mcp_external_access_enabled", lambda: (True, "settings"))
    app = FastAPI()
    app.include_router(keys.router)
    app.include_router(internal.router)
    client = TestClient(app)

    def validate(bearer=None, secret=SECRET):
        return client.post("/api/mcp/validate", headers={
            "Authorization": f"Bearer {bearer or token()}", "X-Internal-Secret": secret})
    world.validate = validate
    world.ask = lambda: client.get("/api/internal/mcp-external-access",
                                   headers={"X-Internal-Secret": SECRET})
    return world


def test_validate_answers_a_sign_in_like_a_key(api):
    answer = api.validate()
    assert answer.status_code == 200
    assert answer.json() == {
        "valid": True, "key_id": f"signin:{GRANT}", "user_id": "ana@example.com",
        "user_email": "ana@example.com", "key_name": "claude.ai", "agent_name": None,
        "scope": "oauth", "user_role": "user"}
    assert api.key_reads == []


def test_validate_refuses_what_the_door_refuses(api):
    assert api.validate(secret="wrong").status_code == 401
    assert api.validate(bearer=token("refresh")).status_code == 401
    api.account["suspended_at"] = "2026-12-17T00:00:00Z"
    assert api.validate().status_code == 401


def test_validate_says_try_again_when_the_module_cannot_say(api):
    api.module.signed_in = RuntimeError("no")
    answer = api.validate()
    assert answer.status_code == 503 and answer.headers["Retry-After"]


def test_validate_signs_a_person_out_when_new_terms_are_due(api):
    """401, so the app refreshes, is refused, and opens the sign-in page, where the
    terms are shown. A 403 would leave it connected to something that never works."""
    api.db.set_setting("terms_required", "true")
    assert api.validate().status_code == 401
    api.account["role"] = "operator"      # not asked over a key either
    assert api.validate().status_code == 200


def test_the_mcp_server_learns_where_sign_in_is_offered(api):
    from services.mcp_sign_in_gate import Address
    api.module.addresses = [Address(RESOURCE), Address("http://localhost:8080/mcp")]
    assert api.ask().json()["sign_in"] == [
        {"host": "trinity.example.com", "resource": RESOURCE,
         "metadata_url": "https://trinity.example.com/.well-known/oauth-protected-resource/mcp"},
        {"host": "localhost", "resource": "http://localhost:8080/mcp",
         "metadata_url": "http://localhost:8000/.well-known/oauth-protected-resource/mcp"}]


def test_not_offered_and_not_known_are_two_answers(api):
    api.module.addresses = RuntimeError("no")
    answer = api.ask()
    assert answer.status_code == 200 and answer.json()["sign_in"] is None
    assert answer.json()["enabled"] is True
    api.gate.clear_provider()
    assert api.ask().json()["sign_in"] == []


def test_the_stored_address_has_one_validator(world):
    """Tokens are issued for this address, so the generic route cannot store one
    the settings page would refuse."""
    import asyncio
    from types import SimpleNamespace
    from fastapi import HTTPException
    import routers.settings.generic as generic
    from database import SystemSettingUpdate
    from models import User
    admin, request = User(id=1, username="root", role="admin"), SimpleNamespace(
        client=None, scope={"path": "/"}, state=SimpleNamespace(), headers={})

    def put(value):
        return asyncio.run(generic.update_setting("mcp_external_url", SystemSettingUpdate(value=value),
                                                  request, admin))
    for bad in ("javascript:alert(1)", "https://x.example.com/other", "x"):
        with pytest.raises(HTTPException) as refused:
            put(bad)
        assert refused.value.status_code == 422
    try:
        assert put("https://x.example.com/mcp/ ").value == "https://x.example.com/mcp"
    finally:
        world.db.delete_setting("mcp_external_url")


# --------------------------------------------------------------------------- #
# Ending a person's sign-ins
# --------------------------------------------------------------------------- #

def test_ending_a_persons_sign_ins_is_the_modules_work(world):
    assert world.gate.end_for_user(7) == 3
    world.gate.clear_provider()
    assert world.gate.end_for_user(7) == 0
