"""Report a finished task back to the channel chat/thread it came from
(ent#224 Slack, ent#265 Telegram).

The scenario this exists for: a user asks an agent in a channel, the agent kicks
off (or delegates) a long-running job, the job finishes — and today nobody tells
the user. The trigger side worked; the completion side died silently.

Everything here is a JOIN of parts that already exist:
  * task-completion terminals (#1578) give the chokepoint,
  * ``schedule_executions.source_channel`` / ``_chat_id`` / ``_thread`` (ent#117)
    give the destination, persisted at /task row creation for delegated rows
    (ent#265 D0),
  * ``schedule_executions.source_channel_agent`` (ent#265 D1) gives the
    **binding agent** — the agent whose channel binding owns the inherited
    context (NULL = the executing agent, i.e. legacy/direct rows),
  * per-channel send primitives give delivery: ``slack_service.
    send_message_detailed`` (#1649) and ``TelegramAdapter._send_message``
    (#321 proactive-service precedent — service-layer reuse, no adapter edits),
  * per-channel consent units gate the post: Slack channel-binding
    ``allow_proactive`` (ent#223); Telegram groups
    ``telegram_group_configs.allow_proactive`` (ent#265, default allow);
    Telegram DMs are consent-by-construction (a chat link exists only because
    the user personally cold-started the bot — Telegram's own cold-DM
    prohibition is the transport-level guarantee),
  * ``idempotency_service.effect_guard`` (#1084) gives at-most-once.

**The no-double-post rule.** A direct channel turn is synchronous — the adapter
already replies inline — and is recorded with ``triggered_by`` == the channel
name. Reporting on those would duplicate every normal channel reply. So we
report ONLY when the execution *inherited* its channel context (a delegated or
background terminal), i.e. ``triggered_by`` is NOT a channel trigger. That
single condition is what keeps a customer workspace/chat from being spammed.

**Binding-agent resolution (ent#265 D1).** Consent and the bot token are
evaluated against ``binding_agent = row.source_channel_agent or
row.agent_name`` for BOTH channels: the report must be delivered by the bot the
user actually addressed (on Telegram no other bot even *can* deliver the DM).
Attribution stays with the EXECUTING agent: Slack posts with
``username=agent_name``; Telegram (which has no per-message sender name)
carries the executing agent in the head line when it differs (D1c).

Per-channel delivery is a resolver dispatch map (D10): ``_CHANNEL_RESOLVERS``
maps channel → resolver; a resolver does consent + destination + token
resolution and returns an async deliver closure (or None = suppress, already
logged). ``SUPPORTED_CHANNELS`` derives from the map keys, so a third channel
(WhatsApp) is additive.
"""
from __future__ import annotations

import asyncio
import html
import logging
import re
from typing import Awaitable, Callable, Optional

logger = logging.getLogger(__name__)

# Triggers whose executions ALREADY reply inline through the channel adapter.
# An execution carrying one of these must never be reported again.
# ent#457 adds "public": a Workspace turn is synchronous too — `portal_chat`
# persists the assistant reply itself — so the turn's OWN execution must never
# be reported or every chat message would be followed by a duplicate "done".
# Public links and x402 share this trigger and are unaffected: they carry no
# `source_channel_chat_id`, so they never reach this check.
INLINE_CHANNEL_TRIGGERS = frozenset({"slack", "telegram", "whatsapp", "public"})

# ent#498 C9. How long a portal report waits for an in-flight turn on the same
# thread before writing anyway. Comfortably longer than a typical turn and far
# shorter than the terminal writer's own patience — this runs inside a
# fire-and-forget `spawn_completion_report` task, so the wait blocks nothing a
# user is watching.
_INFLIGHT_WAIT_SECONDS = 120.0
_INFLIGHT_POLL_SECONDS = 2.0

_MAX_REPORT_CHARS = 2800

# Telegram sendMessage hard cap. Applied AFTER markdown→HTML conversion +
# entity escaping (D5): expansion can push 2800 source chars past 4096, and
# "message too long" is a plain 400 the adapter's parse-failure fallback does
# NOT catch — the report would be silently lost.
_TELEGRAM_MAX_MESSAGE_CHARS = 4096


def _sanitized_detail(summary_or_error: Optional[str], limit: int = _MAX_REPORT_CHARS) -> str:
    """Credential-sanitise, THEN truncate. The one rule every channel uses.

    Success text and a passed-through turn refusal only: a failure's own error
    never reaches a channel (#4482, `person_safe_failure`).

    Review finding: this was inline in `_summarize` (Slack/Telegram) and the
    portal leg did a bare `strip()` and slice — no sanitizer anywhere on its
    path. The failure call sites pass raw text (`_write_terminal_and_gate`
    passes `error`; `apply_result`'s failure branch passes `envelope.error` —
    only the SUCCESS branch passes an already-sanitized string), so a traceback
    carrying `ANTHROPIC_API_KEY=sk-ant-…` or a `https://x:ghp_…@github.com/…`
    clone URL was written verbatim into an EXTERNAL client's Workspace thread,
    permanently, and replayed into the agent's own history context on the next
    cold turn. It also contradicted #2320's rule that raw failure text is
    operator-only.

    Extracted rather than copied: a second implementation of a redaction rule is
    a second place for it to be forgotten, which is how this happened once.

    Order is load-bearing. Sanitise over a 2x window BEFORE truncating (the
    #1578 emit chokepoint does the same, `event_dispatch_service.py:311`): a
    bare slice can cut a secret so the redaction pattern no longer matches and
    the tail survives. Truncation is then decided on what was actually cut, not
    against `raw` — redaction changes length and would append a phantom ellipsis
    to text that was never truncated.
    """
    from utils.credential_sanitizer import sanitize_text

    raw = (summary_or_error or "").strip()
    window = raw[: limit * 2]
    cleaned = sanitize_text(window)
    truncated = len(cleaned) > limit or len(raw) > len(window)
    body = cleaned[:limit].rstrip()
    if truncated:
        body += "…"
    return body


