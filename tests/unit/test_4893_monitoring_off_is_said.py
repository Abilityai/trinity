"""Monitoring off is said, a manual check keeps its result, every worker follows the saved setting (#4893).

On an updated instance every agent read `unknown` with "No health check data",
nothing said monitoring was off or where to turn it on, and a manual check read
`unknown` again 90 s later because a reading expired whatever the monitoring
state. Underneath: "is monitoring on" was this worker's loop object, not the
saved setting, so a second uvicorn worker (or the boot window) said "off" while
the setting said "on", and a disable answered by the worker without the loop
was saved and ignored by the worker that had it.

Pinned here, against a real DB, with monitoring state set by writing the saved
setting (never by stubbing `is_running`):
  * off: both health reads carry one plain notice naming where monitoring is
    turned on, on every build path (normal, empty fleet, aggregation failed,
    stored row, fresh check, manual trigger), and through HTTP;
  * off: a stored reading keeps its status, leads with its age, and has no
    staleness bound; an unreadable time still fails closed;
  * on: #3950's expiry is unchanged, and the bound follows the saved interval;
  * every worker's supervisor follows the saved setting each cycle: a disable or
    an interval change answered by another worker reaches it within one cycle
    (within 60 s when the interval is longer), an enable starts it, a lost lease fails over, and a setting it cannot read
    keeps the last good one;
  * `main._schedule_watch_loops` starts the supervisor whatever the setting;
  * an upgrade keeps the saved value; a fresh install reads off and says so.

Docker, Redis and the probe itself are stubbed on the module that resolves them.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import re
import typing
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from db_harness import db_backend, run as _hrun  # noqa: F401

pytestmark = pytest.mark.unit

NOTICE = (
    "Monitoring is off (new installs start with it off), so agents are not checked"
    " on a schedule. An admin can turn it on in Operations › Health."
)
_KEY = "monitoring_config"


def _age_pattern(age_re, status):
    """#4893: the age line, with the age as a regex so a slow run (a second
    between writing the row and reading it) cannot change the verdict."""
    return re.compile(
        rf"Last checked {age_re} ago \(reported {status}\)\. "
        r"Monitoring is off, so this reading is not refreshed\.$"
    )


def _age_line(age, status):
    return (
        f"Last checked {age} ago (reported {status}). "
        "Monitoring is off, so this reading is not refreshed."
    )


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@pytest.fixture
def db(db_backend):  # noqa: F811
    from database import db as database

    return database


@pytest.fixture
def ms(db, monkeypatch):
    """The monitoring service module, reading the test DB, with this worker's
    service a fresh, never-started instance with its own config object."""
    ms = importlib.import_module("services.monitoring_service")
    monkeypatch.setattr(ms, "db", db)
    monkeypatch.setattr(
        ms, "_monitoring_service", ms.MonitoringService(ms.MonitoringConfig())
    )
    return ms


@pytest.fixture
def mon(db, ms, monkeypatch):
    mon = importlib.import_module("routers.monitoring")
    view = importlib.import_module("services.circuit_breaker_view")
    monkeypatch.setattr(mon, "db", db)
    monkeypatch.setattr(mon, "_declared_metrics_block", lambda n: None)
    monkeypatch.setattr(view, "build_circuit_breaker_block", lambda n: None)
    return mon


def _save(db, enabled, interval=30):
    db.set_setting(
        _KEY, json.dumps({"enabled": enabled, "docker_check_interval": interval})
    )


def _reading(db, name, status, *, age=timedelta(0), error=None):
    db.create_health_check(name, "aggregate", status, error_message=error)
    _hrun(
        "UPDATE agent_health_checks SET checked_at = :t WHERE agent_name = :n",
        t=_iso(datetime.now(timezone.utc) - age),
        n=name,
    )


def _fleet_world(monkeypatch, mon, names):
    docker_service = importlib.import_module("services.docker_service")
    heartbeat_service = importlib.import_module("services.heartbeat_service")
    monkeypatch.setattr(
        mon, "get_accessible_agents", lambda user: [{"name": n} for n in names]
    )
    monkeypatch.setattr(
        docker_service,
        "list_all_agents_fast",
        lambda: [SimpleNamespace(name=n) for n in names],
    )
    monkeypatch.setattr(heartbeat_service, "heartbeat_status_bulk", lambda n: {})


def _fleet(monkeypatch, mon, names):
    _fleet_world(monkeypatch, mon, names)
    return asyncio.run(mon.get_fleet_status(current_user=SimpleNamespace(role="user")))


def _by_name(body):
    return {a.name: a for a in body.agents}


def _fresh_detail(name):
    from db_models import AgentHealthDetail

    return AgentHealthDetail(
        agent_name=name,
        aggregate_status="healthy",
        last_check_at=_iso(datetime.now(timezone.utc)),
    )


def _stub_fresh_check(monkeypatch, mon):
    calls = []

    async def perform_health_check(name, config, store_results=True):
        calls.append(name)
        return _fresh_detail(name)

    monkeypatch.setattr(mon, "perform_health_check", perform_health_check)
    agent_client = importlib.import_module("services.agent_client")
    monkeypatch.setattr(agent_client, "reset_circuit", lambda n: None)
    return calls


# ── T1: off is said on every fleet build path ──────────────────────────────


def test_fleet_off_says_so_and_names_where_it_is_turned_on(db, mon, monkeypatch):
    body = _fleet(monkeypatch, mon, ["agent-a", "agent-b"])

    assert body.enabled is False
    assert body.monitoring_notice == NOTICE
    # The agents are still listed and counted as unknown, and the buckets total.
    assert body.summary.unknown == 2 and body.summary.total_agents == 2


def test_fleet_off_says_so_on_an_empty_fleet(db, mon, monkeypatch):
    body = _fleet(monkeypatch, mon, [])

    assert body.enabled is False
    assert body.monitoring_notice == NOTICE


def test_fleet_off_says_so_when_aggregation_failed(db, mon, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("aggregate read failed")

    monkeypatch.setattr(db, "get_all_latest_health_checks", boom)
    body = _fleet(monkeypatch, mon, ["agent-a"])

    assert body.agents[0].issues == ["Health aggregation failed"]
    assert body.enabled is False
    assert body.monitoring_notice == NOTICE


# ── T2: "on" is the saved setting, not this worker's loop ──────────────────


def test_saved_on_reads_on_on_a_worker_whose_loop_never_started(
    db, ms, mon, monkeypatch
):
    _save(db, True)
    assert ms.get_monitoring_service().is_running is False

    body = _fleet(monkeypatch, mon, ["agent-a"])

    assert body.enabled is True
    assert body.monitoring_notice is None


# ── T3: the agent route and the manual trigger carry the same answer ───────


def test_agent_route_off_carries_the_notice_on_both_build_paths(db, mon, monkeypatch):
    calls = _stub_fresh_check(monkeypatch, mon)
    _reading(db, "stored", "healthy", age=timedelta(seconds=20))

    stored = asyncio.run(mon.get_agent_health("stored"))
    fresh = asyncio.run(mon.get_agent_health("never-checked"))

    assert calls == ["never-checked"]  # only the row-less agent took the fresh path
    for detail in (stored, fresh):
        assert detail.monitoring_enabled is False
        assert detail.monitoring_notice == NOTICE
        assert detail.stale_after_seconds is None


def test_agent_route_on_says_on_with_no_notice(db, mon, monkeypatch):
    _save(db, True)
    _stub_fresh_check(monkeypatch, mon)
    _reading(db, "stored", "healthy", age=timedelta(seconds=20))

    for detail in (
        asyncio.run(mon.get_agent_health("stored")),
        asyncio.run(mon.get_agent_health("never-checked")),
    ):
        assert detail.monitoring_enabled is True
        assert detail.monitoring_notice is None
        assert detail.stale_after_seconds == 90


def test_manual_trigger_carries_the_monitoring_state(db, mon, monkeypatch):
    _stub_fresh_check(monkeypatch, mon)
    user = SimpleNamespace(role="user")

    off = asyncio.run(mon.trigger_health_check("agent-a", current_user=user))
    assert (off.monitoring_enabled, off.monitoring_notice) == (False, NOTICE)

    _save(db, True)
    on = asyncio.run(mon.trigger_health_check("agent-a", current_user=user))
    assert (on.monitoring_enabled, on.monitoring_notice) == (True, None)


def test_the_new_fields_survive_http_serialization(db, mon, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    _fleet_world(monkeypatch, mon, ["agent-a"])
    _reading(db, "agent-a", "healthy", age=timedelta(seconds=101))
    app = FastAPI()
    app.include_router(mon.router)
    agent_dep = typing.get_args(mon.AuthorizedAgentByName)[1].dependency
    app.dependency_overrides[mon.get_current_user] = lambda: SimpleNamespace(
        role="user"
    )
    app.dependency_overrides[agent_dep] = lambda: "agent-a"
    client = TestClient(app)

    fleet = client.get("/api/monitoring/status").json()
    agent = client.get("/api/monitoring/agents/agent-a").json()

    assert fleet["monitoring_notice"] == NOTICE and fleet["enabled"] is False
    assert agent["monitoring_notice"] == NOTICE and agent["monitoring_enabled"] is False
    assert agent["aggregate_status"] == "healthy"
    # The reading's age is a note, not an issue (it survives response_model too).
    assert _age_pattern(r"1\d\ds", "healthy").match(fleet["agents"][0]["reading_note"])
    assert _age_pattern(r"1\d\ds", "healthy").match(agent["reading_note"])
    assert fleet["agents"][0]["issues"] == [] and agent["issues"] == []


def test_the_agent_route_says_how_many_checks_its_24h_figures_are_from(db, mon):
    """The Overview's "N checks in the last 24h" reads these two counts."""
    for name, age, latency in (
        ("out", timedelta(hours=24, minutes=1), 900.0),
        ("in", timedelta(hours=23, minutes=59), 10.0),
        ("failed", timedelta(hours=1), None),
    ):
        db.create_health_check(name, "network", "healthy", network_metrics={
            "reachable": latency is not None, "latency_ms": latency})
        _reading(db, name, "unhealthy" if latency is None else "healthy", age=age)
    _hrun("UPDATE agent_health_checks SET agent_name = 'agent-a'")

    detail = asyncio.run(mon.get_agent_health("agent-a"))

    assert (detail.checks_24h, detail.latency_samples_24h) == (2, 1)
    assert (detail.uptime_percent_24h, detail.avg_latency_24h_ms) == (50.0, 10.0)


