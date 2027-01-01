# mcp: voip.ts (call_user → /voip/call); the binding routes → none, human-only (trinity-enterprise#719)
"""
VoIP telephony router (VOIP-001, #1056 — Phase 1, outbound).

Surfaces:
- Binding CRUD (owner-only): GET/PUT/DELETE /api/agents/{agent_name}/voip. The PUT
  binds Twilio credentials and takes a signed-in session; DELETE and the enable
  toggle take a person (trinity-enterprise#719). GET returns public fields only.
- Outbound trigger (any agent-accessor): POST /api/agents/{agent_name}/voip/call
- Media Streams WebSocket (Twilio, ticket-authed): WS /api/voip/voice/{call_id}

The feature is gated by `voip_service.is_available()` (VOIP_ENABLED + GEMINI_API_KEY,
default OFF) — every endpoint 404s when off. It is additionally per-agent gated:
the trigger requires an active `voip_bindings` row.
"""

import logging
from typing import Optional

import httpx
from fastapi import (
    APIRouter,
    Depends,
    Header,
    HTTPException,
    WebSocket,
    Query,
    status,
)

from database import db
from dependencies import (
    AuthorizedAgentByName,
    OwnedAgentByName,
    get_current_user,
    require_interactive,
    require_person,
)
from services.tool_access_guard import assert_tool_allowed
from models import User, VoipBindingResponse, VoipCallRequest, VoipConfigureRequest, VoipEnabledRequest
from services import idempotency_service
from services import turn_tier_service
from services.settings_service import settings_service
from services.voip_service import voip_service, normalize_e164
from services.platform_audit_service import platform_audit_service, AuditEventType
from utils.person_label import recorded_email

logger = logging.getLogger(__name__)

auth_router = APIRouter(prefix="/api/agents", tags=["voip"])
public_router = APIRouter(tags=["voip-public"])


# ── Helpers ──────────────────────────────────────────────────────────────────

def _require_enabled():
    if not voip_service.is_available():
        raise HTTPException(status_code=404, detail="VoIP is not enabled")


async def _validate_twilio_credentials(account_sid: str, auth_token: str) -> dict:
    """Validate AccountSid/AuthToken via Twilio's Account fetch endpoint."""
    url = f"https://api.twilio.com/2010-04-01/Accounts/{account_sid}.json"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(url, auth=(account_sid, auth_token))
    except httpx.HTTPError as e:
        # #4284: the transport error goes to the log, never the body. The
        # AuthToken travels as basic auth, never in the URL, so it is not in it.
        logger.warning("Twilio credential check could not reach the Twilio API", exc_info=True)
        raise HTTPException(status_code=502, detail=f"Could not reach Twilio API ({e.__class__.__name__} — details in backend logs)")
    if resp.status_code == 401:
        raise HTTPException(status_code=400, detail="Invalid Twilio credentials (AccountSid or AuthToken)")
    if resp.status_code != 200:
        raise HTTPException(status_code=400, detail=f"Twilio rejected credentials (status={resp.status_code})")
    return resp.json()


# ── Binding CRUD (owner-only) ────────────────────────────────────────────────

@auth_router.get("/{agent_name}/voip", response_model=VoipBindingResponse)
async def get_voip_binding(agent_name: OwnedAgentByName):
    """Get the Twilio voice binding status for an agent (owner-only)."""
    _require_enabled()
    binding = db.get_voip_binding(agent_name)
    if not binding:
        return VoipBindingResponse(agent_name=agent_name, configured=False)
    return VoipBindingResponse(
        agent_name=agent_name,
        configured=True,
        account_sid=binding["account_sid"],
        from_number=binding["from_number"],
        daily_call_cap=binding.get("daily_call_cap"),
        display_name=binding.get("display_name"),
        enabled=binding.get("enabled"),
    )


