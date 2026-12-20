"""Public-link chat orchestration (#1028).

The 289-line ``public_chat`` handler was the largest function left in any
router — session identity, access gating, rate accounting, upload decoding,
memory injection, sync/async dispatch and persistence, all inside
``routers/public.py`` (Invariant #1 says routers hold no business logic).
It lives here now, in the ``chat_execution_service`` #1483 shape: the service
raises ``PublicChatError`` and the thin route maps it 1:1 to
``HTTPException``.

The split line is deliberate: client-IP extraction, the per-IP rate limit and
public-link token resolution stay in the router — they are HTTP concerns, and
the service receives the *resolved* ``link`` plus the already-derived
``client_ip`` so it never touches a ``Request``.

``agent_requires_email`` / ``agent_allows_open_access`` moved here with it
(they are db-reads, not HTTP), and the router re-imports them for its other
routes — one definition, not a copy.
"""
import asyncio
import logging
import re
import secrets
from types import SimpleNamespace
from typing import Optional

from database import db
# PublicChatRequest stays router-side (it types the route body);
# the response model is shared through the same home the router uses.
from database import PublicChatResponse
# Through the facade: the class the facade's own db module raises.
from database import SessionIdentifierInUseError
from services.docker_service import get_agent_container
from services.execution_envelope import failure_words
from services import memory_service
from services import turn_tier_service
from services.platform_prompt_service import (
    build_public_channel_caller_prompt,
    format_user_memory_block,
    summarize_user_memory_background,
)
from services.upload_service import (
    WEB_MAX_FILES,
    WEB_MAX_FILE_SIZE,
    WEB_MAX_IMAGE_SIZE,
    WEB_MAX_TOTAL_IMAGE_SIZE,
    decode_web_file,
    process_file_uploads,
)
from db.write_params import TaskExecutionFields
from services.skill_gate_errors import SkillGateError
# The chat-turn rate constants moved here with the accounting that reads them
# (per-IP and per-token message caps; the connection-level public-link rate
# limit stays in the router beside its Redis window).
MAX_CHAT_MESSAGES_PER_IP = 30  # per minute
MAX_CHAT_MESSAGES_PER_TOKEN = 60  # per minute, per public link token

logger = logging.getLogger(__name__)


# ent#926: what a visitor is told when the agent's runtime refused their turn
# (Gemini CLI / Codex, visitor switch off). A refusal, not a fault: no "try
# again", and no internal setting named to an anonymous visitor.
PUBLIC_TURN_REFUSED_MESSAGE = (
    "This agent isn't taking conversations from public links right now. "
    "Please contact its owner."
)
# The agent server's refusal sentences (agent_server/services/turn_scope.py
# REFUSED / REFUSED_VISITOR, and managed_hooks.py's for a Claude agent whose
# guardrails are not running, trinity-enterprise#1176). A push terminal stores
# only this text, so the async status read recognises it; a parity test pins them.
_TURN_REFUSED_MARKERS = ("cannot limit what such a turn may do", "has not allowed those to run on",
                         "guardrails are not running")


def is_turn_refused(error_code, error_text) -> bool:
    """Did the agent refuse this turn for who it is for (ent#926)?"""
    if getattr(error_code, "value", error_code) == "turn_refused":
        return True
    text = error_text or ""
    if text.startswith("[turn_refused]"):
        return True
    return any(m in text for m in _TURN_REFUSED_MARKERS)


def raise_for_failed_public_result(agent_name: str, result) -> None:
    """Map a failed or cancelled public turn to the visitor's answer. Raises."""
    error = result.error or ""
    if is_turn_refused(getattr(result, "error_code", None), error):
        raise PublicChatError(status_code=403, detail=PUBLIC_TURN_REFUSED_MESSAGE)
    words = failure_words(result)  # #1512: never a script's own output
    if "at capacity" in words:
        raise PublicChatError(
            status_code=429,
            detail="Agent is busy. Please try again later."
        )
    if "timed out" in words:
        raise PublicChatError(
            status_code=504,
            detail="Request timed out. Please try again with a simpler question."
        )
    logger.error(f"Public chat task failed for {agent_name}: {error}")
    raise PublicChatError(
        status_code=502,
        detail="Failed to process your request. Please try again."
    )


