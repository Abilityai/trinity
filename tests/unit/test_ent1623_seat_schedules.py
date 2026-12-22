"""A seated person's schedules are theirs, run at their seat, and drop with one
alert; a schedule whose creator lost access does not run, and nobody without
access is told about it (abilityai/trinity-enterprise#1623).

What each test catches:

* a schedule set up in a seated person's chat recorded as the agent's OWNER
  (the agent's key resolves to its owner), whose runs would then be the
  owner's own and outlive the seat;
* the key in any other turn creating standing work: no header, `manual`,
  another person's turn running beside it, a finished turn named;
* a seated person whose account is suspended, gone or without a username
  by the time the route reads it again, after the fence admitted the key:
  the schedule recorded as the key's owner instead of refused;
* a seated creator's schedule read as `owner` with the owner's reason;
* the owner turning seat reach off and hearing of the seated creators'
  schedules only at their next run;
* a schedule whose creator was removed from the agent still running (by the
  timer, by Run now, by its webhook, by a retry), and a mail or a notice
  reaching that person about a schedule on an agent they can no longer open.

Real routes, the real `get_current_user`, real JWTs and agent keys, the real
alert seam and the unit conftest's SQLite. The seat itself is a private
module's answer, so a provider stands in for it (as in the ent#1318 tests).
"""
from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import text, update

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_4281_schedule_take_over import (  # noqa: E402,F401 — fixtures + harness
    _person, audit, call, client, encryption_key, read, sql, stored, world,
)

from database import db  # noqa: E402
from db.engine import get_engine  # noqa: E402
from db.tables import users  # noqa: E402
from db.write_params import ExecutionSource, TaskExecutionFields  # noqa: E402
from models import InternalTaskExecutionRequest, TaskExecutionStatus  # noqa: E402
from services import schedule_stop_notice  # noqa: E402
from services import turn_tier_service as tts  # noqa: E402

pytestmark = pytest.mark.unit

KIND = "schedule_runs_restricted"
# The refusal a run of such a schedule gets, word for word: the same remedy as
# the schedule's own reason ("The agent's owner or an admin can take it over").
REFUSAL = ("Not run: the person who created this schedule no longer has access to this "
           "agent. The agent's owner or an admin can take it over or delete it.")
HEADER = "X-Trinity-Execution-Id"

SEATED_REASON = ("Its runs have the access of the person who created it, through their seat on "
                 "this agent. If they lose the seat, or the owner turns seat reach off, its runs "
                 "get a shared person's access.")
SEAT_SWITCH = ("Or turn “Seated people get the agent in full” back on in the agent's "
               "Settings › Guardrails › Bounds › Manage rules.")
# The operator's row for one schedule, word for word: "it" for one, "them" for more.
SEAT_REACH_OFF_ALERT = ("Seat reach is off on this agent, so {creator}'s schedule runs with a shared "
                        "person's access: no shell commands and no tools the owner added. "
                        "Schedule: '{name}'. To give it the owner's access, the agent's owner can "
                        "take it over. " + SEAT_SWITCH)
LOST_ACCESS_ALERT = ("1 enabled schedule on {agent} created by {creator} does not run. Why: the "
                     "person who created it no longer has access to this agent. Schedule: '{name}'. "
                     "To run it again with the owner's access, the agent's owner can take it over. "
                     "Or delete it.")


def body(**extra):
    return {"name": f"brief-{uuid.uuid4().hex[:8]}", "cron_expression": "0 9 * * 1",
            "message": "Summarise my week", "timezone": "UTC", **extra}


@pytest.fixture(autouse=True)
def seats():
    """Who the optional module seats where: (user id, agent) pairs."""
    seated = set()
    tts.clear_person_tier_providers()
    tts.register_seat_reach_provider(lambda _db, uid, agent: (uid, agent) in seated)
    yield seated
    tts.clear_person_tier_providers()


@pytest.fixture
def mail(monkeypatch):
    from services.email_service import email_service
    sent = []

    async def send_html(to_email, subject, *, intro, **_k):
        sent.append({"to": to_email, "subject": subject, "intro": intro})
        return True

    monkeypatch.setattr(email_service, "send_html", send_html)
    monkeypatch.setattr(email_service, "_provider_can_deliver", lambda: True)
    return sent


