"""Trusted-header SSO: `POST /api/auth/sso` signs in the person an
authenticating reverse proxy (oauth2-proxy in front of the bundled nginx)
already verified, without an emailed code.

These drive the REAL application (`main.app`, every middleware included,
`ClientAddressMiddleware` among them) over ASGI with a chosen TCP peer, the way
uvicorn hands a connection over, so "who is the peer" is answered by the same
code that answers it in production. Addresses are the prod/hosted ingress
reservations (`TRINITY_PROXY_PREFIX=172.30.0`): `.2` the bundled nginx, `.3` the
bundled cloudflared, `.1` the bridge gateway.
"""
from __future__ import annotations

import asyncio

import httpx
import pytest
import jwt

pytestmark = pytest.mark.unit

NGINX = "172.30.0.2"
CLOUDFLARED = "172.30.0.3"
GATEWAY = "172.30.0.1"
AGENT = "172.28.0.41"
DIRECT = "192.0.2.150"
CLIENT = "198.51.100.23"
HEADER = "X-Forwarded-Email"
MEMBER = "member@example.com"


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------

def _route_globals(path: str, method: str) -> dict:
    """The namespace the app's route was built from (another test may have
    re-imported `routers.auth`; patching that copy would miss the app)."""
    import main

    for r in main.app.routes:
        if getattr(r, "path", None) == path and method in (getattr(r, "methods", None) or ()):
            return r.endpoint.__globals__
    raise AssertionError(f"no {method} {path} route")


class _DB:
    def __init__(self, *, whitelisted=True, existing=None, default_role="user"):
        self.whitelisted = whitelisted
        self.existing = existing
        self.default_role = default_role
        self.created = []
        self.role_updates = []

    def get_setting_value(self, key, default=None):
        return default

    def is_email_whitelisted(self, email):
        return self.whitelisted

    def get_user_by_email(self, email):
        return self.existing

    def get_whitelist_default_role(self, email):
        return self.default_role

    def get_or_create_email_user(self, email):
        if self.existing:
            return self.existing
        user = {"username": email, "email": email, "role": self.default_role or "user"}
        self.created.append(user)
        return user

    def update_last_login(self, username):
        pass

    def update_user_role(self, username, role):
        self.role_updates.append((username, role))
        if self.existing and self.existing["username"] == username:
            self.existing = {**self.existing, "role": role}
            return self.existing
        return None


@pytest.fixture
def env(monkeypatch):
    """Prod/hosted backend environment with SSO configured for the nginx peer."""
    monkeypatch.setenv("TRINITY_BUNDLED_PROXY_TRUST", "1")
    monkeypatch.setenv("TRINITY_PROXY_PREFIX", "172.30.0")
    monkeypatch.delenv("TRUSTED_PROXIES", raising=False)
    monkeypatch.setenv("TRUSTED_HEADER_AUTH_ENABLED", "true")
    monkeypatch.setenv("TRUSTED_HEADER_AUTH_PROXY_CIDRS", f"{NGINX}/32")
    monkeypatch.delenv("TRUSTED_HEADER_AUTH_HEADER", raising=False)
    monkeypatch.delenv("ADMIN_USERNAME", raising=False)
    return monkeypatch


@pytest.fixture
def app(env):
    g = _route_globals("/api/auth/sso", "POST")
    audits, attempts = [], []

    async def _log(**kw):
        audits.append(kw)

    env.setattr(g["platform_audit_service"], "log", _log)
    env.setitem(g, "is_setup_completed", lambda: True)
    env.setitem(g, "record_login_attempt",
                lambda ip, success, account=None: attempts.append(("login", ip, success)))
    env.setitem(g, "record_otp_attempt", lambda email, success: attempts.append(("otp", success)))
    state = {"db": None}

    def use(db):
        env.setitem(g, "db", db)
        state["db"] = db
        return db

    use(_DB())

    class App:
        globals = g

        def __init__(self):
            self.audits, self.attempts, self.use = audits, attempts, use

        @property
        def db(self):
            return state["db"]

        def post(self, *, peer=NGINX, headers=None, json=None, xff=CLIENT):
            import main

            hdrs = {"X-Forwarded-For": xff} if xff else {}
            hdrs.update(headers or {})

            async def go():
                transport = httpx.ASGITransport(app=main.app, client=(peer, 40123))
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
                    return await c.post("/api/auth/sso", headers=hdrs, json=json)

            return asyncio.run(go())

        def mode(self):
            import main

            async def go():
                transport = httpx.ASGITransport(app=main.app, client=(NGINX, 40123))
                async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
                    return await c.get("/api/auth/mode")

            return asyncio.run(go())

        def reasons(self):
            return [a["details"].get("reason") for a in self.audits if a["event_action"] == "login_failed"]

    return App()


