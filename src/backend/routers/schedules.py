# mcp: schedules.ts (schedule CRUD, toggle, trigger, executions) + executions.ts (list_recent_executions → GET /{name}/executions; get_execution_result → GET /{name}/executions/{id}, /log); none for take-over — a human-only grant, refused to agent keys (#4281), or for email-me — a person-only grant that mails as the platform (ent#1391)
"""
Schedule management routes for the Trinity backend.

Provides CRUD operations for agent schedules and execution history.

IMPORTANT: Route ordering matters! Static routes like /scheduler/status must be
defined BEFORE dynamic routes like /{name}/schedules to avoid FastAPI matching
"scheduler" as an agent name.
"""

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse
from typing import List, Optional
from datetime import datetime
from types import SimpleNamespace
import asyncio
import json
import os
import logging
import httpx

from models import (
    AgentSchedulesSummaryResponse,
    ExecutionResponse,
    ExecutionSummary,
    ScheduleAnalyticsResponse,
    ScheduleEmailMeRequest,
    ScheduleResponse,
    ScheduleTakeOverRequest,
    ScheduleTriggerRequest,
    ScheduleUpdateRequest,
    User,
    WebhookStatusResponse,
)
from dependencies import (
    acting_person_view,
    acting_turn_reach,
    names_its_own_running_turn,
    own_dispatch_reach,
    acting_turn_user_id,
    agent_may_reach,
    agent_principal_name,
    capability_fence,
    is_fleet_admin,
    is_person_principal,
    person_or_capability_admits,
    require_person,
    require_person_or_capability,
    seat_turn_schedule_person,
    agent_viewer_tier,
    VIEWER_KEY,
    VIEWER_OWNER,
    VIEWER_SHARE,
    row_is_acting_turns,
    row_is_persons_workspace_turn,
    row_is_own_agents_dispatch,
    row_is_persons_earlier_run,
    row_is_viewers,
    viewer_row_scope,
    get_current_user,
    get_authorized_agent,
    AuthorizedAgent,
    OwnedAgent,
    CurrentUser,
    assert_admin,
    assert_agent_access,
    resolve_source_agent,
)
from database import db, Schedule, ScheduleCreate, ScheduleExecution
from db.schedules.executions import SCHEDULED_RUN_STATUS_FIELDS
from services import (
    dispatch_admission_service,
    schedule_fire_state,
    schedule_stop_notice,
    schedule_take_over_service,
    schedule_tier_alerts,
    skill_gate_map_service,
    turn_tier_service,
)
from services import execution_attribution  # ent#1105
from services import opencode_run_record  # #5389
from services import schedule_result_email  # ent#1391
from services import agent_run_state  # #4891
from services.platform_audit_service import platform_audit_service, AuditEventType
from utils import request_memo
from utils.helpers import to_utc_iso
from utils.public_url import public_base_url
from services.schedule_validation import (
    ScheduleValidationError,
    validate_cron_expression,
    validate_timezone,
)
from services.webhook_signature import SIGNATURE_HEADER as WEBHOOK_SIGNATURE_HEADER

_ANALYTICS_VALID_WINDOWS = frozenset({24, 168, 720})  # #868
# #1115: Overview/Schedules-tab scorecard windows → hours (matches the #1107
# Overview selector: 7 / 14 / 30 days).
_SUMMARY_WINDOW_HOURS = {"7d": 168, "14d": 336, "30d": 720}

logger = logging.getLogger(__name__)

# Dedicated scheduler URL (scheduler service runs on port 8001)
SCHEDULER_URL = os.getenv("SCHEDULER_URL", "http://scheduler:8001")

router = APIRouter(prefix="/api/agents", tags=["schedules"])


# =============================================================================
# SCHEDULER STATUS ENDPOINT (must be before /{name}/* routes!)
# =============================================================================

@router.get("/scheduler/status")
async def get_scheduler_status(
    current_user: User = Depends(get_current_user)
):
    """
    Get scheduler status (admin only).

    Returns information about the scheduler state and scheduled jobs
    from the dedicated scheduler service.
    """
    assert_admin(current_user)

    # Call dedicated scheduler service for status
    try:
        async with httpx.AsyncClient() as client:
            response = await client.get(
                f"{SCHEDULER_URL}/status",
                timeout=10.0
            )

            if response.status_code == 200:
                return response.json()
            else:
                logger.warning(f"Scheduler status failed: {response.status_code}")
                return {"running": False, "error": "Scheduler unavailable"}

    except httpx.ConnectError:
        logger.warning(f"Cannot connect to scheduler at {SCHEDULER_URL}")
        return {"running": False, "error": "Scheduler unavailable"}
    except httpx.TimeoutException:
        logger.warning(f"Timeout connecting to scheduler")
        return {"running": False, "error": "Scheduler timeout"}


# Schedule CRUD Endpoints


def _schedule_name_key(schedule_name: Optional[str]) -> str:
    """#4892: two schedule names are the same name when they match trimmed and
    case-folded."""
    return (schedule_name or "").strip().casefold()


def _refuse_taken_schedule_name(
    agent_name: str, requested_name: Optional[str], exclude_id: Optional[str] = None
) -> None:
    """#4892: one live schedule per name on an agent.

    Two schedules named "Weekly digest" on one agent could only be told apart
    by their ids — in the UI, in a schedule list over MCP, in a notification.
    Names are compared trimmed and case-insensitively, so "weekly digest " is
    the same name; soft-deleted schedules do not count (`list_agent_schedules`
    excludes them). `exclude_id` is the schedule being renamed, which never
    clashes with itself. Check-then-write: two creates racing in the same
    instant can still both land — there is no unique index, which existing
    duplicates would block.
    """
    if not requested_name:
        return
    wanted = _schedule_name_key(requested_name)
    for existing in db.list_agent_schedules(agent_name):
        if existing.id == exclude_id:
            continue
        if _schedule_name_key(existing.name) == wanted:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={
                    "code": "schedule_name_taken",
                    "message": (
                        f'This agent already has a schedule named "{existing.name}". '
                        "Choose a different name, or change that schedule instead."
                    ),
                },
            )


def _enforce_timeout_below_agent_cap(agent_name: str, requested_seconds: int) -> None:
    """#929 Approach A: refuse a schedule timeout above the agent cap.

    `agent_ownership.execution_timeout_seconds` is the hard ceiling.
    Raises HTTPException(400) with a structured `detail` dict so clients
    can branch on `detail["error"] == "schedule_timeout_exceeds_agent_cap"`.

    Callers must guard with `is not None` — after #913 both
    `ScheduleCreate.timeout_seconds` and `ScheduleUpdateRequest.timeout_seconds`
    are `Optional[int]`, and `None > int` raises TypeError in Python 3.
    """
    cap = db.get_execution_timeout(agent_name)
    if requested_seconds > cap:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": "schedule_timeout_exceeds_agent_cap",
                "message": (
                    f"Schedule timeout {requested_seconds}s exceeds agent "
                    f"execution_timeout_seconds {cap}s. Raise the agent cap "
                    f"first: the agent's owner sets it via PUT /api/agents/{agent_name}/timeout "
                    "(an agent key cannot)."
                ),
                "agent_cap_seconds": cap,
                "requested_seconds": requested_seconds,
            },
        )


def _viewer_id(current_user) -> Optional[int]:
    """Who the caller is here: the person an agent's key acts for in their turn
    (`acting_turn_user_id`), else the caller."""
    acting = acting_turn_user_id(current_user)
    return acting if acting is not None else getattr(current_user, "id", None)


def _can_manage_webhook(schedule, agent_name: str, current_user: User, viewer_tier: Optional[str] = None,
                        viewer_id: Optional[int] = None) -> bool:
    """The share-tier half of who may mint, rotate, revoke or read a schedule's
    webhook (ent#875).

    A webhook URL is a bearer credential that triggers the schedule with the
    agent's own authority, so it is held by the schedule's creator or the agent
    owner (an admin included) — not by everyone the agent is merely shared with.
    This check passes the owner, admin and key tiers; the principal half is the
    routes' decorator, `require_person_or_capability("schedules.manage")`
    (trinity-enterprise#719: a person, or an agent key holding the grant on an
    agent its owner owns; the system key is refused). A share holder needs to
    be the creator (`agent_schedules.owner_id`). A schedule with no recorded
    creator is the owner's alone. An agent's key in a person's turn is compared
    as that person (`_viewer_id`), like the rest of what it reads there.
    `viewer_tier` and `viewer_id` are the caller's `agent_viewer_tier` and
    `_viewer_id`, when the request already computed them."""
    if _is_agent_third_party(current_user, getattr(schedule, "deliver_to_workspace_email", None)):
        return False
    if (viewer_tier if viewer_tier is not None else agent_viewer_tier(current_user, agent_name)) != VIEWER_SHARE:
        return True
    uid = viewer_id if viewer_id is not None else _viewer_id(current_user)
    owner_id = getattr(schedule, "owner_id", None)
    return isinstance(uid, int) and owner_id is not None and owner_id == uid


# One sentence for every webhook route a non-creator share holder is refused on.
_WEBHOOK_FORBIDDEN_DETAIL = {
    "code": "webhook_owner_or_creator",
    "message": "Only the schedule's creator or the agent's owner can manage its webhook.",
}


def _assert_can_manage_webhook(schedule, agent_name: str, current_user: User) -> None:
    # ent#1063: first, so an agent holding `schedules.manage` gets the named refusal.
    _refuse_agent_third_party(current_user, getattr(schedule, "deliver_to_workspace_email", None))
    if not _can_manage_webhook(schedule, agent_name, current_user):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=dict(_WEBHOOK_FORBIDDEN_DETAIL))


