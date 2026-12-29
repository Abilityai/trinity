"""
Slack channel adapter implementation.

Handles Slack-specific message parsing, response formatting (with chat:write.customize),
user verification, and agent resolution via channel bindings.

Supports:
- Channel @mentions → routed to channel-bound agent
- DMs → routed to default agent or agent picker
- chat:write.customize for per-agent name/avatar on responses

Transport-agnostic — works with both Socket Mode and webhook transports.
"""

import asyncio
import logging
import re
import secrets
import string
from typing import Optional

from database import db
from config import SLACK_AUTO_VERIFY_EMAIL
from services import channel_login_limit, login_policy_gate
from services.slack_service import slack_service
from services.email_service import email_service
from adapters import slack_sign_in
from adapters.base import ChannelAdapter, FileAttachment, NormalizedMessage, ChannelResponse

logger = logging.getLogger(__name__)


# ent#849: strong refs so a detached code send is not garbage-collected mid-flight.
_verification_code_tasks: set = set()


async def _send_code_if_allowed(user_id: str, team_id: str, email: str) -> None:
    """Mint and send a verification code off the reply path (policy-refused mode)."""
    try:
        if not login_policy_gate.email_code_allowed_for(email):
            return
        code = SlackAdapter._generate_verification_code()
        db.update_slack_pending_verification(user_id, team_id, code=code)
        await email_service.send_verification_code(email, code)
    except Exception:
        logger.exception("Failed to issue Slack verification code")


