"""Health checks are pruned on the operator's window, behind the guard (#5430).

The monitoring loop deleted `agent_health_checks` rows older than 7 days on
about 3% of its cycles, whatever `health_check_retention_days` said and without
the #1644 mass-deletion guard. The retention sweep in `cleanup_service` already
prunes the same table every five minutes with both.

Driven through the real cycles against a real database: `MonitoringService.
_run_check_cycle` and `CleanupService._sweep_retention_772`, with only Docker and
the probe stubbed. `random.random` returns 0.0, so any "now and then" prune in
the monitoring cycle runs on every cycle here instead of on one in 33.
"""

from __future__ import annotations

import asyncio
import importlib
import random
from types import SimpleNamespace

import pytest

from db_harness import db_backend, run as _hrun, scalar as _hscalar  # noqa: F401

pytestmark = pytest.mark.unit

_KEY = "health_check_retention_days"


@pytest.fixture
def db(db_backend):  # noqa: F811
    from database import db as database

    return database


@pytest.fixture
def monitoring_cycle(db, monkeypatch):
    """One monitoring cycle over a one-agent fleet, probe stubbed."""
    ms = importlib.import_module("services.monitoring_service")
    docker = importlib.import_module("services.docker_service")
    monkeypatch.setattr(ms, "db", db)
    monkeypatch.setattr(
        docker,
        "list_all_agents_fast",
        lambda: [SimpleNamespace(name="a1", status="running")],
    )
    checked = []

    async def _probe(names, config, store_results=True):
        checked.append(list(names))
        return SimpleNamespace(summary=ms.FleetHealthSummary(total_agents=1))

    monkeypatch.setattr(ms, "perform_fleet_health_check", _probe)
    monkeypatch.setattr(random, "random", lambda: 0.0)
    service = ms.MonitoringService(ms.MonitoringConfig())

    def _cycle():
        before = len(checked)
        asyncio.run(service._run_check_cycle())
        assert len(checked) == before + 1, "the cycle must reach its end, not return early"

    return _cycle


def _seed(prefix, days_old, count=1):
    from utils.helpers import iso_cutoff

    for i in range(count):
        _hrun(
            "INSERT INTO agent_health_checks "
            "(id, agent_name, check_type, status, checked_at) "
            "VALUES (:id, 'a1', 'aggregate', 'healthy', :ts)",
            id=f"{prefix}-{i}",
            ts=iso_cutoff(hours=days_old * 24),
        )


def _left(prefix):
    return _hscalar(
        "SELECT COUNT(*) FROM agent_health_checks WHERE id LIKE :p", p=f"{prefix}-%"
    )


# ---------------------------------------------------------------------------
# The monitoring loop
# ---------------------------------------------------------------------------


def test_checks_inside_a_longer_window_survive_monitoring_cycles(db, monitoring_cycle):
    db.set_setting(_KEY, "30")
    _seed("kept", days_old=20, count=3)
    monitoring_cycle()
    monitoring_cycle()
    assert _left("kept") == 3


def test_monitoring_deletes_nothing_when_retention_is_off(db, monitoring_cycle):
    db.set_setting(_KEY, "0")
    _seed("kept", days_old=400, count=3)
    monitoring_cycle()
    assert _left("kept") == 3


def test_monitoring_does_not_prune_what_the_guard_has_not_seen(db, monitoring_cycle):
    """Past the window too: this loop holds no guard, so it deletes nothing."""
    db.set_setting(_KEY, "14")
    _seed("expired", days_old=15, count=3)
    monitoring_cycle()
    assert _left("expired") == 3


# ---------------------------------------------------------------------------
# The retention sweep, now the table's only scheduled pruner
# ---------------------------------------------------------------------------


@pytest.fixture
def sweep(db, monkeypatch):
    """One run of the real retention sweep behind the real guard; returns rows deleted."""
    cleanup = importlib.import_module("services.cleanup_service")
    guard = importlib.import_module("services.retention_guard")
    monkeypatch.setattr(cleanup, "db", db)
    monkeypatch.setattr(guard, "db", db)
    guard.reset_transition_memo()
    service = cleanup.CleanupService()

    def _sweep():
        report = cleanup.CleanupReport()
        service._sweep_retention_772(report)
        return report.health_checks_pruned

    yield _sweep
    guard.reset_transition_memo()


