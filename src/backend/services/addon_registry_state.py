"""ADDON-002 — what an admin has granted each add-on, and what follows from it.

State of a loaded add-on (`state_of`):

* `enabled` — gets events, hooks, inbound scopes, tools, pages;
* `disabled` — an admin turned it off;
* `pending_approval` — a v2 manifest declaring capabilities, never approved;
* `approval_stale` — approved, but the declared capabilities changed since;
* `incompatible` — outside its declared `trinity_version` range.

v1 manifests and capability-free v2 manifests are enabled until an admin
disables them (ADDON-001 behaviour). Grants live in ONE `system_settings`
row (`addon_grants`, a JSON document — no table), registered as a reserved
setting so the generic settings catch-all cannot write it around the audit.

The grant is bound to a **fingerprint** of what the add-on can do (its
capability declarations, base URL and token file — not its name or wording),
so a manifest that later asks for more is inert until approved again. For an
add-on with policy hooks the grant fingerprint also covers the admin's
per-hook **mode** (`enforce` / `observe`, `grant_fingerprint`): a new
approval observes every hook, enforcing is an explicit choice, and a mode that
was not approved (an edited grant row, a grant from before modes existed)
reads as `approval_stale`.

Reads are cached in-process for `GRANTS_TTL_SECONDS` (the hot paths — every
audit row, every agent start — ask `enabled_addons()`); a write invalidates
this process's cache at once and other workers within the TTL. A grant store
that cannot be read leaves every add-on that NEEDS a grant inert (fail closed)
while UI-only add-ons keep working.

Feature flow: docs/memory/feature-flows/addon-framework.md.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from pydantic import ValidationError

from models import (
    ADDON_CAPABILITY_FIELDS,
    ADDON_HOOK_MODES,
    AddonEventsSummary,
    AddonEventTypeSummary,
    AddonHealth,
    AddonHookObserved,
    AddonHookSummary,
    AddonManifest,
    AddonPanelSummary,
    AddonSummary,
    AddonToolSummary,
)
from services import addon_catalogue, addon_service
from services.addon_service import AddonError, LoadedAddon
from services.reserved_settings import register_reserved_setting
from utils.app_version import UNKNOWN_VERSION, resolve_release_version

logger = logging.getLogger(__name__)

GRANTS_KEY = "addon_grants"
GRANTS_TTL_SECONDS = 5.0
HEALTH_TIMEOUT_SECONDS = 2.0

register_reserved_setting(GRANTS_KEY, "PUT /api/addons/{id}/state")


# --- capabilities and fingerprint ---------------------------------------------

def capabilities(manifest: AddonManifest) -> List[str]:
    """The non-UI fields a manifest declares, in catalogue order."""
    out = []
    for name in ADDON_CAPABILITY_FIELDS:
        value = getattr(manifest, name, None)
        if name == "reports":
            if value is not None and value.publish:
                out.append(name)
        elif value:
            out.append(name)
    return out


def needs_grant(manifest: AddonManifest) -> bool:
    return bool(capabilities(manifest))


def fingerprint(manifest: AddonManifest) -> str:
    """sha256 over what the add-on can DO. Name, version and wording are left out."""
    doc = {
        "base_url": manifest.base_url,
        "token_file": manifest.token_file,
        **{name: _dump(getattr(manifest, name, None)) for name in ADDON_CAPABILITY_FIELDS},
    }
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def grant_fingerprint(manifest: AddonManifest, hook_modes: Optional[Dict[str, str]]) -> str:
    """What an approval binds: `fingerprint` plus, when the add-on has policy
    hooks, the mode approved for each (a site with no recorded mode reads as
    unapproved, so a pre-mode grant never matches). Hook-free add-ons keep the
    plain fingerprint, so their existing grants stay valid."""
    base = fingerprint(manifest)
    if not manifest.policy_hooks:
        return base
    modes = hook_modes if isinstance(hook_modes, dict) else {}
    doc = {"capabilities": base,
           "hook_modes": {h.site: modes.get(h.site) for h in manifest.policy_hooks}}
    raw = json.dumps(doc, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


def _dump(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, list):
        return [_dump(v) for v in value]
    if hasattr(value, "model_dump"):
        return value.model_dump(by_alias=True)
    return value


# --- compatibility -------------------------------------------------------------

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)")


def running_version() -> str:
    return resolve_release_version()


def _parse(version: str) -> Optional[Tuple[int, int, int]]:
    m = _SEMVER_RE.match(version.strip())
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


def version_satisfies(version: str, spec: str) -> bool:
    have = _parse(version)
    if have is None:
        return False
    for token in spec.split():
        op = token.rstrip("0123456789.")
        want = _parse(token[len(op):])
        if want is None:
            return False
        ok = {
            ">=": have >= want, ">": have > want, "<=": have <= want,
            "<": have < want, "==": have == want,
        }.get(op)
        if not ok:
            return False
    return True


def compatibility(manifest: AddonManifest) -> Tuple[bool, Optional[str]]:
    spec = manifest.trinity_version
    if not spec:
        return True, None
    version = running_version()
    if version == UNKNOWN_VERSION or _parse(version) is None:
        return True, f"Trinity's version is unknown ({version}); {spec!r} not checked"
    if version_satisfies(version, spec):
        return True, None
    return False, f"needs Trinity {spec}; this is {version}"


# --- the grant store -------------------------------------------------------------

def _read_grants_raw() -> Optional[str]:
    from database import db
    return db.get_setting_value(GRANTS_KEY)


def _write_grants_raw(value: str) -> None:
    from database import db
    db.set_setting(GRANTS_KEY, value)


_grants_cache: Tuple[float, Optional[Dict[str, Any]]] = (0.0, None)


def invalidate_cache() -> None:
    global _grants_cache
    _grants_cache = (0.0, None)


def _grants() -> Optional[Dict[str, Any]]:
    """The grant document, or None when the store cannot be read (fail closed)."""
    global _grants_cache
    at, cached = _grants_cache
    if cached is not None and time.monotonic() - at < GRANTS_TTL_SECONDS:
        return cached
    try:
        raw = _read_grants_raw()
        doc = json.loads(raw) if raw else {}
        if not isinstance(doc, dict):
            raise ValueError("addon_grants is not an object")
    except Exception as exc:  # noqa: BLE001 — any failure leaves grants unknown
        logger.warning("add-on grants unreadable, capabilities stay inert: %s", exc)
        return None
    _grants_cache = (time.monotonic(), doc)
    return doc


def _grant(addon_id: str) -> Tuple[Optional[Dict[str, Any]], bool]:
    """(grant entry or None, store readable)."""
    doc = _grants()
    if doc is None:
        return None, False
    entry = doc.get(addon_id)
    return (entry if isinstance(entry, dict) else None), True


# --- state -----------------------------------------------------------------------

def state_of(loaded: LoadedAddon) -> Tuple[str, Optional[str]]:
    m = loaded.manifest
    ok, reason = compatibility(m)
    if not ok:
        return "incompatible", reason
    entry, readable = _grant(m.id)
    if entry is not None and entry.get("enabled") is False:
        return "disabled", "disabled by an admin"
    if not needs_grant(m):
        return "enabled", None
    if not readable:
        return "pending_approval", "the grant store could not be read; capabilities stay off"
    if entry is None or not entry.get("enabled"):
        return "pending_approval", "an admin must approve this add-on's capabilities in Settings › Add-ons"
    if entry.get("fingerprint") != grant_fingerprint(m, entry.get("hook_modes")):
        if m.policy_hooks and not isinstance(entry.get("hook_modes"), dict):
            return "approval_stale", ("approve again to choose enforce or observe for each policy hook "
                                      "(this approval predates hook modes)")
        return "approval_stale", "the add-on's capabilities changed since they were approved; approve again"
    return "enabled", None


def is_enabled(loaded: LoadedAddon) -> bool:
    return state_of(loaded)[0] == "enabled"


def enabled_addons() -> List[LoadedAddon]:
    """Every loaded add-on in the `enabled` state, in id order. Never raises."""
    try:
        reg = addon_service.load_registry()
    except Exception as exc:  # noqa: BLE001
        logger.warning("add-on registry unreadable: %s", exc)
        return []
    return [reg.addons[i] for i in sorted(reg.addons) if is_enabled(reg.addons[i])]


def scopes(loaded: LoadedAddon) -> List[str]:
    if not is_enabled(loaded):
        return []
    m = loaded.manifest
    out = []
    if "emergency_stop" in m.platform:
        out.append("platform.emergency_stop")
    if m.reports is not None and m.reports.publish:
        out.append("reports.publish")
    return sorted(out)


def hook_mode(loaded: LoadedAddon, site: str) -> str:
    """The approved mode for the add-on's hook at `site`; observe unless enforce was approved."""
    entry, _ = _grant(loaded.manifest.id)
    mode = ((entry or {}).get("hook_modes") or {}).get(site)
    return "enforce" if mode == "enforce" else "observe"