# #4482: what a person reads when a background turn did not succeed. The row's
# error is the operator's diagnosis: the subscription walk trail names
# subscriptions ("Tried: <name> (auth); every candidate refused.") and the auth
# message says "Check subscription token or API key configuration". A completion
# report is read by a Workspace client or by every member of a Slack/Telegram
# channel, so the raw text stays on the execution row and the operator alert.
USAGE_LIMIT_FAILURE = "The agent reached its usage limit, so it couldn't finish this."
TIMEOUT_FAILURE = "The agent ran out of time before it finished this."
CANCELLED_FAILURE = "This was stopped before it finished."
GENERIC_FAILURE = "The agent couldn't finish this."
# trinity-enterprise#1512: the agent's turn-limit answer, said to a person with
# the one step that helps. No number (the auth classifier matches 401/403 as
# substrings) and no field name.
TURN_LIMIT_FAILURE = (
    "The agent used every turn it is allowed and stopped before it finished. To let it "
    "finish, raise its turn limit in the agent's settings (or ask its owner to), or "
    "split the work into smaller tasks."
)

TIMEOUT_RE = re.compile(r"timed?\s*-?\s*out|timeout", re.IGNORECASE)
# The subscription walk trail (`subscription_auto_switch` `trail_text`: " Tried:
# A (auth) -> B (rate limit); <tail>") is the platform's own record that the
# credential pool refused the turn, whatever the tail. Provider wordings are
# deliberately NOT matched: an agent's own failed GitHub call ("API rate limit
# exceeded", "403") is not the agent running out of usage, and a misread only
# costs the generic sentence.
_USAGE_LIMIT_RE = re.compile(r" Tried: [^;]+;")


def _is_turn_limit_stop(raw: str) -> bool:
    """The agent's turn-limit answer, bare or behind the pull sink's
    `[max_turns]` prefix (trinity-enterprise#1512)."""
    from services.failure_classifier import is_turn_limit
    text = raw.lstrip()
    if text.lower().startswith("[max_turns]"):
        return True
    return is_turn_limit(text)


def person_safe_failure(status: str, error: Optional[str]) -> str:
    """The sentence a non-operator reads for a turn that did not succeed.

    Never the raw error. An agent's refusal of the turn (ent#926) is the one
    text passed through: it is written for the person. A misclassification
    only changes which fixed sentence is shown.
    """
    if status == "cancelled":
        return CANCELLED_FAILURE    # a pull-pilot cancel keeps the failure body (#3603)
    raw = error or ""
    if _USAGE_LIMIT_RE.search(raw):  # before the refusal pass-through: it would carry the trail
        return USAGE_LIMIT_FAILURE
    if _is_turn_limit_stop(raw):  # trinity-enterprise#1512
        return TURN_LIMIT_FAILURE
    try:
        from services import public_chat_service
        from services.task_execution_service import _split_error_code

        code, text = _split_error_code(error)
        if public_chat_service.is_turn_refused(code, text or error):
            return _sanitized_detail(text) or GENERIC_FAILURE
    except Exception as e:  # noqa: BLE001 — a report must still post; never raw text
        logger.warning("[#4482] refusal check failed, using the generic line: %s", e)
    if TIMEOUT_RE.search(raw):
        return TIMEOUT_FAILURE
    return GENERIC_FAILURE


def _summarize(
    status: str,
    summary_or_error: Optional[str],
    *,
    executing_agent: Optional[str] = None,
) -> str:
    """A short, honest completion line. Failures report too — a silent failure is
    exactly the bug this closes.

    ``executing_agent`` (ent#265 D1c): channels without a per-message sender
    name (Telegram) pass the executing agent when it differs from the binding
    agent, so delegated output arriving via A's bot is honestly attributed to
    the worker that produced it. Slack passes None — ``username=`` carries it.
    """
    # Success text goes through `_sanitized_detail`, shared with the portal leg —
    # a channel is a persistent, externally hosted, human-visible surface. A
    # failure posts only `person_safe_failure` (#4482).
    body = (_sanitized_detail(summary_or_error) if status == "success"
            else person_safe_failure(status, summary_or_error))
    if status == "success":
        head = "✅ Task finished"
    else:
        head = f"⚠️ Task ended with status `{status}`"
    if executing_agent:
        head += f" — {executing_agent}"
    return f"{head}\n\n{body}" if body else head


