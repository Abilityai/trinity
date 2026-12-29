"""A runtime that cannot scope a shared person's turn does not run one
(trinity-enterprise#926, ruling 2026-10-19).

On Claude Code the turn-tier hook (`/opt/trinity/hooks/turn-tier-guard.py`)
holds a turn for a person the agent is merely shared with to the paths the
Files API allows them, and gives it no shell. Gemini CLI and Codex run no Claude
Code hooks, and their own sandboxes need user namespaces the container does not
grant (see `codex_runtime._resolve_sandbox_mode`). OpenCode runs no Claude Code
hooks either, and its per-turn tool policy is the agent's read-only mode and
guardrails, not a fence for one person (trinity-enterprise#1384). So on those
runtimes such a turn is refused before the CLI starts, with a reason that names
what to do. A channel or public-link visitor's turn runs while the owner leaves
the `visitor_shell` guardrail on; the platform's `shell` answer says. Not on
OpenCode (trinity-enterprise#1382): its guard bridge runs the guardrail hooks
but not the turn-tier fence for the file tools, so a visitor's turn is refused
there by name (`VISITOR_NOT_FENCED`) whatever the switch says.

This is the one place every turn passes on its way to a non-Claude runtime: the
backend's push to /api/task, the sync /api/chat, and a turn the pull worker
claimed (#3127). The backend decides the tier from the execution row, through
the same `turn-tier` route the hook asks, using the agent's own key.

A call with no execution id is not a platform turn (a terminal, a manual run)
and is not asked about, as in the hook.

A schedule's runs are rated by its creator, and nobody is chatting in them
(trinity#4281). For such a run the answer also carries why (`cause`, the
schedule's name, its creator, a `remedy` code), and the refusal names those
instead of a shared person, keyed on `cause`, never on `kind`. Switching the
runtime would not help that run, so the text does not suggest it. An answer
with no `cause` gets the text it always got.
"""
import asyncio
import logging
import os
import re
from typing import NamedTuple, Optional
from urllib.parse import quote

import httpx
from fastapi import HTTPException

from .. import denied_access
from ..state import agent_state

logger = logging.getLogger(__name__)

DEFAULT_BACKEND_URL = "http://backend:8000"
TURN_TIER_PATH = "/api/agents/{agent}/executions/{run}/turn-tier"
HTTP_TIMEOUT_SECONDS = 5.0

REFUSED = (
    "This turn is for a person the agent is shared with, and this agent runs on {runtime}, "
    "which cannot limit what such a turn may do. Only the agent's owner can run it here; "
    "the owner can switch the agent to Claude Code to let shared people use it."
)
REFUSED_VISITOR = (
    "This conversation comes from a channel or a public link, and the agent's owner has "
    "not allowed those to run on {runtime}. The owner can allow it in the agent's "
    "Guardrails settings."
)
# trinity-enterprise#1318: a person seated on the agent, held back by the
# owner's switch (`reason` on a share answer). The hook's copy says the same
# (`hooks/turn-tier-guard.py`); the words name no seat kind.
SEAT_REACH_OFF = "seat_reach_off"
REFUSED_SEAT_REACH_OFF = (
    "This turn is for a person seated on this agent, and the agent's owner has turned off "
    "the agent working in full for them here, so it does not run on {runtime}. The owner can "
    "turn it back on in the agent's Guardrails settings."
)
# trinity-enterprise#1636: the owner keeps files or tools for themselves. A turn
# held to that does not run where nothing can hold it to one path.
DENIED_ACCESS = "denied_access"
REFUSED_DENIED_ACCESS = (
    "The owner of this agent has kept some of its files or tools for themselves, and this agent "
    "runs on {runtime}, which cannot keep a turn away from them. So only the agent's owner can run "
    "it here. The owner can clear that list in the agent's Guardrails settings, or switch the agent "
    "to Claude Code."
)
DENIED_LIST_OUT_OF_DATE = (
    "The list of files and tools the agent's owner keeps for themselves has changed and has not "
    "reached this agent yet, so this turn did not run. The owner can save the list again or restart "
    "the agent."
)
# The class the backend and the pull sink read off the refusal (ent#926).
ERROR_CODE = "turn_refused"

