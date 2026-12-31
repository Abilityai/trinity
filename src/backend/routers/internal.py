"""
Internal endpoints with shared-secret authentication (C-003).

These endpoints are called by:
- Agent containers on the Docker network to communicate back to the backend
- Dedicated scheduler service (trinity-scheduler) for task execution

Security: Requires X-Internal-Secret header matching INTERNAL_API_SECRET env var.
Falls back to SECRET_KEY if INTERNAL_API_SECRET is not set.
"""
import asyncio
import os
import hmac
import re
from fastapi import APIRouter, HTTPException, Depends, Request, Header
from typing import Optional, Dict
import logging

from database import db
from models import (
    InternalAuditRequest,
    InternalPreCheckRequest,
    InternalScheduleRetryDroppedRequest,
    InternalTaskExecutionRequest,
    PullTaskResultRequest,
    TaskExecutionStatus,
    ValidateExecutionRequest,
)
from services import execution_attribution  # ent#1105
from services.activity_service import activity_service
from services.task_execution_service import get_task_execution_service, settle_cancelled_dispatch
from services.skill_gate_errors import SkillGateError
from services.platform_audit_service import platform_audit_service, AuditEventType
from services import (
    heartbeat_service, idempotency_service, schedule_seat_memory, schedule_tier_alerts,
    schedule_workspace_delivery,
)
from services.runtime_secret_scrub import get_staged_values, scrub_text
from utils.credential_sanitizer import redact_url_userinfo, sanitize_text
from db.write_params import ExecutionResult

logger = logging.getLogger(__name__)


def _get_internal_secret() -> str:
    """Get the internal API shared secret."""
    from config import SECRET_KEY
    return os.getenv("INTERNAL_API_SECRET") or SECRET_KEY


def _internal_secret_valid(request: Request) -> bool:
    """True iff a valid ``X-Internal-Secret`` header is present (the trusted
    backend / scheduler path). Constant-time compare; missing/empty ⇒ False."""
    secret = _get_internal_secret()
    provided = request.headers.get("X-Internal-Secret", "")
    return bool(provided) and hmac.compare_digest(provided, secret)


async def verify_internal_secret(request: Request):
    """
    Dependency to verify internal API shared secret (C-003).

    Checks the X-Internal-Secret header against the configured secret. This is
    the blanket gate for every backend-only internal endpoint. The two pull
    seams (``pull_router`` below) deliberately do NOT use it — they additionally
    accept the calling agent's OWN scoped MCP key, so the master secret never has
    to reach an agent container.
    """
    if not _internal_secret_valid(request):
        logger.warning(f"Internal API request rejected: invalid or missing X-Internal-Secret from {request.client.host}")
        raise HTTPException(
            status_code=403,
            detail="Invalid or missing internal API secret"
        )


router = APIRouter(
    prefix="/api/internal",
    tags=["internal"],
    dependencies=[Depends(verify_internal_secret)],
)

# Pull / work-stealing seams (#1081 Phase 2) live on their OWN router with NO
# blanket internal-secret dependency, so each can accept EITHER the internal
# secret (trusted backend) OR the calling agent's own agent-scoped MCP key. The
# master internal secret is therefore never required by — and never injected
# into — a pilot agent (least-privilege, #307/#1159). A compromised pilot can
# only ever claim/report for ITSELF, never reach the other /api/internal/*
# endpoints (which stay strictly internal-secret gated on ``router`` above).
pull_router = APIRouter(prefix="/api/internal", tags=["internal"])

_PULL_AUTH_DENIED = (
    "Pull seam requires a valid X-Internal-Secret or the agent's own MCP key"
)


def _validated_agent_key(request: Request) -> Optional[Dict]:
    """Validate a ``Bearer`` MCP key WITHOUT amplifying usage (the pull poll is
    high-frequency, like the heartbeat — #307). Returns the validation dict, or
    None when there is no Bearer token / the key is invalid."""
    auth_header = request.headers.get("Authorization", "")
    if not auth_header.startswith("Bearer "):
        return None
    return db.validate_mcp_api_key(auth_header[7:], track_usage=False)


def _pull_authorized(request: Request, agent_name: str) -> bool:
    """Dual-auth predicate for a pull seam bound to ``agent_name``: the trusted
    backend (valid internal secret) OR the agent's OWN agent-scoped MCP key,
    reusing ``heartbeat_service.authorize_heartbeat`` (the same "an agent may act
    only on itself" rule that gates the heartbeat + #1083 callback). The
    system agent's own system-scoped key qualifies for its own name (#3814).
    A user or mismatched key ⇒ False (caller raises 403)."""
    if _internal_secret_valid(request):
        return True
    # #1081 B1: the agent-key (worker) path is additionally gated on the pilot
    # allowlist — the single on/off switch is a CONSUMER backstop, not only a
    # producer-injection gate. A de-piloted agent whose worker is still running
    # (stale baked env / in-flight poll before recreate) is refused here even
    # with a valid scoped key, so rollback takes effect on backend restart rather
    # than only after a container recreate. The trusted-backend (internal-secret)
    # path is unchanged.
    from services.pull_pilot import is_pull_pilot_agent
    if not is_pull_pilot_agent(agent_name):
        return False
    return heartbeat_service.authorize_heartbeat(_validated_agent_key(request), agent_name)


