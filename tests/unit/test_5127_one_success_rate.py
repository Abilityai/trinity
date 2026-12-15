"""#5127 — one definition of success rate on every surface.

An agent with 4 successful, 0 failed, 4 running and 2 skipped runs showed 40%
on its dashboard tile and on the agents list, and 100% in its schedule
analytics, because three denominators were in use: every row in the window
(the dashboard tile, the agents list, the per-schedule analytics headline) and
finished runs only (the per-schedule summary and the daily series).

The rule, in one helper (`db.schedules._common.finished_success_rate`): the
rate is ``success / (success + failed)`` over FINISHED runs. A running, queued,
skipped, cancelled or retry-pending run is in neither part, and a window with
no finished run has no rate (``None``), never 0%.

Harness: the real `ScheduleOperations` readers over the unit database
(`db_harness`: SQLite, and PostgreSQL when TEST_POSTGRES_URL is set), the real
dashboard-tile builder and the real `/api/agents/execution-stats` handler.

Module under test: src/backend/db/schedules/_common.py, stats.py, analytics.py,
src/backend/services/agent_service/dashboard.py, src/backend/routers/agents.py.
Related flow: docs/memory/feature-flows/agent-overview-dashboard.md
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from db_harness import (  # noqa: E402
    db_backend,  # noqa: F401 - the parametrized backend fixture
    seed_execution,
    seed_schedule,
    seed_user,
)

pytestmark = pytest.mark.unit

AGENT = "agent-5127"
SID = "sid-5127"
# The issue's case: 4 successful, 0 failed, 4 running, 2 skipped.
THE_CASE = {"success": 4, "running": 4, "skipped": 2}


@pytest.fixture
def ops(db_backend):  # noqa: F811
    seed_user(1, "owner", "user")
    from db.agents import AgentOperations
    from db.schedules import ScheduleOperations
    from db.users import UserOperations

    user_ops = UserOperations()
    return ScheduleOperations(user_ops, AgentOperations(user_ops))


def _ago(hours: float = 0.1) -> str:
    when = datetime.now(timezone.utc) - timedelta(hours=hours)
    return when.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _seed(counts: dict, *, agent: str = AGENT, sid: str = SID, hours: float = 0.1,
          schedule: bool = True) -> None:
    if schedule:
        seed_schedule(sid, agent_name=agent)
    n = 0
    for status, count in counts.items():
        for _ in range(count):
            n += 1
            seed_execution(sid, agent_name=agent, exec_id=f"{agent}-{sid}-{hours}-{n}",
                           started_at=_ago(hours), status=status,
                           duration_ms=1000 if status == "success" else None, cost=0.01)


def _by_name(rows):
    return {r["name"]: r for r in rows}


# --------------------------------------------------------------------------- #
# The helper
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("success,failed,fraction,percent", [
    (4, 0, 1.0, 100.0),
    (0, 3, 0.0, 0.0),
    (1, 1, 0.5, 50.0),
    (1, 2, 0.3333, 33.3),
    (2, 1, 0.6667, 66.7),
])
def test_the_rate_is_success_over_finished_runs(success, failed, fraction, percent):
    from db.schedules._common import finished_success_rate
    assert finished_success_rate(success, failed) == fraction
    assert finished_success_rate(success, failed, percent=True) == percent


@pytest.mark.parametrize("success,failed", [(0, 0), (None, None), (0, None)])
def test_no_finished_run_has_no_rate(success, failed):
    """Unavailable, never 0%: nothing has finished, so nothing has failed."""
    from db.schedules._common import finished_success_rate
    assert finished_success_rate(success, failed) is None
    assert finished_success_rate(success, failed, percent=True) is None


# --------------------------------------------------------------------------- #
# The issue's case, on every surface
# --------------------------------------------------------------------------- #
def test_the_dashboard_tiles_reader_says_100(ops):
    _seed(THE_CASE)
    stats = ops.get_agent_execution_stats(AGENT, 24)
    assert stats["task_count"] == 10
    assert (stats["success_count"], stats["failed_count"], stats["running_count"]) == (4, 0, 4)
    assert stats["success_rate"] == 100.0


def test_the_agents_list_readers_say_100(ops):
    _seed(THE_CASE)
    single = _by_name(ops.get_all_agents_execution_stats(24))[AGENT]
    assert single["task_count_24h"] == 10 and single["success_rate"] == 100.0
    dual = _by_name(ops.get_all_agents_execution_stats_dual())[AGENT]
    assert dual["task_count_24h"] == 10 and dual["task_count_7d"] == 10
    assert dual["success_rate"] == 100.0 and dual["success_rate_7d"] == 100.0


def test_the_schedule_analytics_say_100(ops):
    _seed(THE_CASE)
    headline = ops.get_schedule_analytics(SID, 24, agent_name=AGENT)
    assert headline["total_executions"] == 10
    assert headline["success_rate"] == 1.0
    summary = ops.get_agent_schedules_summary(AGENT, 24)
    row = next(s for s in summary["schedules"] if s["schedule_id"] == SID)
    assert row["success_rate"] == 1.0
    agent = ops.get_agent_analytics(AGENT, 24)
    assert agent["success_rate"] == 1.0


def test_the_dashboard_tile_shows_100_in_green(ops, monkeypatch):
    """The widget the agent page renders, built by the real builder from the
    real reader."""
    from services.agent_service import dashboard

    _seed(THE_CASE)
    monkeypatch.setattr(dashboard, "db", SimpleNamespace(
        get_agent_execution_stats=ops.get_agent_execution_stats,
        get_latest_health_check=lambda name, kind: None))
    tile = _success_tile(dashboard, AGENT)
    assert tile is not None
    assert (tile["value"], tile["color"]) == ("100.0%", "green")


def _success_tile(dashboard, agent_name):
    """The `__platform_success_rate` widget out of the module's own builder."""
    section = dashboard._build_platform_metrics_section(agent_name)
    return next((w for w in section["widgets"] if w.get("id") == "__platform_success_rate"), None)


