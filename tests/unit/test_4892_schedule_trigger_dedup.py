"""#4892 — a second manual trigger of a schedule while a run of it is starting
or in flight answers `already_running` with that run's execution id, and
starts nothing.

The scheduler's distributed lock (#1968) covers only the DISPATCH: it is held
while the handler creates the row and hands the run to the backend, and it is
released as soon as the backend accepts it. The run itself then goes on for as
long as the agent takes, followed by a background poll that holds no lock. So
two `trigger_agent_schedule` calls half a second apart both found the lock free
and both started a run, although the tool promises `already_running`.

The handler now also reads the schedule's non-terminal execution (`running` /
`queued`) under the lock, and when the lock is held by another trigger it names
that trigger's run. Driven at the handler (`SchedulerApp._trigger_handler`)
with the real `SchedulerService` and `SchedulerDatabase` on the PostgreSQL test harness; only
the lock manager is faked and the agent dispatch is stubbed.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
# `src.scheduler` resolves only with the repo root on sys.path (CI's rootdir is
# `tests/`). Appended, never inserted at 0 — mirrors test_1968.
if str(_REPO) not in sys.path:
    sys.path.append(str(_REPO))

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")

from db_harness import db_backend, run, seed_user  # noqa: E402,F401


def _modules():
    import src.scheduler.database as scheduler_database
    import src.scheduler.main as scheduler_main
    import src.scheduler.service as scheduler_service

    return scheduler_main, scheduler_service, scheduler_database


class _FakeRequest:
    def __init__(self, schedule_id: str):
        self.match_info = {"schedule_id": schedule_id}
        self.content_type = "text/plain"
        self.content_length = 0

    async def json(self):  # pragma: no cover - never called for a bodyless trigger
        return None


class _Lock:
    def __init__(self, manager):
        self._manager = manager
        self.release_count = 0

    def release(self):
        self.release_count += 1
        self._manager.held = False


class _OneHolderLockManager:
    """The Redis lock's contract: granted to one holder until released."""

    def __init__(self):
        self.held = False
        self.issued: list[_Lock] = []

    def try_acquire_schedule_lock(self, schedule_id):
        if self.held:
            return None
        self.held = True
        lock = _Lock(self)
        self.issued.append(lock)
        return lock


def _seed_db() -> None:
    """Two live schedules for agent `a1` in the real schema."""
    seed_user(1, "owner")
    for sid, name in (("sch-1", "nightly"), ("sch-2", "weekly")):
        run(
            "INSERT INTO agent_schedules (id, agent_name, name, cron_expression, message, "
            "enabled, timezone, owner_id, created_at, updated_at) VALUES (:id, 'a1', :name, "
            "'0 3 * * *', 'do the thing', 1, 'UTC', 1, "
            "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
            id=sid, name=name,
        )


def _insert_execution(exec_id: str, status: str, schedule_id="sch-1",
                      triggered_by="schedule", started_at="2026-12-03T20:10:16Z"):
    run(
        "INSERT INTO schedule_executions (id, schedule_id, agent_name, status, "
        "started_at, message, triggered_by) VALUES (:id, :sid, 'a1', :status, :at, 'm', :tb)",
        id=exec_id, sid=schedule_id, status=status, at=started_at, tb=triggered_by,
    )


def _executions() -> list[dict]:
    from db.engine import get_engine
    from sqlalchemy import text

    with get_engine().connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text("SELECT * FROM schedule_executions"))]


def _app(ran: list):
    scheduler_main, scheduler_service, scheduler_database = _modules()
    app = scheduler_main.SchedulerApp()
    service = scheduler_service.SchedulerService(
        database=scheduler_database.SchedulerDatabase(),
        lock_manager=_OneHolderLockManager(),
        redis_url="redis://test:test@redis:6379",
    )

    async def _dispatch(schedule_id, triggered_by="schedule", origin=None,
                        execution=None, context=None):
        # What production does on async dispatch: the backend accepts the run
        # and the call returns while the row is still `running`; the poll that
        # finalises it later holds no lock.
        ran.append(execution.id if execution else None)

    service._execute_schedule_with_lock = _dispatch
    app.scheduler_service = service
    return app


