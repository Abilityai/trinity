"""Will this schedule fire? The answer every schedule read carries (#4902).

The scheduler drops every cron fire on an agent whose autonomy is off and
writes no execution row (`src/scheduler/service.py`, the cron-only autonomy
gate), while it keeps advancing the schedule's `next_run_at`. So `enabled` plus
a live `next_run_at` is not evidence that anything will run. This module turns
the two switches that decide it — the schedule's own `enabled` and the agent's
autonomy — into one answer: `will_fire`, `held_by`, and a plain sentence with
the next step.

Pure: the caller reads autonomy once per request and passes it in.
"""
from __future__ import annotations

from typing import Optional

AUTONOMY_OFF = "autonomy_off"
SCHEDULE_DISABLED = "schedule_disabled"

AUTONOMY_OFF_REASON = (
    "This schedule will not fire: the agent's autonomy is off, so no scheduled run starts "
    "and none is recorded. The agent's owner or an admin can turn autonomy on with the "
    "set_agent_autonomy tool or the Autonomy switch on the agent's page; the schedule then "
    "fires at its next time."
)
SCHEDULE_DISABLED_REASON = (
    "This schedule will not fire: it is switched off. Turn it on with toggle_agent_schedule "
    "or the switch on the agent's Schedules tab."
)
UNKNOWN_REASON = (
    "Whether this schedule will fire could not be worked out just now (the agent's autonomy "
    "could not be read). Read the schedule again."
)


def fire_state(enabled: bool, autonomy_enabled: Optional[bool]) -> dict:
    """`will_fire`, `held_by` and `will_fire_reason` for one schedule.

    `autonomy_enabled=None` means the autonomy read failed: `will_fire` is then
    null (not computed), never a guess in either direction. A disabled schedule
    is reported as switched off whatever autonomy says — turning autonomy on
    would not make it run, so naming autonomy would send the reader the wrong way.
    """
    if not enabled:
        return {"will_fire": False, "held_by": SCHEDULE_DISABLED,
                "will_fire_reason": SCHEDULE_DISABLED_REASON}
    if autonomy_enabled is None:
        return {"will_fire": None, "held_by": None, "will_fire_reason": UNKNOWN_REASON}
    if not autonomy_enabled:
        return {"will_fire": False, "held_by": AUTONOMY_OFF,
                "will_fire_reason": AUTONOMY_OFF_REASON}
    return {"will_fire": True, "held_by": None, "will_fire_reason": None}


def shown_next_run_at(next_run_at, state: dict):
    """`next_run_at` as a schedule answer shows it: null unless the schedule
    will fire, so a time it will not run at is never read as a coming run."""
    return next_run_at if state.get("will_fire") is True else None