@auth_router.put(
    "/{agent_name}/voip",
    response_model=VoipBindingResponse,
    dependencies=[Depends(require_interactive)],
)
async def configure_voip_binding(
    agent_name: OwnedAgentByName,
    config: VoipConfigureRequest,
    current_user: User = Depends(get_current_user),
):
    """Configure a Twilio voice sender for an agent (owner-only).

    Validates the AccountSid/AuthToken with Twilio, encrypts the AuthToken,
    and creates/replaces the binding.
    """
    _require_enabled()
    account_sid = config.account_sid.strip()
    auth_token = config.auth_token.strip()
    from_number = normalize_e164(config.from_number)

    if not account_sid.startswith("AC") or len(account_sid) != 34:
        raise HTTPException(status_code=400, detail="AccountSid must start with 'AC' and be 34 characters long.")

    account_info = await _validate_twilio_credentials(account_sid, auth_token)
    display_name = account_info.get("friendly_name") or None

    binding = db.create_voip_binding(
        agent_name=agent_name,
        account_sid=account_sid,
        auth_token=auth_token,
        from_number=from_number,
        daily_call_cap=config.daily_call_cap,
        display_name=display_name,
        created_by=str(current_user.id) if current_user else None,
    )
    logger.info(f"VoIP binding configured for agent={agent_name} sid={account_sid[:8]}...")
    return VoipBindingResponse(
        agent_name=agent_name,
        configured=True,
        account_sid=binding["account_sid"],
        from_number=binding["from_number"],
        daily_call_cap=binding.get("daily_call_cap"),
        display_name=binding.get("display_name"),
        enabled=binding.get("enabled"),
    )


@auth_router.put(
    "/{agent_name}/voip/enabled",
    response_model=VoipBindingResponse,
    dependencies=[Depends(require_person)],
)
async def set_voip_enabled(
    agent_name: OwnedAgentByName,
    config: VoipEnabledRequest,
):
    """Enable/disable an agent's VoIP without re-entering credentials (owner-only, #28).

    The call path already refuses disabled bindings (voip_service); this flips the
    `enabled` flag in place. 404 when no binding exists so the UI never shows a
    disabled-but-nonexistent state.
    """
    _require_enabled()
    updated = db.set_voip_enabled(agent_name, config.enabled)
    if not updated:
        raise HTTPException(status_code=404, detail="No VoIP binding configured for this agent")
    binding = db.get_voip_binding(agent_name)
    return VoipBindingResponse(
        agent_name=agent_name,
        configured=True,
        account_sid=binding["account_sid"],
        from_number=binding["from_number"],
        daily_call_cap=binding.get("daily_call_cap"),
        display_name=binding.get("display_name"),
        enabled=binding.get("enabled"),
    )


@auth_router.delete("/{agent_name}/voip", dependencies=[Depends(require_person)])
async def delete_voip_binding(agent_name: OwnedAgentByName):
    """Remove the Twilio voice binding for an agent (owner-only)."""
    _require_enabled()
    deleted = db.delete_voip_binding(agent_name)
    return {"deleted": deleted, "agent_name": agent_name}


# ── Outbound trigger ─────────────────────────────────────────────────────────

