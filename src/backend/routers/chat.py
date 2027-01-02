# mcp: chat.ts (chat_with_agent → /chat, /task, /executions/{id}/report-back; get_chat_history → /chat/history) + connector.ts (run_playbook, ask → /chat); executions.ts (cancel_execution → /executions/{id}/terminate, ent#1480); the session, activity, model, running-executions and stream routes are UI-only — no tool calls them
"""
Agent chat and activity routes for the Trinity backend.

Includes execution queue integration to prevent parallel execution on the same agent.
"""
from fastapi import APIRouter, Depends, HTTPException, Header, Request
from fastapi.responses import StreamingResponse, JSONResponse
import asyncio
import httpx
import json
import logging
from datetime import datetime
from typing import NoReturn, Optional

from models import User, ChatMessageRequest, ModelChangeRequest, ParallelTaskRequest, ReportBackRequest, TaskExecutionStatus
from dependencies import check_requested_project  # ent#1105
import dependencies  # ent#1480: agent_may_reach through the module object
from services import execution_attribution  # ent#1105
from dependencies import (
    assert_not_share_viewer,
    capability_fence,
    get_current_user,
    get_authorized_agent,
    get_owned_agent,
    assert_owns_or_admin,
    is_fleet_admin,
    resolve_source_agent,
    ops_write_route,
    acting_person_view,
    acting_turn_reach,
    own_dispatch_reach,
    row_is_acting_turns,
    row_is_persons_workspace_turn,
    row_is_own_agents_dispatch,
    row_is_viewers,
    viewer_row_scope,
)
from services.agent_auth import agent_httpx_client
from services.docker_service import get_agent_container, get_agent_runtime
from services import agent_run_state  # #4891
from services.agent_model_service import resolve_default_model
from services import sync_waiter
from services.pull_pilot import is_pull_pilot_agent, pull_queue_allowance
from services import model_source_provider  # ent#1597
from services.model_catalog import InvalidModelError
from services.capacity_manager import (
    CapacityFull,
    CircuitOpen,
    EphemeralBudgetExhausted,
)
from services import dispatch_admission_service
from services import chat_execution_service
from services import chat_persistence_service
from services import connector_service
from services import mcp_sign_in_gate  # trinity-enterprise#1752
from services.chat_signals import (
    ChatAdmissionReplay,
    ChatDispatchError,
    InterAgentDepthExceeded,
)
from services.chat_execution_service import ERROR_CODE_HEADER
from services.execution_envelope import TaskExecutionErrorCode
from database import db
from utils import request_memo
from utils.helpers import utc_now_iso
from db.chat import CONNECTOR_RECORD
from db.write_params import ExecutionResult
from services.platform_audit_service import platform_audit_service, AuditEventType

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/api/agents", tags=["chat"])

# NOTE (#1483): the chat router no longer holds a WebSocket manager — every
# broadcast (agent_collaboration, self_task, chat_response_ready) moved into
# chat_execution_service / chat_persistence_service, each with its own
# set_websocket_manager wired in main.py (§7: minimize WS globals).

# The #1068 deprecated-timeout usage counter sources its redis client from the
# auth router (RD10: kept at the router boundary so a service never imports a
# router — the exact Invariant #1 smell the split enforces against).
from routers.auth import get_redis_client


# #1068 (demotion PR 1): durable per-day usage counter for the deprecated
# per-task timeout override. Survives log rotation, so the deletion soak gate
# becomes a cheap `redis-cli HGETALL deprecation:task_timeout_seconds` ("any
# hits in the last N days?") instead of a best-effort log scrape. Read it
# before opening the field-deletion PR.
_DEPRECATION_TIMEOUT_HKEY = "deprecation:task_timeout_seconds"
_DEPRECATION_HKEY_TTL_S = 60 * 60 * 24 * 180  # self-clean ~6mo after traffic stops


def _record_deprecated_task_timeout_use() -> None:
    """Best-effort: bump the per-day usage counter. Never blocks the request."""
    try:
        r = get_redis_client()
        if r is None:
            return
        now = datetime.utcnow()
        pipe = r.pipeline()
        pipe.hincrby(_DEPRECATION_TIMEOUT_HKEY, now.strftime("%Y-%m-%d"), 1)
        pipe.hset(_DEPRECATION_TIMEOUT_HKEY, "last_seen", now.isoformat() + "Z")
        pipe.expire(_DEPRECATION_TIMEOUT_HKEY, _DEPRECATION_HKEY_TTL_S)
        pipe.execute()
    except Exception as e:  # telemetry only — must not affect task dispatch
        logger.debug("[#1068] usage counter update failed: %s", e)


def _raise_ephemeral_exhausted_410(agent_name: str, execution_id, exc) -> NoReturn:
    """Map an EphemeralBudgetExhausted to HTTP 410 Gone (trinity-enterprise#69).

    The ghost's budget is spent — it is at end-of-life and will be discarded by
    the terminal hook / GC sweep; 410 (not 429) tells the caller retrying won't
    help. Closes the pre-created execution row when one exists.
    """
    if execution_id:
        try:
            db.update_execution_status(
                execution_id=execution_id,
                status=TaskExecutionStatus.FAILED,
                result=ExecutionResult(
                    error=f"ephemeral_exhausted: ghost agent budget spent ({exc.reason})",
                ),
            )
        except Exception as e:
            logger.warning(
                f"[Chat] Failed to mark execution {execution_id} FAILED on ephemeral exhaustion: {e}"
            )
    raise HTTPException(
        status_code=410,
        detail={
            "error": f"Ephemeral agent '{agent_name}' budget is spent ({exc.reason}); it is being discarded.",
            "code": "ephemeral_budget_exhausted",
        },
    )


def _raise_circuit_open_503(agent_name: str, execution_id, exc: CircuitOpen) -> NoReturn:
    """Map a dispatch-breaker CircuitOpen to HTTP 503 (#526).

    Closes the pre-created execution row FAILED(circuit_open) when one exists
    (the /task paths create it before acquire; /chat acquires first so passes
    None), then raises 503 with ``X-Circuit-Open`` + ``Retry-After``. No backlog
    row was ever created — acquire raised before the overflow branch.
    """
    if execution_id:
        try:
            db.update_execution_status(
                execution_id=execution_id,
                status=TaskExecutionStatus.FAILED,
                result=ExecutionResult(
                    error="circuit_open: agent unhealthy (dispatch breaker open)",
                ),
            )
        except Exception as e:
            logger.warning(
                f"[Chat] Failed to mark execution {execution_id} FAILED on circuit open: {e}"
            )
    retry_after = max(0, int(exc.retry_after_seconds))
    raise HTTPException(
        status_code=503,
        detail={"error": "circuit_open", "retry_after_seconds": retry_after},
        headers={"X-Circuit-Open": "true", "Retry-After": str(retry_after)},
    )