# ── T4: off, a reading keeps its status and leads with its age ─────────────


def test_off_a_101s_manual_check_keeps_its_status(db, mon, monkeypatch):
    _reading(db, "agent-a", "healthy", age=timedelta(seconds=101))
    age = _age_pattern(r"1\d\ds", "healthy")  # 101 s, give or take a slow run

    detail = asyncio.run(mon.get_agent_health("agent-a"))
    assert detail.aggregate_status == "healthy"
    assert age.match(detail.reading_note)
    assert detail.issues == []  # information, not an issue (#4893)
    assert detail.stale_after_seconds is None

    body = _fleet(monkeypatch, mon, ["agent-a"])
    agent = _by_name(body)["agent-a"]
    assert agent.status == "healthy"
    assert age.match(agent.reading_note)
    assert agent.issues == []
    assert body.summary.healthy == 1 and body.summary.unknown == 0
    assert body.stale_after_seconds is None


def test_off_a_six_day_old_reading_keeps_its_status_behind_its_age(
    db, mon, monkeypatch
):
    _reading(
        db,
        "agent-a",
        "unhealthy",
        age=timedelta(days=6, minutes=5),
        error="unreachable",
    )

    agent = _by_name(_fleet(monkeypatch, mon, ["agent-a"]))["agent-a"]

    assert agent.status == "unhealthy"
    assert agent.reading_note == _age_line("6d", "unhealthy")
    assert agent.issues == ["unreachable"]  # the check's own findings stay issues