def _channel_allows_proactive(agent_name: str, channel_id: str) -> tuple[bool, Optional[str]]:
    """ent#223 consent gate (Slack). Returns (allowed, team_id)."""
    from database import db

    binding = next(
        (c for c in db.get_slack_channels_for_agent(agent_name)
         if c.get("slack_channel_id") == channel_id),
        None,
    )
    if not binding:
        return False, None
    return bool(binding.get("allow_proactive")), binding.get("team_id")


# A sender of one text into a resolved channel destination (trinity#4977): the
# consent, destination and token checks are made once, before it exists.
_Sender = Callable[[str], Awaitable[bool]]


def _slack_destination(
    *,
    binding_agent: str,
    executing_agent: str,
    chat_id: str,
    thread: Optional[str],
    execution_id: Optional[str],
    quiet: bool = False,
) -> Optional[_Sender]:
    """The Slack destination step: consent + token against the BINDING agent,
    a sender posting as ``executing_agent`` in the originating thread; None when
    suppressed (logged, unless ``quiet`` — a reachability probe)."""
    from database import db
    from services.slack_service import slack_service

    allowed, team_id = _channel_allows_proactive(binding_agent, chat_id)
    if not allowed:
        if not quiet:
            logger.info(
                "[ent#224] completion report suppressed for %s: channel %s has no "
                "proactive consent (or no binding)", binding_agent, chat_id)
        return None

    bot_token = db.get_slack_workspace_bot_token(team_id) if team_id else None
    if not bot_token:
        if not quiet:
            logger.warning("[ent#224] no Slack bot token for team %s; cannot report", team_id)
        return None

    async def _send(text: str) -> bool:
        ok, error, _ts = await slack_service.send_message_detailed(
            bot_token=bot_token,
            channel=chat_id,
            text=text,
            username=executing_agent,
            thread_ts=thread,             # answer IN the originating thread
        )
        if not ok:
            logger.warning("[ent#224] Slack completion report failed for %s: %s",
                           execution_id, error)
            return False
        return True

    return _send


def _resolve_slack(
    *,
    binding_agent: str,
    context_client: Optional[str] = None,   # ent#457 review: portal-only, ignored here
    triggered_by: Optional[str] = None,     # trinity#3688: portal-only, ignored here
    executing_agent: str,
    chat_id: str,
    thread: Optional[str],
    status: str,
    summary_or_error: Optional[str],
    execution_id: str,
) -> Optional[Callable[[], Awaitable[bool]]]:
    """Slack leg (ent#224). Consent + token resolve against the BINDING agent
    (ent#265 D1 — fixes the delegated case, previously suppressed whenever
    worker B wasn't itself bound to the originating channel); the displayed
    identity stays ``username=executing_agent`` (attribution unchanged, D1b)."""
    send = _slack_destination(binding_agent=binding_agent, executing_agent=executing_agent,
                              chat_id=chat_id, thread=thread, execution_id=execution_id)
    if send is None:
        return None

    text = _summarize(status, summary_or_error)

    async def _deliver() -> bool:
        return await send(text)

    return _deliver


def _telegram_destination(
    *,
    binding_agent: str,
    chat_id: str,
    thread: Optional[str],
    execution_id: Optional[str],
    quiet: bool = False,
) -> Optional[_Sender]:
    """The Telegram destination step: binding, consent unit and bot token of
    the BINDING agent, and a sender that renders, caps and threads one text;
    None when suppressed (logged, unless ``quiet`` — a reachability probe)."""
    from adapters.telegram_adapter import TelegramAdapter
    from database import db

    binding = db.get_telegram_binding(binding_agent)
    if not binding:
        if not quiet:
            logger.warning(
                "[ent#265] no Telegram binding for binding agent '%s'; cannot "
                "report %s", binding_agent, execution_id)
        return None

    # Destination discrimination — deterministic: group configs exist only for
    # group chats (negative ids) while DM chat links key on positive user ids;
    # the ordered check is belt+braces on top of that disjointness.
    group_cfg = db.get_telegram_group_config(binding["id"], chat_id)
    if group_cfg is not None:
        if not group_cfg.get("is_active") or not group_cfg.get("allow_proactive"):
            if not quiet:
                logger.info(
                    "[ent#265] completion report suppressed for %s: group %s is "
                    "inactive or has completion reports muted", binding_agent, chat_id)
            return None
    elif db.get_telegram_chat_link(binding["id"], chat_id) is None:
        if not quiet:
            logger.info(
                "[ent#265] completion report suppressed for %s: %s is neither a "
                "known group nor a known DM chat link", binding_agent, chat_id)
        return None

    bot_token = db.get_telegram_bot_token(binding_agent)
    if not bot_token:
        if not quiet:
            logger.warning(
                "[ent#265] no Telegram bot token for binding agent '%s'; cannot "
                "report %s", binding_agent, execution_id)
        return None

    adapter = TelegramAdapter()
    # D6 threading: the thread is the triggering message_id — anchor DMs too (a
    # report hours later needs "which request?"); allow_sending_without_reply in
    # the adapter makes a deleted original safe. isdigit() guards the int() cast
    # inside _send_message (outside its try) against a non-numeric carry-over.
    reply_to = thread if (thread and thread.isdigit()) else None

    async def _send(source: str) -> bool:
        # D5 rendering: _markdown_to_html is escape-first (#2277) — `<class
        # 'ValueError'>` / traceback literals survive as text on their own; a
        # pre-escape here would double-escape into visible &amp;lt; artifacts.
        text = adapter.format_response(source)
        # D5 cap: entity expansion can exceed Telegram's 4096 hard cap; "message
        # too long" is a 400 the parse-fallback does not catch → silent loss. A
        # cap cut can leave a dangling tag — the adapter's parse-failure
        # fallback (strip + plain resend) remains the last-resort safety net.
        if len(text) > _TELEGRAM_MAX_MESSAGE_CHARS:
            text = text[: _TELEGRAM_MAX_MESSAGE_CHARS - 1].rstrip() + "…"
        result = await adapter._send_message(
            bot_token,
            chat_id,
            text,
            reply_to_message_id=reply_to,
            parse_mode="HTML",
        )
        if result is None:
            # D4 / AC#5: graceful no-op — bot kicked, blocked, or API failure.
            logger.warning(
                "[ent#265] Telegram completion report failed for %s "
                "(chat %s — bot cannot post?)", execution_id, chat_id)
            return False
        return True

    return _send