# abilityai/trinity-enterprise#1382 (owner ruling 2026-12-17): a runtime that
# runs the guardrail hooks but not the turn-tier fence for the file tools
# (OpenCode: `hooks/opencode-bridge.py` exempts `turn-tier-guard.py`) refuses a
# channel or public-link visitor's turn whatever `visitor_shell` says. With the
# switch on such a turn would hold the shell AND file tools no fence holds to
# the visitor's paths; with it off, the old text would send the owner to a
# switch that cannot help here. Named by `reason` on the typed body and in the
# log; the sentence keeps the "cannot limit what such a turn may do" phrase the
# backend recognises a refusal by (`public_chat_service._TURN_REFUSED_MARKERS`).
VISITOR_NOT_FENCED = "visitor_cannot_run_on_runtime"
REFUSED_VISITOR_NOT_FENCED = (
    "This conversation comes from a channel or a public link, and this agent runs on {runtime}, "
    "which cannot limit what such a turn may do, so it did not run, even where the owner lets "
    "visitors run commands. The owner can switch the agent to Claude Code to take these conversations."
)

# A run refused because of its schedule (trinity#4281). The same facts as the
# hook's copy (`hooks/turn-tier-guard.py`), which a test pins. The name and the
# label are text a share holder chose, so they are bounded before use.
SCHEDULE_UNREADABLE = "schedule_unreadable"
CODE_SHAPE = re.compile(r"[a-z0-9_]{1,64}")
SCHEDULE_LABEL_MAX = 80
CREATOR_LABEL_MAX = 64
SCHEDULE_REMEDIES = {
    "take_over": "the agent's owner or an admin to take it over",
    "recreate": "the agent's owner or an admin to re-create it as their own and disable this one",
    "repair_agent_owner": "an admin to restore this agent's owner record",
}
SCHEDULE_REMEDY_GENERIC = "the agent's owner or an admin to take it over or re-create it as their own"
REFUSED_SCHEDULE = (
    "This run is {name}, not a chat. {runs_as}, and this agent runs on {runtime}, which cannot "
    "limit what such a turn may do, so it did not run. The schedule needs {remedy}."
)
REFUSED_SCHEDULE_UNREADABLE = (
    "This run is a scheduled task whose schedule can no longer be read (it was deleted or changed "
    "after the run was queued), not a chat, so it does not have the agent's owner's access. This "
    "agent runs on {runtime}, which cannot limit what such a turn may do, so it did not run."
)
COULD_NOT_CHECK = (
    "Trinity could not be reached to check whose turn this is, so it did not run on "
    "{runtime}. Try again in a moment."
)
# The class an answer that could not be checked carries (trinity-enterprise#978):
# answered 502, never 503, because every caller reads a 503 as an auth failure
# (the subscription walk, the AUTH breaker code), and typed so the backend, the
# async callback and the pull sink each name it instead of guessing from the
# status. Claude Code's check (`managed_hooks.require_hooks_or_owner`) answers
# the same body. The backend also recognises the sentence above from an older
# image's 503 (`failure_classifier.TURN_CHECK_UNAVAILABLE_MARKERS`), so its
# wording is pinned by a test.
UNAVAILABLE_ERROR_CODE = "turn_check_unavailable"


def could_not_check(runtime: str) -> dict:
    """The typed 502 body for a turn whose tier the platform could not tell."""
    return {"message": COULD_NOT_CHECK.format(runtime=runtime), "error_code": UNAVAILABLE_ERROR_CODE}


def _agent_name() -> str:
    return agent_state.agent_name or os.getenv("AGENT_NAME") or os.getenv("TRINITY_AGENT_NAME") or ""


async def fetch_tier(agent: str, run: str) -> str:
    """The platform's answer for this turn: owner | share | unknown | unreachable."""
    return (await fetch_turn(agent, run))[0]


def bounded_label(value, limit: int) -> Optional[str]:
    """`value` with control, format and separator characters replaced, whitespace
    runs folded to one space, cut to `limit` characters; None when nothing is left."""
    if not isinstance(value, str):
        return None
    text = " ".join("".join(ch if ch.isprintable() else " " for ch in value).split())
    return text[:limit].rstrip() or None


