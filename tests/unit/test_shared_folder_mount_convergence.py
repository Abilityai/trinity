"""A running consumer whose shared folder rested on a share that has ended is
rebuilt at its first idle moment (core-agent.md §9.3 FR-4).

The platform keeps no list of pending work: what is pending is read again from
the containers and the database on every pass of a leader-leased sweep, so it
survives a backend restart and is never dropped after a time limit. A consumer
is not rebuilt while an execution runs on it; it is rebuilt through the
ordinary start path as soon as it is idle. The full scan finds it from its
container's mounts, also when consuming has been turned off since it started.

The one reason the sweep rebuilds a running consumer: a shared-folder mount
whose share has ended (the permission is gone and the consumer's owner can no
longer open the source). Any other mount that differs from the rule waits for
the consumer's next start.

The sweep is careful with someone else's agent:
- one rebuild per pass, and only by the worker that holds the lease, which is
  confirmed again right before the rebuild;
- one worker per agent: a per-agent claim, kept alive for as long as the
  rebuild runs;
- never an agent a person is stopping, deleting or renaming: those actions
  announce themselves first and wait for a rebuild already under way;
- decided again under the claim, and the start refuses an agent that is no
  longer running instead of building or starting one;
- a rebuild is recorded only when the mount is really gone afterwards, and an
  agent is tried at most a few times;
- the database and Docker reads the pass itself makes run in threads, never
  on the event loop (#4674; the start path it calls is stubbed here), and a
  person acting while one of them runs is covered as before.

Real database through ``db_harness``; Docker, Redis (the lease scripts run as
written, ``_ent695_lua``), the start path and the audit sink are doubles.
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.unit

_TESTS = Path(__file__).resolve().parent.parent
_BACKEND = _TESTS.parent / "src" / "backend"
for _p in (_TESTS, _BACKEND, Path(__file__).resolve().parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import _ent695_lua as lua  # noqa: E402
from db_harness import db_backend  # noqa: E402,F401

SOURCE = "source-agent"
CONSUMER = "person-agent"          # owned by a person holding a share on SOURCE
SAME_OWNER = "owner-agent"         # owned by SOURCE's owner
EMAIL = "person@example.com"
IN_PATH = f"/home/developer/shared-in/{SOURCE}"
STARTED = "2026-12-15T08:00:00.123456789Z"


def _user(db, username, role="creator"):
    from db_models import UserCreate
    db.create_user(UserCreate(username=username, role=role, email=f"{username}@example.com"))


_ids = iter(range(1, 10_000))


def _box(*, rw, status="running", path=IN_PATH):
    mounts = [{"Destination": path, "Name": f"agent-{SOURCE}-shared", "RW": rw}] if path else []
    return SimpleNamespace(id=f"c{next(_ids)}", status=status,
                           attrs={"State": {"StartedAt": STARTED}, "Mounts": mounts})


class _Redis(lua.LeaseRedis):
    """One in-memory Redis for the lease, the claims, the holds, the hint set
    and the "being started" marker. Scripts run their Lua text. A key prefix in
    ``fail_on`` makes every command on matching keys raise."""

    def __init__(self):
        super().__init__()
        self.sets = {}
        self.fail_on = set()

    def _key(self, key):
        self._check()
        if any(str(key).startswith(p) for p in self.fail_on):
            raise ConnectionError("redis down")

    def set(self, key, value, nx=False, ex=None):
        self._key(key)
        return super().set(key, value, nx=nx, ex=ex)

    def get(self, key):
        self._key(key)
        return super().get(key)

    def exists(self, key):
        self._key(key)
        # A Redis set is a key while it has members (an empty set is deleted).
        return 1 if super().exists(key) or self.sets.get(key) else 0

    def expire(self, key, ttl):
        self._key(key)
        if self.sets.get(key):
            self.ttls[key] = int(ttl)
            return True
        return super().expire(key, ttl)

    def pipeline(self, transaction=True):
        return _Pipeline(self)

    def incr(self, key):
        self._key(key)
        self.store[key] = str(int(self.store.get(key, 0)) + 1)
        return int(self.store[key])

    def decr(self, key):
        self._key(key)
        self.store[key] = str(int(self.store.get(key, 0)) - 1)
        return int(self.store[key])

    def sadd(self, key, *members):
        self._key(key)
        self.sets.setdefault(key, set()).update(members)

    def smembers(self, key):
        self._key(key)
        return set(self.sets.get(key, set()))

    def srem(self, key, *members):
        self._key(key)
        self.sets.get(key, set()).difference_update(members)
        if key in self.sets and not self.sets[key]:
            del self.sets[key]
            self.ttls.pop(key, None)


class _Pipeline:
    """Queues commands and runs them on ``execute()``, like a MULTI/EXEC."""

    def __init__(self, redis):
        self.redis, self.queued = redis, []

    def __getattr__(self, name):
        def _queue(*a, **k):
            self.queued.append((name, a, k))
            return self
        return _queue

    def execute(self):
        return [getattr(self.redis, name)(*a, **k) for name, a, k in self.queued]


@pytest.fixture
def world(db_backend):
    from database import db
    for name, role in (("owner", "creator"), ("person", "creator"), ("boss", "admin")):
        _user(db, name, role)
    db.register_agent_owner(SOURCE, "owner")
    db.register_agent_owner(CONSUMER, "person")
    db.register_agent_owner(SAME_OWNER, "owner")
    assert db.share_agent(SOURCE, "owner", EMAIL)
    db.add_agent_permission(CONSUMER, SOURCE, "person")
    db.add_agent_permission(SAME_OWNER, SOURCE, "owner")
    db.upsert_shared_folder_config(SOURCE, expose_enabled=True)
    for agent in (CONSUMER, SAME_OWNER):
        db.upsert_shared_folder_config(agent, consume_enabled=True)
    return db


@pytest.fixture
def env(world, monkeypatch):
    import redis_breaker_util
    from services import agent_run_state, subscription_auto_switch
    from services import shared_folder_mount_sweep as S

    subscription_auto_switch._reset_locks_for_test()
    boxes, started, stopped, audits = {}, [], [], []
    redis = _Redis()

    async def _states():
        return {n: ("running" if b.status == "running" else "stopped") for n, b in boxes.items()}

    async def _start(name):
        started.append(name)
        # The ordinary start path rebuilds the container under the rule.
        boxes[name] = _box(rw=False, path=None)

    async def _stop(name):
        stopped.append(name)
        if name in boxes:
            boxes[name].status = "exited"

    async def _audit(**kw):
        audits.append(kw)

    real_start, real_stop = S._start, S._stop
    monkeypatch.setattr(redis_breaker_util, "get_breaker_redis", lambda: redis)
    monkeypatch.setattr(agent_run_state, "_redis", lambda: redis)
    monkeypatch.setattr(S, "_container_states", _states)
    # The list summary of the running containers, the shape Docker's
    # ``/containers/json`` answers: ``Names`` and ``Mounts``.
    monkeypatch.setattr(S, "_running_agent_summaries", lambda: [
        {"Names": [f"/agent-{n}"], "Mounts": b.attrs["Mounts"]}
        for n, b in boxes.items() if b.status == "running"])
    monkeypatch.setattr(S, "_get_container", lambda n: boxes.get(n))
    monkeypatch.setattr(S, "_reload", AsyncMock())
    monkeypatch.setattr(S, "_redis", lambda: redis)
    monkeypatch.setattr(S, "_start", _start)
    monkeypatch.setattr(S, "_stop", _stop)
    monkeypatch.setattr(S, "PERSON_POLL_SECONDS", 0.001)
    monkeypatch.setattr(S.platform_audit_service, "log", _audit)
    return SimpleNamespace(S=S, boxes=boxes, started=started, stopped=stopped, audits=audits,
                           redis=redis, sweep=S.SharedFolderMountSweep(), real_start=real_start,
                           real_stop=real_stop)


def _tick(env, now, sweep=None):
    return asyncio.run((sweep or env.sweep).tick(now=now))


def _end_share(world):
    world.unshare_agent_withdrawing_edges(SOURCE, "owner", EMAIL)


def _claim_key(name=CONSUMER):
    from services import shared_folder_mount_sweep as S
    return S.CLAIM_KEY_PREFIX + name


def _hold_key(name=CONSUMER):
    from services import shared_folder_mount_sweep as S
    return S.HOLD_KEY_PREFIX + name


def _outcomes(env):
    return [a["details"]["outcome"] for a in env.audits]


# --- a share that ends ----------------------------------------------------------

@pytest.mark.parametrize("rw", [True, False], ids=["built-before-this-change", "read-only"])
def test_a_consumer_whose_share_ended_is_rebuilt_once_idle(world, env, rw):
    env.boxes[CONSUMER] = _box(rw=rw)
    _end_share(world)
    assert _tick(env, 0.0)[CONSUMER] == "rebuilt"
    assert env.started == [CONSUMER]
    row = env.audits[-1]
    assert row["event_action"] == "shared_folder_mounts_reapplied"
    assert row["target_id"] == CONSUMER
    assert row["details"]["outcome"] == "rebuilt"
    assert row["details"]["sources"] == [SOURCE]


def test_a_busy_consumer_is_never_interrupted_and_never_given_up_on(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=False)
    _end_share(world)
    busy = {"now": True}
    monkeypatch.setattr(world, "agent_has_running_execution", lambda n: busy["now"])
    # Three days of back-to-back work, seen every few seconds and every full scan.
    now = 0.0
    while now < 3 * 24 * 3600:
        assert _tick(env, now).get(CONSUMER) == "busy"
        now += 600.0
    assert env.started == []
    # A busy agent is never claimed: the claim is only for a rebuild.
    assert not [c for c in env.redis.commands if c == ("set", _claim_key())]
    busy["now"] = False
    assert _tick(env, now)[CONSUMER] == "rebuilt"
    assert env.started == [CONSUMER]


def test_an_execution_admitted_during_the_check_is_not_interrupted(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=False)
    _end_share(world)
    # Idle at the first look and at the look under the claim; busy under the lock.
    answers = iter([False, False, True])
    monkeypatch.setattr(world, "agent_has_running_execution", lambda n: next(answers, False))
    assert _tick(env, 0.0)[CONSUMER] == "busy"
    assert env.started == []
    assert _tick(env, 5.0)[CONSUMER] == "rebuilt"


def test_a_restarted_backend_finds_a_withdrawal_it_was_never_told_about(world, env):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    # No hint, no memory: a fresh sweep in a fresh process reads it from state.
    fresh = env.S.SharedFolderMountSweep()
    assert _tick(env, 0.0, sweep=fresh)[CONSUMER] == "rebuilt"


def test_a_withdrawal_hint_is_acted_on_before_the_next_full_scan(world, env):
    _tick(env, 0.0)                                  # full scan: nothing to do
    env.boxes[CONSUMER] = _box(rw=False)
    _end_share(world)
    assert CONSUMER not in _tick(env, 5.0)           # not scanned yet, not hinted
    env.S.note_withdrawn([CONSUMER])
    assert _tick(env, 10.0)[CONSUMER] == "rebuilt"


def test_a_stopped_consumer_is_left_for_its_next_start(world, env):
    env.boxes[CONSUMER] = _box(rw=True, status="exited")
    _end_share(world)
    env.S.note_withdrawn([CONSUMER])
    assert _tick(env, 0.0)[CONSUMER] == "not_running"
    assert env.started == []


# --- every other difference waits for the next start ----------------------------

def test_a_mount_wider_than_the_rule_waits_for_the_next_start_while_the_share_holds(world, env):
    # Built before this change: read-write, though a share now gives read-only.
    # The upgrade, a daemon restart or a host restart rebuilds nothing.
    env.boxes[CONSUMER] = _box(rw=True)
    for now in (0.0, 60.0, 3600.0):
        assert _tick(env, now)[CONSUMER] == "next_start"
    assert env.started == []


def test_a_mount_with_no_authority_and_no_permission_is_rebuilt_whatever_ended_it(world, env):
    # The rule reads the state, not its history: a permission an admin granted
    # between two people's agents, removed while the consumer ran, leaves a
    # mount its owner cannot open and holds no permission for, as an ended
    # share does, and it is rebuilt the same way.
    world.unshare_agent(SOURCE, "owner", EMAIL)
    world.add_agent_permission(CONSUMER, SOURCE, "boss")
    env.boxes[CONSUMER] = _box(rw=True)
    world.remove_agent_permission(CONSUMER, SOURCE)
    assert _tick(env, 0.0)[CONSUMER] == "rebuilt"


def test_an_edge_kept_without_access_waits_for_the_next_start(world, env):
    # The edge is still there (it was not withdrawn by a share ending), and the
    # owner cannot open the source: its next start mounts nothing.
    world.unshare_agent(SOURCE, "owner", EMAIL)
    world.add_agent_permission(CONSUMER, SOURCE, "boss")
    env.boxes[CONSUMER] = _box(rw=True)
    assert _tick(env, 0.0)[CONSUMER] == "next_start"
    assert env.started == []


def test_a_share_that_holds_waits_for_the_next_start_when_the_permission_is_gone(world, env):
    # The owner still holds the share, so the rule gives this mount read-only,
    # and the permission was removed while the consumer ran. The share the
    # mount rests on has not ended: the mount is wider than the rule and
    # waits for the consumer's next start, like any other such difference.
    world.remove_agent_permission(CONSUMER, SOURCE)
    env.boxes[CONSUMER] = _box(rw=True)
    for now in (0.0, 60.0, 3600.0):
        assert _tick(env, now)[CONSUMER] == "next_start"
    assert env.started == []


# --- what the sweep leaves alone ------------------------------------------------

def test_a_consumer_holding_what_its_owner_may_hold_is_left_alone(world, env):
    env.boxes[CONSUMER] = _box(rw=False)    # a share holder, read-only
    env.boxes[SAME_OWNER] = _box(rw=True)   # the source's owner, read-write
    out = _tick(env, 0.0)
    assert out == {CONSUMER: "current", SAME_OWNER: "current"}
    assert env.started == []


def test_the_owner_removing_their_own_edge_keeps_the_next_start_rule(world, env):
    world.remove_agent_permission(SAME_OWNER, SOURCE)
    env.boxes[SAME_OWNER] = _box(rw=True)
    assert _tick(env, 0.0)[SAME_OWNER] == "current"
    assert env.started == []


def test_a_source_renamed_after_its_share_ended_is_found_under_its_new_name(world, env, monkeypatch):
    # The mount keeps the name it was built with; a rename keeps the volumes.
    env.boxes[CONSUMER] = _box(rw=True)
    busy = {"now": True}
    monkeypatch.setattr(world, "agent_has_running_execution", lambda n: busy["now"])
    _end_share(world)
    assert _tick(env, 0.0)[CONSUMER] == "busy"
    assert world.rename_agent(SOURCE, "renamed-source")
    busy["now"] = False
    assert _tick(env, 5.0)[CONSUMER] == "rebuilt"
    assert env.audits[-1]["details"]["sources"] == ["renamed-source"]


def test_a_renamed_source_whose_share_holds_is_left_for_the_next_start(world, env):
    env.boxes[CONSUMER] = _box(rw=True)
    assert world.rename_agent(SOURCE, "renamed-source")
    assert _tick(env, 0.0)[CONSUMER] == "next_start"
    assert env.started == []


def test_a_mount_of_a_renamed_then_deleted_source_is_left_as_before(world, env):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    assert world.rename_agent(SOURCE, "renamed-source")
    assert world.delete_agent_ownership("renamed-source")
    assert _tick(env, 0.0)[CONSUMER] == "current"
    assert env.started == []


def test_a_mount_of_a_deleted_source_is_left_as_before(world, env):
    env.boxes[CONSUMER] = _box(rw=True)
    world.remove_agent_permission(CONSUMER, SOURCE)
    assert world.delete_agent_ownership(SOURCE)
    assert _tick(env, 0.0)[CONSUMER] == "current"


def test_an_ephemeral_consumer_is_never_rebuilt(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    monkeypatch.setattr(world, "get_agent_ephemeral_info", lambda n: {"is_ephemeral": True})
    assert _tick(env, 0.0)[CONSUMER] == "ephemeral"
    assert env.started == []


def test_the_system_agent_is_never_rebuilt(world, env):
    world.register_agent_owner("trinity-system", "person")
    world.upsert_shared_folder_config("trinity-system", consume_enabled=True)
    _end_share(world)
    env.boxes["trinity-system"] = _box(rw=True)
    assert _tick(env, 0.0)["trinity-system"] == "system"
    assert env.started == []


def test_a_consumer_without_an_owner_is_left_for_its_next_start(world, env):
    world.upsert_shared_folder_config("ownerless-agent", consume_enabled=True)
    env.boxes["ownerless-agent"] = _box(rw=True)
    assert _tick(env, 0.0)["ownerless-agent"] == "current"
    assert env.started == []


def test_an_agent_that_mounts_nothing_is_not_scanned(world, env):
    env.boxes["plain-agent"] = _box(rw=True, path=None)   # no consume config, no mount
    assert "plain-agent" not in _tick(env, 0.0)


# --- consuming turned off on a running agent ------------------------------------

def _consuming_turned_off_while_running(world, env):
    """The owner turned Mount Shared Folders off; the running container keeps
    its mount until the next start."""
    env.boxes[CONSUMER] = _box(rw=True)
    world.upsert_shared_folder_config(CONSUMER, consume_enabled=False)


def test_an_agent_with_consuming_turned_off_that_still_mounts_is_found_by_the_scan(world, env):
    _consuming_turned_off_while_running(world, env)
    _end_share(world)
    # No hint: the full scan alone finds it from the container's mounts.
    assert _tick(env, 0.0)[CONSUMER] == "rebuilt"


def test_a_restarted_backend_finds_an_agent_with_consuming_turned_off(world, env, monkeypatch):
    _consuming_turned_off_while_running(world, env)
    busy = {"now": True}
    monkeypatch.setattr(world, "agent_has_running_execution", lambda n: busy["now"])
    _end_share(world)
    env.S.note_withdrawn([CONSUMER])
    assert _tick(env, 0.0)[CONSUMER] == "busy"        # the hint has been taken
    busy["now"] = False
    env.sweep.stop()                                  # a backend restart: no memory
    fresh = env.S.SharedFolderMountSweep()
    assert _tick(env, 0.0, sweep=fresh)[CONSUMER] == "rebuilt"


def test_consuming_turned_off_with_the_share_still_held_waits_for_the_next_start(world, env):
    _consuming_turned_off_while_running(world, env)
    assert _tick(env, 0.0)[CONSUMER] == "next_start"
    assert env.started == []


def test_the_scan_still_finds_consumers_when_docker_cannot_list_mounts(world, env, monkeypatch):
    def _cannot_list():
        raise ConnectionError("docker")
    monkeypatch.setattr(env.S, "_running_agent_summaries", _cannot_list)
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    assert _tick(env, 0.0)[CONSUMER] == "rebuilt"


def test_the_mount_listing_reads_the_docker_list_summary():
    from services import shared_folder_mount_sweep as S
    summaries = [
        {"Names": ["/agent-mounts-one"], "Mounts": [
            {"Destination": "/home/developer/workspace"},
            {"Destination": IN_PATH, "RW": False}]},
        {"Names": ["/agent-workspace-only"], "Mounts": [{"Destination": "/home/developer/workspace"}]},
        {"Names": ["/agent-exposes-only"], "Mounts": [{"Destination": "/home/developer/shared-out"}]},
        {"Names": ["/agent-no-mounts"]},
        {"Names": [], "Mounts": [{"Destination": IN_PATH}]},
    ]
    assert S._agents_mounting_shared_in(summaries) == {"mounts-one"}
    assert S._agents_mounting_shared_in([]) == set()


# --- pace: one rebuild per pass ---------------------------------------------------

def _three_consumers(world, env):
    names = [CONSUMER, "person-agent-2", "person-agent-3"]
    for name in names[1:]:
        world.register_agent_owner(name, "person")
        world.add_agent_permission(name, SOURCE, "person")
        world.upsert_shared_folder_config(name, consume_enabled=True)
    for name in names:
        env.boxes[name] = _box(rw=True)
    _end_share(world)
    return names


def test_a_pass_rebuilds_at_most_one_agent_and_the_next_pass_continues(world, env):
    names = _three_consumers(world, env)
    _tick(env, 0.0)
    assert env.started == names[:1]
    _tick(env, 5.0)
    assert env.started == names[:2]
    _tick(env, 10.0)
    assert env.started == names


# --- two workers, the lease and the per-agent claim -----------------------------

def test_a_lease_lost_before_the_rebuild_ends_the_pass(world, env, monkeypatch):
    names = _three_consumers(world, env)

    def _lease_moves(name):
        # Another worker takes the lease while this one is still deciding.
        env.redis.store[env.S.LEADER_KEY] = "another-worker"
        return False

    monkeypatch.setattr(world, "agent_has_running_execution", _lease_moves)
    # The pass ends at the first agent: the others are not even looked at.
    assert _tick(env, 0.0) == {names[0]: "lease_lost"}
    assert env.started == []


def test_two_workers_never_rebuild_the_same_agent_however_long_the_rebuild(world, env, monkeypatch):
    from services import subscription_auto_switch

    async def _own_lock(name):    # each worker has its own process-local locks
        return asyncio.Lock()

    monkeypatch.setattr(subscription_auto_switch, "agent_switch_lock", _own_lock)
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    worker_b = env.S.SharedFolderMountSweep()
    seen = []

    async def _slow_start(name):
        seen.append(("start", name))
        if len(seen) == 1:
            env.redis.store.pop(env.S.LEADER_KEY, None)   # the lease lapses mid-rebuild
            seen.append(("b", await worker_b.tick(now=0.0)))
        env.boxes[name] = _box(rw=False, path=None)

    monkeypatch.setattr(env.S, "_start", _slow_start)
    out_a = _tick(env, 0.0)
    assert [s for s in seen if s[0] == "start"] == [("start", CONSUMER)]
    assert seen[1] == ("b", {CONSUMER: "claimed"})
    assert out_a[CONSUMER] == "rebuilt"


def test_the_claim_and_the_lease_are_kept_alive_during_a_long_rebuild(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    monkeypatch.setattr(env.S, "KEEPALIVE_SECONDS", 0.001)

    async def _long_start(name):
        await asyncio.sleep(0.05)
        env.boxes[name] = _box(rw=False, path=None)

    monkeypatch.setattr(env.S, "_start", _long_start)
    assert _tick(env, 0.0)[CONSUMER] == "rebuilt"
    refreshed = [c[2] for c in env.redis.commands if c[:2] == ("script", "refresh")]
    assert _claim_key() in refreshed                     # only the keep-alive renews the claim
    assert refreshed.count(env.S.LEADER_KEY) >= 2        # the check before the rebuild, then renewals


def test_the_claim_is_released_after_a_rebuild_and_after_a_skip(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    assert _tick(env, 0.0)[CONSUMER] == "rebuilt"
    assert _claim_key() not in env.redis.store
    env.boxes[CONSUMER] = _box(rw=True)
    env.redis.store[_hold_key()] = "1"
    assert _tick(env, 60.0)[CONSUMER] == "held"
    assert _claim_key() not in env.redis.store


def test_an_agent_claimed_elsewhere_is_left_alone(world, env):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    env.redis.store[_claim_key()] = "another-worker"
    assert _tick(env, 0.0)[CONSUMER] == "claimed"
    assert env.started == []


def test_a_claim_that_cannot_be_taken_rebuilds_nothing(world, env):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    env.redis.fail_on.add(env.S.CLAIM_KEY_PREFIX)
    assert _tick(env, 0.0)[CONSUMER] == "claimed"
    assert env.started == []


def test_an_agent_being_started_is_left_alone(world, env):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    env.redis.store[f"agent_starting:{CONSUMER}"] = "1"     # a person's start in progress
    assert _tick(env, 0.0)[CONSUMER] == "starting"
    assert env.started == []


def test_without_the_lease_nothing_is_rebuilt(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    env.redis.store[env.S.LEADER_KEY] = "another-worker"
    assert _tick(env, 0.0) == {}
    monkeypatch.setattr(env.S, "_redis", lambda: None)
    assert _tick(env, 0.0) == {}

    def _down():
        raise ConnectionError("redis down")

    monkeypatch.setattr(env.S, "_redis", _down)
    assert _tick(env, 0.0) == {}
    assert env.started == []


def test_docker_unreadable_changes_nothing(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    busy = {"now": True}
    monkeypatch.setattr(world, "agent_has_running_execution", lambda n: busy["now"])
    assert _tick(env, 0.0)[CONSUMER] == "busy"            # pending from a readable scan
    busy["now"] = False
    monkeypatch.setattr(env.S, "_container_states", AsyncMock(return_value=None))
    assert _tick(env, env.S.FULL_SCAN_SECONDS) == {}
    assert env.started == []


# --- a person stopping, deleting or renaming the agent at that moment -----------

def test_an_agent_stopped_after_the_check_is_not_started_again(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)

    def _stopped_meanwhile(name):
        env.boxes[name].status = "exited"
        return False

    monkeypatch.setattr(world, "agent_has_running_execution", _stopped_meanwhile)
    assert _tick(env, 0.0)[CONSUMER] == "not_running"
    assert env.started == []


def test_an_agent_removed_after_the_check_is_not_built_again(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)

    def _removed_meanwhile(name):
        env.boxes.pop(name, None)
        return False

    monkeypatch.setattr(world, "agent_has_running_execution", _removed_meanwhile)
    assert _tick(env, 0.0)[CONSUMER] == "no_container"
    assert env.started == []


def test_an_action_a_person_has_begun_keeps_the_sweep_off(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)          # still running: a graceful stop takes time
    _end_share(world)

    def _person_begins(name):
        env.redis.sadd(_hold_key(), "a-person")
        return False

    monkeypatch.setattr(world, "agent_has_running_execution", _person_begins)
    assert _tick(env, 0.0)[CONSUMER] == "held"
    assert env.started == []


def test_a_hold_that_cannot_be_read_keeps_the_sweep_off(world, env):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    env.redis.fail_on.add(env.S.HOLD_KEY_PREFIX)
    assert _tick(env, 0.0)[CONSUMER] == "held"
    assert env.started == []


def test_a_person_arriving_during_a_rebuild_waits_for_it_then_acts(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    order = []

    async def _scenario():
        rebuilding = asyncio.Event()

        async def _start(name):
            order.append("rebuild begins")
            rebuilding.set()
            await asyncio.sleep(0.05)
            env.boxes[name] = _box(rw=False, path=None)
            order.append("rebuild ends")

        monkeypatch.setattr(env.S, "_start", _start)

        async def _person():
            await rebuilding.wait()
            async with env.S.hold_for_person_action(CONSUMER):
                order.append("person acts")

        out, _ = await asyncio.gather(env.sweep.tick(now=0.0), _person())
        return out

    # Bounded: a pass that never begins the rebuild fails here instead of
    # leaving the person waiting for it.
    out = asyncio.run(asyncio.wait_for(_scenario(), timeout=10))
    assert order == ["rebuild begins", "rebuild ends", "person acts"]
    # The person's action was announced during the rebuild, so the platform
    # leaves the agent stopped for the person to finish with.
    assert out[CONSUMER] == "left_stopped"
    assert env.stopped == [CONSUMER]
    assert _outcomes(env) == ["left_stopped"]


def _hold_unreadable_after_the_start(env, monkeypatch, reads_lost, person_went_ahead=False):
    """Redis stops answering for the hold right after the rebuilt container
    starts, and answers again after ``reads_lost`` reads (None: never). With
    ``person_went_ahead``, a person's hold was recorded during the rebuild."""
    lost = {"reads": 0}
    real_exists = env.redis.exists

    async def _start(name):
        env.started.append(name)
        env.boxes[name] = _box(rw=False, path=None)
        if person_went_ahead:
            env.redis.sadd(_hold_key(name), "a-person-who-went-ahead")
        env.redis.fail_on.add(env.S.HOLD_KEY_PREFIX)

    def _exists(key):
        if str(key).startswith(env.S.HOLD_KEY_PREFIX) and env.S.HOLD_KEY_PREFIX in env.redis.fail_on:
            lost["reads"] += 1
            if reads_lost is not None and lost["reads"] > reads_lost:
                env.redis.fail_on.discard(env.S.HOLD_KEY_PREFIX)
        return real_exists(key)

    monkeypatch.setattr(env.S, "_start", _start)
    monkeypatch.setattr(env.redis, "exists", _exists)
    monkeypatch.setattr(env.S, "HOLD_REREAD_POLL_SECONDS", 0.001)
    return lost