async def _settle():
    for _ in range(3):
        await asyncio.sleep(0)


def _payload(response) -> dict:
    return json.loads(response.body.decode())


def test_a_second_trigger_half_a_second_later_answers_already_running(db_backend):
    """The reported sequence: first trigger dispatched (lock released, run still
    going), second trigger arrives — it must start nothing and name the run."""
    _seed_db()
    ran: list = []
    app = _app(ran)

    async def _drive():
        first = await app._trigger_handler(_FakeRequest("sch-1"))
        await _settle()  # dispatch returned; the lock is free again
        assert app.scheduler_service.lock_manager.held is False
        second = await app._trigger_handler(_FakeRequest("sch-1"))
        await _settle()
        return first, second

    first, second = asyncio.run(_drive())
    first_body, second_body = _payload(first), _payload(second)

    assert first.status == 200 and first_body["status"] == "triggered"
    assert second.status == 409, second_body
    assert second_body["status"] == "already_running"
    assert second_body["execution_id"] == first_body["execution_id"]
    assert len(_executions()) == 1, "the second trigger created a row"
    assert ran == [first_body["execution_id"]], "the second trigger dispatched a run"
    # Every lock issued was released exactly once.
    assert [l.release_count for l in app.scheduler_service.lock_manager.issued] == [1, 1]


def test_two_concurrent_triggers_start_one_run(db_backend):
    _seed_db()
    ran: list = []
    app = _app(ran)

    async def _drive():
        results = await asyncio.gather(
            app._trigger_handler(_FakeRequest("sch-1")),
            app._trigger_handler(_FakeRequest("sch-1")),
        )
        await _settle()
        return results

    responses = asyncio.run(_drive())
    bodies = [_payload(r) for r in responses]
    statuses = sorted(r.status for r in responses)
    assert statuses == [200, 409], bodies
    started = next(b for b in bodies if b["status"] == "triggered")
    refused = next(b for b in bodies if b["status"] == "already_running")
    assert refused["execution_id"] == started["execution_id"]
    assert len(_executions()) == 1
    assert ran == [started["execution_id"]]


@pytest.mark.parametrize("status", ["running", "queued"])
def test_a_cron_run_in_flight_blocks_a_manual_trigger(db_backend, status):
    """Whoever started it: a cron fire still polling is a run of this schedule."""
    _seed_db()
    _insert_execution("cron-run", status)
    ran: list = []
    app = _app(ran)

    response = asyncio.run(app._trigger_handler(_FakeRequest("sch-1")))
    body = _payload(response)

    assert response.status == 409
    assert body["status"] == "already_running"
    assert body["execution_id"] == "cron-run"
    assert ran == []
    assert len(_executions()) == 1
    assert app.scheduler_service.lock_manager.held is False, "the lock leaked"


@pytest.mark.parametrize("status", ["success", "failed", "cancelled", "skipped", "pending_retry"])
def test_a_finished_run_does_not_block(db_backend, status):
    _seed_db()
    _insert_execution("old", status)
    ran: list = []
    app = _app(ran)

    response = asyncio.run(app._trigger_handler(_FakeRequest("sch-1")))
    assert response.status == 200, _payload(response)
    assert _payload(response)["status"] == "triggered"


def test_another_schedules_run_does_not_block(db_backend):
    _seed_db()
    _insert_execution("other", "running", schedule_id="sch-2")
    ran: list = []
    app = _app(ran)

    response = asyncio.run(app._trigger_handler(_FakeRequest("sch-1")))
    assert response.status == 200


def test_a_held_lock_answer_names_the_run_holding_it(db_backend):
    """The lock is held (a trigger mid-dispatch): the answer carries that run's id."""
    _seed_db()
    _insert_execution("dispatching", "running")
    ran: list = []
    app = _app(ran)
    app.scheduler_service.lock_manager.held = True

    response = asyncio.run(app._trigger_handler(_FakeRequest("sch-1")))
    body = _payload(response)
    assert response.status == 409
    assert body["status"] == "already_running"
    assert body["execution_id"] == "dispatching"
