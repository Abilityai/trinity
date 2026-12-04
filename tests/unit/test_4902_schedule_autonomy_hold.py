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

Fix round on #4910 (trinity-pm ruling): `will_fire` is never true for a
schedule that will not run for a fixed, readable reason, so it also holds on a
stopped agent (`agent_stopped`), on a git-sync freeze (`sync_frozen`) and on a
Workspace-delivery address that can no longer reach the agent
(`workspace_unreachable`). Every read runs off the event loop.

Real routes, the real `get_current_user`, real JWTs and a real agent key, on
the unit conftest's SQLite (the #4281 harness). Docker is stubbed (the unit island
has none): the autonomy route's container read, and the container state the
fire answer reads — "running" unless a test says otherwise.
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from database import db
from db_models import McpApiKeyCreate, UserCreate
from dependencies import create_access_token
from routers import agent_config as agent_config_router
from routers import schedules as schedules_router
from services import schedule_fire_state
from services.agent_service import autonomy as autonomy_service

pytestmark = pytest.mark.unit

BODY = {"name": "tick", "cron_expression": "* * * * *", "message": "Reply TICK.", "timezone": "UTC"}


CONTAINER = {}


def _no_running_loop():
    """True when called off the event loop (a worker thread)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return True
    return False


#: Where each fire-state read ran: True = off the event loop.
READS_OFF_LOOP = []


@pytest.fixture(autouse=True)
def container_state(monkeypatch):
    """The container state the fire answer reads: "running" by default."""
    CONTAINER.clear()
    READS_OFF_LOOP.clear()

    def read(name):
        READS_OFF_LOOP.append(_no_running_loop())
        return CONTAINER.get(name, "running")

    monkeypatch.setattr(schedule_fire_state, "_read_container_state", read)
    return CONTAINER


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
    user_key = db.create_mcp_api_key(username, McpApiKeyCreate(name="own key")).api_key
    return SimpleNamespace(username=username, email=username, user_key=user_key,
                           jwt=create_access_token({"sub": username}))


@pytest.fixture
def world():
    owner = _person("creator")
    mate = _person("operator")
    agent = f"a4902-{uuid.uuid4().hex[:8]}"
    db.register_agent_owner(agent, owner.username)
    db.share_agent(agent, owner.username, mate.username)
    key = db.create_agent_mcp_api_key(agent, owner.username).api_key
    return SimpleNamespace(agent=agent, owner=owner, mate=mate, key=key)


def _token(world, who):
    return {
        "key": lambda: world.key,
        "owner": lambda: world.owner.jwt,
        "owner_user_key": lambda: world.owner.user_key,
        "mate": lambda: world.mate.jwt,
        "mate_user_key": lambda: world.mate.user_key,
    }[who]()


def _auth(world, who):
    return {"Authorization": f"Bearer {_token(world, who)}"}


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

def test_with_autonomy_on_and_the_agent_running_the_schedule_will_fire(client, world):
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


def test_the_owners_own_user_key_sets_autonomy(client, world):
    """The real MCP path for set_agent_autonomy: a person's own user key."""
    resp = autonomy(client, world, "PUT", who="owner_user_key", json={"enabled": True})
    assert resp.status_code == 200, resp.text
    assert db.get_autonomy_enabled(world.agent) is True


@pytest.mark.parametrize("who", ["mate", "mate_user_key"])
def test_a_shared_person_cannot_set_autonomy(client, world, who):
    """A person the agent is shared with reads it but may not switch its autonomy,
    from a signed-in session or from their own user key."""
    resp = autonomy(client, world, "PUT", who=who, json={"enabled": True})
    assert resp.status_code == 403, resp.text
    assert db.get_autonomy_enabled(world.agent) is False


# ---- ruling (3) through the real create path -----------------------------------------

