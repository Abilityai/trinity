"""Shared-folder mount sweep (core-agent.md §9.3 FR-4).

A running agent that still mounts another agent's shared folder after the
share it rested on has ended (the permission edge is gone and the agent's
owner can no longer open the source, `unshare_agent_withdrawing_edges`) is
rebuilt through the ordinary start path at its first idle moment. That is the
only reason this sweep rebuilds anything: every other difference between a
container's mounts and the rule (for example a container built before the rule
existed) waits for the agent's next start, as any other configuration change
does. The condition is read from the state, not from how it came about, so a
permission granted without a share and removed later leaves the same state and
is treated the same way. The sweep rebuilds an agent only while no execution
runs on it; execution admission does not wait for the rebuild, so an execution
admitted in the seconds the rebuild takes ends with the old container
(core-agent.md §9.3, stated limit 4).

The full scan looks at every running agent with consuming turned on, and at
every running agent whose container still mounts a shared folder with it
turned off (the setting changes the container only at its next start).

What is pending is never stored. Each pass reads it again from the containers
and the database, so it survives a backend restart and is never dropped after
a time limit.

Rebuilding someone else's running agent is done carefully:

- **One rebuild per pass** (`MAX_REBUILDS_PER_TICK`), so the fleet converges at
  a bounded pace however many agents are pending.
- **One leader.** The pass runs only in the worker holding `LEADER_KEY`, and the
  lease is confirmed again right before each rebuild; a lost lease ends the pass.
- **One worker per agent.** A per-agent claim (`CLAIM_KEY_PREFIX`) is taken
  before the rebuild and kept alive, with the lease, for as long as it runs.
- **Never against a person.** A person's stop, delete or rename holds the
  sweep off the agent for as long as it acts on the container
  (`async with hold_for_person_action(...)`), and waits for a rebuild already
  under way. The sweep leaves a held agent alone; if a hold begins during a
  rebuild, the rebuilt agent is left stopped for the person. After the start,
  a hold Redis cannot read is read again for up to `HOLD_REREAD_SECONDS`, so a
  short outage does not stop a healthy agent; only one that outlasts it leaves
  the agent stopped (audited with ``hold: unreadable``).
- **Decided again under the claim**, and the start refuses an agent that is no
  longer running instead of building or starting one (`only_if_running`).
- **Recorded only when it happened.** After the start the container is read
  again; a start that left the mount is `not_applied`, not `rebuilt`. An agent
  is tried at most `MAX_ATTEMPTS` times, then left alone until its state
  changes or the backend restarts.

The lease, the claims and the holds FAIL CLOSED: with Redis down or
unreadable no worker rebuilds anything, because a duplicated rebuild, or one
that undoes a person's stop, is worse than a delay, and the next pass reads
the same state again. A person's action never waits for the sweep when Redis is
down: it goes ahead after the client's connect attempt.

Ephemeral agents (volume-less, trinity-enterprise#69) and the system agent
(#1816) are never rebuilt here; an agent without an owner row, a stopped agent
and a mount of a source that no longer exists are left to the next start.

The pass makes its own database, Docker and Redis calls in a thread, never on
the event loop (#4674): the loop starts in every worker, and a call made on the
loop stops that worker serving anything while it runs. The rebuild itself is
the ordinary start path (`start_agent_internal`), which makes the blocking
reads any start makes. Docker reads go to the
Docker executor (`docker_utils.run_blocking`, like `_reload`); database reads
go to `asyncio.to_thread`, like the Redis calls. (The audit row is written by
`platform_audit_service.log`, which owns how it writes.) The reads are the
same reads at the same points of the pass; under the claim they sit beside
`_reload` and the Redis reads that already awaited there, so the claim, the
hold and the checks after the start cover them as before.
"""
import asyncio
import contextlib
import logging
import os
import time
import uuid
from types import SimpleNamespace
from typing import AsyncIterator, Dict, Iterable, List, Optional, Set, Tuple

from database import db
from redis_breaker_util import LEASE_REFRESH_LUA, LEASE_RELEASE_LUA, SingleFlightLock
from services.agent_service.helpers import (
    _SHARED_IN_PREFIX,
    is_system_agent_name,
    shared_folder_mounts_beyond_authority,
)
from services.platform_audit_service import AuditEventType, platform_audit_service

logger = logging.getLogger(__name__)

