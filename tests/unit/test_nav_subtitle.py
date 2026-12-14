"""NAV-SUBTITLE-001 — an admin-set co-branding line under the "Trinity" name.

Before this the line was CSS injected through a reverse-proxy `sub_filter`.
It is now one system setting (`nav_subtitle`) with an env default
(`TRINITY_NAV_SUBTITLE`), read through the unauthenticated `GET /api/auth/mode`
the SPA already makes at start-up.

Pinned here, in the order they can break:

1. the validator — plain text, trimmed, capped, no control / separator /
   invisible format characters;
2. the resolver ladder — setting, else env, else "" — and that a bad value at
   either tier degrades instead of raising (the mode read gates the login page);
3. the public read carries the resolved value and never fails because of it;
4. the write — one validated, admin-only, audited route, and the generic
   catch-all refuses the key;
5. the packaging — the env lever reaches the backend container in every
   compose file and is documented in `.env.example` (the #1039 class).
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
ENV = "TRINITY_NAV_SUBTITLE"


def _svc():
    from services import branding_service
    return branding_service


@pytest.fixture
def store(monkeypatch):
    """An in-memory settings store behind the service's `db`."""
    svc = _svc()
    settings: dict = {}
    fake = SimpleNamespace(
        get_setting_value=lambda k, default=None: settings.get(k, default),
        set_setting=lambda k, v: settings.__setitem__(k, v),
        delete_setting=lambda k: settings.pop(k, None) is not None,
    )
    monkeypatch.setattr(svc, "db", fake)
    monkeypatch.delenv(ENV, raising=False)
    fake.settings = settings
    return fake


# --------------------------------------------------------------------------- #
# 1. The validator
# --------------------------------------------------------------------------- #

class TestValidate:
    def test_plain_text_is_kept_and_trimmed(self):
        assert _svc().validate_nav_subtitle("  with Acme  ") == "with Acme"

    def test_empty_and_whitespace_mean_unset(self):
        assert _svc().validate_nav_subtitle("") == ""
        assert _svc().validate_nav_subtitle("   ") == ""
        assert _svc().validate_nav_subtitle(None) == ""

    def test_the_cap_is_inclusive(self):
        svc = _svc()
        assert svc.NAV_SUBTITLE_MAX_CHARS == 40
        exact = "a" * svc.NAV_SUBTITLE_MAX_CHARS
        assert svc.validate_nav_subtitle(exact) == exact
        with pytest.raises(ValueError, match="40"):
            svc.validate_nav_subtitle(exact + "a")

    def test_the_cap_counts_after_trimming(self):
        svc = _svc()
        padded = "  " + "a" * svc.NAV_SUBTITLE_MAX_CHARS + "  "
        assert svc.validate_nav_subtitle(padded) == "a" * svc.NAV_SUBTITLE_MAX_CHARS

    @pytest.mark.parametrize("bad", [
        "with\nAcme",        # newline
        "with\rAcme",        # carriage return
        "with\tAcme",        # tab
        "with\x00Acme",      # NUL
        "with\x7fAcme",      # DEL
        "with\u2028Acme",    # line separator
        "with\u2029Acme",    # paragraph separator
        "with\u202eAcme",    # right-to-left override
        "with\u200bAcme",    # zero-width space
    ])
    def test_control_separator_and_invisible_characters_are_refused(self, bad):
        with pytest.raises(ValueError):
            _svc().validate_nav_subtitle(bad)

    def test_markup_is_just_text(self):
        """No HTML is interpreted anywhere (the UI renders by interpolation),
        so angle brackets are ordinary characters, not a reason to refuse."""
        assert _svc().validate_nav_subtitle("<b>with</b> Acme") == "<b>with</b> Acme"

    def test_non_ascii_letters_are_allowed(self):
        assert _svc().validate_nav_subtitle("avec Société Ünïcode") == "avec Société Ünïcode"

    def test_a_non_string_is_refused(self):
        with pytest.raises(ValueError):
            _svc().validate_nav_subtitle(42)


# --------------------------------------------------------------------------- #
# 2. The resolver ladder
# --------------------------------------------------------------------------- #