_CLAIM_DENIED_NOTED: set = set()

# The Docker container-naming shape `sanitize_agent_name` (utils/helpers.py)
# produces: lowercase, alphanumeric first character, then `[a-z0-9_.-]`. Every
# stored agent name has passed through it, so a name that does not match it
# cannot be one — and must never become a Redis key or a log component.
_AGENT_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,62}")


def _note_claim_denied(agent_name: str, validation: Optional[Dict]) -> None:
    """Count a refused `/next-task` claim for this agent (#4257).

    Gated on what the request PROVED, never on the refusal itself. The branch
    this hangs off is reached before any credential is read (`_pull_authorized`
    answers False for a non-pilot name first), so an unauthenticated caller
    could otherwise mint a 24 h Redis key, an unbounded in-process set entry and
    a WARNING line per name of its choosing. ``validation`` is the caller's
    already-validated MCP key; the counter runs only when it is the agent's OWN
    key (``heartbeat_service.authorize_heartbeat`` — the same self-binding rule
    that gates the seam), which is exactly the case the diagnostic exists for: a
    live worker holding a valid key that the pilot allowlist now turns away.
    The name is additionally shape-checked before it is used as a key or a log
    argument, so nothing attacker-shaped reaches Redis or the log pipeline.

    Best-effort: a Redis failure must never change the answer the caller gets,
    and the counter is observability only. The WARNING is once per agent per
    process — the refusal repeats every poll (≤15 s), and a log line per poll
    would bury the one thing worth reading.
    """
    if not heartbeat_service.authorize_heartbeat(validation, agent_name):
        return
    if not _AGENT_NAME_RE.fullmatch(agent_name):
        return
    try:
        from services.pull_pilot import (
            PULL_CLAIM_DENIED_KEY_PREFIX,
            PULL_CLAIM_DENIED_TTL_SECONDS,
        )
        from services.slot_service import get_slot_service

        key = f"{PULL_CLAIM_DENIED_KEY_PREFIX}{agent_name}"
        redis = get_slot_service().redis
        redis.incr(key)
        redis.expire(key, PULL_CLAIM_DENIED_TTL_SECONDS)
    except Exception:  # noqa: BLE001
        logger.debug("[#4257] could not count a denied claim for %s",
                     agent_name, exc_info=True)
    if agent_name not in _CLAIM_DENIED_NOTED:
        _CLAIM_DENIED_NOTED.add(agent_name)
        logger.warning(
            "[#4257] refusing pull claims for '%s' — it is not in "
            "PULL_MODE_PILOT_AGENTS, or its key does not authorize it. Its "
            "queued rows will not move until this agrees with the container's "
            "TRINITY_PULL_MODE (logged once per process)",
            agent_name,
        )


# =============================================================================
# Pull / work-stealing coordination (#1081 Phase 2)
# =============================================================================
#
# Two internal seams for the pull coordination model
# (MESSAGE_ENVELOPE_SCHEMA.md §3), on ``pull_router`` with DUAL auth (see
# ``_pull_authorized``): a valid X-Internal-Secret OR the calling agent's own
# agent-scoped MCP key. This keeps the master internal secret out of agent
# containers (#307/#1159) — a compromised pilot can only ever claim/report for
# ITSELF. All policy lives in services/pull_coordination_service.py; the atomic
# claim + CAS terminal write live in db/schedules.py (Invariant #1).


@pull_router.get("/next-task")
async def internal_next_task(request: Request, agent_name: str, worker_id: str):
    """Atomically claim the oldest queued task for a worker (§3.1).

    Auth (dual): a valid ``X-Internal-Secret`` (trusted backend) OR the agent's
    own agent-scoped MCP key bound to ``agent_name`` — an agent may only claim
    its OWN queue. A user or mismatched key → 403 (the system agent's key qualifies for its own name only, #3814).

    Query params: ``agent_name`` + ``worker_id``. On success returns the §3.1
    claim response (envelope frame + lease metadata). When the queue is empty it
    returns the §3.2 empty-claim control response (200 ``{"envelope": null}`` —
    the doc leaves 204-vs-empty-200 an implementation choice; empty-200 is
    chosen so a drained poll and a real claim are one unambiguous 200 shape).
    """
    if not _pull_authorized(request, agent_name):
        # #4257: the backend is the party that ISSUED this refusal, and the
        # worker swallows it — `pull_worker._claim_once` treats any non-200 as
        # "queue empty" and goes back to sleep. So a disagreement between
        # `PULL_MODE_PILOT_AGENTS` here and the container's `TRINITY_PULL_MODE`
        # parks every row silently, with a live pool that B-08 reads as healthy.
        # Count it where it happens, so the stall alert can say "alive and being
        # turned away" rather than only "nothing has run". The counter is gated
        # on the caller's own validated key inside `_note_claim_denied` — the
        # refusal alone proves nothing about who asked.
        _note_claim_denied(agent_name, _validated_agent_key(request))
        raise HTTPException(status_code=403, detail=_PULL_AUTH_DENIED)

    from services import pull_coordination_service

    claim = pull_coordination_service.claim_next_task(agent_name, worker_id)
    if claim is None:
        # §3.2 — no work available.
        return {"envelope": None}
    await pull_coordination_service.open_claim_activity(claim["execution_id"])
    return claim