class _ScheduleView:
    """What one request knows about its caller on `agent_name`, computed once
    for every schedule it answers (a list must not pay a viewer-tier or a
    creator lookup per row, #4281)."""

    def __init__(self, agent_name: str, current_user: User):
        self.tier = agent_viewer_tier(current_user, agent_name)
        self.admits_webhook = person_or_capability_admits(current_user, "schedules.manage", agent_name)
        self.viewer_id = _viewer_id(current_user)
        # The creator is named to the owner tier and to a key at the key tier,
        # not to a share holder (#4281). An agent key reads as share in a shared
        # person's turn (ent#926) and on an agent its owner does not own
        # (trinity-enterprise#1844).
        self.show_creator = self.tier in (VIEWER_OWNER, VIEWER_KEY)
        # Who may take a schedule over: a person at the owner tier (#4281).
        self.owner_tier_person = self.tier == VIEWER_OWNER and _is_person(current_user)
        self.lookups = turn_tier_service.RunTierLookups(db)
        # #4902: what the fire answer needs about the agent, read once per
        # request and off the event loop (`load_fire_facts`).
        self.fire_facts: Optional[schedule_fire_state.AgentFireFacts] = None
        # abilityai/trinity-enterprise#1401: whether this caller may try to
        # turn result mail on for themselves. The same for every schedule, so
        # read once, in `load_fire_facts`'s thread. False until read.
        self._user = current_user
        self.can_email_results = False
        # #4969: this instance answered that it cannot deliver, so an emailed
        # schedule's mail does not go. From the same single check. False until
        # read, and when the check could not answer.
        self.cannot_deliver = False
        # #5389: {saved model: (the model the runs use, where it comes from)},
        # read once per distinct saved model in `load_fire_facts`'s thread.
        self.run_models: dict = {}

    async def load_fire_facts(self, agent_name: str, schedules=()) -> None:
        """Read autonomy, the container, the sync freeze and each delivery
        address once, in a worker thread: db and Docker reads never run on
        the event loop (#4902, #4674)."""
        emails = [getattr(s, "deliver_to_workspace_email", None) for s in schedules]
        emailed = any(getattr(s, "email_results_user_id", None) is not None for s in schedules)
        self.fire_facts, (self.can_email_results, self.cannot_deliver) = await asyncio.to_thread(
            self._read_facts, agent_name, emails, emailed, schedules)

    def _read_facts(self, agent_name: str, emails: list, emailed: bool, schedules=()):
        self.read_run_models(agent_name, schedules)
        return schedule_fire_state.read_agent_facts(agent_name, emails), self.email_facts(emailed)

    def read_run_models(self, agent_name: str, schedules) -> None:
        """Which model each schedule's runs use (#5389). Reads the database:
        call it off the event loop."""
        self.run_models = {
            saved: opencode_run_record.schedule_run_model(db, agent_name, saved)
            for saved in {getattr(s, "model", None) for s in schedules}}

    def email_facts(self, emailed: bool) -> tuple[bool, bool]:
        """(`can_email_results`, `cannot_deliver`) from ONE delivery check,
        asked only when an answer needs it: an emailed schedule in the
        response, or a person who could be offered a start.

        The offer is a person at the owner tier (the email-me route's own
        gates), with an address, on an instance that can deliver:
        `schedule_result_email.may_start`'s rule, failing closed. "Cannot
        deliver" needs a real no (#4969). Reads settings: call it off the
        event loop."""
        may_offer = self.owner_tier_person and schedule_result_email.has_own_address(self._user)
        if not (may_offer or emailed):
            return False, False
        answer = schedule_result_email.delivery_answer()
        return (may_offer and schedule_result_email.may_start(self._user, answer)), answer is False

    def fire_fields(self, enabled: bool, next_run_at, deliver_to: Optional[str] = None) -> dict:
        """`will_fire`, `held_by`, `will_fire_reason`, and the `next_run_at`
        to show: null for a schedule that will not fire (#4902)."""
        state = schedule_fire_state.fire_state(bool(enabled), self.fire_facts, deliver_to)
        return {**state, "next_run_at": schedule_fire_state.shown_next_run_at(next_run_at, state)}

    def run_tier_fields(self, schedule, agent_name: str) -> dict:
        return turn_tier_service.schedule_read_fields(
            self.lookups, agent_name, schedule, show_creator=self.show_creator, viewer_id=self.viewer_id)

    def can_take_over(self, schedule, read_fields: dict) -> bool:
        return schedule_take_over_service.can_take_over(
            owner_tier_person=self.owner_tier_person, viewer_id=self.viewer_id,
            schedule=schedule, read_fields=read_fields)

    def run_now_lifts(self, schedule, agent_name: str) -> bool:
        """Whether this viewer's Run now would have more access than the
        schedule's own runs. Only a person at the owner tier presses Run now
        on the page; anyone else is answered False."""
        return self.owner_tier_person and turn_tier_service.run_now_lifts(
            self.lookups, agent_name, schedule, self.viewer_id)


def _is_person(current_user) -> bool:
    """`assert_person`'s rule, as a predicate: a JWT or the person's own `user`
    key, never an agent, system or connector key or the event loopback."""
    return is_person_principal(current_user) and not getattr(current_user, "vouched_source_agent", None)


# ---- trinity-enterprise#1627: stopping a schedule someone else created -----------------

_KEY_CANNOT_CHANGE = {
    "code": "schedule_created_by_another_person",
    "message": ("Another person created this schedule, so an agent's key can't edit or delete it. "
                "The agent's owner can delete it."),
}
_EDIT_CREATOR_ONLY = "Only the person who created this schedule can edit it. You can disable or delete it"


def _refuse_key_change_of_another_persons_schedule(schedule, current_user) -> None:
    """403 when an agent's (or a connector's) key edits or deletes a schedule
    its own owner did not create. The key carries its owner's username, and on
    an admin-owned agent its owner's admin role, so without this it could
    rewrite or delete any person's schedule there. A schedule with no recorded
    creator is the owner's. The system key keeps the rule it had."""
    if _is_person(current_user) or getattr(current_user, "mcp_scope", None) == "system":
        return
    creator = getattr(schedule, "owner_id", None)
    if creator is None or creator == getattr(current_user, "id", None):
        return
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=dict(_KEY_CANNOT_CHANGE))


def _edit_refused(view: "_ScheduleView", agent_name: str, schedule) -> HTTPException:
    """The refusal of an edit the db would not make. The agent's owner tier is
    told why, and what it can do instead (a take-over only when one is
    possible); anyone else gets the plain refusal."""
    if view.tier != VIEWER_OWNER:
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                             detail="Cannot update schedule - access denied")
    offer = view.can_take_over(schedule, view.run_tier_fields(schedule, agent_name))
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail={
        "code": "schedule_edit_creator_only",
        "message": _EDIT_CREATOR_ONLY + (", or take it over to edit it." if offer else "."),
    })


def _switch_changed(outcome: dict) -> bool:
    """A switch that changed something: the schedule's state, or only its
    webhook, stopped on a schedule that was already off (trinity-enterprise#1623).
    Either is an audit row, and a stop by someone else tells the creator."""
    return outcome["outcome"] == "changed" or bool(outcome.get("webhook_stopped"))


def _actor_person_id(current_user) -> Optional[int]:
    """Who switched or deleted it, as a person: the person an agent key acts
    for in their turn, else the caller (an agent key resolves to its owner)."""
    acting = acting_turn_user_id(current_user)
    if isinstance(acting, int) and acting > 0:
        return acting
    return getattr(current_user, "id", None)


async def _record_change(action: str, *, agent_name: str, schedule_id: str,
                         schedule_name: Optional[str], outcome: dict, current_user: User,
                         request: Request, background_tasks: BackgroundTasks) -> None:
    """A switch or delete that changed the schedule: its audit row, and, when
    someone other than its creator switched it off or deleted it, the creator's
    notice, which runs after the response (`schedule_stop_notice`)."""
    creator = outcome.get("creator_id")
    details = {"schedule_id": schedule_id, "schedule_name": schedule_name, "creator_id": creator}
    if action == schedule_stop_notice.DISABLED:
        details["webhook_stopped"] = bool(outcome.get("webhook_stopped"))
    await platform_audit_service.log(
        event_type=AuditEventType.CONFIGURATION,
        event_action=f"schedule_{action}",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request.client else None,
        mcp_key_id=getattr(current_user, "mcp_key_id", None),
        mcp_key_name=getattr(current_user, "mcp_key_name", None),
        mcp_scope=getattr(current_user, "mcp_scope", None),
        target_type="agent",
        target_id=agent_name,
        endpoint=request.scope["path"],   # the routed path, never the Host-rebuilt URL (#3102)
        request_id=getattr(request.state, "request_id", None),
        details=details,
    )
    if (action in (schedule_stop_notice.DISABLED, schedule_stop_notice.DELETED)
            and creator is not None and creator != _actor_person_id(current_user)):
        background_tasks.add_task(
            schedule_stop_notice.tell_creator, agent_name=agent_name, schedule_id=schedule_id,
            schedule_name=schedule_name, creator_id=creator, action=action,
            actor_is_person=_is_person(current_user),
            actor_username=getattr(current_user, "username", None),
            actor_is_admin=is_fleet_admin(current_user))


def _schedule_response(schedule, agent_name: str, current_user: User,
                       view: Optional[_ScheduleView] = None) -> ScheduleResponse:
    """The response, with `can_manage_webhook` computed by both checks the
    webhook routes enforce — the decorator's principal rule and the share-tier
    rule — so it is true exactly when this caller's webhook call would pass
    (ent#875, trinity-enterprise#719). The client has no numeric user id to compare.
    Also what tier the schedule's runs get, and who created it (#4281)."""
    if view is None:
        # A caller outside a handler (a sync path): read the facts here. Every
        # async handler passes a view it loaded off the event loop (#4902).
        view = _ScheduleView(agent_name, current_user)
        view.fire_facts = schedule_fire_state.read_agent_facts(
            agent_name, [getattr(schedule, "deliver_to_workspace_email", None)])
        view.can_email_results, view.cannot_deliver = view.email_facts(
            getattr(schedule, "email_results_user_id", None) is not None)
        view.read_run_models(agent_name, [schedule])
    run_model, run_model_source = view.run_models.get(getattr(schedule, "model", None), (None, None))
    run_tier = view.run_tier_fields(schedule, agent_name)
    row = schedule.model_dump()
    return ScheduleResponse(
        **{
            **row,
            # #4902: will it fire, and if not why; `next_run_at` hidden when not.
            **view.fire_fields(row.get("enabled"), row.get("next_run_at"),
                               row.get("deliver_to_workspace_email")),
        },
        can_manage_webhook=(
            view.admits_webhook
            and _can_manage_webhook(schedule, agent_name, current_user,
                                    viewer_tier=view.tier, viewer_id=view.viewer_id)
        ),
        can_take_over=view.can_take_over(schedule, run_tier),
        run_model=run_model,
        run_model_source=run_model_source,
        run_now_lifts=view.run_now_lifts(schedule, agent_name),
        # ent#1391: whether runs are mailed and whether to this caller; never
        # the address (a person the agent is shared with must not read it).
        email_results=getattr(schedule, "email_results_user_id", None) is not None,
        email_results_to_me=(getattr(schedule, "email_results_user_id", None) is not None
                             and schedule.email_results_user_id == view.viewer_id),
        # ent#1401: whether this caller may try to turn it on for themselves.
        can_email_results=view.can_email_results,
        # #4969: emailed, on an instance that cannot deliver: no mail goes.
        email_results_undeliverable=(getattr(schedule, "email_results_user_id", None) is not None
                                     and view.cannot_deliver),
        **run_tier,
    )