LEADER_KEY = "sharedfolders:sweep:leader"
HINT_KEY = "sharedfolders:sweep:withdrawn"
CLAIM_KEY_PREFIX = "sharedfolders:sweep:rebuilding:"
HOLD_KEY_PREFIX = "sharedfolders:sweep:hold:"

TICK_SECONDS = 5
FULL_SCAN_SECONDS = 60
FIRST_TICK_DELAY_SECONDS = 30
FAILURE_RETRY_SECONDS = 600
MAX_ATTEMPTS = 3
MAX_REBUILDS_PER_TICK = 1
LEASE_TTL_SECONDS = 180
CLAIM_TTL_SECONDS = 120
KEEPALIVE_SECONDS = 30
# A person's stop, delete or rename keeps the sweep off the agent until it ends;
# this time limit only clears the hold of a request that never finished.
HOLD_SECONDS = 300
# ... and waits at most this long for a rebuild already under way.
PERSON_WAIT_SECONDS = 120
PERSON_POLL_SECONDS = 0.5
# After a start, how long a hold Redis cannot read is read again before the
# rebuilt agent is left stopped. Shorter than the claim has left once its
# keep-alive ends (CLAIM_TTL_SECONDS - KEEPALIVE_SECONDS), so it is still held.
HOLD_REREAD_SECONDS = 30
HOLD_REREAD_POLL_SECONDS = 1.0

_AUDITED = ("rebuilt", "failed", "not_applied", "gave_up", "left_stopped")
# Looked at again on the next tick, with no backoff.
_RECHECK = ("busy", "held", "claimed", "starting", "lease_lost")
# A rebuild was tried and did not converge.
_UNSUCCESSFUL = ("failed", "not_applied")


# ---------------------------------------------------------------------------
# Seams over Docker, Redis and the start path
# ---------------------------------------------------------------------------

async def _container_states() -> Optional[Dict[str, str]]:
    from services.docker_utils import agent_container_states_async
    return await agent_container_states_async()


def _get_container(agent_name: str):
    from services.docker_service import get_agent_container
    return get_agent_container(agent_name)


def _running_agent_summaries() -> Optional[List[dict]]:
    """The Docker list summary of every running agent container, in one round
    trip (``sparse``: no inspect per container). None when Docker could not be
    asked. Blocking: `_shared_in_mounters` runs it on the Docker executor."""
    from services.docker_service import get_docker_client
    client = get_docker_client()
    if not client:
        return None
    containers = client.containers.list(
        filters={"label": "trinity.platform=agent", "status": "running"}, sparse=True)
    return [c.attrs or {} for c in containers]


def _agents_mounting_shared_in(summaries: Iterable[dict]) -> Set[str]:
    """Agents whose container summary shows a ``shared-in`` mount. Keyed by
    container name, as `docker_service.agent_container_states` is."""
    found = set()
    for attrs in summaries or ():
        name = ((attrs.get("Names") or [""])[0] or "").lstrip("/").removeprefix("agent-")
        mounts = attrs.get("Mounts") or ()
        if name and any((m.get("Destination") or "").startswith(_SHARED_IN_PREFIX) for m in mounts):
            found.add(name)
    return found


async def _shared_in_mounters() -> Set[str]:
    """Running agents that still mount another agent's shared folder, whatever
    their consume setting says. Empty when Docker cannot say; the scan then
    finds the agents with consuming turned on, as it does anyway."""
    from services.docker_utils import run_blocking
    try:
        summaries = await run_blocking(_running_agent_summaries)
    except Exception as e:  # noqa: BLE001 — the scan goes on with the consume setting
        logger.warning("[shared-folders] could not list mounts: %s", type(e).__name__)
        return set()
    return _agents_mounting_shared_in(summaries or ())


async def _read_container(agent_name: str):
    """`_get_container`, on the Docker executor."""
    from services.docker_utils import run_blocking
    return await run_blocking(_get_container, agent_name)


async def _reload(container) -> None:
    from services.docker_utils import container_reload
    await container_reload(container)


def _redis():
    from redis_breaker_util import get_breaker_redis
    return get_breaker_redis()


async def _start(agent_name: str) -> bool:
    """The ordinary start path, for an agent that is running. False when it was
    no longer running: then nothing was built or started."""
    from services.agent_service import lifecycle
    try:
        await lifecycle.start_agent_internal(agent_name, only_if_running=True)
    except lifecycle.AgentNotRunning:
        return False
    return True


async def _stop(agent_name: str) -> None:
    from services.docker_utils import container_stop
    container = await _read_container(agent_name)
    if container is not None:
        await container_stop(container)