class PublicChatError(Exception):
    """A refusal the route maps to HTTP, 1:1 (the #1483 / CanvasError shape)."""

    def __init__(self, status_code: int, detail=None, headers=None):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail
        self.headers = headers


def _mark_gate_hold(message_ids, exc) -> None:
    """trinity#3402: the visitor's gated message and the notice answering it are
    never replayed — not in a later turn's `Previous conversation`, not in the
    MEM-001 summary. Never changes the answer (the approval is already raised,
    or the refusal already given); a failure is an ERROR, since until fixed the
    rows would be replayed."""
    from services.skill_gate_errors import hold_marker

    ids = [i for i in message_ids if i]
    try:
        db.mark_public_chat_messages_held(ids, hold_marker(exc))
    except Exception:  # noqa: BLE001
        logger.error("[PublicChat] could not mark the gated turn's messages %s", ids, exc_info=True)


def agent_requires_email(agent_name: str) -> bool:
    """Agent-level email requirement (unified cross-channel policy, #311).

    Replaces the per-public-link require_email flag. Source of truth is
    `agent_ownership.require_email` — same policy applied by the channel
    message router for Slack/Telegram.
    """
    return bool(db.get_access_policy(agent_name).get("require_email"))


def agent_allows_open_access(agent_name: str) -> bool:
    """Agent-level open-access flag: any verified email may chat without approval."""
    return bool(db.get_access_policy(agent_name).get("open_access"))


# trinity#5226: a public link identifies a person by a code sent to an address,
# not by an account, so the account's `suspended_at` is read here, at the code's
# redemption and on every request that carries a session (the channel doors'
# rule, `adapters/message_router.py`). The refusals reuse the answers a wrong
# code and an expired session already get, so they tell nobody the account's
# state. Fails closed: a lookup that fails is an outage, never a wrong code.
_UNAVAILABLE = "Agent is not available. Please try again later."


def email_account_suspended(email: Optional[str]) -> bool:
    """Is the account holding this address suspended? No account → False.
    Raises `PublicChatError(503)` when the lookup fails."""
    try:
        return db.is_email_account_suspended((email or "").strip().lower())
    except Exception:  # noqa: BLE001 — an outage refuses, never admits
        logger.exception("[PublicChat] account lookup failed; refusing")
        raise PublicChatError(status_code=503, detail=_UNAVAILABLE)


def validate_public_session(link_id: str, session_token: str):
    """`(valid, email)` for a public-link session: `db.validate_session`, and
    not valid when the address now belongs to a suspended account, so a
    session minted before the suspension is refused on its next request. The
    one check every route that takes a session calls (pinned by
    `tests/unit/test_5226_public_link_suspended_account.py`). Raises
    `PublicChatError(503)` when the account lookup fails."""
    valid, email = db.validate_session(link_id, session_token)
    if not valid:
        return False, None
    if email_account_suspended(email):
        logger.info("[PublicChat] session refused: account suspended (link=%s)", link_id)
        return False, None
    return True, email


# An anonymous session id: the alphabet `secrets.token_urlsafe` mints from, up to
# 128 characters. The public chat page only sends back an id the server minted.
_ANONYMOUS_SESSION_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def anonymous_session_identifier(session_id: Optional[str]) -> Optional[str]:
    """The session id an anonymous caller may address, or None.

    A string of any other shape (an address, a channel key, an over-long value)
    names no anonymous session, whether or not a session of another kind is
    stored under it: history is empty, clear removes nothing, and chat starts a
    session under a server-minted id. Fails closed: an id that is not accepted
    is never looked up.
    """
    if session_id and _ANONYMOUS_SESSION_ID.fullmatch(session_id):
        return session_id
    return None


