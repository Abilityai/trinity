# mcp: none — the add-on principal's own API; add-ons are not MCP clients and agents never call it
"""ADDON-002 — the API an installed add-on calls, as `addon:<id>`.

Authenticated by `services/addon_identity.require_addon_scope` (a key derived
from the add-on's token file), never by `get_current_user`: an add-on is not
a user and no user/admin gate accepts it. Scopes come from the capabilities an
admin granted. Every call is audited with the add-on id.

Feature flow: docs/memory/feature-flows/addon-framework.md (§b, §g, §h).
"""

from __future__ import annotations

import asyncio
import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request

from database import db
from models import (
    REPORT_PAYLOAD_MAX_BYTES,
    AddonEmergencyStop,
    AddonEmergencyStopResult,
    AddonReportPublish,
    AddonWhoami,
    Report,
)
from services import fleet_ops_service, rate_limiter, report_service
from services.addon_identity import AddonPrincipal, require_addon_scope
from services.platform_audit_service import AuditEventType, platform_audit_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/addon-api/v1", tags=["addon-api"])


@router.get("/whoami", response_model=AddonWhoami)
async def whoami(principal: AddonPrincipal = Depends(require_addon_scope())) -> AddonWhoami:
    return AddonWhoami(id=principal.id, scopes=principal.scopes)


REPORT_RATE_LIMIT = 30          # per add-on per minute
EMERGENCY_STOP_WINDOW = 60      # one stop per add-on per minute


def addon_report_type(addon_id: str, report_type: str) -> str:
    """`addon.<id>.<type>` — the origin stays visible wherever the report is shown."""
    return f"addon.{addon_id.replace('-', '_')}.{report_type}"


@router.post("/reports", response_model=Report, status_code=201)
async def publish_report(body: AddonReportPublish, request: Request,
                         principal: AddonPrincipal = Depends(require_addon_scope("reports.publish"))):
    """§g: publish a report onto an existing agent, as the add-on."""
    status = 500
    report_type = addon_report_type(principal.id, body.report_type)
    try:
        rate_limiter.enforce(f"addon_report:{principal.id}", REPORT_RATE_LIMIT, 60,
                             detail="Report rate limit exceeded for this add-on.")
        if len(json.dumps(body.payload).encode("utf-8")) > REPORT_PAYLOAD_MAX_BYTES:
            raise HTTPException(status_code=413, detail=f"payload exceeds {REPORT_PAYLOAD_MAX_BYTES} bytes")
        if not await asyncio.to_thread(db.get_agent_owner, body.agent_name):
            raise HTTPException(status_code=404, detail="agent not found")
        report = await report_service.create_report(
            agent_name=body.agent_name,
            user_id=None,
            report_type=report_type,
            title=body.title,
            payload=body.payload,
            display_hint=body.display_hint,
        )
        status = 201
        return report
    except HTTPException as exc:
        status = exc.status_code
        raise
    finally:
        await platform_audit_service.log(
            event_type=AuditEventType.CONFIGURATION,
            event_action="addon_report_publish",
            source="addon",
            actor_external_id=principal.actor,
            target_type="agent",
            target_id=body.agent_name,
            endpoint=request.scope.get("path"),  # #3102: the routed path
            details={"addon": principal.id, "scope": "reports.publish", "report_type": report_type, "status": status},
        )


@router.post("/emergency-stop", response_model=AddonEmergencyStopResult)
async def emergency_stop(body: AddonEmergencyStop, request: Request,
                         principal: AddonPrincipal = Depends(require_addon_scope("platform.emergency_stop"))):
    """§h: the admin emergency stop, requested by an add-on. No inbound resume exists."""
    status = 500
    results = None
    try:
        rate_limiter.enforce(f"addon_emergency_stop:{principal.id}", 1, EMERGENCY_STOP_WINDOW,
                             detail="An emergency stop from this add-on ran within the last minute.")
        results = await fleet_ops_service.emergency_stop_core(body.system_prefix)
        status = 200
        return AddonEmergencyStopResult(
            schedules_paused=results["schedules_paused"],
            agents_stopped=results["agents_stopped"],
            errors=results["errors"] or None,
        )
    except HTTPException as exc:
        status = exc.status_code
        raise
    finally:
        await platform_audit_service.log(
            event_type=AuditEventType.SYSTEM,
            event_action="emergency_stop",
            source="addon",
            actor_external_id=principal.actor,
            target_type="addon",
            target_id=principal.id,
            endpoint=request.scope.get("path"),  # #3102: the routed path
            details={
                "addon": principal.id,
                "scope": "platform.emergency_stop",
                "reason": body.reason,
                "system_prefix": body.system_prefix,
                "schedules_paused": (results or {}).get("schedules_paused"),
                "agents_stopped": (results or {}).get("agents_stopped"),
                "errors": (results or {}).get("errors") or None,
                "status": status,
            },
        )
