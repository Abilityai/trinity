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
