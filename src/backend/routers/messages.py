# mcp: messages.ts (send_message → POST /api/agents/{name}/messages); the proactive-shares consent toggle (person-only, ent#872) and its read are owner UI, not exposed
"""
Proactive Messaging Router (Issue #321).

Enables agents to send proactive messages to users across channels.
Authorization via allow_proactive flag on agent_sharing.
"""

import logging

from fastapi import APIRouter, Depends, HTTPException
from models import (
    ProactiveShareUpdate,
    ProactiveSharesResponse,
    SendMessageRequest,
    SendMessageResponse,
)

from database import db
from dependencies import get_current_user, AuthorizedAgentByName, assert_agent_owner, require_person
from services.tool_access_guard import assert_tool_allowed
from db_models import User
from services import role_addressing, role_delivery_service
from services.idempotency_service import EffectInProgressError, EffectUnguardedError
from services.proactive_message_service import (
    proactive_message_service,
    NotAuthorizedError,
    RecipientNotFoundError,
    RateLimitedError,
    ChannelDeliveryError,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/agents", tags=["messages"])


# =============================================================================
# Endpoints
# =============================================================================


@router.post("/{agent_name}/messages", response_model=SendMessageResponse,
             response_model_exclude_unset=True)
async def send_proactive_message(
    request: SendMessageRequest,
    agent_name: AuthorizedAgentByName,
    current_user: User = Depends(get_current_user),
):
    """
    Send a proactive message to a user from this agent.

    The recipient must:
    1. Be in agent_sharing for this agent with allow_proactive=1, OR
    2. Be the owner of the agent

    Rate limited to 10 messages per recipient per hour.
    """

    # trinity-enterprise#341: refused when this agent's tool access removes send_message.
    assert_tool_allowed(current_user, "send_message", as_agent=agent_name)
    role_id = role_addressing.parse_role_id(request.to)
    if role_id:
        # trinity-enterprise#1853: the person seated in the role, or, when nobody
        # is, one turn on the agent that holds the seat.
        try:
            recipient, holder = await role_delivery_service.resolve(
                current_user, agent_name, role_id, kind="message")
            if holder is not None:
                return await _message_to_holder(request, holder, current_user)
        except role_delivery_service.RoleDeliveryRefused as e:
            raise HTTPException(status_code=e.status_code, detail=e.detail)
        except EffectInProgressError as e:
            raise HTTPException(status_code=409, detail=str(e))
        except EffectUnguardedError as e:
            raise HTTPException(status_code=422, detail={"reason": "effect_unguarded", "message": str(e)})
    else:
        recipient = _recipient(agent_name, request, current_user)
    # ent#1221: only the agent's own key writes into a person's Workspace.
    caller_agent = getattr(current_user, "agent_name", None)
    try:
        result = await proactive_message_service.send_message(
            agent_name=agent_name,
            recipient_email=recipient,
            text=request.text,
            channel=request.channel,
            reply_to_thread=request.reply_to_thread,
            execution_id=request.execution_id,
            dedup_label=request.dedup_label,
            idempotency_key=request.idempotency_key,
            idempotency_ttl=request.idempotency_ttl,
            as_agent_key=bool(caller_agent) and caller_agent == agent_name,
        )

        # ent#665 fields are set only when a key was supplied, and ent#1221's
        # `delivery` only for a Workspace delivery, so with exclude_unset every
        # other response is unchanged.
        intent_fields = {
            k: getattr(result, k, None)
            for k in ("sent", "suppressed_by", "first_sent_at", "first_execution_id", "delivery")
            if getattr(result, k, None) is not None
        }
        return SendMessageResponse(
            success=result.success,
            channel=result.channel,
            message_id=result.message_id,
            error=result.error,
            **intent_fields,
        )

    except EffectUnguardedError as e:
        # #2392: pull-mode agent, no usable execution id — refused, not retryable.
        raise HTTPException(status_code=422, detail={"reason": "effect_unguarded", "message": str(e)})

    except EffectInProgressError as e:
        # A concurrent duplicate send for the same (execution, recipient, channel)
        # is mid-flight (#1084). Retryable — never a silent skip-and-succeed.
        raise HTTPException(status_code=409, detail=str(e))

    except NotAuthorizedError as e:
        raise HTTPException(status_code=403, detail=_role_only(
            request, "role_not_opted_in",
            "The person in the {role} role has not opted in to proactive messages "
            "from this agent.") or str(e))

    except RateLimitedError as e:
        raise HTTPException(status_code=429, detail=str(e))

    except RecipientNotFoundError as e:
        # ent#1221: say why, per channel — codes only, never an address.
        channels = getattr(e, "channels", None) or (
            {request.channel: e.reason} if getattr(e, "reason", None) else {})
        role = _role_only(
            request, "role_no_channel",
            "No delivery channel reaches the person in the {role} role.")
        if role is not None:
            raise HTTPException(status_code=404, detail={**role, "channels": channels})
        raise HTTPException(status_code=404, detail={
            "code": "no_channel", "message": str(e), "channels": channels})

    except ChannelDeliveryError as e:
        raise HTTPException(status_code=502, detail=str(e))

    except Exception as e:
        logger.exception(f"Proactive message failed: {e}")
        raise HTTPException(status_code=500, detail="Internal error sending message")


async def _message_to_holder(request: SendMessageRequest, holder, current_user: User) -> SendMessageResponse:
    receipt = await role_delivery_service.deliver(
        current_user, holder, kind="message", content=lambda: (request.text, {}),
        dedup_label=request.dedup_label, idempotency_key=request.idempotency_key,
        idempotency_ttl=request.idempotency_ttl)
    told = {"delivery": receipt.delivery, "delivery_reason": receipt.reason, "error": receipt.error,
            "sent": receipt.sent, "suppressed_by": receipt.suppressed_by,
            "first_sent_at": receipt.first_sent_at, "first_execution_id": receipt.first_execution_id}
    return SendMessageResponse(
        success=receipt.delivery != role_delivery_service.NOT_DELIVERED, channel="role",
        **{k: v for k, v in told.items() if v is not None})


def _role_only(request: SendMessageRequest, code: str, message: str):
    """A role-addressed delivery failure, described by the role alone (ent#606).

    The service's own error text names the resolved person's email — fine when
    the agent supplied that email itself, a disclosure when the agent only named
    a role. Returns None for email-addressed sends so their detail is unchanged.
    """
    if not request.to:
        return None
    return {"code": code, "role": request.to, "message": message.format(role=role_addressing.role_label(request.to))}


def _recipient(agent_name: str, request: SendMessageRequest, current_user: User = None) -> str:
    """The one person this message goes to (ent#606). The rule is the service's
    (`role_addressing.resolve_single_recipient`, shared with send_voice_reply);
    this only maps a refusal to its 422."""
    try:
        return role_addressing.resolve_single_recipient(
            agent_name,
            to=request.to,
            recipient_email=request.recipient_email,
            surface="message",
            # Same condition as reports: only an agent key choosing a person by
            # email is the migration the log tracks; a human sender is not.
            by_agent_key=bool(current_user is not None and current_user.agent_name),
        )
    except role_addressing.RecipientRefused as e:
        raise HTTPException(status_code=422, detail=e.detail)


@router.put("/{agent_name}/shares/proactive", response_model=dict)
async def update_proactive_setting(
    agent_name: str,
    request: ProactiveShareUpdate,
    current_user: User = Depends(require_person),
):
    """
    Update the allow_proactive flag for a sharing record.

    Only the agent owner or admin can modify this setting, and only as a
    person: the flag records a person's consent, so no agent key sets it
    (trinity-enterprise#872).
    """
    success = db.set_allow_proactive(
        agent_name=agent_name,
        email=request.email,
        allow=request.allow_proactive,
        setter_username=current_user.username,
    )

    if not success:
        raise HTTPException(
            status_code=404,
            detail="Share not found or not authorized to modify"
        )

    return {
        "success": True,
        "agent_name": agent_name,
        "email": request.email,
        "allow_proactive": request.allow_proactive,
    }


@router.get("/{agent_name}/shares/proactive", response_model=ProactiveSharesResponse)
async def get_proactive_shares(
    agent_name: str,
    current_user: User = Depends(get_current_user),
):
    """
    List all emails that have opted in to receive proactive messages from this agent.

    Only the agent owner or admin can view this list.
    """
    assert_agent_owner(current_user, agent_name, detail="Not authorized to view shares")

    emails = db.get_proactive_enabled_shares(agent_name)

    return ProactiveSharesResponse(
        agent_name=agent_name,
        emails=emails,
    )
