"""trinity-enterprise#1421 — whose External MCP access is it?

A private self-serve instance turns External MCP access on while its door is
closed and off before it reopens, and only ever undoes what it did itself. It
marks its own write in `MCP_EXTERNAL_ACCESS_SET_BY_KEY`. These pin the OSS
side of that contract, through the composed settings router:

- an admin's own write (PUT or DELETE) makes the switch theirs: a PUT leaves
  the feature following it as `yielded`, a Clear turns that into a decline,
  so the feature never changes their choice later;
- the switch and its mark move in one serialized step, so the admin's typed
  write waits for a feature's step in progress and decides on what it wrote;
- the mark cannot be written through the generic settings catch-all;
- the state says who set it, so the page can say why it is on.
"""
from __future__ import annotations

import json
import sys
import threading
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


class _Rows:
    """The two settings rows, read and written through the real database."""

    def __getitem__(self, key):
        value = db.get_setting_value(key)
        if value is None:
            raise KeyError(key)
        return value

    def __setitem__(self, key, value):
        db.update_settings_together((KEY, MARK), lambda current: {key: value})

    def __contains__(self, key):
        return db.get_setting_value(key) is not None


@pytest.fixture()
def store(tmp_path, monkeypatch):
    """A throwaway SQLite database with the real settings table: the lock the
    switch and its mark are written under is the real one."""
    db_file = tmp_path / "trinity-ent1421.db"
    monkeypatch.setenv("TRINITY_DB_PATH", str(db_file))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    import db.connection as conn_mod

    monkeypatch.setattr(conn_mod, "DB_PATH", str(db_file))
    from db.engine import get_engine
    from db.tables import metadata, system_settings

    metadata.create_all(get_engine(), tables=[system_settings])
    monkeypatch.delenv("MCP_EXTERNAL_ACCESS", raising=False)
    return _Rows()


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
    """The value is the admin's; the feature keeps following it as `yielded`,
    so it never changes their value, and their later Clear is a decline."""
    store[KEY], store[MARK] = "true", json.dumps({"by": "private_access", "at": 12.5})
    r = client_as(_user()).put(PATH, json={"enabled": enabled})
    assert r.status_code == 200, r.text
    assert json.loads(store[MARK]) == {"yielded": "private_access", "at": 12.5}
    assert store[KEY] == ("true" if enabled else "false")
    assert (r.json()["set_by"], r.json()["followed_by"]) == (None, "private_access")


def test_a_put_with_no_feature_mark_leaves_no_mark(client_as, store):
    r = client_as(_user()).put(PATH, json={"enabled": True})
    assert r.status_code == 200, r.text
    assert MARK not in store and store[KEY] == "true"
    assert (r.json()["set_by"], r.json()["followed_by"]) == (None, None)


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
    assert json.loads(store[MARK]) == {"yielded": "private_access"} and store[KEY] == "true"
    assert (r.json()["set_by"], r.json()["declined_by"]) == (None, None)


def test_a_clear_after_the_admins_own_off_while_closed_is_a_decline(client_as, store):
    """trinity-pm ruling on the dev path: every Clear while the door is closed
    is the admin's choice, also after their own off. Before, the Clear left no
    mark and the next closed read turned access on (validation QDgtLvmL8Sa777qduKPz4g)."""
    store[KEY], store[MARK] = "true", OURS
    client = client_as(_user())
    client.put(PATH, json={"enabled": False})
    r = client.delete(PATH)
    assert r.status_code == 200, r.text
    assert KEY not in store
    assert json.loads(store[MARK]) == {"declined": "private_access"}
    assert (r.json()["enabled"], r.json()["declined_by"]) == (False, "private_access")


def test_a_clear_of_an_admins_row_the_feature_follows_is_a_decline(client_as, store):
    # The row was the admin's before the door closed; the closed read marked it `yielded`.
    store[KEY], store[MARK] = "false", json.dumps({"yielded": "private_access", "at": 3.0})
    r = client_as(_user()).delete(PATH)
    assert json.loads(store[MARK]) == {"declined": "private_access"}
    assert KEY not in store and r.json()["followed_by"] is None


