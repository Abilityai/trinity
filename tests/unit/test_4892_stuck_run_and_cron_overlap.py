"""#4892 fix round (validation vo1cv9Rf5FrdkmDzeq0NyQ) — the in-flight gate
against the real shared schema.

Two contracts, both driven through the scheduler's own entry points with the
real `SchedulerService` / `SchedulerDatabase` and the backend's real cleanup
sweep, on ONE SQLite file built from the production schema (`db_harness`) —
the table both processes read and write.

1. **A run that died without ending stops blocking.** A manual trigger refuses
   while the schedule has a `running` row. A row whose agent died never
   finishes by itself; the backend's stale-execution sweep
   (`CleanupService._sweep_stale_executions`, agent timeout + SLOT_TTL_BUFFER)
   is what fails it. Once it has, the next trigger starts a run. Until then the
   409 names the run it is held by.

2. **A cron fire during a manual run.** The schedule lock covers only the
   dispatch, so a cron tick landing while a manual run is in flight found the
   lock free and started a second run. It now records a `skipped` execution
   naming the run in flight — the same audit row the other skip gates write —
   and starts nothing.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_THIS = Path(__file__).resolve()
_REPO = _THIS.parents[2]
_BACKEND_STR = str(_REPO / "src" / "backend")
if _BACKEND_STR not in sys.path:
    sys.path.insert(0, _BACKEND_STR)
# `src.scheduler` resolves only with the repo root on sys.path; appended, never
# inserted at 0 (mirrors test_1968 / test_4892_schedule_trigger_dedup).
if str(_REPO) not in sys.path:
    sys.path.append(str(_REPO))

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")

from db_harness import run as _hrun, scalar as _scalar, sqlite_only_backend  # noqa: E402,F401

pytestmark = pytest.mark.unit

# Issue #762: this file evicts cached backend db modules so production code
# re-resolves against the harness engine; restore them after every test.
_STUBBED_MODULE_NAMES = [
    "db.connection",
    "db.schedules",
    "database",
    "services.cleanup_service",
]


@pytest.fixture(autouse=True)
def _restore_sys_modules():
    saved = {name: sys.modules.get(name) for name in _STUBBED_MODULE_NAMES}
    try:
        yield
    finally:
        for name, value in saved.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value


AGENT = "a4892"
SID = "sch-4892"


@pytest.fixture
def shared_db(sqlite_only_backend, tmp_path):
    for mod in ("db.connection", "db.schedules", "database", "services.cleanup_service"):
        sys.modules.pop(mod, None)
    _hrun(
        "INSERT INTO users (id, username, role, created_at, updated_at) "
        "VALUES (1, 'owner', 'creator', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
    )
    _hrun(
        "INSERT INTO agent_ownership (agent_name, owner_id, created_at, autonomy_enabled, "
        "execution_timeout_seconds) VALUES (:a, 1, '2026-01-01T00:00:00Z', 1, 600)",
        a=AGENT,
    )
    _hrun(
        "INSERT INTO agent_schedules (id, agent_name, name, cron_expression, message, "
        "enabled, timezone, owner_id, created_at, updated_at) VALUES "
        "(:id, :a, 'nightly', '0 3 * * *', 'do the thing', 1, 'UTC', 1, "
        "'2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')",
        id=SID, a=AGENT,
    )
    return tmp_path / "trinity.db"


def _running_row(exec_id: str, *, age: timedelta, triggered_by: str = "manual") -> None:
    started = (datetime.now(timezone.utc) - age).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    _hrun(
        "INSERT INTO schedule_executions (id, schedule_id, agent_name, status, "
        "started_at, message, triggered_by, claude_session_id) VALUES "
        "(:id, :s, :a, 'running', :t, 'm', :tb, 'sess-1')",
        id=exec_id, s=SID, a=AGENT, t=started, tb=triggered_by,
    )


def _rows() -> list[dict]:
    from db.engine import get_engine
    from sqlalchemy import text

    with get_engine().connect() as conn:
        return [
            dict(r._mapping)
            for r in conn.execute(text(
                "SELECT id, status, triggered_by, error FROM schedule_executions "
                "WHERE schedule_id = :s ORDER BY started_at"
            ), {"s": SID})
        ]


class _Lock:
    def __init__(self, manager):
        self._manager = manager

    def release(self):
        self._manager.held = False


class _OneHolderLockManager:
    def __init__(self):
        self.held = False

    def try_acquire_schedule_lock(self, schedule_id):
        if self.held:
            return None
        self.held = True
        return _Lock(self)


def _service(db_path: Path):
    import src.scheduler.database as scheduler_database
    import src.scheduler.service as scheduler_service

    return scheduler_service.SchedulerService(
        database=scheduler_database.SchedulerDatabase(str(db_path)),
        lock_manager=_OneHolderLockManager(),
        redis_url="redis://test:test@redis:6379",
    )


class _FakeRequest:
    def __init__(self, schedule_id: str):
        self.match_info = {"schedule_id": schedule_id}
        self.content_type = "text/plain"
        self.content_length = 0

    async def json(self):  # pragma: no cover
        return None


def _app(db_path: Path, dispatched: list):
    import src.scheduler.main as scheduler_main

    app = scheduler_main.SchedulerApp()
    service = _service(db_path)

    async def _dispatch(schedule_id, triggered_by="schedule", origin=None,
                        execution=None, context=None):
        dispatched.append(execution.id if execution else None)

    service._execute_schedule_with_lock = _dispatch
    app.scheduler_service = service
    return app


def _trigger(app):
    async def _go():
        resp = await app._trigger_handler(_FakeRequest(SID))
        for _ in range(3):
            await asyncio.sleep(0)
        return resp

    resp = asyncio.run(_go())
    return resp.status, json.loads(resp.body.decode())


# ---- 1. a stuck run, released by the cleanup sweep -------------------------------


def test_a_stuck_run_stops_blocking_once_the_cleanup_sweep_has_failed_it(shared_db):
    # Agent timeout 600 s + SLOT_TTL_BUFFER: three hours is well past it.
    _running_row("stuck-run", age=timedelta(hours=3))
    dispatched: list = []
    app = _app(shared_db, dispatched)

    status, body = _trigger(app)
    assert status == 409, body
    assert body["status"] == "already_running"
    assert body["execution_id"] == "stuck-run"
    # The answer says which run it is held by, in words as well as the field.
    assert "stuck-run" in body["message"]
    assert dispatched == []

    from services.cleanup_service import CleanupReport, CleanupService

    report = CleanupReport()
    swept = CleanupService()._sweep_stale_executions(report)
    assert report.stale_executions == 1
    assert [r[0] for r in swept] == ["stuck-run"]

    status, body = _trigger(app)
    assert status == 200, body
    assert body["status"] == "triggered"
    assert body["execution_id"] != "stuck-run"
    assert dispatched == [body["execution_id"]]


def test_a_run_inside_its_window_is_not_swept_and_still_blocks(shared_db):
    """The sweep is what releases the gate — it must not release a live run."""
    _running_row("live-run", age=timedelta(minutes=2))
    app = _app(shared_db, [])

    from services.cleanup_service import CleanupReport, CleanupService

    report = CleanupReport()
    CleanupService()._sweep_stale_executions(report)
    assert report.stale_executions == 0

    status, body = _trigger(app)
    assert status == 409
    assert body["execution_id"] == "live-run"


# ---- 2. a cron fire while a manual run is in flight ------------------------------


def _cron_service(db_path: Path, dispatched: list):
    service = _service(db_path)

    async def _no_gate(schedule, triggered_by):
        return True, schedule.message

    async def _ready(schedule, triggered_by):
        return True

    async def _dispatch(schedule, execution, effective_message, triggered_by):
        dispatched.append(execution.id)

    service._apply_pre_check_gate = _no_gate
    service._apply_readiness_gate = _ready
    service._dispatch_and_record_outcome = _dispatch
    return service


def test_a_cron_fire_during_a_manual_run_is_skipped_naming_the_run(shared_db):
    _running_row("manual-run", age=timedelta(seconds=30), triggered_by="manual")
    dispatched: list = []
    service = _cron_service(shared_db, dispatched)

    asyncio.run(service._execute_schedule(SID))

    assert dispatched == [], "the cron fire started a second run"
    rows = _rows()
    assert [r["id"] for r in rows if r["status"] == "running"] == ["manual-run"]
    skipped = [r for r in rows if r["status"] == "skipped"]
    assert len(skipped) == 1, rows
    assert skipped[0]["triggered_by"] == "schedule"
    assert "manual-run" in (skipped[0]["error"] or ""), skipped[0]
    # The tick is consumed: the schedule shows its next fire, not a stale one.
    assert _scalar("SELECT next_run_at FROM agent_schedules WHERE id = :s", s=SID)
    assert service.lock_manager.held is False


def test_a_cron_fire_with_no_manual_run_in_flight_runs(shared_db):
    dispatched: list = []
    service = _cron_service(shared_db, dispatched)

    asyncio.run(service._execute_schedule(SID))

    assert len(dispatched) == 1
    assert [r["status"] for r in _rows()] == ["running"]


def test_a_cron_fire_during_an_earlier_cron_run_is_unchanged(shared_db):
    """Out of scope for this gate: cron-on-cron overlap keeps today's behaviour
    (#132 deliberately returns the job function before the run ends)."""
    _running_row("cron-run", age=timedelta(seconds=30), triggered_by="schedule")
    dispatched: list = []
    service = _cron_service(shared_db, dispatched)

    asyncio.run(service._execute_schedule(SID))

    assert len(dispatched) == 1
