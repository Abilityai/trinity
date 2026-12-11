"""Will this schedule fire? The answer every schedule read carries (#4902).

The scheduler drops every cron fire on an agent whose autonomy is off and
writes no execution row (`src/scheduler/service.py`, the cron-only autonomy
gate), while it keeps advancing the schedule's `next_run_at`. So `enabled` plus
a live `next_run_at` is not evidence that anything will run.

Ruling (trinity-pm, #4910): `will_fire` is never true for a schedule that will
not run for a FIXED, READABLE reason. The holds, in the order a cron fire meets
them:

1. `schedule_disabled` — the schedule's own switch;
2. `autonomy_off` — the agent's autonomy (no run, no row);
3. `sync_frozen` — the owner's "freeze schedules if sync is failing" is on and
   the sync verdict freezes (each fire is a skipped row). Same policy the
   scheduler vendors (`sync_freeze_policy.classify` via `sync_health_view`);
4. `workspace_unreachable` — the schedule delivers to a Workspace address that
   can no longer reach the agent (each fire is refused at dispatch, a failed
   row). Read with `check_workspace_reachable`, which writes nothing;
5. `agent_stopped` — the agent is stopped: the condition the scheduler's
   run-state gate (#4891) skips a cron fire on, read through the same
   classifier (`agent_run_state.run_state`) and named in the same sentence the
   skipped row carries. An agent being started (restarting, a replacement
   container not yet started, the `agent_starting:` marker) is not held — the
   scheduler fires it. A container Docker reports as gone is held too: the
   run-state read cannot tell "gone" from "Docker unreadable" and fires, and
   that fire fails.

NOT predicted, because they are decided at each fire: the companion readiness
gate (trinity-enterprise#689), the agent's own pre-check hook (#454), capacity,
and the run itself failing. `will_fire: true` means no fixed hold was found.

A gate that cannot be read is "not computed", never a guess either way: if no
readable gate holds and one could not be read, `will_fire` is null. A gate that
does hold is named even when an earlier one could not be read — the schedule
will not run either way.

`read_agent_facts` does every read (db + Docker) and is synchronous: callers in
an `async def` run it with `asyncio.to_thread`. `fire_state` is pure.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Dict, Iterable, Optional, Tuple

logger = logging.getLogger(__name__)

SCHEDULE_DISABLED = "schedule_disabled"
AUTONOMY_OFF = "autonomy_off"
SYNC_FROZEN = "sync_frozen"
WORKSPACE_UNREACHABLE = "workspace_unreachable"
AGENT_STOPPED = "agent_stopped"

HELD_BY_VALUES = (SCHEDULE_DISABLED, AUTONOMY_OFF, SYNC_FROZEN, WORKSPACE_UNREACHABLE, AGENT_STOPPED)

#: The sentence describing `will_fire` wherever the field is documented (the
#: response model, the MCP tool descriptions say the same thing).
NOT_PREDICTED = (
    "Conditions decided at each fire are not predicted: the companion readiness gate, "
    "the agent's own pre-check, capacity, and the run itself failing."
)

SCHEDULE_DISABLED_REASON = (
    "This schedule will not fire: it is switched off. Turn it on with toggle_agent_schedule "
    "or the switch on the agent's Schedules tab."
)
AUTONOMY_OFF_REASON = (
    "This schedule will not fire: the agent's autonomy is off, so no scheduled run starts "
    "and none is recorded. The agent's owner or an admin can turn autonomy on with the "
    "set_agent_autonomy tool or the Autonomy switch on the agent's page; the schedule then "
    "fires at its next time."
)
AGENT_MISSING_REASON = (
    "This schedule will not fire: the agent is not running (it has no container), and a "
    "scheduled run does not start it, so each fire would fail. Start the agent with the "
    "start_agent tool or the Start button on the agent's page; the schedule then fires at "
    "its next time."
)


def _agent_stopped_reason(agent_name: Optional[str]) -> str:
    """The skip sentence the scheduler records for a stopped agent (#4891),
    verbatim, inside the hold's reason."""
    from services import agent_run_state
    detail = agent_run_state.not_running_detail(agent_name or "this agent", "exited")
    return (
        f"This schedule will not fire: {detail} Each scheduled fire is skipped and recorded "
        f"as skipped with that reason. Once the agent is started (the start_agent tool or the "
        f"Start button on the agent's page) the schedule fires at its next time."
    )


def _sync_frozen_reason(freeze_reason: str) -> str:
    return (
        f"This schedule will not fire: the agent's schedules are frozen because its git sync "
        f"is failing ({freeze_reason}). Each fire is skipped and recorded as skipped. Fix the "
        f"sync (get_git_sync_state says what is wrong), or turn off \"freeze schedules if sync "
        f"is failing\" in the agent's Git settings; the schedule then fires at its next time."
    )


def _workspace_reason(email: str, why: str) -> str:
    return (
        f"This schedule will not fire: it delivers to {email} in the Workspace, and {why}. "
        f"Each fire is refused before the agent runs and recorded as failed. Share the agent "
        f"with them again, or point the schedule at someone who can reach it "
        f"(update_agent_schedule, deliver_to_workspace_email)."
    )


def _unknown_reason(unread: Iterable[str]) -> str:
    return (
        "Whether this schedule will fire could not be worked out just now (could not read "
        f"{', '.join(unread)}). Read the schedule again."
    )


@dataclass
class AgentFireFacts:
    """What one request read about the agent, once, for every schedule it answers.

    Each field uses None for "could not be read".
    """
    agent_name: Optional[str] = None
    autonomy_enabled: Optional[bool] = None
    #: `running` | `starting` | `stopped` | `missing` | None (not readable).
    container_state: Optional[str] = None
    #: True / False, or None when the freeze could not be read.
    frozen: Optional[bool] = None
    freeze_reason: Optional[str] = None
    #: address -> (reachable True/False, or None unreadable; the "why" when False).
    delivery: Dict[str, Tuple[Optional[bool], Optional[str]]] = field(default_factory=dict)


# ---- the reads (sync: run off the event loop) -------------------------------------------

def _read_autonomy(agent_name: str) -> Optional[bool]:
    from database import db
    try:
        return bool(db.get_autonomy_enabled(agent_name))
    except Exception:  # noqa: BLE001 - reported as not computed
        logger.warning("[#4902] could not read autonomy for %s", agent_name, exc_info=True)
        return None


def _read_container_state(agent_name: str) -> Optional[str]:
    """`stopped` exactly when #4891's run-state gate skips a cron fire: the same
    classifier (`agent_run_state.run_state`) over the same container. Docker's
    tri-state read comes first so a container that is gone (`missing`) is told
    apart from one Docker could not be asked about (None)."""
    from services import agent_run_state, docker_service
    coarse = docker_service.agent_container_state(agent_name)
    if coarse is None:
        return None
    if coarse == "running":
        return "running"
    if coarse == "missing":
        # Between remove and create in a recreate the start path holds the marker.
        return "starting" if agent_run_state.is_starting(agent_name) else "missing"
    container = docker_service.get_agent_container(agent_name)
    if container is None:          # gone, or unreadable, since the first read
        return None
    return {
        agent_run_state.RUNNING: "running",
        agent_run_state.STARTING: "starting",
        agent_run_state.STOPPED: "stopped",
    }.get(agent_run_state.run_state(agent_name, container).state)


def _read_freeze(agent_name: str) -> Tuple[Optional[bool], Optional[str]]:
    """The same verdict the scheduler's freeze gate reaches (`sync_freeze_reason`)."""
    from database import db
    try:
        config = db.get_git_config(agent_name)
        if config is None or not getattr(config, "freeze_schedules_if_sync_failing", False):
            return False, None
        from services.sync_health_view import sync_view
        view = sync_view(db.get_sync_state(agent_name), config)
        if view.get("freeze"):
            return True, view.get("freeze_reason") or "sync failing"
        return False, None
    except Exception:  # noqa: BLE001 - reported as not computed
        logger.warning("[#4902] could not read the sync freeze for %s", agent_name, exc_info=True)
        return None, None


def _read_delivery(agent_name: str, email: str) -> Tuple[Optional[bool], Optional[str]]:
    """Whether a delivery address can still reach the agent. Writes nothing."""
    from services.schedule_workspace_delivery import (
        WorkspaceDeliveryRefused,
        check_workspace_reachable,
    )
    try:
        check_workspace_reachable(agent_name, email)
        return True, None
    except WorkspaceDeliveryRefused as refusal:
        if refusal.reason == "workspace_delivery_target_blocked":
            return False, f"{email} is blocked from this Workspace"
        if refusal.reason == "workspace_delivery_target_unreachable":
            return False, (f"{email} can no longer reach this agent there (it is neither "
                           f"shared with them nor owned by them)")
        return None, None
    except Exception:  # noqa: BLE001 - reported as not computed
        logger.warning("[#4902] could not check delivery for %s", agent_name, exc_info=True)
        return None, None


def read_agent_facts(agent_name: str, delivery_emails: Iterable[str] = ()) -> AgentFireFacts:
    """Every read `fire_state` needs for one agent. Synchronous: db and Docker."""
    frozen, freeze_reason = _read_freeze(agent_name)
    emails = {(e or "").strip().lower() for e in delivery_emails if (e or "").strip()}
    return AgentFireFacts(
        agent_name=agent_name,
        autonomy_enabled=_read_autonomy(agent_name),
        container_state=_read_container_state(agent_name),
        frozen=frozen,
        freeze_reason=freeze_reason,
        delivery={e: _read_delivery(agent_name, e) for e in sorted(emails)},
    )


# ---- the verdict (pure) ----------------------------------------------------------------

def _held(code: str, reason: str) -> dict:
    return {"will_fire": False, "held_by": code, "will_fire_reason": reason}


def fire_state(enabled: bool, facts: Optional[AgentFireFacts],
               deliver_to: Optional[str] = None) -> dict:
    """`will_fire`, `held_by` and `will_fire_reason` for one schedule.

    Walks the holds in the scheduler's order. The first that holds is named; a
    gate that cannot be read is remembered, and only if nothing holds is the
    answer null ("not computed") rather than true.
    """
    if not enabled:
        return _held(SCHEDULE_DISABLED, SCHEDULE_DISABLED_REASON)
    if facts is None:
        return {"will_fire": None, "held_by": None,
                "will_fire_reason": _unknown_reason(["the agent's state"])}

    unread = []
    if facts.autonomy_enabled is None:
        unread.append("the agent's autonomy")
    elif not facts.autonomy_enabled:
        return _held(AUTONOMY_OFF, AUTONOMY_OFF_REASON)

    if facts.frozen is None:
        unread.append("the agent's git sync")
    elif facts.frozen:
        return _held(SYNC_FROZEN, _sync_frozen_reason(facts.freeze_reason or "sync failing"))

    address = (deliver_to or "").strip().lower()
    if address:
        reachable, why = facts.delivery.get(address, (None, None))
        if reachable is None:
            unread.append("whether the delivery address can reach the agent")
        elif not reachable:
            return _held(WORKSPACE_UNREACHABLE, _workspace_reason(address, why))

    if facts.container_state is None:
        unread.append("whether the agent is running")
    elif facts.container_state == "stopped":
        return _held(AGENT_STOPPED, _agent_stopped_reason(facts.agent_name))
    elif facts.container_state == "missing":
        return _held(AGENT_STOPPED, AGENT_MISSING_REASON)

    if unread:
        return {"will_fire": None, "held_by": None, "will_fire_reason": _unknown_reason(unread)}
    return {"will_fire": True, "held_by": None, "will_fire_reason": None}


def shown_next_run_at(next_run_at, state: dict):
    """`next_run_at` as a schedule answer shows it: null unless the schedule
    will fire, so a time it will not run at is never read as a coming run."""
    return next_run_at if state.get("will_fire") is True else None
