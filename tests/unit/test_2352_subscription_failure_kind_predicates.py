"""
#2352 — the display predicate is narrowed to real 429s; candidate selection
stays kind-blind.

`is_subscription_rate_limited()` used to count EVERY row in
`subscription_rate_limit_events` within its 2h window regardless of
`failure_kind`, so an auth failure (401/403 — a dead, expired, or
`.env`-shadowed token) set `rate_limited_now` and every surface reported a
credential problem as quota exhaustion. That is exactly the conflation #471's
`failure_kind` column exists to end.

The fix is a SPLIT, not a filter, because the predicate had two consumers with
incompatible meanings:

  - display (`decorate_usage` / `pressure_states` / `get_subscription_usage`)
    wants "is this throttled right now" → rate_limit-kind only;
  - candidate selection (`list_viable_alternative_subscriptions`,
    `select_subscription_for_new_agent`) wants "did this fail recently for ANY
    reason" → kind-blind, or auto-switch starts moving agents onto
    subscriptions whose token it just watched get rejected (the #444 class).

The second half is the regression these tests exist to hold: narrowing the
predicate in place would have passed every display assertion below and quietly
broken switch safety.
"""

from __future__ import annotations

import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from db_harness import db_backend, run  # noqa: F401

_THIS = Path(__file__).resolve()
_REPO = _THIS.parent.parent.parent
_BACKEND = _REPO / "src" / "backend"
_BACKEND_STR = str(_BACKEND)
while _BACKEND_STR in sys.path:
    sys.path.remove(_BACKEND_STR)
sys.path.insert(0, _BACKEND_STR)


