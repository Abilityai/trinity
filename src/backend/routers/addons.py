# mcp: none — admin-only operator surface (ADDON-001): settings writes and actions are grants (human-only), and panel reads render data the add-on already serves; there is nothing for an agent to call here
"""Add-on surface (ADDON-001).

`/api/addons` lists the add-ons installed through manifests in
`TRINITY_ADDONS_DIR` and proxies the four things a manifest may declare —
panels, settings read, settings write, actions — to the add-on, through
`services/addon_service.py`, which builds every upstream URL from the manifest
alone. Every route is `require_admin`, which also refuses agent and connector
keys (Invariant #8). Settings writes and actions are audited with the keys
written (never the values) or the action id, and the status the add-on gave.
"""

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Query

from database import db

from dependencies import require_admin
from models import (
    AddonActionRequest,
    AddonHealth,
    AddonStateWrite,
    AddonSummary,
    AddonActionResult,
    AddonListResponse,
    AddonPanelResponse,
    AddonSettingsResponse,
    AddonSettingsWrite,
    User,
)
from services import addon_events, addon_registry_state, addon_service
from services.platform_audit_service import AuditEventType, platform_audit_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/addons", tags=["addons"])


def _http(exc: addon_service.AddonError) -> HTTPException:
    return HTTPException(status_code=exc.status_code, detail=exc.detail)


def _addon(addon_id: str) -> addon_service.LoadedAddon:
    try:
        return addon_service.get_addon(addon_id)
    except addon_service.AddonError as exc:
        raise _http(exc)


def _enabled_addon(addon_id: str) -> addon_service.LoadedAddon:
    """ADDON-002: pages, settings and actions belong to an enabled add-on only."""
    loaded = _addon(addon_id)
    state, reason = addon_registry_state.state_of(loaded)
    if state != "enabled":
        raise HTTPException(status_code=409, detail=f"add-on is {state}: {reason}")
    return loaded


def _event_stats(addon_id: str) -> dict:
    return addon_events.stats(addon_id)


@router.get("", response_model=AddonListResponse)
async def list_addons(current_user: User = Depends(require_admin)) -> AddonListResponse:
    reg = addon_service.load_registry()
    loaded = list(reg.addons.values())
    health = await addon_registry_state.get_health_many(loaded)
    return AddonListResponse(
        addons=[
            addon_registry_state.summarize_full(a, health=health.get(a.manifest.id),
                                                event_stats=_event_stats(a.manifest.id))
            for a in loaded
        ],
        errors=reg.errors,
    )


@router.put("/{addon_id}/state", response_model=AddonSummary)
async def put_addon_state(addon_id: str, body: AddonStateWrite, current_user: User = Depends(require_admin)):
    """Enable (approve the declared capabilities) or disable an add-on. Audited."""
    loaded = _addon(addon_id)
    status = 500
    entry: dict = {}
    try:
        entry = addon_registry_state.set_state(loaded, enabled=body.enabled, actor=current_user.username,
                                               hook_failure_modes=body.hook_failure_modes,
                                               hook_modes=body.hook_modes)
        status = 200
    except addon_service.AddonError as exc:
        status = exc.status_code
        raise _http(exc)
    finally:
        await platform_audit_service.log(
            event_type=AuditEventType.CONFIGURATION,
            event_action="addon_state_change",
            source="api",
            actor_user=current_user,
            target_type="addon",
            target_id=addon_id,
            endpoint=f"/api/addons/{addon_id}/state",
            details={
                "enabled": body.enabled,
                "fingerprint": addon_registry_state.fingerprint(loaded.manifest),
                "capabilities": addon_registry_state.capabilities(loaded.manifest),
                "hook_failure_modes": body.hook_failure_modes or {},
                # The modes as stored (a site left out is observe) and what the grant binds.
                "hook_modes": entry.get("hook_modes", body.hook_modes or {}),
                "grant_fingerprint": entry.get("fingerprint"),
                "status": status,
            },
        )
    health = await addon_registry_state.get_health(loaded)
    return addon_registry_state.summarize_full(loaded, health=health, event_stats=_event_stats(addon_id))


