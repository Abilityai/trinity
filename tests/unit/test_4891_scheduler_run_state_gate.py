"""abilityai/trinity#4891 — a cron fire for a stopped agent.

Validation run uxc89V_UODM_Da7wO9Xh_w: the backend routers refuse a stopped
agent up front, but the scheduler has no Docker client, so a cron tick still
created a `running` execution, posted to `/api/internal/execute-task`, and
ended `failed` with `HTTP error: ConnectError`. Ruling: a cron fire for a
stopped agent is recorded as `skipped` with the reason, never lost and never a
failed run.

The scheduler now asks the backend's `/api/internal/agents/{name}/run-state`
(the same `services/agent_run_state.py` check the routers use) before it
creates the row. Pinned here, driven through `_execute_schedule_with_lock` on
the real scheduler database:

* stopped → one `skipped` row carrying the backend's sentence, no dispatch;
* being started → fires (the dispatch retries carry a short restart);
* any doubt (backend error, non-200, malformed) → fires, as before;
* a manual trigger is not asked (the backend router refused it already).

Reminders, the webhook trigger and event subscriptions are not gated in this
round.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
# Same sys.path note as test_1968_trigger_execution_id: CI's rootdir is tests/.
if str(_REPO) not in sys.path:
    sys.path.append(str(_REPO))

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")

from unit.test_1968_trigger_execution_id import (  # noqa: E402
    _database_module,
    _executions,
    _FakeLockManager,
    _seed_db,
    _service_module,
)

pytestmark = pytest.mark.unit

STOPPED_SENTENCE = (
    "Agent is not running: 'a1' is stopped; start it with start_agent, then send the work again."
)


class _Answer:
    def __init__(self, status_code=200, body=None, raise_on_json=False):
        self.status_code = status_code
        self._body = body
        self._raise = raise_on_json

    def json(self):
        if self._raise:
            raise ValueError("not json")
        return self._body


def _backend(monkeypatch, answer):
    """Stand in for the backend's run-state read; records each GET."""
    asked = []

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, **kw):
            asked.append(url)
            if isinstance(answer, Exception):
                raise answer
            return answer

    monkeypatch.setattr(_service_module().httpx, "AsyncClient", _Client)
    return asked


@pytest.fixture
def world(tmp_path):
    db_path = tmp_path / "t.db"
    _seed_db(db_path)
    db = _database_module().SchedulerDatabase(str(db_path))
    db.get_autonomy_enabled = lambda _n: True
    db.sync_freeze_reason = lambda _n: None
    service = _service_module().SchedulerService(
        database=db,
        lock_manager=_FakeLockManager(grant=True),
        redis_url="redis://test:test@redis:6379",
    )

    async def _no_pre_check(agent_name, schedule=None):
        return None

    service._run_pre_check = _no_pre_check
    dispatched = []

    async def _dispatch(schedule, execution, message, triggered_by):
        dispatched.append(execution.id)

    service._dispatch_and_record_outcome = _dispatch
    return service, db_path, dispatched


def _fire(service, triggered_by="schedule", execution=None):
    asyncio.run(service._execute_schedule_with_lock(
        "sch-1", triggered_by=triggered_by, execution=execution))


def test_a_cron_fire_for_a_stopped_agent_is_skipped_with_the_reason(world, monkeypatch):
    service, db_path, dispatched = world
    asked = _backend(monkeypatch, _Answer(body={"state": "stopped", "detail": STOPPED_SENTENCE}))

    _fire(service)

    assert asked and asked[0].endswith("/api/internal/agents/a1/run-state")
    assert dispatched == [], "a stopped agent's fire was dispatched"
    rows = _executions(db_path)
    assert len(rows) == 1
    assert rows[0]["status"] == "skipped"
    assert rows[0]["error"] == STOPPED_SENTENCE
    assert "ConnectError" not in (rows[0]["error"] or "")
    assert rows[0]["triggered_by"] == "schedule"


@pytest.mark.parametrize(
    "answer",
    [
        _Answer(body={"state": "starting", "detail": "being started"}),
        _Answer(body={"state": "running", "detail": None}),
        _Answer(body={"state": "unknown", "detail": None}),
        _Answer(status_code=500, body={"detail": "boom"}),
        _Answer(body=None, raise_on_json=True),
        _Answer(body=["not", "a", "dict"]),
        RuntimeError("backend unreachable"),
    ],
    ids=["starting", "running", "unknown", "500", "malformed", "not-a-dict", "unreachable"],
)
def test_anything_but_stopped_fires(world, monkeypatch, answer):
    service, db_path, dispatched = world
    _backend(monkeypatch, answer)

    _fire(service)

    assert len(dispatched) == 1
    assert [r["status"] for r in _executions(db_path)] == ["running"]


def test_a_manual_trigger_is_not_asked(world, monkeypatch):
    """The backend router refused a stopped agent before this run existed."""
    service, db_path, dispatched = world
    asked = _backend(monkeypatch, _Answer(body={"state": "stopped", "detail": STOPPED_SENTENCE}))
    pre = service.db.create_execution(
        schedule_id="sch-1", agent_name="a1", message="m", triggered_by="manual")

    _fire(service, triggered_by="manual", execution=pre)

    assert asked == []
    assert dispatched == [pre.id]
