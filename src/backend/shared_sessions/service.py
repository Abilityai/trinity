"""Shared-sessions (rooms) business logic — ent#169. OSS core since ent#443.

Design: ``docs/planning/SHARED_SESSIONS_DESIGN.md``. The one idea:

    A room is a shared persistent RECORD, never a shared CONTEXT.

Each agent keeps its own isolated Claude session; before it speaks it is handed
only the transcript it has not seen (``last_read_seq``). That is why a room does
not cost 15x tokens and why no LLM has to decide who talks next — turn-taking is
mechanical: **you are woken iff you were @mentioned**.
"""
from __future__ import annotations

import asyncio
import contextvars
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from config import ROOM_SOURCE_CHANNEL
from services import person_mention_service
from services.platform_prompt_service import build_user_facing_room_prompt
from services.skill_gate_errors import SkillApprovalRequired, SkillGateError, hold_marker
from utils.credential_sanitizer import sanitize_text
from utils.helpers import utc_now_iso
from utils.skill_invocation import find_gated_invocations

from . import db

logger = logging.getLogger(__name__)

# RETIRED as a gate (#2620). ent#443 moved rooms into OSS core: `main.py`
# mounts both routers unconditionally, the routes dropped
# `requires_entitlement`, and nothing registers this id any more — so
# `isEntitled("shared_sessions")` is False on every build, OSS and enterprise
# alike. A frontend gate on it therefore hides a working capability, which is
# exactly what happened to the Room budget defaults panel for the whole life of
# the OSS move.
#
# Kept rather than deleted only because the private enterprise submodule is not
# visible from here and may still import the name; it is NOT an entitlement id.
# Do not gate on it. Guarded by
# `src/frontend/tests/unit/retiredEntitlementGates.spec.js`.
FEATURE_ID = "shared_sessions"

# Budgets — bounded by construction (the epic's measured reason: broadcast rooms
# are quadratic in agents x rounds).
#
# 60 → 200 (#2620, operator ruling 2026-09-08): 60 turned out to be a working
# session, not a runaway. Reaching it CLOSES the room permanently (`close_room`
# is a one-way CAS with no reopen path), so the cap was ending real
# conversations rather than catching abuse, and the only remedy — raising the
# default — was behind a Settings panel that did not render.
#
# Worth knowing when tuning this: there is deliberately no default cost cap, so
# THIS is the only hard spend bound a room has, and a message is not a unit of
# spend — one @mention of three agents costs three turns. The time bound
# (`DEFAULT_TTL_HOURS`) is the other backstop. Raising it further is an
# operator decision about money, not a UI preference; `MAX_MESSAGES_CEILING`
# (500) is the limit an admin may set from Settings → Retention.
DEFAULT_MAX_MESSAGES = 200
# 24h → 1 week (#2620, operator ruling 2026-09-08). The TTL is NOT a cost
# control: an idle room costs nothing (agents run only when @mentioned), and
# total spend is bounded by `DEFAULT_MAX_MESSAGES` regardless of when it is
# spent. What it actually buys is hygiene, plus a bound on how long an old
# room's remaining budget stays spendable by whoever can still reach it.
#
# 24h was ending working conversations overnight — the same complaint as the
# 60-message cap, and the second of a room's two irreversible deaths
# (`close_room` is a one-way CAS, so neither is undoable). A week outlives a
# working week without leaving rooms open forever.
#
# `0` remains a supported explicit opt-out meaning NEVER expires (`_expiry`
# returns None for `hours <= 0`), settable per install in Settings → Retention.
DEFAULT_TTL_HOURS = 168

# --- Operator budget defaults (ent#387) -----------------------------------
#
# ent#381 retired the Sessions page, and with it `NewRoomDialog` — the only
# surface that ever SET a room budget. Rooms started from the Workspace fell back
# to the constants above, with no way for an operator to change them short of
# creating rooms over MCP.
#
# The deeper half was not a UI gap: `POST /api/rooms` took `max_messages` /
# `max_cost_usd` / `ttl_hours` from ANY principal, including a workspace client
# (ent#362). The dialog never showed the fields, but the endpoint accepted them,
# so the party being bounded could set their own bound — a budget is an operator
# control by definition, and a client-settable one is not a control at all.
#
# So budgets now come from the operator: three `system_settings` rows read at
# creation time (write-through, no restart, no private table — the ent#375
# precedent), and a non-platform caller's supplied budgets are ignored rather
# than trusted.
ROOM_DEFAULT_MAX_MESSAGES_KEY = "room_default_max_messages"
ROOM_DEFAULT_MAX_COST_KEY = "room_default_max_cost_usd"
ROOM_DEFAULT_TTL_HOURS_KEY = "room_default_ttl_hours"

# The same bounds the `RoomCreate` validators enforce, so an operator default can
# never be a value a caller would have been refused.
MAX_MESSAGES_CEILING = 500
MAX_TTL_HOURS = 168
# #3495: the cost cap had no upper bound, so `max_cost_usd` was the one budget
# field a caller could set to any figure. Per room, in USD. The operator default
# shares it (`RoomBudgetDefaultsUpdate`), and a stored default above it is
# CLAMPED to it by `_coerce_cost` — never read as "uncapped".
MAX_COST_USD_CEILING = 1000.0
MAX_PARTICIPANTS = 12

# How much transcript a COLD agent gets when it has no resumable session.
ROOM_COLD_CONTEXT_MESSAGES = 30
# ent#362 AC#4: how many agent wakes one participant may trigger in a room per
# window. The chain-depth cap below bounds an agent->agent cascade from a SINGLE
# message; it does nothing about a human sending twenty messages that each
# mention three agents. With customers in rooms that is a spend amplifier, so
# each participant gets its own budget of wakes.
ROOM_WAKE_LIMIT_PER_PARTICIPANT = 30
ROOM_WAKE_LIMIT_WINDOW_SECONDS = 300

# How deep an agent->agent mention chain may go from one human message.
ROOM_MAX_CHAIN_DEPTH = 8

# The INBOUND cap: what a person, a workspace client or an agent calling the API
# may post as one message (it mirrors `RoomMessageCreate.max_length`).
# #3706: 100,000, the Workspace chat limit (`PortalChatRequest.message`) and
# the agent reply bound below, so a person can paste a reference document for
# the agents to work from. What an agent is SHOWN is bounded separately by
# `ROOM_TRANSCRIPT_BUDGET_CHARS`, so this number does not set the size of a
# wake. Kept at or below `MAX_AGENT_REPLY_CHARS`: `_fit_transcript` keeps two
# messages whole (the newest and this agent's ask), and two at the larger of
# these bounds must fit the transcript budget.
MAX_CONTENT_CHARS = 100_000
# #3210: the engine's own post of a turn's reply is NOT inbound, and was held to
# the cap above anyway — so a 9,000-character research brief, the ordinary output
# of a room turn, was billed and then discarded without a line. A reply has its
# own bound: high enough to sit near what one turn can produce, so reaching it is
# a backstop and not a limit an agent steers by. Past it the reply is trimmed
# (`_fit_reply`), never refused. Still ONE message per turn: `db.room_cost` joins
# messages to executions and `count_budget_messages` counts rows, so a reply
# split across rows would charge the turn once per part and spend the room's
# message budget doing it.
MAX_AGENT_REPLY_CHARS = 100_000
# What a trimmed reply keeps of its END. A long brief closes with its conclusion
# and, often, the "@next please review" that moves the room on.
AGENT_REPLY_TAIL_CHARS = 10_000
# #3210: the transcript one wake hands its agent. Raising the reply bound raises
# what the NEXT agent is shown, and an unbounded transcript only moves the
# failure one hop along: the turn overflows its context, and a cold wake repeats
# it on every retry. A room of ordinary messages fits whole. It is a literal on
# purpose: ROOM_COLD_CONTEXT_MESSAGES x MAX_CONTENT_CHARS is 3,000,000, far
# past an agent's context. It must stay above 2 x max(MAX_CONTENT_CHARS, MAX_AGENT_REPLY_CHARS),
# the two messages `_fit_transcript` always keeps whole.
ROOM_TRANSCRIPT_BUDGET_CHARS = 240_000
ROOM_TURN_TIMEOUT_SECONDS = 300
# #3114: how long a room turn waits for a pull pilot's worker to claim it. A
# room post is held while it waits, so this is far below the agent timeout a
# Session turn gets; an unclaimed turn fails as at-capacity and the room says so.
ROOM_CLAIM_BUDGET_SECONDS = 300
# Slack on the per-(room, agent) wake lock beyond the longest turn it covers.
ROOM_WAKE_LOCK_BUFFER_SECONDS = 60

_MENTION_RE = re.compile(r"@([A-Za-z0-9][A-Za-z0-9_-]{0,99})")


class RoomError(Exception):
    """Carries an HTTP status AND a stable machine-readable ``code`` — callers
    include agents, which need to tell 'closed' from 'not permitted'."""

    def __init__(self, status_code: int, code: str, detail: str, **extra):
        self.status_code = status_code
        self.code = code
        self.detail = detail
        self.extra = extra
        super().__init__(detail)


@dataclass(frozen=True)
class Waker:
    """Who a room turn runs for when no person posted
    (abilityai/trinity-enterprise#1135): the engine itself, continuing an
    agent on an ask it raised in this room. It acts for nobody.

    The room engine reads a waker for three things, and each is explicit here
    rather than borrowed from a person who did nothing: ``email`` is the turn's
    client (``source_user_email``, ``source_channel_client``, the inbox
    manifest) — set only when the person who ended the ask is seated in this
    room, else None (ent#886: a resume turn names no person);
    ``reach_principal`` is whose access the reply's @mentions are held to (the
    room's moderator, rebuilt from its row; None reaches nobody); and the
    engine reply lands under the agent's own membership, never the waker's.
    A seam ent#442's system poster can build on — not that design.
    """
    kind: str
    identity: str
    email: Optional[str] = None
    reach_principal: Any = None


# What `_wake_agent` returns besides a dispatch result (ent#1135 reads them;
# every @mention caller ignores the return value).
GATE_HELD = "gate_held"     # the skill gate stopped the turn (#3402)
LOCK_BUSY = "lock_busy"     # a pilot's earlier turn here still holds the lock
DISPATCH_RAISED = "dispatch_raised"  # the dispatch raised: a turn may have started


# --- identity helpers --------------------------------------------------------

def _user_identity(current_user) -> str:
    """Participant identity for a human is the USERNAME, not the numeric id.

    It is what the OSS ACL keys on (``can_user_access_agent(username, ...)``),
    and it is what agents see as the sender label in the transcript — an opaque
    id would make the shared record unreadable to its own participants.
    """
    return str(getattr(current_user, "username", "") or "")


# ent#362: a THIRD participant kind. A workspace client is a verified email with
# no `users` row, so it cannot be a `user` participant — that identity space is
# usernames, and the OSS ACL keys on them. Collapsing the two would mean an email
# that happens to equal a username inherits that account's access, which is a
# privilege escalation dressed as a convenience.
#
# `kind` is free TEXT with no CHECK, so this needs no migration.
WORKSPACE_KIND = "workspace_user"

# Participant kinds that do NOT make a room client-facing.
#
# trinity-enterprise#363 says "a room containing a **workspace user**", and the
# fleet-internal kinds are the complement of that. `user` is a PLATFORM account —
# the operator and their team — and is deliberately here: an operator's own ops
# room is not a customer-facing room, and telling its agents to keep costs,
# infrastructure and queue plumbing out of it muzzles them on exactly the subject
# the room was opened for.
#
# That matters more than it looks, because `create_room` always seats its creator
# and the only removal path is `kind="agent"` — so a human participant can never
# leave, and treating `user` as client-facing would make every room client-facing
# and the else-branch below unreachable. An earlier revision of this did exactly
# that: it generalised the ticket's "workspace user" to "any non-agent kind" and
# shipped a test pinning the generalisation.
#
# An UNRECOGNISED kind still counts as a reader. That half of the complement is
# right: ent#171's external A2A sender is the one already anticipated in
# `db.count_budget_messages`, and a new kind is far likelier to be an outside
# person than a machine.
FLEET_INTERNAL_PARTICIPANT_KINDS = frozenset({"agent", "system", "user"})

# trinity-enterprise#701: the participant kinds that are PEOPLE. A person's seat
# is personal: once they leave (or are removed) the room is gone for them, and a
# person seated mid-conversation reads it from their join point
# (`visible_from_seq`). Agents keep their own rules (see `db.seat_person`).
PEOPLE_KINDS = frozenset({"user", WORKSPACE_KIND})

# trinity-enterprise#701: the role of a person seated by a moderator. Reads and
# talks; cannot approve, spend or reassign — approvals keep routing to the
# agent's primary (#606). The creator stays `moderator`.
COLLABORATOR_ROLE = "collaborator"

# trinity-enterprise#701: seating a second person is an entitlement. The OSS
# side is the edition-agnostic primitives (a person's read floor, leaving,
# attribution); the module registering this id owns who may be seated.
ROOM_SEATS_FEATURE_ID = "room_seats"


def room_is_user_facing(participants: list[dict]) -> bool:
    """Is a CLIENT — someone outside the operator's own organisation — in this room?

    Pure, so the rule is testable without a DB, and the ONE place the question is
    answered (trinity-enterprise#363 AC 2: the signal is set by the platform from
    MEMBERSHIP, never asserted by a participant — nothing a participant can write
    reaches this).

    A participant who has left (`left_at`) does not count: they cannot read what
    is written after they go, and treating a departed client as present would
    make the signal permanent for the life of the room.
    """
    for p in participants or []:
        if p.get("left_at"):
            continue
        if str(p.get("kind") or "").strip() not in FLEET_INTERNAL_PARTICIPANT_KINDS:
            return True
    return False


def _workspace_identity(principal) -> str:
    """Participant identity for a workspace client is its VERIFIED email.

    Lowercased, because that is how the portal roster stores and compares it —
    a case difference must not mint a second participant for the same person.
    """
    return str(getattr(principal, "email", "") or "").strip().lower()


def _caller(current_user) -> tuple[str, str]:
    """(kind, identity) for the acting principal, taken from the AUTH CONTEXT.

    An agent-scoped key acts as its agent, a workspace principal as its verified
    email, anything else as the human user. Never derived from a request body —
    that would let a caller post as someone else in a shared transcript.
    """
    agent_name = getattr(current_user, "agent_name", None)
    if agent_name:
        return "agent", agent_name
    # A portal principal carries `is_portal`; a platform User never does, so the
    # two can't be confused even though both have an `email`.
    if getattr(current_user, "is_portal", False):
        return WORKSPACE_KIND, _workspace_identity(current_user)
    return "user", _user_identity(current_user)


def _turn_person(current_user, client_email: Optional[str]) -> tuple[Optional[int], Optional[str]]:
    """`(source_user_id, source_user_email)` for a room turn's row: the person
    the turn-tier rule rates it for (trinity-enterprise#1392).

    A room turn used to carry an email and no user id, which the rule read as
    a visitor: a person the agent is only shared with got the shell through a
    room, and the owner got a visitor's limits.

    - A signed-in platform person: their user id. The id, not the email, is
      the record: an account may have no email (the `ADMIN_PASSWORD` admin).
    - A Workspace participant and the engine's `Waker`: no user id, and the
      email the platform verified (None for a waker whose answerer is not
      seated). The rule reads a room row's email as an account, and a row
      that names nobody as a shared person.
    - An agent posting with its own key: the person of the turn it is acting
      in (`turn_origin_user_id`), as for every other turn an agent's key
      dispatches. Its key resolves to the agent's OWNER, so the owner's id or
      email here would lift a shared person's turn to owner tier.

    The agent's reply is posted under the same principal, so the next agent it
    wakes is rated for the same person. Any failure names nobody."""
    if isinstance(current_user, Waker) or getattr(current_user, "is_portal", False):
        return None, client_email
    try:
        if getattr(current_user, "agent_name", None):
            from database import db as core_db
            from services import turn_tier_service

            return (turn_tier_service.turn_origin_user_id(core_db, current_user),
                    turn_tier_service.turn_origin_email(core_db, current_user, client_email))
        user_id = getattr(current_user, "id", None)
        return (int(user_id) if user_id is not None else None), client_email
    except Exception:  # noqa: BLE001 - fail closed: the row names nobody
        logger.warning("room turn: could not resolve the person it is for", exc_info=True)
        return None, None


# --- ACL ---------------------------------------------------------------------

def _assert_can_reach_agent(current_user, agent_name: str) -> None:
    """Creating a room requires access to EVERY agent participant. This is the
    only place the N^2 question is asked; membership is the grant thereafter."""
    from fastapi import HTTPException

    from dependencies import assert_agent_access

    # ent#362 AC#5: a workspace client may only room with agents shared to it.
    # Resolved through the PORTAL roster — the same predicate the rest of the
    # Workspace uses — rather than the platform ACL, which needs a `users` row
    # this principal does not have. One rule, so the two cannot drift: widening
    # a share widens rooms, and nothing else has to be taught about it.
    if getattr(current_user, "is_portal", False):
        from client_portal.service import agent_on_roster
        email = _workspace_identity(current_user)
        # `include_owned` mirrors the roster: a platform-session workspace user
        # sees the agents it owns, an external client sees only what was shared.
        if not agent_on_roster(agent_name, email,
                               bool(getattr(current_user, "is_platform", False))):
            raise RoomError(403, "agent_not_accessible",
                            f"You do not have access to agent {agent_name!r}")
        return

    # Access first, then existence — and ONE uniform refusal for both branches.
    # A 404 "agent_not_found" followed by a 403 "agent_not_accessible" is the
    # exact existence/access differential Invariant #8 forbids: room creation is
    # open to any authenticated principal, so the split would let any logged-in
    # user enumerate the fleet's live agent names by probing POST /api/rooms.
    # The existence check stays (an admin's access check passes unconditionally,
    # #1445 class) but its failure is indistinguishable from a denial.
    try:
        # The shared imperative guard (Invariant #8 family) — it also enforces
        # the connector-key fence, so a connector principal can't assemble a room.
        assert_agent_access(current_user, agent_name)
    except HTTPException as e:
        raise RoomError(403, "agent_not_accessible",
                        f"You do not have access to agent {agent_name!r}") from e
    if not db.agent_exists(agent_name):
        raise RoomError(403, "agent_not_accessible",
                        f"You do not have access to agent {agent_name!r}")


