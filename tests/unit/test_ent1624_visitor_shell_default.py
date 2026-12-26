"""visitor_shell is off for new agents, and a visitor's turn sets up no
standing work (abilityai/trinity-enterprise#1624).

* **The default.** `visitor_shell` ("Channel and public visitors may run
  commands") used to be on whenever the agent's guardrails did not mention it.
  It is now off: a new agent is created with `{"visitor_shell": false}` stored,
  and a setting that is not there reads off.
* **Existing agents keep exactly what they had.** A data migration on both
  tracks (`db/migrations.py::visitor_shell_default_off` and the Alembic
  revision 0129) writes `visitor_shell: true` into every row that read on only
  because the key was missing, so for every stored value the new rule answers
  what the old rule answered. In the same transaction it records which live
  agents are on, and the boot step files one alert per agent from that record,
  once.
* **Standing work.** A turn that is not the owner's (a visitor, a person the
  agent is shared with) cannot set up work that later runs as the owner:
  schedules, loops, reminders, events and event subscriptions, whatever the
  switch says. With the switch on, work a visitor's turn leaves behind can
  still do it after the turn ends: a known limit, pinned by
  `test_known_limit_a_run_a_visitor_turn_starts_sets_up_standing_work_after_that_turn_ends`. The refusal carries a code: `standing_work_refused` for the turn
  itself, `standing_work_turn_running` when such a turn is running on the agent
  and the request does not name it. Owner-tier routes keep following the switch.

Real routes, the real `get_current_user`, real agent keys and real execution
rows on the unit conftest's SQLite; the migration through the real SQLite
runner, the Alembic revision on SQLite, and on PostgreSQL when
`TEST_POSTGRES_URL` names a test database.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import sqlite3
import threading
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import dependencies as dep
from db_harness import db_backend  # noqa: F401 - the PostgreSQL tier
from database import db
from db.write_params import TaskExecutionFields
from db_models import UserCreate
from dependencies import create_access_token, get_current_user
from routers import agent_config as agent_config_router
from routers import event_subscriptions as event_subscriptions_router
from routers import loops as loops_router
from routers import operator_queue as operator_queue_router
from routers import reminders as reminders_router
from routers import schedules as schedules_router
from services import route_tier_service
from services import turn_tier_service

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_BACKEND = _REPO / "src" / "backend"
TURN = "X-Trinity-Execution-Id"
REVISION = "0129_visitor_shell_default_off"
PREVIOUS = "0128_execution_source_matched_user"
# The head before either revision of this pair of changes; the PostgreSQL test
# upgrades from here so the matched-account column revision runs first.
BEFORE_BOTH = "0127_operator_queue_raise_history"
MIGRATION = "visitor_shell_default_off"
KIND = "visitor_shell_default_changed"
MARKER = "visitor_shell_alert_pending"
REFUSED = "standing_work_refused"
RUNNING = "standing_work_turn_running"


# ---------------------------------------------------------------------------
# A world on the real database
# ---------------------------------------------------------------------------

def _person(role="creator"):
    username = f"v1624-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(UserCreate(username=username, email=username, role=role, password="x"))
    user = db.get_user_by_username(username)
    return SimpleNamespace(username=username, id=user["id"], jwt=create_access_token({"sub": username}))


def _agent(owner, **kw):
    name = f"v1624-{uuid.uuid4().hex[:8]}"
    assert db.register_agent_owner(name, owner.username, **kw)
    return name


def _run(agent, trigger, user_id=None, *, done=False):
    row = db.create_task_execution(agent, "work", trigger, TaskExecutionFields(source_user_id=user_id))
    if done:
        assert db.update_execution_status(row.id, "success")
    return row.id


@pytest.fixture
def client(monkeypatch):
    app = FastAPI()
    for module in (schedules_router, reminders_router, event_subscriptions_router, agent_config_router):
        app.include_router(module.router)
    app.include_router(loops_router.agent_router)
    app.include_router(operator_queue_router.router)

    @app.get("/api/agents/{name}/uncensused")
    def uncensused(name: str, current_user=Depends(get_current_user)):
        """An agent-naming route the census has never seen: owner tier to the fence."""
        return {"ok": True}

    @app.get("/owner-check")
    def owner_check(agent: str, current_user=Depends(get_current_user)):
        dep.assert_agent_owner(current_user, agent)
        return {"ok": True}

    container = SimpleNamespace(status="running", attrs={"Config": {"Labels": {}}})
    monkeypatch.setattr(agent_config_router, "get_agent_container", lambda name: container)
    return TestClient(app)


@pytest.fixture
def world():
    """An agent whose owner turned the visitor switch ON, a person it is shared
    with, its key, and an owner turn that is running."""
    owner, mate = _person("creator"), _person("operator")
    agent = _agent(owner)
    db.share_agent(agent, owner.username, mate.username)
    assert db.set_guardrails_config(agent, {"visitor_shell": True})
    key = db.create_agent_mcp_api_key(agent, owner.username).api_key
    return SimpleNamespace(agent=agent, owner=owner, mate=mate, key=key,
                           owner_live=_run(agent, "user", owner.id))


def _send(client, world, method, path, *, turn=None, who="key", **kw):
    token = world.key if who == "key" else getattr(world, who).jwt
    headers = {"Authorization": f"Bearer {token}"}
    if turn:
        headers[TURN] = turn
    return client.request(method, path, headers=headers, **kw)


def _refusal(resp):
    assert resp.status_code == 403, resp.text
    return resp.json()["detail"]


# ---------------------------------------------------------------------------
# 1. A new agent starts with the switch off
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("kw", [
    {},
    # an agent another agent created, and an ephemeral one
    {"is_ephemeral": True, "ephemeral_expires_at": "2099-01-01T00:00:00Z",
     "ephemeral_max_executions": 3, "spawned_by_agent": "a-parent"},
    {"is_system": True},
], ids=["plain", "spawned-ephemeral", "system"])
def test_a_new_agent_starts_with_the_switch_off(kw):
    """`register_agent_owner` is the one insert every create path goes through
    (UI and API, templates, agent-spawned and ephemeral agents, deploy, import,
    fork, the system agent)."""
    agent = _agent(_person(), **kw)
    assert turn_tier_service.visitor_shell_allowed(db, agent) is False
    assert db.get_guardrails_config(agent) == {"visitor_shell": False}


def test_a_visitor_turn_on_a_new_agent_gets_no_shell_from_the_turn_tier_route():
    """The answer the hook and the Gemini/Codex runtimes act on."""
    from routers import agents as agents_router
    owner = _person()
    agent = _agent(owner)
    key = db.create_agent_mcp_api_key(agent, owner.username).api_key
    visitor = _run(agent, "slack")
    request = SimpleNamespace(headers={"Authorization": f"Bearer {key}"})
    answer = asyncio.run(agents_router.agent_execution_turn_tier(agent, visitor, request))
    assert (answer["tier"], answer["kind"], answer["shell"]) == ("share", "visitor", False)


def test_the_guardrails_route_shows_a_new_agent_switched_off(client):
    owner = _person()
    agent = _agent(owner)
    resp = client.get(f"/api/agents/{agent}/guardrails", headers={"Authorization": f"Bearer {owner.jwt}"})
    assert resp.status_code == 200, resp.text
    assert resp.json()["guardrails"] == {"visitor_shell": False}


def test_a_templates_run_limits_keep_the_switch_off():
    from services.agent_service import crud
    agent = _agent(_person())
    crud._store_declared_run_limits(agent, {"max_turns_task": 300})
    assert db.get_guardrails_config(agent)["visitor_shell"] is False
    assert turn_tier_service.visitor_shell_allowed(db, agent) is False


@pytest.mark.parametrize("body", [{}, {"max_turns_chat": 5}], ids=["empty", "key-omitted"])
def test_a_save_that_leaves_the_switch_out_turns_it_off(client, world, body):
    """The PUT replaces the whole config; a value that is not there is off now."""
    resp = _send(client, world, "PUT", f"/api/agents/{world.agent}/guardrails", who="owner", json=body)
    assert resp.status_code == 200, resp.text
    assert turn_tier_service.visitor_shell_allowed(db, world.agent) is False


def test_a_null_switch_is_refused_and_changes_nothing(client, world):
    resp = _send(client, world, "PUT", f"/api/agents/{world.agent}/guardrails", who="owner",
                 json={"visitor_shell": None})
    assert resp.status_code == 400, resp.text
    assert turn_tier_service.visitor_shell_allowed(db, world.agent) is True


@pytest.mark.parametrize("stored", [None, {}, {"tool_access": {}}, {"max_turns_chat": 5}])
def test_a_setting_that_is_not_there_reads_off(stored):
    reader = SimpleNamespace(get_guardrails_config=lambda agent, strict=False: stored)
    assert turn_tier_service.visitor_shell_allowed(reader, "a") is False
    assert turn_tier_service.shell_allowed(reader, "a", "share", "visitor") is False


# ---------------------------------------------------------------------------
# 2. A visitor turn never sets up standing work, whatever the switch
# ---------------------------------------------------------------------------

def _standing_work_routes():
    rows = {(r["method"], r["path"]) for r in route_tier_service.TABLE.values() if r.get("standing_work")}
    return sorted(rows | set(route_tier_service.STANDING_WORK_UNNAMED))


def _concrete(template, agent):
    return (template.replace("{name}", agent).replace("{agent_name}", agent)
            .replace("{schedule_id}", "s-none").replace("{subscription_id}", "sub-none"))


@pytest.mark.parametrize("method,template", _standing_work_routes())
def test_a_visitor_turn_sets_up_no_standing_work_with_the_switch_on(client, world, method, template):
    """Every route the census marks as standing work. The body is empty on
    purpose: a request the fence lets through stops at validation (422) or
    at the missing schedule (404), never at a 403 with this code."""
    visitor = _run(world.agent, "slack")
    detail = _refusal(_send(client, world, method, _concrete(template, world.agent), turn=visitor, json={}))
    assert detail == {"code": REFUSED, "message": dep.STANDING_WORK_REFUSED}


def test_the_census_still_lists_the_standing_work_this_rule_covers():
    """The rule is the census's standing-work family, not a list of its own."""
    routes = set(_standing_work_routes())
    for expected in [("POST", "/api/agents/{name}/schedules"), ("POST", "/api/agents/{name}/loops"),
                     ("POST", "/api/agents/{name}/reminders"),
                     ("POST", "/api/agents/{name}/event-subscriptions"),
                     ("PUT", "/api/event-subscriptions/{subscription_id}"), ("POST", "/api/events")]:
        assert expected in routes


