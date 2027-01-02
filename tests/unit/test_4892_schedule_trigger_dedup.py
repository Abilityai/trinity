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
with the real `SchedulerService` and `SchedulerDatabase` on a tmp SQLite; only
the lock manager is faked and the agent dispatch is stubbed.
"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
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


def _seed_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE agent_schedules (
            id TEXT PRIMARY KEY, agent_name TEXT, name TEXT, cron_expression TEXT,
            message TEXT, enabled INTEGER, timezone TEXT, description TEXT,
            owner_id INTEGER, created_at TEXT, updated_at TEXT,
            last_run_at TEXT, next_run_at TEXT, model TEXT, deleted_at TEXT
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE schedule_executions (
            id TEXT PRIMARY KEY, schedule_id TEXT, agent_name TEXT, status TEXT,
            started_at TEXT, completed_at TEXT, duration_ms INTEGER, message TEXT,
            response TEXT, error TEXT, triggered_by TEXT, model_used TEXT,
            attempt_number INTEGER DEFAULT 1, retry_of_execution_id TEXT,
            source_user_id INTEGER, source_user_email TEXT, source_agent_name TEXT,
            source_mcp_key_id TEXT, source_mcp_key_name TEXT, chain_depth INTEGER, run_context TEXT,
            subscription_id TEXT,
            context_used INTEGER, context_max INTEGER, cost REAL,
            tool_calls TEXT, execution_log TEXT, claude_session_id TEXT
        )
        """
    )
    conn.execute(
        "CREATE TABLE agent_ownership (agent_name TEXT PRIMARY KEY, "
        "subscription_id TEXT, deleted_at TEXT)"
    )
    for sid, name in (("sch-1", "nightly"), ("sch-2", "weekly")):
        conn.execute(
            "INSERT INTO agent_schedules VALUES (?,'a1',?,'0 3 * * *',"
            "'do the thing',1,'UTC',NULL,1,'2026-01-01T00:00:00Z','2026-01-01T00:00:00Z',"
            "NULL,NULL,NULL,NULL)",
            (sid, name),
        )
    conn.commit()
    conn.close()


def _insert_execution(db_path: Path, exec_id: str, status: str, schedule_id="sch-1",
                      triggered_by="schedule", started_at="2026-12-03T20:10:16Z"):
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO schedule_executions (id, schedule_id, agent_name, status, "
        "started_at, message, triggered_by) VALUES (?,?,?,?,?,?,?)",
        (exec_id, schedule_id, "a1", status, started_at, "m", triggered_by),
    )
    conn.commit()
    conn.close()


def _executions(db_path: Path) -> list[dict]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM schedule_executions")]
    conn.close()
    return rows


def _app(db_path: Path, ran: list):
    scheduler_main, scheduler_service, scheduler_database = _modules()
    app = scheduler_main.SchedulerApp()
    service = scheduler_service.SchedulerService(
        database=scheduler_database.SchedulerDatabase(str(db_path)),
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


def test_a_second_trigger_half_a_second_later_answers_already_running(tmp_path):
    """The reported sequence: first trigger dispatched (lock released, run still
    going), second trigger arrives — it must start nothing and name the run."""
    db_path = tmp_path / "t.db"
    _seed_db(db_path)
    ran: list = []
    app = _app(db_path, ran)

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
    assert len(_executions(db_path)) == 1, "the second trigger created a row"
    assert ran == [first_body["execution_id"]], "the second trigger dispatched a run"
    # Every lock issued was released exactly once.
    assert [l.release_count for l in app.scheduler_service.lock_manager.issued] == [1, 1]


def test_two_concurrent_triggers_start_one_run(tmp_path):
    db_path = tmp_path / "t.db"
    _seed_db(db_path)
    ran: list = []
    app = _app(db_path, ran)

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
    assert len(_executions(db_path)) == 1
    assert ran == [started["execution_id"]]


@pytest.mark.parametrize("status", ["running", "queued"])
def test_a_cron_run_in_flight_blocks_a_manual_trigger(tmp_path, status):
    """Whoever started it: a cron fire still polling is a run of this schedule."""
    db_path = tmp_path / "t.db"
    _seed_db(db_path)
    _insert_execution(db_path, "cron-run", status)
    ran: list = []
    app = _app(db_path, ran)

    response = asyncio.run(app._trigger_handler(_FakeRequest("sch-1")))
    body = _payload(response)

    assert response.status == 409
    assert body["status"] == "already_running"
    assert body["execution_id"] == "cron-run"
    assert ran == []
    assert len(_executions(db_path)) == 1
    assert app.scheduler_service.lock_manager.held is False, "the lock leaked"


@pytest.mark.parametrize("status", ["success", "failed", "cancelled", "skipped", "pending_retry"])
def test_a_finished_run_does_not_block(tmp_path, status):
    db_path = tmp_path / "t.db"
    _seed_db(db_path)
    _insert_execution(db_path, "old", status)
    ran: list = []
    app = _app(db_path, ran)

    response = asyncio.run(app._trigger_handler(_FakeRequest("sch-1")))
    assert response.status == 200, _payload(response)
    assert _payload(response)["status"] == "triggered"


def test_another_schedules_run_does_not_block(tmp_path):
    db_path = tmp_path / "t.db"
    _seed_db(db_path)
    _insert_execution(db_path, "other", "running", schedule_id="sch-2")
    ran: list = []
    app = _app(db_path, ran)

    response = asyncio.run(app._trigger_handler(_FakeRequest("sch-1")))
    assert response.status == 200


def test_a_held_lock_answer_names_the_run_holding_it(tmp_path):
    """The lock is held (a trigger mid-dispatch): the answer carries that run's id."""
    db_path = tmp_path / "t.db"
    _seed_db(db_path)
    _insert_execution(db_path, "dispatching", "running")
    ran: list = []
    app = _app(db_path, ran)
    app.scheduler_service.lock_manager.held = True

    response = asyncio.run(app._trigger_handler(_FakeRequest("sch-1")))
    body = _payload(response)
    assert response.status == 409
    assert body["status"] == "already_running"
    assert body["execution_id"] == "dispatching"