def _can_still_reach(current_user, agent_name: str) -> bool:
    """`_assert_can_reach_agent` as a predicate, for the wake-time re-check.
    An engine `Waker` lends the reach of its `reach_principal`, or none."""
    if isinstance(current_user, Waker):
        if current_user.reach_principal is None:
            return False
        current_user = current_user.reach_principal
    try:
        _assert_can_reach_agent(current_user, agent_name)
    except RoomError:
        return False
    return True


def _require_membership(room_id: str, current_user, *, allow_departed: bool = False) -> dict:
    """Load a room the caller may see, else a UNIFORM 404.

    Never 403 on a room the caller isn't in — that would confirm the room exists
    (Invariant #8, enumeration-safety). Admins can see any room.

    A participant who LEFT is not in the room (trinity-enterprise#959 fix round
    1): a removed agent's own key could otherwise keep reading — and posting
    into — the room it was removed from. Same uniform 404. Only agents can be
    removed today.

    `allow_departed` is for ONE caller: the engine posting a reply that was
    already dispatched (`post_message` with `_sender_override`, never set by a
    route). A wake runs under the WAKER's principal, and the waker may be an
    agent that posted `@B` with its own key; if a moderator removes it while B
    is still running, B's reply — already paid for — must still land (Codex
    re-review, round 2). The participant row must still exist: only the
    `left_at` check is relaxed, never membership itself.
    """
    kind, identity = _caller(current_user)
    is_admin = getattr(current_user, "role", None) == "admin" and kind == "user"

    # ent#220 item 6: BOTH reads happen before either verdict, so a room that
    # does not exist and a room the caller is not in cost the same number of
    # queries. Branching early made the 404 arrive measurably sooner for a
    # nonexistent room — a timing oracle that hands back exactly the existence
    # bit the uniform 404 exists to withhold. Same rule as OSS Invariant #8's
    # dependency helpers: evaluate, then branch.
    room = db.get_room(room_id)
    participant = None if is_admin else db.get_participant(room_id, kind, identity)

    if not room:
        raise RoomError(404, "room_not_found", "Room not found")
    if is_admin:
        return room
    # trinity-enterprise#701: anyone who left, or was removed, no longer sees the
    # room — the same uniform 404 as never having been in it. An engine reply
    # passes `allow_departed`: it was dispatched while its waker was a member and
    # is already paid for, so it lands. No read path passes it.
    if not participant or (participant.get("left_at") and not allow_departed):
        raise RoomError(404, "room_not_found", "Room not found")
    return room


def _is_room_person(current_user) -> bool:
    """May this caller change who is in a room? Only a PERSON may
    (trinity-enterprise#719) — by moderating it or by recruiting with a mention.

    A Workspace client is a verified email, a person by construction. A
    platform principal is one only as `is_person_principal` says: a JWT session
    or the person's own `user` key. A key resolves to its owner's account, role
    and participant identity alike, so the participant kind alone cannot say.
    An agent never is.
    """
    from dependencies import is_person_principal

    kind, _identity = _caller(current_user)
    if kind == WORKSPACE_KIND:
        return True
    return kind == "user" and is_person_principal(current_user)


def _require_moderator(room_id: str, current_user) -> dict:
    """Lifecycle + membership mutations (close, add/remove participant) are
    restricted to a human **moderator** (the room creator) or a platform admin.

    A member AGENT is reachable via its own MCP key and is a prompt-injection
    surface: it must not be able to close a room or rewrite its roster using the
    resolved owner's ACL. Agents participate by TALKING (@mention), not by
    managing the room (ent#220). Membership is checked first, so a non-member
    still gets the uniform 404; a non-moderator *member* (an agent) gets a 403,
    which discloses nothing it can't already see (access-first, Invariant #8).

    trinity-enterprise#719: both branches below ask `_is_room_person` — the
    admin bypass and the moderator row alike — so a platform principal
    moderates only as a person. A caller that acts as a platform account
    (participant kind `user`) but is not a person (the system key, an unknown
    key scope, the event loopback) gets 403 `not_a_person`, the rename's
    shape: it may resolve to the very account that holds the moderator row, so
    `not_moderator` would name the wrong rule. Past membership, that code
    depends only on the principal, never on the roster. An agent key acts as
    its agent, not as the account, and keeps `not_moderator`. The admin
    account sees every room, so its kind-`user` non-person keys get the 403 on
    any room that exists and the uniform 404 on one that does not.
    """
    room = _require_membership(room_id, current_user)
    kind, identity = _caller(current_user)
    person = _is_room_person(current_user)
    if person and kind == "user" and getattr(current_user, "role", None) == "admin":
        return room
    participant = db.get_participant(room_id, kind, identity)
    # ent#362: a workspace client moderates the room it created — otherwise it
    # could not add an agent mid-chat (ent#361 AC#3) or close its own room.
    # The person check still excludes AGENTS, which is what this gate is for: an
    # agent is reachable via its own MCP key and is a prompt-injection surface,
    # so it must never rewrite a roster (ent#220).
    if person and participant and participant.get("role") == "moderator":
        return room
    if kind == "user" and not person:
        raise RoomError(403, "not_a_person", "Only a person can manage this room")
    raise RoomError(403, "not_moderator", "Only a room moderator can manage this room")


# --- rooms -------------------------------------------------------------------

def _expiry(ttl_hours: Optional[int]) -> Optional[str]:
    hours = DEFAULT_TTL_HOURS if ttl_hours is None else ttl_hours
    if hours <= 0:
        return None  # explicit opt-out
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat().replace("+00:00", "Z")


def _setting(key: str):
    """Read one operator setting. Fail-open to None (the code default)."""
    try:
        from database import db
        return db.get_setting_value(key, None)
    except Exception:  # noqa: BLE001 — a settings read must never block a room
        logger.warning("[rooms] could not read %s; using the code default", key)
        return None


def _coerce_int(raw, *, lo: int, hi: int):
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if lo <= value <= hi else None


def _coerce_cost(raw):
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    # 0 (and anything below) means "no cap" rather than "a room that closes on
    # its first message" — the `RoomCreate` validator refuses <= 0 for the same
    # reason, and a stored 0 must not become a stricter cap than the operator can
    # express through the API.
    if value <= 0:
        return None
    # Above the ceiling (a row written before #3495, or by hand): tighten to the
    # ceiling. Treating it as invalid would fall back to NO cap — the unsafe way.
    return min(value, MAX_COST_USD_CEILING)


def budget_defaults() -> dict:
    """The operator's defaults for a room nobody explicitly bounded.

    Resolution is `system_settings` row -> code default, per key. Every value is
    re-validated against the same range the API enforces, so a hand-edited row
    cannot install a budget a caller would have been refused; an out-of-range or
    unparseable row degrades to the code default rather than failing the create.
    `sources` reports which of the two answered, so an operator reading the panel
    can tell a configured value from an inherited one.
    """
    raw_messages = _setting(ROOM_DEFAULT_MAX_MESSAGES_KEY)
    raw_cost = _setting(ROOM_DEFAULT_MAX_COST_KEY)
    raw_ttl = _setting(ROOM_DEFAULT_TTL_HOURS_KEY)

    max_messages = _coerce_int(raw_messages, lo=1, hi=MAX_MESSAGES_CEILING)
    max_cost = _coerce_cost(raw_cost)
    ttl_hours = _coerce_int(raw_ttl, lo=0, hi=MAX_TTL_HOURS)

    return {
        "max_messages": DEFAULT_MAX_MESSAGES if max_messages is None else max_messages,
        "max_cost_usd": max_cost,
        "ttl_hours": DEFAULT_TTL_HOURS if ttl_hours is None else ttl_hours,
        "sources": {
            ROOM_DEFAULT_MAX_MESSAGES_KEY: "db-row" if max_messages is not None else "code-default",
            ROOM_DEFAULT_MAX_COST_KEY: "db-row" if max_cost is not None else "code-default",
            ROOM_DEFAULT_TTL_HOURS_KEY: "db-row" if ttl_hours is not None else "code-default",
        },
    }


def set_budget_defaults(*, max_messages=None, max_cost_usd=None, ttl_hours=None,
                        clear=None) -> dict:
    """Write the operator defaults through to `system_settings`. Returns the new state.

    Partial update: an omitted field is left alone, and `clear` names keys to
    revert to the code default — the same shape as the Brain Orb flags, and the
    only way to express "no cost cap" once one has been set (a cost of 0 is not a
    cap of zero, it is the absence of one).
    """
    from database import db

    clear = set(clear or ())
    writes: dict = {}
    if max_messages is not None:
        writes[ROOM_DEFAULT_MAX_MESSAGES_KEY] = str(int(max_messages))
    if max_cost_usd is not None:
        writes[ROOM_DEFAULT_MAX_COST_KEY] = str(float(max_cost_usd))
    if ttl_hours is not None:
        writes[ROOM_DEFAULT_TTL_HOURS_KEY] = str(int(ttl_hours))

    for key, value in writes.items():
        db.set_setting(key, value)
    for name in clear:
        db.delete_setting(name)

    return budget_defaults()


def _resolve_budget(current_user, max_messages, max_cost_usd, ttl_hours):
    """Decide the room's budget, and who was allowed to decide it (ent#387).

    A **platform** principal at `operator` or above (JWT user, MCP key, agent
    key) may bound a room explicitly — that is the operator, and an unspecified
    field falls through to the operator default. A **workspace client** may not,
    and neither may a Workspace-only account (the `user` rung, an MCP key it
    owns, or a role outside the ladder — #3495; `user` became a platform login in
    #3488): their values are dropped, not refused, because the Workspace never
    offers the fields and a 4xx would only advertise a control they cannot have.

    Ignoring rather than clamping is deliberate. A clamp still lets the bounded
    party choose anything up to the ceiling — including "the ceiling" — which is
    the same defect with a smaller blast radius.
    """
    try:
        defaults = budget_defaults()
    except Exception:  # noqa: BLE001 — belt: `_setting` already guards the read,
        # but a room create must not fail because an operator preference could
        # not be resolved. Falling back to the constants is always safe: they are
        # the tightest of the three sources.
        logger.warning("[rooms] budget defaults unavailable; using code defaults", exc_info=True)
        defaults = {"max_messages": DEFAULT_MAX_MESSAGES, "max_cost_usd": None,
                    "ttl_hours": DEFAULT_TTL_HOURS}
    # Absent attribute defaults to platform, because every PLATFORM principal
    # (`User` from a JWT / MCP key) lacks the field entirely — but a portal
    # principal must never inherit that default. `is_portal` is the marker the
    # rest of this service resolves participant kind from, so a future principal
    # type that carries it and forgets `is_platform` fails CLOSED here rather
    # than silently gaining the operator's authority.
    is_platform = bool(
        getattr(current_user, "is_platform", not getattr(current_user, "is_portal", False))
    )

    # #3495: being a platform principal is not enough — the Workspace-only rung
    # logs in on the platform side too. A principal with no role at all fails
    # closed here, as one without `is_portal` does above.
    from dependencies import is_workspace_only_role

    may_bound = is_platform and not is_workspace_only_role(getattr(current_user, "role", None))

    if not may_bound and any(v is not None for v in (max_messages, max_cost_usd, ttl_hours)):
        logger.info(
            "[rooms] ignoring caller-supplied budget from a %s — operator defaults apply",
            "workspace client" if not is_platform else "workspace-only account",
        )
        max_messages = max_cost_usd = ttl_hours = None

    return (
        defaults["max_messages"] if max_messages is None else max_messages,
        defaults["max_cost_usd"] if max_cost_usd is None else max_cost_usd,
        defaults["ttl_hours"] if ttl_hours is None else ttl_hours,
    )


def create_room(current_user, name: str, agents: list[str], topic: Optional[str] = None,
                max_messages: Optional[int] = None, max_cost_usd: Optional[float] = None,
                ttl_hours: Optional[int] = None, scribe: Optional[str] = None) -> dict:
    name = (name or "").strip()
    if not name:
        raise RoomError(422, "invalid_name", "A room needs a name")
    agents = [a.strip() for a in (agents or []) if a and a.strip()]
    if not agents:
        raise RoomError(422, "no_participants", "A room needs at least one agent participant")
    if len(agents) > MAX_PARTICIPANTS:
        raise RoomError(422, "too_many_participants",
                        f"At most {MAX_PARTICIPANTS} agent participants")
    if len(set(agents)) != len(agents):
        raise RoomError(422, "duplicate_participants", "Duplicate agent participants")
    if scribe and scribe not in agents:
        raise RoomError(422, "invalid_scribe", "The scribe must be one of the participants")

    for agent in agents:                      # ACL: every one, before anything is created
        _assert_can_reach_agent(current_user, agent)

    room_id = f"room_{uuid.uuid4().hex[:16]}"
    now = utc_now_iso()
    # ent#362: the creator is seeded from the RESOLVED caller, not from
    # `_user_identity`. A workspace client has no username, so the old form
    # recorded an empty `created_by` and seeded a `user` participant with an
    # empty identity — leaving the creator a non-member of their own room, 404'd
    # by `_require_membership` on the very next request.
    creator_kind, creator_identity = _caller(current_user)
    # ent#220 item 6: ONE transaction. Three separate commits could leave a room
    # with no participants — including its creator, whom `_require_membership`
    # then 404s out of their own room — or a roster with no opening line, and
    # nothing repairs a half-created room because it looks legitimate to every
    # reader.
    participants = [(creator_kind, creator_identity, "moderator")]
    participants += [("agent", a, "scribe" if a == scribe else "member") for a in agents]
    # ent#387: the budget is the operator's, not the caller's — a workspace
    # client's values are dropped here, and anything unspecified resolves to the
    # operator default rather than the constant.
    eff_max_messages, eff_max_cost, eff_ttl_hours = _resolve_budget(
        current_user, max_messages, max_cost_usd, ttl_hours
    )
    db.create_room_with_participants(
        room_id, name, topic, creator_identity,
        eff_max_messages,
        eff_max_cost, _expiry(eff_ttl_hours),
        participants,
        uuid.uuid4().hex, f"Room created with {', '.join(agents)}.",
        now,
    )
    logger.info("room %s created by %s:%s with %s",
                room_id, creator_kind, creator_identity, agents)
    return get_room(current_user, room_id)


def get_room(current_user, room_id: str, since_seq: int = 0) -> dict:
    room = _require_membership(room_id, current_user)
    participants = db.list_participants(room_id)
    kind, identity = _caller(current_user)
    # trinity-enterprise#701: a person seated mid-conversation reads from their
    # join point. The floor is on THEIR participant row (an admin who is not a
    # participant reads everything, as before). It bounds the READ, not a filter
    # over its page: the page holds at most 500 rows and the room cap doesn't
    # count system lines, so filtering after the limit could hand a person seated
    # past row 500 an empty page on every poll.
    me = next((p for p in participants
               if p.get("kind") == kind and p.get("identity") == identity), None)
    history_from = int((me or {}).get("visible_from_seq") or 0) if kind in PEOPLE_KINDS else 0
    messages = db.get_messages(room_id, max(since_seq, history_from - 1))
    # trinity#3402: an agent reading the room (MCP `read_room`) is not handed
    # what its own skill gate stopped — the rule its wakes follow. People see
    # everything. Fails closed: this read is not scanned by any gate.
    if kind == "agent":
        try:
            held = db.gate_held_seqs(room_id, identity)
        except Exception as e:  # noqa: BLE001
            logger.warning("room %s: gate holds unreadable for %s (%s)", room_id, identity, e)
            raise RoomError(503, "room_unavailable", "Couldn't read the room right now.") from e
        messages = [m for m in messages if m["seq"] not in held]
    own_tags = _annotate_own_tags(current_user, room_id, messages)
    return _project_for_reader(current_user, kind, identity, {
        **room,
        "participants": participants,
        # trinity-enterprise#701: who is reading — so the Workspace can tell the
        # caller's own messages from another person's — and the people in the
        # room, departed ones included (the roster keeps who left).
        "you": {"kind": kind, "identity": identity},
        "people": _people(participants),
        "history_from_seq": history_from,
        "can_seat_people": _can_seat_people(room, current_user),
        # trinity#4302: the live offer to continue a paused mention chain
        # (`{"seq", "next"}`) or null — derived from the transcript at read
        # time, for every reader; the route decides who may act on it.
        "paused_chain": _paused_chain(room, participants),
        "messages": messages,
        # trinity-enterprise#631: the caller's tags across the WHOLE room, so a
        # tag on an older message turns `read` without a full reload.
        "own_tags": own_tags,
        "message_count": db.count_messages(room_id),
        "cost": db.room_cost(room_id),
        # Who is mid-turn, so a client that reloaded can show it again.
        "working": working_agents(room_id, participants),
    })