def test_the_census_keeps_conditional_schedule_create_routes_in_owner_tier():
    """#5225: agent create/deploy routes stay in OWNER_TIER_UNNAMED (for plain creates),
    and are fenced as standing work when materializing declared `schedules:`."""
    from services import route_tier_service

    expected = {
        ("POST", "/api/agents"),
        ("POST", "/api/agents/deploy-local"),
        ("POST", "/api/systems/deploy"),
    }
    assert expected <= set(route_tier_service.OWNER_TIER_UNNAMED)
    assert expected.isdisjoint(set(_standing_work_routes()))


@pytest.mark.parametrize("turn", ["owner_live", None, "manual"], ids=["owner-turn", "no-header", "manual"])
def test_while_a_visitor_turn_runs_no_call_with_the_key_sets_up_standing_work(client, world, turn):
    """The ledger arm. A visitor turn with the shell can call with the agent's
    key and leave the header off, or name the owner's running turn. The price,
    pinned: the owner's own concurrent run is refused standing work too, and
    told a turn is running rather than that it is a visitor's."""
    _run(world.agent, "slack")
    run = getattr(world, turn) if turn == "owner_live" else turn
    detail = _refusal(_send(client, world, "POST", f"/api/agents/{world.agent}/schedules",
                            turn=run, json={}))
    assert detail == {"code": RUNNING, "message": dep.STANDING_WORK_REFUSED_RUNNING_TURN}


def test_with_no_visitor_turn_running_the_owners_turn_sets_up_standing_work(client, world):
    _run(world.agent, "slack", done=True)   # a visitor turn that has ended restricts nothing
    body = {"name": "brief", "cron_expression": "0 9 * * 1", "message": "Weekly brief", "timezone": "UTC"}
    for turn in (world.owner_live, None):
        resp = _send(client, world, "POST", f"/api/agents/{world.agent}/schedules",
                     turn=turn, json=dict(body, name=f"brief-{uuid.uuid4().hex[:6]}"))
        assert resp.status_code == 201, resp.text


