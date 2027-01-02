"""Which tier is a running turn acting for? (trinity-enterprise#926)

An agent acts for whoever chats with it. When the person is only shared the
agent, the agent's own tools must not do for them what the API refuses them.
The guard hook in the agent image asks this question, per turn, before it lets
a file tool reach a path the shared policy keeps at owner tier or lets a shell
command run; the Gemini/Codex runtimes ask it before they start at all.

The answer comes from the execution row (who started the turn), never from the
agent: the hook identifies the turn by `TRINITY_EXECUTION_ID` in the claude
process's launch environment, which the agent cannot change once it is running.
The agent key's own reads start from the ledger instead (`running_reads_people`,
trinity-enterprise#875), so a header it omits or forges can only narrow them.
One read is decided from the header, by id only: the acting turn's own row and
the runs it started (`dependencies.acting_turn_reach`, #4173).

  owner    the person is the agent's owner or an admin, or the turn was started
           by something set up at owner tier (a schedule rates as its creator)
  share    anyone else, in one of two kinds:
             person   a person the agent is shared with
             visitor  a turn with no platform user that came in through a
                      door visitors arrive by (`VISITOR_TRIGGERS`): a channel
                      (Slack, Telegram, WhatsApp), a public link, a keyless MCP
                      connection, a paid call, an A2A call from outside the
                      platform, a skill run on a shared runner agent, whose
                      door matched no account (below)
  unknown  the execution does not exist, or belongs to another agent

The shell (and running on Gemini/Codex, which no hook can scope) is owner tier,
with one owner-controlled exception: visitors, by the per-agent guardrail
`visitor_shell` (default off, abilityai/trinity-enterprise#1624; off while the
setting cannot be read, trinity-enterprise#978). A shared person's turn never
gets it (ruling 2026-10-19). A visitor's turn cannot set up standing work
(work that later runs as the owner), whatever the switch says
(`restricts_standing_work`). With the switch on, though, a visitor can run
commands, and so can leave work behind (a process, or a run it starts on the
agent) that sets up standing work after the turn has ended.

A schedule run carries no `source_user_id`: the person behind it is the
schedule's creator (`agent_schedules.owner_id`). A share holder may create a
schedule (and mint its webhook), so rating every schedule run as `owner` would
let them run their own prompt as an owner-tier turn. The creator is rated like
any other person; one with no recorded creator is the owner's. A schedule that
cannot be read (gone, another agent's, or a failed read) has no known creator,
so the run fails closed to a shared `person` with no account: never a visitor,
whom `visitor_shell` would give the shell and the owner-tier routes (#4281).

The same holds for every other row that names nobody and did not come in
through a visitor's door: a turn the agent sent while acting for a person with
no account or for a visitor, a wake for an ask that recorded no turn, the
approved replay of a request held from such a turn, a trigger added later. Who
drove it cannot be told from the row, so it is a shared `person` with nobody
behind it. A visitor's own turn at the door keeps what `visitor_shell` gives
it; what that turn sends on does not.

A schedule run can also carry a person. A schedule's automatic retry
(`retry`, RETRY-001) copies the person of the run it retries (#1970) as a
record of who started the first attempt; it is rated as the schedule's own
run, so no retry has more access than the schedule's runs, whatever the
schedule holds by the time it is armed or fires. A Run now (`manual`) carries
the person who pressed it, and is rated as theirs, only when they started it
from the version they reviewed (`run_now_lifts`, `routers/schedules.py`); one
started without a reviewed version carries no person and is the schedule's
own run.

A Workspace turn carries no `source_user_id` either: it is stamped with the
signed-in person's email (`source_channel="portal"`). That email is the
platform's own record of who is chatting, so the turn is rated as that person —
the owner or an admin is `owner`, anyone else a shared `person`, never a
visitor. Only that channel's email counts: a public-link turn shares
`triggered_by="public"`, and a Workspace feedback filing writes the same
columns, so a row's email alone never names an account.

A Telegram or WhatsApp direct message, a public-link session and a keyless MCP
caller are rated as the account their door matched (abilityai/trinity-enterprise#1625).
Each door decides at dispatch, right after its own access gate, through
`door_match`: the address it verified (a Telegram or WhatsApp `/login` code, a
public link's confirmed code, the keyless sign-in code) names an active
account that is the agent's owner, an admin, a person it is shared with, or —
when a private module answers through `register_person_match_provider` — a
person seated on it. The door records that account on the row
(`source_matched_user_id`); only those doors write it, and it counts only on
their triggers. The row is then rated live as that account by `_person_tier`,
as every other turn of theirs is: the owner or an admin is `owner`, a seated
person with reach `(owner, seat, P)` (below), anyone else a shared `person`. An account
suspended or deleted since rates a shared person with nobody behind it, and a
share removed mid-turn leaves a shared person: never a visitor, whom
`visitor_shell` may give the shell. No match — a Slack sender known by the
profile address only (the workspace's word, not a code the platform sent), a
group or a Slack channel, an anonymous link, an address with no account or no access — is a
visitor, as before.

A room turn is rated the same way (trinity-enterprise#1392). The room stamps
its row with the person whose post started the turn: `source_user_id` for a
signed-in platform person, else the verified email of a Workspace participant
(`source_channel="room"`). An agent's reply that wakes the next agent carries
the same person, and an agent posting with its own key carries the person of
the turn it is acting in. A room row that names nobody (the engine continuing
an ask whose answerer is not seated) is a shared person with no account. A
room turn is never a visitor: anyone in a room is someone the platform knows.

A voice tool turn (the Agent Detail voice session and a phone call) runs under
its own row, stamped with the person who started the call, and is rated as
that person.

Two more answers are `owner` with a kind, so the person stays on record
(trinity-enterprise#1148):

  member     a private module may rate a person the owner of ONE agent, the one
             created for them, through `register_person_tier_provider`. Without
             a registered provider nothing changes. The person's reach on every
             other agent is what it was.
  delegated  a turn another agent dispatched (`source_agent_name` set) for a
             person P who cannot open this agent at all runs at this agent's
             own tier: the callee does the hub's work, and P only ever drove the
             caller's prompt. Bounded by a clamp: only when the calling agent's
             owner is this agent's recorded owner (an admin's role does not
             count, below), so a share holder on A never gets more on B than
             A's owner has there. P who CAN open this agent
             keeps P's own tier here. A self-call (caller == this agent) is
             never delegation: it rates P's own tier here. Every lookup fails
             closed to `share`.

An admin's role is the admin's own (abilityai/trinity-enterprise#1857). A row
sent with an AGENT's key carries the key owner's id, so an admin's agent used to
get the owner tier on every agent it called. On such a row an admin counts as
anyone else: owner tier only on an agent they are the recorded owner of. The key
on the row decides (`_sent_with_an_agents_key`), not the caller's name.

A third `owner` answer keeps the person on record (trinity-enterprise#1318):

  seat       a private module may answer that a person is seated on THIS agent,
             through `register_seat_reach_provider`, asked with (person, agent)
             only. While the owner leaves the per-agent guardrail
             `primary_reach` on (the default) and the person can open the
             agent, their turn is `(owner, seat, P)`: the shell, the owner's
             MCP servers, a Gemini/Codex turn, on every hop. That is what the
             container asks about. What the agent's KEY reaches on the platform
             stays the person's (`held_to_person`, `restricts_owner_tier`,
             `restricts_standing_work`): no owner-tier route, no standing
             work, reads narrowed to them.
             Without a provider nothing changes; every lookup fails closed.

A turn such an answer dispatches carries that person forward
(`turn_origin_user_id`), and each agent it reaches rates them again.

A continuation stands as the turn it continues (trinity-enterprise#1225). Four
turns the platform dispatches carry nobody on the row because no person wrote
them: `caller_wake` (a delegated run ended), `operator_response` (an ask was
answered), `operator_ending` (an ask was cancelled or expired) and `skill_gate`
(a gated request was decided). Each names the turn it continues
(`continues_execution_id`) and is rated exactly as that turn: tier, kind and
person. The link is written only by the platform (`continuation_origin`), and
only for a turn that was RUNNING on the same agent when it was recorded; an
agent-written id never becomes one. A link that cannot be followed (the turn
was pruned, or is another agent's) rates a shared person with nobody behind it:
no shell, no reads. A row with no link names nobody, and is rated the same way.
A delegated callee
row also records its caller's turn (the turn its wake continues), but only a
continuation trigger follows the link: a callee is rated by the delegation rule.

An approval is not a continuation (trinity-enterprise#1437). When the agent's
owner or an admin approves an action the agent proposed in a turn that cannot run
it, the platform dispatches `approved_action`: a new turn whose row names the
approver (`source_user_id`) and no link, so it is rated by `_person_tier` as
theirs, like a turn they start. Nothing here rates a continuation above its
origin. `owner_tier_person` is the approver check; the rule lives in
`services/approver_run_service.py`.

What tier a schedule's runs get, and why, has one home: `schedule_run_tier`
(#4281). `turn_actor` reads its tier half, so the turn's rating and every
schedule read agree. The cause is a separate, total function that the fences
never call: the fences run `turn_actor` on every agent-key request, and a new
lookup that can raise must not become a 500 there.
"""
import logging
import unicodedata
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, Iterable, NamedTuple, Optional, Tuple

from config import CHAT_LINK_MATCH_MAX_AGE_DAYS, PORTAL_SOURCE_CHANNEL, ROOM_SOURCE_CHANNEL
from utils import request_memo
from utils.helpers import parse_iso_timestamp
from utils.person_label import recorded_email
from utils.sign_in_token import is_sign_in_grant

logger = logging.getLogger(__name__)

OWNER = "owner"
SHARE = "share"
UNKNOWN = "unknown"

PERSON = "person"
VISITOR = "visitor"
# Kinds of an OWNER answer that is a person's by rule (trinity-enterprise#1148):
# the consumers (the guard hook, the runtime gate) read `tier` and `shell` and
# map any kind but `person`/`visitor` to None, so these change nothing there.
MEMBER = "member"
DELEGATED = "delegated"
# trinity-enterprise#1318: a person an optional module seats on the agent, while
# the owner leaves `primary_reach` on. Owner tier for what the container asks
# (the shell, the owner's MCP servers, a non-Claude runtime); the agent key's
# platform reach stays the person's (`held_to_person`).
SEAT = "seat"

# Every execution-row column `turn_actor`, `persons_conversation_turn` and
# `only_reader` read.
# `db.get_running_turn_attribution` (the ledger path) must select each of them,
# or a turn rates differently from the ledger than from its own row;
# `test_ent1148_ledger_columns_guard.py` holds the SELECT to this tuple.
# `db.get_turn_attribution` selects them too.
LEDGER_COLUMNS = (
    "id", "agent_name", "source_user_id", "schedule_id", "triggered_by",
    "source_channel", "source_user_email", "source_agent_name",
    "continues_execution_id", "source_mcp_key_id", "source_matched_user_id",
    "source_channel_chat_id",
)
# What `_rated_rows` leaves out of its memo's key: which run, and which
# conversation. No rating reads either.
_NOT_RATED_BY = frozenset({"id", "source_channel_chat_id"})

# Platform turns that continue another turn's work and are rated as it
# (trinity-enterprise#1225). Each producer's trigger name, spelled here so this
# module imports none of them.
CONTINUATION_TRIGGERS = frozenset({
    "caller_wake",        # caller_wake_service.TRIGGERED_BY_CALLER_WAKE
    "operator_response",  # operator_resume_service.TRIGGERED_BY
    "operator_ending",    # operator_resume_service.TRIGGERED_BY_ENDING
    "skill_gate",         # skill_gate_service.SKILL_GATE_TRIGGER
})
# A link is recorded at its root (`continuation_origin`), so one hop is the
# rule; the bound only stops a hand-written row from looping.
_MAX_CONTINUATION_HOPS = 4
# The link a producer records when the turns it continues disagree (one ending
# for asks raised by different turns): it names no execution, so the
# continuation rates fail closed.
NO_SINGLE_ORIGIN = "no-single-origin"

# Turns with no platform user that only something set up at owner tier starts.
# A schedule-backed row (schedule, webhook, retry, validation, manual) is rated
# by the schedule's creator first, below; these are what is left. `self_task` is
# not here: a self-task row carries its caller, and a row that does not (sent
# while acting for a person with no account, or for a visitor) must not read as
# the owner's; it is a shared person with nobody behind it.
OWNER_CONFIGURED_TRIGGERS = frozenset({
    "schedule", "system", "reminder", "loop", "validation", "webhook", "manual", "event",
    # trinity-enterprise#1236: the project steward wake runs only on an agent
    # whose owner consented to it stewarding the project and turned autonomy on.
    "project_steward",
})

# The `schedule_id` of a run that belongs to no schedule (reminders, replays):
# there is no creator to look up.
_NO_SCHEDULE_IDS = frozenset({"", "__manual__"})

# A schedule's automatic retry (RETRY-001). The scheduler is its only writer.
SCHEDULE_RETRY_TRIGGER = "retry"

VISITOR_SHELL_KEY = "visitor_shell"
# trinity-enterprise#1318: the owner's per-agent switch for a seated person's
# reach (default on). The stored key keeps its first name; the kind and the
# reason on the wire are seat-neutral, so widening who is seated renames nothing.
SEAT_REACH_KEY = "primary_reach"
SEAT_REACH_OFF = "seat_reach_off"
# Why a turn with the shell does not run at all (trinity-enterprise#1636): the
# owner keeps files or tools for themselves, and nothing in this agent's runtime
# can hold a turn to that.
DENIED_ACCESS = "denied_access"

# Surfaces whose `source_user_email` the platform wrote from a person it
# authenticated, so the email may be read as an account: a Workspace thread and
# a room (trinity-enterprise#1392). Every other row's email is what a visitor
# typed or a channel reported.
_PERSON_EMAIL_CHANNELS = frozenset({PORTAL_SOURCE_CHANNEL, ROOM_SOURCE_CHANNEL})

# The doors that may record the account their verified address matched
# (abilityai/trinity-enterprise#1625): a channel direct message (the trigger is the
# channel), a public-link session (`public`) and a keyless MCP caller (`mcp`).
# `source_matched_user_id` is read only on these triggers.
DOOR_TRIGGERS = frozenset({"slack", "telegram", "whatsapp", "public", "mcp"})

