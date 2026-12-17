"""abilityai/trinity#5111 — an owner's stop raises no "crashed" and no
"heartbeat lost" alert.

Since #4891 a deliberately stopped agent reads `stopped` in health, while two
alerts still called the same stop a crash and a loss. Both are asked here
against the rows they write (`agent_notifications`, the real schema): the
health check (`perform_health_check`) and the heartbeat watch
(`process_watch_tick` + `_emit_heartbeat_alert`). Doubles: the Docker client,
Redis, and the two HTTP health layers. The stop itself is the stop route's own
helper (`docker_utils.container_stop`).
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import docker
import pytest
from sqlalchemy import text

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.append(str(_REPO))

from db_harness import db_backend  # noqa: E402,F401

import services.docker_service as docker_service  # noqa: E402
import services.heartbeat_service as hb  # noqa: E402
import services.monitoring_alerts as alerts  # noqa: E402
import services.monitoring_service as mon  # noqa: E402
from database import db  # noqa: E402
from db.engine import get_engine  # noqa: E402
from db_models import BusinessHealthCheck, NetworkHealthCheck, UserCreate  # noqa: E402
from services.docker_utils import container_stop  # noqa: E402

pytestmark = pytest.mark.unit

AGENT = "stop-agent"


class _Container:
    """A container as docker-py shows it. `stop` leaves what the kill after the
    grace period leaves: exited, code 137."""

    def __init__(self, name):
        self.name = f"agent-{name}"
        self.id = f"id-{name}"
        self.labels = {"trinity.platform": "agent"}
        self.status = "running"
        self.attrs = {
            "State": {"ExitCode": 0, "OOMKilled": False, "Error": ""},
            "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}},
            "RestartCount": 0,
        }
        self.started(hours=5)

    def started(self, **ago):
        at = datetime.now(timezone.utc) - timedelta(**ago)
        # Docker writes nanoseconds.
        self.attrs["State"]["StartedAt"] = at.strftime("%Y-%m-%dT%H:%M:%S.%f") + "123Z"

    def ended(self, code, *, oom=False, error=""):
        self.status = "exited"
        self.attrs["State"].update(ExitCode=code, OOMKilled=oom, Error=error)

    def stop(self, timeout=10):
        self.ended(137)

    def start(self):
        self.status = "running"
        self.attrs["State"].update(ExitCode=0, OOMKilled=False, Error="")
        self.started(seconds=1)

    def stats(self, stream=False):
        raise RuntimeError("no stats in this double")


class _Docker:
    def __init__(self):
        self.all = {}
        self.gets = 0
        self.down = False
        self.containers = self

    def get(self, name):
        self.gets += 1
        if self.down:
            raise RuntimeError("docker unreachable")
        if name not in self.all:
            raise docker.errors.NotFound(name)
        return self.all[name]

    def list(self, all=True, filters=None):  # noqa: A002 - docker-py's name
        return list(self.all.values())


class _Redis:
    def __init__(self):
        self.data = {}

    def setex(self, key, _ttl, value):
        self.data[key] = value

    def set(self, key, value, nx=False):
        if not (nx and key in self.data):
            self.data[key] = value

    def get(self, key):
        return self.data.get(key)

    def incr(self, key):
        self.data[key] = int(self.data.get(key, 0)) + 1
        return self.data[key]

    def expire(self, _key, _ttl):
        return True

    def delete(self, *keys):
        for key in keys:
            self.data.pop(key, None)

    def pipeline(self):
        outer = self

        class _Pipe:
            keys = []

            def __init__(self):
                self.keys = []

            def get(self, key):
                self.keys.append(key)

            def execute(self):
                return [outer.data.get(k) for k in self.keys]

        return _Pipe()


class World:
    def __init__(self, container, client, redis):
        self.container, self.client, self.redis = container, client, redis

    def beat(self):
        hb.record_heartbeat(AGENT, {"active_executions": 0})

    def silent(self):
        """The 15 s TTL on the last beat has run out."""
        self.redis.delete(hb._hb_key(AGENT))

    def watch(self, ticks=1):
        for _ in range(ticks):
            for name, kind in hb.process_watch_tick():
                asyncio.run(hb._emit_heartbeat_alert(name, kind))

    def check(self):
        return asyncio.run(mon.perform_health_check(AGENT))

    def stop(self):
        asyncio.run(container_stop(self.container))
        self.silent()

    def titles(self):
        with get_engine().connect() as conn:
            rows = conn.execute(
                text("SELECT title FROM agent_notifications WHERE agent_name = :a ORDER BY created_at"),
                {"a": AGENT})
            return [row[0] for row in rows]


@pytest.fixture
def world(db_backend, monkeypatch):
    db.create_user(UserCreate(username="stop-owner", role="operator", email="stop-owner@example.com"))
    db.register_agent_owner(AGENT, "stop-owner")
    container, client, redis = _Container(AGENT), _Docker(), _Redis()
    client.all[container.name] = container
    # #4406: monitoring reads the client through get_docker_client() at use time.
    monkeypatch.setattr(docker_service, "get_docker_client", lambda: client)
    monkeypatch.setattr(hb, "_get_redis", lambda: redis)
    monkeypatch.setattr(mon, "_is_starting", lambda _name: False)
    monkeypatch.setattr(mon, "_is_circuit_dormant", lambda _name: False)
    monkeypatch.setattr(alerts, "_alert_service", None)

    async def network(name, *_a, **_kw):
        up = container.status == "running"
        return NetworkHealthCheck(agent_name=name, reachable=up, checked_at="2026-12-16T00:00:00Z",
                                  error=None if up else "refused")

    async def business(name, *_a, **_kw):
        return BusinessHealthCheck(agent_name=name, status="healthy", checked_at="2026-12-16T00:00:00Z")

    monkeypatch.setattr(mon, "check_network_health", network)
    monkeypatch.setattr(mon, "check_business_health", business)
    world = World(container, client, redis)
    world.beat()
    return world


# --- the owner's stop ---------------------------------------------------------

def test_an_owners_stop_writes_no_health_alert_row(world):
    world.check()
    world.stop()
    assert world.check().aggregate_status == "stopped"
    world.watch(60)  # five minutes of ticks
    world.check()
    assert world.titles() == []


def test_the_start_after_an_owners_stop_writes_none_either(world):
    """The last beat is gone, so a booting agent reads stale until its first
    one; and a loss nobody was told about has no recovery to announce."""
    world.stop()
    world.watch(60)
    world.container.start()
    world.watch(12)  # a minute of boot
    world.beat()
    world.watch(2)
    assert world.titles() == []


def test_a_recreate_in_progress_is_not_a_loss(world, monkeypatch):
    world.silent()
    world.container.ended(1)
    monkeypatch.setattr(mon, "_is_starting", lambda _name: True)
    world.watch(30)
    assert world.titles() == []


def test_a_container_gone_mid_recreate_is_not_a_loss(world, monkeypatch):
    world.silent()
    listed = list(world.client.all.values())
    monkeypatch.setattr(world.client, "list", lambda all=True, filters=None: listed)
    world.client.all.clear()
    monkeypatch.setattr(mon, "_is_starting", lambda _name: True)
    world.watch(3)
    assert world.titles() == []
    monkeypatch.setattr(mon, "_is_starting", lambda _name: False)
    world.watch(12)
    assert world.titles() == [f"Agent {AGENT} heartbeat lost"]


def test_a_stopped_agent_is_not_inspected_on_every_tick(world):
    world.stop()
    world.client.gets = 0
    world.watch(60)
    assert 1 <= world.client.gets <= 6


# --- a real failure still alerts -------------------------------------------------

@pytest.mark.parametrize("end, title", [
    ({"code": 1}, f"Agent {AGENT} crashed"),
    ({"code": 137, "oom": True}, f"Agent {AGENT} killed by OOM"),
    ({"code": 137, "error": "failed to start"}, f"Agent {AGENT} crashed"),
], ids=["crash", "oom", "failed start"])
def test_a_real_failure_keeps_both_alerts(world, end, title):
    world.container.ended(**end)
    world.silent()
    world.check()
    world.watch(3)
    assert title in world.titles()
    assert f"Agent {AGENT} heartbeat lost" in world.titles()


def test_a_stop_with_no_restart_policy_is_not_proof_of_an_owner(world):
    world.container.attrs["HostConfig"]["RestartPolicy"]["Name"] = "no"
    world.container.ended(137)
    world.check()
    assert f"Agent {AGENT} crashed" in world.titles()


def test_a_running_agent_that_goes_silent_is_a_loss_and_then_a_recovery(world):
    world.silent()
    world.watch(10)
    world.beat()
    world.watch(2)
    assert world.titles() == [f"Agent {AGENT} heartbeat lost", f"Agent {AGENT} heartbeat recovered"]


def test_an_agent_still_silent_long_after_its_start_is_a_loss(world):
    world.stop()
    world.watch(10)
    world.container.start()
    world.watch(12)
    assert world.titles() == []
    world.container.started(minutes=10)
    world.watch(20)
    assert world.titles() == [f"Agent {AGENT} heartbeat lost"]


def test_a_crash_loop_is_not_read_as_a_boot(world):
    """Docker's own restarts make every look a fresh start."""
    world.container.started(seconds=2)
    world.container.attrs["RestartCount"] = 2
    world.silent()
    world.watch(3)
    assert world.titles() == [f"Agent {AGENT} heartbeat lost"]


def test_a_crash_right_after_an_owners_stop_and_start_still_alerts(world):
    world.stop()
    world.watch(10)
    world.container.start()
    world.container.ended(1)
    world.watch(20)
    assert world.titles() == [f"Agent {AGENT} heartbeat lost"]


def test_docker_that_cannot_be_asked_keeps_the_alert(world):
    world.silent()
    world.client.down = True
    world.watch(3)
    assert world.titles() == [f"Agent {AGENT} heartbeat lost"]
