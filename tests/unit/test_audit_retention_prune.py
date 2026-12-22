"""
Unit tests for audit_log retention prune (#552).

Covers ``PlatformAuditOperations.prune_audit_log`` — the service-level
scheduler is a thin APScheduler wrapper around it.

What we pin:
- Old rows (> retention) are removed.
- Young rows are kept (the PostgreSQL ``audit_log_no_delete`` trigger
  protects them; if prune ever tries, the trigger raises and the test
  fails loudly).
- ``retention_days < 365`` is rejected before touching the DB.
- Empty table prune returns 0.
"""

from __future__ import annotations

import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parent.parent.parent / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from db_harness import count, db_backend, run  # noqa: E402,F401

pytestmark = pytest.mark.unit


@pytest.fixture
def audit_ops(db_backend):
    """Fresh schema (audit_log + its append-only triggers); return ``PlatformAuditOperations``."""
    from db.audit import PlatformAuditOperations

    return PlatformAuditOperations()


def _iso(days_ago: int) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _insert(*, event_id: str, days_ago: int) -> None:
    """Insert a minimal audit_log row whose timestamp is ``days_ago`` days old."""
    run(
        "INSERT INTO audit_log (event_id, event_type, event_action, actor_type, "
        "timestamp, source, created_at) "
        "VALUES (:e, 'test', 'noop', 'system', :ts, 'api', :now)",
        e=event_id, ts=_iso(days_ago), now=_iso(0),
    )


def _count() -> int:
    return count("audit_log")


def test_prune_removes_only_old_rows(audit_ops):
    _insert(event_id="old-400d", days_ago=400)
    _insert(event_id="old-380d", days_ago=380)
    _insert(event_id="recent-30d", days_ago=30)
    _insert(event_id="recent-1d", days_ago=1)
    assert _count() == 4

    removed = audit_ops.prune_audit_log(365)

    assert removed == 2
    assert _count() == 2

    # Confirm the survivors are the recent ones.
    from sqlalchemy import text
    from db.engine import get_engine
    with get_engine().connect() as conn:
        rows = {r[0] for r in conn.execute(text("SELECT event_id FROM audit_log"))}
    assert rows == {"recent-30d", "recent-1d"}


def test_prune_empty_table_returns_zero(audit_ops):
    assert audit_ops.prune_audit_log(365) == 0


def test_prune_below_floor_raises(audit_ops):
    _insert(event_id="anything", days_ago=10)

    with pytest.raises(ValueError, match="retention_days must be >= 365"):
        audit_ops.prune_audit_log(364)

    # No rows touched.
    assert _count() == 1


def test_prune_does_not_violate_no_delete_trigger(audit_ops):
    """The WHERE clause and trigger WHEN clause must agree on the cutoff —
    otherwise the trigger raises on boundary rows."""
    # Seed many rows clustered around the cutoff. If prune ever picks a row
    # the trigger considers protected, the trigger raises and the entire
    # DELETE aborts. Test fails loudly on that path.
    for d in (366, 380, 400, 720):
        _insert(event_id=f"old-{d}", days_ago=d)
    for d in (10, 100, 200, 360):
        _insert(event_id=f"new-{d}", days_ago=d)

    removed = audit_ops.prune_audit_log(365)
    assert removed == 4
    assert _count() == 4