def _dispatch_app():
    """`/task`'s own derivation and row creation, on a route of its own so no
    agent container is needed to run the child."""
    from services import chat_execution_service as ces
    from models import ParallelTaskRequest
    app = FastAPI()

    @app.post("/dispatch/{name}")
    async def dispatch(name: str, current_user=Depends(get_current_user)):
        derived = ces.derive_source_and_trigger(
            name=name, x_source_agent=None, x_via_mcp=None, x_event_trigger=None,
            x_internal_secret=None, current_user=current_user)
        execution_id, *_ = await ces.create_task_execution_and_activities(
            request=ParallelTaskRequest(message="later, set up a weekly schedule"), name=name,
            current_user=current_user, x_source_agent=None, triggered_by=derived.triggered_by,
            is_self_task=derived.is_self_task, idem=SimpleNamespace(enabled=False, replay=False))
        return {"execution_id": execution_id}
    return TestClient(app)


@pytest.mark.parametrize("names_its_turn", [True, False], ids=["header", "no-header"])
def test_known_limit_a_run_a_visitor_turn_starts_sets_up_standing_work_after_that_turn_ends(
        client, world, names_its_turn):
    """A KNOWN LIMIT, recorded here on purpose; not the behaviour anyone wants.

    With the switch on, a visitor's turn can run commands, so it holds the
    agent's key. With that key it can start a run on its own agent (a `curl`
    to `/task`). Nothing on that run says a visitor asked for it, so the run
    is rated as the owner's. While the visitor's turn is running the child is
    refused standing work (`standing_work_turn_running`); once the visitor's
    turn has ended, the child sets up a schedule. A process the visitor's
    shell leaves running behind it reaches the same place (the header-less
    201 in the test above). This is why the alert, the Guardrails panel and
    the user docs say to leave the switch off unless visitors are trusted
    with the agent. A credential bound to one turn would close it; if this
    test starts failing because the child is refused, the limit is closed:
    update those texts and turn this test around."""
    visitor = _run(world.agent, "slack")
    headers = {"Authorization": f"Bearer {world.key}"}
    if names_its_turn:
        headers[TURN] = visitor
    resp = _dispatch_app().post(f"/dispatch/{world.agent}", headers=headers)
    assert resp.status_code == 200, resp.text
    child = resp.json()["execution_id"]
    assert db.get_execution(child).triggered_by == "manual"
    assert turn_tier_service.turn_actor(db, world.agent, child)[0] == turn_tier_service.OWNER
    body = {"cron_expression": "0 9 * * 1", "message": "Weekly brief", "timezone": "UTC"}

    detail = _refusal(_send(client, world, "POST", f"/api/agents/{world.agent}/schedules",
                            turn=child, json=dict(body, name=f"left-{uuid.uuid4().hex[:6]}")))
    assert detail["code"] == RUNNING

    assert db.update_execution_status(visitor, "success")
    resp = _send(client, world, "POST", f"/api/agents/{world.agent}/schedules",
                 turn=child, json=dict(body, name=f"left-{uuid.uuid4().hex[:6]}"))
    assert resp.status_code == 201, resp.text


@pytest.mark.parametrize("trigger", ["schedule", "reminder", "loop", "event"])
def test_a_run_the_owner_set_up_may_still_set_up_standing_work(client, world, trigger):
    """A reminder's run creating its follow-up: the owner set it up, so it is the owner's turn."""
    run = _run(world.agent, trigger)
    resp = _send(client, world, "POST", f"/api/agents/{world.agent}/reminders", turn=run, json={})
    assert resp.status_code != 403, resp.text


def test_a_shared_persons_turn_gets_the_same_code(client, world):
    mate_turn = _run(world.agent, "user", world.mate.id)
    detail = _refusal(_send(client, world, "POST", f"/api/agents/{world.agent}/loops",
                            turn=mate_turn, json={}))
    assert detail == {"code": REFUSED, "message": dep.STANDING_WORK_REFUSED}


def test_a_visitor_turn_with_the_switch_off_gets_the_same_code(client, world):
    assert db.set_guardrails_config(world.agent, {"visitor_shell": False})
    visitor = _run(world.agent, "slack")
    detail = _refusal(_send(client, world, "POST", f"/api/agents/{world.agent}/reminders",
                            turn=visitor, json={}))
    assert detail["code"] == REFUSED


def test_owner_tier_routes_still_follow_the_switch_for_a_visitor_turn(client, world):
    """Not this change: with the switch on a visitor turn keeps the owner-tier
    routes (it has the shell anyway); with it off they are refused, in the
    plain-string shape they always had."""
    visitor = _run(world.agent, "slack")
    for path in (f"/api/agents/{world.agent}/uncensused", f"/owner-check?agent={world.agent}"):
        assert _send(client, world, "GET", path, turn=visitor).status_code == 200
    assert db.set_guardrails_config(world.agent, {"visitor_shell": False})
    for path in (f"/api/agents/{world.agent}/uncensused", f"/owner-check?agent={world.agent}"):
        assert _refusal(_send(client, world, "GET", path, turn=visitor)) == dep.OWNER_TIER_TURN_REFUSED


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/agents/{a}/schedules"),
    ("POST", "/api/agents/{a}/schedules/s-none/disable"),
    ("POST", "/api/agents/{a}/reminders/r-none/cancel"),
])
def test_reading_disabling_and_cancelling_stay_open_to_a_visitor_turn(client, world, method, path):
    visitor = _run(world.agent, "slack")
    resp = _send(client, world, method, path.replace("{a}", world.agent), turn=visitor)
    assert resp.status_code != 403, resp.text


# ---------------------------------------------------------------------------
# 2b. With a door that matched an account (abilityai/trinity-enterprise#1625)
# ---------------------------------------------------------------------------
# A Telegram or WhatsApp DM, a public link or a keyless MCP turn whose verified
# address matched an account with access is rated as that account, not as a
# visitor. A Slack sender is never matched, so the unmatched row below is one.
# These four pin how that rule and this change's standing-work rule meet.

def _door_run(agent, trigger, matched_user_id=None):
    """A door's row as the door writes it: no `source_user_id`, the matched
    account (if any) in `source_matched_user_id`."""
    return db.create_task_execution(
        agent, "work", trigger, TaskExecutionFields(source_matched_user_id=matched_user_id)).id


def _turn_tier_answer(world, execution_id):
    """The answer the guard hook and the Gemini/Codex runtimes act on."""
    from routers import agents as agents_router
    request = SimpleNamespace(headers={"Authorization": f"Bearer {world.key}"})
    return asyncio.run(agents_router.agent_execution_turn_tier(world.agent, execution_id, request))


_SCHEDULE = {"cron_expression": "0 9 * * 1", "message": "Weekly brief", "timezone": "UTC"}


