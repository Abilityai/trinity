"""ADDON-002 catalogues: which event types and hook sites exist, which are wired.

The names are validated in `models.py` (`ADDON_EVENT_TYPES`,
`ADDON_HOOK_SITES`); this module carries what the platform knows about each:
whether a producer / call site is wired in this build, and whether a hook site
is a security site (fail-closed by default whatever the manifest says).

Catalogues are append-only. A name is never renamed; a retired one stays here
with `wired=False`. Feature flow: docs/memory/feature-flows/addon-framework.md.
"""

from __future__ import annotations

from typing import Dict

from models import ADDON_EVENT_TYPES, ADDON_HOOK_SITES

# event type -> wired in this build
EVENT_TYPES: Dict[str, bool] = {
    "audit.recorded": True,      # PlatformAuditService.log, after the row is written
    "agent.started": True,       # end of lifecycle.start_agent_internal
    "execution.finished": True,  # event_dispatch_service._terminal_side_effects
    "ask.created": False,
    "attention.raised": False,
}

# hook site -> {security, wired}
HOOK_SITES: Dict[str, Dict[str, bool]] = {
    "agent.start": {"security": True, "wired": True},        # lifecycle.start_agent_internal, before any side effect
    "channel.outbound": {"security": False, "wired": True},  # ProactiveMessageService.send_message, before delivery
    "execution.dispatch": {"security": True, "wired": False},
    "credentials.inject": {"security": True, "wired": False},
}

assert tuple(EVENT_TYPES) == ADDON_EVENT_TYPES, "event catalogue out of step with models.ADDON_EVENT_TYPES"
assert tuple(HOOK_SITES) == ADDON_HOOK_SITES, "hook catalogue out of step with models.ADDON_HOOK_SITES"


def event_wired(event_type: str) -> bool:
    return EVENT_TYPES.get(event_type, False)


def site_wired(site: str) -> bool:
    return HOOK_SITES.get(site, {}).get("wired", False)


def site_is_security(site: str) -> bool:
    # An unknown site is treated as a security site: the safe default.
    return HOOK_SITES.get(site, {}).get("security", True)