def test_a_redis_blip_right_after_the_rebuild_does_not_stop_a_healthy_agent(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    lost = _hold_unreadable_after_the_start(env, monkeypatch, reads_lost=2)
    assert _tick(env, 0.0)[CONSUMER] == "rebuilt"
    assert lost["reads"] == 3
    assert env.stopped == []
    assert env.boxes[CONSUMER].status == "running"
    assert _outcomes(env) == ["rebuilt"]


def test_a_hold_read_once_redis_answers_again_still_leaves_the_agent_stopped(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    _hold_unreadable_after_the_start(env, monkeypatch, reads_lost=2, person_went_ahead=True)
    assert _tick(env, 0.0)[CONSUMER] == "left_stopped"
    assert env.stopped == [CONSUMER]


def test_a_hold_that_stays_unreadable_after_the_rebuild_leaves_the_agent_stopped(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    monkeypatch.setattr(env.S, "HOLD_REREAD_SECONDS", 0.05)
    lost = _hold_unreadable_after_the_start(env, monkeypatch, reads_lost=None)
    # Bounded: a re-read that never gives up fails here instead of hanging.
    out = asyncio.run(asyncio.wait_for(env.sweep.tick(now=0.0), timeout=5))
    assert out[CONSUMER] == "left_stopped"
    assert lost["reads"] > 1
    assert env.stopped == [CONSUMER]
    assert env.audits[-1]["details"] == {"outcome": "left_stopped", "sources": [SOURCE],
                                         "hold": "unreadable"}


def test_the_hold_is_read_again_only_while_the_claim_still_stands():
    """The claim is not renewed after the start, so the time spent reading the
    hold again must end before the claim can lapse and let a second worker in."""
    from services import shared_folder_mount_sweep as S
    assert S.HOLD_REREAD_SECONDS < S.CLAIM_TTL_SECONDS - S.KEEPALIVE_SECONDS


async def _act(S, name=CONSUMER, inside=None):
    """A person's action on ``name``: the hold around ``inside``."""
    async with S.hold_for_person_action(name):
        if inside is not None:
            await inside()


def test_a_person_never_waits_longer_than_the_bound(world, env, monkeypatch):
    env.redis.store[_claim_key()] = "a-rebuild-that-never-ends"
    monkeypatch.setattr(env.S, "PERSON_WAIT_SECONDS", 0.02)
    asyncio.run(asyncio.wait_for(_act(env.S), timeout=2))
    # The rebuild was still under way when the person went ahead, so the hold
    # stays until its time limit: that rebuild must still see it and leave the
    # agent stopped.
    assert env.redis.exists(_hold_key())


def test_a_persons_hold_lasts_exactly_as_long_as_the_action(world, env):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    seen = []

    async def _while_acting():
        seen.append(bool(env.redis.exists(_hold_key())))
        seen.append((await env.sweep.tick(now=0.0))[CONSUMER])

    asyncio.run(_act(env.S, inside=_while_acting))
    assert seen == [True, "held"]
    assert not env.redis.exists(_hold_key())
    assert _tick(env, 10.0)[CONSUMER] == "rebuilt"


def test_a_hold_stays_when_it_cannot_be_told_whether_a_rebuild_is_under_way(world, env):
    env.redis.fail_on.add(env.S.CLAIM_KEY_PREFIX)
    asyncio.run(asyncio.wait_for(_act(env.S), timeout=2))
    assert env.redis.exists(_hold_key())


def test_a_persons_hold_ends_when_the_action_fails(world, env):
    async def _fails():
        raise RuntimeError("the stop failed")

    with pytest.raises(RuntimeError):
        asyncio.run(_act(env.S, inside=_fails))
    assert not env.redis.exists(_hold_key())


def test_a_hold_stays_while_another_action_on_the_agent_is_still_running(world, env):
    order = []

    async def _scenario():
        first_in, second_done = asyncio.Event(), asyncio.Event()

        async def _first():
            first_in.set()
            await second_done.wait()
            order.append(("first ends", bool(env.redis.exists(_hold_key()))))

        async def _second():
            await first_in.wait()
            await _act(env.S)
            order.append(("second ended", bool(env.redis.exists(_hold_key()))))
            second_done.set()

        await asyncio.gather(_act(env.S, inside=_first), _second())

    asyncio.run(_scenario())
    assert order == [("second ended", True), ("first ends", True)]
    assert not env.redis.exists(_hold_key())


def test_a_hold_left_by_a_request_that_never_finished_expires(world, env):
    async def _inside():
        assert env.redis.ttls[_hold_key()] == env.S.HOLD_SECONDS

    asyncio.run(_act(env.S, inside=_inside))


def test_a_share_ending_right_after_a_persons_stop_and_start_is_applied_at_once(
        world, env, monkeypatch):
    from models import User
    from routers import agents
    env.boxes[CONSUMER] = _box(rw=True)

    async def _container_stop(container, *a, **k):
        container.status = "exited"

    monkeypatch.setattr(agents, "get_agent_container", lambda n: env.boxes.get(n))
    monkeypatch.setattr(agents, "container_stop", _container_stop)
    monkeypatch.setattr(agents, "invalidate_context_stats_cache", lambda: None)
    monkeypatch.setattr(agents.platform_audit_service, "log", AsyncMock())
    monkeypatch.setattr(agents, "manager", None)
    monkeypatch.setattr(agents, "filtered_manager", None)
    u = world.get_user_by_username("person")
    person = User(id=u["id"], username="person", email=u["email"], role=u["role"])

    asyncio.run(agents.stop_agent_endpoint(CONSUMER, _stop_request(), person))
    env.boxes[CONSUMER] = _box(rw=True)          # started again, still the old mount
    _end_share(world)
    assert _tick(env, 0.0)[CONSUMER] == "rebuilt"
    assert env.started == [CONSUMER]


def test_a_person_is_not_held_up_when_redis_is_down(world, env, monkeypatch):
    def _down():
        raise ConnectionError("redis down")

    ran = []

    async def _acts():
        ran.append(CONSUMER)

    monkeypatch.setattr(env.S, "_redis", _down)
    asyncio.run(asyncio.wait_for(_act(env.S, inside=_acts), timeout=2))
    monkeypatch.setattr(env.S, "_redis", lambda: None)
    asyncio.run(asyncio.wait_for(_act(env.S, inside=_acts), timeout=2))
    assert ran == [CONSUMER, CONSUMER]


def _stop_request():
    return SimpleNamespace(client=SimpleNamespace(host="127.0.0.1"),
                           scope={"path": f"/api/agents/{CONSUMER}/stop"},
                           state=SimpleNamespace(request_id="r"))


def test_the_stop_route_waits_for_a_rebuild_and_stops_the_container_it_produced(
        world, env, monkeypatch):
    from models import User
    from routers import agents
    old, new = _box(rw=True), _box(rw=False, path=None)
    current = {"box": old}
    stopped = []

    async def _container_stop(container, *a, **k):
        stopped.append(container.id)

    monkeypatch.setattr(agents, "get_agent_container", lambda n: current["box"])
    monkeypatch.setattr(agents, "container_stop", _container_stop)
    monkeypatch.setattr(agents, "invalidate_context_stats_cache", lambda: None)
    monkeypatch.setattr(agents.platform_audit_service, "log", AsyncMock())
    monkeypatch.setattr(agents, "manager", None)
    monkeypatch.setattr(agents, "filtered_manager", None)
    u = world.get_user_by_username("person")
    person = User(id=u["id"], username="person", email=u["email"], role=u["role"])
    env.redis.store[_claim_key()] = "the-sweep"          # a rebuild is under way

    async def _scenario():
        async def _rebuild_finishes():
            await asyncio.sleep(0.05)
            current["box"] = new
            env.redis.store.pop(_claim_key(), None)

        await asyncio.gather(
            agents.stop_agent_endpoint(CONSUMER, _stop_request(), person), _rebuild_finishes())

    asyncio.run(_scenario())
    assert stopped == [new.id]
    # The rebuild ended before the stop went ahead, so the hold ends with the stop.
    assert not env.redis.exists(_hold_key())


def test_the_stop_route_ends_its_hold_when_the_stop_fails(world, env, monkeypatch):
    from fastapi import HTTPException
    from models import User
    from routers import agents

    async def _container_stop(container, *a, **k):
        raise RuntimeError("docker refused")

    monkeypatch.setattr(agents, "get_agent_container", lambda n: _box(rw=True))
    monkeypatch.setattr(agents, "container_stop", _container_stop)
    u = world.get_user_by_username("person")
    person = User(id=u["id"], username="person", email=u["email"], role=u["role"])
    with pytest.raises(HTTPException) as e:
        asyncio.run(agents.stop_agent_endpoint(CONSUMER, _stop_request(), person))
    assert e.value.status_code == 500
    assert not env.redis.exists(_hold_key())


# Each place a person stops, removes or renames an agent's container holds the
# sweep off (and waits for a rebuild already under way) from before it reads the
# container until the container is stopped or removed: both sit inside one
# `async with hold_for_person_action(...)`, which ends when the block does.
_PERSON_ACTIONS = [
    ("routers/agents.py", "stop_agent_endpoint", "get_agent_container(agent_name)",
     "container_stop(container)"),
    ("routers/agents.py", "delete_agent_endpoint", "container = get_agent_container(agent_name)",
     "container_remove(container)"),
    ("services/agent_service/rename.py", "rename_agent_now", "get_agent_container(old_name)",
     "container_stop(container)"),
    ("services/fleet_ops_service.py", "stop_fleet_impl", "get_agent_container(agent_name)",
     "container_stop(container, timeout=30)"),
    ("services/agent_service/deploy.py", "deploy_local_agent_logic",
     "get_agent_container(previous_version.name)", "container_stop(container)"),
]


def _held_blocks(text, func):
    node = next(n for n in ast.walk(ast.parse(text))
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == func)
    return node, [
        ast.get_source_segment(text, w) for w in ast.walk(node)
        if isinstance(w, ast.AsyncWith) and any(
            isinstance(i.context_expr, ast.Call)
            and getattr(i.context_expr.func, "id", getattr(i.context_expr.func, "attr", None))
            == "hold_for_person_action"
            for i in w.items)
    ]


@pytest.mark.parametrize("rel,func,read,act", _PERSON_ACTIONS,
                         ids=[f for _, f, _, _ in _PERSON_ACTIONS])
def test_every_person_stop_delete_or_rename_holds_the_sweep_off_while_it_acts(rel, func, read, act):
    text = (_BACKEND / rel).read_text()
    node, blocks = _held_blocks(text, func)
    src = ast.get_source_segment(text, node)
    assert read in src and act in src, f"{func}: anchors moved; update this census"
    assert any(read in b and act in b and b.index(read) < b.index(act) for b in blocks), (
        f"{func} reads or acts on the container outside `async with hold_for_person_action(...)`")


# --- the start the sweep uses ---------------------------------------------------

def test_the_start_seam_is_the_ordinary_start_path_for_a_running_agent_only(world, monkeypatch):
    from services import shared_folder_mount_sweep as S
    from services.agent_service import lifecycle
    calls = []

    async def _fake(name, **kw):
        calls.append((name, kw))
        return {"status": "started"}

    monkeypatch.setattr(lifecycle, "start_agent_internal", _fake)
    assert asyncio.run(S._start(CONSUMER)) is True
    assert calls == [(CONSUMER, {"only_if_running": True})]


def _start_path(monkeypatch, box):
    """`start_agent_internal` with only Docker and the container's own HTTP faked."""
    from services.agent_service import lifecycle
    lc = inspect.unwrap(lifecycle.start_agent_internal)
    seen = {"rebuilt_missing": [], "started": [], "recreated": []}

    def _patch(name, value):
        monkeypatch.setitem(lc.__globals__, name, value)

    async def _noop(*a, **k):
        return None

    async def _true(*a, **k):
        return True

    async def _ok(*a, **k):
        return {"status": "success"}

    async def _missing(name):
        seen["rebuilt_missing"].append(name)
        return _box(rw=False, path=None)

    async def _start(c):
        seen["started"].append(c.id)
        c.status = "running"

    async def _recreate(name, old, owner, **kw):
        seen["recreated"].append(name)

    _patch("get_agent_container", lambda name: box[0])
    _patch("recreate_missing_container", _missing)
    _patch("container_reload", _noop)
    _patch("container_start", _start)
    _patch("recreate_container_with_updated_config", _recreate)
    _patch("clear_agent_breakers", lambda name: None)
    for name in ("check_public_folder_mount_matches", "check_api_key_env_matches",
                 "check_github_pat_env_matches", "check_resource_limits_match",
                 "check_full_capabilities_match", "check_guardrails_env_matches",
                 "check_agent_auth_token_env_matches", "check_pull_mode_env_matches",
                 "check_agent_name_env_matches", "check_agent_mcp_key_matches"):
        _patch(name, lambda *a, **k: True)
    for name in ("check_shared_folder_mounts_match", "check_base_image_matches"):
        _patch(name, _true)
    for name in ("wait_for_agent_ready", "inject_assigned_credentials", "inject_assigned_skills",
                 "inject_read_only_hooks", "remove_read_only_hooks"):
        _patch(name, _ok)
    from services import git_service, metric_registry, skill_gate_service
    monkeypatch.setattr(git_service, "spawn_gitignore_merge_after_clone", lambda *a, **k: None)
    monkeypatch.setattr(git_service, "spawn_git_remote_token_scrub", lambda *a, **k: None)
    monkeypatch.setattr(metric_registry, "spawn_refresh_from_running_agent", lambda *a, **k: None)
    monkeypatch.setattr(skill_gate_service, "spawn_gate_marker_sync", lambda *a, **k: None)
    return seen


@pytest.mark.parametrize("state", ["removed", "stopped"])
def test_the_start_refuses_an_agent_that_is_no_longer_running(world, env, monkeypatch, state):
    from services.agent_service import lifecycle
    box = [None if state == "removed" else _box(rw=True, status="exited")]
    seen = _start_path(monkeypatch, box)
    with pytest.raises(lifecycle.AgentNotRunning):
        asyncio.run(lifecycle.start_agent_internal(CONSUMER, only_if_running=True))
    assert seen == {"rebuilt_missing": [], "started": [], "recreated": []}


def test_an_agent_deleted_during_the_rebuild_is_not_built_again(world, env, monkeypatch):
    """The sweep's own start, through the real start path: the container is
    removed (a person's delete, or anything else) after the sweep decided and
    before its start ran. Nothing is built."""
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    box = [env.boxes[CONSUMER]]
    seen = _start_path(monkeypatch, box)
    monkeypatch.setattr(env.S, "_start", env.real_start)
    # The sweep's own reads still see the container; the start path does not.
    box[0] = None
    out = _tick(env, 0.0)
    assert seen["rebuilt_missing"] == []
    assert seen["started"] == []
    assert out[CONSUMER] == "not_running"
    assert "rebuilt" not in _outcomes(env)


@pytest.mark.parametrize("volume_read", ["fails", "works"])
def test_the_start_path_agrees_that_an_ended_share_is_drift(world, env, monkeypatch, volume_read):
    """What the sweep rebuilds for, the start path also rebuilds for, even when
    Docker cannot inspect the source's volume: otherwise the rebuild would
    change nothing."""
    import docker
    from services.agent_service import helpers

    async def _vol(name):
        if volume_read == "fails":
            raise docker.errors.APIError("daemon busy")
        return object()

    monkeypatch.setattr(helpers, "volume_get", _vol)
    box = _box(rw=False)
    _end_share(world)
    beyond = helpers.shared_folder_mounts_beyond_authority(box, CONSUMER)
    assert env.S._ended_share_sources(CONSUMER, beyond) == [SOURCE]
    assert asyncio.run(helpers.check_shared_folder_mounts_match(box, CONSUMER)) is False


# --- a rebuild is recorded only when it happened, and is not repeated forever ----

def test_a_start_that_leaves_the_mount_is_not_recorded_as_a_rebuild(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)

    async def _nothing_changes(name):
        env.started.append(name)

    monkeypatch.setattr(env.S, "_start", _nothing_changes)
    assert _tick(env, 0.0)[CONSUMER] == "not_applied"
    assert "rebuilt" not in _outcomes(env)
    # Backs off like a failure, also across a full scan.
    assert CONSUMER not in _tick(env, 5.0)
    assert CONSUMER not in _tick(env, env.S.FULL_SCAN_SECONDS + 1.0)


def test_an_agent_is_tried_a_few_times_then_left_alone(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)

    async def _nothing_changes(name):
        env.started.append(name)

    monkeypatch.setattr(env.S, "_start", _nothing_changes)
    now = 0.0
    for _ in range(40):                       # many hours of passes and full scans
        _tick(env, now)
        now += env.S.FAILURE_RETRY_SECONDS / 2
    assert len(env.started) == env.S.MAX_ATTEMPTS
    assert _outcomes(env) == ["not_applied"] * (env.S.MAX_ATTEMPTS - 1) + ["gave_up"]


def test_an_agent_left_alone_is_tried_again_once_its_state_changes(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    monkeypatch.setattr(env.S, "MAX_ATTEMPTS", 1)

    async def _nothing_changes(name):
        env.started.append(name)

    monkeypatch.setattr(env.S, "_start", _nothing_changes)
    assert _tick(env, 0.0)[CONSUMER] == "gave_up"
    # Its owner restarts it by hand; later a new share ends for the same agent.
    env.boxes[CONSUMER] = _box(rw=False, path=None)
    assert _tick(env, env.S.FULL_SCAN_SECONDS)[CONSUMER] == "current"
    env.boxes[CONSUMER] = _box(rw=True)
    again = AsyncMock()
    monkeypatch.setattr(env.S, "_start", again)
    _tick(env, 2 * env.S.FULL_SCAN_SECONDS)
    again.assert_awaited_once_with(CONSUMER)


def test_a_failed_rebuild_is_retried_later_not_dropped(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    good_start = env.S._start
    monkeypatch.setattr(env.S, "_start", AsyncMock(side_effect=RuntimeError("x")))
    assert _tick(env, 0.0)[CONSUMER] == "failed"
    assert env.audits[-1]["details"]["outcome"] == "failed"
    assert CONSUMER not in _tick(env, 5.0)                       # backing off
    # The next full scan finds it again, and the backoff still holds.
    assert CONSUMER not in _tick(env, env.S.FULL_SCAN_SECONDS + 1.0)
    monkeypatch.setattr(env.S, "_start", good_start)
    assert _tick(env, env.S.FAILURE_RETRY_SECONDS + 1.0)[CONSUMER] == "rebuilt"


# --- the loop itself ------------------------------------------------------------

def test_stopping_releases_the_lease(world, env):
    sweep = env.S.SharedFolderMountSweep()

    async def _go():
        sweep.start()
        assert sweep._task is not None
        assert await sweep.tick(now=0.0) == {}
        assert env.redis.store[env.S.LEADER_KEY] == sweep._worker_id
        sweep.stop()
        await asyncio.sleep(0)

    asyncio.run(_go())
    assert env.S.LEADER_KEY not in env.redis.store


def test_stopping_does_not_release_another_workers_lease(world, env):
    sweep = env.S.SharedFolderMountSweep()
    env.redis.store[env.S.LEADER_KEY] = "another-worker"
    sweep.stop()
    assert env.redis.store[env.S.LEADER_KEY] == "another-worker"


def _calls_in(func_name):
    tree = ast.parse((_BACKEND / "main.py").read_text(encoding="utf-8"))
    phase = next(n for n in ast.walk(tree)
                 if isinstance(n, ast.AsyncFunctionDef) and n.name == func_name)
    return [ast.unparse(n.func) for n in ast.walk(phase) if isinstance(n, ast.Call)]


def test_the_backend_starts_the_sweep_with_its_watch_loops_and_stops_it_on_shutdown():
    """@source-text-pin: `main.py` is the composition root and cannot be
    imported here. Without the start call every other test in this file stays
    green while no share that ends is ever applied to a running agent."""
    assert "_sf_sweep_boot.mount_sweep.start" in _calls_in("_schedule_watch_loops")
    assert "_sf_sweep_stop.mount_sweep.stop" in _calls_in("_shutdown_loops_and_transports")


def test_the_sweep_writes_no_setting(world, env):
    env.boxes[CONSUMER] = _box(rw=True)
    _tick(env, 0.0)
    assert world.get_setting("shared_folder_mount_rule_since") is None


def test_a_hint_that_cannot_be_recorded_does_not_fail_the_request(world, env, monkeypatch):
    def _down():
        raise ConnectionError("redis down")

    monkeypatch.setattr(env.S, "_redis", _down)
    env.S.note_withdrawn([CONSUMER])          # no exception


# --- off the event loop (#4674) ---------------------------------------------------
# The loop runs in every worker. A database or Docker read made directly on the
# event loop stops that worker serving anything while it runs, so every read of
# a pass runs in a thread. These tests assert the THREAD each read ran on, as the
# #4674 suites do, through the module's own seams and the shared helper it calls
# (`shared_folder_mounts_beyond_authority`, which the static scan cannot follow).

class _Reads:
    """Records the thread each database and Docker read ran on; each read takes
    ``delay`` seconds, like a real round trip."""

    def __init__(self, delay=0.0):
        self.delay, self.calls = delay, []
        self._lock = threading.Lock()

    def record(self, name):
        with self._lock:
            self.calls.append((name, threading.get_ident()))
        if self.delay:
            time.sleep(self.delay)

    def names(self):
        return {name for name, _ in self.calls}

    def count(self, name):
        return sum(1 for n, _ in self.calls if n == name)

    def on(self, ident):
        return sorted({name for name, i in self.calls if i == ident})


class _RecordedDb:
    def __init__(self, real, reads):
        self._real, self._reads = real, reads

    def __getattr__(self, name):
        attr = getattr(self._real, name)
        if not callable(attr):
            return attr

        def call(*a, **k):
            self._reads.record(f"db.{name}")
            return attr(*a, **k)
        return call


def _record_reads(env, world, monkeypatch, delay=0.0):
    from services.agent_service import helpers
    reads = _Reads(delay)
    recorded = _RecordedDb(world, reads)
    monkeypatch.setattr(env.S, "db", recorded)
    monkeypatch.setattr(helpers, "db", recorded)

    def _get_container(name):
        reads.record("docker.get_container")
        return env.boxes.get(name)
    monkeypatch.setattr(env.S, "_get_container", _get_container)
    return reads


# Every read a pass that rebuilds makes, so the test cannot pass by skipping one.
_PASS_READS = {
    "docker.get_container",
    "db.get_shared_folder_config",          # the full scan
    "db.get_agent_ephemeral_info",
    "db.get_agent_owner",                   # shared_folder_mounts_beyond_authority
    "db.can_user_share_agent",
    "db.can_user_access_agent",
    "db.is_agent_permitted",                # _ended_share_sources
    "db.agent_has_running_execution",
}


def test_a_pass_makes_no_database_or_docker_read_on_the_event_loop(world, env, monkeypatch):
    from services import docker_utils
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    reads = _record_reads(env, world, monkeypatch)
    container_stop = AsyncMock()
    monkeypatch.setattr(docker_utils, "container_stop", container_stop)

    async def _scenario():
        out = await env.sweep.tick(now=0.0)
        await env.real_stop(CONSUMER)        # the stop a person's hold leads to
        return out, threading.get_ident()

    out, loop_thread = asyncio.run(_scenario())
    assert out[CONSUMER] == "rebuilt"
    assert _PASS_READS <= reads.names(), sorted(_PASS_READS - reads.names())
    # The first look, the look under the claim and the check under the lock.
    assert reads.count("db.agent_has_running_execution") == 3
    container_stop.assert_awaited_once_with(env.boxes[CONSUMER])
    assert reads.on(loop_thread) == [], f"ran on the event loop: {reads.on(loop_thread)}"


def test_the_loop_runs_other_work_during_a_slow_pass(world, env, monkeypatch):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    _record_reads(env, world, monkeypatch, delay=0.02)

    async def _scenario():
        ticks, done = 0, asyncio.Event()

        async def _ticker():
            nonlocal ticks
            while not done.is_set():
                await asyncio.sleep(0.005)
                ticks += 1

        task = asyncio.create_task(_ticker())
        started = time.monotonic()
        try:
            out = await env.sweep.tick(now=0.0)
        finally:
            done.set()
            await task
        return out, ticks, time.monotonic() - started

    out, ticks, elapsed = asyncio.run(_scenario())
    assert out[CONSUMER] == "rebuilt"
    # A free loop ticks every 5 ms; a quarter of that still tells it from a
    # blocked one, which ticks a handful of times at most.
    assert ticks >= (elapsed / 0.005) / 4, f"{ticks} ticks in {elapsed:.2f} s"


def test_the_module_has_no_blocking_call_in_an_async_def():
    """The repo-wide ratchet (`scripts/ci/check_sync_on_loop.py`) holds every
    file to its baseline; this file has none and stays at zero."""
    ci = str(_TESTS.parent / "scripts" / "ci")
    if ci not in sys.path:
        sys.path.insert(0, ci)
    import check_sync_on_loop as guard
    from services import shared_folder_mount_sweep as S
    assert guard.scan_source(Path(S.__file__).read_text(encoding="utf-8")) == []


# Off the loop, a person's request in the SAME worker can now begin while one of
# the sweep's reads runs in its thread. Each such moment is covered as before:
# under the claim the person waits for the rebuild, and a hold begun before the
# check after the start leaves the agent stopped for them.
_PAUSES = [
    # (where the sweep's thread pauses, which call, outcome, what the person finds)
    ("beyond", 2, "left_stopped", "exited"),   # the look again under the claim
    ("busy", 3, "left_stopped", "exited"),     # the check under the lock, just before the start
    ("beyond", 3, "rebuilt", "running"),       # the check after the start
]


@pytest.mark.parametrize("where,nth,outcome,person_finds", _PAUSES,
                         ids=["look-under-the-claim", "check-under-the-lock", "check-after-the-start"])
def test_a_person_acting_while_a_read_runs_in_its_thread_is_respected(
        world, env, monkeypatch, where, nth, outcome, person_finds):
    env.boxes[CONSUMER] = _box(rw=True)
    _end_share(world)
    paused, go_on = threading.Event(), threading.Event()
    seen = {"n": 0}

    def _pause_on_nth():
        seen["n"] += 1
        if seen["n"] == nth:
            paused.set()
            go_on.wait(timeout=1)

    if where == "busy":
        def _busy(name):
            _pause_on_nth()
            return False
        monkeypatch.setattr(world, "agent_has_running_execution", _busy)
    else:
        real_beyond = env.S.shared_folder_mounts_beyond_authority

        def _beyond(container, name):
            _pause_on_nth()
            return real_beyond(container, name)
        monkeypatch.setattr(env.S, "shared_folder_mounts_beyond_authority", _beyond)

    found = []

    async def _person():
        while not paused.is_set():
            await asyncio.sleep(0.001)

        async def _let_the_read_finish_once_held():
            while not env.redis.exists(_hold_key()):
                await asyncio.sleep(0.001)
            go_on.set()

        releaser = asyncio.create_task(_let_the_read_finish_once_held())
        async with env.S.hold_for_person_action(CONSUMER):
            found.append((env.boxes[CONSUMER].status, bool(env.redis.exists(_claim_key()))))
        go_on.set()
        releaser.cancel()

    async def _scenario():
        out, _ = await asyncio.gather(env.sweep.tick(now=0.0), _person())
        return out

    out = asyncio.run(asyncio.wait_for(_scenario(), timeout=10))
    assert out[CONSUMER] == outcome
    assert _outcomes(env) == [outcome]
    assert env.started == [CONSUMER]                  # one start, never a second
    assert env.stopped == ([CONSUMER] if outcome == "left_stopped" else [])
    # The person acted after the rebuild ended, on the container it left.
    assert found == [(person_finds, False)]
    assert not env.redis.exists(_hold_key())