def turn(world, person, trigger="chat"):
    """A RUNNING turn on the agent for `person` (a SimpleNamespace from `_person`)."""
    row = db.create_task_execution(
        world.agent, "hello", triggered_by=trigger,
        fields=TaskExecutionFields(source_user_id=person.id, source_user_email=person.username))
    return row.id


def visitor_turn(world):
    return db.create_task_execution(world.agent, "hello", triggered_by="public").id


def end(eid):
    db.update_execution_status(execution_id=eid, status=TaskExecutionStatus.SUCCESS)


def key_create(client, world, eid=None, **extra):
    headers = {"Authorization": f"Bearer {world.key}"}
    if eid is not None:
        headers[HEADER] = eid
    return client.post(f"/api/agents/{world.agent}/schedules", headers=headers, json=body(**extra))


def schedules_of(world):
    return db.list_agent_schedules(world.agent)


def alerts(world, status="pending"):
    return [r for r in db.list_operator_queue_items(agent_name=world.agent, status=status)
            if (r.get("subject") or "").startswith(f"{KIND}:")]


def context(row):
    value = row.get("context")
    return json.loads(value) if isinstance(value, str) else (value or {})


def seat(seats, world, person):
    seats.add((person.id, world.agent))


def other_person(world, *, seated_on=None, seats=None):
    other = _person("operator", name="Other Shared")
    db.share_agent(world.agent, world.owner.username, other.username)
    if seated_on is not None:
        seats.add((other.id, seated_on))
    return other


# ---- D1: a seated person's chat creates the schedule as that person ---------------------

def test_the_agents_key_in_a_seated_turn_creates_the_schedule_as_that_person(client, world, seats):
    seat(seats, world, world.mate)
    eid = turn(world, world.mate)
    resp = key_create(client, world, eid)
    assert resp.status_code == 201, resp.text
    (schedule,) = schedules_of(world)
    assert schedule.owner_id == world.mate.id                     # never the owner
    row = read(client, world, schedule.id)
    assert row["runs_as"] == "seat"
    assert row["created_by"] == "Mate Shared"
    assert row["runs_as_reason"] == {"code": "creator_seated", "message": SEATED_REASON}


def test_the_owners_turn_beside_it_still_records_the_seated_person(client, world, seats):
    """The stated limit: the owner's own turn may run beside the seated one,
    and a schedule the key creates then is recorded as the seated person's.
    It never gets more access than the owner's turn has."""
    seat(seats, world, world.mate)
    eid = turn(world, world.mate)
    owners = turn(world, world.owner)
    resp = key_create(client, world, eid)
    assert resp.status_code == 201, resp.text
    assert [s.owner_id for s in schedules_of(world)] == [world.mate.id]
    # Naming the owner's turn instead is still refused: a seated turn is running.
    assert key_create(client, world, owners).status_code == 403


@pytest.mark.parametrize("case", [
    "no_header", "manual", "owner_turn_named", "another_seated_turn", "a_shared_turn",
    "a_visitor_turn", "the_seat_turn_finished", "not_seated",
])
def test_without_one_seated_persons_turn_the_key_still_cannot_create(client, world, seats, case):
    seat(seats, world, world.mate)
    eid = turn(world, world.mate)
    header = eid
    if case == "no_header":
        header = None
    elif case == "manual":
        header = "manual"
    elif case == "owner_turn_named":
        header = turn(world, world.owner)
    elif case == "another_seated_turn":
        turn(world, other_person(world, seated_on=world.agent, seats=seats))
    elif case == "a_shared_turn":
        turn(world, other_person(world))
    elif case == "a_visitor_turn":
        visitor_turn(world)
    elif case == "the_seat_turn_finished":
        end(eid)
    elif case == "not_seated":
        seats.clear()
    resp = key_create(client, world, header)
    assert resp.status_code == 403, (case, resp.text)
    assert schedules_of(world) == []


