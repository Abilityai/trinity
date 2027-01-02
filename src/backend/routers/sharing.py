# mcp: none — share / unshare is a grant surface, human-only (require_interactive / require_person, ent#69 Part 2, trinity-enterprise#719)
"""
Agent sharing routes for the Trinity backend.
"""
import asyncio
import json
import logging
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request

from models import (
    AccessPolicy, AccessPolicyUpdate, AccessRequest, AccessRequestDecision,
    User, ClientRosterEntry, PublicChannelPrompt, PublicChannelPromptUpdate,
    AccessCandidate, AgentInviteResult, AgentShareResult,
    ChannelClientRef, ChannelClientBlockRequest,
)
from database import db, AgentShare, AgentOperatorAccess, AgentShareRequest
from dependencies import (
    get_current_user, OwnedAgentByName, CurrentUser, assert_person,
    reject_non_interactive_principal, require_interactive, require_person,
)
from services.docker_service import get_agent_container
from services import (
    access_candidate_service, access_request_service, agent_invite_service, client_roster_service,
    people_search_service,
)
from services.client_roster_service import ClientControlError, get_client_roster
from services import shared_folder_mount_sweep
from services.platform_audit_service import platform_audit_service, AuditEventType
from services.proactive_message_service import proactive_message_service

logger = logging.getLogger(__name__)

# #951: Channels we can proactively notify the requester on when their access
# request is approved. `web` users see the change via the existing
# `agent_shared` WebSocket dashboard event and don't need a chat callback.
_NOTIFIABLE_APPROVAL_CHANNELS = {"telegram", "slack", "whatsapp"}


def _build_access_grant_text(agent_name: str) -> str:
    """User-facing notification body when an access request is approved.

    Mirrors the tone of the pending-approval reply emitted by
    `adapters/message_router.py` ("I'll let you know once the agent owner
    responds.") so the user recognises this as the promised follow-up.
    """
    return (
        f"✅ Access to {agent_name} approved by the agent owner. "
        f"You can now message the agent here."
    )


async def _notify_access_request_approval(
    agent_name: str,
    recipient_email: str,
    channel: str,
    requester_id: Optional[str] = None,
    requester_chat_id: Optional[str] = None,
) -> None:
    """Fire-and-forget post-approval notification (#951).

    Failures are caught + audit-logged inside
    `proactive_message_service.send_access_grant_notification`; this wrapper
    only ensures an exception escaping the task doesn't show up as an
    "Task exception was never retrieved" warning in the backend logs.
    """
    try:
        await proactive_message_service.send_access_grant_notification(
            agent_name=agent_name,
            recipient_email=recipient_email,
            channel=channel,  # type: ignore[arg-type]
            text=_build_access_grant_text(agent_name),
            requester_id=requester_id,
            requester_chat_id=requester_chat_id,
        )
    except Exception as e:
        logger.warning(
            f"[#951] Background access-grant notification crashed for "
            f"{recipient_email} on {channel}: {e}"
        )

router = APIRouter(prefix="/api/agents", tags=["sharing"])


# WebSocket manager will be injected from main.py
manager = None

def set_websocket_manager(ws_manager):
    """Set the WebSocket manager for broadcasting events."""
    global manager
    manager = ws_manager


@router.post("/{agent_name}/share", response_model=AgentShareResult,
             dependencies=[Depends(require_interactive)])