# The doors visitors arrive by: the doors above, a paid call (`paid`), an A2A
# call from outside the platform (`a2a`, an x402 payer or an AAuth peer) and a
# skill run (`skill_run`, abilityai/trinity-enterprise#1766: the platform's own
# dispatch of a permitted library skill onto a shared runner agent for a calling
# agent; only that dispatch writes the label, and it matches no account). A row
# that names nobody is a visitor's only on one of these. Every other such row (a
# turn the agent sent while acting for someone, a direct task to the runner sent
# for a visitor, a wake that recorded no turn, a trigger added later) is a
# shared person with nobody behind it: `visitor_shell` is the owner's choice for
# the people at these doors, not for work nobody can attribute.
SKILL_RUN_TRIGGER = "skill_run"
VISITOR_TRIGGERS = DOOR_TRIGGERS | frozenset({"paid", "a2a", SKILL_RUN_TRIGGER})

# The key scopes that are not an agent's (`_sent_with_an_agents_key`): a
# person's own key, and the system agent's, which acts on the whole fleet.
_NOT_AN_AGENTS_KEY = frozenset({"user", "system"})


def _user_tier(db, user_id, agent_name: str, *, by_agent: bool = False) -> str:
    """Owner tier for the agent's owner and for an admin. `by_agent`: an agent
    acts with this person's id, not the person. Then only the agent's RECORDED
    owner counts: an admin's role is theirs, not their agents'
    (abilityai/trinity-enterprise#1857). `can_user_share_agent` answers True
    for an admin too, so it cannot be asked here."""
    try:
        user = db.get_user_by_id(int(user_id))
    except (TypeError, ValueError):
        user = None
    if not user:
        return SHARE
    if by_agent:
        owner = _int_or_none(_field(db.get_agent_owner(agent_name) or {}, "owner_id"))
        return OWNER if owner is not None and owner == _int_or_none(user_id) else SHARE
    if user.get("role") == "admin":
        return OWNER
    if db.can_user_share_agent(user.get("username") or "", agent_name):
        return OWNER
    return SHARE


# --- the person-tier provider (an optional private module's answer) ---------

PersonTierProvider = Callable[[object, int, str], bool]

_person_tier_provider: Optional[PersonTierProvider] = None


def register_person_tier_provider(provider: PersonTierProvider) -> None:
    """Register the one provider that may rate a person the owner of an agent
    created for them: `provider(db, user_id, agent_name) -> bool`. Last
    registration wins (a reload re-registers). Only a strict `True` elevates;
    a provider that raises rates nobody."""
    global _person_tier_provider
    _person_tier_provider = provider


def clear_person_tier_providers() -> None:
    global _person_tier_provider, _seat_reach_provider
    _person_tier_provider = None
    _seat_reach_provider = None


# --- the seat-reach provider (trinity-enterprise#1318) ------------------------
#
# A second slot, not a second registration on the one above: that slot is the
# member module's, single and last-wins. Same contract: the provider is asked
# ONLY about (person, this agent), never which agent called, so a permission
# between two agents never decides reach; only a strict `True` counts, and a
# raise counts as no seat.

_seat_reach_provider: Optional[PersonTierProvider] = None


def register_seat_reach_provider(provider: PersonTierProvider) -> None:
    """Register `provider(db, user_id, agent_name) -> bool`: is this person
    seated on this agent in a way that makes it work in full for them? Last
    registration wins. Which seats count is the provider's answer alone."""
    global _seat_reach_provider
    _seat_reach_provider = provider


def _holds_seat(db, user_id: int, agent_name: str) -> bool:
    provider = _seat_reach_provider
    if provider is None:
        return False
    # A request that rates many rows of one creator (`RunTierLookups`) asks once.
    memo = getattr(db, "seat_answers", None)
    key = (user_id, agent_name)
    if isinstance(memo, dict) and key in memo:
        return memo[key]
    try:
        answer = provider(db, user_id, agent_name) is True
    except Exception:  # noqa: BLE001 - fail closed: an unreadable answer elevates nobody
        answer = False
    if isinstance(memo, dict):
        memo[key] = answer
    return answer


def seat_reach_setting(db, agent_name: str) -> Optional[bool]:
    """The owner's switch for a seated person: True (on, or simply not set),
    False (the owner turned it off), None when it cannot be read.

    Unreadable is the read raising, a stored value that is not an object, or a
    `primary_reach` that is not true or false: no reach for that turn, logged,
    as for `visitor_shell` (ruling 2026-11-25). It is not False: nobody turned
    anything off, and a refusal must not say so. Never raises."""
    try:
        config = db.get_guardrails_config(agent_name, strict=True)
    except Exception as exc:  # noqa: BLE001 - unreadable: fail closed
        reason = type(exc).__name__
    else:
        if config is None:
            return True
        if not isinstance(config, dict):
            reason = "not_an_object"
        else:
            value = config.get(SEAT_REACH_KEY, True)
            if isinstance(value, bool):
                return value
            reason = "not_a_boolean"
    logger.warning(f"event=seat_reach_unreadable agent={agent_name} reason={reason} reach=off")
    return None


def _opens_agent(db, user_id: int, agent_name: str) -> bool:
    """Is this a live person who can open the agent (admin, owner, shared)?
    A seat is a relationship, not access: one left behind after the agent was
    unshared, or held by a suspended account, gives nothing. Fails closed."""
    try:
        user = db.get_user_by_id(user_id)
        if not user or user.get("suspended_at"):
            return False
        username = user.get("username")
        return bool(username) and db.can_user_access_agent(username, agent_name) is True
    except Exception:  # noqa: BLE001 - fail closed: an unreadable answer elevates nobody
        return False


def _is_system_agent(db, agent_name: str) -> bool:
    """Is this the built-in system agent? Its key is `system` scope: it passes
    the admin gates and no turn fences it (`dependencies.restricted_agent_turn`
    holds agent-scoped keys only), so a turn with the shell there reads an
    admin-equivalent key. A seat on it gives nothing (trinity-enterprise#1318).
    Fails closed: only an explicit False says it is an ordinary agent."""
    try:
        return db.is_system_agent(agent_name) is not False
    except Exception:  # noqa: BLE001 - fail closed: an unreadable answer elevates nobody
        return True


def _seated_person(db, user_id: int, agent_name: str) -> bool:
    """Seated on this agent, able to open it, and the agent is one a seat
    counts on. Cheapest first: a person with no seat costs the provider's one
    answer."""
    return (_holds_seat(db, user_id, agent_name) and _opens_agent(db, user_id, agent_name)
            and not _is_system_agent(db, agent_name))


def _seat_gives_reach(db, user_id: int, agent_name: str) -> bool:
    """The seat rule: the provider's yes, the owner's switch on, a live person
    who can open the agent, and never on the system agent. Never raises."""
    return (_holds_seat(db, user_id, agent_name)
            and seat_reach_setting(db, agent_name) is True
            and _opens_agent(db, user_id, agent_name)
            and not _is_system_agent(db, agent_name))


def seat_reach_off(db, agent_name: str, person) -> bool:
    """Is `person` seated here and held at share tier only because the owner
    turned `primary_reach` off? Chooses a refusal's words, never whether to
    refuse; True only for a switch that reads an explicit False."""
    person = _int_or_none(person)
    if person is None or not _seated_person(db, person, agent_name):
        return False
    return seat_reach_setting(db, agent_name) is False


def seat_reach_view(db, agent_name: str, user_id) -> Optional[bool]:
    """What a person's seat gives them on this agent, for their own view of it
    (trinity-enterprise#1621): True while their own turn here is rated
    `(owner, seat, them)`; False while they are seated and rated a shared
    person only because the owner's switch reads off; None for anyone else
    (the owner, an admin, a person a provider rates owner, a seat that gives no
    reach, a person who cannot open the agent, the built-in system agent) and
    whenever an answer cannot be read. It shows; it never decides a turn.
    Never raises."""
    person = _int_or_none(user_id)
    if person is None:
        return None
    try:
        tier, kind, _ = _person_tier(db, person, agent_name)
        if (tier, kind) == (OWNER, SEAT):
            return True
        if tier == SHARE and seat_reach_off(db, agent_name, person):
            return False
    except Exception:  # noqa: BLE001 - an unreadable answer shows nothing
        return None
    return None


def owner_keeps_view(db, agent_name: str, user_id) -> Optional[bool]:
    """Does the agent's owner keep files or tools from this person, for their
    own view of it (trinity-enterprise#1636)? A person with no account
    (`user_id` None) is a client. None when it cannot be read: it shows, it
    never decides a turn. Never raises."""
    try:
        tier, kind, _ = _person_tier(db, user_id, agent_name) if user_id is not None else (SHARE, PERSON, None)
        return held_to_a_list(db, agent_name, tier, kind)
    except Exception:  # noqa: BLE001 - an unreadable answer shows nothing
        return None


def held_to_person(tier: str, kind: Optional[str]) -> bool:
    """Does the agent key's platform reach stay a person's during this turn:
    its reads narrowed to them? Every share turn, and a seated person's
    (trinity-enterprise#1318, merge-train ruling 2026-11-21): the seat opens
    what the agent does inside its container, never what its key reads.

    Strict on purpose. It also GRANTS (the by-id reads of
    `dependencies.acting_turn_reach`), so an unknown tier must not pass it."""
    return tier == SHARE or (tier == OWNER and kind == SEAT)


def reads_as_person(tier: str, kind: Optional[str]) -> bool:
    """Does the agent's key read runs as this turn's person? Every share turn,
    and every turn at the owner's tier that is a person's by rule: a member's, a
    delegated one, a seated person's. Never the owner's own, which reads all.

    For the key's reads of runs; waking a caller and an admin's role still read
    `held_to_person`. As strict: a tier that is neither the owner's nor a share
    never passes, for this grants too (`dependencies.acting_turn_reach`)."""
    return tier == SHARE or (tier == OWNER and kind is not None)


def _provider_rates_owner(db, user_id: int, agent_name: str) -> bool:
    provider = _person_tier_provider
    if provider is None:
        return False
    try:
        return provider(db, user_id, agent_name) is True
    except Exception:  # noqa: BLE001 - fail closed: an unreadable answer elevates nobody
        return False


# --- the run-step provider (an optional private module's answer) -------------
#
# An edition module that runs a declared sequence of dispatched steps writes
# each step's execution row with `triggered_by=RUN_STEP_TRIGGER` and no
# `source_user_id`. Such a step runs at its agent's own tier, but only when the
# registered provider confirms the row is a live step it dispatched: with no
# provider (an OSS build), a provider that answers anything but True, or one
# that raises, the row names nobody and came through no visitor's door, so it
# rates a shared person with nobody behind it. The trigger is not in
# `OWNER_CONFIGURED_TRIGGERS` on purpose: its owner tier is never a label.

RUN_STEP_TRIGGER = "run_step"

RunStepProvider = Callable[..., bool]
_run_step_provider: Optional[RunStepProvider] = None


def register_run_step_provider(provider: RunStepProvider) -> None:
    """Register `provider(db, agent_name, execution) -> bool`. The last
    registration wins."""
    global _run_step_provider
    _run_step_provider = provider


def clear_run_step_provider() -> None:
    global _run_step_provider
    _run_step_provider = None


def _run_step_confirmed(db, agent_name: str, execution) -> bool:
    provider = _run_step_provider
    if provider is None:
        return False
    try:
        return provider(db, agent_name, execution) is True
    except Exception:  # noqa: BLE001 — fail closed: a shared person, nobody behind it
        logger.warning("[turn_tier] run-step provider failed; rating as a shared person", exc_info=True)
        return False


# --- the person-match provider (an optional private module's answer) --------

PersonMatchProvider = Callable[[object, int, str], bool]

_person_match_provider: Optional[PersonMatchProvider] = None


def register_person_match_provider(provider: PersonMatchProvider) -> None:
    """Register the one provider that may count a person seated on an agent as
    a match for a door's verified address (abilityai/trinity-enterprise#1625):
    `provider(db, user_id, agent_name) -> bool`. Last registration wins. Only a
    strict `True` matches; a provider that raises matches nobody. It decides
    only whether the person is matched; the tier is `_person_tier`'s."""
    global _person_match_provider
    _person_match_provider = provider


def clear_person_match_providers() -> None:
    global _person_match_provider
    _person_match_provider = None


def _provider_matches(db, user_id: int, agent_name: str) -> bool:
    provider = _person_match_provider
    if provider is None:
        return False
    try:
        return provider(db, user_id, agent_name) is True
    except Exception:  # noqa: BLE001 - fail closed: an unreadable answer matches nobody
        return False


# A door with no chat link (a public-link session, a keyless MCP connection):
# its proof ends with the session or the connection, so no age rule applies.
_NO_CHAT_LINK = object()


def _as_utc(value) -> Optional[datetime]:
    """A stored time as an aware UTC datetime, or None when it cannot be read.
    ISO-Z, `+HH:MM` and naive values (read as UTC) are all stored; they are
    compared as times, never as text (Invariant #16)."""
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value.strip():
        try:
            moment = parse_iso_timestamp(value.strip())
        except (ValueError, TypeError, OverflowError):
            return None
    else:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _chat_link_vouches(link_verified_at, account_created_at) -> bool:
    """A chat link names an account only while its `/login <code>` is strictly
    under CHAT_LINK_MATCH_MAX_AGE_DAYS old, and never an account created after
    the code was redeemed (abilityai/trinity-enterprise#1625). A missing,
    unreadable or future `verified_at`, or an unreadable `created_at`, vouches
    for nobody."""
    verified = _as_utc(link_verified_at)
    created = _as_utc(account_created_at)
    if verified is None or created is None:
        return False
    age = datetime.now(timezone.utc) - verified
    if age < timedelta(0) or age >= timedelta(days=CHAT_LINK_MATCH_MAX_AGE_DAYS):
        return False
    return created <= verified


