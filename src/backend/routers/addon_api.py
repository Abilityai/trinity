# mcp: none — the add-on principal's own API; add-ons are not MCP clients and agents never call it
"""ADDON-002 — the API an installed add-on calls, as `addon:<id>`.

Authenticated by `services/addon_identity.require_addon_scope` (a key derived
from the add-on's token file), never by `get_current_user`: an add-on is not
a user and no user/admin gate accepts it. Scopes come from the capabilities an
admin granted. Every call is audited with the add-on id.

Feature flow: docs/memory/feature-flows/addon-framework.md (§b, §g, §h).
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends

from models import AddonWhoami
from services.addon_identity import AddonPrincipal, require_addon_scope
from services.platform_audit_service import AuditEventType, platform_audit_service  # noqa: F401 — used by later routes

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/addon-api/v1", tags=["addon-api"])


@router.get("/whoami", response_model=AddonWhoami)
async def whoami(principal: AddonPrincipal = Depends(require_addon_scope())) -> AddonWhoami:
    return AddonWhoami(id=principal.id, scopes=principal.scopes)