async def share_agent_endpoint(
    agent_name: OwnedAgentByName,
    share_request: AgentShareRequest,
    request: Request,
    current_user: CurrentUser
):
    """Share an agent with another user by email.

    INTERACTIVE (trinity-enterprise#719): the share row is a Workspace sign-in
    by emailed code, so writing one takes a signed-in session, never a key.
    The inline check is the same session-only allowlist, for direct callers.
    """
    reject_non_interactive_principal(current_user)
    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    # #4666: refuse a share with the agent's OWNER (it is already on their
    # roster), not with the caller. A non-owner admin may add themselves: it is
    # the only way the agent reaches their Workspace.
    target_email = share_request.email.strip().lower()
    owner_email = await asyncio.to_thread(db.get_agent_owner_email, agent_name)
    caller_email = await asyncio.to_thread(_user_email, current_user)
    if owner_email and owner_email == target_email:
        if owner_email == caller_email:
            detail = ("Cannot share an agent with yourself: "
                      "you own it, so it is already on your Workspace")
        else:
            detail = "Cannot share an agent with its owner: it is already on their Workspace"
        raise HTTPException(status_code=400, detail=detail)
    is_self_add = target_email == caller_email

    share = db.share_agent(agent_name, current_user.username, share_request.email)
    if not share:
        raise HTTPException(status_code=409, detail=f"Agent is already shared with {share_request.email}")

    # trinity-enterprise#837: sharing grants the agent, never a platform login.
    # The person signs in to the Workspace with the emailed code (the share row
    # IS that access); a platform account is an admin's decision, made on the
    # login whitelist or the Users table. Whitelist rows earlier shares wrote
    # stay, and now yield Workspace-only `user` accounts.

    # trinity-enterprise#1856: the agent's name only. Every `/ws` client that
    # may see the agent gets this event, and who it is shared with is the
    # owner's to read (`GET /shares`).
    if manager:
        await manager.broadcast(json.dumps({
            "event": "agent_shared",
            "data": {"name": agent_name}
        }))

    # SEC-001: audit share
    await platform_audit_service.log(
        event_type=AuditEventType.AUTHORIZATION,
        event_action="share",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request.client else None,
        target_type="agent",
        target_id=agent_name,
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
        details={"shared_with": share_request.email},
    )

    # trinity-enterprise#459: tell a pending person. The share stands either way.
    # #4666: an admin who added themselves is not emailed an invitation.
    if is_self_add:
        invitation = agent_invite_service.NOT_NEEDED
    else:
        invitation = await agent_invite_service.invite_on_share(
            agent_name, share_request.email, current_user.username)
    if invitation in (agent_invite_service.SENT, agent_invite_service.FAILED):
        await _audit_invite(request, current_user, agent_name, share_request.email, "share", invitation)

    return AgentShareResult(**share.model_dump(), invitation=invitation)


def _user_email(current_user) -> str:
    user = db.get_user_by_username(current_user.username)
    return ((user or {}).get("email") or "").strip().lower()


async def _audit_invite(request: Request, current_user, agent_name: str, email: str,
                        trigger: str, outcome: str) -> None:
    await platform_audit_service.log(
        event_type=AuditEventType.AUTHORIZATION,
        event_action="agent_invite",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request.client else None,
        target_type="agent",
        target_id=agent_name,
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
        details={"shared_with": email, "trigger": trigger, "outcome": outcome},
    )


@router.post("/{agent_name}/share/{email}/invite", response_model=AgentInviteResult,
             dependencies=[Depends(require_interactive)])
async def resend_agent_invite_endpoint(
    agent_name: OwnedAgentByName,
    email: str,
    request: Request,
    current_user: CurrentUser,
):
    """Email a pending person their invitation again (trinity-enterprise#459).

    INTERACTIVE, as share is: it sends mail on the owner's behalf. Works on a
    stopped agent, since the roster is DB-sourced.
    """
    reject_non_interactive_principal(current_user)
    try:
        await agent_invite_service.resend_invite(agent_name, email, current_user.username)
    except agent_invite_service.InviteRefused as e:
        if e.code == "invite_not_sent":
            await _audit_invite(request, current_user, agent_name, email, "resend", agent_invite_service.FAILED)
        headers = {"Retry-After": str(e.retry_after)} if e.retry_after else None
        raise HTTPException(status_code=e.status_code, detail={"code": e.code, "message": e.message}, headers=headers)
    await _audit_invite(request, current_user, agent_name, email, "resend", agent_invite_service.SENT)
    return AgentInviteResult(email=email.strip().lower())