@pull_router.post("/tasks/{execution_id}/result")
async def internal_task_result(
    request: Request,
    execution_id: str,
    payload: PullTaskResultRequest,
    idempotency_key: Optional[str] = Header(None),
):
    """CAS-apply a worker's terminal result (§3.3 → §3.4).

    Auth (dual): a valid ``X-Internal-Secret`` (trusted backend) OR the agent's
    own agent-scoped MCP key that OWNS the target execution (its bound
    ``agent_name`` must equal the execution's) — an agent may only report results
    for its OWN executions. This ownership gate is IN ADDITION to the
    ``claim_token`` CAS below (which independently blocks a stale/wrong-token
    write). A user or unbound key → 403; an unknown OR not-owned execution
    → a **uniform 404** (self-uniform enumeration-safety, Invariant #186 — a
    404/403 split would leak the existence of another agent's execution id).

    The result payload (``reply`` §2.4) + the ``claim_token`` from the §3.1 claim
    response. The terminal write is a single atomic compare-and-set carrying BOTH
    the status precondition (#1082 status-as-projection) and the ``claim_token``
    match, so a stale / duplicate / wrong-token POST can never clobber a terminal
    row. ``Idempotency-Key`` is accepted for trigger-boundary consistency
    (Invariant #18) but dedup is the CAS itself — we do not double-implement a
    second dedup layer.

    Responses (§3.4): 200 ``{applied: true}`` · 200 ``{replayed: true}`` (an
    authoritative terminal already exists — never double-applied) · 404 (unknown
    execution) · 409 (row not claimable under this token).
    """
    # Dual-auth. The trusted-backend path (internal secret) skips the ownership
    # check; the agent path requires the scoped key to OWN this execution.
    if not _internal_secret_valid(request):
        key = _validated_agent_key(request)
        # A key that cannot act for its OWN bound name (user, connector, an
        # unbound system key) is refused before any lookup (#3814).
        if not (key and heartbeat_service.authorize_heartbeat(key, key.get("agent_name"))):
            raise HTTPException(status_code=403, detail=_PULL_AUTH_DENIED)
        execution = db.get_execution(execution_id)
        if execution is None or not heartbeat_service.authorize_heartbeat(
            key, execution.agent_name
        ):
            # Uniform 404 for BOTH a missing AND a not-owned execution — never a
            # 404/403 split, which would leak the existence of another agent's
            # execution id (self-uniform enumeration-safety, Invariant #186).
            # Mirrors the #1083 callback (routers/agents.py::agent_execution_result).
            raise HTTPException(status_code=404, detail="Execution not found")

    from services import pull_coordination_service

    outcome = await pull_coordination_service.handle_task_result(
        execution_id,
        payload.claim_token,
        status=payload.status,
        content=payload.content,
        error_code=payload.error_code,
        cost=payload.cost,
        tokens=payload.tokens,
        session_id=payload.session_id,
        execution_log=payload.execution_log,
        metadata=payload.metadata,
    )

    if outcome.kind == "retry":
        # #3487: the turn was refused on a credential and the pool has another
        # one — run it again under the same claim (the new token is in here).
        return {"applied": False, "retry": outcome.retry}
    if outcome.kind == "applied":
        return {"applied": True, "status": outcome.status}
    if outcome.kind == "replayed":
        return {"replayed": True, "status": outcome.status}
    if outcome.kind == "not_found":
        raise HTTPException(status_code=404, detail="Execution not found")
    # conflict — row left `claimed`/RUNNING under a different (or no) token.
    raise HTTPException(
        status_code=409,
        detail="Execution not claimable under this claim_token (stale or wrong worker)",
    )


# ---------------------------------------------------------------------------
# Scheduler pre-check (#454, SCHED-COND-001)
# ---------------------------------------------------------------------------


@router.post("/agents/{agent_name}/pre-check")
async def internal_agent_pre_check(
    agent_name: str, body: Optional[InternalPreCheckRequest] = None
):
    """Run the agent's optional pre-check hook (SCHED-COND-001 / #454).

    Thin passthrough — all logic lives in
    ``services/pre_check_service.py`` (Invariant #1: Router → Service
    → DB). See that module for the full contract. The optional body names
    the schedule being gated (#3966); without it the hook runs as before.
    """
    from services.pre_check_service import run_pre_check, AgentNotFound

    schedule = body.model_dump(exclude_none=True) if body else {}
    try:
        return await run_pre_check(agent_name, **schedule)
    except AgentNotFound:
        raise HTTPException(status_code=404, detail="Agent not found")