def _resolve_telegram(
    *,
    binding_agent: str,
    context_client: Optional[str] = None,   # ent#457 review: portal-only, ignored here
    triggered_by: Optional[str] = None,     # trinity#3688: portal-only, ignored here
    executing_agent: str,
    chat_id: str,
    thread: Optional[str],
    status: str,
    summary_or_error: Optional[str],
    execution_id: str,
) -> Optional[Callable[[], Awaitable[bool]]]:
    """Telegram leg (ent#265). Consent units (D2): a known GROUP requires
    ``is_active`` AND ``allow_proactive`` (default allow, opt-out mute); a known
    DM chat link is consent-by-construction (the user cold-started this bot —
    Telegram forbids cold DMs at the transport, and a block surfaces as a 403
    the send handles gracefully); an unknown destination is suppressed (mirrors
    Slack's unbound-channel suppression — never fire a send destined to fail)."""
    send = _telegram_destination(binding_agent=binding_agent, chat_id=chat_id, thread=thread,
                                 execution_id=execution_id)
    if send is None:
        return None
    # D1c: Telegram has no per-message sender name — when the report arrives via
    # the binding agent's bot but a DIFFERENT agent did the work, the head line
    # names the worker.
    attribution = executing_agent if binding_agent != executing_agent else None
    text = _summarize(status, summary_or_error, executing_agent=attribution)

    async def _deliver() -> bool:
        return await send(text)

    return _deliver


def _norm_email(value) -> str:
    """Compare-form for an email. Empty for anything unusable, so a NULL on
    either side can never match a NULL on the other and "unknown == unknown"
    is never read as agreement."""
    return value.strip().lower() if isinstance(value, str) and value.strip() else ""


