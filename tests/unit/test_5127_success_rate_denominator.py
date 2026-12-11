"""Regression tests for #5127: unified terminal success rate denominator.

All surfaces (agent dashboard tile, agents list, schedule analytics, agent
analytics, and schedules summary) must compute success_rate via the same
shared helper using finished runs only: ``success / (success + failed)``,
excluding ``running``, ``queued``, ``skipped``, and ``cancelled`` rows, and
returning ``None`` when no finished runs exist in the window.
"""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pytest

_BACKEND = Path(__file__).resolve().parent.parent.parent / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from db_harness import (  # noqa: E402
    db_backend,  # noqa: F401
    seed_execution as _hseed_execution,
    seed_schedule as _hseed_schedule,
)


@pytest.fixture
def ops(db_backend):  # noqa: F811
    from db.schedules import ScheduleOperations

    return ScheduleOperations(None, None)


def _seed_rows(statuses, *, agent_name="agent-1", schedule_id="sid-1"):
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for i, status in enumerate(statuses):
        _hseed_execution(
            schedule_id,
            exec_id=f"exec-{agent_name}-{i}",
            agent_name=agent_name,
            status=status,
            started_at=now,
            duration_ms=100,
            cost=0.01,
            triggered_by="schedule",
        )


def test_four_success_four_running_two_skipped_is_100_percent_everywhere(ops):
    """Acceptance: 4 success, 0 failed, 4 running, 2 skipped -> 100% on dashboard and analytics."""
    from services.agent_service.dashboard import _build_platform_metrics_section

    _hseed_schedule("sid-1", agent_name="agent-1")
    _seed_rows(
        ["success"] * 4 + ["running"] * 4 + ["skipped"] * 2,
        agent_name="agent-1",
        schedule_id="sid-1",
    )

    single = ops.get_agent_execution_stats("agent-1", hours=24)
    assert single["task_count"] == 10
    assert single["success_rate"] == 100.0

    all_stats = ops.get_all_agents_execution_stats(hours=24)
    assert len(all_stats) == 1
    assert all_stats[0]["success_rate"] == 100.0

    dual_stats = ops.get_all_agents_execution_stats_dual()
    assert len(dual_stats) == 1
    assert dual_stats[0]["success_rate"] == 100.0
    assert dual_stats[0]["success_rate_7d"] == 100.0

    with patch("services.agent_service.dashboard.db") as mock_db:
        mock_db.get_agent_execution_stats.return_value = single
        mock_db.get_latest_health_check.return_value = None
        section = _build_platform_metrics_section("agent-1", hours=24)
    rate_widgets = [w for w in section["widgets"] if w["id"] == "__platform_success_rate"]
    assert len(rate_widgets) == 1
    assert rate_widgets[0]["value"] == "100.0%"

    sched_analytics = ops.get_schedule_analytics("sid-1", 24, agent_name="agent-1")
    assert sched_analytics["success_rate"] == 1.0

    agent_analytics = ops.get_agent_analytics("agent-1", 24)
    assert agent_analytics["success_rate"] == 1.0

    summary = ops.get_agent_schedules_summary("agent-1", 24)
    assert summary["schedules"][0]["success_rate"] == 1.0


def test_non_terminal_statuses_excluded_from_denominator(ops):
    """Running, queued, skipped, and cancelled rows do not count as failures."""
    _hseed_schedule("sid-1", agent_name="agent-1")
    _seed_rows(
        ["success"] * 3 + ["failed"] + ["running", "queued", "skipped", "cancelled"],
        agent_name="agent-1",
        schedule_id="sid-1",
    )

    assert ops.get_agent_execution_stats("agent-1", hours=24)["success_rate"] == 75.0
    assert ops.get_all_agents_execution_stats(hours=24)[0]["success_rate"] == 75.0
    dual = ops.get_all_agents_execution_stats_dual()[0]
    assert dual["success_rate"] == 75.0
    assert dual["success_rate_7d"] == 75.0
    assert ops.get_schedule_analytics("sid-1", 24, agent_name="agent-1")["success_rate"] == 0.75
    assert ops.get_agent_analytics("agent-1", 24)["success_rate"] == 0.75


def test_no_finished_runs_returns_none_instead_of_zero(ops):
    """A window with only non-terminal rows or zero rows returns None, not 0%."""
    from services.agent_service.dashboard import _build_platform_metrics_section

    _hseed_schedule("sid-1", agent_name="agent-1")
    _seed_rows(
        ["running", "queued", "skipped", "cancelled"],
        agent_name="agent-1",
        schedule_id="sid-1",
    )

    single = ops.get_agent_execution_stats("agent-1", hours=24)
    assert single["task_count"] == 4
    assert single["success_rate"] is None

    assert ops.get_all_agents_execution_stats(hours=24)[0]["success_rate"] is None
    dual = ops.get_all_agents_execution_stats_dual()[0]
    assert dual["success_rate"] is None
    assert dual["success_rate_7d"] is None
    assert ops.get_schedule_analytics("sid-1", 24, agent_name="agent-1")["success_rate"] is None
    assert ops.get_agent_analytics("agent-1", 24)["success_rate"] is None

    # Dashboard tile must handle None without raising TypeError
    with patch("services.agent_service.dashboard.db") as mock_db:
        mock_db.get_agent_execution_stats.return_value = single
        mock_db.get_latest_health_check.return_value = None
        section = _build_platform_metrics_section("agent-1", hours=24)
    rate_widgets = [w for w in section["widgets"] if w["id"] == "__platform_success_rate"]
    assert rate_widgets == []

    # Empty agent window
    empty = ops.get_agent_execution_stats("agent-empty", hours=24)
    assert empty["success_rate"] is None
