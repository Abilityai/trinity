"""The operator-queue sync does its database and Docker work off the event loop (#4674).

Run on a live instance, `services/loop_health.py` named
`operator_queue_service/ingest.py::_sync_agent` blocking a worker for 186 ms
and 203 ms. The cycle runs every 5 s on the leader and made five to six
database round trips per running agent directly on the loop, plus one Docker
listing and two sweeps per cycle.

These tests drive the real `_poll_cycle` and `_sync_agent` and assert the
THREAD each blocking call ran on, not that a wrapper was called, and that the
loop stayed free to run other work meanwhile. The work goes to the package's
own small executor, so a large fleet cannot take every database connection.
"""
from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import types
from unittest.mock import MagicMock

import pytest

pytest.importorskip("sqlalchemy")

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "backend"))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

import services  # noqa: E402
import services.docker_service as docker_service  # noqa: E402
import services.operator_queue_service as oqs  # noqa: E402
import services.operator_queue_threads as oq_threads  # noqa: E402

pytestmark = pytest.mark.unit

_OPEN_ROW = {
    "id": "uuid-open", "request_id": "open-1", "agent_name": "a1", "status": "pending",
    "type": "question", "title": "Still open", "question": "?", "priority": "medium",
    "sync_state": None, "sync_detail": None, "created_at": "2026-01-01T00:00:00Z",
}

_FILE = {
    "$schema": "operator-queue-v1",
    "requests": [
        {"id": "new-1", "status": "pending", "type": "question", "title": "New", "question": "?"},
        {"id": "ack-1", "status": "acknowledged"},
        {"id": "open-1", "status": "pending", "type": "question", "title": "Still open", "question": "?"},
    ],
}


class _RecordingDb:
    """Stands in for `deps.db`. Each call records its name, its thread and how
    many calls were running at once, and takes `delay` seconds like a real
    round trip."""

    ANSWERS = {
        "get_operator_queue_sync_index_for_agent":
            lambda: {"open": [dict(_OPEN_ROW)], "terminal": {}, "foreign": []},
        "count_operator_queue_pending_for_agent": lambda: 0,
        "mark_operator_queue_acknowledged": lambda: "uuid-ack",
        "create_operator_queue_item_with_outcome": lambda: ("uuid-new", True),
        "set_operator_queue_sync_state": lambda: True,
        "set_operator_queue_delivery_state": lambda: True,
        "refresh_operator_queue_last_confirmed": lambda: None,
        "get_operator_queue_responded_for_agent": lambda: [],
        "get_operator_queue_terminal_for_agent": lambda: [],
        "get_setting_value": lambda: "0",
        "mark_operator_queue_unconfirmed": lambda: 0,
        "mark_operator_queue_undelivered_for_stopped_agents": lambda: [],
        "list_operator_queue_items": lambda: [],
    }

    def __init__(self, delay: float = 0.0):
        self.delay = delay
        self.calls: list[tuple[str, int, str]] = []
        self.peak = 0
        self._running = 0
        self._lock = threading.Lock()

    def __getattr__(self, name):
        if name not in self.ANSWERS:
            raise AttributeError(name)

        def call(*_args, **_kwargs):
            thread = threading.current_thread()
            with self._lock:
                self._running += 1
                self.peak = max(self.peak, self._running)
                self.calls.append((name, thread.ident, thread.name))
            try:
                if self.delay:
                    time.sleep(self.delay)
                return self.ANSWERS[name]()
            finally:
                with self._lock:
                    self._running -= 1
        return call

    def names(self) -> set:
        return {name for name, _, _ in self.calls}


class _Client:
    def __init__(self, agent_name):
        self.agent_name = agent_name

    async def read_file(self, _path, timeout=None):
        return {"success": True, "content": json.dumps(_FILE)}


def _service(monkeypatch, db, agents=("a1",)):
    svc = oqs.OperatorQueueSyncService()
    monkeypatch.setattr(svc, "_try_acquire_leadership", lambda: True)
    monkeypatch.setattr(oqs.deps, "db", db)
    monkeypatch.setattr(oqs.deps, "AgentClient", _Client)
    monkeypatch.setattr(oqs.deps.ask_service, "expire", lambda: MagicMock(rows=[]))

    async def _audit(*_a, **_k):
        return None
    monkeypatch.setattr(oqs.deps, "_audit_sync", _audit)
    monkeypatch.setattr(oqs, "rate_limiter",
                        types.SimpleNamespace(check=lambda *_a, **_k: types.SimpleNamespace(allowed=True)))
    monkeypatch.setattr(oqs, "_websocket_manager", None)
    monkeypatch.setattr(svc, "_notice_file_channel", lambda _name: None)

    async def _sweep():
        return None
    gate = types.SimpleNamespace(sweep=_sweep)
    monkeypatch.setitem(sys.modules, "services.skill_gate_service", gate)
    monkeypatch.setattr(services, "skill_gate_service", gate, raising=False)
    resume = types.SimpleNamespace(redispatch_pending_wakes_after_boot=lambda _states: None)
    monkeypatch.setitem(sys.modules, "services.operator_resume_service", resume)
    monkeypatch.setattr(services, "operator_resume_service", resume, raising=False)

    docker = types.SimpleNamespace(thread=None)

    def states():
        docker.thread = threading.current_thread()
        return {name: "running" for name in agents}
    monkeypatch.setattr(docker_service, "agent_container_states", states)
    return svc, docker