def test_a_seated_turn_creates_no_schedule_on_another_agent(client, world, seats):
    """The seated turn admits a schedule on the agent's own schedules only
    (decided): even with the owner's `schedules.manage` grant on a sibling,
    the key in a seated person's turn may not create one there. The same turn
    still creates on the agent itself."""
    sibling = f"{world.agent}-sib"
    db.register_agent_owner(sibling, world.owner.username)
    db.share_agent(sibling, world.owner.username, world.mate.username)
    db.grant_agent_capability(world.agent, "schedules.manage", world.owner.username)
    seat(seats, world, world.mate)
    eid = turn(world, world.mate)
    resp = client.post(f"/api/agents/{sibling}/schedules",
                       headers={"Authorization": f"Bearer {world.key}", HEADER: eid}, json=body())
    assert resp.status_code == 403, resp.text
    assert db.list_agent_schedules(sibling) == []
    assert key_create(client, world, eid).status_code == 201


def _create_route_globals(client):
    """The module dict the live create route resolves its names in. A test
    that evicts `sys.modules` entries (test_1595) leaves `import
    routers.schedules` naming a module this app does not use."""
    (route,) = [r for r in client.app.routes
                if getattr(r, "path", None) == "/api/agents/{name}/schedules"
                and "POST" in getattr(r, "methods", ())]
    return route.endpoint.__globals__


def _schedules_recorded_as(user_id):
    with get_engine().connect() as conn:
        return conn.execute(text("SELECT id FROM agent_schedules WHERE owner_id = :uid"),
                            {"uid": user_id}).fetchall()


# What happens to the seated person's account between the fence and the route.
_ACCOUNT_LOST_AFTER_THE_FENCE = {
    "suspended": "UPDATE users SET suspended_at = '2026-12-01T00:00:00Z' WHERE id = :uid",
    "gone": "DELETE FROM users WHERE id = :uid",
    "no_username": "UPDATE users SET username = '' WHERE id = :uid",
}


@pytest.mark.parametrize("how", list(_ACCOUNT_LOST_AFTER_THE_FENCE))
def test_an_account_lost_after_the_fence_refuses_the_create(client, world, seats, monkeypatch, how):
    """The fence admitted the key as the seated person; the route reads that
    person's account again. Suspended, gone or without a username by then,
    the create is refused: never recorded as the key's owner, whose runs
    would have the owner's access."""
    seat(seats, world, world.mate)
    eid = turn(world, world.mate)
    live = _create_route_globals(client)
    fence_answer = live["seat_turn_schedule_person"]
    admitted = []

    def then_the_account_changes(principal):
        person = fence_answer(principal)
        admitted.append(person)
        if person is not None:
            sql(_ACCOUNT_LOST_AFTER_THE_FENCE[how], uid=person)
        return person

    monkeypatch.setitem(live, "seat_turn_schedule_person", then_the_account_changes)
    resp = key_create(client, world, eid)
    assert admitted == [world.mate.id]                 # the fence admitted the seated person
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Cannot create schedule - access denied"
    assert schedules_of(world) == []                   # no schedule row written
    assert _schedules_recorded_as(world.owner.id) == []   # none as the key's owner
    assert _schedules_recorded_as(world.mate.id) == []


def test_with_nothing_restricted_running_the_key_creates_as_the_owner(client, world):
    """Unchanged: the owner's own run, or no run at all."""
    for header in (None, turn(world, world.owner)):
        assert key_create(client, world, header).status_code == 201
    assert {s.owner_id for s in schedules_of(world)} == {world.owner.id}


@pytest.mark.parametrize("target", ["owner", "mate"])
def test_a_seated_turns_schedule_delivers_to_no_workspace(client, world, seats, target):
    """The key may address only its owner, and a seated person only
    themselves: a schedule recorded as the seated person addresses nobody."""
    seat(seats, world, world.mate)
    eid = turn(world, world.mate)
    resp = key_create(client, world, eid,
                      deliver_to_workspace_email=getattr(world, target).username)
    assert resp.status_code == 403, resp.text
    assert schedules_of(world) == []


def test_other_standing_work_stays_refused_in_a_seated_turn(seats):
    """D2: only the schedule route records a person; every other standing-work
    route keeps the 403 in a seated turn."""
    from services import route_tier_service as rts
    table = json.loads((Path(rts.__file__).resolve().parent / "agent_route_tiers.json").read_text())
    marked = sorted(k for k, r in table.items() if r.get("seat_turn_records_person"))
    assert marked == ["schedules.py::create_schedule"]
    assert table["schedules.py::create_schedule"].get("standing_work") is True


# ---- D4: the read --------------------------------------------------------------------------