def _claims(token):
    return jwt.decode(token, options={"verify_signature": False})


# ---------------------------------------------------------------------------
# Off by default
# ---------------------------------------------------------------------------

def test_disabled_by_default_is_404_and_not_advertised(app, env):
    env.delenv("TRUSTED_HEADER_AUTH_ENABLED", raising=False)
    r = app.post(headers={HEADER: MEMBER})
    assert r.status_code == 404
    assert app.audits == [] and app.db.created == []
    assert app.mode().json()["trusted_header_sso_enabled"] is False


@pytest.mark.parametrize("value", ["false", "0", "", "TRUE-ish"])
def test_anything_but_an_explicit_true_is_off(app, env, value):
    env.setenv("TRUSTED_HEADER_AUTH_ENABLED", value)
    assert app.post(headers={HEADER: MEMBER}).status_code == 404


def test_enabled_without_trusted_peers_refuses_and_is_not_advertised(app, env):
    env.setenv("TRUSTED_HEADER_AUTH_PROXY_CIDRS", "")
    r = app.post(headers={HEADER: MEMBER})
    assert r.status_code == 403
    assert app.reasons() == ["misconfigured"]
    assert app.mode().json()["trusted_header_sso_enabled"] is False


def test_mode_advertises_a_usable_configuration(app):
    assert app.mode().json()["trusted_header_sso_enabled"] is True


# ---------------------------------------------------------------------------
# Who may assert the header: the direct TCP peer, nothing a client can send
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("peer", [DIRECT, AGENT, GATEWAY, CLOUDFLARED, "127.0.0.1"])
def test_untrusted_peer_is_refused(app, peer):
    r = app.post(peer=peer, headers={HEADER: MEMBER})
    assert r.status_code == 403
    assert r.json()["detail"] == "sso_refused"
    assert "access_token" not in r.text
    assert app.reasons() == ["untrusted_peer"]
    assert app.db.created == []


def test_forwarding_headers_cannot_make_a_direct_caller_trusted(app):
    """A caller of the published :8000 names nginx everywhere it can."""
    r = app.post(peer=DIRECT, xff=NGINX,
                 headers={HEADER: MEMBER, "X-Real-IP": NGINX, "Forwarded": f"for={NGINX}"})
    assert r.status_code == 403
    assert app.reasons() == ["untrusted_peer"]


def test_trust_follows_the_socket_peer_not_the_resolved_client(app):
    """Through nginx the middleware attributes the request to the forwarded
    client (for limits and audit); the trust decision still sees nginx."""
    r = app.post(peer=NGINX, xff=CLIENT, headers={HEADER: MEMBER})
    assert r.status_code == 200
    success = [a for a in app.audits if a["event_action"] == "login_success"]
    assert success and success[0]["actor_ip"] == CLIENT


# ---------------------------------------------------------------------------
# The header itself
# ---------------------------------------------------------------------------

def test_missing_header_is_refused(app):
    r = app.post(headers={})
    assert r.status_code == 403
    assert app.reasons() == ["missing_header"]


@pytest.mark.parametrize("value", [
    "not-an-email", "a@b", "first@example.com, second@example.com", "user@example.com;x",
    "<user@example.com>", "user name@example.com", "", "x" * 250 + "@example.com",
])
def test_malformed_header_is_refused(app, value):
    r = app.post(headers={HEADER: value})
    assert r.status_code == 403
    assert app.reasons() in (["malformed_header"], ["missing_header"])
    assert app.db.created == []


def test_duplicate_header_is_refused(app):
    import main

    async def go():
        transport = httpx.ASGITransport(app=main.app, client=(NGINX, 40123))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
            return await c.post("/api/auth/sso", headers=[
                (HEADER, MEMBER), (HEADER, "other@example.com"), ("X-Forwarded-For", CLIENT)])

    r = asyncio.run(go())
    assert r.status_code == 403
    assert app.reasons() == ["duplicate_header"]


def test_a_different_configured_header_is_the_only_one_read(app, env):
    env.setenv("TRUSTED_HEADER_AUTH_HEADER", "X-Forwarded-Preferred-Username")
    assert app.post(headers={HEADER: MEMBER}).status_code == 403
    assert app.reasons() == ["missing_header"]
    assert app.post(headers={"X-Forwarded-Preferred-Username": MEMBER}).status_code == 200


# ---------------------------------------------------------------------------
# The email-login rules
# ---------------------------------------------------------------------------