class SlackAdapter(ChannelAdapter):
    """Slack implementation of ChannelAdapter with multi-agent channel routing."""

    # =========================================================================
    # ChannelAdapter interface — identity & routing
    # =========================================================================

    @property
    def channel_type(self) -> str:
        return "slack"

    def get_rate_key(self, message: NormalizedMessage) -> str:
        return f"slack:{message.metadata.get('team_id')}:{message.sender_id}"

    def get_session_identifier(self, message: NormalizedMessage) -> str:
        """Conversation-scope key for the public-chat session (#903).

        DMs stay per-user (``team:sender:channel``) — one continuous per-user
        conversation, no threads. Channel messages are **thread-scoped**
        (``team:channel:thread``) with ``sender_id`` deliberately dropped so a
        multi-participant thread shares one context and a fresh top-level
        @mention (which mints a new ``thread_id = ts``) starts clean. Per-speaker
        attribution moves to the stored ``sender_label`` on each message row, so
        dropping ``sender_id`` here no longer loses who-said-what.
        """
        team_id = message.metadata.get("team_id") or "unknown"
        if message.metadata.get("is_dm", False):
            return f"{team_id}:{message.sender_id}:{message.channel_id}"
        return f"{team_id}:{message.channel_id}:{message.thread_id}"

    def get_source_identifier(self, message: NormalizedMessage) -> str:
        return f"slack:{message.metadata.get('team_id')}:{message.sender_id}"

    # (address, link time) for a signed-in person's direct message, decided in
    # `handle_sign_in`: the access gate swallows a failed lookup.
    _CHOSEN_ADDRESS_KEY = "_slack_chosen_address"

    async def handle_sign_in(
        self, message: NormalizedMessage, agent_name: str, bot_token: Optional[str]
    ) -> bool:
        """abilityai/trinity-enterprise#1688: `login`, `logout`, `whoami` and the emailed
        code, and which address every other direct message of a signed-in
        person uses. A sign-in that cannot be read refuses the message:
        neither a visitor nor the account is safe to assume."""
        handled, reply = await slack_sign_in.answer(self, message, agent_name)
        if not handled and message.metadata.get("is_dm") is True:
            try:
                row = await asyncio.to_thread(
                    db.get_slack_sign_in, message.metadata.get("team_id"), message.sender_id)
                if row:
                    profile = await self.profile_address(message)
                    message.metadata[self._CHOSEN_ADDRESS_KEY] = await asyncio.to_thread(
                        slack_sign_in.choose_address, agent_name, row, profile)
            except Exception as e:  # noqa: BLE001
                logger.warning(f"[SLACK] Sign-in lookup failed: {type(e).__name__}")
                handled, reply = True, slack_sign_in.UNREADABLE
        if reply:
            await self.send_response(
                message.channel_id,
                ChannelResponse(text=reply, metadata={"bot_token": bot_token, "agent_name": agent_name}),
                thread_id=message.thread_id,
            )
        return handled

    async def resolve_verified_email(
        self, message: NormalizedMessage
    ) -> Optional[str]:
        """The sender's address: in a direct message of a signed-in person the
        one `handle_sign_in` chose, otherwise the Slack profile's (#311).

        The link time goes on the message only with an address that an emailed
        code confirmed and that names an account on this agent."""
        message.metadata.pop(self.CHAT_LINK_VERIFIED_AT_KEY, None)
        chosen = message.metadata.get(self._CHOSEN_ADDRESS_KEY)
        if chosen:
            address, link_time = chosen
            if link_time:
                message.metadata[self.CHAT_LINK_VERIFIED_AT_KEY] = link_time
            return address
        return await self.profile_address(message)

    def email_identifies_sender(self, message: NormalizedMessage, email: Optional[str]) -> bool:
        """abilityai/trinity-enterprise#1688: only a sign-in address, only in a direct
        message. The profile address is the workspace's word, not proof."""
        address, link_time = message.metadata.get(self._CHOSEN_ADDRESS_KEY) or (None, None)
        return (message.metadata.get("is_dm") is True and bool(link_time)
                and bool(email) and email == address)

    async def prompt_auth(
        self, message: NormalizedMessage, agent_name: str, bot_token: Optional[str] = None
    ) -> None:
        """Slack never delivers a message starting with "/", and signing in
        works in a direct message only."""
        how = ("Send `login your@email.com` and I'll email you a 6-digit code."
               if message.metadata.get("is_dm") is True
               else "Write to me in a direct message instead.")
        await self.send_response(
            message.channel_id,
            ChannelResponse(
                text=f"This agent needs a verified email, and I can't see one on your Slack profile. {how}",
                metadata={"bot_token": bot_token, "agent_name": agent_name},
            ),
            thread_id=message.thread_id,
        )

    async def profile_address(self, message: NormalizedMessage) -> Optional[str]:
        """The address on the sender's Slack profile (`users.info`)."""
        bot_token = self.get_bot_token(message)
        if not bot_token:
            return None
        try:
            email = await slack_service.get_user_email(bot_token, message.sender_id)
        except Exception as e:
            logger.warning(f"Slack profile address lookup failed: {e}")
            return None
        return email.lower() if email else None

    def get_bot_token(self, message: NormalizedMessage) -> Optional[str]:
        team_id = message.metadata.get("team_id")
        if not team_id:
            return None
        # New: slack_workspaces table
        token = db.get_slack_workspace_bot_token(team_id)
        if token:
            return token
        # Legacy: slack_link_connections
        connection = db.get_slack_connection_by_team(team_id)
        if connection:
            return connection.get("slack_bot_token")
        return None

    # =========================================================================
    # ChannelAdapter interface — message processing
    # =========================================================================

    def parse_message(self, raw_event: dict) -> Optional[NormalizedMessage]:
        """
        Parse a Slack event_callback payload into a NormalizedMessage.

        Handles:
        - message.im (DM to bot)
        - app_mention (bot @mentioned in channel)
        - message in thread where bot already responded (no @mention needed)
        """
        event = raw_event.get("event", {})
        team_id = raw_event.get("team_id")
        event_type = event.get("type")

        message = None
        # Handle DM messages
        if event_type == "message" and event.get("channel_type") == "im":
            message = self._parse_dm(event, team_id)
        # Handle @mentions in channels
        elif event_type == "app_mention":
            message = self._parse_mention(event, team_id)
        # Handle thread replies in bot channels (no @mention needed)
        elif event_type == "message" and event.get("thread_ts"):
            message = self._parse_thread_reply(event, team_id)

        if message is None:
            return None
        return self._stamp_recipient_bot(message, raw_event, team_id)

    def _stamp_recipient_bot(self, message, raw_event: dict, team_id):
        """ent#222: record WHICH bot received this event so the router can route a
        per-agent dedicated bot (over the channel binding). ``authorizations[0]
        .user_id`` is the bot the event was delivered to; ``api_app_id`` its app.
        Additive metadata — inert unless a per-agent resolver is registered."""
        auths = raw_event.get("authorizations") or []
        recipient_bot = (
            auths[0].get("user_id") if auths and isinstance(auths[0], dict) else None
        )
        md = dict(getattr(message, "metadata", None) or {})
        md.update({
            "slack_team_id": team_id,
            "slack_recipient_bot_user_id": recipient_bot,
            "slack_recipient_app_id": raw_event.get("api_app_id"),
        })
        try:
            return message.model_copy(update={"metadata": md})
        except Exception:  # noqa: BLE001 — never fail parsing over metadata
            return message

    def format_response(self, text: str) -> str:
        """Convert standard markdown to Slack mrkdwn format.

        Uses our own renderer (#293) — the third-party slackify-markdown
        library dropped nested-list indent, swallowed blank lines before
        headings, prefixed only the first blockquote line, and passed
        tables through unchanged. See `services.slack_mrkdwn` for the
        replacement and `tests/unit/test_slack_mrkdwn.py` for coverage.
        """
        try:
            from services.slack_mrkdwn import to_slack_mrkdwn
            return to_slack_mrkdwn(text)
        except Exception as e:
            logger.warning(f"Slack markdown conversion failed, sending plain text: {e}")
            return text

    async def send_response(
        self,
        channel_id: str,
        response: ChannelResponse,
        thread_id: Optional[str] = None
    ) -> None:
        """Send response with agent identity via chat:write.customize."""
        bot_token = response.metadata.get("bot_token")
        if not bot_token:
            logger.error(f"No bot token in response metadata for channel {channel_id}")
            return

        agent_name = response.metadata.get("agent_name")
        avatar_url = response.metadata.get("agent_avatar_url")

        # Upload extracted outbound files before sending text
        for f in response.files:
            success, error = await slack_service.upload_file(
                bot_token=bot_token,
                channel=channel_id,
                filename=f.filename,
                content=f.content,
                thread_ts=thread_id,
            )
            if not success:
                logger.warning(f"[SLACK] File upload failed for {f.filename}: {error}")

        # Voice replies v2 (ent#117): replies are TEXT by default. Voice is now a
        # per-message capability the agent opts into via the send_voice_reply MCP
        # tool during the turn — the adapter no longer speaks replies unconditionally.
        formatted_text = self.format_response(response.text)

        await slack_service.send_message(
            bot_token=bot_token,
            channel=channel_id,
            text=formatted_text,
            username=agent_name,
            icon_url=avatar_url,
            thread_ts=thread_id,
        )

    # Voice-out moved to per-message send_voice_reply (ent#117): the adapter's
    # always-voice _maybe_send_voice + _plain_for_tts helpers were removed. Voice
    # delivery now lives in services/voice_reply_service.py (Slack path uses
    # slack_service.upload_file directly).

    async def indicate_processing(self, message: NormalizedMessage) -> None:
        """Add ⏳ reaction to the user's message."""
        bot_token = self.get_bot_token(message)
        if bot_token and message.timestamp:
            await slack_service.add_reaction(
                bot_token, message.channel_id, message.timestamp, "hourglass_flowing_sand"
            )

    async def indicate_done(self, message: NormalizedMessage) -> None:
        """Remove ⏳, add ✅ to the user's message."""
        bot_token = self.get_bot_token(message)
        if bot_token and message.timestamp:
            await slack_service.remove_reaction(
                bot_token, message.channel_id, message.timestamp, "hourglass_flowing_sand"
            )
            await slack_service.add_reaction(
                bot_token, message.channel_id, message.timestamp, "white_check_mark"
            )

    async def download_file(self, file: FileAttachment, message: NormalizedMessage) -> Optional[bytes]:
        """Download file from Slack using bot token."""
        bot_token = self.get_bot_token(message)
        if not bot_token:
            logger.error(f"No bot token for file download: {file.name}")
            return None
        return await slack_service.download_file(bot_token, file.url)

    async def on_response_sent(self, message: NormalizedMessage, agent_name: str) -> None:
        """Register active thread so subsequent replies don't need @mention."""
        if message.thread_id and message.metadata.get("team_id"):
            db.register_slack_active_thread(
                team_id=message.metadata["team_id"],
                channel_id=message.channel_id,
                thread_ts=message.thread_id,
                agent_name=agent_name,
            )

    async def get_agent_name(self, message: NormalizedMessage) -> Optional[str]:
        """
        Resolve which agent handles this message.

        Routing priority:
        1. Channel binding (channel_id → agent)
        2. DM default agent (is_dm_default flag)
        3. Single connected agent (only one → use it)
        4. None (multiple agents, no binding — caller handles)
        """
        team_id = message.metadata.get("team_id")
        if not team_id:
            return None

        channel_id = message.channel_id
        is_dm = message.metadata.get("is_dm", False)

        # 1. Channel binding
        if not is_dm:
            agent = db.get_slack_agent_name_for_channel(team_id, channel_id)
            if agent:
                return agent

        # 2. DM default agent
        if is_dm:
            default_agent = db.get_slack_dm_default_agent(team_id)
            if default_agent:
                return default_agent

        # 3. Single connected agent
        agents = db.get_slack_agents_for_workspace(team_id)
        if len(agents) == 1:
            return agents[0]["agent_name"]

        # 4. Fallback: try legacy slack_link_connections
        connection = db.get_slack_connection_by_team(team_id)
        if connection:
            return connection.get("agent_name")

        return None

    async def enrich_message(self, message: NormalizedMessage) -> None:
        """Resolve sender display name (+ channel name for channel messages) so
        the agent knows who is speaking (#350).

        Slack events carry only opaque IDs (``U123``/``C123``); this fetches the
        display identity via the Web API and writes it into ``message.metadata``.
        ``channel_name`` is set only for non-DM (channel) messages — its presence
        is what makes the router prepend the ``[Channel: #x]`` context, so DMs
        stay clean. Best-effort: any failure leaves the bare IDs in place.
        """
        try:
            team_id = message.metadata.get("team_id")
            if not team_id:
                return
            bot_token = db.get_slack_workspace_bot_token(team_id)
            if not bot_token:
                return

            if message.sender_id:
                user_info = await slack_service.get_user_info(bot_token, message.sender_id)
                if user_info:
                    display = user_info.get("real_name") or user_info.get("display_name")
                    if display:
                        message.metadata["sender_display_name"] = display
                    if user_info.get("name"):
                        message.metadata["sender_username"] = user_info["name"]

            # Channel name only for channel (non-DM) messages — gates the
            # [Channel: #x] prefix; DMs intentionally have no channel context.
            if not message.metadata.get("is_dm") and message.channel_id:
                channel_info = await slack_service.get_channel_info(bot_token, message.channel_id)
                if channel_info and channel_info.get("name"):
                    message.metadata["channel_name"] = channel_info["name"]
        except Exception as e:  # noqa: BLE001 — enrichment is best-effort (#350)
            logger.debug(f"[SlackAdapter] enrich_message failed: {e}", exc_info=True)

    # =========================================================================
    # Slack-specific: message parsing
    # =========================================================================

    def _parse_dm(self, event: dict, team_id: str) -> Optional[NormalizedMessage]:
        """Parse a DM message."""
        if event.get("bot_id") or event.get("subtype"):
            return None

        user_id = event.get("user")
        text = event.get("text", "").strip()
        files = self._extract_files(event)

        if not text and not files:
            return None
        if not user_id:
            return None

        return NormalizedMessage(
            sender_id=user_id,
            text=text or "(file upload)",
            channel_id=event.get("channel"),
            thread_id=event.get("thread_ts"),
            timestamp=event.get("ts", ""),
            files=files,
            metadata={
                "team_id": team_id,
                "is_dm": True,
            }
        )

    def _parse_mention(self, event: dict, team_id: str) -> Optional[NormalizedMessage]:
        """Parse an @mention in a channel."""
        if event.get("bot_id") or event.get("subtype"):
            return None

        user_id = event.get("user")
        text = event.get("text", "").strip()
        files = self._extract_files(event)

        if not user_id:
            return None

        # Strip the @mention from the text (e.g., "<@U123BOT> hello" → "hello")
        text = re.sub(r'<@[A-Z0-9]+>\s*', '', text).strip()
        if not text and not files:
            return None

        return NormalizedMessage(
            sender_id=user_id,
            text=text or "(file upload)",
            channel_id=event.get("channel"),
            thread_id=event.get("thread_ts") or event.get("ts"),  # Reply in thread
            timestamp=event.get("ts", ""),
            files=files,
            metadata={
                "team_id": team_id,
                "is_dm": False,
            }
        )

    def _parse_thread_reply(self, event: dict, team_id: str) -> Optional[NormalizedMessage]:
        """
        Parse a thread reply in a bot channel (no @mention needed).

        Only responds if:
        1. Channel is bound to an agent (slack_channel_agents table)
        2. Thread was started by the bot (slack_active_threads table)
        """
        if event.get("bot_id") or event.get("subtype"):
            return None

        channel_id = event.get("channel")
        thread_ts = event.get("thread_ts")

        if not channel_id or not thread_ts:
            return None

        # Check 1: Is this a Trinity agent channel?
        agent_from_channel = db.get_slack_agent_name_for_channel(team_id, channel_id)
        if not agent_from_channel:
            return None  # Not our channel — ignore

        # Check 2: Is this a thread where the bot already responded?
        agent_from_thread = db.is_slack_active_thread(team_id, channel_id, thread_ts)
        if not agent_from_thread:
            return None  # Bot didn't start this thread — ignore

        user_id = event.get("user")
        text = event.get("text", "").strip()
        files = self._extract_files(event)

        if not user_id:
            return None

        # Strip any @mentions (user might still @mention out of habit)
        text = re.sub(r'<@[A-Z0-9]+>\s*', '', text).strip()
        if not text and not files:
            return None

        return NormalizedMessage(
            sender_id=user_id,
            text=text or "(file upload)",
            channel_id=channel_id,
            thread_id=thread_ts,
            timestamp=event.get("ts", ""),
            files=files,
            metadata={
                "team_id": team_id,
                "is_dm": False,
            }
        )

    # =========================================================================
    # Slack-specific: verification
    # =========================================================================

    async def handle_verification(self, message: NormalizedMessage) -> bool:
        """
        Handle Slack user email verification flow.

        Returns True if verified (or not required).
        Returns False if verification in progress (sends its own messages).
        """
        team_id = message.metadata.get("team_id")
        bot_token = self.get_bot_token(message)
        if not bot_token:
            return False

        # Check legacy connection for require_email setting
        connection = db.get_slack_connection_by_team(team_id)
        if not connection:
            return True  # No legacy connection = no email requirement

        require_email = connection.get("require_email", False)
        if not require_email:
            return True

        link_id = connection.get("link_id", "")
        user_id = message.sender_id
        channel = message.channel_id

        # Check if already verified
        verification = db.get_slack_user_verification(link_id, user_id, team_id)
        if verification:
            return True

        # abilityai/trinity-enterprise#1688: an emailed code redeemed as a
        # sign-in proves the same thing.
        if await asyncio.to_thread(db.get_slack_sign_in, team_id, user_id):
            return True

        # Check for pending verification
        pending = db.get_slack_pending_verification(user_id, team_id)

        # No pending — try auto-verify or start flow
        if not pending:
            if SLACK_AUTO_VERIFY_EMAIL:
                email = await slack_service.get_user_email(bot_token, user_id)
                if email:
                    db.create_slack_user_verification(
                        link_id, user_id, team_id, email, "slack_profile"
                    )
                    return True

            db.create_slack_pending_verification(link_id, user_id, team_id)
            slack_sign_in.forget_awaited_code(team_id, user_id)     # one flow at a time
            await slack_service.send_message(
                bot_token, channel,
                "Hi! Before we chat, I need to verify your email address.\n\n"
                "Please reply with your email address to continue."
            )
            return False

        state = pending.get("state")
        text = message.text

        if state == "awaiting_email":
            email = self._extract_email(text)
            if not email:
                await slack_service.send_message(
                    bot_token, channel,
                    "That doesn't look like a valid email address. "
                    "Please reply with your email to continue."
                )
                return False

            # ent#1253: cap code requests per sender, address and workspace before
            # the ent#849 branch. Pending stays awaiting_email so the user can retry.
            if not channel_login_limit.login_code_request_allowed(
                "slack", str(team_id), f"{team_id}:{user_id}", email
            ):
                await slack_service.send_message(
                    bot_token, channel, channel_login_limit.OVER_LIMIT_REPLY
                )
                return False

            # ent#849: while the login policy refuses email codes, every address
            # takes the same background path: members get no code, and neither
            # the reply nor its timing tells a member from an outsider.
            if not login_policy_gate.email_code_allowed():
                db.update_slack_pending_verification(
                    user_id, team_id, email=email, code="", state="awaiting_code"
                )
                task = asyncio.create_task(_send_code_if_allowed(user_id, team_id, email))
                _verification_code_tasks.add(task)
                task.add_done_callback(_verification_code_tasks.discard)
                await slack_service.send_message(
                    bot_token, channel,
                    f"I've sent a 6-digit verification code to {email}.\n\n"
                    "Reply with the code to complete verification. The code expires in 10 minutes."
                )
                return False

            code = self._generate_verification_code()
            db.update_slack_pending_verification(
                user_id, team_id, email=email, code=code, state="awaiting_code"
            )
            try:
                await email_service.send_verification_code(email, code)
                await slack_service.send_message(
                    bot_token, channel,
                    f"I've sent a 6-digit verification code to {email}.\n\n"
                    "Reply with the code to complete verification. The code expires in 10 minutes."
                )
            except Exception as e:
                logger.error(f"Failed to send verification email: {e}")
                await slack_service.send_message(
                    bot_token, channel,
                    "Sorry, I couldn't send the verification email. Please try again."
                )
                db.delete_slack_pending_verification(user_id, team_id)
            return False

        if state == "awaiting_code":
            code = self._extract_code(text)
            email = pending.get("email")
            # abilityai/trinity-enterprise#1688: a typed code is charged to the
            # address's sign-in budget; other text is not an attempt.
            if code and not slack_sign_in.attempts_left(email):
                await slack_service.send_message(bot_token, channel, slack_sign_in.LOCKED)
                return False
            expected_code = pending.get("code")
            # ent#849: a member's code is refused like a wrong one.
            if not login_policy_gate.email_code_allowed_for(email):
                expected_code = None
            if not code or code != expected_code:
                if code:
                    slack_sign_in.record_attempt(email, success=False)
                await slack_service.send_message(
                    bot_token, channel,
                    "That code doesn't match. Please enter the 6-digit code from your email."
                )
                return False

            slack_sign_in.record_attempt(email, success=True)
            if await asyncio.to_thread(db.is_email_account_suspended, email):
                await asyncio.to_thread(db.delete_slack_pending_verification, user_id, team_id)
                await slack_service.send_message(bot_token, channel, slack_sign_in.SUSPENDED)
                return False

            link_id = pending.get("link_id", connection.get("link_id", ""))
            db.create_slack_user_verification(
                link_id, user_id, team_id, email, "email_code"
            )
            db.delete_slack_pending_verification(user_id, team_id)
            if message.metadata.get("is_dm") is True and slack_sign_in.attempts_are_counted():
                await asyncio.to_thread(db.set_slack_sign_in, team_id, user_id, email)
            await slack_service.send_message(
                bot_token, channel,
                "Verified! You can now chat with me.\n\n"
                "What would you like to know?"
            )
            return False

        return False

    # =========================================================================
    # Helpers
    # =========================================================================

    @staticmethod
    def _extract_files(event: dict) -> list:
        """Extract FileAttachment list from a Slack event's files array."""
        files = []
        for f in event.get("files", []):
            url = f.get("url_private_download") or f.get("url_private", "")
            if not url:
                continue
            files.append(FileAttachment(
                id=f.get("id", ""),
                name=f.get("name", "unknown"),
                mimetype=f.get("mimetype", "application/octet-stream"),
                size=f.get("size", 0),
                url=url,
            ))
        return files

    @staticmethod
    def _extract_email(text: str) -> Optional[str]:
        match = re.search(r'[\w.+-]+@[\w-]+\.[\w.-]+', text)
        return match.group(0) if match else None

    @staticmethod
    def _extract_code(text: str) -> Optional[str]:
        match = re.search(r'\b(\d{6})\b', text)
        return match.group(1) if match else None

    @staticmethod
    def _generate_verification_code() -> str:
        return ''.join(secrets.choice(string.digits) for _ in range(6))
