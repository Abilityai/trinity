"""One alert per agent that kept `visitor_shell` on through its change of
default (abilityai/trinity-enterprise#1624).

`visitor_shell` ("Channel and public visitors may run commands") used to be on
for every agent that never set it. It is now off for new agents; the
`visitor_shell_default_off` migration wrote `true` into every existing agent
that read on, so none of them changed. Their owners are told once: the
migration records the live, non-ephemeral agents that are on under
`VISITOR_SHELL_ALERT_MARKER` (a JSON list in `system_settings`, written in the
migration's own transaction), and `file_pending` files one operator-queue
alert per agent from it, then takes the agent off the list.

Once, across every way the boot can go:
* **every worker runs it** (background-services rule): two workers observe the
  same subject, and the seam's per-agent lock and partial unique index on the
  pending subject keep one row; the list is shrunk under the settings lock
  (`update_settings_together`), so neither worker undoes the other.
* **a crash** between filing and shrinking the list re-observes at the next
  boot into the same pending row.
* **a person dismissed it**: the kind's `person_ending_is_final`, so a later
  reading files nothing, at any age.
* **the retention prune** deletes the ended row later; by then the agent is off
  the list and nothing observes this kind again.
* **the agent changed before boot** (switched off, deleted, renamed): the
  switch is read at filing time, and anything but on files nothing and drops
  the name.
* **a failed filing** keeps the name for the next boot.

Never raises.
"""
import json
import logging
from typing import Dict, List

from database import db
from db.migrations import VISITOR_SHELL_ALERT_MARKER
from services import platform_alerts, turn_tier_service

logger = logging.getLogger(__name__)

KIND = "visitor_shell_default_changed"
KEY = "upgrade"
PRIORITY = "medium"
SKIPPED = "skipped"

TITLE = "Visitors can run commands on this agent"
QUESTION = (
    "Channel and public-link visitors (Slack, Telegram, WhatsApp, public links, paid calls) "
    "can run shell commands on this agent, because \"Channel and public visitors may run "
    "commands\" is on. A shell reaches everything the agent can, including its platform key. "
    "New agents now start with this off; this agent kept the setting it had. A visitor's "
    "conversation cannot create agents with schedules or set up schedules, loops, reminders, "
    "events or event subscriptions (creating plain agents without schedules still follows this switch). "
    "But a visitor who can run commands can leave work behind (a process, or a run it starts "
    "on this agent) that sets them up after the conversation ends. Unless you trust these "
    "visitors with the agent, turn it off under Settings › Guardrails."
)

_KEEP = (platform_alerts.OBSERVED_FAILED, platform_alerts.OBSERVED_REFUSED_UNREGISTERED)


def _names(raw) -> List[str]:
    if not raw:
        return []
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("[abilityai/trinity-enterprise#1624] the visitor_shell alert record is not JSON; nothing to file")
        return []
    if not isinstance(value, list):
        return []
    return [n for n in value if isinstance(n, str) and n]


def file_pending() -> Dict[str, str]:
    """File the alerts the migration recorded and take each filed agent off
    the record. Returns `{agent: outcome}` (`platform_alerts.OBSERVED_*`, or
    `SKIPPED` for an agent that is no longer on). Never raises."""
    try:
        names = _names(db.get_setting_value(VISITOR_SHELL_ALERT_MARKER))
    except Exception:  # noqa: BLE001
        logger.warning("[abilityai/trinity-enterprise#1624] could not read the visitor_shell alert record", exc_info=True)
        return {}
    if not names:
        return {}
    outcomes: Dict[str, str] = {}
    for name in names:
        try:
            if not turn_tier_service.visitor_shell_allowed(db, name):
                outcomes[name] = SKIPPED
                continue
            outcomes[name] = platform_alerts.observe(
                name, KIND, KEY, title=TITLE, question=QUESTION, priority=PRIORITY,
                context={"setting": turn_tier_service.VISITOR_SHELL_KEY}, keep_text=True)
        except Exception:  # noqa: BLE001 - one agent never stops the others
            logger.error("[abilityai/trinity-enterprise#1624] could not file the visitor_shell alert for %s", name, exc_info=True)
            outcomes[name] = platform_alerts.OBSERVED_FAILED
    done = {name for name, outcome in outcomes.items() if outcome not in _KEEP}

    def _shrink(current):
        listed = _names(current.get(VISITOR_SHELL_ALERT_MARKER))
        left = [n for n in listed if n not in done]
        if current.get(VISITOR_SHELL_ALERT_MARKER) is None or left == listed:
            return {}
        return {VISITOR_SHELL_ALERT_MARKER: json.dumps(left)}

    try:
        db.update_settings_together([VISITOR_SHELL_ALERT_MARKER], _shrink)
    except Exception:  # noqa: BLE001 - the next boot files into the same rows
        logger.warning("[abilityai/trinity-enterprise#1624] could not update the visitor_shell alert record", exc_info=True)
    filed = sum(1 for o in outcomes.values() if o == platform_alerts.OBSERVED_CREATED)
    if filed:
        logger.info("[abilityai/trinity-enterprise#1624] filed %d visitor_shell alert(s)", filed)
    return outcomes