def test_a_seated_persons_own_schedule_reads_runs_as_seat(client, world, seats):
    seat(seats, world, world.mate)
    resp = call(client, world, "mate", "POST", json=body())
    assert resp.status_code == 201, resp.text
    assert resp.json()["runs_as"] == "seat"
    row = read(client, world, resp.json()["id"])
    assert row["runs_as"] == "seat"
    assert row["runs_as_reason"] == {"code": "creator_seated", "message": SEATED_REASON}
    assert row["can_take_over"] is False


def test_with_seat_reach_off_it_reads_the_switch_as_the_reason(client, world, seats):
    seat(seats, world, world.mate)
    sid = call(client, world, "mate", "POST", json=body()).json()["id"]
    db.set_guardrails_config(world.agent, {tts.SEAT_REACH_KEY: False})
    row = read(client, world, sid)
    assert row["runs_as"] == "shared_person"
    assert row["runs_as_reason"]["code"] == "seat_reach_off"


def test_a_member_rating_still_reads_owner(seats, world):
    """Only a seat reads `seat`: the member rule stays the owner's word."""
    tts.register_person_tier_provider(lambda _db, uid, agent: uid == world.mate.id)
    schedule = SimpleNamespace(id="s", agent_name=world.agent, owner_id=world.mate.id)
    fields = tts.schedule_read_fields(tts.RunTierLookups(db), world.agent, schedule,
                                      show_creator=False, viewer_id=world.owner.id)
    assert fields["runs_as"] == "owner"


# ---- D3: the owner's switch alerts at the moment ---------------------------------------------

def _put_guardrails(client_with_config, world, value):
    resp = client_with_config.put(
        f"/api/agents/{world.agent}/guardrails",
        headers={"Authorization": f"Bearer {world.owner.jwt}"}, json={"primary_reach": value})
    assert resp.status_code == 200, resp.text


@pytest.fixture
def config_client(monkeypatch, client):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import agent_config
    monkeypatch.setattr(agent_config, "get_agent_container", lambda name: object())
    app = FastAPI()
    app.include_router(agent_config.router)
    return TestClient(app)


def test_switching_seat_reach_off_alerts_once_and_on_again_clears(client, config_client, world, seats):
    seat(seats, world, world.mate)
    made = body()
    sid = call(client, world, "mate", "POST", json=made).json()["id"]
    assert alerts(world) == []
    _put_guardrails(config_client, world, False)
    (row,) = alerts(world)
    assert context(row)["cause"] == "seat_reach_off"
    assert context(row)["schedule_ids"] == [sid]
    assert row["title"] == f"1 schedule on {world.agent} runs without the shell"
    assert row["question"] == SEAT_REACH_OFF_ALERT.format(creator="Mate Shared", name=made["name"])
    _put_guardrails(config_client, world, False)                  # again: still one row
    assert len(alerts(world)) == 1
    _put_guardrails(config_client, world, True)                   # back on: the row ends
    assert alerts(world) == []


def test_an_ended_seat_alerts_at_the_next_dispatch_with_todays_cause(client, world, seats, monkeypatch):
    """No private-module change: the alert waits for the schedule's next run,
    and an ended seat reads like any shared creator."""
    seat(seats, world, world.mate)
    sid = call(client, world, "mate", "POST", json=body()).json()["id"]
    seats.clear()
    assert alerts(world) == []
    eid = db.create_schedule_execution(sid, world.agent, "Summarise my week").id
    dispatch(world, eid, monkeypatch)
    (row,) = alerts(world)
    assert context(row)["cause"] == tts.CREATOR_NOT_OWNER_TIER


# ---- D5: a creator who lost access: the run is refused at dispatch ---------------------------

def dispatch(world, eid, monkeypatch, trigger="schedule"):
    """The scheduler hands a run to the backend; returns the ack, or raises the
    refusal. `started` records a turn that was started."""
    from routers import internal
    started = []

    async def a_turn(*a, **k):
        started.append(eid)

    monkeypatch.setattr("services.cleanup_service.is_startup_recovery_complete", lambda: True)
    monkeypatch.setattr(internal, "_execute_task_internal_background", a_turn)
    monkeypatch.setattr(internal.platform_audit_service, "log", AsyncMock())
    request = InternalTaskExecutionRequest(agent_name=world.agent, message="Summarise my week",
                                           triggered_by=trigger, execution_id=eid, async_mode=True)

    async def go():
        result = await internal.execute_task_internal(request, idempotency_key=None)
        await asyncio.sleep(0)
        return result
    world.started = started
    return asyncio.run(go())