def test_an_agent_registered_by_the_create_path_starts_with_autonomy_off(client, world, monkeypatch):
    """`create_agent` / `deploy_system` both register through `crud._register_agent`;
    the agent it writes reads autonomy off, and a schedule on it is held."""
    from models import AgentConfig
    from services.agent_service import crud

    name = f"c4902-{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(crud, "get_agent_default_require_email", lambda: False)
    user = db.get_user_by_username(world.owner.username)
    owner = SimpleNamespace(username=world.owner.username, agent_name=None, id=user["id"])
    crud._register_agent(AgentConfig(name=name, template="local:scribe"), owner, {}, None, None)

    world.agent = name
    assert autonomy(client, world, "GET").json()["autonomy_enabled"] is False
    assert_held_by_autonomy(created(client, world))


# ---- the fixed, readable holds beyond autonomy (ruling on #4910) --------------------

def _autonomy_on(world):
    db.set_autonomy_enabled(world.agent, True)


@pytest.mark.parametrize("state", ["stopped", "missing"])
def test_a_stopped_agent_holds_the_schedule(client, world, container_state, state):
    _autonomy_on(world)
    container_state[world.agent] = state
    body = created(client, world)
    assert (body["will_fire"], body["held_by"]) == (False, "agent_stopped")
    assert "not running" in body["will_fire_reason"]
    assert "start_agent" in body["will_fire_reason"]       # the next step, named
    assert body["next_run_at"] is None
    sid = body["id"]
    for read in (sched(client, world, "GET", f"/{sid}").json(),
                 next(r for r in sched(client, world, "GET").json() if r["id"] == sid),
                 sched(client, world, "POST", f"/{sid}/enable").json()):
        assert (read["will_fire"], read["held_by"], read["next_run_at"]) == (False, "agent_stopped", None)


def test_autonomy_off_is_named_ahead_of_a_stopped_agent(client, world, container_state):
    """The scheduler meets the autonomy gate first: that is the hold named."""
    container_state[world.agent] = "stopped"
    assert created(client, world)["held_by"] == "autonomy_off"


def test_docker_unreadable_is_not_computed_never_true(client, world, container_state):
    _autonomy_on(world)
    container_state[world.agent] = None
    body = created(client, world)
    assert body["will_fire"] is None
    assert body["held_by"] is None
    assert "whether the agent is running" in body["will_fire_reason"]
    assert body["next_run_at"] is None


def _freeze(world, *, failing=True):
    db.create_git_config(agent_name=world.agent, github_repo=f"owner/{world.agent}",
                         working_branch=f"trinity/{world.agent}/x",
                         instance_id=f"inst-{world.agent}", source_mode=False)
    db.set_freeze_schedules_if_sync_failing(world.agent, True)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    # `consecutive_failures` is counted by the upsert itself, one per failed poll.
    for _ in range(5 if failing else 1):
        db.upsert_sync_state(world.agent, last_sync_status="failed" if failing else "success",
                             last_check_at=now)


def test_a_git_sync_freeze_holds_the_schedule(client, world):
    _autonomy_on(world)
    _freeze(world)
    body = created(client, world)
    assert (body["will_fire"], body["held_by"]) == (False, "sync_frozen")
    reason = body["will_fire_reason"]
    assert "git sync is failing" in reason and "last sync failed" in reason
    assert "get_git_sync_state" in reason                  # the next step, named
    assert body["next_run_at"] is None


def test_the_freeze_flag_with_a_healthy_sync_does_not_hold(client, world):
    _autonomy_on(world)
    _freeze(world, failing=False)
    assert created(client, world)["will_fire"] is True


def test_a_delivery_address_that_left_the_roster_holds_the_schedule(client, world):
    _autonomy_on(world)
    body = created(client, world, deliver_to_workspace_email=world.mate.email)
    assert body["will_fire"] is True, body                 # still shared: it fires
    db.unshare_agent(world.agent, world.owner.username, world.mate.username)
    read = sched(client, world, "GET", f"/{body['id']}").json()
    assert (read["will_fire"], read["held_by"]) == (False, "workspace_unreachable")
    assert world.mate.email in read["will_fire_reason"]
    assert "update_agent_schedule" in read["will_fire_reason"]
    assert read["next_run_at"] is None