def test_off_an_unreadable_time_still_fails_closed(mon):
    status, issue, note = mon._judge_reading(
        "healthy",
        "not-a-time",
        stale_after=90,
        monitoring_enabled=False,
        now=datetime.now(timezone.utc),
    )
    assert status == "unknown"
    assert issue == "Last health check time unreadable — not a current reading"
    assert note is None


def test_on_a_current_reading_carries_no_note(db, mon, monkeypatch):
    _save(db, True)
    _reading(db, "agent-a", "healthy", age=timedelta(seconds=10))

    detail = asyncio.run(mon.get_agent_health("agent-a"))
    agent = _by_name(_fleet(monkeypatch, mon, ["agent-a"]))["agent-a"]

    assert detail.reading_note is None and agent.reading_note is None


# ── T5: on, #3950's expiry is unchanged and never says "off" ───────────────


def test_on_a_101s_reading_expires_without_an_off_suffix(db, mon, monkeypatch):
    _save(db, True)
    _reading(db, "agent-a", "healthy", age=timedelta(seconds=101))

    detail = asyncio.run(mon.get_agent_health("agent-a"))

    assert detail.aggregate_status == "unknown"
    # 101 s, give or take a slow run; never with an "off" suffix.
    assert re.fullmatch(
        r"Last health check 1\d\ds ago \(reported healthy\) — not a current reading",
        detail.issues[0],
    )
    assert detail.monitoring_notice is None
    assert detail.reading_note is None