def _run_row(world, sid, trigger):
    if trigger == "manual":
        source = ExecutionSource(source_user_id=world.owner.id, source_user_email=world.owner.username)
        return db.create_schedule_execution(sid, world.agent, "Summarise my week",
                                            triggered_by="manual", source=source).id
    return db.create_schedule_execution(sid, world.agent, "Summarise my week",
                                        triggered_by=trigger).id


def _remove(world, how):
    if how == "unshared":
        db.unshare_agent(world.agent, world.owner.username, world.mate.username)
    elif how == "suspended":
        with get_engine().begin() as conn:
            conn.execute(update(users).where(users.c.id == world.mate.id)
                         .values(suspended_at="2026-12-01T00:00:00Z"))


@pytest.mark.parametrize("trigger", ["schedule", "manual", "webhook", "retry"])
def test_a_schedule_whose_creator_lost_access_does_not_run(client, world, monkeypatch, trigger):
    sid = call(client, world, "mate", "POST", json=body()).json()["id"]
    _remove(world, "unshared")
    eid = _run_row(world, sid, trigger)
    with pytest.raises(HTTPException) as exc:
        dispatch(world, eid, monkeypatch, trigger)
    assert exc.value.status_code == 422
    assert exc.value.detail["error"] == "schedule_creator_lost_access"
    assert exc.value.detail["message"] == REFUSAL
    assert world.started == []                                     # no turn started
    run = db.get_execution(eid)
    assert run.status == TaskExecutionStatus.FAILED
    assert run.error == exc.value.detail["message"]
    after = stored(sid)
    assert after["enabled"] in (1, True) and after["owner_id"] == world.mate.id   # not changed
    (row,) = alerts(world)
    assert context(row)["cause"] == "creator_lost_access"


def test_a_suspended_creators_schedule_does_not_run(client, world, monkeypatch):
    sid = call(client, world, "mate", "POST", json=body()).json()["id"]
    _remove(world, "suspended")
    eid = _run_row(world, sid, "schedule")
    with pytest.raises(HTTPException):
        dispatch(world, eid, monkeypatch)
    assert world.started == []


def test_many_refused_runs_are_one_alert_and_access_back_runs_again(client, world, monkeypatch):
    made = body()
    sid = call(client, world, "mate", "POST", json=made).json()["id"]
    _remove(world, "unshared")
    for _ in range(3):
        with pytest.raises(HTTPException):
            dispatch(world, _run_row(world, sid, "schedule"), monkeypatch)
    (row,) = alerts(world)
    assert row["title"] == f"1 schedule on {world.agent} does not run"
    assert row["question"] == LOST_ACCESS_ALERT.format(agent=world.agent, creator="Mate Shared",
                                                       name=made["name"])
    db.share_agent(world.agent, world.owner.username, world.mate.username)
    eid = _run_row(world, sid, "schedule")
    assert dispatch(world, eid, monkeypatch)["status"] == "accepted"
    assert world.started == [eid]
    (row,) = alerts(world)                                         # a shared creator again
    assert context(row)["cause"] == tts.CREATOR_NOT_OWNER_TIER