def test_whitelisted_email_gets_the_email_login_session(app):
    r = app.post(headers={HEADER: "Member@Example.com"}, json={"client": "web"})
    assert r.status_code == 200
    body = r.json()
    assert body["token_type"] == "bearer"
    assert body["user"]["email"] == MEMBER and body["user"]["role"] == "user"
    claims = _claims(body["access_token"])
    assert claims["sub"] == MEMBER
    assert claims["mode"] == "email"
    assert claims["interactive"] is True
    assert app.db.created == [{"username": MEMBER, "email": MEMBER, "role": "user"}]
    success = [a for a in app.audits if a["event_action"] == "login_success"]
    assert len(success) == 1
    assert success[0]["details"] == {"method": "sso", "email": MEMBER}
    assert success[0]["target_id"] == MEMBER


def test_without_client_web_the_session_is_not_interactive(app):
    r = app.post(headers={HEADER: MEMBER})
    assert r.status_code == 200
    assert "interactive" not in _claims(r.json()["access_token"])


def test_existing_account_is_used_as_is(app):
    app.use(_DB(existing={"username": "member1", "email": MEMBER, "role": "creator"}))
    r = app.post(headers={HEADER: MEMBER})
    assert r.status_code == 200
    assert r.json()["user"]["role"] == "creator"
    assert _claims(r.json()["access_token"])["sub"] == "member1"
    assert app.db.created == []


def test_new_account_takes_the_allow_list_default_role(app):
    app.use(_DB(default_role="operator"))
    r = app.post(headers={HEADER: MEMBER})
    assert r.status_code == 200
    assert r.json()["user"]["role"] == "operator"


def test_non_whitelisted_email_is_refused(app):
    app.use(_DB(whitelisted=False))
    r = app.post(headers={HEADER: MEMBER})
    assert r.status_code == 403
    assert r.json()["detail"] == "permission denied"
    assert app.reasons() == ["not_allow_listed"]
    assert app.db.created == []
    failed = [a for a in app.audits if a["event_action"] == "login_failed"][0]
    assert failed["details"]["email"] == MEMBER and failed["details"]["method"] == "sso"


# ---------------------------------------------------------------------------
# Roles come from the allow-list entry only; the fixed admin account never
# ---------------------------------------------------------------------------

def test_whitelisted_admin_role_email_gets_a_new_admin_account(app):
    """An admin put role=admin on the allow-list entry: the person's OWN account
    is provisioned on first sign-in with that role."""
    db = app.use(_DB(default_role="admin"))
    r = app.post(headers={HEADER: MEMBER}, json={"client": "web"})
    assert r.status_code == 200
    assert r.json()["user"]["role"] == "admin"
    assert r.json()["user"]["username"] == MEMBER
    assert db.created == [{"username": MEMBER, "email": MEMBER, "role": "admin"}]
    assert _claims(r.json()["access_token"])["sub"] == MEMBER


def test_whitelisted_user_role_email_gets_a_new_user_account(app):
    db = app.use(_DB(default_role="user"))
    r = app.post(headers={HEADER: MEMBER})
    assert r.status_code == 200
    assert r.json()["user"]["role"] == "user"
    assert db.created == [{"username": MEMBER, "email": MEMBER, "role": "user"}]


def test_not_whitelisted_is_permission_denied_and_creates_no_account(app):
    db = app.use(_DB(whitelisted=False, default_role="admin"))
    r = app.post(headers={HEADER: MEMBER})
    assert r.status_code == 403
    assert r.json()["detail"] == "permission denied"
    assert db.created == [] and db.role_updates == []


def test_no_header_can_choose_a_role(app):
    """Role-looking headers are ignored; only the allow-list entry counts."""
    db = app.use(_DB(default_role="user"))
    r = app.post(headers={HEADER: MEMBER, "X-Forwarded-Groups": "admin",
                          "X-Forwarded-Role": "admin", "X-Trinity-Role": "admin"})
    assert r.status_code == 200
    assert r.json()["user"]["role"] == "user"
    assert db.created[0]["role"] == "user"


def test_existing_account_is_raised_to_a_higher_allow_list_role(app):
    db = app.use(_DB(existing={"username": MEMBER, "email": MEMBER, "role": "user"},
                     default_role="admin"))
    r = app.post(headers={HEADER: MEMBER})
    assert r.status_code == 200
    assert r.json()["user"]["role"] == "admin"
    assert db.role_updates == [(MEMBER, "admin")]
    change = [a for a in app.audits if a["event_action"] == "role_change"]
    assert len(change) == 1
    assert change[0]["details"]["from"] == "user" and change[0]["details"]["to"] == "admin"
    assert change[0]["details"]["method"] == "sso"


@pytest.mark.parametrize("current,listed", [("creator", "user"), ("admin", "operator"), ("operator", "operator")])
def test_existing_account_is_never_lowered_or_rewritten(app, current, listed):
    db = app.use(_DB(existing={"username": MEMBER, "email": MEMBER, "role": current},
                     default_role=listed))
    r = app.post(headers={HEADER: MEMBER})
    assert r.status_code == 200
    assert r.json()["user"]["role"] == current
    assert db.role_updates == []
    assert not [a for a in app.audits if a["event_action"] == "role_change"]