@router.get("/agents/{agent_name}/brief-readiness")
async def internal_agent_brief_readiness(agent_name: str):
    """Whether a companion's cron seat brief may fire (trinity-enterprise#689).

    Asked by the scheduler's readiness gate, beside the #454 pre-check, only for
    a `triggered_by="schedule"` run that delivers to a Workspace seat. Thin
    passthrough — the rule lives in `services/role_readiness_gate.py`. The
    scheduler fails open on anything but a 200 with `fire: false`.
    """
    from services.role_readiness_gate import AgentNotFound, brief_readiness

    try:
        verdict = await brief_readiness(agent_name)
    except AgentNotFound:
        raise HTTPException(status_code=404, detail="Agent not found")
    return {"agent_name": agent_name, "fire": verdict.fire, "reason": verdict.reason, "basis": verdict.basis}


@router.get("/agents/{agent_name}/run-state")
async def internal_agent_run_state(agent_name: str):
    """Whether new work can reach ``agent_name`` (abilityai/trinity#4891).

    Asked by the scheduler before a cron fire creates an execution row: it
    has no Docker client, and without this a fire for a stopped agent became a
    running row that failed with ConnectError. Thin passthrough over `services/agent_run_state.py`, the check every other
    start path uses. ``state`` is running | starting | stopped | unknown; the
    scheduler acts only on ``stopped`` and fails open on everything else.
    """
    from services import agent_run_state

    verdict = await asyncio.to_thread(agent_run_state.run_state, agent_name)
    return {"agent_name": agent_name, "state": verdict.state, "detail": verdict.detail}


@router.post("/agents/{agent_name}/restart")
async def internal_agent_restart(agent_name: str, request: Request):
    """Stop, then cold-start one agent (abilityai/trinity#5450).

    For an operator with host access and no admin login, for example to move an
    agent onto a new base image after an upgrade. Thin passthrough; the refusals
    and the audit entry live in `services/fleet_ops_service.py`.
    """
    from services.fleet_ops_service import restart_agent_for_operator

    return await restart_agent_for_operator(agent_name, request)


# =============================================================================
# Task Execution Endpoint (for dedicated scheduler)
# =============================================================================


def _schedule_context_from(request: "InternalTaskExecutionRequest") -> Optional[Dict]:
    """Build the schedule_context dict passed to TaskExecutionService, or None."""
    if not (request.schedule_name or request.schedule_cron or request.schedule_next_run):
        return None
    return {
        "name": request.schedule_name,
        "cron": request.schedule_cron,
        "next_run": request.schedule_next_run,
    }