def test_the_admins_put_changes_the_role_only_and_keeps_the_hold_and_fence(client_as, store):
    """Validation DPuL02kwcTQnjwaUKvGOTQ: a reopen hold sits BESIDE the role, so
    the admin's PUT during the hold still finds whose the value is."""
    store[KEY], store[MARK] = None, json.dumps({"by": "private_access", "at": 9.0, "hold": 10.0})
    client_as(_user()).put(PATH, json={"enabled": False})
    assert json.loads(store[MARK]) == {"yielded": "private_access", "at": 9.0, "hold": 10.0}
    assert store[KEY] == "false"


@pytest.mark.parametrize("role", ["by", "yielded"])
def test_a_clear_during_a_hold_is_a_decline(client_as, store, role):
    store[MARK] = json.dumps({role: "private_access", "at": 9.0, "hold": 10.0})
    r = client_as(_user()).delete(PATH)
    assert r.status_code == 200, r.text
    assert json.loads(store[MARK]) == {"declined": "private_access"}


def test_the_admins_writes_leave_another_features_mark_as_it_is(client_as, store):
    other = json.dumps({"something_else": "another_feature", "at": 9.0})
    store[MARK] = other
    client = client_as(_user())
    client.put(PATH, json={"enabled": True})
    assert store[MARK] == other and store[KEY] == "true"
    client.delete(PATH)
    assert store[MARK] == other and KEY not in store


# -- a follower reads its source before the admin's write (DPuL02kwcTQnjwaUKvGOTQ) --

@pytest.fixture()
def reader(monkeypatch):
    from services import settings_service

    monkeypatch.setattr(settings_service, "_mcp_external_access_readers", [])
    return settings_service


@pytest.mark.parametrize("verb", ["put", "delete"])
def test_a_registered_follower_reads_before_the_admins_write_and_the_write_lands_on_it(
        client_as, store, reader, verb):
    """A door closed somewhere this instance has not looked yet: the follower's
    read writes its `on` first, so the admin's Clear (or PUT) is read as theirs."""
    seen = []

    async def read(actor):
        seen.append(db.get_setting_value(KEY))
        reader.update_mcp_external_access(lambda c: {KEY: "true", MARK: OURS})

    reader.register_mcp_external_access_reader(read)
    client = client_as(_user())
    r = client.delete(PATH) if verb == "delete" else client.put(PATH, json={"enabled": False})
    assert r.status_code == 200, r.text
    assert seen == [None]
    expected = {"declined": "private_access"} if verb == "delete" else {"yielded": "private_access"}
    assert json.loads(store[MARK]) == expected


def test_a_refused_write_reads_nothing(client_as, store, reader):
    calls = []

    async def read(actor):
        calls.append(1)

    reader.register_mcp_external_access_reader(read)
    r = client_as(_user(role="creator", username="c")).delete(PATH)
    assert r.status_code == 403 and calls == []


def test_a_follower_that_fails_or_hangs_never_blocks_the_admins_write(client_as, store, reader, monkeypatch):
    import asyncio

    async def boom(actor):
        raise RuntimeError("gateway down")

    async def hang(actor):
        await asyncio.sleep(30)

    monkeypatch.setattr(reader, "MCP_EXTERNAL_ACCESS_READ_TIMEOUT_SECONDS", 0.05)
    reader.register_mcp_external_access_reader(boom)
    reader.register_mcp_external_access_reader(hang)
    r = client_as(_user()).put(PATH, json={"enabled": True})
    assert r.status_code == 200, r.text
    assert store[KEY] == "true"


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
    body = client_as(_user()).get(PATH).json()
    assert (body["set_by"], body["followed_by"], body["declined_by"]) == (None, None, None)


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


# -- validation QDgtLvmL8Sa777qduKPz4g: the switch and its mark move in ONE step --

def _held(store):
    """Hold the step's lock from another thread, as a feature's on/heal/off
    does while it writes. Returns (release, done)."""
    entered, release, done = threading.Event(), threading.Event(), threading.Event()

    def holder():
        def decide(current):
            entered.set()
            release.wait(10)
            return {KEY: "true", MARK: OURS}

        db.update_settings_together((KEY, MARK), decide)
        done.set()

    threading.Thread(target=holder, daemon=True).start()
    assert entered.wait(10)
    return release, done


