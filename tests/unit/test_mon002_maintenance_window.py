"""MON-002 — monitoring maintenance windows (alert silence).

Planned restarts raised a burst of health notifications ("crashed", "is
critical", "is degraded", "has critical CPU usage") each followed by
"recovered" about 30 s later. A maintenance window silences one agent's health
notifications for a bounded time. These tests cover the window store, the
suppression in every alert method, the exit semantics, the fail-open
direction, and the planned-restart helper.

The window store runs on fakeredis; monitoring_alerts is loaded via importlib
with a MagicMock ``database.db`` (the pattern of test_heartbeat_alerts.py).
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import logging
import os
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import pytest

pytestmark = pytest.mark.unit

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")

_BACKEND = Path(__file__).resolve().parent.parent.parent / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))


def _load(name: str, relpath: str, monkeypatch):
    spec = importlib.util.spec_from_file_location(name, str(_BACKEND / relpath))
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def redis_client():
    return fakeredis.FakeRedis(decode_responses=True)


@pytest.fixture
def maint(monkeypatch, redis_client):
    """monitoring_maintenance bound to a fakeredis client."""
    module = _load("monitoring_maintenance_under_test", "services/monitoring_maintenance.py", monkeypatch)
    monkeypatch.setattr(module, "get_breaker_redis", lambda: redis_client)
    monkeypatch.delenv(module.PLANNED_RESTART_ENV, raising=False)
    return module


@pytest.fixture
def alerts(monkeypatch, maint):
    """(MonitoringAlertService factory, db mock, maintenance module)."""
    fake_db_module = types.ModuleType("database")
    fake_db_module.db = MagicMock()
    monkeypatch.setitem(sys.modules, "database", fake_db_module)
    module = _load("monitoring_alerts_mon002_under_test", "services/monitoring_alerts.py", monkeypatch)
    monkeypatch.setattr(module, "_maintenance", lambda: maint)
    db = fake_db_module.db
    db.is_in_alert_cooldown.return_value = False
    db.create_notification.side_effect = lambda **kw: MagicMock(id=f"n-{db.create_notification.call_count}")

    def make():
        svc = module.MonitoringAlertService()
        svc._broadcast_alert = AsyncMock()
        return svc

    return make, db, maint


def _run(coro):
    return asyncio.run(coro)


def _until(record) -> datetime:
    return datetime.strptime(record["until"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)


# ===========================================================================
# The window store
# ===========================================================================


class TestWindowStore:
    def test_set_get_and_ttl(self, maint, redis_client):
        record = maint.set_window("agent-a", 600, "deploy", "alice")
        assert record["agent_name"] == "agent-a"
        assert record["reason"] == "deploy" and record["set_by"] == "alice"
        assert record["until"].endswith("Z")
        assert maint.get_window("agent-a") == record
        assert maint.in_maintenance("agent-a")
        ttl = redis_client.ttl(maint.KEY_PREFIX + "agent-a")
        assert 590 <= ttl <= 600

    def test_set_replaces_extend_and_shorten(self, maint):
        maint.set_window("agent-a", 600, "first", "alice")
        longer = maint.set_window("agent-a", 3600, "longer", "bob")
        assert maint.get_window("agent-a") == longer
        shorter = maint.set_window("agent-a", 60, "shorter", "bob")
        assert maint.get_window("agent-a")["reason"] == "shorter"
        assert _until(shorter) < _until(longer)

    def test_end_is_idempotent(self, maint):
        maint.set_window("agent-a", 600, "deploy", "alice")
        assert maint.end_window("agent-a") is True
        assert maint.end_window("agent-a") is False
        assert not maint.in_maintenance("agent-a")

    def test_list_only_active_windows(self, maint, redis_client):
        maint.set_window("agent-a", 600, "deploy", "alice")
        maint.set_window("agent-b", 600, "deploy", "alice")
        maint.note_suppressed("agent-c")  # a marker is not a window
        past = (datetime.now(timezone.utc) - timedelta(seconds=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
        redis_client.set(maint.KEY_PREFIX + "agent-d",
                         json.dumps({"until": past, "reason": "x", "set_by": "y"}))
        redis_client.set(maint.KEY_PREFIX + "agent-e", "not json")
        names = [w["agent_name"] for w in maint.list_windows()]
        assert names == ["agent-a", "agent-b"]

    def test_an_expired_record_is_no_window(self, maint, redis_client):
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
        redis_client.set(maint.KEY_PREFIX + "agent-a",
                         json.dumps({"agent_name": "agent-a", "until": past, "reason": "x", "set_by": "y"}))
        assert maint.get_window("agent-a") is None

    def test_suppressed_marker_counts_and_pops_once(self, maint, redis_client):
        assert maint.note_suppressed("agent-a") == 1
        assert maint.note_suppressed("agent-a") == 2
        assert redis_client.ttl(maint.SUPPRESSED_PREFIX + "agent-a") > 0
        assert maint.pop_suppressed("agent-a") is True
        assert maint.pop_suppressed("agent-a") is False


class TestFailOpen:
    """No readable state means no window: alerts fire exactly as before."""

    def test_no_redis_reads_as_no_window(self, maint, monkeypatch):
        monkeypatch.setattr(maint, "get_breaker_redis", lambda: None)
        assert maint.get_window("agent-a") is None
        assert maint.in_maintenance("agent-a") is False
        assert maint.pop_suppressed("agent-a") is False
        assert maint.note_suppressed("agent-a") == 0

    def test_redis_errors_read_as_no_window(self, maint, monkeypatch):
        broken = MagicMock()
        for op in ("get", "set", "delete", "incr", "expire", "scan_iter", "mget"):
            getattr(broken, op).side_effect = ConnectionError("down")
        monkeypatch.setattr(maint, "get_breaker_redis", lambda: broken)
        assert maint.in_maintenance("agent-a") is False
        assert maint.pop_suppressed("agent-a") is False
        assert maint.note_suppressed("agent-a") == 0

    def test_the_client_factory_raising_reads_as_no_window(self, maint, monkeypatch):
        def boom():
            raise RuntimeError("config import failed")
        monkeypatch.setattr(maint, "get_breaker_redis", boom)
        assert maint.in_maintenance("agent-a") is False

    @pytest.mark.parametrize("op", ["set", "end", "list"])
    def test_writes_and_lists_say_unavailable(self, maint, monkeypatch, op):
        broken = MagicMock()
        for name in ("set", "delete", "scan_iter"):
            getattr(broken, name).side_effect = ConnectionError("down")
        for client in (None, broken):
            monkeypatch.setattr(maint, "get_breaker_redis", lambda c=client: c)
            with pytest.raises(maint.MaintenanceStoreUnavailable):
                {"set": lambda: maint.set_window("agent-a", 60, "r", "u"),
                 "end": lambda: maint.end_window("agent-a"),
                 "list": maint.list_windows}[op]()

    def test_alerts_fire_when_the_store_is_down(self, alerts, monkeypatch):
        make, db, maint = alerts
        maint.set_window("agent-a", 600, "deploy", "alice")
        monkeypatch.setattr(maint, "get_breaker_redis", lambda: None)
        assert _run(make().alert_container_stopped("agent-a", 1)) is not None
        db.create_notification.assert_called_once()

    def test_alerts_fire_when_the_module_cannot_load(self, alerts, monkeypatch):
        make, db, maint = alerts
        maint.set_window("agent-a", 600, "deploy", "alice")
        svc = make()
        module = sys.modules["monitoring_alerts_mon002_under_test"]
        monkeypatch.setattr(module, "_maintenance", lambda: None)
        assert _run(svc.alert_resource_critical("agent-a", "cpu", 99.0)) is not None


# ===========================================================================
# Suppression: every health alert method is silent inside a window
# ===========================================================================

_ALERT_CALLS = {
    "container_stopped": lambda s: s.alert_container_stopped("agent-a", 137),
    "container_oom": lambda s: s.alert_container_stopped("agent-a", 137, oom_killed=True),
    "container_stopped_clean": lambda s: s.alert_container_stopped("agent-a", 0),
    "high_restarts": lambda s: s.alert_high_restart_count("agent-a", 5),
    "resource_cpu": lambda s: s.alert_resource_critical("agent-a", "cpu", 99.0),
    "resource_memory": lambda s: s.alert_resource_critical("agent-a", "memory", 97.0),
    "heartbeat_lost": lambda s: s.alert_heartbeat_lost("agent-a", 3),
    "heartbeat_recovered": lambda s: s.alert_heartbeat_recovered("agent-a"),
    "degradation": lambda s: s.evaluate_and_alert("agent-a", "healthy", "critical", ["down"]),
    "degraded": lambda s: s.evaluate_and_alert("agent-a", "healthy", "degraded", ["slow"]),
    "recovery": lambda s: s.evaluate_and_alert("agent-a", "critical", "healthy", []),
}


class TestSuppression:
    @pytest.mark.parametrize("kind", sorted(_ALERT_CALLS))
    def test_alert_is_sent_without_a_window(self, alerts, kind):
        make, db, _ = alerts
        assert _run(_ALERT_CALLS[kind](make())) is not None
        db.create_notification.assert_called_once()

    @pytest.mark.parametrize("kind", sorted(_ALERT_CALLS))
    def test_alert_is_suppressed_inside_a_window(self, alerts, kind, caplog):
        make, db, maint = alerts
        maint.set_window("agent-a", 600, "deploy", "alice")
        svc = make()
        with caplog.at_level(logging.INFO):
            assert _run(_ALERT_CALLS[kind](svc)) is None
        db.create_notification.assert_not_called()
        db.set_alert_cooldown.assert_not_called()
        db.cleanup_alert_cooldowns.assert_not_called()
        svc._broadcast_alert.assert_not_awaited()
        assert any("suppressed" in r.getMessage() and "agent-a" in r.getMessage()
                   and "1 suppressed" in r.getMessage() and r.levelno == logging.INFO
                   for r in caplog.records)

    def test_the_private_senders_are_guarded_too(self, alerts):
        make, db, maint = alerts
        maint.set_window("agent-a", 600, "deploy", "alice")
        svc = make()
        H, C = svc_status("healthy"), svc_status("critical")
        assert _run(svc._send_degradation_alert("agent-a", H, C, [])) is None
        assert _run(svc._send_recovery_alert("agent-a", C, H)) is None
        db.create_notification.assert_not_called()

    def test_the_count_accumulates(self, alerts, caplog):
        make, _, maint = alerts
        maint.set_window("agent-a", 600, "deploy", "alice")
        svc = make()
        with caplog.at_level(logging.INFO):
            _run(svc.alert_container_stopped("agent-a", 137))
            _run(svc.alert_resource_critical("agent-a", "cpu", 99.0))
            _run(svc.evaluate_and_alert("agent-a", "healthy", "critical", []))
        assert "3 suppressed" in caplog.records[-1].getMessage()

    def test_only_the_windowed_agent_is_silenced(self, alerts):
        make, db, maint = alerts
        maint.set_window("agent-a", 600, "deploy", "alice")
        assert _run(make().alert_container_stopped("agent-b", 137)) is not None
        assert db.create_notification.call_args.kwargs["agent_name"] == "agent-b"

    def test_an_unchanged_status_in_a_window_marks_nothing(self, alerts):
        make, _, maint = alerts
        maint.set_window("agent-a", 600, "deploy", "alice")
        _run(make().evaluate_and_alert("agent-a", "critical", "critical", []))
        assert maint.pop_suppressed("agent-a") is False

    def test_budget_alerts_are_not_health_alerts(self, alerts):
        """A looping subscription / delegation stop must stay visible."""
        make, db, maint = alerts
        maint.set_window("agent-a", 600, "deploy", "alice")
        svc = make()
        assert _run(svc.alert_event_dispatch_budget_exhausted("agent-a", "src", 10)) is not None
        assert _run(svc.alert_caller_wake_budget_exhausted("agent-a", "callee", 10)) is not None
        assert db.create_notification.call_count == 2


def svc_status(value):
    from db_models import AgentHealthStatus
    return AgentHealthStatus(value)


# ===========================================================================
# Exit semantics
# ===========================================================================


class TestExit:
    def test_still_unhealthy_after_the_window_alerts_once_as_if_from_healthy(self, alerts):
        make, db, maint = alerts
        svc = make()
        maint.set_window("agent-a", 600, "deploy", "alice")
        _run(svc.evaluate_and_alert("agent-a", "healthy", "critical", ["down"]))
        _run(svc.alert_container_stopped("agent-a", 137))
        db.create_notification.assert_not_called()

        maint.end_window("agent-a")
        # Unchanged status: without the marker this is a no-op.
        result = _run(svc.evaluate_and_alert("agent-a", "critical", "critical", ["down"]))
        assert result is not None
        db.create_notification.assert_called_once()
        data = db.create_notification.call_args.kwargs["data"]
        assert data.metadata["previous_status"] == "healthy"
        assert data.metadata["current_status"] == "critical"
        assert data.notification_type == "alert"

        # ONE alert: the marker is gone.
        assert _run(svc.evaluate_and_alert("agent-a", "critical", "critical", ["down"])) is None
        db.create_notification.assert_called_once()

    def test_healthy_after_the_window_clears_silently(self, alerts):
        make, db, maint = alerts
        svc = make()
        maint.set_window("agent-a", 600, "deploy", "alice")
        _run(svc.evaluate_and_alert("agent-a", "healthy", "critical", ["down"]))
        _run(svc.evaluate_and_alert("agent-a", "critical", "healthy", []))
        maint.end_window("agent-a")

        assert _run(svc.evaluate_and_alert("agent-a", "healthy", "healthy", [])) is None
        db.create_notification.assert_not_called()
        assert maint.pop_suppressed("agent-a") is False  # cleared

    def test_a_marker_from_another_alert_kind_also_counts(self, alerts):
        """Heartbeat-only suppression still catches up on an unhealthy exit."""
        make, db, maint = alerts
        svc = make()
        maint.set_window("agent-a", 600, "deploy", "alice")
        _run(svc.alert_heartbeat_lost("agent-a", 3))
        maint.end_window("agent-a")
        assert _run(svc.evaluate_and_alert("agent-a", "degraded", "degraded", ["slow"])) is not None
        assert db.create_notification.call_args.kwargs["data"].metadata["previous_status"] == "healthy"

    def test_no_marker_keeps_the_old_rule(self, alerts):
        make, db, _ = alerts
        assert _run(make().evaluate_and_alert("agent-a", "critical", "critical", [])) is None
        db.create_notification.assert_not_called()


# ===========================================================================
# Planned-restart helper
# ===========================================================================


class TestPlannedRestartWindow:
    def test_opens_the_default_window(self, maint, redis_client):
        record = maint.open_planned_restart_window("agent-a")
        assert record is not None and record["set_by"] == "platform"
        assert record["reason"] == "planned restart"
        ttl = redis_client.ttl(maint.KEY_PREFIX + "agent-a")
        assert 590 <= ttl <= 600

    def test_env_sets_the_length(self, maint, monkeypatch, redis_client):
        monkeypatch.setenv("PLANNED_RESTART_WINDOW_SECONDS", "120")
        maint.open_planned_restart_window("agent-a")
        assert 110 <= redis_client.ttl(maint.KEY_PREFIX + "agent-a") <= 120

    @pytest.mark.parametrize("value", ["0", "-5"])
    def test_zero_disables(self, maint, monkeypatch, value):
        monkeypatch.setenv("PLANNED_RESTART_WINDOW_SECONDS", value)
        assert maint.open_planned_restart_window("agent-a") is None
        assert maint.get_window("agent-a") is None

    def test_a_bad_value_uses_the_default(self, maint, monkeypatch):
        monkeypatch.setenv("PLANNED_RESTART_WINDOW_SECONDS", "ten")
        assert maint.planned_restart_seconds() == 600

    def test_a_longer_window_is_kept(self, maint):
        human = maint.set_window("agent-a", 3600, "maintenance", "alice")
        assert maint.open_planned_restart_window("agent-a") == human
        assert maint.get_window("agent-a") == human

    def test_a_shorter_window_is_extended(self, maint):
        maint.set_window("agent-a", 60, "quick", "alice")
        record = maint.open_planned_restart_window("agent-a")
        assert record["set_by"] == "platform"
        assert _until(record) > datetime.now(timezone.utc) + timedelta(seconds=590)

    def test_never_raises(self, maint, monkeypatch):
        monkeypatch.setattr(maint, "get_breaker_redis", lambda: None)
        assert maint.open_planned_restart_window("agent-a") is None
        broken = MagicMock()
        broken.get.return_value = None
        broken.set.side_effect = ConnectionError("down")
        monkeypatch.setattr(maint, "get_breaker_redis", lambda: broken)
        assert maint.open_planned_restart_window("agent-a") is None


class TestPlannedRestartWiring:
    """The platform's own restart paths call the helper BEFORE they stop."""

    @staticmethod
    def _fn(name):
        tree = ast.parse((_BACKEND / "services/agent_service/lifecycle.py").read_text())
        return next(n for n in ast.walk(tree)
                    if isinstance(n, ast.AsyncFunctionDef) and n.name == name)

    @staticmethod
    def _first_line(fn, attr_or_name):
        lines = []
        for n in ast.walk(fn):
            if isinstance(n, ast.Call):
                f = n.func
                callee = f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", None)
                if callee == attr_or_name:
                    lines.append(n.lineno)
        return min(lines) if lines else None

    @pytest.mark.parametrize("name", ["restart_agent_internal", "recreate_container_with_updated_config"])
    def test_window_opens_before_the_stop(self, name):
        fn = self._fn(name)
        opened = self._first_line(fn, "open_planned_restart_window")
        stopped = self._first_line(fn, "container_stop")
        assert opened is not None, f"{name} does not open a planned-restart window"
        assert stopped is not None and opened < stopped