async def _ticks_while(coro) -> int:
    """Run `coro` beside a 5 ms ticker; return how many times the ticker ran."""
    ticks = 0
    done = asyncio.Event()

    async def ticker():
        nonlocal ticks
        while not done.is_set():
            await asyncio.sleep(0.005)
            ticks += 1

    task = asyncio.create_task(ticker())
    try:
        await coro
    finally:
        done.set()
        await task
    return ticks


# What one agent's sync reads and writes for the file above: a new entry, an
# acknowledged one and an entry the platform already holds.
_SYNC_AGENT_CALLS = {
    "get_operator_queue_sync_index_for_agent",
    "count_operator_queue_pending_for_agent",
    "get_setting_value",
    "mark_operator_queue_acknowledged",
    "create_operator_queue_item_with_outcome",
    "set_operator_queue_sync_state",
    "refresh_operator_queue_last_confirmed",
    "get_operator_queue_responded_for_agent",
    "get_operator_queue_terminal_for_agent",
}


def test_one_agents_sync_makes_no_database_call_on_the_loop(monkeypatch):
    db = _RecordingDb()
    svc, _ = _service(monkeypatch, db)

    async def scenario():
        await svc._sync_agent("a1")
        return threading.get_ident()

    loop_thread = asyncio.run(scenario())
    assert _SYNC_AGENT_CALLS <= db.names(), sorted(_SYNC_AGENT_CALLS - db.names())
    on_loop = sorted({name for name, ident, _ in db.calls if ident == loop_thread})
    assert on_loop == [], f"ran on the event loop: {on_loop}"


def test_the_cycle_reads_docker_and_sweeps_off_the_loop(monkeypatch):
    db = _RecordingDb()
    svc, docker = _service(monkeypatch, db)

    async def scenario():
        await svc._poll_cycle()
        return threading.get_ident()

    loop_thread = asyncio.run(scenario())
    assert docker.thread is not None and docker.thread.ident != loop_thread
    assert docker.thread.name.startswith("docker-")
    assert {"mark_operator_queue_unconfirmed",
            "mark_operator_queue_undelivered_for_stopped_agents"} <= db.names()
    on_loop = sorted({name for name, ident, _ in db.calls if ident == loop_thread})
    assert on_loop == [], f"ran on the event loop: {on_loop}"


def test_the_loop_runs_other_work_during_a_slow_cycle(monkeypatch):
    # 8 agents, 20 ms per round trip: on the loop this was over a second in
    # which nothing else ran.
    db = _RecordingDb(delay=0.02)
    agents = tuple(f"a{i}" for i in range(8))
    svc, _ = _service(monkeypatch, db, agents=agents)

    async def scenario():
        started = time.monotonic()
        ticks = await _ticks_while(svc._poll_cycle())
        return ticks, time.monotonic() - started

    ticks, elapsed = asyncio.run(scenario())
    # A free loop ticks every 5 ms; a quarter of that still tells it from a
    # blocked one, which ticks a handful of times at most.
    assert ticks >= (elapsed / 0.005) / 4, f"{ticks} ticks in {elapsed:.2f} s"


def test_the_sync_never_holds_more_than_its_own_few_threads(monkeypatch):
    # Every running agent syncs at once. Unbounded, a fleet of 24 would ask for
    # 24 database connections together; the cap keeps the poller to its own.
    db = _RecordingDb(delay=0.01)
    agents = tuple(f"a{i}" for i in range(24))
    svc, _ = _service(monkeypatch, db, agents=agents)

    asyncio.run(svc._poll_cycle())

    assert 1 < db.peak <= oq_threads.SYNC_THREADS, db.peak
    assert {name for _, _, name in db.calls} <= {
        name for _, _, name in db.calls if name.startswith("oq-sync")
    }, "a database call ran outside the sync's own executor"


def test_a_state_write_that_raises_is_still_contained(monkeypatch):
    """Off the loop, the error still reaches the same `except`: one row's
    failed write is logged and the sync carries on."""
    db = _RecordingDb()
    svc, _ = _service(monkeypatch, db)

    def boom(*_a, **_k):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(db, "set_operator_queue_sync_state", boom, raising=False)

    async def scenario():
        changed = await svc._apply_sync_state("a1", dict(_OPEN_ROW), "confirmed", None, "now")
        delivered = await svc._apply_delivery_state(
            "a1", {"id": "uuid-open", "status": "responded"}, "delivered", None, "now")
        return changed, delivered

    changed, delivered = asyncio.run(scenario())
    assert changed is False and delivered is True
    assert "set_operator_queue_delivery_state" in db.names()