def _raise_if_stored_error(snapshot, *, connector: bool = False, key_refused: bool = False) -> None:
    """#3993: a replay of a key whose run ended in a terminal error (a turn
    limit, #3988) answers that error again, with its code, and never runs the
    task a second time. ``connector`` (trinity-enterprise#1681): a connector key
    is answered the code and one sentence, as on the first answer."""
    stored = chat_execution_service.stored_error(snapshot)
    if stored is None:
        return
    detail = stored.get("detail")
    if connector:
        detail = connector_service.chat_error_detail(
            detail, stored.get("error_code"), key_refused=key_refused)
    raise HTTPException(
        status_code=stored["status_code"],
        detail=detail,
        headers=chat_execution_service._error_code_headers(
            stored.get("error_code"), {"X-Idempotent-Replay": "true"}),
    )


def _raise_depth_exceeded_403(exc: InterAgentDepthExceeded) -> NoReturn:
    """Map a chain-depth refusal to its named 403 (#2806).

    403, not 429 (the MCP client reads that as "busy, retry") and not 422
    (invalid input on these routes). Safe as a 403 only because the
    `get_authorized_agent` dependency has already answered the uniform 404, so
    this can never disclose whether a target exists (Invariant #8). The named
    body and header are what tell it apart from an access denial.
    """
    raise HTTPException(
        status_code=403,
        detail=exc.detail(),
        headers={ERROR_CODE_HEADER: exc.detail()["error"]},
    )


@router.post("/{name}/chat")
async def chat_with_agent(
    request: ChatMessageRequest,
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user),
    x_source_agent: Optional[str] = Header(None),
    x_via_mcp: Optional[str] = Header(None),
    idempotency_key: Optional[str] = Header(None),
    # trinity-enterprise#751: the calling agent's own turn (#2392), forwarded by
    # the MCP server; the skill gate keeps it only if it is that agent's own.
    x_trinity_execution_id: Optional[str] = Header(None, max_length=128),
):
    """
    Proxy chat messages to agent's internal web server and persist to database.

    This endpoint enforces single-execution-at-a-time via the execution queue.
    If the agent is busy, the request is queued (up to 3 waiting).
    If the queue is full, returns 429 Too Many Requests.

    Issue #98: Chat executions now also acquire a capacity slot so that
    SlotService is the single source of truth for agent load. The queue
    still enforces serial chat; the slot tracks resource usage visible
    in the capacity meter.

    Headers:
    - X-Source-Agent: Set when one agent calls another (agent-to-agent). Honoured
      only for an agent-scoped key naming its own agent or the event loopback
      (ent#614, `dependencies.resolve_source_agent`); any other principal → 403.
    - X-Via-MCP: Set for all MCP calls (both user and agent-scoped)
    """
    # ent#614: resolve the raw X-Source-Agent header BEFORE anything reads it —
    # the admission audit row, the capacity source, triggered_by, the
    # collaboration activity/broadcast and the execution row all consume the
    # value below. Rebinding makes the raw header unreachable past this line.
    x_source_agent = resolve_source_agent(
        current_user, x_source_agent, endpoint=f"/api/agents/{name}/chat"
    )
    # trinity-enterprise#1752: a person signed in from an app is held to the
    # limits of the Workspace chat door, on its keys, so the two doors are one
    # budget. After the sign-in fence and the access check (the dependencies
    # above), before any check that reads the request, any claim, slot or row.
    mcp_sign_in_gate.count_chat_turn(current_user, name)
    # trinity-enterprise#1681: a connector key sends the message and the wait
    # the connector tools send, nothing else, and is answered the reply and the
    # run's identity, nothing else. Refused before any check that reads the
    # field, any claim, slot or row.
    connector = connector_service.is_connector_principal(current_user)
    if connector:
        connector_service.refuse_key_while_off(current_user, name)
        refused = connector_service.refused_chat_fields(request)
        if refused:
            raise HTTPException(
                status_code=422, detail=connector_service.refused_fields_detail(refused))
    # ent#1105: a named project_id is checked before admission, any claim,
    # slot or row (422 project_attribution_unavailable when none attributes).
    check_requested_project(request, current_user, name)
    container = get_agent_container(name)
    if not container:
        # No container either way: a stopped agent whose container is gone, or one
        # between remove and create.
        raise HTTPException(status_code=404, detail="Agent not found",
                            headers={ERROR_CODE_HEADER: (
                                agent_run_state.STARTING_CODE if agent_run_state.is_starting(name)
                                else agent_run_state.NOT_RUNNING_CODE)})

    if container.status != "running":
        # #4891: the one refusal every work-starting path answers — stopped,
        # or being started (retry shortly), never one for the other.
        _refusal = agent_run_state.run_state(name, container)
        raise HTTPException(status_code=503,
                            detail=_refusal.detail or agent_run_state.not_running_detail(name, container.status),
                            headers={**(_refusal.headers or {}),
                                     ERROR_CODE_HEADER: agent_run_state.refusal_code(_refusal)})

    # #2796: shape-check the caller-supplied model BEFORE the admission gate —
    # `admit_chat_request` begins the idempotency claim, and a request refused
    # after that point would burn the key (the RD11 upload-path quirk this
    # deliberately does not repeat). Normalised in place so the execution row
    # and the dispatch payload cannot disagree about the value.
    # Abilityai/lilu#652: runtime-aware — an OpenCode agent takes `provider/model`.
    try:
        _runtime = get_agent_runtime(name)
        request.model = model_source_provider.validate_dispatch(
            name, request.model, _runtime,
            owner_tier=lambda: _owner_tier_person(current_user, name),
        )
        # abilityai/trinity-enterprise#1893: the container still carries the source.
        await model_source_provider.check_turn(name, _runtime)
    except InvalidModelError as e:
        raise HTTPException(status_code=422, detail=str(e))

    # Admission gate (#1026 slice 1): idempotency (#525) + dispatch breaker
    # (#526) + capacity acquire (#428) live in dispatch_admission_service now
    # (Invariant #1). The service is HTTP-free: it returns a ChatAdmissionReplay
    # (idempotent replay) or a ChatAdmission, and raises the already-domain
    # CircuitOpen / CapacityFull / EphemeralBudgetExhausted — which this thin
    # handler maps to 503 / 429 / 410 (the FAILED-row-write + raise stay here,
    # RD-E12; /chat holds no pre-created row so execution_id is None).
    try:
        admission = await dispatch_admission_service.admit_chat_request(
            name=name,
            request=request,
            current_user=current_user,
            x_source_agent=x_source_agent,
            x_via_mcp=x_via_mcp,
            idempotency_key=idempotency_key,
            x_trinity_execution_id=x_trinity_execution_id,
        )
    except InterAgentDepthExceeded as e:
        _raise_depth_exceeded_403(e)
    except CircuitOpen as e:
        _raise_circuit_open_503(name, None, e)
    except EphemeralBudgetExhausted as e:
        _raise_ephemeral_exhausted_410(name, None, e)
    except CapacityFull as e:
        raise HTTPException(
            status_code=429,
            detail={
                "error": "Agent queue is full",
                "agent": name,
                "queue_length": e.depth or 0,
                "retry_after": 30,
                "message": f"Agent '{name}' is busy. Please try again later."
            },
            # #2919: an admission refusal is self-describing (the same 1:1
            # header shape the ChatDispatchError branch below maps).
            headers=chat_execution_service._error_code_headers(
                TaskExecutionErrorCode.CAPACITY
            ),
        )
    if isinstance(admission, ChatAdmissionReplay):
        if admission.in_flight:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "request_in_progress",
                    "message": "A request with this Idempotency-Key is still being processed.",
                    "execution_id": admission.execution_id,
                },
            )
        _raise_if_stored_error(
            admission.snapshot, connector=connector,
            key_refused=connector_service.key_refused_on_runtime(current_user, _runtime))
        replayed = (admission.snapshot
                    or {"execution": {"task_execution_id": admission.execution_id}})
        if connector:
            replayed = connector_service.chat_answer(
                name, replayed, run_id=admission.execution_id)
        return JSONResponse(
            content=replayed,
            headers={"X-Idempotent-Replay": "true"},
        )
    idem = admission.idem
    chat_execution_id = admission.execution_id
    capacity_result = admission.capacity_result
    capacity = admission.capacity
    queue_result = admission.queue_result
    chat_timeout = admission.chat_timeout

    # Execution setup (#1026 slice 2): exec record (#96) + subscription (SUB-004)
    # + collaboration broadcast/activity + session + chat-start activity + inbound
    # user-message log. Returns the ids/records the execute+finalize body below
    # consumes; every field is unpacked (slice-1 lesson: a stranded local
    # NameErrors the admitted path).
    # #3998: the slot and the idempotency claim are released by
    # run_chat_turn's `finally`, which a setup that raises never reaches.
    try:
        ctx = await chat_execution_service.prepare_chat_execution(
            name=name,
            request=request,
            current_user=current_user,
            x_source_agent=x_source_agent,
            x_via_mcp=x_via_mcp,
            idem=idem,
            chat_execution_id=chat_execution_id,
            capacity_result=capacity_result,
            queue_result=queue_result,
            chain_depth=admission.chain_depth,
            # trinity-enterprise#752: a self-approval is recorded on the row.
            gate=admission.gate,
        )
    except BaseException:
        await chat_execution_service.release_admission(
            name, execution_id=chat_execution_id, capacity=capacity, idem=idem)
        raise
    execution = ctx.execution
    task_execution_id = ctx.task_execution_id
    triggered_by = ctx.triggered_by
    _chat_subscription_id = ctx.subscription_id
    collaboration_activity_id = ctx.collaboration_activity_id
    chat_activity_id = ctx.chat_activity_id
    session = ctx.session
    is_queued = ctx.is_queued

    # Execute + finalize (#1026 slice 3): dispatch to the agent, persist the
    # assistant message + observability, complete activities, write the terminal
    # execution row, store the idempotency snapshot, and (on error) run SUB-003
    # auto-switch. The service is HTTP-free — its failure paths raise
    # ChatDispatchError, which this thin handler maps 1:1 to an HTTPException.
    # The finally in run_chat_turn releases the slot + idem claim.
    try:
        result = await chat_execution_service.run_chat_turn(
            name=name,
            request=request,
            current_user=current_user,
            x_source_agent=x_source_agent,
            triggered_by=triggered_by,
            task_execution_id=task_execution_id,
            _chat_subscription_id=_chat_subscription_id,
            chat_activity_id=chat_activity_id,
            collaboration_activity_id=collaboration_activity_id,
            session=session,
            execution=execution,
            queue_result=queue_result,
            is_queued=is_queued,
            chat_timeout=chat_timeout,
            idem=idem,
            capacity=capacity,
            chain_depth=admission.chain_depth,
            isolated_session=ctx.isolated_session,
            person_conversation=ctx.person_conversation,
        )
    except ChatDispatchError as e:
        detail = e.detail
        if connector:
            detail = connector_service.chat_error_detail(
                detail, (e.headers or {}).get(ERROR_CODE_HEADER),
                key_refused=connector_service.key_refused_on_runtime(current_user, _runtime))
        raise HTTPException(status_code=e.status_code, detail=detail, headers=e.headers)
    # ent#1105: a named project that passed the check but was not recorded is
    # answered `project_attribution: "failed"`, never a silent success.
    answer = execution_attribution.report(result, execution_attribution.explicit_status())
    if connector:
        return connector_service.chat_answer(name, answer, run_id=task_execution_id)
    return answer