# ── T6: the bound follows the saved interval ───────────────────────────────


def test_the_bound_follows_the_saved_interval_not_this_workers_config(
    db, ms, mon, monkeypatch
):
    _save(db, True, interval=600)
    assert ms.get_monitoring_service().config.docker_check_interval == 30
    _reading(db, "agent-a", "healthy", age=timedelta(minutes=10))

    body = _fleet(monkeypatch, mon, ["agent-a"])

    assert body.stale_after_seconds == 1800
    assert _by_name(body)["agent-a"].status == "healthy"


# ── T7-T10: every worker's supervisor follows the saved setting ────────────


class _Redis:
    """The leader lease's subset of Redis, shared by the simulated workers."""

    def __init__(self):
        self.store, self.ttls = {}, []

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        self.ttls.append(ex)
        return True

    def get(self, key):
        return self.store.get(key)

    def expire(self, key, ttl):
        self.ttls.append(ttl)
        return key in self.store

    def delete(self, key):
        return 1 if self.store.pop(key, None) is not None else 0


class _Steps:
    """Holds one supervisor between cycles: each `step()` lets exactly one more
    cycle run. The supervisor's own wait still ends on its wake."""

    def __init__(self):
        self.go, self.parked, self.slept = asyncio.Event(), asyncio.Event(), []

    async def park(self, seconds):
        self.slept.append(seconds)
        self.parked.set()
        await self.go.wait()
        self.go.clear()

    async def first(self):
        await asyncio.wait_for(self.parked.wait(), 5)

    async def step(self):
        self.parked.clear()
        self.go.set()
        await asyncio.wait_for(self.parked.wait(), 5)


