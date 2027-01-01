# mcp: chat.ts (fan_out) + executions.ts (get_fan_out_result → GET /{name}/fan-out/{fan_out_id})
"""
Fan-out router — parallel task dispatch and result collection (FANOUT-001).

POST /api/agents/{name}/fan-out
    Dispatches N independent tasks to an agent in parallel and returns
    aggregated per-task results. With `async_mode` the batch is accepted and the
    caller polls the status endpoint instead of holding the connection (#2524).

GET /api/agents/{name}/fan-out/{fan_out_id}
    A batch read back from its execution rows (#2670). Answers after the
    dispatching request is gone, which is what makes `async_mode` usable — and
    is the source of truth after a deadline, since a deadline stops the WAIT,
    not the subtasks (#2524).
"""

import logging
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Header
from fastapi.responses import JSONResponse

from dependencies import get_current_user, get_authorized_agent, resolve_source_agent, viewer_row_scope
from dependencies import acting_turn_reach  # #4173
from dependencies import own_dispatch_reach  # trinity-enterprise#1844
from dependencies import check_requested_project  # ent#1105
from database import db
from services import turn_tier_service  # ent#926: a dispatched turn is no higher than its parent
from models import (
    FanOutBatchStatus,
    FanOutRequest,
    FanOutResponse,
    FanOutTaskResponse,
    User,
)
from services.fan_out_service import (
    build_fan_out_batch_status,
    FanOutTaskInput,
    get_fan_out_service,
)
from services import agent_run_state  # #4891
from services import dispatch_admission_service, idempotency_service
from services import execution_attribution  # ent#1105
from services.chat_execution_service import ERROR_CODE_HEADER
from services.chat_signals import InterAgentDepthExceeded
from services.platform_audit_service import platform_audit_service, AuditEventType
from utils import request_memo

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/agents", tags=["fan-out"])

# ---------------------------------------------------------------------------
# Endpoint
# ---------------------------------------------------------------------------

