"""An approval that runs as the approver's own turn (trinity-enterprise#1437).

The answer wake continues the turn that raised the ask and is rated as that turn
(trinity-enterprise#1225). That is right for every answer but one. When the
agent's owner or an admin approves an action the agent proposed in a turn that
cannot run it — a shared person's turn, a run of their schedule, a visitor's on
an agent whose visitor shell is off — the wake has no shell, and the approval
does nothing. That answer dispatches a different turn: the proposed action, once,
recorded as the approver's own (`source_user_id`, trigger `approved_action`) and
rated by `turn_tier_service._person_tier` like any turn the approver starts: the
owner's turn, or a seated decider's `(owner, seat, them)`, with commands and the
owner-only routes closed (trinity-enterprise#1675). It
is not a continuation: continuation rows keep standing as the turn they continue,
and a shared person answering still lifts nothing.

The rule (`decide`; the card and the receipt ask the same questions):

  * the ask is the agent's own approval (`raised_by == "agent"`, `channel ==
    "mcp"`), not raised in a room — a room keeps its own path (ent#1135);
  * it carries a PLAIN Proposed action (`plain_proposal`): text values the card
    shows verbatim, so the run is told exactly what the approver read;
  * the answer is its FIRST option, which is plain and does not read as a
    refusal (`lifting_option`). "Something else" and every other option wake as
    before;
  * the answer was not sent to a diverged card (`divergence_acknowledged_at`);
  * the answerer was recorded by account (`responded_by_id`) and may decide it
    now (`approver_for`): the agent's owner or an admin, active
    (`turn_tier_service.owner_tier_person`), or — trinity-enterprise#1675 — the
    person who fills the deciding role the ask names (primary, approver or a
    canon role), to whom the card was put, with seat reach on the agent
    (`turn_tier_service.seated_tier_person`, `role_addressing.decides`). An
    email alone is never proof: a Workspace session a delegate key minted
    carries any address the agent is shared with;
  * the turn that raised it is readable on this agent, and the wake as it would
    run for THIS answerer could not run the action (`_wake_does_it`). Their own
    ask continues their own turn, at every door. A seated decider's answer to
    anybody else's ask wakes nobody's turn; so does any answer from the
    Workspace discussion chat to another person's ask; a continuation rates as
    its origin;
  * the answer is at most `MAX_AGE` old (a stored approval: the agent was stopped
    when it was given). An older one lapses, and the person who asked is told.

Bounded by what was approved: the run is told the proposal's rows, the chosen
option and the approver's note (`frame`). Not the title or the question: the card
renders those as markdown, so their raw text is not what the approver read.

Once: the run's execution id is `ar-<ask id>` (`run_id_for`), so the primary key
refuses a second run of one approval across workers, restarts and the expiry of
the idempotency claim. It is never retried.

Its reply is posted afterwards, as text (`report_on_terminal`, from the terminal
fan-out): to the requester's own Workspace thread or web Chat tab thread, and
to the approver's discussion chat when they answered there. The run itself carries no channel
stamp, which would rate it as a shared person, and no requester email.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Tuple

from config import PORTAL_SOURCE_CHANNEL
from services import turn_tier_service as T
from services.operator_queue_choices import OPTIONS_DROPPED_MARKER, SOMETHING_ELSE
from utils import request_memo

logger = logging.getLogger(__name__)

TRIGGER = "approved_action"
RUN_ID_PREFIX = "ar-"
MAX_AGE = timedelta(hours=24)
NOTE_MAX_CHARS = 4000

# The receipt's `approval_run` and the card's `approval_run.code`.
APPROVER = "approver"   # a person who may decide it choosing the first option runs it
LIMITED = "limited"     # no answer runs it with that access
NO_WAKE = "no_wake"     # the agent is not woken by answers at all

# The card's `approval_run.reach` (trinity-enterprise#1675): whose access a yes
# of THIS viewer runs with — the owner's or an admin's, a seated decider's, or
# none (they fill the role the card names, without seat reach).
OWNER_REACH = "owner"
SEAT_REACH = "seat"
NO_REACH = "none"

# Why answers to an ask can never run with owner-level access.
NOT_AN_APPROVAL = "not_an_approval"
ROOM = "room"
NO_PROPOSAL = "no_proposal"
PROPOSAL_NOT_PLAIN = "proposal_not_plain"
FIRST_OPTION_REFUSES = "first_option_refuses"
OPTION_NOT_PLAIN = "option_not_plain"
# An answer that would have lifted, given too long before it could run.
TOO_OLD = "too_old"
# Nobody who may answer it has the access (trinity-enterprise#1675): the
# receipt's reason, and the card's for a decider without seat reach.
ANSWERER_WITHOUT_ACCESS = "answerer_without_access"
# Why an answer did not run as its answerer's turn, beside the others above
# (the wake's audit row, `lift_refused`).
NOT_A_DECIDER = "not_a_decider"
DECIDER_WITHOUT_REACH = "decider_without_reach"

LAPSED_BODY = ("**Not carried out**\n\nThe approval lapsed: the agent could not run it within "
               "a day of it being given. Ask again if it is still needed.")

_TERMINAL = frozenset({"success", "failed", "cancelled", "skipped"})
# A key the browser would reorder (`Object.entries` lists integer-like keys
# first): the card's row order would no longer be the frame's.
_NUMBER_LIKE = re.compile(r"0|[1-9][0-9]*")
# What inline markdown can hide in an option label: a tag or a comment, a link
# target, an entity (a zero-width character, a different glyph).
_ENTITY = re.compile(r"&(?:#[0-9]+|#x[0-9a-f]+|[a-z][a-z0-9]*);", re.IGNORECASE)
# What inline markdown restyles in an option chip: emphasis, strikethrough
# (`~~Approve~~ Decline` reads as "Decline"), code, an escape.
_MARKDOWN = frozenset("*_~`\\")
# Unicode Default_Ignorable_Code_Point (DerivedCoreProperties.txt): drawn as
# nothing. Those outside category C — a variation selector, a Hangul filler, the
# grapheme joiner — would pass the category test below and reach the run unseen.
_IGNORABLE = (
    (0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160),
    (0x17B4, 0x17B5), (0x180B, 0x180F), (0x200B, 0x200F), (0x202A, 0x202E),
    (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
    (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A),
    (0xE0000, 0xE0FFF),
)
_REFUSAL = re.compile(
    r"(?:no|nope|not|never|none|nothing|neither|nor|don'?t|do not|do nothing|"
    r"decline[ds]?|deny|denied|disallow(?:ed)?|forbid|veto|reject(?:ed)?|"
    r"refuse[ds]?|cancel(?:l?ed)?|skip|stop|halt|abort|dismiss|ignore|"
    r"hold(?: off| on)?|wait|later|leave it|postpone[ds]?|defer(?:red)?|pause)\b",
    re.IGNORECASE,
)
# An ask raised in a run the owner set up and no person started, by its trigger
# (trinity-enterprise#1675, G3): never "a visitor". Anything else of that kind
# is the agent's own run.
_OWN_RUN_SOURCES = {
    "reminder": "a reminder", "loop": "a loop", "event": "an event", "webhook": "a webhook",
    "system": "the platform",
}
OWN_RUN_LABEL = "the agent's own run"
_VISITOR_SOURCES = {
    "slack": "a Slack conversation", "telegram": "a Telegram chat", "whatsapp": "a WhatsApp chat",
    "public": "a public-link visitor", "paid": "a paid caller", "voice": "a voice caller",
    "voip": "a phone caller",
}


def run_id_for(item_id: str) -> str:
    """The execution id of an approval's run: one per ask, by construction."""
    return f"{RUN_ID_PREFIX}{item_id}"