# #4281: Gemini CLI, Codex and OpenCode run no turn-tier hook, so they refuse a
# shared person's turn before it starts (`agent_server/services/turn_scope.py`;
# OpenCode since trinity-enterprise#1384, before which this refusal was the only
# thing in its way).
# A shared-person schedule switched on there would only ever fail.
_CANNOT_RUN_ON_RUNTIME = "schedule_cannot_run_for_creator_on_runtime"


async def _refuse_if_it_could_never_run(name: str, schedule, view: _ScheduleView) -> None:
    """409 when switching `schedule` on would give runs that cannot start: a
    shared-person rating on an agent that does not run on Claude Code.

    On Claude Code it is allowed and the response says how it runs. The
    runtime read never raises and falls back to Claude Code, so a Docker fault
    warns rather than refuses. A rating that cannot be computed refuses
    nothing here; the response shows it as not computed."""
    try:
        rated = turn_tier_service.schedule_run_tier(view.lookups, name, schedule)
    except Exception as exc:  # noqa: BLE001 - the read fields show it as not computed
        logger.warning("[#4281] could not rate a schedule on %s before enabling it: %s", name, exc)
        return
    # trinity-enterprise#1636: a creator who is not the owner is held to what the
    # owner keeps for themselves, which those runtimes cannot do either.
    kept = rated.tier == turn_tier_service.OWNER and await asyncio.to_thread(
        turn_tier_service.held_to_a_list, db, name, rated.tier, rated.kind)
    if rated.tier == turn_tier_service.OWNER and not kept:
        return
    from services.docker_utils import agent_runtime_async
    from services.agent_service.helpers import CLAUDE_RUNTIME_NAMES
    runtime = ((await agent_runtime_async(name)) or "claude-code").lower()
    if runtime in CLAUDE_RUNTIME_NAMES:  # every spelling that selects Claude Code
        return
    way_out = ("An admin needs to restore the agent's owner first."
               if rated.cause == turn_tier_service.AGENT_HAS_NO_OWNER
               else "The agent's owner or an admin can take it over.")
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": _CANNOT_RUN_ON_RUNTIME,
            "message": (
                f"The agent's owner keeps some of its files or tools for themselves, and this agent runs "
                f"on {runtime}, which cannot keep this schedule's runs away from them, so they would never "
                f"start. {way_out}"
            ) if kept else (
                f"This schedule's runs would have the access of a person the agent is shared with, "
                f"and this agent runs on {runtime}, which cannot hold a run to that access, so they "
                f"would never start. {way_out}"
            ),
            "runtime": runtime,
            "cause": rated.cause,
        },
    )


@router.get("/{name}/schedules", response_model=List[ScheduleResponse])
async def list_agent_schedules(name: AuthorizedAgent, current_user: User = Depends(get_current_user)):
    """List all schedules for an agent."""
    schedules = db.list_agent_schedules(name)
    # #4672: `can_manage_webhook` asks the caller's tier on this agent once per
    # schedule, and the answer is the same for every row. One memo scope: the
    # predicate runs per row as before and reads the user, owner and share once.
    # #4281's `_ScheduleView` is built inside it so its reads share the memo.
    with request_memo.scope():
        view = _ScheduleView(name, current_user)
        await view.load_fire_facts(name, schedules)
        return [_schedule_response(s, name, current_user, view) for s in schedules]


_AGENT_THIRD_PARTY = {
    "error": ("An agent can deliver a schedule only to its owner's Workspace. Pointing a schedule at "
              "someone else, or changing or running one that is, is the owner's decision: ask them."),
    "code": "agent_cannot_address_another_person",
}


def _is_agent_third_party(current_user, email) -> bool:
    """An agent's own key, and an address other than its owner's."""
    if not agent_principal_name(current_user):
        return False
    target = (email or "").strip().lower()
    return bool(target) and target != (getattr(current_user, "email", "") or "").strip().lower()


def _refuse_agent_third_party(current_user, email) -> None:
    """trinity-enterprise#1063: an agent's own key never addresses, edits or fires
    a schedule delivered to someone other than its owner.

    A schedule addressed to a person makes its runs that person's seat runs
    (`schedule_seat_memory`): they serve that person, write their notes and
    read as that person's turns. `_enforce_delivery_target_authority` lets the
    agent's OWNER address anyone, and an agent key resolves to its owner, so
    without this an agent could mint a live turn in a colleague's seat — create
    or retarget a schedule to them, rewrite one the owner made for them, or fire
    it on demand. That is a grant, not a use (Invariant #8): the owner decides
    who the agent speaks to unprompted. Addressing the owner stays open (the
    key's email IS the owner's), and the system key is the platform's own.
    """
    if _is_agent_third_party(current_user, email):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_AGENT_THIRD_PARTY)


def _enforce_delivery_target_authority(current_user, name: str, email) -> None:
    """Who may point a schedule at somebody else's Workspace (ent#498 review).

    Creating a schedule is `assert_agent_access` — owner OR shared OR admin — and
    a delivery target may be any other person on the agent's roster. Left as-is,
    any user merely SHARED on an agent could schedule a recurring message, with a
    prompt of their choosing, into a colleague's Main chat with that agent, where
    it renders as an ordinary turn from the agent. `ensure_main_session` will even
    create that thread if it does not exist.

    ent#457's reasoning — "a portal session belongs to exactly one client, so
    there is no third party for an `allow_proactive` bit to protect" — does not
    carry over: ent#498 introduces a third party, because the schedule's AUTHOR
    need not be its RECIPIENT.

    So the rule is: address yourself freely; address anyone else only if you own
    the agent (or are an admin). That keeps the self-service case — the common one,
    a person automating their own brief — open to a shared user, while the act of
    putting words in the agent's mouth toward a colleague stays with the owner.

    Not folded into `assert_agent_owner`: the check is conditional on the FIELD
    being set and on who it names, so it cannot be a route-level dependency.
    """
    target = (email or "").strip().lower()
    if not target:
        return
    if target == (getattr(current_user, "email", "") or "").strip().lower():
        return
    try:
        # USERNAME, not id: `can_user_share_agent` resolves via
        # `get_user_by_username`, so an id silently finds no user and returns
        # False — which would have refused the OWNER too, turning this gate from
        # a narrowing into a functional break. Every other call site in the
        # codebase passes `current_user.username`.
        can_own = (db.can_user_share_agent(current_user.username, name) and agent_may_reach(current_user, name, manage=True))
    except Exception:  # noqa: BLE001 — an unreadable ownership check refuses
        can_own = False
    if not can_own:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail={
                "error": "Only the agent's owner can deliver a schedule's output "
                         "to someone else's Workspace. You can deliver to your own.",
                "code": "delivery_target_requires_owner",
            },
        )


def _schedule_creator(current_user):
    """Who a new schedule is recorded as: the caller, or, for an agent key the
    auth entry point admitted in a seated person's turn, that person
    (trinity-enterprise#1623). Their account is read again here; one that is
    gone refuses the create rather than fall back to the key's owner."""
    person = seat_turn_schedule_person(current_user)
    if person is None:
        return current_user
    user = db.get_user_by_id(person)
    if not user or user.get("suspended_at") or not user.get("username"):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                            detail="Cannot create schedule - access denied")
    return SimpleNamespace(id=user["id"], username=user["username"], email=user.get("email"),
                           role=user.get("role"), mcp_scope=None, agent_name=None,
                           connector_agent=None, vouched_source_agent=None)


@router.post("/{name}/schedules", response_model=ScheduleResponse, status_code=status.HTTP_201_CREATED, dependencies=[Depends(capability_fence("schedules.manage", own_agent_exempt=True))])
async def create_schedule(
    name: str,
    schedule_data: ScheduleCreate,
    current_user: User = Depends(get_current_user)
):
    """Create a new schedule for an agent."""
    # #1472: validate cron + timezone with the SAME parser the dedicated
    # scheduler uses to register the job (5-field + CronTrigger + pytz), not a
    # looser bare croniter() — else an expression that clears croniter but fails
    # _add_job (@daily, a 6-field seconds-cron, quartz L/#, or a bad timezone)
    # would be silently orphaned and its next_run_at would freeze.
    try:
        validate_cron_expression(
            schedule_data.cron_expression,
            getattr(schedule_data, "timezone", None) or "UTC",
        )
    except ScheduleValidationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        )

    # #1445: fail-loud no-orphan gate. Access-check FIRST so a low-priv caller
    # gets a uniform 403 whether or not the agent exists (no 404-vs-403
    # name-enumeration oracle); only an admin/owner — not a tenant boundary —
    # ever reaches the 404 that actually blocks orphan-schedule creation.
    # Ordered BEFORE the #929 timeout check (which reads the agent cap) so the
    # gate can't be probed via the timeout-validation path.
    assert_agent_access(current_user, name)
    if not db.is_agent_live(name):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

    # trinity-enterprise#69: cron on a dying agent is a footgun — an ephemeral
    # agent's whole lifecycle is shorter than most cron cadences, and its
    # discard would orphan the schedule mid-flight.
    _eph = db.get_agent_ephemeral_info(name)
    if isinstance(_eph, dict) and _eph.get("is_ephemeral"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={
                "error": "Schedules cannot be created on ephemeral agents.",
                "code": "schedule_on_ephemeral_agent",
            },
        )

    # #929: schedule timeout cannot exceed the agent cap. Validated here so
    # the operator gets the 400 at config time instead of a SIGKILL at run time.
    # After #913 the field is Optional — only enforce when the caller set it.
    if schedule_data.timeout_seconds is not None:
        _enforce_timeout_below_agent_cap(name, schedule_data.timeout_seconds)

    # trinity-enterprise#1623: in a seated person's turn the agent's key creates
    # the schedule as that person (the fence decided it), never as its owner.
    # Off the loop: it reads that person's account (#4674).
    creator = await asyncio.to_thread(_schedule_creator, current_user)

    _refuse_agent_third_party(current_user, schedule_data.deliver_to_workspace_email)
    _enforce_delivery_target_authority(
        creator, name, schedule_data.deliver_to_workspace_email)

    # #4892: off the loop — it reads every schedule of the agent (#4674).
    await asyncio.to_thread(_refuse_taken_schedule_name, name, schedule_data.name)

    view = _ScheduleView(name, current_user)
    if schedule_data.enabled:
        # The creator is the caller (`db.create_schedule` records them).
        await _refuse_if_it_could_never_run(
            name, SimpleNamespace(id=None, agent_name=name, owner_id=getattr(creator, "id", None)), view)

    schedule = db.create_schedule(name, creator.username, schedule_data)
    if not schedule:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot create schedule - access denied"
        )

    # Dedicated scheduler syncs from database automatically
    # No need to notify it directly - it will pick up new schedules on next sync cycle

    # #4281: a shared person's schedule is a platform condition (one row per creator).
    schedule_tier_alerts.sync_for(name, schedule)
    await view.load_fire_facts(name, [schedule])
    return _schedule_response(schedule, name, current_user, view)


