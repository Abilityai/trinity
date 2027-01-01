"""Execution-row create/update lifecycle, dispatch marker, and execution getters."""

import json
import logging
from dataclasses import asdict
from datetime import datetime
from typing import NamedTuple, Optional, List, Dict, Tuple

from sqlalchemy import select, insert, update, and_, case, func, or_, text

from ..engine import get_engine
from ..query_helpers import latest_per_group, persons_workspace_turn, shared_scheduled_runs, viewer_scope
from ..tables import (
    schedule_executions,
)
from db_models import ScheduleExecution
from ..write_params import ExecutionResult, ExecutionSource, TaskExecutionFields
from models import TaskExecutionStatus
from utils.helpers import (
    duration_ms_between,
    parse_iso_timestamp,
    terminal_completed_at,
    to_utc_iso,
    utc_now_iso,
)
from ._common import _norm_ts, cost_unreported_sql, on_opencode_sql
from utils import request_memo
from utils.sign_in_token import is_sign_in_grant

logger = logging.getLogger(__name__)

# #4891: list rows carry a short reason, never the full error text.
_ERROR_HEAD_CHARS = 1000
_SHORT_ERROR_MAX = 200


# What a list says of a scheduled run that is listed by status and times only.
# An allowlist: a column added to the list later stays out until it is named.
SCHEDULED_RUN_STATUS_FIELDS = (
    "id", "schedule_id", "agent_name", "status", "started_at", "completed_at", "duration_ms", "triggered_by",
)


class OpenCodeRunGap(NamedTuple):
    """What an OpenCode run's row does not know (#5389)."""

    cost_unreported: bool      # no cost from its provider, or not yet
    impossible_context: bool   # the recorded use is larger than the window


def _or_started_by(mine, started_by: Optional[Tuple[str, str]], dispatched_with: Optional[Tuple[str, str]]):
    """`mine`, widened by the runs a by-id read opens to the same caller. Each
    pair counts only when both halves are non-empty strings: a missing link or
    agent never means "IS NULL"."""
    # #4173: what one turn started = (the dispatching agent, the link its
    # dispatches record).
    caller, link = started_by or (None, None)
    if isinstance(caller, str) and caller and isinstance(link, str) and link:
        mine = or_(mine, and_(
            schedule_executions.c.continues_execution_id == link,
            schedule_executions.c.source_agent_name == caller,
        ))
    # trinity-enterprise#1844: what one agent's key dispatched = (the agent, the
    # key's id). A sign-in grant is no key's id (trinity-enterprise#1752).
    agent, key_id = dispatched_with or (None, None)
    if (isinstance(agent, str) and agent and isinstance(key_id, str) and key_id
            and not is_sign_in_grant(key_id)):
        mine = or_(mine, and_(
            schedule_executions.c.source_agent_name == agent,
            schedule_executions.c.source_mcp_key_id == key_id,
        ))
    return mine


def _short_error(error: Optional[str]) -> Optional[str]:
    """The first non-empty line of an execution's error, cut to
    ``_SHORT_ERROR_MAX`` characters (ending in an ellipsis when cut); None
    when the row carries no error."""
    if not error:
        return None
    line = next((ln.strip() for ln in error.splitlines() if ln.strip()), "")
    if not line:
        return None
    if len(line) > _SHORT_ERROR_MAX:
        line = line[: _SHORT_ERROR_MAX - 1].rstrip() + "…"
    return line


class ExecutionRequester(NamedTuple):
    """Who a run is for (`get_execution_requester`). `source_mcp_key_id` is an
    MCP key's id or a sign-in grant (`utils/sign_in_token.py`).
    `triggered_by` is the label the platform wrote when it created the row;
    the peer rule asks a registered run-grant provider only for a run whose
    label it was registered for (`peer_skill_policy.granted_skills`)."""
    agent_name: str
    status: str
    source_agent_name: Optional[str]
    source_mcp_key_id: Optional[str]
    triggered_by: Optional[str] = None


# #378: Error-message marker written by cleanup_service._process_stale_slot_reclaims
# when Phase 3 fails an execution. Used to scope the residual-race WARNING log
# below so it doesn't misfire on other legitimate FAILED→SUCCESS transitions
# (e.g. Phase 0 auto-terminate, Phase 1 stale cleanup, startup recovery).