def test_every_fire_state_read_runs_off_the_event_loop(client, world, monkeypatch):
    """Ruling: the autonomy read (and every other read the answer needs) is off
    the event loop, so a list, a read and a toggle never block the worker."""
    real = schedule_fire_state._read_autonomy
    where = []

    def autonomy_read(name):
        where.append(_no_running_loop())
        return real(name)

    monkeypatch.setattr(schedule_fire_state, "_read_autonomy", autonomy_read)
    sid = created(client, world)["id"]
    sched(client, world, "GET", f"/{sid}")
    sched(client, world, "GET")
    sched(client, world, "PUT", f"/{sid}", json={"message": "Reply TOCK."})
    sched(client, world, "POST", f"/{sid}/enable")
    assert len(where) >= 5 and all(where), where
    assert READS_OFF_LOOP and all(READS_OFF_LOOP), READS_OFF_LOOP


# ---- agent_stopped agrees with #4891's cron skip (merge of #4908) ---------------------
#
# The scheduler skips a cron fire when the backend's run-state read
# (`agent_run_state.run_state`) says `stopped`, recording the skip with that
# read's sentence. The hold must name that same condition in the same words: a
# container that is being started (restarting, a fresh `created`, the
# `agent_starting:` marker) is fired by the scheduler, so it is not held.

from services import agent_run_state  # noqa: E402


def test_a_stopped_agent_is_held_in_the_words_the_skipped_fire_carries(client, world, container_state):
    _autonomy_on(world)
    container_state[world.agent] = "stopped"
    reason = created(client, world)["will_fire_reason"]
    # The exact sentence the scheduler writes as the skipped row's reason.
    assert agent_run_state.not_running_detail(world.agent, "exited") in reason
    assert "skipped" in reason


def test_an_agent_being_started_is_not_held(client, world, container_state):
    """The scheduler fires on `starting` (the dispatch retries carry it)."""
    _autonomy_on(world)
    container_state[world.agent] = "starting"
    body = created(client, world)
    assert (body["will_fire"], body["held_by"]) == (True, None)
    assert body["next_run_at"] is not None


def _container(status, error=""):
    return SimpleNamespace(status=status, labels={"trinity.platform": "agent"},
                           attrs={"State": {"Error": error}})


@pytest.mark.parametrize("status,error,starting", [
    ("running", "", False),
    ("exited", "", False),
    ("dead", "", False),
    ("created", "start failed", False),
    ("created", "", False),       # a replacement between create and start
    ("restarting", "", False),
    ("exited", "", True),         # mid-recreate: the start path holds the marker
])
def test_the_real_read_holds_exactly_when_the_run_state_gate_skips(monkeypatch, status, error, starting):
    """The real `_read_container_state` against #4891's classifier, over every
    container shape it distinguishes: `stopped` here iff the cron fire is skipped."""
    from services import docker_service
    container = _container(status, error)
    monkeypatch.undo()   # drop the autouse stub of `_read_container_state`
    monkeypatch.setattr(docker_service, "agent_container_state",
                        lambda name: "running" if status == "running" else "stopped")
    monkeypatch.setattr(docker_service, "get_agent_container", lambda name: container)
    monkeypatch.setattr(agent_run_state, "is_starting", lambda name: starting)

    state = schedule_fire_state._read_container_state("a4902")
    skipped = agent_run_state.run_state("a4902", container).state == agent_run_state.STOPPED
    assert (state == "stopped") is skipped
    facts = schedule_fire_state.AgentFireFacts(
        agent_name="a4902", autonomy_enabled=True, container_state=state, frozen=False)
    assert (schedule_fire_state.fire_state(True, facts)["held_by"] == "agent_stopped") is skipped


def test_the_real_read_of_a_missing_container_being_recreated_is_starting(monkeypatch):
    from services import docker_service
    monkeypatch.undo()
    monkeypatch.setattr(docker_service, "agent_container_state", lambda name: "missing")
    monkeypatch.setattr(agent_run_state, "is_starting", lambda name: True)
    assert schedule_fire_state._read_container_state("a4902") == "starting"
    monkeypatch.setattr(agent_run_state, "is_starting", lambda name: False)
    assert schedule_fire_state._read_container_state("a4902") == "missing"