@pytest.mark.parametrize("trigger", ["telegram", "whatsapp", "public", "mcp"])
def test_a_door_matched_owner_turn_sets_up_standing_work_and_has_the_shell_with_the_switch_off(
        client, world, trigger):
    """The owner reached through a door that matched them is the owner, so
    neither the switch nor the standing-work rule for visitors applies."""
    assert db.set_guardrails_config(world.agent, {"visitor_shell": False})
    turn = _door_run(world.agent, trigger, world.owner.id)
    answer = _turn_tier_answer(world, turn)
    assert (answer["tier"], answer["shell"]) == (turn_tier_service.OWNER, True)
    resp = _send(client, world, "POST", f"/api/agents/{world.agent}/schedules", turn=turn,
                 json=dict(_SCHEDULE, name=f"matched-{uuid.uuid4().hex[:6]}"))
    assert resp.status_code == 201, resp.text


@pytest.mark.parametrize("switch", [True, False], ids=["switch-on", "switch-off"])
def test_a_door_matched_shared_persons_turn_has_no_shell_and_no_standing_work_whatever_the_switch(
        client, world, switch):
    """A shared person matched on a door is a shared person, not a visitor: the
    switch, which may give a visitor the shell, never gives it to them."""
    assert db.set_guardrails_config(world.agent, {"visitor_shell": switch})
    turn = _door_run(world.agent, "telegram", world.mate.id)
    answer = _turn_tier_answer(world, turn)
    assert (answer["tier"], answer["kind"], answer["shell"]) == ("share", "person", False)
    detail = _refusal(_send(client, world, "POST", f"/api/agents/{world.agent}/schedules", turn=turn,
                            json=dict(_SCHEDULE, name=f"matched-{uuid.uuid4().hex[:6]}")))
    assert detail == {"code": REFUSED, "message": dep.STANDING_WORK_REFUSED}


def test_an_unmatched_visitor_with_the_switch_on_has_the_shell_and_no_standing_work(client, world):
    """A door that matched no account leaves a visitor: the switch (on in
    `world`) gives the shell, and standing work is still refused."""
    turn = _door_run(world.agent, "slack")
    answer = _turn_tier_answer(world, turn)
    assert (answer["tier"], answer["kind"], answer["shell"]) == ("share", "visitor", True)
    detail = _refusal(_send(client, world, "POST", f"/api/agents/{world.agent}/schedules", turn=turn,
                            json=dict(_SCHEDULE, name=f"visitor-{uuid.uuid4().hex[:6]}")))
    assert detail == {"code": REFUSED, "message": dep.STANDING_WORK_REFUSED}


def test_while_a_door_matched_shared_persons_turn_runs_the_owners_turn_gets_the_running_code(
        client, world):
    """A matched shared person's running turn fences the agent's key as any
    shared person's does: the owner's own turn is refused standing work with
    the running-turn code, and, unlike a visitor's turn with the switch on (as
    in `world`), it also fences the owner-tier routes."""
    _door_run(world.agent, "telegram", world.mate.id)
    detail = _refusal(_send(client, world, "POST", f"/api/agents/{world.agent}/schedules",
                            turn=world.owner_live,
                            json=dict(_SCHEDULE, name=f"owner-{uuid.uuid4().hex[:6]}")))
    assert detail == {"code": RUNNING, "message": dep.STANDING_WORK_REFUSED_RUNNING_TURN}
    assert _refusal(_send(client, world, "GET", f"/owner-check?agent={world.agent}",
                          turn=world.owner_live)) == dep.OWNER_TIER_TURN_REFUSED_RUNNING_TURN


# ---------------------------------------------------------------------------
# 2c. A person seated on the agent (trinity-enterprise#1318)
# ---------------------------------------------------------------------------
# An optional module may seat a person on an agent. While the owner leaves
# `primary_reach` on, their turn is owner tier with the kind `seat` and has the
# shell, but the agent's key in that turn is still held to the person: no
# owner-tier route and no standing work (a schedule the key creates would be
# recorded as the owner's and outlive the seat). With `primary_reach` off they
# are a shared person. The two guardrails keys live in one stored object and
# each keeps its own rule on a save.

@pytest.fixture
def seated(world, monkeypatch):
    """`world`, with its shared person seated on the agent by a provider
    registered the way an optional module registers one."""
    monkeypatch.setattr(turn_tier_service, "_seat_reach_provider", turn_tier_service._seat_reach_provider)
    turn_tier_service.register_seat_reach_provider(
        lambda db_, user_id, agent_name: (user_id, agent_name) == (world.mate.id, world.agent))
    world.seat_turn = _run(world.agent, "user", world.mate.id)
    return world


def test_a_seated_persons_turn_with_reach_on_has_the_shell_and_sets_up_schedules_as_themselves(client, seated):
    """Reach on (not stored, so on): owner tier with the kind `seat` and the
    shell. A schedule set up in the turn is recorded as the seated person,
    never as the owner (trinity-enterprise#1623); the owner-tier routes keep
    their plain-string refusal."""
    answer = _turn_tier_answer(seated, seated.seat_turn)
    assert (answer["tier"], answer["kind"], answer["shell"]) == (turn_tier_service.OWNER, "seat", True)
    resp = _send(client, seated, "POST", f"/api/agents/{seated.agent}/schedules",
                 turn=seated.seat_turn, json=dict(_SCHEDULE, name=f"seat-{uuid.uuid4().hex[:6]}"))
    assert resp.status_code == 201, resp.text
    assert db.get_schedule(resp.json()["id"]).owner_id == seated.mate.id
    assert _refusal(_send(client, seated, "GET", f"/api/agents/{seated.agent}/uncensused",
                          turn=seated.seat_turn)) == dep.OWNER_TIER_TURN_REFUSED


def test_a_seated_persons_turn_with_reach_off_is_a_shared_persons(client, seated):
    """Reach off: a shared person, no shell (the answer says the owner turned
    it off), and the same standing-work refusal, whatever `visitor_shell` says."""
    assert db.set_guardrails_config(seated.agent, {"visitor_shell": True, "primary_reach": False})
    answer = _turn_tier_answer(seated, seated.seat_turn)
    assert (answer["tier"], answer["kind"], answer["shell"]) == ("share", "person", False)
    assert answer.get("reason") == turn_tier_service.SEAT_REACH_OFF
    detail = _refusal(_send(client, seated, "POST", f"/api/agents/{seated.agent}/schedules",
                            turn=seated.seat_turn,
                            json=dict(_SCHEDULE, name=f"seat-{uuid.uuid4().hex[:6]}")))
    assert detail == {"code": REFUSED, "message": dep.STANDING_WORK_REFUSED}