class ScheduleExecutionsMixin:
    """Execution lifecycle writers + getters (incl. #1082 CAS update_execution_status)."""

    @staticmethod
    def _row_to_schedule_execution(row) -> ScheduleExecution:
        """Convert a schedule_executions row to a ScheduleExecution model."""
        row_keys = row.keys()
        return ScheduleExecution(
            id=row["id"],
            schedule_id=row["schedule_id"],
            agent_name=row["agent_name"],
            status=row["status"],
            # Use parse_iso_timestamp to handle both 'Z' and non-'Z' timestamps
            started_at=parse_iso_timestamp(row["started_at"]),
            completed_at=parse_iso_timestamp(row["completed_at"]) if row["completed_at"] else None,
            duration_ms=row["duration_ms"],
            message=row["message"],
            response=row["response"],
            error=row["error"],
            triggered_by=row["triggered_by"],
            context_used=row["context_used"] if "context_used" in row_keys else None,
            context_max=row["context_max"] if "context_max" in row_keys else None,
            cost=row["cost"] if "cost" in row_keys else None,
            tool_calls=row["tool_calls"] if "tool_calls" in row_keys else None,
            execution_log=row["execution_log"] if "execution_log" in row_keys else None,
            # Origin tracking fields (AUDIT-001)
            source_user_id=row["source_user_id"] if "source_user_id" in row_keys else None,
            source_user_email=row["source_user_email"] if "source_user_email" in row_keys else None,
            source_agent_name=row["source_agent_name"] if "source_agent_name" in row_keys else None,
            source_mcp_key_id=row["source_mcp_key_id"] if "source_mcp_key_id" in row_keys else None,
            source_mcp_key_name=row["source_mcp_key_name"] if "source_mcp_key_name" in row_keys else None,
            # Session resume support (EXEC-023)
            claude_session_id=row["claude_session_id"] if "claude_session_id" in row_keys else None,
            # Model selection (MODEL-001)
            model_used=row["model_used"] if "model_used" in row_keys else None,
            # Fan-out linkage (FANOUT-001)
            fan_out_id=row["fan_out_id"] if "fan_out_id" in row_keys else None,
            # Subscription usage tracking (SUB-004)
            subscription_id=row["subscription_id"] if "subscription_id" in row_keys else None,
            # Persistent backlog (BACKLOG-001)
            queued_at=parse_iso_timestamp(row["queued_at"])
                if "queued_at" in row_keys and row["queued_at"] else None,
            backlog_metadata=row["backlog_metadata"] if "backlog_metadata" in row_keys else None,
            # Retry tracking (RETRY-001)
            attempt_number=row["attempt_number"] if "attempt_number" in row_keys and row["attempt_number"] else 1,
            retry_of_execution_id=row["retry_of_execution_id"] if "retry_of_execution_id" in row_keys else None,
            retry_scheduled_at=parse_iso_timestamp(row["retry_scheduled_at"])
                if "retry_scheduled_at" in row_keys and row["retry_scheduled_at"] else None,
            # Validation tracking (VALIDATE-001)
            business_status=row["business_status"] if "business_status" in row_keys else None,
            validated_at=parse_iso_timestamp(row["validated_at"])
                if "validated_at" in row_keys and row["validated_at"] else None,
            validation_execution_id=row["validation_execution_id"] if "validation_execution_id" in row_keys else None,
            validates_execution_id=row["validates_execution_id"] if "validates_execution_id" in row_keys else None,
            # Auto-compact observability (Bundle B)
            compact_metadata=row["compact_metadata"] if "compact_metadata" in row_keys else None,
            # Turn-integrity flags (#2467)
            turn_integrity=row["turn_integrity"] if "turn_integrity" in row_keys else None,
            # Reader-race auto-retry (#678)
            retry_count=row["retry_count"] if "retry_count" in row_keys and row["retry_count"] is not None else 0,
            # Lease-reaper re-delivery counter (#1081 Phase 3, #429/#1402)
            redelivery_count=row["redelivery_count"]
                if "redelivery_count" in row_keys and row["redelivery_count"] is not None else 0,
            # Channel delivery target (ent#117)
            source_channel=row["source_channel"] if "source_channel" in row_keys else None,
            source_channel_chat_id=row["source_channel_chat_id"] if "source_channel_chat_id" in row_keys else None,
            source_channel_thread=row["source_channel_thread"] if "source_channel_thread" in row_keys else None,
            # Binding-agent for channel report-back (ent#265)
            source_channel_agent=row["source_channel_agent"] if "source_channel_agent" in row_keys else None,
            source_channel_client=row["source_channel_client"] if "source_channel_client" in row_keys else None,
            open_canvas_id=row["open_canvas_id"] if "open_canvas_id" in row_keys else None,
            # Inter-agent chain depth (#2806); NULL = root.
            chain_depth=row["chain_depth"] if "chain_depth" in row_keys else None,
            # Verified AAuth peer of an inbound A2A call (ent#862); NULL otherwise.
            a2a_caller_identity=row["a2a_caller_identity"]
                if "a2a_caller_identity" in row_keys else None,
            # The platform-recorded turn this row continues (ent#1225).
            continues_execution_id=row["continues_execution_id"]
                if "continues_execution_id" in row_keys else None,
            # The record of a script playbook run (#1512); NULL = a model run.
            script_run=row["script_run"] if "script_run" in row_keys else None,
            # The account a door verified and matched at dispatch (abilityai/trinity-enterprise#1625).
            source_matched_user_id=row["source_matched_user_id"]
                if "source_matched_user_id" in row_keys else None,
        )

    # =========================================================================
    # Schedule Execution Management
    # =========================================================================

    def create_task_execution(
        self,
        agent_name: str,
        message: str,
        triggered_by: str = "manual",
        fields: Optional[TaskExecutionFields] = None,
        *,
        execution_id: Optional[str] = None,
        schedule_id: Optional[str] = None,
    ) -> Optional[ScheduleExecution]:
        """Create a new execution record for a manual/API-triggered task (no schedule).

        `schedule_id` (trinity-enterprise#1437): the one exception — the replay
        of a schedule's run that a skill gate held, so it is rated by the
        schedule's creator as its run would have been. None is `__manual__`.

        Args:
            agent_name: Target agent name
            message: Task message
            triggered_by: Trigger type - "manual", "mcp", "agent", "fan_out", "loop"
            fields: every optional column, as a `TaskExecutionFields` (#1482):
            source_user_id: User ID who triggered (for manual/mcp triggers)
            source_user_email: User email (denormalized for queries)
            source_agent_name: Calling agent name (for agent-to-agent)
            source_mcp_key_id: MCP API key ID (for mcp/agent triggers)
            source_mcp_key_name: MCP API key name (denormalized)
            model_used: Model used for this execution (MODEL-001)
            fan_out_id: Parent fan-out operation ID (FANOUT-001)
            fan_out_task_id: The caller's own id for this subtask within the
                batch (#2524). Persisted so the aggregate can be rebuilt from
                the rows rather than from a dict in the dispatching process.
            loop_id: Parent loop ID (#740) — iterations of a sequential loop
            subscription_id: Subscription active at record time (SUB-004)
            source_channel_agent: Binding-agent for channel report-back (ent#265).
            source_channel_client: WHICH client the context belongs to — the
                portal recipient check (ent#457 review). NULL on every
                pre-existing row; the resolver fails closed on NULL.
                Set ONLY when channel context is inherited from a parent
                execution; None for direct rows (reporter falls back to the
                executing agent).
            chain_depth: Agent-to-agent hops from a non-agent root (#2806).
                Set only on the child row of an agent-principal call; None
                (read as 0) on every root.
        """
        f = asdict(fields or TaskExecutionFields())
        # trinity-enterprise#751: a caller may pass the id it already wrote
        # elsewhere — the skill gate claims its approved run under an id before
        # the row exists, so a crash in between is detectable, not lost.
        execution_id = execution_id or self._generate_id()
        now = utc_now_iso()

        with get_engine().begin() as conn:
            conn.execute(
                insert(schedule_executions).values(
                    id=execution_id,
                    # Special marker for manual/API-triggered tasks; a gated
                    # schedule replay keeps its schedule (trinity-enterprise#1437).
                    schedule_id=schedule_id or "__manual__",
                    agent_name=agent_name,
                    status=TaskExecutionStatus.RUNNING,
                    started_at=now,
                    message=message,
                    triggered_by=triggered_by,
                    **f,
                )
            )

        # `fan_out_task_id` is persisted but not on the ScheduleExecution model
        # (the aggregate reads it back from the rows, #2524).
        f.pop("fan_out_task_id")
        return ScheduleExecution(
                id=execution_id,
                schedule_id=schedule_id or "__manual__",
                agent_name=agent_name,
                status=TaskExecutionStatus.RUNNING,
                started_at=datetime.fromisoformat(now),
                message=message,
                triggered_by=triggered_by,
                **f,
            )

    def get_max_running_chain_depth(self, agent_name: str) -> int:
        """Deepest `chain_depth` among `agent_name`'s RUNNING rows, 0 if none (#2806).

        The chain-depth guard stamps a child `1 + this`. Only `running` rows
        count: every row is inserted RUNNING, so a caller mid-turn is always
        visible, while `queued` / `pending_retry` rows are not executing and so
        cannot be the one making the call. NULL depths (roots) read as 0.
        Taking the MAX means a caller cannot lower it while it has a running
        execution — the guard fails toward over-refusal.
        """
        with get_engine().connect() as conn:
            value = conn.execute(
                select(func.max(schedule_executions.c.chain_depth)).where(
                    and_(
                        schedule_executions.c.agent_name == agent_name,
                        schedule_executions.c.status == TaskExecutionStatus.RUNNING,
                    )
                )
            ).scalar()
        return int(value or 0)

    def has_execution_with_status(
        self, agent_name: str, statuses, triggered_by: Optional[str] = None,
    ) -> bool:
        """True when `agent_name` has a row in one of `statuses` (#4733).

        Optionally only rows of one trigger. One indexed EXISTS — the caller
        wake reads "is a wake of this agent still queued or running?" and "is
        any run of it running?" from the rows, never from a Redis hint.
        """
        conditions = [
            schedule_executions.c.agent_name == agent_name,
            schedule_executions.c.status.in_([str(getattr(s, "value", s)) for s in statuses]),
        ]
        if triggered_by is not None:
            conditions.append(schedule_executions.c.triggered_by == triggered_by)
        with get_engine().connect() as conn:
            found = conn.execute(
                select(schedule_executions.c.id).where(and_(*conditions)).limit(1)
            ).first()
        return found is not None

    def get_deepest_running_chain_row(self, agent_name: str) -> Optional[Dict]:
        """The RUNNING row of `agent_name` that `get_max_running_chain_depth` reads (#4357).

        Read only when a hop is refused, so the refusal can name the execution
        that exhausted the depth. Roots (NULL depth) are skipped — PostgreSQL
        sorts NULLs first in DESC — and only the four columns the refusal
        reports are read: never a person, a channel or message text. None when
        no running row carries a depth.
        """
        c = schedule_executions.c
        with get_engine().connect() as conn:
            row = conn.execute(
                select(c.id, c.chain_depth, c.triggered_by, c.source_agent_name)
                .where(
                    and_(
                        c.agent_name == agent_name,
                        c.status == TaskExecutionStatus.RUNNING,
                        c.chain_depth.is_not(None),
                    )
                )
                .order_by(c.chain_depth.desc().nulls_last())
                .limit(1)
            ).first()
        return dict(row._mapping) if row is not None else None

    def get_running_turn_attribution(self, agent_name: str, since: Optional[str] = None) -> List[Dict]:
        """Who each of `agent_name`'s RUNNING turns is for (trinity-enterprise#926).

        The columns `turn_tier_service` rates a turn by (its `LEDGER_COLUMNS`),
        for every running row — a Workspace turn by its channel and email, a
        delegated turn by the agent that dispatched it. Like the chain-depth
        read, only `running` counts: every row is inserted RUNNING, so a turn
        whose process could be making a request is always here.

        With ``since`` (an ISO-Z instant), also every row that ended at or
        after it: the turns that were running at some moment since then.
        """
        stmt = (
            select(
                schedule_executions.c.id,
                schedule_executions.c.agent_name,
                schedule_executions.c.source_user_id,
                schedule_executions.c.schedule_id,
                schedule_executions.c.triggered_by,
                schedule_executions.c.source_channel,
                schedule_executions.c.source_user_email,
                schedule_executions.c.source_agent_name,
                schedule_executions.c.continues_execution_id,
                schedule_executions.c.source_mcp_key_id,
                schedule_executions.c.source_matched_user_id,
            )
            .where(and_(
                schedule_executions.c.agent_name == agent_name,
                schedule_executions.c.status == TaskExecutionStatus.RUNNING if since is None else or_(
                    schedule_executions.c.status == TaskExecutionStatus.RUNNING,
                    schedule_executions.c.completed_at >= since,
                ),
            ))
        )
        # No LIMIT: a row cut off here would be a share turn missed, which
        # fails open. `idx_executions_status` keeps the read small.
        with get_engine().connect() as conn:
            return [dict(row) for row in conn.execute(stmt).mappings()]

    def create_schedule_execution(
        self,
        schedule_id: str,
        agent_name: str,
        message: str,
        triggered_by: str = "schedule",
        source: Optional[ExecutionSource] = None,
    ) -> Optional[ScheduleExecution]:
        """Create a new execution record for a scheduled task.

        Note: For schedule-triggered executions, source fields are typically NULL
        since the schedule itself is the trigger (schedule owner is tracked via schedule.owner_id).
        For manual schedule triggers, source fields may be populated.
        """
        f = asdict(source or ExecutionSource())
        execution_id = self._generate_id()
        now = utc_now_iso()

        with get_engine().begin() as conn:
            conn.execute(
                insert(schedule_executions).values(
                    id=execution_id,
                    schedule_id=schedule_id,
                    agent_name=agent_name,
                    status=TaskExecutionStatus.RUNNING,
                    started_at=now,
                    message=message,
                    triggered_by=triggered_by,
                    **f,
                )
            )

        return ScheduleExecution(
            id=execution_id,
            schedule_id=schedule_id,
            agent_name=agent_name,
            status=TaskExecutionStatus.RUNNING,
            started_at=datetime.fromisoformat(now),
            message=message,
            triggered_by=triggered_by,
            **f,
        )

    def mark_execution_dispatched(
        self, execution_id: str, async_dispatch: bool = False
    ) -> bool:
        """Mark an execution as dispatched to the agent.

        Sets claude_session_id to 'dispatched' so the no-session cleanup
        doesn't falsely mark long-running executions as failed.
        Only executions that never reach dispatch (e.g. backend crash before
        agent call) will have NULL claude_session_id and be caught by cleanup.

        #1083 fire-and-forget: when ``async_dispatch`` is True the sentinel is
        ``'dispatched_async'`` instead. This is the **durable async marker** the
        result-callback endpoint gates on (fail-closed): the callback may only
        finalize a RUNNING row carrying ``'dispatched_async'``, so it can never
        terminal-write a sync/interactive execution the backend is mid-await on
        (Codex #3 / decision 2). Both sentinels are non-NULL/non-empty, so the
        no-session sweep (``mark_no_session_executions_failed``) and the #106 /
        E-05 "running row has a session" canary treat them identically.

        Returns:
            True if execution was updated, False if not found.
        """
        sentinel = "dispatched_async" if async_dispatch else "dispatched"
        with get_engine().begin() as conn:
            result = conn.execute(
                update(schedule_executions)
                .where(
                    and_(
                        schedule_executions.c.id == execution_id,
                        schedule_executions.c.status == TaskExecutionStatus.RUNNING,
                        schedule_executions.c.claude_session_id.is_(None),
                    )
                )
                .values(claude_session_id=sentinel)
            )
            return result.rowcount > 0

    def restamp_execution_dispatch(self, execution_id: str) -> bool:
        """#2433: re-anchor a RUNNING row's clock at the moment the backend
        actually handed the call to the agent, after a park in the backend
        agent-call queue.

        ``started_at`` is written at admission, but every age check reads it
        as "the run began": the registry-blind Phase-1 stale sweep
        (``mark_stale_executions_failed``), canary E-01, the watchdog's 60s
        dispatch grace, and ``duration_ms`` at the terminal write. A long park
        therefore spent the run's own budget — a row parked 20 min and then
        run for 50 min against a 3600s timeout was bulk-FAILed **mid-run**,
        its slot TTL-reclaimed, and its ``duration_ms`` recorded the park. The
        backlog spill already defines ``started_at`` as *left the queue*
        (``queue.py``: "reset started_at so drain records a clean run window");
        the limiter is a second, hidden queue, so the same rule applies.

        The admission instant is preserved in ``queued_at`` (only when it was
        NULL — a drained backlog row keeps its own), so a parked row carries the
        same ``queued_at``/``started_at`` shape as a drained one and the wait is
        visible in the row rather than erased. CAS: RUNNING + NULL lease only
        (pull rows are owned by the lease reaper); a row that went terminal
        during the park is left alone.

        **Why re-stamping the row is what reaches ``duration_ms``:** it is
        computed in ``update_execution_status`` from THIS column, not from the
        in-coroutine ``start_time`` in ``task_execution_service`` — that one is
        taken before the capacity acquire and still spans the park, which is
        why the sibling ``execution_time_ms`` continues to measure park + run
        and is not a bug. Two clocks, two meanings: ``duration_ms`` answers
        "how long did the agent run", ``execution_time_ms`` answers "how long
        did the caller wait". (#2435 review verified this end-to-end.)

        Returns:
            True if the row was re-stamped.
        """
        now = utc_now_iso()
        with get_engine().begin() as conn:
            result = conn.execute(
                update(schedule_executions)
                .where(
                    and_(
                        schedule_executions.c.id == execution_id,
                        schedule_executions.c.status == TaskExecutionStatus.RUNNING,
                        schedule_executions.c.lease_expires_at.is_(None),
                    )
                )
                .values(
                    started_at=now,
                    # SET expressions read the pre-update row on both dialects,
                    # so this captures the ADMISSION started_at, not `now`.
                    queued_at=func.coalesce(
                        schedule_executions.c.queued_at,
                        schedule_executions.c.started_at,
                    ),
                )
            )
            return result.rowcount > 0

    def list_execution_session_ids(self, agent_name: str) -> List[str]:
        """Every session id an execution of this agent names. "Continue as Chat"
        and a paid client can continue these on Codex, so the conversation sweep
        keeps their files (trinity-enterprise#1845). The dispatch sentinels are
        in the list too; the reader takes strict ids only."""
        stmt = (
            select(schedule_executions.c.claude_session_id)
            .where(
                and_(
                    schedule_executions.c.agent_name == agent_name,
                    schedule_executions.c.claude_session_id.isnot(None),
                )
            )
            .distinct()
        )
        with get_engine().connect() as conn:
            return [row["claude_session_id"] for row in conn.execute(stmt).mappings()]

    def resume_session_belongs_to_user(
        self, agent_name: str, claude_session_id: str, user_id: int
    ) -> bool:
        """Is ``claude_session_id`` on ``agent_name`` a conversation of ``user_id`` alone?

        Yes when at least one execution on the agent carries the id and every
        execution that carries it belongs to ``user_id``. A row that names
        nobody counts as someone else's: who drove it cannot be told (a
        connector key, a visitor, a schedule).

        The authorization primitive behind EXEC-023 "Continue as Chat" (#1672).
        ``resume_session_id`` becomes ``claude --resume <id>`` inside the container,
        replaying that Claude conversation. Execution rows are **agent**-scoped
        (``accessible_agent_names``), not user-scoped, and the row's
        ``claude_session_id`` is returned in the execution payload — so on a *shared*
        agent one operator can read another's session id and resume their private
        conversation (IDOR). The caller gates on this: not theirs alone → 404
        (uniform with the Session tab's per-user 404 in ``routers/sessions.py``,
        which deliberately does not leak session-id existence).

        "Alone" is trinity-enterprise#1837. One row of the caller used to be
        enough, and the plain chat route gave every caller a row under the one
        conversation the agent kept, so each of them could resume what the
        others wrote. The same rule decides whether the chat route sends a
        person the conversation id kept for them
        (``chat_conversation.resume_id_for``).

        Matches a session id a turn actually ran under (Claude ``str(uuid4())`` or a
        Codex ``thread_id``) — the ``'dispatched'`` / ``'dispatched_async'`` dispatch
        sentinels are also stored in this column but are never a resumable session, so
        the caller rejects them before ever reaching here.
        """
        carries = and_(
            schedule_executions.c.agent_name == agent_name,
            schedule_executions.c.claude_session_id == claude_session_id,
        )
        theirs = schedule_executions.c.source_user_id == user_id
        own = select(schedule_executions.c.id).where(and_(carries, theirs)).limit(1)
        # The NULL arm is spelled out: `!=` alone is NULL for a row that names
        # nobody, and would skip exactly those rows.
        other = (
            select(schedule_executions.c.id)
            .where(and_(carries, or_(
                schedule_executions.c.source_user_id.is_(None),
                schedule_executions.c.source_user_id != user_id,
            )))
            .limit(1)
        )
        with get_engine().connect() as conn:
            if conn.execute(own).first() is None:
                return False
            return conn.execute(other).first() is None

    def update_execution_status(
        self,
        execution_id: str,
        status: str,
        result: Optional[ExecutionResult] = None,
        *,
        claim_token: Optional[str] = None,
    ) -> bool:
        """Update execution status when completed.

        `result` carries what the write records (#1482 — see `ExecutionResult`
        for which `None`s NULL a column and which leave it alone); None records
        the status alone.

        CAS contract:
        - SUCCESS writes win over RUNNING / QUEUED / PENDING_RETRY / SKIPPED and
          over a phantom-stale FAILED (so a real completion lands even if a
          cleanup path misfired first — see #378). SUCCESS is **blocked** when
          the row is already CANCELLED: a user cancel is authoritative and the
          late-arriving agent reply must not be reported as a deliverable (#671).
        - Non-success terminal writes (FAILED, CANCELLED) are guarded against
          overwriting any already-terminal status (RELIABILITY-005), preventing
          cleanup paths from silently clobbering a real completion.

        Args (fields of `result`, plus `claim_token`):
            claude_session_id: Claude Code session ID for --resume support (EXEC-023)
            retry_count: #678 — number of in-line auto-retries used to produce
                this terminal write. None leaves the column unchanged (default
                0 from migration). 1 means the reader-race retry fired once.
            claim_token: #1081 Phase 1 (**DARK**) — when provided, the CAS WHERE
                additionally requires ``claim_token == <token>`` so ONLY the
                pull-worker holding the matching lease token can finalize the
                row. A stale/duplicate/wrong-token result finds no row to write
                (rowcount 0) and cannot clobber a terminal. None (every existing
                caller) adds no precondition — dark by default.
        """
        r = result or ExecutionResult()
        # Terminal states that a non-success write must not overwrite.
        _TERMINAL = (
            TaskExecutionStatus.SUCCESS,
            TaskExecutionStatus.FAILED,
            TaskExecutionStatus.CANCELLED,
            TaskExecutionStatus.SKIPPED,
        )

        with get_engine().begin() as conn:
            row = conn.execute(
                select(schedule_executions.c.started_at).where(
                    schedule_executions.c.id == execution_id
                )
            ).mappings().first()
            if not row:
                return False

            started_at = parse_iso_timestamp(row["started_at"])
            # #3589: the producer's terminal instant when the result carries
            # one (the #2944 watchdog claim passes the agent's `retained_at`,
            # minutes before this write), else now. Normalized in the helper:
            # naive → UTC, never in the future, never before this row's own
            # server-written `started_at` (trinity-enterprise#882 — retention
            # reads the column, so an agent-backdated value self-erases the row).
            completed_at = terminal_completed_at(r.completed_at, floor=started_at)
            # Both ends are guarded at the WRITE, not at every reader —
            # get_agent_analytics consumes duration_ms unguarded.
            #   low  (#1832): started_at and completed_at are written by
            #     different processes (backend --workers 2, and the standalone
            #     scheduler container), so clock skew can go negative.
            #   high (#2434): the pre-existing max(0, ...) guarded only the low
            #     end — max(0, 2_850_000_000) is still 2.85 bn, which the
            #     PostgreSQL INTEGER column cannot hold.
            duration_ms = duration_ms_between(started_at, completed_at)
            if duration_ms is None:
                logger.warning(
                    "[Execution] #2434 unrepresentable duration for %s: "
                    "started_at=%s is %.1f days before completion — recording "
                    "NULL. A gap that large means started_at is stale or "
                    "corrupt, not that the turn ran that long.",
                    execution_id,
                    row["started_at"],
                    (completed_at - started_at).total_seconds() / 86400,
                )

            values = {
                "status": status,
                "completed_at": to_utc_iso(completed_at),
                "duration_ms": duration_ms,
                "response": r.response,
                "error": r.error,
                "context_used": r.context_used,
                "context_max": r.context_max,
                "cost": r.cost,
                "tool_calls": r.tool_calls,
                "execution_log": r.execution_log,
                "claude_session_id": r.claude_session_id,
                "compact_metadata": r.compact_metadata,
            }
            # #678: optionally update retry_count alongside the terminal write.
            # Leaving it out of the values dict preserves the prior value when
            # the caller passes None so other update paths (cleanup, scheduler)
            # don't accidentally zero it.
            if r.retry_count is not None:
                values["retry_count"] = int(r.retry_count)
            # #2467: same conditional shape — an unconditional None here would
            # NULL the column on the documented FAILED→SUCCESS resurrect CAS
            # and on every terminal writer that doesn't derive it.
            if r.turn_integrity is not None:
                values["turn_integrity"] = r.turn_integrity
            if r.model_used is not None:
                # #5389: no model ran on a script run (#1512), so it keeps none.
                values["model_used"] = case(
                    (schedule_executions.c.script_run.is_(None), r.model_used),
                    else_=schedule_executions.c.model_used)

            if status == TaskExecutionStatus.SUCCESS:
                # Agent's own completion result wins over everything except a
                # user-issued cancel (#671). A late "I'm done!" from Claude Code
                # after the operator pulled the plug must not flip the row to
                # success — that hides incomplete deliverables and silently
                # advances the schedule's next_run_at.
                conds = [
                    schedule_executions.c.id == execution_id,
                    schedule_executions.c.status != TaskExecutionStatus.CANCELLED,
                ]
            else:
                # Non-success terminal write: block if already terminal so cleanup
                # paths cannot overwrite a real completion (RELIABILITY-005).
                conds = [
                    schedule_executions.c.id == execution_id,
                    schedule_executions.c.status.notin_(_TERMINAL),
                ]

            # #1081 Phase 1 (DARK): pull-worker lease-token gate. When a
            # claim_token is supplied the CAS ALSO requires it to match the row's
            # stamped token, so only the worker holding the current lease can
            # finalize. Folds into the SAME atomic UPDATE as the status
            # precondition — no separate read-then-write. Dark: every existing
            # caller passes None and this clause never engages.
            if claim_token is not None:
                conds.append(schedule_executions.c.claim_token == claim_token)
                if status == TaskExecutionStatus.SUCCESS:
                    # #2329: the token is never cleared at terminal, so a
                    # worker's retried result POST would win this CAS a second
                    # time and re-run the sink's non-idempotent delivery (chat
                    # messages saved twice). Only a FAILED row may still be
                    # corrected by a late SUCCESS (#1083).
                    conds.append(
                        schedule_executions.c.status.notin_((
                            TaskExecutionStatus.SUCCESS,
                            TaskExecutionStatus.SKIPPED,
                        ))
                    )

            where_clause = and_(*conds)

            result = conn.execute(
                update(schedule_executions).where(where_clause).values(**values)
            )
            return result.rowcount > 0

    def get_schedule_executions(
        self, schedule_id: str, limit: int = 50, *, source_user_id: Optional[int] = None,
        include_unattributed: bool = False, scheduled_runs_for: Optional[str] = None,
    ) -> List[ScheduleExecution]:
        """Get execution history for a schedule.

        `source_user_id` (trinity-enterprise#875): only that user's runs, before
        the LIMIT; a scheduled run carries no user and is not a share holder's —
        unless `include_unattributed`, which the router sets only when that user
        CREATED the schedule: its cron and webhook runs (no user) are theirs.
        `scheduled_runs_for` (an email) adds the scheduled runs the Workspace
        lists for that person (`query_helpers.shared_scheduled_runs`); the
        router shows those by status and times only."""
        stmt = (
            select(schedule_executions)
            .where(schedule_executions.c.schedule_id == schedule_id)
            .order_by(schedule_executions.c.started_at.desc())
            .limit(limit)
        )
        if source_user_id is not None:
            mine = schedule_executions.c.source_user_id == source_user_id
            if include_unattributed:
                mine = or_(mine, schedule_executions.c.source_user_id.is_(None))
            if scheduled_runs_for:
                mine = or_(mine, shared_scheduled_runs(schedule_executions, scheduled_runs_for))
            stmt = stmt.where(mine)
        with get_engine().connect() as conn:
            return [
                self._row_to_schedule_execution(row)
                for row in conn.execute(stmt).mappings()
            ]

    def get_latest_execution_per_schedule(self, schedule_ids: List[str]) -> Dict[str, Dict]:
        """Return the most-recent execution per schedule, in one query.

        #1265: replaces the per-schedule ``get_schedule_executions(id, limit=5)``
        fan-out on the /api/ops/schedules dashboard endpoint (one query per
        schedule -> N+1 that grows with total schedule count). Uses the shared
        ``latest_per_group`` window helper (partition by schedule_id, order by
        started_at DESC).

        Projects ONLY the columns the dashboard's ``last_execution`` block needs
        — never the large TEXT blobs (``response``, ``execution_log``,
        ``tool_calls``, ``message``) — so the single bulk query stays light even
        with hundreds of schedules. Returns ``{schedule_id: {id, status,
        started_at, completed_at, duration_ms, error}}``; ``started_at`` /
        ``completed_at`` are normalised to ISO strings (matching the prior
        ``.isoformat()`` API output). Schedules with no executions are absent.
        """
        cols = (
            schedule_executions.c.schedule_id,
            schedule_executions.c.id,
            schedule_executions.c.status,
            schedule_executions.c.started_at,
            schedule_executions.c.completed_at,
            schedule_executions.c.duration_ms,
            schedule_executions.c.error,
        )
        rows = latest_per_group(
            cols,
            schedule_executions.c.schedule_id,   # partition
            schedule_executions.c.started_at,    # order (DESC)
            schedule_executions.c.schedule_id,   # filter IN
            schedule_ids,
        )

        def _iso(v):
            ts = parse_iso_timestamp(v) if v else None
            return ts.isoformat() if ts else None

        return {
            row["schedule_id"]: {
                "id": row["id"],
                "status": row["status"],
                "started_at": _iso(row["started_at"]),
                "completed_at": _iso(row["completed_at"]),
                "duration_ms": row["duration_ms"],
                "error": row["error"],
            }
            for row in rows
        }

    def get_agent_executions(self, agent_name: str, limit: int = 50) -> List[ScheduleExecution]:
        """Get all executions for an agent across all schedules."""
        stmt = (
            select(schedule_executions)
            .where(schedule_executions.c.agent_name == agent_name)
            .order_by(schedule_executions.c.started_at.desc())
            .limit(limit)
        )
        with get_engine().connect() as conn:
            return [
                self._row_to_schedule_execution(row)
                for row in conn.execute(stmt).mappings()
            ]

    def get_agent_executions_summary(
        self,
        agent_name: str,
        limit: int = 50,
        *,
        exclude_triggers: Optional[frozenset] = None,
        scope_to_viewer: bool = False,
        viewer_email: Optional[str] = None,
        source_user_id: Optional[int] = None,
        workspace_email: Optional[str] = None,
        scheduled_runs_for: Optional[str] = None,
        started_by: Optional[Tuple[str, str]] = None,
        dispatched_with: Optional[Tuple[str, str]] = None,
    ) -> List[Dict]:
        """Get execution summaries for list view - excludes large text fields.

        The last four only widen a read `source_user_id` narrows, in the same
        WHERE: `workspace_email` adds that person's own Workspace turns,
        `started_by` / `dispatched_with` the runs `get_fan_out_executions` names
        so, and `scheduled_runs_for` (an email) the scheduled runs the Workspace
        lists for that person. A row only that last one admits holds nothing but
        `SCHEDULED_RUN_STATUS_FIELDS` and is marked `status_only`.

        `source_user_id` (trinity-enterprise#875) keeps only the executions that
        user started: a share holder's own turns. Like the other filters it is
        part of the WHERE, so it applies BEFORE the LIMIT and another person's
        busy day cannot push the caller's own rows off the list. `=` against a
        NULL `source_user_id` is never true, so scheduled, channel and legacy
        rows with no user are hidden (fail closed) — never write this as an
        IS NOT DISTINCT comparison.

        `scope_to_viewer` (#3139) keeps only what a Workspace client can account
        for — `query_helpers.viewer_scope(viewer_email)` — and, like
        `exclude_triggers`, applies BEFORE the LIMIT, so another person's busy
        day cannot push the viewer's own turns off their list.

        `exclude_triggers` (#2423 review) filters BEFORE the LIMIT, which is the
        whole point of it living here rather than in the caller. A caller that
        fetches N rows and drops some in Python is bounded by how many of the
        newest N survive, so a RUN of excluded rows starves the list — and for
        the client Workspace page the excluded trigger is `loop`, whose
        documented ceiling (`models.MAX_RUNS_LIMIT`) is 100 consecutive rows
        from ONE loop. No over-fetch multiplier outruns that: the multiplier is
        a constant a reviewer picks, the run length is a product limit.

        NULL is deliberately NOT excluded. `triggered_by` is NOT NULL in the
        schema, but SQL `NOT IN` evaluates to NULL for a NULL left side and the
        row would vanish — an unclassified row is not a hidden one, and dropping
        it silently is the failure this parameter exists to prevent.

        Returns only the columns needed for the Tasks list UI, excluding:
        - response (can be large)
        - error (can be large)
        - tool_calls (JSON array, can be large)
        - execution_log (100KB+ per execution)

        This provides 50-100x data reduction vs SELECT * for list views.
        Use get_execution() for full details on a single execution.

        PERF-001: Task List Performance Optimization
        """
        stmt = (
            select(
                schedule_executions.c.id,
                schedule_executions.c.schedule_id,
                schedule_executions.c.agent_name,
                schedule_executions.c.status,
                schedule_executions.c.started_at,
                schedule_executions.c.completed_at,
                schedule_executions.c.duration_ms,
                schedule_executions.c.message,
                schedule_executions.c.triggered_by,
                schedule_executions.c.context_used,
                schedule_executions.c.context_max,
                schedule_executions.c.cost,
                schedule_executions.c.source_user_id,
                schedule_executions.c.source_user_email,
                schedule_executions.c.source_agent_name,
                schedule_executions.c.source_mcp_key_id,
                schedule_executions.c.source_mcp_key_name,
                schedule_executions.c.claude_session_id,
                schedule_executions.c.model_used,
                schedule_executions.c.fan_out_id,
                schedule_executions.c.business_status,
                schedule_executions.c.validation_execution_id,
                schedule_executions.c.turn_integrity,
                # #4891: the head of the error only, so a list of failed runs
                # reads as reasons without hauling a long trace per row.
                func.substr(schedule_executions.c.error, 1, _ERROR_HEAD_CHARS).label("error"),
            )
            .where(schedule_executions.c.agent_name == agent_name)
            .order_by(schedule_executions.c.started_at.desc())
            .limit(limit)
        )
        if exclude_triggers:
            stmt = stmt.where(or_(
                schedule_executions.c.triggered_by.is_(None),
                schedule_executions.c.triggered_by.notin_(sorted(exclude_triggers)),
            ))
        if scope_to_viewer:
            stmt = stmt.where(viewer_scope(schedule_executions, viewer_email))
        if source_user_id is not None:
            mine = schedule_executions.c.source_user_id == source_user_id
            if workspace_email:
                mine = or_(mine, persons_workspace_turn(schedule_executions, workspace_email))
            mine = _or_started_by(mine, started_by, dispatched_with)
            if scheduled_runs_for:
                stmt = stmt.add_columns(case((mine, 0), else_=1).label("status_only"))
                mine = or_(mine, shared_scheduled_runs(schedule_executions, scheduled_runs_for))
            stmt = stmt.where(mine)
        with get_engine().connect() as conn:
            rows = []
            for row in conn.execute(stmt).mappings():
                d = dict(row)
                if d.pop("status_only", 0):
                    d = {**{field: d[field] for field in SCHEDULED_RUN_STATUS_FIELDS},
                         "message": "", "status_only": True}
                # #1474: normalize naive scheduler-written timestamps to UTC 'Z'
                # so the ExecutionSummary response never serializes naive (the
                # reported TasksPanel relative-time shift).
                d["started_at"] = _norm_ts(d.get("started_at"))
                d["completed_at"] = _norm_ts(d.get("completed_at"))
                d["error"] = _short_error(d.get("error"))
                rows.append(d)
            return rows

    # ------------------------------------------------------------------
    # Fan-out batch (#2524, #2670)
    # ------------------------------------------------------------------

    # A fan-out subtask is finished when its row leaves these. Mirrors
    # `sync_waiter.TERMINAL_TASK_STATUSES` — `queued` (created, not yet
    # dispatched, or waiting for a pull worker) and `pending_retry` are
    # explicitly NOT terminal, which is the whole point: the batch must keep
    # waiting through them.
    _FAN_OUT_OPEN_STATUSES = (
        TaskExecutionStatus.QUEUED,
        TaskExecutionStatus.RUNNING,
        TaskExecutionStatus.PENDING_RETRY,
    )

    def get_fan_out_executions(
        self, agent_name: str, fan_out_id: str, limit: int = 200,
        *, source_user_id: Optional[int] = None,
        started_by: Optional[Tuple[str, str]] = None,
        dispatched_with: Optional[Tuple[str, str]] = None,
    ) -> List[dict]:
        """Every execution row of one fan-out batch, oldest first (#2670).

        The batch's rows are the ONLY durable record of a fan-out, which makes
        this the read surface a gateway-timeout receipt can be resolved
        against (#2670) and the source `FanOutService` rebuilds the sync
        aggregate from (#2524) — and, unlike the idempotency snapshot, it
        answers WHILE THE BATCH IS STILL RUNNING.

        Scoped by `agent_name` as well as `fan_out_id`: the id is server-minted
        and unguessable, but the route that exposes this is agent-gated, so the
        query must not be able to return another agent's rows even if an id were
        somehow reused.

        Ordered by `started_at` ASC. That is creation order for a batch at
        rest, but not a contract: a row that is re-queued or claimed by a pull
        worker has `started_at` re-stamped. Callers match subtasks by
        `fan_out_task_id` / `id`. `limit` is a belt (MAX_TASKS bounds a batch
        at creation).
        """
        stmt = (
            select(
                schedule_executions.c.id,
                schedule_executions.c.fan_out_task_id,
                schedule_executions.c.status,
                schedule_executions.c.started_at,
                schedule_executions.c.completed_at,
                schedule_executions.c.duration_ms,
                schedule_executions.c.message,
                schedule_executions.c.response,
                schedule_executions.c.error,
                schedule_executions.c.cost,
                schedule_executions.c.context_used,
                schedule_executions.c.model_used,
            )
            .where(schedule_executions.c.agent_name == agent_name)
            .where(schedule_executions.c.fan_out_id == fan_out_id)
            .order_by(schedule_executions.c.started_at.asc())
            .limit(limit)
        )
        # trinity-enterprise#875: a share holder reads back only the rows they
        # dispatched (in the WHERE; the platform's own callers pass nothing).
        if source_user_id is not None:
            stmt = stmt.where(_or_started_by(
                schedule_executions.c.source_user_id == source_user_id, started_by, dispatched_with))
        with get_engine().connect() as conn:
            rows = []
            for row in conn.execute(stmt).mappings():
                d = dict(row)
                # #1474: the scheduler is not the writer here, but normalise
                # anyway so this surface can never serialize a naive timestamp.
                d["started_at"] = _norm_ts(d.get("started_at"))
                d["completed_at"] = _norm_ts(d.get("completed_at"))
                rows.append(d)
            return rows

    def count_fan_out_open(self, fan_out_id: str) -> int:
        """How many of a batch's rows have not reached a terminal (#2524).

        Runs on every fan-out terminal, so it is a COUNT against the
        `(fan_out_id, status)` index rather than a fetch of the whole batch.
        """
        stmt = (
            select(func.count())
            .select_from(schedule_executions)
            .where(
                and_(
                    schedule_executions.c.fan_out_id == fan_out_id,
                    schedule_executions.c.status.in_(self._FAN_OUT_OPEN_STATUSES),
                )
            )
        )
        with get_engine().connect() as conn:
            return int(conn.execute(stmt).scalar() or 0)

    @request_memo.memoized_method
    def get_execution(self, execution_id: str) -> Optional[ScheduleExecution]:
        """Get a specific execution by ID."""
        stmt = select(schedule_executions).where(
            schedule_executions.c.id == execution_id
        )
        with get_engine().connect() as conn:
            row = conn.execute(stmt).mappings().first()
        return self._row_to_schedule_execution(row) if row else None

    def get_executions_by_ids(self, execution_ids) -> Dict[str, Optional[ScheduleExecution]]:
        """`{id: execution or None}` in ONE query (#4672) — the batch form of
        `get_execution`. Inside a `request_memo.scope()` it also answers the
        per-id read for the rest of the scope."""
        ids = [i for i in dict.fromkeys(str(i) for i in (execution_ids or []) if i)]
        found: Dict[str, ScheduleExecution] = {}
        if ids:
            stmt = select(schedule_executions).where(schedule_executions.c.id.in_(ids))
            with get_engine().connect() as conn:
                for row in conn.execute(stmt).mappings():
                    found[str(row["id"])] = self._row_to_schedule_execution(row)
        out = {i: found.get(i) for i in ids}
        for execution_id, execution in out.items():
            self.get_execution.prime(execution_id, value=execution)
        return out

    def get_turn_attribution(self, execution_id: str) -> Optional[Dict]:
        """One execution's rating columns (`turn_tier_service.LEDGER_COLUMNS`)
        and its `status`, or None — the turn a continuation follows
        (trinity-enterprise#1225), without the row's response and log."""
        c = schedule_executions.c
        stmt = select(
            c.id, c.agent_name, c.source_user_id, c.schedule_id, c.triggered_by,
            c.source_channel, c.source_user_email, c.source_agent_name,
            c.continues_execution_id, c.source_mcp_key_id, c.source_matched_user_id, c.status,
        ).where(c.id == execution_id)
        with get_engine().connect() as conn:
            row = conn.execute(stmt).mappings().first()
        return dict(row) if row else None

    def get_execution_gate_state(self, execution_id: str) -> Optional[tuple]:
        """`(agent_name, status)` of one execution, or None — the two columns
        the skill-gate hook's check needs (trinity-enterprise#752), without
        the row's response and log."""
        stmt = select(schedule_executions.c.agent_name, schedule_executions.c.status).where(
            schedule_executions.c.id == execution_id
        )
        with get_engine().connect() as conn:
            row = conn.execute(stmt).first()
        return (row.agent_name, row.status) if row else None

    def get_execution_requester(self, execution_id: str) -> Optional[ExecutionRequester]:
        """Who a run is for, as the platform wrote it, for the skill-gate
        hook's peer check (abilityai/trinity-enterprise#925). Five columns,
        never the row's response or log."""
        c = schedule_executions.c
        stmt = select(c.agent_name, c.status, c.source_agent_name, c.source_mcp_key_id,
                      c.triggered_by).where(c.id == execution_id)
        with get_engine().connect() as conn:
            row = conn.execute(stmt).first()
        if not row:
            return None
        return ExecutionRequester(row.agent_name, row.status, row.source_agent_name,
                                  row.source_mcp_key_id, row.triggered_by)

    def get_execution_failure_stamp(self, execution_id: str) -> Optional[tuple]:
        """`(status, error, completed_at)` of one execution, or None (#3245).

        The replay-liveness check reads this only after the gate-state read
        said ``failed``, to tell a slot-reaper ``lease_expired`` FAILED (which
        may still report success) from an ordinary one, and when it was
        written. Three columns — never the row's response or log."""
        stmt = select(
            schedule_executions.c.status,
            schedule_executions.c.error,
            schedule_executions.c.completed_at,
        ).where(schedule_executions.c.id == execution_id)
        with get_engine().connect() as conn:
            row = conn.execute(stmt).first()
        return (row.status, row.error, row.completed_at) if row else None

    def backfill_failed_execution_evidence(
        self,
        execution_id: str,
        *,
        execution_log: Optional[str] = None,
        tool_calls: Optional[str] = None,
        claude_session_id: Optional[str] = None,
        cost: Optional[float] = None,
        context_used: Optional[int] = None,
        context_max: Optional[int] = None,
    ) -> bool:
        """Fill the EMPTY evidence columns of a FAILED row (#2887). True iff a
        row was written.

        Not a terminal write: the status, the error and the timestamps are never
        touched, and it applies only while the row is still ``failed`` and has no
        transcript. Each column is written only where it is NULL, so a value a
        terminal writer recorded is never replaced. For the backend's own
        timeout, which has to write its terminal before the agent has finished
        tearing the turn down and can hand its transcript over."""
        c = schedule_executions.c
        given = {
            c.execution_log: execution_log,
            c.tool_calls: tool_calls,
            c.claude_session_id: claude_session_id,
            c.cost: cost,
            c.context_used: context_used,
            c.context_max: context_max,
        }
        values = {
            col.name: func.coalesce(col, value)
            for col, value in given.items()
            if value is not None
        }
        if not values:
            return False
        stmt = update(schedule_executions).where(and_(
            c.id == execution_id,
            c.status == "failed",
            c.execution_log.is_(None),
        )).values(**values)
        with get_engine().begin() as conn:
            return (conn.execute(stmt).rowcount or 0) > 0

    # ent#525 — the in-flight rows a Workspace chat is waiting on.
    _CHAT_INFLIGHT_STATUSES = ("running", "queued")

    def get_running_for_chat(self, chat_id: str) -> List[Dict]:
        """Every RUNNING / QUEUED execution bound to one chat, newest first.

        The Work tab's agent filter cannot find a delegated child: the child's
        ``agent_name`` is the DELEGATE, not the participant (A asks B → the row
        says B). What the child does carry is the chat it was started from —
        ``source_channel_chat_id`` is copied from the parent at creation
        (ent#265 D0, #2386) — so the card under a message finds its steps by
        the chat, not by the agent.

        Only in-flight statuses, by design: the selector has no index of its
        own, and ``idx_executions_status`` makes ``status IN (running, queued)``
        the driving predicate — a handful of rows on any install — so this
        needs no migration. History stays on the agent-keyed read.

        Summary columns only (never ``response`` / ``execution_log``).
        """
        if not chat_id:
            return []
        stmt = (
            select(
                schedule_executions.c.id,
                schedule_executions.c.agent_name,
                schedule_executions.c.status,
                schedule_executions.c.started_at,
                schedule_executions.c.completed_at,
                schedule_executions.c.duration_ms,
                schedule_executions.c.message,
                schedule_executions.c.triggered_by,
                schedule_executions.c.source_user_email,
                schedule_executions.c.source_agent_name,
                schedule_executions.c.source_channel,
                schedule_executions.c.source_channel_chat_id,
                schedule_executions.c.loop_id,
            )
            .where(and_(
                schedule_executions.c.status.in_(self._CHAT_INFLIGHT_STATUSES),
                schedule_executions.c.source_channel_chat_id == chat_id,
            ))
            .order_by(schedule_executions.c.started_at.desc())
            .limit(50)
        )
        with get_engine().connect() as conn:
            rows = []
            for row in conn.execute(stmt).mappings():
                d = dict(row)
                d["started_at"] = _norm_ts(d.get("started_at"))
                d["completed_at"] = _norm_ts(d.get("completed_at"))
                rows.append(d)
            return rows


    def get_running_in_conversation(
        self, agent_name: str, source_channel: str, chat_id: str,
    ) -> List[ScheduleExecution]:
        """THIS agent's RUNNING executions in one conversation (ent#549).

        Behind `services/turn_audience.resolve_turn_audience`: an agent that
        cites a finished execution of its own has proved which CONVERSATION a
        side effect came from, never which person — the person is whoever the
        turn running in that conversation now belongs to. Exactly one row is an
        answer; none or several is "could not tell".

        All three predicates are required, and an empty one returns nothing
        rather than widening: `agent_name` is the authenticated caller (a chat
        id alone would let one agent read another's turn — the #2433 rule that
        a local lookup must bind every identifier the remote authority used
        to), and the channel keeps a Telegram chat id from colliding with a
        room id.

        RUNNING only, unlike `get_running_for_chat`: a QUEUED row has no process
        that could be making a tool call. `idx_executions_status` drives it, as
        it does there — a handful of rows on any install.
        """
        if not (agent_name and source_channel and chat_id):
            return []
        stmt = (
            select(schedule_executions)
            .where(and_(
                schedule_executions.c.status == TaskExecutionStatus.RUNNING,
                schedule_executions.c.agent_name == agent_name,
                schedule_executions.c.source_channel == source_channel,
                schedule_executions.c.source_channel_chat_id == chat_id,
            ))
            .order_by(schedule_executions.c.started_at.desc())
        )
        with get_engine().connect() as conn:
            rows = conn.execute(stmt).mappings().all()
        return [self._row_to_schedule_execution(r) for r in rows]

    def set_execution_subscription(
        self, execution_id: str, subscription_id: Optional[str]
    ) -> bool:
        """Re-point an execution's SUB-004 usage attribution (#3470).

        `subscription_id` is snapshotted at INSERT as the agent's assignment.
        When a SUB-003 walk completes the turn on ANOTHER subscription (a
        trial that then served), the spend belongs to that one; writing it
        here keeps the per-subscription usage windows honest. Unconditional
        on status — it is called by the dispatcher that owns the turn, before
        the terminal write. Returns whether a row was updated.
        """
        with get_engine().begin() as conn:
            result = conn.execute(
                update(schedule_executions)
                .where(schedule_executions.c.id == execution_id)
                .values(subscription_id=subscription_id)
            )
            return result.rowcount > 0

    def set_execution_chat_session(self, execution_id: str, chat_session_id: str) -> bool:
        """Name the /chat thread this turn answers (#3380).

        Written once by `prepare_chat_execution`, right after the session is
        resolved. The #2944 watchdog reads it back to write a claimed result's
        reply into that thread. Returns whether a row was updated.
        """
        with get_engine().begin() as conn:
            result = conn.execute(
                update(schedule_executions)
                .where(schedule_executions.c.id == execution_id)
                .values(chat_session_id=chat_session_id)
            )
            return result.rowcount > 0

    def set_execution_script_run(self, execution_id: str, script_run: Dict, *,
                                 claim_terminal: bool = False,
                                 unclaimed_only: bool = False) -> bool:
        """Write the record of a script playbook run (#1512).

        `script_run` is the whole record (a non-empty dict), stored as JSON; a
        second write replaces the first (the runner writes the start record,
        then the full record before the terminal write). NULL is the model-run
        mark, so this setter never writes it. Returns whether a row was updated.

        The same UPDATE clears ``model_used``: every door stamps a model before
        the script step knows the call is a script (the scheduler and loops at
        creation, `execute_task` on resolve), and no model ran.

        ``claim_terminal=True`` is the one-terminal claim (ruling 2026-12-08):
        the record carries ``terminal`` and is written only while the row is
        non-terminal AND no earlier record claimed a terminal. One atomic
        UPDATE, so of a cancel and a natural exit arriving together exactly
        one gets ``True``; the other writes nothing and must not settle.

        ``unclaimed_only=True`` writes under the same two conditions without
        naming a terminal: the runner's start record never overwrites a record
        a cancel already claimed (review H1).
        """
        if not isinstance(script_run, dict) or not script_run:
            raise ValueError("script_run must be a non-empty object")
        conds = [schedule_executions.c.id == execution_id]
        if claim_terminal and not script_run.get("terminal"):
            raise ValueError("a terminal claim names its terminal")
        if claim_terminal or unclaimed_only:
            conds += [
                schedule_executions.c.status.notin_((
                    TaskExecutionStatus.SUCCESS, TaskExecutionStatus.FAILED,
                    TaskExecutionStatus.CANCELLED, TaskExecutionStatus.SKIPPED)),
                or_(schedule_executions.c.script_run.is_(None),
                    schedule_executions.c.script_run.notlike('%"terminal":%')),
            ]
        with get_engine().begin() as conn:
            result = conn.execute(
                update(schedule_executions)
                .where(and_(*conds))
                .values(script_run=json.dumps(script_run, sort_keys=True), model_used=None)
            )
            return result.rowcount > 0

    def get_execution_script_run(self, execution_id: str) -> Optional[Dict]:
        """The script-run record of a row, or None for a model run / no row (#1512).

        A stored value that does not parse as an object reads as
        `{"unreadable": True}`: still a script run, never a model run.
        """
        with get_engine().connect() as conn:
            raw = conn.execute(
                select(schedule_executions.c.script_run)
                .where(schedule_executions.c.id == execution_id)
            ).scalar()
        if raw is None:
            return None
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return {"unreadable": True}
        return value if isinstance(value, dict) else {"unreadable": True}

    def get_execution_chat_session_id(self, execution_id: str) -> Optional[str]:
        """The /chat thread a turn answers, or None for any other turn (#3380)."""
        with get_engine().connect() as conn:
            return conn.execute(
                select(schedule_executions.c.chat_session_id)
                .where(schedule_executions.c.id == execution_id)
            ).scalar()

    def stamp_model_used_if_null(self, execution_id: str, model: Optional[str]) -> bool:
        """Record the resolved model on a row created elsewhere (ent#1202).

        ``model_used`` is written at INSERT, and the standalone scheduler
        pre-creates reminder, schedule and loop rows before it dispatches with
        ``execution_id`` — so ``execute_task``'s own stamp (inside
        ``if not execution_id:``) never runs for them and a turn that named no
        model left the row NULL while it ran on the resolved one.

        Guarded on ``model_used IS NULL``: it only ever FILLS a blank. A row
        stamped at creation with an explicit model is never rewritten, and a
        script playbook run (#1512) stays blank: no model ran. Returns whether
        the stamp landed.
        """
        if not execution_id or not model:
            return False
        stmt = (
            update(schedule_executions)
            .where(and_(
                schedule_executions.c.id == execution_id,
                schedule_executions.c.model_used.is_(None),
                schedule_executions.c.script_run.is_(None),
            ))
            .values(model_used=model)
        )
        with get_engine().begin() as conn:
            return conn.execute(stmt).rowcount > 0

    def set_run_model(self, execution_id: str, model: str) -> bool:
        """Replace the saved model on a row with the one its turn is sent with
        (#5389). For a turn that does not run on the model it was created with;
        :meth:`stamp_model_used_if_null` is the writer that only fills a blank.
        A script run keeps none (#1512). Returns whether a row was updated."""
        stmt = (
            update(schedule_executions)
            .where(and_(
                schedule_executions.c.id == execution_id,
                schedule_executions.c.script_run.is_(None),
            ))
            .values(model_used=model)
        )
        with get_engine().begin() as conn:
            return conn.execute(stmt).rowcount > 0

    def get_opencode_run_gaps(self, execution_ids) -> Dict[str, OpenCodeRunGap]:
        """`{id: OpenCodeRunGap}` for the given runs that are an OpenCode
        agent's and lack a figure (#5389); a run with neither gap is absent."""
        ids = list(dict.fromkeys(execution_ids or ()))
        if not ids:
            return {}
        c = schedule_executions.c
        unreported = case((text(cost_unreported_sql(in_flight=True)), 1), else_=0)
        impossible = case((c.context_used > c.context_max, 1), else_=0)
        stmt = select(c.id, unreported.label("unreported"), impossible.label("impossible")).where(
            c.id.in_(ids), text(on_opencode_sql()))
        with get_engine().connect() as conn:
            return {
                row.id: OpenCodeRunGap(bool(row.unreported), bool(row.impossible))
                for row in conn.execute(stmt) if row.unreported or row.impossible
            }

    def stamp_execution_channel_context(
        self,
        execution_id: str,
        *,
        source_channel: str,
        source_channel_chat_id: str,
        source_channel_client: Optional[str] = None,
        source_channel_thread: Optional[str] = None,
        source_channel_agent: Optional[str] = None,
    ) -> bool:
        """Attach a delivery destination to an execution row created elsewhere.

        ent#498. Every other writer of these columns sets them at INSERT, which
        is why no updater existed. A cron fire cannot: the standalone scheduler
        creates the row itself and always sends `execution_id`, so
        `execute_task`'s channel-persisting branch (`if not execution_id:`)
        never runs and the kwargs would be silently inert (#2426). The address
        rides the dispatch payload and the backend stamps the row here, BEFORE
        the turn starts, so the terminal appliers find a destination already on
        the row without any of them changing.

        Guarded on `source_channel IS NULL` — this only ever ADDS a destination
        to a row that has none. A row that already carries one belongs to an
        inbound channel turn whose reply the adapter is waiting to send, and
        repointing it would deliver that answer to the wrong place. Returns
        whether the stamp landed, so a caller can refuse rather than assume.
        """
        stmt = (
            update(schedule_executions)
            .where(and_(
                schedule_executions.c.id == execution_id,
                schedule_executions.c.source_channel.is_(None),
            ))
            .values(
                source_channel=source_channel,
                source_channel_chat_id=source_channel_chat_id,
                source_channel_client=source_channel_client,
                source_channel_thread=source_channel_thread,
                source_channel_agent=source_channel_agent,
            )
        )
        with get_engine().begin() as conn:
            return conn.execute(stmt).rowcount > 0