@pytest.mark.parametrize("verb", ["put", "delete"])
def test_the_typed_put_and_clear_wait_for_a_step_in_progress_and_then_decide_on_what_it_wrote(client_as, store, verb):
    """The admin's typed write cannot land between a feature's check and its
    writes: it takes the same lock, so it runs after, on the state the feature
    left. PUT off ends with the admin's `false`; Clear with a decline."""
    release, done = _held(store)
    client = client_as(_user())
    result = {}
    t = threading.Thread(target=lambda: result.setdefault(
        "r", client.put(PATH, json={"enabled": False}) if verb == "put" else client.delete(PATH)))
    t.start()
    t.join(0.5)
    assert t.is_alive(), "the admin's write did not wait for the step holding the lock"
    release.set()
    t.join(10)
    assert done.is_set() and result["r"].status_code == 200
    if verb == "put":
        assert store[KEY] == "false" and json.loads(store[MARK])["yielded"] == "private_access"
    else:
        assert KEY not in store and json.loads(store[MARK]) == {"declined": "private_access"}


def test_a_step_reads_and_writes_as_one_so_a_second_step_decides_on_the_first_ones_writes(store):
    seen = []
    release, done = _held(store)
    t = threading.Thread(target=lambda: db.update_settings_together(
        (MARK, KEY), lambda current: seen.append(dict(current)) or {}))
    t.start()
    t.join(0.5)
    assert t.is_alive() and seen == []
    release.set()
    t.join(10)
    assert seen == [{KEY: "true", MARK: OURS}]


def test_a_step_that_fails_writes_nothing(store):
    def decide(current):
        raise RuntimeError("decided nothing")

    store[KEY] = "false"
    with pytest.raises(RuntimeError):
        db.update_settings_together((KEY, MARK), decide)
    assert store[KEY] == "false" and MARK not in store
    with pytest.raises(ValueError):
        db.update_settings_together((KEY, MARK), lambda current: {KEY: "true", "other_key": "x"})
    assert store[KEY] == "false"


# -- round five (k5boK1TRvK_HA6i-IlB_eA): `pending`, the actor, the bound --

PENDING = json.dumps({"pending": "private_access", "at": 9.0})


def test_a_clear_while_a_feature_is_pending_is_a_decline(client_as, store):
    """A close this instance started is still `closing`: the feature follows
    the switch already, so the admin's Clear is a decline it must respect."""
    store[MARK] = PENDING
    r = client_as(_user()).delete(PATH)
    assert r.status_code == 200, r.text
    assert r.json()["declined_by"] == "private_access"
    assert json.loads(store[MARK]) == {"declined": "private_access"} and KEY not in store


def test_a_put_while_a_feature_is_pending_makes_the_value_the_admins(client_as, store):
    store[MARK] = PENDING
    r = client_as(_user()).put(PATH, json={"enabled": False})
    assert r.status_code == 200, r.text
    assert json.loads(store[MARK]) == {"yielded": "private_access", "at": 9.0}
    assert store[KEY] == "false"


def test_the_state_says_a_pending_feature_follows_the_switch(client_as, store):
    store[MARK] = PENDING
    body = client_as(_user()).get(PATH).json()
    assert body["followed_by"] == "private_access" and body["set_by"] is None and body["enabled"] is False


@pytest.mark.parametrize("verb", ["put", "delete"])
def test_a_follower_is_told_which_admin_is_writing(client_as, store, reader, verb):
    """The audit row for a change the read causes names the admin whose write caused it."""
    seen = []

    async def read(actor):
        seen.append(getattr(actor, "username", None))

    reader.register_mcp_external_access_reader(read)
    client = client_as(_user(username="ada"))
    r = client.delete(PATH) if verb == "delete" else client.put(PATH, json={"enabled": True})
    assert r.status_code == 200, r.text
    assert seen == ["ada"]


def test_the_read_before_the_admins_write_is_bounded_at_three_seconds(reader):
    assert 0 < reader.MCP_EXTERNAL_ACCESS_READ_TIMEOUT_SECONDS <= 3.0
