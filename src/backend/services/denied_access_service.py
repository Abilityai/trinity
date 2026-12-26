"""Files and tools only the agent's owner may use: the stored list and what the
platform side asks of it (trinity-enterprise#1636).

An agent's owner may keep some of its files and tools for themselves. The list
is stored in `agent_ownership.guardrails_config["denied_access"]` as
`{"seq", "paths", "tools"}`; the rules are in `services/denied_access.py`
(vendored into the agent image). Whom it binds is
`turn_tier_service.deny_list_binds`.

* **A stored list always binds.** Offering the setting is the affair of the
  module that serves its routes; nothing here asks whether it does.
* **A stored value that cannot be read binds as "everything"**
  (`denied_access.EVERYTHING`): the list only takes away, so losing it must not
  give.
"""
from __future__ import annotations

import logging
from typing import NamedTuple, Optional

from services import denied_access as rules

logger = logging.getLogger(__name__)

# Named instead of a revision for a list that cannot be read: no copy an agent
# holds has it.
UNKNOWN_REVISION = "unknown"
# The vendored module in the agent image, run the way the hooks are.
CONTAINER_COMMAND = ["/usr/local/bin/python3", "-I", "-S", "/opt/trinity/hooks/denied_access.py"]
# Inside the stored value: the container the list was last written into.
APPLIED_KEY = "applied_to"


class DeniedList(NamedTuple):
    """An agent's list. `readable` is False for a stored value nobody can read,
    whose paths are then `EVERYTHING`."""
    seq: int = 0
    paths: tuple = ()
    tools: tuple = ()
    readable: bool = True

    @property
    def active(self) -> bool:
        return bool(self.paths or self.tools)

    @property
    def revision(self) -> Optional[str]:
        """None without entries."""
        if not self.readable:
            return UNKNOWN_REVISION
        return rules.revision(self.paths, self.tools) if self.active else None

    def body(self) -> dict:
        """As the container's file holds it."""
        return {"seq": self.seq, "paths": list(self.paths), "tools": list(self.tools)}


_UNREADABLE = DeniedList(paths=(rules.EVERYTHING,), readable=False)


def stored(cfg) -> DeniedList:
    """The list in a parsed `guardrails_config`."""
    if cfg is None:
        return DeniedList()
    if not isinstance(cfg, dict):
        return _UNREADABLE
    held = cfg.get(rules.CONFIG_KEY)
    if held is None:
        return DeniedList()
    if not rules.shape_ok(held):
        seq = held.get("seq") if isinstance(held, dict) else None
        return _UNREADABLE._replace(seq=seq if isinstance(seq, int) and not isinstance(seq, bool) else 0)
    return DeniedList(held["seq"], tuple(held["paths"]), tuple(held["tools"]))


def container_holds(cfg, created_with, container) -> bool:
    """Does this container hold the stored list, as far as the platform can
    tell without asking it? Yes when it was created with exactly this list, or
    when the save wrote it into this very container."""
    held = stored(cfg)
    if held == stored(created_with if isinstance(created_with, dict) else {}):
        return True
    raw = cfg.get(rules.CONFIG_KEY) if isinstance(cfg, dict) else None
    container_id = getattr(container, "id", None)
    return bool(container_id) and isinstance(raw, dict) and raw.get(APPLIED_KEY) == container_id


def agent_list(db, agent_name: str) -> DeniedList:
    """The list stored for `agent_name`. Never raises: a row that cannot be
    read holds everything."""
    try:
        found = stored(db.get_guardrails_config(agent_name, strict=True))
    except Exception as e:  # noqa: BLE001 - fail closed
        logger.warning("event=denied_access_unreadable agent=%s reason=%s", agent_name, type(e).__name__)
        return _UNREADABLE
    if not found.readable:
        logger.warning("event=denied_access_unreadable agent=%s reason=malformed", agent_name)
    return found