def _is_starting(agent_name: str) -> bool:
    from services import agent_run_state
    return agent_run_state.is_starting(agent_name)


# ---------------------------------------------------------------------------
# Where one agent stands
# ---------------------------------------------------------------------------

def _ended_share_sources(agent_name: str, beyond: List[Tuple[str, Optional[str]]]) -> List[str]:
    """Sources this agent still mounts although the share the mount rested on
    has ended: its owner can no longer open the source and the edge is gone."""
    return [source for source, mode in beyond
            if mode is None and not db.is_agent_permitted(agent_name, source)]


async def _assess(agent_name: str) -> Tuple[str, List[str]]:
    """Read-only. ``pending`` means: rebuild it now. Never raises.

    Other outcomes: ``busy`` (an execution is running; looked at again next
    tick), ``next_start`` (its mounts differ from the rule, but no share they
    rest on has ended), ``current``, ``not_running``, ``no_container``,
    ``ephemeral``, ``system``, ``unreadable``.
    """
    sources: List[str] = []
    try:
        container = await _read_container(agent_name)
        if container is None:
            return "no_container", sources
        await _reload(container)
        if getattr(container, "status", None) != "running":
            return "not_running", sources
        if is_system_agent_name(agent_name):
            return "system", sources
        return await asyncio.to_thread(_assess_running, agent_name, container)
    except Exception as e:  # noqa: BLE001 — one agent must not stop the pass
        logger.warning("[shared-folders] could not read %s: %s", agent_name, type(e).__name__)
        return "unreadable", sources


def _assess_running(agent_name: str, container) -> Tuple[str, List[str]]:
    """The database half of `_assess`, for a running container already read.
    Blocking: `_assess` runs it in a thread."""
    info = db.get_agent_ephemeral_info(agent_name)
    if isinstance(info, dict) and info.get("is_ephemeral"):
        return "ephemeral", []
    beyond = shared_folder_mounts_beyond_authority(container, agent_name)
    if not beyond:
        return "current", []
    sources = [s for s, _ in beyond]
    if not _ended_share_sources(agent_name, beyond):
        return "next_start", sources
    if db.agent_has_running_execution(agent_name):
        return "busy", sources
    return "pending", sources


async def _applied(agent_name: str) -> bool:
    """After a start: True only when no ended share's mount is left."""
    container = await _read_container(agent_name)
    if container is None:
        return False
    await _reload(container)
    return await asyncio.to_thread(_no_ended_share_left, agent_name, container)


def _no_ended_share_left(agent_name: str, container) -> bool:
    """Blocking (database reads): `_applied` runs it in a thread."""
    beyond = shared_folder_mounts_beyond_authority(container, agent_name)
    return not _ended_share_sources(agent_name, beyond)


def _take_claim(agent_name: str) -> Optional[SingleFlightLock]:
    """The per-agent claim, or None when another worker holds it or it could
    not be taken (fails closed: `SingleFlightLock` proceeds on a Redis error,
    this caller does not)."""
    try:
        r = _redis()
        if r is None:
            return None
        claim = SingleFlightLock(CLAIM_KEY_PREFIX + agent_name, CLAIM_TTL_SECONDS, client=r)
        claim.acquire()
        return claim if claim.held else None
    except Exception:  # noqa: BLE001
        return None


def _hold_state(agent_name: str) -> bool | None:
    """True while a person's stop, delete or rename holds the agent, False when
    none does, None when Redis cannot say."""
    try:
        r = _redis()
        if r is None:
            return None
        return bool(r.exists(HOLD_KEY_PREFIX + agent_name))
    except Exception:  # noqa: BLE001
        return None


def _held_for_person(agent_name: str) -> bool:
    """True while a person's stop, delete or rename holds the agent. Unreadable
    reads as held (fails closed)."""
    return _hold_state(agent_name) is not False


async def _hold_after_start(agent_name: str) -> bool | None:
    """`_hold_state` once the rebuilt agent has started. An answer Redis cannot
    give is asked for again until `HOLD_REREAD_SECONDS` have passed, so a short
    outage does not stop a healthy agent; None when it never answered."""
    deadline = time.monotonic() + HOLD_REREAD_SECONDS
    while True:
        state = await asyncio.to_thread(_hold_state, agent_name)
        if state is not None or time.monotonic() >= deadline:
            return state
        await asyncio.sleep(HOLD_REREAD_POLL_SECONDS)


# ---------------------------------------------------------------------------
# Called from outside the loop
# ---------------------------------------------------------------------------

