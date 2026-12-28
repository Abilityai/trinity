# mcp: connector.ts (list_playbooks / run_playbook read /connector/playbooks; a run that outlasts the call reads /connector/receipt). The owner routes (status, enable, key) are UI-only.
"""FastAPI router for the per-agent MCP connector (ent#46; OSS-core since #118).

Exposes a single agent as a per-agent MCP connector: an end user adds it to their
AI client (Claude Code, Cursor, Claude Desktop) in one line, turning the agent's
``user_invocable`` playbooks into MCP tools. The agent holds all credentials
server-side; only a scoped, revocable key (``mcp_api_keys`` ``scope='connector'``)
reaches the client.

Agent-scoped endpoints under ``/api/agents/{name}/connector*`` (Invariant #15).
Owner-facing CRUD (config / mint-regenerate / revoke) uses ``OwnedAgentByName``.
The connector-key-readable ``/playbooks`` uses ``AuthorizedAgentByName`` — which
accepts a ``scope='connector'`` key fenced to its bound agent (the OSS auth fence
in ``dependencies.py``).

Relocated from the private ``enterprise/backend/mcp_connector/router.py`` when the
connector became OSS-core (#118): the ``requires_entitlement('mcp_connector')``
gate is removed and the router is mounted unconditionally in ``main.py``.
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from typing import List

from dependencies import (
    get_current_user,
    OwnedAgentByName,
    AuthorizedAgentByName,
    reject_agent_principal,
    _reject_connector_principal,
    require_interactive,
    require_person,
)
from models import (
    User,
    ConnectorConfigUpdate,
    ConnectorStatus,
    ConnectorKeySecret,
    ConnectorPlaybook,
    ConnectorRunReceipt,
    McpExternalAccessStatus,
)
import config
from database import db
from services.connector_service import (
    build_keyless_snippets,
    build_snippets,
    claim_receipt,
    fetch_live_playbooks,
    resolve_exposed_playbooks,
)
from routers.settings import resolve_mcp_url
from services import idempotency_service, mcp_sign_in_gate, settings_service

router = APIRouter(prefix="/api/agents", tags=["mcp_connector"])

_KEY_PLACEHOLDER = "<CONNECTOR_KEY>"


def _status(agent_name: str, request: Request) -> ConnectorStatus:
    cfg = db.get_connector_config(agent_name)
    key_prefix = db.get_connector_key_prefix(agent_name)
    mcp_url = resolve_mcp_url(request)
    # #848: offer the keyless (email-login) setup only when inline auth is on —
    # an anonymous MCP session is rejected otherwise, so the config would not
    # work. Independent of `has_key`: the two are alternative ways to share.
    inline_available = config.MCP_INLINE_AUTH_ENABLED
    ext_enabled, ext_source = settings_service.is_mcp_external_access_enabled()
    return ConnectorStatus(
        agent_name=agent_name,
        enabled=bool(cfg["enabled"]) if cfg else False,
        exposed_playbooks=cfg["exposed_playbooks"] if cfg else None,
        has_key=key_prefix is not None,
        key_prefix=key_prefix,
        mcp_url=mcp_url,
        snippets=build_snippets(agent_name, mcp_url, _KEY_PLACEHOLDER) if key_prefix else [],
        inline_auth_available=inline_available,
        keyless_snippets=build_keyless_snippets(agent_name, mcp_url) if inline_available else [],
        external_access=McpExternalAccessStatus(enabled=ext_enabled, source=ext_source),
        sign_in=mcp_sign_in_gate.to_share(mcp_url),
        created_at=cfg["created_at"] if cfg else None,
        updated_at=cfg["updated_at"] if cfg else None,
    )


@router.get("/{agent_name}/connector", response_model=ConnectorStatus)
async def get_connector(agent_name: OwnedAgentByName, request: Request):
    return _status(agent_name, request)


@router.put("/{agent_name}/connector", response_model=ConnectorStatus, dependencies=[Depends(require_person)])
async def update_connector(agent_name: OwnedAgentByName, body: ConnectorConfigUpdate, request: Request):
    db.upsert_connector_config(
        agent_name,
        enabled=body.enabled,
        exposed_playbooks=body.exposed_playbooks,
        clear_playbooks=bool(body.expose_all_playbooks),
    )
    return _status(agent_name, request)


@router.post("/{agent_name}/connector/key", response_model=ConnectorKeySecret, dependencies=[Depends(require_interactive)])
async def regenerate_connector_key(
    agent_name: OwnedAgentByName,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Mint/regenerate the scoped key — returns the secret once; old key invalidated.

    Enabling the connector too, so a freshly-keyed connector is usable.

    Human-only (#1854): this is the one route in the file that returns a live
    key PLAINTEXT, and an agent-scoped principal resolves to the owner — so on
    an owner who owns several agents (and unconditionally for an admin) an agent
    could mint and read a sibling's connector credential. A connector key
    minting another connector key is likewise consumption-only breach.
    """
    reject_agent_principal(current_user)
    _reject_connector_principal(current_user)

    secret = db.regenerate_connector_key(agent_name, current_user.id)
    cfg = db.get_connector_config(agent_name)
    if not cfg or not cfg["enabled"]:
        db.upsert_connector_config(agent_name, enabled=True)
    mcp_url = resolve_mcp_url(request)
    return ConnectorKeySecret(
        agent_name=agent_name,
        api_key=secret["api_key"],
        key_prefix=secret["key_prefix"],
        mcp_url=mcp_url,
        snippets=build_snippets(agent_name, mcp_url, secret["api_key"]),
    )


@router.delete("/{agent_name}/connector/key", dependencies=[Depends(require_person)])
async def revoke_connector_key(agent_name: OwnedAgentByName):
    db.revoke_connector_key(agent_name)
    return {"revoked": True, "agent_name": agent_name}


@router.get("/{agent_name}/connector/playbooks", response_model=List[ConnectorPlaybook])
async def list_connector_playbooks(agent_name: AuthorizedAgentByName):
    """Exposed playbooks (allow-list ∩ user_invocable) the connector advertises."""
    cfg = db.get_connector_config(agent_name)
    if cfg and not cfg["enabled"]:
        raise HTTPException(status_code=403, detail="Connector is disabled for this agent")
    live = await fetch_live_playbooks(agent_name)
    allow = cfg["exposed_playbooks"] if cfg else None
    return resolve_exposed_playbooks(live, allow)


@router.get("/{agent_name}/connector/receipt", response_model=ConnectorRunReceipt)
def get_connector_receipt(
    agent_name: AuthorizedAgentByName,
    key: str = Query(..., min_length=1, max_length=255,
                     description="The Idempotency-Key the caller sent with its chat"),
    current_user: User = Depends(get_current_user),
):
    """Which run the caller's own chat with this ``Idempotency-Key`` started
    (trinity-enterprise#1412).

    A connector run can outlast the MCP server's wait. The MCP server then asks
    here for the run its key names and answers a receipt; it does not send the
    chat again, because that would be a dispatch. This is a read of the claim
    and nothing else: no claim is taken, no run is started, no result is
    returned.

    The scope is ``make_caller_scope``, the one ``/chat`` claimed under, so the
    key is looked up in the name of the authenticated principal only (a
    connector key is its own caller). A connector key reaches this route
    through its allowlist in ``dependencies.get_current_user``; the key is a
    query value so that allowlist stays an exact set of paths.
    """
    cfg = db.get_connector_config(agent_name)
    if cfg and not cfg["enabled"]:
        raise HTTPException(status_code=403, detail="Connector is disabled for this agent")
    return claim_receipt(idempotency_service.make_caller_scope(agent_name, current_user), key)