def test_a_save_of_one_guardrails_switch_keeps_or_clears_the_other_by_its_own_rule(client, world):
    """A save that carries only `primary_reach` leaves `visitor_shell` out, so
    it is off (the rule of this change: a save that leaves it out turns it
    off). A save that carries only `visitor_shell` keeps the stored
    `primary_reach` (a save that leaves it out keeps it)."""
    url = f"/api/agents/{world.agent}/guardrails"
    resp = _send(client, world, "PUT", url, who="owner", json={"primary_reach": False})
    assert resp.status_code == 200, resp.text
    assert db.get_guardrails_config(world.agent) == {"primary_reach": False}
    assert turn_tier_service.visitor_shell_allowed(db, world.agent) is False
    resp = _send(client, world, "PUT", url, who="owner", json={"visitor_shell": True})
    assert resp.status_code == 200, resp.text
    assert db.get_guardrails_config(world.agent) == {"visitor_shell": True, "primary_reach": False}
    assert turn_tier_service.visitor_shell_allowed(db, world.agent) is True
    assert turn_tier_service.seat_reach_setting(db, world.agent) is False
    resp = _send(client, world, "GET", url, who="owner")
    assert resp.json()["guardrails"] == {"visitor_shell": True, "primary_reach": False}


SEAT_REACH_ROWS = {
    "reach-off": ('{"primary_reach": false}', {"primary_reach": False, "visitor_shell": True}),
    "reach-on-shell-off": ('{"primary_reach": true, "visitor_shell": false}',
                           {"primary_reach": True, "visitor_shell": False}),
}


@pytest.mark.parametrize("runner", ["sqlite", "alembic"])
def test_the_migration_keeps_a_stored_seat_reach_switch(full_sqlite, monkeypatch, runner):
    """The migration writes only `visitor_shell`; `primary_reach` stays as
    stored, on both runners."""
    for name, (raw, _after) in SEAT_REACH_ROWS.items():
        full_sqlite.execute(
            "INSERT INTO agent_ownership (agent_name, owner_id, created_at, guardrails_config)"
            " VALUES (?, 1, '2026-12-01T00:00:00Z', ?)", (name, raw))
    full_sqlite.commit()
    if runner == "sqlite":
        from db.migrations import _migrate_visitor_shell_default_off
        _migrate_visitor_shell_default_off(full_sqlite.cursor(), full_sqlite)
    else:
        import sqlalchemy as sa
        rev = _revision()
        engine = sa.create_engine("sqlite://", creator=lambda: full_sqlite)
        with engine.begin() as conn:
            monkeypatch.setattr(rev.op, "get_bind", lambda: conn)
            rev.upgrade()
    stored = _stored(full_sqlite)
    assert {name: json.loads(stored[name]) for name in SEAT_REACH_ROWS} == {
        name: after for name, (_raw, after) in SEAT_REACH_ROWS.items()}
    assert _marker(full_sqlite) == ["reach-off"]


# ---------------------------------------------------------------------------
# 3. The migration: existing agents keep exactly what they had
# ---------------------------------------------------------------------------

def _old_rule(raw):
    """What `visitor_shell_allowed` answered for a stored value before this
    change (absent meant on), frozen here as the oracle."""
    if not raw:
        return True
    try:
        config = json.loads(raw)
    except ValueError:
        return False
    if config is None:
        return True
    if not isinstance(config, dict):
        return False
    value = config.get("visitor_shell", True)
    return value if isinstance(value, bool) else False


# name -> (stored text, deleted, ephemeral, expected text after, alerted)
ROWS = {
    "null-blob": (None, False, False, '{"visitor_shell": true}', True),
    "empty-text": ("", False, False, '{"visitor_shell": true}', True),
    "json-null": ("null", False, False, '{"visitor_shell": true}', True),
    "empty-object": ("{}", False, False, '{"visitor_shell": true}', True),
    "other-keys": ('{"max_turns_chat": 5, "extra_bash_deny": ["curl"]}', False, False,
                   '{"max_turns_chat": 5, "extra_bash_deny": ["curl"], "visitor_shell": true}', True),
    "explicit-true": ('{"visitor_shell": true}', False, False, '{"visitor_shell": true}', True),
    "explicit-false": ('{"visitor_shell": false}', False, False, '{"visitor_shell": false}', False),
    "not-a-boolean": ('{"visitor_shell": "yes"}', False, False, '{"visitor_shell": "yes"}', False),
    "a-list": ("[]", False, False, "[]", False),
    "a-number": ("5", False, False, "5", False),
    "broken": ("{bad", False, False, "{bad", False),
    "whitespace": ("  ", False, False, "  ", False),
    "deleted": (None, True, False, '{"visitor_shell": true}', False),
    "ephemeral": (None, False, True, '{"visitor_shell": true}', False),
}
ALERTED = sorted(name for name, row in ROWS.items() if row[4])


def test_the_oracle_and_the_expected_rows_agree():
    """Every expected row reads, under the new rule, what the old rule read."""
    from services import turn_tier_service as t
    for name, (raw, _d, _e, after, _a) in ROWS.items():
        def reader(agent, strict=False, _after=after):
            if not _after:
                return {}
            return json.loads(_after)
        try:
            new = t.visitor_shell_allowed(SimpleNamespace(get_guardrails_config=reader), name)
        except Exception:  # noqa: BLE001
            new = False
        assert new is _old_rule(raw), name


def _seed_sqlite(conn):
    for name, (raw, deleted, ephemeral, _after, _a) in ROWS.items():
        conn.execute(
            "INSERT INTO agent_ownership (agent_name, owner_id, created_at, guardrails_config,"
            " deleted_at, is_ephemeral) VALUES (?, 1, '2026-12-01T00:00:00Z', ?, ?, ?)",
            (name, raw, "2026-12-02T00:00:00Z" if deleted else None, 1 if ephemeral else 0))
    conn.commit()


def _stored(conn):
    return dict(conn.execute("SELECT agent_name, guardrails_config FROM agent_ownership").fetchall())


def _marker(conn):
    row = conn.execute("SELECT value FROM system_settings WHERE key = ?", (MARKER,)).fetchone()
    return None if row is None else json.loads(row[0])


def _assert_migrated(stored, marker):
    assert stored == {name: row[3] for name, row in ROWS.items()}
    assert sorted(marker) == ALERTED