async def _execute_public_chat_background(
    agent_name: str,
    context_prompt: str,
    source_email: str,
    execution_id: str,
    chat_session_id: str,
    session_identifier: str,
    identifier_type: str,
    verified_email: str = None,
    memory_system_prompt: str = None,
    images: list = None,
    request_text: str = None,
    user_message_id: str = None,
    source_matched_user_id: Optional[int] = None,
):
    """
    Background task for async public chat execution.

    Runs the task via TaskExecutionService (which handles slot management,
    activity tracking, and credential sanitization) and stores the assistant
    response in the public chat session.
    """
    try:
        # #3114: on a pull pilot the turn is queued and awaited here.
        from services.task_execution_service import dispatch_and_await_terminal

        try:
            result = await dispatch_and_await_terminal(
                agent_name=agent_name,
                message=context_prompt,
                # trinity-enterprise#751: the gate reads the visitor's own words,
                # never the history `context_prompt` carries.
                request_text=request_text,
                triggered_by="public",
                conversation_key=f"public:{chat_session_id}",
                source_user_email=source_email,
                timeout_seconds=900,
                execution_id=execution_id,
                # #894: per-agent public-channel model override (None → platform default).
                model=db.get_public_channel_model(agent_name),
                # #1205: per-agent public/channel custom-instructions fragment.
                system_prompt=build_public_channel_caller_prompt(
                    agent_name, memory_system_prompt
                ),
                images=images or [],
                # abilityai/trinity-enterprise#1625: the row already carries it; passed so
                # a request the skill gate holds replays as the same account.
                source_matched_user_id=source_matched_user_id,
            )
        except SkillGateError as e:
            # trinity-enterprise#751: nothing ran — tell the visitor in the thread.
            notice = db.add_public_chat_message(session_id=chat_session_id, role="assistant",
                                                content=e.message if hasattr(e, "message") else str(e),
                                                sender_email=verified_email)
            _mark_gate_hold((user_message_id, getattr(notice, "id", None)), e)
            return

        if result.status == "success" and result.response:
            # #903: single-participant web session — stamp the assistant turn
            # with the verified email (mirror the sync path) so the
            # sender-filtered summarizer keeps assistant replies in this user's
            # memory.
            db.add_public_chat_message(
                session_id=chat_session_id,
                role="assistant",
                content=result.response,
                cost=result.cost,
                sender_email=verified_email,
            )

            # MEM-001: Increment message count and trigger background summarization every 5 messages
            if identifier_type == "email" and verified_email:
                new_count = db.increment_public_user_memory_count(agent_name, verified_email)
                if new_count % 5 == 0:
                    asyncio.create_task(summarize_user_memory_background(
                        agent_name=agent_name,
                        user_email=verified_email,
                        session_id=chat_session_id,
                    ))
        elif result.status in ("failed", "cancelled"):
            # #679: non-delivery — only a SUCCESS turn with a response is posted
            # to the public session above; a cancelled turn writes nothing.
            logger.info(f"[PublicChatAsync] Task {result.status} for {agent_name}: {result.error}")
    except Exception as e:
        logger.error(f"[PublicChatAsync] Background execution error for {agent_name}: {e}")


