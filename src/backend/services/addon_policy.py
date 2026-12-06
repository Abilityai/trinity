"""ADDON-002 §e — policy hooks: Trinity asks enabled add-ons allow / deny /
annotate at named sites before something happens.

* Sites and whether each is wired: `services/addon_catalogue.HOOK_SITES`.
  `evaluate` on an unknown or unwired site answers `no_hook_site` — never a
  silent allow a caller could mistake for a check.
* Subscribers: enabled add-ons that declare a hook for the site, asked in id
  order, each within its own `timeout_ms` (≤ 3 s). The first `deny` wins.
* A hook that errors, times out or answers something invalid takes its
  effective failure mode (`addon_registry_state.effective_failure_mode`:
  admin override, else fail-closed on a security site, else the manifest's).
* Decisions carry no mutation: an add-on can refuse, never rewrite.
* Audit: every deny, failure and annotate, plus every allow on `agent.start`
  (low volume, high value); other allows are not audited.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from services import addon_catalogue, addon_registry_state, addon_service
from services.addon_service import AddonError, LoadedAddon
from services.platform_audit_service import AuditEventType, platform_audit_service

logger = logging.getLogger(__name__)

REQUEST_VERSION = 1
AUDIT_ALLOW_SITES = frozenset({"agent.start"})
_MAX_ANNOTATIONS = 10


@dataclass
class Decision:
    outcome: str  # "allow" | "deny" | "no_hook_site"
    addon_id: Optional[str] = None
    reason: Optional[str] = None
    annotations: Dict[str, str] = field(default_factory=dict)


def _subscribers(site: str) -> List[LoadedAddon]:
    return [a for a in addon_registry_state.enabled_addons()
            if any(h.site == site for h in a.manifest.policy_hooks)]


def has_hooks(site: str) -> bool:
    """Cheap pre-check for call sites (no I/O beyond the registry). Never raises."""
    try:
        return addon_catalogue.site_wired(site) and bool(_subscribers(site))
    except Exception:  # noqa: BLE001
        return False


def _parse(data: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(data, dict):
        return None
    decision = data.get("decision")
    if decision not in ("allow", "deny", "annotate"):
        return None
    reason = data.get("reason")
    annotations = data.get("annotations") or {}
    if not isinstance(annotations, dict):
        return None
    clean = {str(k)[:60]: str(v)[:300] for k, v in list(annotations.items())[:_MAX_ANNOTATIONS]
             if isinstance(v, (str, int, float, bool))}
    return {"decision": decision, "reason": reason[:300] if isinstance(reason, str) else None,
            "annotations": clean}


async def _audit(loaded: LoadedAddon, site: str, subject: Dict[str, Any], details: Dict[str, Any]) -> None:
    await platform_audit_service.log(
        event_type=AuditEventType.AUTHORIZATION,
        event_action="addon_policy_decision",
        source="addon",
        actor_external_id=f"addon:{loaded.manifest.id}",
        target_type="agent" if subject.get("agent_name") else "addon",
        target_id=subject.get("agent_name") or loaded.manifest.id,
        details={"site": site, **details},
    )


async def evaluate(site: str, subject: Dict[str, Any]) -> Decision:
    """Ask every enabled subscriber of `site`. See the module docstring."""
    if site not in addon_catalogue.HOOK_SITES or not addon_catalogue.site_wired(site):
        return Decision(outcome="no_hook_site")
    subs = _subscribers(site)
    if not subs:
        return Decision(outcome="allow")
    annotations: Dict[str, str] = {}
    for loaded in subs:
        hook = next(h for h in loaded.manifest.policy_hooks if h.site == site)
        request = {"version": REQUEST_VERSION, "site": site, "request_id": str(uuid.uuid4()), "subject": subject}
        answer: Optional[Dict[str, Any]] = None
        error: Optional[str] = None
        try:
            # httpx applies `timeout` per phase (connect, each read), so an
            # add-on that drips its answer could hold the caller far longer;
            # wait_for makes timeout_ms a bound on the whole call.
            _, data = await asyncio.wait_for(
                addon_service._call(loaded, "POST", hook.path, actor="trinity:policy",
                                    body=request, timeout=hook.timeout_ms / 1000.0),
                timeout=hook.timeout_ms / 1000.0)
            answer = _parse(data)
            if answer is None:
                error = "invalid answer"
        except asyncio.TimeoutError:
            error = f"no answer within {hook.timeout_ms} ms"
        except AddonError as exc:
            error = exc.detail
        except Exception as exc:  # noqa: BLE001 — a broken hook is a failure, never a crash
            error = type(exc).__name__

        if answer is None:
            mode = addon_registry_state.effective_failure_mode(loaded, site)
            await _audit(loaded, site, subject, {"decision": "error", "reason": error, "failure_mode": mode})
            if mode == "fail_closed":
                return Decision(outcome="deny", addon_id=loaded.manifest.id,
                                reason=f"add-on {loaded.manifest.id} did not give a decision ({error}); "
                                       "its hook fails closed")
            continue

        if answer["decision"] == "deny":
            await _audit(loaded, site, subject, {"decision": "deny", "reason": answer["reason"]})
            return Decision(outcome="deny", addon_id=loaded.manifest.id,
                            reason=answer["reason"] or "refused")
        if answer["decision"] == "annotate":
            annotations.update(answer["annotations"])
            await _audit(loaded, site, subject, {"decision": "annotate", "reason": answer["reason"],
                                                 "annotations": answer["annotations"]})
        elif site in AUDIT_ALLOW_SITES:
            await _audit(loaded, site, subject, {"decision": "allow", "reason": answer["reason"]})
    return Decision(outcome="allow", annotations=annotations)
