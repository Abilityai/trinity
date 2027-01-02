"""
Task Execution Service — Unified execution path for all task callers (EXEC-024).

Extracts execution orchestration from routers/chat.py into a shared service so
that all callers (authenticated tasks, public link chat, scheduled executions)
use a single code path for execution tracking, activity tracking, slot management,
and response processing.

Lifecycle:
    1. create execution record
    2. acquire capacity slot
    3. track activity start
    4. call agent (with retry)
    5. sanitize + persist result
    6. track activity completion
    7. release slot (finally)
"""

import asyncio
import json
import logging
import re
from collections.abc import Coroutine
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Optional, Tuple
from types import SimpleNamespace

import httpx

from database import db
from services.agent_auth import agent_httpx_client
from models import ActivityState, ActivityType, TaskExecutionStatus, activity_state_for_terminal
from services.activity_service import activity_service
from services.agent_call_limiter import (
    BackendAgentCallBudgetExhausted,
    BackendAgentCallCancelled,
    acquire_agent_call_slot,
    track_inflight_dispatch,
)
from services.agent_client import CircuitState
from services.capacity_manager import (
    CapacityFull,
    CircuitOpen,
    EphemeralBudgetExhausted,
    PersistentTaskPayload,
    get_capacity_manager,
)
from services.dispatch_breaker import DispatchBreaker
from services.execution_integrity import derive_turn_integrity, with_restricted_turn
from services import schedule_tier_alerts
from services import event_dispatch_service
from services import execution_attribution  # ent#1105
from services import channel_completion_report
from services import peer_skill_policy, skill_gate_service
from services import model_source_provider  # ent#1597
from services.model_catalog import InvalidModelError  # ent#1597
from services import script_playbook_service  # #1512
from services import allowed_tools_policy  # ent#1396
from services import file_mentions
from services import opencode_run_record  # #5389
from services.skill_gate_errors import SkillApprovalRequired, SkillGateError
from services.platform_audit_service import AuditEventType, platform_audit_service
# #2048: stdlib-only leaf by construction, so this cannot cycle back through the
# capacity stack at import time (its own reference to this module is lazy).
from services.pull_pilot import (
    INTERACTIVE_TRIGGERS,
    note_unreachable_pull_trigger,
    pull_owns_dispatch,
)
from services.settings_service import settings_service
from utils.credential_sanitizer import sanitize_dict, sanitize_execution_log, sanitize_response, sanitize_text
from services.runtime_secret_scrub import get_staged_values, scrub_obj, scrub_text
from services.tool_call_summary import extract_tool_calls
from utils.helpers import utc_now_iso
from utils.log_masking import masked_text, masked_traceback
# #2314 — the execution result vocabulary lives in its own module now (pure
# dataclasses + enum, zero collaborators, so anything may import it without a
# cycle). Re-exported here because ~80 call sites and 83 test files say
# `from services.task_execution_service import TaskExecutionResult`, and a
# decomposition that renames the import surface is not a pure refactor.
from services.execution_envelope import (  # noqa: F401  (re-export)
    TaskExecutionErrorCode,
    TaskExecutionResult,
    TerminalEnvelope,
)

from services.platform_prompt_service import (
    ExecutionContext,
    compose_system_prompt,
    get_platform_system_prompt,
    is_execution_context_enabled,
    without_turn_context_marker,
)
from db.write_params import ExecutionResult, TaskExecutionFields
from db.skill_gate_requests import APPROVED_RUN_STATES


#: The resume turn a person answered (trinity-enterprise#329). Mirrors
#: `operator_resume_service.TRIGGERED_BY`; not imported, to keep this module free
#: of that service's import graph.
_RESUME_TRIGGER = "operator_response"


def served_person_for_row(row: Any) -> Optional[str]:
    """The person a run serves, read off its execution row, or None — picks the
    seat the prompt names (trinity-enterprise#814). Never rendered.

    Two kinds of run serve one person: a scheduled seat run (ent#637, via
    `schedule_seat_memory.seat_for_execution`) and the resume turn of an ask
    the addressee discussed in the Workspace (ent#886). The resume row carries
    no person column — who answered stays in the operator-queue row and the
    audit row, never in the agent's prompt (ent#715) — so its served person is
    the Workspace stamp `_workspace_destination` wrote, which exists only when
    the responder IS the addressee. Read off the row so the push and the pull
    composer agree: a pull claim rebuilds the turn from the row alone.

    Accepts the ORM-ish row `db.get_execution` returns and the dict a pull claim
    returns. Pure; fail-soft (any doubt is None, i.e. the primary's seat).
    """
    from services import schedule_seat_memory

    if row is None:
        return None

    def field(name: str) -> Any:
        if isinstance(row, dict):
            return row.get(name)
        return getattr(row, name, None)

    trigger = (field("triggered_by") or "").lower()
    if trigger in schedule_seat_memory.SCHEDULE_FIRE_TRIGGERS:
        return schedule_seat_memory.seat_for_execution(SimpleNamespace(
            triggered_by=field("triggered_by"),
            schedule_id=field("schedule_id"),
            source_channel=field("source_channel"),
            source_channel_client=field("source_channel_client"),
        ))
    if trigger == _RESUME_TRIGGER:
        if (field("source_channel") or "").lower() != schedule_seat_memory.PORTAL_SOURCE_CHANNEL:
            return None
        client = (field("source_channel_client") or "").strip().lower()
        return client or None
    return None


def _served_person_for(execution_id: Optional[str], triggered_by: Optional[str]) -> Optional[str]:
    """`served_person_for_row` for the push composer: one row read, and only
    for a trigger that can serve a person; fail-soft."""
    from services import schedule_seat_memory

    trigger = (triggered_by or "").lower()
    if not execution_id or (
        trigger not in schedule_seat_memory.SCHEDULE_FIRE_TRIGGERS and trigger != _RESUME_TRIGGER
    ):
        return None
    try:
        return served_person_for_row(db.get_execution(execution_id))
    except Exception as e:  # noqa: BLE001
        logger.debug(f"_served_person_for({execution_id}) failed: {e}")
        return None


def auto_memory_off_for_row(agent_name: str, row: Any) -> bool:
    """#4156: whether the agent must spawn this turn with Claude Code's shared
    auto-memory off — ``memory_subject.keeps_shared_auto_memory``, negated.

    Read off the row (the ORM-ish row or a pull claim's dict), so the push, the
    `/api/chat` and the pull wire agree. Fail-CLOSED: a row that is missing or
    cannot be judged turns it off — a wrong "off" costs one turn the agent's
    own auto-memory notes, a wrong "on" is the cross-user leak."""
    from services import memory_service, memory_subject

    if row is None:
        return True
    try:
        return not memory_subject.keeps_shared_auto_memory(
            row, memory_service.owner_email(agent_name), memory_service.owner_id(agent_name))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[#4156] auto-memory rule failed for {agent_name}, turning it off: {type(e).__name__}")
        return True


def auto_memory_off_for(agent_name: str, execution_id: Optional[str]) -> bool:
    """`auto_memory_off_for_row` for a dispatch that holds only the id."""
    if not execution_id:
        return True
    try:
        row = db.get_execution(execution_id)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"[#4156] execution {execution_id} unreadable, auto-memory off: {type(e).__name__}")
        return True
    return auto_memory_off_for_row(agent_name, row)


def _default_model_for(agent_name: str) -> Optional[str]:
    """The model a turn with no explicit model runs on.

    The platform default is a Claude model id, so only a Claude Code agent gets
    it. A Codex or Gemini agent gets ``None`` and runs on its own model
    (``AGENT_RUNTIME_MODEL`` from its template, or the CLI default): handed
    ``claude-sonnet-4-6``, Codex is refused by OpenAI with a 404.

    ent#1202: a Claude Code agent's own ``default_model`` comes first when this
    instance can run it — one resolver, ``agent_model_service``, for every rung.

    OpenCode (#2981) has its OWN platform default
    (``platform_default_model_opencode``, a ``provider/model`` id) because the
    fleet default is a bare Claude id it refuses with "missing a provider
    prefix"; that rung lives in the same resolver.
    """
    from services.agent_model_service import resolve_default_model

    return resolve_default_model(
        agent_name, runtime=_resolve_agent_runtime(agent_name), db_ops=db, settings=settings_service,
    ).model


def _model_for_turn(agent_name: str, model: Optional[str]) -> Optional[str]:
    """A named model for one turn, through the managed model source seam
    (trinity-enterprise#1597). Unchanged with no provider or off the source;
    on it, a saved pin naming a model runs at the agent's level. Interactive
    requests were already checked at the router, so a level passes unchanged."""
    from services import model_source_provider

    if not model_source_provider.is_managed(agent_name):
        # No provider, or the agent is off the source: today's path, which
        # reads no runtime for an explicit model.
        return model
    return model_source_provider.stored_pin_model(agent_name, _resolve_agent_runtime(agent_name), model)


def _resolve_agent_runtime(agent_name: str) -> str:
    """Best-effort resolve an agent's runtime for the platform prompt (#1187).

    Lazy + guarded import: a top-level ``from services.docker_service import
    get_agent_runtime`` would make a *re-import* of this module fail when a unit
    test has stubbed ``services.docker_service`` with a partial stub that lacks
    the symbol (the conftest pops + re-imports this module between tests). Resolve
    to the Claude default on any failure — never block dispatch.
    """
    try:
        from services.docker_service import get_agent_runtime

        return get_agent_runtime(agent_name)
    except Exception:
        return "claude-code"


def _record_run_model(agent_name: str, execution_id: str, model: str) -> None:
    """#5389: an OpenCode row was stamped with the saved model; name the one the
    turn is sent with. Blocking (a container read and a write); call it in a
    thread."""
    if _resolve_agent_runtime(agent_name) == opencode_run_record.RUNTIME:
        db.set_run_model(execution_id, model)


logger = logging.getLogger(__name__)

# #2314: these six pure response-readers and their two constants now live in
# `execution_classification`. Re-exported HERE, not left as an import the
# callers must chase, because `chat_execution_service` and six test modules
# import them from this module today and a pure refactor must not move a single
# call site. The `# noqa: F401` is load-bearing: the linter cannot see that the
# public surface IS the point.
from .execution_classification import (  # noqa: F401
    _AUTO_RETRY_MAX_TURNS,
    _UNRESOLVED_COMMAND_RE,
    _compute_context_used,
    _extract_agent_error,
    _is_reader_race_signature,
    _salvage_attempt_cost,
    classify_switch_failure,
    detect_unresolved_slash_command,
    is_model_source_refusal_response,
    is_turn_check_unavailable_response,
    is_turn_refusal,
)


# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Context-window helper (shared between success and HTTPError salvage paths)
# ---------------------------------------------------------------------------




# ---------------------------------------------------------------------------
# Reader-race signature (Issue #678 auto-retry)
# ---------------------------------------------------------------------------


# The retry must not silently double the operator's timeout budget. Reader
# races fire fast; 5 min is plenty. We pass `min(effective_timeout, this)`
# to the retry so a 30-min task that ate 28 min before failing doesn't get
# another 30 min on top.
#
# **This ceiling belongs to the #678 reader-race path ONLY (#2789).** That
# retry re-dispatches a turn that never really started, so a flat 5 minutes is
# generous. The SUB-003 post-switch retry (#792/#2638) is a different animal —
# a full re-run of the user's turn on a fresh subscription — and it is bounded
# by the turn's REMAINING budget instead (see `_dispatch_with_retries`). It
# shared this constant until #2789, which killed every honest turn longer than
# five minutes that happened to hit a seat switch mid tool-use. Do not re-point
# the SUB-003 path at this number: `client_portal.portal_attempt_ceiling_seconds`
# imports it to size the Workspace in-flight marker and adds it exactly once,
# on the reader-race path's behalf.
_AUTO_RETRY_MAX_TIMEOUT_S = 300.0

# The backend's HTTP read budget is deliberately wider than the agent-side
# budget it dispatches, so the agent's own structured 504 wins the race and we
# terminate with its error detail instead of a bare `ReadTimeout`. One number,
# applied identically to the first dispatch and to every retry (#2789) — the
# retries used to collapse the two onto the same instant.
_AGENT_HTTP_SLACK_S = 10.0

# #2887: appended to the error of a timeout the BACKEND declared (its HTTP read
# gave up), so the row can be told from one the agent declared with its own 504.
BACKEND_TIMEOUT_NOTE = " (the agent had not answered; ended by the platform)"




# ---------------------------------------------------------------------------
# Unresolved slash-command detection (#1410)
# ---------------------------------------------------------------------------

# Triggers with no human watching the reply — an unresolved-command run here is
# invisible without an explicit signal, so it earns an Operating Room alert. An
# interactive-ish trigger (a user's /task, mcp, or public turn) still classifies
# as FAILED but the caller already sees the "Unknown command" reply, so no alert.
_AUTONOMOUS_TRIGGERS = frozenset(
    # ent#157: `a2a` belongs here for the same reason `agent` does — an inbound
    # A2A task is dispatched by a remote machine caller, so nobody on THIS
    # install is reading the reply. The interactive-ish triggers deliberately
    # left out (`manual`, `mcp`, `public`, `chat`, `session`) all have a human
    # looking at the "Unknown command" text as it comes back.
    #
    # `room` (ent#169/#220) is deliberately NOT here, and the reason is worth
    # keeping because the absence reads like an oversight. A room turn's reply
    # — including its failure line — is posted straight into the room's
    # transcript, which is a durable, client-facing surface someone is looking
    # at. It is the `chat`/`public` case, not the `schedule` case: the text is
    # already where the reader is. Adding it would ALSO route an external
    # Workspace client's typo into the operator queue, one alert per unresolved
    # command, on the one trigger an untrusted participant can drive — operator
    # fatigue by design (the #1632 concern), for a message the room already
    # shows.
    # ent#329: `operator_response` belongs here. The operator answered and moved
    # on; the resume turn runs with nobody reading its reply, so an unresolved
    # command in it is invisible without the alert.
    #
    # trinity-enterprise#611: `operator_ending` too — the wake for an ask that
    # was cancelled or expired runs with nobody reading its reply, exactly like
    # the answer's.
    #
    # #2845: `retry` belongs here. RETRY-001 fires it from a timer
    # `retry_delay_seconds` after the failure, so nobody is reading its reply —
    # even when the run it retries was started by hand. Without it, a skill that
    # was missing all along stays silent whenever the first attempt failed
    # before reaching the agent (capacity, timeout) and only the retry got far
    # enough to show it.
    #
    # #4105: `self_task` is the `agent` case with the caller and the target the
    # same agent. Its reply goes back to that agent (and, if a chat session was
    # named, into it after the fact), so no person reads it live. `skill_gate`
    # is the `operator_response` shape: the wake of a requester after someone
    # else decided its gated request, run with nobody reading its reply.
    #
    # trinity-enterprise#1102: `caller_wake` is the `operator_ending` shape for
    # a delegation — the platform wakes the agent that delegated a run when
    # that run ends, from the terminal fan-out, with nobody reading its reply.
    #
    # trinity-enterprise#1236: `project_steward` is the platform waking a
    # project's steward agent, the turn a schedule used to start, with nobody
    # reading its reply.
    {"schedule", "webhook", "loop", "event", "fan_out", "agent", "reminder",
     "a2a", "operator_response", "operator_ending", "retry", "self_task",
     "skill_gate", "caller_wake", "project_steward",
     # trinity-enterprise#1550: a step of a declared run; the runner reads
     # its end from the execution row, nobody reads its reply.
     "run_step",
     # abilityai/trinity-enterprise#1766: a library skill run on the shared
     # runner for a calling agent, the `agent` shape: an agent reads the reply.
     "skill_run"}
)


# #1677: the offending command is agent-RESPONSE-derived (`/\S+` — unbounded)
# and is echoed into durable operator state (queue item + notification).
# Truncate every echo: a >16 KiB command would otherwise trip the DB question
# belt (ValueError) and let the agent suppress its own alert.
_COMMAND_DISPLAY_MAX = 200




def _restricted_turn_json(eid: Optional[str], record: Optional[Dict[str, Any]]) -> Optional[str]:
    """The `turn_integrity` value of a write that carries only the #4281
    restriction record (a non-success terminal). None keeps the column."""
    try:
        return with_restricted_turn(None, record)
    except Exception as e:  # noqa: BLE001 - a record must never fail the terminal write
        logger.error(f"[TaskExecService] restricted-turn record dropped for {eid}: {e}")
        return None


async def _alert_skill_not_found(
    agent_name: str,
    command: str,
    execution_id: Optional[str],
    triggered_by: str,
) -> None:
    """Raise an Operating Room item + notification when a scheduled/triggered
    slash-command no-ops because its skill is missing (#1410).

    Reported through the platform-alert seam (#3254): one row per
    (agent, command), subject ``skill_not_found:<command>``, rewritten in
    place by each further run, so a recurring schedule doesn't flood the
    queue between operator responses. No place in this module learns that a
    command resolves (the dispatch path's check cannot tell "resolved" from
    "not a slash command"), so each run re-reads it and the kind's 14-day
    lifetime ends a row nobody re-read. A pending pre-#3246 row for the same
    command still stands for it until the upgrade sweep stamps it.
    Never raises — a failed alert must not turn the (already-FAILED) terminal
    write into an exception.

    #1677: this emitter is agent-INFLUENCEABLE — distinct unknown commands
    defeat the per-command dedup — so the kind is budgeted (per-(agent, type)
    pending depth, applied inside the seam's locked create). A repeat of a
    pending command is an update there and is never refused at the cap, so it
    never raises a false "compromised" episode alert. The paired notification
    is sent only when a NEW row was created — a notification must never
    outlive its queue item, and a pending row gets one.
    """
    try:
        # Lazy imports — the seam and the truncation helper (cycle-free; rare path).
        from services import platform_alerts
        from services.operator_queue_service import _truncate_with_marker

        # #1677: truncate the agent-derived command for EVERY surface it is
        # echoed into (question, context, notification, log line).
        command_display = _truncate_with_marker(command, _COMMAND_DISPLAY_MAX)

        existing = db.list_operator_queue_items(
            status="pending", type="skill_not_found", agent_name=agent_name
        )
        legacy = any(
            (it.get("context") or {}).get("command") == command_display
            and not it.get("subject")
            for it in existing
        )
        if legacy:
            return

        title = "Scheduled command references a missing skill"
        question = (
            f"{agent_name}'s scheduled command '{command_display}' did not resolve to an "
            f"installed skill — the run no-opped ('Unknown command'). The agent's "
            f"scheduled function is not executing. Install the skill "
            f"(.claude/skills/{command_display.lstrip('/').split()[0]}/SKILL.md) or fix the "
            f"schedule's command."
        )
        outcome = platform_alerts.observe(
            agent_name, "skill_not_found", command_display,
            title=title,
            question=question,
            priority="high",
            context={
                "command": command_display,
                "triggered_by": triggered_by,
                "execution_id": execution_id or "",
            },
        )
        if outcome != platform_alerts.OBSERVED_CREATED:
            # #1677: `updated` is a repeat of a pending command, which already
            # had its notification; at-cap, failed or snoozed wrote no new row.
            # The notification goes only with a new row. The
            # FAILED/SKILL_NOT_FOUND execution row remains the primary
            # observability surface.
            return

        try:
            from db_models import NotificationCreate

            db.create_notification(
                agent_name,
                NotificationCreate(
                    notification_type="alert",
                    title=title,
                    message=question,
                    priority="high",
                    category="error",
                    metadata={
                        "command": command_display,
                        "execution_id": execution_id or "",
                    },
                ),
            )
        except Exception:  # noqa: BLE001 — notification is a secondary surface
            logger.debug("[#1410] skill_not_found notification skipped", exc_info=True)

        logger.warning(
            "[#1410] skill_not_found alert raised for %s: command=%s execution=%s",
            agent_name, command_display, execution_id,
        )
    except Exception:  # noqa: BLE001 — alerting must never break the terminal write
        logger.exception("[#1410] failed to raise skill_not_found alert for %s", agent_name)


# ---------------------------------------------------------------------------
# SUB-003 switch-trigger classifier + attempt salvage (#792)
# ---------------------------------------------------------------------------

# Small settle before the post-switch retry so a hot-reloaded token is picked
# up by the NEXT claude subprocess. The retry itself is the readiness probe
# (#792 review): we deliberately do NOT poll the circuit-aware /health endpoint
# (cold-start polling can open the transport breaker and cancel the retry) nor
# trust restart_result's string status (it proves the call returned, not that
# the new token authenticates). A still-failing retry just writes FAILED.
_SWITCH_RETRY_DELAY_S = 3.0

# #3470: the least a SUB-003 re-issue needs to be worth dispatching — the settle
# above, the HTTP slack, and 30s for the agent to do anything at all. A FLOOR,
# not a second ceiling (#2789): the remaining turn budget stays the only bound
# on how long a re-issue may run; this only refuses a re-issue whose agent-side
# budget would be `max(1, …)` seconds — a guaranteed, billed, mis-blamed TIMEOUT.
_SWITCH_RETRY_MIN_REMAINING_S = _SWITCH_RETRY_DELAY_S + _AGENT_HTTP_SLACK_S + 30.0








# ---------------------------------------------------------------------------
# Agent HTTP helper (moved from routers/chat.py)
# ---------------------------------------------------------------------------