def _resolve_deprecated_task_timeout(requested: Optional[int], agent_cap: int) -> tuple:
    """#1068 (demotion PR 1): deprecated per-task timeout override — honor but clamp
    to the agent cap (closing the pre-#1068 unclamped escape around the #929 invariant
    schedules respect). Returns (resolved, warning_or_None); None → pass-through."""
    if requested is None:
        return None, None
    if requested > agent_cap:
        return agent_cap, f"timeout_seconds={requested}s exceeds agent cap {agent_cap}s; clamping (field deprecated, will be removed)."
    return requested, f"timeout_seconds={requested}s deprecated; agent cap ({agent_cap}s) is authoritative."


@router.post("/{name}/task")
async def execute_parallel_task(
    request: ParallelTaskRequest,
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user),
    x_source_agent: Optional[str] = Header(None),
    x_via_mcp: Optional[str] = Header(None),
    idempotency_key: Optional[str] = Header(None),
    x_event_trigger: Optional[str] = Header(None),
    x_internal_secret: Optional[str] = Header(None),
    x_trinity_execution_id: Optional[str] = Header(None, max_length=128),  # trinity-enterprise#751
):
    """
    Execute a stateless task in parallel mode (no conversation context).

    Unlike /chat, this endpoint:
    - Does NOT use execution queue (parallel allowed)
    - Does NOT use --continue flag (stateless)
    - Each call is independent and can run concurrently

    Use this for:
    - Agent delegation from orchestrators
    - Batch processing without context pollution
    - Parallel task execution

    Note: Does NOT update conversation history or session state.
    Executions are saved to the database for history tracking.
    """
    # ent#614: resolve the raw X-Source-Agent header first (rebind — see
    # chat_with_agent). `derive_source_and_trigger`'s SELF-EXEC-001 check stays
    # as belt-and-braces; it can no longer fire for a resolved value.
    x_source_agent = resolve_source_agent(
        current_user, x_source_agent, endpoint=f"/api/agents/{name}/task"
    )
    # ent#1105: a named project_id is checked before admission, any claim,
    # slot or row (422 project_attribution_unavailable when none attributes).
    check_requested_project(request, current_user, name)
    container = get_agent_container(name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    if container.status != "running":
        # #4891: the one refusal every work-starting path answers — stopped,
        # or being started (retry shortly), never one for the other.
        _refusal = agent_run_state.run_state(name, container)
        raise HTTPException(status_code=503,
                            detail=_refusal.detail or agent_run_state.not_running_detail(name, container.status),
                            headers=_refusal.headers or None)

    # An agent's key has its owner's conversations only in the owner's own turn.
    # In any other a task still runs, and saves into nobody's chat. Asked once.
    whose = current_user.id
    if (request.save_to_session or request.create_new_session or request.inject_result
            or request.chat_session_id or request.resume_session_id):
        whose = await asyncio.to_thread(dependencies.conversation_user_id, current_user)
    if whose != current_user.id:
        request.save_to_session = request.create_new_session = request.inject_result = False
        request.chat_session_id = None

    # EXEC-023 (#1672): validate + authorize a resume target before it becomes
    # `claude --resume <id>` (or `codex resume <id>`) in the container.
    # resume_session_id arrives from a user-editable URL query param (ExecutionDetail
    # "Continue as Chat"); untrusted. Two gates:
    #   1. Reject the dispatch sentinels — 'dispatched'/'dispatched_async' land in
    #      claude_session_id before the real session id and stay permanently on
    #      reaper-FAILED async rows (#1083). Such a row IS owned by its triggerer, so
    #      the ownership gate below would pass it — but resuming it runs
    #      `--resume dispatched_async`, which cannot resolve. Reject up front.
    #   2. Authorize ownership — execution rows are AGENT-scoped
    #      (accessible_agent_names), but claude_session_id is a per-user secret
    #      (routers/sessions.py gates the Session tab on it and 404s to avoid leaking
    #      its existence). Without this check, any operator on a *shared* agent could
    #      read a peer's session id from the executions list and resume their private
    #      conversation (IDOR). 404 (not 403) mirrors that enumeration-safe response.
    #
    # The gate is keyed ONLY on resume_session_id being present — deliberately NOT
    # `and not x_source_agent`. x_source_agent is a raw client header; a regular user
    # (current_user.agent_name is None, so the SELF-EXEC-001 spoof-guard below never
    # fires for them) could otherwise set it to skip the gate entirely and keep the
    # IDOR open. Every principal is handled correctly by ownership: a human is checked
    # against their own user id; an agent-scoped key resolves to its owner and is
    # checked against the owner's id; admin bypasses (mirrors the Session tab). No
    # legitimate agent-to-agent path carries a resume id, so gating them costs nothing.
    # (ent#614: `resolve_source_agent` at the top of this handler now refuses a
    # human's header outright, so the value never reaches here — the keying stays.)
    #
    # Ownership is the real guard, so NO id-shape check is needed: a value that
    # matches a real row's claude_session_id is a system-generated id (a Claude
    # str(uuid4()) OR a Codex thread_id — a shape check would wrongly reject Codex),
    # and a bogus/injection string matches no row → 404.
    if request.resume_session_id:
        rid = request.resume_session_id
        if rid in ("dispatched", "dispatched_async"):
            raise HTTPException(
                status_code=400,
                detail="This execution was never assigned a resumable session.",
            )
        # trinity-enterprise#872: the admin bypass is for an admin PERSON; an
        # agent key carrying its owner's role is checked for ownership too.
        # trinity-enterprise#1837: "belongs" means every run that used the
        # session is the caller's. One run of theirs is not enough: the plain
        # chat route gave every caller a run under one shared conversation.
        if not _sees_every_user(current_user) and not db.resume_session_belongs_to_user(
            name, rid, whose
        ):
            raise HTTPException(status_code=404, detail="Session not found.")

    # #2796: same gate as /chat, and it has to be here too — this is the route
    # the Chat tab actually posts to, and its `model` reaches the runtime as a
    # `--model` argv element by the same path. Normalised in place, exactly like
    # the timeout below.
    # Abilityai/lilu#652: runtime-aware — an OpenCode agent takes `provider/model`.
    try:
        _runtime = get_agent_runtime(name)
        request.model = model_source_provider.validate_dispatch(
            name, request.model, _runtime,
            owner_tier=lambda: _owner_tier_person(current_user, name),
        )
        # abilityai/trinity-enterprise#1893: the container still carries the source.
        await model_source_provider.check_turn(name, _runtime)
    except InvalidModelError as e:
        raise HTTPException(status_code=422, detail=str(e))

    # #1068 (demotion PR 1): normalize the deprecated per-task timeout override once
    # here — in place, so every downstream site (acquire, execute_task, backlog
    # payload) sees the clamped value and the warning fires once. No-override path skipped.
    if request.timeout_seconds is not None:
        _resolved_timeout, _timeout_warning = _resolve_deprecated_task_timeout(
            request.timeout_seconds, db.get_execution_timeout(name)
        )
        if _timeout_warning:
            logger.warning("[#1068] agent '%s': %s", name, _timeout_warning)
            _record_deprecated_task_timeout_use()  # durable signal for the soak gate
        request.timeout_seconds = _resolved_timeout

    # #2328: a per-task max_turns now reaches the agent on every push path, and an
    # agent image that predates the agent-side min() lets the caller's value win
    # over the owner's guardrail. Clamp it here to the owner's `max_turns_task`, in
    # place like the timeout above, so the cap never depends on which image the
    # agent runs. The model already bounds the value to the guardrail's 1-500.
    # With no owner override the backend cannot see the image's own default, so
    # the value passes through within that bound.
    if request.max_turns is not None:
        _owner_turn_cap = db.get_guardrails_config(name).get("max_turns_task")
        if _owner_turn_cap is not None and request.max_turns > _owner_turn_cap:
            logger.warning(
                "[#2328] agent '%s': max_turns=%s exceeds the owner's max_turns_task=%s; clamping.",
                name, request.max_turns, _owner_turn_cap,
            )
            request.max_turns = _owner_turn_cap

    # Derive → idempotency → file upload → create-row → async/sync dispatch all
    # live in chat_execution_service now (Invariant #1). It is HTTP-free: it
    # raises ChatDispatchError (mapped 1:1 here) and returns a response dict OR a
    # ChatAdmissionReplay (idempotent replay → 409 in-flight / 200 JSONResponse).
    try:
        result = await chat_execution_service.dispatch_parallel_task(
            request=request,
            name=name,
            current_user=current_user,
            container=container,
            x_source_agent=x_source_agent,
            x_via_mcp=x_via_mcp,
            idempotency_key=idempotency_key,
            x_event_trigger=x_event_trigger,
            x_internal_secret=x_internal_secret,
            x_trinity_execution_id=x_trinity_execution_id,
        )
    except InterAgentDepthExceeded as e:
        _raise_depth_exceeded_403(e)
    except ChatDispatchError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail, headers=e.headers)
    if isinstance(result, ChatAdmissionReplay):
        if result.in_flight:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "request_in_progress",
                    "message": "A request with this Idempotency-Key is still being processed.",
                    "execution_id": result.execution_id,
                },
            )
        _raise_if_stored_error(result.snapshot)
        return JSONResponse(
            content=result.snapshot
            or {"task_execution_id": result.execution_id, "async_mode": bool(request.async_mode)},
            headers={"X-Idempotent-Replay": "true"},
        )
    # ent#1105: a named project that passed the check but was not recorded is
    # answered `project_attribution: "failed"`, never a silent success.
    return execution_attribution.report(result, execution_attribution.explicit_status())