def _resolve_portal(
    *,
    binding_agent: str,
    executing_agent: str,
    chat_id: str,
    context_client: Optional[str],
    thread: Optional[str],
    triggered_by: Optional[str] = None,
    status: str,
    summary_or_error: Optional[str],
    execution_id: str,
    body: Optional[str] = None,
) -> Optional[Callable[[], Awaitable[bool]]]:
    """Deliver a terminal into the Workspace chat that started it (ent#457).

    `body` (trinity-enterprise#1437) replaces the composed report for a
    platform notice that is not a run's ending (an approval that lapsed); every
    other check and write is the same.

    The Workspace was the one surface with no report-back: #2157 stamped portal
    rows with the SURFACE but never a destination, so every one of them died at
    `report_completion`'s `if not source_channel_chat_id` gate. `chat_id` is the
    portal session, stamped at both turn-creation sites.

    **Consent is by construction, like a Telegram DM** (ent#265): the session
    belongs to one client, and delivering into a person's own conversation with
    the agent they are talking to is what the conversation is for. There is no
    `allow_proactive` flag to consult because there is no third party to protect
    — which is exactly why the destination is read from the SESSION ROW rather
    than from the execution's stamp alone. A stamp is a string that rode through
    an inheritance chain; the session row is the platform's own record of whose
    chat this is, and it is what decides the recipient.

    Delivery is a persisted assistant message, so it renders through the same
    history the client already reads.

    **Durable, and visible within one tick** (trinity#3439). The Workspace has
    no history poll of its own; what it has is the shell's 20s tick, which
    re-reads every thread row (`message_count`, `last_message_at`) for the
    sidebar. Since #3439 the open conversation watches its own row in that list
    and, when it moves, reads the thread's newest rows and appends what it has
    not seen — so a report written here appears to a client sitting on the
    thread within one tick (or at once when they return to the tab), and the
    row is marked read because they are looking at it. The `touch_portal_session`
    below is what makes the row move; a writer that skipped it would still be
    durable and would wait for the next reload, which is the gap this closes.

    **Known limitation — a report landing mid-turn can be read as that turn's
    answer.** `PortalConversation` decides a reply arrived with
    `assistants.length > baseline` (a count taken before dispatch) and returns
    the LAST assistant row. That heuristic assumed `portal_chat` was the only
    writer of assistant rows in a session, and this resolver is now a second
    one — so a delegated child finishing while the parent still works can have
    its report returned as the reply. Fixing it properly needs a per-row
    discriminator the table does not have (`enterprise_portal_messages` carries
    no `execution_id`), i.e. a dual-track migration; overloading `role` was
    rejected because two server-side readers and the client's rendering all
    branch on it.
    """
    from client_portal import db as portal_db

    session = portal_db.get_portal_session_by_id(chat_id)
    if not session:
        logger.info(
            "[ent#457] portal completion suppressed: session %s no longer exists "
            "(execution %s)", chat_id, execution_id,
        )
        return None
    # The report belongs to the agent whose chat this is. A delegated child may
    # execute as a DIFFERENT agent (A asks B); the client is talking to A, so
    # the message is filed under A and names B in the body.
    session_agent = session.get("agent_name") or binding_agent
    client_email = session.get("client_email")
    if not client_email:
        logger.info(
            "[ent#457] portal completion suppressed: session %s has no client "
            "(execution %s)", chat_id, execution_id,
        )
        return None

    # ent#457 review — the recipient check, and the reason the column exists.
    #
    # The session id says WHICH thread; it does not say the work was FOR the
    # person who owns it. The inheritance guard that let a child carry this
    # context checks only the AGENT (`parent_agent != agent_principal`), so an
    # agent shared with clients X and Y could cite one of X's portal executions
    # while serving Y: same agent, guard passes, and the terminal would file a
    # body the agent chose into X's permanent thread. One agent holds both
    # clients' data, so that is a disclosure between two different people.
    #
    # `source_channel_client` rides down the inheritance chain with the rest of
    # the context, and the two must agree. Fails CLOSED on a missing value:
    # every row created before this column reports NULL, and an unverifiable
    # recipient is exactly the case that must not deliver.
    if _norm_email(context_client) != _norm_email(client_email):
        logger.warning(
            "[ent#457] portal completion suppressed: execution %s carries a "
            "channel context for a different client than session %s belongs to "
            "(context_client_set=%s)",
            execution_id, chat_id, bool(context_client),
        )
        return None

    body = body or _portal_body(
        executing_agent=executing_agent,
        session_agent=session_agent,
        status=status,
        summary_or_error=summary_or_error,
        triggered_by=triggered_by,
    )

    async def deliver() -> bool:
        import asyncio
        import uuid as _uuid
        from utils.helpers import utc_now_iso

        def _write() -> None:
            now = utc_now_iso()
            portal_db.add_portal_message(
                _uuid.uuid4().hex, session_agent, client_email, "assistant", body,
                None, now, session_id=chat_id, source=_portal_source(status, triggered_by),
            )
            # Every other writer of a portal message touches its session, and
            # this one has to for the same reason: `last_message_at` is what
            # orders the sidebar. The unread badge is safe either way — ent#359
            # counts message ROWS against a read cursor — but a badge on a
            # thread that has not moved is a notification pointing at the middle
            # of a list. A report nobody notices is the same silence this
            # contract exists to end.
            portal_db.touch_portal_session(chat_id, now, added=1)

        # ent#498 C9: never interleave with an in-flight turn on this thread.
        #
        # `PortalConversation` detects a reply by an assistant-row count delta
        # and renders the LAST assistant row, so a report landing mid-turn can be
        # read as that turn's answer — the ambiguity documented above. Waiting for
        # the marker to clear removes it for the overwhelmingly common case at
        # the cost of, at most, `_INFLIGHT_WAIT_SECONDS`.
        #
        # BOUNDED, and it writes anyway when the budget runs out: the report is
        # never dropped, only deferred. A wait that could refuse would trade a
        # cosmetic misread for a lost brief, which is much worse. It also cannot
        # hang on a dead marker — `mark_turn_inflight` sets a TTL, and
        # `get_turn_inflight` returns None when Redis is unreachable.
        #
        # Applies to every portal report, not only scheduled ones: the misread is
        # identical for the ent#457 delegation case and deferring is strictly
        # better there too. The complete fix needs a per-row discriminator
        # `enterprise_portal_messages` does not carry.
        try:
            from client_portal.service import get_turn_inflight

            waited = 0.0
            while waited < _INFLIGHT_WAIT_SECONDS:
                # `get_turn_inflight` is a SYNCHRONOUS Redis GET. Left on the
                # loop it is up to 60 blocking calls per report, each up to the
                # 1s socket timeout — so a degraded-but-not-down Redis stalls
                # the single backend loop for a minute.
                if await asyncio.to_thread(get_turn_inflight, chat_id) is None:
                    break
                await asyncio.sleep(_INFLIGHT_POLL_SECONDS)
                waited += _INFLIGHT_POLL_SECONDS
            else:
                logger.info(
                    "[ent#498] session %s still has a turn in flight after %ss — "
                    "delivering anyway rather than dropping the report (execution %s)",
                    chat_id, _INFLIGHT_WAIT_SECONDS, execution_id,
                )
        except asyncio.CancelledError:
            # `CancelledError` is a BaseException, so `except Exception` below
            # does NOT catch it — and a backend restart landing inside the wait
            # unwinds the effect guard with the terminal already applied and
            # nothing to re-apply it. The report is silently lost, which is
            # exactly what the "never dropped, only deferred" claim above
            # promises cannot happen.
            #
            # Written SYNCHRONOUSLY here, not by falling through to the
            # `to_thread` below: this task is being cancelled because the loop is
            # going away, so planning to reach another await point is planning on
            # the thing that just stopped being available. One blocking write on a
            # dying loop is the right trade against losing the brief.
            #
            # Then re-raise. Swallowing a cancellation leaves the task running
            # against a closing loop, and the caller's shutdown path is entitled
            # to its exception.
            logger.info("[ent#498] in-flight wait cancelled for session %s — "
                        "writing the report inline before unwinding", chat_id)
            try:
                _write()
            except Exception:  # noqa: BLE001 — nothing left to salvage it with
                logger.exception(
                    "[ent#498] inline delivery on cancel failed for session %s "
                    "(execution %s)", chat_id, execution_id)
            raise
        except Exception as e:  # noqa: BLE001 — a wait must never lose a report
            logger.warning("[ent#498] in-flight wait failed for session %s: %s",
                           chat_id, e)


        try:
            # Review finding: these are synchronous SQLAlchemy writes, and they
            # ran directly on the event loop. Both existing resolvers do their
            # I/O with `await` (httpx). A batch of delegated terminals firing at
            # 03:30, while `db_backup_service` holds SQLite's read lock, blocks
            # the single backend loop for up to the 30s busy timeout PER TASK —
            # stalling every in-flight chat, heartbeat and WS fan-out on that
            # worker. architecture.md records the same rule for the ent#433
            # headroom write: try/except handles errors, not blocking.
            await asyncio.to_thread(_write)
        except Exception:  # noqa: BLE001
            # Review finding: without this, a raise escapes into `effect_guard`,
            # which calls `fail()` and RELEASES the claim — so a re-delivered
            # terminal (a #1083 callback, the lease-reaper) finds no claim and
            # appends a SECOND identical report. `add_portal_message` commits
            # before `touch_portal_session` runs, so a transient
            # "database is locked" on the second write is exactly that shape.
            #
            # Both existing resolvers catch and return False for this reason —
            # the file documents it as "D4: failed send claims completed — the
            # at-most-once bias; never blind-retry an ambiguous send." The
            # portal leg was the one that opted out.
            logger.exception(
                "[ent#457] portal completion delivery failed for session %s (execution %s)",
                chat_id, execution_id,
            )
            return False
        return True

    return deliver