class _World:
    """Two (or more) simulated uvicorn workers in one process."""

    def __init__(self, ms, monkeypatch):
        self.ms, self.monkeypatch = ms, monkeypatch
        self.redis = _Redis()
        self.probes = []  # (task, config) per probe
        self._steps = {}
        real_sleep = asyncio.sleep

        def sleep(seconds, *a, **k):
            steps = self._steps.get(asyncio.current_task())
            return steps.park(seconds) if steps else real_sleep(seconds, *a, **k)

        class _Asyncio:
            def __getattr__(self, name):
                return getattr(asyncio, name)

        proxy = _Asyncio()
        proxy.sleep = sleep
        monkeypatch.setattr(ms, "asyncio", proxy)
        monkeypatch.setattr(ms, "get_breaker_redis", lambda: self.redis)

        async def probe(names, config, store_results=True):
            self.probes.append((asyncio.current_task(), config))
            from db_models import FleetHealthStatus, FleetHealthSummary

            return FleetHealthStatus(summary=FleetHealthSummary(), agents=[])

        monkeypatch.setattr(ms, "perform_fleet_health_check", probe)
        docker_service = importlib.import_module("services.docker_service")
        monkeypatch.setattr(
            docker_service,
            "list_all_agents_fast",
            lambda: [SimpleNamespace(name="agent-a", status="running")],
        )
        self.services = []

    async def worker(self):
        svc = self.ms.MonitoringService(self.ms.MonitoringConfig())
        steps = _Steps()
        await svc.start()
        self._steps[svc._task] = steps
        self.services.append(svc)
        await steps.first()
        return svc, steps

    def answered_by(self, svc):
        self.monkeypatch.setattr(self.ms, "_monitoring_service", svc)

    def probes_by(self, svc):
        return [c for t, c in self.probes if t is svc._task]

    async def close(self):
        for svc in self.services:
            await svc.stop()


def _run(scenario, ms, monkeypatch):
    async def go():
        world = _World(ms, monkeypatch)
        try:
            await scenario(world)
        finally:
            await world.close()

    asyncio.run(go())


def test_a_disable_answered_by_another_worker_stops_the_prober(
    db, ms, mon, monkeypatch
):
    _save(db, True)

    async def scenario(w):
        a, a_steps = await w.worker()
        b, _ = await w.worker()
        assert len(w.probes_by(a)) == 1  # A leads and probes

        w.answered_by(b)
        await mon.disable_monitoring(current_user=SimpleNamespace(role="admin"))
        await a_steps.step()

        assert len(w.probes_by(a)) == 1, "A kept probing after a disable answered by B"
        assert a.is_running is True  # the supervisor is still alive
        assert ms._LEADER_KEY not in w.redis.store  # and gave the lease back
        assert w.probes_by(b) == []

    _run(scenario, ms, monkeypatch)


def test_a_config_change_answered_by_another_worker_reaches_the_prober(
    db, ms, mon, monkeypatch
):
    _save(db, True)

    async def scenario(w):
        a, a_steps = await w.worker()
        b, _ = await w.worker()
        assert w.probes_by(a)[-1].docker_check_interval == 30

        w.answered_by(b)
        await mon.update_monitoring_config(
            ms.MonitoringConfig(docker_check_interval=600),
            current_user=SimpleNamespace(role="admin"),
        )
        await a_steps.step()

        probed_with = w.probes_by(a)[-1]
        assert probed_with.docker_check_interval == 600
        assert probed_with.enabled is True  # an omitted `enabled` kept the saved ON
        assert w.redis.ttls[-1] == 1800  # that cycle's lease used the same snapshot
        assert sum(await _slept_until_next_probe(w, a, a_steps)) == 600  # and its wait

    _run(scenario, ms, monkeypatch)


async def _slept_until_next_probe(w, svc, steps, limit=200):
    """Step `svc` until it probes again; the seconds it slept on the way."""
    start, probes = len(steps.slept) - 1, len(w.probes_by(svc))
    for _ in range(limit):
        if len(w.probes_by(svc)) > probes:
            return steps.slept[start:-1]
        await steps.step()
    raise AssertionError("the worker never probed again")


def test_a_long_interval_still_probes_once_per_interval(db, ms, monkeypatch):
    """A long wait is taken in slices so the saved setting can be re-read during
    it; the slices add up to the interval, and nothing extra is probed."""
    _save(db, True, interval=600)

    async def scenario(w):
        a, a_steps = await w.worker()
        assert len(w.probes_by(a)) == 1
        slept = await _slept_until_next_probe(w, a, a_steps)
        assert sum(slept) == 600
        assert max(slept) <= 60
        assert len(w.probes_by(a)) == 2

    _run(scenario, ms, monkeypatch)