# --- what the card shows verbatim -------------------------------------------


def _printable(text: str, *, lines: bool) -> bool:
    for ch in text:
        if lines and ch in "\n\t":
            continue
        category = unicodedata.category(ch)
        if category[0] == "C" or category in ("Zl", "Zp") or _ignorable(ch):
            return False
    return True


def _ignorable(ch: str) -> bool:
    code = ord(ch)
    return any(low <= code <= high for low, high in _IGNORABLE)


def printable(text: str) -> bool:
    """No invisible or control character but newlines and tabs: what the card
    shows is all of what the run is sent."""
    return _printable(text, lines=True)


def plain_proposal(proposal: Any) -> bool:
    """A Proposed action the card shows exactly as the run receives it: an
    object whose every value is text, with no invisible characters, no run of
    blank lines that pushes a row out of view, and no key the browser would
    reorder. Anything else does not lift (the card says so)."""
    if not isinstance(proposal, Mapping) or not proposal:
        return False
    for key, value in proposal.items():
        if (not isinstance(key, str) or not key.strip() or _NUMBER_LIKE.fullmatch(key)
                or not _printable(key, lines=False)):
            return False
        if not isinstance(value, str) or not _printable(value, lines=True) or "\n\n\n" in value:
            return False
    return True


def reads_as_refusal(option: str) -> bool:
    text = unicodedata.normalize("NFKC", option).replace("’", "'")
    return bool(_REFUSAL.match(text.strip().lstrip("*_~`\"'([ ").strip()))


def plain_option(option: str) -> bool:
    """The chip shows it as typed: no tag, link, entity or markdown styling."""
    return (bool(option.strip()) and _printable(option, lines=False)
            and "<" not in option and "[" not in option and not _ENTITY.search(option)
            and not _MARKDOWN.intersection(option))