@auth_router.post("/{agent_name}/voip/call")
async def place_voip_call(
    request: VoipCallRequest,
    agent_name: AuthorizedAgentByName,
    current_user: User = Depends(get_current_user),
    idempotency_key: Optional[str] = Header(None),
):
    """Place an outbound phone call from the agent to a user (JWT/MCP authed).

    Rate-limited per (owner, destination) + a durable per-agent daily cap.
    Accepts an optional Idempotency-Key (Invariant #18) so a retried trigger
    doesn't place two calls.
    """
    # trinity-enterprise#341: refused when this agent's tool access removes call_user.
    assert_tool_allowed(current_user, "call_user", as_agent=agent_name)
    _require_enabled()
    public_url = settings_service.get_public_chat_url_setting()

    # Idempotency gate (#525): a duplicate trigger must not double-dial.
    # trinity-enterprise#830: a client-chosen key is scoped to its caller.
    scope = idempotency_service.make_caller_scope(agent_name, current_user)
    idem = idempotency_service.begin(scope, idempotency_key)
    if idem.replay:
        if idem.in_flight:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT,
                                detail="A duplicate call request is still being processed.")
        return idem.snapshot or {"status": "ringing"}

    # trinity-enterprise#1392: who the call is FOR. An agent's own key resolves
    # to the agent's owner whichever turn it is acting in, so the call carries
    # the person of that turn, as every other route an agent's key dispatches
    # through does. The caller itself stays the accountable party below.
    # abilityai/trinity-enterprise#1857: nor for an admin whose agent handed
    # this turn over. The call's own turns would be rated by the admin's role.
    if (turn_tier_service.turn_origin_is_unnamed_person(db, current_user)
            or turn_tier_service.turn_origin_drops_admin_role(db, current_user, agent_name)):
        idempotency_service.fail(idem)  # nothing dialed
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "reason": "call_not_available_in_this_turn",
                "message": "A phone call cannot be placed from this turn.",
            },
        )
    caller_email = recorded_email(current_user)

    try:
        result = await voip_service.place_outbound_call(
            agent_name=agent_name,
            to_number=request.to_number,
            initiator_user_id=current_user.id,
            initiator_email=caller_email,
            turn_user_id=turn_tier_service.turn_origin_user_id(db, current_user),
            turn_user_email=turn_tier_service.turn_origin_email(db, current_user, caller_email),
            public_url=public_url,
            context=request.context,
            process_transcript=request.process_transcript,
            execution_id=request.execution_id,
            dedup_label=request.dedup_label,
            idempotency_key=request.idempotency_key,
            idempotency_ttl=request.idempotency_ttl,
        )
    except idempotency_service.EffectUnguardedError as e:
        # #2392: pull-mode agent, no usable execution id — nothing dialed, release
        # the outer claim; refused, not retryable.
        idempotency_service.fail(idem)
        raise HTTPException(status_code=422, detail={"reason": "effect_unguarded", "message": str(e)})
    except idempotency_service.IntentInProgressError as e:
        # ent#665: another run is placing this call under the same idempotency key.
        idempotency_service.fail(idem)
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except idempotency_service.EffectInProgressError:
        # Concurrent duplicate dial for the same (execution, number) is mid-flight
        # (#1084). Release the outer trigger claim and surface a retryable 409.
        idempotency_service.fail(idem)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A duplicate call for this execution is already in progress.",
        )
    except HTTPException:
        idempotency_service.fail(idem)  # nothing durable dialed → release the claim
        raise
    except Exception as e:  # noqa: BLE001
        idempotency_service.fail(idem)
        logger.error("VoIP call trigger failed for agent=%s: %s", agent_name, e)
        raise HTTPException(status_code=500, detail="Failed to place call")

    idempotency_service.complete(idem, result.get("call_id"), result)
    suppressed = result.get("sent") is False  # ent#665: nothing was dialed
    await platform_audit_service.log(
        event_type=AuditEventType.EXECUTION,
        event_action="voip_call_suppressed" if suppressed else "voip_call_placed",
        source="api",
        actor_user=current_user,
        target_type="agent",
        target_id=agent_name,
        details={
            "to_number": result.get("to_number"),
            "call_id": result.get("call_id"),
            **({"suppressed_by": result.get("suppressed_by"),
                "idempotency_key": request.idempotency_key,
                "first_sent_at": result.get("first_sent_at"),
                "first_execution_id": result.get("first_execution_id")} if suppressed else {}),
        },
    )
    return result


# ── Media Streams WebSocket (Twilio) ─────────────────────────────────────────

@public_router.websocket("/api/voip/voice/{call_id}")
async def voip_media_stream(
    websocket: WebSocket,
    call_id: str,
    ticket: Optional[str] = Query(default=None),
):
    """Twilio Media Streams bridge — ticket-authed, no JWT (Twilio can't send one)."""
    from adapters.transports.twilio_media_stream import handle_media_stream
    await handle_media_stream(websocket, call_id, ticket)