@router.post("/{name}/fan-out", response_model=FanOutResponse)
async def fan_out(
    request: FanOutRequest,
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user),
    x_source_agent: Optional[str] = Header(None),
    x_via_mcp: Optional[str] = Header(None),
    idempotency_key: Optional[str] = Header(None),
):
    """
    Fan out N independent tasks to an agent in parallel and collect results.

    Each subtask follows the standard execution path — all executions appear
    on the dashboard with full observability (cost, tokens, logs, origin).

    The `agent` field must be "self" or match the path agent name for v1.
    """
    # ent#614: resolve the raw X-Source-Agent header BEFORE anything reads it
    # (the replay audit row and the batch's origin below). Rebinding makes the
    # raw header unreachable past this line.
    x_source_agent = resolve_source_agent(
        current_user, x_source_agent, endpoint=f"/api/agents/{name}/fan-out"
    )
    # Validate agent targeting (v1: self-only)
    if request.agent not in ("self", name):
        raise HTTPException(
            status_code=400,
            detail=f"Fan-out target must be 'self' or '{name}'. Cross-agent fan-out is not yet supported.",
        )

    # ent#1105: a named project_id is checked before anything is claimed or
    # dispatched (422 project_attribution_unavailable when no edition attributes).
    check_requested_project(request, current_user, name)

    # #4891: a stopped agent is refused before the idempotency claim and any
    # subtask row; each subtask would otherwise fail with ConnectError.
    _stopped = agent_run_state.stopped_refusal(name)
    if _stopped:
        raise HTTPException(status_code=503, detail=_stopped.detail, headers=_stopped.headers)

    # #2806: chain-depth guard, after target access (the path dependency's
    # uniform 404) and before the idempotency claim — a refused batch burns no
    # key and dispatches nothing. The depth is captured HERE, at request time,
    # so a subtask granted a slot later still carries it.
    try:
        chain_depth = await dispatch_admission_service.enforce_inter_agent_depth(
            current_user=current_user,
            target=name,
            endpoint=f"/api/agents/{name}/fan-out",
            x_via_mcp=x_via_mcp,
        )
    except InterAgentDepthExceeded as e:
        raise HTTPException(
            status_code=403,
            detail=e.detail(),
            headers={ERROR_CODE_HEADER: e.detail()["error"]},
        )

    # RELIABILITY-006 (#525): idempotency over the whole batch — a duplicate
    # fan-out replays the original aggregated result instead of re-dispatching
    # all N subtasks. Optional header; absent → no dedup.
    idem = idempotency_service.begin(
        # trinity-enterprise#830: a client-chosen key is scoped to its caller.
        idempotency_service.make_caller_scope(name, current_user), idempotency_key
    )
    if idem.replay:
        await platform_audit_service.log(
            event_type=AuditEventType.EXECUTION,
            event_action="idempotent_replay",
            source="mcp" if x_via_mcp else "api",
            actor_user=current_user if not x_source_agent else None,
            actor_agent_name=x_source_agent,
            # ent#614: on the agent branch the resolver yields no email, so the
            # key OWNER is carried explicitly (the join back to the human), and
            # the presented credential is passed the way the /chat and /task
            # sites already do — this replay row used to record neither.
            actor_email=getattr(current_user, "email", None),
            mcp_key_id=getattr(current_user, "mcp_key_id", None),
            mcp_key_name=getattr(current_user, "mcp_key_name", None),
            mcp_scope=getattr(current_user, "mcp_scope", None),
            target_type="agent",
            target_id=name,
            endpoint=f"/api/agents/{name}/fan-out",
            details={"idempotency_key": idempotency_key, "in_flight": idem.in_flight},
        )
        if idem.in_flight:
            # #2670: the SAME shape `/chat` and `/task` return, not a bare
            # string. Those two carry `{error, message, execution_id}` and the
            # MCP client reads the id off it (#2661) to answer with a receipt
            # instead of `API error (409)`; a string here meant `fan_out` could
            # never benefit from the machinery that already exists. The id is
            # the BATCH id — attached below the moment it is minted — because
            # that is what `GET /{name}/fan-out/{fan_out_id}` resolves.
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "request_in_progress",
                    "message": "A fan-out with this Idempotency-Key is still being processed.",
                    "execution_id": idem.execution_id,
                },
            )
        if idem.snapshot is not None:
            return JSONResponse(
                content=idem.snapshot, headers={"X-Idempotent-Replay": "true"}
            )

    service = get_fan_out_service()

    # Convert to service-layer task inputs
    task_inputs = [
        FanOutTaskInput(id=t.id, message=t.message)
        for t in request.tasks
    ]

    # Origin tracking: the initiator's key agent, else the vouched header — the
    # reminders/loops resolution. Never the target: rule A reads this as the
    # calling agent, and a row naming its own agent always passes the clamp
    # (trinity-enterprise#1148).
    source_agent = getattr(current_user, "agent_name", None) or x_source_agent

    # ent#1105: resolved ONCE here; children are created when slots free. A
    # named project that passed the check but did not resolve is reported.
    project_id = execution_attribution.resolve(
        agent_name=name, principal=current_user,
        requested_project_id=request.project_id, triggered_by="fan_out")
    attribution_failed = bool(request.project_id) and project_id != request.project_id

    try:
        result = await service.execute(
            async_mode=bool(request.async_mode),
            agent_name=name,
            tasks=task_inputs,
            max_concurrency=request.max_concurrency,
            timeout_seconds=request.timeout_seconds,
            model=request.model,
            system_prompt=request.system_prompt,
            allowed_tools=request.allowed_tools,
            source_user_id=turn_tier_service.turn_origin_user_id(db, current_user),
            source_user_email=turn_tier_service.turn_origin_email(db, current_user, current_user.email),
            source_agent_name=source_agent,
            # #2389: the credential actually presented, never the forgeable X-MCP-Key-* headers.
            source_mcp_key_id=getattr(current_user, "mcp_key_id", None),
            source_mcp_key_name=getattr(current_user, "mcp_key_name", None),
            chain_depth=chain_depth,
            run_context=dispatch_admission_service.run_context_of(current_user),
            project_id=project_id,
            # ent#1225: the caller's running turn, which each subtask's wake continues.
            continues_execution_id=turn_tier_service.turn_origin_execution_id(db, current_user),
            # #2670: record the batch id on the idempotency claim as soon as it
            # exists rather than only at `complete()`. A fan-out runs longer
            # than any single task by construction, so the window in which a
            # concurrent duplicate can arrive — and in which this very call's
            # own gateway can give up — is the whole batch. Attaching at the end
            # records it exactly when nobody needs it any more.
            on_started=lambda fid: idempotency_service.attach_execution(idem, fid),
        )
    except Exception:
        idempotency_service.fail(idem)
        raise

    response = FanOutResponse(
        fan_out_id=result.fan_out_id,
        status=result.status,
        total=result.total,
        completed=result.completed,
        failed=result.failed,
        pending_approval=result.pending_approval,
        results=[
            FanOutTaskResponse(
                id=r.id,
                status=r.status,
                response=r.response,
                error=r.error,
                error_code=r.error_code,
                execution_id=r.execution_id,
                cost=r.cost,
                context_used=r.context_used,
                duration_ms=r.duration_ms,
                request_id=r.request_id,
            )
            for r in result.results
        ],
        project_attribution=(execution_attribution.FAILED if attribution_failed
                             else result.project_attribution),
    )

    # Store the aggregated batch result so a duplicate replays it (#525). On the
    # async path that snapshot is the ACCEPTED receipt, not the outcome — which
    # is the right thing to replay, since re-dispatching N subtasks is exactly
    # what the key exists to prevent.
    idempotency_service.complete(idem, result.fan_out_id, response.model_dump())
    return response