def _add_hold(r, key: str, token: str) -> None:
    pipe = r.pipeline(transaction=True)
    pipe.sadd(key, token)
    pipe.expire(key, HOLD_SECONDS)
    pipe.execute()


async def _begin_hold(agent_name: str) -> Optional[SimpleNamespace]:
    """Record this action's hold, then wait for a rebuild under way. None when
    nothing was recorded. Never raises."""
    try:
        r = await asyncio.to_thread(_redis)
        if r is None:
            return None
        hold = SimpleNamespace(r=r, key=HOLD_KEY_PREFIX + agent_name,
                               token=uuid.uuid4().hex, keep=False)
        await asyncio.to_thread(_add_hold, r, hold.key, hold.token)
    except Exception:  # noqa: BLE001 — never holds up a person's action
        logger.debug("[shared-folders] hold for %s not recorded", agent_name, exc_info=True)
        return None
    try:
        deadline = time.monotonic() + PERSON_WAIT_SECONDS
        while await asyncio.to_thread(r.exists, CLAIM_KEY_PREFIX + agent_name):
            if time.monotonic() >= deadline:
                logger.warning("[shared-folders] %s is still being rebuilt after %ss; "
                               "going ahead", agent_name, PERSON_WAIT_SECONDS)
                # That rebuild must still see the hold when it ends, so it
                # stays until its time limit.
                hold.keep = True
                break
            await asyncio.sleep(PERSON_POLL_SECONDS)
    except Exception:  # noqa: BLE001
        # Whether a rebuild is under way is unknown: keep the hold.
        hold.keep = True
        logger.debug("[shared-folders] rebuild state for %s unreadable", agent_name, exc_info=True)
    return hold


async def _end_hold(hold: Optional[SimpleNamespace]) -> None:
    if hold is None or hold.keep:
        return
    try:
        await asyncio.to_thread(hold.r.srem, hold.key, hold.token)
    except Exception:  # noqa: BLE001 — the time limit clears it
        logger.debug("[shared-folders] hold on %s not cleared", hold.key, exc_info=True)


@contextlib.asynccontextmanager
async def hold_for_person_action(agent_name: str) -> AsyncIterator[None]:
    """Hold the sweep off ``agent_name`` while a person's stop, delete or
    rename acts on its container: ``async with hold_for_person_action(name):``.

    Enter it before reading the container the action will touch; the hold
    ends when the block does, whether it succeeds or raises. A rebuild already
    under way is waited for first (at most `PERSON_WAIT_SECONDS`), so the
    action applies to the container that rebuild produced. If that wait runs
    out, or Redis cannot say whether a rebuild is under way, the hold is left
    to its time limit (`HOLD_SECONDS`) so the unfinished rebuild still sees
    it. Several actions on one agent each hold it; the agent is free once the
    last ends. Never raises on its own account; with Redis down or unreadable
    the action goes ahead without waiting (after the client's connect attempt).
    """
    hold = await _begin_hold(agent_name)
    try:
        yield
    finally:
        await _end_hold(hold)


def note_withdrawn(agent_names: Iterable[str]) -> None:
    """Ask the sweep to look at these agents before its next full scan.
    Only shortens the wait; never raises. Blocking (a Redis round trip): call
    it from a thread on the request path."""
    names = sorted(set(agent_names or ()))
    if not names:
        return
    try:
        r = _redis()
        if r is not None:
            r.sadd(HINT_KEY, *names)
    except Exception:  # noqa: BLE001 — the full scan finds them anyway
        logger.debug("[shared-folders] hint not recorded", exc_info=True)


def _take_hints() -> Set[str]:
    try:
        r = _redis()
        if r is None:
            return set()
        names = set(r.smembers(HINT_KEY) or ())
        if names:
            r.srem(HINT_KEY, *names)
        return names
    except Exception:  # noqa: BLE001
        return set()


async def _scan() -> Optional[Set[str]]:
    """Running agents with consuming turned on, and running agents that still
    mount a shared folder with it turned off (it changes the container only at
    the next start, so a container can outlive the setting). None when Docker
    is unreadable."""
    states = await _container_states()
    if states is None:
        logger.warning("[shared-folders] Docker is unreadable; nothing is rebuilt this pass")
        return None
    mounting = await _shared_in_mounters()
    return await asyncio.to_thread(_running_consumers, states, mounting)