# Why `door_match_detail` matched nobody (abilityai/trinity-enterprise#1631).
NO_ADDRESS = "no_address"
NO_ACCOUNT = "no_account"      # none, or a suspended one
STALE_LINK = "stale_link"      # the chat link is too old, or older than the account
NO_ACCESS = "no_access"


def door_match(db, agent_name: str, email: Optional[str], *,
               link_verified_at=_NO_CHAT_LINK) -> Optional[int]:
    """The account a door's verified address is rated as on `agent_name`, or
    None (abilityai/trinity-enterprise#1625).

    Called by a door at dispatch, after its own access gate, with the address
    it verified: never a typed or asserted one. The address names an account
    (case and surrounding space ignored; nothing else is folded), the account
    is not suspended, and it is the agent's owner, an admin or a person it is
    shared with (`email_has_agent_access`), or the registered provider says it
    is seated on the agent. Anything else is None: the turn stays a visitor.

    `link_verified_at`: the channel router passes it for every channel turn,
    the chat link's `verified_at` as its adapter read it (None when there is
    none). It then must be under CHAT_LINK_MATCH_MAX_AGE_DAYS old and not
    older than the account (`_chat_link_vouches`), or nobody is matched. A
    public-link session and a keyless MCP connection leave it out.

    A lookup that fails raises: the door refuses the turn, since neither a
    visitor (who may hold the shell) nor a match is safe to assume."""
    return door_match_detail(db, agent_name, email, link_verified_at=link_verified_at)[0]


def door_match_detail(db, agent_name: str, email: Optional[str], *,
                      link_verified_at=_NO_CHAT_LINK) -> Tuple[Optional[int], Optional[str]]:
    """`(account, None)` or `(None, why nobody was matched)`: `door_match` for
    a door that tells the person what to do next
    (abilityai/trinity-enterprise#1631). The reason is for the sender's own
    reply; it never widens a match."""
    if not isinstance(email, str):
        return None, NO_ADDRESS
    address = email.strip().lower()
    if "@" not in address:
        return None, NO_ADDRESS
    user = db.get_user_by_email(address)
    person = _int_or_none((user or {}).get("id"))
    if person is None or user.get("suspended_at"):
        return None, NO_ACCOUNT
    if link_verified_at is not _NO_CHAT_LINK and not _chat_link_vouches(
            link_verified_at, user.get("created_at")):
        return None, STALE_LINK
    if db.email_has_agent_access(agent_name, address):
        return person, None
    if _provider_matches(db, person, agent_name):
        return person, None
    return None, NO_ACCESS


def _sent_with_an_agents_key(db, execution) -> bool:
    """Was this row sent with an agent's key (abilityai/trinity-enterprise#1857)?

    The key decides, never `source_agent_name`: the caller can leave that name
    out, and an event delivery or a person's reminder carries one no agent's
    key sent. A revoked key still says whose it was. A key that is gone, cannot
    be read or has a scope not known here counts as an agent's: the answer only
    takes an admin's role away. A sign-in grant is a person's."""
    key_id = _field(execution, "source_mcp_key_id")
    if not key_id or is_sign_in_grant(key_id):
        return False
    try:
        return db.get_mcp_key_scope(key_id) not in _NOT_AN_AGENTS_KEY
    except Exception:  # noqa: BLE001 - fail closed
        logger.warning("[ent#1857] could not read whose key started a turn", exc_info=True)
        return True


def _is_admin(db, user_id) -> bool:
    uid = _int_or_none(user_id)
    user = db.get_user_by_id(uid) if uid is not None else None
    return bool(user) and user.get("role") == "admin"


def _person_tier(db, user_id, agent_name: str, *,
                 by_agent: bool = False) -> Tuple[str, Optional[str], Optional[int]]:
    """(tier, kind, person) for a person's turn: the owner or an admin first
    (`(owner, None, None)`, as before), then the registered provider's member,
    then a seated person while the owner leaves `primary_reach` on
    (trinity-enterprise#1318), else a shared person. Every turn and every hop
    is rated here, so a seated person's direct turn, their Workspace turn, a run
    of their schedule and a call another agent makes during their turn all get
    the same answer. `by_agent` (see `_user_tier`) leaves the admin role out; a
    member's and a seated person's answer is the same either way."""
    if _user_tier(db, user_id, agent_name, by_agent=by_agent) == OWNER:
        return OWNER, None, None
    person = _int_or_none(user_id)
    if person is not None and _provider_rates_owner(db, person, agent_name):
        return OWNER, MEMBER, person
    if person is not None and _seat_gives_reach(db, person, agent_name):
        return OWNER, SEAT, person
    return SHARE, PERSON, person


def _delegation_runs_as_owner(db, agent_name: str, execution, person: Optional[int]) -> bool:
    """Rule A with its clamp: a row another agent dispatched for `person`, who
    cannot open `agent_name` at all, runs at this agent's own tier — when the
    calling agent's owner is this agent's recorded owner. An admin's role does
    not count, on either side (abilityai/trinity-enterprise#1857): not for the
    calling agent's owner, and not for `person`, whom the role would let open
    every agent, so an admin's chain would end below anyone else's. Every
    lookup fails closed.
    A self-call (the caller IS this agent) is never delegation: the person
    keeps their own tier here, so a self fan-out never rates above share."""
    caller = _field(execution, "source_agent_name")
    if not isinstance(caller, str) or not caller.strip() or person is None:
        return False
    if caller == agent_name:
        return False
    try:
        user = db.get_user_by_id(person)
    except Exception:  # noqa: BLE001
        user = None
    username = (user or {}).get("username") if isinstance(user, dict) else getattr(user, "username", None)
    if not username:
        return False
    try:
        # An admin gets here only on a row an agent's key sent, and not as this
        # agent's owner: what is left is a share.
        opens = (db.is_agent_shared_with_user(agent_name, username)
                 if _field(user, "role") == "admin"
                 else db.can_user_access_agent(username, agent_name))
    except Exception:  # noqa: BLE001 - fail closed: an unreadable answer keeps the person's tier
        return False
    if opens is not False:
        return False
    try:
        caller_owner = _field(db.get_agent_owner(caller), "owner_id")
    except Exception:  # noqa: BLE001
        return False
    if caller_owner is None:
        return False
    return _user_tier(db, caller_owner, agent_name, by_agent=True) == OWNER


def _int_or_none(value) -> Optional[int]:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _field(execution, name: str):
    if isinstance(execution, dict):
        return execution.get(name)
    return getattr(execution, name, None)


def _rating_person(execution):
    """The `source_user_id` a row is rated by: the column, except on a
    schedule's retry, which is rated as that schedule's own run (None). The
    retry keeps the person of the run it retries as attribution only (#1970)."""
    uid = _field(execution, "source_user_id")
    if uid is None:
        return None
    if (_field(execution, "triggered_by") or "").lower() == SCHEDULE_RETRY_TRIGGER:
        sid = _field(execution, "schedule_id")
        if isinstance(sid, str) and sid not in _NO_SCHEDULE_IDS:
            return None
    return uid


def _schedule_of(db, agent_name: str, execution):
    """`(has_schedule, schedule-or-None)` for a run's schedule on `agent_name`."""
    sid = _field(execution, "schedule_id")
    if not isinstance(sid, str) or sid in _NO_SCHEDULE_IDS:
        return False, None
    try:
        schedule = db.get_schedule(sid)
    except Exception:  # noqa: BLE001 — fail closed: an unreadable schedule rates as share
        schedule = None
    if schedule is None or _field(schedule, "agent_name") != agent_name:
        return True, None
    return True, schedule


# --- what tier a schedule's runs get, and why (#4281) ---------------------------

# Why a schedule's runs have the tier they have. Owner tier:
CREATOR_OWNER_TIER = "creator_owner_tier"      # the creator is an admin or the agent's owner
NO_RECORDED_CREATOR = "no_recorded_creator"    # `owner_id` is NULL (no live row has one)
CREATOR_SEATED = "creator_seated"              # the creator is seated here (trinity-enterprise#1623)
# A shared person:
CREATOR_NOT_OWNER_TIER = "creator_not_owner_tier"  # the creator is someone else
AGENT_HAS_NO_OWNER = "agent_has_no_owner"      # no owner on record (its user row is gone)
# A seated creator held back only by the owner's switch (`SEAT_REACH_OFF`, the
# same code a turn's refusal carries; trinity-enterprise#1623).
# The creator can no longer open the agent (unshared, suspended): its runs are
# refused at dispatch (trinity-enterprise#1623), so this one does not run at all.
CREATOR_LOST_ACCESS = "creator_lost_access"
CREATOR_MISSING = "creator_missing"            # no user row for the creator: refused at dispatch too
SCHEDULE_UNREADABLE = "schedule_unreadable"    # run time only: the schedule cannot be read
# The cause could not be looked up. The tier is computed without it and stands.
CAUSE_UNKNOWN = "unknown"

# What fixes a shared-person rating: the agent's owner or an admin takes the
# schedule over (`POST …/schedules/{id}/take-over`). An agent with no owner on
# record 404s every owner route, admins included, so only restoring its owner
# helps there.
REMEDY_TAKE_OVER = "take_over"
REMEDY_REPAIR_AGENT_OWNER = "repair_agent_owner"
_REMEDIES = {
    CREATOR_NOT_OWNER_TIER: REMEDY_TAKE_OVER,
    CREATOR_MISSING: REMEDY_TAKE_OVER,
    CREATOR_LOST_ACCESS: REMEDY_TAKE_OVER,
    SEAT_REACH_OFF: REMEDY_TAKE_OVER,
    AGENT_HAS_NO_OWNER: REMEDY_REPAIR_AGENT_OWNER,
}

SCHEDULE_LABEL_MAX = 80   # a schedule name, as the hook may show it to the model
CREATOR_LABEL_MAX = 64    # a creator's name, as the hook may show it to the model
READ_LABEL_MAX = 254      # a creator's name on a schedule read (an email username fits)


class RunTier(NamedTuple):
    """What tier a schedule's runs get, and why.

    `kind` is `person` for a share tier, `member` for an owner tier the
    registered provider gives (trinity-enterprise#1148), `seat` for a seated
    creator (trinity-enterprise#1318), and None for the owner's own. `creator_id` is the schedule's `owner_id` (None when it has
    none, or the schedule could not be read), on an owner row too: it names the
    creator, not the person a turn is for, which `turn_actor` keeps None on the
    owner's own row."""
    tier: str
    kind: Optional[str]
    cause: str
    creator_id: Optional[int]


def _schedule_tier(db, agent_name: str, schedule) -> Tuple[str, Optional[str], Optional[int]]:
    """The tier half of `schedule_run_tier`: `(tier, kind, creator id)`.

    The one place the creator rule lives; `turn_actor` reads it. It raises when
    a lookup raises, as `turn_actor` always has."""
    if schedule is None or _field(schedule, "agent_name") != agent_name:
        # No known creator: a shared person, never a visitor (#4281).
        return SHARE, PERSON, None
    creator = _field(schedule, "owner_id")
    if creator is None:
        # No recorded creator: the owner's alone (the webhook rule, ent#875).
        return OWNER, None, None
    # trinity-enterprise#1623: a suspended creator who is not the agent's owner
    # rates as a shared person whatever their role, so the read says the
    # schedule does not run and offers the take-over (dispatch refuses it).
    if _suspended_non_owner(db, creator, agent_name):
        return SHARE, PERSON, _int_or_none(creator)
    # Rated like any other person: the owner or an admin, then the registered
    # provider's member (trinity-enterprise#1148), else a shared person.
    tier, kind, _ = _person_tier(db, creator, agent_name)
    return tier, kind, _int_or_none(creator)


def _owns(db, user, agent_name: str) -> bool:
    owner = db.get_agent_owner(agent_name)
    return bool(owner) and owner.get("owner_username") == user.get("username")


def _suspended_non_owner(db, creator, agent_name: str) -> bool:
    """A suspended account that does not own `agent_name` (an admin or a
    member included). Raises when a lookup raises, like `_schedule_tier`."""
    uid = _int_or_none(creator)
    user = db.get_user_by_id(uid) if uid is not None else None
    return bool(user) and bool(user.get("suspended_at")) and not _owns(db, user, agent_name)


def schedule_run_cause(db, agent_name: str, schedule, tier: str, kind: Optional[str] = None) -> str:
    """Why a schedule rated `(tier, kind)` (from `_schedule_tier`) has that tier.

    Total: a lookup that fails gives `unknown` and never raises, so it cannot
    change the tier or fail a read. Never called on the `turn_actor` path."""
    try:
        if schedule is None or _field(schedule, "agent_name") != agent_name:
            return SCHEDULE_UNREADABLE
        creator = _field(schedule, "owner_id")
        if creator is None:
            return NO_RECORDED_CREATOR
        if tier == OWNER:
            return CREATOR_SEATED if kind == SEAT else CREATOR_OWNER_TIER
        uid = _int_or_none(creator)
        user = db.get_user_by_id(uid) if uid is not None else None
        if not user:
            return CREATOR_MISSING
        if _surely_lost_access(db, user, agent_name):
            return CREATOR_LOST_ACCESS
        if user.get("role") == "admin":
            return CAUSE_UNKNOWN  # owner-tier now: a lookup changed since the tier was read
        owner = db.get_agent_owner(agent_name)
        if owner is None:
            return AGENT_HAS_NO_OWNER
        if owner.get("owner_username") == user.get("username"):
            return CAUSE_UNKNOWN  # the same: never name the owner as "someone else"
        if seat_reach_off(db, agent_name, uid):
            return SEAT_REACH_OFF
        return CREATOR_NOT_OWNER_TIER
    except Exception as exc:  # noqa: BLE001 - total by contract; the tier stands
        logger.warning("[#4281] schedule run cause lookup failed for agent %s: %s", agent_name, exc)
        return CAUSE_UNKNOWN


def schedule_run_tier(db, agent_name: str, schedule) -> RunTier:
    """What tier the runs of `schedule` get on `agent_name`, and why.

    `schedule` is a schedule row (anything with `agent_name` and `owner_id`), or
    None for one that cannot be read. Computed live, so a schedule that broke
    after it was created (the creator lost admin, the agent's owner record went)
    rates as it is now. `db` is the database or a `RunTierLookups` over it.

    Raises exactly when `turn_actor` would for the same schedule (the tier
    half is shared); the cause never raises (`schedule_run_cause`)."""
    tier, kind, creator = _schedule_tier(db, agent_name, schedule)
    return RunTier(tier, kind, schedule_run_cause(db, agent_name, schedule, tier, kind), creator)