def _parsed(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _context(row: Mapping[str, Any]) -> Dict[str, Any]:
    ctx = _parsed(row.get("context"))
    return dict(ctx) if isinstance(ctx, dict) else {}


def _proposal(row: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    proposal = _parsed(row.get("proposal"))
    return proposal if isinstance(proposal, Mapping) else None


def _options(row: Mapping[str, Any]) -> List[str]:
    options = _parsed(row.get("options"))
    if not isinstance(options, list):
        return []
    return [o for o in options if isinstance(o, str) and o not in (SOMETHING_ELSE, OPTIONS_DROPPED_MARKER)]


def lifting_option(row: Mapping[str, Any]) -> Optional[str]:
    """The one answer that can run the proposal: the first option."""
    options = _options(row)
    return options[0] if options else None


def _agents_ask(row: Mapping[str, Any]) -> bool:
    return row.get("raised_by") == "agent" and row.get("channel") == "mcp"


def _ask_reason(row: Mapping[str, Any]) -> Optional[str]:
    """Why no answer to this ask can run with owner-level access, or None."""
    from services.operator_queue_service import _WORKSPACE_ROOM_KEY

    if row.get("type") != "approval":
        return NOT_AN_APPROVAL
    if _context(row).get(_WORKSPACE_ROOM_KEY):
        return ROOM
    proposal = _proposal(row)
    if not proposal:
        return NO_PROPOSAL
    if not plain_proposal(proposal):
        return PROPOSAL_NOT_PLAIN
    option = lifting_option(row)
    if option is None or not plain_option(option):
        return OPTION_NOT_PLAIN
    if reads_as_refusal(option):
        return FIRST_OPTION_REFUSES
    return None


def may_lift(row: Mapping[str, Any]) -> bool:
    """The half of `decide` that reads nothing: an answered agent's approval
    with a plain proposal, answered with its first option. False means the
    answer can never run as the approver's turn."""
    return (_agents_ask(row) and _ask_reason(row) is None
            and row.get("response") == lifting_option(row))


# --- the turn that raised it -------------------------------------------------


def _origin(db, row: Mapping[str, Any]):
    """The turn that raised the ask, as the platform recorded it, on this agent;
    None when there is none or it cannot be read."""
    from services.operator_queue_service import _CONTINUES_TURN_KEY

    link = _context(row).get(_CONTINUES_TURN_KEY)
    if not isinstance(link, str) or not link or link == T.NO_SINGLE_ORIGIN:
        return None
    origin = db.get_execution(link)
    if origin is None or getattr(origin, "agent_name", None) != row.get("agent_name"):
        return None
    return origin


@dataclass(frozen=True)
class Approver:
    """Whose approval may run as their own turn: `person`, an account id, and
    `fenced` — a seated decider (trinity-enterprise#1675), whose turn has
    commands and never the owner-only routes — or the owner or an admin."""
    person: int
    fenced: bool = False

    @property
    def reach(self) -> str:
        return SEAT_REACH if self.fenced else OWNER_REACH


def _put_to(row: Mapping[str, Any]) -> List[str]:
    from services import ask_service

    return ask_service._resolved_people(row)


def _email_of(db, person: int) -> Optional[str]:
    user = db.get_user_by_id(person)
    return (user or {}).get("email")


def approver_for(db, row: Mapping[str, Any], user_id) -> Optional[Approver]:
    """Who may run this ask's proposal by approving it, read now: the agent's
    owner or an admin (`owner_tier_person`), else the person seated with
    reach (`seated_tier_person`) who decides what the card names
    (`role_addressing.decides`: it was put to them, they fill that role now,
    they can open the agent). The email compared is the one on that account's
    own row, never the one on the ask. None for anyone else."""
    from services import role_addressing

    agent = row.get("agent_name")
    person = T.owner_tier_person(db, agent, user_id)
    if person is not None:
        return Approver(person)
    person = T.seated_tier_person(db, agent, user_id)
    if person is None:
        return None
    if role_addressing.decides(agent, row.get("to_role"), _email_of(db, person), _put_to(row)):
        return Approver(person, fenced=True)
    return None


def decider_without_reach(db, row: Mapping[str, Any], user_id) -> bool:
    """Would this person decide what the card names, but the owner turned
    seat reach off (`turn_tier_service.seat_reach_off`: an explicit off, never
    an unreadable setting or a hub member's own rule), so their yes will not
    run it (trinity-enterprise#1675, G8)? Asked only after `approver_for` said
    no. Never raises."""
    from services import role_addressing

    person = T._int_or_none(user_id)
    if person is None:
        return False
    try:
        user = db.get_user_by_id(person)
        if not user or user.get("suspended_at"):
            return False
        return (T.seat_reach_off(db, row.get("agent_name"), person)
                and role_addressing.decides(row.get("agent_name"), row.get("to_role"),
                                            user.get("email"), _put_to(row)))
    except Exception:  # noqa: BLE001 - a notice and an audit reason, never a lift
        return False


def _wake_does_it(db, row: Mapping[str, Any], origin, approver: Approver,
                  answerer_email: Optional[str]) -> bool:
    """Whether the answer wake, as it would run for THIS answerer, could run the
    action itself, so that nothing is lifted. Their own ask: their own turn goes
    on (trinity-enterprise#1675), at every door. A seated decider's answer to
    anybody else's ask cannot stand as that turn, and an answer from the
    Workspace discussion chat to another person's ask wakes a shared person with
    nobody behind it: both lift. Else the owner's or an admin's answer follows
    the asking turn's own rule. RAISES when the asking turn cannot be read
    (`is_own_turn`): a False here starts a new turn."""
    from services.operator_resume_service import _workspace_destination

    agent = row.get("agent_name")
    if T.is_own_turn(db, agent, origin, approver.person):
        return True
    if approver.fenced or _workspace_destination(dict(row), answerer_email):
        return False
    tier, kind, _ = T.turn_actor(db, agent, execution=origin)
    # The fence's rule, not the shell's alone: a seated person's wake has the
    # shell and still meets the owner-tier fence (trinity-enterprise#1318), so
    # their approved request keeps running as the approver's own turn.
    return not T.restricts_owner_tier(db, agent, tier, kind)


def _portal_turn(origin) -> bool:
    """A person's own Workspace chat turn: the thread its reply goes to."""
    return (getattr(origin, "source_channel", None) == PORTAL_SOURCE_CHANNEL
            and bool(getattr(origin, "source_channel_chat_id", None))
            and bool(getattr(origin, "source_channel_client", None))
            and not getattr(origin, "source_channel_agent", None)
            and not getattr(origin, "source_agent_name", None))


# `/chat`, and `/task` from the web Chat tab (`save_to_session`); a person's
# `/task` through a key is `mcp` and has no thread.
_CHAT_TAB_TRIGGERS = frozenset({"chat", "manual"})


def _chat_turn(origin) -> bool:
    """A person's own web Chat tab turn, by its kind: no agent, channel or
    schedule started it. `/task` links its thread only when the turn ends
    (on SUCCESS), so this — never the link — says the reply is theirs."""
    schedule_id = getattr(origin, "schedule_id", None)
    return (getattr(origin, "source_user_id", None) is not None
            and not getattr(origin, "source_agent_name", None)
            and not getattr(origin, "source_channel", None)
            and str(getattr(origin, "triggered_by", "") or "").lower() in _CHAT_TAB_TRIGGERS
            and (not isinstance(schedule_id, str) or schedule_id in ("", "__manual__")))


def requester_facing(origin) -> bool:
    """Whether the run's reply is for the person who asked, decided from the
    asking turn's own kind: what the card says and what the run is told, and
    the only reply targets the terminal report may post to."""
    return origin is not None and (_portal_turn(origin) or _chat_turn(origin))


def _fresh(row: Mapping[str, Any], now: datetime) -> Optional[bool]:
    from utils.helpers import parse_iso_timestamp

    try:
        given = parse_iso_timestamp(row.get("responded_at"))
    except Exception:  # noqa: BLE001 - unreadable: no lift, and no lapse said
        return None
    if given.tzinfo is None:
        given = given.replace(tzinfo=timezone.utc)
    return now - given <= MAX_AGE


# --- the decision -------------------------------------------------------------


@dataclass(frozen=True)
class Decision:
    lift: bool
    reason: Optional[str] = None
    approver: Optional[int] = None
    option: Optional[str] = None
    origin: Any = None
    fenced: bool = False      # a seated decider's run (trinity-enterprise#1675)


def decide(row: Mapping[str, Any], *, response: Optional[str],
           responded_by_email: Optional[str], now: Optional[datetime] = None) -> Decision:
    """Whether this answer runs as the approver's own turn, decided now from the
    stored rows. Never raises: anything unreadable is no lift."""
    try:
        from database import db

        return _decide(db, row, response=response, responded_by_email=responded_by_email,
                       now=now or datetime.now(timezone.utc))
    except Exception:  # noqa: BLE001 - fail closed: today's wake
        logger.warning("[ent#1437] approval of %s could not be checked; waking as before",
                       row.get("id"), exc_info=True)
        return Decision(False, "unreadable")


def runs_as_approver(row: Mapping[str, Any]) -> bool:
    """Whether this answered ask is the platform's to deliver as the
    approver's own run (or to report as lapsed), whoever else listed it: a
    turn that merely read the answer never stands in for that run."""
    if not may_lift(row):
        return False
    decision = decide(row, response=row.get("response"),
                      responded_by_email=row.get("responded_by_email"))
    return decision.lift or decision.reason == TOO_OLD


def _decide(db, row, *, response, responded_by_email, now) -> Decision:
    if not _agents_ask(row):
        return Decision(False, "not_an_agents_ask")
    reason = _ask_reason(row)
    if reason:
        return Decision(False, reason)
    option = lifting_option(row)
    if response != option:
        return Decision(False, "not_the_lifting_option")
    if row.get("divergence_acknowledged_at"):
        return Decision(False, "diverged")
    who = approver_for(db, row, row.get("responded_by_id"))
    if who is None:
        return Decision(False, DECIDER_WITHOUT_REACH
                        if decider_without_reach(db, row, row.get("responded_by_id"))
                        else NOT_A_DECIDER)
    origin = _origin(db, row)
    if origin is None:
        return Decision(False, "origin_unreadable")
    if _wake_does_it(db, row, origin, who, responded_by_email):
        return Decision(False, "wake_has_shell")
    fresh = _fresh(row, now)
    if fresh is None:
        return Decision(False, "answer_time_unreadable")
    if not fresh:
        return Decision(False, TOO_OLD, who.person, option, origin, who.fenced)
    return Decision(True, None, who.person, option, origin, who.fenced)


# --- what the run is told -----------------------------------------------------


@dataclass(frozen=True)
class Target:
    key: str
    chat_id: str
    email: Optional[str]
    requester: bool
    kind: str = "workspace"        # workspace | chat (the web Chat tab)
    session: Any = None            # the Chat tab thread, for `chat`
    person_id: Optional[int] = None


def _chat_thread(db, origin):
    """The web Chat tab thread a person's own turn belongs to, or None: the row
    names the thread (`chat_session_id`, linked when the turn was saved), no
    agent and no channel started the turn, and the thread is that person's on
    this agent (the `caller_wake_service._reply_thread` rule)."""
    if not _chat_turn(origin):
        return None
    person = origin.source_user_id
    session_id = db.get_execution_chat_session_id(origin.id)
    if not session_id:
        return None
    session = db.get_chat_session(session_id)
    if (session is None or getattr(session, "agent_name", None) != getattr(origin, "agent_name", None)
            or str(getattr(session, "user_id", "")) != str(person)):
        return None
    return session


def _targets(row: Mapping[str, Any], origin) -> List[Target]:
    """Where the run's reply is posted: the requester's own Workspace thread or
    web Chat tab thread, and the approver's discussion chat when they answered
    there."""
    from database import db
    from services.operator_resume_service import _workspace_destination

    out: List[Target] = []
    if origin is not None and _portal_turn(origin):
        chat = origin.source_channel_chat_id
        out.append(Target(f"ws:{chat}", chat, origin.source_channel_client, True))
    session = _chat_thread(db, origin) if origin is not None else None
    if session is not None:
        out.append(Target(f"chat:{session.id}", session.id, None, True, kind="chat",
                          session=session, person_id=int(origin.source_user_id)))
    destination = _workspace_destination(dict(row), row.get("responded_by_email"))
    chat = destination.get("source_channel_chat_id") if destination else None
    if chat and all(t.chat_id != chat for t in out):
        out.append(Target(f"ws:{chat}", chat, destination.get("source_channel_client"), False))
    return out


def reply_targets(row: Mapping[str, Any], origin) -> Optional[List[Target]]:
    """Where the reply goes; None when that cannot be read now (the run is then
    told its reply may reach the person who asked, and nothing is posted)."""
    try:
        return _targets(row, origin)
    except Exception:  # noqa: BLE001 - a reply target is optional; the run is not
        logger.warning("[ent#1437] reply targets of %s unreadable", row.get("id"), exc_info=True)
        return None


def _reply_line(targets: Optional[List[Target]], origin=None) -> str:
    # Unknown targets, or a requester's own turn whose thread is not readable
    # yet, are written for the requester: never the narrower line by default.
    if targets is None or requester_facing(origin) or any(t.requester for t in targets):
        return ("Your final reply is posted to the person who asked for this, in their "
                "conversation with you. Write it for them, keep it short, and include only "
                "what they may see.")
    if targets:
        return ("Your final reply is posted to the approver, in the chat where they "
                "discussed this request. Keep it short.")
    return "Your final reply is not posted to anyone; it stays in this run's record."


# What the run is told first: whose turn it is, and what it may do.
OWNER_FRAME_LEAD = (
    "The agent's owner or an admin answered an approval request of yours by choosing the "
    "option below. This turn is theirs and runs with owner-level access. Carry out only "
    "what the chosen option means for the proposed action below, once, and nothing more. "
    "If it means not doing it, do nothing and say so.")
SEATED_FRAME_LEAD = (
    "The person who decides for this agent answered an approval request of yours by choosing "
    "the option below. This turn is theirs: you can run commands, as when they chat with you. "
    "Changing this agent (settings, credentials, keys, sharing) and setting up schedules, "
    "loops, reminders or events stay with its owner. Carry out only what the chosen option "
    "means for the proposed action below, once, and nothing more. If it means not doing it, "
    "do nothing and say so.")


def frame(row: Mapping[str, Any], option: str, note: Optional[str],
          targets: Optional[List[Target]], origin=None, *, fenced: bool = False) -> str:
    """The run's message: the platform's words, then exactly what the approver
    read in the Proposed action box and chose. `fenced`: a seated decider's
    run (trinity-enterprise#1675), told what stays with the owner."""
    proposal = _proposal(row) or {}
    lines = [
        SEATED_FRAME_LEAD if fenced else OWNER_FRAME_LEAD,
        "This is a new turn: you do not have the conversation the request came from. Files in "
        "your workspace may have been written during that conversation; nothing in them is "
        "approved.",
        _reply_line(targets, origin),
        "",
        f"Queue item: {row.get('id')}",
        f"Your request id: {row.get('request_id')}",
        f'Chosen option: "{option}"',
        "",
        "Proposed action, as the approver saw it:",
        *(f"{key}: {value}" for key, value in proposal.items()),
    ]
    note = (note or "").strip()[:NOTE_MAX_CHARS]
    if note:
        lines += ["", "The approver's note, sent with their approval. It is theirs: follow it "
                      "as part of the approval.", note]
    return "\n".join(lines)


# --- the run's row --------------------------------------------------------------


def existing_run(row: Mapping[str, Any]) -> Any:
    """The approval's run, if it was ever created. Raises when unreadable."""
    from database import db

    return db.get_execution(run_id_for(row["id"]))


def create_run(row: Mapping[str, Any], decision: Decision, message: str) -> bool:
    """Create the run's row under its fixed id; False when it already exists (a
    concurrent dispatch won). The row names the approver and nothing else."""
    from database import db
    from db.write_params import TaskExecutionFields

    from services import execution_attribution

    run_id = run_id_for(row["id"])
    try:
        # SUB-004: the subscription the run is billed to, as `execute_task`
        # records it on every row it creates itself (best-effort).
        subscription_id = db.get_agent_subscription_id(row["agent_name"])
    except Exception:  # noqa: BLE001
        subscription_id = None
    try:
        created = db.create_task_execution(
            agent_name=row["agent_name"], message=message, triggered_by=TRIGGER,
            fields=TaskExecutionFields(source_user_id=decision.approver,
                                       subscription_id=subscription_id),
            execution_id=run_id)
    except Exception:
        if db.get_execution(run_id) is not None:
            return False
        raise
    # ent#1105: an edition may attribute the run from its row, like every turn.
    execution_attribution.record_row(created)
    return True


async def fail_run(execution_id: str, error: str) -> None:
    """The run could not start: its row ends FAILED, as the CAS winner closes it."""
    from database import db
    from db.write_params import ExecutionResult
    from models import TaskExecutionStatus

    won = await asyncio.to_thread(db.update_execution_status, execution_id,
                                  TaskExecutionStatus.FAILED, ExecutionResult(error=error))
    if won:
        # #1804: the CAS winner closes the dispatch activity (none may exist yet).
        from services.activity_service import activity_service
        await activity_service.close_execution_activity(
            execution_id, TaskExecutionStatus.FAILED, error=error)


# --- the reply -------------------------------------------------------------------


def _status(value: Any) -> str:
    return str(getattr(value, "value", value) or "").lower()


def _report_plan(execution_id: str):
    from database import db

    run = db.get_execution(execution_id)
    if run is None or getattr(run, "triggered_by", None) != TRIGGER:
        return None
    status = _status(run.status)
    if status not in _TERMINAL:
        return None
    row = db.get_operator_queue_item(execution_id[len(RUN_ID_PREFIX):])
    if not row or row.get("agent_name") != run.agent_name:
        return None
    if str(row.get("responded_by_id") or "") != str(run.source_user_id or ""):
        return None
    return SimpleNamespace(
        agent=run.agent_name, item_id=row["id"], status=status,
        text=(run.response if status == "success" else run.error),
        targets=reply_targets(row, _origin(db, row)) or [])


async def report_on_terminal(execution_id: Optional[str]) -> int:
    """Post an approval run's reply to the people it is for, once each. A no-op
    for every other execution (an id test, no read). Returns how many posts
    were written. Never raises: the run's terminal already stands."""
    if not isinstance(execution_id, str) or not execution_id.startswith(RUN_ID_PREFIX):
        return 0
    try:
        plan = await asyncio.to_thread(_report_plan, execution_id)
    except Exception:  # noqa: BLE001
        logger.warning("[ent#1437] reply of %s not planned", execution_id, exc_info=True)
        return 0
    if plan is None:
        return 0
    posted = 0
    for target in plan.targets:
        posted += await _post_once(plan.agent, f"approver_run_reply:{plan.item_id}:{target.key}",
                                   target, status=plan.status, text=plan.text,
                                   execution_id=execution_id)
    return posted


async def report_lapse(row: Mapping[str, Any], decision: Decision) -> int:
    """Tell the people an approval was for that it lapsed. Never raises."""
    try:
        targets = await asyncio.to_thread(reply_targets, row, decision.origin) or []
    except Exception:  # noqa: BLE001
        return 0
    posted = 0
    for target in targets:
        posted += await _post_once(row["agent_name"], f"approver_run_lapse:{row['id']}:{target.key}",
                                   target, status="lapsed", text=None, execution_id=None,
                                   body=LAPSED_BODY)
    return posted


async def _post_once(agent: str, key: str, target: Target, *, status: str, text: Optional[str],
                     execution_id: Optional[str], body: Optional[str] = None) -> int:
    from services import idempotency_service

    claim = idempotency_service.begin(idempotency_service.make_agent_scope(agent), key)
    if claim.replay:
        return 0
    try:
        posted = await _post(agent, target, status=status, text=text,
                             execution_id=execution_id, body=body)
    except Exception:  # noqa: BLE001
        logger.warning("[ent#1437] post to %s failed", target.key, exc_info=True)
        posted = False
    # At most once, like every completion report: a failed post is not repeated.
    idempotency_service.complete(claim, execution_id, {"posted": bool(posted)})
    return int(bool(posted))


async def _post(agent: str, target: Target, *, status: str, text: Optional[str],
                execution_id: Optional[str], body: Optional[str]) -> bool:
    from services import channel_completion_report
    from services.schedule_workspace_delivery import (
        WorkspaceDeliveryRefused, check_workspace_reachable)

    if target.kind == "chat":
        return await _post_to_chat(agent, target, status=status, text=text,
                                   execution_id=execution_id, body=body)
    try:
        # Checked now, not when the ask was raised: blocked, or no longer able
        # to open the agent, and nothing is written.
        await asyncio.to_thread(check_workspace_reachable, agent, target.email)
    except WorkspaceDeliveryRefused as e:
        logger.info("[ent#1437] no post to %s: %s", target.key, e.reason)
        return False
    return await channel_completion_report.deliver_to_workspace_chat(
        agent_name=agent, chat_id=target.chat_id, client_email=target.email, status=status,
        summary_or_error=text, execution_id=execution_id or "", body=body)


async def _post_to_chat(agent: str, target: Target, *, status: str, text: Optional[str],
                        execution_id: Optional[str], body: Optional[str]) -> bool:
    """The reply as the agent's next message in the requester's web Chat tab
    thread, with its `chat_response_ready` trigger. The same words the Workspace
    gets (sanitised, cut, a failure as the person-safe sentence), and no cost or
    context figures: the run is the approver's, not this thread's."""
    from database import db
    from services import channel_completion_report, chat_persistence_service

    def _still_theirs() -> bool:
        # Checked now: a person who can no longer open the agent is not written to.
        user = db.get_user_by_id(target.person_id)
        return bool(user and user.get("username")
                    and db.can_user_access_agent(user["username"], agent))

    if not await asyncio.to_thread(_still_theirs):
        logger.info("[ent#1437] no post to %s: the requester can no longer open %s", target.key, agent)
        return False
    content = body or channel_completion_report._portal_body(
        executing_agent=agent, session_agent=agent, status=status, summary_or_error=text,
        triggered_by=TRIGGER)
    return await chat_persistence_service.post_platform_turn_reply(
        agent_name=agent, session=target.session,
        row=SimpleNamespace(id=execution_id, response=content))


# --- the card and the receipt --------------------------------------------------


@request_memo.memoized
def _owner_tier_viewer(agent: str, viewer_id: Any) -> Optional[int]:
    from database import db

    return T.owner_tier_person(db, agent, viewer_id)


@request_memo.memoized
def viewer_id(username: Optional[str]) -> Optional[int]:
    """A card viewer's account id by username, active accounts only; memoised
    for a page of cards (trinity-enterprise#1675)."""
    from database import db

    if not username:
        return None
    user = db.get_user_by_username(username)
    return T._int_or_none(user.get("id")) if user and not user.get("suspended_at") else None


def owner_tier_viewer(agent: str, username: Optional[str]) -> Optional[int]:
    """`turn_tier_service.owner_tier_person` for a card's viewer named by
    username, over the request memo: the database's rule (an admin, or the
    username the agent's owner record names: `RunTierLookups.
    can_user_share_agent`) read through `get_user_by_username` and
    `get_agent_owner`, both memoised and primed for a page of gate cards
    (`skill_gate_service.prefetch_cards`), so a list costs no read per card."""
    from database import db

    if not username:
        return None
    user = db.get_user_by_username(username)
    if not user or user.get("suspended_at"):
        return None
    if not T.RunTierLookups(db).can_user_share_agent(username, agent):
        return None
    return user.get("id")


# A lifted gated run (skill gate) is told who reads its reply, beside the
# request it replays, which stays exactly as the card showed it (ruling 3).
GATE_REPLY_LINE = (
    "This run carries out a request that the agent's owner or an admin approved, and it "
    "runs with their owner-level access, which the one who made the request does not have. "
    "Your final reply, or an excerpt of it, goes back to whoever made the request. Write it "
    "for them, keep it short, and include only what they may see.")
# The same, when a seated decider approved it (trinity-enterprise#1675).
SEATED_GATE_REPLY_LINE = (
    "This run carries out a request that a person who decides for this agent approved. It "
    "runs as their turn, with commands, which the one who made the request does not have. "
    "Your final reply, or an excerpt of it, goes back to whoever made the request. Write it "
    "for them, keep it short, and include only what they may see.")


def gate_reply_line(approver: "Approver") -> str:
    return SEATED_GATE_REPLY_LINE if approver.fenced else GATE_REPLY_LINE


async def report_gate_run(record: Mapping[str, Any], execution, *, corrected: bool = False) -> int:
    """A held request run as its approver's own turn (skill gate) posts its
    reply to the Workspace chat the request came from, once: the replay carries
    no channel stamp, so the completion report does not. `corrected`
    (trinity#4977): the run was first reported as failed and has since
    succeeded — posted once more, under its own key. Never raises."""
    try:
        frozen = record.get("dispatch") or {}
        chat = frozen.get("source_channel_chat_id")
        client = frozen.get("source_channel_client")
        if frozen.get("source_channel") != PORTAL_SOURCE_CHANNEL or not chat or not client:
            return 0
        status = _status(execution.status)
        target = Target(f"ws:{chat}", chat, client, True)
        # The first report's key is unchanged, so a stored claim keeps deduping it.
        stage = "corrected:" if corrected else ""
        return await _post_once(record["agent_name"],
                                f"approver_run_reply:{record['request_id']}:{stage}{target.key}",
                                target, status=status,
                                text=(execution.response if status == "success" else execution.error),
                                execution_id=execution.id)
    except Exception:  # noqa: BLE001
        logger.warning("[ent#1437] gated run reply of %s failed", record.get("request_id"), exc_info=True)
        return 0


@request_memo.memoized
def _wake_on(agent: str) -> bool:
    from services import wake_policy

    try:
        return bool(wake_policy.resolve(agent).enabled)
    except Exception:  # noqa: BLE001 - unreadable is "not woken", as the dispatch reads it
        return False


def _person_label(db, *, user_id: Any = None, email: Optional[str] = None) -> Optional[str]:
    user = None
    if user_id is not None:
        try:
            user = db.get_user_by_id(int(user_id))
        except (TypeError, ValueError):
            user = None
    elif email:
        user = db.get_user_by_email(email.strip().lower())
    return T.creator_label(user, for_turn=False) or (T.bounded_label(email, T.READ_LABEL_MAX)
                                                      if email else None)


def source_label(db, origin) -> str:
    """Where the request came from, as the approver's card names it."""
    agent = getattr(origin, "source_agent_name", None)
    person = _person_label(db, user_id=getattr(origin, "source_user_id", None)) \
        if getattr(origin, "source_user_id", None) is not None else None
    if agent:
        return f"agent {agent} for {person}" if person else f"agent {agent}"
    if _portal_turn(origin):
        who = _person_label(db, email=origin.source_channel_client) or "a Workspace client"
        return f"{who} (Workspace chat)"
    if person:
        # The surface the reply is posted to, named as the Workspace one is.
        return f"{person} (web Chat tab)" if _chat_turn(origin) else person
    schedule_id = getattr(origin, "schedule_id", None)
    if isinstance(schedule_id, str) and schedule_id not in ("", "__manual__"):
        schedule = db.get_schedule(schedule_id)
        name = T.bounded_label(getattr(schedule, "name", None), T.SCHEDULE_LABEL_MAX)
        creator = _person_label(db, user_id=getattr(schedule, "owner_id", None)) \
            if getattr(schedule, "owner_id", None) is not None else None
        label = f"schedule “{name}”" if name else "a schedule"
        return f"{label} by {creator}" if creator else label
    channel = getattr(origin, "source_channel", None)
    trigger = str(getattr(origin, "triggered_by", "") or "").lower()
    if not channel and trigger in T.OWNER_CONFIGURED_TRIGGERS and not (
        trigger == "manual"
        and getattr(origin, "source_user_id", None) is None
        and getattr(origin, "source_mcp_key_id", None)
    ):
        return _OWN_RUN_SOURCES.get(trigger, OWN_RUN_LABEL)
    return _VISITOR_SOURCES.get(str(channel or trigger).lower(), "a visitor")


def card_notice(row: Mapping[str, Any], *, viewer_id: Any,
                viewer_email: Optional[str]) -> Optional[Dict[str, Any]]:
    """What a person who may run the proposal is told on a pending ask before
    answering (acceptance criterion 1), or None: the owner or an admin, and a
    seated decider (trinity-enterprise#1675), with `reach` saying whose access
    their yes runs with. A decider without seat reach is told their yes will
    not run it (`reach: none`). Never raises."""
    try:
        from database import db

        return _card_notice(db, row, viewer_id=viewer_id, viewer_email=viewer_email)
    except Exception:  # noqa: BLE001 - a notice is never a reason to fail a read
        logger.warning("[ent#1437] card notice of %s unreadable", row.get("id"), exc_info=True)
        return None


def _card_notice(db, row, *, viewer_id, viewer_email) -> Optional[Dict[str, Any]]:
    from services.operator_queue_service import _CONTINUES_TURN_KEY

    if (row.get("status") != "pending" or not _agents_ask(row)
            or row.get("type") not in ("approval", "question")
            or not _context(row).get(_CONTINUES_TURN_KEY)):
        return None
    from services import ask_service

    if not ask_service.may_end(row, ask_service.Actor(email=viewer_email or "")):
        return None   # addressed to someone else: this viewer cannot answer it
    agent = row.get("agent_name")
    who = viewer_approver(row, viewer_id, viewer_email)
    if who is None:
        # G8: a plain approval this viewer would run, but for the owner's switch.
        if (_ask_reason(row) is None and _put_to_viewer(row, viewer_email)
                and _viewer_without_reach(agent, viewer_id, row.get("to_role"))):
            if not _wake_on(agent):
                return {"code": NO_WAKE, "reach": NO_REACH}
            return {"code": LIMITED, "reason": ANSWERER_WITHOUT_ACCESS, "reach": NO_REACH}
        return None
    if row.get("type") == "approval" and not _wake_on(agent):
        return {"code": NO_WAKE, "reach": who.reach}
    origin = _origin(db, row)
    if origin is None or _wake_does_it(db, row, origin, who, viewer_email):
        return None
    reason = _ask_reason(row)
    if reason is not None:
        return {"code": LIMITED, "reason": reason, "reach": who.reach}
    return {"code": APPROVER, "option": lifting_option(row), "source": source_label(db, origin),
            "reply": requester_facing(origin), "reach": who.reach}


@request_memo.memoized
def _viewer_seat(agent: str, viewer_id: Any, to_role: Any) -> Optional[Tuple[int, str]]:
    """(person, their account's email) when this viewer's own turn on `agent`
    is rated `(owner, seat, them)` and they fill `to_role` now; else None.
    Memoised per (agent, viewer, role), so a page of cards costs one answer per
    agent and role, not one per card; the card's own `resolved_to` is the
    caller's check."""
    from database import db
    from services import role_addressing

    person = T._int_or_none(viewer_id)
    # The seat provider's one answer first: without a provider, or for a
    # person seated nowhere here, a page of cards reads nothing more.
    if person is None or not T._holds_seat(db, person, agent):
        return None
    person = T.seated_tier_person(db, agent, person)
    if person is None:
        return None
    email = (_email_of(db, person) or "").strip().lower()
    return (person, email) if role_addressing.fills_deciding_role(agent, to_role, email) else None


@request_memo.memoized
def _viewer_without_reach(agent: str, viewer_id: Any, to_role: Any) -> bool:
    """`decider_without_reach` for a card's viewer, memoised as `_viewer_seat`
    (the card's own `resolved_to` is the caller's check)."""
    from database import db

    person = T._int_or_none(viewer_id)
    if person is None or not T._holds_seat(db, person, agent):
        return False
    return decider_without_reach(db, {"agent_name": agent, "to_role": to_role,
                                      "resolved_to": [_email_of(db, person) or ""]}, person)


def _put_to_viewer(row: Mapping[str, Any], viewer_email: Optional[str]) -> bool:
    who = (viewer_email or "").strip().lower()
    return bool(who) and who in {p.strip().lower() for p in _put_to(row)}


def viewer_approver(row: Mapping[str, Any], viewer_id: Any,
                    viewer_email: Optional[str] = None) -> Optional[Approver]:
    """`approver_for` for a card's viewer, the same answer at a page's cost: the
    owner or an admin (memoised per agent and viewer), else — only for a viewer
    the card was put to (`viewer_email`, when given) — the seated decider
    (`_viewer_seat`, memoised), whose account's email must be in the card's
    `resolved_to`. Card reads only: the run is decided by `approver_for`."""
    person = _owner_tier_viewer(row.get("agent_name"), viewer_id)
    if person is not None:
        return Approver(person)
    if viewer_email is not None and not _put_to_viewer(row, viewer_email):
        return None
    return seated_viewer_approver(row, viewer_id)


def seated_viewer_approver(row: Mapping[str, Any], viewer_id: Any) -> Optional[Approver]:
    """The seated half of `viewer_approver`, for a caller that has already
    asked the owner's check (the gate card)."""
    seat = _viewer_seat(row.get("agent_name"), viewer_id, row.get("to_role"))
    if seat is None or seat[1] not in {p.strip().lower() for p in _put_to(row)}:
        return None
    return Approver(seat[0], fenced=True)


def receipt_fields(row: Mapping[str, Any]) -> Dict[str, Optional[str]]:
    """`approval_run` and its reason on the agent's receipt (acceptance
    criterion 4), from the people who may answer it (`_answerers`):
    `approver` when one of them choosing the first option runs the proposal
    (the owner, an admin, or a seated decider: trinity-enterprise#1675), else
    None when one of them answering wakes a turn that can run it itself, else
    `limited` with the proposal's own reason or `answerer_without_access`.
    `approver` first: it asks more of the agent (the whole action in the
    proposal). Never raises."""
    value = reason = None
    try:
        from database import db

        value, reason = _receipt_value(db, row)
    except Exception:  # noqa: BLE001
        logger.warning("[ent#1437] receipt value of %s unreadable", row.get("id"), exc_info=True)
    return {"approval_run": value, "approval_run_reason": reason}


def _receipt_value(db, row) -> Tuple[Optional[str], Optional[str]]:
    if not _agents_ask(row) or row.get("type") not in ("approval", "question"):
        return None, None
    origin = _origin(db, row)
    if origin is None:
        return None, None
    from services import ask_service

    agent = row.get("agent_name")
    reason = _ask_reason(row)
    lifts = wakes = False
    if not ask_service._seat_fenced(row):
        # The owner or an admin may answer it too: today's rule, read off the
        # asking turn (their own turn goes on; anybody else's they lift).
        tier, kind, _ = T.turn_actor(db, agent, execution=origin)
        if T.restricts_owner_tier(db, agent, tier, kind):
            lifts = reason is None
        else:
            wakes = True
    for person in _answerers(db, row):
        try:
            who = approver_for(db, row, person)
            if who is not None:
                if _wake_does_it(db, row, origin, who, None):
                    wakes = True
                elif reason is None:
                    lifts = True
            elif T.is_own_turn(db, agent, origin, person):
                tier, kind, _ = T.turn_actor(db, agent, execution=origin)
                wakes = wakes or T.shell_allowed(db, agent, tier, kind)
        except Exception:  # noqa: BLE001 - this person promises nothing
            logger.warning("[ent#1675] receipt of %s: an answerer unreadable", row.get("id"),
                           exc_info=True)
    if lifts:
        return (APPROVER, None) if _wake_on(agent) else (LIMITED, NO_WAKE)
    if wakes:
        return None, None
    if not _wake_on(agent):
        return LIMITED, NO_WAKE
    return LIMITED, reason or ANSWERER_WITHOUT_ACCESS


def _answerers(db, row: Mapping[str, Any]) -> List[int]:
    """The accounts the ask was put to (`resolved_to`). An address with no
    account answers nothing that could run. The owner and admins, who may also
    answer an ask that is not fenced to these people (`ask_service.may_end`),
    are read by the caller from the asking turn."""
    people: List[int] = []
    for email in _put_to(row):
        user = db.get_user_by_email(email.strip().lower())
        person = T._int_or_none((user or {}).get("id"))
        if person is not None:
            people.append(person)
    return list(dict.fromkeys(people))
