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

import logging

from fastapi import APIRouter, Depends, HTTPException

from dependencies import require_admin
from models import (
    AddonActionRequest,
    AddonActionResult,
    AddonListResponse,
    AddonPanelResponse,
    AddonSettingsResponse,
    AddonSettingsWrite,
    User,
)
from services import addon_service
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


@router.get("", response_model=AddonListResponse)
async def list_addons(current_user: User = Depends(require_admin)) -> AddonListResponse:
    reg = addon_service.load_registry()
    return AddonListResponse(
        addons=[addon_service.summarize(a) for a in reg.addons.values()],
        errors=reg.errors,
    )


@router.get("/{addon_id}/panels/{panel_id}", response_model=AddonPanelResponse)
async def get_addon_panel(addon_id: str, panel_id: str, current_user: User = Depends(require_admin)):
    loaded = _addon(addon_id)
    try:
        return await addon_service.fetch_panel(loaded, panel_id, actor=current_user.username)
    except addon_service.AddonError as exc:
        raise _http(exc)


@router.get("/{addon_id}/settings", response_model=AddonSettingsResponse, response_model_by_alias=True)
async def get_addon_settings(addon_id: str, current_user: User = Depends(require_admin)):
    loaded = _addon(addon_id)
    try:
        return await addon_service.fetch_settings(loaded, actor=current_user.username)
    except addon_service.AddonError as exc:
        raise _http(exc)


@router.put("/{addon_id}/settings", response_model=AddonSettingsResponse, response_model_by_alias=True)
async def put_addon_settings(addon_id: str, body: AddonSettingsWrite, current_user: User = Depends(require_admin)):
    loaded = _addon(addon_id)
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
    loaded = _addon(addon_id)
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