async def run_public_chat(link: dict, chat_request, client_ip: str):
    """
    Send a chat message via a public link with conversation persistence.

    For links requiring email verification, a valid session_token must be provided.
    For anonymous links, a session_id can be provided to maintain conversation context.
    Returns session_id for anonymous links to store in localStorage.
    """

    # Determine session identifier and type
    session_identifier = None
    identifier_type = None
    verified_email = None
    source_matched_user_id = None

    agent_name = link["agent_name"]
    require_email = agent_requires_email(agent_name)

    if require_email:
        # Email-required: use verified email as identifier
        if not chat_request.session_token:
            raise PublicChatError(
                status_code=401,
                detail="Session token required for this link"
            )

        session_valid, email = validate_public_session(link["id"], chat_request.session_token)
        if not session_valid:
            raise PublicChatError(
                status_code=401,
                detail="Invalid or expired session. Please verify your email again."
            )
        # Defensive normalization (#446): ensure gate compares lowercased emails
        # even if the stored session email contained unexpected casing/whitespace.
        verified_email = (email or "").strip().lower()
        session_identifier = verified_email
        identifier_type = "email"

        # Unified cross-channel access gate (#311) — same logic as
        # adapters.message_router for Slack/Telegram. Owner/admin/shared
        # always pass; otherwise honor open_access or queue an access request.
        if db.email_has_agent_access(agent_name, verified_email):
            pass
        elif agent_allows_open_access(agent_name):
            pass
        else:
            try:
                db.upsert_access_request(agent_name, verified_email, "web")
            except Exception as e:
                logger.error(f"Failed to upsert access_request for {verified_email}: {e}")
            raise PublicChatError(
                status_code=403,
                detail="Your access request is pending approval. You'll be notified once the agent owner responds."
            )

        # abilityai/trinity-enterprise#1625: the session's address was proven by a code
        # sent to it, so the turn is rated as the account it matches (owner,
        # admin, shared, or seated). Decided after the gate; a lookup that
        # fails refuses the turn rather than guessing either way.
        try:
            source_matched_user_id = turn_tier_service.door_match(db, agent_name, verified_email)
        except Exception:
            logger.exception("[abilityai/trinity-enterprise#1625] account match failed for agent=%s", agent_name)
            raise PublicChatError(
                status_code=503,
                detail="Agent is not available. Please try again later."
            )
    else:
        # Anonymous: continue the session the caller names, or start one under
        # a server-minted id (also when what was sent is not a session id).
        session_identifier = (
            anonymous_session_identifier(chat_request.session_id) or secrets.token_urlsafe(16)
        )
        identifier_type = "anonymous"

    # Rate limiting by IP (primary) — pentest 3.2.4: uses real TCP peer, not spoofable header
    recent_messages = db.count_recent_messages_by_ip(client_ip, minutes=1)
    if recent_messages >= MAX_CHAT_MESSAGES_PER_IP:
        raise PublicChatError(
            status_code=429,
            detail="Too many requests. Please wait a moment."
        )

    # Rate limiting by token (secondary) — caps total flood regardless of IP diversity
    recent_token_messages = db.count_recent_messages_by_token(link["id"], minutes=1)
    if recent_token_messages >= MAX_CHAT_MESSAGES_PER_TOKEN:
        raise PublicChatError(
            status_code=429,
            detail="Too many requests. Please wait a moment."
        )

    # Check agent is available
    container = get_agent_container(agent_name)
    if not container or container.status != "running":
        raise PublicChatError(
            status_code=503,
            detail="Agent is not available. Please try again later."
        )

    # Get or create the chat session, by identifier AND kind. Before the upload
    # step: the upload folder is named after the session row.
    for second_try in (False, True):
        try:
            chat_session = db.get_or_create_public_chat_session(
                link_id=link["id"],
                session_identifier=session_identifier,
                identifier_type=identifier_type,
                # A verified address takes its key: an anonymous session stored
                # under it is retired, never continued.
                reclaim_identifier=identifier_type == "email",
            )
            break
        except SessionIdentifierInUseError:
            if identifier_type != "anonymous" or second_try:
                raise
            # The id names a session of another kind: start one under a fresh
            # id, which the answer carries (as it does for a first message).
            session_identifier = secrets.token_urlsafe(16)

    # (#364) File upload processing for public chat.
    # Rate-limited by existing IP check above. Files must be processed
    # synchronously before the async/sync fork so bytes are in the container.
    _pub_image_data: list = []
    _pub_file_descs: list = []
    if chat_request.files:
        uploader = verified_email or f"anonymous ({client_ip})"
        raw_files = [
            {
                "name": f.name,
                "mimetype": f.mimetype,
                "size": f.size,
                "data": decode_web_file(f.dict()),
                "id": f"f{i}",
            }
            for i, f in enumerate(chat_request.files)
        ]
        file_descs, _, all_writes_failed, _pub_image_data = await process_file_uploads(
            raw_files=raw_files,
            agent_name=agent_name,
            container=container,
            # The session row's id, not the identifier: two identifiers can
            # sanitise to one folder name.
            session_id=chat_session.id,
            uploader=uploader,
            source="public",
            max_files=WEB_MAX_FILES,
            max_file_size=WEB_MAX_FILE_SIZE,
            max_image_size=WEB_MAX_IMAGE_SIZE,
            max_total_image_size=WEB_MAX_TOTAL_IMAGE_SIZE,
        )
        if all_writes_failed:
            raise PublicChatError(
                status_code=502,
                detail="File upload failed: could not write to agent workspace."
            )
        _pub_file_descs = file_descs

    # Build context from prior history before storing the new user message.
    # Must happen first — storing the user message then reading it back would
    # include the current message in both "Previous conversation:" and
    # "Current message:", sending it to the agent twice on every turn.
    context_prompt = db.build_public_chat_context(
        session_id=chat_session.id,
        new_message=chat_request.message,
        max_turns=10
    )
    if _pub_file_descs:
        context_prompt = f"{context_prompt}\n\n" + "\n".join(_pub_file_descs)

    # Store user message (after context is built so it doesn't appear twice).
    # #903: stamp the verified email as the message sender so the shared
    # sender-filtered MEM-001 summarizer (which keys on the user's own turns)
    # works on the web path identically to channels. None for anonymous
    # sessions, which never summarize.
    # trinity#3402: marked as it is stored when it invokes a gated skill — a
    # public visitor never self-approves, so it will not run as itself, and no
    # later turn may replay it (one built while the gate still checks this one).
    from services.skill_gate_service import gate_hold_on_write
    user_row = db.add_public_chat_message(
        session_id=chat_session.id,
        role="user",
        content=chat_request.message,
        sender_email=verified_email,
        **gate_hold_on_write(agent_name, chat_request.message),
    )

    # Record usage
    db.record_public_link_usage(
        link_id=link["id"],
        email=verified_email,
        ip_address=client_ip
    )

    # MEM-001 (#895): Fetch per-user memory for email-verified sessions and inject
    # into the system prompt. The record carries two independently-written sections
    # (agent_notes + conversation_summary); format_user_memory_block renders both
    # when present and returns None when both are empty.
    memory_system_prompt = None
    if identifier_type == "email" and verified_email:
        user_memory = db.get_or_create_public_user_memory(agent_name, verified_email)
        # trinity-enterprise#1022: the facts most relevant to this message, off
        # the event loop; [] when memory is off or anything fails.
        retrieved = await memory_service.recall_for_turn(memory_service.pending_turn(
            agent_name, "public", source_user_email=verified_email,
            source_matched_user_id=source_matched_user_id,
        ), chat_request.message)
        memory_system_prompt = format_user_memory_block(user_memory, retrieved=retrieved)

    # EXEC-024: Execute via TaskExecutionService (unified execution path)
    # Public executions now get full tracking: execution records, activity stream,
    # slot management, credential sanitization, and Dashboard timeline visibility.
    source_email = verified_email or f"anonymous ({client_ip})"

    # Async mode (THINK-001): return execution_id immediately for SSE streaming
    if chat_request.async_mode:
        # Create execution record early so we have an ID
        execution = db.create_task_execution(
            agent_name=agent_name,
            message=context_prompt,
            triggered_by="public",
            fields=TaskExecutionFields(
                source_user_email=source_email,
                source_matched_user_id=source_matched_user_id,
            ),
        )
        execution_id = execution.id if execution else None

        # Spawn background task
        asyncio.create_task(_execute_public_chat_background(
            agent_name=agent_name,
            context_prompt=context_prompt,
            source_email=source_email,
            execution_id=execution_id,
            chat_session_id=chat_session.id,
            session_identifier=session_identifier,
            identifier_type=identifier_type,
            verified_email=verified_email,
            memory_system_prompt=memory_system_prompt,
            images=_pub_image_data,
            request_text=chat_request.message,
            user_message_id=getattr(user_row, "id", None),
            source_matched_user_id=source_matched_user_id,
        ))

        return {
            "status": "accepted",
            "execution_id": execution_id,
            "agent_name": agent_name,
            "session_id": session_identifier if identifier_type == "anonymous" else None,
            "async_mode": True,
        }

    # Sync mode: wait for result. #3114: on a pull pilot the turn is queued
    # and awaited here.
    from services.task_execution_service import dispatch_and_await_terminal

    try:
        result = await dispatch_and_await_terminal(
            agent_name=agent_name,
            message=context_prompt,
            # trinity-enterprise#751: the visitor's own words, not the history.
            request_text=chat_request.message,
            triggered_by="public",
            conversation_key=f"public:{chat_session.id}",
            source_user_email=source_email,
            timeout_seconds=900,
            # #894: per-agent public-channel model override (None → platform default).
            model=db.get_public_channel_model(agent_name),
            # #1205: per-agent public/channel custom-instructions fragment.
            system_prompt=build_public_channel_caller_prompt(
                agent_name, memory_system_prompt
            ),
            images=_pub_image_data,
            source_matched_user_id=source_matched_user_id,
        )
    except SkillGateError as e:
        # trinity-enterprise#751: nothing ran. The visitor gets the notice as
        # the reply (stored like any turn), never a 502 or an empty answer.
        gate_stop = e
        result = SimpleNamespace(status="gated", cost=None, response=getattr(e, "message", None) or str(e))
    else:
        gate_stop = None

    if result.status in ("failed", "cancelled"):
        # #679: a CANCELLED turn is non-delivery, not a success-like empty
        # response. It falls through to the generic 502 (its error text
        # matches no capacity/timeout branch) — the operator stopped the work.
        raise_for_failed_public_result(agent_name, result)

    assistant_response = result.response

    # Store assistant response in public chat messages.
    # #903: a public-link session is always single-participant, so stamp the
    # assistant turn with the same verified email as the user turn. The
    # sender-filtered MEM-001 summarizer then keeps the assistant's replies in
    # this user's summary (they were included pre-#903) while the shared
    # multi-participant Slack thread — where the assistant turn stays null —
    # is the only place the filter drops assistant context.
    reply_row = db.add_public_chat_message(
        session_id=chat_session.id,
        role="assistant",
        content=assistant_response,
        cost=result.cost,
        sender_email=verified_email,
    )
    if gate_stop is not None:
        _mark_gate_hold((getattr(user_row, "id", None), getattr(reply_row, "id", None)), gate_stop)

    # MEM-001: Increment message count and trigger background summarization every 5 messages
    if identifier_type == "email" and verified_email:
        new_count = db.increment_public_user_memory_count(agent_name, verified_email)
        if new_count % 5 == 0:
            asyncio.create_task(summarize_user_memory_background(
                agent_name=agent_name,
                user_email=verified_email,
                session_id=chat_session.id,
            ))

    # Get updated message count
    updated_session = db.get_public_chat_session(chat_session.id)
    message_count = updated_session.message_count if updated_session else 0

    return PublicChatResponse(
        response=assistant_response,
        session_id=session_identifier if identifier_type == "anonymous" else None,
        message_count=message_count,
        usage=None  # Usage details are tracked in the execution record
    )