def _lost_access(db, user, agent_name: str) -> bool:
    """A creator's account that can no longer open the agent: suspended (an
    admin too), or neither an admin, the agent's owner nor a person it is
    shared with. The
    agent's owner never loses it here: a suspended owner's own schedules are
    left as they were. Raises when a read raises; the callers decide what an
    unreadable answer means."""
    username = user.get("username")
    if not username:
        return True
    if _owns(db, user, agent_name):
        return False
    if user.get("suspended_at"):
        return True  # an admin too: suspension takes their access away
    if user.get("role") == "admin":
        return False
    return db.can_user_access_agent(username, agent_name) is False


def _surely_lost_access(db, user, agent_name: str) -> bool:
    """`_lost_access` for a cause: an unreadable answer leaves the cause as it
    would be without it, never `unknown` for the whole cause."""
    try:
        return _lost_access(db, user, agent_name)
    except Exception as exc:  # noqa: BLE001 - only a definite answer names the cause
        logger.warning("[ent#1623] creator access lookup failed for agent %s: %s", agent_name, exc)
        return False


def creator_lost_access(db, agent_name: str, schedule) -> Optional[bool]:
    """Can the person who created `schedule` no longer open `agent_name`
    (trinity-enterprise#1623)? A schedule whose creator was removed from the
    agent (unshared, suspended, or the account is gone) must not run: its
    prompt would run on an agent they cannot open, and a result mail could
    still reach them.

    True only on a definite answer. False for a creator who can open the
    agent, and for a schedule with no recorded creator (the owner's, the
    webhook rule, ent#875). None when it cannot be told (the schedule is not
    this agent's, or a read failed): the caller lets the run go ahead at the
    tier it is rated, which fails closed itself. Never raises."""
    try:
        if schedule is None or _field(schedule, "agent_name") != agent_name:
            return None
        creator = _int_or_none(_field(schedule, "owner_id"))
        if creator is None:
            return False
        user = db.get_user_by_id(creator)
        if not user:
            return True
        return _lost_access(db, user, agent_name)
    except Exception as exc:  # noqa: BLE001 - only a definite answer refuses a run
        logger.warning("[ent#1623] could not tell whether the creator of schedule %s can open %s: %s",
                       _field(schedule, "id"), agent_name, exc)
        return None


def schedule_of_run(db, agent_name: str, execution) -> Tuple[bool, Optional[object]]:
    """`(True, schedule-or-None)` for any run of `agent_name` that names a
    schedule, whoever started it (a manual run carries its caller, which
    `run_schedule` excludes); `(False, None)` otherwise. The schedule is None
    when it cannot be read. Raises nothing a read does not raise."""
    if execution is None or _field(execution, "agent_name") != agent_name:
        return False, None
    return _schedule_of(db, agent_name, execution)


def run_now_lifts(db, agent_name: str, schedule, user_id) -> bool:
    """Whether a Run now of `schedule` that carries `user_id` as its person
    would be rated differently from the schedule's own runs: the owner's or an
    admin's Run now of a schedule a shared person, a seated person or a
    provider's member created. Such a run carries the person only when they
    started it from the version they reviewed; otherwise it carries no person
    and is the schedule's own run (`routers/schedules.py::trigger_schedule`).

    `db` is the database or a `RunTierLookups` over it. A rating that cannot be
    computed answers True: the run then needs a review to carry the person."""
    try:
        tier, kind, creator = _schedule_tier(db, agent_name, schedule)
        own = (tier, kind, creator if kind is not None else None)
        return _person_tier(db, user_id, agent_name) != own
    except Exception as exc:  # noqa: BLE001 - fail closed: no lift without a review
        logger.warning("[run-now] could not compare run tiers for schedule %s on %s: %s",
                       _field(schedule, "id"), agent_name, exc)
        return True


def run_has_caller_access(db, agent_name: str, execution) -> bool:
    """Whether a schedule's run is rated differently from that schedule's own
    runs: a Run now that carries the access of the person who started it from
    a reviewed version (`run_now_lifts`). No validation turn follows such a run
    (`validation_service.validate_execution`). A rating that cannot be computed
    answers True. A schedule that cannot be read is rated as `turn_actor`
    rates its runs (a shared person with nobody behind it): a run that carries
    a person still answers True, and one that carries none has exactly that
    access and answers False."""
    try:
        _, schedule = _schedule_of(db, agent_name, execution)
        tier, kind, creator = _schedule_tier(db, agent_name, schedule)
        own = (tier, kind, creator if kind is not None else None)
        return turn_actor(db, agent_name, execution=execution) != own
    except Exception as exc:  # noqa: BLE001 - fail closed: such a run is not validated
        logger.warning("[validation] could not compare run tiers for execution %s on %s: %s",
                       _field(execution, "id"), agent_name, exc)
        return True


def run_schedule(db, agent_name: str, execution) -> Tuple[bool, Optional[object]]:
    """`(True, schedule-or-None)` for a schedule-backed run of `agent_name`: no
    person rates it (`_rating_person` is empty) and it names a schedule. The
    schedule is None when it cannot be read. `(False, None)` for any other run.
    The same test `turn_actor` applies before it rates a run by its creator,
    on the same row: a continuation is the turn it continues (`rated_turn`)."""
    if execution is None or _field(execution, "agent_name") != agent_name:
        return False, None
    execution = rated_turn(db, agent_name, execution)
    if execution is None or _rating_person(execution) is not None:
        return False, None
    return _schedule_of(db, agent_name, execution)


def schedule_backed_run_tier(db, agent_name: str, execution) -> Optional[RunTier]:
    """`schedule_run_tier` for a schedule-backed run (`run_schedule`), None for
    any other run. Raises when the rating raises, as `schedule_run_tier` does."""
    is_run, schedule = run_schedule(db, agent_name, execution)
    if not is_run:
        return None
    return schedule_run_tier(db, agent_name, schedule)


def schedule_remedy(cause: Optional[str]) -> Optional[str]:
    """The code of what fixes a shared-person rating, or None."""
    return _REMEDIES.get(cause)


def _is_unprintable(ch: str) -> bool:
    category = unicodedata.category(ch)
    return category[0] == "C" or category in ("Zl", "Zp")


def bounded_label(value, limit: int) -> Optional[str]:
    """`value` with control and format characters removed, whitespace runs
    folded to one space, cut to `limit` characters; None when nothing is left."""
    if not isinstance(value, str):
        return None
    text = " ".join("".join(" " if _is_unprintable(ch) else ch for ch in value).split())
    return text[:limit].rstrip() or None


def creator_label(user: Optional[Dict], *, for_turn: bool) -> Optional[str]:
    """How to name a schedule's creator: the display name, else the username.

    `for_turn` is the hook's answer, which anything holding the agent's key may
    read: an email (a name or a username) loses its domain there, and the label
    is cut shorter. None when there is no user."""
    if not user:
        return None
    limit = CREATOR_LABEL_MAX if for_turn else READ_LABEL_MAX
    for value in (user.get("name"), user.get("username")):
        if for_turn and isinstance(value, str) and "@" in value:
            value = value.split("@", 1)[0]
        label = bounded_label(value, limit)
        if label:
            return label
    return None


def turn_schedule_detail(db, agent_name: str, execution, tier: str) -> Dict[str, Optional[str]]:
    """The schedule fields of a turn-tier answer: `cause`, `schedule` (its
    name), `creator` and `remedy` for a schedule-backed shared turn; all None
    for any other turn. Never raises."""
    detail: Dict[str, Optional[str]] = {"cause": None, "schedule": None, "creator": None, "remedy": None}
    if tier != SHARE:
        return detail
    execution = rated_turn(db, agent_name, execution)
    if execution is None or _rating_person(execution) is not None:
        return detail
    has_schedule, schedule = _schedule_of(db, agent_name, execution)
    if not has_schedule:
        return detail
    cause = schedule_run_cause(db, agent_name, schedule, tier)
    detail["cause"] = cause
    detail["remedy"] = schedule_remedy(cause)
    if schedule is not None:
        detail["schedule"] = bounded_label(_field(schedule, "name"), SCHEDULE_LABEL_MAX)
    if cause in (CREATOR_NOT_OWNER_TIER, AGENT_HAS_NO_OWNER, SEAT_REACH_OFF, CREATOR_LOST_ACCESS):
        try:
            detail["creator"] = creator_label(
                db.get_user_by_id(_int_or_none(_field(schedule, "owner_id"))), for_turn=True)
        except Exception as exc:  # noqa: BLE001 - a label is optional; the answer stands
            logger.warning("[#4281] creator label lookup failed for agent %s: %s", agent_name, exc)
    return detail


def turn_tier_answer(db, agent_name: str, execution_id: Optional[str]) -> Optional[Dict]:
    """The turn-tier route's answer, or None for a turn that is not this
    agent's (the route's 404).

    `shell` also answers whether a Gemini/Codex runtime may run the turn. No
    person id is part of the answer. A schedule-backed shared turn names its
    creator by label only (display name, else the username without any email
    domain): the refusal text needs it, and only the agent's own key reads it."""
    execution = db.get_execution(execution_id) if execution_id else None
    tier, kind, person = turn_actor(db, agent_name, execution=execution)
    if tier == UNKNOWN:
        return None
    answer: Dict = {"tier": tier, "kind": kind, "shell": shell_allowed(db, agent_name, tier, kind)}
    answer.update(turn_schedule_detail(db, agent_name, execution, tier))
    # abilityai/trinity-enterprise#1916: the agent server leaves Claude Code's
    # file mentions on only for a strict True. An older image ignores the field.
    answer["mentions"] = file_mentions_allowed(db, agent_name, execution, tier)
    # trinity-enterprise#1318: a seated person held back only by the owner's
    # switch. Added only then, so the hook and the runtime gate can say so; an
    # older image ignores the field, and a schedule's cause is said first.
    if not answer["shell"] and kind == PERSON and seat_reach_off(db, agent_name, person):
        answer["reason"] = SEAT_REACH_OFF
    # trinity-enterprise#1637: the revision of the commands the owner allows for
    # every turn. The guard runs one only while its own copy has this revision,
    # so a turn with no shell, and only that, is told it. An older image
    # ignores the field.
    if tier == SHARE and not answer["shell"]:
        from services import command_allow_list_service
        revision = command_allow_list_service.turn_revision(db, agent_name)
        if revision:
            answer["commands_rev"] = revision
    # trinity-enterprise#1636: a turn that is not the owner's own is held to the
    # files and tools the owner keeps for themselves. `denied_rev` is the list
    # the agent's copy must be. A runtime with nothing that can hold one path
    # does not run such a turn: `shell` is what every image already asks there.
    answer["bound"] = deny_list_binds(tier, kind)
    if answer["bound"]:
        kept = _denied_list(db, agent_name)
        if kept.active:
            answer["denied_rev"] = kept.revision
            if answer["shell"] and not _runtime_holds_paths(agent_name):
                answer.update(shell=False, reason=DENIED_ACCESS)
    return answer


class RunTierLookups:
    """The lookups the rating reads, memoised for one request.

    `_user_tier` and `schedule_run_cause` run on it unchanged, so a list of
    schedules costs one user read per distinct creator and one owner read per
    agent. `preload` fills it in two bulk queries for a fleet read (#1265
    removed exactly this N+1 from `GET /api/ops/schedules`).

    `can_user_share_agent` is the database's rule (`db/agent_settings/
    sharing.py`) over the memo: an admin, or the username `get_agent_owner`
    names. A parity test drives both over one table of users.

    The seat rule (trinity-enterprise#1318) reads four more answers, each
    asked of the database once per request and kept: the access rule, the
    agent's guardrails, whether it is the system agent, and the seat
    provider's answer (`seat_answers`, which `_holds_seat` fills). Without
    them a schedule read would rate a seated creator differently from the run
    itself."""

    def __init__(self, db):
        self._db = db
        self._users: Dict[int, Optional[Dict]] = {}
        self._by_username: Dict[str, Optional[Dict]] = {}
        self._owners: Dict[str, Optional[Dict]] = {}
        self._access: Dict[Tuple[str, str], bool] = {}
        self._guardrails: Dict[Tuple[str, bool], object] = {}
        self._system: Dict[str, object] = {}
        self.seat_answers: Dict[Tuple[int, str], bool] = {}

    def _remember(self, user_id, user: Optional[Dict]) -> None:
        self._users[user_id] = user
        if user and isinstance(user.get("username"), str):
            self._by_username[user["username"]] = user

    def preload(self, agent_names: Iterable[str], creator_ids: Iterable) -> None:
        agents = [a for a in dict.fromkeys(agent_names) if a and a not in self._owners]
        if agents:
            owners = self._db.get_agent_owners(agents)
            for agent in agents:
                self._owners[agent] = owners.get(agent)
        ids = [i for i in dict.fromkeys(_int_or_none(c) for c in creator_ids)
               if i is not None and i not in self._users]
        if ids:
            users = self._db.get_users_by_ids(ids)
            for uid in ids:
                self._remember(uid, users.get(uid))
        self._preload_access(agent_names, creator_ids)

    def _preload_access(self, agent_names: Iterable[str], creator_ids: Iterable) -> None:
        """The access rule for every creator × agent in ONE share query
        (trinity-enterprise#1623: a read says whether each creator can still
        open the agent, and must cost no query per agent or per creator). The
        same rule as `db.can_user_access_agent`: an admin, the owner, or a
        person it is shared with. Best effort: a failed read leaves the pairs
        to the per-pair lookup."""
        agents = [a for a in dict.fromkeys(agent_names) if a]
        people = []
        for uid in dict.fromkeys(_int_or_none(c) for c in creator_ids):
            user = self._users.get(uid) if uid is not None else None
            username = user.get("username") if user else None
            if isinstance(username, str) and username:
                people.append(user)
        if not agents or not people:
            return
        try:
            shared = self._db.share_pairs(agents, [u.get("email") for u in people if u.get("email")])
        except Exception as exc:  # noqa: BLE001 - the per-pair lookup answers instead
            logger.warning("[ent#1623] bulk share read failed: %s", exc)
            return
        for user in people:
            username = user["username"]
            email = (user.get("email") or "").lower()
            for agent in agents:
                if (username, agent) in self._access or agent not in self._owners:
                    continue
                owner = self._owners[agent]
                self._access[(username, agent)] = bool(
                    user.get("role") == "admin"
                    or (owner and owner.get("owner_username") == username)
                    or (email and (agent, email) in shared))

    def get_user_by_id(self, user_id):
        if user_id not in self._users:
            self._remember(user_id, self._db.get_user_by_id(user_id))
        return self._users[user_id]

    def get_user_by_username(self, username):
        if username not in self._by_username:
            self._by_username[username] = self._db.get_user_by_username(username)
        return self._by_username[username]

    def get_agent_owner(self, agent_name):
        if agent_name not in self._owners:
            self._owners[agent_name] = self._db.get_agent_owner(agent_name)
        return self._owners[agent_name]

    def can_user_share_agent(self, username, agent_name) -> bool:
        user = self.get_user_by_username(username)
        if not user:
            return False
        if user.get("role") == "admin":
            return True
        owner = self.get_agent_owner(agent_name)
        return bool(owner and owner.get("owner_username") == username)

    def can_user_access_agent(self, username, agent_name) -> bool:
        key = (username, agent_name)
        if key not in self._access:
            self._access[key] = self._db.can_user_access_agent(username, agent_name)
        return self._access[key]

    def get_guardrails_config(self, agent_name, strict: bool = False):
        key = (agent_name, strict)
        if key not in self._guardrails:
            self._guardrails[key] = self._db.get_guardrails_config(agent_name, strict=strict)
        return self._guardrails[key]

    def is_system_agent(self, agent_name):
        if agent_name not in self._system:
            self._system[agent_name] = self._db.is_system_agent(agent_name)
        return self._system[agent_name]


# What a schedule read says about its runs (`ScheduleResponse.runs_as*`).
# A seated creator's runs are owner tier, held to the seat: they read `seat`
# (trinity-enterprise#1623), never `owner`; a member's read `owner`.
RUNS_AS = {OWNER: "owner", SHARE: "shared_person"}
RUNS_AS_SEAT = "seat"


def runs_as(tier: str, kind: Optional[str]) -> Optional[str]:
    """The read's `runs_as` for a rating, or None for a tier it cannot name."""
    if tier == OWNER and kind == SEAT:
        return RUNS_AS_SEAT
    return RUNS_AS.get(tier)


_NOT_RUN_REMEDY = ("The agent's owner or an admin can take it over after reviewing what it runs, "
                   "or delete it.")
_RESTRICTED = "no shell commands and no tools the owner added"
_TAKE_OVER = ("To give them the owner's access, the agent's owner or an admin can take it over "
              "after reviewing what it runs.")
RUNS_AS_MESSAGES = {
    CREATOR_OWNER_TIER: "Its runs have the owner's access: it was created by the agent's owner or an admin.",
    NO_RECORDED_CREATOR: "Its runs have the owner's access: it has no recorded creator, so it is the owner's.",
    CREATOR_NOT_OWNER_TIER: (
        "Its runs have the access of the person who created it, who is not the agent's owner or an "
        f"admin: {_RESTRICTED}. {_TAKE_OVER}"),
    CREATOR_SEATED: (
        "Its runs have the access of the person who created it, through their seat on this agent. "
        "If they lose the seat, or the owner turns seat reach off, its runs get a shared person's "
        "access."),
    SEAT_REACH_OFF: (
        f"Seat reach is off on this agent, so its runs have a shared person's access: {_RESTRICTED}. "
        f"{_TAKE_OVER}"),
    CREATOR_LOST_ACCESS: (
        f"The person who created it no longer has access to this agent, so it does not run. {_NOT_RUN_REMEDY}"),
    CREATOR_MISSING: (
        f"The account that created it no longer exists, so it does not run. {_NOT_RUN_REMEDY}"),
    AGENT_HAS_NO_OWNER: (
        "The agent has no owner on record, so the runs of a schedule an admin did not create have a "
        f"shared person's access: {_RESTRICTED}. An admin needs to restore the agent's owner."),
    CAUSE_UNKNOWN: (
        f"Its runs have a shared person's access: {_RESTRICTED}. Trinity could not check why."),
}


# Why an agent key's read is narrowed (`X-Trinity-Read-Narrowed`,
# trinity-enterprise#978). Codes only; the wording lives with the MCP tools
# that show it (`src/mcp-server/src/read-narrowing.ts`, parity-tested).
READ_NARROWED_TURN_PERSON = "turn_person"      # the key's own turn is a person's or a visitor's
READ_NARROWED_RUNNING_TURN = "running_turn"    # a person's or a visitor's turn running on the agent narrows this one
READ_NARROWED_UNVERIFIED = "unverified"        # the turn or the running turns could not be checked
READ_NARROWED_SHARED_REPLY = "shared_reply"    # a turn runs whose reply others may read (`reply_is_shared`)
READ_NARROWED_CODES = (READ_NARROWED_TURN_PERSON, READ_NARROWED_RUNNING_TURN, READ_NARROWED_UNVERIFIED,
                       READ_NARROWED_SHARED_REPLY)


def schedule_read_fields(lookups, agent_name: str, schedule, *, show_creator: bool,
                         viewer_id) -> Dict:
    """The run-tier fields of a schedule read: `runs_as`, `runs_as_reason`,
    `created_by_you`, `created_by` and `created_by_has_access`.

    `runs_as` is None when the tier could not be computed, never a guessed
    `owner`. `created_by` is filled only when `show_creator` (the caller's
    tier decides that, not this function), and so is `created_by_has_access`
    (trinity-enterprise#1623: whether that creator can still open the agent,
    None when it cannot be told), for a schedule someone else created. Never
    raises."""
    creator = _int_or_none(_field(schedule, "owner_id"))
    created_by_you = creator is not None and creator == _int_or_none(viewer_id)
    fields: Dict = {
        "runs_as": None,
        "runs_as_reason": None,
        "created_by_you": created_by_you,
        "created_by": None,
        "created_by_has_access": None,
    }
    try:
        rated = schedule_run_tier(lookups, agent_name, schedule)
    except Exception as exc:  # noqa: BLE001 - shown as "not computed", never as owner
        logger.warning("[#4281] could not rate schedule %s on %s: %s",
                       _field(schedule, "id"), agent_name, exc)
        rated = None
    if rated is not None and runs_as(rated.tier, rated.kind) is not None:
        fields["runs_as"] = runs_as(rated.tier, rated.kind)
        fields["runs_as_reason"] = {"code": rated.cause,
                                    "message": RUNS_AS_MESSAGES.get(rated.cause, RUNS_AS_MESSAGES[CAUSE_UNKNOWN])}
    if show_creator and creator is not None:
        try:
            fields["created_by"] = creator_label(lookups.get_user_by_id(creator), for_turn=False)
        except Exception as exc:  # noqa: BLE001 - a label is optional; the read stands
            logger.warning("[#4281] creator label lookup failed on %s: %s", agent_name, exc)
        if not created_by_you:
            lost = creator_lost_access(lookups, agent_name, schedule)
            fields["created_by_has_access"] = None if lost is None else not lost
    return fields


def _workspace_person(db, execution) -> Tuple[bool, Optional[int]]:
    """`(is_workspace_turn, user id)` for a Workspace turn or a room turn with
    no `source_user_id`: the platform account of the person it was stamped
    with, or None when that email has no account (an email-only client the
    agent is shared with) or the row names nobody. Neither surface →
    `(False, None)`; an unreadable lookup → no account, which rates the turn as
    a shared person — never higher, and never a visitor."""
    if _field(execution, "source_channel") not in _PERSON_EMAIL_CHANNELS:
        return False, None
    email = _field(execution, "source_user_email")
    if not isinstance(email, str) or "@" not in email:
        return True, None
    try:
        user = db.get_user_by_email(email.strip().lower())
    except Exception:  # noqa: BLE001 - fail closed to a shared person
        user = None
    return True, _int_or_none((user or {}).get("id"))


def _door_person(db, execution) -> Tuple[bool, Optional[int]]:
    """`(is_matched_turn, user id)` for a door row that records the account
    its door matched (`source_matched_user_id`, abilityai/trinity-enterprise#1625).
    Another trigger or no account recorded → `(False, None)`. The account
    deleted or suspended since, or an unreadable lookup → `(True, None)`, which
    rates the turn as a shared person with nobody behind it: never a visitor."""
    if (_field(execution, "triggered_by") or "").lower() not in DOOR_TRIGGERS:
        return False, None
    person = _int_or_none(_field(execution, "source_matched_user_id"))
    if person is None:
        return False, None
    try:
        user = db.get_user_by_id(person)
    except Exception:  # noqa: BLE001 - fail closed to a shared person
        return True, None
    if not user or user.get("suspended_at"):
        return True, None
    return True, person


def _continued_turn(db, agent_name: str, execution) -> Tuple[bool, Optional[dict]]:
    """`(is_continuation, the turn it continues)` (trinity-enterprise#1225).

    Not a continuation (another trigger, or no link) → `(False, None)`. A
    continuation whose turn cannot be read here — pruned, another agent's, the
    row itself, an unreadable lookup — → `(True, None)`, which the callers rate
    fail closed."""
    if (_field(execution, "triggered_by") or "").lower() not in CONTINUATION_TRIGGERS:
        return False, None
    link = _field(execution, "continues_execution_id")
    if not isinstance(link, str) or not link:
        return False, None
    if link == _field(execution, "id"):
        return True, None
    try:
        origin = db.get_turn_attribution(link)
    except Exception:  # noqa: BLE001 - fail closed: an unreadable origin lifts nobody
        origin = None
    if not origin or _field(origin, "agent_name") != agent_name:
        return True, None
    return True, origin


def rated_turn(db, agent_name: str, execution):
    """The row a turn is rated as: the turn itself, or for a continuation the
    turn it continues, by the chain `_rate` follows (trinity-enterprise#1225).
    None for a continuation `_rate` rates fail closed (its turn cannot be read
    here, or the chain is too long): there is no row to read a schedule from."""
    for _ in range(_MAX_CONTINUATION_HOPS + 1):
        continuation, origin = _continued_turn(db, agent_name, execution)
        if not continuation:
            return execution
        if origin is None:
            return None
        execution = origin
    return None


# The triggers of a person's own conversation with the agent, the turns whose
# next message that person writes (#4818): agent chat (`chat`
# from `/chat`, `manual` from the Chat tab's `/task`) and the Session tab
# (`session`). The Workspace is `public` with the portal stamp
# (`persons_conversation_turn`).
PERSON_CONVERSATION_TRIGGERS = frozenset({"chat", "manual", "session"})


def persons_conversation_turn(execution) -> bool:
    """Whether `execution`, the row a turn is rated as (`rated_turn`: the turn
    itself, or the turn a continuation stands as), is a turn of a person's own
    conversation with the agent: their agent chat, their Session tab, their
    Workspace (#4818).

    The person started it: a row that records the MCP key its request came
    through (`source_mcp_key_id`, written by `/chat`, `/task` and the session
    route) is never one, whatever its trigger. The trigger is what the request
    chose: the agent's own key, sending neither `X-Source-Agent` nor
    `X-Via-MCP`, writes `manual` on `/task`, `chat` on `/chat` and `session` on
    a session message, each carrying the acting turn's person.

    Read from the row's columns, with no lookup. Everything else the platform
    may rate as a person is outside: a room (every participant reads its
    replies), a channel thread, a schedule-backed run (`manual` is also the
    run-now of a schedule), a reminder, a loop, voice and phone turns, the
    person's own MCP call (`mcp`), a turn an agent dispatched (`agent`,
    `self_task`, `fan_out`), a continuation that is not followed to its root,
    and a `public` row without the portal stamp (a public link, a Workspace
    feedback filing)."""
    if execution is None:
        return False
    if _field(execution, "source_mcp_key_id"):
        return False
    trigger = (_field(execution, "triggered_by") or "").lower()
    channel = _field(execution, "source_channel")
    if trigger == "public":
        if channel != PORTAL_SOURCE_CHANNEL:
            return False
        return True
    if trigger not in PERSON_CONVERSATION_TRIGGERS or channel:
        return False
    sid = _field(execution, "schedule_id")
    if sid is not None and not (isinstance(sid, str) and sid in _NO_SCHEDULE_IDS):
        return False
    return True


# ---------------------------------------------------------------------------
# Who reads a turn's reply
# ---------------------------------------------------------------------------

ROOM_TRIGGER = "room"
# A person's own call from outside: their MCP client's, and its fan-out.
_OWN_CALL_TRIGGERS = frozenset({"mcp", "fan_out"})
# Work that runs later for the person on the row, and a call's digest. The agent
# that set it up may be named on the row, but the result does not go back to the
# turn it was set up in.
_LATER_WORK_TRIGGERS = frozenset({"loop", "reminder", "voip"})
# How many times a run may be handed on before its reader counts as unknown.
_MAX_HANDED_ON_HOPS = 8


@request_memo.memoized
def _linked_turn(db, execution_id: str):
    """The turn a handed-on run names, or None when it cannot be read."""
    try:
        return db.get_turn_attribution(execution_id)
    except Exception:  # noqa: BLE001 - fail closed: nobody is known to read the reply
        logger.warning("could not read the turn a run was handed on from", exc_info=True)
        return None


def _reported_to(row) -> Optional[Tuple[str, Optional[str]]]:
    """The conversation a run's result is posted into: `(channel, its id)`, or
    None when it is posted nowhere. A sent run copies it from the turn the
    CALLER names as its parent, which need not be the turn it is linked to."""
    channel = _field(row, "source_channel")
    return (channel, _field(row, "source_channel_chat_id")) if channel else None


def _answered_turn(db, agent_name: str, execution) -> Optional[Tuple[str, object]]:
    """`(agent, row)` of the turn a run's reply goes back to, on that turn's OWN
    agent: for a continuation the turn it continues, for a run an agent sent the
    turn that agent was in, and so on to a turn nobody handed on. None when the
    way back cannot be followed (no link, a link to a row that is gone, too many
    hops), and when a run on the way is reported into another conversation than
    that turn's. A continuation's own destination is not asked: the platform
    picks it, for the turn's person or somebody of owner tier."""
    reported = set()
    for _ in range(_MAX_HANDED_ON_HOPS + 1):
        row = rated_turn(db, agent_name, execution)
        if row is None:
            return None
        trigger = (_field(row, "triggered_by") or "").lower()
        if (trigger in _LATER_WORK_TRIGGERS or _schedule_of(db, agent_name, row)[0]
                or not (_field(row, "source_agent_name") or _sent_with_an_agents_key(db, row))):
            return (agent_name, row) if reported <= {_reported_to(row)} else None
        reported |= {_reported_to(row)} - {None}
        link = _field(row, "continues_execution_id")
        execution = _linked_turn(db, link) if isinstance(link, str) and link else None
        agent_name = _field(execution, "agent_name") if execution else None
        if not agent_name:
            return None
    return None


def _schedules_only_reader(db, schedule, person: Optional[int]) -> Optional[int]:
    """Who alone reads the results of a run of `schedule`: its creator, when the
    run is theirs (`person`, the user on the row, is them or nobody) and the
    schedule neither delivers to nor mails anybody else."""
    creator = _int_or_none(_field(schedule, "owner_id"))
    if creator is None or person not in (None, creator):
        return None
    if _field(schedule, "email_results_user_id") not in (None, creator):
        return None
    target = (_field(schedule, "deliver_to_workspace_email") or "").strip().lower()
    if target and target != ((db.get_user_by_id(creator) or {}).get("email") or "").strip().lower():
        return None
    return creator


def only_reader(db, agent_name: str, execution) -> Optional[int]:
    """The account of the ONE person who reads this turn's reply, or None when
    several people do or it cannot be told.

    `turn_actor` says who a turn is for. This says who sees what it answers: in
    a room and in a group thread that is everybody there, so what the person ran
    elsewhere must not be readable from it (`reply_is_shared`).

    An allowlist over the turn the reply goes back to (`_answered_turn`): the
    person's own conversation with the agent, a door that matched their account
    (a one-to-one chat; a group thread never matches), their own call from
    outside, their schedule while nobody else gets its results, and what runs
    later for them. Everything else answers None: a room, a voice call (its row
    does not say who is on the line), an approved action, work with no link to
    the turn that sent it, a call of theirs that is reported into a channel or
    a chat as well, and a trigger added later."""
    answered = _answered_turn(db, agent_name, execution)
    if answered is None:
        return None
    agent_name, row = answered
    has_schedule, schedule = _schedule_of(db, agent_name, row)
    person = _int_or_none(_rating_person(row))
    if has_schedule:
        return _schedules_only_reader(db, schedule, person) if schedule is not None else None
    trigger = (_field(row, "triggered_by") or "").lower()
    if person is not None:
        own = PERSON_CONVERSATION_TRIGGERS | _OWN_CALL_TRIGGERS | _LATER_WORK_TRIGGERS
        return person if trigger in own and _reported_to(row) is None else None
    if trigger == "public" and _field(row, "source_channel") == PORTAL_SOURCE_CHANNEL:
        return _workspace_person(db, row)[1]
    return _door_person(db, row)[1]


def reply_is_shared(db, agent_name: str, execution) -> bool:
    """May anybody but the turn's own person read its reply? True unless the
    platform can tell that they alone do (`only_reader`); so always for a turn
    with no person."""
    person = turn_person(db, agent_name, execution)
    return person is None or only_reader(db, agent_name, execution) != person


def room_turn(db, agent_name: str, execution):
    """The message in a room a turn is rated as (the turn itself, or the one a
    continuation stands as), or None for any other turn and for a room without
    an id."""
    row = rated_turn(db, agent_name, execution)
    if row is None or (_field(row, "triggered_by") or "").lower() != ROOM_TRIGGER:
        return None
    return row if _field(row, "source_channel_chat_id") else None


def _reply_place(db, agent_name: str, execution) -> Optional[Tuple[str, str]]:
    """Where a turn's reply goes: a room, or the one turn it goes back to."""
    answered = _answered_turn(db, agent_name, execution)
    if answered is None:
        return None
    room = room_turn(db, *answered)
    return (ROOM_TRIGGER, _field(room, "source_channel_chat_id")) if room else ("turn", _field(answered[1], "id"))


# The triggers of a schedule's run whose text can be the schedule's own. A webhook
# run is not here: its message carries what the caller sent.
_SCHEDULE_TEXT_TRIGGERS = frozenset({"schedule", "manual", SCHEDULE_RETRY_TRIGGER})


def _sends_the_schedules_text(run, schedule) -> bool:
    """Whether a run's message is exactly its schedule's. No tier reads the
    message, so it is not one of the `LEDGER_COLUMNS`; both callers hold the
    whole row."""
    text = _field(run, "message")
    return isinstance(text, str) and text == _field(schedule, "message")


def file_mentions_allowed(db, agent_name: str, execution, tier: Optional[str] = None) -> bool:
    """Whether Claude Code may open the files `execution`'s message mentions
    (abilityai/trinity-enterprise#1916).

    The CLI opens them before the model runs and with no tool call, so nobody
    decides and no hook looks. That is fine only for text an owner-tier person
    wrote themselves:

      - their own conversation with the agent (`persons_conversation_turn`);
      - a run of an owner-tier person's schedule that sends exactly the
        schedule's text. A retry of a webhook run, and a run whose text the
        agent's pre-check replaced, do not.

    Owner tier alone is not enough: a room, a loop, an event, a wake or a
    delegated turn carries other people's words at owner tier. An allowlist, so
    a trigger added later has none. Fails closed on any lookup. `tier` is the
    turn's rating when the caller already has it.

    A turn held to the owner's list (`deny_list_binds`) has none while the agent
    has one."""
    if execution is None:
        return False
    try:
        if _denied_list(db, agent_name).active and deny_list_binds(
                *turn_actor(db, agent_name, execution=execution)[:2]):
            return False
        if (tier or turn_actor(db, agent_name, execution=execution)[0]) != OWNER:
            return False
        if persons_conversation_turn(execution):
            return turn_person(db, agent_name, execution) is not None
        if (_field(execution, "triggered_by") or "").lower() not in _SCHEDULE_TEXT_TRIGGERS:
            return False
        _, schedule = _schedule_of(db, agent_name, execution)
        if schedule is None or _schedule_tier(db, agent_name, schedule)[0] != OWNER:
            return False
        return _sends_the_schedules_text(execution, schedule)
    except Exception as e:  # noqa: BLE001 - fail closed: no mentions, the turn still runs
        logger.warning("[turn_tier] file-mention rule failed for %s: %s", agent_name, type(e).__name__)
        return False


def continuation_origin(db, agent_name: str, execution_id: Optional[str]) -> Optional[str]:
    """The id a platform producer records as `continues_execution_id`: the turn
    `execution_id` names when it is RUNNING on `agent_name` (the ent#734 rule
    for an id the agent's process can send), at its root when it is itself a
    continuation. None for `manual`, an unknown, finished or foreign id, or an
    unreadable lookup: the row then has no link and is rated by what else it
    carries (a continuation with no link names nobody: a shared person with
    nobody behind it)."""
    if (not isinstance(execution_id, str) or not execution_id
            or execution_id == MANUAL_EXECUTION_ID or len(execution_id) > 128):
        return None
    try:
        # Not a ledger row: `status` is read here, at record time, and never by
        # the rating rule.
        candidate = db.get_turn_attribution(execution_id)
    except Exception:  # noqa: BLE001 - no link is the safe answer
        return None
    if not candidate or _field(candidate, "agent_name") != agent_name:
        return None
    status = _field(candidate, "status")
    if getattr(status, "value", status) != "running":
        return None
    if (_field(candidate, "triggered_by") or "").lower() in CONTINUATION_TRIGGERS:
        root = _field(candidate, "continues_execution_id")
        if isinstance(root, str) and root:
            return root
    return execution_id


def person_may_continue(db, agent_name: str, origin_execution_id: str,
                        email: Optional[str], user_id=None) -> bool:
    """Whether a continuation whose words came from a person (an ask's answerer
    or canceller) may stand as `origin_execution_id`
    (trinity-enterprise#1225). The person is `user_id` when the caller has it
    (a signed-in person, who may have no email: the `ADMIN_PASSWORD` admin),
    else the user whose email is `email`. Yes when that person rates at owner
    tier here (owner or admin: the origin is never above them), or rates
    exactly as the origin turn (its own person). Anyone else, an unknown
    person, or an unreadable lookup → no: the continuation must not run above
    the person whose words drive it."""
    try:
        person = _int_or_none(user_id)
        if person is not None:
            if not db.get_user_by_id(person):
                return False
        else:
            if not isinstance(email, str) or "@" not in email:
                return False
            user = db.get_user_by_email(email.strip().lower())
            person = _int_or_none((user or {}).get("id"))
        if person is None:
            return False
        mine = _person_tier(db, person, agent_name)
        if mine == (OWNER, None, None):
            return True
        return mine == turn_actor(db, agent_name, origin_execution_id)
    except Exception:  # noqa: BLE001 - fail closed: an unreadable answer lifts nobody
        return False


def owner_tier_person(db, agent_name: str, user_id) -> Optional[int]:
    """`user_id` as an int when that person rates at owner tier on `agent_name`
    now — the agent's owner or an admin, not a provider's `member` — and their
    account is active; else None (trinity-enterprise#1437: whose approval may
    run as their own turn). A deleted, suspended or unreadable account is None."""
    person = _int_or_none(user_id)
    if person is None:
        return None
    try:
        user = db.get_user_by_id(person)
        if not user or user.get("suspended_at"):
            return None
        return person if _person_tier(db, person, agent_name) == (OWNER, None, None) else None
    except Exception:  # noqa: BLE001 - fail closed: an unreadable answer lifts nobody
        return None


def seated_tier_person(db, agent_name: str, user_id) -> Optional[int]:
    """`user_id` as an int when that person's own turn on `agent_name` is rated
    `(owner, seat, them)` now — seated, the owner's `primary_reach` on, able to
    open the agent — and their account is active; else None
    (trinity-enterprise#1675: whose approval runs as their own seated turn).
    A hub member is not a seated person here. Never raises: a deleted,
    suspended or unreadable account is None."""
    person = _int_or_none(user_id)
    if person is None:
        return None
    try:
        user = db.get_user_by_id(person)
        if not user or user.get("suspended_at"):
            return None
        return person if _person_tier(db, person, agent_name) == (OWNER, SEAT, person) else None
    except Exception:  # noqa: BLE001 - fail closed: an unreadable answer lifts nobody
        return None


def _turn_account(db, agent_name: str, execution) -> Optional[int]:
    """The platform account a person's turn is for, as `turn_actor` reads it:
    `source_user_id` (on a schedule's retry, none: `_rating_person`), else the
    account of a Workspace or room turn's email, else the account a door
    matched (abilityai/trinity-enterprise#1625), else the creator of the
    schedule the run belongs to. None for a turn no person is behind (a
    visitor, an email with no account, an unreadable schedule)."""
    person = _int_or_none(_rating_person(execution))
    if person is not None:
        return person
    workspace, person = _workspace_person(db, execution)
    if workspace:
        return person
    door, person = _door_person(db, execution)
    if door:
        return person
    _, schedule = _schedule_of(db, agent_name, execution)
    return _int_or_none(_field(schedule, "owner_id")) if schedule is not None else None


def is_own_turn(db, agent_name: str, origin, person) -> bool:
    """Is `origin`, the turn that raised an ask, this person's own turn — the
    same account, rated now exactly as a turn they start
    (trinity-enterprise#1675)? Then their answer continues it, and nothing new
    runs. RAISES when the turn cannot be read: a False here lets an approval
    run as a new turn, so "could not read" must not look like "not theirs"."""
    person = _int_or_none(person)
    if person is None:
        return False
    root = rated_turn(db, agent_name, origin)
    if root is None:
        raise LookupError(f"the asking turn on {agent_name} cannot be read")
    if _turn_account(db, agent_name, root) != person:
        return False
    return turn_actor(db, agent_name, execution=origin) == _person_tier(db, person, agent_name)


def turn_actor(db, agent_name: str, execution_id: Optional[str] = None, *,
               execution=None) -> Tuple[str, Optional[str], Optional[int]]:
    """(tier, kind, person id) for a turn, by `execution_id` or by the row itself
    (`execution`: any object or dict carrying the `LEDGER_COLUMNS`). `kind` is
    `person` or `visitor` for a share turn, `member`, `delegated` or `seat` for
    an owner turn that is a person's by rule, and None for the owner's own; the
    person id is the user the turn is for, if any."""
    if execution is None:
        execution = db.get_execution(execution_id) if execution_id else None
    if execution is None or _field(execution, "agent_name") != agent_name:
        return UNKNOWN, None, None
    return _rate(db, agent_name, execution, 0)


def _rate(db, agent_name: str, execution, hops: int) -> Tuple[str, Optional[str], Optional[int]]:
    continuation, origin = _continued_turn(db, agent_name, execution)
    if continuation:
        if origin is None or hops >= _MAX_CONTINUATION_HOPS:
            return SHARE, PERSON, None
        return _rate(db, agent_name, origin, hops + 1)
    user_id = _rating_person(execution)
    if user_id is None:
        # A schedule-backed turn is its creator's: a person the agent is shared
        # with may create a schedule, and its runs must not be the owner's.
        has_schedule, schedule = _schedule_of(db, agent_name, execution)
        if has_schedule:
            tier, kind, creator = _schedule_tier(db, agent_name, schedule)
            # The person a share turn, or a member's owner turn, is for. The
            # owner's own turn names none: the creator is not who it acts for.
            return tier, kind, (creator if kind is not None else None)
        is_workspace, person = _workspace_person(db, execution)
        if is_workspace:
            if person is None:
                return SHARE, PERSON, None
            return _person_tier(db, person, agent_name)
        # A door that matched its verified address to an account
        # (abilityai/trinity-enterprise#1625).
        is_matched, person = _door_person(db, execution)
        if is_matched:
            if person is None:
                return SHARE, PERSON, None
            return _person_tier(db, person, agent_name)
        trigger = (_field(execution, "triggered_by") or "").lower()
        if trigger in OWNER_CONFIGURED_TRIGGERS:
            return OWNER, None, None
        if trigger == RUN_STEP_TRIGGER and _run_step_confirmed(db, agent_name, execution):
            return OWNER, None, None
        if trigger in VISITOR_TRIGGERS:
            return SHARE, VISITOR, None
        # Nobody on the row and no visitor's door: who drove it cannot be told,
        # so it is held as a shared person with nobody behind it.
        return SHARE, PERSON, None
    # The role is an admin's own; a turn their agent sent does not carry it
    # (abilityai/trinity-enterprise#1857). Asked for an admin only: for anyone
    # else the answer changes nothing.
    by_agent = _is_admin(db, user_id) and _sent_with_an_agents_key(db, execution)
    tier, kind, person = _person_tier(db, user_id, agent_name, by_agent=by_agent)
    if tier == SHARE and _delegation_runs_as_owner(db, agent_name, execution, person):
        return OWNER, DELEGATED, person
    return tier, kind, person


def turn_tier(db, agent_name: str, execution_id: Optional[str] = None, *, execution=None) -> str:
    return turn_actor(db, agent_name, execution_id, execution=execution)[0]


def turn_person(db, agent_name: str, execution, _hops: int = 0) -> Optional[int]:
    """The platform user a turn is for: its `source_user_id`, or for a schedule
    run with none and for a schedule's retry, the schedule's creator; for a
    Workspace or room turn, the account of its email; for a door row, the account its door matched
    (abilityai/trinity-enterprise#1625); for a continuation, the person of the turn it continues
    (ent#1225). None when the turn has no person."""
    continuation, origin = _continued_turn(db, agent_name, execution)
    if continuation:
        if origin is None or _hops >= _MAX_CONTINUATION_HOPS:
            return None
        return turn_person(db, agent_name, origin, _hops + 1)
    uid = _rating_person(execution)
    if uid is None:
        has_schedule, schedule = _schedule_of(db, agent_name, execution)
        if has_schedule and schedule is not None:
            uid = _field(schedule, "owner_id")
        elif not has_schedule:
            is_workspace, uid = _workspace_person(db, execution)
            if not is_workspace:
                uid = _door_person(db, execution)[1]
    return _int_or_none(uid)


def _rated_rows(db, agent_name: str, rows):
    """`(row, turn_actor(row))` for ledger rows, each distinct attribution rated
    once: the ledger readers run on every agent-key request over every RUNNING
    row, and a busy callee's rows mostly share one person and caller."""
    memo = {}
    for row in rows:
        key = tuple(_field(row, c) for c in LEDGER_COLUMNS if c not in _NOT_RATED_BY)
        try:
            hit = memo.get(key)
        except TypeError:  # an unhashable stand-in value: rate it alone
            yield row, turn_actor(db, agent_name, execution=row)
            continue
        if hit is None:
            hit = memo[key] = turn_actor(db, agent_name, execution=row)
        yield row, hit


@request_memo.memoized
def _running_turns(db, agent_name: str) -> list:
    """`[(row, turn_actor(row))]` of every RUNNING turn on `agent_name`. Read and
    rated once inside a `request_memo.scope()`: one read by id asks it for the
    scope, the reach and the person's view. Do not change what it returns."""
    return list(_rated_rows(db, agent_name, db.get_running_turn_attribution(agent_name)))


def held_beyond_its_reads(db, agent_name: str, actor) -> bool:
    """Is a turn of this `turn_actor` answer held to its person beyond its reads
    of runs: a share-tier turn, a seated person's (`held_to_person`), and while
    the owner keeps a list of files or tools every turn held to it. A member's
    and a delegated turn may otherwise set up standing work, so they are not."""
    return held_to_person(actor[0], actor[1]) or (
        actor[0] == OWNER and held_to_a_list(db, agent_name, actor[0], actor[1]))


def running_share_people(db, agent_name: str) -> set:
    """The people (user ids; None for a turn with no person) of every RUNNING
    turn on `agent_name` that is held to a person beyond its reads
    (`held_beyond_its_reads`). Whose runs the key reads is the wider
    `running_reads_people`. Read from the ledger, never from a request, so no
    header the agent sends can change it."""
    return running_people(db, agent_name, lambda actor: held_beyond_its_reads(db, agent_name, actor))


def running_reads_people(db, agent_name: str) -> set:
    """The people of every RUNNING turn on `agent_name` whose reads of runs are
    a person's (`reads_as_person`), from the ledger like `running_share_people`."""
    return running_people(db, agent_name, lambda actor: reads_as_person(actor[0], actor[1]))


def only_their_own_conversation_runs(db, agent_name: str) -> bool:
    """Is every RUNNING turn on `agent_name` whose reads are a person's
    (`reads_as_person`) that person's own conversation with the agent
    (`persons_conversation_turn`, of the turn it is rated as)? From the ledger,
    like `running_reads_people`: a room's turn is rated for the person who
    wrote, and every participant reads its reply. False with none running."""
    rows = [row for row, actor in _running_turns(db, agent_name) if reads_as_person(actor[0], actor[1])]
    return bool(rows) and all(persons_conversation_turn(rated_turn(db, agent_name, row)) for row in rows)


def _running_shared_replies(db, agent_name: str):
    """The rows of the RUNNING turns on `agent_name` whose reads are a person's
    and whose reply others may read (`reply_is_shared`)."""
    return (row for row, actor in _running_turns(db, agent_name)
            if reads_as_person(actor[0], actor[1]) and reply_is_shared(db, agent_name, row))


@request_memo.memoized
def a_shared_reply_runs(db, agent_name: str) -> bool:
    """Is a turn RUNNING on `agent_name` whose reply people other than its own
    person may read? From the ledger, like `running_reads_people`: which of the
    running turns sent a request cannot be told."""
    return any(True for _ in _running_shared_replies(db, agent_name))


def a_shared_reply_runs_elsewhere(db, agent_name: str, execution) -> bool:
    """`a_shared_reply_runs` for the turns that are for a person, and those that
    answer in a room whoever wrote there, when they answer somewhere else than
    `execution` does: another room, or another turn. Any other turn with no
    person is a visitor's, which `acting_turn_reach` has its own rule for."""
    here = _reply_place(db, agent_name, execution)
    for row in _running_shared_replies(db, agent_name):
        if _field(row, "id") == _field(execution, "id"):
            continue
        place = _reply_place(db, agent_name, row)
        counts = turn_person(db, agent_name, row) is not None or (place or ("",))[0] == ROOM_TRIGGER
        if counts and (here is None or place != here):
            return True
    return False


def running_people(db, agent_name: str, held) -> set:
    """`running_share_people` for the RUNNING turns whose `turn_actor` answer
    `held` picks."""
    return {turn_person(db, agent_name, row)
            for row, actor in _running_turns(db, agent_name)
            if held(actor)}


def is_members_agent(db, agent_name: str, user_id: int) -> bool:
    """Is `agent_name` the agent created for this person, so that their turns
    there are a member's? Rated as a turn they start; never raises."""
    try:
        return _person_tier(db, user_id, agent_name)[:2] == (OWNER, MEMBER)
    except Exception:  # noqa: BLE001 - an unreadable answer shows nothing more
        return False


def is_not_the_owners_own(actor: Tuple[str, Optional[str], Optional[int]]) -> bool:
    """Is a turn of this `turn_actor` answer anyone's but the owner's own? An
    admin's counts as the owner's."""
    return not _is_the_owners_own(actor)


def _visitor_shell_unreadable(agent_name: str, reason: str) -> bool:
    logger.warning(f"event=visitor_shell_unreadable agent={agent_name} reason={reason} "
                   f"shell=off")
    return False


def visitor_shell_allowed(db, agent_name: str) -> bool:
    """The owner's choice for channel and public-link visitors (default off,
    abilityai/trinity-enterprise#1624).

    A setting that cannot be read turns the shell off for that turn (ruling
    2026-11-25, trinity-enterprise#978): the read raising, a stored value that
    is not JSON or not an object, or a `visitor_shell` that is not true or
    false (the route writes booleans only). Logged, so an owner can find why a
    channel agent lost its shell. A setting that is simply not there is off:
    a new agent is created with it off, and every agent that existed before
    this default changed had it written as it read then (the
    `visitor_shell_default_off` migration), so an agent is on only where the
    owner has it on."""
    try:
        config = db.get_guardrails_config(agent_name, strict=True)
    except Exception as exc:  # noqa: BLE001 - unreadable: fail closed
        return _visitor_shell_unreadable(agent_name, type(exc).__name__)
    if config is None:
        return False
    if not isinstance(config, dict):
        return _visitor_shell_unreadable(agent_name, "not_an_object")
    value = config.get(VISITOR_SHELL_KEY, False)
    if not isinstance(value, bool):
        return _visitor_shell_unreadable(agent_name, "not_a_boolean")
    return value


def shell_allowed(db, agent_name: str, tier: str, kind: Optional[str]) -> bool:
    """May this turn run shell commands (and run on Gemini/Codex at all)?"""
    if tier == OWNER:
        return True
    if tier == SHARE and kind == VISITOR:
        return visitor_shell_allowed(db, agent_name)
    return False


def restricts_owner_tier(db, agent_name: str, tier: str, kind: Optional[str]) -> bool:
    """May this turn NOT use the agent's key on what only the agent's owner may
    do (the owner-tier platform routes)? The shell's line: a shared person
    never; a visitor while the owner has `visitor_shell` off. And a seated
    person's turn, which has the shell (trinity-enterprise#1318, merge-train
    ruling 2026-11-21): managing the agent stays with its owner and admins."""
    return kind == SEAT or (tier != OWNER and not shell_allowed(db, agent_name, tier, kind))


def restricts_standing_work(db, agent_name: str, tier: str, kind: Optional[str]) -> bool:
    """May this turn NOT set up work that later runs as the agent's owner
    (schedules, loops, reminders, events, event subscriptions)? Every turn that
    is not the owner's, whatever `visitor_shell` says
    (abilityai/trinity-enterprise#1624). This judges the turn only: with the
    switch on, a visitor's turn can run commands, and work it leaves behind (a
    process, or a run it starts on the agent, rated as the owner's) can still
    set up standing work after the turn has ended. Where the platform matches
    a visitor to an account, the turn is rated as that account before this is
    asked. A seated person's turn too, though it is owner tier and has the
    shell (trinity-enterprise#1318, merge-train ruling 2026-11-21): a schedule
    the key creates is recorded as the owner's, so its runs would be the
    owner's own and outlive the seat."""
    return tier != OWNER or kind == SEAT


def deny_list_binds(tier: Optional[str], kind: Optional[str]) -> bool:
    """Is a turn of this rating held to the files and tools the agent's owner
    keeps for themselves (`denied_access_service`, trinity-enterprise#1636)?
    Every turn but the owner's own, which is an admin's too: an admin can change
    the list. A kind added later, or a turn that cannot be rated, is held."""
    return not (tier == OWNER and kind is None)


def _denied_list(db, agent_name: str):
    from services import denied_access_service
    return denied_access_service.agent_list(db, agent_name)


def _runtime_holds_paths(agent_name: str) -> bool:
    """Does the agent run on Claude Code, whose hooks can refuse one path? False
    for every other runtime and for one that cannot be read."""
    from services import docker_service
    from services.agent_service.helpers import CLAUDE_RUNTIME_NAMES
    try:
        return (docker_service.read_agent_runtime(agent_name) or "").lower() in CLAUDE_RUNTIME_NAMES
    except Exception as e:  # noqa: BLE001 - fail closed
        logger.warning("[turn_tier] runtime of %s unreadable: %s", agent_name, type(e).__name__)
        return False


def may_not_leave_standing_work(db, agent_name: str, tier: str, kind: Optional[str]) -> bool:
    """`restricts_standing_work`, and while the owner keeps files or tools for
    themselves every turn held to that (trinity-enterprise#1636): work a
    member's or a delegated turn leaves behind would run as the owner, who is
    not. For the routes that set such work up. `restricts_standing_work` itself
    stays as it is: which notes a turn keeps is read from it."""
    if restricts_standing_work(db, agent_name, tier, kind):
        return True
    return held_to_a_list(db, agent_name, tier, kind)


def held_to_a_list(db, agent_name: str, tier: str, kind: Optional[str]) -> bool:
    """Does `agent_name`'s owner keep files or tools from a turn of this rating
    (trinity-enterprise#1636)? The one rule behind everything the platform holds
    such a turn to beside its files and tools: standing work and the owner's
    routes."""
    return deny_list_binds(tier, kind) and _denied_list(db, agent_name).active


def may_not_act_as_owner(db, agent_name: str, tier: str, kind: Optional[str]) -> bool:
    """`restricts_owner_tier`, and while the owner keeps files or tools for
    themselves every turn held to that (trinity-enterprise#1636): the owner's
    routes hand out and overwrite the agent's files and settings without asking
    the list. `restricts_owner_tier` itself stays as it is: gated skills and
    approvers' runs read it."""
    return (restricts_owner_tier(db, agent_name, tier, kind)
            or held_to_a_list(db, agent_name, tier, kind))


def _running_turn_restricts(db, agent_name: str, restricts, since: Optional[str] = None) -> bool:
    try:
        rows = (db.get_running_turn_attribution(agent_name) if since is None
                else db.get_running_turn_attribution(agent_name, since=since))
    except Exception:  # noqa: BLE001 - fail closed
        return True
    for _, (tier, kind, _) in _rated_rows(db, agent_name, rows):
        if restricts(db, agent_name, tier, kind):
            return True
    return False


def running_turn_restricts(db, agent_name: str, *, asks_the_list: bool = False) -> bool:
    """Is any RUNNING turn on `agent_name` one that `may_not_act_as_owner`?
    With `asks_the_list`, for a door that holds the owner's list by itself, one
    that `restricts_owner_tier`.

    Read from the ledger, never from a request: an agent key that omits the
    turn header (a shell `curl`) or names an owner turn still meets the turns
    actually running, the way its reads do (`running_reads_people`, ent#875).
    An unreadable ledger restricts — the fence fails closed."""
    return _running_turn_restricts(db, agent_name,
                                   restricts_owner_tier if asks_the_list else may_not_act_as_owner)


def running_turn_restricts_standing_work(db, agent_name: str) -> bool:
    """`running_turn_restricts` for standing work: is any RUNNING turn on
    `agent_name` one that `may_not_leave_standing_work` (not the owner's, or a
    seated person's)? A visitor turn with the shell can call with the agent's
    key and no header, so while one runs no call with the key sets up standing
    work (abilityai/trinity-enterprise#1624). Fails closed."""
    return _running_turn_restricts(db, agent_name, may_not_leave_standing_work)


def paths_kept_from(db, agent_name: str, user_id) -> tuple:
    """The paths `agent_name`'s owner keeps from this person, for a door that
    reads the agent's files for them (trinity-enterprise#1636). A person who
    cannot be rated is kept from all of them."""
    paths = _denied_list(db, agent_name).paths
    if not paths:
        return ()
    try:
        tier, kind, _ = _person_tier(db, user_id, agent_name)
    except Exception:  # noqa: BLE001 - fail closed
        return paths
    return paths if deny_list_binds(tier, kind) else ()


def paths_kept_from_caller(db, principal, agent_name: str) -> tuple:
    """`paths_kept_from` for whoever makes a request, for a door that hands out
    what the agent made of its files (trinity-enterprise#1636). A person is
    rated as themselves. An agent's key stands for the turns running on ITS
    agent, whatever turn the call names, and beside them for its owner without
    an admin's role; a connector key, which proves no one's identity, is a
    visitor. Whoever cannot be rated is kept from all of them."""
    paths = _denied_list(db, agent_name).paths
    if not paths:
        return ()
    if is_connector_key(principal):
        return paths
    key_agent = getattr(principal, "agent_name", None)
    try:
        if key_agent:
            acting = acting_turn(db, principal)
            if (acting is not None and deny_list_binds(acting[0], acting[1])) or running_turn_is_bound(db, key_agent):
                return paths
        tier, kind, _ = _person_tier(db, getattr(principal, "id", None), agent_name, by_agent=bool(key_agent))
    except Exception:  # noqa: BLE001 - fail closed
        return paths
    return paths if deny_list_binds(tier, kind) else ()


def running_turn_is_bound(db, agent_name: str) -> bool:
    """`running_turn_restricts` for the files and tools the owner keeps for
    themselves (trinity-enterprise#1636): is any RUNNING turn on `agent_name`
    one that `deny_list_binds`? Fails closed."""
    return _running_turn_restricts(db, agent_name, lambda _db, _name, tier, kind: deny_list_binds(tier, kind))


def holds_shell_below_standing_work(db, agent_name: str, tier: str, kind: Optional[str]) -> bool:
    """A turn that runs shell commands but may not set up standing work: a
    seated person's, or a visitor's while the owner has `visitor_shell` on."""
    return (restricts_standing_work(db, agent_name, tier, kind)
            and shell_allowed(db, agent_name, tier, kind))


def _ledger_instant(value) -> Optional[str]:
    """`value` (a datetime or an ISO string) as the ledger's ISO-Z text, always
    with microseconds so it compares with the stored strings as an instant.
    None when it is missing or cannot be read."""
    try:
        moment = parse_iso_timestamp(value) if isinstance(value, str) else value
        if not isinstance(moment, datetime):
            return None
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    except (TypeError, ValueError):
        return None


def running_shell_turn_restricts_standing_work(db, agent_name: str, since=None) -> bool:
    """Is any RUNNING turn on `agent_name` one that
    `holds_shell_below_standing_work`? Read from the ledger. Fails closed.

    With `since` (when a row started), any such turn that was running at some
    moment from then on counts too, so a row is judged by every turn that ran
    beside it, not only by the ones still running when it is judged."""
    return _running_turn_restricts(db, agent_name, holds_shell_below_standing_work,
                                   since=_ledger_instant(since))


# --- the turn an agent's key is acting in (#2392 header, ent#926) ------------

MANUAL_EXECUTION_ID = "manual"


def acting_turn(db, principal) -> Optional[Tuple[str, Optional[str], Optional[int]]]:
    """`turn_actor` for the turn an AGENT-scoped key is acting in, or None when
    it is not acting in one (another principal, no header, `manual`). Computed
    once per request: the principal object is per request."""
    agent = getattr(principal, "agent_name", None)
    if getattr(principal, "mcp_scope", None) != "agent" or not (isinstance(agent, str) and agent):
        return None
    run = getattr(principal, "_acting_execution_id", None)
    if not run or run == MANUAL_EXECUTION_ID:
        return None
    cached = getattr(principal, "_acting_turn_cache", None)
    if cached is not None:
        return cached
    result = turn_actor(db, agent, run)
    try:
        principal._acting_turn_cache = result
    except (AttributeError, ValueError):  # a stand-in principal that will not take it
        pass
    return result


def seat_turn_schedule_person(db, principal) -> Optional[int]:
    """The seated person an agent key may create a schedule as, or None
    (trinity-enterprise#1623).

    A schedule the key creates is recorded as the key's owner, so a seated
    person's turn was refused it (`restricts_standing_work`). It is recorded
    as that person instead, and only when nobody else can be behind the call:

      * the request names its turn (`X-Trinity-Execution-Id`), and that turn
        is RUNNING on the key's agent and rates `(owner, seat, P)`;
      * every running turn on the agent that `restricts_standing_work` is P's
        own seated turn. The owner's own turn may run beside it (stated
        limit: a schedule the key creates then is P's, and never gets more
        than the owner's turn already has).

    The ledger is read like `running_share_people`, so a forged or omitted
    header can only lose the answer, never move it to someone else. Anything
    unreadable is None, which keeps the 403. Never raises."""
    agent = getattr(principal, "agent_name", None)
    run = getattr(principal, "_acting_execution_id", None)
    try:
        acting = acting_turn(db, principal)
        if acting is None or not isinstance(agent, str):
            return None
        tier, kind, person = acting
        person = _int_or_none(person)
        if tier != OWNER or kind != SEAT or person is None:
            return None
        named_running = False
        for row, (r_tier, r_kind, _) in _rated_rows(db, agent, db.get_running_turn_attribution(agent)):
            if _field(row, "id") == run:
                named_running = True
            if not restricts_standing_work(db, agent, r_tier, r_kind):
                continue
            if r_tier != OWNER or r_kind != SEAT or turn_person(db, agent, row) != person:
                return None
        return person if named_running else None
    except Exception:  # noqa: BLE001 - fail closed: the standing-work refusal stands
        logger.warning("[ent#1623] could not tell whose seated turn a schedule is for", exc_info=True)
        return None


def is_connector_key(principal) -> bool:
    """Did a connector key authenticate this request (#5227)? Either field is
    enough: `connector_agent` names the key's one agent, and the key's scope is
    `connector`.

    Not `connector_service.is_connector_principal`, which also answers yes for a
    person signed in from an app: that person keeps their own turn."""
    bound = getattr(principal, "connector_agent", None)
    return (isinstance(bound, str) and bool(bound)) or getattr(principal, "mcp_scope", None) == "connector"


def turn_origin_user_id(db, principal) -> Optional[int]:
    """The `source_user_id` a turn this caller dispatches carries.

    An agent's key resolves to the agent's OWNER, so a turn it dispatches while
    acting for a shared person (a self-task, a call to another agent, a fan-out)
    would run as the owner. It carries that person instead, or no user for a
    visitor or a person with no account, so the child turn is no higher than its
    parent (ruling 2026-10-19): a row that names nobody and did not come in
    through a visitor's door is a shared person with nobody behind it.

    A connector key carries no user (#5227). The key is one shared secret that
    proves no one's identity, so its turn is not the minting user's: the row
    names nobody, its trigger is `mcp` (`chat_signals.chat_trigger`), and `_rate`
    answers a visitor."""
    if is_connector_key(principal):
        return None
    acting = acting_turn(db, principal)
    if acting is None or _is_the_owners_own(acting):
        return getattr(principal, "id", None)
    return acting[2]


def _is_the_owners_own(acting: Tuple[str, Optional[str], Optional[int]]) -> bool:
    """An OWNER answer with no person behind it. An owner turn that is a
    person's by rule (`member`, `delegated`, `seat`) still dispatches as that
    person, so the next row records who the work is for and the next agent
    rates them again (trinity-enterprise#1148, #1318)."""
    tier, kind, person = acting[0], acting[1], acting[2]
    return tier == OWNER and not (kind in (MEMBER, DELEGATED, SEAT) and person)


def turn_origin_is_unnamed_person(db, principal) -> bool:
    """Whether this caller acts in a turn rated a shared person with nobody
    behind it (trinity-enterprise#1392): a person who has no account, and every
    other turn whose row names nobody and did not come in through a visitor's
    door (a task the agent sent while acting for such a person or for a
    visitor, a wake for an ask that recorded no turn, whoever answered). A
    visitor's own turn at the door is not one.

    `turn_origin_user_id` answers None for such a turn, as it does for a
    visitor's, and the row it stamps is rated a shared person with nobody
    behind it (`_rate`), never a visitor. A producer that must not act for a
    person it cannot name (placing a phone call) asks this first and refuses."""
    acting = acting_turn(db, principal)
    return (
        acting is not None
        and not _is_the_owners_own(acting)
        and acting[1] == PERSON
        and not acting[2]
    )


def admin_role_would_lift(db, person, agent_name: str) -> bool:
    """Would a row that names `person` and cannot say an agent sent it rate a
    turn on `agent_name` by an admin's role alone
    (abilityai/trinity-enterprise#1857)? True also for an admin seated there,
    whose seat is narrower than the role (`held_to_person`). False for anyone
    who is not an admin, and on an agent the admin is the recorded owner of."""
    if not _is_admin(db, person):
        return False
    tier, kind, _ = _person_tier(db, person, agent_name, by_agent=True)
    return held_to_person(tier, kind)


def turn_origin_drops_admin_role(db, principal, agent_name: str) -> bool:
    """Would naming the person of this agent key's turn give a turn on
    `agent_name` an admin's role that the key does not carry
    (abilityai/trinity-enterprise#1857)?

    For a producer whose row cannot say an agent sent it (a room turn, a phone
    call's tool turn); see `admin_role_would_lift`. False for a person's own
    request."""
    if not getattr(principal, "agent_name", None):
        return False
    return admin_role_would_lift(db, turn_origin_user_id(db, principal), agent_name)


def turn_origin_execution_id(db, principal) -> Optional[str]:
    """The `continues_execution_id` a turn this caller dispatches records: the
    AGENT key's acting turn (`X-Trinity-Execution-Id`) when it is running on the
    key's agent, else None (trinity-enterprise#1225). The callee's wake
    continues this turn; the callee itself is never rated by it."""
    agent = getattr(principal, "agent_name", None)
    if getattr(principal, "mcp_scope", None) != "agent" or not (isinstance(agent, str) and agent):
        return None
    return continuation_origin(db, agent, getattr(principal, "_acting_execution_id", None))


# Whose turn an agent did something in, as `turn_author` records it.
AUTHOR_USER = "user"
AUTHOR_SCHEDULE = "schedule"
AUTHOR_NOBODY = "nobody"


def turn_author(db, principal) -> Optional[str]:
    """Whose turn an agent's own act is made in, for the record only
    (abilityai/trinity-enterprise#1632): `user:<id>`, `schedule:<id>`, or
    `nobody` for a turn with no platform account behind it. An admin acting as
    the agent is that admin.

    None when it is not known, and never `nobody` then: no turn header,
    `manual`, a turn that is not RUNNING on the key's agent, a schedule or a
    continued turn that cannot be read, a matched account that is gone. An agent
    with two running turns can name the other one; it can never name a turn it
    is not running. Never an authorization input. Never raises."""
    from dependencies import act_as_agent_of

    try:
        if act_as_agent_of(principal):
            return f"{AUTHOR_USER}:{principal.id}"
        agent = getattr(principal, "agent_name", None)
        run = getattr(principal, "_acting_execution_id", None)
        if (getattr(principal, "mcp_scope", None) != "agent" or not (isinstance(agent, str) and agent)
                or not run or run == MANUAL_EXECUTION_ID):
            return None
        turn = db.get_turn_attribution(run)
        if not turn or _field(turn, "agent_name") != agent:
            return None
        status = _field(turn, "status")
        if getattr(status, "value", status) != "running":
            return None
        turn = rated_turn(db, agent, turn)
        if turn is None:
            return None
        is_run, schedule = run_schedule(db, agent, turn)
        if is_run:
            return f"{AUTHOR_SCHEDULE}:{_field(schedule, 'id')}" if schedule is not None else None
        person = turn_person(db, agent, turn)
        if person is not None:
            return f"{AUTHOR_USER}:{person}"
        if (_field(turn, "triggered_by") or "").lower() in CONTINUATION_TRIGGERS:
            return None  # a continuation with no link: the turn it continues is not known
        if _door_person(db, turn)[0]:
            return None  # the matched account is gone, suspended or unreadable
        email = _field(turn, "source_user_email")
        if _field(turn, "source_channel") in _PERSON_EMAIL_CHANNELS and isinstance(email, str):
            db.get_user_by_email(email.strip().lower())  # `turn_person` hides a failed read
        return AUTHOR_NOBODY
    except Exception:  # noqa: BLE001 - a record: not known is the safe answer
        logger.warning("[ent#1632] could not tell whose turn an agent acts in", exc_info=True)
        return None


def turn_origin_email(db, principal, default: Optional[str]) -> Optional[str]:
    """The `source_user_email` matching `turn_origin_user_id`: none for a
    connector key (#5227)."""
    if is_connector_key(principal):
        return None
    acting = acting_turn(db, principal)
    if acting is None or _is_the_owners_own(acting):
        return default
    person = acting[2]
    if not person:
        return None
    return recorded_email(db.get_user_by_id(person) or {})
