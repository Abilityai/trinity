"""Answering an agent's approval from a verified private chat
(abilityai/trinity-enterprise#1631).

Two platform commands, handled before any agent turn: `/approvals` lists the
approvals the sender can decide, each with a code, and `/answer <code>
<number> [note]` records the decision. The agent never sees either, and what a
person writes to the agent in words is never an answer.

Who decides is the rule every other door uses, asked again at answer time: the
chat link proved the address less than 30 days ago
(`message_router.matched_account_detail`), the ask was put to that person and
they hold the deciding seat now (`role_addressing.decides_detail`). Without a
seat provider nobody decides here. Only an agent's own approvals: a gate, a
question or a credential ask is answered in the Workspace.

The code is an HMAC with the platform's own signing secret (`config.SECRET_KEY`,
which only the backend holds) over the chat, the sender, the ask and its exact
text. Nothing is stored: a code stops matching when the text changes, and it is
worthless to any other sender. An ask that cannot be shown whole and exactly gets
no code.

The write is `ask_service.answer`, the one sink, with the stored address compared
in the same UPDATE.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import re
from types import SimpleNamespace
from typing import Any, List, Mapping, NamedTuple, Optional, Tuple

import anyio

import config
from database import db
from services import approver_run_service, ask_service, rate_limiter, role_addressing, turn_tier_service
from utils.helpers import iso_cutoff

logger = logging.getLogger(__name__)

LIST_WORDS = frozenset({"approvals", "approval"})
ANSWER_WORDS = frozenset({"answer", "answers"})

COMMAND_LIMIT = 20
COMMAND_WINDOW_SECONDS = 600
CARDS_SHOWN = 5
ROWS_READ = 200
# One card is one message, never cut: Telegram's limit, in UTF-16 units.
CARD_MAX_UNITS = 4096
# How long an ended ask still answers "already answered" instead of "no match".
ENDED_HOURS = 24
_CODE_CHARS = 8
_CODE_LABEL = "trinity:channel-approval:v1"

VERIFY = "Verify first: <code>/login your@email.com</code>"
VERIFY_AGAIN = "Please verify again: <code>/login your@email.com</code>"
NOTHING = "Nothing waits here that you can answer."
NO_MATCH = ("That code does not match an approval waiting for you. "
            "Send /approvals to see what waits.")
COULD_NOT_CHECK = "I could not check that right now. Try again."
UNCONFIRMED = "I could not confirm that. Send /approvals to see whether it still waits."
AS_TEXT = "Send this command as a text message, without a file."
MORE_THAN_READ = "More may wait than I can list here: see the Workspace."
PRIVATE_ONLY = "Approvals work only in a private chat with me."
OWN_WORDS_ONLY = "Send this command yourself: a forwarded message is not an answer."
IN_WORKSPACE = "Open this one in the Workspace."
PICK_A_NUMBER = "Pick a number from the card."
NO_LONGER = "This one no longer waits for you."
USAGE = ("Send the code and the number from the card: <code>/answer CODE 1</code>. "
         "You can add a note after the number. /approvals shows what waits.")
NOTE_TOO_LONG = f"The note is too long: at most {approver_run_service.NOTE_MAX_CHARS} characters."

_FORWARD_KEYS = ("forward_origin", "forward_from", "forward_from_chat", "forward_sender_name",
                 "forward_date", "via_bot")
# Letters that read as the platform's bold labels (Mathematical Alphanumeric Symbols).
_BOLD_LOOKALIKE = re.compile("[\U0001D400-\U0001D7FF]")
_WAITING_KINDS = ("approval", "question", "credential")

_receipts: set = set()


class _Person(NamedTuple):
    id: int
    email: str
    role: Optional[str]


class _Reply(Exception):
    """The sentence that ends this command; nothing was written."""


# --- the door -----------------------------------------------------------------


async def handle(adapter, message, word: str, rest: str) -> List[str]:
    """The replies to one command, in order. Always at least one: a command
    this door owns never falls through to the agent."""
    try:
        return await _handle(adapter, message, word, rest)
    except _Reply as e:
        return [str(e)]
    except Exception as e:  # noqa: BLE001 - refused, and never as "nothing waits"
        # The type only: a message could carry an address or the code.
        logger.warning("[channel_approval] a command was refused on %s: %s",
                       message.metadata.get("agent_name"), type(e).__name__)
        return [COULD_NOT_CHECK]


async def _handle(adapter, message, word: str, rest: str) -> List[str]:
    meta = message.metadata
    # First, before anything is read: a wrong code costs as much as a good one.
    key = f"channel_approval:{adapter.channel_type}:{meta.get('bot_id')}:{message.sender_id}"
    limit = await anyio.to_thread.run_sync(
        rate_limiter.check, key, COMMAND_LIMIT, COMMAND_WINDOW_SECONDS)
    if not limit.allowed:
        minutes = max(1, -(-limit.retry_after // 60))
        raise _Reply(f"Too many commands. Try again in {minutes} minute{'s' if minutes != 1 else ''}.")
    if meta.get("chat_type") != "private" or str(message.channel_id) != str(message.sender_id):
        raise _Reply(PRIVATE_ONLY)
    raw = meta.get("raw_message") or {}
    if any(raw.get(k) for k in _FORWARD_KEYS):
        raise _Reply(OWN_WORDS_ONLY)
    verified = await adapter.resolve_verified_email(message)
    if not verified:
        raise _Reply(VERIFY)
    chat = f"{adapter.channel_type}:{meta.get('bot_id')}:{message.sender_id}"
    if word in LIST_WORDS:
        return await anyio.to_thread.run_sync(_list, adapter, message, verified, chat)
    text, receipt = await anyio.to_thread.run_sync(_answer, adapter, message, verified, chat, rest)
    task = asyncio.create_task(_send_receipt(*receipt))
    _receipts.add(task)
    task.add_done_callback(_receipts.discard)
    return [text]


def _person(adapter, message, verified: str) -> _Person:
    from adapters.message_router import matched_account_detail

    account, reason = matched_account_detail(
        adapter, message, message.metadata["agent_name"], False, verified)
    if reason == turn_tier_service.STALE_LINK:
        raise _Reply(VERIFY_AGAIN)
    user = db.get_user_by_id(account) if account is not None else None
    if not user or user.get("suspended_at"):
        raise _Reply(NOTHING)
    return _Person(account, str(user["email"]).strip().lower(), user.get("role"))


# --- what waits -----------------------------------------------------------------


def _agents_approval(row: Mapping[str, Any]) -> bool:
    return row.get("type") == "approval" and row.get("raised_by") == "agent"


def _decides(row: Mapping[str, Any], person: _Person) -> bool:
    answer = role_addressing.decides_detail(
        row["agent_name"], ask_service.deciding_role_of(row), person.email, row.get("resolved_to"))
    if answer is None:
        raise _Reply(COULD_NOT_CHECK)
    return answer


def _list(adapter, message, verified: str, chat: str) -> List[str]:
    person = _person(adapter, message, verified)
    rows = db.list_operator_queue_items(
        agent_name=message.metadata["agent_name"], status="pending", types=_WAITING_KINDS,
        addressed_to_email=person.email, limit=ROWS_READ)
    waiting = [r for r in rows if not ask_service._past_deadline(r)]
    mine = [r for r in waiting if _agents_approval(r) and _decides(r, person)]
    mine.sort(key=lambda r: (r["created_at"], r["id"]))
    out = [_card(r, chat, person) for r in mine[:CARDS_SHOWN]]
    more, elsewhere = len(mine) - len(out), len(waiting) - len(mine)
    tail = []
    if more:
        tail.append(f"{more} more after these. Answer these first, then send /approvals again.")
    if elsewhere:
        tail.append(f"{elsewhere} {'waits' if elsewhere == 1 else 'wait'} for you in the Workspace.")
    if len(rows) >= ROWS_READ:
        tail.append(MORE_THAN_READ)
    if tail:
        out.append(" ".join(tail))
    return out or [NOTHING]


# --- the card ---------------------------------------------------------------------


def _shown(row: Mapping[str, Any]) -> Optional[Tuple[str, str, Mapping[str, Any], List[str]]]:
    """`(title, question, proposal, options)` when a message can show every one
    of them exactly as stored and it can be answered here, else None."""
    from services.operator_queue_service import REFUSE_RESPONSE_STATES

    if row.get("sync_state") in REFUSE_RESPONSE_STATES:
        return None
    title, question = row.get("title") or "", row.get("question") or ""
    proposal, options = row.get("proposal"), row.get("options")
    if not isinstance(options, list) or not options or options != approver_run_service._options(row):
        return None
    if not all(approver_run_service.plain_option(o) for o in options):
        return None
    if any(not approver_run_service.printable(t) or "\n\n\n" in t for t in (title, question)):
        return None
    if proposal is not None and not approver_run_service.plain_proposal(proposal):
        return None
    said = [title, question, *options, *(proposal or {}), *(proposal or {}).values()]
    if any(_BOLD_LOOKALIKE.search(t) for t in said):
        return None
    return title, question, proposal or {}, options


def _code(row: Mapping[str, Any], chat: str) -> str:
    said = json.dumps([_CODE_LABEL, chat, row["id"], row.get("title"), row.get("question"),
                       row.get("proposal"), row.get("options")])  # ASCII: a stored lone surrogate must not raise
    digest = hmac.new(config.SECRET_KEY.encode(), said.encode(), hashlib.sha256).digest()
    return base64.b32encode(digest).decode()[:_CODE_CHARS]


def _esc(text: Any) -> str:
    return html.escape(str(text), quote=False)


def _quote(text: str) -> str:
    return f"<blockquote>{_esc(text)}</blockquote>"


def _card(row: Mapping[str, Any], chat: str, person: _Person) -> str:
    """One approval as one message. The bold labels are the platform's. The
    agent's words are escaped and stand in a quote of their own, each part of the
    proposed action under a numbered label, so a line break in one part cannot
    pass for another part or for a label."""
    head = f"<b>Approval asked by</b> {_esc(row['agent_name'])}"
    shown = _shown(row)
    if shown is not None:
        title, question, proposal, options = shown
        lines = [head, f"<b>Title</b>\n{_quote(title)}", f"<b>Question</b>\n{_quote(question)}"]
        if proposal:
            lines += [f"<b>Proposed action, {n} of {len(proposal)}</b>\n" + _quote(f"{k}: {v}")
                      for n, (k, v) in enumerate(proposal.items(), 1)]
        else:
            lines.append("<b>Proposed action</b>\nnone given")
        lines.append("<b>Options</b>\n" + "\n".join(
            f"{n}. {_esc(o)}" for n, o in enumerate(options, 1)))
        lines.append(f"<b>Answer before</b> {_deadline(row)}")
        notice = _notice(row, person)
        if notice:
            lines.append(_esc(notice))
        lines.append(f"<b>To decide, send</b>\n<code>/answer {_code(row, chat)} 1</code>\n"
                     "with the number of your option.")
        text = "\n\n".join(lines)
        if len(text.encode("utf-16-le")) // 2 <= CARD_MAX_UNITS:
            return text
    return f"{head}\n\nIt cannot be shown here exactly as it was written. {IN_WORKSPACE}"


def _deadline(row: Mapping[str, Any]) -> str:
    value = row.get("expires_at")
    if not value:
        return "no deadline"
    moment = turn_tier_service._as_utc(value)
    return f"{moment:%Y-%m-%d %H:%M} UTC" if moment else "no deadline"


def _notice(row: Mapping[str, Any], person: _Person, option: Optional[str] = None) -> Optional[str]:
    """What a yes will do, the same facts the other cards state
    (`approver_run_service.card_notice`)."""
    run = approver_run_service.card_notice(row, viewer_id=person.id, viewer_email=person.email)
    if not run:
        return None
    code = run.get("code")
    if code == approver_run_service.APPROVER:
        if option is None:
            return (f"Choosing “{run.get('option')}” runs the proposed action once, in a new turn "
                    "recorded as yours. The result is not posted in this chat.")
        if option != run.get("option"):
            return None
        return ("The proposed action now runs once, in a new turn recorded as yours. "
                "The result is not posted in this chat.")
    if code == approver_run_service.NO_WAKE:
        return ("This agent is not woken by answers, so your answer will not run the action now. "
                "The agent reads it on its next run.")
    if code == approver_run_service.LIMITED:
        return ("Your answer goes back to the agent. It will not run the proposed action with "
                "owner-level access.")
    return None


# --- the answer ---------------------------------------------------------------------


def _parse(rest: str) -> Tuple[str, str, Optional[str]]:
    parts = rest.split(None, 2)
    if len(parts) < 2:
        raise _Reply(USAGE)
    note = parts[2].strip() if len(parts) == 3 else ""
    if len(note) > approver_run_service.NOTE_MAX_CHARS:
        raise _Reply(NOTE_TOO_LONG)
    return parts[0].upper(), parts[1], note or None


def _ended(row: Mapping[str, Any]) -> str:
    """How an ask this person was asked ended, in one sentence."""
    if row.get("status") == "pending" or row.get("disposition") == "expired" \
            or row.get("status") == "expired":
        return "This one expired before you answered."
    kind = ask_service.agent_ending_kind(row)
    if kind == ask_service.REPLACED:
        return "The agent replaced this one. Send /approvals to see what waits."
    if kind == ask_service.WITHDRAWN:
        return "The agent withdrew this one."
    if row.get("response") is not None:
        return "This one was already answered."
    return "This one was closed before you answered."


def _recorded(item_id: str, person: _Person, option: str) -> bool:
    """Did this answer land although the sink raised? Unreadable is no."""
    try:
        now = db.get_operator_queue_item(item_id) or {}
    except Exception:  # noqa: BLE001 - the caller says it could not confirm
        return False
    return now.get("response") == option and str(now.get("responded_by_id")) == str(person.id)


def _answer(adapter, message, verified: str, chat: str, rest: str) -> Tuple[str, Tuple[str, str, str]]:
    code, number, note = _parse(rest)
    person = _person(adapter, message, verified)
    rows = db.list_operator_queue_items(
        agent_name=message.metadata["agent_name"], types=("approval",),
        addressed_to_email=person.email, hide_ended_before=iso_cutoff(hours=ENDED_HOURS), limit=ROWS_READ)
    row = next((r for r in rows if _agents_approval(r)
                and hmac.compare_digest(_code(r, chat).encode(), code.encode())), None)
    if row is None:
        raise _Reply(NO_MATCH)
    if row["status"] != "pending" or ask_service._past_deadline(row):
        raise _Reply(_ended(row))
    if not _decides(row, person):
        raise _Reply(NOTHING)
    shown = _shown(row)
    if shown is None:
        raise _Reply(IN_WORKSPACE)
    options = shown[3]
    if not re.fullmatch(r"[0-9]{1,3}", number) or not 1 <= int(number) <= len(options):
        raise _Reply(PICK_A_NUMBER)
    option = options[int(number) - 1]
    notice = _notice(row, person, option)
    actor = ask_service.Actor(
        email=person.email, via=f"channel:{adapter.channel_type}",
        user=SimpleNamespace(id=person.id, email=person.email, role=person.role))
    try:
        ask_service.answer(row, response=option, response_text=note, actor=actor,
                           responded_by_id=str(person.id), compare_address=True)
    except ask_service.AskConflict as e:
        raise _Reply(NO_LONGER if e.code == "readdressed" else _ended(e.item))
    except ask_service.AskNotAddressee:
        raise _Reply(NO_LONGER)
    except ask_service.AskNotFound:
        raise _Reply(NO_MATCH)
    except Exception as e:  # noqa: BLE001 - the write may have landed: look before answering
        logger.warning("[channel_approval] the sink failed on %s: %s", row["id"], type(e).__name__)
        if not _recorded(row["id"], person, option):
            raise _Reply(UNCONFIRMED)
        notice = None
    text = (f"Recorded: <b>{_esc(option)}</b>, on {_esc(row['title'])}, "
            f"as {_esc(person.email)}.")
    if notice:
        text += f"\n\n{_esc(notice)}"
    return text, (person.email, " ".join(row["title"].split()), option)


async def _send_receipt(email: str, title: str, option: str) -> None:
    """Tell the person by the platform's own mail, never through the bot, that
    an answer was recorded in their name. After the write: a failed send is
    logged and undoes nothing."""
    from services.email_service import EmailService

    try:
        sent = await EmailService().send_email(
            email, "An approval was answered in your name",
            f"Your answer from Telegram was recorded.\n\nApproval: {title}\nAnswer: {option}\n\n"
            "If this was not you, tell the agent's owner now.")
    except Exception as e:  # noqa: BLE001
        sent = False
        logger.warning("[channel_approval] receipt failed: %s", type(e).__name__)
    if not sent:
        logger.warning("[channel_approval] the receipt of a recorded answer was not sent")