# --------------------------------------------------------------------------- #
# What is in the rate and what is not
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("unfinished", ["running", "queued", "skipped", "cancelled",
                                        "pending_retry"])
def test_an_unfinished_or_skipped_run_never_lowers_the_rate(ops, unfinished):
    _seed({"success": 1, "failed": 1, unfinished: 6})
    assert ops.get_agent_execution_stats(AGENT, 24)["success_rate"] == 50.0
    assert _by_name(ops.get_all_agents_execution_stats(24))[AGENT]["success_rate"] == 50.0
    assert _by_name(ops.get_all_agents_execution_stats_dual())[AGENT]["success_rate"] == 50.0
    assert ops.get_schedule_analytics(SID, 24, agent_name=AGENT)["success_rate"] == 0.5


def test_a_failed_run_lowers_it_and_a_legacy_error_row_is_a_failure(ops):
    """`error` is the older spelling of a failed run. It is a finished
    failure on every surface, as the fleet totals already count it."""
    _seed({"success": 2, "failed": 1, "error": 1})
    stats = ops.get_agent_execution_stats(AGENT, 24)
    assert stats["failed_count"] == 2 and stats["success_rate"] == 50.0
    row = _by_name(ops.get_all_agents_execution_stats_dual())[AGENT]
    assert row["failed_count"] == 2 and row["success_rate"] == 50.0
    headline = ops.get_schedule_analytics(SID, 24, agent_name=AGENT)
    assert headline["failed_count"] == 2 and headline["success_rate"] == 0.5


# --------------------------------------------------------------------------- #
# No finished run: unavailable, not 0%
# --------------------------------------------------------------------------- #
def test_a_window_with_only_unfinished_runs_has_no_rate(ops):
    _seed({"running": 3, "skipped": 2})
    stats = ops.get_agent_execution_stats(AGENT, 24)
    assert stats["task_count"] == 5 and stats["success_rate"] is None
    assert _by_name(ops.get_all_agents_execution_stats(24))[AGENT]["success_rate"] is None
    dual = _by_name(ops.get_all_agents_execution_stats_dual())[AGENT]
    assert dual["success_rate"] is None and dual["success_rate_7d"] is None
    assert ops.get_schedule_analytics(SID, 24, agent_name=AGENT)["success_rate"] is None


def test_a_window_with_no_runs_has_no_rate(ops):
    seed_schedule(SID, agent_name=AGENT)
    assert ops.get_agent_execution_stats(AGENT, 24)["success_rate"] is None
    assert ops.get_schedule_analytics(SID, 24, agent_name=AGENT)["success_rate"] is None


def test_the_two_windows_of_the_agents_list_are_rated_apart(ops):
    """Finished runs only in the older part of the week: the 7-day rate is
    known while the 24-hour one is not."""
    _seed({"success": 3, "failed": 1}, hours=72)
    _seed({"running": 2}, hours=0.1, schedule=False)
    row = _by_name(ops.get_all_agents_execution_stats_dual())[AGENT]
    assert row["task_count_24h"] == 2 and row["success_rate"] is None
    assert row["task_count_7d"] == 6 and row["success_rate_7d"] == 75.0


def test_the_dashboard_shows_no_success_tile_without_a_finished_run(ops, monkeypatch):
    """A tile reading 0% in red while every run is still going was the bug's
    other face. With no rate there is no tile; the task count is still shown."""
    from services.agent_service import dashboard

    _seed({"running": 3})
    monkeypatch.setattr(dashboard, "db", SimpleNamespace(
        get_agent_execution_stats=ops.get_agent_execution_stats,
        get_latest_health_check=lambda name, kind: None))
    assert _success_tile(dashboard, AGENT) is None


def test_an_agent_with_schedules_and_no_runs_is_listed_with_no_rate(ops, monkeypatch):
    """`GET /api/agents/execution-stats` adds agents that have schedules and
    no runs in the window. Their rate is unavailable too, in both windows."""
    from routers import agents as agents_router

    fake_db = SimpleNamespace(
        get_all_agents_execution_stats_dual=lambda: [],
        get_all_agents_execution_stats=lambda hours=24: [],
        get_all_agents_schedule_counts=lambda: {AGENT: {"total": 2, "enabled": 1}},
    )
    monkeypatch.setattr(agents_router, "db", fake_db)
    monkeypatch.setattr(agents_router, "get_accessible_agents",
                        lambda user: [{"name": AGENT}])
    user = SimpleNamespace(id=1, username="owner", email="owner@example.com", role="admin")
    handler = agents_router.get_agents_execution_stats
    out = asyncio.run(handler(hours=24, include_7d=True, current_user=user))
    row = _by_name(out["agents"])[AGENT]
    assert row["task_count_24h"] == 0
    assert row["success_rate"] is None and row["success_rate_7d"] is None


# --------------------------------------------------------------------------- #
# The response model
# --------------------------------------------------------------------------- #
def test_the_schedule_analytics_response_accepts_no_rate():
    from models import ScheduleAnalyticsResponse

    assert ScheduleAnalyticsResponse.model_fields["success_rate"].is_required() is False
    assert ScheduleAnalyticsResponse.model_fields["success_rate"].default is None