@router.get(
    "/{name}/schedules/{schedule_id}/analytics",
    response_model=ScheduleAnalyticsResponse,
)
async def get_schedule_analytics(
    name: AuthorizedAgent,
    schedule_id: str,
    window_hours: int = 168,
):
    """Per-schedule execution analytics (#868).

    Counts, success rate, duration percentiles (p50/p95/p99),
    cost totals, tool-call distribution (top-5 by total wall time),
    and a daily timeline. UTC day boundaries.

    Args:
        window_hours: One of 24, 168 (7d), or 720 (30d). Default 7d.

    Authorisation:
        - `AuthorizedAgent` validates the caller can access this agent.
        - The DB layer additionally verifies `schedule_id` belongs to
          `name` (the path param) — caller cannot read analytics for
          another agent's schedule by guessing/stealing schedule_ids.
        - Soft-deleted schedules return 404 (matches `db.get_schedule`).

    Sampling:
        Counts and timeline use the full unsampled rowset. Percentiles
        and tool-call top-N are computed over the newest 5,000 success
        rows in the window — `sampled=true` in the response when the
        cap was hit. The UI surfaces this as a small badge.
    """
    if window_hours not in _ANALYTICS_VALID_WINDOWS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "window_hours must be one of "
                f"{sorted(_ANALYTICS_VALID_WINDOWS)}"
            ),
        )

    analytics = db.get_schedule_analytics(schedule_id, window_hours, name)
    if analytics is None:
        # Collapse missing / soft-deleted / cross-tenant into one 404
        # so existence of another agent's schedule can't be probed.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Schedule not found",
        )
    return ScheduleAnalyticsResponse(**analytics)


@router.get(
    "/{name}/schedules/analytics-summary",
    response_model=AgentSchedulesSummaryResponse,
)
async def get_agent_schedules_summary(
    name: AuthorizedAgent,
    window: str = Query("7d", description="One of 7d, 14d, 30d"),
):
    """Per-schedule performance rollups for the agent over a window (#1115).

    ONE compact row per non-deleted schedule — consumed by BOTH the Overview
    "Schedules performance" section and the Schedules-tab inline stats from a
    single call (no N per-schedule round-trips). Zero-run schedules are
    included. Read-only / DB-sourced (renders when the agent is stopped). The
    #868 per-schedule deep view stays the drill-in target.

    NOTE: declared BEFORE `/{name}/schedules/{schedule_id}` so the literal
    `analytics-summary` segment isn't captured as a schedule_id (Invariant #4).
    """
    hours = _SUMMARY_WINDOW_HOURS.get(window)
    if hours is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"window must be one of {sorted(_SUMMARY_WINDOW_HOURS)}",
        )
    return AgentSchedulesSummaryResponse(**db.get_agent_schedules_summary(name, hours))


@router.get("/{name}/schedules/{schedule_id}", response_model=ScheduleResponse)
async def get_schedule(
    name: AuthorizedAgent,
    schedule_id: str,
    current_user: User = Depends(get_current_user),
):
    """Get a specific schedule."""
    schedule = db.get_schedule(schedule_id)
    if not schedule or schedule.agent_name != name:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Schedule not found"
        )

    view = _ScheduleView(name, current_user)
    await view.load_fire_facts(name, [schedule])
    return _schedule_response(schedule, name, current_user, view)


@router.put("/{name}/schedules/{schedule_id}", response_model=ScheduleResponse, dependencies=[Depends(capability_fence("schedules.manage", own_agent_exempt=True))])
async def update_schedule(
    # ent#1627: access first (uniform 404), so a person who lost access to the
    # agent can no longer change the schedules they created on it.
    name: AuthorizedAgent,
    schedule_id: str,
    updates: ScheduleUpdateRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user)
):
    """Update a schedule. The creator or an admin; switching it on or off goes
    through the same write as `.../enable` and `.../disable` (ent#1627)."""
    schedule = db.get_schedule(schedule_id)
    if not schedule or schedule.agent_name != name:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Schedule not found"
        )
    _refuse_agent_third_party(current_user, getattr(schedule, "deliver_to_workspace_email", None))
    _refuse_key_change_of_another_persons_schedule(schedule, current_user)

    # #1472: validate cron + timezone with the scheduler's parser (see
    # create_schedule). Cron-field validity is timezone-independent, so a cron
    # update is checked under the effective zone purely to keep the combined
    # check faithful; a timezone update is checked on its own.
    #
    # #1823: the zone passed here used to be the literal "UTC". Cron parsing
    # genuinely does not depend on it — that reasoning was and is correct — but
    # the hardcoded literal meant a CRON-ONLY `PUT` (updates.timezone is None)
    # never looked at the zone the row actually stores. A row holding a zone the
    # scheduler cannot register was therefore mutated and returned 200 OK, while
    # still never firing: the API and the scheduler disagreeing, which is the
    # exact contract #1472 exists to hold. Passing the EFFECTIVE zone changes no
    # cron verdict and makes the combined check honest.
    if updates.cron_expression is not None:
        # `is not None`, NOT `or`: an empty-string `timezone` is a SET value that
        # means "use the scheduler default", not "field absent". `_add_job` reads
        # `pytz.timezone(s.timezone) if s.timezone else pytz.UTC`, and
        # `db.update_schedule` writes `""` through verbatim, so a PUT carrying
        # `{"cron_expression": …, "timezone": ""}` leaves the row on UTC. An `or`
        # chain treats that as unset and falls back to the STORED zone — so the
        # validator would judge a zone the write is removing. On a runtime
        # lacking the tz links that rejected the one request that REPAIRS such a
        # row (clearing a stale `Europe/Kiev` back to the default), inverting
        # this check's whole justification. Resolve the effective post-write zone
        # first, then apply the scheduler's own empty->UTC rule.
        effective_timezone = (
            updates.timezone if updates.timezone is not None else schedule.timezone
        ) or "UTC"
        try:
            validate_cron_expression(updates.cron_expression, effective_timezone)
        except ScheduleValidationError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            )
    if updates.timezone is not None:
        try:
            validate_timezone(updates.timezone)
        except ScheduleValidationError as e:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=str(e),
            )

    # #929: validate timeout against agent cap only when this PUT actually
    # touches `timeout_seconds`. exclude_unset semantics: a write that
    # doesn't include the field doesn't get re-checked (existing rows that
    # predate the validation stay editable).
    if updates.timeout_seconds is not None:
        _enforce_timeout_below_agent_cap(name, updates.timeout_seconds)

    # Build updates dict — use exclude_unset to distinguish "not provided" from "explicitly set to null"
    # ent#498 review: the same authority check as create, or the gate there is a
    # formality — a shared user could create without the field and PUT it after.
    # Keyed on `exclude_unset` so an untouched field is not re-checked, and a
    # nulling PUT (stop delivering) is always allowed.
    update_dict = updates.model_dump(exclude_unset=True)
    # ent#1627: a switch is taken out of the edit and made by `switch_schedule`,
    # the one write every switch goes through (the record, the webhook, the notice).
    switch_to = update_dict.pop("enabled", None)
    if switch_to is not None and bool(switch_to) == bool(schedule.enabled):
        switch_to = None
    if update_dict.get("deliver_to_workspace_email"):
        _refuse_agent_third_party(current_user, update_dict["deliver_to_workspace_email"])
        _enforce_delivery_target_authority(
            current_user, name, update_dict["deliver_to_workspace_email"])

    # #4892: a rename onto a name another schedule of this agent has. Access is
    # checked first, so the refusal says nothing to a caller who could not see
    # the agent's schedules anyway. Only a real rename is checked: the
    # Schedules panel PUTs the whole form, name included, on every save, and an
    # agent may already hold same-named schedules (written before this rule, or
    # by a template / `apply_system`, which bypass it) — each must stay savable.
    if update_dict.get("name") is not None and (
        _schedule_name_key(update_dict["name"]) != _schedule_name_key(schedule.name)
    ):
        assert_agent_access(current_user, name)
        await asyncio.to_thread(
            _refuse_taken_schedule_name, name, update_dict["name"], schedule_id
        )

    view = _ScheduleView(name, current_user)
    if switch_to is True:
        await _refuse_if_it_could_never_run(name, schedule, view)

    # With no field left to change, this is the creator-or-admin check alone.
    updated_schedule = db.update_schedule(schedule_id, current_user.username, update_dict)
    if not updated_schedule:
        raise _edit_refused(view, name, schedule)

    if switch_to is not None:
        outcome = await asyncio.to_thread(
            db.switch_schedule, schedule_id, bool(switch_to),
            actor_id=_actor_person_id(current_user),
            # #4281: the creator's switch lands only while they are the creator.
            creator_pin=None if is_fleet_admin(current_user) else current_user.id)
        if outcome["outcome"] == "gone":
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found")
        if outcome["outcome"] == "refused":
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN,
                                detail="Cannot update schedule - access denied")
        if _switch_changed(outcome):
            await _record_change(
                "enabled" if switch_to else schedule_stop_notice.DISABLED, agent_name=name,
                schedule_id=schedule_id, schedule_name=schedule.name, outcome=outcome,
                current_user=current_user, request=request, background_tasks=background_tasks)
        updated_schedule = await asyncio.to_thread(db.get_schedule, schedule_id) or updated_schedule

    # Dedicated scheduler syncs from database automatically
    # It will detect the update on next sync cycle

    schedule_tier_alerts.sync_for(name, updated_schedule)  # #4281
    await view.load_fire_facts(name, [updated_schedule])
    return _schedule_response(updated_schedule, name, current_user, view)