# Four rows per agent per probe pass, one pass every 30 s.
_ROWS_PER_AGENT_PER_HOUR = 4 * 2 * 60


def test_the_sweep_catches_up_after_a_restart_without_an_approval(db, sweep):
    """Ten agents, backend down for half an hour: 2400 rows expired meanwhile."""
    db.set_setting(_KEY, "14")
    expired = 10 * _ROWS_PER_AGENT_PER_HOUR // 2
    _seed("expired", days_old=15, count=expired)
    _seed("kept", days_old=13, count=3)
    assert sweep() == expired
    assert _left("expired") == 0 and _left("kept") == 3


def test_the_sweep_refuses_a_mass_deletion_until_it_is_approved(db, sweep, monkeypatch):
    guard = importlib.import_module("services.retention_guard")
    monkeypatch.setattr(guard, "FLOOR_HEALTH_CHECKS", 5)
    db.set_setting(_KEY, "14")
    _seed("expired", days_old=15, count=6)
    assert sweep() == 0
    assert _left("expired") == 6
    guard.record_acknowledgement(_KEY, 14)
    assert sweep() == 6


def test_the_floor_absorbs_an_overnight_stop_but_not_a_lost_day():
    """Ten agents: twelve hours of downtime passes, one extra expired day does not."""
    guard = importlib.import_module("services.retention_guard")
    ten_agents_hour = 10 * _ROWS_PER_AGENT_PER_HOUR
    assert 12 * ten_agents_hour <= guard.FLOOR_HEALTH_CHECKS < 24 * ten_agents_hour


# ---------------------------------------------------------------------------
# DELETE /api/monitoring/history
# ---------------------------------------------------------------------------


