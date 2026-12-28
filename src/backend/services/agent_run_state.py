"""Refuse work for an agent that is not running (abilityai/trinity#4891).

Chat, the manual schedule trigger, fan-out, a loop and (through the internal
run-state read) a cron fire ask this module the same question, up front,
before an execution, a loop row or an idempotency claim exists. Not gated yet:
the webhook trigger, reminders and event subscriptions.

Three answers, not two. A stopped agent is refused with one sentence that
names the agent and ``start_agent``. An agent that is being started is NOT
stopped: a restart, a cold start and a recreate all pass through moments where
the container is ``restarting``, ``exited`` (stop-then-remove), ``created``
(the replacement, not yet started) or absent (between remove and create).
Telling a caller to ``start_agent`` there is the wrong next step, and
``start_agent`` itself passes through those windows. That case gets its own
answer: "is being started; retry shortly".

Docker cannot tell an ``exited`` container mid-recreate from one its owner
stopped, so the start paths say so themselves: ``marks_starting`` holds a
short-lived Redis counter (``agent_starting:<name>``) for as long as a start,
restart or recreate runs. It is a counter, so nested and concurrent starts
keep it set until the last one ends; it carries a TTL, so a crashed worker
cannot leave an agent "starting" forever. Redis unreadable reads as "not
starting" (fail-open: the old behaviour).

HTTP-free: callers raise their own 503 with the ``Refusal`` this returns.

The sentences keep the historical ``Agent is not running`` prefix, which the
readiness classifier (``tests/testing_utils/readiness.py``) and existing
readers match on as a retryable readiness race.
"""

from __future__ import annotations

import functools
import inspect
import logging
from dataclasses import dataclass, field
from typing import Optional

import redis_breaker_util
from services import docker_service

logger = logging.getLogger(__name__)

RUNNING = "running"
STARTING = "starting"
STOPPED = "stopped"
UNKNOWN = "unknown"

# A container Docker holds that is not running and is not on its way back:
# `exited` (stopped), `dead`, and `created` whose start failed (State.Error).
_STOPPED_STATES = frozenset({"exited", "created", "dead"})

_STARTING_KEY_PREFIX = "agent_starting:"
# Long enough for a cold start with image pull + recreate; short enough that a
# killed worker's marker is gone within minutes.
STARTING_TTL_SECONDS = 300
RETRY_AFTER_SECONDS = 10


@dataclass(frozen=True)
class RunState:
    state: str  # running | starting | stopped | unknown
    detail: Optional[str] = None
    headers: dict = field(default_factory=dict)


def not_running_detail(name: str, container_status: Optional[str]) -> str:
    """The one refusal sentence for work sent to an agent that is stopped."""
    state = "stopped" if (container_status or "exited") in _STOPPED_STATES else container_status
    return (
        f"Agent is not running: '{name}' is {state}; "
        f"start it with start_agent, then send the work again."
    )


def starting_detail(name: str) -> str:
    """The answer for work sent while the agent is being started or recreated."""
    return f"Agent is not running yet: '{name}' is being started; retry shortly."


# ---------------------------------------------------------------------------
# the "being started" marker
# ---------------------------------------------------------------------------


def _redis():
    try:
        return redis_breaker_util.get_breaker_redis()
    except Exception:
        return None


def mark_starting(name: str) -> None:
    client = _redis()
    if client is None:
        return
    try:
        key = f"{_STARTING_KEY_PREFIX}{name}"
        client.incr(key)
        client.expire(key, STARTING_TTL_SECONDS)
    except Exception as e:
        logger.warning("agent_starting mark for %s failed-open (%s)", name, e)


def clear_starting(name: str) -> None:
    client = _redis()
    if client is None:
        return
    try:
        key = f"{_STARTING_KEY_PREFIX}{name}"
        if client.decr(key) <= 0:
            client.delete(key)
    except Exception as e:
        logger.warning("agent_starting clear for %s failed-open (%s)", name, e)


def is_starting(name: str) -> bool:
    client = _redis()
    if client is None:
        return False
    try:
        value = client.get(f"{_STARTING_KEY_PREFIX}{name}")
        return value is not None and int(value) > 0
    except Exception:
        return False


def marks_starting(fn):
    """Hold the "being started" marker for the duration of an async start path.
    The agent name is the first positional argument or ``agent_name=``."""
    sig = inspect.signature(fn)

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        name = sig.bind_partial(*args, **kwargs).arguments.get("agent_name")
        if not name:
            return await fn(*args, **kwargs)
        mark_starting(name)
        try:
            return await fn(*args, **kwargs)
        finally:
            clear_starting(name)

    return wrapper


# ---------------------------------------------------------------------------
# the classification every start path shares
# ---------------------------------------------------------------------------

_NO_CONTAINER = object()


def run_state(name: str, container=_NO_CONTAINER) -> RunState:
    """Where ``name`` stands for new work. ``container`` may be passed by a
    caller that has already read it (None = no container)."""
    if container is _NO_CONTAINER:
        container = docker_service.get_agent_container(name)
    status = getattr(container, "status", None) if container is not None else None
    if status == "running":
        return RunState(RUNNING)
    if is_starting(name) or status == "restarting":
        return RunState(STARTING, starting_detail(name),
                        {"Retry-After": str(RETRY_AFTER_SECONDS)})
    if container is None:
        # No container read (Docker unreadable, or none at all) is not proof the
        # agent is stopped; refusing on it would turn a Docker blip into refused
        # work across a running fleet. Callers keep their existing behaviour.
        return RunState(UNKNOWN)
    if status == "created" and not _state_error(container):
        # A replacement container between create and start.
        return RunState(STARTING, starting_detail(name),
                        {"Retry-After": str(RETRY_AFTER_SECONDS)})
    if status == "removing":
        return RunState(UNKNOWN)
    return RunState(STOPPED, not_running_detail(name, status))


def _state_error(container) -> str:
    try:
        return ((getattr(container, "attrs", None) or {}).get("State") or {}).get("Error") or ""
    except Exception:
        return ""


#: Names for "nothing ran, because the agent is not up", on `X-Trinity-Error-Code`
#: (trinity-enterprise#1753). A 503 alone is also a run that started and failed.
NOT_RUNNING_CODE = "agent_not_running"
STARTING_CODE = "agent_starting"


def refusal_code(state: RunState) -> str:
    return STARTING_CODE if state.state == STARTING else NOT_RUNNING_CODE


def stopped_refusal(name: str, container=_NO_CONTAINER) -> Optional[RunState]:
    """The refusal for ``name`` (stopped, or being started), else None."""
    state = run_state(name, container)
    return state if state.state in (STOPPED, STARTING) else None