@router.get("/{name}/chat/history")
async def get_agent_chat_history(
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user)
):
    """Get agent's conversation history.

    On a pull pilot (#3127) /chat memory is per user, so this returns the
    caller's active chat session from the database, in the agent's
    ``[{role, content, timestamp}]`` shape.
    """
    container = get_agent_container(name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    if is_pull_pilot_agent(name):
        whose = await asyncio.to_thread(dependencies.conversation_user_id, current_user)
        sessions = db.get_agent_chat_sessions(name, user_id=whose, status="active")
        if not sessions:
            return []
        return [
            {"role": m.role, "content": m.content, "timestamp": m.timestamp.isoformat()}
            for m in db.get_chat_messages(sessions[0].id)
            # trinity#3526: a held gated request and its notice are not turns.
            if not chat_persistence_service.is_gate_message(m)
        ]

    # ent#875: the container's own conversation holds every user's turns
    # together; a share holder reads their own through chat/history/persistent.
    assert_not_share_viewer(current_user, name)

    if container.status != "running":
        raise HTTPException(
            status_code=503,
            detail="Agent UI not enabled for this agent"
        )

    try:
        async with agent_httpx_client(name) as client:
            response = await client.get(
                f"http://agent-{name}:8000/api/chat/history",
                timeout=10.0
            )
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError as e:
        import logging
        logging.getLogger("trinity.errors").error(f"Failed to get chat history for {name}: {e}")
        raise HTTPException(
            status_code=503,
            detail="Failed to get chat history"
        )


@router.delete("/{name}/chat/history")
async def reset_agent_chat_history(
    name: str = Depends(get_owned_agent),
    current_user: User = Depends(get_current_user)
):
    """Reset/clear agent's conversation history (start a new session).

    #3127: also forgets the Claude ids of the agent's chat sessions, so each
    user's next pulled /chat turn on a pull pilot starts a fresh conversation.
    trinity-enterprise#1837: those ids are every person's own `/chat`
    conversation on a push agent too, so the clear ends them as well.
    """
    # The conversation it clears holds every user's turns together.
    assert_not_share_viewer(current_user, name)
    container = get_agent_container(name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    if container.status != "running":
        raise HTTPException(
            status_code=503,
            detail="Agent is not running"
        )

    db.clear_chat_session_claude_ids(name)

    try:
        async with agent_httpx_client(name) as client:
            response = await client.delete(
                f"http://agent-{name}:8000/api/chat/history",
                timeout=10.0
            )
            # Agent may not implement this endpoint yet
            if response.status_code == 405:
                # Clear activity instead as a fallback
                await client.delete(
                    f"http://agent-{name}:8000/api/activity",
                    timeout=10.0
                )
                return {"status": "reset", "message": "Session activity cleared"}
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError as e:
        import logging
        logging.getLogger("trinity.errors").error(f"Failed to reset chat history for {name}: {e}")
        raise HTTPException(
            status_code=503,
            detail="Failed to reset chat history"
        )


@router.get("/{name}/chat/session")
async def get_agent_chat_session(
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user)
):
    """Get agent's current session info including context usage."""
    container = get_agent_container(name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    if container.status != "running":
        raise HTTPException(
            status_code=400,
            detail="Agent is not running"
        )

    try:
        async with agent_httpx_client(name) as client:
            response = await client.get(
                f"http://agent-{name}:8000/api/chat/session",
                timeout=10.0
            )
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError as e:
        import logging
        logging.getLogger("trinity.errors").error(f"Failed to get session info for {name}: {e}")
        raise HTTPException(
            status_code=503,
            detail="Failed to get session info"
        )


# Activity Monitoring Routes

@router.get("/{name}/activity")
async def get_agent_activity(
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user)
):
    """Get session activity for real-time monitoring."""
    assert_not_share_viewer(current_user, name)  # ent#875: shared container state
    container = get_agent_container(name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    if container.status != "running":
        return {
            "status": "idle",
            "active_tool": None,
            "tool_counts": {},
            "timeline": [],
            "totals": {
                "calls": 0,
                "duration_ms": 0,
                "started_at": None
            }
        }

    try:
        async with agent_httpx_client(name) as client:
            response = await client.get(
                f"http://agent-{name}:8000/api/activity",
                timeout=10.0
            )
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError:
        return {
            "status": "idle",
            "active_tool": None,
            "tool_counts": {},
            "timeline": [],
            "totals": {
                "calls": 0,
                "duration_ms": 0,
                "started_at": None
            }
        }


@router.get("/{name}/activity/{tool_id}")
async def get_agent_activity_detail(
    tool_id: str,
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user)
):
    """Get full details for a specific tool call."""
    assert_not_share_viewer(current_user, name)  # ent#875: shared container state
    container = get_agent_container(name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    if container.status != "running":
        raise HTTPException(
            status_code=400,
            detail="Agent is not running"
        )

    try:
        async with agent_httpx_client(name) as client:
            response = await client.get(
                f"http://agent-{name}:8000/api/activity/{tool_id}",
                timeout=10.0
            )
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError as e:
        import logging
        logging.getLogger("trinity.errors").error(f"Failed to get activity detail for {name}: {e}")
        raise HTTPException(
            status_code=503,
            detail="Failed to get activity detail"
        )


@router.delete("/{name}/activity")
async def clear_agent_activity(
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user)
):
    """Clear session activity (called when starting a new session)."""
    assert_not_share_viewer(current_user, name)  # ent#875: shared container state
    container = get_agent_container(name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    if container.status != "running":
        return {
            "status": "cleared",
            "message": "Agent is not running - nothing to clear"
        }

    try:
        async with agent_httpx_client(name) as client:
            response = await client.delete(
                f"http://agent-{name}:8000/api/activity",
                timeout=10.0
            )
            response.raise_for_status()
            return response.json()
    except httpx.HTTPError as e:
        import logging
        logging.getLogger("trinity.errors").error(f"Failed to clear activity for {name}: {e}")
        raise HTTPException(
            status_code=503,
            detail="Failed to clear activity"
        )


# Model Routes

@router.get("/{name}/model")
async def get_agent_model(
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user)
):
    """Get agent's current model configuration.

    ``model`` is the container's in-memory value (what its own ``/chat`` runs
    on). ent#1202 adds what a backend-dispatched turn that names no model runs
    on, from the one resolver: ``backend_turn_model`` and its source, plus the
    agent's stored ``default_model`` and, when it cannot run here, why.
    """
    container = get_agent_container(name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    if container.status != "running":
        raise HTTPException(
            status_code=400,
            detail="Agent is not running"
        )

    try:
        async with agent_httpx_client(name) as client:
            response = await client.get(
                f"http://agent-{name}:8000/api/model",
                timeout=10.0
            )
            response.raise_for_status()
            body = response.json()
    except httpx.HTTPError as e:
        _raise_model_route_error(name, e, "Failed to get model info", "get model info")
    resolved = await asyncio.to_thread(resolve_default_model, name)
    if isinstance(body, dict):
        body.update({
            "default_model": resolved.stored,
            "default_model_source": resolved.source,
            "default_model_refused": resolved.refused_reason,
            "backend_turn_model": resolved.model,
        })
    return body


@router.put("/{name}/model", dependencies=[Depends(capability_fence("agents.manage"))])
async def set_agent_model(
    request: ModelChangeRequest,
    # ent#875: the model is the agent's for every user — owner tier. An agent key
    # keeps its `agents.manage` capability fence on the route decorator.
    name: str = Depends(get_owned_agent),
    current_user: User = Depends(get_current_user),
    http_request: Request = None,
):
    """Set agent's model for subsequent messages.

    #4442: on a Claude Code agent the value the agent accepted is also stored
    as its own model (``default_model``), so the turns the platform starts
    (wakes, ask endings, events, unpinned reminders and schedules) run on it
    too, and it survives a restart. The agent stays the judge of the value
    (#3677); the resolver re-checks it on every read.
    """
    container = get_agent_container(name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    if container.status != "running":
        raise HTTPException(
            status_code=400,
            detail="Agent is not running"
        )

    try:
        runtime = (container.labels or {}).get("trinity.agent-runtime") or "claude-code"
    except Exception:  # noqa: BLE001
        runtime = "claude-code"
    # #4442: the model the agent runs now, read before the change, so a failed
    # save can put it back and leave the agent and the stored value agreeing.
    previous = await _read_agent_model(name) if runtime == "claude-code" else None

    try:
        async with agent_httpx_client(name) as client:
            response = await client.put(
                f"http://agent-{name}:8000/api/model",
                json={"model": request.model},
                timeout=10.0
            )
            response.raise_for_status()
            body = response.json()
    except httpx.HTTPError as e:
        _raise_model_route_error(name, e, "Failed to set model", "set model")

    if runtime != "claude-code":
        return body  # a non-Claude agent runs on its own model (ent#1202)
    model = (request.model or "").strip() or None
    try:
        saved = await asyncio.to_thread(db.set_default_model, name, model)
    except Exception as e:  # noqa: BLE001
        logging.getLogger("trinity.errors").error(
            f"Model of {name} set on the agent but not saved: {type(e).__name__}")
        saved = False
    if not saved:
        restored = previous is not None and await _put_agent_model(name, previous)
        if restored:
            message = (f"The model was not saved, so the agent keeps running {previous}. "
                       "Set it again.")
        else:
            message = ("The model was not saved, and the agent's previous model could not "
                       f"be put back: chat started from Settings may run {model} until the "
                       "agent restarts, while the turns the platform starts keep the stored "
                       "model. Set it again.")
        raise HTTPException(status_code=500, detail={
            "error": "model_not_saved",
            "restored": bool(restored),
            "message": message,
        })
    await platform_audit_service.log(
        event_type=AuditEventType.CONFIGURATION,
        event_action="update_agent_model",
        source="api",
        actor_user=current_user,
        actor_ip=(http_request.client.host
                  if http_request is not None and http_request.client else None),
        target_type="agent",
        target_id=name,
        endpoint=http_request.scope["path"] if http_request is not None else None,
        request_id=getattr(getattr(http_request, "state", None), "request_id", None),
        details={"default_model": model},
    )
    return body


async def _read_agent_model(name: str) -> Optional[str]:
    """The model the agent runs now (its ``GET /api/model``); None on any failure.
    Best effort and quiet: the PUT that follows reports an unreachable agent."""
    try:
        async with agent_httpx_client(name) as client:
            response = await client.get(f"http://agent-{name}:8000/api/model", timeout=5.0)
            response.raise_for_status()
            value = response.json().get("model")
    except Exception as e:  # noqa: BLE001
        logger.debug(f"[#4442] model of {name} not read before the change: {type(e).__name__}")
        return None
    return value.strip() if isinstance(value, str) and value.strip() else None


async def _put_agent_model(name: str, model: str) -> bool:
    """Put ``model`` back on the agent. True when the agent accepted it."""
    try:
        async with agent_httpx_client(name) as client:
            response = await client.put(f"http://agent-{name}:8000/api/model",
                                        json={"model": model}, timeout=10.0)
            response.raise_for_status()
    except Exception as e:  # noqa: BLE001
        logging.getLogger("trinity.errors").error(
            f"Model of {name} not put back after a failed save: {type(e).__name__}")
        return False
    return True


def _raise_model_route_error(name: str, e: httpx.HTTPError, unavailable: str, action: str):
    """#3677: an agent's own 4xx is the caller's answer (an invalid model names
    the valid ones), with its status and detail and no ERROR line; anything
    else (unreachable, timed out, an agent 5xx) is still 503.

    Not a 401: the agent's auth middleware answers 401 when the BACKEND's
    per-agent token does not match (#1159; a rotated AGENT_AUTH_SECRET, an old
    container). That is the platform's credential failing, not the caller's,
    and a 401 reaching the browser signs the person out (platformSession's
    `logout` verdict) on every load of the agent page. It stays a 503."""
    import logging
    response = getattr(e, "response", None) if isinstance(e, httpx.HTTPStatusError) else None
    if response is not None and 400 <= response.status_code < 500 and response.status_code != 401:
        try:
            detail = response.json().get("detail")
        except (ValueError, AttributeError):
            detail = None
        if detail in (None, ""):
            detail = (response.text or "").strip()[:500] or f"The agent refused to {action}"
        logging.getLogger("trinity.errors").info(
            f"Agent {name} refused to {action}: {response.status_code}"
        )
        raise HTTPException(status_code=response.status_code, detail=detail)
    logging.getLogger("trinity.errors").error(f"Failed to {action} for {name}: {e}")
    raise HTTPException(status_code=503, detail=unavailable)


# Persistent Chat History Routes

@router.get("/{name}/chat/history/persistent")
async def get_persistent_chat_history(
    limit: int = 100,
    user_filter: bool = False,
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user)
):
    """
    Get persistent chat history from database.

    This returns messages across all sessions, persisted in the database.
    Unlike /chat/history which returns only the current container session.

    Parameters:
    - limit: Maximum number of messages to return (default 100)
    - user_filter: If true, only show current user's messages (default false, shows all users for agent owners)
    """
    container = get_agent_container(name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Determine if user should see all messages or just their own
    # Agent owners can see all messages, others only see their own
    user_id_filter = None
    if user_filter or not _sees_every_user(current_user):
        # For non-admins, always filter to their own messages unless they're the owner
        # (Owner check would require checking agent_ownership table)
        user_id_filter = await asyncio.to_thread(dependencies.conversation_user_id, current_user)

    messages = db.get_agent_chat_history(
        agent_name=name,
        user_id=user_id_filter,
        limit=limit
    )

    return {
        "agent_name": name,
        "message_count": len(messages),
        "messages": [msg.model_dump() for msg in messages]
    }


def _owner_tier_person(current_user: User, name: str) -> bool:
    """The agent's owner or an admin, as a person, never a key: who may name a
    dearer level for one turn on the model source (trinity-enterprise#1350)."""
    return dependencies.agent_viewer_tier(current_user, name) == dependencies.VIEWER_OWNER


def _sees_every_user(current_user: User) -> bool:
    """Whether a history read spans every user's conversations with the agent:
    an admin PERSON, never an agent key. An agent key carries its owner's role,
    so with an `agent_permissions` edge to B it read every user's chats with B
    — "may call" is not "may read everyone's conversations with it"
    (trinity-enterprise#629, #3346 review)."""
    return is_fleet_admin(current_user)


@router.get("/{name}/chat/sessions")
async def get_agent_chat_sessions(
    status: str = None,
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user)
):
    """
    Get all chat sessions for an agent.

    Returns session metadata including message counts, costs, and timestamps.
    Non-admin users only see their own sessions.

    Parameters:
    - status: Filter by session status ('active' or 'closed'). 'connector' lists the
      records of the agent's connector keys (#5227), which no other list shows.
    """
    container = get_agent_container(name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Non-admins only see their own sessions
    user_id_filter = (None if _sees_every_user(current_user)
                      else await asyncio.to_thread(dependencies.conversation_user_id, current_user))

    sessions = db.get_agent_chat_sessions(
        agent_name=name,
        user_id=user_id_filter,
        status=status
    )

    return {
        "agent_name": name,
        "session_count": len(sessions),
        "sessions": [session.model_dump() for session in sessions]
    }


async def _assert_has_conversations(current_user: User) -> None:
    """The 404 of a chat that does not exist, for an agent's key outside its
    owner's own turn: before the lookup, so every id answers alike."""
    if await asyncio.to_thread(dependencies.conversation_user_id, current_user) != current_user.id:
        raise HTTPException(status_code=404, detail="Chat session not found")


@router.get("/{name}/chat/sessions/{session_id}")
async def get_chat_session_detail(
    session_id: str,
    limit: int = 100,
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user),
    status: str = None,
):
    """
    Get detailed information about a specific chat session, including all messages.

    Parameters:
    - limit: Maximum number of messages to return (default 100)
    - status: 'connector' opens a connector key's record (#5227), which is a 404 without it
    """
    container = get_agent_container(name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    await _assert_has_conversations(current_user)
    connector_record = status == CONNECTOR_RECORD
    session = db.get_chat_session(session_id, connector_record=connector_record)
    if not session:
        raise HTTPException(status_code=404, detail="Chat session not found")

    # Verify session belongs to this agent
    if session.agent_name != name:
        raise HTTPException(status_code=403, detail="Session does not belong to this agent")

    # Non-admins can only see their own sessions
    assert_owns_or_admin(current_user, session.user_id, detail="You don't have access to this session")

    messages = db.get_chat_messages(session_id, limit=limit, connector_record=connector_record)

    return {
        "session": session.model_dump(),
        "message_count": len(messages),
        "messages": chat_persistence_service.session_messages_view(name, messages),
    }


@router.post("/{name}/chat/sessions/{session_id}/close")
async def close_chat_session(
    session_id: str,
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user)
):
    """Close a chat session (marks it as closed but keeps the history)."""
    container = get_agent_container(name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    await _assert_has_conversations(current_user)
    session = db.get_chat_session(session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Chat session not found")

    # Verify session belongs to this agent and user
    if session.agent_name != name:
        raise HTTPException(status_code=403, detail="Session does not belong to this agent")

    assert_owns_or_admin(current_user, session.user_id, detail="You don't have access to this session")

    success = db.close_chat_session(session_id)

    if success:
        return {"status": "closed", "session_id": session_id}
    else:
        raise HTTPException(status_code=500, detail="Failed to close session")


# ============================================================================
# Execution Termination Routes
# ============================================================================

@router.post("/{name}/executions/{execution_id}/terminate")
@ops_write_route("#3180: cancels one execution on an agent the key owner reaches")
async def terminate_agent_execution(
    execution_id: str,
    task_execution_id: Optional[str] = None,
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user),
    # Audit context only (#3180): FastAPI injects a `Request`-annotated
    # parameter regardless of its default, while direct callers need not pass one.
    request: Request = None,
):
    """
    Terminate a running execution on an agent.

    Proxies the termination request to the agent container and clears
    the execution queue state if successful.

    Args:
        name: Agent name
        execution_id: The execution ID to terminate (same as database execution ID)
        task_execution_id: Optional override for database execution ID (defaults to execution_id)
    """
    # execution_id is now the database execution ID (passed through to agent process registry)
    # Fall back to using execution_id for DB update if task_execution_id not separately provided
    if not task_execution_id:
        task_execution_id = execution_id

    # ent#1480: an agent key ends runs only where it may MANAGE — itself or an
    # agent it spawned, never through a "may call" edge (ent#629's owner tier).
    # `get_authorized_agent` admits the use tier; ending another agent's work is
    # not a use. Uniform 404, the answer for an unknown id. A person is unchanged.
    # #5129: the header tells cancel_execution this 404 is a refusal; its read-back
    # admits the use tier and would otherwise report the run as "nothing to end".
    # It is set before any row is read, so it says nothing about the id.
    if not dependencies.agent_may_reach(current_user, name, manage=True):
        raise HTTPException(
            status_code=404,
            detail="Execution not found in agent",
            headers={"X-Trinity-Error-Code": "not_yours"},
        )

    # ent#875: below the owner tier a caller may end only a turn they started.
    # Both ids must be rows of THIS agent that are the caller's (the agent
    # process is addressed by one, the database row by the other), and a missing
    # row is a refusal, not a pass. Uniform 404, the answer for an unknown id.
    # Ending a run shows nobody its text, so a room's turn may still end one.
    with request_memo.scope():  # the running turns are read once
        scope = viewer_row_scope(current_user, name, reads_runs=False)
    if scope is not None:
        for _eid in {execution_id, task_execution_id}:
            _row = db.get_execution(_eid)
            if (
                not _row
                or getattr(_row, "agent_name", None) != name
                or not row_is_viewers(scope, getattr(_row, "source_user_id", None))
            ):
                raise HTTPException(status_code=404, detail="Execution not found in agent")

    # The termination orchestration (BACKLOG-001 queued-cancel, agent-proxy,
    # capacity force-release, #679 CANCELLED CAS, #1332 dispatch-activity close)
    # lives in chat_execution_service (Invariant #1). HTTP-free — it raises
    # ChatDispatchError (404/503/502/504/non-200), mapped 1:1 here.
    # #3180: a terminate had no audit row. The service calls this once per
    # ended turn (a queued cancel that won its CAS, a parked cancel, or an agent
    # that answered `terminated`; #4475); a repeat, `already_finished` and every
    # error arm write nothing. `log` derives the key fields from the
    # principal (#2389), so a key's terminate names the key.
    async def _audit_terminate(outcome: str):
        return await platform_audit_service.log(
            event_type=AuditEventType.EXECUTION,
            event_action="execution_terminate",
            source="api",
            actor_user=current_user,
            actor_ip=request.client.host if request and request.client else None,
            target_type="agent",
            target_id=name,
            details={
                "execution_id": execution_id,
                "task_execution_id": task_execution_id,
                "status": outcome,
            },
        )

    try:
        return await chat_execution_service.terminate_execution(
            name=name,
            execution_id=execution_id,
            task_execution_id=task_execution_id,
            current_user=current_user,
            on_ended=_audit_terminate,
        )
    except ChatDispatchError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail, headers=e.headers)


@router.post("/{name}/executions/{execution_id}/report-back")
async def arm_execution_report_back(
    execution_id: str,
    request: ReportBackRequest,
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user),
):
    """#3295: ask that a sequential ``/chat`` execution report its terminal into
    the caller's conversation (Slack / Telegram / Workspace).

    Called by the MCP server at the moment it hands the caller a receipt instead
    of the reply — so a call that answered inline is never armed and cannot
    post twice. The body names the CALLER's own turn; the execution inherits
    that turn's channel context through the same provenance guard a ``/task``
    child uses. Agent-callable by design: the arming agent is the one that
    dispatched the row (the service checks that), and the capability it uses
    — reporting into a conversation it is already serving — is the ent#224
    consent-gated completion report, never a new send path.
    """
    try:
        return await chat_execution_service.arm_chat_report_back(
            name=name,
            execution_id=execution_id,
            request=request,
            current_user=current_user,
        )
    except ChatDispatchError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail, headers=e.headers)