async def agent_post_with_retry(
    agent_name: str,
    endpoint: str,
    payload: dict,
    max_retries: int = 3,
    retry_delay: float = 1.0,
    timeout: float = 600.0,
    execution_id: Optional[str] = None,
) -> httpx.Response:
    """
    POST to an agent container with exponential-backoff retry.

    Handles the case where a container is running but its internal HTTP
    server is not yet ready.

    #904 RC-1: gated by the backend agent-call semaphore in
    ``services.agent_call_limiter`` — limits concurrent outbound calls
    per agent (to the agent's ``max_parallel_tasks``) and globally (to
    ``BACKEND_AGENT_CALL_LIMIT``, default 8). Prevents one misbehaving
    agent's long-running HTTP call from saturating the backend's event
    loop and stalling the dashboard / healthcheck. The gate wraps each
    connect-retry attempt independently — a `httpx.ConnectError` that
    triggers a retry briefly releases the slot so other callers aren't
    blocked while we sleep before the next attempt.

    #2433: when ``execution_id`` names the ``schedule_executions`` row this
    call serves, the whole call (queue wait, connect retries, the POST) is
    registered as an in-flight dispatch — the proof-of-life the cleanup
    watchdog consults before it orphans a row the agent does not know. A
    park of ``DISPATCH_RESTAMP_THRESHOLD_SECONDS`` or more in the semaphore
    queue re-anchors the row at grant (``started_at`` re-stamped, the
    admission instant kept in ``queued_at``, the capacity-slot lease
    renewed) so the park never spends the run's own budget; a cancel that
    landed during the park raises ``BackendAgentCallCancelled`` at grant
    instead of dispatching.

    The message is held to the file-mention rule here (``services/file_mentions.py``,
    abilityai/trinity-enterprise#1916), once for all connect attempts and on a
    copy: a caller that sends ``payload`` again starts from the original text.
    """
    agent_url = f"http://agent-{agent_name}:8000{endpoint}"
    payload = await asyncio.to_thread(
        file_mentions.payload_for_agent, db, agent_name, execution_id, payload)

    async def _on_dispatch_granted(parked_seconds: float) -> None:
        if not execution_id:
            return
        restamped = False
        try:
            # Off-loop like the slot renewal below: this is a SYNC sqlite write
            # and it runs while both semaphores are held, at the one moment the
            # queue is by definition congested — exactly the event-loop stall
            # `agent_call_limiter` exists to bound.
            restamped = await asyncio.to_thread(db.restamp_execution_dispatch, execution_id)
        except Exception as e:  # noqa: BLE001 — bookkeeping never blocks the dispatch
            logger.warning(f"[TaskExecService] restamp failed for {execution_id}: {e}")
        renewed = False
        try:
            from services.slot_service import get_slot_service  # noqa: WPS433 — lazy on purpose

            renewed = await asyncio.to_thread(get_slot_service().renew_slot, agent_name, execution_id)
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[TaskExecService] slot renew failed for {execution_id}: {e}")
        logger.info(
            f"[TaskExecService] Execution {execution_id} on {agent_name} parked "
            f"{int(parked_seconds)}s in the backend call queue — re-anchored at dispatch "
            f"(started_at restamped={restamped}, slot lease renewed={renewed})"
        )

    last_error: Optional[Exception] = None
    async with track_inflight_dispatch(execution_id, agent_name, http_timeout=timeout):
        for attempt in range(max_retries):
            try:
                async with acquire_agent_call_slot(
                    agent_name, execution_id=execution_id, on_granted=_on_dispatch_granted,
                ):
                    async with agent_httpx_client(agent_name, timeout=timeout) as client:
                        response = await client.post(agent_url, json=payload)
                        return response
            except BackendAgentCallBudgetExhausted:
                # Translate to a synthetic 503 ``httpx.HTTPStatusError`` so
                # the caller's existing `httpx.HTTPError` except branch
                # handles slot release, execution-row FAILED write, and
                # SUB-003 short-circuit (the new error string contains the
                # SIGKILL/OOM markers added by #907, so `is_auth_failure`
                # rejects it). Carrying the exception detail through a
                # `Request`-less synthetic Response keeps the caller's
                # status-code branching code path identical.
                raise
            except httpx.ConnectError as e:
                last_error = e
                if attempt < max_retries - 1:
                    delay = retry_delay * (2 ** attempt)
                    logger.debug(
                        f"Agent {agent_name} connection failed (attempt {attempt + 1}/{max_retries}), "
                        f"retrying in {delay}s..."
                    )
                    await asyncio.sleep(delay)
                else:
                    logger.warning(
                        f"Agent {agent_name} connection failed after {max_retries} attempts: {e}"
                    )

    raise last_error or httpx.ConnectError(f"Failed to connect to agent {agent_name}")


# ---------------------------------------------------------------------------
# Terminate helper (Issue #61)
# ---------------------------------------------------------------------------

TERMINATE_TIMEOUT = 5.0  # Short timeout for terminate call — don't block failure path


async def terminate_execution_on_agent(
    agent_name: str,
    execution_id: str,
) -> bool:
    """
    Terminate an execution on an agent container (Issue #61).

    Calls POST /api/executions/{id}/terminate on the agent to kill the
    running Claude process. This prevents orphaned processes from
    accumulating when the backend times out waiting for a response.

    Best-effort: failures are logged but don't raise exceptions.
    The cleanup service watchdog provides a safety net.

    Args:
        agent_name: The agent container name.
        execution_id: The execution to terminate.

    Returns:
        True if termination succeeded or process already finished,
        False if termination failed (agent unreachable, etc.).
    """
    if not execution_id:
        return False

    agent_url = f"http://agent-{agent_name}:8000/api/executions/{execution_id}/terminate"

    try:
        async with agent_httpx_client(agent_name, timeout=TERMINATE_TIMEOUT) as client:
            response = await client.post(agent_url)

            if response.status_code < 300:
                result = response.json()
                status = result.get("status", "unknown")
                if status == "terminated":
                    logger.info(
                        f"[TaskExecService] Terminated execution {execution_id} "
                        f"on agent '{agent_name}'"
                    )
                elif status == "already_finished":
                    logger.debug(
                        f"[TaskExecService] Execution {execution_id} already finished "
                        f"on agent '{agent_name}'"
                    )
                return True

            elif response.status_code == 404:
                # Execution not found in agent's registry — may have finished
                # between timeout and terminate call
                logger.debug(
                    f"[TaskExecService] Execution {execution_id} not found on "
                    f"agent '{agent_name}' (may have finished)"
                )
                return True

            else:
                logger.warning(
                    f"[TaskExecService] Terminate returned {response.status_code} "
                    f"for execution {execution_id} on agent '{agent_name}'"
                )
                return False

    except httpx.TimeoutException:
        logger.warning(
            f"[TaskExecService] Terminate timed out for execution {execution_id} "
            f"on agent '{agent_name}' — watchdog will clean up"
        )
        return False

    except httpx.ConnectError:
        logger.warning(
            f"[TaskExecService] Could not reach agent '{agent_name}' to terminate "
            f"execution {execution_id} — watchdog will clean up"
        )
        return False

    except Exception as e:
        logger.warning(
            f"[TaskExecService] Error terminating execution {execution_id} "
            f"on agent '{agent_name}': {e}"
        )
        return False


# ---------------------------------------------------------------------------
# Dispatch circuit breaker helpers (#526, RELIABILITY-007)
# ---------------------------------------------------------------------------


def dispatch_breaker_active(agent_name: str) -> bool:
    """Combined dispatch-breaker gate: global master switch AND per-agent opt-in.

    Single source of truth for "is the dispatch breaker engaged for this agent?",
    shared by the routers (chat / task) and ``execute_task``. The global
    ``DISPATCH_BREAKER_ENABLED`` master switch is checked first, so when the
    feature is off fleet-wide the per-agent ``circuit_breaker_enabled`` SELECT is
    short-circuited and a disabled fleet pays nothing on the dispatch hot path
    (#526 D7). Fail-safe → False; never raises.
    """
    try:
        from config import DISPATCH_BREAKER_ENABLED
        if not DISPATCH_BREAKER_ENABLED:
            return False
        return bool(db.get_circuit_breaker_enabled(agent_name))
    except Exception:
        return False


def dispatch_async_eligible(triggered_by: Optional[str]) -> bool:
    """Combined fire-and-forget gate: global ``DISPATCH_ASYNC`` master switch AND
    a trigger in ``ASYNC_DISPATCH_ELIGIBLE_TRIGGERS`` (#1083).

    Single source of truth for "should this turn be dispatched async?", mirroring
    ``dispatch_breaker_active``. The global flag is checked first so a disabled
    fleet pays nothing. Only ``{schedule, webhook}`` are eligible in v1 — the only
    triggers reaching ``execute_task`` with no synchronous result consumer
    (``loop``/``fan_out`` read ``result.response``; ``event`` bypasses
    ``execute_task`` entirely). Fail-safe → False; never raises.

    PULL-MODE GATE (#1084): async/pull dispatch introduces at-least-once
    re-delivery, which would re-emit an agent's outbound side effects (send an
    email twice, charge a payment twice) on a re-run. Effect-scoped idempotency
    (effect_guard, services/idempotency_service.py) makes those effects safe per
    resolved action identity, but turning pull-mode default-ON for any
    side-effect-bearing agent additionally REQUIRES (a) trusted runtime injection
    of ``execution_id`` and (b) fail-closed-when-absent — a BLOCKING prerequisite
    on Epic #1045/#1081, not satisfied here. See
    docs/memory/feature-flows/effect-idempotency.md.
    """
    try:
        from config import ASYNC_DISPATCH_ELIGIBLE_TRIGGERS, DISPATCH_ASYNC
        if not DISPATCH_ASYNC:
            return False
        return triggered_by in ASYNC_DISPATCH_ELIGIBLE_TRIGGERS
    except Exception:
        return False


def build_pull_queue_payload(
    *,
    agent_name: str,
    triggered_by: str,
    execution_id: Optional[str],
    message: str,
    model: Optional[str],
    allowed_tools: Optional[list],
    system_prompt: Optional[str],
    timeout_seconds: Optional[int],
    resume_session_id: Optional[str],
    subscription_id: Optional[str],
    source_user_id: Optional[int],
    source_user_email: Optional[str],
    source_agent_name: Optional[str],
    slot_already_held: bool,
    conversation_key: Optional[str] = None,
    persist_session: bool = False,
    schedule_context: Optional[dict] = None,
    attempt: Optional[int] = None,
    images: Optional[list] = None,
    collaboration_activity_id: Optional[str] = None,
    max_turns: Optional[int] = None,
    queue_on_capacity: bool = False,
) -> Optional[PersistentTaskPayload]:
    """The #2391 producer gate: the overflow payload that lets THIS producer put
    a row on the durable queue, or ``None`` to keep today's ``"reject"`` policy.

    ``queue_on_capacity`` (abilityai/trinity-enterprise#1108) is a caller's
    explicit opt-in to the durable backlog for ONE dispatch, pilot or not — the
    operator-queue wakes (`operator_resume_service`), whose rejected turn was a
    FAILED row under a completed idempotency key and so never retried. On a
    non-pilot the payload is only the overflow: admission still takes a free
    slot first, and only at capacity does `capacity_manager.acquire` hand the
    row to `BacklogService`, where the push drain runs it when a slot frees.
    The default keeps the pull predicate the sole widening, as #2391 pinned.

    Until #2391 this producer dispatched with ``overflow_policy="reject"``
    unconditionally, so the scheduler's traffic — all cron, plus webhooks and
    reminders — could never be claimed by a pull worker no matter how
    ``PULL_MODE_PILOT_AGENTS`` was set (#2048 made that legible; it did not fix
    it). Returning a payload here flips the policy to ``"queue_persistent"`` for
    this one dispatch, which is what ``capacity_manager.acquire``'s pull branch
    needs to hand the row to ``BacklogService`` instead of admitting it.

    **The capacity-pressure decision (#2391 AC #1).** The gate is
    ``pull_owns_dispatch`` — the SAME predicate that already decides pull
    ownership — and nothing else. So:

      * flag OFF for this agent (every agent, by default): ``None`` → the policy
        stays ``"reject"`` and a fire arriving at capacity still fails fast with
        "Agent at capacity", byte-for-byte as before. **Scheduled dispatch
        semantics do not change for any agent that is not a pull pilot.** The
        alternative — giving this producer an unconditional persistent queue —
        would have changed the fleet's dominant traffic class under capacity
        pressure whether or not pull was enabled, which is precisely the risk
        #2048 declined to take.
      * flag ON: the row is never offered a slot at all (``acquire``'s
        ``pull_exclusive`` branch skips the ZADD), so "at capacity" stops being a
        state that can reject it. Capacity becomes physical — the agent's worker
        pool — which is #1081 Phase 5, pilot-scoped. Backpressure moves from
        reject-at-dispatch to ``agent_ownership.max_backlog_depth``: a full
        backlog still raises ``CapacityFull``, just at a deeper threshold and
        with ``reason="persistent_full"``.

    **Interaction with #1083 fire-and-forget (AC #4).** Both mechanisms exist to
    let a turn outlive the request, and they must not stack. Pull wins by
    construction, not by precedence: a pull-queued row is never dispatched, so
    there is no HTTP call for the agent to ACK with 202 and ``async_result`` is
    never sent. ``dispatch_async_eligible`` is still evaluated in
    ``execute_task`` but its result is unreachable once this returns a payload.
    The two share the machinery that matters anyway — the eid-keyed slot lease,
    the lease reaper, and the ``claim_token``-gated CAS terminal write — so the
    recovery story is single, not layered.

    Two hard preconditions, both about not corrupting state we do not own:

      * ``execution_id`` must exist — ``BacklogService.enqueue`` transitions an
        EXISTING row RUNNING→QUEUED under a CAS; with no row there is nothing to
        transition.
      * ``slot_already_held`` must be False — the caller (a drain, or the /task
        router's pre-flight) owns a real slot and releases it in our ``finally``.
        Queueing under a held slot would leak it for the lease TTL.

    Never raises: ``pull_owns_dispatch`` already fails safe to push, and the
    request build is pure construction. The dangerous direction is queueing work
    that should have been pushed.
    """
    if slot_already_held or not execution_id:
        return None
    if not queue_on_capacity and not pull_owns_dispatch(agent_name, triggered_by):
        return None

    # Lazy: several unit suites stub `models` with a partial module, and a
    # top-level import of a name they omit would break importing this service
    # entirely (the `_resolve_agent_runtime` precedent above).
    from models import ParallelTaskRequest

    # `system_prompt` is deliberately the CALLER's raw override, NOT the
    # composed prompt: `pull_coordination_service._compose_pull_system_prompt`
    # rebuilds platform prompt + execution context around it at claim time
    # (#1629), so composing here would double the platform preamble.
    request = ParallelTaskRequest(
        message=message,
        model=model,
        allowed_tools=allowed_tools,
        system_prompt=system_prompt,
        timeout_seconds=timeout_seconds,
        async_mode=True,
        resume_session_id=resume_session_id,
        max_turns=max_turns,
    )
    return PersistentTaskPayload(
        request=request,
        effective_timeout=int(timeout_seconds or 900),
        user_id=source_user_id,
        user_email=source_user_email,
        subscription_id=subscription_id,
        x_source_agent=source_agent_name,
        triggered_by=triggered_by,
        # #3127: an agent-to-agent /chat turn's activity, closed by the sink.
        collaboration_activity_id=collaboration_activity_id,
        # #3114: what the push payload sends beside the request. The worker
        # needs persist_session and images to run the same turn; the claim
        # composes the prompt from schedule_context and attempt; the claim
        # guard serialises turns sharing conversation_key.
        conversation_key=conversation_key,
        persist_session=persist_session,
        schedule_context=schedule_context,
        attempt=attempt,
        images=images or None,
    )


# #3114: triggers whose caller holds a person (or a validation verdict) on the
# answer. On a pull pilot such a turn first waits for a worker to CLAIM it,
# bounded by one agent timeout, and is cancelled if none does in time.
_CLAIM_WAITING_TRIGGERS = INTERACTIVE_TRIGGERS | {"validation"}
# Row-read cadence while a sync turn waits for its claim. Module-level so tests
# can shorten it.
QUEUE_CLAIM_POLL_INTERVAL = 1.0


