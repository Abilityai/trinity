"""Restart one agent onto the current base image, with a preflight (`agents.restart`).

The cold restart is `lifecycle.restart_agent_internal` (#1860): stop, then the
full start path, which adopts a rebuilt base image on the cold start (#1809).
This module adds what a caller needs to decide that a restart is safe, and the
conditions a restart can be made on, so that a caller which is not a person (an
agent holding the `agents.restart` capability) is told "no" by the platform
rather than by its own prompt:

* `preflight(name)` reads the agent: container status, whether the container
  runs the image its own tag resolves to (`check_base_image_state`, the
  comparison the cold-start path and the fleet check use), the executions it is
  running and has queued, and the container's filesystem changes OUTSIDE
  `/home/developer`. The workspace volume survives a restart; the container
  layer does not, so those changes are exactly what a restart loses.
* `restart(name, ...)` refuses the system agent (it has its own route,
  `POST /api/system-agent/restart`, #1816) and ephemeral agents (volume-less,
  so a recreate destroys the workspace, trinity-enterprise#69). On request it
  also refuses an agent that is not stale (`only_if_stale`) or not idle
  (`if_idle`). Both are re-read immediately before the stop.
* `schedule_restart(name)` runs the same restart after the response, for an
  agent restarting ITSELF: its own container is the one being stopped.

One restart per agent at a time (a Redis single-flight lock; fail-open like
every other site of the primitive), so two callers cannot interleave stop and
start on one container (the #799/#1817 class).

"Could not check" is its own answer: an unreadable image, slot count or diff
is reported as `None` / `"unknown"`, never as current or idle, and a
condition that cannot be proven refuses.

HTTP-free (Invariant #1): raises `AgentRestartRefused`, the router maps it.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Set

from database import db
from db.agents import SYSTEM_AGENT_NAME
from redis_breaker_util import SingleFlightLock, get_breaker_redis
from services.docker_service import get_agent_container
from services.docker_utils import image_get

logger = logging.getLogger(__name__)

HOME = "/home/developer"
#: How many changed paths outside the workspace one reading returns.
CHANGES_MAX = 200
#: Outlives the slowest single restart: the start path runs skill injection,
#: sized at skill_service._INJECT_LOCK_TTL_SECONDS (1800s) worst case, plus the
#: stop timeout (the #1919 sizing rule of the fleet restart lock).
LOCK_TTL_SECONDS = 1800 + 120
#: A self-restart waits this long after the response before it stops the
#: caller's container, so the answer reaches the caller first.
SELF_RESTART_DELAY_SECONDS = 3

_DOCKER_DIFF_KIND = {0: "changed", 1: "added", 2: "deleted"}

# Strong references to scheduled self-restarts, so the loop never collects one
# mid-flight (asyncio keeps only weak references to tasks).
_pending: Set[asyncio.Task] = set()


class AgentRestartRefused(Exception):
    """A named refusal the router maps to an HTTP status."""

    def __init__(self, code: str, message: str, status_code: int):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code

    def as_detail(self) -> dict:
        return {"code": self.code, "message": self.message}


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------

def refuse_protected_target(agent_name: str) -> None:
    """The agents this route never restarts. Fails CLOSED: a lookup that raises,
    or an answer without the ephemeral flag, is refused."""
    try:
        system = agent_name == SYSTEM_AGENT_NAME or bool(db.is_system_agent(agent_name))
        info = None if system else db.get_agent_ephemeral_info(agent_name)
    except Exception as exc:  # noqa: BLE001 - an unreadable answer is not a durable agent
        logger.warning("[agent-restart] target lookup failed for %s; refusing: %s", agent_name, exc)
        system, info = False, None
    if system:
        raise AgentRestartRefused(
            "system_agent_not_restartable",
            "The system agent is not restarted here. A person restarts it with "
            "POST /api/system-agent/restart.", 403)
    if not (isinstance(info, dict) and "is_ephemeral" in info):
        raise AgentRestartRefused(
            "restart_target_unknown", "Whether this agent is durable could not be read; not restarted.", 403)
    if info["is_ephemeral"]:
        raise AgentRestartRefused(
            "ephemeral_agent_not_restartable",
            "An ephemeral agent has no workspace volume, so a restart would destroy it; "
            "its spawner manages it.", 403)


# ---------------------------------------------------------------------------
# Reads (each never raises; None / "unknown" means "could not check")
# ---------------------------------------------------------------------------

def _short(image_id: Any) -> Optional[str]:
    if not isinstance(image_id, str) or not image_id:
        return None
    return image_id.split(":", 1)[-1][:12]


async def read_image(container, agent_name: str) -> Dict[str, Any]:
    """`{state, running_id, current_id, reference}`; state is match | drift | unknown."""
    from services.agent_service.helpers import check_base_image_state

    attrs = getattr(container, "attrs", None) or {}
    ref = (attrs.get("Config") or {}).get("Image")
    current_id = None
    if ref:
        try:
            current_id = (await image_get(ref)).id
        except Exception:  # noqa: BLE001 - reported as unknown below
            current_id = None
    try:
        state = await check_base_image_state(container, agent_name)
    except Exception:  # noqa: BLE001
        state = "unknown"
    return {"state": state, "running_id": _short(attrs.get("Image")), "current_id": _short(current_id),
            "reference": ref}


def read_executions(agent_name: str) -> Dict[str, Optional[int]]:
    """Executions holding a slot now (chat and task share the slots) and queued
    in the persistent backlog."""
    running: Optional[int]
    queued: Optional[int]
    try:
        from services.slot_service import get_slot_service
        running = get_slot_service().active_slot_counts([agent_name]).get(agent_name)
    except Exception:  # noqa: BLE001
        logger.warning("[agent-restart] slot count unreadable for %s", agent_name, exc_info=True)
        running = None
    try:
        queued = int(db.get_queued_count(agent_name))
    except Exception:  # noqa: BLE001
        logger.warning("[agent-restart] queued count unreadable for %s", agent_name, exc_info=True)
        queued = None
    return {"running": running, "queued": queued}


def _outside_home(path: str) -> bool:
    return not (path == HOME or path.startswith(HOME + "/"))


async def read_changes_outside_home(container) -> Dict[str, Any]:
    """The container layer's changes outside the workspace volume (`docker diff`).
    `changes` is None when the diff could not be read."""
    try:
        raw = await asyncio.to_thread(container.diff) or []
    except Exception as exc:  # noqa: BLE001
        logger.warning("[agent-restart] container diff unreadable: %s", type(exc).__name__)
        return {"changes": None, "truncated": False}
    out: List[Dict[str, str]] = []
    for entry in raw:
        path = entry.get("Path") if isinstance(entry, dict) else None
        if not isinstance(path, str) or not _outside_home(path):
            continue
        out.append({"path": path, "kind": _DOCKER_DIFF_KIND.get(entry.get("Kind"), "unknown")})
    out.sort(key=lambda e: e["path"])
    return {"changes": out[:CHANGES_MAX], "truncated": len(out) > CHANGES_MAX}


async def preflight(agent_name: str) -> Dict[str, Any]:
    """The reading a caller decides on. Read-only."""
    container = await asyncio.to_thread(get_agent_container, agent_name)
    if container is None:
        return {"agent": agent_name, "status": "not_found", "image": None,
                "executions": await asyncio.to_thread(read_executions, agent_name), "changes_outside_home": None,
                "changes_truncated": False}
    image = await read_image(container, agent_name)
    changes = await read_changes_outside_home(container)
    return {
        "agent": agent_name,
        "status": getattr(container, "status", None),
        "image": image,
        "executions": await asyncio.to_thread(read_executions, agent_name),
        "changes_outside_home": changes["changes"],
        "changes_truncated": changes["truncated"],
    }


# ---------------------------------------------------------------------------
# Conditions and the restart
# ---------------------------------------------------------------------------

async def check_conditions(agent_name: str, *, only_if_stale: bool, if_idle: bool) -> Dict[str, Any]:
    """Refuse unless every requested condition is PROVEN. Returns the reading."""
    reading = await preflight(agent_name)
    if only_if_stale:
        state = (reading.get("image") or {}).get("state")
        if state == "match":
            raise AgentRestartRefused(
                "not_stale", "The agent already runs the image its tag resolves to; not restarted.", 409)
        if state != "drift":
            raise AgentRestartRefused(
                "staleness_unknown", "Whether the agent runs an old image could not be read; not restarted.", 409)
    if if_idle:
        ex = reading["executions"]
        if ex["running"] is None or ex["queued"] is None:
            raise AgentRestartRefused(
                "busy_unknown", "Whether the agent is busy could not be read; not restarted.", 409)
        if ex["running"] or ex["queued"]:
            raise AgentRestartRefused(
                "agent_busy",
                f"The agent has {ex['running']} running and {ex['queued']} queued execution(s); not restarted.",
                409)
    return reading


def _lock(agent_name: str) -> SingleFlightLock:
    return SingleFlightLock(f"agent_restart:{agent_name}", LOCK_TTL_SECONDS, client=get_breaker_redis())


async def restart(agent_name: str, *, only_if_stale: bool = False, if_idle: bool = False) -> Dict[str, Any]:
    """Check the conditions, restart, read the agent back."""
    from services.agent_service.lifecycle import restart_agent_internal

    lock = _lock(agent_name)
    if not lock.acquire():
        raise AgentRestartRefused("restart_in_progress", "A restart of this agent is already running.", 409)
    try:
        before = await check_conditions(agent_name, only_if_stale=only_if_stale, if_idle=if_idle)
        result = await restart_agent_internal(agent_name)
        container = await asyncio.to_thread(get_agent_container, agent_name)
        after_image = await read_image(container, agent_name) if container is not None else None
        return {
            "agent": agent_name,
            "restarted": True,
            "recreated": bool(result.get("recreated")),
            "recreate_reason": result.get("recreate_reason"),
            "status": getattr(container, "status", None) if container is not None else "not_found",
            "image_before": before.get("image"),
            "image_after": after_image,
        }
    finally:
        lock.release_if_owned()


async def _restart_later(agent_name: str, delay: float, *, only_if_stale: bool = False) -> None:
    await asyncio.sleep(delay)
    try:
        # Re-read the condition immediately before the stop, as the direct path does: the agent may have been moved
        # onto the current image between the response and now. `if_idle` cannot hold for the caller's own turn.
        out = await restart(agent_name, only_if_stale=only_if_stale)
        logger.info("[agent-restart] self-restart of %s done: recreated=%s image=%s", agent_name,
                    out.get("recreated"), (out.get("image_after") or {}).get("running_id"))
    except AgentRestartRefused as e:
        logger.warning("[agent-restart] self-restart of %s refused: %s", agent_name, e.code)
    except Exception:  # noqa: BLE001 - a background restart must not take the loop down
        logger.error("[agent-restart] self-restart of %s failed", agent_name, exc_info=True)


def schedule_restart(agent_name: str, delay: float = SELF_RESTART_DELAY_SECONDS, *,
                     only_if_stale: bool = False) -> None:
    """Restart after the response: the caller's own container is the one stopped."""
    task = asyncio.create_task(_restart_later(agent_name, delay, only_if_stale=only_if_stale))
    _pending.add(task)
    task.add_done_callback(_pending.discard)
