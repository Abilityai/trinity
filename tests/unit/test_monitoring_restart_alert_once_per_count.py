""""Agent X restarting frequently" fires once per new restart, not every cooldown.

Docker's RestartCount never goes down for the life of a container, so once it passed 3 the
monitor re-raised the same alert ("Container has restarted 4 times") every 10 minutes, for
hours, and each one woke the agent subscribed to notifications. Observed on a v1.1.0 install:
14 identical alerts for one restart in 2 h 15 min.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

pytestmark = pytest.mark.unit

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")

_BACKEND = Path(__file__).resolve().parent.parent.parent / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))


def _note(title, meta):
    return types.SimpleNamespace(title=title, metadata=meta)


@pytest.fixture
def svc(monkeypatch):
    fake_db_module = types.ModuleType("database")
    db = MagicMock()
    fake_db_module.db = db
    monkeypatch.setitem(sys.modules, "database", fake_db_module)
    name = "monitoring_alerts_restart_once_under_test"
    spec = importlib.util.spec_from_file_location(name, str(_BACKEND / "services/monitoring_alerts.py"))
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "_maintenance", lambda: None, raising=False)
    db.is_in_alert_cooldown.return_value = False
    db.create_notification.side_effect = lambda **kw: MagicMock(id="n-%d" % db.create_notification.call_count)
    db.list_agent_notifications.return_value = []
    s = module.MonitoringAlertService()
    s._broadcast_alert = AsyncMock()
    return s, db


def _run(coro):
    return asyncio.run(coro)


def test_first_alert_is_sent(svc):
    s, db = svc
    assert _run(s.alert_high_restart_count("a", 4)) is not None
    assert db.create_notification.call_args.kwargs["data"].metadata["restart_count"] == 4


def test_the_same_count_is_not_alerted_again_after_the_cooldown(svc):
    s, db = svc
    db.list_agent_notifications.return_value = [_note("Agent a restarting frequently", {"restart_count": 4})]
    assert _run(s.alert_high_restart_count("a", 4)) is None
    db.create_notification.assert_not_called()


def test_a_new_restart_is_alerted(svc):
    s, db = svc
    db.list_agent_notifications.return_value = [_note("Agent a restarting frequently", '{"restart_count": 4}')]
    assert _run(s.alert_high_restart_count("a", 5)) is not None


def test_other_alerts_metadata_does_not_count(svc):
    s, db = svc
    db.list_agent_notifications.return_value = [_note("Agent a crashed", {"restart_count": 9}),
                                                _note("Agent a restarting frequently", {"exit_code": 1})]
    assert _run(s.alert_high_restart_count("a", 4)) is not None


def test_an_unreadable_history_still_alerts(svc):
    s, db = svc
    db.list_agent_notifications.side_effect = RuntimeError("db down")
    assert _run(s.alert_high_restart_count("a", 4)) is not None