@pytest.fixture
def full_sqlite(tmp_path):
    """A SQLite database with the whole current schema, every other migration
    recorded as applied: the state of an upgraded install about to run this one."""
    from db import migrations
    from db.schema import init_schema
    conn = sqlite3.connect(str(tmp_path / "upgraded.db"))
    init_schema(conn.cursor(), conn)
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name TEXT PRIMARY KEY, applied_at TEXT NOT NULL)")
    conn.executemany("INSERT OR IGNORE INTO schema_migrations VALUES (?, 'then')",
                     [(n,) for n, _ in migrations.MIGRATIONS if n != MIGRATION])
    conn.commit()
    yield conn
    conn.close()


def test_the_sqlite_runner_materialises_and_records_the_agents_to_tell(full_sqlite):
    from db.migrations import run_all_migrations
    _seed_sqlite(full_sqlite)
    run_all_migrations(full_sqlite.cursor(), full_sqlite)
    _assert_migrated(_stored(full_sqlite), _marker(full_sqlite))
    applied = {r[0] for r in full_sqlite.execute("SELECT name FROM schema_migrations")}
    assert MIGRATION in applied


def test_a_rerun_changes_nothing_and_never_refills_a_drained_record(full_sqlite):
    from db.migrations import _migrate_visitor_shell_default_off
    _seed_sqlite(full_sqlite)
    _migrate_visitor_shell_default_off(full_sqlite.cursor(), full_sqlite)
    first = _stored(full_sqlite)
    full_sqlite.execute("UPDATE system_settings SET value = '[]' WHERE key = ?", (MARKER,))  # boot drained it
    full_sqlite.commit()
    _migrate_visitor_shell_default_off(full_sqlite.cursor(), full_sqlite)
    assert _stored(full_sqlite) == first
    assert _marker(full_sqlite) == []


def test_a_fresh_install_records_nobody(tmp_path):
    """Both passes of `init_database` on an empty file: the first meets no
    tables, the second an empty agent table."""
    from db.migrations import run_all_migrations
    from db.schema import init_schema
    conn = sqlite3.connect(str(tmp_path / "fresh.db"))
    try:
        run_all_migrations(conn.cursor(), conn)
        init_schema(conn.cursor(), conn)
        run_all_migrations(conn.cursor(), conn)
        assert _marker(conn) is None
        assert MIGRATION in {r[0] for r in conn.execute("SELECT name FROM schema_migrations")}
    finally:
        conn.close()


def _revision():
    path = _BACKEND / "migrations" / "versions" / f"{REVISION}.py"
    spec = importlib.util.spec_from_file_location("rev0129_ent1624", path)
    rev = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rev)
    return rev


def test_the_alembic_revision_does_the_same_on_the_same_rows(full_sqlite, monkeypatch):
    import sqlalchemy as sa
    _seed_sqlite(full_sqlite)
    rev = _revision()
    assert (rev.revision, rev.down_revision) == (REVISION, PREVIOUS)
    engine = sa.create_engine("sqlite://", creator=lambda: full_sqlite)
    with engine.begin() as conn:
        monkeypatch.setattr(rev.op, "get_bind", lambda: conn)
        rev.upgrade()
        rev.upgrade()
    _assert_migrated(_stored(full_sqlite), _marker(full_sqlite))
    rev.downgrade()   # deliberately nothing: it cannot tell a materialised true from a chosen one
    _assert_migrated(_stored(full_sqlite), _marker(full_sqlite))


@pytest.mark.requires_postgres
def test_the_alembic_revision_on_postgresql(db_backend):
    """Stamped at the head before both revisions (0127), upgraded by Alembic
    itself through 0128 and this one. The target is this revision, not
    `head`: later revisions stack on top of it, and the test is about what
    0129 did, not about which revision is newest."""
    if db_backend != "postgres":
        pytest.skip("PostgreSQL only: TEST_POSTGRES_URL names no test database")
    from alembic import command
    from sqlalchemy import text

    from db import alembic_runner
    from db.engine import get_engine
    with get_engine().begin() as conn:
        conn.execute(text("INSERT INTO users (username, email, role, created_at, updated_at)"
                          " VALUES ('o', 'o@example.com', 'admin', 'then', 'then')"))
        for name, (raw, deleted, ephemeral, _after, _a) in ROWS.items():
            conn.execute(text(
                "INSERT INTO agent_ownership (agent_name, owner_id, created_at, guardrails_config,"
                " deleted_at, is_ephemeral) VALUES (:n, 1, '2026-12-01T00:00:00Z', :g, :d, :e)"),
                {"n": name, "g": raw, "d": "2026-12-02T00:00:00Z" if deleted else None,
                 "e": 1 if ephemeral else 0})
        # The width the baseline gives it (#1420); our revision ids are longer than 32.
        conn.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(255) NOT NULL PRIMARY KEY)"))
    cfg = alembic_runner._config()
    command.stamp(cfg, BEFORE_BOTH)
    command.upgrade(cfg, REVISION)
    with get_engine().connect() as conn:
        stored = dict(conn.execute(text("SELECT agent_name, guardrails_config FROM agent_ownership")).fetchall())
        marker = conn.execute(text("SELECT value FROM system_settings WHERE key = :k"), {"k": MARKER}).scalar()
        version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
    _assert_migrated(stored, json.loads(marker))
    assert version == REVISION


@pytest.fixture
def ownership_db(tmp_path, monkeypatch):
    """One real agent_ownership row, read through the real Core reader."""
    from sqlalchemy import create_engine, insert

    import db.agent_settings.security as security_module
    import db.tables as tables
    engine = create_engine(f"sqlite:///{tmp_path / 'ownership.db'}")
    tables.agent_ownership.create(engine)
    monkeypatch.setattr(security_module, "get_engine", lambda: engine)

    def put(blob):
        with engine.begin() as conn:
            conn.execute(tables.agent_ownership.delete())
            conn.execute(insert(tables.agent_ownership).values(agent_name="a", owner_id=1,
                                                               guardrails_config=blob))
    return security_module.SecurityMixin(), put


_json_values = st.recursive(
    st.none() | st.booleans() | st.integers(-5, 5) | st.text(max_size=4),
    lambda inner: st.lists(inner, max_size=3) | st.dictionaries(st.text(max_size=6), inner, max_size=3),
    max_leaves=6)
_stored_values = st.one_of(
    st.none(), st.just(""), st.text(max_size=6),
    _json_values.map(json.dumps),
    st.dictionaries(st.sampled_from(["visitor_shell", "max_turns_chat", "tool_access", "x"]),
                    _json_values, max_size=3).map(json.dumps),
)


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(raw=_stored_values)
def test_for_every_stored_value_the_new_rule_on_the_migrated_value_answers_as_before(ownership_db, raw):
    """The property the migration exists for, through the shared decision
    function and the real reader: new(migrated) == old(original)."""
    from db.migrations import visitor_shell_materialised
    ops, put = ownership_db
    after = visitor_shell_materialised(raw)
    put(raw if after is None else after)
    assert turn_tier_service.visitor_shell_allowed(ops, "a") is _old_rule(raw)
    if after is not None:   # an explicit value is never rewritten
        assert _old_rule(raw) is True
        assert visitor_shell_materialised(after) is None