@pytest.fixture
def delete_history(db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    cleanup = importlib.import_module("services.cleanup_service")
    guard = importlib.import_module("services.retention_guard")
    router = importlib.import_module("routers.monitoring")
    audit = importlib.import_module("services.platform_audit_service")
    for module in (cleanup, guard, router, audit):
        monkeypatch.setattr(module, "db", db)
    monkeypatch.setattr(guard, "FLOOR_HEALTH_CHECKS", 5)
    app = FastAPI()
    app.include_router(router.router)
    app.dependency_overrides[router.require_admin] = lambda: SimpleNamespace(
        id=7, username="ops", email="ops@example.com", role="admin"
    )
    client = TestClient(app)
    return lambda days: client.delete("/api/monitoring/history", params={"days": days})


def test_a_manual_delete_over_the_floor_is_refused(db, delete_history):
    db.set_setting(_KEY, "30")
    _seed("old", days_old=20, count=6)
    response = delete_history(14)
    assert response.status_code == 409
    assert "Nothing was deleted" in response.json()["detail"]
    assert _left("old") == 6


def test_a_manual_delete_under_the_floor_still_works(db, delete_history):
    _seed("old", days_old=20, count=5)
    _seed("new", days_old=1, count=2)
    response = delete_history(14)
    assert response.status_code == 200
    assert response.json()["deleted_records"] == 5
    assert _left("old") == 0 and _left("new") == 2


def test_an_approved_manual_delete_runs_once(db, delete_history):
    guard = importlib.import_module("services.retention_guard")
    db.set_setting(_KEY, "14")
    guard.record_acknowledgement(_KEY, 14)
    _seed("old", days_old=20, count=6)
    assert delete_history(14).json()["deleted_records"] == 6
    _seed("again", days_old=20, count=6)
    assert delete_history(14).status_code == 409
    assert _left("again") == 6


@pytest.mark.parametrize("window_now", ["30", "0"])
def test_an_approval_for_a_window_no_longer_in_force_does_not_count(
    db, delete_history, window_now
):
    guard = importlib.import_module("services.retention_guard")
    guard.record_acknowledgement(_KEY, 14)
    db.set_setting(_KEY, window_now)
    _seed("old", days_old=20, count=6)
    assert delete_history(14).status_code == 409
    assert _left("old") == 6


def test_a_manual_delete_whose_count_fails_removes_nothing(db, delete_history, monkeypatch):
    monkeypatch.setattr(
        type(db), "count_health_check_candidates", lambda self, days, limit: -1
    )
    _seed("old", days_old=20, count=2)
    assert delete_history(14).status_code == 409
    assert _left("old") == 2


def test_a_fresh_install_has_nothing_to_prune_or_refuse(db, sweep, delete_history):
    """No setting row, no approval, no checks yet: both paths answer quietly."""
    assert _hscalar("SELECT COUNT(*) FROM system_settings WHERE key = :k", k=_KEY) == 0
    assert sweep() == 0
    response = delete_history(7)
    assert response.status_code == 200 and response.json()["deleted_records"] == 0


def _audit_rows(db):
    return [
        row for row in db.get_audit_entries()
        if row["event_action"] == "health_history_delete"
    ]


def test_a_manual_delete_leaves_an_audit_row(db, delete_history):
    _seed("old", days_old=20, count=4)
    assert delete_history(14).status_code == 200
    [row] = _audit_rows(db)
    assert (row["event_type"], row["actor_type"]) == ("configuration", "user")
    assert (row["actor_id"], row["actor_email"]) == ("7", "ops@example.com")
    assert row["endpoint"] == "/api/monitoring/history"
    assert row["details"] == {"days": 14, "deleted_records": 4}


def test_a_refused_manual_delete_leaves_no_audit_row(db, delete_history):
    _seed("old", days_old=20, count=6)
    assert delete_history(14).status_code == 409
    assert _audit_rows(db) == []


# ---------------------------------------------------------------------------
# Settings → Retention: the approval the refusal asks for
# ---------------------------------------------------------------------------


@pytest.fixture
def retention_status(db, monkeypatch):
    guard = importlib.import_module("services.retention_guard")
    settings = importlib.import_module("services.settings_service")
    retention = importlib.import_module("routers.settings.retention")
    for module in (guard, settings, retention):
        monkeypatch.setattr(module, "db", db)
    monkeypatch.setattr(guard, "FLOOR_HEALTH_CHECKS", 5)
    db.set_setting(_KEY, "14")
    admin = SimpleNamespace(role="admin", mcp_scope=None, agent_name=None,
                            connector_agent=None, username="admin")
    return lambda: asyncio.run(retention.get_retention_status(current_user=admin))


@pytest.mark.parametrize("rows,pending", [(5, False), (6, True)])
def test_a_refused_health_check_sweep_is_offered_for_approval(
    retention_status, rows, pending
):
    _seed("expired", days_old=15, count=rows)
    body = retention_status()
    entry = {p["key"]: p for p in body["pending_acknowledgements"]}.get(_KEY)
    assert (entry is not None) is pending
    if pending:
        assert (entry["window_days"], entry["candidate_count"]) == (14, 6)


# ---------------------------------------------------------------------------
# Off the event loop: the count and the delete can touch a whole threshold's rows
# ---------------------------------------------------------------------------


@pytest.fixture
def health_check_calls(db, monkeypatch):
    """Each count or delete of health checks, and whether it ran on an event loop."""
    on_loop = []

    def _spy(name):
        real = getattr(type(db), name)

        def _recorded(self, *args, **kwargs):
            try:
                asyncio.get_running_loop()
                on_loop.append((name, True))
            except RuntimeError:
                on_loop.append((name, False))
            return real(self, *args, **kwargs)

        monkeypatch.setattr(type(db), name, _recorded)

    _spy("count_health_check_candidates")
    _spy("cleanup_old_health_records")
    return on_loop


def test_a_manual_delete_does_not_block_the_event_loop(
    db, delete_history, health_check_calls
):
    _seed("old", days_old=20, count=2)
    assert delete_history(14).json()["deleted_records"] == 2
    assert health_check_calls == [
        ("count_health_check_candidates", False),
        ("cleanup_old_health_records", False),
    ]


def test_the_retention_page_does_not_count_on_the_event_loop(
    retention_status, health_check_calls
):
    retention_status()
    assert health_check_calls == [("count_health_check_candidates", False)]