@pytest.mark.parametrize("existing", [
    {"username": "admin", "email": MEMBER, "role": "admin"},
    {"username": "admin", "email": MEMBER, "role": "user"},   # the account, whatever its role
])
def test_fixed_admin_account_is_never_reachable(app, existing):
    db = app.use(_DB(existing=existing, default_role="admin"))
    r = app.post(headers={HEADER: MEMBER}, json={"client": "web"})
    assert r.status_code == 403
    assert "access_token" not in r.text
    assert app.reasons() == ["admin_account"]
    assert db.role_updates == []


def test_renamed_fixed_admin_account_is_never_reachable(app, env):
    env.setenv("ADMIN_USERNAME", "root")
    app.use(_DB(existing={"username": "root", "email": MEMBER, "role": "user"}))
    assert app.post(headers={HEADER: MEMBER}).status_code == 403
    assert app.reasons() == ["admin_account"]


def test_resolved_fixed_admin_row_is_refused_even_if_the_pre_check_missed_it(app):
    """`get_or_create_email_user` resolving to the fixed admin (a race, a lookup
    disagreement) is refused at the mint step too."""
    db = _DB()
    db.get_or_create_email_user = lambda email: {"username": "admin", "email": email, "role": "admin"}
    app.use(db)
    r = app.post(headers={HEADER: MEMBER})
    assert r.status_code == 403
    assert app.reasons() == ["admin_account"]


def test_account_lookup_failure_fails_closed(app):
    db = _DB()

    def boom(email):
        raise RuntimeError("db down")

    db.get_user_by_email = boom
    app.use(db)
    assert app.post(headers={HEADER: MEMBER}).status_code == 403
    assert app.reasons() == ["lookup_failed"]
    assert db.created == []


# ---------------------------------------------------------------------------
# Audit and limiter accounting
# ---------------------------------------------------------------------------

def test_refusals_are_audited_but_spend_no_rate_limit_budget(app):
    app.post(peer=DIRECT, headers={HEADER: MEMBER})
    app.post(headers={})
    app.use(_DB(whitelisted=False))
    app.post(headers={HEADER: MEMBER})
    assert app.reasons() == ["untrusted_peer", "missing_header", "not_allow_listed"]
    for a in app.audits:
        assert a["event_type"].value == "authentication" or str(a["event_type"]).endswith("AUTHENTICATION")
        assert a["endpoint"] == "/api/auth/sso"
        assert a["details"]["method"] == "sso"
    assert app.attempts == []


def test_setup_not_completed_is_refused(app, env):
    env.setitem(app.globals, "is_setup_completed", lambda: False)
    r = app.post(headers={HEADER: MEMBER})
    assert r.status_code == 403
    assert r.json()["detail"] == "setup_required"


# ---------------------------------------------------------------------------
# Configuration: entries that would widen trust are refused
# ---------------------------------------------------------------------------

def _cfg(**env):
    from services import trusted_header_auth as tha

    base = {"TRUSTED_HEADER_AUTH_ENABLED": "true", "TRINITY_PROXY_PREFIX": "172.30.0"}
    base.update(env)
    return tha.load_config(base)


@pytest.mark.parametrize("cidrs", [
    "0.0.0.0/0", "::/0", "172.28.0.0/16", "172.28.0.41", "172.29.0.5/32", "127.0.0.1",
    "::1", "172.30.0.0/24", "172.30.0.1", "172.30.0.3/32", "172.30.0.*", "nonsense",
])
def test_dangerous_peer_entries_disable_the_feature(cidrs):
    cfg = _cfg(TRUSTED_HEADER_AUTH_PROXY_CIDRS=cidrs)
    assert cfg.error and not cfg.usable


@pytest.mark.parametrize("header", ["Authorization", "Cookie", "X-Forwarded-For", "Host", "bad header",
                                    "X_Email", "X-Auth-Request-Email", "X-Remote-User"])
def test_only_headers_nginx_gates_can_be_the_identity_header(header):
    """nginx strips only the oauth2-proxy identity headers from other callers;
    any other name would reach the backend from whoever sent it."""
    cfg = _cfg(TRUSTED_HEADER_AUTH_PROXY_CIDRS="172.30.0.2/32", TRUSTED_HEADER_AUTH_HEADER=header)
    assert cfg.error and not cfg.usable


def test_the_nginx_reservation_is_a_valid_configuration():
    cfg = _cfg(TRUSTED_HEADER_AUTH_PROXY_CIDRS="172.30.0.2/32")
    assert cfg.usable and cfg.header == "x-forwarded-email"


def test_defaults_are_off():
    from services import trusted_header_auth as tha

    cfg = tha.load_config({})
    assert cfg.enabled is False and cfg.usable is False and cfg.networks == ()