@router.delete("/{name}/schedules/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(capability_fence("schedules.manage", own_agent_exempt=True))])
async def delete_schedule(
    # ent#1627: access first (uniform 404), as on update.
    name: AuthorizedAgent,
    schedule_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user)
):
    """Delete a schedule: its creator, the agent's owner (a person) or an admin
    (ent#1627: the owner no longer needs a take-over first)."""
    schedule = db.get_schedule(schedule_id)
    if not schedule or schedule.agent_name != name:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Schedule not found"
        )
    _refuse_agent_third_party(current_user, getattr(schedule, "deliver_to_workspace_email", None))
    _refuse_key_change_of_another_persons_schedule(schedule, current_user)

    # Dedicated scheduler syncs from database automatically
    # It will detect the deletion on next sync cycle

    outcome = await asyncio.to_thread(
        db.delete_schedule_with_outcome, schedule_id, current_user.username,
        as_agent_owner=_is_person(current_user))
    if outcome["outcome"] == "refused":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cannot delete schedule - access denied"
        )
    schedule_tier_alerts.sync_for(name, schedule)  # #4281
    if outcome["outcome"] == "changed":
        await _record_change(
            schedule_stop_notice.DELETED, agent_name=name, schedule_id=schedule_id,
            schedule_name=schedule.name, outcome=outcome, current_user=current_user,
            request=request, background_tasks=background_tasks)


# Schedule Control Endpoints

@router.post("/{name}/schedules/{schedule_id}/enable", dependencies=[Depends(capability_fence("schedules.manage", own_agent_exempt=True))])
async def enable_schedule(
    # CSO M1 (#2081) intent kept — owner-tier, matching update/delete. The
    # variant must match the PATH PARAM: these routes declare `{name}`, and
    # OwnedAgentByName reads `agent_name`, so FastAPI could never satisfy it
    # and rejected every request with 422 before the handler ran (#2094).
    name: OwnedAgent,
    schedule_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
):
    """Enable a schedule. The body also says what tier its runs get (#4281)."""
    schedule = db.get_schedule(schedule_id)
    if not schedule or schedule.agent_name != name:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Schedule not found"
        )
    _refuse_agent_third_party(current_user, getattr(schedule, "deliver_to_workspace_email", None))
    view = _ScheduleView(name, current_user)
    if not schedule.enabled:
        await _refuse_if_it_could_never_run(name, schedule, view)

    # Update database - dedicated scheduler syncs automatically. ent#1627: a
    # kept webhook is switched back on with it, and a change is recorded.
    outcome = await asyncio.to_thread(
        db.switch_schedule, schedule_id, True, actor_id=_actor_person_id(current_user))
    if outcome["outcome"] == "gone":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found")
    schedule_tier_alerts.sync_for(name, schedule)  # #4281
    if outcome["outcome"] == "changed":
        await _record_change(
            "enabled", agent_name=name, schedule_id=schedule_id, schedule_name=schedule.name,
            outcome=outcome, current_user=current_user, request=request,
            background_tasks=background_tasks)

    # #4902: the answer says whether it will now fire, read off the event loop.
    fresh = await asyncio.to_thread(db.get_schedule, schedule_id) or schedule
    await view.load_fire_facts(name, [fresh])
    return {"status": "enabled", "schedule_id": schedule_id, "schedule_name": schedule.name,
            **view.fire_fields(True, getattr(fresh, "next_run_at", None),
                               getattr(fresh, "deliver_to_workspace_email", None)),
            **view.run_tier_fields(schedule, name)}


@router.post("/{name}/schedules/{schedule_id}/disable", dependencies=[Depends(capability_fence("schedules.manage", own_agent_exempt=True))])
async def disable_schedule(
    # CSO M1 (#2081) intent kept — owner-tier, matching update/delete. The
    # variant must match the PATH PARAM: these routes declare `{name}`, and
    # OwnedAgentByName reads `agent_name`, so FastAPI could never satisfy it
    # and rejected every request with 422 before the handler ran (#2094).
    name: OwnedAgent,
    schedule_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
):
    """Disable a schedule. The body also says what tier its runs get (#4281).

    ent#1627: switching off a schedule someone else created stops its webhook
    too, records who did it, and tells its creator; on a schedule already off
    it stops the webhook alone, recorded and told the same way (ent#1623)."""
    schedule = db.get_schedule(schedule_id)
    if not schedule or schedule.agent_name != name:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Schedule not found"
        )
    _refuse_agent_third_party(current_user, getattr(schedule, "deliver_to_workspace_email", None))

    # Update database - dedicated scheduler syncs automatically
    outcome = await asyncio.to_thread(
        db.switch_schedule, schedule_id, False, actor_id=_actor_person_id(current_user))
    if outcome["outcome"] == "gone":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found")
    schedule_tier_alerts.sync_for(name, schedule)  # #4281
    if _switch_changed(outcome):
        await _record_change(
            schedule_stop_notice.DISABLED, agent_name=name, schedule_id=schedule_id,
            schedule_name=schedule.name, outcome=outcome, current_user=current_user,
            request=request, background_tasks=background_tasks)

    view = _ScheduleView(name, current_user)
    return {"status": "disabled", "schedule_id": schedule_id, "schedule_name": schedule.name,
            **view.fire_fields(False, None),  # #4902: switched off needs no read
            **view.run_tier_fields(schedule, name)}


@router.post("/{name}/schedules/{schedule_id}/email-me",
             dependencies=[Depends(require_person),
                           Depends(capability_fence("schedules.manage", own_agent_exempt=True))])
async def email_me_schedule_results(
    name: OwnedAgent,
    schedule_id: str,
    body: ScheduleEmailMeRequest,
    current_user: User = Depends(get_current_user),
):
    """abilityai/trinity-enterprise#1391: mail each run of this schedule to the
    caller, at their own account's address, and this schedule's latest finished
    run now (a plain confirmation when it has none yet); or stop. The address is
    never a parameter, so this cannot point a schedule at anyone else. A person
    only (the grant sends mail as the platform), at the owner tier, behind the
    schedules fence like every other schedule write."""
    schedule = await asyncio.to_thread(db.get_schedule, schedule_id)
    if not schedule or schedule.agent_name != name:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found")
    if not body.enabled:
        out = await schedule_result_email.disable(schedule=schedule)
    else:
        try:
            out = await schedule_result_email.enable(agent_name=name, schedule=schedule, user=current_user)
        except schedule_result_email.EmailResultsRefused as refusal:
            raise HTTPException(status_code=refusal.status_code,
                                detail={"code": refusal.reason, "message": refusal.detail})
    # The grant mails as the platform, so each change is a row: who turned it
    # on or off, for which schedule. Never the address (the actor is the person).
    await platform_audit_service.log(
        event_type=AuditEventType.CONFIGURATION,
        event_action="schedule_email_results_enabled" if body.enabled else "schedule_email_results_disabled",
        source="api",
        actor_user=current_user,
        target_type="agent",
        target_id=name,
        endpoint=f"/api/agents/{name}/schedules/{schedule_id}/email-me",
        details={"schedule_id": schedule_id, "sent_execution_id": out.get("sent_execution_id")},
    )
    return {"schedule_id": schedule_id, **out}


# #4281: a manual run carries the caller as its person, so it has the
# caller's tier, not the creator's. For a person at owner tier that is a
# deliberate act (the UI warns). For a key it would be a per-run take-over,
# which the take-over route refuses keys for good.
_RUNS_AS_SHARED_PERSON = {
    "code": "schedule_runs_as_shared_person",
    "message": ("This schedule's runs have the access of the person who created it, who is not the "
                "agent's owner or an admin. A key cannot run it now with the owner's access; a person "
                "at the agent's owner tier can, or can take it over."),
}


# trinity-enterprise#1623: Run now on a schedule whose creator can no longer
# open the agent. Dispatch refuses its runs whoever starts them; this says so
# before anything is recorded.
_CREATOR_LOST_ACCESS = {
    "code": schedule_tier_alerts.LOST_ACCESS_ERROR,
    "message": schedule_tier_alerts.LOST_ACCESS_MESSAGE,
}


# trinity-enterprise#1318: the same per-run take-over, of a schedule a seated
# person created. Its runs work in full for that person and stay held to them;
# a key's manual run would be the owner's own. No take-over is offered: that
# route answers a schedule whose runs are restricted, and these are not.
_RUNS_AS_SEATED_PERSON = {
    "code": "schedule_runs_as_seated_person",
    "message": ("This schedule's runs have the access of the person who created it, who is seated "
                "on the agent and is not its owner or an admin. A key cannot run it now with the "
                "owner's access; a person at the agent's owner tier can."),
}


def _refuse_key_run_of_a_shared_persons_schedule(name: str, schedule, current_user) -> None:
    """409 when a non-person (an agent, system or connector key) asks to run
    a schedule rated as a shared person's, or as a seated person's. A rating
    that cannot be computed raises: a key is not given owner tier on a guess."""
    if _is_person(current_user):
        return
    rated = turn_tier_service.schedule_run_tier(db, name, schedule)
    if rated.tier != turn_tier_service.OWNER:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=dict(_RUNS_AS_SHARED_PERSON))
    if rated.kind == turn_tier_service.SEAT:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=dict(_RUNS_AS_SEATED_PERSON))


def _scheduler_conflict_body(response) -> dict:
    """The scheduler's 409 body as a dict, or {} when it is not a JSON object.
    Read on an error path, so a malformed body is a refusal, never a crash."""
    try:
        body = response.json()
    except ValueError:
        return {}
    return body if isinstance(body, dict) else {}