class TestResolve:
    def test_nothing_set_is_empty(self, store):
        assert _svc().get_nav_subtitle() == ""

    def test_the_env_default_applies_when_the_setting_is_unset(self, store, monkeypatch):
        monkeypatch.setenv(ENV, "  with Acme ")
        assert _svc().get_nav_subtitle() == "with Acme"

    def test_the_setting_wins_over_the_env_default(self, store, monkeypatch):
        monkeypatch.setenv(ENV, "with Acme")
        store.settings["nav_subtitle"] = "with Globex"
        assert _svc().get_nav_subtitle() == "with Globex"

    def test_an_empty_setting_row_falls_back_to_the_env_default(self, store, monkeypatch):
        monkeypatch.setenv(ENV, "with Acme")
        store.settings["nav_subtitle"] = ""
        assert _svc().get_nav_subtitle() == "with Acme"

    def test_an_invalid_env_value_is_ignored_not_raised(self, store, monkeypatch):
        monkeypatch.setenv(ENV, "x" * 200)
        assert _svc().get_nav_subtitle() == ""
        monkeypatch.setenv(ENV, "with\nAcme")
        assert _svc().get_nav_subtitle() == ""

    def test_an_invalid_stored_value_falls_back_to_the_env_default(self, store, monkeypatch):
        """A row written straight into the DB bypasses the route; the reader
        re-validates rather than serving it."""
        monkeypatch.setenv(ENV, "with Acme")
        store.settings["nav_subtitle"] = "line one\nline two"
        assert _svc().get_nav_subtitle() == "with Acme"

    def test_an_unreadable_store_degrades_to_the_env_default(self, store, monkeypatch):
        svc = _svc()
        monkeypatch.setenv(ENV, "with Acme")

        def boom(*_a, **_k):
            raise RuntimeError("db down")
        monkeypatch.setattr(svc.db, "get_setting_value", boom)
        assert svc.get_nav_subtitle() == "with Acme"

    def test_set_stores_the_cleaned_value_and_empty_clears_it(self, store):
        svc = _svc()
        assert svc.set_nav_subtitle("  with Acme ") == "with Acme"
        assert store.settings["nav_subtitle"] == "with Acme"
        assert svc.set_nav_subtitle("   ") == ""
        assert "nav_subtitle" not in store.settings

    def test_set_refuses_an_invalid_value_and_leaves_the_store_alone(self, store):
        svc = _svc()
        store.settings["nav_subtitle"] = "with Acme"
        with pytest.raises(ValueError):
            svc.set_nav_subtitle("a" * 41)
        assert store.settings["nav_subtitle"] == "with Acme"


# --------------------------------------------------------------------------- #
# 3. The public read
# --------------------------------------------------------------------------- #

@pytest.fixture
def mode(monkeypatch, store):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import routers.auth as ra
    import services.email_service as es

    monkeypatch.setattr(ra, "is_setup_completed", lambda: True)
    monkeypatch.setattr(es.email_service, "can_deliver", lambda: True)
    app = FastAPI()
    app.include_router(ra.router)
    return TestClient(app)


class TestPublicRead:
    def test_auth_mode_carries_the_resolved_subtitle_without_auth(self, mode, store):
        store.settings["nav_subtitle"] = "with Acme"
        r = mode.get("/api/auth/mode")
        assert r.status_code == 200
        assert r.json()["nav_subtitle"] == "with Acme"

    def test_auth_mode_carries_the_env_default(self, mode, monkeypatch):
        monkeypatch.setenv(ENV, "with Acme")
        assert mode.get("/api/auth/mode").json()["nav_subtitle"] == "with Acme"

    def test_auth_mode_carries_empty_when_nothing_is_set(self, mode):
        assert mode.get("/api/auth/mode").json()["nav_subtitle"] == ""

    def test_a_resolver_fault_never_fails_the_mode_read(self, mode, monkeypatch):
        import services.branding_service as svc

        def boom():
            raise RuntimeError("unexpected")
        monkeypatch.setattr(svc, "get_nav_subtitle", boom)
        r = mode.get("/api/auth/mode")
        assert r.status_code == 200
        assert r.json()["nav_subtitle"] == ""


# --------------------------------------------------------------------------- #
# 4. The write
# --------------------------------------------------------------------------- #

