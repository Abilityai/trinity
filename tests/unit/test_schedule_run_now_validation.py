"""A run with the access of the person who started it is not validated.

The owner or an admin may run a schedule whose own runs have another person's
access once with their own access, from the version they reviewed (Run now,
#4281). The schedule's validation step (VALIDATE-001) reads its switch and its
prompt when the run ends, and the validation turn runs with the schedule's own
access. So validation does not follow such a run: its row records
`business_status = not_validated_caller_access`, no validation turn is
started, and the review the person reads before the run says so.

Every other run is validated as before: cron and webhook runs, a Run now with
no reviewed version (the schedule's own run), a Run now whose caller has the
same access as the schedule's runs, and a retry (rated as the schedule's run).

Driven through the real `ValidationService.validate_execution` and the real
rater on the unit conftest's SQLite, with real users, a real share and real
schedules. Only the validation turn's dispatch is recorded instead of sent.
"""
from __future__ import annotations

import asyncio
import threading
import uuid
from types import SimpleNamespace

import pytest

from database import db
from db.write_params import ExecutionSource
from db_models import ScheduleCreate, UserCreate
from services import turn_tier_service
from services import validation_service as vs
from services.execution_envelope import TaskExecutionResult

pytestmark = pytest.mark.unit

NOT_VALIDATED = "not_validated_caller_access"
PASSED = '{"status": "pass", "summary": "done", "items": []}'


def _person(role):
    username = f"rnv-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(UserCreate(username=username, email=username, role=role, password="x"))
    return SimpleNamespace(username=username, email=username,
                           id=db.get_user_by_username(username)["id"])


@pytest.fixture
def world():
    owner, mate, admin = _person("creator"), _person("operator"), _person("admin")
    agent = f"rnv-{uuid.uuid4().hex[:8]}"
    db.register_agent_owner(agent, owner.username)
    db.share_agent(agent, owner.username, mate.username)
    return SimpleNamespace(agent=agent, owner=owner, mate=mate, admin=admin)


@pytest.fixture
def turns(monkeypatch):
    """The validation turns that were started, by the prompt they were sent."""
    from services import task_execution_service

    started = []

    async def dispatch(**kwargs):
        started.append(kwargs["message"])
        return TaskExecutionResult(execution_id=kwargs["execution_id"], status="success",
                                   response=PASSED)

    monkeypatch.setattr(task_execution_service, "dispatch_and_await_terminal", dispatch)
    monkeypatch.setattr(vs, "_referee", None)
    return started


def schedule_by(world, who):
    data = ScheduleCreate(name=f"brief-{uuid.uuid4().hex}", cron_expression="0 9 * * 1",
                          message="Weekly brief", timezone="UTC", validation_enabled=True,
                          validation_prompt="Check that the brief was sent.")
    return db.create_schedule(world.agent, getattr(world, who).username, data)


def run_of(world, schedule, *, by=None, triggered_by="manual"):
    """A finished run of `schedule`, started by `by` (a person on the row) or by nobody."""
    person = getattr(world, by) if by else None
    source = ExecutionSource(source_user_id=person.id if person else None,
                             source_user_email=person.email if person else None)
    return db.create_schedule_execution(schedule.id, world.agent, "Weekly brief",
                                        triggered_by=triggered_by, source=source).id


def validate(world, schedule, eid):
    return asyncio.run(vs.ValidationService(task_execution_service=object()).validate_execution(
        execution_id=eid, agent_name=world.agent, schedule_id=schedule.id,
        original_message="Weekly brief", execution_response="Brief sent to the team.",
        custom_prompt=schedule.validation_prompt))


@pytest.mark.parametrize("presser", ["owner", "admin"])
def test_a_run_with_the_pressers_access_starts_no_validation_turn(world, turns, presser):
    schedule = schedule_by(world, "mate")
    eid = run_of(world, schedule, by=presser)
    result = validate(world, schedule, eid)
    assert turns == []
    row = db.get_execution(eid)
    assert row.business_status == NOT_VALIDATED
    assert row.validation_execution_id is None
    assert result.status == vs.ValidationStatus.UNAVAILABLE
    assert "access" in result.summary


def test_a_run_with_the_pressers_access_is_not_validated_when_its_schedule_cannot_be_read(
        world, turns, monkeypatch):
    schedule = schedule_by(world, "mate")
    eid = run_of(world, schedule, by="owner")

    def unreadable(_sid):
        raise RuntimeError("schedule read failed")

    monkeypatch.setattr(db, "get_schedule", unreadable)
    validate(world, schedule, eid)
    assert turns == []
    assert db.get_execution(eid).business_status == NOT_VALIDATED


@pytest.mark.parametrize("who_created, by, triggered_by", [
    ("mate", None, "schedule"),        # the schedule's own run
    ("mate", None, "webhook"),
    ("mate", None, "manual"),          # a Run now with no reviewed version
    ("mate", "mate", "manual"),        # the creator's own Run now
    ("mate", "owner", "retry"),        # a retry is the schedule's own run
    ("owner", "owner", "manual"),
    ("owner", "admin", "manual"),
    ("admin", "owner", "manual"),
], ids=["mate/cron", "mate/webhook", "mate/run-now-unreviewed", "mate/creator-run-now",
        "mate/retry-carrying-owner", "owner/owner-run-now", "owner/admin-run-now",
        "admin/owner-run-now"])
