"""One-time connect codes: the routes, gates and audit (ent#1912, CP2).

The app is built from ``routers.mcp_connect`` alone (never ``import main``).
The person gate is the real ``require_interactive`` over a stand-in
``get_current_user`` that applies the real operator floor; Redis is fakeredis
with a real Lua engine; keys are minted by the real ``McpKeyOperations`` on a
temp SQLite database.
"""

from __future__ import annotations

import importlib
import logging
import secrets
import sys
import time

import fakeredis
import jwt
import module_split_guard
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import dependencies
from config import ALGORITHM, SECRET_KEY
from models import User
from services import mcp_connect_service as svc
from services import rate_limiter, settings_service

pytestmark = pytest.mark.unit

_AUDIT = "services.platform_audit_service"
route = None  # bound by ``_router`` below, with the real audit service in force


@pytest.fixture(autouse=True)
def _router(monkeypatch):
    """Import the router while the real audit service is the one in sys.modules.

    A neighbour file collected earlier in the same process may have left a
    file-less stand-in for the audit service in sys.modules (CI shuffles file
    order); this router writes real audit event types, so it needs the real one.
    The eviction goes through the guard, so teardown puts the neighbour's
    stand-in back.

    The unit conftest pops ``dependencies`` around every test, so the router
    is evicted too (through the guard) and re-imported beside the fresh
    ``dependencies`` the tests patch and override: both see one copy.
    """
    global route, dependencies, rate_limiter, settings_service, svc, User
    stand_in = sys.modules.get(_AUDIT)
    if stand_in is not None and not getattr(stand_in, "__file__", None):
        module_split_guard.evict(monkeypatch, _AUDIT)
    module_split_guard.evict(monkeypatch, "routers.mcp_connect")
    dependencies = importlib.import_module("dependencies")
    route = importlib.import_module("routers.mcp_connect")
    rate_limiter = route.rate_limiter
    settings_service = route.settings_service
    svc = route.connect
    User = route.User
    return route


TAG = svc.instance_tag("install-under-test")
FOREIGN_TAG = svc.instance_tag("elsewhere")
ISSUE = "/api/mcp/connect-codes"
EXCHANGE = "/api/mcp/connect"


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


class _Db:
    """The three ``db`` calls the router makes, on the real db-layer classes."""

    def __init__(self, users_ops, key_ops):
        self._users = users_ops
        self._keys = key_ops

    def get_user_by_username(self, username):
        return self._users.get_user_by_username(username)

    def create_mcp_api_key(self, username, key_data):
        return self._keys.create_mcp_api_key(username, key_data)

    def get_setting_value(self, _key, default=None):
        return default


@pytest.fixture
def sqlite_db(tmp_path, monkeypatch):
    db_file = tmp_path / "connect.db"
    monkeypatch.setenv("TRINITY_DB_PATH", str(db_file))
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{db_file}")
    import db.engine as engine_mod
    from db.mcp_keys import McpKeyOperations
    from db.tables import mcp_api_keys, metadata, users
    from db.users import UserOperations
    from sqlalchemy import insert

    engine_mod.dispose_engines()
    engine = engine_mod.get_engine()
    metadata.create_all(engine, tables=[users, mcp_api_keys])
    with engine.begin() as conn:
        for uid, name, role in ((1, "ada", "creator"), (2, "wren", "user"), (3, "admin", "admin")):
            conn.execute(insert(users).values(
                id=uid, username=name, role=role, email=f"{name}@example.com",
                created_at="t", updated_at="t"))
    fake = _Db(UserOperations(), McpKeyOperations(UserOperations()))
    fake.engine = engine
    monkeypatch.setattr(route, "db", fake)
    yield fake
    engine_mod.dispose_engines()


def _keys(sqlite_db):
    from db.tables import mcp_api_keys
    from sqlalchemy import select

    with sqlite_db.engine.connect() as conn:
        return [dict(r) for r in conn.execute(select(mcp_api_keys)).mappings()]


def _set_role(sqlite_db, username, **values):
    from db.tables import users
    from sqlalchemy import update

    with sqlite_db.engine.begin() as conn:
        conn.execute(update(users).where(users.c.username == username).values(**values))


