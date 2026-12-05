"""The navbar subtitle — the ONE validated write path (NAV-SUBTITLE-001).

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

from fastapi import APIRouter, Depends, HTTPException, Request

from dependencies import require_admin
from models import NavSubtitleUpdate, User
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
