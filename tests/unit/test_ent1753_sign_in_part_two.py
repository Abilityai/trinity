"""What the core adds so a person signed in from an app can use their agents
(abilityai/trinity-enterprise#1753, public half): the list of agents the MCP
server asks for, the block of the Workspace, the four routes for a
Workspace-only account, what the connector panel is told, and an answer about
connections that still work, also from a module that cannot count them."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ent1752_sign_in_gate import (AGENT, RESOURCE, ROUTES, SECRET, api, token, world)  # noqa: E402, F401

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- #
# Which agents
# --------------------------------------------------------------------------- #

@pytest.fixture
def listing(api, monkeypatch):  # noqa: F811
    """`validate` asked with and without the list; three connectors are on."""
    api.reach, api.lists = {"atlas", "beta"}, []

    def on():
        api.lists.append(1)
        return ["atlas", "beta", "gamma"]
    monkeypatch.setattr(api.db, "list_connector_enabled_agents", on)
    monkeypatch.setattr(api.db, "email_has_agent_access", lambda agent, _email: agent in api.reach)

    def ask(query="?agents=1", bearer=None, secret=SECRET):
        from fastapi import FastAPI
        from starlette.testclient import TestClient
        import routers.mcp_keys as keys
        app = FastAPI()
        app.include_router(keys.router)
        return TestClient(app).post("/api/mcp/validate" + query, headers={
            "Authorization": f"Bearer {bearer or token()}", "X-Internal-Secret": secret})
    api.agents = ask
    return api


def test_the_list_is_the_agents_a_person_may_use_now(listing):
    assert listing.agents().json()["agents"] == ["atlas", "beta"]
    listing.reach = set()
    assert listing.agents().json()["agents"] == []


def test_the_list_is_made_only_when_it_is_asked_for(listing):
    assert "agents" not in listing.agents("").json() and listing.lists == []


def test_the_list_is_behind_the_same_proof(listing):
    assert listing.agents(secret="wrong").status_code == 401
    assert listing.agents(bearer=token("refresh")).status_code == 401
    assert listing.lists == []


@pytest.mark.parametrize("fault", ["list_connector_enabled_agents", "email_has_agent_access"])
def test_a_list_that_cannot_be_read_is_not_an_empty_or_a_shorter_one(listing, monkeypatch, fault):
    def away(*args):
        if fault == "email_has_agent_access" and args[0] != "beta":
            return True
        raise OSError("away")
    monkeypatch.setattr(listing.db, fault, away)
    answer = listing.agents()
    assert answer.status_code == 503 and answer.headers["Retry-After"]


def test_the_email_sign_in_in_the_chat_keeps_its_forgiving_list(listing, monkeypatch):
    from services import mcp_auth_service
    monkeypatch.setattr(listing.db, "list_connector_enabled_agents", lambda: (_ for _ in ()).throw(OSError()))
    assert mcp_auth_service.resolve_accessible_agents("ana@example.com") == []


# --------------------------------------------------------------------------- #
# The door
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("method, tail", ROUTES)
def test_the_four_routes_open_for_a_workspace_only_account(world, method, tail):  # noqa: F811
    assert world.account["role"] == "user"
    answer = world.call(method, f"/api/agents/{AGENT}{tail}")
    assert answer.status_code == 200, answer.text


@pytest.mark.parametrize("near", [
    dict(mcp_scope="oauth", mcp_key_id=None), dict(mcp_scope="oauth", mcp_key_id="k1"),
    dict(mcp_scope="user", mcp_key_id="signin:" + "0" * 32)])
def test_the_workspace_only_refusal_is_not_lifted_for_half_a_sign_in(near):
    from fastapi import HTTPException
    from dependencies import enforce_operator_floor
    from models import User
    request = SimpleNamespace(method="GET", scope={"path": "/api/agents", "route": None}, headers={})
    with pytest.raises(HTTPException) as refused:
        enforce_operator_floor(request, User(id=7, username="ana", role="user", **near))
    assert refused.value.detail["code"] == "workspace_only"


def test_no_access_has_a_code_and_one_answer_for_every_reason(world):  # noqa: F811
    path = f"/api/agents/{AGENT}/connector/playbooks"
    answers = []
    for connector, access in (({"enabled": False}, True), (None, True), ({"enabled": True}, False)):
        world.connector, world.access = connector, access
        answers.append(world.call("GET", path))
    assert {(a.status_code, a.text) for a in answers} == {(404, answers[0].text)}
    assert answers[0].json()["detail"]["code"] == "sign_in_no_access"


def test_a_person_blocked_in_the_workspace_is_signed_out(world):  # noqa: F811
    assert world.call().status_code == 200
    world.blocked.add("ana@example.com")
    assert world.call().status_code == 401


def test_a_block_that_cannot_be_read_signs_nobody_out(world, monkeypatch):  # noqa: F811
    from client_portal import db as portal_db
    monkeypatch.setattr(portal_db, "is_client_blocked", lambda _e: (_ for _ in ()).throw(OSError("away")))
    answer = world.call()
    assert answer.status_code == 503 and answer.headers["Retry-After"]
    assert answer.json()["detail"]["code"] == "sign_in_unavailable", "nothing ran, so trying again is safe"


# --------------------------------------------------------------------------- #
# What the panel is told
# --------------------------------------------------------------------------- #

def test_the_addresses_to_share_are_the_https_ones(world):  # noqa: F811
    from services.mcp_sign_in_gate import Address
    second = "https://tunnel.example.com/mcp"
    world.module.addresses = [Address("http://localhost:8080/mcp"), Address(RESOURCE), Address(second)]
    assert world.gate.to_share() == {"addresses": [RESOURCE, second], "readable": True, "opens_browser": False}
    world.module.addresses = []
    assert world.gate.to_share() == {"addresses": [], "readable": True, "opens_browser": False}
    world.module.addresses = OSError("away")
    assert world.gate.to_share() == {"addresses": [], "readable": False, "opens_browser": False}
    world.gate.clear_provider()
    assert world.gate.to_share() is None, "nothing to share, and nothing to explain"


@pytest.mark.parametrize("url, opens", [
    (RESOURCE, True), ("http://trinity.example.com:8080/mcp", True), ("https://TRINITY.example.com:443/mcp", True),
    ("http://localhost:8080/mcp", True), ("https://other.example.com/mcp", False), (None, False)])
def test_whether_the_shown_address_opens_the_browser_is_decided_as_at_the_door(world, url, opens):  # noqa: F811
    """By host name, as a call there is; not by comparing two spellings."""
    from services.mcp_sign_in_gate import Address
    world.module.addresses = [Address(RESOURCE), Address("http://localhost:8080/mcp")]
    assert world.gate.to_share(url)["opens_browser"] is opens


def test_a_missing_address_is_not_blamed_for_another_reason(world, monkeypatch):  # noqa: F811
    monkeypatch.delenv("INTERNAL_API_SECRET")
    assert world.gate.to_share()["readable"] is False, "the address is right; the server's secret is missing"
    monkeypatch.setenv("INTERNAL_API_SECRET", "x")
    world.module.available = lambda: False
    assert world.gate.to_share() is None, "a module that is not in use has nothing to share or explain"


def test_the_panels_status_carries_it(world, monkeypatch):  # noqa: F811
    import routers.connector as connector
    monkeypatch.setattr(world.db, "get_connector_config", lambda _a: None)
    monkeypatch.setattr(world.db, "get_connector_key_prefix", lambda _a: None)
    monkeypatch.setattr(connector, "resolve_mcp_url", lambda _r: RESOURCE)
    status = connector._status(AGENT, None)
    assert status.sign_in.model_dump() == {"addresses": [RESOURCE], "readable": True, "opens_browser": True} and status.enabled is False
    world.gate.clear_provider()
    assert connector._status(AGENT, None).sign_in is None


# --------------------------------------------------------------------------- #
# Connections that still work
# --------------------------------------------------------------------------- #

def test_the_count_is_the_modules_and_a_module_without_one_does_not_know(world):  # noqa: F811
    assert world.gate.count_for_user(7) is None, "a module from before it could count"
    world.module.count_for_user = lambda user_id: 2 if user_id == 7 else 0
    assert world.gate.count_for_user(7) == 2
    world.gate.clear_provider()
    assert world.gate.count_for_user(7) == 0


@pytest.mark.parametrize("count, says", [(lambda _u: 2, 2), (lambda _u: 0, 0), (None, None),
                                         (lambda _u: (_ for _ in ()).throw(OSError("away")), None)])
def test_a_password_change_says_how_many_still_work_and_never_fails_for_it(world, count, says):  # noqa: F811
    from services import password_service
    if count:
        world.module.count_for_user = count
    assert password_service._apps_still_connected(7) == says


# --------------------------------------------------------------------------- #
# Two first sign-ins at once
# --------------------------------------------------------------------------- #

def test_a_race_lost_on_the_username_is_the_same_lost_race(tmp_path, monkeypatch):
    """`username = email`, and which unique rule the database names first is its
    own affair: either way the winner's account is this person's."""
    import sqlite3

    from sqlalchemy.exc import IntegrityError
    monkeypatch.setenv("TRINITY_DB_PATH", str(tmp_path / "race.db"))
    import db.connection as connection
    monkeypatch.setattr(connection, "DB_PATH", str(tmp_path / "race.db"))
    from db.engine import get_engine
    from db.tables import email_whitelist, metadata, users
    metadata.create_all(get_engine(), tables=[users, email_whitelist])
    from db.email_auth import EmailAuthOperations
    from db.users import UserOperations
    ops = UserOperations()
    real = UserOperations._insert_user

    def beaten(self, conn, values):
        monkeypatch.setattr(UserOperations, "_insert_user", real)
        winner.append(ops.insert_email_user("new@example.com", "user"))
        raise IntegrityError("insert", {}, sqlite3.IntegrityError("UNIQUE constraint failed: users.username"))
    winner = []
    monkeypatch.setattr(UserOperations, "_insert_user", beaten)
    # The winner writes on its own connection, so ours must not hold the file.
    account = EmailAuthOperations(ops).get_or_create_email_user("new@example.com")
    assert account["id"] == winner[0]["id"]


def test_the_plain_account_is_role_user_and_says_who_made_it(tmp_path, monkeypatch):
    """For a page open to the internet: the allow list's role is not read, and
    only the call that made the account says so."""
    monkeypatch.setenv("TRINITY_DB_PATH", str(tmp_path / "plain.db"))
    import db.connection as connection
    monkeypatch.setattr(connection, "DB_PATH", str(tmp_path / "plain.db"))
    from db.engine import get_engine
    from db.tables import email_whitelist, metadata, users
    metadata.create_all(get_engine(), tables=[users, email_whitelist])
    from db.email_auth import EmailAuthOperations
    from db.users import UserOperations
    from db.users import EmailInUseError
    users_db = UserOperations()
    ops = EmailAuthOperations(users_db)
    monkeypatch.setattr(ops, "get_whitelist_default_role", lambda _email: "admin")
    account, made = ops.get_or_make_plain_email_user("new@example.com")
    assert (account["role"], made) == ("user", True)
    assert ops.get_or_make_plain_email_user("new@example.com") == (account, False)

    look = users_db.get_user_by_email
    seen = iter([None])
    monkeypatch.setattr(users_db, "get_user_by_email", lambda email: next(seen, look(email)))

    def lost(*_):
        raise EmailInUseError("new@example.com")
    monkeypatch.setattr(users_db, "insert_email_user", lost)
    again, made = ops.get_or_make_plain_email_user("new@example.com")
    assert (again["id"], made) == (account["id"], False), "the race was lost: somebody else made it"


def test_another_uniqueness_fault_is_still_a_fault(tmp_path, monkeypatch):
    import sqlite3

    from sqlalchemy.exc import IntegrityError
    monkeypatch.setenv("TRINITY_DB_PATH", str(tmp_path / "fault.db"))
    import db.connection as connection
    monkeypatch.setattr(connection, "DB_PATH", str(tmp_path / "fault.db"))
    from db.engine import get_engine
    from db.tables import metadata, users
    metadata.create_all(get_engine(), tables=[users])
    from db.users import UserOperations

    def broken(self, conn, values):
        raise IntegrityError("insert", {}, sqlite3.IntegrityError("NOT NULL constraint failed: users.role"))
    monkeypatch.setattr(UserOperations, "_insert_user", broken)
    with pytest.raises(IntegrityError):
        UserOperations().insert_email_user("new@example.com", "user")