# The operator's row reads right for one schedule and for more: "it" and "them",
# "runs" and "run". The texts for more are the ones shipped before; for each
# cause, one schedule and two.
_ONE = SimpleNamespace(name="a")
_TWO = [SimpleNamespace(name="a"), SimpleNamespace(name="b")]
_ALERT_TEXTS = [
    (tts.CREATOR_LOST_ACCESS, [_ONE],
     "1 schedule on ag does not run",
     "1 enabled schedule on ag created by Mate does not run. Why: the person who created it no "
     "longer has access to this agent. Schedule: 'a'. To run it again with the owner's access, "
     "the agent's owner can take it over. Or delete it."),
    (tts.CREATOR_LOST_ACCESS, _TWO,
     "2 schedules on ag do not run",
     "2 enabled schedules on ag created by Mate do not run. Why: the person who created them no "
     "longer has access to this agent. Schedules: 'a', 'b'. To run them again with the owner's "
     "access, the agent's owner can take them over. Or delete them."),
    (tts.CREATOR_MISSING, [_ONE],
     "1 schedule on ag does not run",
     "1 enabled schedule on ag created by Mate does not run. Why: the account that created it no "
     "longer exists. Schedule: 'a'. To run it again with the owner's access, the agent's owner "
     "can take it over. Or delete it."),
    (tts.CREATOR_MISSING, _TWO,
     "2 schedules on ag do not run",
     "2 enabled schedules on ag created by Mate do not run. Why: the account that created them no "
     "longer exists. Schedules: 'a', 'b'. To run them again with the owner's access, the agent's "
     "owner can take them over. Or delete them."),
    (tts.CREATOR_NOT_OWNER_TIER, [_ONE],
     "1 schedule on ag runs without the shell",
     "1 enabled schedule on ag created by Mate runs with the access of a person the agent is "
     "shared with: no shell commands and no tools the owner added. Why: the person who created "
     "it is not this agent's owner or an admin. Schedule: 'a'. To give it the owner's access, "
     "the agent's owner can take it over."),
    (tts.CREATOR_NOT_OWNER_TIER, _TWO,
     "2 schedules on ag run without the shell",
     "2 enabled schedules on ag created by Mate run with the access of a person the agent is "
     "shared with: no shell commands and no tools the owner added. Why: the person who created "
     "them is not this agent's owner or an admin. Schedules: 'a', 'b'. To give them the owner's "
     "access, the agent's owner can take them over."),
    (tts.AGENT_HAS_NO_OWNER, [_ONE],
     "1 schedule on ag runs without the shell",
     "1 enabled schedule on ag created by Mate runs with the access of a person the agent is "
     "shared with: no shell commands and no tools the owner added. Why: the agent has no owner "
     "on record, so only an admin's schedules run with the owner's access. Schedule: 'a'. An "
     "admin needs to restore the agent's owner."),
    (tts.AGENT_HAS_NO_OWNER, _TWO,
     "2 schedules on ag run without the shell",
     "2 enabled schedules on ag created by Mate run with the access of a person the agent is "
     "shared with: no shell commands and no tools the owner added. Why: the agent has no owner "
     "on record, so only an admin's schedules run with the owner's access. Schedules: 'a', 'b'. "
     "An admin needs to restore the agent's owner."),
    (tts.SEAT_REACH_OFF, [_ONE],
     "1 schedule on ag runs without the shell",
     SEAT_REACH_OFF_ALERT.format(creator="Mate", name="a")),
    (tts.SEAT_REACH_OFF, _TWO,
     "2 schedules on ag run without the shell",
     "Seat reach is off on this agent, so Mate's schedules run with a shared person's access: no "
     "shell commands and no tools the owner added. Schedules: 'a', 'b'. To give them the owner's "
     "access, the agent's owner can take them over. " + SEAT_SWITCH),
    # A cause with no remedy of its own reads the fallback.
    ("a_cause_with_no_remedy", [_ONE],
     "1 schedule on ag runs without the shell",
     "1 enabled schedule on ag created by Mate runs with the access of a person the agent is "
     "shared with: no shell commands and no tools the owner added. Why: the person who created "
     "it is not this agent's owner or an admin. Schedule: 'a'. The agent's owner can decide "
     "whether it should run with the owner's access."),
    ("a_cause_with_no_remedy", _TWO,
     "2 schedules on ag run without the shell",
     "2 enabled schedules on ag created by Mate run with the access of a person the agent is "
     "shared with: no shell commands and no tools the owner added. Why: the person who created "
     "them is not this agent's owner or an admin. Schedules: 'a', 'b'. The agent's owner can "
     "decide whether they should run with the owner's access."),
]


@pytest.mark.parametrize("cause, schedules, title, question", _ALERT_TEXTS,
                         ids=[f"{c}-{len(s)}" for c, s, _t, _q in _ALERT_TEXTS])
def test_the_operators_row_reads_right_for_one_schedule_and_for_more(cause, schedules, title, question):
    from services import schedule_tier_alerts
    assert schedule_tier_alerts._text("ag", "Mate", cause, schedules) == (title, question)