@pytest.fixture
def redis_client(monkeypatch):
    client = fakeredis.FakeRedis(server=fakeredis.FakeServer(), decode_responses=True)
    monkeypatch.setattr(svc, "_redis", lambda: client)
    monkeypatch.setattr(svc, "instance_tag", lambda seed=None, mint=False: TAG)
    monkeypatch.setattr(dependencies, "get_breaker_redis", lambda: client)
    monkeypatch.setattr(rate_limiter, "_get_redis", lambda: None)
    rate_limiter.clear_inprocess()
    yield client
    rate_limiter.clear_inprocess()


@pytest.fixture
def switch(monkeypatch):
    state = {"on": True}

    def read():
        if state["on"] is None:
            raise RuntimeError("settings unreadable")
        return bool(state["on"]), "settings"

    monkeypatch.setattr(settings_service, "is_mcp_external_access_enabled", read)
    return state


@pytest.fixture
def audit(monkeypatch):
    rows = []

    async def log(*args, **kwargs):
        rows.append(kwargs)
        return "evt"

    monkeypatch.setattr(route.platform_audit_service, "log", log)
    return rows


PRINCIPALS = {
    "ada": dict(id=1, username="ada", role="creator"),
    "wren": dict(id=2, username="wren", role="user"),
    "ada-user-key": dict(id=1, username="ada", role="creator", mcp_scope="user"),
    "ada-agent-key": dict(id=1, username="ada", role="creator", mcp_scope="agent", agent_name="bot"),
}


@pytest.fixture
def app(sqlite_db, redis_client, switch, audit, monkeypatch):
    monkeypatch.setattr(route, "resolve_mcp_url", lambda request: "http://testserver/mcp")
    application = FastAPI()
    application.include_router(route.router)

    def current_user(request: Request) -> User:
        user = User(**PRINCIPALS[request.headers.get("x-as", "ada")])
        dependencies.enforce_operator_floor(request, user)
        return user

    application.dependency_overrides[dependencies.get_current_user] = current_user
    return application


@pytest.fixture
def client(app):
    return TestClient(app)