def schedule_detail(answer: dict) -> Optional[dict]:
    """Why a schedule-backed shared turn is not the owner's (trinity#4281):
    `{cause, schedule, creator, remedy}` from the platform's answer, or None when
    it names no cause. The labels are bounded, and an email loses its domain."""
    cause = answer.get("cause")
    if not isinstance(cause, str) or not CODE_SHAPE.fullmatch(cause):
        return None
    creator = answer.get("creator")
    if isinstance(creator, str) and "@" in creator:
        creator = creator.split("@", 1)[0]
    remedy = answer.get("remedy")
    return {"cause": cause,
            "schedule": bounded_label(answer.get("schedule"), SCHEDULE_LABEL_MAX),
            "creator": bounded_label(creator, CREATOR_LABEL_MAX),
            "remedy": remedy if isinstance(remedy, str) and remedy in SCHEDULE_REMEDIES else None}


def schedule_runs_as(cause: str, creator: Optional[str]) -> str:
    """Whose access a schedule's runs have, by the answer's cause."""
    named = f", {creator}" if creator else ""
    if cause == "creator_not_owner_tier":
        return f"It runs with the access of the person who created it{named}, who is not this agent's owner or an admin"
    if cause == "creator_missing":
        return "It runs with the access of the person who created it, an account that no longer exists"
    if cause == "agent_has_no_owner":
        return f"This agent has no owner on record, so it runs with the access of the person who created it{named}"
    return f"It runs with the access of the person who created it{named}, not with an owner's"


def schedule_refusal(runtime: str, detail: dict) -> str:
    """The refusal for a run refused because of its schedule."""
    if detail["cause"] == SCHEDULE_UNREADABLE:
        return REFUSED_SCHEDULE_UNREADABLE.format(runtime=runtime)
    name = f"the scheduled task '{detail['schedule']}'" if detail["schedule"] else "a scheduled task"
    return REFUSED_SCHEDULE.format(name=name, runs_as=schedule_runs_as(detail["cause"], detail["creator"]),
                                   runtime=runtime,
                                   remedy=SCHEDULE_REMEDIES.get(detail["remedy"], SCHEDULE_REMEDY_GENERIC))


async def _ask(agent: str, run: str):
    """(tier, answer): owner or share with the platform's answer, or unknown or
    unreachable with an empty one."""
    key = os.getenv("TRINITY_MCP_API_KEY")
    if not key or not agent:
        return "unreachable", {}
    base = (os.getenv("TRINITY_BACKEND_URL") or DEFAULT_BACKEND_URL).rstrip("/")
    url = base + TURN_TIER_PATH.format(agent=quote(agent, safe=""), run=quote(run, safe=""))
    try:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_SECONDS) as client:
            response = await client.get(url, headers={"Authorization": f"Bearer {key}"})
    except Exception as exc:
        # Any failure to ask is no answer, as in the hook's request loop (`ask_turn`): httpx also
        # raises outside `httpx.HTTPError` (`InvalidURL` for a backend URL that does
        # not parse, an encoding error for a key that cannot go in a header, an
        # httpcore error it failed to map), and an escape would reach the caller as
        # a bare 500 instead of the typed 502 (#4396). Cancellation still propagates.
        # The class only: the message can carry the URL or a piece of the key.
        logger.warning(f"event=turn_scope_unreachable error={type(exc).__name__}")
        return "unreachable", {}
    if response.status_code == 404:
        return "unknown", {}
    if response.status_code != 200:
        return "unreachable", {}
    try:
        answer = response.json()
        tier = answer.get("tier")
    except (ValueError, AttributeError):
        return "unreachable", {}
    if tier not in ("owner", "share"):
        return "unreachable", {}
    return tier, answer


async def fetch_turn(agent: str, run: str):
    """(tier, may_run, kind, schedule) for this turn; may_run is False unless the
    platform says True; kind is `person` or `visitor` for a share turn, or
    `seat_reach_off` for a seated person the owner's switch holds back, or
    `denied_access` for a turn this runtime cannot hold to the owner's list, else
    None; schedule is `schedule_detail` for a share turn, else None."""
    tier, answer = await _ask(agent, run)
    if tier not in ("owner", "share"):
        return tier, False, None, None
    kind = answer.get("kind") if answer.get("kind") in ("person", "visitor") else None
    # Only on a share answer: the reason chooses words, it never widens.
    if tier == "share" and answer.get("reason") == SEAT_REACH_OFF:
        kind = SEAT_REACH_OFF
    if answer.get("reason") == DENIED_ACCESS and answer.get("shell") is not True:
        kind = DENIED_ACCESS
    schedule = schedule_detail(answer) if tier == "share" else None
    return tier, answer.get("shell") is True, kind, schedule