@router.delete("/{agent_name}/share/{email}", dependencies=[Depends(require_person)])
async def unshare_agent_endpoint(
    agent_name: OwnedAgentByName,
    email: str,
    request: Request,
    current_user: CurrentUser
):
    """Remove sharing access for a user.

    PERSON (trinity-enterprise#719), in the decorator and, for direct callers,
    inline: the same allowlist both times.
    """
    assert_person(current_user)
    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    # §9.3 FR-3: the edges this share carried go with it, in the same transaction.
    success, withdrawn = db.unshare_agent_withdrawing_edges(agent_name, current_user.username, email)
    if not success:
        raise HTTPException(status_code=404, detail=f"No sharing found for {email}")

    if manager:
        await manager.broadcast(json.dumps({
            "event": "agent_unshared",
            "data": {"name": agent_name}
        }))

    # SEC-001: audit unshare
    await platform_audit_service.log(
        event_type=AuditEventType.AUTHORIZATION,
        event_action="unshare",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request.client else None,
        target_type="agent",
        target_id=agent_name,
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
        details={"removed_email": email, "withdrawn_edges": withdrawn},
    )
    # §9.3 FR-4: the sweep rebuilds a running consumer once it is idle; the hint
    # only spares it the wait for its next full scan.
    if withdrawn:
        await asyncio.to_thread(shared_folder_mount_sweep.note_withdrawn, withdrawn)

    return {"message": f"Sharing removed for {email}"}


@router.get("/{agent_name}/shares", response_model=list[AgentShare])
async def get_agent_shares_endpoint(
    agent_name: OwnedAgentByName,
    request: Request
):
    """Get all users an agent is shared with."""
    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    shares = db.get_agent_shares(agent_name)
    return shares


@router.get("/{agent_name}/access", response_model=list[AgentOperatorAccess])
async def get_agent_access_endpoint(
    agent_name: OwnedAgentByName,
    request: Request
):
    """Operator (Trinity-user) access roster for the Access tab (#17).

    Resolves each allow-list email against `users`: resolved → active operator
    (username/role/last-active), unresolved → pending invite.
    """
    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    return agent_invite_service.mark_invite_available(db.get_agent_operator_access(agent_name))
@router.get("/{agent_name}/access/candidates", response_model=list[AccessCandidate],
            response_model_exclude_none=True, dependencies=[Depends(require_interactive)])
async def get_access_candidates_endpoint(
    agent_name: OwnedAgentByName,
    current_user: CurrentUser,
    q: str = "",
):
    """Accounts to suggest in the Access tab's add field (trinity-enterprise#450).

    INTERACTIVE, as share is, so a key can't script a search of the instance's
    accounts. Works on a stopped agent, since it reads the database.
    """
    try:
        return access_candidate_service.suggest(agent_name, q, current_user)
    except access_candidate_service.CandidateLookupLimited as e:
        raise HTTPException(
            status_code=429,
            detail=people_search_service.RATE_LIMITED_DETAIL,
            headers={"Retry-After": str(e.retry_after)},
        )


@router.get("/{agent_name}/public-prompt", response_model=PublicChannelPrompt)
async def get_public_channel_prompt_endpoint(
    agent_name: OwnedAgentByName,
    current_user: CurrentUser,
):
    """Get the agent's public/channel custom instructions (#1205).

    Owner-only. Applies to public links, channel chats (Slack/Telegram/
    WhatsApp), and x402 paid chat — not the owner's authenticated chats,
    schedules, loops, or agent-to-agent calls.
    """
    return PublicChannelPrompt(
        public_channel_system_prompt=db.get_public_channel_system_prompt(agent_name)
    )


@router.put("/{agent_name}/public-prompt", response_model=PublicChannelPrompt,
            dependencies=[Depends(require_person)])
async def set_public_channel_prompt_endpoint(
    agent_name: OwnedAgentByName,
    body: PublicChannelPromptUpdate,
    current_user: CurrentUser,
):
    """Set/clear the agent's public/channel custom instructions (#1205).

    Owner-only. Empty/whitespace clears the value (strict no-op surface).
    """
    db.set_public_channel_system_prompt(agent_name, body.public_channel_system_prompt)
    return PublicChannelPrompt(
        public_channel_system_prompt=db.get_public_channel_system_prompt(agent_name)
    )