# trinity-enterprise#610: the platform-written outcome marker on the portal
# message this module writes. The Inbox's done/failed pill is read from it —
# never parsed out of the body, where any agent reply beginning "**Finished**"
# would classify as a finished run. `source` is platform-written only (ent#534).
#
# NOT inert on the agent's side (#3054 review): any non-NULL `source` takes the
# row out of `client_portal.db._TYPED`. So the row is never the resumed-turn
# cursor (`get_platform_rows_since_last_reply`), is replayed into the next
# resumed turn's context, rides inside the cold history window without taking a
# typed slot, and both blocks tell it as `[Background task report: …]`
# (`client_portal.service._context_lines`). Deliberate: the agent's live session
# never saw the background run, and this is how it learns it finished and what
# it found. Frontend readers compare `source` to 'voice' only.
COMPLETION_SOURCE_DONE = "completion:done"
COMPLETION_SOURCE_FAILED = "completion:failed"
# trinity#3688: a gated request's ending notice (`triggered_by="skill_gate"`).
# Its run completes even when the request was rejected or expired, so it is
# neither "done" nor "failed": the Inbox shows no outcome pill for it.
COMPLETION_SOURCE_NOTICE = "completion:notice"
# trinity-enterprise#1221: a message the agent sent into a person's Workspace
# between turns (`send_message(channel="web")`). Non-NULL, so the same rules
# hold: never a turn's answer, replayed to the agent as its own between-turns
# message (`client_portal.service._context_lines`).
PROACTIVE_SOURCE = "proactive"


def _is_gate_notice(status: str, triggered_by: Optional[str]) -> bool:
    """The requester woken with how its gated request ended (trinity#3688).
    One test for the header AND the source, so they cannot disagree."""
    return status == "success" and triggered_by == "skill_gate"


def _portal_source(status: str, triggered_by: Optional[str] = None) -> str:
    """The marker for `status`, decided by the SAME tests `_portal_body` uses for
    its wording, so the pill and the sentence cannot disagree."""
    if _is_gate_notice(status, triggered_by):
        return COMPLETION_SOURCE_NOTICE
    return COMPLETION_SOURCE_DONE if status == "success" else COMPLETION_SOURCE_FAILED


def _portal_body(*, executing_agent: str, session_agent: str, status: str,
                 summary_or_error: Optional[str], triggered_by: Optional[str] = None) -> str:
    """The message a person reads when background work finishes.

    Honest about failure (AC #3: "never a silent vanish") and about WHO did the
    work when it was delegated — a client talking to A should not see B's result
    appear with no explanation of where it came from.
    """
    done = status == "success"
    who = "" if executing_agent == session_agent else f" ({executing_agent})"
    if _is_gate_notice(status, triggered_by):
        # trinity#3688: the requester woken with how its gated request ended.
        # The wake-up completes normally for a rejected, expired or not-run
        # request too, so "Finished" would contradict the text below, which
        # carries the verdict. The approved run itself keeps its requester's
        # trigger and still reads "Finished".
        head = f"**Approval update{who}**"
    else:
        head = f"**Finished{who}**" if done else f"**Didn't finish{who}** — {status}"
    # The same sanitise-then-truncate rule the other channels use. A Workspace
    # thread is a persistent, client-visible surface — if anything, MORE exposed
    # than a Slack channel, since the reader is an external client.
    detail = (_sanitized_detail(summary_or_error) if done
              else person_safe_failure(status, summary_or_error))
    return f"{head}\n\n{detail}" if detail else head


