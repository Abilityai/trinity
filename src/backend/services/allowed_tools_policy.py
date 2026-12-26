"""Is a run's allowed-tools list sent to the agent? (abilityai/trinity-enterprise#1396)

A run can carry an allow list of tools (``allowed_tools``): a schedule, loop,
reminder or fan-out an owner narrowed, a frozen skill-gate approval, and a
visitor's Slack, Telegram or WhatsApp turn, which gets ``channel_allowed_tools``
(default ``WebSearch,WebFetch``) from the message router. Until #1396 no runtime
applied it: Claude Code got ``--allowedTools`` under
``--dangerously-skip-permissions`` (which only pre-approves), Gemini got
``--allowed-tools`` under ``--yolo``, and OpenCode and Codex logged that they
ignore it. The agent server now applies a list it receives, or refuses a run it
cannot confine (see ``docker/base-image/agent_server/services/tool_allowlist.py``).

Applying it changes what agents that exist today do. A channel agent whose
senders run its scripts through Slack without signing in, or in a Slack channel,
stops doing that under the default list,
and a schedule that was narrowed on a form that never applied it runs with less
than it has had. How existing agents move over is a product decision that has
not been made, so it is ONE switch, read here and nowhere else:

* ``ENFORCEMENT_SETTING`` (system setting ``allowed_tools_enforcement``),
  default ``ENFORCEMENT_DEFAULT``.
* ``off`` (the default): the list is not sent to the agent. That is exactly
  what ran before #1396, because no runtime applied the list.
* ``on``: the list is sent, and the agent applies it or refuses the run.

The two places that hand a run to an agent call ``for_agent`` (the push
payload in ``task_execution_service`` and the pull claim envelope in
``pull_coordination_service``), so a run cannot reach an agent past it.
"""
from __future__ import annotations

import logging
from typing import List, Optional

logger = logging.getLogger(__name__)

ENFORCEMENT_SETTING = "allowed_tools_enforcement"
# The open decision (abilityai/trinity-enterprise#1396). "off" keeps every
# existing agent as it is; change it only with that ruling.
ENFORCEMENT_DEFAULT = "off"
_ON_VALUES = frozenset({"on", "true", "1"})


def enforcement_on() -> bool:
    """Is the allowed-tools list applied on this instance?

    An unreadable setting reads as the default, so a database fault never
    changes what a run may do."""
    try:
        # Read at call time, the same row `settings_service.get_setting` reads.
        from database import db

        raw = db.get_setting_value(ENFORCEMENT_SETTING, ENFORCEMENT_DEFAULT)
    except Exception as exc:  # noqa: BLE001 - fall back to the default
        logger.warning(f"event=allowed_tools_enforcement_unreadable error={type(exc).__name__}")
        raw = ENFORCEMENT_DEFAULT
    return str(raw or "").strip().lower() in _ON_VALUES


def for_agent(allowed_tools: Optional[List[str]]) -> Optional[List[str]]:
    """The allow list to send with a run: the list itself when enforcement is
    on, else ``None`` (the run is not narrowed, as before #1396)."""
    if not allowed_tools:
        return allowed_tools
    if enforcement_on():
        return list(allowed_tools)
    logger.info(
        f"event=allowed_tools_not_applied count={len(allowed_tools)} "
        f"setting={ENFORCEMENT_SETTING}"
    )
    return None