@router.get("/{agent_name}/clients", response_model=List[ClientRosterEntry])
async def get_client_roster_endpoint(
    agent_name: OwnedAgentByName,
    current_user: CurrentUser,
):
    """External-client roster for Settings › Channels (#20).

    Lists outside users (no Trinity account) who have messaged the agent through
    a channel, aggregated across channels and ordered by most-recent activity.
    DB-sourced — renders even when the agent container is stopped — so there is
    deliberately no container existence check here (`OwnedAgentByName` already
    enforces the agent exists and the caller owns it). Each row carries its
    access state for the per-client controls below (trinity-enterprise#21).
    """
    return get_client_roster(agent_name)


# ---------------------------------------------------------------------------
# Per-client controls (trinity-enterprise#21). Owner (or admin) of the agent,
# a person (`require_person`, trinity-enterprise#719) — the same gate as
# unsharing, because revoke IS an unshare and block is its stronger form. The
# effect is this agent only, so ownership is the right authority (contrast the
# platform-wide portal block, which is admin-only). Static paths under
# `/clients/`, so no catch-all ordering concern (Invariant #4).
# ---------------------------------------------------------------------------

async def _audit_client_control(request: Request, current_user, action: str,
                                agent_name: str, details: dict) -> None:
    await platform_audit_service.log(
        event_type=AuditEventType.AUTHORIZATION,
        event_action=action,
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request.client else None,
        target_type="agent",
        target_id=agent_name,
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
        details=details,
    )


@router.post("/{agent_name}/clients/block", dependencies=[Depends(require_person)])
async def block_channel_client_endpoint(
    agent_name: OwnedAgentByName,
    body: ChannelClientBlockRequest,
    request: Request,
    current_user: CurrentUser,
):
    """Stop one channel client reaching this agent. The channel access gate
    drops their messages without a reply; their share and history are kept."""
    assert_person(current_user)
    user = db.get_user_by_username(current_user.username)
    try:
        result = client_roster_service.block_client(
            agent_name, body.channel, body.client_id,
            actor_id=(user or {}).get("id"),
            actor_email=getattr(current_user, "email", None),
            reason=body.reason,
        )
    except ClientControlError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    await _audit_client_control(request, current_user, "channel_client_block", agent_name,
                                {"channel": body.channel, "client_id": body.client_id,
                                 "reason": result.get("reason")})
    return result


@router.post("/{agent_name}/clients/unblock", dependencies=[Depends(require_person)])
async def unblock_channel_client_endpoint(
    agent_name: OwnedAgentByName,
    body: ChannelClientRef,
    request: Request,
    current_user: CurrentUser,
):
    """Lift a block. Restores exactly what the client had before it."""
    assert_person(current_user)
    try:
        result = client_roster_service.unblock_client(agent_name, body.channel, body.client_id)
    except ClientControlError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    await _audit_client_control(request, current_user, "channel_client_unblock", agent_name,
                                {"channel": body.channel, "client_id": body.client_id})
    return result


@router.post("/{agent_name}/clients/revoke", dependencies=[Depends(require_person)])
async def revoke_channel_client_endpoint(
    agent_name: OwnedAgentByName,
    body: ChannelClientRef,
    request: Request,
    current_user: CurrentUser,
):
    """Remove a granted client's access to this agent (their share). Under a
    restricted policy their next message asks for access again."""
    assert_person(current_user)
    try:
        result = client_roster_service.revoke_client(
            agent_name, body.channel, body.client_id, actor_username=current_user.username)
    except ClientControlError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    # The withdrawn edges name the client's own agents: they go to the audit
    # row (admin-only) and the sweep, never into the response to this agent's owner.
    withdrawn = result.pop("withdrawn_edges", [])
    await _audit_client_control(request, current_user, "channel_client_revoke", agent_name,
                                {"channel": body.channel, "client_id": body.client_id,
                                 "removed_email": result["email"],
                                 "withdrawn_edges": withdrawn})
    if withdrawn:
        await asyncio.to_thread(shared_folder_mount_sweep.note_withdrawn, withdrawn)
    return result


# ---------------------------------------------------------------------------
# Unified channel access control (Issue #311)
# ---------------------------------------------------------------------------

