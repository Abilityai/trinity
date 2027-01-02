# mcp: none — the owner's own model provider is a grant, not a use (Invariant #8): owner-only and person-only, so no agent key reaches it
"""The owner's own model provider for an OpenCode agent (trinity-enterprise#1385).

``GET`` / ``PUT`` / ``DELETE /api/agents/{name}/opencode-provider``. The owner
or an admin, as a person: ``OwnedAgentByName`` answers a user the agent is
only shared with exactly as for an agent that does not exist (the uniform
404), and ``require_person`` refuses the agent's own key, a connector key and
the system key. The agent must not be the one that decides where its own model
calls go, nor at which account of a built-in provider
(trinity-enterprise#1914). Logic lives in ``services/agent_opencode_provider_service.py``.
"""
import asyncio
import logging

from database import db
from dependencies import CurrentUser, OwnedAgentByName, require_person
from fastapi import APIRouter, Depends, HTTPException
from models import AgentOpenCodeProviderUpdate
from services import agent_opencode_provider_service as owner_provider
from services.docker_service import get_agent_container
from services.platform_audit_service import AuditEventType, platform_audit_service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/agents", tags=["agents"])


def _runtime_and_running(agent_name: str) -> tuple:
    """``(runtime or None, running)``. The record first; the container's label
    when the record has none."""
    recorded = db.get_recorded_runtime(agent_name)
    container = get_agent_container(agent_name)
    runtime = recorded[0] if recorded else None
    if runtime is None and container is not None:
        try:
            runtime = (container.labels or {}).get("trinity.agent-runtime")
        except Exception:  # noqa: BLE001
            runtime = None
    running = container is not None and getattr(container, "status", None) == "running"
    return runtime, running


def _body(agent_name: str, provider, *, runtime, running: bool) -> dict:
    # Both names are about an address of the owner's own; a built-in provider
    # keeps its own key names (`builtin_providers[].credentials`).
    address_id = provider["id"] if provider and "base_url" in provider else None
    return {
        "agent_name": agent_name,
        "provider": provider,
        "env_name": owner_provider.env_name(address_id) if address_id else None,
        "key_env_name": owner_provider.key_env_name(address_id) if address_id else None,
        "builtin_providers": owner_provider.builtin_providers(),
        "applies": (runtime or "").strip().lower() == "opencode",
        "running": running,
    }


async def _audit(current_user, agent_name: str, action: str, provider) -> None:
    try:
        await platform_audit_service.log(
            event_type=AuditEventType.CONFIGURATION,
            event_action=action,
            source="api",
            actor_user=current_user,
            target_type="agent",
            target_id=agent_name,
            details={"opencode_provider": provider},
        )
    except Exception:
        logger.debug("[ent#1385] owner-provider audit log failed", exc_info=True)


@router.get("/{agent_name}/opencode-provider", dependencies=[Depends(require_person)])
async def get_agent_opencode_provider(agent_name: OwnedAgentByName, current_user: CurrentUser):
    """The agent's own provider, or ``provider: null``."""
    provider = await asyncio.to_thread(owner_provider.get, agent_name)
    runtime, running = await asyncio.to_thread(_runtime_and_running, agent_name)
    return _body(agent_name, provider, runtime=runtime, running=running)


@router.put("/{agent_name}/opencode-provider", dependencies=[Depends(require_person)])
async def set_agent_opencode_provider(
    agent_name: OwnedAgentByName,
    body: AgentOpenCodeProviderUpdate,
    current_user: CurrentUser,
):
    """Set the agent's own provider. It reaches the agent's container when the
    agent is next started from stopped (``restart_required``)."""
    runtime, running = await asyncio.to_thread(_runtime_and_running, agent_name)
    if runtime is not None and runtime.strip().lower() != "opencode":
        raise HTTPException(status_code=409, detail={
            "code": "opencode_provider_wrong_runtime",
            "message": "Only an agent on the OpenCode runtime uses its own model provider.",
        })
    try:
        provider = owner_provider.validate(body.id, body.base_url, body.settings)
    except owner_provider.OpenCodeProviderRefused as exc:
        raise HTTPException(status_code=400, detail={
            "code": "opencode_provider_refused", "field": exc.field, "message": exc.message,
        })
    if not await asyncio.to_thread(db.set_agent_opencode_provider, agent_name, provider):
        raise HTTPException(status_code=404, detail="Agent not found")
    await _audit(current_user, agent_name, "set_opencode_provider", provider)
    return {**_body(agent_name, provider, runtime=runtime, running=running), "restart_required": running}


@router.delete("/{agent_name}/opencode-provider", dependencies=[Depends(require_person)])
async def clear_agent_opencode_provider(agent_name: OwnedAgentByName, current_user: CurrentUser):
    """Remove the agent's own provider, from the next cold start on. With no
    address its turns there are refused by name; with no account they use the
    container's value or the provider's default, and are refused when only the
    agent's `.env` has one."""
    runtime, running = await asyncio.to_thread(_runtime_and_running, agent_name)
    previous = await asyncio.to_thread(owner_provider.get, agent_name)
    if not await asyncio.to_thread(db.set_agent_opencode_provider, agent_name, None):
        raise HTTPException(status_code=404, detail="Agent not found")
    if previous:
        await _audit(current_user, agent_name, "clear_opencode_provider", previous)
    return {**_body(agent_name, None, runtime=runtime, running=running),
            "restart_required": running and previous is not None}