@pytest.mark.parametrize("schedules, words", [([_ONE], ("it", "this one")), (_TWO, ("them", "these"))])
def test_the_recreate_remedy_reads_right_for_one_schedule_and_for_more(schedules, words, monkeypatch):
    """The hook still knows `recreate`; its text agrees with the count too."""
    from services import schedule_tier_alerts
    monkeypatch.setattr(schedule_tier_alerts.tts, "schedule_remedy", lambda cause: "recreate")
    _title, question = schedule_tier_alerts._text("ag", "Mate", tts.CREATOR_NOT_OWNER_TIER, schedules)
    pronoun, which = words
    assert question.endswith(f"To give {pronoun} the owner's access, the agent's owner can create "
                             f"{pronoun} again as their own and disable {which}.")


def test_a_schedule_with_no_recorded_creator_keeps_running(world):
    """`owner_id` is NOT NULL in the table, so no live row lacks a creator; the
    rule still holds for a row read without one (the webhook rule, ent#875):
    it is the owner's, and nothing about its creator can refuse it."""
    for schedule in (SimpleNamespace(id="s", agent_name=world.agent, owner_id=None),
                     SimpleNamespace(id="s", agent_name=world.agent, owner_id=world.owner.id)):
        assert tts.creator_lost_access(db, world.agent, schedule) is False


@pytest.mark.parametrize("how", ["unshared", "suspended"])
def test_run_now_is_refused_up_front_when_the_creator_lost_access(client, world, how):
    """Run now says it will not run before anything is recorded; the panel and
    an agent's MCP tool both read the 409's code and message (decided:
    the panel never promises a run that dispatch refuses)."""
    sid = call(client, world, "mate", "POST", json=body()).json()["id"]
    _remove(world, how)
    resp = call(client, world, "owner", "POST", f"/{sid}/trigger")
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"] == {"code": "schedule_creator_lost_access",
                                     "message": REFUSAL}
    assert db.get_schedule_executions(sid) == []


def test_the_owner_can_take_over_a_schedule_that_does_not_run(client, world, monkeypatch):
    """Its texts offer the take-over, so the read offers it, and after it the
    schedule runs again, as the owner's."""
    from test_4281_schedule_take_over import take_over
    sid = call(client, world, "mate", "POST", json=body()).json()["id"]
    _remove(world, "unshared")
    assert read(client, world, sid)["can_take_over"] is True
    resp = take_over(client, world, sid)
    assert resp.status_code == 200, resp.text
    assert stored(sid)["owner_id"] == world.owner.id
    dispatch(world, _run_row(world, sid, "schedule"), monkeypatch, "schedule")
    assert world.started


def test_the_owner_can_take_over_with_seat_reach_off(client, world, seats):
    seat(seats, world, world.mate)
    sid = call(client, world, "mate", "POST", json=body()).json()["id"]
    assert db.set_guardrails_config(world.agent, {"primary_reach": False})
    assert read(client, world, sid)["can_take_over"] is True


def test_a_suspended_admins_schedule_does_not_run(client, world, monkeypatch):
    """An admin's schedule on an agent someone else owns stops once the admin
    is suspended, like any creator's: the read says it does not run and offers
    the take-over, and Run now and dispatch refuse it. Only the agent's own
    owner is exempt (the test below)."""
    sid = call(client, world, "admin", "POST", json=body()).json()["id"]
    sql("UPDATE users SET suspended_at = '2026-12-17T00:00:00Z' WHERE id = :id", id=world.admin.id)
    row = read(client, world, sid)
    assert row["runs_as"] == "shared_person"
    assert row["runs_as_reason"]["code"] == "creator_lost_access"
    assert row["created_by_has_access"] is False
    assert row["can_take_over"] is True
    resp = call(client, world, "owner", "POST", f"/{sid}/trigger")
    assert resp.status_code == 409, resp.text
    with pytest.raises(HTTPException) as exc:
        dispatch(world, _run_row(world, sid, "schedule"), monkeypatch)
    assert exc.value.detail["error"] == "schedule_creator_lost_access"
    assert world.started == []


