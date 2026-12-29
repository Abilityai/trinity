"""Agent health history covers the window it was asked for (#4686).

`GET /api/monitoring/agents/{name}/history` accepted `hours` up to 168 but
returned at most the newest 1000 rows: at the 30 s default cadence that is
about 8 hours, and nothing in the body said the rest was cut. The 24 h uptime
and latency figures read the same capped list, so an agent down for most of a
day could report 100%.

These tests seed the real schema (`db_harness.db_backend`: SQLite always,
PostgreSQL when `TEST_POSTGRES_URL` is set) and pin `now` wherever the window
edge matters. The db-level tests carry `requires_postgres` so CI's PostgreSQL
tier runs the new SQL there too.
"""

from __future__ import annotations

import importlib
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import insert

from db_harness import db_backend  # noqa: F401

pytestmark = pytest.mark.unit

INTERVAL = timedelta(seconds=30)  # MonitoringConfig's default cadence
# Deliberately not on an hour boundary: the first and last buckets are partial.
NOW = datetime(2026, 11, 20, 12, 17, 30, 250000, tzinfo=timezone.utc)
WINDOW_START = NOW - timedelta(hours=168)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _hour(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


def _insert(rows):
    from db.engine import get_engine
    from db.tables import agent_health_checks

    full = []
    for i, r in enumerate(rows):
        full.append({
            "id": r.get("id", f"hc_{r['agent_name']}_{r['check_type']}_{i}_{r['checked_at']}"),
            "agent_name": r["agent_name"],
            "check_type": r["check_type"],
            "status": r.get("status", "healthy"),
            "reachable": r.get("reachable"),
            "latency_ms": r.get("latency_ms"),
            "checked_at": r["checked_at"],
            "created_at": r["checked_at"],
        })
    with get_engine().begin() as conn:
        conn.execute(insert(agent_health_checks), full)


def _net(agent, at, *, reachable=1, latency=10.0):
    return {"agent_name": agent, "check_type": "network", "checked_at": _iso(at),
            "reachable": reachable, "latency_ms": latency}


@pytest.fixture
def mon(db_backend):  # noqa: F811
    from db.monitoring import MonitoringOperations

    return MonitoringOperations()


# ---------------------------------------------------------------------------
# The hourly aggregate
# ---------------------------------------------------------------------------

@pytest.mark.requires_postgres
def test_a_week_of_checks_is_bucketed_over_the_whole_window(mon):
    outage = _hour(NOW) - timedelta(hours=100)
    rows = []
    # Every 30 s from NOW back to exactly WINDOW_START, plus some older rows.
    for i in range(0, 20161 + 40):
        at = NOW - i * INTERVAL
        down = outage <= at < outage + timedelta(hours=1)
        rows.append(_net("a1", at, reachable=0 if down else 1,
                         latency=None if down else (10.0 if i % 2 == 0 else 12.5)))
    _insert(rows)

    body = mon.get_agent_reachability_buckets("a1", 168, now=NOW)

    buckets = body["buckets"]
    assert len(buckets) == 169
    assert body["bucket_seconds"] == 3600
    assert body["window_start"] == _iso(WINDOW_START)
    assert body["window_end"] == _iso(NOW)
    assert buckets[0]["bucket_start"] == _iso(_hour(WINDOW_START))
    assert buckets[-1]["bucket_start"] == _iso(_hour(NOW))
    # Every row inside [WINDOW_START, NOW] counts — far more than the old 1000.
    assert body["checks"] == 20161
    assert sum(b["checks"] for b in buckets) == 20161

    # An independent oracle: group the seeded rows in Python.
    expected = defaultdict(lambda: [0, 0, 0])
    for i in range(0, 20161):
        at = NOW - i * INTERVAL
        e = expected[_iso(_hour(at))]
        down = outage <= at < outage + timedelta(hours=1)
        e[0] += 1
        e[1] += 0 if down else 1
        e[2] += 0 if down else 1
    for b in buckets:
        assert [b["checks"], b["reachable"], b["latency_samples"]] == expected[b["bucket_start"]], b

    by_start = {b["bucket_start"]: b for b in buckets}
    down = by_start[_iso(outage)]
    assert (down["checks"], down["reachable"], down["latency_samples"]) == (120, 0, 0)
    assert down["avg_latency_ms"] is None
    full = by_start[_iso(outage - timedelta(hours=1))]
    assert (full["checks"], full["reachable"], full["latency_samples"]) == (120, 120, 120)
    assert full["avg_latency_ms"] == pytest.approx(11.25)


@pytest.mark.requires_postgres
def test_checks_from_only_the_last_30_hours_leave_the_older_buckets_empty(mon):
    start = _hour(NOW) - timedelta(hours=29)
    rows = []
    at = start
    while at <= NOW:
        rows.append(_net("a2", at))
        # Rows that must not leak in: another agent, and a2's other check types.
        rows.append(_net("other", at))
        rows.append({"agent_name": "a2", "check_type": "aggregate", "checked_at": _iso(at), "status": "healthy"})
        rows.append({"agent_name": "a2", "check_type": "docker", "checked_at": _iso(at), "status": "healthy"})
        at += INTERVAL
    _insert(rows)
    seeded = sum(1 for r in rows if r["agent_name"] == "a2" and r["check_type"] == "network")

    body = mon.get_agent_reachability_buckets("a2", 168, now=NOW)

    buckets = body["buckets"]
    assert len(buckets) == 169
    assert [b["checks"] for b in buckets[:139]] == [0] * 139
    assert all(b["checks"] > 0 for b in buckets[139:])
    assert len(buckets[139:]) == 30
    assert body["checks"] == seeded
    assert all(b["avg_latency_ms"] is None for b in buckets[:139])


@pytest.mark.requires_postgres
def test_an_agent_with_no_checks_gets_every_hour_empty(mon):
    body = mon.get_agent_reachability_buckets("nobody", 168, now=NOW)

    assert len(body["buckets"]) == 169
    assert body["checks"] == 0
    assert all(b == {"bucket_start": b["bucket_start"], "checks": 0, "reachable": 0,
                     "latency_samples": 0, "avg_latency_ms": None} for b in body["buckets"])


@pytest.mark.requires_postgres
def test_window_edges_unmeasured_rows_and_weighted_latency(mon):
    us = timedelta(microseconds=1)
    lat_hour = _hour(NOW) - timedelta(hours=50)
    _insert([
        _net("a4", WINDOW_START),            # exactly the start: in
        _net("a4", WINDOW_START - us),       # 1 µs before: out
        _net("a4", NOW),                     # exactly the end: in
        _net("a4", NOW + us),                # 1 µs after (written after `now`): out
        # One hour with unequal latency samples, a NULL and a measured 0.0.
        _net("a4", lat_hour + timedelta(minutes=1), reachable=1, latency=10.0),
        _net("a4", lat_hour + timedelta(minutes=2), reachable=1, latency=12.5),
        _net("a4", lat_hour + timedelta(minutes=3), reachable=0, latency=None),
        _net("a4", lat_hour + timedelta(minutes=4), reachable=1, latency=0.0),
        # Did not measure reachability: not a check of it.
        _net("a4", lat_hour + timedelta(minutes=5), reachable=None, latency=None),
    ])

    body = mon.get_agent_reachability_buckets("a4", 168, now=NOW)
    buckets = body["buckets"]

    assert (buckets[0]["checks"], buckets[0]["reachable"]) == (1, 1)
    assert (buckets[-1]["checks"], buckets[-1]["reachable"]) == (1, 1)
    hour = {b["bucket_start"]: b for b in buckets}[_iso(lat_hour)]
    assert (hour["checks"], hour["reachable"], hour["latency_samples"]) == (4, 3, 3)
    assert hour["avg_latency_ms"] == pytest.approx(7.5)
    assert body["checks"] == 6


@pytest.mark.requires_postgres
def test_the_window_is_hours_back_from_now(mon):
    _insert([_net("a5", NOW - timedelta(hours=23)), _net("a5", NOW - timedelta(hours=25))])

    body = mon.get_agent_reachability_buckets("a5", 24, now=NOW)

    assert len(body["buckets"]) == 25
    assert body["window_start"] == _iso(NOW - timedelta(hours=24))
    assert body["checks"] == 1


@pytest.mark.requires_postgres
def test_a_now_exactly_on_the_hour_keeps_its_last_bucket(mon):
    on_the_hour = datetime(2026, 11, 20, 12, 0, 0, tzinfo=timezone.utc)
    _insert([_net("a6", on_the_hour), _net("a6", on_the_hour - timedelta(hours=24))])

    body = mon.get_agent_reachability_buckets("a6", 24, now=on_the_hour)

    # Both edges are whole hours: still hours + 1 buckets, the last one zero-width
    # but holding the check written at exactly `now`.
    assert len(body["buckets"]) == 25
    assert body["buckets"][0]["bucket_start"] == _iso(on_the_hour - timedelta(hours=24))
    assert body["buckets"][-1]["bucket_start"] == _iso(on_the_hour)
    assert (body["buckets"][0]["checks"], body["buckets"][-1]["checks"]) == (1, 1)
    assert body["checks"] == 2


# ---------------------------------------------------------------------------
# The routes, over HTTP
# ---------------------------------------------------------------------------

@pytest.fixture
def client(db_backend, monkeypatch):  # noqa: F811
    from database import db as database

    routes = importlib.import_module("routers.monitoring")
    monkeypatch.setattr(routes, "db", database)
    app = FastAPI()
    app.include_router(routes.router)
    # The dependency the router itself was built with (another test may have
    # re-imported `dependencies`, which would make a fresh import a different key).
    gate = routes.AuthorizedAgentByName.__metadata__[0].dependency
    app.dependency_overrides[gate] = lambda: "a1"
    return TestClient(app)


@pytest.mark.requires_postgres
def test_the_buckets_route_serves_a_week(client):
    now = datetime.now(timezone.utc)
    _insert([_net("a1", now - timedelta(hours=h, minutes=1)) for h in range(0, 167)])

    r = client.get("/api/monitoring/agents/a1/history/buckets", params={"hours": 168})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["agent_name"] == "a1"
    assert body["check_type"] == "network"
    assert body["hours"] == 168
    assert body["bucket_seconds"] == 3600
    assert len(body["buckets"]) == 169
    assert body["checks"] == 167
    assert client.get("/api/monitoring/agents/a1/history/buckets", params={"hours": 169}).status_code == 422
    assert client.get("/api/monitoring/agents/a1/history/buckets", params={"hours": 0}).status_code == 422


@pytest.mark.requires_postgres
def test_the_row_read_says_when_it_was_cut(client):
    from db_harness import run

    now = datetime.now(timezone.utc)
    _insert([_net("a1", now - timedelta(seconds=10 * i + 5)) for i in range(1001)])
    params = {"check_type": "network", "hours": 168, "limit": 1000}

    body = client.get("/api/monitoring/agents/a1/history", params=params).json()
    assert body["has_more"] is True
    assert body["count"] == 1000
    assert body["covered_since"] == min(c["checked_at"] for c in body["checks"])
    assert body["covered_since"] == body["checks"][-1]["checked_at"]

    oldest = _iso(now - timedelta(seconds=10 * 1000 + 5))
    run("DELETE FROM agent_health_checks WHERE checked_at = :t", t=oldest)
    body = client.get("/api/monitoring/agents/a1/history", params=params).json()
    assert body["count"] == 1000
    assert body["has_more"] is False

    run("DELETE FROM agent_health_checks")
    body = client.get("/api/monitoring/agents/a1/history", params=params).json()
    assert (body["count"], body["has_more"], body["covered_since"]) == (0, False, None)


# ---------------------------------------------------------------------------
# The 24 h figures read the whole window
# ---------------------------------------------------------------------------

def _day_of_rows(agent, check_type, extra=(), **fields_for_age):
    """2820 rows at 30 s, aged 5 s .. 23.5 h — inside the 24 h window with margin.

    `extra` is `(age_hours, fields)` pairs seeded beside them.
    """
    now = datetime.now(timezone.utc)
    rows = [{"agent_name": agent, "check_type": check_type,
             "checked_at": _iso(now - timedelta(hours=age, seconds=7)), **fields}
            for age, fields in extra]
    for i in range(2820):
        age = i * 30 + 5
        recent = age <= 9 * 3600
        row = {"agent_name": agent, "check_type": check_type,
               "checked_at": _iso(now - timedelta(seconds=age))}
        row.update({k: v[0] if recent else v[1] for k, v in fields_for_age.items()})
        rows.append(row)
    _insert(rows)
    return sum(1 for i in range(2820) if i * 30 + 5 <= 9 * 3600)


@pytest.mark.requires_postgres
def test_uptime_counts_every_check_in_the_24h_window(mon):
    # One degraded check inside the window counts as up; one unhealthy check
    # 30 h old is outside it and must not count at all.
    recent = _day_of_rows("u1", "aggregate", status=("healthy", "unhealthy"),
                          extra=[(1, {"status": "degraded"}), (30, {"status": "unhealthy"})])
    assert recent == 1080

    figures = mon.get_health_window_figures("u1", 24)
    assert figures["uptime_percent"] == pytest.approx(1081 / 2821 * 100, rel=1e-9)
    assert figures["checks"] == 2821


@pytest.mark.requires_postgres
def test_average_latency_counts_every_check_in_the_24h_window(mon):
    # A 30 h old check of 1000 ms is outside the window and must not count.
    _day_of_rows("l1", "network", reachable=(1, 1), latency_ms=(10.0, 100.0),
                 extra=[(30, {"reachable": 1, "latency_ms": 1000.0})])

    figures = mon.get_health_window_figures("l1", 24)
    assert figures["avg_latency_ms"] == pytest.approx((1080 * 10.0 + 1740 * 100.0) / 2820, rel=1e-9)
    assert figures["latency_samples"] == 2820


@pytest.mark.requires_postgres
def test_the_24h_figures_keep_measured_zero_apart_from_never_measured(mon):
    now = datetime.now(timezone.utc)
    _insert([
        {"agent_name": "z", "check_type": "aggregate", "status": "unhealthy", "checked_at": _iso(now - timedelta(minutes=1))},
        {"agent_name": "z", "check_type": "network", "reachable": 0, "latency_ms": 0.0, "checked_at": _iso(now - timedelta(minutes=1))},
        {"agent_name": "n", "check_type": "network", "reachable": 0, "latency_ms": None, "checked_at": _iso(now - timedelta(minutes=1))},
    ])

    assert mon.get_health_window_figures("z", 24) == {
        "uptime_percent": 0.0, "checks": 1, "avg_latency_ms": 0.0, "latency_samples": 1}
    nothing = {"uptime_percent": None, "checks": 0, "avg_latency_ms": None, "latency_samples": 0}
    assert mon.get_health_window_figures("nobody", 24) == nothing
    assert mon.get_health_window_figures("n", 24) == nothing


@pytest.mark.requires_postgres
def test_the_counts_are_the_checks_behind_the_24h_figures(mon):
    """#4893: cut at 24 hours, not at a clock hour, and counted over the same rows as the figures.

    Each check stores an aggregate and a network row (and docker and business
    rows, which no figure reads). The check 24 h 1 min old is in neither figure
    and neither count; the failed one has no latency to average.
    """
    now = datetime.now(timezone.utc)
    rows = []
    for age, status, latency in (
        (timedelta(hours=24, minutes=1), "unhealthy", 900.0),
        (timedelta(hours=23, minutes=59), "healthy", 10.0),
        (timedelta(hours=5), "unhealthy", None),
        (timedelta(minutes=1), "degraded", 30.0),
    ):
        at = _iso(now - age)
        for check_type in ("docker", "network", "business", "aggregate"):
            rows.append({"agent_name": "c", "check_type": check_type, "status": status, "checked_at": at,
                         "reachable": latency is not None, "latency_ms": latency})
    rows.append({"agent_name": "other", "check_type": "aggregate", "checked_at": _iso(now)})
    _insert(rows)

    figures = mon.get_health_window_figures("c", 24)

    assert (figures["checks"], figures["latency_samples"]) == (3, 2)
    assert figures["uptime_percent"] == pytest.approx(200 / 3)
    assert figures["avg_latency_ms"] == pytest.approx(20.0)
