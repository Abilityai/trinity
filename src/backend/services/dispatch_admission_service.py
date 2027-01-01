"""
Dispatch admission for the chat/task endpoints (#1483, Invariant #1).

Owns the request-admission orchestration extracted from ``routers/chat.py``:
the idempotency gate (RELIABILITY-006, #525 — begin / replay / release), the
audit-log emission, the ``/chat`` pure-state dispatch-breaker read (#526 F1),
and the ``/chat`` ``CapacityManager.acquire`` (#428). It **composes**
``capacity_manager`` — it does not reimplement capacity or the breaker
(``capacity_manager`` already gates the breaker for ``/task``).

Named "dispatch" not "chat" because it serves BOTH endpoints (RD2): ``/chat`` via
``admit_chat_request`` and ``/task`` via ``begin_task_idempotency`` (the shared
idempotency+audit piece — ``/task`` capacity acquire is genuinely different and
stays with the task-dispatch orchestrator, RD-E11).

**HTTP-free** (Invariant #1): deny/replay outcomes are domain signals —
``ChatAdmission`` / ``ChatAdmissionReplay`` return values and the already-domain
``CapacityFull`` / ``CircuitOpen`` / ``EphemeralBudgetExhausted`` exceptions
(from ``capacity_manager``). The thin router maps them to HTTP. The exact
release-vs-keep idempotency semantics are preserved: an upfront deny releases the
claim (``idempotency_service.fail``) so the caller may retry.

It also owns the inter-agent chain-depth guard (#2806,
``enforce_inter_agent_depth``), shared by ``/chat``, ``/task`` and ``/fan-out``
so the three paths cannot drift. It runs ahead of every claim, slot and row.
"""
import logging
import uuid as _uuid
from dataclasses import dataclass
from typing import Callable, Optional, Tuple, Union