@router.post("/{name}/schedules/{schedule_id}/trigger")
async def trigger_schedule(
    # CSO M1 (#2081) intent kept — owner-tier, matching update/delete. The
    # variant must match the PATH PARAM: these routes declare `{name}`, and
    # OwnedAgentByName reads `agent_name`, so FastAPI could never satisfy it
    # and rejected every request with 422 before the handler ran (#2094).
    name: OwnedAgent,
    schedule_id: str,
    body: Optional[ScheduleTriggerRequest] = None,
    current_user: User = Depends(get_current_user),
    x_source_agent: Optional[str] = Header(None),
):
    """
    Manually trigger a schedule execution.

    Delegates to the dedicated scheduler service which handles:
    - Distributed locking (prevents concurrent execution)
    - Execution record creation
    - Activity tracking (appears on Timeline)
    - Agent execution
    """
    schedule = db.get_schedule(schedule_id)
    if not schedule or schedule.agent_name != name:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Schedule not found"
        )
    _refuse_agent_third_party(current_user, getattr(schedule, "deliver_to_workspace_email", None))
    # trinity-enterprise#1623: a schedule whose creator can no longer open the
    # agent does not run, whoever starts it. Refused here, before the scheduler
    # hop records a run that dispatch would refuse. Off the loop.
    if await asyncio.to_thread(turn_tier_service.creator_lost_access, db, name, schedule) is True:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=dict(_CREATOR_LOST_ACCESS))
    _refuse_key_run_of_a_shared_persons_schedule(name, schedule, current_user)

    # A run whose person would give it more access than the schedule's own runs
    # carries that person only when a person started it from the version they
    # reviewed (`expected_updated_at`, compared by the scheduler against the
    # schedule it builds and dispatches the run from). The person then rides
    # `reviewed_by_user_id`, which only a scheduler that compares the version
    # records as the run's person. Without a reviewed version it still runs, as
    # the schedule's own run: the caller stays on the row as attribution
    # (email, key) and on the audit row, never as its person.
    reviewed_at = body.expected_updated_at if body is not None else None
    lifts = turn_tier_service.run_now_lifts(db, name, schedule, current_user.id)
    reviewed_lift = lifts and reviewed_at is not None and _is_person(current_user)
    # A run that carries the caller on a schedule someone else created runs the
    # version its access was decided on: the creator's access is read live, so
    # a later edit must not run with the access this decision gave.
    pinned_at = reviewed_at
    if pinned_at is None and not lifts and getattr(schedule, "owner_id", None) != current_user.id:
        pinned_at = getattr(schedule, "updated_at", None)

    # #1970: the authenticated caller is in scope HERE and nowhere downstream —
    # the scheduler hop carried only the schedule id, so every manually
    # triggered run landed with all five source_* columns NULL and "who ran
    # this?" was answerable only from logs, until they rolled.
    #
    # `current_user` is authenticated, so user_id/email are trustworthy. The
    # three X-* headers are the same MCP-server-set attribution headers
    # `routers/chat.py` already consumes; they are raw client headers, so they
    # are attribution only — nothing authorizes on them (`AuthorizedAgent`
    # above is what actually gates this endpoint).
    #
    # Precedence for the agent name: `current_user.agent_name` comes from the
    # VALIDATED agent-scoped key, so where it exists it wins and a caller cannot
    # pin its run on a sibling agent by setting the header. ent#614 closed the
    # other arm: the header is routed through `resolve_source_agent`, which
    # honours it only for a principal that can prove it names itself (an agent
    # key, or the event loopback — which never calls this route) and refuses
    # every other principal with a 403, so a user-scoped or system key can no
    # longer pin a manual run on an arbitrary agent. The MCP schedules tool
    # sends the header only for agent-scoped keys, mirroring chat.ts.
    # ent#614: resolved unconditionally — an `or` short-circuit would skip the
    # check for an agent principal and silently ignore a mismatched header.
    _resolved_source = resolve_source_agent(
        current_user, x_source_agent, endpoint=f"/api/agents/{name}/schedules/trigger"
    )
    _source_agent = current_user.agent_name or _resolved_source

    # #4891: a stopped agent is refused here, before the scheduler hop records
    # a run that would only fail with ConnectError.
    _stopped = agent_run_state.stopped_refusal(name)
    if _stopped:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_stopped.detail,
                            headers=_stopped.headers)

    # #2973: inherit the caller's chain depth; refuse past the max (named 403,
    # main.py) before the try below could turn it into a 500.
    chain_depth = await dispatch_admission_service.enforce_inter_agent_depth(
        current_user=current_user,
        target=name,
        endpoint=f"/api/agents/{name}/schedules/{schedule_id}/trigger",
        x_via_mcp=None,
    )

    source_payload = {
        "chain_depth": chain_depth,
        "source_user_id": None if lifts else current_user.id,
        "source_user_email": current_user.email,
        "source_agent_name": _source_agent,
        # #2389: the credential actually presented, never the forgeable X-MCP-Key-* headers.
        "source_mcp_key_id": getattr(current_user, "mcp_key_id", None),
        "source_mcp_key_name": getattr(current_user, "mcp_key_name", None),
    }
    if pinned_at is not None:
        source_payload["expected_updated_at"] = to_utc_iso(pinned_at)
    if reviewed_lift:
        source_payload["reviewed_by_user_id"] = current_user.id

    # The run records the key's owner and no link to the turn it was triggered in,
    # so while the key's reads are a person's it is outside them. Asked for the
    # marker alone (`X-Trinity-Read-Narrowed`): the answer that names the run says
    # so, and the agent does not take "not found" for a run that never started.
    await asyncio.to_thread(acting_turn_user_id, current_user)

    # Call dedicated scheduler service for manual trigger
    # The scheduler handles locking, activity tracking, and execution
    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                f"{SCHEDULER_URL}/api/schedules/{schedule_id}/trigger",
                json=source_payload,
                timeout=10.0
            )

            if response.status_code == 404:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Schedule not found in scheduler"
                )
            elif response.status_code == 503:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Scheduler service unavailable"
                )
            elif response.status_code == 409:
                # #1968: the scheduler declined because this schedule is
                # already running. Relayed as a 409 rather than flattened into
                # the 500 below, because it is not a failure — it is the answer
                # to the caller's question, and the old handler's silent
                # `"status": "triggered"` for this case is the bug.
                # #4281: only the lock denial (`status: already_running`) is
                # relayed as the lock. The MCP tool reads this exact detail as
                # "a run is in flight, poll for it", so any other scheduler 409
                # goes out as a coded refusal instead.
                body = _scheduler_conflict_body(response)
                if body.get("status") == "already_running":
                    # #4892: the scheduler names the run in flight. It rides a
                    # header so `detail` stays the exact string the MCP tool
                    # matches as the lock (#4281).
                    # The body also names it, beside the unchanged `detail`,
                    # so any caller reading the 409 sees which run holds it.
                    inflight_id = body.get("execution_id")
                    if isinstance(inflight_id, str) and inflight_id:
                        return JSONResponse(
                            status_code=status.HTTP_409_CONFLICT,
                            content={
                                "detail": "Schedule is already executing",
                                "execution_id": inflight_id,
                                "message": (
                                    f"Run {inflight_id} of this schedule is still in "
                                    "flight, so no new run was started. Follow that run."
                                ),
                            },
                            headers={"X-Execution-Id": inflight_id},
                        )
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Schedule is already executing",
                    )
                code = body.get("code")
                message = body.get("message")
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail={
                        "code": code if isinstance(code, str) and code else "scheduler_conflict",
                        "message": (message if isinstance(message, str) and message
                                    else "The scheduler refused to start this run."),
                    },
                )
            elif response.status_code != 200:
                logger.error(f"Scheduler trigger failed: {response.status_code} - {response.text}")
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail="Failed to trigger schedule"
                )

            result = response.json()
            logger.info(f"Manual trigger delegated to scheduler: {schedule_id}")
            # Whose access the run has. A reviewed run has the caller's only
            # when the scheduler confirms it compared the version.
            carries_caller = not lifts or (reviewed_lift and result.get("reviewed_version") is True)
            run_access = "caller" if carries_caller else "schedule"

            await platform_audit_service.log(
                event_type=AuditEventType.EXECUTION,
                event_action="task_triggered",
                source="api",
                actor_user=current_user,
                target_type="agent",
                target_id=name,
                endpoint=f"/api/agents/{name}/schedules/{schedule_id}/trigger",
                details={
                    "schedule_id": schedule_id,
                    "schedule_name": result.get("schedule_name"),
                    "triggered_by": "manual",
                    # #1968: the audit row can now name the execution it
                    # started, so a trigger and its run are joinable after the
                    # fact rather than only correlatable by timestamp.
                    "execution_id": result.get("execution_id"),
                    "run_access": run_access,
                },
            )

            return {
                "status": "triggered",
                "schedule_id": schedule_id,
                # #1968: the field the MCP tool has always read and never
                # found. It was absent here because the scheduler responded
                # before the row existed; it now creates the row first.
                "execution_id": result.get("execution_id"),
                "schedule_name": result.get("schedule_name"),
                "agent_name": result.get("agent_name"),
                "message": result.get("message", "Execution started"),
                # Whose access the run has: the caller's, or the schedule's own.
                "run_access": run_access,
            }

    except httpx.ConnectError:
        logger.error(f"Cannot connect to scheduler at {SCHEDULER_URL}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Scheduler service unavailable"
        )
    except httpx.TimeoutException:
        logger.error(f"Timeout connecting to scheduler at {SCHEDULER_URL}")
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail="Scheduler service timeout"
        )


@router.post("/{name}/schedules/{schedule_id}/take-over", response_model=ScheduleResponse,
             dependencies=[Depends(require_person)])