def failure_mode_override(loaded: LoadedAddon, site: str) -> Optional[str]:
    entry, _ = _grant(loaded.manifest.id)
    override = ((entry or {}).get("hook_failure_modes") or {}).get(site)
    return override if override in ("fail_open", "fail_closed") else None


def effective_failure_mode(loaded: LoadedAddon, site: str) -> str:
    hook = next((h for h in loaded.manifest.policy_hooks if h.site == site), None)
    entry, _ = _grant(loaded.manifest.id)
    override = ((entry or {}).get("hook_failure_modes") or {}).get(site)
    if override in ("fail_open", "fail_closed"):
        return override
    if addon_catalogue.site_is_security(site):
        return "fail_closed"
    return hook.failure_mode if hook else "fail_closed"


def set_state(loaded: LoadedAddon, *, enabled: bool, actor: str,
              hook_failure_modes: Optional[Dict[str, str]] = None,
              hook_modes: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Record an admin's grant (or withdrawal). Returns the stored entry.

    `hook_modes` picks enforce / observe per declared hook site; a site left
    out is observed. Nothing carries over from an earlier grant: re-approving
    without a mode observes, so enforcing is always an explicit choice.
    """
    m = loaded.manifest
    if enabled:
        ok, reason = compatibility(m)
        if not ok:
            raise AddonError(409, f"cannot enable an incompatible add-on: {reason}")
    declared = {h.site for h in m.policy_hooks}
    modes = dict(hook_failure_modes or {})
    for site, mode in modes.items():
        if site not in declared:
            raise AddonError(422, f"{site}: this add-on declares no hook for that site")
        if mode not in ("fail_open", "fail_closed"):
            raise AddonError(422, f"{site}: failure mode must be fail_open or fail_closed")
    chosen = dict(hook_modes or {})
    for site, mode in chosen.items():
        if site not in declared:
            raise AddonError(422, f"{site}: this add-on declares no hook for that site")
        if mode not in ADDON_HOOK_MODES:
            raise AddonError(422, f"{site}: hook mode must be enforce or observe")
    resolved_modes = {h.site: chosen.get(h.site, "observe") for h in m.policy_hooks}
    try:
        raw = _read_grants_raw()
        doc = json.loads(raw) if raw else {}
        if not isinstance(doc, dict):
            doc = {}
    except Exception as exc:  # noqa: BLE001
        raise AddonError(503, f"the grant store cannot be read: {type(exc).__name__}")
    entry = {
        "enabled": bool(enabled),
        "fingerprint": grant_fingerprint(m, resolved_modes),
        "capabilities": capabilities(m),
        "hook_failure_modes": modes,
        "hook_modes": resolved_modes,
        "by": actor[:120],
        "at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
    }
    doc[m.id] = entry
    _write_grants_raw(json.dumps(doc, sort_keys=True))
    invalidate_cache()
    return entry


# --- health ---------------------------------------------------------------------

_health_cache: Dict[str, Tuple[float, AddonHealth]] = {}


def clear_health_cache() -> None:
    _health_cache.clear()


async def get_health(loaded: LoadedAddon, *, force: bool = False) -> Optional[AddonHealth]:
    """The add-on's health, cached for its declared interval. None if it declares none."""
    decl = loaded.manifest.health
    if decl is None:
        return None
    key = loaded.manifest.id
    hit = _health_cache.get(key)
    if hit and not force and time.monotonic() - hit[0] < decl.interval_seconds:
        return hit[1]
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    try:
        _, data = await addon_service._call(loaded, "GET", decl.path, actor="trinity:health",
                                            timeout=HEALTH_TIMEOUT_SECONDS)
        health = AddonHealth.model_validate(data if isinstance(data, dict) else {})
        health.checked_at = now
    except AddonError as exc:
        health = AddonHealth(status="down", message=exc.detail, checked_at=now)
    except ValidationError:
        health = AddonHealth(status="down", message="the add-on returned an invalid health answer", checked_at=now)
    _health_cache[key] = (time.monotonic(), health)
    return health


async def get_health_many(loaded: List[LoadedAddon]) -> Dict[str, Optional[AddonHealth]]:
    results = await asyncio.gather(*(get_health(a) for a in loaded))
    return {a.manifest.id: h for a, h in zip(loaded, results)}


# --- what the admin UI sees -------------------------------------------------------

def _observed_stats(addon_id: str, site: str) -> Dict[str, Any]:
    try:
        from services import addon_policy  # addon_policy imports this module
        return addon_policy.observed_stats(addon_id, site)
    except Exception:  # noqa: BLE001 — a summary never fails on counters
        return {}

def summarize_full(loaded: LoadedAddon, *, health: Optional[AddonHealth] = None,
                   event_stats: Optional[Dict[str, Any]] = None) -> AddonSummary:
    """ADDON-001's summary plus state, capabilities, hooks, events and health.

    Still no base_url, paths or token: the UI needs names and states only.
    """
    m = loaded.manifest
    base = addon_service.summarize(loaded)
    state, reason = state_of(loaded)
    stats = event_stats or {}
    return base.model_copy(update={
        "manifest_version": m.manifest_version,
        "state": state,
        "state_reason": reason,
        "trinity_version": m.trinity_version,
        "capabilities": capabilities(m),
        "scopes": scopes(loaded),
        "policy_hooks": [
            AddonHookSummary(
                site=h.site,
                timeout_ms=h.timeout_ms,
                declared_failure_mode=h.failure_mode,
                effective_failure_mode=effective_failure_mode(loaded, h.site),
                security=addon_catalogue.site_is_security(h.site),
                wired=addon_catalogue.site_wired(h.site),
                mode=hook_mode(loaded, h.site),
                failure_mode_override=failure_mode_override(loaded, h.site),
                observed=AddonHookObserved(**_observed_stats(m.id, h.site)),
            )
            for h in m.policy_hooks
        ],
        "events": AddonEventsSummary(
            types=[AddonEventTypeSummary(type=t, wired=addon_catalogue.event_wired(t)) for t in m.events.types],
            delivered=int(stats.get("delivered", 0)),
            failed=int(stats.get("failed", 0)),
            dropped=int(stats.get("dropped", 0)),
            last_error=stats.get("last_error"),
        ) if m.events else None,
        "agent_tools": [AddonToolSummary(name=t.name, description=t.description) for t in m.agent_tools],
        "agent_panels": [AddonPanelSummary(id=p.id, title=p.title, refresh_seconds=p.refresh_seconds)
                         for p in m.agent_panels],
        "has_health": m.health is not None,
        "health": health,
    })