def test_the_agents_owner_is_never_refused_for_access(world):
    """A suspended owner's own schedules are left as they were: this change
    refuses a creator removed from the agent, not the agent's owner."""
    sql("UPDATE users SET suspended_at = '2026-12-17T00:00:00Z' WHERE id = :id", id=world.owner.id)
    schedule = SimpleNamespace(id="s", agent_name=world.agent, owner_id=world.owner.id)
    assert tts.creator_lost_access(db, world.agent, schedule) is False


def test_the_preloaded_access_agrees_with_the_database(world):
    """A fleet read fills the access rule for every creator × agent in one
    query; it must answer exactly what `db.can_user_access_agent` answers,
    for the owner, an admin, a person it is shared with and one it is not."""
    stranger = _person("user", name="Not Shared")
    second = f"{world.agent}-2"
    db.register_agent_owner(second, world.owner.username)
    people = [world.owner, world.mate, world.admin, stranger]
    lookups = tts.RunTierLookups(db)
    lookups.preload([world.agent, second], [p.id for p in people])
    answers = {(p.username, a): lookups._access.get((p.username, a))
               for p in people for a in (world.agent, second)}
    assert None not in answers.values()
    assert answers == {(u, a): db.can_user_access_agent(u, a) for (u, a) in answers}
    assert answers[(world.mate.username, world.agent)] is True
    assert answers[(world.mate.username, second)] is False
    assert answers[(stranger.username, world.agent)] is False


def test_an_unreadable_access_answer_refuses_nothing(world, monkeypatch):
    """Only a definite answer refuses a run: a read that fails is logged and
    the run goes ahead at the tier it is rated (which fails closed itself)."""
    def broken(*_a, **_k):
        raise RuntimeError("db gone")
    monkeypatch.setattr(db, "can_user_access_agent", broken)
    schedule = SimpleNamespace(id="s", agent_name=world.agent, owner_id=world.mate.id)
    assert tts.creator_lost_access(db, world.agent, schedule) is None


def test_a_creator_who_keeps_access_runs_as_before(client, world, monkeypatch):
    sid = call(client, world, "mate", "POST", json=body()).json()["id"]
    eid = _run_row(world, sid, "schedule")
    assert dispatch(world, eid, monkeypatch)["status"] == "accepted"
    assert world.started == [eid]


# ---- D6: nobody without access is told ---------------------------------------------------------

def notices(world):
    return [n for n in db.list_notifications(agent_name=world.agent) if n.category == "schedule"]


@pytest.mark.parametrize("verb", ["disable", "delete"])
def test_no_notice_reaches_a_creator_without_access(client, world, mail, verb):
    sid = call(client, world, "mate", "POST", json=body()).json()["id"]
    _remove(world, "unshared")
    if verb == "disable":
        resp = call(client, world, "owner", "POST", f"/{sid}/disable")
    else:
        resp = call(client, world, "owner", "DELETE", f"/{sid}")
    assert resp.status_code in (200, 204), resp.text
    assert notices(world) == [] and mail == []


def test_a_creator_who_keeps_access_is_still_told(client, world, mail):
    sid = call(client, world, "mate", "POST", json=body()).json()["id"]
    assert call(client, world, "owner", "POST", f"/{sid}/disable").status_code == 200
    assert len(notices(world)) == 1 and [m["to"] for m in mail] == [world.mate.username]


def test_the_read_says_whether_the_creator_still_has_access(client, world):
    sid = call(client, world, "mate", "POST", json=body()).json()["id"]
    assert read(client, world, sid)["created_by_has_access"] is True
    _remove(world, "unshared")
    assert read(client, world, sid)["created_by_has_access"] is False
    assert read(client, world, sid, who="admin")["created_by_has_access"] is False
    own = call(client, world, "owner", "POST", json=body()).json()["id"]
    assert read(client, world, own)["created_by_has_access"] is None   # no other creator to name


def test_the_notice_check_fails_closed(monkeypatch, world):
    """An access read that fails tells nobody: a notice must not reach a person
    the platform cannot place on the agent."""
    def broken(*_a, **_k):
        raise RuntimeError("db gone")
    monkeypatch.setattr(db, "can_user_access_agent", broken)
    assert schedule_stop_notice._notify(
        agent_name=world.agent, schedule_id="s", schedule_name="weekly", creator_id=world.mate.id,
        action=schedule_stop_notice.DISABLED, actor_is_person=True,
        actor_username=world.owner.username, actor_is_admin=False) is None
    assert notices(world) == []