async def take_over_schedule(
    name: OwnedAgent,
    schedule_id: str,
    body: ScheduleTakeOverRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Take over a share holder's schedule in place (#4281): the caller becomes
    its creator, so its runs have the owner's access from now on.

    A grant, so a person only (`require_person`: agent, system and connector
    keys are refused) at the agent's owner tier (`OwnedAgent`). The body echoes
    the `updated_at` and the prompt fields of the `ScheduleResponse` the caller
    reviewed; the schedule is adopted exactly as reviewed, or not at all
    (409 `schedule_changed_since_review`). Also 409 while a run is in flight
    (`schedule_run_in_progress`), when its runs already have owner tier
    (`schedule_not_restricted`), and for an undecided delivery to another
    person's Workspace (`schedule_delivers_to_another_person`). The webhook is
    revoked. A caller who already is the creator gets the schedule unchanged.
    """
    # #4674: a new async route reads the db off the event loop.
    schedule = await asyncio.to_thread(db.get_schedule, schedule_id)
    if not schedule or schedule.agent_name != name:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found")
    try:
        done = schedule_take_over_service.take_over(db, name, schedule, current_user, body)
    except schedule_take_over_service.TakeOverRefused as refused:
        raise HTTPException(status_code=refused.status_code, detail=refused.detail)

    if done.changed:
        # #4281: the creator changed without the other schedule routes, so the
        # restricted-schedule alert is decided again for both: the former
        # creator's row ends once no shared-person schedule of theirs is left,
        # and the taker (owner tier) files nothing. Never raises.
        schedule_tier_alerts.sync(name, done.previous_creator_id)
        schedule_tier_alerts.sync(name, current_user.id)
        logger.info("[#4281] schedule %s on %s taken over by user %s from user %s",
                    schedule_id, name, current_user.id, done.previous_creator_id)
        await platform_audit_service.log(
            event_type=AuditEventType.AUTHORIZATION,
            event_action="schedule_taken_over",
            source="api",
            actor_user=current_user,
            actor_ip=request.client.host if request.client else None,
            target_type="agent",
            target_id=name,
            endpoint=f"/api/agents/{name}/schedules/{schedule_id}/take-over",
            request_id=getattr(request.state, "request_id", None),
            details={
                "schedule_id": schedule_id,
                "previous_creator_id": done.previous_creator_id,
                "new_creator_id": current_user.id,
                "webhook_revoked": done.webhook_revoked,
                "delivery_cleared": done.delivery_cleared,
                "email_results_cleared": done.email_results_cleared,
            },
        )

    fresh = await asyncio.to_thread(db.get_schedule, schedule_id)
    if fresh is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found")
    view = _ScheduleView(name, current_user)
    await view.load_fire_facts(name, [fresh])
    return _schedule_response(fresh, name, current_user, view)


# Webhook Management Endpoints (WEBHOOK-001, #291)
#
# Every webhook route, the read included, takes a person or an agent holding
# `schedules.manage` (trinity-enterprise#719). The schedule writes above keep
# the own-agent exemption, whose reason is that autonomy bounds the agent's own
# schedules; a webhook run is not gated by autonomy, so the exemption stops at
# the schedule. The read returns the URL with its token, so it takes the same
# gate as the writes.


def _build_webhook_url(request: Request, token: str) -> Optional[str]:
    """Construct the full webhook URL for a token, or None with no usable host.

    The origin comes from `public_base_url` so an HTTPS proxy's
    `X-Forwarded-Proto` upgrades it to https (#3601); `request.base_url` is
    http behind every proxy on the prod/hosted compose command.
    """
    base = public_base_url(request)
    return f"{base}/api/webhooks/{token}" if base else None


@router.post("/{name}/schedules/{schedule_id}/webhook", response_model=WebhookStatusResponse, dependencies=[Depends(require_person_or_capability("schedules.manage"))])
async def generate_webhook(
    name: AuthorizedAgent,
    schedule_id: str,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Generate (or regenerate) a webhook URL for a schedule.

    Creates an opaque 32-byte random token stored in the DB.
    Calling again replaces the old token, immediately invalidating the old URL.

    Agent access is validated by AuthorizedAgent first (uniform 404), so the
    schedule-not-found 404 below is only ever reached by an authorized accessor
    — never an existence oracle for a stranger (#186).
    """
    schedule = db.get_schedule(schedule_id)
    if not schedule or schedule.agent_name != name:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found")

    _assert_can_manage_webhook(schedule, name, current_user)

    # #1445: defense-in-depth — never mint a token for a schedule whose agent
    # has no live ownership row (that token would 404 at trigger time). Runs
    # AFTER the AuthorizedAgent uniform-404 access gate (#186), so it's not a
    # pre-auth existence probe. In practice the schedule can't exist without a
    # live agent post-gate, but this holds for any pre-existing orphan
    # schedules and future creation paths.
    if not db.is_agent_live(name):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Agent not found")

    # #4281: a share holder is allowed here as the schedule's creator, so the
    # write is bound to that: a mint authorized just before a take-over cannot
    # leave a live URL on a schedule whose runs now have owner tier.
    as_creator = _viewer_id(current_user) if agent_viewer_tier(current_user, name) == VIEWER_SHARE else None
    token = db.generate_webhook_token(schedule_id, creator_id=as_creator)
    if not token and as_creator is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=dict(_WEBHOOK_FORBIDDEN_DETAIL))
    if not token:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate webhook token"
        )

    webhook_url = _build_webhook_url(request, token)
    logger.info(f"Webhook token generated for schedule {schedule_id} by {current_user.username}")

    # trinity-enterprise#1627: a new URL for a webhook stopped by the owner's
    # disable stays off, so the answer reads the flag the write left.
    stored = await asyncio.to_thread(db.get_webhook_status, schedule_id)

    # ent#77: rotating the token clears any prior signing secret (revoke path in
    # db resets auth), so a freshly-minted token always reports auth off — the
    # caller re-enables signing via POST .../webhook/secret.
    return WebhookStatusResponse(
        schedule_id=schedule_id,
        has_token=True,
        webhook_enabled=bool(stored and stored["webhook_enabled"]),
        webhook_url=webhook_url,
        auth_enabled=False,
        has_secret=False,
    )


@router.get("/{name}/schedules/{schedule_id}/webhook", response_model=WebhookStatusResponse, dependencies=[Depends(require_person_or_capability("schedules.manage"))])
async def get_webhook_status(
    name: AuthorizedAgent,
    schedule_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Get webhook configuration for a schedule.

    AuthorizedAgent gives a uniform 404 for a non-existent/inaccessible agent, so
    the schedule-not-found 404 is accessor-only — not an existence oracle (#186).
    """
    schedule = db.get_schedule(schedule_id)
    if not schedule or schedule.agent_name != name:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found")
    # ent#875: this read returns the live token URL, a bearer credential.
    _assert_can_manage_webhook(schedule, name, current_user)

    status_data = db.get_webhook_status(schedule_id)
    if status_data is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found")

    token = status_data["webhook_token"]
    webhook_url = _build_webhook_url(request, token) if token else None

    return WebhookStatusResponse(
        schedule_id=schedule_id,
        has_token=status_data["has_token"],
        webhook_enabled=status_data["webhook_enabled"],
        webhook_url=webhook_url,
        auth_enabled=status_data.get("auth_enabled", False),
        has_secret=status_data.get("has_secret", False),
        signature_header=WEBHOOK_SIGNATURE_HEADER,
    )


@router.post(
    "/{name}/schedules/{schedule_id}/webhook/secret",
    response_model=WebhookStatusResponse,
    dependencies=[Depends(require_person_or_capability("schedules.manage"))],
)
async def generate_webhook_secret(
    name: AuthorizedAgent,
    schedule_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Mint (or rotate) the HMAC signing secret and turn on signature auth.

    Returns the plaintext `signing_secret` **exactly once** — it is never
    persisted in the clear (only an AES-256-GCM envelope is stored) and never
    returned by GET. Requires an existing webhook token (signing a schedule
    with no webhook is meaningless → 409).

    Access: `AuthorizedAgent`, matching schedule management + webhook token
    minting (the credential-issuance model for this feature — settled per
    ent#77 AC). Rotating the secret invalidates the previous one immediately.
    """
    schedule = db.get_schedule(schedule_id)
    if not schedule or schedule.agent_name != name:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found")
    _assert_can_manage_webhook(schedule, name, current_user)

    if not schedule.webhook_token:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Enable the webhook (generate a URL) before adding signature auth",
        )

    secret = db.set_webhook_secret(schedule_id)
    if secret is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to generate webhook signing secret",
        )

    webhook_url = _build_webhook_url(request, schedule.webhook_token)
    logger.info(
        f"Webhook signing secret generated for schedule {schedule_id} by {current_user.username}"
    )
    return WebhookStatusResponse(
        schedule_id=schedule_id,
        has_token=True,
        webhook_enabled=True,
        webhook_url=webhook_url,
        auth_enabled=True,
        has_secret=True,
        signing_secret=secret,  # shown exactly once
        signature_header=WEBHOOK_SIGNATURE_HEADER,
    )