def _user(role="admin", **kw):
    from models import User
    return User(id=1, username="someone", role=role, **kw)


@pytest.fixture
def settings_api(monkeypatch, store):
    """The real settings package router (dedicated route + generic catch-all);
    only the principal, the stores and the audit sink are faked."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import routers.settings as settings_pkg
    from routers.settings import branding as route_mod
    from routers.settings import generic as generic_mod

    get_current_user = route_mod.require_admin.__globals__["get_current_user"]
    audit = AsyncMock()
    monkeypatch.setattr(route_mod.platform_audit_service, "log", audit)
    generic_set = []
    monkeypatch.setattr(generic_mod.db, "set_setting", lambda k, v: generic_set.append((k, v)))
    app = FastAPI()
    app.include_router(settings_pkg.router)
    principal = {"user": None}
    app.dependency_overrides[get_current_user] = lambda: principal["user"]
    client = TestClient(app)

    def call(user, method, path, body=None):
        principal["user"] = user
        return client.request(method, path, json=body)
    call.audit = audit
    call.generic_set = generic_set
    return call


class TestWrite:
    def test_an_admin_sets_it_and_it_is_audited(self, settings_api, store):
        r = settings_api(_user(), "PUT", "/api/settings/nav-subtitle", {"value": "  with Acme "})
        assert r.status_code == 200, r.text
        assert r.json()["nav_subtitle"] == "with Acme"
        assert store.settings["nav_subtitle"] == "with Acme"
        settings_api.audit.assert_awaited_once()
        assert settings_api.audit.await_args.kwargs["event_action"] == "nav_subtitle_change"

    def test_the_response_names_the_source(self, settings_api, store, monkeypatch):
        monkeypatch.setenv(ENV, "with Acme")
        r = settings_api(_user(), "PUT", "/api/settings/nav-subtitle", {"value": ""})
        assert r.status_code == 200
        assert r.json() == {"nav_subtitle": "with Acme", "source": "env", "max_length": 40}
        r = settings_api(_user(), "PUT", "/api/settings/nav-subtitle", {"value": "with Globex"})
        assert r.json()["source"] == "setting"

    def test_an_invalid_value_is_a_named_422_and_nothing_is_stored(self, settings_api, store):
        r = settings_api(_user(), "PUT", "/api/settings/nav-subtitle", {"value": "a" * 41})
        assert r.status_code == 422
        assert "40" in str(r.json()["detail"])
        r = settings_api(_user(), "PUT", "/api/settings/nav-subtitle", {"value": "with\nAcme"})
        assert r.status_code == 422
        assert "nav_subtitle" not in store.settings
        settings_api.audit.assert_not_awaited()

    def test_a_non_admin_is_refused(self, settings_api, store):
        r = settings_api(_user(role="creator"), "PUT", "/api/settings/nav-subtitle", {"value": "with Acme"})
        assert r.status_code == 403
        assert "nav_subtitle" not in store.settings

    def test_an_agent_key_carrying_an_admin_owner_is_refused(self, settings_api, store):
        agent = _user(role="admin", agent_name="some-agent", mcp_scope="agent")
        r = settings_api(agent, "PUT", "/api/settings/nav-subtitle", {"value": "with Acme"})
        assert r.status_code == 403
        assert "nav_subtitle" not in store.settings

    def test_the_generic_catch_all_refuses_the_key(self, settings_api, store):
        r = settings_api(_user(), "PUT", "/api/settings/nav_subtitle", {"value": "with\nAcme"})
        assert r.status_code == 422
        assert "/api/settings/nav-subtitle" in r.json()["detail"]
        assert settings_api.generic_set == []


# --------------------------------------------------------------------------- #
# 5. Packaging
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("compose_file", [
    "docker-compose.yml", "docker-compose.prod.yml", "docker-compose.hosted.yml",
])
def test_the_env_default_reaches_the_backend_in_every_compose(compose_file):
    text = (_REPO / compose_file).read_text(encoding="utf-8")
    assert f"- {ENV}=${{{ENV}:-}}" in text, f"{compose_file} does not forward {ENV}"


def test_env_example_documents_the_default():
    text = (_REPO / ".env.example").read_text(encoding="utf-8")
    assert f"\n{ENV}=" in text