# D10: per-channel resolver dispatch — a fourth channel is one added entry,
# not another hand-rolled if/else. SUPPORTED_CHANNELS derives from it.
_CHANNEL_RESOLVERS: dict = {
    "slack": _resolve_slack,
    "telegram": _resolve_telegram,
    "portal": _resolve_portal,
}

SUPPORTED_CHANNELS = frozenset(_CHANNEL_RESOLVERS)


# trinity#4977: the chats a gated request's decision can be told in — the legs
# whose destination is a chat on another server, behind a consent unit.
def _chat_destination(channel: Optional[str], *, binding_agent: str, executing_agent: str,
                      chat_id: str, thread: Optional[str], execution_id: Optional[str],
                      quiet: bool = False) -> Optional[_Sender]:
    if channel == "slack":
        return _slack_destination(binding_agent=binding_agent, executing_agent=executing_agent,
                                  chat_id=chat_id, thread=thread, execution_id=execution_id,
                                  quiet=quiet)
    if channel == "telegram":
        return _telegram_destination(binding_agent=binding_agent, chat_id=chat_id,
                                     thread=thread, execution_id=execution_id, quiet=quiet)
    return None


NOTICE_CHANNELS = frozenset({"slack", "telegram"})


def chat_reachable(channel: Optional[str], *, binding_agent: str, chat_id: Optional[str]) -> bool:
    """Whether a post into this Slack/Telegram chat would be sent now, by the
    exact consent, destination and token checks a completion report makes
    (trinity#4977). Sends nothing. False on any error. Never raises."""
    if channel not in NOTICE_CHANNELS or not chat_id or not binding_agent:
        return False
    try:
        return _chat_destination(channel, binding_agent=binding_agent,
                                 executing_agent=binding_agent, chat_id=chat_id, thread=None,
                                 execution_id=None, quiet=True) is not None
    except Exception:  # noqa: BLE001 — unreadable reads as "not reachable"
        logger.warning("[#4977] reachability of %s chat %s unreadable", channel, chat_id,
                       exc_info=True)
        return False


async def post_to_chat(channel: Optional[str], *, binding_agent: str, executing_agent: str,
                       chat_id: Optional[str], thread: Optional[str], text: str,
                       execution_id: Optional[str] = None) -> bool:
    """Post ``text`` into a Slack/Telegram chat, through the same consent,
    destination and token checks (read again now) and the same sender a
    completion report uses (trinity#4977). The caller keeps it once. Returns
    whether it was delivered. Never raises."""
    if channel not in NOTICE_CHANNELS or not chat_id or not binding_agent:
        return False
    try:
        # The consent and token reads, off the loop (#4674).
        send = await asyncio.to_thread(
            _chat_destination, channel, binding_agent=binding_agent,
            executing_agent=executing_agent, chat_id=chat_id, thread=thread,
            execution_id=execution_id)
        return bool(send and await send(text))
    except Exception:  # noqa: BLE001 — a notice never fails what it reports
        logger.warning("[#4977] post into %s chat %s failed", channel, chat_id, exc_info=True)
        return False


def completion_text(status: str, summary_or_error: Optional[str]) -> str:
    """What a completion report posts into a Slack/Telegram chat for a run
    whose binding agent is the one that ran it."""
    return _summarize(status, summary_or_error)