# Nested past the parser's recursion limit: `json.loads` raises RecursionError,
# which is not a ValueError. Only a direct database write or a restore can
# store such a value (the guardrails route validates every field).
TOO_DEEP = "[" * 200_000 + "]" * 200_000


@pytest.mark.parametrize("runner", ["sqlite", "alembic"])
def test_a_value_nested_too_deep_to_parse_is_left_alone_by_both_runners(full_sqlite, ownership_db,
                                                                         monkeypatch, runner):
    """The upgrade must not stop the backend from starting over a value it
    cannot parse. Such a value already reads off, so it is left exactly as it
    is, and every other row is still migrated and recorded."""
    _seed_sqlite(full_sqlite)
    full_sqlite.execute(
        "INSERT INTO agent_ownership (agent_name, owner_id, created_at, guardrails_config)"
        " VALUES ('too-deep', 1, '2026-12-01T00:00:00Z', ?)", (TOO_DEEP,))
    full_sqlite.commit()
    if runner == "sqlite":
        from db.migrations import run_all_migrations
        run_all_migrations(full_sqlite.cursor(), full_sqlite)
    else:
        import sqlalchemy as sa
        rev = _revision()
        engine = sa.create_engine("sqlite://", creator=lambda: full_sqlite)
        with engine.begin() as conn:
            monkeypatch.setattr(rev.op, "get_bind", lambda: conn)
            rev.upgrade()
    stored = _stored(full_sqlite)
    assert stored.pop("too-deep") == TOO_DEEP
    _assert_migrated(stored, _marker(full_sqlite))
    ops, put = ownership_db
    put(TOO_DEEP)
    assert turn_tier_service.visitor_shell_allowed(ops, "a") is False


def test_registered_on_both_tracks_with_one_head():
    from db import migrations
    names = [n for n, _ in migrations.MIGRATIONS]
    assert names[-1] == MIGRATION or names.index(MIGRATION) > names.index("execution_source_matched_user")
    versions = _BACKEND / "migrations" / "versions"
    text_ = (versions / f"{REVISION}.py").read_text()
    assert "run_visitor_shell_default_off" in text_   # one decision function, two drivers
    revisers = [p.name for p in versions.glob("*.py") if f'down_revision = "{PREVIOUS}"' in p.read_text()]
    assert revisers == [f"{REVISION}.py"]


def test_the_record_key_is_not_one_the_settings_sink_refuses():
    from services.secret_settings import assert_plaintext_write_allowed
    assert_plaintext_write_allowed(MARKER)


# ---------------------------------------------------------------------------
# 4. One alert per agent, once
# ---------------------------------------------------------------------------

@pytest.fixture
def alerts_world(monkeypatch):
    from services import operator_resume_service
    monkeypatch.setattr(operator_resume_service, "spawn_on_loop", lambda factory: None)
    db.delete_setting(MARKER)
    owner, mate, admin = _person("creator"), _person("operator"), _person("admin")
    on, off = _agent(owner), _agent(owner)
    db.share_agent(on, owner.username, mate.username)
    assert db.set_guardrails_config(on, {"visitor_shell": True, "max_turns_chat": 5})
    db.set_setting(MARKER, json.dumps([on, off]))
    yield SimpleNamespace(owner=owner, mate=mate, admin=admin, on=on, off=off)
    db.delete_setting(MARKER)


def _alerts(agent, status="pending"):
    return [r for r in db.list_operator_queue_items(agent_name=agent, status=status)
            if (r.get("subject") or "").startswith(f"{KIND}:")]


def _record():
    raw = db.get_setting_value(MARKER)
    return None if raw is None else json.loads(raw)


def test_the_boot_step_files_one_alert_per_agent_that_is_on_and_drains_the_record(alerts_world):
    from services import visitor_shell_alerts
    visitor_shell_alerts.file_pending()
    (row,) = _alerts(alerts_world.on)
    assert row["title"] == visitor_shell_alerts.TITLE
    assert "Channel and public visitors may run commands" in row["question"]
    assert row["request_id"].startswith("visitor-shell-default-")
    assert _alerts(alerts_world.off) == []      # its switch is off: no risk to name
    assert _record() == []


def test_a_second_boot_files_nothing_more(alerts_world):
    from services import visitor_shell_alerts
    visitor_shell_alerts.file_pending()
    visitor_shell_alerts.file_pending()
    assert len(_alerts(alerts_world.on)) == 1