# ---------------------------------------------------------------------------
# #2670 — the batch's read surface
# ---------------------------------------------------------------------------

# Server-minted (`fo_` + `secrets.token_urlsafe(12)`), so this is a shape check
# and not an authorization one: it stops a malformed id from reaching the DB,
# nothing more. The access decision is `get_authorized_agent` on the path.
_FAN_OUT_ID_RE = re.compile(r"^fo_[A-Za-z0-9_-]{1,64}$")


@router.get("/{name}/fan-out/{fan_out_id}", response_model=FanOutBatchStatus)
async def get_fan_out_status(
    fan_out_id: str,
    name: str = Depends(get_authorized_agent),
    current_user: User = Depends(get_current_user),
):
    """Read one fan-out batch back from its execution rows (#2670).

    `POST /fan-out` builds its aggregate in memory and returns it exactly once.
    A caller whose HTTP call was killed by its own gateway timeout therefore had
    nothing to poll while N executions kept running — the third route of the
    #914 class, and the one that exceeds the ceiling most reliably, since a
    batch runs longer than any single task in it by construction.

    Deliberately reads `schedule_executions`, NOT the idempotency snapshot. The
    snapshot is written by `complete()` — i.e. only once the whole batch has
    finished — so it cannot answer the question a timed-out caller is actually
    asking, which is *what is happening right now*. The rows can, because
    `fan_out_id` is stamped on each of them at dispatch (FANOUT-001).

    Enumeration-safe (Invariant #8): a malformed id, an unknown id, and an id
    belonging to another agent are one uniform 404. The id is unguessable, so
    this costs a caller nothing it could otherwise have had.
    """
    if not _FAN_OUT_ID_RE.match(fan_out_id or ""):
        raise HTTPException(status_code=404, detail="Fan-out not found")

    # trinity-enterprise#875: a share holder reads back only the batch rows they
    # dispatched (filtered in SQL); a batch with none of theirs is the uniform 404.
    with request_memo.scope():  # one memo for the decision: the running turns are read once
        scope = viewer_row_scope(current_user, name)
        # #4173: an agent key acting in a shared person's or a visitor's turn also
        # reads the legs that turn started (the caller and the link every leg
        # records at dispatch), in the same WHERE. The keyword is passed only when
        # there is a reach: every other caller's query is the old one.
        reach = acting_turn_reach(current_user, scope)
        # trinity-enterprise#1844: an agent's key narrowed by the tier rule also
        # reads the legs its own agent dispatched with this key, in the same WHERE.
        own = own_dispatch_reach(current_user, name, scope)
    if scope is None:
        rows = db.get_fan_out_executions(name, fan_out_id)
    else:
        narrowed = {"source_user_id": scope}
        if reach is not None:
            narrowed["started_by"] = (reach[0], reach[2])
        if own is not None:
            narrowed["dispatched_with"] = (own.agent, own.key_id)
        rows = db.get_fan_out_executions(name, fan_out_id, **narrowed)
        if own is not None and rows:
            logger.debug("[ent#1844] fan-out batch read with the agent's own-dispatch reach: "
                         "agent=%s batch=%s on=%s", own.agent, fan_out_id, name)
    if not rows:
        raise HTTPException(status_code=404, detail="Fan-out not found")

    return build_fan_out_batch_status(name, fan_out_id, rows)