# trinity-enterprise#701 ruling 2: internal-only facts never reach a lower-privilege
# reader. A collaborator reads and talks; these are the moderator's and an admin's.
_COLLABORATOR_HIDDEN_ROOM_FIELDS = ("cost", "max_cost_usd")
_COLLABORATOR_HIDDEN_MESSAGE_FIELDS = ("execution_id",)
_COLLABORATOR_HIDDEN_PARTICIPANT_FIELDS = (
    "cached_session_id", "last_read_seq", "visible_from_seq", "consecutive_resume_failures",
)


def _is_collaborator_reader(current_user, kind: str, identity: str, participants: list[dict]) -> bool:
    # Only a person is ever seated as a collaborator (`seat_person`).
    if getattr(current_user, "role", None) == "admin":
        return False
    return any(p.get("kind") == kind and p.get("identity") == identity
               and p.get("role") == COLLABORATOR_ROLE for p in participants)


def _without(row: dict, fields: tuple) -> dict:
    return {k: v for k, v in row.items() if k not in fields}


def _project_for_reader(current_user, kind: str, identity: str, payload: dict) -> dict:
    """A room as this reader may see it. A collaborator keeps their own cursor."""
    if not _is_collaborator_reader(current_user, kind, identity, payload["participants"]):
        return payload
    out = _without(payload, _COLLABORATOR_HIDDEN_ROOM_FIELDS)
    out["messages"] = [_without(m, _COLLABORATOR_HIDDEN_MESSAGE_FIELDS) for m in payload["messages"]]
    out["participants"] = [
        p if (p.get("kind") == kind and p.get("identity") == identity)
        else _without(p, _COLLABORATOR_HIDDEN_PARTICIPANT_FIELDS)
        for p in payload["participants"]
    ]
    return out


def list_rooms(current_user) -> dict:
    kind, identity = _caller(current_user)
    if kind == "user" and getattr(current_user, "role", None) == "admin":
        rooms = db.list_all_rooms()
    else:
        rooms = db.list_rooms_for_participant(kind, identity)
    # ent#220 item 6: two batched reads for the whole page instead of two per
    # room. The Workspace sidebar renders every room the caller is in, so the
    # old shape was 2N round-trips on the one call that decides how fast the
    # sidebar paints.
    room_ids = [r["id"] for r in rooms]
    participants_by_room = db.list_participants_for_rooms(room_ids)
    counts_by_room = db.count_messages_for_rooms(room_ids)
    # ent#491: real recency for a room. Without it the Workspace sorts a room by
    # when it was CREATED, so a busy month-old room ranks below one opened this
    # morning and never used — the opposite of "most recent collaboration first".
    # Same batching as the counts above: one more GROUP BY on the same table, not
    # a per-room read.
    last_by_room = db.last_message_for_rooms(room_ids)

    for r in rooms:
        participants = participants_by_room.get(r["id"], [])
        if _is_collaborator_reader(current_user, kind, identity, participants):
            for field in _COLLABORATOR_HIDDEN_ROOM_FIELDS:
                r.pop(field, None)
        # trinity-enterprise#959: is the CALLER actively in this room? Off the
        # admin path the list is ACTIVE membership (`list_rooms_for_participant`
        # drops a room the caller left), so it is true there; an admin lists
        # every room, and the Workspace Inbox shows only the rooms its reader
        # is in, so it needs the bit rather than inferring it from a count.
        r["member"] = any(
            p.get("kind") == kind and p.get("identity") == identity and not p.get("left_at")
            for p in participants
        )
        r["message_count"] = counts_by_room.get(r["id"], 0)
        # Absent for an empty room; the client already falls back to `created_at`,
        # which for a room nobody has spoken in is the honest answer.
        r["last_message_at"] = last_by_room.get(r["id"])
        r["participant_count"] = len(participants)
        # ent#359: the Workspace sidebar draws a room's participant avatars, so
        # a room row is visually distinct from a 1:1. This list already loads
        # every participant in order to count them and was discarding the
        # identities — leaving the caller to either fetch each room's detail
        # (N+1) or render no avatar at all. Costs nothing extra.
        r["agents"] = [
            p["identity"] for p in participants
            if p.get("kind") == "agent" and not p.get("left_at")
        ]
    return {"rooms": rooms}


def rename_room(current_user, room_id: str, name) -> dict:
    """A person titles a room (ent#473). Membership first — a non-member gets
    the uniform 404, never a 403 that confirms the room exists — then a person
    check: a member AGENT is reachable through its own MCP key and is a
    prompt-injection surface, and a room's name is what every participant
    reads it by, so an agent may talk in the room but not rename it (the
    ent#220 line, one notch below `_require_moderator`, since a rename is not
    a lifecycle or roster change and any human in the room may make it).
    Validated through the shared leaf so a thread and a room refuse the same
    titles for the same reasons, with the same named 400."""
    from services.chat_title import chat_title_problem, normalize_chat_title

    _require_membership(room_id, current_user)
    kind, _identity = _caller(current_user)
    if kind == "agent":
        raise RoomError(403, "not_a_person", "Only a person can rename a room")
    clean, reason = normalize_chat_title(name)
    if clean is None:
        raise RoomError(400, "invalid_title", chat_title_problem(reason, name), reason=reason)
    db.rename_room(room_id, clean)
    # A thin trigger carrying identifiers only (#918): listeners refetch the
    # room through the membership-scoped read, so the name never rides `/ws`.
    _broadcast("room_renamed", {"room_id": room_id})
    return {"room_id": room_id, "name": clean}


def close_room(current_user, room_id: str, reason: str = "user_closed") -> dict:
    _require_moderator(room_id, current_user)
    closed = db.close_room(room_id, reason, utc_now_iso())
    if closed:
        _post_system(room_id, f"Room closed ({reason}).")
        _broadcast("room_closed", {"room_id": room_id, "stop_reason": reason})
    return {"room_id": room_id, "closed": True, "already_closed": not closed}


def add_participant(current_user, room_id: str, agent_name: str,
                    role: str = "member") -> dict:
    room = _require_moderator(room_id, current_user)
    if room["status"] != "open":
        raise RoomError(410, "room_closed", "This room is closed")
    _assert_can_reach_agent(current_user, agent_name)
    # Re-check the cap here, not only at creation: repeated add_participant would
    # otherwise grow a room without bound (ent#220). A no-op re-add of an already
    # active agent is exempt; a rejoin still has to fit under the cap.
    already = db.get_participant(room_id, "agent", agent_name)
    if not (already and not already.get("left_at")):
        active_agents = sum(1 for p in db.list_participants(room_id)
                            if p["kind"] == "agent" and not p.get("left_at"))
        if active_agents >= MAX_PARTICIPANTS:
            raise RoomError(422, "participant_cap",
                            f"At most {MAX_PARTICIPANTS} agent participants")
    db.add_participant(room_id, "agent", agent_name, role, utc_now_iso(), rejoin=True)
    _post_system(room_id, f"{agent_name} joined the room.")
    return {"room_id": room_id, "agent": agent_name, "added": True}


def remove_participant(current_user, room_id: str, agent_name: str) -> dict:
    _require_moderator(room_id, current_user)
    removed = db.remove_participant(room_id, "agent", agent_name, utc_now_iso())
    if removed:
        _post_system(room_id, f"{agent_name} left the room.")
    return {"room_id": room_id, "agent": agent_name, "removed": removed}


# --- people (trinity-enterprise#701) ------------------------------------------

def _people(participants: list[dict]) -> list[dict]:
    """The people in a room for its roster: present first, then who left."""
    rows = [{"kind": p.get("kind"), "identity": p.get("identity"), "role": p.get("role"),
             "joined_at": p.get("joined_at"), "left_at": p.get("left_at"),
             "sees_history": not int(p.get("visible_from_seq") or 0)}
            for p in participants if p.get("kind") in PEOPLE_KINDS]
    rows.sort(key=lambda r: (bool(r["left_at"]), r["joined_at"] or "", r["identity"] or ""))
    return rows


def is_room_moderator(room_id: str, current_user) -> bool:
    """`_require_moderator` as a predicate (no membership error leaks)."""
    try:
        _require_moderator(room_id, current_user)
    except RoomError:
        return False
    return True


def room_seats_entitled() -> bool:
    try:
        from services.entitlement_service import entitlement_service
        return bool(entitlement_service.is_entitled(ROOM_SEATS_FEATURE_ID))
    except Exception:  # noqa: BLE001 — a capability fails closed
        return False


def _can_seat_people(room: dict, current_user) -> bool:
    """Whether to OFFER seating in this room to this caller. A capability for
    the UI, never the authorization: the seating route checks again."""
    # A platform person only: an outside client who moderates their own room
    # does not seat the operator's colleagues into it.
    if room.get("status") != "open" or _caller(current_user)[0] != "user":
        return False
    return room_seats_entitled() and is_room_moderator(room["id"], current_user)


def leave_room(current_user, room_id: str) -> dict:
    """A person leaves a room (trinity-enterprise#701 AC5).

    Soft: the row keeps `left_at`, so the roster shows who left and their
    messages stay attributed. The room is gone for them afterwards
    (`_require_membership`). A moderator with other people still seated cannot
    leave — they would strand the room without anyone who can manage it; they
    close the room, or remove the others, first.
    """
    _require_membership(room_id, current_user)
    kind, identity = _caller(current_user)
    if kind not in PEOPLE_KINDS:
        raise RoomError(403, "not_a_person", "Only a person can leave a room")
    me = db.get_participant(room_id, kind, identity)
    if not me or me.get("left_at"):
        raise RoomError(409, "not_a_participant", "You are not in this room")
    if me.get("role") == "moderator":
        others = [p for p in db.list_participants(room_id)
                  if p.get("kind") in PEOPLE_KINDS and not p.get("left_at")
                  and (p.get("kind"), p.get("identity")) != (kind, identity)]
        if others and not any(p.get("role") == "moderator" for p in others):
            raise RoomError(409, "last_moderator",
                            "You manage this room and others are still in it. Remove them "
                            "or close the room before you leave.")
    left = db.remove_participant(room_id, kind, identity, utc_now_iso())
    if left:
        _post_system(room_id, f"{identity} left the room.")
        _broadcast("room_participants_changed", {"room_id": room_id})
    return {"room_id": room_id, "left": left}


def post_system_line(room_id: str, content: str) -> int:
    """A system line in a room, for modules that manage its roster."""
    return _post_system(room_id, content)


def broadcast_participants_changed(room_id: str) -> None:
    _broadcast("room_participants_changed", {"room_id": room_id})


# --- budgets -----------------------------------------------------------------

def _enforce_budgets(room: dict) -> None:
    """Checked at the POST boundary so a doomed turn is never dispatched.

    Deliberately boundary-only: an in-flight turn is never killed, so its
    response still lands and overshoot is bounded by one turn (the loop-budget
    semantics from #1155/#1156).

    The message budget counts CONVERSATIONAL messages only
    (``count_budget_messages``) — system lines are the room's own bookkeeping
    and charging them to the operator's budget made ``max_messages=1`` a room
    that died before anyone spoke (ent#218).
    """
    room_id = room["id"]
    if room["status"] != "open":
        raise RoomError(410, "room_closed", "This room is closed",
                        stop_reason=room.get("stop_reason"))

    expires_at = room.get("expires_at")
    if expires_at and expires_at <= utc_now_iso():
        _close_with(room_id, "expired")
        raise RoomError(410, "room_closed", "This room has expired", stop_reason="expired")

    if db.count_budget_messages(room_id) >= int(room.get("max_messages") or DEFAULT_MAX_MESSAGES):
        _close_with(room_id, "max_messages")
        raise RoomError(410, "room_closed", "This room reached its message budget",
                        stop_reason="max_messages")

    cap = room.get("max_cost_usd")
    if cap is not None and db.room_cost(room_id) >= float(cap):
        _close_with(room_id, "max_cost")
        raise RoomError(410, "room_closed", "This room reached its cost budget",
                        stop_reason="max_cost")


def _budget_exceeded_reason(room: dict) -> Optional[str]:
    """Non-raising budget check for the OVERSHOOT path (ent#218).

    ``_enforce_budgets`` rejects a NEW inbound post to a full room. But an agent
    reply is an *in-flight* turn that already ran — its response must still land
    (the documented overshoot-by-one), so landing it can't be gated by a raise
    that would propagate a 410 to the human and discard a reply we already paid
    for. This returns the stop_reason once that reply has landed and tipped the
    room over budget (so the caller closes the room), or None."""
    room_id = room["id"]
    if db.count_budget_messages(room_id) >= int(room.get("max_messages") or DEFAULT_MAX_MESSAGES):
        return "max_messages"
    cap = room.get("max_cost_usd")
    if cap is not None and db.room_cost(room_id) >= float(cap):
        return "max_cost"
    return None


def _close_with(room_id: str, reason: str) -> None:
    if db.close_room(room_id, reason, utc_now_iso()):
        _post_system(room_id, f"Room closed ({reason}).")
        _broadcast("room_closed", {"room_id": room_id, "stop_reason": reason})


# --- messages + the turn engine ----------------------------------------------

def _post_system(room_id: str, content: str) -> int:
    """System lines are never budget-gated — they explain WHY a room stopped, so
    refusing to write one at the cap would hide the reason."""
    seq = db.append_message(uuid.uuid4().hex, room_id, "system", None,
                            content, [], "system", None, utc_now_iso())
    _broadcast("room_message", {"room_id": room_id, "seq": seq})
    return seq


def _post_system_safe(room_id: str, content: str) -> None:
    """`_post_system` for an error handler: it must not raise (#3210).

    A system line is an insert into the same table as the message whose failure
    is being reported. When that failure is the database, the line fails too —
    and a handler that raises while explaining an error replaces it with a worse
    one. The log already has the cause; this only adds what the room can see.
    """
    try:
        _post_system(room_id, content)
    except Exception:  # noqa: BLE001
        logger.warning("room %s: could not write the system line %r", room_id,
                       content, exc_info=True)


def _names(agents: list[str]) -> str:
    """'a' / 'a and b' / 'a, b and c' — for a line a person reads."""
    if len(agents) <= 1:
        return "".join(agents)
    return f"{', '.join(agents[:-1])} and {agents[-1]}"


def _post_pause_line(room_id: str, targets: list[str]) -> int:
    """The stop at the chain cap, as a typed row (trinity#4302): `kind` is
    `chain_paused`, `mentions` holds the agents that were next, and the content
    states FACTS only. Agents read every system row as `System:` text on their
    next wake, so the how-to-carry-on wording (Continue, or send a message) is
    the Workspace's to render beside the control, never stored here."""
    verb = "was" if len(targets) == 1 else "were"
    content = (f"The agents paused after {ROOM_MAX_CHAIN_DEPTH} hand-offs and are "
               f"waiting for a person. {_names(targets)} {verb} next.")
    seq = db.append_message(uuid.uuid4().hex, room_id, "system", None, content,
                            list(targets), "chain_paused", None, utc_now_iso())
    _broadcast("room_message", {"room_id": room_id, "seq": seq})
    return seq


def _present_next(pause: dict, participants: list[dict]) -> list[str]:
    """The agents a pause row named that are still seated, in the row's order."""
    seated = {p.get("identity") for p in participants
              if p.get("kind") == "agent" and not p.get("left_at")}
    return [a for a in (pause.get("mentions") or []) if a in seated]


def _paused_chain(room: dict, participants: list[dict]) -> Optional[dict]:
    """The live Continue offer on an open room, or None (trinity#4302).

    Derived at read time from the transcript — the newest `chain_paused` row
    whose offer still stands (`db.offer_stands`: nothing conversational and no
    later pause/continue row after it) and whose agents are still seated. Never
    stored. An unreadable transcript gives None: no control is a smaller lie
    than a wrong one.
    """
    if room.get("status") != "open":
        return None
    try:
        pause = db.latest_pause(room["id"])
        if not pause or not db.offer_stands(room["id"], pause["seq"]):
            return None
    except Exception as e:  # noqa: BLE001
        logger.warning("room %s: could not read the paused-chain offer (%s)", room["id"], e)
        return None
    nxt = _present_next(pause, participants)
    if not nxt:
        return None
    return {"seq": int(pause["seq"]), "next": nxt}


def _broadcast(event: str, payload: dict) -> None:
    """Thin WS payload — ids only; the client refetches over the access-controlled
    REST. ``/ws`` is unfiltered, and a room transcript is not public (#918)."""
    try:
        import asyncio
        from main import manager  # type: ignore

        coro = manager.broadcast({"type": event, **payload})
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(coro)
        _WS_TASKS.add(task)
        task.add_done_callback(_WS_TASKS.discard)
    except Exception as e:  # noqa: BLE001 — a broadcast must never fail a post
        logger.debug("room ws broadcast skipped: %s", e)


_WS_TASKS: set = set()


# --- person tags (trinity-enterprise#631) -------------------------------------
#
# A tag is a POINTER to a person, never a wake: it lands as one Unread item in
# their Inbox (`services/person_mention_service.py`) and changes nothing about
# who is in the room. Kept apart from `resolve_mentions` on purpose — that
# function's output is the wake list, and a person must never appear in it.

def _tagger(current_user):
    """The person tagging, or the named refusal (agents, external clients)."""
    try:
        return person_mention_service.tagger_for(current_user)
    except person_mention_service.TagError as e:
        raise RoomError(e.status_code, e.code, e.detail, **e.extra) from e


