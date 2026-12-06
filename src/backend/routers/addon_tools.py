# mcp: addon_tools.ts (list_addon_tools, call_addon_tool)
"""ADDON-002 §f — tools installed add-ons offer to agents.

Agent principals only (an agent-scoped key): a person uses the add-on's page.
Only enabled add-ons are listed or callable. Arguments are validated against
the tool's declared schema before anything is sent; the add-on receives the
agent name Trinity verified from the key (`X-Trinity-Agent`), never one the
agent supplied, and makes its own per-agent decision. Every call is audited
(argument values are not).
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException

from dependencies import get_current_user
from models import AddonToolCall, AddonToolList, AddonToolListItem, AddonToolResult, User
from services import addon_registry_state, addon_service
from services.platform_audit_service import AuditEventType, platform_audit_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/addon-tools", tags=["addon-tools"])


def _agent_of(user: User) -> str:
    agent = getattr(user, "agent_name", None)
    if not agent:
        raise HTTPException(status_code=403, detail="add-on tools are called by agents, with their own key")
    return agent


@router.get("", response_model=AddonToolList)
async def list_addon_tools(current_user: User = Depends(get_current_user)) -> AddonToolList:
    _agent_of(current_user)
    items = []
    for loaded in addon_registry_state.enabled_addons():
        for tool in loaded.manifest.agent_tools:
            items.append(AddonToolListItem(addon=loaded.manifest.id, addon_name=loaded.manifest.name,
                                           name=tool.name, description=tool.description,
                                           input_schema=tool.input_schema))
    return AddonToolList(tools=items)


@router.post("/{addon_id}/{tool_name}", response_model=AddonToolResult)
async def call_addon_tool(addon_id: str, tool_name: str, body: AddonToolCall,
                          current_user: User = Depends(get_current_user)) -> AddonToolResult:
    agent = _agent_of(current_user)
    status = 500
    ok = None
    try:
        loaded = addon_service.load_registry().addons.get(addon_id)
        if loaded is None or not addon_registry_state.is_enabled(loaded):
            raise addon_service.AddonError(404, f"add-on {addon_id!r} is not installed or not enabled")
        result = await addon_service.call_tool(loaded, tool_name, body.arguments, agent)
        status, ok = 200, result.ok
        return result
    except addon_service.AddonError as exc:
        status = exc.status_code
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    finally:
        await platform_audit_service.log(
            event_type=AuditEventType.MCP_OPERATION,
            event_action="addon_tool_call",
            source="mcp",
            actor_user=current_user,
            actor_agent_name=agent,
            target_type="addon",
            target_id=addon_id,
            endpoint=f"/api/addon-tools/{addon_id}/{tool_name}",
            details={"addon": addon_id, "tool": tool_name, "ok": ok, "status": status,
                     "argument_keys": sorted(body.arguments)},
        )