def _session(username="ada", *, iat_ms=None):
    now_ms = iat_ms if iat_ms is not None else int(time.time() * 1000)
    token = jwt.encode(
        {"sub": username, "jti": secrets.token_urlsafe(8), "iat": now_ms // 1000,
         "iat_ms": now_ms, "exp": now_ms // 1000 + 3600},
        SECRET_KEY, algorithm=ALGORITHM,
    )
    return {"Authorization": f"Bearer {token}", "x-as": username}


def _issue(client, **kw):
    resp = client.post(ISSUE, json={}, headers=_session(**kw))
    assert resp.status_code == 200, resp.text
    return resp.json()


def _exchange(client, code, name="ada-laptop", **extra):
    return client.post(EXCHANGE, json={"code": code, "computer_name": name, **extra})


def _code(resp):
    return resp.json()["detail"]["code"]


# ---------------------------------------------------------------------------
# Issue
# ---------------------------------------------------------------------------


class TestIssue:
    def test_session_gets_a_code_line_and_no_store(self, client, redis_client):
        resp = client.post(ISSUE, json={}, headers=_session())
        assert resp.status_code == 200
        body = resp.json()
        assert body["code"].startswith(TAG + "-")
        assert body["expires_in_seconds"] == 600
        assert body["code"] in body["line"] and "/api/mcp/connect/instructions" in body["line"]
        assert body["shortcut"].endswith(body["code"])
        assert resp.headers["cache-control"] == "no-store"
        assert redis_client.exists(f"mcpconnect:live:{svc.code_hash(body['code'])}")

    @pytest.mark.parametrize("who", ["ada-user-key", "ada-agent-key"])
    def test_a_key_is_refused(self, client, who, redis_client):
        resp = client.post(ISSUE, json={}, headers={**_session(), "x-as": who})
        assert resp.status_code == 403
        assert not redis_client.keys("mcpconnect:*")

    def test_workspace_only_person_refused_by_name(self, client, redis_client):
        resp = client.post(ISSUE, json={}, headers=_session("wren"))
        assert resp.status_code == 403
        assert _code(resp) == "workspace_only"
        assert not redis_client.keys("mcpconnect:*")

    def test_switch_off_refused_and_nothing_stored(self, client, switch, redis_client):
        switch["on"] = False
        resp = client.post(ISSUE, json={}, headers=_session())
        assert resp.status_code == 403
        assert _code(resp) == "external_mcp_access_off"
        assert "Settings → MCP Keys" in resp.json()["detail"]["message"]
        assert not redis_client.keys("mcpconnect:*")

    def test_rate_limited_after_five(self, client):
        for _ in range(5):
            _issue(client)
        resp = client.post(ISSUE, json={}, headers=_session())
        assert resp.status_code == 429
        assert _code(resp) == "connect_rate_limited"
        assert int(resp.headers["retry-after"]) >= 1

    def test_redis_down_is_503(self, client, monkeypatch):
        monkeypatch.setattr(svc, "_redis", lambda: None)
        resp = client.post(ISSUE, json={}, headers=_session())
        assert resp.status_code == 503
        assert _code(resp) == "connect_unavailable"

    def test_audit_row_carries_a_ref_not_the_code(self, client, audit):
        body = _issue(client)
        rows = [r for r in audit if r["event_action"] == "connect_code_issue"]
        assert len(rows) == 1
        assert rows[0]["details"]["code_ref"] == svc.code_hash(body["code"])[:8]
        assert body["code"] not in repr(rows)
        assert svc.code_hash(body["code"]) not in repr(rows)


# ---------------------------------------------------------------------------
# Exchange
# ---------------------------------------------------------------------------


class TestExchange:
    def test_happy_path_mints_exactly_one_user_key(self, client, sqlite_db, audit):
        code = _issue(client)["code"]
        resp = _exchange(client, code, scope="ops", username="admin", owner="admin")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert resp.headers["cache-control"] == "no-store"
        assert body["api_key"].startswith("trinity_mcp_")
        assert body["key_name"] == "ada-laptop"
        assert body["connected_as"] == "ada"
        assert body["mcp_url"] == "http://testserver/mcp"
        assert (body["server_name"], body["transport"]) == ("trinity", "http")

        keys = _keys(sqlite_db)
        assert len(keys) == 1
        key = keys[0]
        assert key["scope"] == "user"
        assert key["user_id"] == 1
        assert key["name"] == "ada-laptop"
        assert key["description"] == "Connected with a one-time code"
        assert key["agent_name"] is None

        actions = [r["event_action"] for r in audit]
        assert actions == ["connect_code_issue", "connect_code_exchange", "key_create"]
        exch = audit[1]
        assert exch["details"]["key_id"] == body["key_id"]
        assert exch["details"]["computer_name"] == "ada-laptop"
        assert audit[2]["details"]["source"] == "connect_code"
        assert body["api_key"] not in repr(audit) and code not in repr(audit)

    @pytest.mark.parametrize("override", [None, "https://mcp.example.com/mcp"])
    def test_mcp_url_is_what_resolve_mcp_url_really_returns(self, client, monkeypatch, override):
        """CP2 stubbed ``resolve_mcp_url``; this runs the real one, both branches."""
        from routers.settings import mcp_url as mcp_url_mod

        class _Settings:
            def get_setting_value(self, key, default=None):
                return override if key == mcp_url_mod.MCP_URL_SETTING_KEY else default

        monkeypatch.setattr(mcp_url_mod, "db", _Settings())
        monkeypatch.delenv("MCP_BIND_ADDRESS", raising=False)
        monkeypatch.setattr(route, "resolve_mcp_url", mcp_url_mod.resolve_mcp_url)
        code = _issue(client)["code"]
        resp = _exchange(client, code)
        assert resp.status_code == 200, resp.text
        expected = override or "http://testserver:8080/mcp"
        assert resp.json()["mcp_url"] == expected

        probe = FastAPI()

        @probe.get("/probe")
        def _probe(request: Request):
            return {"url": mcp_url_mod.resolve_mcp_url(request)}

        assert TestClient(probe).get("/probe").json()["url"] == resp.json()["mcp_url"]

    def test_second_exchange_is_used(self, client, sqlite_db, audit):
        code = _issue(client)["code"]
        assert _exchange(client, code).status_code == 200
        resp = _exchange(client, code)
        assert resp.status_code == 410 and _code(resp) == "connect_code_used"
        assert len(_keys(sqlite_db)) == 1
        refused = [r for r in audit if r["event_action"] == "connect_code_refused"]
        assert refused and refused[-1]["details"]["reason"] == "connect_code_used"

    def test_replaced_code(self, client, sqlite_db):
        first = _issue(client)["code"]
        _issue(client)
        resp = _exchange(client, first)
        assert resp.status_code == 410 and _code(resp) == "connect_code_replaced"
        assert _keys(sqlite_db) == []

    def test_expired_code(self, client, sqlite_db, redis_client):
        code = _issue(client)["code"]
        redis_client.delete(f"mcpconnect:live:{svc.code_hash(code)}")
        resp = _exchange(client, code)
        assert resp.status_code == 410 and _code(resp) == "connect_code_expired"
        assert _keys(sqlite_db) == []

    def test_unknown_code_is_not_audited(self, client, sqlite_db, audit):
        resp = _exchange(client, svc.generate_code(TAG))
        assert resp.status_code == 400 and _code(resp) == "connect_code_unknown"
        assert audit == [] and _keys(sqlite_db) == []

    @pytest.mark.parametrize("bad", ["nope", 42, None, "x" * 200])
    def test_malformed_code(self, client, sqlite_db, audit, bad):
        resp = client.post(EXCHANGE, json={"code": bad, "computer_name": "box"})
        assert resp.status_code == 400 and _code(resp) == "connect_code_malformed"
        assert audit == [] and _keys(sqlite_db) == []

    def test_other_instance(self, client, sqlite_db, audit):
        resp = _exchange(client, svc.generate_code(FOREIGN_TAG))
        assert resp.status_code == 400 and _code(resp) == "connect_code_other_instance"
        assert audit == [] and _keys(sqlite_db) == []

    @pytest.mark.parametrize("name", ["", "   ", "a" * 65, "box<script>", "tab\there", 7])
    def test_bad_computer_name_does_not_spend_the_code(self, client, sqlite_db, name):
        code = _issue(client)["code"]
        resp = _exchange(client, code, name=name)
        assert resp.status_code == 422 and _code(resp) == "computer_name_invalid"
        assert _keys(sqlite_db) == []
        assert _exchange(client, code).status_code == 200  # still live

    def test_switch_off_does_not_spend_the_code(self, client, sqlite_db, switch):
        code = _issue(client)["code"]
        switch["on"] = False
        resp = _exchange(client, code)
        assert resp.status_code == 403 and _code(resp) == "external_mcp_access_off"
        assert _keys(sqlite_db) == []
        switch["on"] = True
        assert _exchange(client, code).status_code == 200

    def test_switch_off_exchange_says_nothing_of_who_set_it(
        self, client, sqlite_db, switch, monkeypatch
    ):
        """Unauthenticated: one generic sentence. The signed-in issue route
        names the feature that set the switch; the exchange never does."""
        monkeypatch.setattr(settings_service, "parse_mcp_external_access_mark", lambda raw: {"by": "x"})
        monkeypatch.setattr(
            settings_service, "mcp_external_access_mark_feature", lambda mark, *names: "Feature Zed"
        )
        code = _issue(client)["code"]
        switch["on"] = False
        issued = client.post(ISSUE, json={}, headers=_session())
        assert "Feature Zed" in issued.json()["detail"]["message"]  # the signed-in route names it
        resp = _exchange(client, code)
        assert resp.status_code == 403 and _code(resp) == "external_mcp_access_off"
        message = resp.json()["detail"]["message"]
        assert message == route._MESSAGES["external_mcp_access_off"]
        assert "Feature Zed" not in resp.text and "set by" not in resp.text

    def test_switch_unreadable_is_503(self, client, sqlite_db, switch):
        code = _issue(client)["code"]
        switch["on"] = None
        resp = _exchange(client, code)
        assert resp.status_code == 503 and _code(resp) == "external_mcp_access_unverified"
        assert _keys(sqlite_db) == []

    def test_sign_out_everywhere_revokes_a_live_code(self, client, sqlite_db):
        code = _issue(client, iat_ms=int(time.time() * 1000) - 5000)["code"]
        assert dependencies.revoke_user_sessions("ada") is True
        resp = _exchange(client, code)
        assert resp.status_code == 403 and _code(resp) == "connect_code_revoked"
        assert _keys(sqlite_db) == []

    def test_sign_out_of_the_issuing_session_revokes(self, client, sqlite_db):
        headers = _session()
        code = client.post(ISSUE, json={}, headers=headers).json()["code"]
        claims = jwt.decode(headers["Authorization"].split()[1], SECRET_KEY, algorithms=[ALGORITHM])
        dependencies.revoke_token_jti(claims["jti"], claims["exp"])
        resp = _exchange(client, code)
        assert resp.status_code == 403 and _code(resp) == "connect_code_revoked"
        assert _keys(sqlite_db) == []

    def test_suspended_person(self, client, sqlite_db):
        code = _issue(client)["code"]
        _set_role(sqlite_db, "ada", suspended_at="2026-12-25T00:00:00Z")
        resp = _exchange(client, code)
        assert resp.status_code == 403 and _code(resp) == "connect_code_revoked"
        assert _keys(sqlite_db) == []

    def test_username_now_names_a_different_person(self, client, sqlite_db):
        """The issuer's username was re-used by another user id: the code is dead.

        The row is found by username, so only the owner-id match tells the
        re-created account apart from the one that asked for the code."""
        code = _issue(client)["code"]
        _set_role(sqlite_db, "ada", id=9)
        resp = _exchange(client, code)
        assert resp.status_code == 403 and _code(resp) == "connect_code_revoked"
        assert _keys(sqlite_db) == []

    def test_demoted_to_workspace_only(self, client, sqlite_db):
        code = _issue(client)["code"]
        _set_role(sqlite_db, "ada", role="user")
        resp = _exchange(client, code)
        assert resp.status_code == 403 and _code(resp) == "workspace_only"
        assert _keys(sqlite_db) == []

    def test_mint_failure_is_500_and_the_code_stays_spent(self, client, sqlite_db, monkeypatch):
        code = _issue(client)["code"]
        monkeypatch.setattr(sqlite_db, "create_mcp_api_key", lambda *a, **k: None)
        resp = _exchange(client, code)
        assert resp.status_code == 500 and _code(resp) == "connect_failed"
        assert _code(_exchange(client, code)) == "connect_code_used"

    def test_ip_budget(self, client):
        for _ in range(10):
            client.post(EXCHANGE, json={"code": "nope", "computer_name": "box"})
        resp = client.post(EXCHANGE, json={"code": "nope", "computer_name": "box"})
        assert resp.status_code == 429 and _code(resp) == "connect_rate_limited"

    def test_redis_down_is_503(self, client, monkeypatch):
        code = svc.generate_code(TAG)
        monkeypatch.setattr(svc, "_redis", lambda: None)
        resp = _exchange(client, code)
        assert resp.status_code == 503 and _code(resp) == "connect_unavailable"


class TestIssueRealAuth:
    """The issue route behind the REAL ``get_current_user`` (no override)."""

    @pytest.fixture
    def real_client(self, sqlite_db, redis_client, switch, audit):
        application = FastAPI()
        application.include_router(route.router)
        return TestClient(application)

    @staticmethod
    def _forged():
        now = int(time.time())
        return jwt.encode(
            {"sub": "ada", "jti": "forged", "iat": now, "iat_ms": now * 1000, "exp": now + 3600},
            "not-the-signing-key-" + secrets.token_hex(16), algorithm=ALGORITHM,
        )

    @pytest.mark.parametrize("where", ["header", "cookie", "query"])
    def test_forged_signature_is_401_and_stores_nothing(self, real_client, redis_client, where):
        token = self._forged()
        kwargs = {"json": {}}
        if where == "header":
            kwargs["headers"] = {"Authorization": f"Bearer {token}"}
        elif where == "cookie":
            real_client.cookies.set("access_token", token)
            real_client.cookies.set("token", token)
        else:
            kwargs["params"] = {"token": token, "access_token": token}
        resp = real_client.post(ISSUE, **kwargs)
        assert resp.status_code == 401, resp.text
        assert not redis_client.keys("mcpconnect:*")


def test_neither_code_nor_key_reaches_a_log_record(client, caplog):
    caplog.set_level(logging.DEBUG)
    code = _issue(client)["code"]
    key = _exchange(client, code).json()["api_key"]
    _exchange(client, code)  # used
    _exchange(client, svc.generate_code(TAG))  # unknown
    secret_part = code[5:]
    for rec in caplog.records:
        text = rec.getMessage() + repr(rec.args) + repr(getattr(rec, "__dict__", {}))
        assert secret_part not in text
        assert key not in text and key[:20] not in text
