"""abilityai/trinity-enterprise#1480 — ending a scheduled run that waits on its retry.

A scheduled run that failed and is waiting on RETRY-001 reads ``pending_retry``
and keeps its row; the scheduler holds an in-memory date trigger that will run
the retry. Before this, terminate had no arm for it: it is neither queued nor
parked, so the request went to the agent, which does not know the id (404) —
and ``cancel_execution`` then reported the run "already finished" while the
retry still fired.

Two halves, both required for "its retry never fires":

* backend — ``terminate_execution`` ends a waiting ``pending_retry`` row itself
  (CANCELLED, ``retry_scheduled_at`` cleared), without asking the agent, so a
  stopped agent's waiting retry can be ended too;
* scheduler — ``_execute_retry`` re-reads the failed row when its trigger fires
  and runs nothing when the row is no longer ``pending_retry``.

The row whose retry has already been started (``retry_scheduled_at`` cleared by
the scheduler) is NOT ended here: the work is the retry's own row now.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

_REPO = Path(__file__).resolve().parents[2]
_BACKEND = _REPO / "src" / "backend"
_BACKEND_STR = str(_BACKEND)
while _BACKEND_STR in sys.path:
    sys.path.remove(_BACKEND_STR)
sys.path.insert(0, _BACKEND_STR)
# `src.scheduler` imports as a package; appended so `database` stays the backend's.
if str(_REPO) not in sys.path:
    sys.path.append(str(_REPO))

from db_harness import db_backend, run as _hrun, scalar as _hscalar, seed_execution, seed_schedule  # noqa: E402,F401

pytestmark = pytest.mark.unit

AGENT = "brief-agent"


def _fresh(monkeypatch):
    for mod in ("db.connection", "db.schedules", "db.activities", "database"):
        monkeypatch.delitem(sys.modules, mod, raising=False)


def _seed_pending_retry(eid: str, *, retry_at: str | None):
    seed_schedule(f"sched-{eid}")
    seed_execution(f"sched-{eid}", AGENT, exec_id=eid, status="pending_retry",
                   started_at="2026-12-04T09:00:00.000000Z", triggered_by="schedule")
    _hrun("UPDATE schedule_executions SET retry_scheduled_at = :r WHERE id = :i",
          r=retry_at, i=eid)


def _terminate(eid: str):
    """Drive the service arm by arm; the agent is STOPPED, and is never asked."""
    import services.chat_execution_service as ces

    container_calls: list = []

    def _container(name):
        container_calls.append(name)
        return SimpleNamespace(status="exited")

    with (
        patch.object(ces.agent_call_limiter, "cancel_inflight", return_value=None),
        patch.object(ces.agent_call_limiter, "request_cross_worker_cancel", AsyncMock(return_value=None)),
        patch.object(ces, "get_agent_container", _container),
    ):
        try:
            result = asyncio.run(ces.terminate_execution(
                name=AGENT, execution_id=eid, task_execution_id=eid, current_user=None,
            ))
        except ces.ChatDispatchError as e:
            result = e
    return result, container_calls


def _row(eid: str):
    return (
        _hscalar("SELECT status FROM schedule_executions WHERE id = :i", i=eid),
        _hscalar("SELECT retry_scheduled_at FROM schedule_executions WHERE id = :i", i=eid),
    )


class TestBackendEndsAWaitingRetry:
    def test_a_waiting_retry_is_ended_without_the_agent(self, db_backend, monkeypatch):
        _fresh(monkeypatch)
        _seed_pending_retry("exec-r1", retry_at="2026-12-04T09:05:00.000000Z")
        result, container_calls = _terminate("exec-r1")
        assert result == {"status": "cancelled_pending_retry", "execution_id": "exec-r1"}
        assert container_calls == [], "a waiting retry is ended here, not by the agent"
        status, retry_at = _row("exec-r1")
        assert status == "cancelled"
        assert retry_at is None, "the scheduler's restart recovery must not re-arm it"

    def test_a_retry_already_started_is_not_ended_here(self, db_backend, monkeypatch):
        """retry_scheduled_at cleared = the scheduler has taken the retry: the
        live work is the retry's own row, so this row is left alone."""
        _fresh(monkeypatch)
        _seed_pending_retry("exec-r2", retry_at=None)
        result, container_calls = _terminate("exec-r2")
        assert isinstance(result, Exception)  # fell through to the agent (stopped → 503)
        assert container_calls == [AGENT]
        assert _row("exec-r2")[0] == "pending_retry"

    def test_another_agents_waiting_retry_is_refused(self, db_backend, monkeypatch):
        import services.chat_execution_service as ces

        _fresh(monkeypatch)
        _seed_pending_retry("exec-r3", retry_at="2026-12-04T09:05:00.000000Z")
        with pytest.raises(ces.ChatDispatchError) as exc:
            asyncio.run(ces.terminate_execution(
                name="other-agent", execution_id="exec-r3", task_execution_id="exec-r3",
                current_user=None,
            ))
        assert exc.value.status_code == 404
        assert _row("exec-r3")[0] == "pending_retry"


# ---------------------------------------------------------------------------
# Scheduler half: the trigger fires, the row says it was ended → nothing runs
# ---------------------------------------------------------------------------

def _scheduler(failed_status: str):
    import src.scheduler.service as ssvc

    svc = object.__new__(ssvc.SchedulerService)
    svc.db = MagicMock()
    svc.db.get_schedule.return_value = SimpleNamespace(
        id="s1", name="Morning brief", agent_name=AGENT, enabled=True, message="brief",
        deliver_to_workspace_email=None, cron_expression="0 7 * * *", timezone="UTC",
    )
    rows = {
        "failed": SimpleNamespace(id="failed", status=failed_status, triggered_by="schedule",
                                  source_user_id=None, source_user_email=None,
                                  source_agent_name=None, source_mcp_key_id=None,
                                  source_mcp_key_name=None, chain_depth=None, run_context=None),
    }
    rows["orig"] = rows["failed"]
    svc.db.get_execution.side_effect = lambda eid: rows.get(eid)
    svc.db.get_autonomy_enabled.return_value = True
    svc.db.sync_freeze_reason.return_value = None
    svc.db.create_execution.return_value = SimpleNamespace(id="retry-1")
    svc._call_backend_execute_task = AsyncMock(return_value={"status": "dispatched"})
    svc._report_retry_dropped = AsyncMock()
    asyncio.run(svc._execute_retry(
        original_execution_id="orig", failed_execution_id="failed", schedule_id="s1",
        agent_name=AGENT, message="brief", timeout_seconds=None, model=None,
        allowed_tools=None, next_attempt_number=2,
    ))
    return svc


class TestSchedulerHonoursTheEnd:
    def test_an_ended_retry_never_fires(self):
        svc = _scheduler("cancelled")
        svc.db.create_execution.assert_not_called()
        svc._call_backend_execute_task.assert_not_called()

    def test_a_waiting_retry_still_fires(self):
        svc = _scheduler("pending_retry")
        svc._call_backend_execute_task.assert_called_once()