@router.post("/execute-task")
async def execute_task_internal(
    request: InternalTaskExecutionRequest,
    idempotency_key: Optional[str] = Header(None),
):
    """
    Execute a task via the unified TaskExecutionService.

    Called by the dedicated scheduler for cron-triggered and manually-triggered
    schedule executions. Routes through the same code path as authenticated
    /task and public chat endpoints, ensuring consistent slot management,
    activity tracking, credential sanitization, and dashboard visibility.

    The scheduler creates the execution record before calling this endpoint
    and passes the execution_id so the service skips record creation.

    When async_mode=True (SCHED-ASYNC-001), the endpoint spawns a background
    task and returns immediately with {"status": "accepted"}. The scheduler
    then polls the DB for completion instead of holding the HTTP connection.
    """
    # #748: warming-up gate. Until startup orphan-recovery finishes, refuse new
    # task starts so we don't ZADD a capacity slot for an execution row that
    # recovery is about to flip to FAILED (which would leak the slot until
    # TTL). The scheduler treats 503 as transient and retries.
    from services.cleanup_service import is_startup_recovery_complete
    if not is_startup_recovery_complete():
        raise HTTPException(
            status_code=503,
            detail="Backend warming up — startup execution recovery still in progress. Retry.",
        )

    task_service = get_task_execution_service()

    # RELIABILITY-006 (#525): idempotency gate. The scheduler sends a
    # deterministic key (sched:{execution_id}); a network blip + resend of the
    # same dispatch resolves to the same key and is short-circuited here instead
    # of double-dispatching. Optional header — absent → no dedup.
    idem = idempotency_service.begin(
        idempotency_service.make_agent_scope(request.agent_name), idempotency_key
    )
    if idem.replay:
        await platform_audit_service.log(
            event_type=AuditEventType.EXECUTION,
            event_action="idempotent_replay",
            source="scheduler",
            target_type="agent",
            target_id=request.agent_name,
            endpoint="/api/internal/execute-task",
            details={
                "idempotency_key": idempotency_key,
                "execution_id": idem.execution_id,
                "in_flight": idem.in_flight,
            },
        )
        if idem.snapshot is not None:
            return idem.snapshot
        # Still in flight (or no snapshot stored) — acknowledge without
        # re-dispatching; the scheduler polls the DB by execution_id.
        return {
            "status": "accepted",
            "execution_id": idem.execution_id or request.execution_id,
            "async_mode": bool(request.async_mode),
            "idempotent_replay": True,
        }
    idempotency_service.attach_execution(idem, request.execution_id)

    # trinity-enterprise#1623: a run of a schedule whose creator can no longer
    # open the agent is refused before anything starts, whichever way it came
    # (the timer, Run now, the webhook, a retry): its prompt would run on an
    # agent they were removed from, and a result mail could still reach them.
    # A visible failure on the row, like the ent#498 refusal below; the
    # schedule itself is left as it is. Off the event loop; never raises.
    refusal = await asyncio.to_thread(
        schedule_tier_alerts.lost_creator_refusal, request.agent_name, request.execution_id)
    if refusal is not None:
        logger.warning("[ent#1623] refusing %s for %s: the schedule's creator can no longer "
                       "open the agent", request.execution_id, request.agent_name)
        await asyncio.to_thread(_fail_execution_row, request.execution_id, refusal)
        idempotency_service.fail(idem)
        raise HTTPException(status_code=422, detail={
            "error": schedule_tier_alerts.LOST_ACCESS_ERROR,
            "message": refusal,
            "execution_id": request.execution_id,
        })

    # #4281: every schedule-backed run passes here, whatever terminal path it
    # takes later (the watchdog and the scheduler's own failure writers never
    # reach `apply_result`), so a schedule that came to run as a shared person
    # after it was created is raised on its next run. Off the event loop: it
    # reads the creator's schedules and rates them. Never raises.
    await asyncio.to_thread(
        schedule_tier_alerts.at_dispatch, request.agent_name, request.execution_id)

    # Audit schedule-triggered execution (source=scheduler, actor=system)
    if request.triggered_by == "schedule":
        await platform_audit_service.log(
            event_type=AuditEventType.EXECUTION,
            event_action="schedule_triggered",
            source="scheduler",
            target_type="agent",
            target_id=request.agent_name,
            endpoint="/api/internal/execute-task",
            details={
                "execution_id": request.execution_id,
                "schedule_id": getattr(request, "schedule_id", None),
                "schedule_name": getattr(request, "schedule_name", None),
                "async_mode": bool(request.async_mode),
                "attempt": request.attempt,
            },
        )

    # ent#498: attach the Workspace destination BEFORE dispatch, so the terminal
    # appliers find it already on the row and no writer downstream changes.
    #
    # It runs ahead of BOTH branches deliberately. A refusal must not depend on
    # whether the caller asked for async — and the async branch returns an
    # `accepted` ack the scheduler then polls, so refusing after it would leave a
    # row nobody ever fails.
    # ent#637: a run addressed to one person runs AS that seat — its memory is
    # read into the caller prompt (so the whole-blob write has something to
    # read first) and `write_user_memory` accepts the run. Composed only after
    # the ent#498 stamp landed, because the stamp is what the write boundary
    # resolves the seat from; a refused address gets neither.
    seat_system_prompt: Optional[str] = None
    if request.deliver_to_workspace_email:
        try:
            # Off the event loop: `resolve_and_stamp` makes 4–6 synchronous
            # SQLAlchemy calls, two of them writes. This handler is `async def`,
            # and the canonical use case fires at ~03:30 UTC — inside the window
            # where `db_backup_service` holds SQLite's lock, so the worst case is
            # the 30s busy timeout per call, on the one loop serving every
            # request. Same finding `channel_completion_report` records for its
            # own portal write.
            await asyncio.to_thread(
                schedule_workspace_delivery.resolve_and_stamp,
                request.execution_id, request.agent_name,
                request.deliver_to_workspace_email,
            )
        except schedule_workspace_delivery.WorkspaceDeliveryRefused as refusal:
            # A visible failure on the execution row, never a silent no-op
            # (AC 5). Running the turn anyway would spend the tokens and put the
            # answer where nobody can read it.
            logger.warning(
                "[ent#498] refusing %s for %s: %s",
                request.execution_id, request.agent_name, refusal.detail,
            )
            _fail_execution_row(request.execution_id, refusal.detail)
            idempotency_service.fail(idem)
            raise HTTPException(status_code=422, detail={
                "error": refusal.reason,
                "message": refusal.detail,
                "execution_id": request.execution_id,
            })
        # trinity-enterprise#1022: the seat's retrieval memory for this run's
        # prompt — awaited first, then threaded into the block — read from the
        # scope the stamped row is remembered in.
        try:
            from services import memory_service
            seat_row = await asyncio.to_thread(db.get_execution, request.execution_id) \
                if request.execution_id else None
            seat_retrieved = await memory_service.recall_for_turn(seat_row, request.message) \
                if seat_row is not None else ()
        except Exception as e:  # noqa: BLE001 — never block a scheduled run on memory
            logger.debug("[ent#1022] seat recall skipped: %s", e)
            seat_retrieved = ()
        # The keyword rides only when there is something to carry, so the call
        # is byte-identical to the pre-#1022 one while memory is off (the default).
        seat_kwargs = {"retrieved": seat_retrieved} if seat_retrieved else {}
        seat_system_prompt = await asyncio.to_thread(
            lambda: schedule_seat_memory.build_seat_caller_prompt(
                request.agent_name, request.deliver_to_workspace_email, **seat_kwargs,
            )
        )

    # ent#1105: the scheduler created this row in its own process, so it is
    # offered to the attribution seam here — once, after the ent#498 stamp (the
    # row's channel fields are final) and before dispatch. Inert in OSS.
    if request.execution_id:
        try:
            created_row = db.get_execution(request.execution_id)
        except Exception:  # noqa: BLE001 — attribution never blocks a scheduled run
            created_row = None
        execution_attribution.record_row(created_row)

    if request.async_mode:
        # Fire-and-forget: spawn background task, return immediately
        asyncio.create_task(_execute_task_internal_background(
            task_service, request, system_prompt=seat_system_prompt,
        ))
        accepted = {
            "status": "accepted",
            "execution_id": request.execution_id,
            "async_mode": True,
        }
        # Mark the claim completed with the accepted ack so a resend replays it
        # rather than re-dispatching (the background task owns the real result).
        idempotency_service.complete(idem, request.execution_id, accepted)
        return accepted

    # Synchronous mode (default, backward compatible). #3114: on a pull pilot
    # the turn is queued and awaited here.
    from services.task_execution_service import dispatch_and_await_terminal

    try:
        result = await dispatch_and_await_terminal(
            service=task_service,
            agent_name=request.agent_name,
            message=request.message,
            triggered_by=request.triggered_by,
            model=request.model,
            timeout_seconds=request.timeout_seconds,
            allowed_tools=request.allowed_tools,
            execution_id=request.execution_id,
            schedule_context=_schedule_context_from(request),
            attempt=request.attempt,
            system_prompt=seat_system_prompt,
        )

        result_payload = {
            "execution_id": result.execution_id,
            "status": result.status,
            "response": result.response,
            "cost": result.cost,
            "context_used": result.context_used,
            "context_max": result.context_max,
            "session_id": result.session_id,
            "error": result.error,
        }
        idempotency_service.complete(idem, result.execution_id, result_payload)
        return result_payload

    except Exception as e:
        # The claim is released first: the log scrub below reads the staged
        # set, and releasing the claim must not depend on that read.
        idempotency_service.fail(idem)
        # #4284: the class name in the body, the scrubbed text in the log: an
        # execution error can echo agent output, which can hold a credential.
        # The staged values are masked by identity with the same seam the
        # persisted copies of agent output use, then URL userinfo and the known
        # credential shapes. That seam replaces three renditions per value, so
        # the cost stays linear however long or numerous the staged values are
        # (the store caps them at 1000 but not their length).
        logger.error(
            "Internal task execution failed for %s (%s): %s",
            request.agent_name, type(e).__name__,
            sanitize_text(redact_url_userinfo(
                scrub_text(get_staged_values(), str(e))
            )),
        )
        raise HTTPException(
            status_code=500,
            detail=f"Internal task execution failed ({e.__class__.__name__} — details in backend logs)",
        )