@router.get("/{name}/executions/running")
async def get_agent_running_executions(
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user)
):
    """
    Get list of running executions on an agent.

    Returns execution IDs, start times, and metadata for running processes.
    """
    # trinity-enterprise#978: the view is decided before the container is looked
    # at, so an answer that never reaches the agent (no container, stopped,
    # unreachable) carries the narrowed-read marker like any other.
    with request_memo.scope():  # the running turns are read once
        scope = viewer_row_scope(current_user, name)
    container = get_agent_container(name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    if container.status != "running":
        return {"executions": []}

    try:
        async with agent_httpx_client(name, timeout=10.0) as client:
            response = await client.get(
                f"http://agent-{name}:8000/api/executions/running"
            )
            response.raise_for_status()
            data = response.json()
    except httpx.HTTPError:
        return {"executions": []}

    # ent#875: a share holder sees only the turns they started. An entry with no
    # row of this agent's (or no id) is dropped, never passed through.
    if scope is not None and isinstance(data, dict):
        kept = []
        for entry in data.get("executions") or []:
            row = db.get_execution(str(entry.get("execution_id", ""))) if isinstance(entry, dict) else None
            if row and getattr(row, "agent_name", None) == name and row_is_viewers(
                scope, getattr(row, "source_user_id", None)
            ):
                kept.append(entry)
        data = {**data, "executions": kept}
    return data


# ============================================================================
# Live Execution Streaming Routes
# ============================================================================

@router.get("/{name}/executions/{execution_id}/stream")
async def stream_execution_log(
    execution_id: str,
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user)
):
    """
    Stream execution log entries via Server-Sent Events (SSE).

    Proxies the SSE stream from the agent container to the frontend.
    Validates user access before starting the stream.

    SSE Event format:
    - data: JSON-encoded log entry from Claude Code
    - Final message: {"type": "stream_end"}

    Use this endpoint for live monitoring of running executions.
    """
    # ent#875: a share holder streams only a turn they started — the row must be
    # this agent's and theirs; anything else is the uniform "not found". The
    # check precedes the stream, so nothing of another person's turn is read.
    with request_memo.scope():  # one memo for the decision: see get_execution
        scope = viewer_row_scope(current_user, name)
        # #4173: an agent key acting in a shared person's or a visitor's turn
        # also streams that turn's own row and the runs it started. Checked
        # once, when the stream opens.
        reach = acting_turn_reach(current_user, scope)
        # trinity-enterprise#1844: and a run the key's own agent dispatched
        # here with this key. Also decided before the row.
        own = own_dispatch_reach(current_user, name, scope)
        view = acting_person_view(current_user, name, scope)
    if scope is not None:
        _row = db.get_execution(execution_id)
        if (
            not _row
            or getattr(_row, "agent_name", None) != name
            or not (row_is_viewers(scope, getattr(_row, "source_user_id", None))
                    or row_is_persons_workspace_turn(view, _row)
                    or row_is_acting_turns(reach, _row, live=True)
                    or row_is_own_agents_dispatch(own, _row, live=True))
        ):
            raise HTTPException(status_code=404, detail="Execution not found")

    container = get_agent_container(name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    if container.status != "running":
        raise HTTPException(status_code=503, detail="Agent is not running")

    async def proxy_stream():
        """Proxy SSE stream from agent container with connect timeout and keepalive."""
        agent_url = f"http://agent-{name}:8000/api/executions/{execution_id}/stream"
        # #3114: on a pull pilot the turn can wait on the durable queue, and the
        # agent knows nothing of it until a worker claims it. Hold the stream
        # while the row is queued, then retry a 404 briefly while the row is
        # running (claimed, not yet registered on the agent by the worker).
        allowance = pull_queue_allowance(name)
        attach_retries = sync_waiter.STREAM_ATTACH_RETRIES if allowance else 0
        try:
            async for tick in sync_waiter.wait_while_queued(execution_id, allowance):
                yield tick
            # Connect timeout prevents hanging if agent is unresponsive,
            # but read timeout is None since SSE streams are long-lived
            timeout = httpx.Timeout(connect=10.0, read=None, write=None, pool=None)
            async with agent_httpx_client(name, timeout=timeout) as client:
                while True:
                    async with client.stream("GET", agent_url) as response:
                        if response.status_code == 404:
                            if attach_retries > 0 and sync_waiter.execution_is_running(execution_id):
                                attach_retries -= 1
                            else:
                                # Execution not found on agent (race condition: task not started yet)
                                yield f"data: {json.dumps({'type': 'error', 'message': 'Execution not yet available on agent', 'retryable': True})}\n\n"
                                yield f"data: {json.dumps({'type': 'stream_end'})}\n\n"
                                return
                        elif response.status_code != 200:
                            yield f"data: {json.dumps({'type': 'error', 'message': f'Agent returned {response.status_code}'})}\n\n"
                            yield f"data: {json.dumps({'type': 'stream_end'})}\n\n"
                            return
                        else:
                            # Stream through data from agent, adding proxy-level keepalive
                            async for chunk in response.aiter_text():
                                yield chunk
                            return
                    await asyncio.sleep(sync_waiter.STREAM_ATTACH_RETRY_INTERVAL)
        except httpx.ConnectError:
            yield f"data: {json.dumps({'type': 'error', 'message': 'Failed to connect to agent', 'retryable': True})}\n\n"
            yield f"data: {json.dumps({'type': 'stream_end'})}\n\n"
        except httpx.ConnectTimeout:
            yield f"data: {json.dumps({'type': 'error', 'message': 'Agent connection timed out', 'retryable': True})}\n\n"
            yield f"data: {json.dumps({'type': 'stream_end'})}\n\n"
        except Exception as e:
            logger.error(f"[Stream] Error streaming from agent {name}: {e}", exc_info=True)
            # py/stack-trace-exposure (ent#1117, the #1917 pattern).
            message = f"Stream error ({e.__class__.__name__} — details in backend logs)"
            yield f"data: {json.dumps({'type': 'error', 'message': message})}\n\n"
            yield f"data: {json.dumps({'type': 'stream_end'})}\n\n"

    return StreamingResponse(
        proxy_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )
