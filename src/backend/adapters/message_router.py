"""
Channel-agnostic message router.

Receives NormalizedMessage from any adapter, resolves the agent,
builds context, dispatches to the agent via TaskExecutionService,
persists messages, and returns the response through the adapter.

Uses the same execution path as web public chat (EXEC-024) for:
- Execution records and audit trail
- Activity tracking (Dashboard timeline)
- Slot management (capacity limits)
- Credential sanitization
"""

import asyncio
import logging
import re
import time
from typing import List, Optional, Tuple
from collections import defaultdict

from database import db
from services.docker_service import get_agent_container
from services import memory_service
from services import turn_tier_service
from services.platform_prompt_service import (
    build_public_channel_caller_prompt,
    build_voice_capability_prompt,
    format_user_memory_block,
    summarize_user_memory_background,
)
from services.settings_service import settings_service
from services.task_execution_service import get_task_execution_service
from services.skill_gate_errors import SkillGateError
from services.telegram_group_context import (  # ent#600
    MAX_AGE_HOURS,
    MAX_MESSAGES,
    PRUNE_EVERY,
    STORE_CAP,
    format_group_history,
    reply_quote_line,
)
from utils.helpers import iso_cutoff
from services.docker_utils import container_exec_run
from services.telegram_media import process_voice
from services.upload_service import process_file_uploads
from adapters.base import ChannelAdapter, ChannelResponse, FileAttachment, NormalizedMessage, OutboundFile

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configurable defaults (overridable via settings_service)
# ---------------------------------------------------------------------------

_DEFAULT_RATE_LIMIT_MAX = 30        # messages per window
_DEFAULT_RATE_LIMIT_WINDOW = 60     # seconds
_DEFAULT_CHANNEL_ALLOWED_TOOLS = "WebSearch,WebFetch"
_FILE_UPLOAD_RATE_LIMIT_MAX = 5     # file uploads per window
_FILE_UPLOAD_RATE_LIMIT_WINDOW = 60 # seconds

# No-reply marker for observation mode (Issue #349)
_NO_REPLY_MARKER = "[NO_REPLY]"

# Outbound file extraction from agent responses
_OUTBOUND_MIN_BLOCK_CHARS = 100
_OUTBOUND_MAX_FILES = 5
_OUTBOUND_MAX_FILE_BYTES = 500 * 1024       # 500 KB per block
_OUTBOUND_MAX_TOTAL_BYTES = 2 * 1024 * 1024 # 2 MB total

_OUTBOUND_LANG_MAP = {
    "csv": "csv", "json": "json", "html": "html", "xml": "xml",
    "yaml": "yaml", "yml": "yaml", "sql": "sql",
    "python": "py", "py": "py",
    "javascript": "js", "js": "js", "typescript": "ts", "ts": "ts",
    "txt": "txt", "text": "txt",
}

# Regex: fenced code block at start of line with language hint
_CODE_BLOCK_RE = re.compile(r'^```(\w+)\s*\n(.*?)^```', re.DOTALL | re.MULTILINE)


def _get_rate_limit_max() -> int:
    return int(settings_service.get_setting("channel_rate_limit_max", str(_DEFAULT_RATE_LIMIT_MAX)))


def _get_rate_limit_window() -> int:
    return int(settings_service.get_setting("channel_rate_limit_window", str(_DEFAULT_RATE_LIMIT_WINDOW)))


def _get_channel_allowed_tools() -> List[str]:
    raw = settings_service.get_setting("channel_allowed_tools", _DEFAULT_CHANNEL_ALLOWED_TOOLS)
    return [t.strip() for t in raw.split(",") if t.strip()]


def _join_caller_prompts(*parts: Optional[str]) -> Optional[str]:
    """Join non-empty caller-prompt fragments with blank lines. Returns None when
    all are empty (so ``execute_task(system_prompt=None)`` stays the default)."""
    kept = [p for p in parts if p and p.strip()]
    return "\n\n".join(kept) if kept else None


# ---------------------------------------------------------------------------
# Group chat sender formatting (Issue #349)
# ---------------------------------------------------------------------------

def _session_count(session) -> int:
    """Lifetime ``message_count`` of a session row (model or mapping)."""
    count = (
        session.message_count if hasattr(session, "message_count")
        else session.get("message_count", 0)
    )
    return count if isinstance(count, int) else 0


def _reply_quote(message: NormalizedMessage) -> Optional[str]:
    """The `[Replying to …: "…"]` line a group turn carries (ent#600), or None.
    One helper for the prompt (`_format_group_sender`) and the skill gate's scan
    (`_run_agent_task`), so the gate reads the line the agent reads (#3274)."""
    raw_message = message.metadata.get("raw_message", {})
    return reply_quote_line(raw_message if isinstance(raw_message, dict) else {},
                            message.metadata.get("bot_id", ""))


def _gate_request_text(message: NormalizedMessage, is_group: bool) -> Optional[str]:
    """What the skill gate reads of a channel turn: the sender's text, after the
    quote line in a group. Never the history block or the sender/group labels."""
    text = getattr(message, "text", None)
    quote = _reply_quote(message) if is_group else None
    if quote and text:
        return f"{quote}\n{text}"
    return quote or text


def _format_group_sender(message: NormalizedMessage) -> str:
    """
    Format sender identity for group chat context.

    Extracts username and first_name from message metadata to provide
    clear sender attribution in group conversations.

    Returns a formatted string like:
        [Group: AI Builders Chat]
        [From: @johndoe (John)]
    """
    parts = []

    # Add group title if available
    chat_title = message.metadata.get("chat_title")
    if chat_title:
        parts.append(f"[Group: {chat_title}]")

    # Extract sender info from metadata
    username = message.metadata.get("username")
    raw_message = message.metadata.get("raw_message", {})
    from_user = raw_message.get("from", {}) if isinstance(raw_message, dict) else {}
    first_name = from_user.get("first_name")

    # Format sender identity with available info
    if username and first_name:
        parts.append(f"[From: @{username} ({first_name})]")
    elif username:
        parts.append(f"[From: @{username}]")
    elif first_name:
        parts.append(f"[From: {first_name}]")
    else:
        # Fallback to sender_id if no identity info available
        parts.append(f"[From: User #{message.sender_id}]")

    # ent#600: a tagged reply to someone else's message carries the quoted
    # text — Telegram delivers it with every reply, Privacy Mode or not, so
    # this slice needs no BotFather setup.
    quote = _reply_quote(message)
    if quote:
        parts.append(quote)

    return "\n".join(parts)


def _requester_identity(adapter: ChannelAdapter, message: NormalizedMessage) -> Optional[dict]:
    """Who asked, for the access request (trinity-enterprise#737). Best-effort:
    a failure to read it records the request without identity rather than
    losing the request."""
    try:
        return adapter.requester_identity(message)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[ROUTER] requester_identity failed: {type(e).__name__}")
        return None


def _format_channel_identity(message: NormalizedMessage) -> str:
    """Format channel + sender identity for a non-group channel message (#350).

    Driven by metadata an adapter's ``enrich_message`` populated
    (``channel_name`` / ``sender_display_name`` / ``sender_username``). Returns
    a prefix like::

        [Channel: #engineering]
        [From: John Smith (@johndoe)]

    Gated on ``channel_name`` presence, so this fires only for channel messages
    (Slack #channel), never DMs or channels without enrichment (empty string ⇒
    context unchanged).
    """
    channel_name = message.metadata.get("channel_name")
    if not channel_name:
        return ""

    parts = [f"[Channel: #{channel_name}]"]
    display = message.metadata.get("sender_display_name")
    username = message.metadata.get("sender_username")
    if display and username:
        parts.append(f"[From: {display} (@{username})]")
    elif display:
        parts.append(f"[From: {display}]")
    elif username:
        parts.append(f"[From: @{username}]")
    else:
        parts.append(f"[From: User {message.sender_id}]")
    return "\n".join(parts)


def _sender_label(message: NormalizedMessage) -> Optional[str]:
    """Per-message speaker label persisted with a channel user's turn (#903).

    Thread-scoped channel sessions can hold turns from several users, so each
    stored message carries who spoke it — replayed as an attributed history line
    (``Alice: …``) instead of a flat ``User:``. Reuses the same
    ``enrich_message`` metadata as ``_format_channel_identity`` (display name /
    username). Returns ``None`` for DMs and un-enriched messages, so the history
    renderer falls back to the role label.

    The label is a channel-controlled display name rendered in the structural
    ``{speaker}:`` position of the replayed transcript, so newlines/control
    chars are stripped before it can forge an ``Assistant:`` line (defence in
    depth: Slack names are single-line today, but the label is persisted and
    replayed, and future adapters may source multi-line names).
    """
    display = _sanitize_label(message.metadata.get("sender_display_name"))
    username = _sanitize_label(message.metadata.get("sender_username"))
    if display and username:
        return f"{display} (@{username})"
    if display:
        return display
    if username:
        return f"@{username}"
    return None


def _sanitize_label(value: Optional[str]) -> Optional[str]:
    """Collapse newlines/control chars in an untrusted speaker label (#903).

    Keeps the label on one line so it can't inject a forged role turn into the
    replayed transcript. A no-op for legitimate names. Returns ``None`` when the
    result is empty after stripping.
    """
    if not value:
        return None
    cleaned = " ".join(value.split())
    return cleaned or None


def _is_one_to_one(message: NormalizedMessage, is_group: bool) -> bool:
    """Whether only the sender reads this conversation: not a group chat, and
    not a Slack channel, which says so with ``is_dm`` False and never sets
    ``is_group`` (the two signals ``_assistant_sender_email`` combines)."""
    return not is_group and message.metadata.get("is_dm") is not False


def _assistant_sender_email(
    message: NormalizedMessage, verified_email: Optional[str]
) -> Optional[str]:
    """Email to stamp on the assistant turn for sender-filtered MEM-001 (#903).

    A single-participant session (any DM — Slack/Telegram/WhatsApp — plus web)
    returns ``verified_email`` so the sender-filtered summarizer keeps the
    assistant's replies in that user's memory (parity with the web path,
    pre-#903 behavior). A shared, multi-participant session returns ``None`` so a
    reply addressed to the whole thread is never folded into one participant's
    durable memory.

    Two multi-participant shapes exist, each flagged by its own adapter's signal:
    a Slack *channel* thread (Slack sets ``is_dm`` explicitly ``False`` and never
    sets ``is_group``) and a group chat (Telegram sets ``is_group``). Keying on
    ``is_dm`` alone would wrongly null Telegram/WhatsApp DMs (they never set
    ``is_dm``); keying on ``not is_group`` alone would wrongly stamp Slack channel
    threads (Slack never sets ``is_group``). So combine both signals.
    """
    is_shared_thread = (
        message.metadata.get("is_dm") is False
        or message.metadata.get("is_group", False)
    )
    return None if is_shared_thread else verified_email


# `_run_agent_task`: the door match has not been decided yet for this turn.
_NOT_MATCHED_YET = object()


def _matched_account(
    adapter: ChannelAdapter,
    message: NormalizedMessage,
    agent_name: str,
    is_group: bool,
    verified_email: Optional[str],
) -> Optional[int]:
    """The account this channel turn is rated as, or None (abilityai/trinity-enterprise#1625).

    Only a one-to-one conversation: never a group (``verified_email`` there is
    the unlocker's) and never a Slack channel thread (``is_dm`` False, the
    multi-participant shape ``_assistant_sender_email`` also refuses). The
    adapter must vouch that the address names the sender
    (``email_identifies_sender``), and the address must match an account with
    access to the agent (``turn_tier_service.door_match``). Every channel goes
    through the chat-link age rule: the link's ``verified_at`` the adapter put
    on the message, and a message without one is never matched. A lookup that
    fails raises: the caller refuses the turn.
    """
    return matched_account_detail(adapter, message, agent_name, is_group, verified_email)[0]


def matched_account_detail(
    adapter: ChannelAdapter,
    message: NormalizedMessage,
    agent_name: str,
    is_group: bool,
    verified_email: Optional[str],
) -> Tuple[Optional[int], Optional[str]]:
    """`_matched_account` with the reason nobody was matched
    (`turn_tier_service.door_match_detail`), for a platform command that tells
    the sender what to do next (abilityai/trinity-enterprise#1631)."""
    if not verified_email or is_group or message.metadata.get("is_dm") is False:
        return None, turn_tier_service.NO_ADDRESS
    if adapter.email_identifies_sender(message, verified_email) is not True:
        return None, turn_tier_service.NO_ADDRESS
    return turn_tier_service.door_match_detail(
        db, agent_name, verified_email,
        link_verified_at=message.metadata.get(ChannelAdapter.CHAT_LINK_VERIFIED_AT_KEY),
    )


def _agent_avatar_url(agent_name: str) -> Optional[str]:
    """Best-effort public URL to an agent's avatar for a channel bot icon (#292).

    Slack (and any channel supporting a per-message icon) needs a publicly
    fetchable URL. Returns None when no public base URL is configured; a
    private/unreachable base is harmless — the channel simply falls back to its
    default icon. Cache-busts with ``avatar_updated_at`` when available so the
    channel refetches after an avatar change. The avatar endpoint 404s cleanly
    for avatar-less agents, so we don't gate on existence.
    """
    try:
        base = settings_service.get_public_chat_url()
        if not base:
            return None
        url = f"{base.rstrip('/')}/api/agents/{agent_name}/avatar"
        identity = db.get_avatar_identity(agent_name)
        updated_at = identity.get("updated_at") if identity else None
        if updated_at:
            # digits-only cache-bust token from the ISO timestamp
            ver = "".join(ch for ch in str(updated_at) if ch.isdigit())
            if ver:
                url = f"{url}?v={ver}"
        return url
    except Exception:  # noqa: BLE001 — icon is best-effort, never blocks a reply
        logger.debug("[#292] avatar URL build failed for %s", agent_name, exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Simple in-memory rate limiter with periodic pruning
# ---------------------------------------------------------------------------

_rate_limit_buckets: dict = defaultdict(list)  # key → list of timestamps
_PRUNE_INTERVAL = 300  # prune stale buckets every 5 minutes
_last_prune_time: float = 0.0


def _prune_stale_buckets() -> None:
    """Remove empty or fully-expired buckets to prevent memory leaks."""
    global _last_prune_time
    now = time.time()
    if now - _last_prune_time < _PRUNE_INTERVAL:
        return
    _last_prune_time = now
    window = _get_rate_limit_window()
    stale_keys = [k for k, v in _rate_limit_buckets.items() if not v or v[-1] < now - window]
    for k in stale_keys:
        del _rate_limit_buckets[k]
    if stale_keys:
        logger.debug(f"[ROUTER] Pruned {len(stale_keys)} stale rate-limit buckets")


def _check_rate_limit(key: str, max_msgs: Optional[int] = None, window: Optional[int] = None) -> bool:
    """Returns True if allowed, False if rate limited."""
    _prune_stale_buckets()
    now = time.time()
    window = window or _get_rate_limit_window()
    max_msgs = max_msgs or _get_rate_limit_max()
    bucket = _rate_limit_buckets[key]
    # Remove expired entries
    _rate_limit_buckets[key] = [t for t in bucket if now - t < window]
    if len(_rate_limit_buckets[key]) >= max_msgs:
        return False
    _rate_limit_buckets[key].append(now)
    return True


# #3603: what a channel member is told when a turn does not answer. A failed
# turn's error is for the operator and never reaches the chat.
CHANNEL_FAILURE_MESSAGE = "Sorry, I encountered an error processing your message. Please try again."
CHANNEL_CANCELLED_MESSAGE = "That request was cancelled before it was answered."  # always, never the row's error


class ChannelMessageRouter:
    """Channel-agnostic message dispatcher."""

    # ------------------------------------------------------------------ #
    # ent#600: group conversation context
    # ------------------------------------------------------------------ #

    async def _record_observed_message(
        self, adapter: ChannelAdapter, message: NormalizedMessage, channel: str
    ) -> None:
        """Persist an un-tagged group message as attributed context — never
        execute it (ent#600).

        Runs before every gate of the turn pipeline on purpose: observation is
        one small write, not compute, so the per-user turn rate limit would
        only punch silent holes in the context. The two gates that DO apply
        are the ones that decide whether this group's words may be stored at
        all — the per-group toggle and ``group_auth_mode=any_verified`` (a
        locked group records nothing, exactly as it gets no reply). The
        evidence that an un-tagged message arrived is noted regardless.

        Bare commands are not conversation and are skipped. Never raises: the
        transport already returned 200 to Telegram and nothing user-visible
        depends on this write.
        """
        try:
            if message.text.strip().startswith("/"):
                return
            agent_name = await adapter.get_agent_name(message)
            if not agent_name:
                return
            # trinity-enterprise#21: a blocked client's words are not recorded
            # either — observed group chatter joins the history every later
            # turn reads, which is a way to reach the agent. A read failure
            # lands in the except below: nothing recorded.
            if message.sender_id and db.is_channel_client_blocked(agent_name, channel, message.sender_id):
                return
            await adapter.note_untagged_seen(message, agent_name)
            if not await adapter.group_context_enabled(message, agent_name):
                return
            policy = db.get_access_policy(agent_name) or {}
            if policy.get("group_auth_mode", "none") == "any_verified":
                if not await adapter.is_group_verified(message, agent_name):
                    return
            session = db.get_or_create_public_chat_session(
                agent_name, adapter.get_session_identifier(message), channel
            )
            session_id = session.id if hasattr(session, "id") else session["id"]
            # trinity#3402: chatter is never dispatched, so the gate never sees
            # it — one that invokes a gated skill is kept out of the history.
            from services.skill_gate_service import gate_hold_on_write
            db.add_public_chat_message(
                session_id, "user", message.text,
                sender_label=_sender_label(message),
                **gate_hold_on_write(agent_name, message.text),
            )
            self._prune_group_session_if_due(session_id, _session_count(session), added=1)
            logger.debug(f"[ROUTER:{channel}] observed group message recorded (session={session_id})")
        except Exception as e:  # noqa: BLE001 — observation must never surface as an error
            logger.warning(f"[ROUTER:{channel}] observed-message record failed (non-fatal): {e}")

    @staticmethod
    def _mark_gate_hold(message: NormalizedMessage, exc, channel: str) -> None:
        """trinity#3402: a group turn's message is stored as context before it
        runs (step 7); one the gate stopped is kept out of every later turn's
        history block. A DM is stored only after a run, so there is nothing to
        mark. A failure is an ERROR: until fixed, the row would be replayed."""
        row_id = message.metadata.get("_user_turn_row_id")
        if not row_id:
            return
        from services.skill_gate_errors import hold_marker
        try:
            db.mark_public_chat_messages_held([row_id], hold_marker(exc))
        except Exception:  # noqa: BLE001
            logger.error(f"[ROUTER:{channel}] could not mark the gated message {row_id}",
                         exc_info=True)

    @staticmethod
    def _prune_group_session_if_due(session_id: str, count_before: int, *, added: int) -> None:
        """Bound a group session to ``STORE_CAP`` rows (ent#600).

        Every group write path calls this — observed messages, tagged turns,
        and ``all``/``observe``-mode turns alike — so no trigger mode grows a
        session without limit. One DELETE each time the lifetime count crosses
        a ``PRUNE_EVERY`` boundary keeps a firehose group cheap; a turn adds
        two rows, so the check is a crossing, not a modulo on one value.
        """
        if count_before // PRUNE_EVERY != (count_before + added) // PRUNE_EVERY:
            db.prune_public_chat_session(session_id, STORE_CAP)

    @staticmethod
    def _group_history_block(session_id: str, agent_name: str) -> str:
        """Bounded, attributed, delimited history for a group turn (ent#600).
        Over-fetches so ``[NO_REPLY]`` rows don't eat the window."""
        rows = db.get_recent_public_chat_messages(
            session_id,
            limit=MAX_MESSAGES * 2,
            since=iso_cutoff(MAX_AGE_HOURS),
        )
        return format_group_history(rows, agent_name, limit=MAX_MESSAGES)

    async def handle_message(self, adapter: ChannelAdapter, message: NormalizedMessage) -> None:
        """Process an incoming message through the full pipeline."""
        try:
            await self._handle_message_inner(adapter, message)
        except Exception as e:
            logger.error(f"[ROUTER] Unhandled error in handle_message: {e}", exc_info=True)

    async def _handle_message_inner(self, adapter: ChannelAdapter, message: NormalizedMessage) -> None:
        channel = adapter.channel_type
        logger.info(f"[ROUTER:{channel}] START: sender={message.sender_id}, channel={message.channel_id}")

        # 0. ent#600: an observed group message is RECORDED as context and
        # never executed — no rate-limit charge, no typing, no reaction, no
        # reply. Everything below this line is the turn pipeline.
        if message.metadata.get("observe_only"):
            await self._record_observed_message(adapter, message, channel)
            return

        # 1–2. Resolve agent + bot token (None ⇒ abort).
        resolved = await self._resolve_agent_and_token(adapter, message, channel)
        if resolved is None:
            return
        agent_name, bot_token = resolved

        # 2'. trinity-enterprise#21 — a client the owner blocked on this agent
        # is dropped here, before any rate-limit charge, typing indicator,
        # reply or access-policy prompt: no response at all, so the block is
        # not a conversation. Keyed on the channel-native sender id, so it
        # holds whether or not they ever verified an email, in a DM or a group.
        # A read failure propagates to handle_message, which drops the turn.
        if message.sender_id and db.is_channel_client_blocked(agent_name, channel, message.sender_id):
            logger.info(f"[ROUTER:{channel}] Dropped: sender blocked on agent={agent_name}")
            return

        # 2-. ent#600: an executed un-tagged turn (all / observe modes) is the
        # same proof as an observed one that the bot sees this group's
        # un-tagged messages. Best-effort bookkeeping — never blocks the turn.
        if message.metadata.get("untagged"):
            try:
                await adapter.note_untagged_seen(message, agent_name)
            except Exception as e:
                logger.debug(f"[ROUTER:{channel}] note_untagged_seen failed (non-fatal): {e}")

        # 2a. Enrich with async-fetched sender/channel identity (#350). No-op on
        # channels whose event already carries identity (Telegram); Slack fills
        # in display name + channel name here. Best-effort — never raises.
        await adapter.enrich_message(message)

        # 2b. Transcribe Telegram voice notes in place (no-op elsewhere).
        message = await self._maybe_transcribe_voice(adapter, message, bot_token, channel)

        # 3 + 3b. Per-user message + file-upload rate limits.
        is_group = message.metadata.get("is_group", False)
        if not await self._enforce_rate_limits(
            adapter, message, agent_name, bot_token, channel, is_group
        ):
            return

        # 3c. abilityai/trinity-enterprise#1688: a sign-in message is answered
        # by the adapter and never reaches the agent, running or not.
        if await adapter.handle_sign_in(message, agent_name, bot_token) is True:
            return

        # 4. Agent availability.
        container = await self._ensure_agent_available(
            adapter, message, agent_name, bot_token, channel
        )
        if container is None:
            return

        # 5. Handle verification (base class default: always verified)
        logger.debug(f"[ROUTER:{channel}] Step 5 - running verification")
        verified = await adapter.handle_verification(message)
        logger.debug(f"[ROUTER:{channel}] Step 5 - verified: {verified}")
        if not verified:
            return

        # 5b. Unified cross-channel access gate (Issue #311). Returns the
        # verified email (used downstream for MEM-001 + session source) or
        # short-circuits the handler when access is denied / pending.
        allowed, verified_email = await self._enforce_access_policy(
            adapter, message, agent_name, bot_token, is_group, channel
        )
        if not allowed:
            return

        # 5c. Record the client on the Sharing-tab roster (#1533). Deliberately
        # placed *after* the access gate: firing it earlier would let any
        # unauthenticated stranger who messages the bot create unbounded
        # chat-link rows. Groups are skipped — a chat link is a DM concept, so
        # counting group traffic would list members who never DM'd the agent.
        # Best-effort: a counter write must never block message processing.
        if not is_group:
            try:
                await adapter.record_inbound_activity(message, agent_name)
            except Exception as e:
                logger.warning(
                    f"[ROUTER:{channel}] record_inbound_activity failed for {agent_name}: {e}"
                )

        # 6. Get/create session
        logger.debug(f"[ROUTER:{channel}] Step 6 - creating session")
        session_identifier = adapter.get_session_identifier(message)
        session = db.get_or_create_public_chat_session(
            agent_name, session_identifier, channel
        )
        session_id = session.id if hasattr(session, 'id') else session["id"]
        logger.debug(f"[ROUTER:{channel}] Step 6 - session_id: {session_id}")

        # 7. Build context prompt (same as web public chat)
        # In group chats, use fresh context (no prior history) to prevent
        # leaking prior private conversation context into public group replies.
        # Issue #349: Include sender identity in group messages so agent knows who is speaking.
        if is_group:
            # ent#600: the group session (keyed per chat) holds the group's own
            # attributed conversation — observed messages, tagged turns and the
            # agent's replies/broadcasts — so a tagged turn is answered in
            # context. Bounded (newest N within a rolling window), rendered as
            # a delimited reference block, and off per group when the owner
            # says so.
            sender_context = _format_group_sender(message)
            history = ""
            context_on = await adapter.group_context_enabled(message, agent_name)
            if context_on:
                history = self._group_history_block(session_id, agent_name)
            context_prompt = "\n\n".join(
                part for part in (sender_context, history, message.text) if part
            )
            if context_on:
                # Persist the tagged user turn NOW, after the history read and
                # before execution: observed messages that arrive during a long
                # run must sort after it (stored order = what the group saw),
                # and a failed run must not erase the message from the group's
                # memory. Step 11 skips the user insert for this turn.
                # trinity#3402: marked as stored if it invokes a gated skill (a
                # channel sender never self-approves, so it will not run as
                # itself) — and again, with the verdict, if the gate stops it.
                from services.skill_gate_service import gate_hold_on_write
                row = db.add_public_chat_message(
                    session_id, "user", message.text,
                    sender_email=verified_email,
                    sender_label=_sender_label(message),
                    **gate_hold_on_write(agent_name, message.text),
                )
                message.metadata["_user_turn_persisted"] = True
                message.metadata["_user_turn_row_id"] = getattr(row, "id", None)
                self._prune_group_session_if_due(session_id, _session_count(session), added=2)
            else:
                # Context OFF ⇒ nothing about this group is recorded: not the
                # tagged turn, not the reply (step 11), not observed messages
                # (step 0), not broadcasts. The prompt is the pre-ent#600 fresh
                # one (sender identity + reply quote + the message).
                message.metadata["_group_unrecorded"] = True
        else:
            context_prompt = db.build_public_chat_context(session_id, message.text)
            # #350: prepend channel + sender identity for channel (non-DM)
            # messages so the agent knows who is speaking. Empty for DMs and
            # un-enriched channels → context unchanged.
            identity_prefix = _format_channel_identity(message)
            if identity_prefix:
                context_prompt = f"{identity_prefix}\n\n{context_prompt}"
        logger.debug(f"[ROUTER:{channel}] Step 7 - context built ({len(context_prompt)} chars, group={is_group})")

        # 7b. Handle file uploads — download via adapter, copy into agent container.
        # Issue #487: workspace-write failures abort execution and surface a
        # channel-native error so the user knows the upload didn't land.
        upload_dir = None  # Track for cleanup
        image_data: list = []
        if message.files:
            file_descriptions, upload_dir, all_writes_failed, image_data = await self._handle_file_uploads(
                adapter, message, agent_name, container, session_id,
                verified_email=verified_email,
            )
            if all_writes_failed:
                logger.warning(
                    f"[ROUTER:{channel}] All file writes failed for {agent_name}; "
                    f"replying with error and aborting execution"
                )
                await adapter.send_response(
                    message.channel_id,
                    ChannelResponse(
                        text="Sorry, I couldn't save the file(s) you sent. Please try again in a moment.",
                        metadata={"bot_token": bot_token, "agent_name": agent_name},
                    ),
                    thread_id=message.thread_id,
                )
                await self._cleanup_uploads(container, upload_dir)
                return
            if file_descriptions:
                file_block = "\n".join(file_descriptions)
                context_prompt = f"{context_prompt}\n\n{file_block}"
                logger.info(f"[ROUTER] Step 7b - {len(file_descriptions)} file(s) processed for agent")

        # 8. Show processing indicator (⏳/👀 reaction, typing, etc.) and arm
        # the ent#264 progress driver. Wrapped so an adapter hook that raises
        # (the upgraded Telegram hook adds DB + HTTP surface) can never abort
        # the turn — one wrap protecting every adapter, now and future.
        try:
            await adapter.indicate_processing(message)
            self._arm_progress_driver(adapter, message)
        except Exception as e:
            logger.warning(
                f"[ROUTER:{channel}] indicate_processing/arm failed (non-fatal): {e}"
            )

        try:
            # 9. Execute via TaskExecutionService (same path as web public chat).
            # None ⇒ failure/exception already surfaced to the user + uploads cleaned.
            result = await self._run_agent_task(
                adapter, message, agent_name, bot_token, channel, is_group,
                container, upload_dir, context_prompt, verified_email, image_data,
                session_id=session_id,
            )
            if result is None:
                return
            response_text = result.response or ""

            # 10–14. Done indicator, persist, MEM-001, outbound files, send, hooks, cleanup.
            await self._finalize_response(
                adapter, message, agent_name, bot_token, channel, is_group,
                container, upload_dir, session_id, verified_email, result, response_text,
            )
        finally:
            # ent#264 backstop: an unexpected raise outside the three terminal
            # paths must not leak a ticking driver task. Idempotent — the
            # terminal _resolve_indicator already popped the handle on normal
            # paths, so this is a safe no-op double-pop there. (A reaction/
            # placeholder may strand on such a raise — same accepted class as
            # a backend restart.)
            await self._cancel_progress_driver(message)

    # =========================================================================
    # In-flight progress driver (ent#264) — channel-agnostic start/progress/
    # resolve seam. The router owns the ticker loop; adapters implement the
    # default-no-op `indicate_progress` hook. All per-turn state rides
    # `message.metadata` (adapters are long-lived singletons — see base.py).
    # =========================================================================

    # Metadata keys (per-turn; die with the NormalizedMessage):
    _INDICATOR_DRIVER_KEY = "_indicator_driver"      # asyncio.Task handle
    _INDICATOR_INFLIGHT_KEY = "_indicator_inflight"  # shielded first-send future
    _INDICATOR_TERMINAL_OK_KEY = "_indicator_terminal_ok"  # success flag for adapters

    def _arm_progress_driver(
        self, adapter: ChannelAdapter, message: NormalizedMessage
    ) -> None:
        """Start the per-turn progress ticker for adapters that declare a
        threshold. `progress_threshold_seconds is None` (Slack/WhatsApp/VoIP
        today) ⇒ no task is ever created — byte-identical behavior.

        Strong-ref note: the metadata dict is held by the router coroutine
        frame for the whole turn, so the task handle stored there keeps a live
        strong reference — the bare-`create_task` GC footgun (#1083) doesn't
        apply here.
        """
        if adapter.progress_threshold_seconds is None:
            return
        task = asyncio.create_task(self._progress_loop(adapter, message))
        message.metadata[self._INDICATOR_DRIVER_KEY] = task

    async def _progress_loop(
        self, adapter: ChannelAdapter, message: NormalizedMessage
    ) -> None:
        """Sleep past the threshold, then tick `indicate_progress` on the
        adapter's cadence until cancelled. The elapsed origin is captured
        BEFORE the threshold sleep, so the first tick reports ~threshold
        seconds, not ~0. A raising tick never kills the loop (the adapter is
        itself fail-soft; this is the second layer). Exits only via
        cancellation."""
        start = time.monotonic()
        await asyncio.sleep(adapter.progress_threshold_seconds)
        while True:
            try:
                await adapter.indicate_progress(message, time.monotonic() - start)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 — tick failures are non-fatal
                logger.debug(f"[ROUTER] indicate_progress tick failed (non-fatal): {e}")
            await asyncio.sleep(adapter.progress_interval_seconds)

    async def _await_dead(self, task: asyncio.Task) -> None:
        """Cancel-and-await a driver task fully dead. A cancel-and-drop emits
        'Task was destroyed but it is pending' warnings; awaiting guarantees
        the driver can never tick after the indicator is resolved."""
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def _resolve_indicator(
        self,
        adapter: ChannelAdapter,
        message: NormalizedMessage,
        *,
        success: bool = True,
    ) -> None:
        """Terminal resolve (ent#264): stop the driver, settle any in-flight
        placeholder send, then run the adapter's `indicate_done` — in that
        order, so the placeholder id is recorded before the delete looks for
        it and no tick can land after the resolve. Fail-soft throughout: the
        terminal path (the real reply / error surface) is never masked."""
        task = message.metadata.pop(self._INDICATOR_DRIVER_KEY, None)
        if task is not None:
            await self._await_dead(task)

        # Resolve-vs-first-send race: if the driver was cancelled while the
        # FIRST placeholder sendMessage was mid-await, the shielded future is
        # still running — settle it (bounded) so its message_id is recorded
        # and `indicate_done` can delete it instead of stranding a "working…".
        fut = message.metadata.pop(self._INDICATOR_INFLIGHT_KEY, None)
        if fut is not None:
            try:
                await asyncio.wait_for(asyncio.shield(fut), timeout=10)
            except Exception as e:  # noqa: BLE001 — best-effort settle
                logger.debug(f"[ROUTER] in-flight placeholder settle failed: {e}")

        message.metadata[self._INDICATOR_TERMINAL_OK_KEY] = success
        try:
            await adapter.indicate_done(message)
        except Exception as e:  # noqa: BLE001 — never mask the terminal path
            logger.debug(f"[ROUTER] indicate_done failed (non-fatal): {e}")

    async def _cancel_progress_driver(self, message: NormalizedMessage) -> None:
        """Backstop (ent#264): idempotent driver teardown for raises outside
        the three terminal paths. Pops the handle if still present, cancels,
        and awaits it dead — a safe no-op double-pop after a normal
        `_resolve_indicator`. Does NOT run `indicate_done` (the reaction/
        placeholder may strand on such a raise — same accepted class as a
        backend restart)."""
        task = message.metadata.pop(self._INDICATOR_DRIVER_KEY, None)
        if task is not None:
            await self._await_dead(task)

    async def _run_agent_task(
        self,
        adapter: ChannelAdapter,
        message: NormalizedMessage,
        agent_name: str,
        bot_token: str,
        channel: str,
        is_group: bool,
        container,
        upload_dir: Optional[str],
        context_prompt: str,
        verified_email: Optional[str],
        image_data: list,
        session_id: Optional[str] = None,
    ):
        """Step 9: assemble public-channel execution params (source identity,
        MEM-001 memory injection, restricted tool set) and run the task.

        Returns the execution result on success, or ``None`` after surfacing the
        error to the user and cleaning up uploads on failure/exception — the
        caller treats ``None`` as "abort, do not finalize".
        """
        logger.debug(f"[ROUTER:{channel}] Step 9 - executing via TaskExecutionService")
        # Prefer the verified email (Issue #311) so MEM-001 keys cross-channel
        # off the same identity. Fall back to the channel-native source id.
        source_email = verified_email or adapter.get_source_identifier(message)

        # MEM-001 (#895): inject per-user memory for verified channel users.
        # Excluded in group mode because `verified_email` there is the
        # *unlocker's* email (set once per group, not per-speaker), so
        # injecting their memory into replies addressed to other group
        # members would leak PII across users. A Slack channel is shared too:
        # there the address is the speaker's, but the whole thread reads the reply.
        memory_system_prompt: Optional[str] = None
        matched_user_id = _NOT_MATCHED_YET
        if verified_email and _is_one_to_one(message, is_group):
            try:
                user_memory = db.get_or_create_public_user_memory(
                    agent_name, verified_email
                )
                # trinity-enterprise#1022: retrieval memory for this message —
                # same gate as the block (verified + one-to-one), fail-open —
                # read from the scope this turn's row will be remembered in.
                matched_user_id = _matched_account(adapter, message, agent_name, is_group, verified_email)
                retrieved = await memory_service.recall_for_turn(memory_service.pending_turn(
                    agent_name, channel, source_user_email=source_email, source_channel=channel,
                    source_channel_client=verified_email, source_matched_user_id=matched_user_id,
                ), message.text)
                memory_system_prompt = format_user_memory_block(user_memory, retrieved=retrieved)
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    f"[ROUTER:{channel}] memory fetch failed for {verified_email}: {e}"
                )

        # ent#117: advertise the send_voice_reply capability only when voice is
        # enabled for this agent AND allowed on this channel (channel-aware, FR-5),
        # folded into the channel caller prompt below.
        voice_capability_prompt = build_voice_capability_prompt(agent_name, channel)

        # The channel turn's allow list (`channel_allowed_tools`, default
        # WebSearch, WebFetch) is a visitor's: it is sent only when the sender
        # matched no account (below). It reaches the agent, which holds the turn
        # to it, only while the instance applies allow lists (trinity-enterprise#1396,
        # `services/allowed_tools_policy.py`); with that switch off the turn is
        # limited by the guardrails (`visitor_shell`, the file rules), not this list.
        public_allowed_tools = _get_channel_allowed_tools()

        # Non-image files land at upload_dir in the container; agent needs Read
        # to access them. Images are delivered as vision content blocks via
        # --input-format stream-json (#562), so no Read is needed for them.
        _IMAGE_MIMES = {"image/png", "image/jpeg", "image/gif", "image/webp", "image/svg+xml"}
        has_readable_files = message.files and any(
            f.mimetype not in _IMAGE_MIMES for f in message.files
        )
        if has_readable_files and "Read" not in public_allowed_tools:
            public_allowed_tools = public_allowed_tools + ["Read"]

        # ent#117: an applied allow list denies every MCP tool it does not name. When the
        # voice capability is advertised, also allow the one MCP tool the agent needs to
        # act on it (`mcp__trinity__send_voice_reply`). Both additions are pinned by
        # tests/unit/test_ent1396_allowed_tools_enforced.py.
        _VOICE_REPLY_TOOL = "mcp__trinity__send_voice_reply"
        if voice_capability_prompt and _VOICE_REPLY_TOOL not in public_allowed_tools:
            public_allowed_tools = public_allowed_tools + [_VOICE_REPLY_TOOL]

        try:
            # abilityai/trinity-enterprise#1625: decided here, after the access gate; a
            # lookup that fails refuses the turn (the failure line below).
            if matched_user_id is _NOT_MATCHED_YET:
                matched_user_id = _matched_account(adapter, message, agent_name, is_group, verified_email)

            # abilityai/trinity-enterprise#1396: what a person may do here depends on who is
            # writing, not on the channel. A sender matched to an account is
            # rated as that account (`source_matched_user_id` below), and that
            # role decides: the owner or an admin everything, a seated person
            # the agent in full, a shared person the shared limits. Only a
            # visitor, with no account behind the message, gets the channel list.
            turn_allowed_tools = public_allowed_tools if matched_user_id is None else None

            # #3114: on a pull pilot the turn is queued under this channel
            # conversation's key and awaited here.
            from services.task_execution_service import dispatch_and_await_terminal

            result = await dispatch_and_await_terminal(
                service=get_task_execution_service(),
                agent_name=agent_name,
                message=context_prompt,
                # trinity-enterprise#751: the skill gate reads what THIS sender
                # wrote, never the sender context + history `context_prompt` wraps
                # it in — one past mention would gate every later turn. #3274:
                # plus, in a group, the message they reply to — the quote line
                # is part of their request (the Workspace twin scans its quote).
                request_text=_gate_request_text(message, is_group),
                triggered_by=channel,
                conversation_key=f"channel:{session_id}" if session_id else None,
                source_user_email=source_email,
                timeout_seconds=None,  # Uses agent's configured timeout (TIMEOUT-001)
                allowed_tools=turn_allowed_tools,
                # #894: per-agent public-channel model override (None → platform default).
                model=db.get_public_channel_model(agent_name),
                # #1205: public/channel custom instructions + MEM-001 memory,
                # plus the ent#117 voice capability when enabled for this channel.
                system_prompt=_join_caller_prompts(
                    build_public_channel_caller_prompt(agent_name, memory_system_prompt),
                    voice_capability_prompt,
                ),
                images=image_data or None,
                # ent#117: persist the channel delivery target so the
                # send_voice_reply MCP tool can reconstruct where to deliver a
                # voice note from the execution_id alone.
                source_channel=channel,
                source_channel_chat_id=str(message.channel_id) if message.channel_id is not None else None,
                source_channel_thread=str(message.thread_id) if message.thread_id is not None else None,
                # ent#549: WHICH human this turn is for — the column's meaning
                # since ent#457. Stamped only when that is a fact: a verified
                # speaker in a one-to-one conversation. In a GROUP `verified_email`
                # is the UNLOCKER's address (set once per group, not per speaker),
                # which is why MEM-001 above refuses it there too; and
                # `source_user_email` falls back to a channel-native id. Neither
                # may decide whose Workspace Files tab lists a file this turn
                # shares, so `turn_audience.audience_of` reads THIS column and
                # nothing else. Inert for completion reports: only the portal leg
                # compares it (`channel_completion_report`).
                source_channel_client=(
                    verified_email if (verified_email and _is_one_to_one(message, is_group)) else None),
                # abilityai/trinity-enterprise#1625: the account the verified sender
                # matched, in a one-to-one conversation only. The turn is
                # rated as that account; None stays a visitor.
                source_matched_user_id=matched_user_id,
            )

            if result.status in ("failed", "cancelled"):
                # #679: a CANCELLED turn is non-delivery — surface the cancel
                # notice instead of posting the empty response as if it succeeded.
                error_msg = result.error or "Unknown error"
                logger.info(f"[ROUTER:{channel}] Step 9 - task {result.status}: {error_msg}")
                await self._resolve_indicator(adapter, message, success=False)

                # #3603: the error is the operator's diagnosis (a missing model
                # key, an exit code, where to fix a credential) and a channel is
                # read by its members — every member, in a group. They get a
                # plain line; the detail stays on the execution row and in the
                # log line above (the public-chat twin is #3478). A cancelled
                # turn still says so (#679), in the fixed line: on a pull-pilot
                # agent a terminated turn keeps the failure body's content and
                # the pull sink stores it as the cancelled row's error, so that
                # error can be the operator's too.
                if result.status == "cancelled":
                    response_text = CHANNEL_CANCELLED_MESSAGE
                else:
                    response_text = CHANNEL_FAILURE_MESSAGE

                await adapter.send_response(
                    message.channel_id,
                    ChannelResponse(text=response_text, metadata={"bot_token": bot_token, "agent_name": agent_name}),
                    thread_id=message.thread_id,
                )
                await self._cleanup_uploads(container, upload_dir)
                return None

            response_text = result.response or ""
            logger.debug(f"[ROUTER:{channel}] Step 9 - agent responded ({len(response_text)} chars, cost=${result.cost or 0:.4f})")
            return result

        except SkillGateError as e:
            # trinity-enterprise#751: the message names a gated skill — nothing
            # ran. Say so in the conversation (with the request id when an
            # approval was raised) instead of an error or an empty reply.
            logger.info(f"[ROUTER:{channel}] Step 9 - held by the skill gate: {e.code}")
            self._mark_gate_hold(message, e, channel)
            await self._resolve_indicator(adapter, message, success=False)
            await adapter.send_response(
                message.channel_id,
                ChannelResponse(text=getattr(e, "message", None) or str(e),
                                metadata={"bot_token": bot_token, "agent_name": agent_name}),
                thread_id=message.thread_id,
            )
            await self._cleanup_uploads(container, upload_dir)
            return None

        except Exception as e:
            logger.error(f"[ROUTER:{channel}] Step 9 - execution error: {e}", exc_info=True)
            await self._resolve_indicator(adapter, message, success=False)
            await adapter.send_response(
                message.channel_id,
                ChannelResponse(
                    text=CHANNEL_FAILURE_MESSAGE,
                    metadata={"bot_token": bot_token, "agent_name": agent_name}
                ),
                thread_id=message.thread_id,
            )
            await self._cleanup_uploads(container, upload_dir)
            return None

    async def _finalize_response(
        self,
        adapter: ChannelAdapter,
        message: NormalizedMessage,
        agent_name: str,
        bot_token: str,
        channel: str,
        is_group: bool,
        container,
        upload_dir: Optional[str],
        session_id: str,
        verified_email: Optional[str],
        result,
        response_text: str,
    ) -> None:
        """Steps 10–14: completion indicator, persist the exchange, MEM-001
        count/summarize, extract outbound files, honor the [NO_REPLY] marker,
        send the reply, run the post-response hook, and clean up uploads.
        """
        # 10. Done processing — resolve the in-flight indicator (ent#264: driver
        # cancelled + awaited dead, in-flight placeholder settled, THEN
        # indicate_done). Fires BEFORE the [NO_REPLY] early-return below, so
        # observe-mode no-reply turns still clean up their indicator.
        await self._resolve_indicator(adapter, message, success=True)

        # 11. Persist messages in session, with per-speaker attribution (#903).
        # The user turn carries verified_email (drives sender-filtered MEM-001
        # summarization) + a display label (attributed history replay for
        # multi-participant threads); the assistant turn is labelled by agent.
        logger.debug(f"[ROUTER:{channel}] Step 11 - persisting messages")
        # ent#600: a group with context off records nothing (step 7).
        if not message.metadata.get("_group_unrecorded"):
            if not message.metadata.get("_user_turn_persisted"):
                # (group turns persisted their user row at step 7 — ent#600)
                db.add_public_chat_message(
                    session_id, "user", message.text,
                    sender_email=verified_email,
                    sender_label=_sender_label(message),
                )
            # #903: stamp the assistant turn only for single-participant sessions
            # so the sender-filtered MEM-001 summarizer keeps assistant replies in
            # that user's memory (DMs + web) but never folds a shared-thread reply
            # into one participant's memory. See _assistant_sender_email for the
            # per-channel signal handling.
            db.add_public_chat_message(
                session_id, "assistant", response_text, cost=result.cost,
                sender_email=_assistant_sender_email(message, verified_email),
                sender_label=agent_name,
            )

        # 11a. MEM-001 (#895): mirror the web path — increment per-user count
        # and fire-and-forget the conversation summarizer every 5 messages.
        # Same gating as the injection above (verified + one-to-one).
        if verified_email and _is_one_to_one(message, is_group):
            try:
                new_count = db.increment_public_user_memory_count(
                    agent_name, verified_email
                )
                if new_count and new_count % 5 == 0:
                    asyncio.create_task(summarize_user_memory_background(
                        agent_name=agent_name,
                        user_email=verified_email,
                        session_id=session_id,
                    ))
            except Exception as e:  # noqa: BLE001
                logger.warning(
                    f"[ROUTER:{channel}] memory count/summarize trigger failed "
                    f"for {verified_email}: {e}"
                )

        # 11b. Extract code blocks as outbound files (after persisting, before sending)
        outbound_files = []
        send_text = response_text
        try:
            # Telegram renders code inline across ordered messages. Extracting
            # it here used to leave placeholders for files it never uploaded.
            if channel != "telegram":
                send_text, outbound_files = self._extract_outbound_files(response_text)
            if outbound_files:
                logger.info(
                    f"[ROUTER:{channel}] Extracted {len(outbound_files)} outbound file(s) "
                    f"({sum(len(f.content) for f in outbound_files)} bytes total)"
                )
        except Exception as e:
            logger.error(f"[ROUTER:{channel}] Outbound file extraction failed: {e}", exc_info=True)

        # 12. Send response to channel
        # Issue #349: Check for [NO_REPLY] marker (observation mode)
        # Agent can return "[NO_REPLY]" to indicate it observed the message
        # but chooses not to respond. This enables selective engagement in groups.
        if send_text.strip() == _NO_REPLY_MARKER:
            logger.info(f"[ROUTER:{channel}] Agent returned {_NO_REPLY_MARKER}, skipping response")
            # Still run cleanup but skip sending
            await self._cleanup_uploads(container, upload_dir)
            logger.info(f"[ROUTER:{channel}] DONE (no reply): {agent_name}, execution_id={result.execution_id}")
            return

        logger.debug(f"[ROUTER:{channel}] Step 12 - sending response")
        response_metadata = {"bot_token": bot_token, "agent_name": agent_name}
        # #292: hand the agent's avatar to channels that render a per-message bot
        # icon (Slack `icon_url`). Best-effort — None when the agent has no
        # avatar or no public base URL is set; adapters ignore it otherwise.
        avatar_url = _agent_avatar_url(agent_name)
        if avatar_url:
            response_metadata["agent_avatar_url"] = avatar_url
        if is_group:
            response_metadata["is_group"] = True
        await adapter.send_response(
            message.channel_id,
            ChannelResponse(text=send_text, files=outbound_files, metadata=response_metadata),
            thread_id=message.thread_id,
        )

        # 13. Post-response hook (thread tracking, etc.)
        await adapter.on_response_sent(message, agent_name)

        # 14. Clean up uploaded files (per-session directory)
        await self._cleanup_uploads(container, upload_dir)

        logger.info(f"[ROUTER:{channel}] DONE: {agent_name}, execution_id={result.execution_id}")

    # =========================================================================
    # Private helpers
    # =========================================================================

    async def _resolve_agent_and_token(
        self, adapter: ChannelAdapter, message: NormalizedMessage, channel: str
    ) -> Optional[Tuple[str, str]]:
        """Steps 1–2: resolve the target agent and its bot token.

        Returns ``(agent_name, bot_token)`` or ``None`` when either is missing
        (the caller short-circuits). Both return silently — there is no token to
        reply with on the no-token path.
        """
        # ent#222: if the event was received by an agent's DEDICATED Slack bot,
        # that agent wins over the channel binding and its own bot token is used
        # for the reply. Inert for non-Slack / OSS-only (no resolver registered).
        from adapters import per_agent_bot
        pab_agent = per_agent_bot.resolve_from_message(message)
        if pab_agent:
            pab_token = per_agent_bot.get_token(pab_agent)
            if pab_token:
                logger.debug(f"[ROUTER:{channel}] per-agent bot → agent {pab_agent}")
                return pab_agent, pab_token
            # Binding without a usable token → fall through to channel routing.
            logger.warning(f"[ROUTER:{channel}] per-agent bot for {pab_agent} has no token; "
                           "falling back to channel routing")

        agent_name = await adapter.get_agent_name(message)
        logger.debug(f"[ROUTER:{channel}] Step 1 - resolved agent: {agent_name}")
        if not agent_name:
            logger.warning(f"[ROUTER:{channel}] No agent found for channel {message.channel_id}")
            return None

        bot_token = adapter.get_bot_token(message)
        logger.debug(f"[ROUTER:{channel}] Step 2 - bot_token: {'yes' if bot_token else 'NO'}")
        if not bot_token:
            logger.error(f"[ROUTER:{channel}] No bot token for message in {message.channel_id}")
            return None

        return agent_name, bot_token

    async def _maybe_transcribe_voice(
        self, adapter: ChannelAdapter, message: NormalizedMessage, bot_token: str, channel: str
    ) -> NormalizedMessage:
        """Step 2b: transcribe a Telegram voice note in place.

        Returns the (possibly updated) message; a no-op for non-telegram
        channels or messages without a voice attachment.
        """
        if channel != "telegram":
            return message
        raw_msg = message.metadata.get("raw_message", {})
        if "voice" in raw_msg and bot_token:
            logger.debug(f"[ROUTER:{channel}] Step 2b - transcribing voice message")
            voice_text = await process_voice(bot_token, raw_msg["voice"])
            # Replace placeholder in message text with transcription
            placeholder = "[User sent a voice message — voice transcription is not yet available]"
            if placeholder in message.text:
                message = message.model_copy(update={"text": message.text.replace(placeholder, voice_text)})
                logger.info(f"[ROUTER:{channel}] Voice transcribed ({len(voice_text)} chars)")
        return message

    async def _enforce_rate_limits(
        self,
        adapter: ChannelAdapter,
        message: NormalizedMessage,
        agent_name: str,
        bot_token: str,
        channel: str,
        is_group: bool,
    ) -> bool:
        """Steps 3 + 3b: per-user message rate limit and (when files are
        attached) the stricter upload limit.

        Returns ``False`` when limited — the caller aborts. Groups drop
        silently (to avoid spamming the channel); DMs get a notice first.
        """
        rate_key = adapter.get_rate_key(message)
        if not _check_rate_limit(rate_key):
            logger.warning(f"[ROUTER:{channel}] Rate limited: {rate_key}")
            # In groups, silently drop to avoid spamming the group with error messages
            if is_group:
                return False
            await adapter.send_response(
                message.channel_id,
                ChannelResponse(
                    text="You're sending messages too quickly. Please wait a moment.",
                    metadata={"bot_token": bot_token, "agent_name": agent_name}
                ),
                thread_id=message.thread_id,
            )
            return False

        if message.files:
            file_rate_key = f"{channel}-files:{message.channel_id}:{message.sender_id}"
            if not _check_rate_limit(file_rate_key, max_msgs=_FILE_UPLOAD_RATE_LIMIT_MAX, window=_FILE_UPLOAD_RATE_LIMIT_WINDOW):
                logger.warning(f"[ROUTER] File upload rate limited: {file_rate_key}")
                await adapter.send_response(
                    message.channel_id,
                    ChannelResponse(
                        text="You're uploading files too quickly. Please wait a moment.",
                        metadata={"bot_token": bot_token, "agent_name": agent_name}
                    ),
                    thread_id=message.thread_id,
                )
                return False
        return True

    async def _ensure_agent_available(
        self,
        adapter: ChannelAdapter,
        message: NormalizedMessage,
        agent_name: str,
        bot_token: str,
        channel: str,
    ):
        """Step 4: confirm the agent container is running.

        Returns the container, or ``None`` after sending an unavailable notice.
        """
        container = get_agent_container(agent_name)
        container_status = container.status if container else "not_found"
        logger.debug(f"[ROUTER:{channel}] Step 4 - container: {container_status}")
        if not container or container.status != "running":
            await adapter.send_response(
                message.channel_id,
                ChannelResponse(
                    text="Sorry, I'm not available right now. Please try again later.",
                    metadata={"bot_token": bot_token, "agent_name": agent_name}
                ),
            )
            return None
        return container

    async def _enforce_access_policy(
        self,
        adapter: ChannelAdapter,
        message: NormalizedMessage,
        agent_name: str,
        bot_token: str,
        is_group: bool,
        channel: str,
    ) -> Tuple[bool, Optional[str]]:
        """Cross-channel access gate (Issue #311). Step 5b of the pipeline.

        Resolves a verified email via the adapter and applies the agent's
        access policy. Group chats use separate auth logic via
        ``group_auth_mode``. On denial the relevant prompt / pending-request
        response is already sent here.

        Returns ``(allowed, verified_email)``. ``allowed=False`` means the
        caller must short-circuit (handler returns). On the allow paths
        ``verified_email`` may still be ``None`` (open_access / legacy
        permissive), which downstream steps tolerate.
        """
        policy = db.get_access_policy(agent_name)
        verified_email: Optional[str] = None

        if is_group:
            # Group chat auth: apply group_auth_mode policy
            group_auth_mode = policy.get("group_auth_mode", "none")

            if group_auth_mode == "any_verified":
                # Check if group is already verified by any member
                group_verified = await adapter.is_group_verified(message, agent_name)

                if not group_verified:
                    # Group not verified — check if sender can verify it
                    try:
                        verified_email = await adapter.resolve_verified_email(message)
                    except Exception as e:
                        logger.warning(f"[ROUTER:{channel}] resolve_verified_email error: {e}")
                        verified_email = None

                    # #446 defensive normalization at router boundary.
                    if verified_email:
                        verified_email = verified_email.strip().lower() or None

                    if verified_email:
                        # Sender is verified — unlock the group
                        await adapter.set_group_verified(message, agent_name, verified_email)
                        logger.info(
                            f"[ROUTER:{channel}] Group {message.channel_id} verified by {verified_email}"
                        )
                    else:
                        # No one verified — prompt for auth
                        logger.info(
                            f"[ROUTER:{channel}] Group access denied: agent={agent_name} "
                            f"requires verified member, group={message.channel_id} not verified"
                        )
                        await adapter.prompt_group_auth(message, agent_name, bot_token)
                        return False, None
            # else: group_auth_mode == "none" — allow all group messages (legacy behavior)
        else:
            # DM auth: apply require_email / open_access policy
            try:
                verified_email = await adapter.resolve_verified_email(message)
            except Exception as e:
                logger.warning(f"[ROUTER:{channel}] resolve_verified_email error: {e}")
                verified_email = None

            # Defensive normalization (#446): downstream `email_has_agent_access`
            # already lowercases, but normalizing at the router boundary keeps
            # all gate checks and any logging consistent.
            if verified_email:
                verified_email = verified_email.strip().lower() or None

            # ent#720: a verified email whose account is suspended reaches
            # nothing — not even an open_access agent. An email verified BEFORE
            # the suspension is still recorded on the channel link, so the check
            # has to live here, per message, not only at code redemption.
            if verified_email and db.is_email_account_suspended(verified_email):
                logger.info(f"[ROUTER:{channel}] Access denied: account suspended (agent={agent_name})")
                return False, None

            require_email = policy.get("require_email", False)
            open_access = policy.get("open_access", False)

            if require_email and not verified_email:
                logger.info(
                    f"[ROUTER:{channel}] Access denied: agent={agent_name} requires email "
                    f"and sender={message.sender_id} not verified"
                )
                await adapter.prompt_auth(message, agent_name, bot_token)
                return False, None

            if verified_email and db.email_has_agent_access(agent_name, verified_email):
                logger.debug(f"[ROUTER:{channel}] Access granted via owner/admin/sharing: {verified_email}")
            elif open_access:
                logger.debug(
                    f"[ROUTER:{channel}] Access granted via open_access "
                    f"(email={verified_email or 'none'})"
                )
            elif verified_email:
                # Verified email + restrictive policy → record access request
                try:
                    db.upsert_access_request(agent_name, verified_email, channel,
                                             identity=_requester_identity(adapter, message))
                except Exception as e:
                    logger.error(f"[ROUTER:{channel}] Failed to upsert access_request: {e}")
                logger.info(
                    f"[ROUTER:{channel}] Pending access request: "
                    f"agent={agent_name}, email={verified_email}"
                )
                await adapter.send_response(
                    message.channel_id,
                    ChannelResponse(
                        text=(
                            "🔒 Your access request is pending approval. "
                            "I'll let you know once the agent owner responds."
                        ),
                        metadata={"bot_token": bot_token, "agent_name": agent_name},
                    ),
                    thread_id=message.thread_id,
                )
                return False, None
            # else: no verified email and policy not set → legacy permissive
            # (preserves backward compat for agents that haven't opted in).

        return True, verified_email

    @staticmethod
    def _extract_outbound_files(response_text: str) -> Tuple[str, List[OutboundFile]]:
        """
        Extract large fenced code blocks from agent response text.

        Scans for ```lang ... ``` blocks with recognized language hints.
        Blocks exceeding the minimum size threshold are extracted as
        OutboundFile objects and replaced with a placeholder in the text.

        Returns (cleaned_text, files).
        """
        files: List[OutboundFile] = []
        total_bytes = 0
        file_counter = 0

        def replace_block(match: re.Match) -> str:
            nonlocal total_bytes, file_counter

            lang_hint = match.group(1).lower()
            content = match.group(2)

            # Skip unrecognized languages
            ext = _OUTBOUND_LANG_MAP.get(lang_hint)
            if not ext:
                return match.group(0)

            # Skip small blocks
            if len(content) < _OUTBOUND_MIN_BLOCK_CHARS:
                return match.group(0)

            # Enforce per-file size limit
            content_bytes = content.encode("utf-8")
            if len(content_bytes) > _OUTBOUND_MAX_FILE_BYTES:
                return match.group(0)

            # Enforce total size limit
            if total_bytes + len(content_bytes) > _OUTBOUND_MAX_TOTAL_BYTES:
                return match.group(0)

            # Enforce max file count
            if file_counter >= _OUTBOUND_MAX_FILES:
                return match.group(0)

            file_counter += 1
            total_bytes += len(content_bytes)
            filename = f"response_{file_counter}.{ext}"

            files.append(OutboundFile(
                filename=filename,
                content=content_bytes,
                language=lang_hint,
            ))

            return f"(see attached: {filename})"

        cleaned_text = _CODE_BLOCK_RE.sub(replace_block, response_text)
        return cleaned_text, files

    @staticmethod
    async def _cleanup_uploads(container, upload_dir: Optional[str]) -> None:
        """Remove per-session upload directory from agent container."""
        if not upload_dir:
            return
        try:
            await container_exec_run(container, f"rm -rf {upload_dir}", user="developer")
            logger.debug(f"[ROUTER] Cleaned up {upload_dir}")
        except Exception as e:
            logger.warning(f"[ROUTER] Upload cleanup failed: {e}")

    async def _handle_file_uploads(
        self,
        adapter: ChannelAdapter,
        message: NormalizedMessage,
        agent_name: str,
        container,
        session_id: str,
        verified_email: Optional[str] = None,
    ) -> tuple:
        """
        Download files via adapter then delegate to the shared upload service.

        Returns (descriptions, upload_dir, all_writes_failed, image_data).
        """
        uploader = verified_email or adapter.get_source_identifier(message)

        # Download each file via the channel adapter before calling the shared service
        raw_files = []
        for f in message.files:
            data = await adapter.download_file(f, message)
            raw_files.append({
                "name": f.name,
                "mimetype": f.mimetype,
                "size": f.size,
                "data": data,  # None signals download failure to the service
                "id": f.id,
            })

        return await process_file_uploads(
            raw_files=raw_files,
            agent_name=agent_name,
            container=container,
            session_id=session_id,
            uploader=uploader,
            source=adapter.channel_type,
            sender_id=message.sender_id,
            channel_id=message.channel_id,
        )


# Singleton instance
message_router = ChannelMessageRouter()