async def _wait_until_claimed(execution_id: str, budget: float) -> bool:
    """Poll the row while it is ``queued``. True once it left ``queued``
    (claimed, terminal, or gone); False when it is still queued at ``budget``."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget
    while True:
        row = db.get_execution(execution_id)
        if row is None or row.status != TaskExecutionStatus.QUEUED:
            return True
        remaining = deadline - loop.time()
        if remaining <= 0:
            return False
        await asyncio.sleep(min(QUEUE_CLAIM_POLL_INTERVAL, remaining))


async def dispatch_and_await_terminal(
    *,
    agent_name: str,
    message: str,
    triggered_by: str,
    wait_timeout: Optional[float] = None,
    claim_budget: Optional[float] = None,
    service: Optional["TaskExecutionService"] = None,
    caller_waiting: bool = False,
    **execute_kwargs,
) -> TaskExecutionResult:
    """``execute_task`` for a caller that genuinely needs the answer in-line.

    The sync edge adapter #1081 Phase 4 asks for, in its smallest useful form.
    On the push path this is exactly ``execute_task`` — the turn runs inside the
    await and the result is the result. Under pull the dispatch returns
    ``QUEUED`` the moment the row is on the durable queue and the turn runs later
    in the agent's worker, so this waits for that row's terminal
    (``sync_waiter.wait_for_sync_terminal``) and rebuilds the result from it.

    That is the whole reason a trigger like ``a2a`` was stranded: its caller
    consumes ``result.response`` to build a JSON-RPC artifact, and a queued
    dispatch gave it nothing. It does not need a receipt to poll — it needs to
    block correctly while the work happens somewhere else, which is a different
    thing and one the adapter already does.

    The pull sink signals the waiter when its CAS write wins (#3114), so a
    caller in the same process wakes at once; a caller on another uvicorn
    worker wakes on ``sync_waiter``'s DB poll within
    ``SYNC_WAITER_POLL_INTERVAL``.

    **Interactive and validation triggers wait in two phases (#3114).** Phase 1
    holds while the row is ``queued``, for at most ``claim_budget`` seconds
    (default one agent execution timeout; a room passes a shorter one). If no
    worker claimed it by then the row is stored FAILED and the caller gets
    FAILED/``CAPACITY``, which is what push answers for an agent with no free
    slot. A cancel that loses the race means a worker just claimed the row, so
    the wait carries on. Phase 2 is the terminal wait, timed from the claim.
    Other triggers keep the single terminal wait, unless the caller passes
    ``caller_waiting=True``: a blocked caller whose trigger is autonomous (an
    agent-to-agent ``/chat``, #3127) opts into the two phases explicitly.

    A wait that times out returns a FAILED result with ``TIMEOUT`` rather than
    raising — the execution keeps running and its real terminal still lands on
    the row, exactly as for a fan-out deadline (#2524).

    ``service`` is for a caller that holds its own ``TaskExecutionService``
    (``ValidationService`` takes one by injection); default is the singleton.
    """
    result = await (service or get_task_execution_service()).execute_task(
        agent_name=agent_name,
        message=message,
        triggered_by=triggered_by,
        **execute_kwargs,
    )
    if result.status != TaskExecutionStatus.QUEUED or not result.execution_id:
        return result

    from services.sync_waiter import wait_for_sync_terminal

    try:
        agent_timeout = float(db.get_execution_timeout(agent_name))
    except Exception:  # noqa: BLE001 — a config read must not break dispatch
        agent_timeout = 7200.0
    if wait_timeout is None:
        wait_timeout = agent_timeout + 120.0
    if claim_budget is None:
        claim_budget = agent_timeout

    logger.info(
        "[TaskExecService] %s dispatch for %s queued as %s; awaiting its terminal",
        triggered_by, agent_name, result.execution_id,
    )
    if caller_waiting or triggered_by in _CLAIM_WAITING_TRIGGERS:
        try:
            claimed = await _wait_until_claimed(result.execution_id, claim_budget)
        except asyncio.CancelledError:
            # The caller went away: a turn still queued must not run later for
            # nobody (a paid turn would run unsettled).
            if db.cancel_queued_execution(result.execution_id, reason="caller went away"):
                _close_unclaimed_turn(agent_name, result.execution_id,
                                      TaskExecutionStatus.CANCELLED, "caller went away")
            raise
        if not claimed:
            error = (
                f"Agent at capacity (queued turn not claimed in {int(claim_budget)}s)"
            )
            # #3114: stored FAILED, so it reads as a capacity failure; only a
            # caller going away (above) leaves a CANCELLED row.
            if db.cancel_queued_execution(
                result.execution_id, reason=error, status=TaskExecutionStatus.FAILED
            ):
                logger.info(
                    "[TaskExecService] %s: queued %s turn %s not claimed in %ss; failed",
                    agent_name, triggered_by, result.execution_id, int(claim_budget),
                )
                _close_unclaimed_turn(agent_name, result.execution_id,
                                      TaskExecutionStatus.FAILED, error)
                return TaskExecutionResult(
                    execution_id=result.execution_id,
                    status=TaskExecutionStatus.FAILED,
                    response="",
                    error=error,
                    error_code=TaskExecutionErrorCode.CAPACITY,
                )
            # Lost the cancel: a worker claimed it just now. Phase 2.
        # A short turn can finish inside one claim poll, before the waiter
        # registers, and the sink's wake-up is then lost. Read the row first.
        from services.sync_waiter import TERMINAL_TASK_STATUSES

        done = result_from_execution_row(result.execution_id)
        if done is not None and done.status in TERMINAL_TASK_STATUSES:
            return done
    try:
        await wait_for_sync_terminal(result.execution_id, wait_timeout)
    except asyncio.TimeoutError:
        return TaskExecutionResult(
            execution_id=result.execution_id,
            status=TaskExecutionStatus.FAILED,
            response="",
            error=(
                f"Execution timed out after {int(wait_timeout)}s waiting for "
                f"the queued execution"
            ),
            error_code=TaskExecutionErrorCode.TIMEOUT,
        )
    return result_from_execution_row(result.execution_id) or result


async def start_dispatch_activity(
    *,
    agent_name: str,
    message: str,
    execution_id: Optional[str],
    triggered_by: str,
    source_agent_name: Optional[str],
    source_user_id: Optional[int],
    parent_activity_id: Optional[str],
    extra_activity_details: Optional[dict],
) -> Optional[str]:
    """Open the CHAT_START dispatch activity. Shared by push dispatch
    (``execute_task`` step 3) and the pull claim (#3932), so the two paths
    write the same timeline bar.

    Best-effort — a tracking failure logs and returns ``None`` (the
    turn proceeds without a paired activity, as before).
    """
    activity_id: Optional[str] = None
    activity_details = {
        "message_preview": message[:100] if message else "",
        "source_agent": source_agent_name,
        "execution_id": execution_id,
        "triggered_by": triggered_by,
    }
    if extra_activity_details:
        activity_details.update(extra_activity_details)
    try:
        activity_id = await activity_service.track_activity(
            agent_name=agent_name,
            activity_type=ActivityType.CHAT_START,
            user_id=source_user_id,
            triggered_by=triggered_by,
            parent_activity_id=parent_activity_id,
            related_execution_id=execution_id,
            details=activity_details,
        )
    except Exception as e:
        logger.warning(f"[TaskExecService] Failed to track activity start: {e}")
    return activity_id


def _close_unclaimed_turn(agent_name: str, execution_id: str, status, error: str) -> None:
    """#3114: a claim-wait CAS winner (unclaimed FAILED, caller-away CANCELLED)
    closes its dispatch activity and emits the terminal event, as every other
    terminal writer does. Also the a2a queued-cancel close (#3651). Fire-and-
    forget; every caller runs inside a request or task, so a loop is running."""
    activity_service.spawn_close_execution_activity(execution_id, status, error=error)
    event_dispatch_service.spawn_task_terminal_event(
        agent_name, execution_id, terminal_status=status, summary_or_error=error,
    )


# Values `mark_execution_dispatched` writes into `claude_session_id` before a
# real session id exists. Never a resumable session.
_DISPATCH_SESSION_SENTINELS = frozenset({"dispatched", "dispatched_async"})
_ERROR_CODE_VALUES = {code.value: code for code in TaskExecutionErrorCode}


def _split_error_code(
    error: Optional[str],
) -> Tuple[Optional[TaskExecutionErrorCode], Optional[str]]:
    """``(code, text)`` from an error the pull sink stored as ``[code] text``
    (``apply_task_result``). The prefix is removed only when it names a
    ``TaskExecutionErrorCode``; channel adapters post ``text`` to people."""
    if not error or not error.startswith("["):
        return None, error
    head, sep, rest = error[1:].partition("]")
    code = _ERROR_CODE_VALUES.get(head.strip().lower()) if sep else None
    return (code, rest.strip()) if code else (None, error)


def result_from_execution_row(execution_id: str) -> Optional[TaskExecutionResult]:
    """Rebuild a ``TaskExecutionResult`` from a terminal execution row.

    The row is the authority once a turn has run somewhere other than inside the
    caller's await — under pull that is every turn. Returns None when the row is
    gone, so the caller can fall back to whatever it already had.

    #3114: shaped like the push result its interactive callers already read.
    ``response`` is set on success and cancel (#679 returns a cancelled turn's
    partial reply), ``error_code`` comes back out of the ``[code]`` prefix the
    pull sink writes and the prefix is removed from ``error``,
    compact events ride ``raw_response["metadata"]``, and the dispatch
    sentinels never pass for a session id.
    """
    execution = db.get_execution(execution_id)
    if execution is None:
        return None
    status = getattr(execution, "status", None)
    status = status.value if hasattr(status, "value") else str(status)
    error = getattr(execution, "error", None)
    session_id = getattr(execution, "claude_session_id", None)
    if session_id in _DISPATCH_SESSION_SENTINELS:
        session_id = None
    raw_response: dict = {}
    compact = getattr(execution, "compact_metadata", None)
    if compact:
        try:
            raw_response = {"metadata": {"compact_events": json.loads(compact)}}
        except (TypeError, ValueError):
            raw_response = {}
    keeps_response = status in (
        TaskExecutionStatus.SUCCESS.value, TaskExecutionStatus.CANCELLED.value
    )
    error_code, error = _split_error_code(error)
    # #3487: a pulled turn that walked the subscription pool carries the same
    # summary a pushed one returns (`subscription_switch`, #3470 shape).
    subscription_switch = None
    try:
        walk_state = json.loads(getattr(execution, "backlog_metadata", None) or "{}").get(
            "subscription_walk"
        )
        if isinstance(walk_state, dict) and isinstance(walk_state.get("summary"), dict):
            subscription_switch = walk_state["summary"]
    except (TypeError, ValueError, AttributeError):
        subscription_switch = None
    return TaskExecutionResult(
        execution_id=execution_id,
        status=status,
        subscription_switch=subscription_switch,
        response=(getattr(execution, "response", None) or "") if keeps_response else "",
        cost=getattr(execution, "cost", None),
        context_used=getattr(execution, "context_used", None),
        context_max=getattr(execution, "context_max", None),
        session_id=session_id,
        execution_log=getattr(execution, "execution_log", None),
        raw_response=raw_response,
        error=error,
        error_code=error_code,
        script_run=isinstance(getattr(execution, "script_run", None), str),  # #1512
    )


# Strong references to fire-and-forget breaker tasks. asyncio's event loop holds
# only a WEAK reference to a bare ``create_task`` result, so an un-referenced task
# can be garbage-collected mid-flight (the backlog drain would silently vanish).
# Holding the task here until it completes closes that window; the done-callback
# discards it so the set never grows unbounded.
_background_breaker_tasks: "set[asyncio.Task[Any]]" = set()


def _spawn_bg(coro: Coroutine[Any, Any, None]) -> None:
    """Schedule a fire-and-forget breaker task with a strong reference held until
    it finishes — prevents the asyncio weak-ref GC footgun (#526)."""
    task = asyncio.create_task(coro)
    _background_breaker_tasks.add(task)
    task.add_done_callback(_background_breaker_tasks.discard)


async def _audit_circuit_transition(agent_name: str, transition: str) -> None:
    """Audit a dispatch-breaker state transition (open / closed). Best-effort."""
    try:
        await platform_audit_service.log(
            event_type=AuditEventType.EXECUTION,
            event_action=f"circuit_breaker_{transition}",
            source="system",
            target_type="agent",
            target_id=agent_name,
            details={"breaker": "dispatch", "transition": transition},
        )
    except Exception as e:
        logger.warning(
            "[DispatchBreaker] audit %s for %s failed: %s", transition, agent_name, e
        )


async def _fail_backlog_and_audit(agent_name: str) -> None:
    """Drain-on-trip (#526 D3): on the breaker →open transition, fail the doomed
    persistent backlog, clear the in-memory overflow, and audit the transition.

    Best-effort and never raises — backgrounded by the caller via ``_spawn_bg``
    (a strong reference is held so the task can't be GC'd mid-flight). If this
    task is still lost or ``fail_queued_for_agent`` throws, the breaker-aware
    sweep in ``CapacityManager.run_maintenance`` (60s loop) re-fails the queued
    backlog for any agent whose dispatch breaker is still open — so the worst
    case is a ~60s delay, not the 24h generic ``expire_stale`` window.
    """
    try:
        failed = db.fail_queued_for_agent(
            agent_name, reason="circuit_open: dispatch breaker open"
        )
        if failed:
            logger.warning(
                "[DispatchBreaker] failed %d queued backlog row(s) for %s on circuit open",
                failed,
                agent_name,
            )
    except Exception as e:
        logger.error(
            "[DispatchBreaker] fail_queued_for_agent(%s) failed: %s", agent_name, e
        )
    try:
        await get_capacity_manager().clear_in_memory_queue(agent_name)
    except Exception as e:
        logger.warning(
            "[DispatchBreaker] clear_in_memory_queue(%s) failed: %s", agent_name, e
        )
    await _audit_circuit_transition(agent_name, "open")


async def _record_dispatch_terminal(
    agent_name: str, breaker_enabled: bool, error_code: Optional["TaskExecutionErrorCode"]
) -> None:
    """Record a dispatch-breaker outcome at an execution terminal (#526 D10).

    ``error_code``: ``None`` at a SUCCESS terminal; ``TaskExecutionErrorCode.AUTH``
    at the auth-failure terminal. Callers MUST NOT pass a non-AUTH failure's
    ``None`` here (it would read as a success and reset the counter — see
    ``DispatchBreaker.record_outcome``); the AUTH terminal gates on
    ``error_code == AUTH`` before calling.

    On the →open transition the backlog drain + audit are backgrounded so a slow
    Redis/DB write never blocks the response. Best-effort; never raises.
    """
    if not breaker_enabled:
        return
    try:
        t = DispatchBreaker(agent_name).record_outcome(error_code)
    except Exception as e:  # pragma: no cover - fail-open is internal to the breaker
        logger.warning("[DispatchBreaker] record_outcome(%s) failed: %s", agent_name, e)
        return
    if t.opened:
        _spawn_bg(_fail_backlog_and_audit(agent_name))
    elif t.closed:
        _spawn_bg(_audit_circuit_transition(agent_name, "closed"))


async def _maybe_discard_exhausted_ephemeral(agent_name: str) -> None:
    """trinity-enterprise#69: budget hook — runs as a BACKGROUND task after a
    CAS-won terminal (spawned via ``_spawn_bg`` so the finalize path pays
    nothing and an exception here can never leak a slot lease).

    Counts ALL budget-consuming terminals (success/failed/cancelled) and
    triggers the hard discard once the ghost's ``ephemeral_max_executions`` is
    reached. ``/chat`` finalizes its terminals outside ``apply_result`` — that
    surface's exhaustion is admission-gated immediately (CapacityManager) and
    discard lags to the GC sweep (≤5 min), by design. Fail-open everywhere.
    """
    try:
        info = db.get_agent_ephemeral_info(agent_name)
        if not isinstance(info, dict) or not info.get("is_ephemeral"):
            return
        max_exec = info.get("ephemeral_max_executions")
        if not max_exec:
            return
        usage = db.count_ephemeral_budget_usage(agent_name)
        if usage["terminal"] < max_exec:
            return
        # Lazy import: services.agent_service.ephemeral imports capacity/db
        # machinery — a module-level import here would be circular.
        from services.agent_service.ephemeral import discard_ephemeral_agent

        logger.info(
            f"[TaskExecService] Ephemeral budget reached for {agent_name} "
            f"({usage['terminal']}/{max_exec}) — discarding"
        )
        await discard_ephemeral_agent(agent_name, reason="budget_exhausted")
    except Exception as e:  # fail-open: budget enforcement backstopped by GC
        logger.warning(
            f"[TaskExecService] ephemeral budget hook failed for {agent_name}: {e}"
        )


async def _write_terminal_and_gate(
    execution_id: Optional[str],
    activity_id: Optional[str],
    *,
    status: str,
    error: Optional[str] = None,
    cost: Optional[float] = None,
    context_used: Optional[int] = None,
    context_max: Optional[int] = None,
    retry_count: Optional[int] = None,
    agent_name: Optional[str] = None,
) -> bool:
    """Write a non-success terminal through the CAS and gate the activity
    completion on winning it (#671/H4).

    ``db.update_execution_status`` is an atomic compare-and-set: a non-success
    terminal write loses to any already-terminal row (SUCCESS/FAILED/CANCELLED/
    SKIPPED). The activity is completed ONLY when this writer won — a writer
    that lost (e.g. to a user cancel) must not also complete the activity,
    mirroring the SUCCESS-path reconcile. Returns the CAS winner so the caller
    can gate any further side effects (e.g. the dispatch breaker).

    When ``execution_id`` is falsy there is no row to contend for, so the write
    is skipped and the activity completion still runs (``won=True``), preserving
    the prior no-record behaviour. Replaces the old check-then-act guard
    (``get_execution() → status != CANCELLED``), which both raced and only
    blocked CANCELLED — the CAS additionally blocks an already-SUCCESS/FAILED
    row and closes the TOCTOU window.

    #1804: BOTH CAS outcomes now close the activity, mirroring the SUCCESS
    applier's reconcile (``apply_result``, this file). Previously only the won
    branch closed it, so a writer that lost — to a cancel, or to a recovery path
    — left the row ``started`` for the 120-minute backstop to close with a
    fabricated duration. The activity state comes from the terminal that
    actually stands (this writer's on a win, the persisted row's on a loss), so
    the activity can never disagree with the row.
    """
    # ent#279: scrub the error BEFORE the terminal write and its downstream
    # activity/event/channel-report fan-out. The 4 call sites pass mostly-static
    # strings today (timeout/capacity/breaker/shutdown), but an unexpected
    # `str(e)` can carry foreign text -- scrub for defense-in-depth and so a
    # future agent-text caller of this helper is covered.
    _staged = get_staged_values()
    if _staged:
        error = scrub_text(_staged, error)
    won = True
    if execution_id:
        won = db.update_execution_status(
            execution_id=execution_id,
            status=status,
            result=ExecutionResult(
                error=error,
                cost=cost,
                context_used=context_used,
                context_max=context_max,
                retry_count=retry_count,
            ),
        )
    if won:
        # #1804: the CAS winner owns the close. ``activity_status`` was dropped
        # from the signature — the state is derived from ``status`` via the
        # shared #1332 mapping, so the two can no longer drift apart.
        await activity_service.close_execution_activity(
            execution_id,
            status,
            error=error,
            activity_id=activity_id,
        )
    elif execution_id:
        # #1804: lost the CAS — the row holds someone else's terminal (a user
        # cancel, or a watchdog/lease-reaper recovery). Close the activity in
        # THAT state, exactly as the SUCCESS applier does at its own lost-CAS
        # branch. Doing nothing here is the #1804 bug: the terminal is written
        # and the activity orphans.
        reconciled = db.get_execution(execution_id)
        reconciled_status = (
            reconciled.status if reconciled else TaskExecutionStatus.FAILED
        )
        # `.value` for the label: a bare `str, Enum` f-strings to
        # "TaskExecutionStatus.FAILED" on 3.11+, not "failed" (the #1578 footgun
        # architecture.md records). The DB path yields a plain string; only the
        # `reconciled is None` fallback is an enum member — hence getattr.
        reconciled_label = getattr(reconciled_status, "value", reconciled_status)
        await activity_service.close_execution_activity(
            execution_id,
            reconciled_status,
            # No error on an authoritative SUCCESS close: the execution actually
            # succeeded, and a non-NULL `error` on a `completed` activity reads
            # as a problem in every activity-derived view. Same rule as
            # chat_execution_service._close_dispatch_activity_cancelled.
            error=(
                None
                if reconciled_status == TaskExecutionStatus.SUCCESS
                else f"superseded by {reconciled_label}"
            ),
            activity_id=activity_id,
        )
    # #1578: the timeout / budget-exhausted / unexpected-exception (+ inline
    # circuit-open/capacity/ephemeral) failure terminals that never reach
    # apply_result also emit agent.task.failed — the exact "long task wedged,
    # orchestrator never woken" case the feature exists for. CAS-won only;
    # fire-and-forget + fail-open. `agent_name` threaded from the execute_task
    # callers (all have it in scope).
    if won and agent_name:
        event_dispatch_service.spawn_task_terminal_event(
            agent_name,
            execution_id,
            terminal_status=status,
            summary_or_error=error,
            cost=cost,
        )
        # ent#224: tell the originating Slack channel/thread the job ended.
        # Failure terminals report too — a silent failure is the bug this closes.
        # No-ops unless the execution INHERITED channel context (never for an
        # inline channel turn, which the adapter already answered).
        channel_completion_report.spawn_completion_report(
            execution_id=execution_id,
            agent_name=agent_name,
            status=str(getattr(status, "value", status)),
            summary_or_error=error,
        )
    return won


# ---------------------------------------------------------------------------
# Circuit-breaker fast-fail messaging (#1557)
# ---------------------------------------------------------------------------

def _circuit_breaker_error(transport_open: bool, dispatch_open: bool) -> str:
    """Honest fast-fail reason for an open circuit, by which breaker fired.

    The two breakers mean different things and an operator acts differently on
    each: the *transport* breaker (``CircuitState``, #631) opens on TCP
    connect failures — the agent is unreachable; the *dispatch* breaker
    (``DispatchBreaker``, #526) opens on repeated AUTH/503 — the agent answers
    but its subscription/credentials are failing. The old blanket
    "agent is unhealthy" text lied for the (common) transport case and, before
    #1557, also fired for a merely *paused* agent. Every branch keeps the
    substring ``circuit breaker open`` (asserted by
    ``tests/integration/test_1560_breaker_lifecycle.py``).
    """
    if transport_open and dispatch_open:
        return "Agent unreachable and auth-failing — transport and dispatch circuit breaker open"
    if dispatch_open:
        return "Agent auth failing — dispatch circuit breaker open (repeated 503/AUTH from the agent)"
    return "Agent unreachable — transport circuit breaker open (no TCP response from the agent)"


# ---------------------------------------------------------------------------
# Service
# ---------------------------------------------------------------------------


SHUTDOWN_CANCEL_ERROR = "Execution cancelled (backend shutdown)"


async def settle_cancelled_dispatch(
    execution_id: Optional[str], *, activity_id: Optional[str] = None,
) -> str:
    """Decide what a cancelled dispatch writes to its execution row (#4408).

    A dispatch coroutine is cancelled when the backend shuts down (and when a
    waiting caller goes away). Cancelling it does not stop the agent: the turn
    keeps running in the agent container and can finish successfully.

    - **The turn was handed to the agent** (`claude_session_id` carries the
      dispatch marker `mark_execution_dispatched` writes just before the agent
      call): nothing is written. The row stays `running` and whoever observes
      the real outcome settles it: the result callback or the lease reaper for
      an async dispatch, and for a sync one the startup recovery and the
      watchdog, which ask the agent and claim a terminal it retained (#2944).
      Each of those closes the dispatch activity when it wins the row (#1804).
      Writing FAILED here recorded a failure for work that then completed, and
      a schedule with retries ran the same turn a second time beside it.
    - **The turn never reached the agent**: FAILED is written now, and the
      activity closed if the write won, so no sweep closes the row later with a
      fabricated duration (#767, #1804).

    Returns ``"left_running"``, ``"failed"``, ``"already_terminal"``,
    ``"not_found"`` or ``"error"``. Never raises: it runs inside a cancellation
    handler that must go on to re-raise.
    """
    if not execution_id:
        return "not_found"
    try:
        existing = db.get_execution(execution_id)
        if not existing:
            return "not_found"
        if existing.status in (
            TaskExecutionStatus.SUCCESS,
            TaskExecutionStatus.FAILED,
            TaskExecutionStatus.CANCELLED,
        ):
            return "already_terminal"
        marker = getattr(existing, "claude_session_id", None)
        if isinstance(marker, str) and marker:
            logger.info(
                "[TaskExecService] Dispatch of %s cancelled after the turn reached "
                "the agent; leaving the row %s for the result path to settle",
                execution_id, existing.status,
            )
            return "left_running"
        won = db.update_execution_status(
            execution_id=execution_id,
            status=TaskExecutionStatus.FAILED,
            result=ExecutionResult(error=SHUTDOWN_CANCEL_ERROR),
        )
        if won:
            await activity_service.close_execution_activity(
                execution_id,
                TaskExecutionStatus.FAILED,
                error=SHUTDOWN_CANCEL_ERROR,
                activity_id=activity_id,
            )
        return "failed"
    except Exception as e:  # noqa: BLE001 — must not mask the cancellation
        logger.error(
            "[TaskExecService] Could not settle cancelled dispatch %s: %s",
            execution_id, e,
        )
        return "error"


@dataclass
class _AttemptState:
    """Mutable call-attempt bookkeeping for one execute_task turn (#2314).

    Shared between `_call_agent_with_retries` and the exception handlers:
    the handlers read what the retries wrote — retry counts, the rolled-up
    failed-attempt cost (#678 R2), the one-shot SUB-003 switch flag (#792,
    deliberately NOT retry_count so the two retry reasons never suppress
    each other), and the retry-reset ``start_time`` the timeout handler's
    elapsed derives from. Hoisting these onto an object created before the
    ``try`` also removes the historical NameError hazard the old in-line
    hoisting comment guarded against.
    """

    start_time: datetime
    # #2789: the TURN's clock, never reset. `start_time` is re-stamped before
    # each inline retry so `_handle_timeout` measures the attempt it is
    # classifying; that makes it the wrong clock for a BUDGET. On the #678→#792
    # interplay (502 → reader-race retry → 429 → switch) `start_time` had just
    # been reset by the reader-race retry, so a SUB-003 budget derived from it
    # measured only that retry and re-granted nearly the whole turn a third
    # time — 6610s of slot time on a 3600s cap (merge-train review of #2817).
    turn_started_at: Optional[datetime] = None
    retry_count: int = 0
    previous_attempt_cost: float = 0.0
    subscription_switch_attempted: bool = False
    execution_time_ms: int = 0
    # #3470: the turn's SUB-003 walk (`subscription_auto_switch.SubscriptionWalk`)
    # — which credentials this turn has run on, the override the current
    # attempt carries, and the committed switch. None until the first dispatch.
    subscription_walk: Optional[object] = None
    # #2638: the switch that actually happened during this turn — pre-dispatch
    # or post-failure — carried onto `TaskExecutionResult` so a caller can say
    # "moved to <sub>, try again" instead of "not retryable". None = none.
    subscription_switch: Optional[dict] = None
    # #2789: the agent-side budget actually in force for the LATEST attempt.
    # `state.start_time` is reset before an inline retry, so `_handle_timeout`
    # measures the retry's own elapsed time — it must judge that against the
    # retry's own limit, not the turn's original `timeout_seconds`. Left None
    # on the first attempt, where the two are the same thing by construction.
    applied_timeout_seconds: Optional[int] = None

    def __post_init__(self) -> None:
        # At construction the two clocks are the same instant; only the retries
        # move `start_time`. Deriving here means a construction that names only
        # `start_time` cannot silently anchor the turn budget on a reset clock.
        if self.turn_started_at is None:
            self.turn_started_at = self.start_time


def _with_switch(
    result: TaskExecutionResult, state: "_AttemptState"
) -> TaskExecutionResult:
    """Carry the turn's SUB-003 switch (if any) onto its result (#2638).

    Applied at `execute_task`'s return sites rather than inside each terminal
    builder, because the builders are also called from the #1083 callback path
    where there is no attempt state — one place that knows both, instead of a
    parameter threaded through five constructors that would be `None` on half
    of them.
    """
    if state.subscription_switch:
        result.subscription_switch = state.subscription_switch
    return result

# #2106: a transport timeout raised long before the configured limit is an
# upstream cutoff (connection reset / read stall / pool starvation), not a
# schedule timeout. A 30s attribution grace mirrors the issue's evidence:
# every genuine timeout sat within 30s of the configured value.
_TIMEOUT_ATTRIBUTION_GRACE_S = 30


# The phrases the execution error's status readers match. The sync /task
# mapper (`chat_execution_service._map_task_failure`) and the public and
# inline-auth chats answer 429 on "at capacity" and 504 on "timed out", case
# and all; the client portal does the same after lowercasing. The scheduler
# lowercases and doubles its retry delay on "429", "rate limit" or "too many
# requests". The chat panel's banner and the public chat's refusal check read
# the error too, but on words this path does not pass on ("usage limit", the
# refusal sentences), so they do not fire on it (#4360).
_READER_PHRASES = ("timed out", "at capacity", "429", "rate limit", "too many requests")

# "429" only as a number of its own: not the digits inside 14290, 1.429 or 429s,
# which would read as a rate limit to the scheduler and to anyone reading the
# error (#4352).
_HTTP_429 = re.compile(r"(?<![\w.])429(?!\w|\.\d)")


def _phrase_as_said(phrase: str, text: str) -> str | None:
    """``phrase`` in a fixed spelling when ``text`` holds it, else None.

    The lowercase spelling when the text holds it, so a reader that matches
    case and all still matches. Otherwise the title-case spelling when the
    lowercased text holds it, so a reader that lowercases first still matches
    and one that does not still misses, as each did on the text. Neither
    spelling comes from the text, so its own letters never reach the error
    (#4284, #4352).
    """
    if phrase == "429":
        return phrase if _HTTP_429.search(text) else None
    if phrase in text:
        return phrase
    if phrase in text.lower():
        return phrase.title()
    return None


def _exception_words(exc: BaseException) -> str:
    """The class of ``exc``, plus each reader phrase its text holds.

    The text itself stays in the log (abilityai/trinity#4284): this message is
    the execution's error, which the sync routes answer at 5xx. A reader phrase
    survives in a fixed spelling, so each status reader in `_READER_PHRASES`
    answers the status it gave the exception's own text ("429" aside, which
    counts only as a number of its own).
    """
    text = str(exc)
    said = [w for w in (_phrase_as_said(p, text) for p in _READER_PHRASES) if w]
    return type(exc).__name__ + (f": {', '.join(said)}" if said else "")


def _classify_timeout_failure(
    elapsed_s: int,
    timeout_seconds: Optional[int],
    *,
    exc: Optional[BaseException] = None,
) -> tuple[str, Optional[TaskExecutionErrorCode]]:
    """#2106: label a failed run as a timeout only when it actually
    approached the configured limit.

    Returns ``(error_msg, error_code)``. A genuine timeout keeps the
    historical message shape ("Task execution timed out after N seconds")
    and the ``TIMEOUT`` code so existing consumers keep matching; anything
    else is recorded as a network/upstream failure with the run's real
    duration and the limit kept as context, so operators are not misled
    into raising a limit that was never reached.
    """
    if (
        timeout_seconds is not None
        and elapsed_s >= timeout_seconds - _TIMEOUT_ATTRIBUTION_GRACE_S
    ):
        return (
            f"Task execution timed out after {timeout_seconds} seconds",
            TaskExecutionErrorCode.TIMEOUT,
        )
    limit_desc = (
        f"{timeout_seconds} seconds" if timeout_seconds is not None else "unset"
    )
    detail = f" ({_exception_words(exc)})" if exc is not None else ""
    return (
        f"Task execution aborted after {elapsed_s}s of {limit_desc} allowed{detail}",
        TaskExecutionErrorCode.NETWORK,
    )


def _turn_elapsed_seconds(state: "_AttemptState") -> float:
    """Wall-clock spent by the WHOLE turn so far — every attempt and every
    settle delay — from the clock that is never reset."""
    return max(0.0, (datetime.utcnow() - state.turn_started_at).total_seconds())


def _log_retry_budget(
    agent_name: str,
    reason: str,
    applied_timeout: int,
    original_timeout: Optional[int],
    *,
    ceiling: Optional[float] = None,
    elapsed_s: float = 0.0,
) -> None:
    """#2789: state an inline retry's budget where it is decided.

    The #2789 report had to infer a self-inflicted 300s cap from the phrase
    "aborted after 300s of 3600 seconds allowed" — the applied budget appeared
    in no log line at all. Two causes, two sentences, because they call for
    different reactions:

    * the #678 reader-race retry is CLAMPED by a deliberate ceiling — WARNING,
      so a timeout at that point is read as the ceiling, not as an upstream
      cutoff or the configured limit;
    * the SUB-003 re-run is shorter only by what the first attempt already
      SPENT — INFO with the breakdown, since that is arithmetic, not a clamp
      (the first version of this helper called a 30s first attempt a "clamp"
      on every seat switch). It escalates to WARNING only when what is left is
      under the reader-race ceiling: a re-run with under five minutes is the
      one an operator would want to know about, because it is likely hopeless
      and is still billed.

    Silent when nothing was taken away, so a healthy turn adds no noise.
    """
    if original_timeout is None or applied_timeout >= int(original_timeout):
        return
    # Keyed on the CAUSE the caller names, never inferred from `elapsed_s`: a
    # zero elapsed on a spend-bounded retry is not a ceiling, and the first
    # version of this branch would have called it one.
    if ceiling is not None and applied_timeout <= ceiling:
        logger.warning(
            f"[TaskExecService] {agent_name}: {reason} retry budget clamped to "
            f"{applied_timeout}s of the turn's {int(original_timeout)}s by the "
            f"{int(ceiling)}s ceiling — a timeout at that point is this ceiling, "
            f"not the configured limit"
        )
        return
    line = (
        f"[TaskExecService] {agent_name}: {reason} retry budget {applied_timeout}s — "
        f"the turn's {int(original_timeout)}s less the {int(elapsed_s)}s already spent "
        f"(every earlier attempt and settle delay)"
    )
    if applied_timeout < _AUTO_RETRY_MAX_TIMEOUT_S:
        logger.warning(line + " (under the reader-race ceiling; a re-run this short is likely hopeless and is still billed)")
    else:
        logger.info(line)


# trinity-enterprise#751: the attribution a producer may leave off its call but
# wrote on the row it pre-created. `/api/internal/execute-task` sends neither the
# schedule id nor the person who pressed Run now — both live on the row. The
# account a door matched is read the same way (abilityai/trinity-enterprise#1625),
# so a request held on a row created in advance replays as that account.
_ROW_ATTRIBUTION = ("source_user_id", "source_user_email", "source_agent_name",
                    "source_mcp_key_id", "source_mcp_key_name", "schedule_id",
                    "continues_execution_id", "source_matched_user_id")


def _with_row_attribution(fields: dict, execution_id: Optional[str]) -> dict:
    """`fields` with each missing attribution filled from the pre-created row
    (platform-written). Read only when a gate applies; an unreadable row leaves
    `fields` as the caller passed them."""
    merged = dict(fields, schedule_id=None)
    if not execution_id:
        return merged
    try:
        row = db.get_execution(execution_id)
    except Exception:  # noqa: BLE001 — attribution only; the gate still runs
        logger.warning("[SkillGate] could not read row %s for attribution", execution_id)
        return merged
    for key in _ROW_ATTRIBUTION:
        if merged.get(key) is None:
            merged[key] = getattr(row, key, None) if row is not None else None
    return merged


class TaskExecutionService:
    """
    Stateless service encapsulating the full task-execution lifecycle.

    All callers (authenticated /task, public chat, scheduler) delegate here
    so that execution tracking, slot management, activity tracking, and
    credential sanitisation are applied consistently.
    """

    async def execute_task(
        self,
        agent_name: str,
        message: str,
        triggered_by: str,                      # "manual"|"public"|"schedule"|"agent"|"mcp"|"fan_out"
        source_user_id: Optional[int] = None,
        source_user_email: Optional[str] = None,
        source_agent_name: Optional[str] = None,
        source_mcp_key_id: Optional[str] = None,
        source_mcp_key_name: Optional[str] = None,
        model: Optional[str] = None,
        timeout_seconds: Optional[int] = None,
        resume_session_id: Optional[str] = None,
        persist_session: bool = False,
        allowed_tools: Optional[list] = None,
        system_prompt: Optional[str] = None,
        execution_id: Optional[str] = None,
        fan_out_id: Optional[str] = None,
        loop_id: Optional[str] = None,
        subscription_id: Optional[str] = None,
        parent_activity_id: Optional[str] = None,
        extra_activity_details: Optional[dict] = None,
        slot_already_held: bool = False,
        schedule_context: Optional[dict] = None,
        attempt: Optional[int] = None,
        images: Optional[list] = None,
        dispatch_gate_checked: bool = False,
        source_channel: Optional[str] = None,
        source_channel_chat_id: Optional[str] = None,
        source_channel_thread: Optional[str] = None,
        # ent#457 review: WHICH client the channel context belongs to. Portal
        # turns pass this through `run_resumable_turn(**execute_kwargs)`, which
        # splats straight into this signature — an unaccepted keyword here is a
        # TypeError on every Workspace turn, not a silently-dropped column.
        source_channel_client: Optional[str] = None,
        # trinity#3653: the agent whose channel binding owns the context, for a
        # row that is not that agent's direct turn (a gated request's wake-up).
        source_channel_agent: Optional[str] = None,
        # ent#555 — which canvas the user had open when they sent this turn.
        open_canvas_id: Optional[str] = None,
        # #3114: the conversation this turn continues, e.g. "session:<key>".
        # Only a pull pilot's queue reads it: the claim never runs two queued
        # turns with the same key at once. Ignored on the push path.
        conversation_key: Optional[str] = None,
        # #2973: inter-agent chain depth (#2806) the caller already admitted;
        # stamped on the row created here. Ignored when `execution_id` is given.
        chain_depth: Optional[int] = None,
        # trinity-enterprise#751: the requester's OWN words, when `message` is a
        # composed prompt (history, sender context, a template). The skill gate
        # scans this, never the composition. None ⇒ `message` is the requester's.
        request_text: Optional[str] = None,
        # trinity-enterprise#751: True only when an admission seam already ran the
        # skill gate for this request (`/chat`, `/task` and what they reach).
        gate_checked: bool = False,
        # trinity#3274: what an approved run sends when the producer scans more
        # than the message (fan-out: the subtask's message and the batch's
        # system prompt, apart) — `skill_gate_service.frozen_replay`.
        gate_replay: Optional[dict] = None,
        # trinity-enterprise#751: the person the producer's entry AUTHENTICATED
        # (the Workspace's `PortalPrincipal`). The only way the backstop lets an
        # approver run their own gated request; None ⇒ the requester is derived
        # from the row's fields and never self-approves.
        gate_requester: Optional["skill_gate_service.Requester"] = None,
        # #3127: the agent-to-agent /chat collaboration activity. Only a pull
        # pilot's queue reads it (the pull sink closes it); ignored on push.
        collaboration_activity_id: Optional[str] = None,
        # #2328: the caller's per-task turn cap (`POST /task` `max_turns`). Sent
        # to the agent, which applies it to `--max-turns`; None ⇒ the agent's
        # own guardrail. Queued for a pull pilot, frozen by the skill gate.
        max_turns: Optional[int] = None,
        # #1512: the form the caller built `message` for ("script" | "model").
        # None ⇒ today's behaviour. Given and the other form resolves, the row
        # ends `script_form_mismatch` before the script or the model turn.
        expected_form: Optional[str] = None,
        # abilityai/trinity-enterprise#1108: this producer's explicit opt-in to
        # the durable backlog at capacity (`overflow_policy="queue_persistent"`),
        # whether or not the agent is a pull pilot. Off, the #2391 pilot gate
        # alone decides. See `build_pull_queue_payload`.
        queue_on_capacity: bool = False,
        # trinity-enterprise#1225: the turn this run continues, recorded by a
        # platform producer through `turn_tier_service.continuation_origin`.
        # A continuation trigger is rated as that turn. Ignored when
        # `execution_id` is given (the producer wrote the row).
        continues_execution_id: Optional[str] = None,
        # abilityai/trinity-enterprise#1625: the account a door (a channel direct
        # message, a public-link session, a keyless MCP caller) matched its
        # verified address to, through `turn_tier_service.door_match`. The turn
        # is rated as that account. Ignored when `execution_id` is given (the
        # producer wrote the row).
        source_matched_user_id: Optional[int] = None,
    ) -> TaskExecutionResult:
        """
        Execute a task on an agent container with full lifecycle management.

        If *execution_id* is provided the caller has already created the
        execution record (e.g. the authenticated /task endpoint creates it
        early for async-mode support). Otherwise a new record is created here.

        Args:
            timeout_seconds: Execution timeout. If None, uses agent's configured
                timeout (TIMEOUT-001). Default agent timeout is 900s (15 minutes).

        Returns a :class:`TaskExecutionResult` on both success and failure
        (never raises for agent-level errors — callers inspect ``result.status``).

        Raises:
            HTTPException-style errors are intentionally **not** raised here;
            callers are responsible for translating ``result.status == "failed"``
            into the appropriate HTTP response.
        """
        capacity = get_capacity_manager()
        activity_id: Optional[str] = None
        # If caller already acquired the slot (async /task path preserves 429-upfront
        # contract by pre-flighting capacity), we still own releasing it in finally.
        slot_acquired = slot_already_held

        # TIMEOUT-001: Use agent's configured timeout if not explicitly provided
        if timeout_seconds is None:
            timeout_seconds = db.get_execution_timeout(agent_name)

        # #831: Resolve null model → platform default so a Claude Code agent
        # always receives a concrete model string. Avoids the stale "sonnet"
        # hardcode in base-image.
        requested_model = model
        try:
            # abilityai/trinity-enterprise#1893: an agent on the source whose
            # running container lost it is refused before any agent call. One
            # container read per turn (none when the route already read it),
            # off the event loop.
            if model_source_provider.is_managed(agent_name):
                await model_source_provider.check_turn(
                    agent_name, _resolve_agent_runtime(agent_name), dispatching=True)
            model, _stamp_default = (
                (_default_model_for(agent_name), True) if model is None
                else (_model_for_turn(agent_name, model), False)
            )
        except (InvalidModelError, model_source_provider.ModelSourceUnavailable) as e:
            # trinity-enterprise#1597: the managed model source refused the
            # stored pin or the stored default of this run (a schedule, loop or
            # reminder). The run ends failed in the provider's words, before any
            # agent call — never raised out of the dispatch, never another model.
            # abilityai/trinity-enterprise#1893: a refusal that carries its own
            # row text keeps it (the provider has no words for its code).
            error_msg = getattr(e, "row_text", None) or model_source_provider.refusal_row_text(
                agent_name, str(e))
            # #1804: the shared terminal writer — CAS, close the paired
            # activity (a producer's pre-created row may carry one), emit the
            # terminal event and the channel report on a win.
            await _write_terminal_and_gate(
                execution_id,
                None,
                status=TaskExecutionStatus.FAILED,
                error=error_msg,
                agent_name=agent_name,
            )
            if slot_acquired:
                await capacity.release(agent_name, execution_id or "")
            # #2638: every return carries the turn's switch. None can have
            # happened yet (no dispatch), so this state is empty by construction.
            _now = datetime.utcnow()
            return _with_switch(TaskExecutionResult(
                execution_id=execution_id or "",
                status=TaskExecutionStatus.FAILED,
                response="",
                error=model_source_provider.refusal_sentence(error_msg),
                error_code=TaskExecutionErrorCode.MODEL_SOURCE_REFUSED,
            ), _AttemptState(start_time=_now, turn_started_at=_now))
        # #5389: the caller's row names another model than the turn is sent with.
        saved_model_replaced = bool(
            execution_id and model and requested_model and model != requested_model)
        if _stamp_default:
            # ent#1202: a row created elsewhere (the scheduler's reminder,
            # schedule and loop rows) was stamped before this resolution, so
            # record what the turn actually runs on. Fills a blank only.
            if execution_id and model:
                try:
                    db.stamp_model_used_if_null(execution_id, model)
                except Exception as e:  # noqa: BLE001 — never fail a turn over the stamp
                    logger.warning(f"[ent#1202] model_used stamp failed for {execution_id}: {type(e).__name__}")

        # Dispatch circuit breaker (#526): combined global master-switch AND
        # per-agent opt-in. Drives the acquire() gate (this path), the
        # slot_already_held drain-path guard at 3b, and outcome recording at the
        # terminals. Best-effort read; defaults off so disabled agents pay nothing.
        breaker_enabled = dispatch_breaker_active(agent_name)

        # Fire-and-forget dispatch (#1083): eligible triggers ({schedule, webhook})
        # request a 202 ACK + result callback so a wedged turn holds zero backend
        # coroutine/slot beyond its lease. The RUNTIME gate is enforced agent-side
        # (decision 5): a non-Claude / old-image agent ignores `async_result` and
        # returns 200, which falls through to the synchronous handling below. When
        # the agent ACKs 202 we hand the slot lease to the callback and skip the
        # `finally` release. Best-effort read; defaults off.
        # #2391: pull and fire-and-forget do NOT stack. When the pilot flag
        # owns this trigger the row is queued below and `execute_task` returns
        # before any agent call, so this value is computed and never used —
        # `async_result` is never sent and no 202 can arrive. Push dispatch is
        # the only path on which fire-and-forget is reachable.
        async_dispatch = dispatch_async_eligible(triggered_by)
        # Set True once a 202 ACK hands the slot lease to the result callback, so
        # the `finally` does NOT release it (the callback/reaper owns it now).
        async_handoff = False

        # ---- 1. Create execution record (if not provided) ----------------
        if not execution_id:
            # Snapshot subscription at record time (best-effort) for usage tracking (SUB-004)
            _exec_sub_id = subscription_id
            if _exec_sub_id is None:
                try:
                    _exec_sub_id = db.get_agent_subscription_id(agent_name)
                except Exception:
                    _exec_sub_id = None
            execution = db.create_task_execution(
                agent_name=agent_name,
                message=message,
                triggered_by=triggered_by,
                fields=TaskExecutionFields(
                    source_user_id=source_user_id,
                    source_user_email=source_user_email,
                    source_agent_name=source_agent_name,
                    source_mcp_key_id=source_mcp_key_id,
                    source_mcp_key_name=source_mcp_key_name,
                    model_used=model,
                    fan_out_id=fan_out_id,
                    loop_id=loop_id,
                    subscription_id=_exec_sub_id,
                    open_canvas_id=open_canvas_id,
                    source_channel=source_channel,
                    source_channel_chat_id=source_channel_chat_id,
                    source_channel_thread=source_channel_thread,
                    # ent#457 review: the paired write. Accepting the kwarg without
                    # persisting it would leave `_resolve_portal` failing closed on
                    # every row this branch creates — the sync Workspace turn.
                    source_channel_client=source_channel_client,
                    source_channel_agent=source_channel_agent,
                    chain_depth=chain_depth,
                    continues_execution_id=continues_execution_id,
                    source_matched_user_id=source_matched_user_id,
                ),
            )
            execution_id = execution.id if execution else None
            # ent#1105: an edition may attribute this execution to a project
            # from the row alone (e.g. a room turn). Inert in OSS; never raises.
            execution_attribution.record_row(execution)

        # #678/#792 call-attempt bookkeeping, shared with the exception
        # handlers below (they read what the retries wrote). Created BEFORE the
        # try so no handler can NameError on a pre-dispatch exception.
        _now = datetime.utcnow()
        state = _AttemptState(start_time=_now, turn_started_at=_now)

        # ---- #2391: does this dispatch belong on the durable queue? --------
        # Evaluated here, where every field the queued row needs is in scope.
        # None (the default for every non-pilot agent) keeps overflow_policy at
        # "reject" and this whole path byte-for-byte as it was. Non-None means a
        # pull pilot owns this trigger: the row is queued, the agent's worker
        # claims it, and #1083's async ACK never comes into play because no
        # dispatch happens at all.
        pull_overflow_payload = build_pull_queue_payload(
            agent_name=agent_name,
            triggered_by=triggered_by,
            execution_id=execution_id,
            message=message,
            model=model,
            allowed_tools=allowed_tools,
            system_prompt=system_prompt,
            timeout_seconds=timeout_seconds,
            resume_session_id=resume_session_id,
            subscription_id=subscription_id,
            source_user_id=source_user_id,
            source_user_email=source_user_email,
            source_agent_name=source_agent_name,
            slot_already_held=slot_already_held,
            conversation_key=conversation_key,
            persist_session=persist_session,
            schedule_context=schedule_context,
            attempt=attempt,
            images=images,
            collaboration_activity_id=collaboration_activity_id,
            max_turns=max_turns,
            queue_on_capacity=queue_on_capacity,
        )

        # Wrap entire execution flow to ensure execution status is updated on any failure.
        # This fixes issue #90 where exceptions during slot acquisition left executions
        # stuck in 'running' status with NULL session_id and duration_ms.
        try:
            if saved_model_replaced:
                # #5389: awaited before anything can queue, send or finish the
                # turn, so the terminal write lands after it. Inside the `try`:
                # a cancel during the hop still releases a slot the caller holds.
                try:
                    await asyncio.to_thread(_record_run_model, agent_name, execution_id, model)
                except Exception as e:  # noqa: BLE001 — never fail a turn over the record
                    logger.warning(f"[#5389] model of {execution_id} not recorded: {type(e).__name__}")

            # ---- 1b. Skill gate backstop (trinity-enterprise#751) -----------
            # Every producer that reaches the agent through here and was not
            # checked at an admission seam. Before admission, so a gated request
            # holds no slot, opens no activity and is never enqueued; the row is
            # closed SKIPPED and the gate's exception propagates (the `finally`
            # releases a slot the caller pre-acquired).
            if not gate_checked:
                await self._skill_gate_backstop(
                    agent_name=agent_name,
                    message=message,
                    request_text=request_text,
                    triggered_by=triggered_by,
                    execution_id=execution_id,
                    gate_requester=gate_requester,
                    schedule_context=schedule_context,
                    loop_id=loop_id,
                    gate_replay=gate_replay,
                    fields=dict(
                        source_user_id=source_user_id,
                        source_user_email=source_user_email,
                        source_agent_name=source_agent_name,
                        source_mcp_key_id=source_mcp_key_id,
                        source_mcp_key_name=source_mcp_key_name,
                        model=model,
                        timeout_seconds=timeout_seconds,
                        allowed_tools=allowed_tools,
                        subscription_id=subscription_id,
                        chain_depth=chain_depth,
                        source_channel=source_channel,
                        source_channel_chat_id=source_channel_chat_id,
                        source_channel_thread=source_channel_thread,
                        source_channel_client=source_channel_client,
                        max_turns=max_turns,
                        continues_execution_id=continues_execution_id,
                        expected_form=expected_form,
                        source_matched_user_id=source_matched_user_id,
                    ),
                )

            # ---- 1c. Script playbook (#1512) --------------------------------
            # After the gate backstop (a gated or ungranted caller never causes
            # an exec) and before admission: a script call never reaches a model
            # process, is never queued for a pull worker (the overflow payload
            # above is discarded) and takes its slot in the runner. None ⇒ not a
            # script call; this path continues exactly as before.
            script_result = await script_playbook_service.dispatch(
                agent_name, message,
                execution_id=execution_id,
                start_activity=lambda: start_dispatch_activity(
                    agent_name=agent_name,
                    message=message,
                    execution_id=execution_id,
                    triggered_by=triggered_by,
                    source_agent_name=source_agent_name,
                    source_user_id=source_user_id,
                    parent_activity_id=parent_activity_id,
                    extra_activity_details=extra_activity_details,
                ),
                timeout_seconds=timeout_seconds,
                triggered_by=triggered_by,
                max_parallel=lambda: db.get_max_parallel_tasks(agent_name),  # read only for a script call
                schedule_env=script_playbook_service.schedule_env_from(schedule_context),
                message_preview=message[:100] if message else "",
                slot_held=slot_already_held,
                expected_form=expected_form,
            )
            if script_result is not None:
                return _with_switch(script_result, state)

            # ---- 2. Acquire capacity slot ------------------------------------
            slot_acquired, admission_denied = await self._admission_gate(
                agent_name=agent_name,
                execution_id=execution_id,
                message=message,
                timeout_seconds=timeout_seconds,
                triggered_by=triggered_by,
                breaker_enabled=breaker_enabled,
                slot_already_held=slot_already_held,
                capacity=capacity,
                pull_overflow_payload=pull_overflow_payload,
            )
            if admission_denied is not None:
                return admission_denied

            # ---- 3. Track activity start -------------------------------------
            activity_id = await start_dispatch_activity(
                agent_name=agent_name,
                message=message,
                execution_id=execution_id,
                triggered_by=triggered_by,
                source_agent_name=source_agent_name,
                source_user_id=source_user_id,
                parent_activity_id=parent_activity_id,
                extra_activity_details=extra_activity_details,
            )

            # ---- 3b. Circuit breaker fast-fail ------------------------------
            circuit, breaker_denied = await self._breaker_fast_fail(
                agent_name=agent_name,
                execution_id=execution_id,
                activity_id=activity_id,
                breaker_enabled=breaker_enabled,
                slot_already_held=slot_already_held,
                dispatch_gate_checked=dispatch_gate_checked,
            )
            if breaker_denied is not None:
                return breaker_denied

            # ---- 3c. Mark execution as dispatched ---------------------------
            # Set claude_session_id='dispatched' BEFORE calling the agent so
            # the no-session cleanup doesn't falsely mark long-running executions
            # as "Silent launch failure". Only truly orphaned executions (where
            # the backend died before reaching this point) will be caught.
            #
            # #1083: for an async-eligible dispatch write the DURABLE async marker
            # ('dispatched_async') instead — the result-callback endpoint finalizes
            # ONLY rows carrying it (fail-closed cross-path guard). Both sentinels
            # are non-NULL so the no-session sweep treats them identically. If the
            # agent then returns non-202 (non-Claude / old image) the sync terminal
            # write overwrites/ignores the marker — harmless, no callback arrives.
            if execution_id:
                try:
                    db.mark_execution_dispatched(execution_id, async_dispatch=async_dispatch)
                except Exception as e:
                    logger.warning(f"[TaskExecService] Failed to mark execution dispatched: {e}")

            # trinity-enterprise#1022: a headless run (agent scope) recalls what
            # the agent and its owner already know about this request. Awaited
            # here, off the event loop inside the service; None when memory is
            # off, the run serves a person (their own caller prompt carries
            # their memory), or anything fails.
            try:
                from services import memory_service
                memory_block = await memory_service.task_memory_block(agent_name, execution_id, message)
            except Exception as e:  # noqa: BLE001 — fail-open
                logger.debug(f"[TaskExecService] memory block skipped: {e}")
                memory_block = None
            if memory_block:
                system_prompt = "\n\n".join(p for p in (memory_block, system_prompt) if p)

            # ---- 4. Call agent with retry --------------------------------
            effective_system_prompt = self._compose_effective_system_prompt(
                agent_name=agent_name,
                triggered_by=triggered_by,
                source_user_email=source_user_email,
                source_agent_name=source_agent_name,
                source_mcp_key_name=source_mcp_key_name,
                source_mcp_key_id=source_mcp_key_id,
                model=model,
                timeout_seconds=timeout_seconds,
                attempt=attempt,
                schedule_context=schedule_context,
                execution_id=execution_id,
                system_prompt=system_prompt,
            )

            payload = {
                "message": message,
                "model": model,
                # trinity-enterprise#1396: sent only while the instance applies
                # the list (one switch, `allowed_tools_policy`).
                "allowed_tools": allowed_tools_policy.for_agent(allowed_tools),
                "system_prompt": effective_system_prompt,
                "timeout_seconds": timeout_seconds,
                "execution_id": execution_id,
                "resume_session_id": resume_session_id,
                "persist_session": persist_session,
                "images": images or None,
                # #1083: request a 202 ACK + result callback. Honored ONLY by a
                # Claude-runtime agent on a new base image; everyone else ignores
                # it and runs synchronously (200 → sync fallback below).
                "async_result": async_dispatch,
                # #2328: the caller's per-task turn cap. Both retries copy the
                # payload (`{**payload, ...}`), so they keep it too.
                "max_turns": max_turns,
            }
            # #4156: a turn serving someone other than the owner spawns with
            # Claude Code's shared auto-memory off. Sent only when set, so an
            # owner / headless turn's payload is unchanged.
            if auto_memory_off_for(agent_name, execution_id):
                payload["disable_auto_memory"] = True

            response = await self._call_agent_with_retries(
                agent_name=agent_name,
                execution_id=execution_id,
                payload=payload,
                timeout_seconds=timeout_seconds,
                circuit=circuit,
                state=state,
                triggered_by=triggered_by,
            )

            # ---- #1083: fire-and-forget ACK --------------------------------
            # A Claude-runtime agent on a new base image accepts an async turn
            # with 202 and runs it in the background, POSTing the terminal to the
            # result-callback endpoint when done. Hand the slot lease to the
            # callback (skip the `finally` release) and return RUNNING now — no
            # terminal write here; the callback (or the lease reaper) finalizes
            # the row. Any other status (200 success, errors) falls through to
            # today's synchronous handling — the non-202 fallback that keeps mixed
            # image versions and non-Claude runtimes working.
            if async_dispatch and response.status_code == 202:
                async_handoff = True
                logger.info(
                    f"[TaskExecService] Agent {agent_name} ACK'd async dispatch (202) "
                    f"for execution {execution_id}; handing slot lease to result callback"
                )
                return _with_switch(TaskExecutionResult(
                    execution_id=execution_id or "",
                    status=TaskExecutionStatus.RUNNING,
                    response="",
                    dispatched_async=True,
                ), state)

            # ---- 5/6/7. Finalize the synchronous response -----------------
            return _with_switch(await self._finalize_sync_response(
                agent_name=agent_name,
                execution_id=execution_id,
                activity_id=activity_id,
                breaker_enabled=breaker_enabled,
                message=message,
                triggered_by=triggered_by,
                response=response,
                state=state,
            ), state)

        except httpx.TimeoutException as e:
            return _with_switch(await self._handle_timeout(
                agent_name=agent_name,
                execution_id=execution_id,
                activity_id=activity_id,
                timeout_seconds=timeout_seconds,
                state=state,
                exc=e,
            ), state)

        except BackendAgentCallBudgetExhausted as e:
            # #2638: wrapped like every other terminal. A pre-dispatch switch
            # can have happened before the budget was exhausted, and a caller
            # that cannot see it tells the person their message is not
            # retryable while the agent sits on a fresh subscription.
            return _with_switch(await self._handle_budget_exhausted(
                e,
                agent_name=agent_name,
                execution_id=execution_id,
                activity_id=activity_id,
            ), state)

        except httpx.HTTPError as e:
            return _with_switch(await self._handle_http_error(
                e,
                agent_name=agent_name,
                execution_id=execution_id,
                activity_id=activity_id,
                breaker_enabled=breaker_enabled,
                state=state,
            ), state)

        except SkillGateError:
            # trinity-enterprise#751: not an execution failure — the backstop
            # already closed the row SKIPPED. Propagate so the caller (or the
            # app handler) answers pending / refused instead of FAILED.
            raise

        except Exception as e:
            error_msg = f"Task execution failed ({_exception_words(e)} — details in backend logs)"
            logger.error(
                "[TaskExecService] Unexpected error executing task on %s: %s",
                agent_name, masked_traceback(e),
            )
            # #671/H4: CAS-gate the terminal write; complete the activity only
            # if we won.
            await _write_terminal_and_gate(
                execution_id,
                activity_id,
                status=TaskExecutionStatus.FAILED,
                error=error_msg,
                agent_name=agent_name,  # #1578: emit agent.task.failed on won
            )
            # #2638: reachable after a pre-dispatch switch too — same reason
            # as the budget handler above.
            return _with_switch(TaskExecutionResult(
                execution_id=execution_id or "",
                status=TaskExecutionStatus.FAILED,
                response="",
                error=error_msg,
            ), state)

        except asyncio.CancelledError:
            # Python 3.11+: CancelledError is BaseException, bypasses except Exception.
            # On backend shutdown background tasks are cancelled. #4408: a turn
            # the agent already holds is left for the result path to settle; a
            # turn that never reached the agent is closed at once (#767, #1804).
            await settle_cancelled_dispatch(execution_id, activity_id=activity_id)
            raise

        finally:
            # ---- 8. Release slot (only if acquired) ----------------------
            # #1083: on an async 202 handoff the slot lease belongs to the result
            # callback (or the lease reaper) — do NOT release it here, or the turn
            # would run with no capacity reserved and overbook the agent.
            if slot_acquired and not async_handoff:
                await capacity.release(
                    agent_name,
                    execution_id or f"temp-{datetime.utcnow().timestamp()}",
                )

    # -----------------------------------------------------------------------
    # Skill gate backstop (trinity-enterprise#751)
    # -----------------------------------------------------------------------

    async def _skill_gate_backstop(self, *, agent_name, message, request_text, triggered_by,
                                   execution_id, fields, gate_requester=None,
                                   schedule_context=None, loop_id=None,
                                   gate_replay=None) -> None:
        """Run the skill gate for a producer that calls `execute_task` directly.

        Skipped for the approved run itself — a row the gate's own record names
        as its dispatched execution, on this agent. Otherwise a gated request
        closes its row SKIPPED (no activity exists yet: this runs before
        admission, the #1804 allowlisted admission-path shape) and re-raises,
        so the caller answers pending / refused instead of dispatching.
        """
        try:
            # The gate map first: while nothing is gated and the agent holds no
            # library skill (the common case) these are the only reads.
            # abilityai/trinity-enterprise#662: an agent with library skills
            # but no gates still goes through `enforce`, whose peer check is
            # the rule for what an edge exposes.
            gates = skill_gate_service.read_gates(agent_name)
            if not gates and not peer_skill_policy.has_library_skills(agent_name):
                return
            if gates and execution_id:
                approved = db.get_gate_request_by_dispatched_execution(execution_id)
                if (approved and approved.get("agent_name") == agent_name
                        and approved.get("state") in APPROVED_RUN_STATES):
                    return
            fields = _with_row_attribution(fields, execution_id)
            schedule_id = (schedule_context or {}).get("schedule_id") or fields.get("schedule_id")
            requester = gate_requester or skill_gate_service.requester_for_dispatch(
                triggered_by=triggered_by,
                source_user_email=fields["source_user_email"],
                source_agent_name=fields["source_agent_name"],
                source_mcp_key_id=fields["source_mcp_key_id"],
                source_channel=fields["source_channel"],
                source_channel_chat_id=fields["source_channel_chat_id"],
                schedule_id=schedule_id,
                schedule_name=(schedule_context or {}).get("name"),
                loop_id=loop_id,
            )
            replay = dict(gate_replay or {})
            request_parts = replay.pop(skill_gate_service.REQUEST_PARTS, None)
            frozen = skill_gate_service.frozen_dispatch(
                triggered_by=triggered_by,
                **{k: v for k, v in fields.items() if k != "schedule_id"})
            decision = await skill_gate_service.enforce(
                agent_name,
                request_text=message if request_text is None else request_text,
                # trinity#3274: the schedule's name, the key's name and the email
                # reach the executor's system prompt beside the request.
                context_text=skill_gate_service.requester_context_text(
                    schedule_name=(schedule_context or {}).get("name"),
                    mcp_key_name=fields["source_mcp_key_name"],
                    source_email=fields["source_user_email"]),
                requester=requester,
                triggered_by=triggered_by,
                occurrence_key=execution_id,
                origin_execution_id=execution_id,
                # trinity-enterprise#1437: and the schedule the request is a run
                # of, so its replay is rated by the schedule's creator.
                dispatch={**frozen, **replay,
                          **({skill_gate_service.FROZEN_SCHEDULE: schedule_id}
                             if schedule_id and schedule_id != "__manual__" else {})},
                gates=gates,
                request_parts=request_parts,
            )
            # Only reachable with a producer-supplied, proven `gate_requester`.
            # trinity-enterprise#752: the row this call created or was given is
            # the run the agent receives — cleared here for the in-container
            # hook, before admission (so a Workspace cold retry reuses it).
            await skill_gate_service.record_self_approval(
                agent_name, decision, current_user=None,
                endpoint=f"execute_task:{triggered_by}", execution_id=execution_id,
                request_text=message if request_text is None else request_text,
                triggered_by=triggered_by,
                # #3404: no principal reaches here, so the producer's own
                # account of the credential is what the audit row carries.
                credential=requester.credential)
        except SkillGateError as exc:
            if execution_id:
                if isinstance(exc, SkillApprovalRequired):
                    # The notice itself — it names the request id, and it is the
                    # text a public-link visitor reads off this row (#3274).
                    error = exc.message
                else:
                    error = f"Refused by the skill gate ({exc.code}): {exc}"
                await _write_terminal_and_gate(
                    execution_id, None, status=TaskExecutionStatus.SKIPPED,
                    error=error, agent_name=agent_name)
            raise

    # -----------------------------------------------------------------------
    # Terminal applier (#1083) — the single point that finalizes an execution
    # -----------------------------------------------------------------------

    async def _admission_gate(
        self,
        *,
        agent_name: str,
        execution_id: Optional[str],
        message: str,
        timeout_seconds: Optional[int],
        triggered_by: str,
        breaker_enabled: bool,
        slot_already_held: bool,
        capacity,
        pull_overflow_payload: Optional[PersistentTaskPayload] = None,
    ) -> tuple[bool, Optional[TaskExecutionResult]]:
        """Step 2 of execute_task: acquire the capacity slot (or refuse).

        Returns ``(slot_acquired, denial)``. A non-None *denial* is a terminal
        ``TaskExecutionResult`` the caller returns verbatim — a CapacityFull /
        CircuitOpen / EphemeralBudgetExhausted fast-fail (the FAILED row is
        already written), or, since #2391, a QUEUED handoff (see below). Any
        *other* exception from ``capacity.acquire`` propagates, exactly as it
        did inline.

        *pull_overflow_payload* (#2391) is non-None only when
        ``build_pull_queue_payload`` decided this dispatch belongs to a pull
        pilot's durable queue. It selects ``overflow_policy="queue_persistent"``
        instead of ``"reject"`` and is the payload ``BacklogService`` persists.
        Not a "denial" in any failure sense: the row is QUEUED and a worker will
        claim it, so the caller must stop — no activity, no agent call, no slot
        to release.
        """
        slot_acquired = slot_already_held
        # ---- 2. Acquire capacity slot ------------------------------------
        # CAPACITY-CONSOLIDATE (#428): policy=reject preserves prior
        # behaviour — TaskExecutionService is invoked when the caller
        # already decided this execution is admitted (router pre-acquires)
        # OR is invoked from internal contexts where overflow isn't wanted
        # (scheduler, fan-out). In both cases we want a hard rejection on
        # capacity, not a backlog spill.
        if not slot_already_held:
            max_parallel_tasks = db.get_max_parallel_tasks(agent_name)
            # #2048: this producer passes overflow_policy="reject", so the
            # pull gate inside `capacity.acquire` — which short-circuits on
            # `queue_persistent` — is never even consulted here. On a PILOT
            # agent that makes an autonomous row (schedule/webhook/loop/
            # fan_out/reminder) take the push path silently, indistinguishable
            # from the flag being unset. Say so once per (agent, trigger).
            # Diagnostic only; never raises, never affects dispatch.
            note_unreachable_pull_trigger(agent_name, triggered_by)
            # #2391: the ONLY thing that widens this producer's policy is a
            # pilot-gated payload. Written as an if/else over two literals, not
            # a ternary, so `test_2048_pull_pilot_reach.py`'s structural scan
            # can still read both policies out of this module's source.
            if pull_overflow_payload is not None:
                overflow_policy = "queue_persistent"
            else:
                overflow_policy = "reject"
            try:
                cap_result = await capacity.acquire(
                    agent_name=agent_name,
                    execution_id=execution_id or f"temp-{datetime.utcnow().timestamp()}",
                    max_concurrent=max_parallel_tasks,
                    message_preview=message[:100] if message else "",
                    timeout_seconds=timeout_seconds,
                    overflow_policy=overflow_policy,
                    overflow_payload=pull_overflow_payload,
                    breaker_enabled=breaker_enabled,
                )
                if cap_result.state == "queued_persistent":
                    # #2391: handed to the durable queue; the agent's own worker
                    # claims it via GET /api/internal/next-task and reports the
                    # terminal through the claim-token CAS. Nothing further to do
                    # here — and critically no slot was ZADDed, so the `finally`
                    # in execute_task must not release one.
                    logger.info(
                        f"[TaskExecService] Pull pilot {agent_name}: queued "
                        f"execution {execution_id} (trigger={triggered_by}) for "
                        f"worker claim instead of pushing (#2391)"
                    )
                    return False, TaskExecutionResult(
                        execution_id=execution_id or "",
                        status=TaskExecutionStatus.QUEUED,
                        response="",
                    )
                slot_acquired = cap_result.state == "admitted"
            except CapacityFull as e:
                # #2391: on the pull path "at capacity" means the DURABLE BACKLOG
                # is full (max_backlog_depth), not that parallel slots are busy —
                # the pull branch never asks for a slot. Name the real limit or
                # the operator debugs the wrong number.
                if getattr(e, "reason", None) == "persistent_full":
                    error_msg = (
                        "Agent backlog full (max_backlog_depth reached); "
                        "queued task rejected"
                    )
                else:
                    error_msg = (
                        f"Agent at capacity ({max_parallel_tasks}/{max_parallel_tasks} "
                        f"parallel tasks running)"
                    )
                if execution_id:
                    db.update_execution_status(
                        execution_id=execution_id,
                        status=TaskExecutionStatus.FAILED,
                        result=ExecutionResult(
                            error=error_msg,
                        ),
                    )
                return False, TaskExecutionResult(
                    execution_id=execution_id or "",
                    status=TaskExecutionStatus.FAILED,
                    response="",
                    error=error_msg,
                    # #3127: a full backlog answers a sync caller 429/capacity,
                    # as a full slot pool does.
                    error_code=TaskExecutionErrorCode.CAPACITY,
                )
            except CircuitOpen as e:
                # #526: dispatch breaker open — fast-fail before any agent
                # call. The slot was never acquired and nothing was enqueued
                # (acquire raised before the overflow branch). Close the row
                # FAILED(circuit_open) so it reads as a failed execution.
                error_msg = "circuit_open: agent unhealthy (dispatch breaker open)"
                logger.warning(
                    f"[TaskExecService] Dispatch breaker OPEN for {agent_name}; "
                    f"fast-failing execution {execution_id} "
                    f"(retry_after={e.retry_after_seconds}s)"
                )
                if execution_id:
                    db.update_execution_status(
                        execution_id=execution_id,
                        status=TaskExecutionStatus.FAILED,
                        result=ExecutionResult(
                            error=error_msg,
                        ),
                    )
                return False, TaskExecutionResult(
                    execution_id=execution_id or "",
                    status=TaskExecutionStatus.FAILED,
                    response="",
                    error=error_msg,
                    error_code=TaskExecutionErrorCode.CIRCUIT_OPEN,
                )
            except EphemeralBudgetExhausted as e:
                # trinity-enterprise#69: ghost budget spent — fast-fail
                # before any agent call; nothing was admitted or enqueued.
                # Discard itself is driven by the apply_result hook / GC
                # sweep, never from the admission path.
                error_msg = f"ephemeral_exhausted: ghost agent budget spent ({e.reason})"
                logger.info(
                    f"[TaskExecService] Ephemeral budget gate denied {agent_name} "
                    f"({e.reason}); fast-failing execution {execution_id}"
                )
                if execution_id:
                    db.update_execution_status(
                        execution_id=execution_id,
                        status=TaskExecutionStatus.FAILED,
                        result=ExecutionResult(
                            error=error_msg,
                        ),
                    )
                return False, TaskExecutionResult(
                    execution_id=execution_id or "",
                    status=TaskExecutionStatus.FAILED,
                    response="",
                    error=error_msg,
                    error_code=TaskExecutionErrorCode.EPHEMERAL_EXHAUSTED,
                )

        return slot_acquired, None

    async def _breaker_fast_fail(
        self,
        *,
        agent_name: str,
        execution_id: Optional[str],
        activity_id: Optional[str],
        breaker_enabled: bool,
        slot_already_held: bool,
        dispatch_gate_checked: bool,
    ) -> tuple[CircuitState, Optional[TaskExecutionResult]]:
        """Step 3b of execute_task: consult both per-agent breakers.

        Returns ``(circuit, denial)`` — the transport ``CircuitState`` is
        handed back because the #678 auto-retry re-checks it mid-turn. A
        non-None *denial* means a breaker was open: the FAILED terminal is
        already CAS-written and the caller returns it verbatim.
        """
        # ---- 3b. Circuit breaker fast-fail ------------------------------
        # Check the per-agent circuit breakers before marking dispatched.
        # If a CB is open the agent is known-unhealthy; close the record
        # immediately rather than letting it hang until cleanup (120 min).
        #
        # Transport breaker (#631): always consulted.
        # Dispatch breaker (#526 D2): consulted ONLY on the slot_already_held
        # DRAIN path where no upstream dispatch gate ran (the
        # not-slot_already_held path already gated at acquire(); router
        # pre-acquire sets dispatch_gate_checked=True). A pure state read —
        # NOT allow_dispatch() — so it never consumes the half-open probe and
        # cannot block a probe an upstream gate already admitted.
        circuit = CircuitState(agent_name)
        transport_open = not circuit.allow_request()
        dispatch_open = False
        if breaker_enabled and slot_already_held and not dispatch_gate_checked:
            dispatch_open = (
                DispatchBreaker(agent_name).to_dict().get("state") == "open"
            )
        if transport_open or dispatch_open:
            error_msg = _circuit_breaker_error(transport_open, dispatch_open)
            logger.warning(f"[TaskExecService] CB open, fast-failing execution {execution_id} for {agent_name}")
            # #671/H4: route the terminal write through the CAS — the
            # activity is completed only if this writer won (a lost CAS to a
            # cancel/already-terminal row must not also complete it).
            await _write_terminal_and_gate(
                execution_id,
                activity_id,
                status=TaskExecutionStatus.FAILED,
                error=error_msg,
                agent_name=agent_name,  # #1578: emit agent.task.failed on won
            )
            return circuit, TaskExecutionResult(
                execution_id=execution_id or "",
                status=TaskExecutionStatus.FAILED,
                response="",
                error=error_msg,
                error_code=TaskExecutionErrorCode.CIRCUIT_OPEN,
            )

        return circuit, None

    def _compose_effective_system_prompt(
        self,
        *,
        agent_name: str,
        triggered_by: str,
        source_user_email: Optional[str],
        source_agent_name: Optional[str],
        source_mcp_key_name: Optional[str],
        source_mcp_key_id: Optional[str] = None,
        model: Optional[str],
        timeout_seconds: Optional[int],
        attempt: Optional[int],
        schedule_context: Optional[dict],
        execution_id: Optional[str],
        system_prompt: Optional[str],
    ) -> str:
        """Step 4a of execute_task: platform prompt + execution context (#171)
        + caller system_prompt. Never raises — a context-build failure falls
        back to the bare platform prompt (same model tier, ent#243).
        """
        # Resolve the agent runtime (best-effort, never raises) so the
        # MCP-tool naming matches the harness (#1187 F-MCP).
        agent_runtime = _resolve_agent_runtime(agent_name)
        try:
            exec_ctx = ExecutionContext(
                agent_name=agent_name,
                mode=ExecutionContext.derive_mode(triggered_by),
                triggered_by=triggered_by,
                source_user_email=source_user_email,
                source_agent_name=source_agent_name,
                source_mcp_key_name=source_mcp_key_name,
                source_mcp_key_id=source_mcp_key_id,
                model=model,
                timeout_seconds=timeout_seconds,
                attempt=attempt,
                schedule_name=(schedule_context or {}).get("name"),
                schedule_cron=(schedule_context or {}).get("cron"),
                schedule_next_run=(schedule_context or {}).get("next_run"),
                execution_id=execution_id,
                served_person_email=_served_person_for(execution_id, triggered_by),
            )
            effective_system_prompt = compose_system_prompt(
                execution_context=exec_ctx,
                caller_prompt=system_prompt,
                include_execution_context=is_execution_context_enabled(),
                runtime=agent_runtime,
            )
        except Exception as e:
            logger.warning(
                f"[TaskExecService] execution context build failed, falling back: {e}"
            )
            # ent#243: pass the model here too — a context-build failure must
            # not silently swap the prompt tier as well as the context block.
            platform_prompt = get_platform_system_prompt(
                runtime=agent_runtime, model=model
            )
            # #5156: the turn-context marker is the platform's alone, here too.
            effective_system_prompt = (
                platform_prompt + "\n\n" + without_turn_context_marker(system_prompt)
                if system_prompt else platform_prompt
            )

        return effective_system_prompt

    async def _call_agent_with_retries(
        self,
        *,
        agent_name: str,
        execution_id: Optional[str],
        payload: dict,
        timeout_seconds: Optional[int],
        circuit: CircuitState,
        state: "_AttemptState",
        triggered_by: Optional[str] = None,
    ) -> httpx.Response:
        """Step 4 of execute_task: POST /api/task, with the bounded in-line
        retries — #678 reader-race (502 signature) and the #3470 SUB-003 walk
        (429/auth intercepted pre-raise; supersedes the #792 one-shot).
        Mutates *state* (retry counts, rolled-up failed-attempt cost, the
        walk, start_time/execution_time_ms) — the exception handlers in
        execute_task read those fields, which is why they live on a shared
        object rather than in locals. Transport/HTTP errors propagate to
        those handlers exactly as they did inline.
        """
        # Function-local so a test's attribute patch on the module is honoured
        # at call time (the #2114 lazy-import lesson, applied deliberately).
        from services.subscription_auto_switch import (
            advance_subscription_walk,
            apply_pre_dispatch_result,
            apply_rung_legacy,
            commit_subscription_walk,
            earliest_known_reset,
            ensure_serviceable_subscription,
            note_override_honoured,
            notify_pool_exhausted,
            start_subscription_walk,
            walk_reset_candidates,
        )

        effective_timeout = float(timeout_seconds or 600) + _AGENT_HTTP_SLACK_S

        # #3470: one walk per turn — which credentials it has run on and the
        # override the current attempt carries. Built before the pre-dispatch
        # check so that check can fold into it.
        try:
            state.subscription_walk = start_subscription_walk(agent_name, triggered_by)
        except Exception as walk_err:  # noqa: BLE001 — never fail a turn from here
            logger.error(f"[#3470] could not start the subscription walk for '{agent_name}': {walk_err}")
            state.subscription_walk = None

        # #2638 AC#3: SUB-003 has always been reactive — dispatch, get refused,
        # switch, re-issue (#792). Everything needed to skip that first doomed
        # attempt is already known here: the sampler's cached provider reading
        # and the platform's own 2h 429 events both say whether the assigned
        # subscription can serve. On the Workspace the wasted attempt is not an
        # internal retry, it is a person watching their message fail.
        #
        # Best-effort by construction: `ensure_serviceable_subscription` never
        # raises and returns None for every "cannot tell" case, so a turn that
        # would have run still runs and the walk remains the backstop. #3470:
        # with no alternative but a viable platform key, it answers a key ROUTE
        # — the first attempt then runs on the key by per-spawn override.
        try:
            pre_switch = await ensure_serviceable_subscription(agent_name)
            if pre_switch:
                if state.subscription_walk is not None:
                    apply_pre_dispatch_result(state.subscription_walk, pre_switch)
                    state.subscription_switch = state.subscription_walk.summary()
                else:
                    state.subscription_switch = pre_switch
                # The walk has begun: the except handler must not run its own
                # pre-#3470 switch on top of it.
                state.subscription_switch_attempted = True
                # The DESTINATION is deliberately not interpolated here.
                # `_perform_auto_switch` already logs "Auto-switching agent 'X'
                # from 'A' to 'B'" one frame down, so repeating it buys nothing —
                # and reading a name off the switch dict makes this a sink for a
                # value CodeQL taints from `subscription_credentials` (the row
                # carries an encrypted token, so the whole record reads as a
                # credential). Not worth a standing false positive on the hot
                # path for a line that duplicates the one above it.
                logger.warning(
                    f"[TaskExecService] #2638 pre-dispatch "
                    f"{'route' if pre_switch.get('route') else 'switch'} for "
                    f"'{agent_name}' before the first attempt"
                )
        except Exception as pre_err:  # noqa: BLE001 — never fail a turn from here
            logger.error(
                f"[TaskExecService] #2638 pre-dispatch check raised for "
                f"'{agent_name}': {pre_err}"
            )

        # #3470: a pre-dispatch key route rides the first attempt as a per-spawn
        # credential. The payload is never logged or persisted with it. Not on
        # an async (#1083) dispatch: the agent's 202 branch runs before it reads
        # the override, so the route would be silently dropped and the trail
        # would claim a re-issue that never happened — the walk is inline-only.
        if state.subscription_walk is not None and state.subscription_walk.active is not None:
            if payload.get("async_result"):
                state.subscription_walk.active = None
                state.subscription_walk.attempts.clear()
                state.subscription_switch = None
            else:
                override_body = state.subscription_walk.active.payload()
                if override_body:
                    payload["auth_override"] = override_body

        logger.info(f"[TaskExecService] Calling agent {agent_name} /api/task (timeout={effective_timeout}s, tools={payload['allowed_tools']}, msg_len={len(payload['message'])})")

        response = await agent_post_with_retry(
            agent_name,
            "/api/task",
            payload,
            max_retries=3,
            retry_delay=1.0,
            timeout=effective_timeout,
            execution_id=execution_id,  # #2433: in-flight proof-of-life
        )

        state.execution_time_ms = int((datetime.utcnow() - state.start_time).total_seconds() * 1000)
        logger.info(f"[TaskExecService] Agent {agent_name} responded: HTTP {response.status_code} ({state.execution_time_ms}ms)")

        # #678 auto-retry: when the agent server returned a 502 with the
        # reader-race signature AND the original turn was cheap to retry,
        # re-issue the request once with the same execution_id. The
        # agent-server side reuses the row, so this is a true in-line
        # retry (not a new execution).
        if response.status_code == 502:
            try:
                body = response.json()
            except Exception:
                body = {}
            inner_detail = body.get("detail") if isinstance(body, dict) else None
            if _is_reader_race_signature(inner_detail):
                # #678 R1: cap the retry's timeout so we don't silently
                # double the operator's wallclock budget. The reader
                # race fires fast; 5 min is plenty. Cap the agent-side
                # timeout too — otherwise the agent runs to the original
                # 3600s while the backend gives up at 300s, wasting
                # the slot and a Claude subprocess.
                retry_agent_timeout = int(
                    min(float(timeout_seconds or 600), _AUTO_RETRY_MAX_TIMEOUT_S)
                )
                retry_http_timeout = min(effective_timeout, _AUTO_RETRY_MAX_TIMEOUT_S)

                # CB re-check: if the agent went unhealthy between the
                # first 502 and now, fast-fail the retry the same way
                # the original call would have been fast-failed above.
                if not circuit.allow_request():
                    logger.warning(
                        f"[TaskExecService] CB opened between first call and "
                        f"retry on {agent_name} — skipping auto-retry"
                    )
                else:
                    # #2789: record what this attempt may actually spend, so a
                    # terminal timeout is attributed against the ceiling that
                    # applied rather than the operator's untouched configured
                    # one. Inside the `else`, not above the CB gate: a retry the
                    # breaker refuses never runs, and a budget claimed for it
                    # would misattribute whatever terminal the original response
                    # produces.
                    state.applied_timeout_seconds = retry_agent_timeout
                    _log_retry_budget(
                        agent_name, "reader-race", retry_agent_timeout, timeout_seconds,
                        ceiling=_AUTO_RETRY_MAX_TIMEOUT_S,
                    )
                    state.retry_count = 1
                    prev_meta = inner_detail.get("metadata") or {}
                    num_turns_before = prev_meta.get("num_turns") or 0
                    # #678 R2: carry the failed attempt's cost into the
                    # terminal cost write so the spend isn't silently
                    # absorbed by the retry's $0-or-success replacement.
                    prev_cost_raw = prev_meta.get("cost_usd")
                    if isinstance(prev_cost_raw, (int, float)) and prev_cost_raw > 0:
                        state.previous_attempt_cost = float(prev_cost_raw)
                    logger.warning(
                        f"[TaskExecService] Reader-race signature on {agent_name} "
                        f"(num_turns={num_turns_before}, prev_cost=${state.previous_attempt_cost:.4f}) "
                        f"— auto-retry 1/1"
                    )
                    # Fire-and-forget audit log. Best-effort; never blocks retry.
                    # `phase=initiated` documents that this row attests the
                    # retry was queued — a wire-level ConnectError after
                    # this point would still leave the row in place.
                    try:
                        await platform_audit_service.log(
                            event_type=AuditEventType.EXECUTION,
                            event_action="auto_retry",
                            source="task_execution_service",
                            actor_agent_name=agent_name,
                            target_type="execution",
                            target_id=execution_id,
                            details={
                                "reason": "reader_race_signature",
                                "attempt": 2,
                                "phase": "initiated",
                                "previous_num_turns": num_turns_before,
                                "previous_message": sanitize_text(
                                    (inner_detail.get("message") or "")[:300]
                                ),
                            },
                        )
                    except Exception as audit_err:
                        logger.debug(f"[TaskExecService] audit log failed (non-fatal): {audit_err}")

                    retry_payload = {**payload, "timeout_seconds": retry_agent_timeout}
                    state.start_time = datetime.utcnow()
                    response = await agent_post_with_retry(
                        agent_name,
                        "/api/task",
                        retry_payload,
                        max_retries=3,
                        retry_delay=1.0,
                        timeout=retry_http_timeout,
                        execution_id=execution_id,  # #2433: in-flight proof-of-life
                    )
                    state.execution_time_ms = int((datetime.utcnow() - state.start_time).total_seconds() * 1000)
                    logger.info(
                        f"[TaskExecService] Agent {agent_name} retry responded: "
                        f"HTTP {response.status_code} ({state.execution_time_ms}ms, "
                        f"http_timeout={retry_http_timeout}s, "
                        f"agent_timeout={retry_agent_timeout}s)"
                    )

        # #3470 (supersedes the #792 one-shot): a returned 429/auth response is
        # interceptable HERE, before raise_for_status (below) raises it into the
        # except handler — mirroring the #678 502 path above. Instead of ONE
        # switch and ONE re-issue, the turn WALKS the pool: each refused
        # attempt asks `advance_subscription_walk` for the next credential
        # (another subscription, then the platform API key), and the SAME
        # execution_id is re-issued with that credential as a per-spawn
        # `auth_override` — a trial. Nothing moves in the DB or the container
        # until a trial serves; `commit_subscription_walk` then makes that
        # subscription the assignment once. Bounded by the turn's remaining
        # wall-clock budget (#2789 — the only ceiling) and by the walk's own
        # rung cap. The except handler reads `subscription_switch_attempted`
        # to skip its own (pre-#3470) switch once the walk has run.
        walk = state.subscription_walk
        last_switch_kind: Optional[str] = None
        pending_rung = None
        while True:
            switch_failure_kind = classify_switch_failure(response)
            if switch_failure_kind is None:
                break
            if walk is None:
                break
            state.subscription_switch_attempted = True
            last_switch_kind = switch_failure_kind
            switch_error_msg, switch_partial_meta, _ = _extract_agent_error(
                response, f"HTTP {response.status_code} from agent"
            )
            # #678 R2 rollup: a refused attempt that already spent something
            # (a mid-run 429) must not be absorbed by the next attempt's write.
            state.previous_attempt_cost += _salvage_attempt_cost(switch_partial_meta)

            # A re-issue with an override the agent IGNORED (old image) ran on
            # the baseline, so the refusal is the baseline's — already recorded
            # by the attempt that picked this rung. Apply the rung the #792 way
            # (assign + hot-reload) and re-issue once more; no second record.
            honoured = note_override_honoured(walk, response.headers)
            if not honoured and pending_rung is not None:
                # The legacy re-issue obeys the same floor as a walked one.
                elapsed_s = _turn_elapsed_seconds(state)
                remaining_http = effective_timeout - elapsed_s - _SWITCH_RETRY_DELAY_S
                if remaining_http <= _SWITCH_RETRY_MIN_REMAINING_S:
                    walk.stop_reason = "budget"
                    pending_rung = None
                    break
                applied = await apply_rung_legacy(
                    walk, pending_rung, failure_kind=switch_failure_kind
                )
                pending_rung = None
                if not applied:
                    walk.stop_reason = walk.stop_reason or "exhausted"
                    break
                rung = None
            else:
                pending_rung = None
                # Budget BEFORE picking: a rung with no room to run is a
                # guaranteed, billed, mis-blamed TIMEOUT (#2789 keeps the
                # remaining budget as the only ceiling; this is a floor).
                elapsed_s = _turn_elapsed_seconds(state)
                remaining_http = effective_timeout - elapsed_s - _SWITCH_RETRY_DELAY_S
                budget_ok = remaining_http > _SWITCH_RETRY_MIN_REMAINING_S
                rung = await advance_subscription_walk(
                    walk,
                    failure_kind=switch_failure_kind,
                    error_message=switch_error_msg,
                    budget_ok=budget_ok,
                )
                if rung is None:
                    if walk.stop_reason == "budget":
                        logger.warning(
                            f"[TaskExecService] #3470 '{agent_name}': {walk.stop_reason} — "
                            f"no room left in the turn's budget to re-issue "
                            f"({remaining_http:.0f}s remaining)"
                        )
                    else:
                        logger.warning(
                            f"[TaskExecService] #3470 '{agent_name}': pool exhausted after "
                            f"{len(walk.attempts)} attempt(s) ({walk.stop_reason})"
                        )
                        try:
                            notify_pool_exhausted(
                                walk, earliest_known_reset(walk_reset_candidates(walk))
                            )
                        except Exception as notify_err:  # noqa: BLE001
                            logger.debug(f"[#3470] exhausted notice failed: {notify_err}")
                    break
                if rung.kind != "concurrent_switch" and walk.override_supported is False:
                    # Legacy mode: the agent cannot take a per-spawn credential,
                    # so the rung becomes the assignment first (one restart max).
                    applied = await apply_rung_legacy(
                        walk, rung, failure_kind=switch_failure_kind
                    )
                    if not applied:
                        walk.stop_reason = walk.stop_reason or "exhausted"
                        break
                    rung = None
                elif rung.kind != "concurrent_switch":
                    pending_rung = rung

            state.retry_count += 1
            # #2638: the destination name is deliberately NOT interpolated —
            # reading it off a dict built from `subscription_credentials` makes
            # this a CodeQL sink for a value it taints as a credential. The
            # walk's own log lines name the rung.
            logger.warning(
                f"[TaskExecService] SUB-003 walk on '{agent_name}' "
                f"({switch_failure_kind}) — re-issue {len(walk.attempts)} "
                f"(prev_cost=${state.previous_attempt_cost:.4f})"
            )
            # Best-effort audit. phase=initiated documents the re-issue was queued.
            try:
                await platform_audit_service.log(
                    event_type=AuditEventType.EXECUTION,
                    event_action="auto_retry",
                    source="task_execution_service",
                    actor_agent_name=agent_name,
                    target_type="execution",
                    target_id=execution_id,
                    details={
                        "reason": "subscription_auto_switch",
                        "attempt": state.retry_count + 1,
                        "phase": "initiated",
                        "failure_kind": switch_failure_kind,
                        "rung": (rung.kind if rung is not None else "legacy_switch"),
                        "attempts": [dict(a) for a in walk.attempts],
                    },
                )
            except Exception as audit_err:
                logger.debug(f"[TaskExecService] audit log failed (non-fatal): {audit_err}")

            # Small settle so a hot-reloaded token (legacy mode) is live for the
            # next subprocess; the re-issue itself probes readiness.
            await asyncio.sleep(_SWITCH_RETRY_DELAY_S)
            # Cap the re-issue to the REMAINING original budget — and to NOTHING
            # ELSE (#2789): it is a full re-run of the user's turn on another
            # credential and earns the budget the turn was given. Computed from
            # the TURN clock (`turn_started_at`, never reset) AFTER the settle.
            elapsed_s = _turn_elapsed_seconds(state)
            retry_http_timeout = max(1.0, effective_timeout - elapsed_s)
            retry_agent_timeout = max(1, int(min(
                float(timeout_seconds or 600),
                retry_http_timeout - _AGENT_HTTP_SLACK_S,
            )))
            # #2789: attribute a terminal timeout against the budget that was
            # actually in force for THIS attempt.
            state.applied_timeout_seconds = retry_agent_timeout
            _log_retry_budget(
                agent_name, "subscription-switch", retry_agent_timeout, timeout_seconds,
                elapsed_s=elapsed_s,
            )
            retry_payload = {**payload, "timeout_seconds": retry_agent_timeout}
            retry_payload.pop("auth_override", None)
            override_body = walk.active.payload() if walk.active is not None else None
            if override_body:
                retry_payload["auth_override"] = override_body
            state.start_time = datetime.utcnow()
            response = await agent_post_with_retry(
                agent_name,
                "/api/task",
                retry_payload,
                max_retries=3,
                retry_delay=1.0,
                timeout=retry_http_timeout,
                execution_id=execution_id,  # #2433: in-flight proof-of-life
            )
            state.execution_time_ms = int((datetime.utcnow() - state.start_time).total_seconds() * 1000)
            logger.info(
                f"[TaskExecService] Agent {agent_name} post-switch re-issue "
                f"responded: HTTP {response.status_code} ({state.execution_time_ms}ms, "
                f"http_timeout={retry_http_timeout:.0f}s, "
                f"agent_timeout={retry_agent_timeout}s)"
            )

        # The attempt that came back is final for this loop. If it SERVED on a
        # trial credential, make that durable (one commit, one notification) and
        # re-point the row's SUB-004 attribution; a key-served turn is not a
        # subscription spend.
        # Every success goes through the commit — not only a walked one — because
        # a turn served on the baseline after earlier turns ran on the key is the
        # "returned to its subscription" transition (one Redis GET).
        if walk is not None:
            if response.status_code < 400:
                note_override_honoured(walk, response.headers)
                try:
                    await commit_subscription_walk(
                        walk, failure_kind=last_switch_kind or "rate_limit"
                    )
                except Exception as commit_err:  # noqa: BLE001
                    logger.error(f"[#3470] commit failed for '{agent_name}': {commit_err}")
                try:
                    served_on = walk.ran_on()
                    if execution_id and (
                        served_on[0] == "api_key"
                        or (served_on[1] and walk.committed and walk.committed.get("switched"))
                    ):
                        db.set_execution_subscription(execution_id, served_on[1])
                except Exception as attr_err:  # noqa: BLE001
                    logger.warning(f"[#3470] usage attribution update failed: {attr_err}")
            if walk.started:
                state.subscription_switch = walk.summary()

        return response

    async def _finalize_sync_response(
        self,
        *,
        agent_name: str,
        execution_id: Optional[str],
        activity_id: Optional[str],
        breaker_enabled: bool,
        message: str,
        triggered_by: str,
        response: httpx.Response,
        state: "_AttemptState",
    ) -> TaskExecutionResult:
        """Steps 5-7 of execute_task, synchronous path: raise_for_status,
        the #679 cancel cross-validation, the #1410 unresolved-slash-command
        guard, then the SUCCESS terminal — all applied through apply_result
        with release_slot=False (execute_task's finally owns the sync slot).
        An HTTP error status raises into execute_task's handlers, unchanged.
        """
        response.raise_for_status()

        response_data = response.json()
        metadata = response_data.get("metadata", {})

        # ---- #679 cancel cross-validation -----------------------------
        # A cancel-aware agent labels a SIGINT-graceful-exit-0 / SIGKILL→504
        # turn with status:"cancelled" in its 200 reply. The HTTP return code
        # alone can't distinguish that from a genuine success, so trust the
        # label: finalize CANCELLED via the shared applier (never a billable
        # SUCCESS row — defense-in-depth over the #671 CAS). An old agent
        # image omits `status` → .get() is None → the SUCCESS path below is
        # unchanged. release_slot=False: the `finally` owns the sync slot.
        if response_data.get("status") == "cancelled":
            cancelled_envelope = TerminalEnvelope(
                execution_id=execution_id,
                status=TaskExecutionStatus.CANCELLED,
                error="Execution cancelled by user",
                metadata=metadata,
                retry_count=state.retry_count,
                previous_attempt_cost=state.previous_attempt_cost,
            )
            return await self.apply_result(
                agent_name,
                cancelled_envelope,
                activity_id=activity_id,
                breaker_enabled=breaker_enabled,
                release_slot=False,
            )

        # ---- #1410: unresolved slash-command guard --------------------
        # A scheduled/triggered `/foo` whose skill is missing from the
        # container comes back as a successful $0 turn ("Unknown command:
        # /foo"). Left as SUCCESS it blends into legitimate skipped/$0 runs
        # and a dead agent function stays invisible. Finalize it as FAILED
        # (SKILL_NOT_FOUND) so it flows through the standard failure
        # observability (executions list, success-rate analytics, health)
        # and raise a best-effort operator alert. Not counted as AUTH, so
        # the dispatch breaker is untouched. (The #1083 fire-and-forget path
        # finalizes agent-side via the result callback and bypasses this
        # sync branch; it's default-OFF, so scheduled runs today are sync —
        # async coverage is a follow-up that needs the sent message threaded
        # into the terminal envelope.)
        unresolved_command = detect_unresolved_slash_command(
            message, response_data.get("response")
        )
        if unresolved_command:
            logger.warning(
                "[#1410] %s: command '%s' did not resolve to an installed "
                "skill (execution %s, triggered_by=%s) — recording FAILED",
                agent_name, unresolved_command, execution_id, triggered_by,
            )
            if triggered_by in _AUTONOMOUS_TRIGGERS:
                _spawn_bg(
                    _alert_skill_not_found(
                        agent_name, unresolved_command, execution_id, triggered_by
                    )
                )
            skill_not_found_envelope = TerminalEnvelope(
                execution_id=execution_id,
                status=TaskExecutionStatus.FAILED,
                error=(
                    f"Command '{unresolved_command}' did not resolve to an "
                    f"installed skill (agent runtime replied 'Unknown command')"
                ),
                error_code=TaskExecutionErrorCode.SKILL_NOT_FOUND,
                metadata=metadata,
                retry_count=state.retry_count,
                previous_attempt_cost=state.previous_attempt_cost,
                execution_time_ms=state.execution_time_ms,
            )
            return await self.apply_result(
                agent_name,
                skill_not_found_envelope,
                activity_id=activity_id,
                breaker_enabled=breaker_enabled,
                release_slot=False,
            )

        # ---- 5/6/7. Apply the SUCCESS terminal ------------------------
        # The terminal write + side-effects (sanitize, cost rollup, CAS,
        # activity completion, breaker reset) live in apply_result so the
        # sync path and the #1083 result-callback finalize identically.
        # release_slot=False: the `finally` below owns slot release on the
        # sync path (the coroutine holds the slot for the whole turn).
        success_envelope = TerminalEnvelope(
            execution_id=execution_id,
            status=TaskExecutionStatus.SUCCESS,
            response=response_data.get("response"),
            metadata=metadata,
            execution_log=response_data.get("execution_log"),
            session_id=response_data.get("session_id"),
            retry_count=state.retry_count,
            previous_attempt_cost=state.previous_attempt_cost,
            execution_time_ms=state.execution_time_ms,
            raw_response=response_data,
        )
        return await self.apply_result(
            agent_name,
            success_envelope,
            activity_id=activity_id,
            breaker_enabled=breaker_enabled,
            release_slot=False,
        )


    async def _handle_timeout(
        self,
        *,
        agent_name: str,
        execution_id: Optional[str],
        activity_id: Optional[str],
        timeout_seconds: Optional[int],
        state: "_AttemptState",
        exc: Optional[BaseException] = None,
    ) -> TaskExecutionResult:
        """execute_task's httpx.TimeoutException terminal (#61 orphan kill
        + #671/H4 CAS-gated FAILED write).

        #2106: the label comes from `_classify_timeout_failure` — a timeout
        raised long before the configured limit is an upstream cutoff, not a
        schedule timeout, and must not be recorded as one."""
        elapsed = int((datetime.utcnow() - state.start_time).total_seconds())
        # #2789: `state.start_time` is reset before an inline retry, so `elapsed`
        # measures the RETRY. Judge it against the retry's own budget — the #678
        # ceiling, or whatever the turn had left after a SUB-003 switch — or a
        # retry that ran its full allowance reads as an upstream cutoff against
        # an original limit it was never given. None on the first attempt.
        effective_limit = (
            state.applied_timeout_seconds
            if state.applied_timeout_seconds is not None
            else timeout_seconds
        )
        error_msg, error_code = _classify_timeout_failure(
            elapsed, effective_limit, exc=exc
        )
        logger.error(
            f"[TaskExecService] TIMEOUT on {agent_name} after {elapsed}s "
            f"(limit={effective_limit}s, configured={timeout_seconds}s): {error_msg}; "
            f"{masked_text(str(exc)) if exc is not None else ''}"
        )

        # Issue #61: Terminate the execution on the agent to prevent orphaned
        # Claude processes from accumulating. Best-effort — watchdog is safety net.
        await terminate_execution_on_agent(agent_name, execution_id)

        # #2887: this terminal is the BACKEND's — its HTTP read gave up before
        # the agent answered. Say so on the row: the agent's own 504 carries
        # the same first sentence, and without the note the two cannot be told
        # apart afterwards. Appended, so every reader keyed on the sentence
        # ("Task execution timed out after N seconds") still matches.
        # `is`, not `==`: the `@dataclass` on this fieldless str-Enum gives every
        # member an `__eq__` that is True for any two members (`NETWORK ==
        # TIMEOUT` is True; see the #1085 note in `apply_result`).
        if error_code is TaskExecutionErrorCode.TIMEOUT:
            error_msg = f"{error_msg}{BACKEND_TIMEOUT_NOTE}"

        # #671/H4: CAS-gate the terminal write (replaces the CANCELLED-only
        # check-then-act guard); complete the activity only if we won.
        won = await _write_terminal_and_gate(
            execution_id,
            activity_id,
            status=TaskExecutionStatus.FAILED,
            error=error_msg,
            agent_name=agent_name,  # #1578: emit agent.task.failed on won
        )
        # #2887: the agent is still tearing the turn down and will retain its
        # terminal, transcript included (#2944). Read it back in the background
        # and fill this row's empty columns. Only when this write is the row's
        # terminal; never on the turn's clock.
        # `is True`: a stand-in that is merely truthy must not start a read
        # against an agent.
        if won is True:
            from services import timeout_salvage
            # `state.start_time` is this ATTEMPT's start (reset before a retry):
            # a record the agent retained before it is an earlier attempt's.
            timeout_salvage.schedule(
                agent_name, execution_id,
                attempt_started_at=getattr(state, "start_time", None),
            )
        return TaskExecutionResult(
            execution_id=execution_id or "",
            status=TaskExecutionStatus.FAILED,
            response="",
            error=error_msg,
            error_code=error_code,
        )


    async def _handle_budget_exhausted(
        self,
        e: BackendAgentCallBudgetExhausted,
        *,
        agent_name: str,
        execution_id: Optional[str],
        activity_id: Optional[str],
    ) -> TaskExecutionResult:
        """execute_task's backend-call-budget terminal (#904 RC-1; #2433
        queued-cancel writes CANCELLED, not FAILED)."""
        # #904 RC-1: backend agent-call budget exhausted. Different
        # from a normal `httpx.HTTPError` because no Claude work
        # started — the rejection happened entirely inside the
        # backend's semaphore wait. SUB-003 must NOT fire (the
        # agent's subscription is irrelevant here), the execution
        # row should be marked FAILED with a clear message, and
        # the slot will be released by the outer `finally`.
        error_msg = str(e)
        # #2433: a cancel that landed while the call was parked in the
        # queue surfaces here too (subclass). Write CANCELLED ourselves —
        # not FAILED — so the row reads the same whichever writer wins the
        # CAS, this one or the terminate path's (which may still be a
        # couple of awaits away from its own CANCELLED write); the loser's
        # lost-CAS branch closes the activity in the standing state.
        cancelled = isinstance(e, BackendAgentCallCancelled)
        if cancelled:
            logger.info(
                f"[TaskExecService] Execution {execution_id} on {agent_name} was "
                f"cancelled while queued in the backend call queue — not dispatched"
            )
        else:
            logger.warning(
                f"[TaskExecService] Rejecting task on {agent_name} — backend "
                f"call budget exhausted: {error_msg}"
            )
        # #671/H4: CAS-gate the terminal write; complete the activity only
        # if we won.
        terminal = TaskExecutionStatus.CANCELLED if cancelled else TaskExecutionStatus.FAILED
        await _write_terminal_and_gate(
            execution_id,
            activity_id,
            status=terminal,
            error=error_msg,
            agent_name=agent_name,  # #1578: emit agent.task.failed on won
        )
        return TaskExecutionResult(
            execution_id=execution_id or "",
            status=terminal,
            response="",
            error=error_msg,
        )


    async def _handle_http_error(
        self,
        e: httpx.HTTPError,
        *,
        agent_name: str,
        execution_id: Optional[str],
        activity_id: Optional[str],
        breaker_enabled: bool,
        state: "_AttemptState",
    ) -> TaskExecutionResult:
        """execute_task's httpx.HTTPError terminal: salvage partial metadata
        (#678), SUB-003 auto-switch on 429/auth (guarded by the #792 one-shot
        flag in *state*), then FAILED through apply_result."""
        # #678: when the agent returns a structured dict detail (from
        # _classify_empty_result), salvage partial metadata onto the
        # failure row instead of writing null-everything. Shared extractor
        # (#792) so this handler and the pre-raise switch path read the body
        # identically.
        error_msg, partial_metadata, agent_execution_log = _extract_agent_error(
            getattr(e, "response", None), f"HTTP error: {type(e).__name__}"
        )
        # #3470: the walk's trail for the FAILED row — which credentials this
        # turn ran on and why it stopped — visible in the Executions view with
        # no schema change (the structured list rides the result + audit rows).
        # Appended at the envelope, AFTER the substring classifiers below have
        # read the agent's own text: the trail names failure kinds, and a
        # classifier must never match our wording.
        walk_trail = ""
        walk = state.subscription_walk
        if walk is not None and getattr(walk, "attempts", None):
            try:
                walk_trail = walk.trail_text()
            except Exception:  # noqa: BLE001 — wording must never break a terminal
                walk_trail = ""
        logger.error(f"[TaskExecService] Failed to execute task on {agent_name}: {error_msg}{walk_trail}")

        # SUB-003 (#441): Auto-switch on rate-limit (429) OR auth-class
        # failures (503 from agent server, or auth indicators in the error
        # text). Fire-and-forget under broad exception handling so a switch
        # error never masks the underlying execution failure.
        # #792 cascade guard: if the pre-raise path already attempted a switch
        # this execution (and its retry still failed into here), do NOT switch
        # again — a second switch would burn another rate-limit event and churn
        # to a third never-used subscription.
        agent_status_code = getattr(getattr(e, "response", None), "status_code", None)
        # #3012: Claude Code refused the model. An agent image older than #3012
        # answers that 503, which read as auth below and rotated the agent
        # through every subscription. No subscription can fix it — never switch.
        from services.failure_classifier import (
            is_model_rejection,
            is_model_source_refusal,
            is_prompt_too_long,
            is_turn_limit,
        )
        model_rejected = is_model_rejection(error_msg)
        # #3984 / #3849: a turn that hit its cap, or a prompt the API refused
        # for its length, fails the same way on every credential. The length
        # rejection answers 503 (zero tokens), so the status test below would
        # otherwise switch on it and code it AUTH for the dispatch breaker.
        credential_independent = is_turn_limit(error_msg) or is_prompt_too_long(error_msg)
        # trinity-enterprise#1176: a typed turn refusal carries free text (a
        # schedule's name, a creator's label) that `is_auth_failure` below
        # would read as an auth word. No credential changes a refusal.
        turn_refused = is_turn_refusal(getattr(e, "response", None))
        # trinity-enterprise#978: the agent could not ask the platform whose
        # turn it is (typed 502, or an older image's 503 that would read as
        # auth below). No credential changes that either.
        turn_unchecked = is_turn_check_unavailable_response(getattr(e, "response", None))
        # trinity-enterprise#1597: a managed model source refused the call. Its
        # sentence may carry any auth word and a 403/429/503 status rides in it;
        # no subscription or key changes it. Stored tagged, in the provider's
        # words, at once for every code (ruling T-9).
        source_refused = (
            is_model_source_refusal_response(getattr(e, "response", None))
            or is_model_source_refusal(error_msg)
        )
        if source_refused:
            error_msg = model_source_provider.refusal_row_text(agent_name, error_msg)
        if (
            not state.subscription_switch_attempted
            and not source_refused
            and not model_rejected
            and not credential_independent
            and not turn_refused
            and not turn_unchecked
        ):
            try:
                from services.subscription_auto_switch import (
                    handle_subscription_failure,
                    is_auth_failure,
                )
                if agent_status_code == 429:
                    await handle_subscription_failure(
                        agent_name=agent_name,
                        error_message=error_msg,
                        failure_kind="rate_limit",
                    )
                elif agent_status_code == 503 or is_auth_failure(error_msg):
                    await handle_subscription_failure(
                        agent_name=agent_name,
                        error_message=error_msg,
                        failure_kind="auth",
                    )
            except Exception as switch_err:
                logger.error(f"[SUB-003] Auto-switch check failed for '{agent_name}': {switch_err}")

        # Issue #285: Detect auth failures (HTTP 503 from agent server)
        # Return structured error code so callers can handle appropriately
        error_code = None
        if source_refused:
            logger.warning(f"[TaskExecService] Model source refused the call on {agent_name}: {error_msg[:200]}")
            error_code = TaskExecutionErrorCode.MODEL_SOURCE_REFUSED
        elif model_rejected:
            logger.warning(f"[TaskExecService] Model rejected on {agent_name}: {error_msg[:200]}")
            error_code = TaskExecutionErrorCode.MODEL_UNSUPPORTED
        elif turn_refused:
            # ent#926: the agent refused the turn for who it is for (a runtime
            # that cannot scope it). A refusal, not an outage or an auth fault.
            # Read from the typed body (ent#978 item 3): a bare 403 is not one.
            error_code = TaskExecutionErrorCode.TURN_REFUSED
        elif turn_unchecked:
            # ent#978: before the 503 → AUTH branch, which an older image's
            # answer would otherwise take (and the AUTH breaker count).
            logger.warning(f"[TaskExecService] Turn check unavailable on {agent_name}: {error_msg[:200]}")
            error_code = TaskExecutionErrorCode.TURN_CHECK_UNAVAILABLE
        elif agent_status_code == 422 and is_turn_limit(error_msg):
            # #3988: the turn stopped at its cap. Coded so the caller is told to
            # raise the cap or split the task, not that the agent is down. The
            # shape check stays: a request-validation 422 is not a turn limit.
            logger.warning(f"[TaskExecService] Turn limit reached on {agent_name}: {error_msg[:200]}")
            error_code = TaskExecutionErrorCode.MAX_TURNS
        elif agent_status_code == 503 and is_prompt_too_long(error_msg):
            logger.warning(f"[TaskExecService] Prompt too long on {agent_name}: {error_msg[:200]}")
            error_code = TaskExecutionErrorCode.AGENT_ERROR
        elif agent_status_code == 503:
            logger.warning(f"[TaskExecService] Auth failure detected on {agent_name}: {error_msg[:200]}")
            error_code = TaskExecutionErrorCode.AUTH
            # trinity-enterprise#1408: an agent on no Claude credential at all
            # is told what to do next, not only "Not logged in". Appended, so
            # every reader keyed on the agent's own prefix still matches.
            from services.subscription_service import no_credential_next_step
            next_step = await asyncio.to_thread(no_credential_next_step, agent_name)
            if next_step:
                error_msg = f"{error_msg} {next_step}"
        elif agent_status_code == 429:
            # #2638: a Claude subscription usage limit surfaces from the agent
            # as 429, not 503 — and this branch classified only 503, so the code
            # stayed None and every client-facing consumer fell through to the
            # generic "something went wrong". `BILLING` had NO assignment site
            # anywhere in the backend; it existed in the enum, in comments, and
            # in the portal's gate tuple, and nothing ever produced it. That is
            # why the half of this PR the title advertises — telling the person
            # their turn moved to another subscription — could not fire for the
            # symptom in the title: a Workspace turn is `triggered_by="public"`,
            # which is not async-eligible, so it takes THIS path.
            #
            # Safe downstream by construction: the dispatch breaker counts
            # `auth` only (#526 D10), so a quota 429 still cannot trip it. The
            # #1085 shared-cause governor DOES count `billing`, which is what it
            # was written for ("a fleet-wide Claude-API 429 storm") and has
            # never been reachable from the sync path until now; it is behind
            # `REDELIVERY_GOVERNOR_ENABLED`, default OFF.
            logger.warning(
                f"[TaskExecService] Usage limit detected on {agent_name}: {error_msg[:200]}"
            )
            error_code = TaskExecutionErrorCode.BILLING

        # #678 salvage + terminal write + side-effects live in apply_result.
        # The RAW partial_metadata and the pre-classified error_code are
        # passed through unchanged (classification stays producer-side, here);
        # apply_result sanitizes the metadata, derives salvage cost/context
        # (incl. the #678 R2 previous-attempt rollup), CAS-writes FAILED, and
        # gates the activity completion + AUTH breaker outcome on the win.
        # release_slot=False — the `finally` owns slot release on the sync path.
        failure_envelope = TerminalEnvelope(
            execution_id=execution_id,
            status=TaskExecutionStatus.FAILED,
            error=f"{error_msg}{walk_trail}",
            error_code=error_code,  # MODEL_UNSUPPORTED (#3012) / TURN_REFUSED / TURN_CHECK_UNAVAILABLE (ent#978) / AUTH (503) / BILLING (429, #2638) / MAX_TURNS (422, #3988) / None
            metadata=partial_metadata,
            # #1853: thread the agent's salvaged transcript + session id onto
            # the FAILED envelope so apply_result persists them (mirrors
            # SUCCESS). session_id was already UUID-validated agent-side; it
            # is re-sanitized with the rest of the metadata in apply_result.
            execution_log=agent_execution_log,
            session_id=partial_metadata.get("session_id"),
            retry_count=state.retry_count,
            previous_attempt_cost=state.previous_attempt_cost,
        )
        return await self.apply_result(
            agent_name,
            failure_envelope,
            activity_id=activity_id,
            breaker_enabled=breaker_enabled,
            release_slot=False,
        )


    async def apply_result(
        self,
        agent_name: str,
        envelope: "TerminalEnvelope",
        *,
        activity_id: Optional[str] = None,
        breaker_enabled: bool = False,
        release_slot: bool = False,
    ) -> TaskExecutionResult:
        """Apply a normalized terminal to an execution row and run its side
        effects (#1083). Shared by the inline sync path and the result-callback
        endpoint, so a sync turn and a fire-and-forget turn finalize identically.

        **CAS-gated side effects (Codex #1/#12):** the terminal write is an
        atomic compare-and-set (``db.update_execution_status`` → bool). EVERY
        side effect — completing the activity, recording the dispatch-breaker
        outcome, and releasing the capacity slot — runs ONLY when this writer won
        the CAS. A CAS-lost write (a replayed/late callback, or a turn superseded
        by a cancel/reaper) does nothing: no double activity close, no breaker
        churn, and critically no double slot release (``slot_service.release_slot``
        fires the BACKLOG-001 drain regardless of ZREM, so a replayed release
        would over-admit past ``max_parallel_tasks``).

        ``release_slot``: True for the callback path (it owns the lease, no
        ``finally`` to fall back on); False for the sync path (``execute_task``'s
        ``finally`` releases unconditionally — the coroutine owns the slot for the
        whole turn). Gating release on the CAS bool is what makes a duplicate
        callback safe.

        The two terminal styles differ on a lost CAS, preserving #671/H4:
        - SUCCESS (success-style): on lost CAS, reconcile to the persisted
          terminal — complete the activity FAILED ("superseded by …") and return
          a RECONCILED result, never report a billable success over a cancel.
        - FAILED (failure-style): on lost CAS, skip ALL side effects and return
          the FAILED result unchanged (the row keeps its real terminal).
        """
        capacity = get_capacity_manager()
        eid = envelope.execution_id
        metadata = envelope.metadata or {}

        # ent#279: read the staged-secret set ONCE per applier invocation. Empty
        # for every OSS install / turn that staged nothing -> `[]`, so the scrubs
        # below are no-ops (the seam's own falsy guards short-circuit). Both
        # branches reuse it -- apply_result runs exactly one of them.
        _staged = get_staged_values()

        # #4281: a schedule-backed run whose tier is not owner ran without the
        # shell. Rated once, before either branch: the record rides this
        # terminal write's `turn_integrity`, and the rating decides the
        # operator's alert once the write wins. Total: a rating that cannot be
        # computed gives no record and never changes the outcome.
        restricted_rating, restricted_turn = schedule_tier_alerts.run_restriction_by_id(
            db, agent_name, eid)

        if envelope.status == TaskExecutionStatus.SUCCESS:
            # ---- Success-style derivation (moved from execute_task step 5/6) ----
            # ent#279: identity-scrub the RAW agent fields BEFORE the sanitize/
            # dumps trio below, before truncation, before the CAS write, and
            # before the returned `raw_response` -- which the `/task` sync paths
            # persist into `idempotency_keys.response_snapshot` and replay to
            # duplicate-key callers for 24h. The pattern-based `sanitize_*` cannot
            # catch a prefixless value (a customer DB password). `execution_log`
            # is scrubbed here so the derived `tool_calls` (extract_tool_calls)
            # inherit the redaction too.
            if _staged:
                envelope.response = scrub_text(_staged, envelope.response)
                envelope.execution_log = scrub_obj(_staged, envelope.execution_log)
                envelope.raw_response = scrub_obj(_staged, envelope.raw_response)
            tool_calls_json = None
            execution_log_json = None
            exec_log = envelope.execution_log
            if isinstance(exec_log, list) and len(exec_log) > 0:
                try:
                    execution_log_json = json.dumps(exec_log)
                    execution_log_json = sanitize_execution_log(execution_log_json)
                    # #1741: `tool_calls` is a SUMMARY, not a second copy of the
                    # transcript. It used to be assigned `execution_log_json`
                    # verbatim, which made `tool_call_total` read 0 forever (every
                    # consumer looks for `{"tool": …}` entries, the transcript has
                    # envelope events) and left a transcript copy in a column the
                    # log-retention sweep never touched. `/api/task` — unlike
                    # `/api/chat` — sends no `execution_log_simplified`, so derive
                    # it here: that works on every agent image with no rebuild.
                    tool_calls = extract_tool_calls(exec_log)
                    tool_calls_json = (
                        sanitize_execution_log(json.dumps(tool_calls)) if tool_calls else None
                    )
                except Exception as e:
                    logger.error(
                        f"[TaskExecService] Failed to serialize execution_log for {eid}: {e}"
                    )

            record = opencode_run_record.record_for(db, agent_name, metadata)
            sanitized_resp = sanitize_response(envelope.response)

            # #2467: derive turn-integrity flags (background tasks killed at
            # CLI exit + the waited-path pending count) from the transcript at
            # write time — the kill events already ride execution_log on every
            # deployed agent image, so this needs no rebuild (#1741 precedent).
            # Scan + notice live in the execution_integrity leaf; both are None
            # on a healthy run, keeping the happy path byte-identical. The leaf
            # is total by contract, but a raise here would record a BILLED
            # success as FAILED — the exact harm class #2467 fights — so belt
            # it like the execution_log serialization above.
            try:
                turn_integrity_json, killed_notice = derive_turn_integrity(
                    exec_log, metadata
                )
            except Exception as e:  # noqa: BLE001
                logger.error(
                    f"[TaskExecService] turn-integrity derivation failed for {eid}: {e}"
                )
                turn_integrity_json, killed_notice = None, None
            try:
                # #4281: the restriction record sits beside the #2467 keys in
                # one object, and survives a #2467 derivation that failed.
                turn_integrity_json = with_restricted_turn(turn_integrity_json, restricted_turn)
                # Transcript-derived JSON passes the same sanitizer as its
                # siblings execution_log_json / tool_calls_json above — the
                # leaf's charset whitelist is the primary control, this is the
                # boundary-consistency belt.
                if turn_integrity_json:
                    turn_integrity_json = sanitize_execution_log(turn_integrity_json)
            except Exception as e:  # noqa: BLE001
                logger.error(
                    f"[TaskExecService] turn-integrity serialization failed for {eid}: {e}"
                )
                turn_integrity_json = None
            if killed_notice:
                sanitized_resp = (
                    f"{killed_notice}\n\n{sanitized_resp}"
                    if sanitized_resp
                    else killed_notice
                )
            # claude_session_id falls back to metadata (the persisted column); the
            # activity-detail session_id below uses the raw envelope.session_id to
            # preserve the prior `response_data.get("session_id")` semantics.
            claude_session_id = envelope.session_id or metadata.get("session_id")

            compact_events = metadata.get("compact_events") or []
            compact_metadata_json = json.dumps(compact_events) if compact_events else None

            # #678 R2: roll the failed first attempt's cost into the terminal
            # write. previous_attempt_cost is 0.0 when no retry fired.
            retry_cost = metadata.get("cost_usd")
            if envelope.previous_attempt_cost > 0:
                base = retry_cost if isinstance(retry_cost, (int, float)) else 0.0
                total_cost: Optional[float] = base + envelope.previous_attempt_cost
            else:
                total_cost = retry_cost

            won = True
            if eid:
                won = db.update_execution_status(
                    execution_id=eid,
                    status=TaskExecutionStatus.SUCCESS,
                    result=ExecutionResult(
                        response=sanitized_resp,
                        context_used=record.context_used,
                        context_max=record.context_max,
                        model_used=record.model_used,
                        cost=total_cost,
                        tool_calls=tool_calls_json,
                        execution_log=execution_log_json,
                        claude_session_id=claude_session_id,
                        compact_metadata=compact_metadata_json,
                        retry_count=envelope.retry_count or None,
                        turn_integrity=turn_integrity_json,
                        # #3589: the producer's terminal instant (the watchdog
                        # claim's `retained_at`); None = the writer stamps now.
                        completed_at=envelope.completed_at,
                    ),
                )
                if not won:
                    # #671/H4: SUCCESS lost the CAS — only to a CANCELLED row.
                    # Reconcile; never report a billable success over a cancel.
                    reconciled = db.get_execution(eid)
                    reconciled_status = (
                        reconciled.status if reconciled else TaskExecutionStatus.FAILED
                    )
                    logger.warning(
                        "[TaskExecService] SUCCESS write lost CAS for %s — row is "
                        "%s; reconciling, not reporting success",
                        eid,
                        reconciled_status,
                    )
                    if activity_id:
                        # #1332: the row this SUCCESS lost to is terminal
                        # (typically CANCELLED) — close the activity in its
                        # actual state so a cancel doesn't read as FAILED.
                        await activity_service.complete_activity(
                            activity_id=activity_id,
                            status=activity_state_for_terminal(reconciled_status),
                            error=f"superseded by {reconciled_status}",
                        )
                    return TaskExecutionResult(
                        execution_id=eid,
                        status=reconciled_status,
                        response="",
                        error_code=TaskExecutionErrorCode.RECONCILED,
                    )

            # ---- Won (or no row): success side effects ----
            if activity_id:
                await activity_service.complete_activity(
                    activity_id=activity_id,
                    status=ActivityState.COMPLETED,
                    completed_at=envelope.completed_at,  # #3589, same instant as the row
                    details={
                        "session_id": envelope.session_id,
                        "cost_usd": total_cost,
                        "execution_time_ms": envelope.execution_time_ms,
                        "tool_count": len(exec_log) if isinstance(exec_log, list) else 0,
                        "response_preview": (sanitized_resp or "")[:200],
                    },
                )
            await _record_dispatch_terminal(agent_name, breaker_enabled, None)
            if release_slot and eid:
                await capacity.release(agent_name, eid)
            # trinity-enterprise#69: post-CAS-win budget check, backgrounded
            # AFTER slot release so a discard can never wedge the finalizer.
            _spawn_bg(_maybe_discard_exhausted_ephemeral(agent_name))
            # #1578: fire the deterministic completion event on the CAS-won branch
            # only (a lost CAS reconciles above and never reaches here — no
            # double-wake). Fire-and-forget + fail-open — never affects the
            # billed terminal.
            event_dispatch_service.spawn_task_terminal_event(
                agent_name,
                eid,
                terminal_status=TaskExecutionStatus.SUCCESS,
                summary_or_error=sanitized_resp,
                duration_ms=envelope.execution_time_ms,
                cost=total_cost,
            )
            # ent#224: report the finished job back to its originating Slack
            # channel/thread (no-op unless the context was inherited).
            channel_completion_report.spawn_completion_report(
                execution_id=eid,
                agent_name=agent_name,
                status="success",
                summary_or_error=sanitized_resp,
            )
            # #4281: decide the creator's alert again, from their LIVE schedules,
            # so a run that ends after its schedule was disabled files nothing.
            schedule_tier_alerts.after_run(agent_name, restricted_rating)

            return TaskExecutionResult(
                execution_id=eid or "",
                status=TaskExecutionStatus.SUCCESS,
                response=sanitized_resp or "",
                cost=total_cost,
                context_used=record.context_used,
                context_max=record.context_max,
                session_id=claude_session_id,
                execution_log=execution_log_json,
                raw_response=envelope.raw_response,
            )

        # ---- Failure-style derivation (moved from execute_task httpx branch) ----
        # ent#279: scrub the failure message at the TOP of the branch, before it
        # is persisted (the CAS write below), fanned out to the activity, the
        # #1578 completion event, and the ent#265 channel report, and returned in
        # the TaskExecutionResult -- an agent-reported error can embed a fetched
        # secret.
        if _staged:
            envelope.error = scrub_text(_staged, envelope.error)
        # #678 salvage: surface what telemetry the agent captured before it
        # wedged. Sanitize the partial metadata as defense-in-depth.
        partial_metadata = sanitize_dict(metadata) if metadata else {}
        salvage_cost_raw = partial_metadata.get("cost_usd") if partial_metadata else None
        salvage = (opencode_run_record.record_for(db, agent_name, partial_metadata)
                   if partial_metadata else opencode_run_record.NOTHING)
        if envelope.previous_attempt_cost > 0:
            base = salvage_cost_raw if isinstance(salvage_cost_raw, (int, float)) else 0.0
            salvage_cost: Optional[float] = base + envelope.previous_attempt_cost
        else:
            salvage_cost = salvage_cost_raw

        # #1853: persist the transcript + session id onto the FAILED row, mirroring
        # the SUCCESS branch above. The agent's structured error_during_execution
        # (502) / timeout (504) body now carries `execution_log` = the raw
        # stream-json transcript; sanitize it with the SAME sanitize_execution_log
        # the SUCCESS branch uses (defense-in-depth redaction at the backend
        # applier), and derive the #1741 tool_calls SUMMARY (never a second copy
        # of the transcript). None (a bare-string old-image body) leaves both
        # columns null = today.
        # ent#279: identity-scrub the salvaged transcript BEFORE the pattern pass,
        # mirroring the SUCCESS branch — a fetched secret with no known prefix
        # escapes sanitize_execution_log, and the #1741 tool_calls summary is
        # derived from this same object.
        if _staged and isinstance(envelope.execution_log, list):
            envelope.execution_log = scrub_obj(_staged, envelope.execution_log)
        exec_log = envelope.execution_log
        salvage_execution_log_json = None
        salvage_tool_calls_json = None
        if isinstance(exec_log, list) and len(exec_log) > 0:
            try:
                salvage_execution_log_json = sanitize_execution_log(json.dumps(exec_log))
                salvage_tool_calls = extract_tool_calls(exec_log)
                salvage_tool_calls_json = (
                    sanitize_execution_log(json.dumps(salvage_tool_calls))
                    if salvage_tool_calls
                    else None
                )
            except Exception as e:
                logger.error(
                    f"[TaskExecService] Failed to serialize FAILED execution_log for {eid}: {e}"
                )
        # claude_session_id: the envelope's id (UUID-validated agent-side) wins,
        # else the salvaged metadata session_id.
        salvage_session_id = envelope.session_id or (
            partial_metadata.get("session_id") if partial_metadata else None
        )

        won = True
        if eid:
            won = db.update_execution_status(
                execution_id=eid,
                # #679: honor envelope.status so this non-success applier also
                # finalizes CANCELLED (and any future non-success terminal). A
                # no-op for every current caller — all still pass FAILED.
                status=envelope.status,
                result=ExecutionResult(
                    error=envelope.error,
                    cost=salvage_cost,
                    context_used=salvage.context_used,
                    context_max=salvage.context_max,
                    model_used=salvage.model_used,
                    # #1853: mirror SUCCESS — persist the sanitized transcript, the
                    # tool_calls summary, and the session id so the failing row is
                    # diagnosable via the same API as a successful one.
                    execution_log=salvage_execution_log_json,
                    tool_calls=salvage_tool_calls_json,
                    claude_session_id=salvage_session_id,
                    retry_count=envelope.retry_count or None,
                    # #4281: None (an owner-tier or non-schedule run) keeps the column.
                    turn_integrity=_restricted_turn_json(eid, restricted_turn),
                    completed_at=envelope.completed_at,  # #3589
                ),
            )
        # #671/H4: complete the activity, record the AUTH breaker outcome, and
        # release the slot ONLY if this writer won the CAS.
        if won and activity_id:
            # #1332: map the persisted terminal to its activity state so a
            # CANCELLED envelope closes the dispatch activity as CANCELLED, not
            # FAILED (Path A — agent self-reports a cancelled terminal).
            await activity_service.complete_activity(
                activity_id=activity_id,
                status=activity_state_for_terminal(envelope.status),
                error=envelope.error,
                completed_at=envelope.completed_at,  # #3589, same instant as the row
            )
        # Compare by ``.value``, NOT by enum-member equality — ``@dataclass`` on
        # the fieldless ``TaskExecutionErrorCode`` str-Enum gives every member a
        # zero-field dataclass ``__eq__`` that returns True for ANY two members
        # (verified: ``BILLING == AUTH`` and even ``TIMEOUT == AUTH`` are True).
        # A direct ``== TaskExecutionErrorCode.AUTH`` therefore misfires for every
        # non-None code that reaches this applier (e.g. a 504→TIMEOUT or, since
        # #1085, a 429→BILLING async callback), wrongly tripping the AUTH dispatch
        # breaker. Value-compare is correct regardless of the quirk. (#1085)
        _ec_value = envelope.error_code.value if envelope.error_code is not None else None
        # #526 D10: AUTH-only counting — a non-auth failure never touches the
        # breaker (None would falsely reset it).
        if won and _ec_value == "auth":
            await _record_dispatch_terminal(
                agent_name, breaker_enabled, TaskExecutionErrorCode.AUTH
            )
        # #1085: feed the shared-cause detector. Gated on the CAS `won` bool so a
        # replayed/late callback never double-counts, and on the master flag so
        # the governor is fully inert when disabled. AUTH/BILLING are the
        # fleet-correlated codes (expired platform key, Claude-API 429 storm).
        if won and _ec_value in ("auth", "billing"):
            try:
                import config

                if config.REDELIVERY_GOVERNOR_ENABLED:
                    from services.redelivery_governor import get_redelivery_governor

                    get_redelivery_governor().record_terminal_failure(
                        agent_name, _ec_value
                    )
            except Exception:  # noqa: BLE001 — detection is best-effort, never blocks a terminal
                logger.debug("[#1085] governor record skipped", exc_info=True)
        if won and release_slot and eid:
            await capacity.release(agent_name, eid)
        if won:
            # trinity-enterprise#69: failed/cancelled terminals consume budget
            # too — same backgrounded post-release hook as the success branch.
            _spawn_bg(_maybe_discard_exhausted_ephemeral(agent_name))
            # #1578: fire agent.task.failed on the CAS-won branch only. The
            # persisted status (FAILED or CANCELLED, #679) is carried in the
            # event payload; a lost CAS skips all side effects (no emit).
            event_dispatch_service.spawn_task_terminal_event(
                agent_name,
                eid,
                terminal_status=envelope.status,
                summary_or_error=envelope.error,
                duration_ms=envelope.execution_time_ms,
                cost=salvage_cost,
            )
            # ent#265 (D3): report the failure terminal back to its originating
            # channel too — this applier is the path agent-reported failure
            # envelopes take (HTTP-error terminals, async-callback failures),
            # i.e. the most common delegated-failure shape, and it previously
            # emitted the #1578 event but never the channel report (AC#2 gap;
            # also fixes the shipped Slack leg). CANCELLED envelopes (#679)
            # report too — uniform with _write_terminal_and_gate, which already
            # reports cancels. CAS-won branch only; fire-and-forget + fail-open.
            channel_completion_report.spawn_completion_report(
                execution_id=eid,
                agent_name=agent_name,
                status=str(getattr(envelope.status, "value", envelope.status)),
                summary_or_error=envelope.error,
            )
            # #4281: as on the success branch.
            schedule_tier_alerts.after_run(agent_name, restricted_rating)

        return TaskExecutionResult(
            execution_id=eid or "",
            # #679: mirror the persisted status (CANCELLED for a cancel terminal,
            # FAILED otherwise) so callers branch on the real outcome.
            status=envelope.status,
            response="",
            error=envelope.error,
            error_code=envelope.error_code,
            cost=salvage_cost,
            context_used=salvage.context_used,
            context_max=salvage.context_max,
        )


# ---------------------------------------------------------------------------
# Global singleton
# ---------------------------------------------------------------------------

_task_execution_service: Optional[TaskExecutionService] = None


def get_task_execution_service() -> TaskExecutionService:
    """Get the global TaskExecutionService instance."""
    global _task_execution_service
    if _task_execution_service is None:
        _task_execution_service = TaskExecutionService()
    return _task_execution_service