def _fail_execution_row(execution_id: Optional[str], error: str) -> None:
    """Write a FAILED terminal on a row the caller pre-created (ent#498).

    An admission-path terminal: the refusal happens BEFORE `execute_task`, so no
    dispatch activity exists yet and none is closed — the same reason
    `test_1804_terminal_activity_parity` allowlists the other admission
    terminals. It is also guarded on a non-terminal status so a late refusal can
    never overwrite a finished run.

    Never raises: the caller is already refusing, and a failed bookkeeping write
    must not turn a 422 into a 500 that the scheduler reads as retryable.

    **Scrubbed, not allowlisted** (ent#279). Today's only caller passes a
    platform-composed refusal string built from the schedule's own target address
    and the agent name — no agent-authored text, and the refusal happens before
    `execute_task`, so it is the same shape the parity guard allowlists for
    `_admission_gate`. It scrubs anyway because the signature takes an arbitrary
    `error: str`: an allowlist entry is pinned to a FUNCTION NAME, so it would
    silently extend this exemption to a future caller that does pass agent
    output. The seam fails open with a `[]` fast path, so the cost on a
    never-staged install is one cheap Redis call on a path that only runs when a
    dispatch is already being refused.
    """
    if not execution_id:
        return
    try:
        error = scrub_text(get_staged_values(), error)
        existing = db.get_execution(execution_id)
        if existing and existing.status not in (
            TaskExecutionStatus.SUCCESS,
            TaskExecutionStatus.FAILED,
            TaskExecutionStatus.CANCELLED,
        ):
            db.update_execution_status(
                execution_id=execution_id,
                status=TaskExecutionStatus.FAILED,
                result=ExecutionResult(
                    error=error,
                ),
            )
    except Exception as db_err:  # noqa: BLE001
        logger.error("Failed to mark execution %s failed: %s", execution_id, db_err)