def test_a_disable_answered_by_another_worker_ends_the_probers_long_wait(
    db, ms, mon, monkeypatch
):
    """With a one-hour interval, a disable answered by another worker reaches the
    prober within one recheck, not at the end of its hour."""
    _save(db, True, interval=3600)

    async def scenario(w):
        a, a_steps = await w.worker()
        b, _ = await w.worker()
        assert len(w.probes_by(a)) == 1
        in_wait = len(a_steps.slept) - 1  # the sleep A is parked in

        w.answered_by(b)
        await mon.disable_monitoring(current_user=SimpleNamespace(role="admin"))
        await a_steps.step()

        assert a_steps.slept[in_wait] <= 60, "A slept out its whole hour"
        assert a.is_probing is False
        assert ms._LEADER_KEY not in w.redis.store
        assert len(w.probes_by(a)) == 1

    _run(scenario, ms, monkeypatch)


def test_a_shorter_interval_answered_by_another_worker_ends_the_probers_long_wait(
    db, ms, mon, monkeypatch
):
    """3600 s to 30 s, saved by a non-leader: the leader probes on the new
    interval within one recheck instead of sleeping out the old hour."""
    _save(db, True, interval=3600)

    async def scenario(w):
        a, a_steps = await w.worker()
        b, _ = await w.worker()
        assert len(w.probes_by(a)) == 1

        w.answered_by(b)
        await mon.update_monitoring_config(
            ms.MonitoringConfig(docker_check_interval=30),
            current_user=SimpleNamespace(role="admin"),
        )
        slept = await _slept_until_next_probe(w, a, a_steps)

        assert sum(slept) <= 60, f"A slept {sum(slept)} s on the old interval"
        assert w.probes_by(a)[-1].docker_check_interval == 30

    _run(scenario, ms, monkeypatch)


def test_an_enable_answered_by_another_worker_starts_monitoring_and_fails_over(
    db, ms, mon, monkeypatch
):
    async def scenario(w):
        a, a_steps = await w.worker()
        b, b_steps = await w.worker()
        assert w.probes == [], "a worker probed while the saved setting is off"

        w.answered_by(b)
        await mon.enable_monitoring(current_user=SimpleNamespace(role="admin"))
        await a_steps.step()
        await asyncio.sleep(0)

        assert a.config.enabled is True  # A follows the saved setting
        assert len(w.probes) >= 1  # and the lease holder probes
        holder = w.redis.get(ms._LEADER_KEY)

        # The lease holder's worker goes away; the other one takes over.
        dead, survivor, survivor_steps = (
            (b, a, a_steps) if holder == b._worker_id else (a, b, b_steps)
        )
        await dead.stop()
        before = len(w.probes_by(survivor))
        await survivor_steps.step()

        assert len(w.probes_by(survivor)) == before + 1
        assert survivor.is_probing is True

    _run(scenario, ms, monkeypatch)


def test_the_answering_worker_acts_at_once(db, ms, mon, monkeypatch):
    """The local wake: the worker that saved the change does not wait out its
    interval (30 s here) to act on it."""

    async def scenario(w):
        a = w.ms.MonitoringService(w.ms.MonitoringConfig())
        await a.start()
        w.services.append(a)
        await asyncio.sleep(0.05)
        assert w.probes == []

        w.answered_by(a)
        await mon.enable_monitoring(current_user=SimpleNamespace(role="admin"))
        for _ in range(100):
            if w.probes_by(a):
                break
            await asyncio.sleep(0.01)
        assert len(w.probes_by(a)) == 1

    _run(scenario, ms, monkeypatch)