def test_two_workers_booting_at_once_file_one_alert(alerts_world):
    from services import visitor_shell_alerts
    barrier = threading.Barrier(4)

    def boot():
        barrier.wait()
        visitor_shell_alerts.file_pending()
    threads = [threading.Thread(target=boot) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(_alerts(alerts_world.on)) == 1
    assert _record() == []


@pytest.mark.parametrize("late", ["w1", "w2"])
def test_two_workers_finishing_in_either_order_never_refill_or_lose_a_name(alerts_world, monkeypatch, late):
    """Each worker takes off the record only what it filed, decided on the
    record as it stands when it writes. Here one worker files `a`, the other
    `b`, and neither can file `c`. The early worker runs from start to finish
    at the moment the late one would read the record back through the
    settings API to shrink it; a shrink read that way and written later would
    put back the name the early worker took off. Whichever worker is late,
    `c` alone is left, and `a` and `b` have one alert each."""
    from services import platform_alerts, visitor_shell_alerts
    a, b, c = (_agent(alerts_world.owner) for _ in range(3))
    for name in (a, b, c):
        assert db.set_guardrails_config(name, {"visitor_shell": True})
    db.set_setting(MARKER, json.dumps([a, b, c]))
    cannot_file = {"w1": {b, c}, "w2": {a, c}}
    early = "w2" if late == "w1" else "w1"
    worker, reads, early_ran = [late], {"w1": 0, "w2": 0}, []

    real_observe = platform_alerts.observe

    def observe(name, *args, **kwargs):
        if name in cannot_file[worker[-1]]:
            return platform_alerts.OBSERVED_FAILED
        return real_observe(name, *args, **kwargs)

    real_read = db.get_setting_value

    def read(key, *args, **kwargs):
        value = real_read(key, *args, **kwargs)
        if key == MARKER:
            reads[worker[-1]] += 1
            if worker[-1] == late and reads[late] > 1 and not early_ran:
                run_early()
        return value

    def run_early():
        early_ran.append(True)
        worker.append(early)
        try:
            visitor_shell_alerts.file_pending()
        finally:
            worker.pop()

    monkeypatch.setattr(platform_alerts, "observe", observe)
    monkeypatch.setattr(db, "get_setting_value", read)
    visitor_shell_alerts.file_pending()
    if not early_ran:   # the late worker never read the record back outside the lock
        run_early()
    assert _record() == [c]
    assert [len(_alerts(n)) for n in (a, b, c)] == [1, 1, 0]


def _end_as_person(row):
    from services import ask_service
    return ask_service.answer(row, response="acknowledged", response_text=None,
                              actor=ask_service.Actor(email="op@example.com")).rows[0]


def test_a_dismissed_alert_is_never_filed_again(alerts_world):
    """Even when a crash left the agent in the record (a person's ending is
    final), and after the ended row is pruned (nothing reads the record again)."""
    from services import visitor_shell_alerts
    visitor_shell_alerts.file_pending()
    (row,) = _alerts(alerts_world.on)
    _end_as_person(row)
    db.set_setting(MARKER, json.dumps([alerts_world.on]))     # as if the drain never happened
    visitor_shell_alerts.file_pending()
    assert _alerts(alerts_world.on) == []
    assert _record() == []
    from sqlalchemy import delete

    from db.engine import get_engine
    from db.tables import operator_queue
    with get_engine().begin() as conn:                        # the retention prune
        conn.execute(delete(operator_queue).where(operator_queue.c.agent_name == alerts_world.on))
    visitor_shell_alerts.file_pending()
    assert _alerts(alerts_world.on) == []


@pytest.mark.parametrize("change", ["switched-off", "deleted", "renamed"])
def test_an_agent_that_changed_before_boot_gets_no_alert(alerts_world, change):
    from services import visitor_shell_alerts
    if change == "switched-off":
        db.set_guardrails_config(alerts_world.on, {"visitor_shell": False})
    elif change == "deleted":
        db.delete_agent_ownership(alerts_world.on)
    else:
        db.rename_agent(alerts_world.on, f"{alerts_world.on}-renamed")
    visitor_shell_alerts.file_pending()
    assert _alerts(alerts_world.on) == []
    assert _record() == []


def test_an_alert_that_could_not_be_filed_is_tried_again_next_boot(alerts_world, monkeypatch):
    from services import platform_alerts, visitor_shell_alerts
    real = platform_alerts.observe
    monkeypatch.setattr(platform_alerts, "observe", lambda *a, **k: platform_alerts.OBSERVED_FAILED)
    visitor_shell_alerts.file_pending()
    assert _alerts(alerts_world.on) == [] and _record() == [alerts_world.on]
    monkeypatch.setattr(platform_alerts, "observe", real)
    visitor_shell_alerts.file_pending()
    assert len(_alerts(alerts_world.on)) == 1 and _record() == []


def test_no_record_files_nothing(alerts_world):
    from services import visitor_shell_alerts
    db.delete_setting(MARKER)
    visitor_shell_alerts.file_pending()
    assert _alerts(alerts_world.on) == []


def _queue(client, jwt, agent):
    resp = client.get("/api/operator-queue", params={"agent_name": agent, "status": "pending"},
                      headers={"Authorization": f"Bearer {jwt}"})
    assert resp.status_code == 200, resp.text
    return [r for r in resp.json()["items"] if (r.get("subject") or "").startswith(f"{KIND}:")]


def test_the_owner_and_an_admin_see_it_and_a_shared_person_does_not(client, alerts_world):
    from services import visitor_shell_alerts
    visitor_shell_alerts.file_pending()
    assert len(_queue(client, alerts_world.owner.jwt, alerts_world.on)) == 1
    assert len(_queue(client, alerts_world.admin.jwt, alerts_world.on)) == 1
    assert _queue(client, alerts_world.mate.jwt, alerts_world.on) == []
    key = db.create_agent_mcp_api_key(alerts_world.on, alerts_world.owner.username).api_key
    assert _queue(client, key, alerts_world.on) == []           # nor the agent itself


def test_the_kind_is_registered_reserved_and_owner_only():
    from services import operator_queue_service as oqs
    from services import platform_alerts as pa
    kind = pa.KINDS[KIND]
    assert (kind.prefix, kind.lifetime, kind.clears) == ("visitor-shell-default-", None, pa.CLEARS_PERSON)
    assert kind.person_ending_is_final
    assert oqs.is_platform_minted({"request_id": "visitor-shell-default-upgrade-x"})
    assert "visitor-shell-default-" in oqs.OWNER_ONLY_ID_PREFIXES
    assert "visitor-shell-default-" in oqs.ABOUT_A_PERSON_ID_PREFIXES   # never a machine key's


_BOOT_PROBE = """
import asyncio, sys
import main
from services import memory_service, skill_gate_service, visitor_shell_alerts
from services.agent_service import deploy
from shared_sessions import service as rooms_service
calls = []
visitor_shell_alerts.file_pending = lambda: calls.append(True)
for target in (main.log_archive_service, main.audit_retention_service, main.db_vacuum_service,
               main.db_backup_service, main.operator_queue_service):
    target.start = lambda *a, **k: None
memory_service.on_startup = lambda: None
skill_gate_service.register_ending_observer = lambda: None
rooms_service.register_ask_observers = lambda: None
deploy.schedule_store_link_scan = lambda: None
asyncio.run(main._start_maintenance_services())
print("FILE_PENDING_CALLS", len(calls))
"""


def test_the_boot_runs_the_step(tmp_path):
    """The production join: the maintenance phase of the lifespan calls it.
    In a child process, because importing `main` registers process-wide state
    (an optional module's alert kinds and reserved prefixes, where one is
    mounted) that other tests in this process would then read."""
    import os
    import subprocess
    import sys
    env = dict(os.environ, TRINITY_DB_PATH=str(tmp_path / "boot.db"), PYTHONPATH=str(_BACKEND))
    env.pop("DATABASE_URL", None)
    proc = subprocess.run([sys.executable, "-c", _BOOT_PROBE], cwd=_BACKEND, env=env,
                          capture_output=True, text=True, timeout=300)
    assert proc.returncode == 0, proc.stderr[-3000:]
    assert "FILE_PENDING_CALLS 1" in proc.stdout, proc.stdout[-2000:]
