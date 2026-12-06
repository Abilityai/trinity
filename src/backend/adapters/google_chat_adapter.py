"""Google Chat channel adapter (GCHAT-001).

Parses Google Chat events into `NormalizedMessage` and sends replies back into
the same Chat thread as the binding's Chat app. Transport-agnostic: the Pub/Sub
pull transport (`adapters/transports/google_chat_pubsub.py`) hands it decoded
events; an HTTP endpoint transport would hand it the same events.

Binding model: one binding per agent, each its own Chat app with its own Pub/Sub
subscription, so the subscription a message came from names the agent. The
raw event the transport passes in is `{"event": <chat event>, "binding":
BindingView}` and the binding's allow-lists are applied here (`evaluate`), before
the router ever sees the message.

Session mapping: a space message's session is its thread (`<space>:<thread>`,
sender dropped, Slack #903 semantics) so every reply in a thread continues one
conversation; a DM is per sender (`<space>:dm:<sender>`).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
from dataclasses import dataclass, field
from typing import List, Optional, Tuple

from adapters.base import ChannelAdapter, ChannelResponse, NormalizedMessage
from services import google_chat_service

logger = logging.getLogger(__name__)

CHANNEL = "google_chat"
SOURCE_INTERACTION = "interaction"
SOURCE_WORKSPACE_EVENTS = "workspace_events"
WORKSPACE_MESSAGE_CREATED = "google.workspace.chat.message.v1.created"

# Verdicts `evaluate` returns. Refusals are audited by the transport.
ACCEPTED = "accepted"
REFUSAL_VERDICTS = frozenset({"space_not_allowed", "dm_not_allowed", "email_not_allowed"})

# An inlined outbound file block larger than this is replaced by a note: Chat
# media upload needs user authentication, which a Chat app does not have.
INLINE_FILE_LIMIT = 3000


class GoogleChatDecodeError(ValueError):
    """A Pub/Sub message whose data is not a Chat event. Redelivery cannot fix it."""


@dataclass
class BindingView:
    """The non-secret part of a binding the adapter needs to judge a message."""

    agent_name: str
    allowed_spaces: List[str] = field(default_factory=list)
    allowed_emails: List[str] = field(default_factory=list)
    allow_direct_messages: bool = True

    @classmethod
    def from_binding(cls, binding: dict) -> "BindingView":
        return cls(
            agent_name=binding["agent_name"],
            allowed_spaces=list(binding.get("allowed_spaces") or []),
            allowed_emails=list(binding.get("allowed_emails") or []),
            allow_direct_messages=bool(binding.get("allow_direct_messages", True)),
        )


# ---------------------------------------------------------------------------
# Decoding
# ---------------------------------------------------------------------------

def _space_from_message_name(name: Optional[str]) -> Optional[str]:
    if not name or not name.startswith("spaces/"):
        return None
    parts = name.split("/")
    return "/".join(parts[:2]) if len(parts) >= 2 else None


def decode_pubsub_message(received: dict) -> Optional[dict]:
    """Decode one Pub/Sub `ReceivedMessage` into a Chat event dict.

    Returns None for an event type this channel does not handle. Raises
    `GoogleChatDecodeError` for data that is not a Chat event at all.
    Accepts the Chat interaction-event format, the Workspace add-on envelope
    (`chat.messagePayload` and friends) and a Workspace Events API
    `message.v1.created` CloudEvent (tagged `source = workspace_events`).
    """
    message = (received or {}).get("message") or {}
    data = message.get("data")
    if not data:
        raise GoogleChatDecodeError("Pub/Sub message has no data")
    try:
        raw = base64.b64decode(data, validate=True)
        payload = json.loads(raw)
    except (binascii.Error, ValueError, TypeError):
        raise GoogleChatDecodeError("Pub/Sub data is not base64 JSON") from None
    if not isinstance(payload, dict):
        raise GoogleChatDecodeError("Pub/Sub data is not a JSON object")

    attributes = message.get("attributes") or {}
    ce_type = attributes.get("ce-type")
    if ce_type:
        if ce_type != WORKSPACE_MESSAGE_CREATED:
            return None
        msg = payload.get("message")
        if not isinstance(msg, dict):
            raise GoogleChatDecodeError("message.created event without a message")
        space = (msg.get("space") or {}).get("name") or _space_from_message_name(msg.get("name"))
        return {
            "type": "MESSAGE",
            "source": SOURCE_WORKSPACE_EVENTS,
            "space": {"name": space},
            "message": msg,
            "user": msg.get("sender") or {},
        }

    chat = payload.get("chat")
    if isinstance(chat, dict) and "type" not in payload:
        user = chat.get("user") or {}
        for key, kind in (
            ("messagePayload", "MESSAGE"),
            ("addedToSpacePayload", "ADDED_TO_SPACE"),
            ("removedFromSpacePayload", "REMOVED_FROM_SPACE"),
        ):
            body = chat.get(key)
            if isinstance(body, dict):
                ev = {"type": kind, "source": SOURCE_INTERACTION, "space": body.get("space") or {}, "user": user}
                if "message" in body:
                    ev["message"] = body["message"]
                return ev
        return None

    if "type" not in payload:
        raise GoogleChatDecodeError("Pub/Sub data has no Chat event type")
    payload.setdefault("source", SOURCE_INTERACTION)
    return payload


def event_message_name(event: dict) -> Optional[str]:
    """The Chat message resource name (the idempotency key), or None."""
    if event.get("type") != "MESSAGE":
        return None
    return ((event.get("message") or {}).get("name")) or None


def _record_reply_error(agent_name: str, error: str) -> None:
    try:
        from database import db

        db.record_google_chat_error(agent_name, error[:500])
    except Exception:  # noqa: BLE001 - best effort; never masks the send failure
        logger.warning("[google-chat] could not record the reply error for %s", agent_name)


def session_key_for_thread(space: str, thread: str) -> str:
    """Session key for a space thread. Used by inbound and outbound alike."""
    return f"{space}:{thread}"


def _is_dm(space: dict) -> bool:
    return (
        space.get("type") == "DM"
        or space.get("spaceType") == "DIRECT_MESSAGE"
        or bool(space.get("singleUserBotDm"))
    )


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------

class GoogleChatAdapter(ChannelAdapter):
    """Google Chat implementation of the ChannelAdapter ABC."""

    @property
    def channel_type(self) -> str:
        return CHANNEL

    # -- identity & routing ---------------------------------------------------

    def get_rate_key(self, message: NormalizedMessage) -> str:
        return f"{CHANNEL}:{message.metadata.get('agent_name')}:{message.sender_id}"

    def get_session_identifier(self, message: NormalizedMessage) -> str:
        if message.metadata.get("is_dm"):
            return f"{message.channel_id}:dm:{message.sender_id}"
        thread = message.thread_id or message.metadata.get("message_name") or "main"
        return session_key_for_thread(message.channel_id, thread)

    def get_source_identifier(self, message: NormalizedMessage) -> str:
        return f"{CHANNEL}:{message.channel_id}:{message.sender_id}"

    def get_bot_token(self, message: NormalizedMessage) -> Optional[str]:
        """An opaque reply handle: the bound agent's name, never the key.

        The router needs a truthy token to proceed; the credentials stay in the
        database and are loaded only by `send_response`.
        """
        agent = message.metadata.get("agent_name")
        return agent or None

    async def get_agent_name(self, message: NormalizedMessage) -> Optional[str]:
        from database import db

        agent = message.metadata.get("agent_name")
        if not agent:
            return None
        binding = await asyncio.to_thread(db.get_google_chat_binding, agent)  # #4674: off the loop
        if not binding or not binding.get("enabled", True):
            return None
        return agent

    async def resolve_verified_email(self, message: NormalizedMessage) -> Optional[str]:
        """Google asserts the sender's Workspace email in the event itself."""
        email = message.metadata.get("sender_email")
        return email.lower() if email else None

    # -- parsing --------------------------------------------------------------

    def is_active_thread(self, agent_name: str, session_key: str) -> bool:
        """True when the agent already has a conversation in this thread."""
        from database import db

        return db.get_public_chat_session_by_identifier(agent_name, session_key) is not None

    def evaluate(self, raw_event: dict) -> Tuple[Optional[NormalizedMessage], str]:
        """Judge one decoded event against the binding. Returns (message, verdict)."""
        event = raw_event.get("event") or {}
        binding: BindingView = raw_event["binding"]
        if event.get("type") != "MESSAGE":
            return None, "ignored_event_type"
        msg = event.get("message") or {}
        sender = msg.get("sender") or event.get("user") or {}
        if sender.get("type") == "BOT":
            return None, "bot_sender"

        space = event.get("space") or msg.get("space") or {}
        space_name = space.get("name") or _space_from_message_name(msg.get("name"))
        if not space_name:
            return None, "no_space"
        is_dm = _is_dm(space)
        email = sender.get("email") or (event.get("user") or {}).get("email")
        email = email.strip().lower() if isinstance(email, str) and email.strip() else None

        if is_dm:
            if not binding.allow_direct_messages:
                return None, "dm_not_allowed"
        elif space_name not in set(binding.allowed_spaces):
            return None, "space_not_allowed"
        allowed_emails = {e.strip().lower() for e in binding.allowed_emails if e and e.strip()}
        if allowed_emails and email not in allowed_emails:
            return None, "email_not_allowed"

        text = msg.get("argumentText")
        if text is None:
            text = msg.get("text") or ""
        text = text.strip()
        if not text:
            return None, "empty"

        thread = (msg.get("thread") or {}).get("name")
        if event.get("source") == SOURCE_WORKSPACE_EVENTS and not is_dm:
            # Google delivers un-mentioned space messages only through a Workspace
            # Events subscription; answer them only inside a thread the agent is in.
            if not thread or not self.is_active_thread(
                binding.agent_name, session_key_for_thread(space_name, thread)
            ):
                return None, "not_active_thread"

        metadata = {
            "agent_name": binding.agent_name,
            "space_name": space_name,
            "is_dm": is_dm,
            "message_name": msg.get("name"),
            "event_source": event.get("source") or SOURCE_INTERACTION,
        }
        if email:
            metadata["sender_email"] = email
        if sender.get("displayName"):
            metadata["sender_display_name"] = sender["displayName"]
        if not is_dm and space.get("displayName"):
            metadata["channel_name"] = space["displayName"]
        message = NormalizedMessage(
            sender_id=sender.get("name") or "unknown",
            text=text,
            channel_id=space_name,
            thread_id=thread,
            timestamp=msg.get("createTime") or event.get("eventTime") or "",
            metadata=metadata,
        )
        return message, ACCEPTED

    def parse_message(self, raw_event: dict) -> Optional[NormalizedMessage]:
        return self.evaluate(raw_event)[0]

    def format_response(self, text: str) -> str:
        try:
            return google_chat_service.to_chat_text(text)
        except Exception as e:  # noqa: BLE001 - never fail a reply over formatting
            logger.warning("[google-chat] markdown conversion failed, sending plain text: %s", e)
            return text

    # -- sending --------------------------------------------------------------

    async def access_token_for(self, agent_name: str) -> str:
        """Mint (or reuse) the binding's access token. Raises when unbound."""
        from database import db
        from services.google_chat_auth import parse_service_account_key, token_cache

        creds = await asyncio.to_thread(db.get_google_chat_credentials, agent_name)  # #4674
        if not creds:
            raise google_chat_service.GoogleChatApiError("no Google Chat binding for this agent")
        key = parse_service_account_key(creds["service_account_key"])
        return await token_cache.get_token(key)

    def _render(self, response: ChannelResponse) -> str:
        text = self.format_response(response.text or "")
        for f in response.files:
            try:
                body = f.content.decode("utf-8")
            except Exception:  # noqa: BLE001
                body = None
            if body is not None and len(body) <= INLINE_FILE_LIMIT:
                text += f"\n\n*{f.filename}*\n```\n{body}\n```"
            else:
                text += f"\n\n_{f.filename} was too large to include; attachments are not supported on Google Chat._"
        return text

    async def send_response(self, channel_id: str, response: ChannelResponse,
                            thread_id: Optional[str] = None) -> None:
        agent = response.metadata.get("agent_name") or response.metadata.get("bot_token")
        if not agent:
            logger.error("[google-chat] no agent on the response for %s", channel_id)
            return
        token = await self.access_token_for(agent)
        try:
            for part in google_chat_service.split_text(self._render(response)):
                await google_chat_service.create_message(token, channel_id, part, thread_name=thread_id)
        except google_chat_service.GoogleChatApiError as e:
            # Surface it on the binding (the panel's "Needs attention"), then let
            # the router log the failed delivery as it does for every channel.
            await asyncio.to_thread(_record_reply_error, agent, f"Reply to {channel_id} failed: {e}")
            raise

    async def prompt_auth(self, message: NormalizedMessage, agent_name: str,
                          bot_token: Optional[str] = None) -> None:
        """Google already asserts the sender's email; there is nothing to log in with."""
        await self.send_response(
            message.channel_id,
            ChannelResponse(
                text=("This agent only answers people with a verified Google Workspace email. "
                      "Ask the agent's owner to share it with you."),
                metadata={"bot_token": bot_token, "agent_name": agent_name},
            ),
            thread_id=message.thread_id,
        )

    def requester_identity(self, message: NormalizedMessage) -> dict:
        identity = super().requester_identity(message)
        if message.metadata.get("is_dm"):
            identity.pop("requester_chat_id", None)
        return identity