async def _execute_task_internal_background(
    task_service, request: InternalTaskExecutionRequest, *, system_prompt: Optional[str] = None,
):
    """
    Background coroutine for async task execution (SCHED-ASYNC-001).

    TaskExecutionService handles all lifecycle: slot acquisition, activity
    tracking, DB updates, and cleanup. This wrapper logs outcomes and ensures
    execution status is updated on any uncaught exception (fixes issue #90).
    """
    try:
        result = await task_service.execute_task(
            agent_name=request.agent_name,
            message=request.message,
            triggered_by=request.triggered_by,
            model=request.model,
            timeout_seconds=request.timeout_seconds,
            allowed_tools=request.allowed_tools,
            execution_id=request.execution_id,
            schedule_context=_schedule_context_from(request),
            attempt=request.attempt,
            system_prompt=system_prompt,   # ent#637: the seat's memory, or None
        )
        logger.info(
            f"Async task completed for {request.agent_name}: "
            f"status={result.status}, execution_id={result.execution_id}"
        )
    except asyncio.CancelledError:
        # Python 3.11+: CancelledError is BaseException, bypasses except Exception.
        # The second place a shutdown cancellation lands (the first is
        # execute_task's own handler), for a cancel that arrives outside that
        # function's try. One rule for both (#4408): a turn the agent already
        # holds stays `running` for the result path; one that never reached the
        # agent is closed now, with its activity (#767, #1804).
        outcome = await settle_cancelled_dispatch(request.execution_id)
        if outcome == "failed":
            logger.info(f"Updated execution {request.execution_id} to FAILED on cancel")
        raise

    except SkillGateError as e:
        # trinity-enterprise#751: the run names a gated skill. Not a failure —
        # the backstop already closed the row SKIPPED (the scheduler does not
        # retry SKIPPED) and raised the approval or refused by name.
        logger.info(f"Scheduled task on {request.agent_name} not run by the skill gate: {e.code}")

    except Exception as e:
        # If an exception escapes TaskExecutionService, ensure execution is marked failed
        # to prevent stuck 'running' status (fixes issue #90)
        error_msg = f"Background execution failed: {e}"
        logger.error(
            f"Async task failed for {request.agent_name}: {e}"
        )
        if request.execution_id:
            try:
                existing = db.get_execution(request.execution_id)
                if existing and existing.status not in (
                    TaskExecutionStatus.SUCCESS,
                    TaskExecutionStatus.FAILED,
                    TaskExecutionStatus.CANCELLED,
                ):
                    won = db.update_execution_status(
                        execution_id=request.execution_id,
                        status=TaskExecutionStatus.FAILED,
                        result=ExecutionResult(
                            error=error_msg,
                        ),
                    )
                    logger.info(f"Updated execution {request.execution_id} to FAILED")
                    # #1804: this writer left its activity open. The cancel
                    # handler's close used to sit in the same function, which is
                    # all the per-function parity scan could see (#4408).
                    if won:
                        await activity_service.close_execution_activity(
                            request.execution_id,
                            TaskExecutionStatus.FAILED,
                            error=error_msg,
                        )
            except Exception as db_err:
                logger.error(f"Failed to update execution status: {db_err}")


# =============================================================================
# Validation Endpoints (VALIDATE-001)
# =============================================================================


@router.post("/validate-execution")
async def validate_execution(request: ValidateExecutionRequest):
    """Trigger validation for a completed execution.

    Called by the scheduler service after a successful execution
    when validation is enabled for the schedule.

    Returns:
        dict with validation status and result.
    """
    from services.validation_service import get_validation_service

    logger.info(
        f"Received validation request for execution {request.execution_id} "
        f"on agent '{request.agent_name}'"
    )

    validation_service = get_validation_service()

    # Run validation in background to not block the scheduler
    asyncio.create_task(
        _run_validation_background(
            validation_service=validation_service,
            execution_id=request.execution_id,
            agent_name=request.agent_name,
            schedule_id=request.schedule_id,
            original_message=request.original_message,
            execution_response=request.execution_response,
            custom_prompt=request.custom_prompt,
            timeout_seconds=request.timeout_seconds,
        )
    )

    return {
        "status": "accepted",
        "message": f"Validation triggered for execution {request.execution_id}",
    }


async def _run_validation_background(
    validation_service,
    execution_id: str,
    agent_name: str,
    schedule_id: str,
    original_message: str,
    execution_response: str,
    custom_prompt: str = None,
    timeout_seconds: int = 120,
):
    """Run validation in background.

    This allows the internal endpoint to return immediately while
    validation runs asynchronously.
    """
    try:
        result = await validation_service.validate_execution(
            execution_id=execution_id,
            agent_name=agent_name,
            schedule_id=schedule_id,
            original_message=original_message,
            execution_response=execution_response,
            custom_prompt=custom_prompt,
            timeout_seconds=timeout_seconds,
        )
        logger.info(
            f"Validation completed for execution {execution_id}: "
            f"status={result.status.value}, summary={result.summary}"
        )
    except Exception as e:
        logger.error(f"Validation failed for execution {execution_id}: {e}")


