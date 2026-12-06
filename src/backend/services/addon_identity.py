"""ADDON-002 §b — the add-on principal (`addon:<id>`) and its derived keys.

One secret is provisioned per add-on: the token file Trinity already reads to
call it (ADDON-001). Three keys are derived from it with HMAC-SHA256 so each
direction has its own value and rotating the token file rotates all three:

* the token itself — Trinity → add-on `Authorization: Bearer` (ADDON-001);
* `inbound_key` = HMAC(token, "trinity-addon-inbound-v1") — add-on → Trinity;
* `event_key`   = HMAC(token, "trinity-addon-events-v1")  — event signatures.

The inbound dependency deliberately does NOT go through `get_current_user`:
an add-on is never a user, so no user, owner or admin gate can see it. Scopes
come from `addon_registry_state.scopes` (granted capabilities) only.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
from dataclasses import dataclass
from typing import List, Optional

from fastapi import HTTPException, Request

from services import addon_registry_state, addon_service
from services.addon_service import AddonError, LoadedAddon
from services.platform_audit_service import AuditEventType, platform_audit_service

logger = logging.getLogger(__name__)

INBOUND_LABEL = "trinity-addon-inbound-v1"
EVENTS_LABEL = "trinity-addon-events-v1"


def derive(token: str, label: str) -> str:
    return hmac.new(token.encode("utf-8"), label.encode("utf-8"), hashlib.sha256).hexdigest()


def _token(loaded: LoadedAddon) -> Optional[str]:
    try:
        return addon_service.read_token(loaded)
    except AddonError:
        return None


def inbound_key(loaded: LoadedAddon) -> Optional[str]:
    token = _token(loaded)
    return derive(token, INBOUND_LABEL) if token else None


def event_key(loaded: LoadedAddon) -> Optional[str]:
    token = _token(loaded)
    return derive(token, EVENTS_LABEL) if token else None


def sign_event(key: str, timestamp: int, body: bytes) -> str:
    mac = hmac.new(key.encode("utf-8"), f"{timestamp}.".encode("utf-8") + body, hashlib.sha256)
    return "v1=" + mac.hexdigest()


@dataclass(frozen=True)
class AddonPrincipal:
    id: str
    loaded: LoadedAddon
    scopes: List[str]

    @property
    def actor(self) -> str:
        return f"addon:{self.id}"


async def _audit_refusal(addon_id: str, request: Request, status: int, reason: str, scope: Optional[str]) -> None:
    await platform_audit_service.log(
        event_type=AuditEventType.AUTHORIZATION,
        event_action="addon_api_refused",
        source="addon",
        actor_external_id=f"addon:{addon_id}",
        target_type="addon",
        target_id=addon_id,
        endpoint=request.scope.get("path"),  # #3102: the routed path, not the Host-derived URL
        details={"status": status, "reason": reason, "scope": scope},
    )


async def authenticate(request: Request, scope: Optional[str] = None) -> AddonPrincipal:
    """Resolve the calling add-on; 401 for bad credentials, 403 for a missing scope."""
    addon_id = (request.headers.get("x-trinity-addon") or "").strip()
    auth = request.headers.get("authorization") or ""
    presented = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not addon_id or not presented:
        raise HTTPException(status_code=401, detail="add-on credentials required")
    loaded = addon_service.load_registry().addons.get(addon_id)
    if loaded is None:
        # Unknown id: not audited (an attacker could fill the log with ids).
        raise HTTPException(status_code=401, detail="add-on credentials refused")
    expected = inbound_key(loaded)
    if not expected or not hmac.compare_digest(expected, presented):
        await _audit_refusal(addon_id, request, 401, "bad credentials", scope)
        raise HTTPException(status_code=401, detail="add-on credentials refused")
    state, reason = addon_registry_state.state_of(loaded)
    if state != "enabled":
        await _audit_refusal(addon_id, request, 403, state, scope)
        raise HTTPException(status_code=403, detail=f"add-on is {state}: {reason}")
    scopes = addon_registry_state.scopes(loaded)
    if scope is not None and scope not in scopes:
        await _audit_refusal(addon_id, request, 403, "missing scope", scope)
        raise HTTPException(status_code=403, detail=f"add-on lacks scope {scope!r}")
    return AddonPrincipal(id=addon_id, loaded=loaded, scopes=scopes)


def require_addon_scope(scope: Optional[str] = None):
    """FastAPI dependency factory: `Depends(require_addon_scope("reports.publish"))`."""
    async def dependency(request: Request) -> AddonPrincipal:
        return await authenticate(request, scope)
    return dependency
