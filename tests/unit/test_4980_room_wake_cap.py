"""The room wake cap refuses a wake past the limit (#4980).

`shared_sessions.service._apply_wake_cap` read the limiter's answer as a
boolean: `ok = rate_limiter.check(...)`, then `if ok:`. `check` returns a
`RateLimitResult`, an object, which is always truthy, so the cap never refused
anything. Every other caller reads `.allowed`.

The tests that covered the cap replaced `check` with a function returning
`True` or `False`, a shape the real limiter never returns, so they passed.
These run the REAL limiter (its in-process window, as when Redis is away) and
the real result type.
"""
from __future__ import annotations

import os
import sys

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "backend"))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

pytest.importorskip("sqlalchemy")

from services import rate_limiter  # noqa: E402
from shared_sessions import service  # noqa: E402

pytestmark = pytest.mark.unit

LIMIT = service.ROOM_WAKE_LIMIT_PER_PARTICIPANT


@pytest.fixture
def room(monkeypatch):
    """The real limiter on its in-process window, and the room's system lines."""
    monkeypatch.setattr(rate_limiter, "_get_redis", lambda: None)
    rate_limiter.clear_inprocess()
    lines = []
    monkeypatch.setattr(service, "_post_system", lambda room_id, text: lines.append((room_id, text)))
    yield lines
    rate_limiter.clear_inprocess()


def _names(n: int, prefix: str = "agent") -> list[str]:
    return [f"{prefix}-{i}" for i in range(n)]


def test_the_wake_past_the_limit_is_refused(room):
    targets = _names(LIMIT + 1)

    allowed = service._apply_wake_cap("room-1", "user", "alice", targets)

    assert allowed == targets[:LIMIT]
    assert len(room) == 1
    assert "wake limit" in room[0][1] and "1 mention(s) did not wake anyone" in room[0][1]


def test_the_limit_holds_across_messages(room):
    """The cap is the sender's budget in the room over the window, not per message."""
    first = service._apply_wake_cap("room-1", "user", "alice", _names(LIMIT - 1))
    second = service._apply_wake_cap("room-1", "user", "alice", ["x", "y", "z"])

    assert len(first) == LIMIT - 1 and room[:0] == []
    assert second == ["x"], "one wake was left; the next two are over the limit"
    assert "2 mention(s) did not wake anyone" in room[-1][1]


def test_a_spent_sender_does_not_spend_anyone_elses_budget(room):
    assert service._apply_wake_cap("room-1", "user", "alice", _names(LIMIT + 5))[LIMIT:] == []

    # Another person in the same room, the same person in another room, and an
    # agent of the same name all keep their own budget.
    assert service._apply_wake_cap("room-1", "user", "bob", ["a"]) == ["a"]
    assert service._apply_wake_cap("room-2", "user", "alice", ["a"]) == ["a"]
    assert service._apply_wake_cap("room-1", "agent", "alice", ["a"]) == ["a"]


def test_under_the_limit_nothing_is_refused_and_nothing_is_said(room):
    targets = _names(LIMIT)
    assert service._apply_wake_cap("room-1", "user", "alice", targets) == targets
    assert room == []


def test_an_agents_own_return_is_declined_once_its_budget_is_spent(room):
    """The ask-return path asks about the agent itself and reads an empty list
    as "decline": `if not _apply_wake_cap(room, "agent", name, [name])`."""
    for _ in range(LIMIT):
        assert service._apply_wake_cap("room-1", "agent", "helper", ["helper"]) == ["helper"]
    assert service._apply_wake_cap("room-1", "agent", "helper", ["helper"]) == []


def test_a_refusal_is_read_from_the_result_not_from_its_truthiness(room, monkeypatch):
    """The defect by itself: a refusing result is still a truthy object."""
    refused = rate_limiter.RateLimitResult(allowed=False, remaining=0, retry_after=60, limit=LIMIT)
    assert bool(refused) is True
    monkeypatch.setattr(rate_limiter, "check", lambda *a, **k: refused)

    assert service._apply_wake_cap("room-1", "user", "alice", ["a", "b"]) == []


def test_a_limiter_that_raises_still_allows_the_wake(room, monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("redis down")
    monkeypatch.setattr(rate_limiter, "check", _boom)

    assert service._apply_wake_cap("room-1", "user", "alice", ["a", "b"]) == ["a", "b"]
    assert room == []