def test_every_other_run_is_validated_as_before(world, turns, who_created, by, triggered_by):
    schedule = schedule_by(world, who_created)
    eid = run_of(world, schedule, by=by, triggered_by=triggered_by)
    result = validate(world, schedule, eid)
    assert len(turns) == 1 and "Check that the brief was sent." in turns[0]
    assert result.status == vs.ValidationStatus.PASS
    row = db.get_execution(eid)
    assert row.business_status == "validated"
    assert row.validation_execution_id is not None


def test_a_member_creators_schedule_run_with_the_owners_access_is_not_validated(world, turns, monkeypatch):
    """The comparison is the whole rating, not the tier alone: a provider's
    member's runs are owner tier too, but they are the member's, not the owner's."""
    schedule = schedule_by(world, "mate")
    monkeypatch.setattr(turn_tier_service, "_person_tier_provider",
                        lambda _db, uid, _agent: uid == world.mate.id)
    eid = run_of(world, schedule, by="owner")
    validate(world, schedule, eid)
    assert turns == []
    assert db.get_execution(eid).business_status == NOT_VALIDATED
    # The member's own run of it is validated.
    eid = run_of(world, schedule, triggered_by="schedule")
    validate(world, schedule, eid)
    assert len(turns) == 1


def test_a_rating_that_cannot_be_computed_starts_no_validation_turn(world, turns, monkeypatch):
    schedule = schedule_by(world, "owner")
    eid = run_of(world, schedule, by="owner")

    def failing(*a, **k):
        raise RuntimeError("lookup failed")

    monkeypatch.setattr(turn_tier_service, "_person_tier", failing)
    validate(world, schedule, eid)
    assert turns == []
    assert db.get_execution(eid).business_status == NOT_VALIDATED


def test_a_run_that_cannot_be_read_starts_no_validation_turn(world, turns, monkeypatch):
    schedule = schedule_by(world, "owner")
    eid = run_of(world, schedule, by="owner")
    real = vs.db.get_execution

    def unreadable(execution_id):
        if execution_id == eid:
            raise RuntimeError("read failed")
        return real(execution_id)

    monkeypatch.setattr(vs.db, "get_execution", unreadable)
    validate(world, schedule, eid)
    assert turns == []
    monkeypatch.setattr(vs.db, "get_execution", real)
    assert db.get_execution(eid).business_status == NOT_VALIDATED


def test_no_independent_referee_is_asked_either(world, turns, monkeypatch):
    asked = []

    async def referee(**kwargs):
        asked.append(kwargs["execution_id"])
        return None

    monkeypatch.setattr(vs, "_referee", referee)
    schedule = schedule_by(world, "mate")
    lifted = run_of(world, schedule, by="owner")
    validate(world, schedule, lifted)
    own = run_of(world, schedule, triggered_by="schedule")
    validate(world, schedule, own)
    assert asked == [own]


def _record_threads(monkeypatch, threads, owner, name):
    """Wrap `owner.name` so each call records the thread it ran on."""
    real = getattr(owner, name)

    def call(*args, **kwargs):
        threads.setdefault(name, set()).add(threading.get_ident())
        return real(*args, **kwargs)

    monkeypatch.setattr(owner, name, call)


def test_the_check_and_its_record_run_off_the_event_loop(world, turns, monkeypatch):
    """#4674: the row read, the rating and the status write this check makes
    run in a thread, not on the event loop that serves every other request.
    Asserts the thread each one ran on, not that a wrapper was called."""
    schedule = schedule_by(world, "mate")
    eid = run_of(world, schedule, by="owner")
    threads = {}
    _record_threads(monkeypatch, threads, vs.db, "get_execution")
    _record_threads(monkeypatch, threads, vs.db, "update_business_status")
    _record_threads(monkeypatch, threads, turn_tier_service, "run_has_caller_access")

    async def scenario():
        result = await vs.ValidationService(task_execution_service=object()).validate_execution(
            execution_id=eid, agent_name=world.agent, schedule_id=schedule.id,
            original_message="Weekly brief", execution_response="Brief sent to the team.",
            custom_prompt=schedule.validation_prompt)
        return result, threading.get_ident()

    result, loop_thread = asyncio.run(scenario())
    assert result.status == vs.ValidationStatus.UNAVAILABLE and turns == []
    assert set(threads) == {"get_execution", "update_business_status", "run_has_caller_access"}
    on_loop = sorted(name for name, idents in threads.items() if loop_thread in idents)
    assert on_loop == [], f"ran on the event loop: {on_loop}"
    assert db.get_execution(eid).business_status == NOT_VALIDATED


def test_the_rating_of_a_run_validated_as_before_runs_off_the_event_loop(world, turns, monkeypatch):
    schedule = schedule_by(world, "mate")
    eid = run_of(world, schedule, triggered_by="schedule")
    threads = {}
    _record_threads(monkeypatch, threads, turn_tier_service, "run_has_caller_access")

    async def scenario():
        await vs.ValidationService(task_execution_service=object()).validate_execution(
            execution_id=eid, agent_name=world.agent, schedule_id=schedule.id,
            original_message="Weekly brief", execution_response="Brief sent to the team.",
            custom_prompt=schedule.validation_prompt)
        return threading.get_ident()

    loop_thread = asyncio.run(scenario())
    assert len(turns) == 1
    assert threads["run_has_caller_access"] and loop_thread not in threads["run_has_caller_access"]