@router.get("/{agent_name}/access-policy", response_model=AccessPolicy)
async def get_access_policy_endpoint(
    agent_name: OwnedAgentByName,
    current_user: CurrentUser,
):
    """Get the per-agent channel access policy."""
    return AccessPolicy(**db.get_access_policy(agent_name))


@router.put("/{agent_name}/access-policy", response_model=AccessPolicy,
            dependencies=[Depends(require_person)])
async def update_access_policy_endpoint(
    agent_name: OwnedAgentByName,
    update: AccessPolicyUpdate,
    current_user: CurrentUser,
):
    """Update the per-agent channel access policy (owner-only)."""
    db.set_access_policy(
        agent_name,
        update.require_email,
        update.open_access,
        update.group_auth_mode,
    )
    return AccessPolicy(**db.get_access_policy(agent_name))


@router.get("/{agent_name}/access-requests", response_model=List[AccessRequest])
async def list_access_requests_endpoint(
    agent_name: OwnedAgentByName,
    current_user: CurrentUser,
    status: str = "pending",
):
    """List access requests for this agent (owner-only)."""
    # trinity-enterprise#737: each request names who asked, as the channel saw
    # them, and where the viewer has seen that identity before.
    rows = access_request_service.list_access_requests(
        agent_name, status, current_user.username, principal=current_user)
    return [AccessRequest(**r) for r in rows]


@router.post("/{agent_name}/access-requests/{request_id}/decide", response_model=AccessRequest,
             dependencies=[Depends(require_interactive)])
async def decide_access_request_endpoint(
    agent_name: OwnedAgentByName,
    request_id: str,
    decision: AccessRequestDecision,
    request: Request,
    current_user: CurrentUser,
):
    """Approve or deny a pending access request (owner-only).

    Approval inserts the email into agent_sharing so future messages from
    that user across any channel are admitted automatically. That is the same
    share row `/share` writes, so this takes the same signed-in session
    (`require_interactive`, trinity-enterprise#719). A denial writes no share
    row, but the route has one rule, so a denial takes a session too.
    """
    existing = db.get_access_request(request_id)
    if not existing or existing["agent_name"] != agent_name:
        raise HTTPException(status_code=404, detail="Access request not found")

    user = db.get_user_by_username(current_user.username)
    if not user:
        raise HTTPException(status_code=403, detail="User not found")

    updated = db.decide_access_request(request_id, decision.approve, user["id"])
    if not updated:
        raise HTTPException(status_code=500, detail="Failed to update request")

    if decision.approve:
        # Insert into agent_sharing so the email is admitted on future messages.
        # share_agent is idempotent (returns None if already shared).
        db.share_agent(agent_name, current_user.username, existing["email"])

        # trinity-enterprise#837: like /share, approval grants the agent (and its
        # channels), never a platform login; the requester signs in to the
        # Workspace with the emailed code.

        if manager:
            await manager.broadcast(json.dumps({
                "event": "agent_shared",
                "data": {"name": agent_name},
            }))

        # #951: notify the requester on their originating channel. Fire-and-
        # forget — approval must succeed even if the channel transport is
        # unavailable or the user has since revoked their chat binding. Audit
        # of delivered/skipped/failed lives in the service method.
        # Read from the decided row, so the channel and who asked are of the
        # same, latest request (abilityai/trinity-enterprise#1688).
        channel = (updated.get("channel") or "").lower()
        if channel in _NOTIFIABLE_APPROVAL_CHANNELS:
            asyncio.create_task(
                _notify_access_request_approval(
                    agent_name=agent_name,
                    recipient_email=existing["email"],
                    channel=channel,
                    requester_id=updated.get("requester_channel_id"),
                    requester_chat_id=updated.get("requester_chat_id"),
                )
            )

    # SEC-001: audit access request decision
    await platform_audit_service.log(
        event_type=AuditEventType.AUTHORIZATION,
        event_action="access_request_approved" if decision.approve else "access_request_rejected",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request.client else None,
        target_type="agent",
        target_id=agent_name,
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
        details={"email": existing["email"], "access_request_id": request_id},
    )

    return AccessRequest(**updated, identity_captured=bool(updated.get("requester_channel_id")))