def _iso(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.fixture
def tmp_db(db_backend, monkeypatch):
    now = _iso(datetime.now(timezone.utc))
    run(
        "INSERT INTO users (id, username, email, role, created_at, updated_at) "
        "VALUES (1, 'tester', 'tester@example.com', 'admin', :now, :now)",
        now=now,
    )
    for sid, name in (("sub-a", "sub-A"), ("sub-b", "sub-B"), ("sub-c", "sub-C")):
        run(
            "INSERT INTO subscription_credentials "
            "(id, name, encrypted_credentials, owner_id, created_at, updated_at) "
            "VALUES (:sid, :name, 'enc', 1, :now, :now)",
            sid=sid, name=name, now=now,
        )
    run(
        "INSERT INTO agent_ownership "
        "(agent_name, owner_id, subscription_id, use_platform_api_key, created_at) "
        "VALUES ('agent-x', 1, 'sub-a', 0, :now)",
        now=now,
    )

    monkeypatch.delitem(sys.modules, "db.subscriptions", raising=False)

    yield db_backend


@pytest.fixture
def sub_ops(tmp_db):
    from db.subscriptions import SubscriptionOperations

    return SubscriptionOperations(encryption_service=MagicMock())


def _event(db_path, subscription_id, *, minutes_ago=30, failure_kind="rate_limit",
           agent="agent-x"):
    occurred = _iso(datetime.now(timezone.utc) - timedelta(minutes=minutes_ago))
    run(
        "INSERT INTO subscription_rate_limit_events "
        "(id, agent_name, subscription_id, error_message, failure_kind, occurred_at) "
        "VALUES (:id, :agent, :sid, '', :kind, :at)",
        id=uuid.uuid4().hex, agent=agent, sid=subscription_id, kind=failure_kind, at=occurred,
    )


# =============================================================================
# 1. The display predicate: rate_limit only
# =============================================================================

class TestDisplayPredicate:
    def test_rate_limit_event_reports_limited(self, sub_ops, tmp_db):
        _event(tmp_db, "sub-a", failure_kind="rate_limit")
        assert sub_ops.is_subscription_rate_limited("sub-a") is True

    def test_auth_event_alone_does_not_report_limited(self, sub_ops, tmp_db):
        """The bug. A rejected token is a credential problem — claiming a limit
        sends the operator to wait out a window that was never full."""
        _event(tmp_db, "sub-a", failure_kind="auth")
        assert sub_ops.is_subscription_rate_limited("sub-a") is False

    def test_mixed_kinds_report_limited(self, sub_ops, tmp_db):
        """One real 429 is enough — auth events beside it neither add to nor
        cancel that."""
        _event(tmp_db, "sub-a", failure_kind="auth")
        _event(tmp_db, "sub-a", failure_kind="rate_limit")
        assert sub_ops.is_subscription_rate_limited("sub-a") is True

    def test_null_kind_alone_does_not_report_limited(self, sub_ops, tmp_db):
        """Pre-#471 rows are genuinely unknown. `IN (...)` never matches NULL,
        and that is the documented direction: unknown is not promoted to 429,
        matching the frontend's refusal to fold `unknown` into `rate_limit`."""
        _event(tmp_db, "sub-a", failure_kind=None)
        assert sub_ops.is_subscription_rate_limited("sub-a") is False

    def test_window_is_still_two_hours(self, sub_ops, tmp_db):
        """Narrowing by kind must not have moved the window."""
        _event(tmp_db, "sub-a", failure_kind="rate_limit", minutes_ago=125)
        assert sub_ops.is_subscription_rate_limited("sub-a") is False
        _event(tmp_db, "sub-a", failure_kind="rate_limit", minutes_ago=115)
        assert sub_ops.is_subscription_rate_limited("sub-a") is True

    def test_scoped_to_the_subscription(self, sub_ops, tmp_db):
        _event(tmp_db, "sub-b", failure_kind="rate_limit")
        assert sub_ops.is_subscription_rate_limited("sub-a") is False
        assert sub_ops.is_subscription_rate_limited("sub-b") is True

    def test_usage_row_reflects_the_narrowed_predicate(self, sub_ops, tmp_db):
        """`get_subscription_usage.rate_limited_now` is a display field and
        rides the same predicate — the tile reads it through `decorate_usage`."""
        _event(tmp_db, "sub-a", failure_kind="auth")
        usage = sub_ops.get_subscription_usage("sub-a")
        assert usage.rate_limited_now is False
        # ...but the failure is still VISIBLE, not silently dropped.
        assert usage.failure_events_24h == 1
        assert usage.failure_events_by_kind == {"auth": 1}


# =============================================================================
# 2. The candidate-skip predicate: kind-blind (the regression guard)
# =============================================================================

class TestCandidateSkipPredicate:
    @pytest.mark.parametrize("kind", ["rate_limit", "auth", None])
    def test_counts_every_kind(self, sub_ops, tmp_db, kind):
        _event(tmp_db, "sub-a", failure_kind=kind)
        assert sub_ops.has_recent_subscription_failures("sub-a") is True

    def test_clean_subscription_is_not_flagged(self, sub_ops, tmp_db):
        assert sub_ops.has_recent_subscription_failures("sub-a") is False

    def test_default_window_matches_the_display_predicate(self, sub_ops, tmp_db):
        _event(tmp_db, "sub-a", failure_kind="auth", minutes_ago=125)
        assert sub_ops.has_recent_subscription_failures("sub-a") is False

    def test_window_is_overridable(self, sub_ops, tmp_db):
        _event(tmp_db, "sub-a", failure_kind="auth", minutes_ago=125)
        assert sub_ops.has_recent_subscription_failures("sub-a", hours=24) is True

    def test_auto_switch_skips_an_auth_failing_candidate(self, sub_ops, tmp_db):
        """THE regression this split exists for.

        sub-b just had its token rejected; sub-c is clean. Auto-switch must pick
        sub-c. Had candidate selection inherited the narrowed display predicate,
        sub-b would look viable and every agent would be switched onto a
        subscription that cannot authenticate — an outage dressed as a remedy.
        """
        _event(tmp_db, "sub-b", failure_kind="auth")
        candidates = sub_ops.list_viable_alternative_subscriptions("sub-a")
        assert [s.id for s in candidates] == ["sub-c"]

    def test_auto_switch_returns_none_when_every_candidate_failed(self, sub_ops, tmp_db):
        _event(tmp_db, "sub-b", failure_kind="auth")
        _event(tmp_db, "sub-c", failure_kind="rate_limit")
        assert sub_ops.list_viable_alternative_subscriptions("sub-a") == []


# =============================================================================
# 3. The two predicates disagree — on purpose
# =============================================================================

def test_the_split_is_observable(sub_ops, tmp_db):
    """A single assertion that would fail if the two were ever re-merged."""
    _event(tmp_db, "sub-a", failure_kind="auth")
    assert sub_ops.is_subscription_rate_limited("sub-a") is False
    assert sub_ops.has_recent_subscription_failures("sub-a") is True


# =============================================================================
# 4. Fleet batch counts carry the kind split
# =============================================================================

class TestBatchCountsByKind:
    def test_shape_matches_the_single_subscription_sibling(self, sub_ops, tmp_db):
        _event(tmp_db, "sub-a", failure_kind="rate_limit", minutes_ago=60)
        _event(tmp_db, "sub-a", failure_kind="auth", minutes_ago=90)
        _event(tmp_db, "sub-b", failure_kind="auth", minutes_ago=90)
        by_sub = sub_ops.get_failure_event_counts_by_subscription(hours=24)
        assert by_sub["sub-a"] == {"total": 2, "by_kind": {"rate_limit": 1, "auth": 1}}
        assert by_sub["sub-b"] == {"total": 1, "by_kind": {"auth": 1}}
        # A subscription with no events is absent, not zero-filled — the caller
        # already treats a missing key as zero.
        assert "sub-c" not in by_sub

    def test_null_kind_buckets_as_unknown(self, sub_ops, tmp_db):
        _event(tmp_db, "sub-a", failure_kind=None, minutes_ago=60)
        by_sub = sub_ops.get_failure_event_counts_by_subscription(hours=24)
        assert by_sub["sub-a"]["by_kind"] == {"unknown": 1}
        assert by_sub["sub-a"]["total"] == 1

    def test_window_is_honored(self, sub_ops, tmp_db):
        _event(tmp_db, "sub-a", failure_kind="auth", minutes_ago=23 * 60)
        _event(tmp_db, "sub-a", failure_kind="auth", minutes_ago=25 * 60)
        by_sub = sub_ops.get_failure_event_counts_by_subscription(hours=24)
        assert by_sub["sub-a"]["total"] == 1