def test_an_enable_starts_a_supervisor_that_is_not_running(db, ms, mon, monkeypatch):
    """The boot window (or a boot whose start failed): the answering worker has
    no supervisor yet, and the enable starts one rather than only waking it."""

    async def scenario(w):
        a = w.ms.MonitoringService(w.ms.MonitoringConfig())
        w.services.append(a)
        w.answered_by(a)
        assert a.is_running is False

        await mon.enable_monitoring(current_user=SimpleNamespace(role="admin"))
        for _ in range(100):
            if w.probes_by(a):
                break
            await asyncio.sleep(0.01)

        assert a.is_running is True
        assert len(w.probes_by(a)) == 1

    _run(scenario, ms, monkeypatch)


def test_an_unreadable_setting_keeps_the_last_good_one(db, ms, monkeypatch, caplog):
    _save(db, True)
    real_get = db.get_setting
    failing = {"n": 0}

    def get_setting(key):
        if key == _KEY and failing["n"] > 0:
            failing["n"] -= 1
            raise RuntimeError("database is locked")
        return real_get(key)

    monkeypatch.setattr(db, "get_setting", get_setting)

    async def scenario(w):
        a, a_steps = await w.worker()
        assert len(w.probes_by(a)) == 1

        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=ms.__name__):
            failing["n"] = 3
            for _ in range(3):
                await a_steps.step()
            assert len(w.probes_by(a)) == 4, "monitoring stopped on a read failure"
            warnings = [
                r
                for r in caplog.records
                if r.levelno == logging.WARNING
                and "saved monitoring setting" in r.getMessage()
            ]
            assert len(warnings) == 1  # one per failure streak

            await a_steps.step()  # recovered
            assert len(w.probes_by(a)) == 5

        # A corrupt saved blob reads as the default, OFF, as at boot.
        db.set_setting(_KEY, "{not json")
        await a_steps.step()
        assert len(w.probes_by(a)) == 5
        assert a.is_probing is False

    _run(scenario, ms, monkeypatch)


# ── T11: production wiring — the lifespan starts the supervisor ────────────


def _boot(ms, monkeypatch, *, first_read_raises=False):
    """Run the real `_schedule_watch_loops` with its stagger sleeps cut short and
    its sibling loops stubbed; report what the monitoring supervisor did."""
    import main
    from services import fleet_image_service, heartbeat_service, loop_health

    monkeypatch.setattr(loop_health, "start", lambda: None)
    monkeypatch.setattr(heartbeat_service, "schedule_heartbeat_watch", lambda: None)
    monkeypatch.setattr(
        fleet_image_service.fleet_image_check_service, "start", lambda: None
    )
    monkeypatch.setattr(ms, "get_breaker_redis", lambda: None)
    probes = []

    async def probe(names, config, store_results=True):
        probes.append(config)
        from db_models import FleetHealthStatus, FleetHealthSummary

        return FleetHealthStatus(summary=FleetHealthSummary(), agents=[])

    monkeypatch.setattr(ms, "perform_fleet_health_check", probe)
    docker_service = importlib.import_module("services.docker_service")
    monkeypatch.setattr(
        docker_service,
        "list_all_agents_fast",
        lambda: [SimpleNamespace(name="agent-a", status="running")],
    )
    reads = {"n": 0}
    real_read = ms.db.get_setting

    def get_setting(key):
        if key == _KEY:
            reads["n"] += 1
            if first_read_raises and reads["n"] == 1:
                raise RuntimeError("database is starting")
        return real_read(key)

    monkeypatch.setattr(ms.db, "get_setting", get_setting)
    real_sleep = asyncio.sleep

    async def fast_sleep(seconds, *a, **k):
        await real_sleep(0.005)

    async def go():
        monkeypatch.setattr(asyncio, "sleep", fast_sleep)
        try:
            await main._schedule_watch_loops()
            for _ in range(400):
                if probes or (not first_read_raises and reads["n"] >= 2):
                    break
                await real_sleep(0.005)
            service = ms.get_monitoring_service()
            return service.is_running, list(probes), reads["n"]
        finally:
            monkeypatch.setattr(asyncio, "sleep", real_sleep)
            await ms.get_monitoring_service().stop()

    return asyncio.run(go())