async def report_completion(
    *,
    execution_id: str,
    agent_name: str,
    status: str,
    summary_or_error: Optional[str],
) -> bool:
    """Post the terminal back to its originating channel/thread. Returns True if a
    message was delivered. Never raises — a reporting failure must not disturb the
    execution that already completed.

    The destination + trigger + binding agent are read from the execution row
    itself, so every terminal chokepoint stays a one-liner and can't drift out
    of sync with what was actually persisted.
    """
    try:
        from database import db

        row = db.get_execution(execution_id) if execution_id else None
        if row is None:
            return False
        source_channel = getattr(row, "source_channel", None)
        source_channel_chat_id = getattr(row, "source_channel_chat_id", None)
        source_channel_thread = getattr(row, "source_channel_thread", None)
        triggered_by = getattr(row, "triggered_by", None)

        # ent#1391: a schedule that mails its runs to the person who asked.
        # Independent of any channel context, so it runs first; it never raises.
        # It applies this module's own redaction (`_sanitized_detail`,
        # `person_safe_failure`) before anything leaves the instance.
        if getattr(row, "schedule_id", None):
            from services import schedule_result_email
            await schedule_result_email.deliver(execution_id=execution_id, status=status)

        if not source_channel or not source_channel_chat_id:
            return False                      # nothing to report back to
        resolver = _CHANNEL_RESOLVERS.get(source_channel)
        if resolver is None:
            return False                      # channel without a delivery leg
        if (triggered_by or "") in INLINE_CHANNEL_TRIGGERS and not _is_approved_gate_run(execution_id):
            return False                      # the adapter already replied — no double-post

        # ent#265 D1: deliver through the bot the user actually addressed.
        # NULL column (direct/legacy rows) falls back to the executing agent —
        # byte-identical pre-#265 behavior.
        executing_agent = getattr(row, "agent_name", None) or agent_name
        binding_agent = getattr(row, "source_channel_agent", None) or executing_agent

        deliver = resolver(
            binding_agent=binding_agent,
            executing_agent=executing_agent,
            chat_id=source_channel_chat_id,
            thread=source_channel_thread,
            status=status,
            summary_or_error=summary_or_error,
            execution_id=execution_id,
            # ent#457 review: WHICH client the context belongs to. Passed to
            # every resolver rather than to the portal one alone — a per-channel
            # call shape is how a resolver ends up silently not receiving a
            # field that was added for it. The channel legs ignore it: their
            # destination is a chat id on someone else's server, not a
            # per-person thread this platform owns.
            context_client=getattr(row, "source_channel_client", None),
            # trinity#3688: a gated request's ending notice gets its own header.
            triggered_by=triggered_by,
        )
        if deliver is None:
            return False        # consent / destination / token suppressed (logged)

        from services.idempotency_service import EffectInProgressError, effect_guard

        # At-most-once per (execution, destination) — a re-delivered or retried
        # terminal must not post the same completion twice (#1084). Identity is
        # the resolved destination only, never the generated body.
        try:
            async with effect_guard(
                "channel_completion_report",
                {
                    "channel": source_channel,
                    "chat_id": source_channel_chat_id,
                    "thread": source_channel_thread or "",
                },
                execution_id=execution_id,
                # D9 pin: ALWAYS the EXECUTING agent (row.agent_name) — NEVER
                # binding_agent. resolve_and_validate_execution fail-opens
                # (returns None → dedup silently DISABLED) on an agent/row
                # mismatch, which would disarm AC#4 for exactly the delegated
                # rows this feature exists for.
                agent_name=executing_agent,
            ) as guard:
                if guard.replay:
                    return False              # already reported — do NOT re-post
                if not await deliver():
                    # D4: failed send claims completed (empty snapshot) — the
                    # at-most-once bias; never blind-retry an ambiguous send.
                    return False
                guard.snapshot = {"reported": True, "channel": source_channel_chat_id}
        except EffectInProgressError:
            # A concurrent attempt holds the claim — never post a second copy.
            return False

        logger.info("[ent#224] reported %s terminal of %s back to %s:%s",
                    status, execution_id, source_channel, source_channel_chat_id)
        return True
    except Exception as e:  # noqa: BLE001 — never disturb a completed execution
        logger.warning("[ent#224] completion report raised for %s: %s", execution_id, e)
        return False


def _is_approved_gate_run(execution_id: str) -> bool:
    """trinity-enterprise#751: an approved gated request keeps its requester's
    trigger (`public`, a channel) but runs long after that turn answered, so
    nothing replied inline — its result is reported like any background
    completion. An unreadable record reads as "inline": the failure direction is
    a missing report, never a second post. A `self_approved` record
    (trinity-enterprise#752) names a run that answered INLINE — it is not an
    approved background run, and reporting it would post the reply twice."""
    try:
        from database import db
        from db.skill_gate_requests import APPROVED_RUN_STATES
        record = db.get_gate_request_by_dispatched_execution(execution_id)
        # trinity#3520: the terminal fan-out runs BEFORE this report at every
        # terminal site, so a finished run's record already reads `succeeded`
        # / `failed` here — still an approved background run.
        return bool(record) and record.get("state") in APPROVED_RUN_STATES
    except Exception:  # noqa: BLE001
        logger.warning("[ent#751] gate-record read failed for %s; not reporting", execution_id)
        return False


async def deliver_to_workspace_chat(
    *,
    agent_name: str,
    chat_id: str,
    client_email: str,
    status: str,
    summary_or_error: Optional[str],
    execution_id: str,
    body: Optional[str] = None,
) -> bool:
    """Post a run's ending into a Workspace chat the run itself was never
    stamped with (trinity-enterprise#1437: an approval's run carries no channel
    stamp, which would rate it as a shared person). The caller names the chat;
    this checks it is that (agent, person)'s own chat, then writes through the
    portal leg above — the same recipient check, body, marker, in-flight wait
    and session touch. The caller keeps it once (no `effect_guard` here: there
    is no stamped row to key it on). Never raises."""
    from client_portal import db as portal_db

    try:
        session = await asyncio.to_thread(portal_db.get_portal_session, chat_id, agent_name,
                                          client_email)
        if not session:
            return False
        deliver = _resolve_portal(
            binding_agent=agent_name, executing_agent=agent_name, chat_id=chat_id,
            context_client=client_email, thread=None, status=status,
            summary_or_error=summary_or_error, execution_id=execution_id, body=body)
        return bool(deliver and await deliver())
    except Exception:  # noqa: BLE001 — a report never fails the run it reports
        logger.warning("[ent#1437] workspace delivery to %s failed", chat_id, exc_info=True)
        return False


def spawn_completion_report(**kwargs) -> None:
    """Fire-and-forget wrapper mirroring ``spawn_task_terminal_event`` (#1578).

    Keeps a strong reference to the task (the #1083 GC footgun) and is a no-op
    when there is no running loop.
    """
    import asyncio

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(report_completion(**kwargs))
    _inflight.add(task)
    task.add_done_callback(_inflight.discard)


_inflight: set = set()
