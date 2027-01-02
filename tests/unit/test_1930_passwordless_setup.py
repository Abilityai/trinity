"""#1930 — setup without a password when the claim is bound to an email.

Under test:
* `POST /api/setup/admin-password` accepts no password ONLY when the setup
  claim is the email-bound form and sign-in by an emailed code is available;
  it then stores an unusable (empty) hash and returns a signed-in session.
  Anywhere else the password stays required, and the password path is
  unchanged (no session in the response, the hash written).
* The "already set up" question, in its three places (the setup route and
  both boot reconciliations in `database.py`), counts a usable password OR an
  allow-listed email — so a password-less admin never reopens setup, even with
  the `setup_completed` flag missing.
* `PUT /api/users/me/first-password` sets a first password only on an account
  that has none, only from an email-code session at most 10 minutes old.

Import isolation: `routers.setup` is imported lazily, as in
test_ent1312_setup_link_claim.py.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fakeredis
import jwt
import pytest
from fastapi import BackgroundTasks, HTTPException
from passlib.context import CryptContext

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

pytestmark = pytest.mark.unit

PW = "Sup3rSecret!!"
EMAIL = "owner@example.com"
SECRET = "a1" * 32
IP = "198.51.100.7"
PWD = CryptContext(schemes=["bcrypt"], deprecated="auto")


def _code(secret=SECRET, email=EMAIL):
    return hmac.new(bytes.fromhex(secret), email.strip().lower().encode(), hashlib.sha256).hexdigest()


def _setup():
    import routers.setup as m
    return m


class FakeDB:
    def __init__(self):
        self.settings = {"setup_completed": "false"}
        self.users = {}
        self.whitelist = set()
        self.password_writes = []

    def get_user_by_username(self, username):
        return self.users.get(username)

    def get_setting_value(self, key, default=None):
        return self.settings.get(key, default)

    def set_setting(self, key, value):
        self.settings[key] = value

    def is_email_whitelisted(self, email):
        return email.lower() in self.whitelist

    def update_user_password(self, username, hashed, email=None):
        self.password_writes.append((username, hashed))
        row = self.users.setdefault(username, {"username": username})
        row["password"] = hashed
        if email is not None:
            row["email"] = email
        return True

    def update_user(self, username, updates):
        self.users.setdefault(username, {"username": username}).update(updates)
        return self.users[username]


@pytest.fixture
def env(monkeypatch, tmp_path):
    def _apply(claim=f"email-bound:{SECRET}\n", email_code=True):
        setup = _setup()
        db = FakeDB()
        claim_file = tmp_path / "setup-claim"
        if claim is not None:
            claim_file.write_text(claim)
        monkeypatch.setenv("ADMIN_PASSWORD_SOURCE", "instance-id")
        monkeypatch.delenv("ADMIN_PASSWORD", raising=False)
        monkeypatch.delenv("ADMIN_USERNAME", raising=False)
        monkeypatch.setattr(setup, "db", db)
        monkeypatch.setattr(setup, "_SETUP_CLAIM_PATH", claim_file)
        monkeypatch.setattr(setup, "hash_password", lambda p: "hashed:" + p)
        monkeypatch.setattr(setup, "_get_client_ip", lambda request: IP)
        monkeypatch.setattr(setup, "check_login_rate_limit", lambda ip, account=None: None)
        monkeypatch.setattr(setup, "record_login_attempt", lambda ip, success, account=None: None)
        monkeypatch.setattr(setup, "email_code_sign_in_available", lambda: email_code)
        monkeypatch.setattr(setup, "allow_list_admin_email",
                            lambda e=None: db.whitelist.add(e.lower()) or True)
        monkeypatch.setattr(setup, "mark_backfill_done", lambda: None)
        return SimpleNamespace(db=db, claim_file=claim_file)
    return _apply


def _post(password=None, confirm=None, claim_code=None, email=EMAIL):
    setup = _setup()
    data = setup.SetAdminPasswordRequest(
        password=password, confirm_password=confirm, email=email,
        claim_code=_code() if claim_code is None else claim_code,
    )
    return asyncio.run(setup.set_admin_password(data, _REQUEST, BackgroundTasks()))


_REQUEST = SimpleNamespace(scope={"path": "/api/setup/admin-password"},
                           state=SimpleNamespace(request_id="req-setup"))


class TestSetupWithoutPassword:
    def test_email_bound_claim_and_email_code_sets_up_without_a_password(self, env):
        e = env()
        res = _post()
        assert res["success"] is True and res["email_registered"] is True
        admin = e.db.users["admin"]
        # The stored hash is unusable: nothing can ever verify against it.
        from utils.admin_identity import is_usable_password_hash
        assert not is_usable_password_hash(admin["password"])
        assert admin["email"] == EMAIL
        assert EMAIL in e.db.whitelist
        assert e.db.settings["setup_completed"] == "true"
        assert not e.claim_file.exists()
        # A signed-in session for the admin, an email-code one.
        claims = jwt.decode(res["access_token"], options={"verify_signature": False})
        assert claims["sub"] == "admin" and claims["mode"] == "email"
        assert res["token_type"] == "bearer"

    def test_no_email_code_sign_in_keeps_the_password_required(self, env):
        e = env(email_code=False)
        with pytest.raises(HTTPException) as exc:
            _post()
        assert exc.value.status_code == 400
        assert e.db.password_writes == [] and e.claim_file.exists()
        assert e.db.settings["setup_completed"] == "false"

    def test_instance_id_claim_keeps_the_password_required(self, env):
        e = env(claim="i-0123456789abcdef0\n")
        with pytest.raises(HTTPException) as exc:
            _post(claim_code="i-0123456789abcdef0", email="")
        assert exc.value.status_code == 400
        assert e.db.password_writes == [] and e.claim_file.exists()

    def test_no_claim_mode_keeps_the_password_required(self, env, monkeypatch):
        e = env(claim=None)
        monkeypatch.setenv("ADMIN_PASSWORD_SOURCE", "browser")
        with pytest.raises(HTTPException) as exc:
            _post(claim_code="")
        assert exc.value.status_code == 400
        assert e.db.password_writes == []

    def test_a_confirm_without_a_password_is_not_password_less(self, env):
        e = env()
        with pytest.raises(HTTPException) as exc:
            _post(password=None, confirm=PW)
        assert exc.value.status_code == 400
        assert e.db.password_writes == []


class TestEachEmailBoundCheckAlone:
    """Review F5: each of the two email-bound checks is pinned on its own."""

    def test_the_first_check_refuses_before_the_claim_is_taken(self, env, monkeypatch):
        e = env(claim="i-0123456789abcdef0\n")
        setup = _setup()
        taken = []
        monkeypatch.setattr(setup, "_take_claim", lambda *a: taken.append(a))
        with pytest.raises(HTTPException) as exc:
            _post(claim_code="i-0123456789abcdef0", email="")
        assert exc.value.status_code == 400
        assert taken == [] and e.db.password_writes == []

    def test_a_claim_swapped_between_check_and_take_is_refused_and_put_back(self, env, monkeypatch):
        e = env()
        setup = _setup()
        real_take = setup._take_claim

        def _take_then_swap(code, email):
            path = real_take(code, email)
            path.write_text("i-0123456789abcdef0\n")  # the instance-ID form
            return path
        monkeypatch.setattr(setup, "_take_claim", _take_then_swap)
        with pytest.raises(HTTPException) as exc:
            _post()
        assert exc.value.status_code == 400
        assert e.db.password_writes == []
        assert e.db.settings["setup_completed"] == "false"
        assert e.claim_file.read_text() == "i-0123456789abcdef0\n"


class TestSecondFactorAtSetup:
    """Review F3: the setup session asks the same second-factor gate the two
    sign-in routes ask, as an email sign-in."""

    def test_a_challenge_returns_no_session(self, env, monkeypatch):
        e = env()
        from services import mfa_gate
        calls = []
        monkeypatch.setattr(mfa_gate, "gate_login",
                            lambda user, mode: calls.append((user["username"], mode)) or {"mfa_required": True})
        res = _post()
        assert calls == [("admin", "email")]
        assert "access_token" not in res
        assert res["success"] is True and e.db.settings["setup_completed"] == "true"

    def test_no_challenge_returns_the_session(self, env, monkeypatch):
        env()
        from services import mfa_gate
        monkeypatch.setattr(mfa_gate, "gate_login", lambda user, mode: None)
        assert _post()["access_token"]


class TestSetupSessionAudit:
    """Review V-2: the session setup hands out writes the audit row an
    emailed-code sign-in writes — same event, same fields — with a detail
    saying it came from setup, and the write runs off the event loop."""

    @staticmethod
    def _capture(monkeypatch, user=None):
        """Patch `log` on the singleton the module under test holds."""
        import threading
        user = user or _setup()
        rows = []

        async def _log(event_type, event_action, source, **kw):
            rows.append({"event_type": event_type, "event_action": event_action,
                         "source": source, "thread": threading.get_ident(), **kw})
        monkeypatch.setattr(user.platform_audit_service, "log", _log)
        return rows

    def _email_code_row(self, monkeypatch):
        """The row the emailed-code sign-in itself writes."""
        from routers import auth
        from services import mfa_gate
        rows = self._capture(monkeypatch, auth)
        monkeypatch.setattr(auth, "record_login_attempt", lambda *a, **k: None)
        monkeypatch.setattr(auth, "record_otp_attempt", lambda *a, **k: None)
        monkeypatch.setattr(mfa_gate, "gate_login", lambda user, mode: None)
        monkeypatch.setattr(auth, "db", SimpleNamespace(
            get_or_create_email_user=lambda em: {"username": "admin", "email": em, "role": "admin"},
            update_last_login=lambda u: None))
        asyncio.run(auth._complete_email_login(_REQUEST, IP, EMAIL, "email"))
        (row,) = rows
        return row

    def test_the_setup_session_writes_the_email_sign_in_row(self, env, monkeypatch):
        expected = self._email_code_row(monkeypatch)
        env()
        from services import mfa_gate
        monkeypatch.setattr(mfa_gate, "gate_login", lambda user, mode: None)
        rows = self._capture(monkeypatch)
        res = _post()
        assert res["access_token"]
        logins = [r for r in rows if r["event_action"] == "login_success"]
        assert len(logins) == 1
        (row,) = logins
        assert set(row) == set(expected)
        for field in ("event_type", "event_action", "source", "actor_ip", "target_type",
                      "target_id", "request_id"):
            assert row[field] == expected[field], field
        assert row["endpoint"] == "/api/setup/admin-password"
        assert row["details"] == {"method": "setup", "email": EMAIL}

    def test_the_audit_write_is_awaited_on_the_request_loop(self, env, monkeypatch):
        """(#1950) Both sign-in routes `await` `log()` directly; setup does
        the same — no worker thread and no second event loop for one row."""
        import threading
        env()
        from services import mfa_gate
        monkeypatch.setattr(mfa_gate, "gate_login", lambda user, mode: None)
        rows = self._capture(monkeypatch)
        _post()
        (row,) = [r for r in rows if r["event_action"] == "login_success"]
        assert row["thread"] == threading.get_ident()

    def test_a_failed_audit_write_does_not_fail_the_setup(self, env, monkeypatch):
        """The real `log()` against a database that refuses the row: the
        write is best-effort, so setup still answers with its session."""
        env()
        from services import mfa_gate
        monkeypatch.setattr(mfa_gate, "gate_login", lambda user, mode: None)
        # The `db` the setup route's own audit singleton writes through (an
        # earlier test may have re-imported `services.platform_audit_service`).
        audit_globals = _setup().platform_audit_service.log.__func__.__globals__
        attempts = []

        def _refuse(*a, **k):
            attempts.append(1)
            raise RuntimeError("database is locked")
        monkeypatch.setitem(audit_globals, "db", SimpleNamespace(
            create_audit_entry=_refuse, create_audit_entry_chained=_refuse))
        res = _post()
        assert attempts, "the audit write was never attempted"
        assert res["access_token"] and res["token_type"] == "bearer"

    def test_a_challenge_writes_no_login_row(self, env, monkeypatch):
        env()
        from services import mfa_gate
        monkeypatch.setattr(mfa_gate, "gate_login", lambda user, mode: {"mfa_required": True})
        rows = self._capture(monkeypatch)
        _post()
        assert [r for r in rows if r["event_action"] == "login_success"] == []

    def test_the_password_path_writes_no_login_row(self, env, monkeypatch):
        env()
        rows = self._capture(monkeypatch)
        _post(password=PW, confirm=PW)
        assert [r for r in rows if r["event_action"] == "login_success"] == []


class TestEmailCodeSignInAvailable:
    """Review F4: the real function runs, and it agrees with `/api/auth/mode`."""

    @pytest.mark.parametrize("enabled,policy,deliver,expected", [
        ("true", True, True, True),
        ("true", True, False, False),   # no provider
        ("true", False, True, False),   # policy turned the code form off
        ("false", True, True, False),   # email sign-in off
    ])
    def test_it_matches_auth_mode(self, monkeypatch, enabled, policy, deliver, expected):
        import routers.auth as auth
        from services.email_service import email_service
        monkeypatch.setattr(auth, "db", SimpleNamespace(
            get_setting_value=lambda k, d=None: enabled if k == "email_auth_enabled" else "true"))
        monkeypatch.setattr(auth.login_policy_gate, "email_code_allowed", lambda *a, **k: policy)
        monkeypatch.setattr(email_service, "can_deliver", lambda: deliver)
        monkeypatch.setattr(email_service, "code_is_logged", lambda: False)
        assert auth.email_code_sign_in_available() is expected
        mode = asyncio.run(auth.get_auth_mode())
        # The setup page reads exactly these two fields.
        assert bool(mode["email_code_login_enabled"] and mode["email_delivery_available"]) is expected

    def test_a_fault_reads_as_not_available(self, monkeypatch):
        import routers.auth as auth
        from services.email_service import email_service

        def _boom():
            raise RuntimeError("provider down")
        monkeypatch.setattr(auth, "db", SimpleNamespace(get_setting_value=lambda k, d=None: "true"))
        monkeypatch.setattr(auth.login_policy_gate, "email_code_allowed", lambda *a, **k: True)
        monkeypatch.setattr(email_service, "can_deliver", _boom)
        assert auth.email_code_sign_in_available() is False


class TestAllowListWriteFails:
    """Review F1: with no password the allow-listed email is the only way back
    in, so a failed allow-list write fails setup and puts the claim back."""

    @pytest.mark.parametrize("how", ["returns_false", "raises"])
    def test_setup_fails_and_the_claim_is_put_back(self, env, monkeypatch, how):
        e = env()
        setup = _setup()
        claim_before = e.claim_file.read_text()

        def _fail(email=None):
            if how == "raises":
                raise RuntimeError("db down")
            return False
        monkeypatch.setattr(setup, "allow_list_admin_email", _fail)
        marked = []
        monkeypatch.setattr(setup, "mark_backfill_done", lambda: marked.append(1))
        with pytest.raises(HTTPException) as ei:
            _post()
        assert ei.value.status_code == 503
        assert e.db.settings["setup_completed"] == "false"
        assert marked == []
        assert e.claim_file.read_text() == claim_before
        # The retry is allowed: the admin row does not count as set up.
        monkeypatch.setattr(setup, "allow_list_admin_email",
                            lambda em=None: e.db.whitelist.add(em.lower()) or True)
        assert _post()["success"] is True
        assert e.db.settings["setup_completed"] == "true"

    def test_already_listed_is_not_a_failure(self, env, monkeypatch):
        e = env()
        setup = _setup()
        e.db.whitelist.add(EMAIL)
        monkeypatch.setattr(setup, "allow_list_admin_email", lambda em=None: False)
        assert _post()["success"] is True

    def test_the_password_path_still_completes(self, env, monkeypatch):
        e = env()
        setup = _setup()
        monkeypatch.setattr(setup, "allow_list_admin_email", lambda em=None: False)
        assert _post(PW, PW)["success"] is True
        assert e.db.settings["setup_completed"] == "true"


class TestPasswordPathUnchanged:
    def test_the_password_path_is_unchanged(self, env):
        e = env()
        res = _post(password=PW, confirm=PW)
        assert res == {"success": True, "email_registered": True, "username": "admin"}
        assert e.db.users["admin"]["password"] == "hashed:" + PW
        assert "access_token" not in res

    def test_a_weak_password_is_still_refused(self, env):
        e = env()
        with pytest.raises(HTTPException) as exc:
            _post(password="short", confirm="short")
        assert exc.value.status_code == 400
        assert e.db.password_writes == []


class TestAlreadySetUp:
    """R4: a usable password OR an allow-listed email closes setup."""

    def test_flag_missing_and_no_password_keeps_setup_closed(self, env):
        e = env()
        e.db.settings.pop("setup_completed")
        e.db.users["admin"] = {"username": "admin", "password": "", "email": EMAIL}
        e.db.whitelist.add(EMAIL)
        with pytest.raises(HTTPException) as exc:
            _post(password=PW, confirm=PW)
        assert exc.value.status_code == 403
        assert e.db.password_writes == [] and e.claim_file.exists()

    def test_an_email_not_allow_listed_leaves_setup_open(self, env):
        e = env()
        e.db.users["admin"] = {"username": "admin", "password": "", "email": EMAIL}
        res = _post(password=PW, confirm=PW)
        assert res["success"] is True

    def test_policy(self):
        from utils.admin_identity import admin_counts_as_set_up as f
        assert f("$2b$hash", None, False)
        assert f("", EMAIL, True)
        assert not f("", EMAIL, False)
        assert not f(None, "", True)
        assert not f("", None, True)


def _database():
    import database as m
    return m


def _mkdb():
    conn = sqlite3.connect(":memory:")
    cur = conn.cursor()
    cur.execute("CREATE TABLE users (id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE, "
                "password_hash TEXT, email TEXT)")
    cur.execute("CREATE TABLE system_settings (key TEXT PRIMARY KEY, value TEXT NOT NULL, "
                "updated_at TEXT NOT NULL)")
    cur.execute("CREATE TABLE email_whitelist (id INTEGER PRIMARY KEY, email TEXT)")
    conn.commit()
    return conn, cur


def _flag(cur):
    cur.execute("SELECT value FROM system_settings WHERE key = 'setup_completed'")
    row = cur.fetchone()
    return row[0] if row else None


class TestBootReconcileSqlite:
    @pytest.mark.parametrize("listed,expected", [(True, "true"), (False, None)])
    def test_a_password_less_admin_counts_once_its_email_is_listed(self, monkeypatch, listed, expected):
        monkeypatch.delenv("ADMIN_USERNAME", raising=False)
        conn, cur = _mkdb()
        cur.execute("INSERT INTO users (username, password_hash, email) VALUES ('admin', '', ?)", (EMAIL,))
        if listed:
            cur.execute("INSERT INTO email_whitelist (email) VALUES (?)", (EMAIL.upper(),))
        _database()._mark_setup_completed_if_provisioned(cur, conn)
        assert _flag(cur) == expected

    def test_a_usable_password_still_counts(self, monkeypatch):
        monkeypatch.delenv("ADMIN_USERNAME", raising=False)
        conn, cur = _mkdb()
        cur.execute("INSERT INTO users (username, password_hash) VALUES ('admin', '$2b$x')")
        _database()._mark_setup_completed_if_provisioned(cur, conn)
        assert _flag(cur) == "true"


@pytest.fixture()
def users_db(tmp_path, monkeypatch):
    db_file = tmp_path / "trinity-1930.db"
    monkeypatch.setenv("TRINITY_DB_PATH", str(db_file))
    import db.connection as conn_mod
    monkeypatch.setattr(conn_mod, "DB_PATH", str(db_file))
    from db.schema import init_schema
    raw = sqlite3.connect(db_file)
    init_schema(raw.cursor(), raw)
    raw.commit()
    raw.close()
    from database import db
    return db


class TestBootReconcileEngine:
    @pytest.mark.parametrize("listed", [True, False])
    def test_a_password_less_admin_counts_once_its_email_is_listed(self, users_db, monkeypatch, listed):
        user = f"admin-{uuid.uuid4().hex[:8]}"
        email = f"{user}@example.com"
        monkeypatch.setenv("ADMIN_USERNAME", user)
        from db.settings import SettingsOperations
        settings = SettingsOperations()
        settings.set_setting("setup_completed", "false")
        users_db.update_user_password(user, "", email=email)
        if listed:
            users_db.add_to_whitelist(email, user, "setup", default_role="admin")
        _database()._mark_setup_completed_if_provisioned_engine()
        assert settings.get_setting_value("setup_completed") == ("true" if listed else "false")


# =============================================================================
# PUT /api/users/me/first-password
# =============================================================================

@pytest.fixture()
def api(users_db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import users as users_router
    from services import password_service

    # The platform's admin account: the only one offered a first password.
    monkeypatch.setenv("ADMIN_USERNAME", f"admin-{uuid.uuid4().hex[:8]}")
    redis = fakeredis.FakeRedis()
    for scope in {id(g): g for g in (password_service.set_first_password.__globals__,
                                     password_service.revoke_user_sessions.__globals__)}.values():
        monkeypatch.setitem(scope, "get_breaker_redis", lambda: redis)
    audit = AsyncMock()
    monkeypatch.setattr(users_router.platform_audit_service, "log", audit)
    create_access_token = password_service.create_access_token

    app = FastAPI()
    app.include_router(users_router.router)
    state = {}
    app.dependency_overrides[users_router.get_current_user] = lambda: state["principal"]

    def as_(username, mode="email", iat=None):
        row = users_db.get_user_by_username(username)
        state["principal"] = users_router.User(id=row["id"], username=row["username"], role="admin")
        data = {"sub": username}
        if iat is not None:
            data["iat"] = iat
        token = create_access_token(data=data, mode=mode)
        return TestClient(app, headers={"Authorization": f"Bearer {token}"})

    return SimpleNamespace(as_=as_, audit=audit, db=users_db)


def _account(db, password="", name=None):
    import os
    name = name or os.environ["ADMIN_USERNAME"]
    db.update_user_password(name, password, email=f"{name}@example.com")
    return name


def _set(client, new=PW):
    return client.put("/api/users/me/first-password", json={"new_password": new})


class TestFirstPassword:
    def test_a_fresh_email_session_sets_the_first_password(self, api):
        name = _account(api.db)
        res = _set(api.as_(name))
        assert res.status_code == 200, res.text
        assert PWD.verify(PW, api.db.get_user_by_username(name)["password"])
        assert res.json()["access_token"]
        assert [c.kwargs.get("event_action") for c in api.audit.await_args_list] == ["password_set"]
        assert PW not in str(api.audit.await_args_list)

    def test_an_account_with_a_password_is_refused(self, api):
        name = _account(api.db, PWD.hash("Old-Passw0rd!!"))
        res = _set(api.as_(name))
        assert res.status_code == 409 and res.json()["detail"]["code"] == "password_exists"
        assert PWD.verify("Old-Passw0rd!!", api.db.get_user_by_username(name)["password"])

    def test_a_stale_session_is_refused(self, api):
        name = _account(api.db)
        res = _set(api.as_(name, iat=int(time.time()) - 601))
        assert res.status_code == 403 and res.json()["detail"]["code"] == "session_not_fresh"
        assert api.db.get_user_by_username(name)["password"] == ""

    def test_a_password_session_is_refused(self, api):
        name = _account(api.db)
        res = _set(api.as_(name, mode="admin"))
        assert res.status_code == 403 and res.json()["detail"]["code"] == "session_not_fresh"

    def test_a_weak_password_is_refused(self, api):
        name = _account(api.db)
        res = _set(api.as_(name), new="short")
        assert res.status_code == 422 and res.json()["detail"]["code"] == "weak_password"
        assert api.db.get_user_by_username(name)["password"] == ""

    def test_another_email_only_account_is_refused(self, api):
        """Review F2: the route is for the admin set up without a password,
        nobody else; a member who signs in by emailed code keeps doing so."""
        name = _account(api.db, name=f"member-{uuid.uuid4().hex[:8]}")
        res = _set(api.as_(name))
        assert res.status_code == 403
        assert res.json()["detail"]["code"] == "first_password_not_offered"
        assert api.db.get_user_by_username(name)["password"] == ""
        assert api.audit.await_args_list == []

    def test_users_me_offers_the_panel_to_the_admin_only(self, api, monkeypatch):
        """`/api/users/me` drives the Settings panel through the same predicate."""
        import main
        from services import password_service
        admin = _account(api.db)
        member = _account(api.db, name=f"member-{uuid.uuid4().hex[:8]}")
        monkeypatch.setattr("database.db", api.db, raising=False)
        for name, offered in ((admin, True), (member, False)):
            row = api.db.get_user_by_username(name)
            me = asyncio.run(main.get_current_user_info(
                SimpleNamespace(username=name, role=row["role"])))
            assert me["has_password"] is False
            assert me["can_set_first_password"] is offered
            assert password_service.first_password_offered(row) is offered

    def test_the_route_is_session_only(self):
        """Pinned against the live route table: a key can never set it."""
        from main import app
        from dependencies import require_interactive
        route = next(r for r in app.routes
                     if getattr(r, "path", "") == "/api/users/me/first-password")
        assert "PUT" in route.methods
        # Compared by qualified name: the unit conftest may re-import
        # `dependencies`, so the function object can differ.
        deps = [getattr(d.call, "__qualname__", "") for d in route.dependant.dependencies]
        assert require_interactive.__qualname__ in deps
