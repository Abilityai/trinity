# mcp: channels.ts (list_channel_groups, send_group_message with channel_type google_chat_webhook → /google-chat-webhooks/targets, /messages); binding CRUD and Test are an owner grant surface, human-only
"""Google Chat incoming-webhook bindings (GCHAT-WEBHOOK).

Thin HTTP layer over `services/google_chat_webhook_binding_service.py`. The
channel is one-way: posts go into the space; nothing comes back.

- GET    /api/agents/{agent_name}/google-chat-webhooks                  — bindings (masked URLs)
- GET    /api/agents/{agent_name}/google-chat-webhooks/targets          — what the agent may post to
- PUT    /api/agents/{agent_name}/google-chat-webhooks/{webhook_name}   — create / replace URL / settings
- DELETE /api/agents/{agent_name}/google-chat-webhooks/{webhook_name}   — remove
- POST   /api/agents/{agent_name}/google-chat-webhooks/{webhook_name}/test      — test message
- POST   /api/agents/{agent_name}/google-chat-webhooks/{webhook_name}/messages  — agent post
"""

import logging

from fastapi import APIRouter, Depends, HTTPException

from dependencies import (
    AuthorizedAgentByName,
    OwnedAgentByName,
    agent_may_reach,
    get_current_user,
    require_interactive,
    require_person,
)
from models import GoogleChatWebhookMessageRequest, GoogleChatWebhookSetRequest, User
from database import db
from services import channel_history, idempotency_service
from services import google_chat_webhook_binding_service as svc
from services.tool_access_guard import assert_tool_allowed

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/agents", tags=["google-chat-webhooks"])


def _http(e: svc.GoogleChatWebhookBindingError) -> HTTPException:
    if isinstance(e, svc.QuietHoursHeld):
        # GCHAT-QUIET: a structured refusal the caller can act on (hold, retry at opens_at).
        return HTTPException(status_code=e.status_code, detail=e.body(), headers=e.headers)
    return HTTPException(status_code=e.status_code, detail=e.detail, headers=e.headers)


@router.get("/{agent_name}/google-chat-webhooks", dependencies=[Depends(require_person)])
async def list_google_chat_webhooks(agent_name: AuthorizedAgentByName):
    """Bindings with the space and a masked URL; never the key or token."""
    return svc.describe(agent_name)


@router.get("/{agent_name}/google-chat-webhooks/targets")
async def list_google_chat_webhook_targets(agent_name: AuthorizedAgentByName):
    """Enabled bindings an agent can post to: names and spaces, no URL."""
    return svc.list_targets(agent_name)


@router.put("/{agent_name}/google-chat-webhooks/{webhook_name}", dependencies=[Depends(require_interactive)])
async def set_google_chat_webhook(agent_name: OwnedAgentByName, webhook_name: str,
                                  request: GoogleChatWebhookSetRequest,
                                  current_user: User = Depends(get_current_user)):
    """Owner grant: bind (or rebind) a webhook URL, or change its settings.
    A person at an interactive session only (the Telegram/WhatsApp precedent).
    `copy_url_from` reuses the URL of a binding on another agent the same person
    owns, read server-side."""
    def may_use_source(source_agent: str) -> bool:
        return bool(db.can_user_share_agent(current_user.username, source_agent)
                    and agent_may_reach(current_user, source_agent, manage=True))

    try:
        return svc.set_webhook(agent_name, webhook_name, webhook_url=request.webhook_url,
                               message_prefix=request.message_prefix, enabled=request.enabled,
                               notify_min_priority=request.notify_min_priority,
                               requires_approval=request.requires_approval,
                               approval_notice=request.approval_notice,
                               copy_url_from=request.copy_url_from, may_use_source=may_use_source,
                               quiet_hours=request.quiet_hours)
    except svc.GoogleChatWebhookBindingError as e:
        raise _http(e) from None


@router.delete("/{agent_name}/google-chat-webhooks/{webhook_name}", dependencies=[Depends(require_person)])
async def delete_google_chat_webhook(agent_name: OwnedAgentByName, webhook_name: str):
    try:
        return svc.delete_webhook(agent_name, webhook_name)
    except svc.GoogleChatWebhookBindingError as e:
        raise _http(e) from None


@router.post("/{agent_name}/google-chat-webhooks/{webhook_name}/test", dependencies=[Depends(require_person)])
async def test_google_chat_webhook(agent_name: OwnedAgentByName, webhook_name: str):
    """Posts a message that says it is a test and asks the space to ignore it."""
    try:
        return await svc.test_webhook(agent_name, webhook_name)
    except svc.GoogleChatWebhookBindingError as e:
        raise _http(e) from None


@router.post("/{agent_name}/google-chat-webhooks/{webhook_name}/messages")
async def send_google_chat_webhook_message(
    agent_name: OwnedAgentByName,
    webhook_name: str,
    request: GoogleChatWebhookMessageRequest,
    current_user: User = Depends(get_current_user),
):
    """An agent's post through a binding a person set up (a use of that grant).
    Gated like every channel send; capped per agent and per binding."""
    assert_tool_allowed(current_user, "send_group_message", as_agent=agent_name)
    target = f"google_chat_webhook:{webhook_name}"
    try:
        async with idempotency_service.intent_guard(
            "group_message",
            agent_name=agent_name,
            target=target,
            idempotency_key=request.idempotency_key,
            ttl_seconds=request.idempotency_ttl,
            execution_id=request.execution_id,
        ) as intent:
            if intent.suppressed:
                await channel_history.record_group_suppression(
                    agent_name, "google_chat_webhook", webhook_name, intent, request.idempotency_key)
                return {"sent": True, "webhook": webhook_name, "thread_key": request.thread_key,
                        **intent.result_fields()}
            try:
                out = await svc.post_agent_message(
                    agent_name, webhook_name, message=request.message, thread_key=request.thread_key,
                    answer_item_id=request.answer_item_id, run_execution_id=request.run_execution_id,
                    card=request.card, priority=request.priority)
            except svc.GoogleChatWebhookBindingError as e:
                raise _http(e) from None
            return {**out, **intent.result_fields()}
    except idempotency_service.EffectInProgressError as e:
        # ent#665: another run is sending under this key right now — retryable.
        raise HTTPException(status_code=409, detail=str(e)) from None