def _running_consumers(states: Dict[str, str], mounting: Optional[Set[str]] = None) -> Set[str]:
    """Blocking (a database read per running agent): `_scan` runs it in a thread."""
    mounting = mounting or set()
    found = set()
    for name, state in states.items():
        if state != "running":
            continue
        config = db.get_shared_folder_config(name)
        if (config and config.consume_enabled) or name in mounting:
            found.add(name)
    return found


async def _audit(agent_name: str, outcome: str, sources: List[str], **extra: str) -> None:
    try:
        await platform_audit_service.log(
            event_type=AuditEventType.AGENT_LIFECYCLE,
            event_action="shared_folder_mounts_reapplied",
            source="system",
            target_type="agent",
            target_id=agent_name,
            details={"outcome": outcome, "sources": sources, **extra},
        )
    except Exception:  # noqa: BLE001 — the audit sink never fails the sweep
        logger.debug("[shared-folders] audit write failed for %s", agent_name, exc_info=True)


# ---------------------------------------------------------------------------
# The loop
# ---------------------------------------------------------------------------

class SharedFolderMountSweep:
    """Starts in every uvicorn worker; only the holder of `LEADER_KEY` ticks."""

    def __init__(self):
        self._pending: Set[str] = set()
        self._next_scan: Optional[float] = None
        self._retry_after: Dict[str, float] = {}
        self._attempts: Dict[str, int] = {}
        self._gave_up: Set[str] = set()
        self._waiting: Set[str] = set()
        # Left stopped because the hold could not be read after the start.
        self._hold_unread: set[str] = set()
        self._task: Optional[asyncio.Task] = None
        self._worker_id = f"{os.getpid()}:{uuid.uuid4().hex[:8]}"

    # --- the lease ---------------------------------------------------------

    def _lease_script(self, r, src: str, *args) -> bool:
        reply = r.register_script(src)(keys=[LEADER_KEY], args=[self._worker_id, *args], client=r)
        # 1 = done (Redis answers an integer; `== 1` also rejects a client that
        # never ran the script, e.g. a mock).
        return reply == 1

    def _confirm_leadership(self) -> bool:
        """Renew the lease iff it is still this worker's (one script)."""
        try:
            r = _redis()
            return r is not None and self._lease_script(r, LEASE_REFRESH_LUA, LEASE_TTL_SECONDS)
        except Exception:  # noqa: BLE001 — fails closed
            return False

    def _try_acquire_leadership(self) -> bool:
        try:
            r = _redis()
            if r is None:
                return False
            if r.set(LEADER_KEY, self._worker_id, nx=True, ex=LEASE_TTL_SECONDS):
                return True
            return self._lease_script(r, LEASE_REFRESH_LUA, LEASE_TTL_SECONDS)
        except Exception as exc:  # noqa: BLE001 — fails closed, see the module docstring
            logger.warning("[shared-folders] leader lease unavailable (%s); not sweeping",
                           type(exc).__name__)
            return False

    def _release_leadership(self) -> None:
        try:
            r = _redis()
            if r is not None:
                self._lease_script(r, LEASE_RELEASE_LUA)
        except Exception:  # noqa: BLE001 — the TTL expires it
            pass

    async def _keep_alive(self, claim: SingleFlightLock) -> None:
        while True:
            await asyncio.sleep(KEEPALIVE_SECONDS)
            try:
                await asyncio.to_thread(claim.refresh_if_owned)
                await asyncio.to_thread(self._confirm_leadership)
            except Exception:  # noqa: BLE001
                logger.debug("[shared-folders] keep-alive failed", exc_info=True)

    # --- one rebuild -------------------------------------------------------

    async def _rebuild(self, agent_name: str, sources: List[str]) -> Tuple[str, List[str], bool]:
        """Rebuild one pending agent. Returns ``(outcome, sources, started)``;
        never raises."""
        if not await asyncio.to_thread(self._confirm_leadership):
            return "lease_lost", sources, False
        if await asyncio.to_thread(_is_starting, agent_name):
            return "starting", sources, False
        claim = await asyncio.to_thread(_take_claim, agent_name)
        if claim is None:
            return "claimed", sources, False
        started = False
        try:
            if await asyncio.to_thread(_held_for_person, agent_name):
                return "held", sources, False
            # Decided again, now that this worker alone may rebuild it.
            outcome, sources = await _assess(agent_name)
            if outcome != "pending":
                return outcome, sources, False
            from services.subscription_auto_switch import agent_switch_lock
            async with await agent_switch_lock(agent_name):
                # Checked again under the per-agent lock. The lock is per process
                # and execution admission does not take it, so an execution
                # admitted in the seconds the rebuild takes is not protected.
                if await asyncio.to_thread(lambda: db.agent_has_running_execution(agent_name)):
                    return "busy", sources, False
                started = True
                keep_alive = asyncio.create_task(self._keep_alive(claim))
                try:
                    ran = await _start(agent_name)
                finally:
                    keep_alive.cancel()
            if ran is False:
                return "not_running", sources, True
            held = await _hold_after_start(agent_name)
            if held is not False:
                # A person began a stop, delete or rename while it was being
                # rebuilt (or Redis could not say so in time): leave it
                # stopped for them.
                await _stop(agent_name)
                if held is None:
                    self._hold_unread.add(agent_name)
                return "left_stopped", sources, True
            return ("rebuilt" if await _applied(agent_name) else "not_applied"), sources, True
        except Exception as e:  # noqa: BLE001 — one agent must not stop the pass
            logger.error("[shared-folders] could not rebuild %s: %s", agent_name, type(e).__name__)
            return "failed", sources, started
        finally:
            await asyncio.to_thread(claim.release_if_owned)

    def _forget(self, name: str) -> None:
        self._pending.discard(name)
        self._retry_after.pop(name, None)
        self._attempts.pop(name, None)
        self._gave_up.discard(name)
        self._waiting.discard(name)

    async def tick(self, now: Optional[float] = None) -> Dict[str, str]:
        """One leader-gated pass; returns ``{agent: outcome}`` for the agents
        looked at. Never raises."""
        now = time.monotonic() if now is None else now
        if not await asyncio.to_thread(self._try_acquire_leadership):
            return {}
        if self._next_scan is None or now >= self._next_scan:
            found = await _scan()
            if found is None:
                return {}
            self._pending |= found
            self._next_scan = now + FULL_SCAN_SECONDS
        self._pending |= await asyncio.to_thread(_take_hints)

        outcomes: Dict[str, str] = {}
        rebuilds = 0
        for name in sorted(self._pending):
            if rebuilds >= MAX_REBUILDS_PER_TICK:
                break
            if self._retry_after.get(name, 0.0) > now:
                continue
            outcome, sources = await _assess(name)
            if outcome == "pending":
                if name in self._gave_up:
                    outcome = "given_up"
                else:
                    outcome, sources, started = await self._rebuild(name, sources)
                    rebuilds += int(started)
            outcomes[name] = outcome

            if outcome in _UNSUCCESSFUL:
                self._attempts[name] = self._attempts.get(name, 0) + 1
                if self._attempts[name] >= MAX_ATTEMPTS:
                    outcome = outcomes[name] = "gave_up"
                    self._gave_up.add(name)
                    logger.error("[shared-folders] %s still mounts %s after %d rebuilds; left "
                                 "for its next start", name, sources, MAX_ATTEMPTS)
            if outcome in _AUDITED:
                extra = {"hold": "unreadable"} if outcome == "left_stopped" and name in self._hold_unread else {}
                self._hold_unread.discard(name)
                await _audit(name, outcome, sources, **extra)

            if outcome == "busy" and name not in self._waiting:
                self._waiting.add(name)
                logger.info("[shared-folders] %s is running an execution; its mounts are "
                            "applied once it is idle", name)
            if outcome in _RECHECK:
                if outcome == "lease_lost":
                    break
                continue
            if outcome in _UNSUCCESSFUL or outcome == "unreadable":
                self._retry_after[name] = now + FAILURE_RETRY_SECONDS
                continue
            if outcome in ("gave_up", "given_up"):
                self._pending.discard(name)      # the next full scan looks again
                continue
            self._forget(name)
        return outcomes

    def start(self) -> None:
        """Schedule the loop. Never raises."""
        if self._task is not None:
            return
        try:
            self._task = asyncio.create_task(self._run_loop())
        except Exception:  # noqa: BLE001 — e.g. no running loop
            logger.error("[shared-folders] could not start the sweep", exc_info=True)

    def stop(self) -> None:
        """Cancel the loop and release the lease. Never raises."""
        try:
            if self._task:
                self._task.cancel()
        except Exception:  # noqa: BLE001
            pass
        self._task = None
        self._release_leadership()

    async def _run_loop(self) -> None:
        await asyncio.sleep(FIRST_TICK_DELAY_SECONDS)
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                logger.error("[shared-folders] sweep tick failed", exc_info=True)
            await asyncio.sleep(TICK_SECONDS)


mount_sweep = SharedFolderMountSweep()