@router.post("/schedule-retry-dropped")
async def schedule_retry_dropped(request: InternalScheduleRetryDroppedRequest):
    """abilityai/trinity-enterprise#1391: the scheduler dropped a pending retry
    (the schedule was turned off or removed, autonomy went off, a sync freeze).
    The failed attempt was not mailed because a retry was coming; mail it now,
    once per chain. Always 200: the notice is fire-and-forget for the scheduler."""
    from services import schedule_result_email

    mailed = await schedule_result_email.deliver(execution_id=request.execution_id, retry_dropped=True)
    return {"mailed": bool(mailed)}


# =============================================================================
# Audit Logging Endpoint (SEC-001 Phase 3 — MCP server integration)
# =============================================================================


@router.post("/audit")
async def log_audit_entry(request: InternalAuditRequest):
    """
    Log an audit entry from the MCP server (SEC-001 Phase 3).

    Called by the MCP server after each tool execution to record
    tool calls with full MCP auth context (key_id, scope, agent_name).
    Uses the internal shared-secret auth (C-003), not JWT.
    """
    try:
        event_type_map = {e.value: e for e in AuditEventType}
        event_type = event_type_map.get(request.event_type)
        if not event_type:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid event_type: {request.event_type}"
            )

        event_id = await platform_audit_service.log(
            event_type=event_type,
            event_action=request.event_action,
            source=request.source,
            mcp_key_id=request.mcp_key_id,
            mcp_key_name=request.mcp_key_name,
            mcp_scope=request.mcp_scope,
            actor_agent_name=request.actor_agent_name,
            actor_email=request.actor_email,
            target_type=request.target_type,
            target_id=request.target_id,
            request_id=request.request_id,
            details=request.details,
        )

        return {"event_id": event_id, "status": "logged"}

    except HTTPException:
        raise
    except Exception as e:
        # #4284: a DB error here can echo the bound parameters, i.e. the tool
        # call's details; the body carries the class name, the log scrubbed text.
        logger.error(
            "Failed to log audit entry (%s): %s",
            type(e).__name__, sanitize_text(redact_url_userinfo(str(e))),
        )
        raise HTTPException(
            status_code=500,
            detail=f"Failed to log audit entry ({e.__class__.__name__} — details in backend logs)",
        )


# ---------------------------------------------------------------------------
# External MCP access verdict (trinity-enterprise#1101)
# ---------------------------------------------------------------------------


@router.get("/mcp-external-access")
async def mcp_external_access():
    """The MCP server's read of the external-access switch.

    The backend is the sole resolver (Settings row → `MCP_EXTERNAL_ACCESS`
    env opt-in → default off); the MCP server caches this verdict and refuses
    off-box `/mcp` requests while it is off. Agents are on-box and never asked
    about. Behind the router-level `verify_internal_secret`.

    `sign_in` lists the addresses a person may sign in at
    (trinity-enterprise#1752): the MCP server points a caller it answers 401 to
    the metadata of the address they came in on. `[]` is "not offered", `null`
    is "cannot say", and the two are never the same answer.
    """
    from services import mcp_sign_in_gate, settings_service

    enabled, source = settings_service.is_mcp_external_access_enabled()
    try:
        sign_in = [{"host": a.host, "resource": a.resource, "metadata_url": a.metadata_url}
                   for a in mcp_sign_in_gate.offer()]
    except Exception:  # noqa: BLE001: external access itself is known, so it is still answered
        logger.exception("[mcp-external-access] the sign-in offer could not be read")
        sign_in = None
    return {"enabled": enabled, "source": source, "sign_in": sign_in}


# ---------------------------------------------------------------------------
# MCP-exposed agents poll endpoint (#846)
# ---------------------------------------------------------------------------


@router.get("/mcp-exposed-agents")
async def mcp_exposed_agents():
    """Authoritative list of agents to expose as dedicated MCP tools (#846).

    Polled by the Trinity MCP server (over the existing X-Internal-Secret path)
    every ~20s. The backend is the single source of truth for the deterministic,
    collision-free ``tool_name`` per exposed agent (computed over the full set),
    so restarts/replicas of the MCP server agree and there is no client-side
    slug split-brain.

    ``description`` is intentionally **name-only** (see ``build_tool_description``):
    the dedicated tool's description is advertised globally to every non-connector
    MCP session, so it must not carry per-agent metadata (the agent's
    ``trinity.template`` label was a cross-tenant leak + injection surface, #846).
    """
    from services.agent_service.mcp_tool_names import (
        compute_tool_names,
        build_tool_description,
    )

    exposed = db.get_mcp_exposed_agents()
    names = [a["agent_name"] for a in exposed]
    tool_names = compute_tool_names(names)

    return {
        "agents": [
            {
                "agent_name": name,
                "tool_name": tool_names[name],
                "description": build_tool_description(name),
            }
            for name in names
        ]
    }
