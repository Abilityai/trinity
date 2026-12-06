"""Google Chat binding and agent-posting logic (GCHAT-001).

The business half of `routers/google_chat.py` (Invariant #1): validating and
storing a binding, describing it without its secrets, re-checking it, and an
agent's post into an allowed space. Errors are raised as
`GoogleChatBindingError(status_code, detail)` for the router to map.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import List, Optional

from database import db
from services import channel_history, google_chat_service, idempotency_service, rate_limiter
from services.google_chat_auth import (
    GoogleAuthError,
    GoogleServiceAccountError,
    parse_service_account_key,
    token_cache,
)

logger = logging.getLogger(__name__)

CHANNEL = "google_chat"
MESSAGE_MAX = 4000
PROACTIVE_WINDOW_SECONDS = 3600
PROACTIVE_PER_SPACE = 10
PROACTIVE_PER_AGENT = 100

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_ROOM_URL_RE = re.compile(r"^https://(?:mail\.google\.com/chat/u/\d+/#chat/space|chat\.google\.com/room)/([A-Za-z0-9_-]+)")


class GoogleChatBindingError(Exception):
    def __init__(self, status_code: int, detail):
        super().__init__(str(detail))
        self.status_code = status_code
        self.detail = detail


# ---------------------------------------------------------------------------
# Input normalisation
# ---------------------------------------------------------------------------

def normalize_space(value: str) -> str:
    """`spaces/X` from `spaces/X`, a bare id, or a Chat room URL; raises 400."""
    v = (value or "").strip()
    m = _ROOM_URL_RE.match(v)
    if m:
        v = f"spaces/{m.group(1)}"
    elif v and "/" not in v:
        v = f"spaces/{v}"
    if not google_chat_service.is_valid_space_name(v):
        raise GoogleChatBindingError(
            400, f"'{value}' is not a Google Chat space. Use the space id from the space URL, "
                 "for example spaces/AAAAbCdEfGh.")
    return v


def normalize_spaces(values: Optional[List[str]]) -> List[str]:
    out: List[str] = []
    for v in values or []:
        if not (v or "").strip():
            continue
        s = normalize_space(v)
        if s not in out:
            out.append(s)
    return out


def normalize_emails(values: Optional[List[str]]) -> List[str]:
    out: List[str] = []
    for v in values or []:
        e = (v or "").strip().lower()
        if not e:
            continue
        if not _EMAIL_RE.match(e):
            raise GoogleChatBindingError(400, f"'{v}' is not an email address, for example user@example.com.")
        if e not in out:
            out.append(e)
    return out


# ---------------------------------------------------------------------------
# Describe / bind / settings / delete
# ---------------------------------------------------------------------------

def _service_account_email(creds: Optional[dict]) -> Optional[str]:
    try:
        return json.loads((creds or {}).get("service_account_key") or "{}").get("client_email")
    except (TypeError, ValueError):
        return None


def describe(agent_name: str, transport_running: bool = False) -> dict:
    binding = db.get_google_chat_binding(agent_name)
    if not binding:
        return {"agent_name": agent_name, "configured": False, "transport_running": transport_running}
    creds = db.get_google_chat_credentials(agent_name) or {}
    return {
        **{k: binding[k] for k in ("agent_name", "allowed_spaces", "allowed_emails", "allow_direct_messages",
                                   "allow_proactive", "enabled", "last_error", "last_event_at")},
        "configured": True,
        "service_account_email": _service_account_email(creds),
        "project_id": creds.get("project_id"),
        "subscription": creds.get("subscription"),
        "transport_running": transport_running,
    }


async def _check_credentials(key, subscription: str) -> None:
    """Mint a token and confirm the key can consume the subscription."""
    try:
        token = await token_cache.get_token(key)
    except GoogleAuthError as e:
        raise GoogleChatBindingError(400, str(e))
    try:
        granted = await google_chat_service.check_subscription_permissions(token, subscription)
    except google_chat_service.GoogleChatApiError as e:
        if e.status == 404:
            raise GoogleChatBindingError(400, f"Pub/Sub subscription {subscription} was not found.")
        logger.warning("[google-chat] subscription permission check failed for %s: %s", subscription, e)
        raise GoogleChatBindingError(
            502, f"Could not check the Pub/Sub subscription (Google answered HTTP {e.status}; details in backend logs).")
    if "pubsub.subscriptions.consume" not in granted:
        raise GoogleChatBindingError(
            400, f"The service account {key.client_email} cannot read {subscription}. Grant it "
                 "the Pub/Sub Subscriber role on that subscription.")


async def bind(agent_name: str, *, service_account_key: str, project_id: str, subscription: str,
               allowed_spaces, allowed_emails, allow_direct_messages: bool, allow_proactive: bool) -> dict:
    try:
        key = parse_service_account_key(service_account_key)
    except GoogleServiceAccountError as e:
        raise GoogleChatBindingError(400, str(e))
    try:
        sub = google_chat_service.normalize_subscription(project_id, subscription)
    except ValueError as e:
        raise GoogleChatBindingError(400, str(e))
    spaces = normalize_spaces(allowed_spaces)
    emails = normalize_emails(allowed_emails)
    # #4674: every db call in these async paths hops off the event loop.
    owner = await asyncio.to_thread(db.find_google_chat_agent_by_subscription, sub)
    if owner and owner != agent_name:
        raise GoogleChatBindingError(409, f"This subscription is already bound to agent '{owner}'.")
    token_cache.invalidate(key.client_email)
    await _check_credentials(key, sub)
    await asyncio.to_thread(
        db.create_google_chat_binding,
        agent_name=agent_name,
        credentials={
            "service_account_key": service_account_key.strip(),
            "project_id": project_id.strip(),
            "subscription": sub,
        },
        allowed_spaces=spaces,
        allowed_emails=emails,
        allow_direct_messages=allow_direct_messages,
        allow_proactive=allow_proactive,
    )
    logger.info("[google-chat] binding configured for agent %s (sa=%s, %d space(s))",
                agent_name, key.client_email, len(spaces))
    return await asyncio.to_thread(describe, agent_name)


def update_settings(agent_name: str, *, allowed_spaces=None, allowed_emails=None,
                    allow_direct_messages=None, allow_proactive=None, enabled=None) -> dict:
    if not db.get_google_chat_binding(agent_name):
        raise GoogleChatBindingError(404, "No Google Chat binding for this agent.")
    db.update_google_chat_settings(
        agent_name,
        allowed_spaces=None if allowed_spaces is None else normalize_spaces(allowed_spaces),
        allowed_emails=None if allowed_emails is None else normalize_emails(allowed_emails),
        allow_direct_messages=allow_direct_messages,
        allow_proactive=allow_proactive,
        enabled=enabled,
    )
    return describe(agent_name)


def delete(agent_name: str) -> None:
    creds = db.get_google_chat_credentials(agent_name)
    if not db.delete_google_chat_binding(agent_name):
        raise GoogleChatBindingError(404, "No Google Chat binding for this agent.")
    email = _service_account_email(creds)
    if email:
        token_cache.invalidate(email)


def _key_for(agent_name: str):
    creds = db.get_google_chat_credentials(agent_name)
    if not creds:
        raise GoogleChatBindingError(404, "No Google Chat binding for this agent.")
    try:
        return parse_service_account_key(creds["service_account_key"]), creds
    except GoogleServiceAccountError as e:
        raise GoogleChatBindingError(400, str(e))


async def check_binding(agent_name: str, space: Optional[str], message: str) -> dict:
    key, creds = await asyncio.to_thread(_key_for, agent_name)
    await _check_credentials(key, creds["subscription"])
    if not space:
        return {"ok": True, "message": f"Credentials work: {key.client_email} can read the subscription."}
    target = normalize_space(space)
    binding = await asyncio.to_thread(db.get_google_chat_binding, agent_name) or {}
    if target not in binding.get("allowed_spaces", []):
        raise GoogleChatBindingError(400, f"{target} is not in this binding's allowed spaces.")
    token = await token_cache.get_token(key)
    try:
        await google_chat_service.create_message(token, target, message)
    except google_chat_service.GoogleChatApiError as e:
        logger.warning("[google-chat] test message to %s failed for %s: %s", target, agent_name, e)
        hint = " Add the Chat app to the space first." if e.status in (403, 404) else ""
        raise GoogleChatBindingError(
            502, f"Google Chat refused the test message (HTTP {e.status}; details in backend logs).{hint}")
    return {"ok": True, "message": f"Test message posted to {target}."}


# ---------------------------------------------------------------------------
# Agent-facing reads and posts (MCP list_channel_groups / send_group_message)
# ---------------------------------------------------------------------------

def list_spaces(agent_name: str) -> dict:
    binding = db.get_google_chat_binding(agent_name)
    spaces = [] if not binding else [
        {"channel_type": CHANNEL, "space": s, "allow_proactive": binding["allow_proactive"]}
        for s in binding["allowed_spaces"]
    ]
    return {"spaces": spaces, "count": len(spaces), "configured": bool(binding),
            "enabled": bool(binding and binding["enabled"])}


async def post_agent_message(agent_name: str, *, space: str, message: str, thread_name: Optional[str],
                             idempotency_key=None, idempotency_ttl=None, execution_id=None) -> dict:
    text = (message or "").strip()
    if not text:
        raise GoogleChatBindingError(400, "Message cannot be empty")
    if len(text) > MESSAGE_MAX:
        raise GoogleChatBindingError(400, f"Message exceeds {MESSAGE_MAX} character limit")
    binding = await asyncio.to_thread(db.get_google_chat_binding, agent_name)
    if not binding or not binding["enabled"]:
        raise GoogleChatBindingError(404, "No enabled Google Chat binding for this agent (not bound).")
    target = normalize_space(space)
    if target not in binding["allowed_spaces"]:
        raise GoogleChatBindingError(404, f"Space {target} is not bound to this agent.")
    if thread_name and not google_chat_service.is_valid_thread_name(thread_name, target):
        raise GoogleChatBindingError(400, "thread_name must be a thread of the same space "
                                          "(spaces/<space>/threads/<thread>).")
    if not binding["allow_proactive"]:
        raise GoogleChatBindingError(403, {
            "code": "proactive_not_allowed",
            "message": ("Proactive messages are not enabled for this agent's Google Chat binding. "
                        "Enable 'Allow proactive messages' (agent > Channels > Google Chat) to let "
                        "this agent post unprompted."),
        })

    async with idempotency_service.intent_guard(
        "group_message",
        agent_name=agent_name,
        target=f"{CHANNEL}:{target}",
        idempotency_key=idempotency_key,
        ttl_seconds=idempotency_ttl,
        execution_id=execution_id,
    ) as intent:
        if intent.suppressed:
            await channel_history.record_group_suppression(
                agent_name, CHANNEL, target, intent, idempotency_key)
            return {"channel_type": CHANNEL, "space": target, "thread_name": thread_name,
                    **intent.result_fields()}

        rate_limiter.enforce(f"gchat_proactive:{agent_name}:{target}", PROACTIVE_PER_SPACE,
                             PROACTIVE_WINDOW_SECONDS,
                             detail=f"Too many messages to this space (cap {PROACTIVE_PER_SPACE}/hour).")
        rate_limiter.enforce(f"gchat_proactive:{agent_name}", PROACTIVE_PER_AGENT, PROACTIVE_WINDOW_SECONDS,
                             detail=f"Too many proactive messages from this agent (cap {PROACTIVE_PER_AGENT}/hour).")

        key, _creds = await asyncio.to_thread(_key_for, agent_name)
        try:
            token = await token_cache.get_token(key)
            from adapters.google_chat_adapter import GoogleChatAdapter
            posted = await google_chat_service.create_message(
                token, target, GoogleChatAdapter().format_response(text), thread_name=thread_name)
        except (GoogleAuthError, google_chat_service.GoogleChatApiError) as e:
            logger.warning("[google-chat] agent post to %s failed for %s: %s", target, agent_name, e)
            raise GoogleChatBindingError(
                502, f"Google Chat send failed ({type(e).__name__}; details in backend logs).")

        # The reply to this post lands in its thread; record the post there so
        # the agent sees what it said when someone answers (#1649 semantics).
        from adapters.google_chat_adapter import session_key_for_thread
        posted_thread = (posted.get("thread") or {}).get("name") or thread_name
        session_identifier = session_key_for_thread(target, posted_thread) if posted_thread else None
        intent.record = {"session_identifier": session_identifier}
        channel_history.persist_outbound_group_message(
            agent_name=agent_name, channel=CHANNEL, session_identifier=session_identifier, text=text)
        return {
            "sent": True,
            "channel_type": CHANNEL,
            "space": target,
            "thread_name": posted_thread,
            "message_name": posted.get("name"),
            **intent.result_fields(),
        }