def _room_agents(participants: list[dict]) -> list[str]:
    """The room's live agent participants, in the order they joined."""
    live = [p for p in participants if p.get("kind") == "agent" and not p.get("left_at")]
    live.sort(key=lambda p: (p.get("joined_at") or "", p.get("identity") or ""))
    return [p["identity"] for p in live]


def _deliver_tags(room_id: str, room: dict, participants: list[dict], message_id: str,
                  seq: int, people: list, tagger) -> list[dict]:
    """Write the tags of a message that has LANDED. Never fails the post: a
    write that fails is reported as `failed` on the tagger's own message (and
    logged), not as an error for a message everyone can already read."""
    if not people:
        return []
    agents = _room_agents(participants) or [p["identity"] for p in participants
                                            if p.get("kind") == "agent"]
    conv = person_mention_service.Conversation(
        kind="room", id=room_id, agent_name=agents[0] if agents else "",
        label=room.get("name") or "a room")
    try:
        if not conv.agent_name:
            raise RuntimeError("a room with no agent has no ledger anchor")
        return person_mention_service.deliver(conv, message_id, seq, people, tagger)
    except Exception:  # noqa: BLE001 — the message has landed; say what did not
        logger.warning("room %s: tags on message %s could not be delivered", room_id, seq,
                       exc_info=True)
        return [{"label": p.label, "state": "failed", "read_at": None} for p in people]


def tags_by_message(room_id: str, message_ids: Optional[list[str]] = None,
                    tagged_by: Optional[str] = None) -> dict[str, list[dict]]:
    # Every agent the room has had (left ones too): a tag's row is anchored on
    # the room's first live agent AT THE TIME, so the index read names them all.
    agents = [p["identity"] for p in db.list_participants(room_id) if p.get("kind") == "agent"]
    return person_mention_service.tags_by_message("room", room_id, message_ids,
                                                  tagged_by=tagged_by, agent_names=agents)


def _own_tags(current_user, room_id: str) -> dict[str, list[dict]]:
    """Message id → the caller's OWN tags on it, delivered or read — for every
    message in the room, so the room's incremental poll (which re-reads only
    new messages) still sees a tag on an older message turn to `read`. Only
    the tagger's: a read receipt is the sender's, never the room's."""
    if _caller(current_user)[0] == "agent":
        return {}
    try:
        tagger = person_mention_service.tagger_for(current_user)
    except person_mention_service.TagError:
        return {}                     # someone who cannot tag has tagged no one
    try:
        return tags_by_message(room_id, tagged_by=tagger.username)
    except Exception:  # noqa: BLE001 — marks are a courtesy; the transcript must load
        logger.warning("room %s: could not read tag marks", room_id, exc_info=True)
        return {}


def _annotate_own_tags(current_user, room_id: str, messages: list[dict]) -> dict:
    """Stamp each message with the caller's own tags on it (`[]` when none),
    and return the whole room's map (`own_tags`)."""
    marks = _own_tags(current_user, room_id)
    for m in messages:
        m["tags"] = marks.get(m["id"], [])
    return marks


def room_people(current_user, room_id: str, query: str) -> list[dict]:
    """The picker's people for this room: accounts that exist and can reach
    one of its agents, matching `query` (required — the ent#450 bound)."""
    _require_membership(room_id, current_user)
    tagger = _tagger(current_user)
    if not (query or "").strip():
        return []
    agents = _room_agents(db.list_participants(room_id))
    return person_mention_service.taggable_people(agents, query.strip()[:64], tagger)


def resolve_mentions(content: str, participants: list[dict]) -> list[str]:
    """@names that are agent participants of THIS room. An @name that isn't in
    the room is left as plain text — a mention can never reach outside."""
    names = {p["identity"] for p in participants
             if p["kind"] == "agent" and not p.get("left_at")}
    found, seen = [], set()
    for raw in _MENTION_RE.findall(content or ""):
        if raw in names and raw not in seen:
            seen.add(raw)
            found.append(raw)
    return found


def seated_people_mentioned(content: str, participants: list[dict],
                            sender_identity: Optional[str] = None) -> list[str]:
    """Usernames of people seated in this room (platform accounts, still
    present) that `content` @mentions, in order, the sender excluded.

    An account made by email login has the email as its username, which an
    @mention cannot spell, so `@bob` also names `bob@example.com` — by the
    local part, case-insensitively, and only when exactly one seated person
    has it (an ambiguous `@carol` names no one)."""
    seated = [p["identity"] for p in participants
              if p.get("kind") == "user" and not p.get("left_at")]
    by_name: dict[str, str] = {u.lower(): u for u in seated}
    local_counts: dict[str, int] = {}
    for u in seated:
        if "@" in u:
            local = u.split("@", 1)[0].lower()
            local_counts[local] = local_counts.get(local, 0) + 1
    for u in seated:
        if "@" in u:
            local = u.split("@", 1)[0].lower()
            if local_counts[local] == 1 and local not in by_name:
                by_name[local] = u
    found, seen = [], set()
    for raw in _MENTION_RE.findall(content or ""):
        who = by_name.get(raw.lower())
        if who and who != sender_identity and who not in seen:
            seen.add(who)
            found.append(who)
    return found


def _with_seated_mentions(current_user, content: str, participants: list[dict],
                          sender_identity: Optional[str], tagger, tagged: list):
    """Add a tag for each seated person the text @mentions (AC7).

    Best-effort and per person, unlike the explicit tags: a mention is text, so
    one that cannot be delivered stays plain text rather than refusing a
    message the person meant to send. Returns `(tagger, tagged)`.
    """
    names = seated_people_mentioned(content, participants, sender_identity)
    if not names:
        return tagger, tagged
    try:
        tagger = tagger or person_mention_service.tagger_for(current_user)
    except person_mention_service.TagError:
        return tagger, tagged            # someone who cannot tag reaches no one
    from database import db as platform_db
    have = {p.email for p in tagged}
    agents = _room_agents(participants)
    for name in names:
        try:
            email = ((platform_db.get_user_by_username(name) or {}).get("email") or "").strip().lower()
            if not email or email in have:
                continue
            tagged = tagged + person_mention_service.resolve_tags([email], agents, tagger)
            have.add(email)
        except Exception:  # noqa: BLE001 — a mention that cannot land stays text
            logger.info("room: @%s is seated but could not be tagged", name, exc_info=True)
    return tagger, tagged


def _join_mentioned_newcomers(current_user, room_id: str, room: dict,
                              content: str, participants: list[dict]) -> list[str]:
    """Add @mentioned agents that are not yet in this room, and return them.

    Reachability is checked per name and is NON-raising: an @name the caller
    cannot reach — or one that is not an agent at all — stays plain text, which
    is what `resolve_mentions` already does with it. Raising instead would turn
    the composer into an oracle for which agent names exist on the instance, and
    would fail a message whose ONLY problem is a word that looks like a handle.

    The participant cap is re-checked per addition rather than once: three
    newcomers mentioned in one message must not step over it together.
    """
    if room.get("status") != "open":
        return []

    present = {p["identity"] for p in participants
               if p["kind"] == "agent" and not p.get("left_at")}
    candidates, seen = [], set()
    for raw in _MENTION_RE.findall(content or ""):
        if raw not in present and raw not in seen:
            seen.add(raw)
            candidates.append(raw)
    if not candidates:
        return []

    active = len(present)
    joined = []
    for name in candidates:
        if active >= MAX_PARTICIPANTS:
            logger.info(
                "room %s: not joining @%s — participant cap %d reached",
                room_id, name, MAX_PARTICIPANTS,
            )
            break
        try:
            _assert_can_reach_agent(current_user, name)
        except Exception:  # noqa: BLE001 — unreachable / not an agent ⇒ plain text
            continue
        try:
            db.add_participant(room_id, "agent", name, "member", utc_now_iso())
            _post_system(room_id, f"{name} joined the room.")
        except Exception:  # noqa: BLE001 — a failed join must not fail the message
            logger.warning("room %s: could not join @%s", room_id, name, exc_info=True)
            continue
        active += 1
        joined.append(name)
    return joined


# What starts each further line of a post in the agent's transcript (and on
# the gate card, which renders its posts through `_format_delta`): a post's
# first line carries its sender's label, and no later line of it can begin
# like another sender's.
TRANSCRIPT_CONTINUATION = "  | "


def _format_delta(messages: list[dict]) -> str:
    """Sender-labeled transcript — the ONLY thing an agent sees of the room.

    One sender per post: every further line of a post (on any line break a
    renderer honours, `str.splitlines()`) starts with `TRANSCRIPT_CONTINUATION`."""
    lines = []
    for m in messages:
        who = m.get("sender_identity") or ("System" if m["sender_kind"] == "system" else "?")
        # ent#362: a workspace client is a human too. Without this an agent
        # reads a bare email as an unlabelled participant kind and cannot tell
        # a customer in the room from another agent.
        if m["sender_kind"] in ("user", WORKSPACE_KIND):
            who = f"{who} (human)"
        first, *rest = f"{who}: {m.get('content') or ''}".splitlines() or [""]
        lines += [first] + [TRANSCRIPT_CONTINUATION + line for line in rest]
    return "\n".join(lines)


_REPLY_OMITTED = "\n\n[… {n:,} characters omitted from the middle of this reply …]\n\n"
_FENCE = "```"
# How far a cut may move to land on whitespace instead of inside a word.
_CUT_SLACK_CHARS = 200
_PARTIAL_MENTION_RE = re.compile(r"@[A-Za-z0-9_-]*$")