def test_boot_starts_the_supervisor_and_it_probes_when_saved_on(db, ms, monkeypatch):
    _save(db, True)
    running, probes, _ = _boot(ms, monkeypatch)
    assert running is True and len(probes) >= 1


def test_boot_starts_the_supervisor_when_saved_off_and_it_does_not_probe(
    db, ms, monkeypatch
):
    running, probes, reads = _boot(ms, monkeypatch)
    assert running is True, "no supervisor on a worker that booted with monitoring off"
    assert reads >= 2 and probes == []


def test_boot_with_a_failed_first_read_probes_after_recovery(db, ms, monkeypatch):
    _save(db, True)
    running, probes, reads = _boot(ms, monkeypatch, first_read_raises=True)
    assert running is True and reads >= 2 and len(probes) >= 1


# ── T12: the upgrade keeps the saved value; a fresh install reads off ──────


def test_the_boot_initialiser_keeps_a_saved_setting(
    db, db_backend, ms, monkeypatch, tmp_path  # noqa: F811
):
    old = ms.MonitoringConfig().model_dump()
    old["enabled"] = True  # pre-#1121 full shape, saved ON
    blob = json.dumps(old)
    db.set_setting(_KEY, blob)

    import database
    from db import connection

    if db_backend == "sqlite":
        path = str(tmp_path / "trinity.db")
        monkeypatch.setattr(connection, "DB_PATH", path)
        monkeypatch.setattr(database, "DB_PATH", path)
    database.init_database()

    assert db.get_setting(_KEY).value == blob
    assert ms.read_saved_config().enabled is True


def test_a_fresh_install_reads_off_and_the_notice_says_so(db, ms, mon, monkeypatch):
    assert db.get_setting(_KEY) is None
    assert ms.read_saved_config().enabled is False

    body = _fleet(monkeypatch, mon, ["agent-a"])
    assert "new installs start with it off" in body.monitoring_notice


# ── T13: a status read that cannot reach the setting still answers ─────────


def _unreadable_setting(monkeypatch, db):
    def boom(key):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(db, "get_setting", boom)


def test_a_failed_read_on_a_non_leader_answers_from_the_last_read_setting(
    db, ms, mon, monkeypatch
):
    """Monitoring is on and this worker's supervisor last read it as on, but
    another worker holds the lease. A failed read must not make this worker
    say "Monitoring is off" or keep a days-old reading's status."""
    service = ms.get_monitoring_service()
    service.config = ms.MonitoringConfig(enabled=True)
    assert service.is_probing is False  # not the lease holder
    _reading(db, "agent-a", "healthy", age=timedelta(days=6))
    _unreadable_setting(monkeypatch, db)

    body = _fleet(monkeypatch, mon, ["agent-a"])

    assert body.enabled is True
    assert body.monitoring_notice is None
    assert _by_name(body)["agent-a"].status == "unknown"  # #3950 expiry applies
    assert body.stale_after_seconds == 90


def test_a_failed_read_follows_the_last_read_setting_and_its_interval(
    db, ms, mon, monkeypatch
):
    service = ms.get_monitoring_service()
    _reading(db, "agent-a", "healthy", age=timedelta(minutes=10))
    _unreadable_setting(monkeypatch, db)

    service.config = ms.MonitoringConfig(enabled=True, docker_check_interval=600)
    on = _fleet(monkeypatch, mon, ["agent-a"])
    assert (on.enabled, on.stale_after_seconds) == (True, 1800)
    assert _by_name(on)["agent-a"].status == "healthy"

    service.config = ms.MonitoringConfig(enabled=False)
    off = _fleet(monkeypatch, mon, ["agent-a"])
    assert (off.enabled, off.monitoring_notice) == (False, NOTICE)