@router.delete(
    "/{name}/schedules/{schedule_id}/webhook/secret",
    response_model=WebhookStatusResponse,
    dependencies=[Depends(require_person_or_capability("schedules.manage"))],
)
async def disable_webhook_secret(
    name: AuthorizedAgent,
    schedule_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Turn signature auth off and drop the stored secret. The webhook URL stays
    live (unauthenticated again); use DELETE .../webhook to revoke it entirely."""
    schedule = db.get_schedule(schedule_id)
    if not schedule or schedule.agent_name != name:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found")
    _assert_can_manage_webhook(schedule, name, current_user)

    db.clear_webhook_secret(schedule_id)
    logger.info(
        f"Webhook signature auth disabled for schedule {schedule_id} by {current_user.username}"
    )
    token = schedule.webhook_token
    return WebhookStatusResponse(
        schedule_id=schedule_id,
        has_token=token is not None,
        webhook_enabled=schedule.webhook_enabled,
        webhook_url=_build_webhook_url(request, token) if token else None,
        auth_enabled=False,
        has_secret=False,
        signature_header=WEBHOOK_SIGNATURE_HEADER,
    )


@router.delete("/{name}/schedules/{schedule_id}/webhook", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(require_person_or_capability("schedules.manage"))])
async def revoke_webhook(
    name: AuthorizedAgent,
    schedule_id: str,
    current_user: User = Depends(get_current_user)
):
    """Revoke the webhook token for a schedule, immediately invalidating the URL.

    AuthorizedAgent gives a uniform 404 for a non-existent/inaccessible agent, so
    the schedule-not-found 404 is accessor-only — not an existence oracle (#186).
    """
    schedule = db.get_schedule(schedule_id)
    if not schedule or schedule.agent_name != name:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Schedule not found")
    _assert_can_manage_webhook(schedule, name, current_user)

    db.revoke_webhook_token(schedule_id)
    logger.info(f"Webhook token revoked for schedule {schedule_id} by {current_user.username}")


# Execution History Endpoints

@router.get("/{name}/schedules/{schedule_id}/executions", response_model=List[ExecutionResponse])
async def get_schedule_executions(
    name: AuthorizedAgent,
    schedule_id: str,
    limit: int = 50,
    current_user: User = Depends(get_current_user),
):
    """Get execution history for a schedule.

    A share holder sees only the runs they started (trinity-enterprise#875),
    plus — on a schedule they created — its cron and webhook runs, which carry
    no user; the owner, an admin and agent keys see every run. An agent key in a
    member's turn also lists the scheduled runs, by status and times only."""
    schedule = db.get_schedule(schedule_id)
    if not schedule or schedule.agent_name != name:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Schedule not found"
        )

    with request_memo.scope():
        scope = viewer_row_scope(current_user, name)
        created = getattr(schedule, "owner_id", None) == scope
        by_status = (None if scope is None or created
                     else acting_person_view(current_user, name, scope).scheduled_runs_for)
    if scope is None:
        executions = db.get_schedule_executions(schedule_id, limit=limit)
        return [ExecutionResponse(**row) for row in _run_rows(executions)]
    executions = db.get_schedule_executions(
        schedule_id, limit=limit, source_user_id=scope, include_unattributed=created,
        **({"scheduled_runs_for": by_status} if by_status else {}))
    return [_as_listed_for_share_holder(row, scope)
            if not by_status or row_is_viewers(scope, e.source_user_id)
            else _status_only(e, SCHEDULED_RUN_STATUS_FIELDS)
            for e, row in zip(executions, _run_rows(executions))]


def _run_rows(executions) -> List[dict]:
    """The rows of runs answered in full, where an OpenCode run says which of
    its figures are not known (#5389)."""
    return opencode_run_record.annotate(db, [e.model_dump() for e in executions])


# What the owner's run reads of its own row while a member's or a delegated turn
# runs (`names_its_own_running_turn`): its status, and the run it retries, by which
# the MCP server knows a retry's delegation from a new one. An allowlist.
OWN_RUN_STATUS_FIELDS = SCHEDULED_RUN_STATUS_FIELDS + ("retry_of_execution_id",)


def _status_only(execution, fields) -> ExecutionResponse:
    row = execution.model_dump()
    return ExecutionResponse(message="", response=None, error=None, **{field: row[field] for field in fields})


# Who started a run and with which credential. A run that carries no person is
# the schedule's own run and is listed for the schedule's creator, but it may
# still record who started it (a Run now with the schedule's own access). That
# record is for the owner and admins: a share holder's list keeps it only on
# their own runs.
STARTED_BY_FIELDS = ("source_user_email", "source_agent_name", "source_mcp_key_id", "source_mcp_key_name")


def _as_listed_for_share_holder(row: dict, scope: int) -> ExecutionResponse:
    if not row_is_viewers(scope, row.get("source_user_id")):
        row.update(dict.fromkeys(STARTED_BY_FIELDS))
    return ExecutionResponse(**row)


@router.get("/{name}/executions", response_model=List[ExecutionSummary])
async def get_agent_executions(
    name: AuthorizedAgent,
    limit: int = 50,
    current_user: User = Depends(get_current_user),
    include_started_by_turn: bool = False,
):
    """Get execution summaries for an agent - optimized for list views.

    `include_started_by_turn` adds, to an agent key's narrowed list only, the
    runs here that its turn started or its own key dispatched: rows it already
    opens by id. It never removes one and changes no other caller's list.

    Returns lightweight ExecutionSummary objects that exclude large text fields:
    - response, error, tool_calls, execution_log

    For full execution details including response/error, use:
    GET /api/agents/{name}/executions/{id}

    PERF-001: Task List Performance Optimization
    Expected impact: 50-100x reduction in data transfer (10MB → 100KB)

    Note: The AuthorizedAgent dependency validates both agent existence (via db.get_agent_owner)
    and user access. This returns 404 if agent not found, 403 if no access, or execution list.
    """
    # trinity-enterprise#875: a share holder's list is their own executions,
    # filtered in SQL before the LIMIT. The kwarg is passed only when it applies,
    # so the owner's and an agent key's call is byte-for-byte the old one.
    more = {}
    with request_memo.scope():  # one memo for the decision: see get_execution
        scope = viewer_row_scope(current_user, name)
        view = acting_person_view(current_user, name, scope)
        if view.workspace_email:
            more["workspace_email"] = view.workspace_email
        if view.scheduled_runs_for:
            more["scheduled_runs_for"] = view.scheduled_runs_for
        if scope is not None and include_started_by_turn:
            reach = acting_turn_reach(current_user, scope)
            if reach is not None:
                more["started_by"] = (reach.agent, reach.link)
            own = own_dispatch_reach(current_user, name, scope)
            if own is not None:
                more["dispatched_with"] = (own.agent, own.key_id)
    if scope is None:
        executions = db.get_agent_executions_summary(name, limit=limit)
    else:
        executions = db.get_agent_executions_summary(name, limit=limit, source_user_id=scope, **more)
    # #5389. A row listed by status only says nothing of its cost or context.
    opencode_run_record.annotate(db, [e for e in executions if not e.get("status_only")])
    # trinity-enterprise#754: "ran without approval" — one batch read for the page.
    flags = skill_gate_map_service.self_approved_flags(
        name, [e.get("id") for e in executions if not e.get("status_only")], current_user)
    for e in executions:
        e["gate_self_approved"], e["gate_self_approved_by_viewer"] = flags.get(e.get("id"), (False, False))
    return executions


# #4818: what the detail read answers when the only
# grant is a later turn of the person reading a run the agent dispatched for
# them (`row_is_persons_earlier_run`). An allowlist, never "everything but the
# log": a field added to the model later stays out until it is named here. The
# model's required `message` comes back empty (it is the submitted message).
# Everything else keeps its default: no transcript, tool calls, source
# identities, session, retry, validation or fan-out ids, cost, context or model.
LATER_TURN_RESULT_FIELDS = (
    "id", "schedule_id", "agent_name", "status", "started_at", "completed_at",
    "duration_ms", "response", "error", "triggered_by",
)


def _later_turn_result(execution) -> ExecutionResponse:
    row = execution.model_dump()
    return ExecutionResponse(message="", **{field: row[field] for field in LATER_TURN_RESULT_FIELDS})


@router.get("/{name}/executions/{execution_id}", response_model=ExecutionResponse)
async def get_execution(
    name: AuthorizedAgent,
    execution_id: str,
    current_user: User = Depends(get_current_user),
):
    """Get details of a specific execution."""
    # trinity-enterprise#978: the view is decided BEFORE the row is read, so an
    # id that does not exist and a row outside the view cost the same lookups
    # and carry the same narrowed-read marker.
    # One memo for the decision: the running turns are read and rated once.
    with request_memo.scope():
        scope = viewer_row_scope(current_user, name)
        # #4173: an agent key acting in a shared person's or a visitor's turn also
        # reads that turn's own row and the runs it started. Decided here, before
        # the row, for the same reason as the scope.
        reach = acting_turn_reach(current_user, scope)
        # trinity-enterprise#1844: an agent's key narrowed by the tier rule also
        # reads a run its own agent dispatched here with this key. Before the row too.
        own = own_dispatch_reach(current_user, name, scope)
        view = acting_person_view(current_user, name, scope)  # before the row too
        own_status = names_its_own_running_turn(current_user, execution_id, scope)
    execution = db.get_execution(execution_id)
    in_full = bool(
        execution
        and execution.agent_name == name
        and (row_is_viewers(scope, execution.source_user_id)
             or row_is_persons_workspace_turn(view, execution)
             or row_is_acting_turns(reach, execution)
             or row_is_own_agents_dispatch(own, execution))
    )
    # #4818: a later turn of the person reads the RESULT of a run the agent
    # dispatched for them, on this read only. A compare against the reach
    # decided above: no lookup after the row.
    result_only = bool(
        not in_full
        and execution
        and execution.agent_name == name
        and row_is_persons_earlier_run(reach, execution)
    )
    if not (in_full or result_only) and own_status and execution and execution.agent_name == name:
        return _status_only(execution, OWN_RUN_STATUS_FIELDS)
    if not (in_full or result_only):
        # ent#875: a row that is not the share holder's answers the same 404 as
        # an id that does not exist, so it cannot be told apart from one.
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Execution not found"
        )
    if result_only:
        return _later_turn_result(execution)

    # trinity-enterprise#754: "ran without approval", as on the list.
    self_approved, by_viewer = skill_gate_map_service.self_approved_flags(
        name, [execution_id], current_user).get(execution_id, (False, False))
    # ent#1105: the project an edition attributed it to, when this reader may
    # see that project. Fails open to absent; the read always answers 200.
    project_id = execution_attribution.annotate(execution, current_user).get("project_id")
    return ExecutionResponse(**_run_rows([execution])[0], gate_self_approved=self_approved,
                             gate_self_approved_by_viewer=by_viewer,
                             project_id=project_id)


@router.get("/{name}/executions/{execution_id}/log")
async def get_execution_log(
    name: AuthorizedAgent,
    execution_id: str,
    current_user: User = Depends(get_current_user),
):
    """
    Get the full execution log for a specific execution.

    Returns the raw Claude Code execution transcript as JSON array.
    This includes all tool calls, thinking, and responses.
    """
    with request_memo.scope():  # before the row, and one memo: see get_execution
        scope = viewer_row_scope(current_user, name)
        reach = acting_turn_reach(current_user, scope)  # #4173
        own = own_dispatch_reach(current_user, name, scope)  # trinity-enterprise#1844
        view = acting_person_view(current_user, name, scope)
    execution = db.get_execution(execution_id)
    if (
        not execution
        or execution.agent_name != name
        or not (row_is_viewers(scope, execution.source_user_id)
                or row_is_persons_workspace_turn(view, execution)
                or row_is_acting_turns(reach, execution)
                or row_is_own_agents_dispatch(own, execution))
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Execution not found"
        )

    if not execution.execution_log:
        return {
            "execution_id": execution_id,
            "has_log": False,
            "log": None,
            "message": "No execution log available for this execution"
        }

    # Parse the JSON log for structured response
    try:
        log_data = json.loads(execution.execution_log)
    except json.JSONDecodeError:
        log_data = execution.execution_log

    return {
        "execution_id": execution_id,
        "agent_name": name,
        "has_log": True,
        "log": log_data,
        "started_at": execution.started_at.isoformat() if execution.started_at else None,
        "completed_at": execution.completed_at.isoformat() if execution.completed_at else None,
        "status": execution.status
    }
