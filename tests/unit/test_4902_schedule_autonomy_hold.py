"""A schedule read says whether the schedule will fire, and why not (#4902).

The scheduler drops every cron fire on an agent whose autonomy is off, with no
execution row (`src/scheduler/service.py`, the cron-only autonomy gate). Before
#4902 every schedule answer still read `enabled: true` with a `next_run_at`
moving forward each minute, so a schedule that could never run looked healthy.

Now every schedule read and every create / update / enable / disable answer
carries:

* `will_fire` — true only for an enabled schedule on an agent with autonomy on;
* `held_by` — `autonomy_off` | `schedule_disabled` | null;
* `will_fire_reason` — a plain sentence with the next step, when it will not fire;

and `next_run_at` is null for a schedule that will not fire, so it is never
shown as a coming run.

Real routes, the real `get_current_user`, real JWTs and a real agent key, on
the unit conftest's SQLite (the #4281 harness). Docker is stubbed only for the
autonomy route, which reads the container's status.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from database import db
from db_models import UserCreate
from dependencies import create_access_token
from routers import agent_config as agent_config_router
from routers import schedules as schedules_router
from services.agent_service import autonomy as autonomy_service

pytestmark = pytest.mark.unit

BODY = {"name": "tick", "cron_expression": "* * * * *", "message": "Reply TICK.", "timezone": "UTC"}


@pytest.fixture
def client(monkeypatch):
    # The autonomy routes read the container's status; unit tests have no Docker.
    monkeypatch.setattr(autonomy_service, "get_agent_container",
                        lambda name: SimpleNamespace(status="running"))
    app = FastAPI()
    app.include_router(agent_config_router.router)
    app.include_router(schedules_router.router)
    return TestClient(app)


def _person(role):
    username = f"p4902-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(UserCreate(username=username, email=username, role=role, password="x"))
    return SimpleNamespace(username=username, jwt=create_access_token({"sub": username}))


@pytest.fixture
def world():
    owner = _person("creator")
    agent = f"a4902-{uuid.uuid4().hex[:8]}"
    db.register_agent_owner(agent, owner.username)
    key = db.create_agent_mcp_api_key(agent, owner.username).api_key
    return SimpleNamespace(agent=agent, owner=owner, key=key)


def _auth(world, who):
    return {"Authorization": f"Bearer {world.key if who == 'key' else world.owner.jwt}"}


def sched(client, world, method, path="", who="owner", **kw):
    return client.request(method, f"/api/agents/{world.agent}/schedules{path}",
                          headers=_auth(world, who), **kw)


def autonomy(client, world, method, who="owner", **kw):
    return client.request(method, f"/api/agents/{world.agent}/autonomy",
                          headers=_auth(world, who), **kw)


def created(client, world, **extra):
    resp = sched(client, world, "POST", json={**BODY, **extra})
    assert resp.status_code == 201, resp.text
    return resp.json()


def assert_held_by_autonomy(body):
    assert body["will_fire"] is False
    assert body["held_by"] == "autonomy_off"
    reason = body["will_fire_reason"]
    assert "autonomy is off" in reason
    assert "set_agent_autonomy" in reason          # the next step, named
    assert body["next_run_at"] is None             # never shown as a coming run


# ---- autonomy off: every answer says the schedule is held ----------------------------

def test_a_new_agent_has_autonomy_off(client, world):
    """Ruling (3): the default for a new agent does not change."""
    assert db.get_autonomy_enabled(world.agent) is False


def test_create_says_the_schedule_is_held(client, world):
    assert_held_by_autonomy(created(client, world))


def test_get_and_list_say_the_schedule_is_held(client, world):
    sid = created(client, world)["id"]
    assert_held_by_autonomy(sched(client, world, "GET", f"/{sid}").json())
    rows = sched(client, world, "GET").json()
    assert_held_by_autonomy(next(r for r in rows if r["id"] == sid))


def test_update_says_the_schedule_is_held(client, world):
    sid = created(client, world)["id"]
    resp = sched(client, world, "PUT", f"/{sid}", json={"message": "Reply TOCK."})
    assert resp.status_code == 200, resp.text
    assert_held_by_autonomy(resp.json())


def test_enable_says_the_schedule_is_held(client, world):
    sid = created(client, world, enabled=False)["id"]
    resp = sched(client, world, "POST", f"/{sid}/enable")
    assert resp.status_code == 200, resp.text
    assert_held_by_autonomy(resp.json())


def test_an_agent_key_reads_the_hold_too(client, world):
    sid = created(client, world)["id"]
    assert_held_by_autonomy(sched(client, world, "GET", f"/{sid}", who="key").json())


# ---- a disabled schedule says it is switched off ------------------------------------

def test_disable_says_the_schedule_is_off(client, world):
    sid = created(client, world)["id"]
    body = sched(client, world, "POST", f"/{sid}/disable").json()
    assert body["will_fire"] is False
    assert body["held_by"] == "schedule_disabled"
    assert "switched off" in body["will_fire_reason"]
    assert body["next_run_at"] is None


# ---- autonomy on: the schedule fires, and the hold is gone ---------------------------

def test_with_autonomy_on_the_schedule_will_fire(client, world):
    sid = created(client, world)["id"]
    resp = autonomy(client, world, "PUT", json={"enabled": True})
    assert resp.status_code == 200, resp.text
    body = sched(client, world, "GET", f"/{sid}").json()
    assert body["will_fire"] is True
    assert body["held_by"] is None
    assert body["will_fire_reason"] is None
    assert body["next_run_at"] is not None


def test_a_disabled_schedule_with_autonomy_on_names_the_schedule_not_autonomy(client, world):
    autonomy(client, world, "PUT", json={"enabled": True})
    body = created(client, world, enabled=False)
    assert (body["will_fire"], body["held_by"]) == (False, "schedule_disabled")


# ---- ruling (2): who may set autonomy ------------------------------------------------

def test_the_owner_reads_and_sets_autonomy(client, world):
    assert autonomy(client, world, "GET").json()["autonomy_enabled"] is False
    assert autonomy(client, world, "PUT", json={"enabled": True}).status_code == 200
    assert autonomy(client, world, "GET").json()["autonomy_enabled"] is True


def test_an_agent_key_cannot_set_autonomy(client, world):
    resp = autonomy(client, world, "PUT", who="key", json={"enabled": True})
    assert resp.status_code == 403, resp.text
    assert db.get_autonomy_enabled(world.agent) is False