from models import User, ChatMessageRequest, ExecutionSource
from database import db
from services import turn_tier_service  # ent#926: a dispatched turn is no higher than its parent
from services import idempotency_service, skill_gate_service
from services.capacity_manager import (
    AcquireResult,
    CapacityFull,
    CircuitOpen,
    EphemeralBudgetExhausted,
    IN_MEMORY_DEPTH,
    get_capacity_manager,
)
from services import pull_pilot
from services.slot_service import SLOT_TTL_BUFFER
from utils.helpers import parse_iso_timestamp
from utils.person_label import recorded_email
from services.task_execution_service import dispatch_breaker_active
from services.platform_audit_service import platform_audit_service, AuditEventType
from services.activity_service import activity_service
from services.settings_service import settings_service
from services.chat_signals import (
    ChatAdmission,
    ChatAdmissionReplay,
    DelegationRefused,
    INTER_AGENT_DEPTH_EXCEEDED,
    RUN_CONTEXT_CHECK_FAILED,
    InterAgentDepthExceeded,
    chat_trigger,
)
from db.agents import SYSTEM_AGENT_NAME
from models import ActivityType, ActivityState
from config import OPS_SETTINGS_DEFAULTS, OPS_SETTINGS_VALIDATION

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Inter-agent chain depth (#2806)
# ---------------------------------------------------------------------------

_DEPTH_KEY = "inter_agent_max_chain_depth"


def _max_chain_depth() -> int:
    """The configured max, read per call and clamped to its validated range.

    Fail-open to the code default: a settings-read error or a non-integer row
    (``get_ops_setting`` does a bare ``int()``, and ``resolve_ops_setting``
    does not validate the row tier) must never 500 the dispatch path. An
    out-of-range row written straight to the DB is clamped on use, the
    ``max_parallel_tasks_ceiling`` convention.
    """
    default = int(OPS_SETTINGS_DEFAULTS[_DEPTH_KEY])
    _kind, low, high = OPS_SETTINGS_VALIDATION[_DEPTH_KEY]
    try:
        value = settings_service.get_ops_setting(_DEPTH_KEY, int)
    except Exception as e:  # noqa: BLE001 — a bad setting must not fail dispatch
        logger.warning(
            "[#2806] %s unreadable (%s); using the default %d", _DEPTH_KEY, e, default
        )
        return default
    return max(low, min(high, value))


def _chain_caller(current_user) -> Optional[str]:
    """The calling AGENT, from the authenticated principal — never a header.

    An agent-scoped key carries ``agent_name``; a ``scope=system`` key has none
    but is the system agent, so it counts as ``trinity-system`` (a hop through
    it must not reset the chain). Every other principal is a root.
    """
    agent = getattr(current_user, "agent_name", None)
    if agent:
        return agent
    if getattr(current_user, "mcp_scope", None) == "system":
        return SYSTEM_AGENT_NAME
    # #2973: the EVT-001 loopback carries the emitting agent the backend
    # vouched for; its dispatch is a hop from that agent, not a new root.
    vouched = getattr(current_user, "vouched_source_agent", None)
    return vouched if isinstance(vouched, str) and vouched else None


async def _record_depth_refusal(*, exc, current_user, endpoint, x_via_mcp):
    """Audit row + a FAILED collaboration activity on the caller. Best-effort:
    the caller raises the refusal whether or not either write lands."""
    await platform_audit_service.log(
        event_type=AuditEventType.EXECUTION,
        event_action=INTER_AGENT_DEPTH_EXCEEDED,
        source="mcp" if x_via_mcp else "api",
        actor_agent_name=exc.caller,
        actor_email=getattr(current_user, "email", None),
        mcp_key_id=getattr(current_user, "mcp_key_id", None),
        mcp_key_name=getattr(current_user, "mcp_key_name", None),
        mcp_scope=getattr(current_user, "mcp_scope", None),
        target_type="agent",
        target_id=exc.target,
        endpoint=endpoint,
        details={"depth": exc.depth, "max_depth": exc.max_depth,
                 "exhausted_by": exc.exhausted_by},
    )
    if exc.caller is None:
        # #2973: an unvouched event loopback names no calling agent; the audit
        # row above is the record, and there is no edge to draw.
        return
    activity_id = await activity_service.track_activity(
        agent_name=exc.caller,
        activity_type=ActivityType.AGENT_COLLABORATION,
        user_id=getattr(current_user, "id", None),
        triggered_by="agent",
        related_execution_id=None,
        details={
            "source_agent": exc.caller,
            "target_agent": exc.target,
            "action": "refused",
            "error_code": INTER_AGENT_DEPTH_EXCEEDED,
            "depth": exc.depth,
            "max_depth": exc.max_depth,
            "exhausted_by": exc.exhausted_by,
        },
    )
    await activity_service.complete_activity(
        activity_id,
        status=ActivityState.FAILED,
        error=f"{INTER_AGENT_DEPTH_EXCEEDED}: depth {exc.depth} > {exc.max_depth}",
    )


def _exhausted_by(caller: Optional[str], from_rows: int, claimed: Optional[int]) -> Optional[dict]:
    """Which hop set a refused depth (#4357). Read only on the refusal path.

    The signed event claim when it is deeper than the caller's rows; otherwise
    (a tie included) the caller's deepest running row. A read failure answers
    None — the refusal stands either way.
    """
    if claimed is not None and claimed > from_rows:
        return {"kind": "event_claim", "chain_depth": claimed}
    if not caller:
        return None
    try:
        row = db.get_deepest_running_chain_row(caller)
    except Exception:  # noqa: BLE001 — naming the hop never blocks the refusal
        logger.exception("[#4357] could not read the deepest running row of %s", caller)
        return None
    if not row:
        return None
    return {
        "execution_id": row.get("id"),
        "chain_depth": row.get("chain_depth"),
        "triggered_by": row.get("triggered_by"),
        "source_agent": row.get("source_agent_name"),
    }


# ---------------------------------------------------------------------------
# Run-context admission (an edition slot; inert in an OSS build)
# ---------------------------------------------------------------------------
#
# An edition module that runs a declared sequence of dispatched executions may
# refuse an agent-to-agent call made from inside that work (for example, a
# target the work did not declare). The slot sits in the one guard every
# agent-to-agent path already passes (``enforce_inter_agent_depth``: /chat,
# /task, fan-out, sessions, loops, event emits), ahead of any claim, slot or
# row. Contract for the provider: answer ``None`` quickly when the caller's
# turn is not inside such work, and handle its own faults there (an ordinary
# call must never break). A provider that RAISES is treated as a refusal: the
# seam fails closed, because the provider exists to keep a door shut.
#
# A provider that needs to know later WHAT it admitted answers
# ``RunContextAdmitted(context)`` (trinity-enterprise#1987). The platform does
# not read ``context``: it writes it, in the same insert, on every execution the
# admitted call starts (``schedule_executions.run_context``), however late and in
# whichever process the row is made: a chat or task, each fan-out child, each
# loop iteration, a session turn, a manually triggered schedule run and its
# retries, a request replayed after an approval. It restricts or describes; it
# grants nothing, and no request can set it.

RUN_CONTEXT_MAX_CHARS = 16_384


@dataclass(frozen=True)
class RunContextAdmitted:
    """Admitted, with a note to keep on everything the call starts."""
    context: str

    def __post_init__(self) -> None:
        if not isinstance(self.context, str) or not 0 < len(self.context) <= RUN_CONTEXT_MAX_CHARS:
            raise ValueError(f"run context must be 1 to {RUN_CONTEXT_MAX_CHARS} characters of text")


RunContextAdmitter = Callable[..., Union[None, Tuple[str, str], RunContextAdmitted]]

_run_context_admitter: Optional[RunContextAdmitter] = None


def register_run_context_admitter(admitter: RunContextAdmitter) -> None:
    """Register the edition's admitter:
    ``admitter(caller_agent=, acting_execution_id=, target=)`` answers None
    (admitted), ``RunContextAdmitted(context)`` (admitted, keep this note) or
    ``(code, message)`` (refused). The last registration wins."""
    global _run_context_admitter
    _run_context_admitter = admitter
    logger.info("[dispatch_admission] run-context admitter registered")


def clear_run_context_admitter() -> None:
    """Drop the admitter — used by tests to restore the OSS no-op path."""
    global _run_context_admitter
    _run_context_admitter = None


def admit_run_context(*, current_user, target: str, caller: Optional[str]) -> None:
    """Refuse an agent-to-agent call the registered admitter refuses.

    No admitter, or no calling agent → nothing to check. Raises
    ``DelegationRefused`` (a named 403) on a refusal or a provider fault. A note
    the provider hands back is kept on the principal (``run_context_of``).
    """
    admitter = _run_context_admitter
    if admitter is None or not caller:
        return
    current_user._run_context = None  # this call's note, never an earlier one's
    acting = getattr(current_user, "_acting_execution_id", None)
    try:
        refusal = admitter(caller_agent=caller, acting_execution_id=acting, target=target)
        if isinstance(refusal, RunContextAdmitted):
            current_user._run_context = refusal.context
            return
    except Exception:  # noqa: BLE001 — fail closed: the slot exists to keep a door shut
        logger.exception("[dispatch_admission] run-context admitter failed; refusing %s -> %s",
                         caller, target)
        refusal = (RUN_CONTEXT_CHECK_FAILED,
                   "This call could not be checked against the work it was made from; "
                   "it was not dispatched.")
    if refusal:
        code, message = refusal
        logger.warning("[dispatch_admission] refused %s -> %s: %s", caller, target, code)
        raise DelegationRefused(caller, target, code, message)


def run_context_of(current_user) -> Optional[str]:
    """What the admitter noted about this request's admitted call, to stamp on
    every execution it starts (``TaskExecutionFields.run_context``); else None."""
    context = getattr(current_user, "_run_context", None)
    return context if isinstance(context, str) else None


async def enforce_inter_agent_depth(
    *, current_user, target: str, endpoint: str, x_via_mcp: Optional[str]
) -> Optional[int]:
    """The chain-depth guard (#2806). Returns the depth to stamp on the child
    row, ``None`` for a root, or raises ``InterAgentDepthExceeded``.

    ``depth = 1 + MAX(chain_depth)`` over the calling agent's running rows,
    keyed on the principal, so neither omitting ``X-Source-Agent`` nor citing a
    stale ``parent_execution_id`` lowers it. Call it AFTER target access has
    resolved (the uniform 404 stays first, Invariant #8) and BEFORE the
    idempotency claim, capacity acquire and row insert (Invariant #18).

    A non-agent principal returns ``None`` without touching the DB. The depth
    query is NOT guarded: the row insert that follows would fail the same way.
    """
    caller = _chain_caller(current_user)
    # #2973: an EVT-001 loopback carries the depth the backend computed at
    # emit (or the terminal row's depth + 1) as a signed claim. It must be read
    # BEFORE the root early-return: an event emitted on another agent's behalf
    # is not vouched, so it has no caller but still has a depth.
    claimed = getattr(current_user, "loopback_chain_depth", None)
    if isinstance(claimed, bool) or not isinstance(claimed, int):
        claimed = None
    if caller is None and claimed is None:
        return None
    admit_run_context(current_user=current_user, target=target, caller=caller)
    max_depth = _max_chain_depth()
    from_rows = 1 + db.get_max_running_chain_depth(caller) if caller else 0
    depth = from_rows
    if claimed is not None:
        depth = max(depth, claimed)
    if depth <= max_depth:
        return depth
    exc = InterAgentDepthExceeded(
        caller, target, depth, max_depth,
        exhausted_by=_exhausted_by(caller, from_rows, claimed),
    )
    logger.warning("[#2806] refused %s (%s)", exc, endpoint)
    try:
        await _record_depth_refusal(
            exc=exc, current_user=current_user, endpoint=endpoint, x_via_mcp=x_via_mcp,
        )
    except Exception:  # noqa: BLE001 — recording is best-effort; the refusal is not
        logger.exception("[#2806] failed to record the depth refusal for %s", exc)
    raise exc


async def _audit_idempotent_replay(
    *, name, endpoint, x_via_mcp, x_source_agent,
    current_user, idempotency_key, idem,
):
    """Emit the idempotent-replay audit row (shared by /chat and /task)."""
    connector_key = turn_tier_service.is_connector_key(current_user)
    # #2323 — attribution comes from the presented credential on `current_user`,
    # never from `X-MCP-Key-Id`/`X-MCP-Key-Name`. Those arrived as plain
    # `Header(None)` on routes gated by `get_current_user` alone and were
    # validated nowhere, so honouring them let any authenticated caller forge the
    # credential named in the two highest-volume audit events on the platform.
    # #2389 finished the removal: the headers are no longer declared on any route
    # and `backlog_service` no longer persists them into the replay blob, so the
    # forgery can no longer surface minutes later on queue drain either. The
    # principal knows which key it presented; that is the only trustworthy
    # source, and it works on the agent-to-agent branch too, where `actor_user`
    # is deliberately None.
    await platform_audit_service.log(
        event_type=AuditEventType.EXECUTION,
        event_action="idempotent_replay",
        source="mcp" if x_via_mcp else "api",
        # #5227: a connector key's replay is nobody's, as its `chat_started` row
        # is: the key is the actor (`mcp_client`, the key's id), no email.
        actor_user=current_user if not (x_source_agent or connector_key) else None,
        actor_agent_name=x_source_agent,
        # ent#614: `x_source_agent` arrives RESOLVED by the router
        # (`dependencies.resolve_source_agent`) — an agent key naming itself or
        # the event loopback's vouched value, never a raw client header — so the
        # agent branch is now reachable only by an actual agent. On that branch
        # the resolver yields no email, so the key OWNER is carried explicitly:
        # the join back to the human that an agent row otherwise lacks.
        actor_email=None if connector_key else getattr(current_user, "email", None),
        mcp_key_id=getattr(current_user, "mcp_key_id", None),
        mcp_key_name=getattr(current_user, "mcp_key_name", None),
        mcp_scope=getattr(current_user, "mcp_scope", None),
        target_type="agent",
        target_id=name,
        endpoint=endpoint,
        details={
            "idempotency_key": idempotency_key,
            "execution_id": idem.execution_id,
            "in_flight": idem.in_flight,
        },
    )


async def _audit_chat_started(
    *, name, x_via_mcp, x_source_agent, current_user,
    execution_id, queue_result, source, message,
):
    """Emit the chat_started audit row on a successful /chat admission."""
    connector_key = turn_tier_service.is_connector_key(current_user)
    # #2323 — attribution comes from the presented credential on `current_user`,
    # never from `X-MCP-Key-Id`/`X-MCP-Key-Name`. Those arrived as plain
    # `Header(None)` on routes gated by `get_current_user` alone and were
    # validated nowhere, so honouring them let any authenticated caller forge the
    # credential named in the two highest-volume audit events on the platform.
    # #2389 finished the removal: the headers are no longer declared on any route
    # and `backlog_service` no longer persists them into the replay blob, so the
    # forgery can no longer surface minutes later on queue drain either. The
    # principal knows which key it presented; that is the only trustworthy
    # source, and it works on the agent-to-agent branch too, where `actor_user`
    # is deliberately None.
    await platform_audit_service.log(
        event_type=AuditEventType.EXECUTION,
        event_action="chat_started",
        source="mcp" if x_via_mcp else "api",
        # #5227: a connector key's turn is nobody's, so the key is the actor
        # (`mcp_client`, the key's id) and the row carries no email.
        actor_user=current_user if not (x_source_agent or connector_key) else None,
        actor_agent_name=x_source_agent,
        # ent#614: `x_source_agent` arrives RESOLVED by the router
        # (`dependencies.resolve_source_agent`) — an agent key naming itself or
        # the event loopback's vouched value, never a raw client header — so the
        # agent branch is now reachable only by an actual agent. On that branch
        # the resolver yields no email, so the key OWNER is carried explicitly:
        # the join back to the human that an agent row otherwise lacks.
        actor_email=None if connector_key else getattr(current_user, "email", None),
        mcp_key_id=getattr(current_user, "mcp_key_id", None),
        mcp_key_name=getattr(current_user, "mcp_key_name", None),
        # Was `"agent" if x_source_agent else ("user" if x_via_mcp else None)` —
        # a guess assembled from two client-set headers, which would have
        # reported a bounded #2323 ops key as an unbounded "user" one.
        mcp_scope=getattr(current_user, "mcp_scope", None),
        target_type="agent",
        target_id=name,
        endpoint=f"/api/agents/{name}/chat",
        request_id=None,
        details={
            "execution_id": execution_id,
            "queue_result": queue_result,
            "source": source.value if hasattr(source, "value") else str(source),
            "message_length": len(message) if message else 0,
        },
    )


async def admit_chat_request(
    *,
    name: str,
    request: ChatMessageRequest,
    current_user: User,
    x_source_agent: Optional[str],
    x_via_mcp: Optional[str],
    idempotency_key: Optional[str],
    x_trinity_execution_id: Optional[str] = None,
):
    """Admission gate for chat_with_agent (#1026 slice 1), HTTP-free.

    Runs the idempotency gate (#525), the dispatch-breaker fast-fail (#526), and
    ``CapacityManager.acquire`` (#428). Returns either:
      - a ``ChatAdmissionReplay`` — idempotent replay (router builds the 200
        snapshot response or the 409 in-flight error); or
      - a ``ChatAdmission`` — the request is cleared and carries the
        ``idem`` / ``execution_id`` / ``capacity_result`` / ``capacity`` the rest
        of the endpoint consumes.

    Raises the already-domain ``CircuitOpen`` (breaker open) / ``CapacityFull``
    (queue full) / ``EphemeralBudgetExhausted`` (ghost spent) — each after
    releasing the idempotency claim so the caller can retry. The router maps them.

    On a pull pilot (#3127) the acquire is skipped: the admission carries
    ``capacity=None`` and a ``queued_persistent`` result, and the turn is queued
    by ``chat_execution_service.run_pulled_chat_turn``.

    Raises ``InterAgentDepthExceeded`` (#2806) FIRST — before the claim, the
    breaker read and the acquire — so a refused hop leaves nothing behind.

    trinity-enterprise#751: then the skill gate, at the same point and for the
    same reason — ``SkillApprovalRequired`` / ``SkillGateRefused`` propagate to
    the app handler (202 pending / named refusal) with nothing claimed, acquired
    or written. The same Idempotency-Key replays the same approval. A
    self-approval rides ``ChatAdmission.gate`` to ``prepare_chat_execution``,
    which records it on the execution row (trinity-enterprise#752).
    """
    chain_depth = await enforce_inter_agent_depth(
        current_user=current_user,
        target=name,
        endpoint=f"/api/agents/{name}/chat",
        x_via_mcp=x_via_mcp,
    )

    # #5227: a connector key's turn names nobody and is always `mcp`, so the
    # skill gate holds exactly the row the turn would have written.
    connector_key = turn_tier_service.is_connector_key(current_user)
    gate_trigger = chat_trigger(x_source_agent, x_via_mcp, connector_key=connector_key)
    gate = await skill_gate_service.enforce(
        name,
        request_text=request.message,
        # trinity#3274: the key's name and the email reach the executor's
        # prompt beside the request.
        context_text=skill_gate_service.requester_context_text(
            mcp_key_name=getattr(current_user, "mcp_key_name", None),
            source_email=None if connector_key else recorded_email(current_user)),
        requester=skill_gate_service.requester_from_principal(
            current_user, source_agent=x_source_agent, execution_id=x_trinity_execution_id),
        triggered_by=gate_trigger,
        occurrence_key=idempotency_key,
        dispatch={
            **skill_gate_service.frozen_dispatch(
                triggered_by=gate_trigger,
                model=request.model,
                source_user_id=turn_tier_service.turn_origin_user_id(db, current_user),
                source_user_email=turn_tier_service.turn_origin_email(db, current_user, recorded_email(current_user)),
                source_agent_name=x_source_agent,
                source_mcp_key_id=getattr(current_user, "mcp_key_id", None),
                source_mcp_key_name=getattr(current_user, "mcp_key_name", None),
                chain_depth=chain_depth,
                run_context=run_context_of(current_user),
                continues_execution_id=turn_tier_service.turn_origin_execution_id(db, current_user),
            ),
            **skill_gate_service.frozen_wake(request),
            # ent#1105: a held request keeps the project it would have run for.
            **skill_gate_service.frozen_project(
                agent_name=name, principal=current_user,
                requested_project_id=getattr(request, "project_id", None),
                triggered_by=gate_trigger),
        },
    )

    # RELIABILITY-006 (#525): idempotency gate. Short-circuit duplicate
    # requests before consuming a capacity slot. The header is optional — when
    # absent, dedup is off and the request proceeds normally (back-compat).
    # trinity-enterprise#830: a client-chosen key is scoped to its caller.
    idem = idempotency_service.begin(
        idempotency_service.make_caller_scope(name, current_user), idempotency_key
    )
    idem = _reclaim_ended_receipt(_reclaim_stale_claim(idem, name=name), name=name)
    if idem.replay:
        await _audit_idempotent_replay(
            name=name, endpoint=f"/api/agents/{name}/chat", x_via_mcp=x_via_mcp,
            x_source_agent=x_source_agent, current_user=current_user,
            idempotency_key=idempotency_key, idem=idem,
        )
        return ChatAdmissionReplay(
            execution_id=idem.execution_id, in_flight=idem.in_flight, snapshot=idem.snapshot,
        )

    # Determine execution source
    source = ExecutionSource.AGENT if x_source_agent else ExecutionSource.USER

    # CAPACITY-CONSOLIDATE (#428): single CapacityManager.acquire call. /chat
    # shares the agent's parallel pool with /task and spills to an in-memory
    # queue (depth 3) when the pool is full.
    capacity = get_capacity_manager()
    chat_execution_id = str(_uuid.uuid4())
    chat_timeout = db.get_execution_timeout(name)
    max_parallel_tasks = db.get_max_parallel_tasks(name)
    # #526 F1: /chat does NOT record dispatch outcomes, so it must NOT consume a
    # half-open probe permit — gate with a PURE STATE READ and let /task drive
    # recovery. acquire() runs WITHOUT breaker_enabled.
    if dispatch_breaker_active(name):
        from services.dispatch_breaker import DispatchBreaker
        _disp = DispatchBreaker(name).to_dict()
        if _disp.get("state") == "open":
            logger.warning(f"[Chat] Agent '{name}' dispatch circuit open, rejecting request")
            # Nothing dispatched — release the idempotency claim so the caller
            # can retry with the same key once the breaker recovers (#525).
            idempotency_service.fail(idem)
            raise CircuitOpen(name, int(_disp.get("retry_after_seconds") or 0))

    # #3127: on a pull pilot /chat takes no slot here. The turn goes onto the
    # durable queue in ``chat_execution_service.run_pulled_chat_turn`` and the
    # agent's worker pool is its capacity; ``capacity=None`` selects that path.
    if pull_pilot.pull_owns_dispatch(name, gate_trigger):
        queue_result = "queued"
        logger.info(f"[Chat] Agent '{name}' execution {chat_execution_id}: pull queue")
        await _audit_chat_started(
            name=name, x_via_mcp=x_via_mcp, x_source_agent=x_source_agent,
            current_user=current_user, execution_id=chat_execution_id,
            queue_result=queue_result, source=source, message=request.message,
        )
        return ChatAdmission(
            idem=idem,
            execution_id=chat_execution_id,
            capacity_result=AcquireResult(
                state="queued_persistent", execution_id=chat_execution_id,
                pull=True,
            ),
            capacity=None,
            queue_result=queue_result,
            chat_timeout=chat_timeout,
            chain_depth=chain_depth,
            # ent#752: the row's setup records a self-approval from this.
            gate=gate,
        )
    try:
        capacity_result = await capacity.acquire(
            agent_name=name,
            execution_id=chat_execution_id,
            max_concurrent=max_parallel_tasks,
            message_preview=request.message[:100] if request.message else "",
            timeout_seconds=chat_timeout,
            overflow_policy="queue_in_memory",
            source=source,
            source_agent=x_source_agent,
            # #5227: the queued item names nobody for a connector key, as its row does.
            source_user_id=None if connector_key else str(current_user.id),
            source_user_email=None if connector_key else recorded_email(current_user),
            message=request.message,
        )
        queue_result = (
            "running"
            if capacity_result.state == "admitted"
            else f"queued:{capacity_result.queue_position}"
        )
        logger.info(f"[Chat] Agent '{name}' execution {chat_execution_id}: {queue_result}")
        await _audit_chat_started(
            name=name, x_via_mcp=x_via_mcp, x_source_agent=x_source_agent,
            current_user=current_user, execution_id=chat_execution_id,
            queue_result=queue_result, source=source, message=request.message,
        )
    except EphemeralBudgetExhausted:
        # trinity-enterprise#69: ghost budget spent — nothing admitted/enqueued.
        idempotency_service.fail(idem)
        raise
    except CapacityFull as e:
        logger.warning(f"[Chat] Agent '{name}' at capacity, rejecting request (reason={e.reason})")
        # Nothing dispatched — release the idempotency claim so the caller can
        # retry with the same key once capacity frees up (#525).
        idempotency_service.fail(idem)
        raise

    return ChatAdmission(
        idem=idem,
        execution_id=chat_execution_id,
        capacity_result=capacity_result,
        capacity=capacity,
        queue_result=queue_result,
        chat_timeout=chat_timeout,
        chain_depth=chain_depth,
        # trinity-enterprise#752: a self-approval is recorded by the row's
        # setup (`prepare_chat_execution`), on the id the agent receives.
        gate=gate,
    )


# #3245: the receipt shapes a dispatch stores as its `completed` row — async
# `/task` (`accepted`/`queued`), and the timed-out sync `/task` and pulled
# `/chat` (`queued_timeout`). A sync success body is never one of these.
_RECEIPT_STATUSES = frozenset({"accepted", "queued", "queued_timeout"})
# Liveness verdicts after which a receipt replay would be a lie. Everything
# else (live, succeeded, maybe_alive, indeterminate) replays.
_FRESH_AFTER = frozenset({
    idempotency_service.LIVENESS_ENDED, idempotency_service.LIVENESS_GONE,
})


def _is_dispatch_receipt(snapshot) -> bool:
    return (
        isinstance(snapshot, dict)
        and snapshot.get("async_mode") is True
        and snapshot.get("status") in _RECEIPT_STATUSES
    )


def _decision_outcome(decision) -> str:
    if not decision.enabled:
        return "no_dedup"
    if not decision.replay:
        return "new"
    return "in_flight" if decision.in_flight else "completed"


def _stale_claim_lease_seconds(name: str) -> int:
    """How long an ``in_flight`` claim is presumed alive (#3298).

    The slowest legitimate ``begin → complete`` window on ``/chat`` and
    ``/task`` is a SYNC turn: admission + capacity wait + the whole run, which
    the agent's execution timeout bounds (the SUB-003 walk re-issues inside that
    same wall clock, #2789). The slot reaper presumes a dispatch dead at
    timeout + ``SLOT_TTL_BUFFER``; a claim uses the same horizon, read per call
    so it tracks the agent's current timeout. Raises when the timeout is
    unreadable — the caller then holds the claim."""
    return int(db.get_execution_timeout(name)) + SLOT_TTL_BUFFER


def _unnamed_claim_lease_seconds(name: str) -> int:
    """The lease for a claim that never named a run (#3298 review).

    A ``/chat`` turn whose ``create_task_execution`` returned None still runs,
    with nothing on its claim to ask liveness of. It can wait behind up to
    ``IN_MEMORY_DEPTH`` turns, each bounded by the agent's timeout, before its
    own run starts, so the plain lease could reclaim a request that is only
    queued and run it twice. Hold such a claim for the whole queue's worth of
    turns plus its own, plus the slot buffer."""
    return (IN_MEMORY_DEPTH + 1) * int(db.get_execution_timeout(name)) + SLOT_TTL_BUFFER


def _reclaim_stale_claim(idem, *, name: str):
    """Let a retry dispatch when the ``in_flight`` claim it hit was left by a
    process that died (#3298). Shared by ``/chat`` and ``/task``.

    Before #3298 such a claim answered 409 for the whole 24 h TTL: only the
    claiming request's own ``complete``/``fail`` ever moved it. Now, at replay
    time (no terminal writer gains a side effect, #1804), a claim is reclaimed
    only when BOTH hold:

    * its lease has passed — no move for the agent's timeout + slot buffer
      (``_stale_claim_lease_seconds``; a claim that names no run waits out
      a full in-memory queue, ``_unnamed_claim_lease_seconds``); and
    * the run it names has ended or is gone (#3245's liveness), or it never
      named one (the process died before creating the row). A run still live —
      or one that SUCCEEDED — keeps the 409: re-dispatching a run that is
      working, or that already did the work, is the duplicate this key exists
      to prevent. The watchdog ends an orphaned live row, after which a retry
      reclaims.

    The reclaim is a compare-and-delete on the owner token the retry saw, and
    the claim is taken again exactly once (no loop): two racing retries start
    one run. The original request, if it was only slow, then finds its token
    gone, so its late ``complete``/``fail`` changes nothing. ``sched:`` keys are
    the scheduler's own and never reclaimed. Any doubt (unreadable timeout or
    claim time, a liveness read that cannot tell, a delete error) holds.
    """
    if not (idem.replay and idem.in_flight):
        return idem
    if str(idem.key or "").startswith("sched:"):
        return idem
    try:
        lease = (_stale_claim_lease_seconds(name) if idem.execution_id
                 else _unnamed_claim_lease_seconds(name))
        age = (idempotency_service._now() - parse_iso_timestamp(idem.claimed_at)).total_seconds()
    except Exception as e:  # noqa: BLE001 — a claim that cannot be dated is held
        logger.info("[#3298] claim_hold agent=%s reason=undatable (%s)", name, e)
        return idem
    if age < lease:
        return idem
    if idem.execution_id:
        verdict = idempotency_service.execution_liveness(idem.execution_id, name).verdict
        if verdict not in _FRESH_AFTER:
            logger.info(
                "[#3298] claim_hold agent=%s exec=%s verdict=%s age=%ds lease=%ds",
                name, idem.execution_id, verdict, int(age), lease,
            )
            return idem
    else:
        verdict = "no_execution"
    cas = idempotency_service.reclaim_in_flight(idem)
    if not cas:
        # None: the delete raised; False: another retry (or the owner) moved the
        # claim first — answer what the key says now, without a second attempt.
        logger.info(
            "[#3298] claim_reclaim agent=%s exec=%s verdict=%s cas=%s outcome=in_flight",
            name, idem.execution_id, verdict, "error" if cas is None else "no_match",
        )
        return idem
    decision = idempotency_service.begin(idem.scope, idem.key)
    logger.info(
        "[#3298] claim_reclaim agent=%s stale_exec=%s verdict=%s age=%ds lease=%ds cas=deleted outcome=%s",
        name, idem.execution_id, verdict, int(age), lease, _decision_outcome(decision),
    )
    return decision


def _reclaim_ended_receipt(idem, *, name: str):
    """Let a retry dispatch fresh when the receipt it would replay names a run
    that ended without success (#3245). Shared by ``/chat`` and ``/task``.

    Before #3245 the stored receipt replayed for 24h even after its run
    failed, so a caller retrying word for word got the dead run back forever.
    This runs at replay time, between ``begin`` and the replay branch: it adds
    no side effect to any terminal writer (#1804) and heals rows written
    before the fix. Only receipt-shaped ``completed`` snapshots are checked;
    ``sched:`` keys are the scheduler's own and never reclaimed. On an ended
    or gone run the row is compare-and-deleted (only while it still names the
    dead execution, so two racing retries start one run) and the key is
    claimed again exactly once — no loop. A delete error replays the original.
    Returns the decision the caller should act on.
    """
    if not (idem.replay and not idem.in_flight and idem.execution_id):
        return idem
    if str(idem.key or "").startswith("sched:"):
        return idem
    if not _is_dispatch_receipt(idem.snapshot):
        return idem
    liveness = idempotency_service.execution_liveness(idem.execution_id, name)
    verdict = liveness.verdict
    if verdict == idempotency_service.LIVENESS_MAYBE_ALIVE:
        hold_until = liveness.hold_until.isoformat() if liveness.hold_until else None
        logger.info(
            "[#3245] receipt_hold agent=%s stale_exec=%s verdict=%s until=%s",
            name, idem.execution_id, verdict, hold_until,
        )
        return idem
    if verdict not in _FRESH_AFTER:
        return idem
    cas = idempotency_service.discard_replay_of(idem.scope, idem.key, idem.execution_id)
    if cas is None:
        logger.info(
            "[#3245] receipt_reclaim agent=%s stale_exec=%s verdict=%s cas=error "
            "outcome=replay_original replay_exec=%s",
            name, idem.execution_id, verdict, idem.execution_id,
        )
        return idem
    decision = idempotency_service.begin(idem.scope, idem.key)
    logger.info(
        "[#3245] receipt_reclaim agent=%s stale_exec=%s verdict=%s cas=%s outcome=%s "
        "replay_exec=%s",
        name, idem.execution_id, verdict, "deleted" if cas else "no_match",
        _decision_outcome(decision), decision.execution_id if decision.replay else None,
    )
    return decision


def reclaim_dead_claim(idem, *, name: str):
    """The decision to act on after ``begin``, once a dead claim has been taken
    back: a claim left ``in_flight`` by a process that died (#3298), then a
    receipt whose run ended without success (#3245).

    The public entry point for a trigger boundary outside this module that
    keeps its own claim (the MCP inline-auth chat door,
    trinity-enterprise#1412). It runs the same two steps, in the same order,
    as the two seams here, which keep their own call: ``name`` is the agent,
    and ``idem`` the decision ``begin`` returned for the caller's own scope.
    The caller must settle the claim with the decision this RETURNS, since a
    reclaim takes the claim again under a new owner token.
    """
    return _reclaim_ended_receipt(_reclaim_stale_claim(idem, name=name), name=name)


def begin_task_idempotency(
    *,
    name: str,
    idempotency_key: Optional[str],
    current_user,
):
    """Open the ``/task`` idempotency claim (#525).

    Returns ``(idem, replay)`` — ``replay`` is a ``ChatAdmissionReplay`` when the
    key matched a prior request (router builds the 409 / snapshot response),
    else ``None`` and the caller proceeds with ``idem``. Auditing the replay is
    the caller's job (it must run under the request's audit context), done via
    ``audit_idempotent_replay`` below.
    """
    # trinity-enterprise#830: a client-chosen key is scoped to its caller.
    idem = idempotency_service.begin(
        idempotency_service.make_caller_scope(name, current_user), idempotency_key
    )
    idem = _reclaim_ended_receipt(_reclaim_stale_claim(idem, name=name), name=name)
    if idem.replay:
        return idem, ChatAdmissionReplay(
            execution_id=idem.execution_id, in_flight=idem.in_flight, snapshot=idem.snapshot,
        )
    return idem, None


async def audit_idempotent_replay(
    *, name, endpoint, x_via_mcp, x_source_agent,
    current_user, idempotency_key, idem,
):
    """Public wrapper so ``/task`` can emit the same replay audit row.

    #2323 dropped `x_mcp_key_id`/`x_mcp_key_name` from this signature rather
    than accepting-and-ignoring them: a parameter nothing reads is how a
    forgeable value quietly finds a new consumer later.
    """
    await _audit_idempotent_replay(
        name=name, endpoint=endpoint, x_via_mcp=x_via_mcp,
        x_source_agent=x_source_agent, current_user=current_user,
        idempotency_key=idempotency_key, idem=idem,
    )
