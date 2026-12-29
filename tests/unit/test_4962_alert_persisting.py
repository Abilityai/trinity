"""#4962 follow-up — an open platform alert that keeps recurring is announced again.

`platform_alerts.observe` keeps one pending row per condition and, on every
later reading, only bumps `context.seen_count` and `last_seen_at`. The
`agent.alert.raised` attention event fires on the created row alone, so a
subscriber that missed it, or that acted and saw the condition come back, never
hears about the alert again while it stays open.

`agent.alert.persisting` is emitted for a pending row that is still being
re-read once it has been open for every further whole multiple of the admin
setting `platform_alert_renotify_hours` (default 6, `0` disables). The
windows are measured from the row's first reading, so the decision is a pure
function of three timestamps the locked touch already holds: no extra column,
no cache, and two workers' readings can never both cross the same boundary.
A row a person or the platform ended is never touched again, so a re-announce
stops the moment the alert is acknowledged or cleared.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

pytest.importorskip("sqlalchemy")

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "backend"))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

from db_harness import db_backend  # noqa: E402,F401

pytestmark = pytest.mark.unit

RAISED = "agent.alert.raised"
PERSISTING = "agent.alert.persisting"
KEY = "platform_alert_renotify_hours"
T0 = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
SIX = timedelta(hours=6)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _await(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


@pytest.fixture
def eds():
    from services import event_dispatch_service as m
    return m


@pytest.fixture
def pa():
    from services import platform_alerts as m
    return m


@pytest.fixture
def spawned(eds, monkeypatch):
    calls = []

    def _spawn(agent_name, event_type, payload, *, agent_originated):
        calls.append(SimpleNamespace(agent=agent_name, type=event_type,
                                     payload=dict(payload), vouched=agent_originated))

    monkeypatch.setattr(eds, "spawn_attention_event", _spawn)
    return calls


@pytest.fixture
def renotify(pa, monkeypatch):
    """Pin the setting the seam reads; returns a setter."""
    state = {"value": SIX}
    monkeypatch.setattr(pa, "renotify_after", lambda: state["value"])

    def _set(value):
        state["value"] = value
    return _set


# ===========================================================================
# 1. The decision
# ===========================================================================

class TestPersistingDue:
    @pytest.mark.parametrize("prev, now, due", [
        (T0 + timedelta(hours=1), T0 + timedelta(hours=2), False),      # inside the first window
        (T0 + timedelta(hours=5, minutes=55), T0 + timedelta(hours=6, minutes=5), True),  # crosses 6h
        (T0 + timedelta(hours=6), T0 + timedelta(hours=6), False),      # the same instant again
        (T0 + timedelta(hours=6, minutes=5), T0 + timedelta(hours=7), False),  # already announced
        (T0 + timedelta(hours=11), T0 + timedelta(hours=12, minutes=1), True),  # crosses 12h
        (T0 + timedelta(hours=1), T0 + timedelta(hours=30), True),      # a sparse reading still counts
    ])
    def test_once_per_window_after_the_first(self, pa, prev, now, due):
        assert pa.persisting_due(_iso(T0), _iso(prev), _iso(now), SIX) is due

    @pytest.mark.parametrize("threshold", [None, timedelta(0), timedelta(hours=-1)])
    def test_off_never_fires(self, pa, threshold):
        assert pa.persisting_due(_iso(T0), _iso(T0 + timedelta(hours=5)),
                                 _iso(T0 + timedelta(hours=50)), threshold) is False

    def test_a_row_with_no_previous_reading_counts_from_its_first(self, pa):
        assert pa.persisting_due(_iso(T0), None, _iso(T0 + timedelta(hours=6, seconds=1)), SIX) is True
        assert pa.persisting_due(_iso(T0), None, _iso(T0 + timedelta(hours=5)), SIX) is False

    @pytest.mark.parametrize("first, now", [(None, _iso(T0)), ("not a date", _iso(T0)), (_iso(T0), None)])
    def test_an_unreadable_timestamp_never_fires(self, pa, first, now):
        assert pa.persisting_due(first, None, now, SIX) is False


# ===========================================================================
# 2. The setting
# ===========================================================================

class TestSetting:
    def test_registered_with_a_six_hour_default_and_zero_allowed(self):
        import config
        from services.settings_service import OPS_SETTINGS_DESCRIPTIONS
        assert config.OPS_SETTINGS_DEFAULTS[KEY] == "6"
        assert config.OPS_SETTINGS_VALIDATION[KEY] == ("int", 0, 8760)
        assert "0" in OPS_SETTINGS_DESCRIPTIONS[KEY]
        assert config.validate_ops_setting(KEY, "0") == "0"
        with pytest.raises(Exception):
            config.validate_ops_setting(KEY, "-1")

    @pytest.mark.parametrize("stored, expected", [
        ("6", SIX), ("12", timedelta(hours=12)), ("0", None), ("-3", None),
    ])
    def test_the_seam_reads_hours_and_zero_is_off(self, pa, monkeypatch, stored, expected):
        from services import settings_service as ss
        monkeypatch.setattr(ss.settings_service, "get_ops_setting",
                            lambda key, as_type=str: as_type(stored) if key == KEY else None)
        assert pa.renotify_after() == expected

    def test_an_unreadable_setting_falls_back_to_the_default(self, pa, monkeypatch):
        from services import settings_service as ss

        def _boom(key, as_type=str):
            raise ValueError("garbage")
        monkeypatch.setattr(ss.settings_service, "get_ops_setting", _boom)
        assert pa.renotify_after() == SIX


# ===========================================================================
# 3. The seam (mocked store)
# ===========================================================================

@pytest.fixture(autouse=True)
def _import_the_service_graph_first():
    """Import what the seam imports lazily BEFORE a test swaps `database.db`
    for a mock, so no module binds the mock as its `db` for the rest of the
    session (the end-to-end tests below use the real store)."""
    import services.ask_service  # noqa: F401
    import services.operator_queue_service.rows  # noqa: F401


class TestObserve:
    def _observe(self, pa, monkeypatch, outcome, *, prev, seen, kind="sync_failing", key="main",
                 seen_count=7):
        db = MagicMock()
        db.find_pending_operator_queue_by_subject.return_value = {"id": "pending"}
        db.create_platform_operator_queue_item.side_effect = lambda agent, item, **kw: {
            "outcome": outcome, "changed": False,
            "previous_last_seen_at": _iso(prev) if prev else None,
            "row": {"id": "uuid", "request_id": "sync-failing-main-x", "status": "pending",
                    "priority": "high", "created_at": _iso(T0), "last_seen_at": _iso(seen),
                    "context": {"seen_count": seen_count}}}
        monkeypatch.setattr("database.db", db)
        monkeypatch.setattr(pa, "_spawn", lambda fn, **kw: None)
        return pa.observe("agent-4962-alert", kind, key, title="Sync failing", question="q",
                          priority="high")

    def test_a_reading_that_crosses_the_window_emits_persisting(self, pa, monkeypatch, spawned, renotify):
        out = self._observe(pa, monkeypatch, "updated", prev=T0 + timedelta(hours=5, minutes=50),
                            seen=T0 + timedelta(hours=6, minutes=10))
        assert out == "updated"
        assert [c.type for c in spawned] == [PERSISTING]
        hit = spawned[0]
        assert hit.agent == "agent-4962-alert" and hit.vouched is False
        assert hit.payload == {
            "request_id": "sync-failing-main-x", "kind": "sync_failing", "priority": "high",
            "seen_count": 7, "first_seen_at": _iso(T0),
            "last_seen_at": _iso(T0 + timedelta(hours=6, minutes=10)),
        }
        assert "Sync failing" not in json.dumps(hit.payload)

    def test_a_reading_inside_the_window_emits_nothing(self, pa, monkeypatch, spawned, renotify):
        self._observe(pa, monkeypatch, "updated", prev=T0 + timedelta(hours=6, minutes=10),
                      seen=T0 + timedelta(hours=7))
        assert spawned == []

    def test_off_emits_nothing(self, pa, monkeypatch, spawned, renotify):
        renotify(None)
        self._observe(pa, monkeypatch, "updated", prev=T0 + timedelta(hours=5),
                      seen=T0 + timedelta(hours=50))
        assert spawned == []

    def test_a_created_row_is_raised_never_persisting(self, pa, monkeypatch, spawned, renotify):
        self._observe(pa, monkeypatch, "created", prev=None, seen=T0)
        assert [c.type for c in spawned] == [RAISED]

    @pytest.mark.parametrize("outcome", ["snoozed", "refused_at_budget"])
    def test_no_row_no_event(self, pa, monkeypatch, spawned, renotify, outcome):
        self._observe(pa, monkeypatch, outcome, prev=T0, seen=T0 + timedelta(hours=50))
        assert spawned == []

    def test_a_row_about_a_person_is_never_announced(self, pa, monkeypatch, spawned, renotify):
        about = [k for k, v in pa.KINDS.items()
                 if str(v.prefix).startswith(("workspace-problem-", "portal-inbox-collision-"))]
        if not about:
            pytest.skip("no registered kind files rows about a person")
        db = MagicMock()
        db.find_pending_operator_queue_by_subject.return_value = {"id": "pending"}
        db.create_platform_operator_queue_item.side_effect = lambda agent, item, **kw: {
            "outcome": "updated", "changed": False, "previous_last_seen_at": _iso(T0),
            "row": {"id": "uuid", "request_id": item["id"], "status": "pending", "priority": "high",
                    "created_at": _iso(T0), "last_seen_at": _iso(T0 + timedelta(hours=7)),
                    "context": {"seen_count": 2}}}
        monkeypatch.setattr("database.db", db)
        monkeypatch.setattr(pa, "_spawn", lambda fn, **kw: None)
        pa.observe("agent-4962-alert", about[0], "k", title="t", question="q", priority="high")
        assert spawned == []


# ===========================================================================
# 4. End to end on the real store: recurs, re-announces, stops when ended
# ===========================================================================

class _Clock:
    def __init__(self):
        self.now = T0

    def iso(self):
        return _iso(self.now)


@pytest.fixture
def db(db_backend):  # noqa: F811
    from database import db as database
    return database


@pytest.fixture
def clock(pa, db, monkeypatch):
    c = _Clock()

    class _Datetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return c.now if tz is not None else c.now.replace(tzinfo=None)

    import utils.helpers
    from services import operator_resume_service
    monkeypatch.setattr(operator_resume_service, "spawn_on_loop", lambda factory: None)
    monkeypatch.setitem(pa.observe.__globals__, "datetime", _Datetime)
    monkeypatch.setitem(type(db._operator_queue_ops).create_platform_item.__globals__,
                        "utc_now_iso", c.iso)
    monkeypatch.setattr(utils.helpers, "utc_now_iso", c.iso)  # observe's function-local import
    return c


def _read(pa, clock, at):
    clock.now = T0 + at
    return pa.observe("agent-4962-e2e", "sync_failing", "main", title="Sync failing",
                      question="q", priority="high")


def test_the_touch_reports_the_reading_before_it(db, clock):
    item = lambda: {"id": f"sync-failing-main-{clock.iso()}", "type": "alert", "status": "pending",
                    "priority": "high", "title": "t", "question": "q", "context": {},
                    "created_at": clock.iso(), "expires_at": None}
    first = db.create_platform_operator_queue_item("agent-4962-e2e", item(), subject="sync_failing:main")
    assert first["outcome"] == "created"
    clock.now = T0 + timedelta(hours=2)
    again = db.create_platform_operator_queue_item("agent-4962-e2e", item(), subject="sync_failing:main")
    assert again["outcome"] == "updated"
    assert again["previous_last_seen_at"] == _iso(T0)
    assert again["row"]["last_seen_at"] == _iso(T0 + timedelta(hours=2))


def test_an_open_alert_is_announced_again_each_window_until_it_is_cleared(
        pa, db, clock, spawned, renotify):
    assert _read(pa, clock, timedelta(0)) == "created"
    assert [c.type for c in spawned] == [RAISED]
    for hours in (1, 3, 5.9):
        assert _read(pa, clock, timedelta(hours=hours)) == "updated"
    assert [c.type for c in spawned] == [RAISED]                       # deduped, quiet

    _read(pa, clock, timedelta(hours=6, minutes=5))
    assert [c.type for c in spawned] == [RAISED, PERSISTING]
    assert spawned[-1].payload["seen_count"] == 5
    request_id = spawned[-1].payload["request_id"]
    assert request_id == spawned[0].payload["request_id"]              # the same open row

    _read(pa, clock, timedelta(hours=7))
    assert [c.type for c in spawned] == [RAISED, PERSISTING]          # once per window
    _read(pa, clock, timedelta(hours=12, minutes=1))
    assert [c.type for c in spawned] == [RAISED, PERSISTING, PERSISTING]

    # The platform clears the condition: the row ends, nothing is touched again.
    assert pa.clear("agent-4962-e2e", "sync_failing", "main") == 1
    assert db.find_pending_operator_queue_by_subject("agent-4962-e2e", "sync_failing:main") is None
    # It comes back: a NEW row, announced as raised, never as persisting.
    _read(pa, clock, timedelta(hours=19))
    assert [c.type for c in spawned] == [RAISED, PERSISTING, PERSISTING, RAISED]
    assert spawned[-1].payload["request_id"] != request_id


def test_nothing_is_announced_again_while_the_setting_is_off(pa, db, clock, spawned, renotify):
    renotify(None)
    _read(pa, clock, timedelta(0))
    _read(pa, clock, timedelta(hours=7))
    _read(pa, clock, timedelta(hours=13))
    assert [c.type for c in spawned] == [RAISED]


# ===========================================================================
# 5. Subscribing to it
# ===========================================================================

class TestSubscriptions:
    def test_a_system_emitted_type_in_the_reserved_alert_namespace(self, eds):
        assert eds.ALERT_PERSISTING_EVENT == PERSISTING
        assert PERSISTING in eds.ATTENTION_EVENT_TYPES
        assert PERSISTING in eds.SYSTEM_EVENT_TYPES
        assert eds.is_reserved_event_type(PERSISTING)

    def test_a_wildcard_subscription_to_it_is_accepted(self):
        from routers.event_subscriptions import create_event_subscription
        from db_models import EventSubscriptionCreate
        mock_db = MagicMock()
        mock_db.create_event_subscription.return_value = SimpleNamespace(
            id="sub-1", subscriber_agent="steward", source_agent="*", event_type=PERSISTING,
            target_message="x", enabled=True, created_at="t", updated_at="t", created_by="owner")
        data = EventSubscriptionCreate(source_agent="*", event_type=PERSISTING, target_message="x")
        with patch("routers.event_subscriptions.db", mock_db):
            sub = _await(create_event_subscription("steward", data, SimpleNamespace(username="owner")))
        assert sub.event_type == PERSISTING

    def test_an_agent_cannot_emit_it(self):
        from routers.event_subscriptions import emit_event
        from models import EmitEventRequest
        user = SimpleNamespace(agent_name="worker-a", username="worker-a")
        with pytest.raises(Exception) as ei:
            _await(emit_event(EmitEventRequest(event_type=PERSISTING), user))
        assert getattr(ei.value, "status_code", None) == 400

    def test_the_emit_helper_delivers_it(self, eds):
        mock_db = MagicMock()
        mock_db.find_matching_event_subscriptions.return_value = [SimpleNamespace(id="s")]
        mock_db.create_agent_event.return_value = SimpleNamespace(id="evt")
        with (
            patch.object(eds, "db", mock_db),
            patch.object(eds, "trigger_subscription", MagicMock(return_value="coro")),
            patch.object(eds, "_spawn_emit_dispatch", MagicMock()) as spawn,
        ):
            _await(eds.emit_attention_event("worker-a", PERSISTING, {"request_id": "r"},
                                            agent_originated=False))
        mock_db.create_agent_event.assert_called_once()
        assert spawn.call_count == 1