class Denied(NamedTuple):
    """What a Claude turn starts without: tools by name, and the permission
    rules that close the paths."""
    tools: tuple
    rules: tuple


class TurnStart(NamedTuple):
    """How a Claude turn starts: may the CLI open the files the message mentions,
    and what the owner keeps from it (None for nothing)."""
    file_mentions: bool = False
    denied: Optional[Denied] = None


async def turn_start(execution_id: Optional[str]) -> TurnStart:
    """What the platform says about how this Claude turn starts, in one question.

    File mentions only when it says True: no
    execution id, no answer, or an older platform's answer means no, and the turn
    still runs.

    The owner's list (trinity-enterprise#1636): a turn held to it starts without
    the listed tools and with the listed paths closed, and only when this
    container holds the list the platform names. With no answer, a container that
    holds one does not start the turn: nobody could say whose it is. No execution
    id is no platform turn (a terminal, a manual run), as in the hooks."""
    if not execution_id:
        return TurnStart()
    try:
        # httpx limits each phase on its own; this is the whole wait before the spawn.
        tier, answer = await asyncio.wait_for(_ask(_agent_name(), execution_id), HTTP_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        tier, answer = "unreachable", {}
    mentions = answer.get("mentions") is True
    if not mentions:
        logger.info(f"event=file_mentions_off execution_id={execution_id} tier={tier}")
    return TurnStart(mentions, _denied(execution_id, tier, answer))


def _denied(execution_id: str, tier: str, answer: dict) -> Optional[Denied]:
    held = denied_access.load()
    has_list = bool(held["paths"] or held["tools"])
    if tier == "unreachable":
        if not has_list:
            return None
        logger.info(f"event=denied_access_not_checked execution_id={execution_id}")
        raise HTTPException(status_code=502, detail=could_not_check("Claude Code"))
    if tier != "unknown":
        rev = answer.get("denied_rev")
        if answer.get("bound") is False or rev is None:
            return None         # the owner's own turn, or no list
        if rev != held["rev"]:
            logger.info(f"event=denied_access_out_of_date execution_id={execution_id}")
            raise HTTPException(status_code=403, detail={"message": DENIED_LIST_OUT_OF_DATE,
                                                         "error_code": ERROR_CODE})
    if not has_list:
        return None
    logger.info(f"event=denied_access_held execution_id={execution_id} tier={tier}")
    return Denied(tuple(denied_access.tool_names(held["tools"])), tuple(denied_access.read_rules(held["paths"])))


async def require_owner_tier(runtime: str, execution_id: Optional[str], *,
                             refuse_visitors: bool = False) -> None:
    """Raise unless this turn acts for the agent's owner (or there is no platform turn).

    ``refuse_visitors``: a channel or public-link visitor's turn is refused even
    where the platform would give it the shell (trinity-enterprise#1382), on a
    runtime whose file tools no turn-tier fence holds."""
    if not execution_id:
        return
    tier, may_run, kind, schedule = await fetch_turn(_agent_name(), execution_id)
    if refuse_visitors and tier == "share" and kind == "visitor":
        logger.info(f"event=turn_scope_refused runtime={runtime} execution_id={execution_id} tier={tier} "
                    f"kind={kind} reason={VISITOR_NOT_FENCED}")
        raise HTTPException(status_code=403, detail={
            "message": REFUSED_VISITOR_NOT_FENCED.format(runtime=runtime),
            "error_code": ERROR_CODE,
            "reason": VISITOR_NOT_FENCED,
        })
    if may_run:
        return
    cause = schedule["cause"] if schedule else None
    logger.info(f"event=turn_scope_refused runtime={runtime} execution_id={execution_id} tier={tier} "
                f"kind={kind} cause={cause}")
    if tier == "unreachable":
        raise HTTPException(status_code=502, detail=could_not_check(runtime))
    if schedule:
        text = schedule_refusal(runtime, schedule)
    else:
        text = {"visitor": REFUSED_VISITOR, SEAT_REACH_OFF: REFUSED_SEAT_REACH_OFF,
                DENIED_ACCESS: REFUSED_DENIED_ACCESS}.get(
            kind, REFUSED).format(runtime=runtime)
    # A typed body: the pull sink reads `error_code` off it (#3012), and the
    # backend answers 403, so no caller retries a refusal that cannot change.
    raise HTTPException(status_code=403, detail={"message": text, "error_code": ERROR_CODE})
