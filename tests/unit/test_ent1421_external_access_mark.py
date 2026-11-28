"""trinity-enterprise#1421 — whose External MCP access is it?

A private self-serve instance turns External MCP access on while its door is
closed and off before it reopens, and only ever undoes what it did itself. It
marks its own write in `MCP_EXTERNAL_ACCESS_SET_BY_KEY`. These pin the OSS
side of that contract, through the composed settings router:

- an admin's own write (PUT or DELETE) makes the switch theirs: the mark goes,
  so the feature will not change their choice later;
- the mark cannot be written through the generic settings catch-all;
- the state says who set it, so the page can say why it is on.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src" / "backend"))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import routers.settings as rs  # noqa: E402  the composed router, as main.py mounts it
from database import db  # noqa: E402
from dependencies import get_current_user  # noqa: E402
from services.platform_audit_service import platform_audit_service  # noqa: E402

KEY = "mcp_external_access"


@pytest.fixture()
def store(monkeypatch):
    rows: dict = {}
    monkeypatch.setattr(db, "get_setting_value", lambda key, default=None: rows.get(key, default))
    monkeypatch.setattr(db, "set_setting", lambda key, value, *a, **kw: rows.__setitem__(key, value))
    monkeypatch.setattr(db, "delete_setting", lambda key, *a, **kw: rows.pop(key, None) is not None)
    monkeypatch.delenv("MCP_EXTERNAL_ACCESS", raising=False)
    return rows


def _user(**kw):
    from models import User
    return User(**{"id": 1, "username": "admin", "role": "admin", **kw})


@pytest.fixture()
def client_as(store, monkeypatch):
    async def _log(**kw):
        return None

    monkeypatch.setattr(platform_audit_service, "log", _log)

    def _make(user):
        app = FastAPI()
        app.include_router(rs.router)
        app.dependency_overrides[get_current_user] = lambda: user
        return TestClient(app)

    return _make


pytestmark = pytest.mark.unit

MARK = "mcp_external_access_set_by"
PATH = "/api/settings/mcp-external-access"
OURS = json.dumps({"by": "private_access"})


def test_the_mark_key_is_named_in_settings_service():
    from services import settings_service

    assert settings_service.MCP_EXTERNAL_ACCESS_SET_BY_KEY == MARK


@pytest.mark.parametrize("enabled", [True, False])
def test_an_admins_put_makes_the_switch_theirs(client_as, store, enabled):
    store[KEY], store[MARK] = "true", OURS
    r = client_as(_user()).put(PATH, json={"enabled": enabled})
    assert r.status_code == 200, r.text
    assert MARK not in store
    assert store[KEY] == ("true" if enabled else "false")
    assert r.json()["set_by"] is None


def test_an_admins_clear_of_the_features_on_is_a_decline_it_must_respect(client_as, store):
    """trinity-pm ruling (b): Clear while the feature's `true` stands is the
    admin's choice. Access goes off, and the mark becomes a decline, so the
    feature does not bring it back; only the admin turning it on by hand does."""
    store[KEY], store[MARK] = "true", OURS
    r = client_as(_user()).delete(PATH)
    assert r.status_code == 200, r.text
    assert KEY not in store
    assert json.loads(store[MARK]) == {"declined": "private_access"}
    body = r.json()
    assert (body["enabled"], body["set_by"], body["declined_by"]) == (False, None, "private_access")


def test_a_clear_with_no_feature_mark_writes_no_mark(client_as, store):
    store[KEY] = "false"
    r = client_as(_user()).delete(PATH)
    assert r.status_code == 200, r.text
    assert KEY not in store and MARK not in store
    assert r.json()["declined_by"] is None


def test_a_decline_survives_a_second_clear_and_ends_with_the_admins_own_put(client_as, store):
    store[MARK] = json.dumps({"declined": "private_access"})
    client = client_as(_user())
    client.delete(PATH)
    assert json.loads(store[MARK]) == {"declined": "private_access"}
    r = client.put(PATH, json={"enabled": True})
    assert MARK not in store and store[KEY] == "true"
    assert (r.json()["set_by"], r.json()["declined_by"]) == (None, None)


def test_a_refused_write_leaves_the_mark(client_as, store):
    store[KEY], store[MARK] = "true", OURS
    r = client_as(_user(role="creator", username="c")).put(PATH, json={"enabled": False})
    assert r.status_code == 403
    assert store[MARK] == OURS


def test_the_state_says_private_access_set_it(client_as, store):
    store[KEY], store[MARK] = "true", OURS
    body = client_as(_user(role="user", username="u")).get(PATH).json()
    assert (body["enabled"], body["set_by"]) == (True, "private_access")


def test_no_mark_reads_as_nobody(client_as, store):
    store[MARK] = "not json"
    assert client_as(_user()).get(PATH).json()["set_by"] is None


def test_the_generic_put_cannot_write_the_mark(client_as, store):
    r = client_as(_user()).put(f"/api/settings/{MARK}", json={"value": OURS})
    assert r.status_code == 422
    assert MARK not in store


@pytest.mark.parametrize("key", [KEY, MARK])
def test_the_generic_delete_cannot_remove_the_switch_or_the_mark(client_as, store, key):
    """Validation WnQ8teRBZzxbQK2wgTJXXQ: deleting the mark alone while the
    feature's `true` stood made that `true` read as the admin's, so a reopen
    turned nothing off and the door opened with access on. Deleting the switch
    alone bypassed the typed route's audit row. Both go through the typed route."""
    store[KEY], store[MARK] = "true", OURS
    r = client_as(_user()).delete(f"/api/settings/{key}")
    assert r.status_code == 422, r.text
    assert "/api/settings/mcp-external-access" in r.json()["detail"]
    assert (store[KEY], store[MARK]) == ("true", OURS)
