"""Instance branding writes — the navbar subtitle (NAV-SUBTITLE-001) and the
name/logos/favicon/accent (BRANDING-001, below). Every route is admin-only
through `require_admin` (agent keys refused) and audited.

NAV-SUBTITLE-001 — the ONE validated write path for the subtitle.

`PUT /api/settings/nav-subtitle`. A short plain-text co-branding line under the
"Trinity" name in the top bar. Validated here (`services.branding_service`) and
refused on the generic `/{key}` catch-all, so a value that would break the
one-line bar cannot reach the store. Admin-only through `require_admin`,
which also refuses agent keys carrying an admin owner's role (Invariant #8).

There is no read route of its own: the resolved value rides on the
unauthenticated `GET /api/auth/mode` the SPA already makes at start-up, and the
generic admin `GET /api/settings/nav_subtitle` still answers the stored row.
Registered BEFORE the catch-all (Invariant #4).
"""
import logging

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile

from dependencies import require_admin
from models import BrandingUpdate, NavSubtitleUpdate, User
from services import branding_service
from services.platform_audit_service import AuditEventType, platform_audit_service

logger = logging.getLogger(__name__)
router = APIRouter()


@router.put("/nav-subtitle")
async def set_nav_subtitle(
    body: NavSubtitleUpdate,
    request: Request,
    current_user: User = Depends(require_admin),
):
    """Set (or, with an empty value, clear) the navbar subtitle. Audited."""
    try:
        branding_service.set_nav_subtitle(body.value)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    value, source = branding_service.resolve_nav_subtitle()
    await platform_audit_service.log(
        event_type=AuditEventType.CONFIGURATION,
        event_action="nav_subtitle_change",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request.client else None,
        endpoint=request.scope.get("path", ""),
        request_id=getattr(request.state, "request_id", None),
        details={"setting": branding_service.NAV_SUBTITLE_KEY, "source": source},
    )
    return {
        "nav_subtitle": value,
        "source": source,
        "max_length": branding_service.NAV_SUBTITLE_MAX_CHARS,
    }


# --------------------------------------------------------------------------- #
# BRANDING-001 — name, texts, accent, logos, favicon
# --------------------------------------------------------------------------- #


async def _audit(request: Request, user: User, action: str, details: dict) -> None:
    await platform_audit_service.log(
        event_type=AuditEventType.CONFIGURATION,
        event_action=action,
        source="api",
        actor_user=user,
        actor_ip=request.client.host if request.client else None,
        endpoint=request.scope.get("path", ""),
        request_id=getattr(request.state, "request_id", None),
        details=details,
    )


@router.get("/branding")
async def get_branding_settings(current_user: User = Depends(require_admin)):
    """The editable view: stored values, effective values, sources, limits."""
    return branding_service.admin_branding()


@router.put("/branding")
async def set_branding(
    body: BrandingUpdate,
    request: Request,
    current_user: User = Depends(require_admin),
):
    """Replace the text fields and accent (an empty value clears one). Audited."""
    try:
        stored = branding_service.set_branding(body.model_dump())
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    await _audit(request, current_user, "branding_change",
                 {"setting": branding_service.BRANDING_KEY, "fields": sorted(stored)})
    return branding_service.admin_branding()


def _known_slot(slot: str) -> str:
    if slot not in branding_service.ASSET_SLOTS:
        raise HTTPException(status_code=404, detail=f"Unknown branding asset; expected one of {list(branding_service.ASSET_SLOTS)}")
    return slot


@router.put("/branding/assets/{slot}")
async def upload_branding_asset(
    slot: str,
    request: Request,
    file: UploadFile = File(...),
    current_user: User = Depends(require_admin),
):
    """Upload a logo or favicon (PNG, WebP, JPEG, ICO for the favicon, or a
    static SVG). Validated before anything is written. Audited."""
    _known_slot(slot)
    cap = branding_service.brand_assets.MAX_ASSET_BYTES
    data = await file.read(cap + 1)
    if len(data) > cap:
        raise HTTPException(status_code=413, detail="Branding images are limited to 512 KiB.")
    try:
        meta = branding_service.set_asset(slot, data)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    await _audit(request, current_user, "branding_asset_upload",
                 {"slot": slot, "content_type": meta["content_type"], "bytes": meta["bytes"], "sha256": meta["sha256"]})
    return branding_service.admin_branding()


@router.delete("/branding/assets/{slot}")
async def delete_branding_asset(
    slot: str,
    request: Request,
    current_user: User = Depends(require_admin),
):
    """Remove an uploaded asset (the branding directory's, if any, then applies). Audited."""
    _known_slot(slot)
    removed = branding_service.delete_asset(slot)
    await _audit(request, current_user, "branding_asset_delete", {"slot": slot, "removed": removed})
    return branding_service.admin_branding()
