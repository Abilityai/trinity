# mcp: channels.ts (list_channel_groups, send_group_message → /google-chat/spaces, /google-chat/messages); binding CRUD is an owner grant surface, human-only
"""
Google Chat integration router (GCHAT-001).

Thin HTTP layer over `services/google_chat_binding_service.py`. There is no
public webhook: the Chat app delivers events to Cloud Pub/Sub and the pull
transport (`adapters/transports/google_chat_pubsub.py`) reads them, so every
route here is authenticated.

- GET    /api/agents/{name}/google-chat           — binding status (never the key)
- PUT    /api/agents/{name}/google-chat           — bind a Chat app (signed-in session)
- PUT    /api/agents/{name}/google-chat/settings  — allow-lists and switches
- DELETE /api/agents/{name}/google-chat           — remove the binding
- POST   /api/agents/{name}/google-chat/test      — re-check credentials / post a test message
- GET    /api/agents/{name}/google-chat/spaces    — allowed spaces (MCP list_channel_groups)
- POST   /api/agents/{name}/google-chat/messages  — agent post (MCP send_group_message)
"""

import logging

from fastapi import APIRouter, Depends, HTTPException

from dependencies import (
    AuthorizedAgentByName,
    OwnedAgentByName,
    assert_person,
    get_current_user,
    require_interactive,
    require_person,
)
from models import (
    GoogleChatBindingResponse,
    GoogleChatConfigureRequest,
    GoogleChatMessageRequest,
    GoogleChatSettingsRequest,
    GoogleChatTestRequest,
    User,
)
from services import google_chat_binding_service as svc
from services import idempotency_service
from services.tool_access_guard import assert_tool_allowed

logger = logging.getLogger(__name__)

auth_router = APIRouter(prefix="/api/agents", tags=["google-chat"])


def _transport_running() -> bool:
    from adapters.transports.google_chat_pubsub import get_transport

    t = get_transport()
    return bool(t and t.is_connected)


async def _reconcile_transport() -> None:
    """Pick up a binding change in this worker now; others follow within 30 s."""
    from adapters.transports.google_chat_pubsub import get_transport

    t = get_transport()
    if t is not None and t._running:
        try:
            await t.reconcile()
        except Exception as e:  # noqa: BLE001 - the supervisor retries
            logger.warning("[google-chat] reconcile after change failed: %s", e)


def _raise(e: svc.GoogleChatBindingError):
    raise HTTPException(status_code=e.status_code, detail=e.detail)


@auth_router.get(
    "/{agent_name}/google-chat",
    response_model=GoogleChatBindingResponse,
    dependencies=[Depends(require_person)],
)
async def get_google_chat_binding(agent_name: OwnedAgentByName):
    """Binding status. Shows the service-account email, project and
    subscription, never the key. A person only: it names the Chat app's
    identity and the allowed people."""
    return GoogleChatBindingResponse(**svc.describe(agent_name, _transport_running()))


@auth_router.put(
    "/{agent_name}/google-chat",
    response_model=GoogleChatBindingResponse,
    dependencies=[Depends(require_interactive)],
)
async def configure_google_chat(agent_name: OwnedAgentByName, config: GoogleChatConfigureRequest):
    """Bind a Google Chat app. Binding a credential takes a signed-in session
    (`require_interactive`, trinity-enterprise#719). The key is checked by
    minting a token and testing consume permission on the subscription."""
    try:
        result = await svc.bind(
            agent_name,
            service_account_key=config.service_account_key.get_secret_value(),
            project_id=config.project_id,
            subscription=config.subscription,
            allowed_spaces=config.allowed_spaces,
            allowed_emails=config.allowed_emails,
            allow_direct_messages=config.allow_direct_messages,
            allow_proactive=config.allow_proactive,
        )
    except svc.GoogleChatBindingError as e:
        _raise(e)
    await _reconcile_transport()
    return GoogleChatBindingResponse(**{**result, "transport_running": _transport_running()})


@auth_router.put(
    "/{agent_name}/google-chat/settings",
    response_model=GoogleChatBindingResponse,
    dependencies=[Depends(require_person)],
)
async def update_google_chat_settings(
    agent_name: OwnedAgentByName,
    request: GoogleChatSettingsRequest,
    current_user: User = Depends(get_current_user),
):
    """Allow-lists, DMs, proactive consent and the on/off switch. Human-only:
    an agent key resolves to its owner on REST, and an agent must not widen
    who may reach it or grant itself proactive consent (ent#223)."""
    assert_person(current_user)
    try:
        result = svc.update_settings(
            agent_name,
            allowed_spaces=request.allowed_spaces,
            allowed_emails=request.allowed_emails,
            allow_direct_messages=request.allow_direct_messages,
            allow_proactive=request.allow_proactive,
            enabled=request.enabled,
        )
    except svc.GoogleChatBindingError as e:
        _raise(e)
    await _reconcile_transport()
    return GoogleChatBindingResponse(**{**result, "transport_running": _transport_running()})


@auth_router.delete("/{agent_name}/google-chat", dependencies=[Depends(require_person)])
async def delete_google_chat_binding(agent_name: OwnedAgentByName):
    """Remove the binding. The Chat app and its Google Cloud resources stay."""
    try:
        svc.delete(agent_name)
    except svc.GoogleChatBindingError as e:
        _raise(e)
    await _reconcile_transport()
    return {"ok": True}


@auth_router.post("/{agent_name}/google-chat/test", dependencies=[Depends(require_person)])
async def test_google_chat_binding(agent_name: OwnedAgentByName, request: GoogleChatTestRequest):
    """Re-check the stored credentials; with a space, post a test message."""
    try:
        return await svc.check_binding(agent_name, request.space, request.message)
    except svc.GoogleChatBindingError as e:
        _raise(e)


@auth_router.get("/{agent_name}/google-chat/spaces")
async def list_google_chat_spaces(agent_name: AuthorizedAgentByName):
    """The spaces this agent may post to (MCP `list_channel_groups`). Ids only."""
    return svc.list_spaces(agent_name)


@auth_router.post("/{agent_name}/google-chat/messages")
async def send_google_chat_message(
    agent_name: OwnedAgentByName,
    request: GoogleChatMessageRequest,
    current_user: User = Depends(get_current_user),
):
    """Post into an allowed space as the Chat app (MCP `send_group_message`).

    Needs the binding's proactive consent; capped per space and per agent;
    honours the ent#665 intent key. Returns the post's `thread_name` so the
    agent can follow up in the same thread, where replies continue the
    conversation.
    """
    # trinity-enterprise#341: refused when this agent's tool access removes send_group_message.
    assert_tool_allowed(current_user, "send_group_message", as_agent=agent_name)
    try:
        return await svc.post_agent_message(
            agent_name,
            space=request.space,
            message=request.message,
            thread_name=request.thread_name,
            idempotency_key=request.idempotency_key,
            idempotency_ttl=request.idempotency_ttl,
            execution_id=request.execution_id,
        )
    except svc.GoogleChatBindingError as e:
        _raise(e)
    except idempotency_service.EffectInProgressError as e:
        # ent#665: another run is sending under this key right now — retryable.
        raise HTTPException(status_code=409, detail=str(e))
