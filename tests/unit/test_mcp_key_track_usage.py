"""
Unit tests for the `track_usage` flag on db.mcp_keys.validate_mcp_api_key
(RELIABILITY-004 / #307, decision D3).

The agent heartbeat endpoint validates the agent's MCP key on every 5s beat.
Bumping `usage_count` on each heartbeat would amplify the counter into
meaninglessness and write to the database ~12x/min/agent. The fix parameterizes the
existing validator with `track_usage` (default True) so the heartbeat path can
opt out without forking the resolver.

R1 (mandatory regression): existing callers — which pass no flag — must still
bump `usage_count`. R2-style: `track_usage=False` leaves it untouched.

Runs on a fresh test database (`db_backend`) with one agent-scoped key.
"""

from __future__ import annotations

import hashlib

import pytest

from db_harness import db_backend, run, scalar, seed_user  # noqa: F401

pytestmark = pytest.mark.unit

_TEST_KEY = "trinity_mcp_unit_test_key_value"


@pytest.fixture
def mcp_ops(db_backend):  # noqa: F811
    """One user and one agent-scoped key. Returns the McpKeyOperations."""
    from db.mcp_keys import McpKeyOperations

    seed_user(1, "alice")
    run(
        "INSERT INTO mcp_api_keys "
        "(id, name, description, key_prefix, key_hash, created_at, "
        " usage_count, is_active, user_id, agent_name, scope) "
        "VALUES ('k1', 'agent-key', NULL, 'trinity_mcp_', :h, '2026-01-01T00:00:00Z', "
        " 0, 1, 1, 'my-agent', 'agent')",
        h=hashlib.sha256(_TEST_KEY.encode()).hexdigest(),
    )
    # validate_mcp_api_key does not touch user_ops; pass a placeholder.
    return McpKeyOperations(user_ops=None)


def _usage_count() -> int:
    return scalar("SELECT usage_count FROM mcp_api_keys WHERE id = 'k1'")


def test_validate_default_bumps_usage_count(mcp_ops):
    """R1 regression: the default (no flag) path still increments usage_count."""
    ops = mcp_ops
    assert _usage_count() == 0

    res = ops.validate_mcp_api_key(_TEST_KEY)

    assert res is not None
    assert res["scope"] == "agent"
    assert res["agent_name"] == "my-agent"
    assert _usage_count() == 1


def test_validate_track_usage_false_does_not_bump(mcp_ops):
    """track_usage=False resolves the key but leaves usage_count untouched."""
    ops = mcp_ops
    assert _usage_count() == 0

    res = ops.validate_mcp_api_key(_TEST_KEY, track_usage=False)

    assert res is not None
    assert res["scope"] == "agent"
    assert res["agent_name"] == "my-agent"
    # Heartbeat amplification guard: counter must not move.
    assert _usage_count() == 0


def test_validate_track_usage_false_repeated_calls_stay_zero(mcp_ops):
    """Simulate a minute of heartbeats: usage_count never moves."""
    ops = mcp_ops
    for _ in range(12):
        ops.validate_mcp_api_key(_TEST_KEY, track_usage=False)
    assert _usage_count() == 0


def test_validate_invalid_key_returns_none(mcp_ops):
    ops = mcp_ops
    assert ops.validate_mcp_api_key("nope", track_usage=False) is None