def _fit_reply(text: str) -> str:
    """An agent reply that fits ``MAX_AGENT_REPLY_CHARS``, marker included (#3210).

    Pure. A reply at or under the bound is returned as it came. A longer one
    keeps its head and its tail around a marker that says how much is gone — the
    turn's response stays on the execution the message links to.

    Three details, each one a way a "simple truncation" goes wrong:

    * The marker COUNTS. Trimming to the bound and then appending a marker
      yields a string over the bound, which is one re-added length check away
      from the dropped reply this exists to prevent.
    * A cut never lands inside an ``@mention``. ``@sales-eu`` cut to ``@sales``
      names a different participant, and mentions are what wake agents.
    * A cut never leaves a code fence open. An open fence renders the marker,
      and everything after it, as code.
    """
    limit = MAX_AGENT_REPLY_CHARS
    if len(text) <= limit:
        return text

    # Reserved for the marker at its longest (the omitted count cannot exceed
    # the reply's own length) and for a fence closed and reopened around it.
    reserved = len(_REPLY_OMITTED.format(n=len(text))) + 2 * (len(_FENCE) + 1)
    room = max(0, limit - reserved)
    tail_len = min(AGENT_REPLY_TAIL_CHARS, room // 2)
    head = text[:room - tail_len]
    tail = text[len(text) - tail_len:] if tail_len else ""

    # Move each cut to whitespace when some is near, so neither side ends or
    # starts mid-word.
    slack = head[-_CUT_SLACK_CHARS:]
    for i in range(len(slack) - 1, -1, -1):
        if slack[i].isspace():
            head = head[:len(head) - len(slack) + i]
            break
    else:
        # No whitespace to retreat to: at least never keep half a mention.
        partial = _PARTIAL_MENTION_RE.search(head)
        if partial:
            head = head[:partial.start()]
    # ...unless the tail already starts on a token: advancing then would drop a
    # whole word, and the first word of a closing line is often the @mention.
    if tail and not text[len(text) - len(tail) - 1].isspace():
        for i, ch in enumerate(tail[:_CUT_SLACK_CHARS]):
            if ch.isspace():
                tail = tail[i:]
                break

    omitted = len(text) - len(head) - len(tail)
    closer = "\n" + _FENCE if head.count(_FENCE) % 2 else ""
    # The tail starts inside a code block iff an odd number of fences precede it.
    opener = _FENCE + "\n" if text[:len(text) - len(tail)].count(_FENCE) % 2 else ""
    return head + closer + _REPLY_OMITTED.format(n=omitted) + opener + tail


def _omitted_row(count: int) -> dict:
    return {"seq": None, "sender_kind": "system", "sender_identity": None,
            "kind": "system", "mentions": [],
            "content": f"[{count} earlier message{'s' if count != 1 else ''} "
                       "omitted for length]"}


# Room for the lines `_fit_transcript` itself adds: at most two omitted runs.
_OMITTED_ROWS_RESERVE = 2 * 80
# The line that stands in for the middle rows of a kept post that cannot be
# shown whole (`_fit_post`); in the transcript it is one of the post's further
# lines, so it carries `TRANSCRIPT_CONTINUATION` like the rest.
_POST_LINES_OMITTED = "[… {n:,} lines of this message omitted for length …]"


def _fit_post(m: dict, limit: int) -> dict:
    """``m``, or a copy whose transcript form (plus the newline joining it)
    fits ``limit``: its first lines and its last lines, around one line saying
    how many are left out. Pure.

    Every further line of a post costs `TRANSCRIPT_CONTINUATION` in the
    transcript, so a post of many short lines renders up to several times its
    text. The first line (the sender's) is always kept. Whole lines only: what
    the agent is shown and what the skill gate reads stay the same text, and
    no line is joined to another.
    """
    lines = (m.get("content") or "").splitlines()
    if len(lines) < 2 or len(_format_delta([m])) + 1 <= limit:
        return m
    label = len(_format_delta([{**m, "content": ""}]))
    step = 1 + len(TRANSCRIPT_CONTINUATION)            # the newline and the prefix
    room = (limit - 1 - label - len(lines[0])
            - step - len(_POST_LINES_OMITTED.format(n=len(lines))))
    # A brief closes with its conclusion and often the hand-off, so the end
    # is kept as `_fit_reply` keeps it.
    tail_room = min(AGENT_REPLY_TAIL_CHARS, max(0, room) // 2)
    tail: list[str] = []
    for line in reversed(lines[1:]):
        if step + len(line) > tail_room:
            break
        tail_room -= step + len(line)
        room -= step + len(line)
        tail.append(line)
    tail.reverse()
    head = [lines[0]]
    for line in lines[1:len(lines) - len(tail)]:
        if step + len(line) > room:
            break
        room -= step + len(line)
        head.append(line)
    omitted = len(lines) - len(head) - len(tail)
    if not omitted:
        return m
    return {**m, "content": "\n".join(head + [_POST_LINES_OMITTED.format(n=omitted)] + tail)}


def _fit_transcript(messages: list[dict], agent_name: str) -> list[dict]:
    """The delta one wake shows its agent, within ``ROOM_TRANSCRIPT_BUDGET_CHARS`` (#3210).

    Pure. Under budget, the list is returned as it came. Over it, messages are
    kept WHOLE from the newest backwards until one does not fit, and everything
    older is replaced by a single line saying how many were left out.

    Whole-or-omitted, not excerpts: an excerpt per message is not a bound (a warm
    delta is up to 500 rows), and an agent reasoning from the first paragraph of
    a brief sounds exactly as sure as one that read all of it.

    Two messages are kept whatever the arithmetic says: the newest, and the
    latest one that mentions this agent. In "@a @b question" the newest thing B
    sees is A's reply; the ask that woke it sits further back, and a turn handed
    a transcript without its own ask answers nothing. When the two together are
    over budget, a kept post past its share loses its middle lines instead
    (`_fit_post`); a kept post within its share is whole.
    """
    budget = ROOM_TRANSCRIPT_BUDGET_CHARS
    costs = [len(_format_delta([m])) + 1 for m in messages]
    if sum(costs) <= budget:
        return messages

    last = len(messages) - 1
    keep = {last}
    for i in range(last, -1, -1):
        # A pause or Continue line names who is next; it is not the ask (#4302).
        if (messages[i].get("sender_kind") != "system"
                and agent_name in (messages[i].get("mentions") or [])):
            keep.add(i)
            break

    shown = {i: messages[i] for i in keep}
    spent = sum(costs[i] for i in keep) + _OMITTED_ROWS_RESERVE
    if spent > budget:
        # Each post's further lines carry `TRANSCRIPT_CONTINUATION`, so the two
        # kept posts can render past the budget though their text is within
        # it. A post past its share gives up its middle lines; a share a short
        # post leaves unused goes to the other.
        share = (budget - _OMITTED_ROWS_RESERVE) // len(keep)
        over = [i for i in keep if costs[i] > share]
        spare = sum(share - costs[i] for i in keep if costs[i] <= share)
        for i in over:
            shown[i] = _fit_post(messages[i], share + spare // len(over))
            costs[i] = len(_format_delta([shown[i]])) + 1
        spent = sum(costs[i] for i in keep) + _OMITTED_ROWS_RESERVE
    for i in range(last - 1, -1, -1):
        if i in keep:
            continue
        if spent + costs[i] > budget:
            break
        spent += costs[i]
        keep.add(i)

    fitted, run = [], 0
    for i, m in enumerate(messages):
        if i in keep:
            if run:
                fitted.append(_omitted_row(run))
                run = 0
            fitted.append(shown.get(i, m))
        else:
            run += 1
    return fitted


def _people_line(participants: Optional[list[dict]]) -> str:
    """trinity-enterprise#701 AC4: when more than one person is in the room, say
    so — who they are, and what each may decide. Empty with one person or none."""
    people = [p for p in (participants or [])
              if p.get("kind") in PEOPLE_KINDS and not p.get("left_at")]
    if len(people) < 2:
        return ""
    parts = []
    for p in people:
        role = p.get("role")
        if role == COLLABORATOR_ROLE:
            parts.append(f"{p['identity']} (collaborator: can read and talk here, but "
                         "cannot approve, spend or reassign)")
        elif role == "moderator":
            parts.append(f"{p['identity']} (started this room)")
        else:
            parts.append(str(p["identity"]))
    return (f" {len(people)} people are in this room: " + "; ".join(parts) + ". Every "
            "message below names who wrote it — answer the person who asked. Approvals "
            "and spending still go to your primary, whoever asks for them.")


def _build_turn_prompt(room: dict, agent_name: str, delta: list[dict], cold: bool,
                       user_facing: bool = False,
                       participants: Optional[list[dict]] = None,
                       ask_block: Optional[str] = None,
                       turn_lead: Optional[str] = None) -> str:
    # The old header claimed "Other agents and people are in this room"
    # UNCONDITIONALLY — false in an agent-only room, and far too weak in front of
    # a customer to count as a disclosure (trinity-enterprise#363). It now says
    # what is actually true; the load-bearing signal is the system-prompt block,
    # this is only scene-setting that no longer contradicts it.
    who = ("Other agents are in this room, and so is at least one person from "
           "outside the fleet who can read everything written here."
           if user_facing else
           "Other agents are in this room.")
    # The name and topic are set at creation, as typed: one line each here, so
    # neither can start a line of the prompt.
    name = " ".join(str(room.get("name") or "").split())
    topic = " ".join(str(room.get("topic") or "").split())
    header = (
        f"You are participating in the Trinity room \"{name}\""
        + (f" — topic: {topic}" if topic else "")
        + ".\n\n"
        + who
        + _people_line(participants)
        + ((turn_lead or " An ask you raised in this room ended; continue the work "
                         "that was waiting on it.") if ask_block else
           " You were @mentioned, so it is your turn to reply.")
        + " Reply with your message only — it will be posted to "
        "the room as you. To bring in another participant, @mention them by name. "
        # #3210: a hint, not a limit — a long reply still lands whole. It is here
        # because every agent woken afterwards re-reads what was posted.
        "For a long deliverable, consider sharing it as a file and posting a "
        "summary here; post it in full when the room needs the full text. Each "
        "message below starts with who wrote it, and a message's further lines "
        f"start with \"{TRANSCRIPT_CONTINUATION}\".\n\n"
    )
    if ask_block:
        # ent#1135: the ending, framed as data, before the transcript it continues.
        header += ask_block + "\n\n"
    if cold:
        header += ("[You are joining the conversation now — here is the recent "
                   "transcript for context]\n")
    else:
        header += "[New messages since your last turn]\n"
    return header + _format_delta(delta)


async def _room_inbox_context(agent_name: str, email: str | None,
                              delta: list[dict]) -> tuple[str, list[dict]]:
    """What this agent should be told about the client's files, for this wake.

    #2794. A room turn used to be built from the transcript and nothing else, so
    an agent @mentioned about a picture the client had just sent it replied — in
    good faith — "I don't see any image attached", about a file sitting in its
    own inbox. Every part of the delivery already worked: the drop fans out to
    every participating agent, the bytes land in each agent's
    ``~/inbox/<client>/``, the rail lists them. Only the *telling* was missing,
    and it was missing because the sentence that does it was written inline in
    the 1:1 chat path and never existed anywhere else.

    So this is a thin adapter onto the ONE composer
    (``client_portal.service.collect_inbox_context``) — deliberately not a
    second implementation of the manifest. The import is local for the same
    reason ``agent_on_roster`` is: rooms lean on the portal at a handful of
    points and neither module may import the other at module scope.

    Two decisions worth stating, because neither is obvious:

    * **Whose inbox.** The posting principal's. A portal inbox is keyed by the
      client's email, and in a Workspace room that principal IS the person who
      put the file there. *Residual:* a room with two humans surfaces only the
      email of whoever's message triggered this wake — the other's files stay
      unmentioned. Reading every human participant's inbox would cost one
      ``docker exec`` per human per wake, and the shape rooms actually have is
      one person and N agents.

    * **What counts as asking for an image.** The WHOLE delta, including agent
      lines — not just the human's. "@sidekick can you look at the screenshot the
      client sent?" is an ordinary room move, and scoping the intent test to
      human text would make exactly that relay come through image-less: the bug
      this fixes, one hop along. The size/count caps upstream bound the cost.

    Never raises. A room turn that cannot be told about a file still runs.
    """
    if not email:
        return "", []
    try:
        from client_portal.service import collect_inbox_context
        return await collect_inbox_context(agent_name, email, _format_delta(delta))
    except Exception as e:  # noqa: BLE001 — a file we cannot mention never costs a turn
        logger.warning("room: inbox context for %s/%s failed: %s", agent_name, email, e)
        return "", []


async def post_message(current_user, room_id: str, content: str,
                       _chain_depth: int = 0,
                       _sender_override: Optional[tuple[str, str]] = None,
                       _execution_id: Optional[str] = None,
                       tags: Optional[list[str]] = None) -> dict:
    """Append a message and wake the agents it @mentions.

    ``_sender_override`` / ``_execution_id`` are used when the engine posts an
    agent's reply back into the room; external callers never set them.

    ``tags`` (trinity-enterprise#631) are the PEOPLE the sender picked to tag —
    addresses, never parsed from the text. They are validated before anything
    is written (an unknown name is refused by name), and each lands as one
    Unread item in that person's Inbox once the message has landed. A tag is
    never a wake target: ``mentions`` (the agents to wake) is computed from the
    text exactly as before.
    """
    content = (content or "").strip()
    if not content:
        raise RoomError(422, "empty_message", "Message content is required")
    # #3210: the cap is an INBOUND rule. The engine's post of a turn's reply is
    # fitted to its own bound instead — there is deliberately no size at which
    # an agent reply raises, because that raise is a billed reply thrown away.
    is_agent_reply = _sender_override is not None
    if is_agent_reply:
        content = _fit_reply(content)
    elif len(content) > MAX_CONTENT_CHARS:
        raise RoomError(413, "message_too_large",
                        f"Message exceeds {MAX_CONTENT_CHARS} characters")

    # An engine reply (`_sender_override`) was dispatched while its waker was a
    # member; it lands even if the waker has since been removed (ent#959 r2).
    if is_agent_reply and isinstance(current_user, Waker):
        # ent#1135: an engine waker is nobody's membership — the agent's own
        # was verified by the engine before the turn ran.
        room = db.get_room(room_id)
        if not room:
            raise RoomError(404, "room_not_found", "Room not found")
    else:
        room = _require_membership(room_id, current_user, allow_departed=is_agent_reply)

    # A human/external post is INBOUND — reject it if the room is closed, expired
    # or already at budget. An agent reply (``_sender_override`` set) is an
    # in-flight turn that already ran; its response must still land (the
    # overshoot-by-one this module documents), so it is NEVER gated by a raise —
    # a 410 here would propagate to the human whose post triggered the cascade,
    # for a message that already landed, and discard a reply we already paid for
    # (ent#218). We only skip an agent reply if the room already closed (a prior
    # reply tripped the budget, or a close raced in).
    if is_agent_reply:
        if room["status"] != "open":
            # #3210: skipped, but never silently — the turn ran and was billed,
            # and "the room closed first" is the only account of where its
            # reply went.
            logger.warning("room %s: reply of %s (execution %s) arrived after the "
                           "room closed and was not posted",
                           room_id, _sender_override[1], _execution_id)
            _post_system_safe(room_id, f"{_sender_override[1]}'s reply arrived "
                                       "after the room closed and was not posted.")
            return {"room_id": room_id, "seq": None, "mentions": [], "woke": [], "tags": []}
    else:
        _enforce_budgets(room)

    sender_kind, sender_identity = _sender_override or _caller(current_user)
    participants = db.list_participants(room_id)

    # trinity-enterprise#631: the tags are refused (by name) BEFORE any write —
    # the newcomer join below writes, and a refused tag must leave no trace.
    # The engine's own post of an agent reply never carries tags.
    tagger, tagged = None, []
    if tags and not is_agent_reply:
        tagger = _tagger(current_user)
        try:
            tagged = person_mention_service.resolve_tags(tags, _room_agents(participants), tagger)
        except person_mention_service.TagError as e:
            raise RoomError(e.status_code, e.code, e.detail, **e.extra) from e

    # ent#361 AC#4: a HUMAN @mentioning someone not in the room brings them in.
    # Deliberately not offered to agents (`is_agent_reply`): an agent that could
    # pull arbitrary agents into a room is both a spend amplifier and a
    # prompt-injection lever — a compromised workspace could assemble a room of
    # every agent its operator can reach. A human's mention is a decision; an
    # agent's is text it generated.
    if not is_agent_reply:
        # trinity-enterprise#719: `is_agent_reply` covers only the engine's own
        # post of a turn. An agent posting through the API, or any other
        # platform principal that is not a person, recruits nobody either.
        if _is_room_person(current_user):
            joined = _join_mentioned_newcomers(current_user, room_id, room, content, participants)
            if joined:
                participants = db.list_participants(room_id)

    mentions = resolve_mentions(content, participants)
    # trinity-enterprise#701 AC7: an @mention of a person SEATED here reaches
    # them — as a tag (one Unread item in their Inbox), never as a wake.
    if not is_agent_reply:
        tagger, tagged = _with_seated_mentions(current_user, content, participants,
                                               sender_identity, tagger, tagged)

    message_id = uuid.uuid4().hex
    seq = db.append_message(message_id, room_id, sender_kind, sender_identity,
                            content, mentions, "message", _execution_id, utc_now_iso())
    _broadcast("room_message", {"room_id": room_id, "seq": seq})
    tag_states = _deliver_tags(room_id, room, participants, message_id, seq, tagged, tagger)

    # #3210: the message has LANDED, and from here on nothing may fail the post.
    #
    # Everything below the append is consequence — a budget close, the wakes the
    # message triggers — and it used to share the post's fate: an exception in a
    # wake three agents down the chain climbed back through every poster above
    # it. Each agent on the way lost its cursor advance for a reply that was
    # already in the room, and the human at the top got an error status (and a
    # failed idempotency claim, i.e. an invitation to post twice) for a message
    # everyone could read. Cancellation still propagates: it is not an
    # `Exception`, and swallowing it is how a process refuses to die.
    try:
        woke = await _after_landing(current_user, room_id, room, sender_kind,
                                    sender_identity, mentions, is_agent_reply,
                                    _chain_depth, _source_seq=seq)
    except Exception as e:  # noqa: BLE001
        logger.warning("room %s: message %s landed, but what follows it failed",
                       room_id, seq, exc_info=True)
        _post_system_safe(room_id, "This message was posted, but its mentions "
                                   f"could not be processed ({type(e).__name__}).")
        woke = []
    return {"room_id": room_id, "seq": seq, "mentions": mentions, "woke": woke,
            "tags": tag_states}


async def _after_landing(current_user, room_id: str, room: dict, sender_kind: str,
                         sender_identity: str, mentions: list[str],
                         is_agent_reply: bool, _chain_depth: int,
                         _source_seq: Optional[int] = None) -> list[str]:
    """What a landed message sets in motion; returns the agents it woke.

    Split from `post_message` at the append so the caller can hold one line
    around all of it (#3210): the message is durable before this runs, and no
    failure in here is a failure to post.
    """
    # Landing an agent's overshoot reply may exhaust the budget: close the room
    # now (with the visible system line) and stop the cascade — no raise, so the
    # human's original post still returns normally (ent#218).
    if is_agent_reply:
        reason = _budget_exceeded_reason(room)
        if reason:
            _close_with(room_id, reason)
            return []

    # An agent never re-wakes itself: that is the cycle-break at the root.
    targets = [m for m in mentions if m != sender_identity]

    # ent#362 AC#6: membership is the grant, but a REVOKED share must stop
    # future wakes — checked here, at wake time, not at join time. The
    # transcript stays (the record is shared and permanent); what goes away is
    # the ability to keep spending the agent's time. trinity-enterprise#860:
    # EVERY principal is re-checked, with the rule room creation applies
    # (`_assert_can_reach_agent`) — a platform member's access was resolved
    # when the room was made, and no unshare path touches rooms. An agent's
    # reply carries the person whose turn started the chain, so a cascade is
    # held to that person's access too.
    if targets:
        still_reachable = [t for t in targets if _can_still_reach(current_user, t)]
        if len(still_reachable) != len(targets):
            revoked = [t for t in targets if t not in still_reachable]
            _post_system(room_id,
                         f"{', '.join(revoked)} could not be reached "
                         f"(no longer shared with the sender).")
            targets = still_reachable

    # ent#362 AC#4: a per-participant wake cap. Counted per ROOM so one noisy
    # conversation cannot exhaust a participant's budget everywhere else, and
    # charged per TARGET, because the cost is one agent turn per target.
    if targets:
        targets = _apply_wake_cap(room_id, sender_kind, sender_identity, targets)

    existing = _cascade_state.get()
    is_root = existing is None or existing.room_id != room_id
    state = _CascadeState(room_id=room_id) if is_root else existing
    token = _cascade_state.set(state) if is_root else None
    try:
        if targets and _chain_depth >= ROOM_MAX_CHAIN_DEPTH:
            # trinity#4302, #5163: mark this cascade paused and record due
            # targets so enclosing `_wake_targets` frames unwind without waking
            # earlier siblings; the root emits one `chain_paused` row naming
            # everyone still due.
            state.paused = True
            state.add_pending(targets)
            return []

        woke = await _wake_targets(
            current_user, room_id, targets, _chain_depth, _source_seq=_source_seq
        )
        if is_root:
            _cascade_pause_tail(room_id, state)
        return woke
    finally:
        if token is not None:
            _cascade_state.reset(token)


async def _wake_targets(current_user, room_id: str, targets: list[str],
                        _chain_depth: int, *, _source_seq: Optional[int] = None) -> list[str]:
    """Wake ``targets`` in order, each at ``_chain_depth + 1``; returns those woken.

    The one loop both a landed message (`_after_landing`) and a person's
    Continue (`continue_chain`, at depth 0 — a fresh count) run, so the shield
    and the per-target catch cannot drift between the two (trinity#4302). The
    reach check and the wake cap stay with the callers, which run them in
    different orders.
    """
    state = _cascade_state.get()
    woke: list[str] = []
    for idx, agent_name in enumerate(targets):
        if state is not None and state.room_id == room_id and state.paused:
            state.add_pending(targets[idx:])
            break
        if _source_seq is not None:
            participant = db.get_participant(room_id, "agent", agent_name)
            if participant and int(participant.get("last_read_seq") or 0) >= _source_seq:
                continue
        # ent#220 item 2 — SHIELDED against client-disconnect cancellation.
        #
        # The chain runs inside the HTTP POST, so when the poster's browser goes
        # away Starlette cancels the request task and `CancelledError` (a
        # BaseException since 3.8) sails past every `except Exception` in this
        # module. Unshielded that killed the chain wherever it happened to be:
        # a turn already dispatched and BILLED lost its reply, the remaining
        # mention targets were never woken, and the room showed no line saying
        # so — the transcript simply stopped, which in a shared room reads as
        # "the agent ignored me".
        #
        # `shield` makes the disconnect stop propagating INTO the wake while the
        # wake itself keeps running to completion on the loop. It is not a
        # promise of immortality: at process shutdown the task is cancelled like
        # any other, and the `finally` in `_wake_agent` still clears the
        # working marker. What it buys is that a closed tab can no longer
        # truncate a conversation other participants are watching.
        #
        # This does NOT make the request short — a deep chain can still hold the
        # connection for minutes, which is the #1083 pinned-coroutine class and
        # needs the fire-and-forget rework tracked separately. Shielding is the
        # half that stops data loss; the held request is a latency problem.
        try:
            await asyncio.shield(
                _wake_agent(current_user, room_id, agent_name, _chain_depth + 1)
            )
            woke.append(agent_name)
        except asyncio.CancelledError:
            # The caller went away. The shielded wake keeps running; stop
            # starting NEW ones, and leave a line so the room explains itself.
            remaining = targets[idx + 1:]
            if remaining:
                # Non-raising (#3210): a line that fails here would REPLACE the
                # cancellation with an ordinary error, and the guard around
                # this function would then swallow it.
                _post_system_safe(room_id,
                                  "The sender disconnected; "
                                  f"{', '.join(remaining)} were not woken.")
            raise
        except Exception as e:  # noqa: BLE001 — #3210: a wake's failure stops at that wake
            # `_wake_agent` reports its own turn failures in the room, so this
            # is what it did not foresee. It costs this target its turn and
            # nothing else: the next target still runs, and the poster above
            # still returns.
            logger.warning("room %s: wake of %s raised", room_id, agent_name,
                           exc_info=True)
            _post_system_safe(room_id,
                              f"{agent_name} could not be woken ({type(e).__name__}).")

    return woke


async def continue_chain(current_user, room_id: str, seq: int) -> dict:
    """A person wakes the agents a paused chain left waiting (trinity#4302).

    Order (access-first, Invariant #8; the receipt last among the checks):
    membership (uniform 404) → person (403 `not_a_person`: an agent-callable
    Continue would let the bounded thing lift its bound) → budgets (410, says
    why, closes an expired/over-budget room as a post would) → the offer at
    ``seq`` must be the room's newest pause and still stand (409
    `room_moved_on`) → someone named must still be seated (409
    `no_one_to_wake`) → the continuer must still reach at least one of them
    (403 `agent_not_accessible`, nothing consumed) → the `chain_continued`
    receipt, inserted under the offer predicate (a racer that lost gets 409
    `room_moved_on`) → wake cap → the wakes, at depth 1 like a human post's.

    The receipt is a system row: a Continue spends no message budget; the turns
    it wakes are costed and counted as today.
    """
    room = _require_membership(room_id, current_user)
    if not _is_room_person(current_user):
        raise RoomError(403, "not_a_person", "Only a person can continue a paused conversation")
    _enforce_budgets(room)

    pause = db.latest_pause(room_id)
    if not pause or int(pause["seq"]) != int(seq) or not db.offer_stands(room_id, seq):
        raise RoomError(409, "room_moved_on",
                        "The conversation has moved on since the agents paused")
    participants = db.list_participants(room_id)
    nxt = _present_next(pause, participants)
    if not nxt:
        raise RoomError(409, "no_one_to_wake", "The agents that were next have left the room")
    reachable = [t for t in nxt if _can_still_reach(current_user, t)]
    if not reachable:
        raise RoomError(403, "agent_not_accessible",
                        f"You no longer have access to {_names(nxt)}")

    kind, identity = _caller(current_user)
    receipt_seq = db.append_continue_receipt(
        uuid.uuid4().hex, room_id, seq, f"{identity} asked {_names(reachable)} to carry on.",
        reachable, utc_now_iso())
    if receipt_seq is None:
        raise RoomError(409, "room_moved_on",
                        "The conversation has moved on since the agents paused")
    _broadcast("room_message", {"room_id": room_id, "seq": receipt_seq})

    # The receipt has LANDED: the offer is consumed and the person's action is
    # in the record. From here nothing may fail the Continue (#3210's rule for
    # a post) — a wake's failure is reported in the room by the wake itself.
    try:
        unreachable = [t for t in nxt if t not in reachable]
        if unreachable:
            _post_system(room_id,
                         f"{', '.join(unreachable)} could not be reached "
                         f"(no longer shared with the sender).")
        targets = _apply_wake_cap(room_id, kind, identity, reachable)
        state = _CascadeState(room_id=room_id)
        token = _cascade_state.set(state)
        try:
            woke = await _wake_targets(current_user, room_id, targets, 0)
            _cascade_pause_tail(room_id, state)
        finally:
            _cascade_state.reset(token)
    except Exception as e:  # noqa: BLE001
        logger.warning("room %s: continue receipt %s landed, but the wakes failed",
                       room_id, receipt_seq, exc_info=True)
        _post_system_safe(room_id, "The agents were asked to carry on, but could not be "
                                   f"woken ({type(e).__name__}).")
        woke = []
    return {"room_id": room_id, "seq": receipt_seq, "woke": woke}


# --- who is mid-turn, readable after a reload -------------------------------
#
# Every marker carries a TTL just over the turn timeout, so a backend that dies
# mid-turn cannot leave an agent looking busy forever — the room self-heals
# instead of needing a sweep.

def _working_key(room_id: str, agent_name: str) -> str:
    return f"room_working:{room_id}:{agent_name}"


def _room_queue_allowance(agent_name: str) -> int:
    """Seconds a room turn of ``agent_name`` can sit queued (#3114): the
    pilot's queue allowance, bounded by the room claim budget; 0 off-pilot."""
    from services.pull_pilot import pull_queue_allowance

    return min(pull_queue_allowance(agent_name), ROOM_CLAIM_BUDGET_SECONDS)


def _working_ttl(agent_name: str) -> int:
    return ROOM_TURN_TIMEOUT_SECONDS + 30 + _room_queue_allowance(agent_name)


def _mark_agent_working(room_id: str, agent_name: str) -> None:
    try:
        from redis_breaker_util import get_breaker_redis
        client = get_breaker_redis()
        if client is not None:
            client.set(_working_key(room_id, agent_name), "1", ex=_working_ttl(agent_name))
    except Exception as e:  # noqa: BLE001 — a missing indicator must not fail a turn
        logger.warning("room %s: working-marker SET failed for %s: %s", room_id, agent_name, e)


def _clear_agent_working(room_id: str, agent_name: str) -> None:
    try:
        from redis_breaker_util import get_breaker_redis
        client = get_breaker_redis()
        if client is not None:
            client.delete(_working_key(room_id, agent_name))
    except Exception as e:  # noqa: BLE001
        logger.warning("room %s: working-marker DEL failed for %s: %s", room_id, agent_name, e)


def working_agents(room_id: str, participants: list[dict]) -> list[str]:
    """Which agents in this room are mid-turn right now.

    Read per known participant rather than by scanning the keyspace: the caller
    already has the roster, and a SCAN on a shared Redis is a cost paid by every
    poll of every open room. Returns [] when Redis is unavailable — showing no
    indicator is a smaller lie than showing a permanent one.
    """
    try:
        from redis_breaker_util import get_breaker_redis
        client = get_breaker_redis()
        if client is None:
            return []
        names = [p["identity"] for p in participants
                 if p.get("kind") == "agent" and not p.get("left_at")]
        return [n for n in names if client.get(_working_key(room_id, n)) is not None]
    except Exception as e:  # noqa: BLE001
        logger.warning("room %s: working-marker read failed: %s", room_id, e)
        return []


def _apply_wake_cap(room_id: str, sender_kind: str, sender_identity: str,
                    targets: list[str]) -> list[str]:
    """Trim ``targets`` to what this participant may still wake in this window.

    Fail-OPEN on a limiter error: a room going quiet because Redis hiccuped is
    a worse failure than one over-budget wake. The message itself has already
    landed either way — the cap governs whose time gets spent, not what is said.
    """
    from services import rate_limiter

    allowed = []
    for target in targets:
        key = f"room_wake:{room_id}:{sender_kind}:{sender_identity}"
        try:
            # `.allowed`, not the result itself: a `RateLimitResult` is an
            # object, truthy whatever it says, so the cap refused nothing (#4980).
            ok = rate_limiter.check(key, ROOM_WAKE_LIMIT_PER_PARTICIPANT,
                                    ROOM_WAKE_LIMIT_WINDOW_SECONDS).allowed
        except Exception as e:  # noqa: BLE001
            logger.warning("room %s: wake-cap check failed (%s) — allowing", room_id, e)
            ok = True
        if ok:
            allowed.append(target)
    if len(allowed) != len(targets):
        _post_system(room_id,
                     f"{sender_identity} reached the wake limit "
                     f"({ROOM_WAKE_LIMIT_PER_PARTICIPANT} per "
                     f"{ROOM_WAKE_LIMIT_WINDOW_SECONDS // 60} minutes); "
                     f"{len(targets) - len(allowed)} mention(s) did not wake anyone.")
    return allowed


# #3114: wake-lock keys this task chain already holds. A reply posted under the
# lock can mention its way back to the same agent (A -> B -> A); that nested
# wake runs inside the outer one's chain and must not wait on its own lock.
_held_wake_locks: contextvars.ContextVar[frozenset] = contextvars.ContextVar(
    "room_wake_locks_held", default=frozenset()
)


@dataclass
class _CascadeState:
    """Per-cascade pause tracking so hitting `ROOM_MAX_CHAIN_DEPTH` unwinds cleanly (#5163)."""
    room_id: str
    paused: bool = False
    pending_targets: list[str] = field(default_factory=list)

    def add_pending(self, names: list[str]) -> None:
        for name in names:
            if name not in self.pending_targets:
                self.pending_targets.append(name)


_cascade_state: contextvars.ContextVar[Optional[_CascadeState]] = contextvars.ContextVar(
    "room_cascade_state", default=None
)


def _cascade_pause_tail(room_id: str, state: _CascadeState) -> None:
    """Emit one `chain_paused` row at cascade root if any branch hit the depth cap (#5163)."""
    if state.paused and state.pending_targets:
        latest_room = db.get_room(room_id)
        if latest_room and latest_room.get("status") == "open":
            _post_pause_line(room_id, state.pending_targets)


async def _wake_agent(current_user, room_id: str, agent_name: str, chain_depth: int,
                      ask_block: Optional[str] = None,
                      ask_request_text: str = "",
                      turn_lead: Optional[str] = None):
    """Serialise wakes of one pull-pilot agent in one room, then run the turn (#3114).

    Two posts that both mention an agent wake it twice. Unserialised, both
    read the same cursor, delta and cached session id and both answer the same
    messages. The lock spans the whole turn, so the second wake reads what the
    first left; it waits up to one turn's length, then gives up visibly.

    Returns what `_wake_agent_locked` returns, or `LOCK_BUSY`.
    """
    from services.pull_pilot import pull_owns_dispatch
    from services.session_turn_service import ResumeLock, ResumeLockBusy

    # Pull pilots only. Push agents keep their wake behaviour unchanged.
    turn = dict(ask_block=ask_block, ask_request_text=ask_request_text, turn_lead=turn_lead)
    if not pull_owns_dispatch(agent_name, "room"):
        return await _wake_agent_locked(current_user, room_id, agent_name, chain_depth, **turn)
    key = f"room_wake_lock:{room_id}:{agent_name}"
    held = _held_wake_locks.get()
    if key in held:
        return await _wake_agent_locked(current_user, room_id, agent_name, chain_depth, **turn)
    ttl = (ROOM_TURN_TIMEOUT_SECONDS + _room_queue_allowance(agent_name)
           + ROOM_WAKE_LOCK_BUFFER_SECONDS)
    try:
        async with ResumeLock(agent_name, None, "", ttl, key=key, wait_seconds=ttl):
            token = _held_wake_locks.set(held | {key})
            try:
                return await _wake_agent_locked(current_user, room_id, agent_name,
                                                chain_depth, **turn)
            finally:
                _held_wake_locks.reset(token)
    except ResumeLockBusy:
        logger.warning("room %s: %s still busy with an earlier turn after %ss",
                       room_id, agent_name, ttl)
        _post_system(room_id, f"{agent_name} is still busy with an earlier turn.")
        return LOCK_BUSY


def _without_gate_holds(room_id: str, agent_name: str, delta: list[dict]) -> list[dict]:
    """trinity#3402: ``delta`` minus what this agent's skill gate already stopped
    — a post it held (or refused for good) and the notice line. The transcript
    AND the text the gate scans are built from what this returns, so nothing is
    shown that is not scanned. Fails OPEN: unread, the post is scanned again and
    held again (one more ask) — over-gating, never an unchecked request."""
    try:
        held = db.gate_held_seqs(room_id, agent_name)
    except Exception as e:  # noqa: BLE001
        logger.warning("room %s: gate holds unreadable for %s (%s) — showing the delta "
                       "unfiltered; the gate still scans all of it", room_id, agent_name, e)
        return delta
    kept = [m for m in delta if m.get("seq") not in held]
    # The SAME list when nothing was removed: the caller reads identity as
    # "this delta held nothing this agent's gate stopped".
    return delta if len(kept) == len(delta) else kept


def _gated_posts(shown: list[dict], gates) -> list[dict]:
    """The shown posts whose OWN text invokes a skill gated on this agent — the
    gate's own matcher, which cannot match across the line the transcript joins
    posts with. What a hold records and what the approver's card shows."""
    return [m for m in shown
            if m.get("sender_kind") != "system" and find_gated_invocations(m.get("content"), gates)]


def _room_gate_card(agent_name: str, shown: list[dict], ask_request_text: str,
                    requester: tuple[str, str]):
    """trinity#4505: (the card's posts, the `gate_replay` keys) for this wake.
    The card holds the gated posts and the requester's posts (the oldest ungated
    ones dropped while the card is over the size limit), each line
    naming its sender as the transcript does, plus the ask answer; the keys carry
    it as the replay message and the scanned parts for the gate's coverage check. The card is what the approver reads,
    what is size-checked and what Approve runs, so another participant's long
    post (or this agent's own reply) never makes a short request refusable, and
    an agent's gated line never reads as the person's. The scan still reads the
    whole slice. ([], None) when the map is unreadable or empty, or nothing
    names a gated skill. A gated name only in the ask answer still gets this
    card (the answer under its label, plus the requester's posts), so
    every room card goes through `_format_card`."""
    from services import skill_gate_service

    try:
        gates = skill_gate_service.read_gates(agent_name)
    except Exception:  # noqa: BLE001 — the backstop's own read refuses gate_unavailable
        return [], None
    if not gates:
        return [], None
    gated = _gated_posts(shown, gates)
    if not gated and not find_gated_invocations(ask_request_text, gates):
        return [], None
    # PR #4552 review 4: each post (and the ask answer) is sanitised by itself
    # before it is labelled, so a redaction never reaches across into the next
    # post or its sender label. The card is not sanitised again: Approve runs
    # it as shown. The requester's posts are on it, for context.
    mine = [m for m in shown if (m.get("sender_kind"), m.get("sender_identity")) == requester]
    pairs = [(m, {**m, "content": sanitize_text(m.get("content") or "")}) for m in shown
             if m in gated or m in mine]
    answer = sanitize_text(ask_request_text or "")
    # PR #4552: the requester's ungated posts are context. The oldest leave the
    # card first until it fits, so an old long post to another agent cannot make
    # every gated ask too long. Gated posts and the requester's latest stay.
    from services.skill_gate_service import CARD_INPUT_MAX_BYTES, _json_bytes
    droppable = [m for m in mine[:-1] if m not in gated]
    while True:
        posts = [p for _, p in pairs]
        card = _format_card(posts, answer)
        if not droppable or _json_bytes(card) <= CARD_INPUT_MAX_BYTES:
            break
        oldest = droppable.pop(0)
        pairs = [(m, p) for m, p in pairs if m is not oldest]
    return posts, {skill_gate_service.REPLAY_MESSAGE: card,
                   skill_gate_service.REQUEST_PARTS: _gate_parts(shown, ask_request_text)}


def _gate_parts(shown: list[dict], ask_request_text: str) -> list[str]:
    """What the skill gate scans on a room wake: each post the agent is shown,
    then the ask answer."""
    return ([m.get("content") or "" for m in shown if m.get("sender_kind") != "system"]
            + ([ask_request_text] if ask_request_text else []))


# PR #4552 review: what starts each continuation line of a post on the card —
# the transcript's own prefix, since the card's posts come from `_format_delta`.
CARD_CONTINUATION = TRANSCRIPT_CONTINUATION
# What starts the ask reply's first line on the card: the answer (or the
# cancel reason) to the ask this turn continues. The responder is withheld
# from the agent (ent#715), and the replay is the agent's message. No agent
# name or email starts with "(", so no post's sender line reads as this.
CARD_ASK_ANSWER = "(ask reply): "


def _format_card(posts: list[dict], ask_answer: str = "") -> str:
    """The gate card's posts: `_format_delta`'s sender lines (each further
    line of a post already prefixed), then the ask reply under
    `CARD_ASK_ANSWER`, with every further line of it (on any line break a
    renderer honours) prefixed by `CARD_CONTINUATION`, so a newline inside one
    cannot start a line that reads as a sender's."""
    lines = [_format_delta([m]) for m in posts]
    if ask_answer:
        first, *rest = (CARD_ASK_ANSWER + ask_answer).splitlines() or [""]
        lines += [first] + [CARD_CONTINUATION + line for line in rest]
    return "\n".join(lines)


def _too_long_notice(posts: list[dict], requester_identity: str, exc: SkillGateError) -> str:
    """trinity#4505 AC3: a too-long refusal names text the requester can change.
    When a gated post on the card is someone else's and the requester's own
    post is not what overflows, say whose. Every gated post
    on the card is recorded as held (`_record_gate_hold`), so asking again
    leaves it out."""
    theirs = [m for m in posts
              if m.get("sender_identity") and m.get("sender_identity") != requester_identity]
    others = sorted({m["sender_identity"] for m in theirs})
    message = getattr(exc, "message", None) or str(exc)
    if not others:
        return message
    from services.skill_gate_service import CARD_INPUT_MAX_BYTES, _json_bytes
    # The requester's own post is on the card too: when the others' posts fit
    # by themselves, the requester's post is what to shorten.
    if _json_bytes(_format_card(theirs)) <= CARD_INPUT_MAX_BYTES:
        return message
    return (f"This request is too long for an approver to read in full (over "
            f"{CARD_INPUT_MAX_BYTES} bytes). It includes a post by {', '.join(others)} "
            f"that names a skill needing approval; that post is not passed on again. Ask again.")


def _record_gate_hold(room_id: str, agent_name: str, shown: list[dict],
                      notice_seq: Optional[int], exc: SkillGateError) -> None:
    """trinity#3402: never put this request to this agent again. Without it the
    next wake asks a second time (or refuses forever) and a cold one replays
    the post as prose. Recorded: each shown post whose OWN text invokes a skill
    gated on this agent — the gate's own matcher, which cannot match across the
    line the transcript joins posts with — and the notice line. A refusal that
    clears by itself records nothing: the next wake delivers the post again."""
    from services import skill_gate_service

    if not (isinstance(exc, SkillApprovalRequired)
            or getattr(exc, "code", None) in skill_gate_service.STANDING_REFUSALS):
        return
    try:
        gates = skill_gate_service.read_gates(agent_name)
    except Exception:  # noqa: BLE001 — unreadable now: the next wake re-holds it once
        gates = {}
    seqs = [m["seq"] for m in _gated_posts(shown, gates) if m.get("seq") is not None]
    seqs.append(notice_seq)
    try:
        db.record_gate_holds(room_id, agent_name, seqs, hold_marker(exc), utc_now_iso())
    except Exception:  # noqa: BLE001
        logger.error("room %s: could not record what %s's skill gate stopped — its next "
                     "wake raises it again", room_id, agent_name, exc_info=True)


async def _wake_agent_locked(current_user, room_id: str, agent_name: str,
                             chain_depth: int, ask_block: Optional[str] = None,
                             ask_request_text: str = "",
                             turn_lead: Optional[str] = None):
    """One agent turn: delta -> execute_task -> auto-post the reply.

    Every wake is an ORDINARY execution through the standard path, so slots, the
    circuit breaker, cost and observability all come for free.

    ``ask_block`` (ent#1135): the ending of an ask the agent raised here,
    framed as data. It IS the turn's content, so the turn runs even when the
    unread delta is empty or holds only what the gate stopped. Returns the
    dispatch result when a dispatch returned, `GATE_HELD` when the skill gate
    stopped it, `DISPATCH_RAISED` when the dispatch raised, else None (nothing
    dispatched).
    """
    participant = db.get_participant(room_id, "agent", agent_name)
    if not participant or participant.get("left_at"):
        return

    room = db.get_room(room_id)
    if not room or room["status"] != "open":
        return

    cursor = int(participant.get("last_read_seq") or 0)
    cached = participant.get("cached_session_id")
    delta = db.get_messages(room_id, since_seq=cursor)
    cold = not cached
    if cold:
        delta = db.get_recent_messages(room_id, ROOM_COLD_CONTEXT_MESSAGES)
    if not delta and not ask_block:
        return

    top_seq = max((m["seq"] for m in delta), default=cursor)
    # trinity#3402: never what this agent's gate already stopped — not shown,
    # so not scanned (one list feeds both). Left with nothing to answer, the
    # wake is over. The cursor stays (it moves on a reply): the next wake reads
    # these rows again and leaves them out again.
    visible = _without_gate_holds(room_id, agent_name, delta)
    if (visible is not delta and not ask_block
            and not any(m.get("sender_kind") != "system" for m in visible)):
        return
    # #3210: what the agent is SHOWN is bounded; what it is marked as having
    # read is not — the cursor still moves past every message in the delta,
    # omitted ones included, or each later wake would be handed the same
    # overflow again. (`top_seq` is read above, from the rows the table
    # returned: the line standing in for an omitted run has no seq.)
    shown = _fit_transcript(visible, agent_name)
    if shown is not visible:
        logger.info("room %s: transcript for %s is over budget — showing %d of %d "
                    "messages", room_id, agent_name,
                    sum(1 for m in shown if m.get("seq") is not None), len(visible))
    # The WS broadcast reaches clients that are CONNECTED right now. A client
    # that reloads mid-turn missed it and has nothing to re-derive the state
    # from — the room looked idle while two agents were thinking. So the state
    # is also recorded where a reloading client can read it back.
    _mark_agent_working(room_id, agent_name)
    _broadcast("room_participant_state",
               {"room_id": room_id, "identity": agent_name, "state": "working"})

    from services.task_execution_service import dispatch_and_await_terminal

    # trinity-enterprise#363. Derived HERE, per wake, from membership — not
    # threaded down from `post_message`, which does hold the list: `_wake_agent`
    # calls `post_message` back with the agent's reply and that wakes the next
    # agent, so a threaded value would have to survive a round trip through a
    # public function and could go stale the moment a reply recruits a human.
    # One indexed read against a turn that costs an LLM call.
    #
    # Fails toward USER-FACING, the inverse of the usual capability default: an
    # unreadable roster means we do not know who is watching, and a needless
    # caution in an agent-only room costs a slightly more careful answer while a
    # missed signal in front of a customer is the disclosure this prevents.
    roster = None
    try:
        roster = db.list_participants(room_id)
        user_facing = room_is_user_facing(roster)
    except Exception as e:  # noqa: BLE001
        logger.warning("room %s: participant read for the user-facing signal "
                       "failed (%s) — assuming a person is reading", room_id, e)
        user_facing = True

    room_prompt = build_user_facing_room_prompt() if user_facing else None

    # #2794: the client's files, named to THIS agent. The prefix rides in front
    # of the transcript for the same reason it rides in front of a 1:1 message —
    # the agent has to know a file exists before the transcript referring to it
    # means anything — and `images` is what makes "what is in this picture"
    # answerable at all, since an agent must never read an image as text (#728).
    client_email = getattr(current_user, "email", None)
    manifest_prefix, images = await _room_inbox_context(agent_name, client_email, shown)

    # ent#661 — lines other modules add to the turn ("" in an OSS build). The
    # audience is the room's own membership verdict above, never a claim.
    from services import turn_context
    turn_prefix = turn_context.collect(turn_context.TurnContext(
        surface="room", agent_name=agent_name, chat_id=room_id,
        person_email=client_email, internal_audience=not user_facing))

    tier_user_id, tier_email = _turn_person(current_user, client_email)

    gated_posts: list[dict] = []

    try:
        # Inside the `try`: the `finally` below clears the working state.
        gated_posts, gate_replay = _room_gate_card(agent_name, shown, ask_request_text,
                                                   _caller(current_user))
        # #3114: on a pull pilot the turn is queued under this room's key and
        # awaited here.
        result = await dispatch_and_await_terminal(
            agent_name=agent_name,
            message=turn_prefix + manifest_prefix + _build_turn_prompt(
                room, agent_name, shown, cold, user_facing, roster, ask_block=ask_block,
                turn_lead=turn_lead),
            # trinity-enterprise#751: the skill gate reads what the participants
            # wrote that this agent is SHOWN (the #3210 budget-fitted delta),
            # never the transcript scaffolding.
            # ent#1135: plus the person's answer to the ask this turn continues.
            request_text="\n".join(_gate_parts(shown, ask_request_text)),
            # trinity#4505: what the card shows and Approve runs — the posts
            # that name a gated skill, never the whole slice.
            gate_replay=gate_replay,
            triggered_by="room",
            conversation_key=f"room:{room_id}",
            system_prompt=room_prompt,
            images=images or None,
            # trinity-enterprise#1392: who the turn is rated for.
            source_user_id=tier_user_id,
            source_user_email=tier_email,
            # #2792: WHICH room. Without a chat on the row, the room could only
            # pick its live cards from the Work feed by agent name, and so
            # inlined every execution of a working participant — a schedule
            # run, a loop turn, a 1:1 thread, another room — as this room's
            # work. Same shape as the 1:1 thread's stamp (`source_channel_chat_id
            # = session_id`), under the room's OWN channel value: see
            # `config.ROOM_SOURCE_CHANNEL` for why it is not `portal`. A child
            # this turn delegates inherits it (ent#265 D0), so the Work tab can
            # group it under its parent by the same key.
            source_channel=ROOM_SOURCE_CHANNEL,
            source_channel_chat_id=room_id,
            source_channel_client=client_email,
            timeout_seconds=ROOM_TURN_TIMEOUT_SECONDS,
            resume_session_id=cached,
            persist_session=True,
            # #3114: hold the post for a claim at most this long on a pilot.
            claim_budget=ROOM_CLAIM_BUDGET_SECONDS,
        )
    except asyncio.CancelledError:
        # ent#220 item 2: cancellation is a BaseException, so it used to slip
        # past the handler below and leave the room with no line at all — the
        # one failure mode that is invisible to everyone watching. The turn is
        # genuinely over (shutdown, or a cancel that outlived the shield), so
        # say so and re-raise: swallowing cancellation is how a process refuses
        # to die.
        logger.warning("room %s: turn for %s was cancelled", room_id, agent_name)
        _post_system_safe(room_id, f"{agent_name}'s turn was interrupted.")
        raise
    except SkillGateError as e:
        # trinity-enterprise#751: nothing ran; say why in the room.
        notice = (_too_long_notice(gated_posts, _caller(current_user)[1], e)
                  if getattr(e, "code", None) == "request_too_long"
                  else getattr(e, "message", None) or str(e))
        notice_seq = _post_system(room_id, notice)
        # trinity#3402: and never put that request to this agent again. The
        # cursor keeps its rule — it moves on a reply — so anything else in
        # this delta is delivered on the next wake.
        _record_gate_hold(room_id, agent_name, shown, notice_seq, e)
        return GATE_HELD
    except Exception as e:  # noqa: BLE001 — a failed turn is VISIBLE, never silent
        logger.warning("room %s: turn for %s raised: %s", room_id, agent_name, e)
        _post_system(room_id, f"{agent_name} could not respond ({type(e).__name__}).")
        # ent#1135: not None — a turn may have started before the raise, so the
        # ask return must not fall through to a second, ordinary wake.
        return DISPATCH_RAISED
    finally:
        _clear_agent_working(room_id, agent_name)
        _broadcast("room_participant_state",
                   {"room_id": room_id, "identity": agent_name, "state": "idle"})

    # `TaskExecutionStatus` is a `str` Enum, so a plain string compare works for
    # either — but normalise anyway rather than relying on that at a distance.
    status = getattr(result, "status", None)
    status = str(getattr(status, "value", status) or "").strip().lower()
    reply = (getattr(result, "response", "") or "").strip()

    # #2795: the RETURNED status is not always the one that stands.
    #
    # On a current agent image a cancelled turn comes back labelled: the agent
    # relabels its own 504/502/500 to a `cancelled` 200 (#679 F3), so
    # `execute_task` returns CANCELLED and the branch below is exact. An OLDER
    # image re-raises instead, `execute_task` writes FAILED, that write LOSES
    # the CAS to the CANCELLED the terminate route already wrote — and returns
    # FAILED anyway. The room would then blame the agent for a stop the reader
    # asked for, and drop a resume handle that was never bad.
    #
    # The 1:1 does not have this problem because it remembers the cancel
    # client-side (`cancelledExecutionIds`); a room has no such memory, so it
    # asks the row that actually stands. One indexed read, only on a path that
    # has already lost an LLM turn, and fail-open — an unreadable row leaves the
    # returned status in force.
    # Only where it can change the outcome: the branch below fires on FAILED or
    # on an empty reply, so anything else — a success with a reply — must pay
    # nothing. (A test pinned this after the first draft re-read on every
    # successful turn.)
    if status != "cancelled" and (status == "failed" or not reply):
        eid = getattr(result, "execution_id", None)
        if eid:
            try:
                from database import db as core_db
                persisted = core_db.get_execution(eid)
                persisted_status = str(
                    getattr(getattr(persisted, "status", None), "value",
                            getattr(persisted, "status", None)) or ""
                ).strip().lower()
                if persisted_status == "cancelled":
                    status = "cancelled"
            except Exception as e:  # noqa: BLE001 — never let a label read break the turn
                logger.warning("room %s: could not re-read execution %s for its "
                               "terminal label (%s)", room_id, eid, e)

    # #2795: a CANCEL IS NOT A FAILURE, and the room must not describe it as
    # one. A person can now stop a room turn from the tile or the Work tab, and
    # the line they got for doing it was "<agent> could not respond (no
    # response)." — the surface reporting a fault for something the reader
    # themselves just asked for, which is the AC's "no 'something went wrong'
    # for a cancel the user asked for".
    #
    # It also must not clear the resume handle. That drop exists for a DEAD
    # handle (the Session-tab idiom below), and a cancel is no evidence of one
    # — the next turn would pay for a cold rebuild of a context that was fine.
    # The read cursor is left alone either way, so the delta this turn never
    # answered is re-delivered on the next wake.
    if status == "cancelled":
        _post_system(room_id, f"{agent_name}'s turn was stopped.")
        return result

    if status == "failed" or not reply:
        # A dead resume handle is the common cause — drop it so the next wake is
        # cold instead of failing the same way forever (Session-tab idiom).
        if cached:
            db.clear_cached_session(room_id, agent_name)
        # Every room member reads this line, external Workspace clients
        # included: the row error stays operator-only (#4482).
        from services.channel_completion_report import person_safe_failure
        err = (getattr(result, "error", "") or "").strip()
        _post_system(room_id,
                     f"{agent_name} could not respond"
                     + (f": {person_safe_failure(status, err)}" if err else " (no response)."))
        return result

    # POST FIRST, then advance the cursor (ent#220 item 1).
    #
    # The reverse order loses a reply we already paid for: if anything between
    # the advance and the append fails, the cursor says the agent has seen the
    # delta while its reply exists nowhere, and nothing ever re-delivers it —
    # billed, gone, silent. Posting first inverts the failure into a benign one:
    # the reply is durable, and an advance that does not happen merely re-shows
    # the agent a delta on its next wake.
    #
    # Both orders have a failure mode; this one costs a repeated read, the other
    # costs money and a lost answer.
    #
    # #3210: and the post itself is no longer the one unguarded step. It sat
    # outside every handler in this function, so when it raised — an oversized
    # reply did, every time — the turn that "a failed turn is VISIBLE, never
    # silent" was written for ended with no line and no log. `post_message` no
    # longer raises for anything after its append, so what arrives here is a
    # reply that did NOT land, and the line says exactly that.
    execution_id = getattr(result, "execution_id", None)
    try:
        await post_message(
            current_user, room_id, reply,
            _chain_depth=chain_depth,
            _sender_override=("agent", agent_name),
            _execution_id=execution_id,
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("room %s: reply of %s (execution %s) could not be posted",
                       room_id, agent_name, execution_id, exc_info=True)
        _post_system_safe(room_id,
                          f"{agent_name}'s reply could not be posted ({type(e).__name__}).")
        return result

    # Cursor advances only on SUCCESS — a failed turn re-delivers its delta.
    try:
        db.advance_read_cursor(room_id, agent_name, top_seq, getattr(result, "session_id", None))
    except Exception:  # noqa: BLE001 — #3210: the reply is in the room; this is not its failure
        logger.warning("room %s: could not advance the read cursor of %s — its "
                       "next wake re-reads this delta", room_id, agent_name,
                       exc_info=True)
    return result


def sweep_expired_rooms() -> int:
    """Close rooms past their TTL. Idempotent; safe to call from a loop."""
    closed = 0
    for room in db.open_rooms_needing_sweep(utc_now_iso()):
        if db.close_room(room["id"], "expired", utc_now_iso()):
            _post_system(room["id"], "Room closed (expired).")
            closed += 1
    return closed


# --- asks raised in a room (abilityai/trinity-enterprise#1135) ----------------
#
# An agent that raises an ask (`ask_operator`) from inside a room turn asked in
# front of everyone in that room — so the room hears that it is waiting, hears
# how the ask ended, and gets the continuation as a room turn. The platform
# knows the raising turn: every room turn's execution row is stamped with this
# room (#2792), and the ask route passes the platform-set execution id.

def room_for_execution(agent_name: str, execution_id: Optional[str]) -> Optional[str]:
    """The room ``execution_id`` is a turn of, iff it is a still-RUNNING room
    turn of THIS agent in an open room the agent is a current participant of —
    else None. The room analogue of ``client_portal.service.chat_for_execution``
    (ent#734), with its trust bound: the id is a platform-set header, but the
    agent's own process can send any of its executions' ids, so what remains
    forgeable is another RUNNING room turn of the same agent — never another
    agent's room, a room it is not in, or a finished turn. Raises like any
    other read; the caller owns the fail-soft."""
    if not execution_id:
        return None
    from database import db as core_db
    from models import TaskExecutionStatus

    execution = core_db.get_execution(execution_id)
    status = getattr(execution, "status", None)
    if (execution is None or execution.agent_name != agent_name
            or getattr(status, "value", status) != TaskExecutionStatus.RUNNING.value
            or execution.triggered_by != "room"
            or getattr(execution, "source_channel", None) != ROOM_SOURCE_CHANNEL):
        return None
    room_id = getattr(execution, "source_channel_chat_id", None)
    if not room_id:
        return None
    key = getattr(execution, "conversation_key", None)
    if key and key != f"room:{room_id}":
        return None
    participant = db.get_participant(room_id, "agent", agent_name)
    if not participant or participant.get("left_at"):
        return None
    room = db.get_room(room_id)
    if not room or room["status"] != "open":
        return None
    expires_at = room.get("expires_at")
    if expires_at and expires_at <= utc_now_iso():
        return None
    return room_id


# The ask title is agent text spoken in the platform's voice (a system line):
# quoted, whitespace-collapsed and capped, whatever cap the raise applied.
ASK_LINE_TITLE_MAX_CHARS = 120

# Privacy rule (requirements/security.md §26.12): who an ask waits on, or who
# ended it, is named by participant identity only when that person is SEATED in
# this room; anyone else is a role word — never a non-member's email.
_ASK_ROLE_WORDS = {
    "primary": "its primary",
    "approver": "its approver",
    "viewer": "its viewer",
    "operator": "an operator",
}


def _ask_title(title) -> str:
    text = " ".join(str(title or "").split())
    if len(text) > ASK_LINE_TITLE_MAX_CHARS:
        text = text[:ASK_LINE_TITLE_MAX_CHARS - 1] + "…"
    return f"“{text}”"


def _ask_role_words(to_role) -> str:
    from services import role_addressing

    if role_addressing.parse_role_id(to_role) is not None:
        return f"the {role_addressing.role_label(to_role)} role"
    return _ASK_ROLE_WORDS.get(str(to_role or ""), "an operator")


def _seated_identity(room_id: str, email: Optional[str]) -> Optional[str]:
    """The participant identity of the person behind ``email`` when they are
    seated in this room now, else None. A Workspace client is seated by its
    email; a platform account by its username."""
    email = (email or "").strip().lower()
    if not email:
        return None
    seat = db.get_participant(room_id, WORKSPACE_KIND, email)
    if seat and not seat.get("left_at"):
        return seat["identity"]
    from database import db as core_db

    user = core_db.get_user_by_email(email)
    username = (user or {}).get("username")
    if username:
        seat = db.get_participant(room_id, "user", username)
        if seat and not seat.get("left_at"):
            return seat["identity"]
    return None


def _ask_context(row: dict) -> dict:
    context = row.get("context")
    if isinstance(context, str):
        try:
            import json
            context = json.loads(context)
        except ValueError:
            return {}
    return context if isinstance(context, dict) else {}


def ask_room_of(row: dict) -> Optional[str]:
    """The room an ask was raised in (the platform key), or None."""
    from services.operator_queue_service import _WORKSPACE_ROOM_KEY

    room_id = _ask_context(row).get(_WORKSPACE_ROOM_KEY)
    return room_id if isinstance(room_id, str) and room_id else None


def post_ask_raised_line(room_id: str, agent_name: str, row: dict) -> None:
    """One system line while the ask is open: who asked what, waiting on whom.
    Never raises — the ask stands whether or not the room heard about it."""
    try:
        people = row.get("resolved_to") or []
        if isinstance(people, str):
            people = [people]
        addressee = row.get("addressed_to_email") or (people[0] if len(people) == 1 else None)
        who = (_seated_identity(room_id, addressee) if addressee else None) \
            or _ask_role_words(row.get("to_role"))
        _post_system(room_id, f"{agent_name} asked: {_ask_title(row.get('title'))} — "
                              f"waiting on {who}.")
    except Exception:  # noqa: BLE001
        logger.warning("room %s: could not post the line for an ask %s raised",
                       room_id, agent_name, exc_info=True)


def _ending_who(room_id: str, row: dict, actor_email: Optional[str]) -> str:
    seated = _seated_identity(room_id, actor_email)
    if seated:
        return seated
    actor = (actor_email or "").strip().lower()
    if actor and actor == (row.get("addressed_to_email") or "").strip().lower():
        return _ask_role_words(row.get("to_role"))
    return "an operator"


def _ending_clause(event, row: dict, room_id: str) -> str:
    """How one ask ended, in the room's words — the disposition and a coarse
    who; never the answer, the notes or the cancel reason."""
    from services import ask_service

    kind = ask_service.agent_ending_kind(row)
    if kind == ask_service.REPLACED:
        return "was replaced by a newer ask"
    if kind == ask_service.WITHDRAWN:
        return f"was withdrawn by {row.get('agent_name')}"
    if event.disposition == ask_service.EXPIRED:
        return "expired — denied by timeout"
    verb = {ask_service.ANSWERED: "answered", ask_service.DISMISSED: "dismissed"}.get(
        event.disposition, "cancelled")
    return f"was {verb} by {_ending_who(room_id, row, event.actor_email)}"


def on_ask_ending(event) -> None:
    """The ask sink's ending observer (abilityai/trinity-enterprise#1135): one
    system line per (room, agent, ending event) for the asks raised in a room —
    every disposition, whether or not a wake runs (a stopped agent, an owner who
    switched the wake off, an expiry and an agent's own replace or withdraw all
    still leave the room showing how the ask ended). The ONE writer of ending
    lines; the return turn never posts one. Best-effort per room.

    A `quiet` ending (abilityai/trinity-enterprise#1367) posts nothing: the
    agent raised a standing alert again in this same room for the same people,
    and the room's line about it still stands."""
    if getattr(event, "quiet", False):
        return
    groups: dict[tuple[str, str], list[dict]] = {}
    for row in event.rows or ():
        room_id = ask_room_of(row)
        if room_id and row.get("agent_name"):
            groups.setdefault((room_id, row["agent_name"]), []).append(row)
    for (room_id, agent_name), rows in groups.items():
        try:
            if len(rows) == 1:
                row = rows[0]
                content = (f"{agent_name}'s ask {_ask_title(row.get('title'))} "
                           f"{_ending_clause(event, row, room_id)}.")
            else:
                from services.operator_resume_service import ENDING_LIST_MAX

                clause = _ending_clause(event, rows[0], room_id)
                clause = clause.replace("was ", "were ", 1)
                titles = "; ".join(_ask_title(r.get("title")) for r in rows[:ENDING_LIST_MAX])
                more = (f"; …and {len(rows) - ENDING_LIST_MAX} more"
                        if len(rows) > ENDING_LIST_MAX else "")
                content = f"{len(rows)} asks by {agent_name} {clause}: {titles}{more}."
            _post_system(room_id, content)
        except Exception:  # noqa: BLE001 — the ending is committed; a line never undoes it
            logger.warning("room %s: could not post how %s's ask ended", room_id,
                           agent_name, exc_info=True)


def register_ask_observers() -> None:
    """Hook the ending observer into the ask sink. Called from `main.py`
    beside the skill gate's (not at import: the unit island pops modules)."""
    from services import ask_service

    ask_service.register_ending_observer(on_ask_ending)


# The return turn's outcome (`return_ask_to_room`).
RETURN_DECLINED = "declined"   # nothing spent: the caller wakes the agent outside the room
RETURN_RAN = "ran"             # a room turn was dispatched; `result` says how it went
RETURN_HELD = "held"           # the skill gate stopped it — its own observer continues
RETURN_RAISED = "raised"       # the room dispatch raised: no wake now; it stays re-offerable


@dataclass(frozen=True)
class RoomReturn:
    kind: str
    result: Any = None


def _reach_principal(room_id: str):
    """Whose access the return turn's @mentions are held to: the room's
    moderator, rebuilt from its row the way a request would resolve it. A
    missing or suspended account lends no reach (the `get_current_user`
    rule). Never raises."""
    try:
        from database import db as core_db

        moderator = next((p for p in db.list_participants(room_id)
                          if p.get("role") == "moderator" and p.get("kind") in PEOPLE_KINDS
                          and not p.get("left_at")), None)
        if moderator is None:
            return None
        if moderator["kind"] == "user":
            from models import User

            row = core_db.get_user_by_username(moderator["identity"])
            if not row or row.get("suspended_at"):
                return None
            return User(id=row["id"], username=row["username"], email=row.get("email"),
                        role=row.get("role") or "user")
        from shared_sessions.router import WorkspacePrincipal

        email = moderator["identity"]
        account = core_db.get_user_by_email(email)
        if account and account.get("suspended_at"):
            return None
        # A Workspace creator with a platform account reaches the agents it
        # owns through the platform path (`agent_on_roster(include_owned=...)`).
        return WorkspacePrincipal(email=email, is_platform=bool(account))
    except Exception:  # noqa: BLE001
        logger.warning("room %s: could not rebuild the moderator's reach", room_id,
                       exc_info=True)
        return None


def _ask_waker(room_id: str, agent_name: str, actor_email: Optional[str]) -> Waker:
    seated = _seated_identity(room_id, actor_email)
    return Waker(kind="ask", identity=agent_name,
                 email=(actor_email or "").strip().lower() if seated else None,
                 reach_principal=_reach_principal(room_id))


def _decline(room_id: str, agent_name: str, reason: Optional[str]) -> RoomReturn:
    if reason:
        _post_system_safe(room_id, f"{agent_name} continues outside the room: {reason}.")
    return RoomReturn(RETURN_DECLINED)


async def return_ask_to_room(room_id: str, agent_name: str, *, ask_block: str,
                             request_text: str = "",
                             actor_email: Optional[str] = None) -> RoomReturn:
    """Continue an agent IN the room where it raised an ask that just ended
    (abilityai/trinity-enterprise#1135): a room turn through the engine, with
    the room's unread delta, gate-hold filter, prompt, transcript budget, wake
    cap, cursor and mention cascade, and ``ask_block`` (the ending, framed as
    data) as its content. The ending LINE is not posted here — the ending
    observer is its one writer.

    `RETURN_DECLINED` when nothing was spent — the room is closed or expired,
    the agent left, the room is over budget, the agent's own wake cap is spent,
    or a pull pilot's earlier turn holds the room lock; the room then says, in
    one clause, that the agent continues outside it (a cap adds that clause to
    its own line) and the caller runs today's wake. `RETURN_RAISED` when the
    room dispatch raised: a turn may have started, so the caller runs no
    ordinary wake now — but the wake is left re-offerable, so the agent's next
    start may wake it again. Never raises."""
    return await _room_return(room_id, agent_name, what="ask", block=ask_block,
                              request_text=request_text,
                              make_waker=lambda: _ask_waker(room_id, agent_name, actor_email))


async def _room_return(room_id: str, agent_name: str, *, what: str, block: str,
                       make_waker: Callable[[], Waker], request_text: str = "",
                       turn_lead: Optional[str] = None,
                       unseated_silently: bool = False) -> RoomReturn:
    """The one room-return turn behind `return_ask_to_room` and
    `return_gate_to_room`: the declines in their order, then one engine turn
    with ``block`` as its content. ``unseated_silently``: an agent with no
    participant row at all is declined with no line. Never raises."""
    try:
        room = db.get_room(room_id)
        if not room:
            return RoomReturn(RETURN_DECLINED)
        participant = db.get_participant(room_id, "agent", agent_name)
        if not participant and unseated_silently:
            return RoomReturn(RETURN_DECLINED)
        expires_at = room.get("expires_at")
        if room["status"] != "open" or (expires_at and expires_at <= utc_now_iso()):
            return _decline(room_id, agent_name, "the room is closed")
        if not participant or participant.get("left_at"):
            return _decline(room_id, agent_name, f"{agent_name} has left the room")
        over = _budget_exceeded_reason(room)
        if over:
            return _decline(room_id, agent_name,
                            "the room is over its message budget" if over == "max_messages"
                            else "the room is over its cost budget")
        # The cap is the agent's own sender budget in this room — never a
        # bystander's. A cap decline writes its own line, then says where the
        # agent continues.
        if not _apply_wake_cap(room_id, "agent", agent_name, [agent_name]):
            return _decline(room_id, agent_name, "its wake limit here is spent")
        out = await _wake_agent(make_waker(), room_id, agent_name, 0, ask_block=block,
                                ask_request_text=request_text, turn_lead=turn_lead)
    except Exception:  # noqa: BLE001 — the answer must never be lost to the room path
        logger.warning("room %s: the %s return for %s failed before a turn ran",
                       room_id, what, agent_name, exc_info=True)
        return RoomReturn(RETURN_DECLINED)
    if out == LOCK_BUSY:
        return _decline(room_id, agent_name, "it is still busy with an earlier turn here")
    if out == GATE_HELD:
        return RoomReturn(RETURN_HELD)
    if out == DISPATCH_RAISED:
        return RoomReturn(RETURN_RAISED)
    if out is None:
        return RoomReturn(RETURN_DECLINED)
    return RoomReturn(RETURN_RAN, out)


# trinity#4977: the room turn's lead when an AGENT's gated request, made from
# its own room turn, has an outcome (the ask return keeps its own lead).
GATE_RETURN_LEAD = (" A request you made in this room for a skill that needs approval has an "
                    "outcome; continue the work that was waiting on it.")


async def return_gate_to_room(room_id: str, agent_name: str, *, gate_block: str) -> RoomReturn:
    """Continue an AGENT in the room it was answering when it asked for a
    gated skill on another agent, now that the request has an outcome
    (trinity#4977): the ask return's room turn (`return_ask_to_room`) — the
    same declines and clauses, delta, gate-hold filter, budget, wake cap,
    cursor and mention cascade — with ``gate_block`` (a room-safe outcome,
    framed as data) as its content.

    The turn runs under a gate `Waker` that names nobody (so the room rule
    rates it as a shared person's) and adds nothing to the turn's gate scan
    beyond the shown delta. An agent with no seat in this room at all (a
    room-stamped delegated child) is declined silently: the room never had it
    as a participant. Never raises."""
    return await _room_return(
        room_id, agent_name, what="gate", block=gate_block, turn_lead=GATE_RETURN_LEAD,
        unseated_silently=True,
        make_waker=lambda: Waker(kind="gate", identity=agent_name,
                                 reach_principal=_reach_principal(room_id)))


def post_agent_gate_line(room_id: str, agent_name: str, text: str) -> bool:
    """One system line about a gated request an AGENT made from its turn in
    this room (trinity#4977), iff the room still exists and the agent has a
    seat in it (left or not): a room-stamped child that never sat here gets
    nothing. Never raises."""
    try:
        if not db.get_room(room_id) or not db.get_participant(room_id, "agent", agent_name):
            return False
        _post_system(room_id, text)
        return True
    except Exception:  # noqa: BLE001
        logger.warning("room %s: could not post %s's gated request line", room_id, agent_name,
                       exc_info=True)
        return False


# --- a gated request made in a room (trinity#4549) ----------------------------
#
# A room turn the skill gate held is decided later, by an approver outside the
# room, and the approved run is a separate execution. The gate tells the room
# through these: a line per decision, and the run's ending — its reply as the
# agent's own message, or one line. The room may hold external clients, so
# nothing here names a non-member or carries an internal error.

# Told to the approved run, beside the request (never inside it).
GATE_RUN_REPLY_LINE = ("This run carries out a request that was made in a room and approved. "
                       "Your final reply is posted into that room as your message, where every "
                       "participant reads it.")


def gate_run_framing(room_id: str) -> str:
    """The approved run's framing, derived from the room as it is now: the
    user-facing block when a client is seated (an unreadable room counts as
    one, the abilityai/trinity-enterprise#363 direction), plus the reply line. "" for a room that is
    gone — nothing will be posted. Never raises."""
    try:
        if not db.get_room(room_id):
            return ""
        user_facing = room_is_user_facing(db.list_participants(room_id))
    except Exception as e:  # noqa: BLE001
        logger.warning("room %s: read for the approved run's framing failed (%s) — "
                       "assuming a person is reading", room_id, e)
        user_facing = True
    parts = [build_user_facing_room_prompt()] if user_facing else []
    return "\n\n".join([*parts, GATE_RUN_REPLY_LINE])


def gate_decider(room_id: str, email: Optional[str]) -> Optional[str]:
    """Who decided a gated request, as the room may name them: their
    participant identity when seated here now, else None (the caller's role
    word). Never raises."""
    try:
        return _seated_identity(room_id, email)
    except Exception:  # noqa: BLE001
        logger.warning("room %s: could not read the decider's seat", room_id, exc_info=True)
        return None


def post_gate_line(room_id: str, text: str) -> bool:
    """One system line about a gated request, iff the room still exists (open
    or not: a decision is a record of what happened). Never raises."""
    try:
        if not db.get_room(room_id):
            return False
        _post_system(room_id, text)
        return True
    except Exception:  # noqa: BLE001
        logger.warning("room %s: could not post the gated request's line", room_id,
                       exc_info=True)
        return False


def gate_run_ending(room_id: str, agent_name: str, *, status: str, reply: str,
                    error: Optional[str]) -> Optional[Waker]:
    """The approved run ended. Returns the `Waker` to post ``reply`` under (as
    ``agent_name``'s message, `post_gate_run_reply`) when it should land in the
    room; otherwise posts the one line that says why it does not and returns
    None. A room that is gone gets nothing. Never raises."""
    try:
        room = db.get_room(room_id)
        if not room:
            return None
        if status == "success" and reply:
            participant = db.get_participant(room_id, "agent", agent_name)
            if not participant or participant.get("left_at"):
                _post_system(room_id, f"{agent_name}'s approved run finished, but {agent_name} "
                                      "has left the room; its reply was not posted.")
                return None
            # `post_message` checks the status only; the ask return checks
            # the clock too, and so does this.
            expires_at = room.get("expires_at")
            if room["status"] != "open" or (expires_at and expires_at <= utc_now_iso()):
                _post_system(room_id, f"{agent_name}'s reply arrived after the room closed "
                                      "and was not posted.")
                return None
            # The ent#1135 seam: the reply lands under the agent's own
            # membership; its @mentions are held to the moderator's reach.
            return Waker(kind="gate", identity=agent_name,
                         reach_principal=_reach_principal(room_id))
        if status == "cancelled":
            _post_system(room_id, f"{agent_name}'s approved run was stopped.")
            return None
        from services.channel_completion_report import person_safe_failure
        err = (error or "").strip()
        _post_system(room_id, f"{agent_name} could not complete the approved request"
                              + (f": {person_safe_failure(status, err)}" if err
                                 else " (no response)."))
    except Exception:  # noqa: BLE001
        logger.warning("room %s: could not report how %s's approved run ended", room_id,
                       agent_name, exc_info=True)
    return None


async def post_gate_run_reply(waker: Waker, room_id: str, agent_name: str, reply: str, *,
                              execution_id: Optional[str]) -> None:
    """Post the approved run's reply as ``agent_name``'s message, with what any
    engine reply sets in motion (the budget, the mention wakes, the chain depth).
    Run as its own task: a mention chain takes minutes. Never raises."""
    try:
        await post_message(waker, room_id, reply, _chain_depth=0,
                           _sender_override=("agent", agent_name), _execution_id=execution_id)
    except Exception as e:  # noqa: BLE001
        logger.warning("room %s: the approved reply of %s (execution %s) could not be posted",
                       room_id, agent_name, execution_id, exc_info=True)
        # `_post_system_safe`, with the insert off the loop (#4674) and the
        # broadcast on it (`_broadcast` needs the running loop).
        try:
            seq = await asyncio.to_thread(
                db.append_message, uuid.uuid4().hex, room_id, "system", None,
                f"{agent_name}'s reply could not be posted ({type(e).__name__}).", [], "system",
                None, utc_now_iso())
        except Exception:  # noqa: BLE001
            logger.warning("room %s: could not write the line for it either", room_id,
                           exc_info=True)
            return
        _broadcast("room_message", {"room_id": room_id, "seq": seq})