@router.get("/{addon_id}/health", response_model=AddonHealth)
async def get_addon_health(addon_id: str, current_user: User = Depends(require_admin)):
    """Re-read the add-on's health now (any state: health is how an admin decides to enable)."""
    loaded = _addon(addon_id)
    health = await addon_registry_state.get_health(loaded, force=True)
    if health is None:
        raise HTTPException(status_code=404, detail="this add-on declares no health check")
    return health


@router.get("/{addon_id}/panels/{panel_id}", response_model=AddonPanelResponse)
async def get_addon_panel(addon_id: str, panel_id: str, current_user: User = Depends(require_admin)):
    loaded = _enabled_addon(addon_id)
    try:
        return await addon_service.fetch_panel(loaded, panel_id, actor=current_user.username)
    except addon_service.AddonError as exc:
        raise _http(exc)


@router.get("/{addon_id}/agent-panels/{panel_id}", response_model=AddonPanelResponse)
async def get_addon_agent_panel(addon_id: str, panel_id: str, agent: str = Query(..., min_length=1, max_length=64),
                                current_user: User = Depends(require_admin)):
    """ADDON-002 §c: a per-agent panel. The agent must exist; its name goes as a header."""
    loaded = _enabled_addon(addon_id)
    if not await asyncio.to_thread(db.get_agent_owner, agent):
        raise HTTPException(status_code=404, detail="agent not found")
    try:
        return await addon_service.fetch_agent_panel(loaded, panel_id, agent, actor=current_user.username)
    except addon_service.AddonError as exc:
        raise _http(exc)


@router.get("/{addon_id}/settings", response_model=AddonSettingsResponse, response_model_by_alias=True)
async def get_addon_settings(addon_id: str, current_user: User = Depends(require_admin)):
    loaded = _enabled_addon(addon_id)
    try:
        return await addon_service.fetch_settings(loaded, actor=current_user.username)
    except addon_service.AddonError as exc:
        raise _http(exc)


@router.put("/{addon_id}/settings", response_model=AddonSettingsResponse, response_model_by_alias=True)
async def put_addon_settings(addon_id: str, body: AddonSettingsWrite, current_user: User = Depends(require_admin)):
    loaded = _enabled_addon(addon_id)
    status = 500  # until the call returns: an unexpected failure is never audited as a success
    try:
        result = await addon_service.write_settings(loaded, body.values, actor=current_user.username)
        status = 200
        return result
    except addon_service.AddonError as exc:
        status = exc.status_code
        raise _http(exc)
    finally:
        await platform_audit_service.log(
            event_type=AuditEventType.CONFIGURATION,
            event_action="addon_settings_change",
            source="api",
            actor_user=current_user,
            target_type="addon",
            target_id=addon_id,
            endpoint=f"/api/addons/{addon_id}/settings",
            details={"keys": sorted(body.values), "status": status},
        )


@router.post("/{addon_id}/actions/{action_id}", response_model=AddonActionResult)
async def post_addon_action(addon_id: str, action_id: str, body: AddonActionRequest,
                            current_user: User = Depends(require_admin)):
    loaded = _enabled_addon(addon_id)
    status = 500  # until the call returns: an unexpected failure is never audited as a success
    try:
        result = await addon_service.run_action(loaded, action_id, body.confirm, actor=current_user.username)
        status = 200
        return result
    except addon_service.AddonError as exc:
        status = exc.status_code
        raise _http(exc)
    finally:
        await platform_audit_service.log(
            event_type=AuditEventType.CONFIGURATION,
            event_action="addon_action",
            source="api",
            actor_user=current_user,
            target_type="addon",
            target_id=addon_id,
            endpoint=f"/api/addons/{addon_id}/actions/{action_id}",
            details={"action": action_id, "status": status},
        )
