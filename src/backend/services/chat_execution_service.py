"""
Chat execution lifecycle for the ``/chat`` (and ``/task`` post-processing)
endpoints (#1483, Invariant #1).

Owns the business logic the router used to carry inline: the ``/chat`` execution
setup (``prepare_chat_execution``), the sync-**chat** execute+finalize applier
(``run_chat_turn`` — decomposed per plan §3a), the agent-to-agent collaboration
broadcast, and (added by the /task move) the async ``/task`` post-processing +
dispatch orchestration.

**Scope boundary (RD1, declared TRANSITIONAL — RD15):** ``run_chat_turn`` is the
ONE divergent terminal-writing applier this service owns; it exists because
sync-chat does its own ``chat_sessions`` persistence + collaboration-activity
completion + ``mode="chat"`` prompt that ``task_execution_service.execute_task``
does not. This service is **never** a ``/task`` terminal applier or a parallel
task coordinator — ``/task`` keeps delegating to
``task_execution_service.execute_task`` / ``apply_result`` (the single applier the
pull migration converges on, architecture.md). Converging ``run_chat_turn`` onto
``execute_task`` is a behavior change tracked as a follow-up.

**HTTP-free** (Invariant #1): failure paths raise ``ChatDispatchError`` carrying
the exact (status_code, detail, headers) the thin router maps 1:1. The lone
``fastapi`` touch is ``except HTTPException: raise`` in ``_apply_sub003_autoswitch``
— a defensive *re-raise* of an exception ``subscription_auto_switch`` itself
raises (propagate-unchanged), never HTTP construction.
"""

import asyncio
import httpx
import json
import logging
import re
import uuid
from collections import namedtuple
from datetime import datetime
from typing import Optional

from fastapi import HTTPException  # only for the defensive SUB-003 re-raise

from models import (
    User,
    ChatMessageRequest,
    ParallelTaskRequest,
    ActivityType,
    ActivityState,
    TaskExecutionStatus,
    activity_state_for_terminal,
)
from database import db
from services import turn_tier_service  # ent#926: a dispatched turn is no higher than its parent
from services import execution_attribution  # ent#1105: an edition may attribute executions to a project
from services.activity_service import activity_service
from services.agent_auth import agent_httpx_client
from services.docker_service import get_agent_container
from services import agent_call_limiter
from services.agent_call_limiter import BackendAgentCallBudgetExhausted
from services.model_context import DEFAULT_CONTEXT_WINDOW
from services.execution_envelope import TaskExecutionErrorCode, failure_words
from services import wake_policy  # ent#1102: the receipt reports the caller's wake policy
from services.task_execution_service import (
    _compute_context_used,
    _SWITCH_RETRY_DELAY_S,
    _SWITCH_RETRY_MIN_REMAINING_S,
    agent_post_with_retry,
    get_task_execution_service,
    dispatch_breaker_active,
)
from services.execution_classification import (
    _extract_agent_error as _extract_switch_error,
    classify_switch_failure,
    is_model_source_refusal_response,
    is_turn_check_unavailable_response,
    is_turn_refusal,
)
from services import model_source_provider  # ent#1597
from services.failure_classifier import (
    is_model_source_refusal as failure_classifier_is_model_source_refusal,
)
from services.capacity_manager import (
    CapacityFull,
    CircuitOpen,
    EphemeralBudgetExhausted,
    PersistentTaskPayload,
    get_capacity_manager,
)
from services.upload_service import (
    process_file_uploads,
    decode_web_file,
    WEB_MAX_FILES,
    WEB_MAX_FILE_SIZE,
    WEB_MAX_IMAGE_SIZE,
    WEB_MAX_TOTAL_IMAGE_SIZE,
)
from services.sync_waiter import signal_sync_waiter, wait_for_sync_terminal
from services import event_dispatch_service
from services.event_dispatch_service import (
    RESERVED_EVENT_TRIGGER,
    RESERVED_EVENT_TRIGGER_HEADER_VALUE,
    verify_internal_dispatch_secret,
)
from services import connector_service, idempotency_service
from services import channel_completion_report
from services import caller_wake_service  # #4733: a /chat slot release drains a parked wake; #4538: call terms
from services import dispatch_admission_service
from services import chat_persistence_service
from services import chat_conversation  # ent#1837: whose conversation a chat turn continues
from services import chat_isolation  # ent#1849: can this agent run a turn outside its own conversation
from services import skill_gate_service
from services import script_playbook_service  # #1512
from services.skill_gate_errors import SkillApprovalRequired
from services import session_turn_service
from services.runtime_secret_scrub import get_staged_values, scrub_obj, scrub_text
from services.platform_prompt_service import (
    ExecutionContext,
    compose_system_prompt,
    get_platform_system_prompt,
    is_execution_context_enabled,
)
from services.chat_signals import (
    ChatExecutionContext,
    ChatDispatchError,
    chat_trigger,
)
from utils.credential_sanitizer import (
    sanitize_dict,
    sanitize_execution_log,
    sanitize_response,
)
from utils.helpers import utc_now_iso
from utils.log_masking import masked_text
from utils.person_label import recorded_email
from db.write_params import ChatMessageFields, ExecutionResult, TaskExecutionFields

logger = logging.getLogger(__name__)

# WebSocket manager (injected from main.py). Feeds broadcast_collaboration_event
# (per-service setter — the established activity_service/report_service pattern).
_websocket_manager = None


def set_websocket_manager(manager):
    """Set the WebSocket manager for collaboration broadcasts."""
    global _websocket_manager
    _websocket_manager = manager


async def broadcast_collaboration_event(
    source_agent: str, target_agent: str, action: str = "chat"
):
    """Broadcast agent collaboration event to all WebSocket clients."""
    if _websocket_manager:
        event = {
            "type": "agent_collaboration",
            "source_agent": source_agent,
            "target_agent": target_agent,
            "action": action,
            "timestamp": utc_now_iso(),
        }
        await _websocket_manager.broadcast(json.dumps(event))
    else:
        print("[Warning] WebSocket manager not set, skipping collaboration broadcast")


async def release_admission(name: str, *, execution_id: str, capacity, idem) -> None:
    """Undo an admission whose turn never reached ``run_chat_turn`` (#3998).

    ``admit_chat_request`` acquires the capacity slot (keyed on the admission's
    execution id) and claims the Idempotency-Key; only ``run_chat_turn``'s
    ``finally`` releases them. When the execution setup between the two raises
    (the row insert, an activity, the session), neither was released: the slot
    stayed held until the cleanup sweep or its TTL, and a retry with the same
    key answered 409 until the claim expired. ``capacity`` is None for a pull
    pilot's admission, which holds no slot. Never raises.
    """
    if capacity is not None:
        try:
            await capacity.release(name, execution_id)
        except Exception:  # noqa: BLE001 — the caller re-raises the real error
            logger.exception("[Chat] releasing the slot of %s after a failed setup raised",
                             execution_id)
        else:
            caller_wake_service.drain_after_slot_release(name)   # #4733, as above
    idempotency_service.fail(idem)


async def prepare_chat_execution(
    *,
    name: str,
    request: ChatMessageRequest,
    current_user: User,
    x_source_agent: Optional[str],
    x_via_mcp: Optional[str],
    idem: object,
    chat_execution_id: str,
    capacity_result: object,
    queue_result: str,
    chain_depth: Optional[int] = None,
    gate: Optional[object] = None,
) -> ChatExecutionContext:
    """Execution setup for chat_with_agent (#1026 slice 2).

    Creates the task-execution record (#96), looks up the agent subscription
    (SUB-004), broadcasts the agent-to-agent collaboration event + activity,
    gets/creates the chat session, tracks the chat-start activity, and logs the
    inbound user message. Returns a ChatExecutionContext carrying the ids/records
    the downstream execute+finalize body consumes.

    `gate` is the admission's skill-gate decision (trinity-enterprise#752): a
    self-approval is recorded here, on the row the agent receives, and the turn
    is marked to run in its own session.
    """
    is_queued = capacity_result.state == "queued_in_memory"

    # Backwards-compat names: existing code below references `execution.id`.
    # Map the new chat_execution_id onto the old shape so the rest of the
    # function stays diff-minimal.
    class _ExecutionLite:
        def __init__(self, eid: str):
            self.id = eid

    execution = _ExecutionLite(chat_execution_id)

    # Create execution record for ALL chat calls (user, MCP, and agent-to-agent)
    # This ensures every execution appears in the Tasks tab for unified tracking (#96)
    task_execution_id = None
    # #5227: a connector key's turn names nobody and is always `mcp`.
    connector_key = turn_tier_service.is_connector_key(current_user)
    triggered_by = chat_trigger(x_source_agent, x_via_mcp, connector_key=connector_key)
    # An agent's key outside its owner's own turn: like a connector key's, the
    # turn is fresh and its words are kept apart from the owner's chat. Asked
    # once, before the row, so the two never disagree.
    from dependencies import conversation_user_id
    apart = connector_key or await asyncio.to_thread(conversation_user_id, current_user) != current_user.id
    # Look up subscription for this agent (best-effort, for usage tracking SUB-004)
    # We fetch this early so it can be passed to the execution record too
    try:
        _exec_subscription_id = db.get_agent_subscription_id(name)
    except Exception:
        _exec_subscription_id = None

    task_execution = db.create_task_execution(
        agent_name=name,
        message=request.message,
        triggered_by=triggered_by,
        fields=TaskExecutionFields(
            source_user_id=turn_tier_service.turn_origin_user_id(db, current_user),
            source_user_email=turn_tier_service.turn_origin_email(db, current_user, recorded_email(current_user)),
            source_agent_name=x_source_agent,
            source_mcp_key_id=getattr(current_user, "mcp_key_id", None),
            source_mcp_key_name=getattr(current_user, "mcp_key_name", None),
            subscription_id=_exec_subscription_id,
            # #2806: from admission — None for a non-agent principal (a root).
            chain_depth=chain_depth,
            run_context=dispatch_admission_service.run_context_of(current_user),
            # ent#1225: the caller's running turn, which this run's wake continues.
            continues_execution_id=turn_tier_service.turn_origin_execution_id(db, current_user),
        ),
        # #3989: the row takes the admission id, which is also the capacity
        # slot member, so canary S-01 and the slot views resolve to this row.
        execution_id=chat_execution_id,
    )
    task_execution_id = task_execution.id if task_execution else None
    # ent#1105: an edition may attribute this execution to a project (inert in OSS).
    execution_attribution.record_row(
        task_execution, principal=current_user,
        requested_project_id=getattr(request, "project_id", None))
    idempotency_service.attach_execution(idem, task_execution_id)
    logger.info(
        f"[Chat] Created task execution {task_execution_id} for {triggered_by} call on agent '{name}'"
    )

    # trinity-enterprise#752: the self-approval is recorded on THIS row — the
    # id `build_chat_payload` sends. Such a turn also runs in its own session.
    # trinity-enterprise#1837: whose conversation the turn continues is decided
    # here, from the row just written: the agent's own only for a turn that
    # serves the owner or nobody at owner tier, the caller's own for another
    # person's direct turn, a fresh one for every other turn.
    conversation = await asyncio.to_thread(
        chat_conversation.conversation_for,
        name, task_execution_id, current_user, source_agent=x_source_agent,
        self_approved=bool(gate is not None and not gate.ungated and gate.self_approved_by))
    # #5227: a turn through a connector key is always fresh. Its holder is a
    # visitor: resuming a conversation would hand them somebody else's.
    # `is_connector_key` also answers for the key's scope alone.
    if apart:
        conversation = chat_conversation.FRESH
    isolated_session = conversation != chat_conversation.OWN
    if gate is not None:
        await skill_gate_service.record_self_approval(
            name, gate, execution_id=task_execution_id, current_user=current_user,
            endpoint=f"/api/agents/{name}/chat", request_text=request.message,
            triggered_by=triggered_by)

    # Broadcast collaboration event if this is agent-to-agent communication
    collaboration_activity_id = None
    if x_source_agent:
        await broadcast_collaboration_event(
            source_agent=x_source_agent, target_agent=name, action="chat"
        )

        # Track agent collaboration activity
        collaboration_activity_id = await activity_service.track_activity(
            agent_name=x_source_agent,  # Activity belongs to source agent
            activity_type=ActivityType.AGENT_COLLABORATION,
            user_id=current_user.id,
            triggered_by="agent",
            related_execution_id=task_execution_id,  # Database execution ID for structured queries
            details={
                "source_agent": x_source_agent,
                "target_agent": name,
                "action": "chat",
                "message_preview": request.message[:100],
                "execution_id": task_execution_id,  # Also in details for WebSocket events
                "queue_status": queue_result,
            },
        )

    # Get or create chat session for this user+agent
    # #5227: a connector key's turn is kept in a session of its own, which no
    # person's chat reads back: its holder is a visitor, and the minting user's
    # next turns must not be built from a visitor's words.
    # Reuse _exec_subscription_id already fetched above (SUB-004)
    _chat_subscription_id = _exec_subscription_id
    session = db.get_or_create_chat_session(
        agent_name=name,
        user_id=current_user.id,
        user_email=current_user.email or current_user.username,
        subscription_id=_chat_subscription_id,
        **({"connector_record": True} if apart else {}),
    )
    # #3380: name the thread on the row, so a watchdog-claimed result (#2944)
    # can still write its reply there. Fail-open: a missing link only means a
    # recovered turn's reply stays on the row, as before.
    if task_execution_id:
        try:
            db.set_execution_chat_session(task_execution_id, session.id)
        except Exception as e:  # noqa: BLE001
            logger.warning(
                f"[Chat] Could not link execution {task_execution_id} to its chat session: {e}"
            )

    # Track chat start activity
    # triggered_by: "agent" for agent-to-agent, "mcp" for user MCP calls and for
    # every connector key's turn, as on its row (#5227), "user" for UI chat
    activity_triggered_by = (
        "agent" if x_source_agent else ("mcp" if x_via_mcp or connector_key else "user")
    )
    chat_activity_id = await activity_service.track_activity(
        agent_name=name,
        activity_type=ActivityType.CHAT_START,
        user_id=current_user.id,
        triggered_by=activity_triggered_by,
        parent_activity_id=collaboration_activity_id,  # Link to collaboration if agent-initiated
        related_execution_id=task_execution_id,  # Database execution ID for structured queries
        details={
            "message_preview": request.message[:100],
            "source_agent": x_source_agent,
            "execution_id": task_execution_id,  # Also in details for WebSocket events
            "queue_status": queue_result,
        },
    )

    # Log user message to database
    db.add_chat_message(
        session_id=session.id,
        agent_name=name,
        user_id=current_user.id,
        user_email=current_user.email or current_user.username,
        role="user",
        content=request.message,
    )

    return ChatExecutionContext(
        execution=execution,
        task_execution_id=task_execution_id,
        triggered_by=triggered_by,
        subscription_id=_chat_subscription_id,
        collaboration_activity_id=collaboration_activity_id,
        chat_activity_id=chat_activity_id,
        session=session,
        is_queued=is_queued,
        isolated_session=isolated_session,
        person_conversation=conversation == chat_conversation.PERSON,
    )


def build_chat_payload(
    *,
    name: str,
    request: ChatMessageRequest,
    triggered_by: str,
    current_user: User,
    x_source_agent: Optional[str],
    task_execution_id: object,
    isolated_session: bool = False,
    resume_session_id: Optional[str] = None,
) -> dict:
    """Build the agent-server /api/chat payload: message + model + the
    runtime-aware platform/execution-context system prompt (MEM-001, #1187), and
    mark the execution dispatched (#686) so the no-session sweep doesn't falsely
    fail a long turn. `isolated_session` (trinity-enterprise#752, #1837) asks
    the agent to run the turn outside its own conversation and not keep it;
    `resume_session_id` names the conversation such a turn continues (a
    person's own), and is sent only with `isolated_session`. An agent image
    from before #1837 ignores the id, so the turn is fresh there."""
    payload = {"message": request.message, "stream": False}
    # Resolve the agent runtime (best-effort, never raises) so the MCP-tool
    # naming in the platform prompt matches the harness (#1187 F-MCP). Lazy +
    # guarded so a re-import under a stubbed services.docker_service can't break
    # dispatch; Claude default on any failure.
    try:
        from services.docker_service import get_agent_runtime

        agent_runtime = get_agent_runtime(name)
    except Exception:
        agent_runtime = "claude-code"
    # #4442: a turn that names no model runs on the agent's own model, resolved
    # here as on every other backend path, so a restarted agent (back on its env
    # model) and the turns the platform starts agree, and the row records it.
    # Only the agent's own accepted stored value is sent: when nothing is stored,
    # or the stored value is outside the catalog, the agent keeps its own model
    # rather than being moved to the platform default. On a failure the model is
    # left to the agent, as before.
    model = request.model
    if not model:
        try:
            from services.agent_model_service import SOURCE_AGENT, resolve_default_model

            resolved = resolve_default_model(name, runtime=agent_runtime)
            model = resolved.model if resolved.source == SOURCE_AGENT else None
        except Exception as e:  # noqa: BLE001
            logger.warning(f"[Chat] model resolution failed for {name}: {type(e).__name__}")
            model = None
    if model:
        payload["model"] = model
    if isolated_session:
        payload["isolated_session"] = True
        if resume_session_id:
            payload["resume_session_id"] = resume_session_id
    try:
        exec_ctx = ExecutionContext(
            agent_name=name,
            mode="chat",
            triggered_by=triggered_by,
            # #5227: a connector key's holder is not the person who minted the
            # key, so the agent is told the key's name and no user.
            source_user_email=(None if turn_tier_service.is_connector_key(current_user)
                               else recorded_email(current_user)),
            source_agent_name=x_source_agent,
            source_mcp_key_name=getattr(current_user, "mcp_key_name", None),
            source_mcp_key_id=getattr(current_user, "mcp_key_id", None),
            model=model,
        )
        payload["system_prompt"] = compose_system_prompt(
            execution_context=exec_ctx,
            include_execution_context=is_execution_context_enabled(),
            runtime=agent_runtime,
        )
    except Exception as e:
        logger.warning(f"[Chat] execution context build failed, falling back: {e}")
        # ent#243: pass the model here too — a context-build failure must not
        # silently swap the prompt tier as well as the context block.
        payload["system_prompt"] = get_platform_system_prompt(
            runtime=agent_runtime, model=model
        )
    # Pass execution ID so agent registers process under the same ID (enables termination)
    if task_execution_id:
        payload["execution_id"] = task_execution_id
    # #4156: a turn serving someone other than the owner (a user the agent is
    # shared with) spawns with Claude Code's shared auto-memory off.
    from services.task_execution_service import auto_memory_off_for

    if auto_memory_off_for(name, task_execution_id):
        payload["disable_auto_memory"] = True

    # Mark execution dispatched BEFORE calling agent so the cleanup-service
    # no-session sweep doesn't falsely fail long-running executions
    # (mirrors services/task_execution_service.py, fixes #686).
    if task_execution_id:
        try:
            db.mark_execution_dispatched(task_execution_id)
        except Exception as e:
            logger.warning(f"[Chat] Failed to mark execution dispatched: {e}")
        if model:
            try:
                db.stamp_model_used_if_null(task_execution_id, model)  # #4442
            except Exception as e:
                logger.warning(f"[Chat] Failed to stamp the model: {type(e).__name__}")
    return payload


def _compact_metadata_json(metadata) -> Optional[str]:
    """#2958: the agent's compact events as the `compact_metadata` column
    value (same shape the task path writes), or None when nothing compacted."""
    events = (metadata or {}).get("compact_events") or []
    return json.dumps(events) if events else None


def _compaction_summary(metadata) -> Optional[dict]:
    """#2958 AC3: a one-glance compaction summary for the `/chat` response, so
    a synchronous caller can tell a one-off auto-compaction from a degraded
    agent without a second call. None when the turn did not compact."""
    events = [e for e in ((metadata or {}).get("compact_events") or []) if isinstance(e, dict)]
    if not events:
        return None
    durations = [e["duration_ms"] for e in events if isinstance(e.get("duration_ms"), (int, float))]
    return {
        "events": len(events),
        "trigger": events[0].get("trigger"),
        "pre_tokens": events[0].get("pre_tokens"),
        "post_tokens": events[-1].get("post_tokens"),
        "duration_ms": sum(durations) if durations else None,
    }


async def _finalize_chat_success(
    *,
    name,
    response,
    start_time,
    session,
    current_user,
    chat_activity_id,
    collaboration_activity_id,
    task_execution_id,
    _chat_subscription_id,
    execution,
    queue_result,
    is_queued,
    idem,
    person_conversation: bool = False,
    response_data: Optional[dict] = None,
) -> dict:
    """Success finalizer: persist the assistant message + observability, complete
    the chat/collaboration activities, write the terminal SUCCESS row (with a
    UUID-validated claude_session_id), build response["execution"], and store the
    idempotency snapshot. Returns the response body.

    ``person_conversation`` (trinity-enterprise#1837): the turn ran in the
    caller's own conversation, so its id is kept on their chat session for
    their next turn. No other turn's id is kept anywhere.

    ``response_data`` (trinity-enterprise#1849): the answer in a chat's shape,
    when the turn was sent as a task. Default: the response's own body."""
    if response_data is None:
        response_data = response.json()
    # ent#279: scrub the RAW agent structure ONCE at the top -- before the derived
    # execution_log / tool_calls / sanitized_response and before the DB writes AND
    # the raw idempotency snapshot at the bottom (persisted verbatim and replayed
    # to duplicate-key callers for 24h). Every downstream field is derived from
    # this dict, so one obj-walk covers them all.
    _staged = get_staged_values()
    if _staged:
        response_data = scrub_obj(_staged, response_data)
    execution_time_ms = int((datetime.utcnow() - start_time).total_seconds() * 1000)
    metadata = response_data.get("metadata", {})
    session_data = response_data.get("session", {})

    execution_log = response_data.get("execution_log", [])
    execution_log_simplified = response_data.get(
        "execution_log_simplified", execution_log
    )
    execution_log_json = (
        json.dumps(execution_log) if execution_log is not None else None
    )
    tool_calls_json = (
        json.dumps(execution_log_simplified)
        if execution_log_simplified is not None
        else None
    )

    # SECURITY: Sanitize credentials from execution logs and response before persistence
    execution_log_json = sanitize_execution_log(execution_log_json)
    tool_calls_json = sanitize_execution_log(tool_calls_json)
    sanitized_response = sanitize_response(response_data.get("response", ""))

    # #3380: if the watchdog claimed this turn first, it already wrote the reply
    # into the thread. Read before this dispatcher's own SUCCESS, which wins
    # over a SUCCESS row and would overwrite the notice the check reads.
    from services.cleanup_service import recovered_reply_written

    assistant_message = None if recovered_reply_written(task_execution_id) else db.add_chat_message(
        session_id=session.id,
        agent_name=name,
        user_id=current_user.id,
        user_email=current_user.email or current_user.username,
        role="assistant",
        content=sanitized_response,
        fields=ChatMessageFields(
            cost=metadata.get("cost_usd"),
            context_used=session_data.get("context_tokens"),
            context_max=session_data.get("context_window"),
            tool_calls=tool_calls_json,
            execution_time_ms=execution_time_ms,
            subscription_id=_chat_subscription_id,
            output_tokens=metadata.get("output_tokens"),
        ),
    )

    await activity_service.complete_activity(
        activity_id=chat_activity_id,
        status=ActivityState.COMPLETED,
        details={
            "related_chat_message_id": assistant_message.id if assistant_message else None,
            "context_used": session_data.get("context_tokens"),
            "context_max": session_data.get("context_window"),
            "cost_usd": metadata.get("cost_usd"),
            "execution_time_ms": execution_time_ms,
            "tool_count": len(execution_log_simplified),
            "execution_id": task_execution_id,
        },
    )

    if collaboration_activity_id:
        await activity_service.complete_activity(
            activity_id=collaboration_activity_id,
            status=ActivityState.COMPLETED,
            details={
                "related_chat_message_id": assistant_message.id if assistant_message else None,
                "response_length": len(response_data.get("response", "")),
                "execution_time_ms": execution_time_ms,
                "execution_id": task_execution_id,
            },
        )

    if task_execution_id:
        context_used = session_data.get("context_tokens", 0)
        # Persist the real Claude session UUID instead of the 'dispatched'
        # sentinel (#686 UC1). Reject malformed values so a buggy/compromised
        # agent can't poison the claude_session_id column — on rejection leave
        # the 'dispatched' sentinel (cleanup sweep stays correct).
        real_session_id = (
            response_data.get("session_id")
            or session_data.get("session_id")
            or metadata.get("session_id")
        )
        if real_session_id is not None:
            try:
                uuid.UUID(str(real_session_id))
            except (ValueError, TypeError, AttributeError):
                logger.warning(
                    f"[Chat] Discarding malformed claude_session_id from agent response "
                    f"(execution_id={task_execution_id})"
                )
                real_session_id = None
        won = db.update_execution_status(
            execution_id=task_execution_id,
            status=TaskExecutionStatus.SUCCESS,
            result=ExecutionResult(
                response=sanitized_response,
                context_used=context_used if context_used > 0 else None,
                context_max=session_data.get("context_window") or DEFAULT_CONTEXT_WINDOW,
                cost=metadata.get("cost_usd"),
                tool_calls=tool_calls_json,
                execution_log=execution_log_json,
                claude_session_id=real_session_id,
                # #2958 AC3: a chat turn that auto-compacted is attributed on the
                # row, as the task path already does (the column is on both tracks).
                compact_metadata=_compact_metadata_json(metadata),
            ),
        )
        _spawn_chat_terminal_report(
            won, name, task_execution_id, TaskExecutionStatus.SUCCESS, sanitized_response,
        )
        if person_conversation and real_session_id is not None:
            try:
                await asyncio.to_thread(
                    db.set_chat_session_claude_id, session.id, str(real_session_id))
            except Exception as keep_err:  # noqa: BLE001 - the next turn starts fresh
                logger.warning(
                    f"[Chat] keeping the conversation of {name} failed: {type(keep_err).__name__}")

    # Add execution metadata to response
    response_data["execution"] = {
        "id": execution.id,  # Same as task_execution_id (#3989); kept for clients
        "task_execution_id": task_execution_id,  # Database ID
        "queue_status": queue_result,
        "was_queued": is_queued,
        # #2958 AC3: None, or {events, trigger, pre_tokens, post_tokens, duration_ms}.
        "compaction": _compaction_summary(metadata),
    }

    # RELIABILITY-006 (#525): store the result so a duplicate Idempotency-Key
    # replays this exact response instead of dispatching a second execution.
    idempotency_service.complete(idem, task_execution_id, response_data)
    return response_data


async def _finalize_budget_exhausted(
    *,
    budget_exc,
    task_execution_id,
    chat_activity_id,
    collaboration_activity_id,
    name=None,
):
    """#904 RC-1: backend agent-call budget exhausted → 503 without firing
    SUB-003. #1332: mirror a raced CANCELLED terminal onto the activities instead
    of stamping FAILED over a cancel. Raises ChatDispatchError(503).

    #2433: a cancel that landed while the call was PARKED surfaces here as the
    ``BackendAgentCallCancelled`` subclass. The dispatcher then writes
    CANCELLED itself (not FAILED) so the row reads the same whichever writer —
    this one or the terminate path — wins the CAS, and raises 409: a cancel is
    not a capacity problem to retry."""
    budget_msg = str(budget_exc)
    # ent#279: scrub before this third chat terminal persists it (activity error +
    # the FAILED row) and returns it in the 503 body.
    _staged = get_staged_values()
    if _staged:
        budget_msg = scrub_text(_staged, budget_msg)
    cancelled = isinstance(budget_exc, agent_call_limiter.BackendAgentCallCancelled)
    await _close_unanswered_turn(
        name=name, message=budget_msg, cancelled=cancelled,
        task_execution_id=task_execution_id, chat_activity_id=chat_activity_id,
        collaboration_activity_id=collaboration_activity_id,
    )
    raise ChatDispatchError(409 if cancelled else 503, budget_msg)


async def _close_unanswered_turn(
    *,
    name,
    message: str,
    cancelled: bool,
    task_execution_id,
    chat_activity_id,
    collaboration_activity_id,
    cost: Optional[float] = None,
) -> None:
    """Close a turn that ends with no answer and no agent error: the row and
    both activities, CANCELLED or FAILED with ``message``. A row somebody else
    already cancelled is left as it is, and its activities close CANCELLED."""
    existing = db.get_execution(task_execution_id) if task_execution_id else None
    if cancelled:
        close_state = ActivityState.CANCELLED
    else:
        close_state = (
            activity_state_for_terminal(existing.status)
            if existing
            else ActivityState.FAILED
        )
    close_error = message if close_state == ActivityState.FAILED else None
    await activity_service.complete_activity(
        activity_id=chat_activity_id,
        status=close_state,
        error=close_error,
    )
    if task_execution_id and (
        not existing or existing.status != TaskExecutionStatus.CANCELLED
    ):
        status = (
            TaskExecutionStatus.CANCELLED if cancelled else TaskExecutionStatus.FAILED
        )
        won = db.update_execution_status(
            execution_id=task_execution_id,
            status=status,
            result=ExecutionResult(
                error=message,
                cost=cost,
            ),
        )
        _spawn_chat_terminal_report(won, name, task_execution_id, status, message)
    if collaboration_activity_id:
        await activity_service.complete_activity(
            activity_id=collaboration_activity_id,
            status=close_state,
            error=close_error,
        )


async def _isolated_turn_form(name: str, task_execution_id, **activities) -> str:
    """How a turn outside the agent's own conversation is sent
    (trinity-enterprise#1849): ``chat_isolation.CHAT`` or ``TASK``. When
    neither keeps it apart, the turn is closed FAILED and refused with the
    reason; nothing reaches the agent, and no subscription is switched."""
    try:
        form = await chat_isolation.form_for(name)
    except chat_isolation.IsolationRefused as refused:
        await _close_unanswered_turn(
            name=name, message=refused.message, cancelled=False,
            task_execution_id=task_execution_id, **activities)
        raise ChatDispatchError(
            refused.status_code, refused.message,
            headers=_error_code_headers(
                refused.code,
                {EXECUTION_ID_HEADER: task_execution_id} if task_execution_id else None),
        )
    # The check can wait for an agent that is starting. A cancel that landed
    # meanwhile found no process to stop, so the turn must not start now.
    try:
        row = await asyncio.to_thread(db.get_execution, task_execution_id) if task_execution_id else None
        stopped = row is not None and row.status == TaskExecutionStatus.CANCELLED
    except Exception as e:  # noqa: BLE001 - as before this check: the turn runs
        logger.warning(f"[Chat] reading {task_execution_id} before dispatch failed: {type(e).__name__}")
        stopped = False
    if stopped:
        await _raise_cancelled(name, task_execution_id, **activities)
    return form


async def _raise_cancelled(name: str, task_execution_id, *, cost=None, **activities):
    """Close a turn the user stopped, and answer 409 as a parked one does."""
    message = "Execution cancelled by user"
    await _close_unanswered_turn(
        name=name, message=message, cancelled=True, cost=cost,
        task_execution_id=task_execution_id, **activities)
    raise ChatDispatchError(409, message)


async def _forget_kept_conversation(name: str, session) -> None:
    """Drop a person's kept conversation when their turn is sent as a task
    (trinity-enterprise#1849): the turn does not continue it, and an id kept
    from an image that ignored ``isolated_session`` names the conversation
    everyone shared."""
    try:
        await asyncio.to_thread(db.set_chat_session_claude_id, session.id, None)
    except Exception as e:  # noqa: BLE001 - the turn itself is fresh either way
        logger.warning(f"[Chat] forgetting the conversation of {name} failed: {type(e).__name__}")


def _parse_agent_http_error(e, name: str):
    """Extract (error_msg, agent_status_code, partial_metadata) from an httpx
    error, salvaging the structured #678 metadata dict when present."""
    error_msg = f"HTTP error: {type(e).__name__}"
    agent_status_code = None
    partial_metadata: dict = {}
    # ent#279: read the staged set ONCE up front so the raw-text fallback can be
    # scrubbed BEFORE it is truncated (R10 / learnings 2026-07-24) -- a secret
    # straddling the 500-char cut would otherwise leave a partial fragment no
    # rendition matches. scrub_text is a no-op on an empty staged set.
    _staged = get_staged_values()
    if hasattr(e, "response") and e.response is not None:
        agent_status_code = e.response.status_code
        try:
            error_data = e.response.json()
            detail = error_data.get("detail")
            if isinstance(detail, dict):
                error_msg = detail.get("message") or str(detail)
                if isinstance(detail.get("metadata"), dict):
                    partial_metadata = sanitize_dict(detail["metadata"])
            elif "detail" in error_data:
                error_msg = error_data["detail"]
        except Exception:
            if e.response.text:
                error_msg = scrub_text(_staged, e.response.text)[:500]
    # ent#279: scrub the finalized (agent-authored) error body -- covering the
    # structured-detail paths -- so it is redacted before _finalize_http_failure
    # logs it to the Vector-captured platform log AND persists it to the FAILED
    # row. Scrubbing only at the persist site would leave the log with the secret
    # the DB row scrubbed.
    if _staged:
        error_msg = scrub_text(_staged, error_msg)
    return error_msg, agent_status_code, partial_metadata


# #2889: the machine-readable class of a sync dispatch failure, as an ADDITIVE
# response header. The body of a sync /chat|/task 503 is prose reconstructed
# from the agent's own error text, so every consumer that needed to tell
# "agent server not reachable" from "the turn ran and failed on the credential"
# re-derived it by substring — the live test tiers ran ~40 such sites and
# laundered an exhausted credit balance into an "agent not ready" skip. The
# backend already computes `TaskExecutionErrorCode` for the immediate /task
# path (`TaskExecutionResult.error_code`) and drops it at `_map_task_failure`;
# the /chat path holds the same input (`agent_status_code`) and applies the
# same rule task_execution_service does (agent 503 → AUTH, 429 → BILLING, no
# agent response at all → NETWORK). A header, not a body change: the detail
# stays a string on every path that emits one today, so nothing parsing it
# breaks, and a dict-bodied path (the auto-switch shapes) carries it the same
# way.
ERROR_CODE_HEADER = "X-Trinity-Error-Code"
# #3244: the execution row a post-dispatch failure was written to, on the same
# additive terms. Without it the MCP server could not tell the 429 raised after
# a turn ran from the admission 429 that dispatched nothing, and answered both
# "agent busy, retry". The request header of the same name is the caller's own
# turn (#2392); on a response it is the turn the response is about.
EXECUTION_ID_HEADER = "X-Trinity-Execution-Id"


def _error_code_headers(code, extra: Optional[dict] = None) -> Optional[dict]:
    """Headers dict carrying ``X-Trinity-Error-Code`` for a known code, else
    ``extra`` unchanged (``None`` when there is nothing to send).

    Accepts the enum member or its string value; anything else (a stub, ``None``)
    contributes no header — a wrong value is worse than an absent one, since the
    reader treats an absent header as "classify from the body".
    """
    value = getattr(code, "value", code)
    if not isinstance(value, str) or not value:
        return extra
    headers = dict(extra or {})
    headers[ERROR_CODE_HEADER] = value
    return headers


# ent#978: what a caller is told when the agent could not ask the platform
# whose turn it was. Fixed words, not the agent's relayed body: a 5xx answers
# a fixed sentence (#4284). Nothing ran, so retrying is the right move.
TURN_CHECK_UNAVAILABLE_MESSAGE = (
    "The agent could not ask Trinity whose turn this is, so the turn did not start. "
    "Try again in a moment."
)


def _classify_agent_http_failure(
    agent_status_code, error_msg: str = "", response=None
) -> TaskExecutionErrorCode:
    """The /chat path's twin of task_execution_service's producer-side rule:
    Claude Code refused the model → MODEL_UNSUPPORTED (#3012, any status — an
    older agent image answers it 503), a typed refusal → TURN_REFUSED, the
    turn check could not ask the platform → TURN_CHECK_UNAVAILABLE (ent#978),
    the agent answered 503 → AUTH, 429 → BILLING, never answered → NETWORK,
    any other agent status → AGENT_ERROR.

    ``response`` is the agent's HTTP response, for the typed body: a refusal is
    read from ``error_code: "turn_refused"`` only (ent#978 item 3), never from
    the 403 alone."""
    from services.failure_classifier import (
        is_model_rejection,
        is_model_source_refusal,
        is_prompt_too_long,
    )

    if agent_status_code is None:
        return TaskExecutionErrorCode.NETWORK
    # trinity-enterprise#1597: a managed model source refused the call, on any
    # status — before the 503 → AUTH and 429 → BILLING rules.
    if is_model_source_refusal(error_msg) or is_model_source_refusal_response(response):
        return TaskExecutionErrorCode.MODEL_SOURCE_REFUSED
    if is_model_rejection(error_msg):
        return TaskExecutionErrorCode.MODEL_UNSUPPORTED
    if is_turn_refusal(response):
        return TaskExecutionErrorCode.TURN_REFUSED
    # ent#978: before the 503 → AUTH rule — an older image answers it 503.
    if is_turn_check_unavailable_response(response):
        return TaskExecutionErrorCode.TURN_CHECK_UNAVAILABLE
    # #3849: the API refused the prompt's length — a 503 from the agent, but
    # not a credential fault.
    if is_prompt_too_long(error_msg):
        return TaskExecutionErrorCode.AGENT_ERROR
    if agent_status_code == 503:
        return TaskExecutionErrorCode.AUTH
    if agent_status_code == 429:
        return TaskExecutionErrorCode.BILLING
    return TaskExecutionErrorCode.AGENT_ERROR


def _format_reset_instant(resets_at: Optional[str]) -> str:
    """`" Its quota resets at HH:MM UTC on D Mon."` or `""` (#2638 AC#4 copy)."""
    if not resets_at:
        return ""
    try:
        from utils.helpers import parse_iso_timestamp
        return " Its quota resets at " + parse_iso_timestamp(resets_at).strftime(
            "%H:%M UTC on %-d %b"
        ) + "."
    except Exception:  # noqa: BLE001 — a nicer sentence is never worth a 500
        return ""


async def _apply_sub003_autoswitch(
    name: str,
    error_msg: str,
    agent_status_code,
    execution_id: Optional[str] = None,
    *,
    walk=None,
    response=None,
):
    """SUB-003 (#441): auto-switch on rate-limit (429) OR auth-class failures.
    ALWAYS raises: ChatDispatchError (switch/plain) OR the HTTPException that
    handle_subscription_failure itself raised (propagate-unchanged — the original
    ``except HTTPException: raise`` semantics; preserved by the char tests).

    ``execution_id`` (#3244): the row this failure was written to, named on
    ``X-Trinity-Execution-Id`` beside the code.

    ``walk`` (#3470): when `run_chat_turn` already WALKED the pool for this
    turn, nothing is switched here — the walk did the switching and re-issuing.
    This then only words the final answer: the pool is exhausted (usage-limit
    copy naming the earliest known reset, the trail attached), or the turn ran
    out of time to re-issue (the last-resort "please retry", AC#5). A caller
    without a walk gets the pre-#3470 behaviour unchanged.

    ``response`` (ent#978): the agent's HTTP response, so the typed body —
    not the status alone — says whether the agent refused the turn or could
    not check it."""
    from services.subscription_auto_switch import (
        handle_subscription_failure,
        is_auth_failure,
    )

    code = _classify_agent_http_failure(agent_status_code, error_msg, response)
    code_headers = _error_code_headers(
        code, {EXECUTION_ID_HEADER: execution_id} if execution_id else None
    )

    # #3012: no subscription can fix a model the CLI refuses — switching would
    # walk the agent through every seat onto the platform API key. Surface the
    # runtime's own sentence as a 400, the status the agent itself answers.
    if code.value == TaskExecutionErrorCode.MODEL_UNSUPPORTED.value:
        raise ChatDispatchError(400, error_msg, headers=code_headers)

    # trinity-enterprise#1597: a managed model source refused the call. The
    # same 400 the agent answers, in the provider's words, never a walk.
    if code.value == TaskExecutionErrorCode.MODEL_SOURCE_REFUSED.value:
        raise ChatDispatchError(
            400, model_source_provider.refusal_sentence(
                model_source_provider.refusal_row_text(name, error_msg)),
            headers=code_headers)

    # ent#926: the agent refused this turn for who it is for. Its own sentence,
    # as the 403 it is; a 503 would tell every caller to retry a refusal.
    if code.value == TaskExecutionErrorCode.TURN_REFUSED.value:
        raise ChatDispatchError(403, error_msg, headers=code_headers)

    # ent#978: the agent could not ask the platform whose turn this is, so the
    # turn did not start. A 502 with fixed words — never the subscription walk
    # below, which a 503 would start.
    if code.value == TaskExecutionErrorCode.TURN_CHECK_UNAVAILABLE.value:
        raise ChatDispatchError(502, TURN_CHECK_UNAVAILABLE_MESSAGE, headers=code_headers)

    # Only when the WALK ended the turn: a later, unrelated failure (a plain 500
    # after a served switch) keeps the generic wording below, and the walk's
    # `started` flag alone would mis-word it as an exhausted pool.
    if walk is not None and getattr(walk, "stop_reason", None) in ("exhausted", "budget", "cap", "legacy_restart", "disabled"):
        from services.subscription_auto_switch import earliest_known_reset, walk_reset_candidates

        summary = walk.summary() or {}
        status = 429 if agent_status_code == 429 else 503
        if summary.get("budget_exhausted"):
            raise ChatDispatchError(
                status,
                {
                    "error": error_msg,
                    "auto_switch": summary,
                    "message": (
                        "The agent hit its usage limit and the turn ran out of time to "
                        "retry on another subscription. Please retry."
                    ),
                    "retry_after": 15,
                },
                headers=code_headers,
            )
        when = _format_reset_instant(earliest_known_reset(walk_reset_candidates(walk)))
        raise ChatDispatchError(
            status,
            {
                "error": error_msg,
                "auto_switch": summary,
                "message": (
                    "The agent has reached its usage limit and no other subscription "
                    f"can serve it right now.{when}{walk.trail_text()}"
                ),
            },
            headers=code_headers,
        )

    if agent_status_code == 429:
        try:
            switch_result = await handle_subscription_failure(
                agent_name=name,
                error_message=error_msg,
                failure_kind="rate_limit",
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"[SUB-003] Auto-switch check failed for '{name}': {e}")
            switch_result = None
        if switch_result:
            raise ChatDispatchError(
                429,
                {
                    "error": error_msg,
                    "auto_switch": switch_result,
                    "message": (
                        f"Rate limit hit. Subscription auto-switched to "
                        f"'{switch_result['new_subscription']}'. Please retry."
                    ),
                    "retry_after": 15,
                },
                headers=code_headers,
            )
        raise ChatDispatchError(429, error_msg, headers=code_headers)

    from services.failure_classifier import is_prompt_too_long, is_turn_limit

    # #3984 / #3849: no credential changes a turn cap or a prompt's length.
    credential_independent = is_turn_limit(error_msg) or is_prompt_too_long(error_msg)
    if not credential_independent and (agent_status_code == 503 or is_auth_failure(error_msg)):
        try:
            switch_result = await handle_subscription_failure(
                agent_name=name,
                error_message=error_msg,
                failure_kind="auth",
            )
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"[SUB-003] Auto-switch check failed for '{name}': {e}")
            switch_result = None
        if switch_result:
            raise ChatDispatchError(
                503,
                {
                    "error": error_msg,
                    "auto_switch": switch_result,
                    "message": (
                        f"Authentication failure on subscription. Auto-switched to "
                        f"'{switch_result['new_subscription']}'. Please retry."
                    ),
                    "retry_after": 15,
                },
                headers=code_headers,
            )
        raise ChatDispatchError(
            503, f"Failed to communicate with agent: {error_msg}", headers=code_headers
        )

    raise ChatDispatchError(
        503, f"Failed to communicate with agent: {error_msg}", headers=code_headers
    )


async def _finalize_http_failure(
    *,
    name,
    e,
    task_execution_id,
    chat_activity_id,
    collaboration_activity_id,
    walk=None,
):
    """httpx failure finalizer: #1332 read-before-close mirroring + #678 salvage
    onto the FAILED row + SUB-003 auto-switch. Always raises."""
    error_msg, agent_status_code, partial_metadata = _parse_agent_http_error(e, name)
    # trinity-enterprise#1597: the row stores a managed model source's refusal
    # tagged, in the provider's words, at once for every code (ruling T-9).
    if agent_status_code is not None and (
        is_model_source_refusal_response(getattr(e, "response", None))
        or failure_classifier_is_model_source_refusal(error_msg)
    ):
        error_msg = model_source_provider.refusal_row_text(name, error_msg)
    # #3470: the walk's trail for the FAILED row and the activity (which
    # credentials were tried). Kept OUT of `error_msg` itself: the classifier
    # and the client-facing wording below read the agent's own text, and the
    # walk branch adds the trail to its message once on its own.
    walk_trail = ""
    if walk is not None and getattr(walk, "attempts", None):
        try:
            walk_trail = walk.trail_text()
        except Exception:  # noqa: BLE001
            walk_trail = ""
    row_error = f"{error_msg}{walk_trail}"
    logging.getLogger("trinity.errors").error(
        f"Failed to communicate with agent {name}: {error_msg}"
    )

    # #1332: read the row state BEFORE closing activities so a row already
    # CANCELLED (operator terminate raced this HTTP error) closes as CANCELLED.
    existing = db.get_execution(task_execution_id) if task_execution_id else None
    http_close_state = (
        activity_state_for_terminal(existing.status)
        if existing
        else ActivityState.FAILED
    )
    http_close_error = row_error if http_close_state == ActivityState.FAILED else None

    await activity_service.complete_activity(
        activity_id=chat_activity_id,
        status=http_close_state,
        error=http_close_error,
    )

    # #678: salvage cost/context from partial_metadata when the agent captured
    # them before the reader-thread race wedged its stream. The CANCELLED guard
    # mirrors task_execution_service.
    if task_execution_id and (
        not existing or existing.status != TaskExecutionStatus.CANCELLED
    ):
        salvage_cost = partial_metadata.get("cost_usd") if partial_metadata else None
        salvage_context = (
            _compute_context_used(partial_metadata) if partial_metadata else None
        )
        salvage_context_max = (
            (partial_metadata.get("context_window") or DEFAULT_CONTEXT_WINDOW)
            if partial_metadata
            else None
        )
        won = db.update_execution_status(
            execution_id=task_execution_id,
            status=TaskExecutionStatus.FAILED,
            result=ExecutionResult(
                error=row_error,
                cost=salvage_cost,
                context_used=salvage_context,
                context_max=salvage_context_max,
                # #2958: the #678 structured body carries the turn's compact events
                # (504/429/plain-500 bodies carry no metadata — a known gap).
                compact_metadata=_compact_metadata_json(partial_metadata),
            ),
        )
        _spawn_chat_terminal_report(
            won, name, task_execution_id, TaskExecutionStatus.FAILED, error_msg,
        )

    if collaboration_activity_id:
        await activity_service.complete_activity(
            activity_id=collaboration_activity_id,
            status=http_close_state,
            error=http_close_error,
        )

    await _apply_sub003_autoswitch(
        name, error_msg, agent_status_code, execution_id=task_execution_id, walk=walk,
        response=getattr(e, "response", None),
    )


async def _walk_chat_dispatch(
    *,
    name: str,
    payload: dict,
    chat_timeout: int,
    task_execution_id,
    triggered_by: str,
    as_task: bool = False,
):
    """Dispatch `/api/chat`, walking the subscription pool on a refusal (#3470).

    The `/chat` twin of `task_execution_service._call_agent_with_retries`'s
    walk: a 429/auth response is intercepted BEFORE `raise_for_status`, the
    walk names the next credential, and the same message is re-issued with
    it as a per-spawn `auth_override` — bounded by the chat's own HTTP budget.
    Returns ``(response, walk, last_failure_kind)``; the caller commits a
    served trial and raises the final refusal through `_finalize_http_failure`.

    ``as_task`` (trinity-enterprise#1849): the turn goes to `/api/task`, the
    one form an older image keeps apart. The agent then ends it itself, at
    ``timeout_seconds``: what the turn has left, on every attempt.
    """
    from services.subscription_auto_switch import (
        advance_subscription_walk,
        apply_rung_legacy,
        earliest_known_reset,
        note_override_honoured,
        notify_pool_exhausted,
        start_subscription_walk,
        walk_reset_candidates,
    )

    try:
        walk = start_subscription_walk(name, triggered_by)
    except Exception as walk_err:  # noqa: BLE001 — never fail a turn from here
        logger.error(f"[#3470] could not start the subscription walk for '{name}': {walk_err}")
        walk = None

    http_budget = float(chat_timeout) + 10.0  # buffer for HTTP overhead
    turn_started = datetime.utcnow()
    last_kind: Optional[str] = None
    pending_rung = None
    first_attempt = True
    while True:
        attempt_payload = dict(payload)
        attempt_payload.pop("auth_override", None)
        if walk is not None and walk.active is not None:
            override_body = walk.active.payload()
            if override_body:
                attempt_payload["auth_override"] = override_body
        if first_attempt:
            # The first attempt gets the chat's whole budget, as it always did
            # (`chat_timeout + 10` — the buffer for HTTP overhead); only a
            # re-issue is cut to what the turn has left.
            attempt_timeout = chat_timeout + 10
            first_attempt = False
        else:
            elapsed = (datetime.utcnow() - turn_started).total_seconds()
            attempt_timeout = max(1.0, http_budget - elapsed)
        if as_task:
            attempt_payload["timeout_seconds"] = max(1, int(attempt_timeout) - 10)
        response = await agent_post_with_retry(
            name,
            "/api/task" if as_task else "/api/chat",
            attempt_payload,
            max_retries=3,
            retry_delay=1.0,
            timeout=attempt_timeout,
            execution_id=task_execution_id,  # #2433: in-flight proof-of-life
        )
        # A response without an integer status (a characterization harness's
        # bare MagicMock, a transport shape) is not something the walk can
        # classify — hand it back exactly as the pre-#3470 code would have.
        if walk is None or not isinstance(getattr(response, "status_code", None), int):
            return response, walk, last_kind
        kind = classify_switch_failure(response)
        if kind is None:
            return response, walk, last_kind
        last_kind = kind
        error_msg, _, _ = _extract_switch_error(response, f"HTTP {response.status_code} from agent")
        honoured = note_override_honoured(walk, response.headers)
        if not honoured and pending_rung is not None:
            # Old image: the override was ignored, so the attempt ran on the
            # baseline (already recorded). Apply the rung the #792 way and
            # re-issue once more — under the same budget floor as a walked rung.
            remaining = http_budget - (datetime.utcnow() - turn_started).total_seconds() - _SWITCH_RETRY_DELAY_S
            if remaining <= _SWITCH_RETRY_MIN_REMAINING_S:
                walk.stop_reason = "budget"
                return response, walk, last_kind
            applied = await apply_rung_legacy(walk, pending_rung, failure_kind=kind)
            pending_rung = None
            if not applied:
                walk.stop_reason = walk.stop_reason or "exhausted"
                return response, walk, last_kind
        else:
            pending_rung = None
            remaining = http_budget - (datetime.utcnow() - turn_started).total_seconds() - _SWITCH_RETRY_DELAY_S
            rung = await advance_subscription_walk(
                walk, failure_kind=kind, error_message=error_msg,
                budget_ok=remaining > _SWITCH_RETRY_MIN_REMAINING_S,
            )
            if rung is None:
                if walk.stop_reason != "budget":
                    try:
                        notify_pool_exhausted(walk, earliest_known_reset(walk_reset_candidates(walk)))
                    except Exception as notify_err:  # noqa: BLE001
                        logger.debug(f"[#3470] exhausted notice failed: {notify_err}")
                return response, walk, last_kind
            if rung.kind != "concurrent_switch" and walk.override_supported is False:
                applied = await apply_rung_legacy(walk, rung, failure_kind=kind)
                if not applied:
                    walk.stop_reason = walk.stop_reason or "exhausted"
                    return response, walk, last_kind
            elif rung.kind != "concurrent_switch":
                pending_rung = rung
        logger.warning(
            f"[#3470] SUB-003 walk on '{name}' (/chat, {kind}) — re-issue {len(walk.attempts)}"
        )
        await asyncio.sleep(_SWITCH_RETRY_DELAY_S)


async def _commit_chat_walk(name: str, walk, last_kind: Optional[str], response, task_execution_id) -> None:
    """A served trial becomes the assignment (once) and re-points the row's
    SUB-004 attribution; a key-served turn is not a subscription spend."""
    status = getattr(response, "status_code", None)
    if walk is None or not isinstance(status, int) or status >= 400:
        return
    from services.subscription_auto_switch import commit_subscription_walk, note_override_honoured

    note_override_honoured(walk, response.headers)
    try:
        await commit_subscription_walk(walk, failure_kind=last_kind or "rate_limit")
    except Exception as commit_err:  # noqa: BLE001
        logger.error(f"[#3470] commit failed for '{name}': {commit_err}")
    try:
        served_on = walk.ran_on()
        if task_execution_id and (
            served_on[0] == "api_key"
            or (served_on[1] and walk.committed and walk.committed.get("switched"))
        ):
            db.set_execution_subscription(task_execution_id, served_on[1])
    except Exception as attr_err:  # noqa: BLE001
        logger.warning(f"[#3470] usage attribution update failed: {attr_err}")


async def run_chat_turn(
    *,
    name: str,
    request: ChatMessageRequest,
    current_user: User,
    x_source_agent: Optional[str],
    triggered_by: str,
    task_execution_id: object,
    _chat_subscription_id: object,
    chat_activity_id: object,
    collaboration_activity_id: object,
    session: object,
    execution: object,
    queue_result: str,
    is_queued: bool,
    chat_timeout: int,
    idem: object,
    capacity: object,
    chain_depth: Optional[int] = None,
    isolated_session: bool = False,
    person_conversation: bool = False,
):
    """Execute the chat against the agent and finalize (#1026 slice 3;
    **transitional** sync-chat applier, RD15).

    ``isolated_session``: the turn runs outside the agent's own conversation.
    ``person_conversation`` (trinity-enterprise#1837): such a turn continues the
    caller's own conversation, kept on their chat session; without it the turn
    is fresh and nothing is kept. Read only together with ``isolated_session``.

    ``capacity is None`` is a pull pilot's admission (#3127): the turn goes to
    ``run_pulled_chat_turn`` and this push body does not run.

    Dispatches to the agent server, then on success finalizes (persist + activity
    completion + terminal SUCCESS row + idempotency snapshot); on the agent-call
    error paths runs the budget / httpx+SUB-003 finalizers, which raise
    ``ChatDispatchError`` (mapped to HTTP by the router). The ``finally`` always
    releases the capacity slot and any still-in-flight idempotency claim.
    """
    # #1512: a script playbook call is run by the backend runner, never sent to
    # a model — on the push path inside this function's `finally` (the slot
    # and the idempotency claim stay this seam's), on a pull pilot before
    # anything is queued for the agent's worker.
    _script_kwargs = dict(
        name=name, request=request, current_user=current_user, triggered_by=triggered_by,
        task_execution_id=task_execution_id, chat_activity_id=chat_activity_id,
        collaboration_activity_id=collaboration_activity_id, session=session,
        execution=execution, queue_result=queue_result, is_queued=is_queued,
        chat_timeout=chat_timeout, idem=idem, capacity=capacity,
    )
    if capacity is None:
        try:
            script_response = await _script_chat_turn(**_script_kwargs)
        except BaseException:
            idempotency_service.fail(idem)
            raise
        if script_response is not None:
            return script_response
        return await run_pulled_chat_turn(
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
            idem=idem,
            chain_depth=chain_depth,
            isolated_session=isolated_session,
            person_conversation=person_conversation,
        )
    person_conversation = bool(person_conversation and isolated_session)
    idem_done = False
    walk = None
    try:
        script_response = await _script_chat_turn(**_script_kwargs)
        if script_response is not None:
            idem_done = True
            return script_response
        activities = dict(chat_activity_id=chat_activity_id,
                          collaboration_activity_id=collaboration_activity_id)
        # ent#1849: an agent on an older image can ignore `isolated_session`,
        # and answers as if all were well. Asked before the row is marked
        # dispatched; the agent's own conversation needs no check.
        as_task = isolated_session and (
            await _isolated_turn_form(name, task_execution_id, **activities) == chat_isolation.TASK)
        if as_task and person_conversation:
            person_conversation = False
            await _forget_kept_conversation(name, session)
        payload = build_chat_payload(
            name=name,
            request=request,
            triggered_by=triggered_by,
            current_user=current_user,
            x_source_agent=x_source_agent,
            task_execution_id=task_execution_id,
            isolated_session=isolated_session,
            resume_session_id=(
                await asyncio.to_thread(
                    chat_conversation.resume_id_for, name, session, current_user)
                if person_conversation else None),
        )
        if as_task:
            payload = chat_isolation.task_payload(payload)
        start_time = datetime.utcnow()
        # #3470: the dispatch walks the subscription pool on a refusal instead
        # of switching once and asking the caller to retry.
        response, walk, last_kind = await _walk_chat_dispatch(
            name=name,
            payload=payload,
            chat_timeout=chat_timeout,
            task_execution_id=task_execution_id,
            triggered_by=triggered_by,
            as_task=as_task,
        )
        answer = None
        if as_task and response.status_code < 400:
            answer = response.json()
            # A task answers a cancelled turn 200, with a label (#679). Read
            # before the walk is committed: no credential served this turn.
            if answer.get("status") == "cancelled":
                await _raise_cancelled(
                    name, task_execution_id,
                    cost=(answer.get("metadata") or {}).get("cost_usd"), **activities)
            answer = chat_isolation.chat_answer(answer, model=payload.get("model"))
        await _commit_chat_walk(name, walk, last_kind, response, task_execution_id)
        response.raise_for_status()

        response_data = await _finalize_chat_success(
            name=name,
            response=response,
            start_time=start_time,
            session=session,
            current_user=current_user,
            chat_activity_id=chat_activity_id,
            collaboration_activity_id=collaboration_activity_id,
            task_execution_id=task_execution_id,
            _chat_subscription_id=_chat_subscription_id,
            execution=execution,
            queue_result=queue_result,
            is_queued=is_queued,
            idem=idem,
            person_conversation=person_conversation,
            response_data=answer,
        )
        idem_done = True
        return response_data
    except BackendAgentCallBudgetExhausted as _budget_e:
        await _finalize_budget_exhausted(
            budget_exc=_budget_e,
            task_execution_id=task_execution_id,
            chat_activity_id=chat_activity_id,
            collaboration_activity_id=collaboration_activity_id,
            name=name,
        )
    except httpx.HTTPError as e:
        await _finalize_http_failure(
            name=name,
            e=e,
            task_execution_id=task_execution_id,
            chat_activity_id=chat_activity_id,
            collaboration_activity_id=collaboration_activity_id,
            walk=walk,
        )
    finally:
        # CAPACITY-CONSOLIDATE (#428): single release covers both the SlotService
        # counter and the in-memory overflow bookkeeping.
        await capacity.release(name, execution.id)
        # #4733: this path writes its terminal without the fan-out, so a caller
        # wake parked for a free slot of this agent is drained where it frees.
        caller_wake_service.drain_after_slot_release(name)
        # RELIABILITY-006 (#525): on any non-success exit, release the in-flight
        # idempotency claim so the caller can legitimately retry (no-op on the
        # success path, where complete() already finalized it).
        if not idem_done:
            idempotency_service.fail(idem)


async def _script_chat_turn(
    *, name, request, current_user, triggered_by, task_execution_id, chat_activity_id,
    collaboration_activity_id, session, execution, queue_result, is_queued, chat_timeout,
    idem, capacity,
):
    """#1512 — the `/chat` hand-off for a script playbook call. None when the
    message is not one (the chat turn continues exactly as before).

    The runner writes the terminal (through `apply_result`, closing the chat
    activity); this seam stores the exchange in the chat session, closes the
    collaboration activity, and completes the idempotency claim with a
    replayable snapshot. A failed or refused run answers through
    `_map_task_failure`, the `/task` translation (a refusal is 403)."""
    result = await script_playbook_service.dispatch(
        name, request.message,
        execution_id=task_execution_id,
        current_user=current_user,
        activity_id=chat_activity_id,
        timeout_seconds=chat_timeout,
        triggered_by=triggered_by,
        max_parallel=lambda: db.get_max_parallel_tasks(name),  # read only for a script call
        message_preview=(request.message or "")[:100],
        slot_held=capacity is not None,
    )
    if result is None:
        return None
    status = getattr(result, "status", None)
    succeeded = status == TaskExecutionStatus.SUCCESS
    content = (result.response or "") if succeeded else (result.error or "")
    # ent#279: scrub at the writer. The runner already scrubbed its output;
    # this is the seam's own pass over the text it stores, with the staged
    # values read off the event loop (one Redis read).
    content = scrub_text(await asyncio.to_thread(get_staged_values), content)
    try:
        if session is not None:
            await asyncio.to_thread(
                db.add_chat_message,
                session_id=session.id,
                agent_name=name,
                user_id=current_user.id,
                user_email=current_user.email or current_user.username,
                role="assistant",
                content=content,
                fields=ChatMessageFields(),
            )
    except Exception as e:  # noqa: BLE001 — the run's terminal already stands
        logger.warning(f"[Chat] script reply not stored for {task_execution_id}: {e}")
    if collaboration_activity_id:
        await activity_service.complete_activity(
            activity_id=collaboration_activity_id,
            status=ActivityState.COMPLETED if succeeded else ActivityState.FAILED,
            details={"execution_id": task_execution_id, "script_run": True},
            **({} if succeeded else {"error": (result.error or "")[:200]}),
        )
    if not succeeded:
        _map_task_failure(name, result, idem=idem)
    response_data = {
        "response": result.response,
        "script_run": await asyncio.to_thread(db.get_execution_script_run, task_execution_id),
        "execution": {
            "id": getattr(execution, "id", task_execution_id),
            "task_execution_id": task_execution_id,
            "queue_status": queue_result,
            "was_queued": is_queued,
            "compaction": None,
        },
    }
    idempotency_service.complete(idem, task_execution_id, response_data)
    return response_data


def _spawn_chat_terminal_report(won, name, task_execution_id, status, summary_or_error):
    """#3295: a push ``/chat`` terminal reports back like a ``/task`` terminal.

    A no-op unless the row carries an inherited channel context, which a
    ``/chat`` row gains only through ``arm_chat_report_back`` — i.e. only when
    the caller got a receipt instead of the reply. A row that answered inline
    is never stamped, so this can never post a second "done". CAS-won only,
    like every other terminal spawn (#1578/#1804).
    """
    if not (won and task_execution_id):
        return
    channel_completion_report.spawn_completion_report(
        execution_id=task_execution_id,
        agent_name=name,
        status=str(getattr(status, "value", status)),
        summary_or_error=summary_or_error,
    )


# ``triggered_by`` values a ``POST /chat`` row can carry (``chat_trigger``).
# An inbound channel turn carries its channel name instead, and such a row is
# answered inline by the adapter — it must never be armed.
_CHAT_TRIGGERS = frozenset({"agent", "mcp", "chat"})


async def arm_chat_report_back(*, name, execution_id, request, current_user) -> dict:
    """#3295: make a sequential ``/chat`` execution report its terminal into the
    caller's conversation (``POST /api/agents/{name}/executions/{id}/report-back``).

    The MCP server calls this at the one moment it knows the caller did NOT get
    the reply: when it hands back a ``queued_timeout`` receipt (its own abort, a
    409 in-flight replay, or the backend's 504). A row that answered inline is
    never armed, so the no-double-post rule holds without any "is the caller
    still waiting" state on the backend.

    Gates, in order:
      * the row exists and belongs to ``name`` (uniform 404 otherwise);
      * the caller DISPATCHED this row — an agent principal must be its
        ``source_agent_name``, a person its ``source_user_id``; a connector key
        is refused (403). An accessor of the agent can read the row's id, and
        this call attaches an outbound destination to it;
      * the row is a ``/chat`` turn (``_CHAT_TRIGGERS``), not an inbound channel
        turn the adapter answers itself;
      * the destination is inherited through ``_inherited_channel_context`` —
        the ent#265 provenance guard (the caller must own the PARENT's context)
        and the ent#457 parent-must-be-running check stay the only gate.

    The stamp is ``stamp_execution_channel_context`` (ent#498): it only ever
    ADDS a destination to a row that has none, so a retried arm is idempotent.
    After stamping, the row is re-read and, if it already reached a terminal,
    the report is spawned from the row here — the terminal writer may have run
    before the stamp landed and found nothing to report. ``report_completion``
    reads the row again itself and ``effect_guard`` keys on the destination, so
    this spawn and a concurrent terminal spawn deliver exactly once.

    Returns ``{"armed": bool, ...}``; a policy refusal is a 200 with
    ``armed: false`` and a ``reason`` (the MCP server turns it into
    ``report_back: off``), never a raise.
    """
    row = db.get_execution(execution_id)
    agent_principal = getattr(current_user, "agent_name", None)
    if connector_service.is_connector_principal(current_user):
        raise ChatDispatchError(403, "Connector keys cannot arm a report")
    # Existence and dispatcher are evaluated together and answered with ONE
    # 404 (the Invariant #8 self-uniform shape): a row that is missing, belongs
    # to another agent, or was dispatched by someone else all read the same, so
    # the gate discloses nothing about which execution ids exist.
    if agent_principal:
        is_dispatcher = row is not None and getattr(row, "source_agent_name", None) == agent_principal
    else:
        is_dispatcher = row is not None and (
            getattr(row, "source_user_id", None) == getattr(current_user, "id", None)
        )
    if row is None or getattr(row, "agent_name", None) != name or not is_dispatcher:
        raise ChatDispatchError(404, "Execution not found")

    if (getattr(row, "triggered_by", None) or "") not in _CHAT_TRIGGERS:
        return {"armed": False, "execution_id": execution_id, "reason": "not_a_chat_turn"}

    if getattr(row, "source_channel", None):
        # A /chat row carries a destination only through an earlier arm (an
        # inbound channel turn never passes the trigger check above), so this
        # is a retry — idempotent. The terminal re-check below still runs: the
        # retry may be the first arm to see the row finished.
        stamped = False
    else:
        (
            src_channel, chat_id, thread, binding_agent, client,
        ) = _inherited_channel_context(request, current_user=current_user)
        if not src_channel or not chat_id:
            return {"armed": False, "execution_id": execution_id, "reason": "no_inherited_context"}
        stamped = db.stamp_execution_channel_context(
            execution_id,
            source_channel=src_channel,
            source_channel_chat_id=chat_id,
            source_channel_thread=thread,
            source_channel_agent=binding_agent,
            source_channel_client=client,
        )
    logger.info(
        "[#3295] report-back armed for %s on '%s' by %s (stamped=%s)",
        execution_id, name, agent_principal or getattr(current_user, "username", "?"), stamped,
    )

    row = db.get_execution(execution_id)
    status = str(getattr(getattr(row, "status", None), "value", getattr(row, "status", None)) or "")
    if status in {s.value for s in _SYNC_BACKLOG_TERMINAL}:
        # The terminal landed before the stamp — nothing reported then. The row
        # stores the sanitized response; a failure is reported as the
        # person-safe sentence (`person_safe_failure`, #4482).
        channel_completion_report.spawn_completion_report(
            execution_id=execution_id,
            agent_name=name,
            status=status,
            summary_or_error=(
                getattr(row, "response", None) if status == TaskExecutionStatus.SUCCESS.value
                else getattr(row, "error", None)
            ),
        )
    return {"armed": True, "execution_id": execution_id, "status": status or "running"}


def _valid_claude_session_id(value) -> Optional[str]:
    """``value`` when it parses as a UUID, else None (the #686 UC1 guard: a
    malformed id from the agent never reaches a resume)."""
    if value is None:
        return None
    try:
        uuid.UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        return None
    return str(value)


def _parse_execution_log(raw) -> list:
    """The row's JSON transcript as the list the push response carries."""
    if isinstance(raw, list):
        return raw
    try:
        parsed = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    return parsed if isinstance(parsed, list) else []


async def _close_chat_activities(
    chat_activity_id, collaboration_activity_id, state, error=None, details=None
):
    """Close the chat-start and collaboration activities of a pulled turn. The
    pull sink may already have closed the chat-start one; the close is a CAS,
    so the second writer is a no-op."""
    await activity_service.complete_activity(
        activity_id=chat_activity_id, status=state, error=error, details=details,
    )
    if collaboration_activity_id:
        await activity_service.complete_activity(
            activity_id=collaboration_activity_id, status=state, error=error,
            details=details,
        )


async def run_pulled_chat_turn(
    *,
    name: str,
    request: ChatMessageRequest,
    current_user: User,
    x_source_agent: Optional[str],
    triggered_by: str,
    task_execution_id: object,
    _chat_subscription_id: object,
    chat_activity_id: object,
    collaboration_activity_id: object,
    session: object,
    execution: object,
    queue_result: str,
    idem: object,
    chain_depth: Optional[int] = None,
    isolated_session: bool = False,
    person_conversation: bool = False,
):
    """``POST /chat`` on a pull pilot (#3127).

    The turn goes onto the durable queue through the resumable-turn engine the
    Session tab uses, so each chat session (one per agent and user) resumes its
    own Claude conversation from ``chat_sessions.cached_claude_session_id``. A
    second turn of the same session waits on the resume lock for the default
    ``LOCK_WAIT_TOTAL_SECONDS``, then gets 429; other users' turns run in
    parallel. The wait must stay under the #106 no-session sweep: the waiting
    turn's admission row is ``running`` with no Claude session meanwhile.

    The worker's result reaches the row through the pull sink, which writes the
    terminal, closes the chat-start activity and runs SUB-003. This function
    persists the assistant message, closes the collaboration activity, caches
    the Claude id, and stores the idempotency snapshot. No slot is held, so
    nothing is released.

    ``isolated_session`` (trinity-enterprise#752, a self-approved gated skill):
    the turn starts cold and its Claude id is not cached, so the session's next
    turn never resumes a context with the skill loaded.

    trinity-enterprise#1837: an agent's key resolves to its owner, so a turn an
    agent hands over for someone else would resume the owner's conversation
    here. Every turn outside the agent's own conversation arrives
    ``isolated_session``; ``person_conversation`` marks the one that continues
    the caller's own chat session after all (a person's direct turn), with the
    id sent only while it sits on that person's rows alone.
    """
    person_conversation = bool(person_conversation and isolated_session)
    if person_conversation:
        isolated_session = False
    idem_done = False
    user_email = current_user.email or current_user.username
    # #4538: a pulled /chat ends through the terminal fan-out, so its caller
    # can be woken; the call's own word on that is kept for the row. (A push
    # /chat never wakes and keeps nothing.)
    # #4818: read once, for both the terms and the receipt below.
    no_return = await asyncio.to_thread(_no_return_path, current_user, x_source_agent, name)
    wake_terms = caller_wake_service.call_terms(request, sync=True, no_return_path=no_return)
    if wake_terms and x_source_agent and x_source_agent != name:
        await asyncio.to_thread(
            caller_wake_service.record_call_terms, name, task_execution_id, wake_terms)
    try:
        start_time = datetime.utcnow()
        if isolated_session:
            cached_uuid = None
        elif person_conversation:
            cached_uuid = await asyncio.to_thread(
                chat_conversation.resume_id_for, name, session, current_user)
        else:
            cached_uuid = db.get_chat_session_claude_id(session.id)
        try:
            turn = await session_turn_service.run_resumable_turn(
                agent_name=name,
                session_key=f"chat:{session.id}",
                message=request.message,
                # ent#751: `admit_chat_request` already ran the skill gate with
                # the authenticated requester. The backstop rebuilds the
                # requester from the row and never self-approves, so a second
                # gate would turn an approver's own request into a pending ask.
                request_text=request.message,
                gate_checked=True,
                cached_uuid=cached_uuid,
                triggered_by=triggered_by,
                on_resume_failure=lambda: db.set_chat_session_claude_id(session.id, None),
                execution_id=task_execution_id,
                source_user_id=turn_tier_service.turn_origin_user_id(db, current_user),
                source_user_email=turn_tier_service.turn_origin_email(db, current_user, recorded_email(current_user)),
                source_agent_name=x_source_agent,
                source_mcp_key_id=getattr(current_user, "mcp_key_id", None),
                source_mcp_key_name=getattr(current_user, "mcp_key_name", None),
                model=request.model,
                subscription_id=_chat_subscription_id,
                chain_depth=chain_depth,
                # ent#1987: for the row a cold retry makes; the first attempt has its own.
                run_context=dispatch_admission_service.run_context_of(current_user),
                collaboration_activity_id=collaboration_activity_id,
            )
        except session_turn_service.ResumeLockBusy as busy:
            error = "Another turn on this chat session is in progress"
            # #1804: only the CAS winner closes the activity and emits the
            # terminal event.
            won = bool(task_execution_id) and db.update_execution_status(
                execution_id=task_execution_id,
                status=TaskExecutionStatus.FAILED,
                result=ExecutionResult(error=error),
            )
            if won or not task_execution_id:
                await activity_service.close_execution_activity(
                    task_execution_id, TaskExecutionStatus.FAILED, error=error,
                    activity_id=chat_activity_id,
                )
            if won:
                event_dispatch_service.spawn_task_terminal_event(
                    name, task_execution_id,
                    terminal_status=TaskExecutionStatus.FAILED,
                    summary_or_error=error,
                )
            # #3295: the lock wait can outlast the MCP server's abort, so an
            # armed row that fails here has a caller holding a receipt.
            _spawn_chat_terminal_report(
                won, name, task_execution_id, TaskExecutionStatus.FAILED, error,
            )
            if collaboration_activity_id:
                await activity_service.complete_activity(
                    activity_id=collaboration_activity_id,
                    status=ActivityState.FAILED, error=error,
                )
            raise ChatDispatchError(
                429, busy.detail,
                headers=_error_code_headers(TaskExecutionErrorCode.CAPACITY),
            )

        result = turn.result
        execution_id = result.execution_id or task_execution_id
        adopted_row = False
        if (
            getattr(getattr(result, "error_code", None), "value", None)
            == TaskExecutionErrorCode.TIMEOUT.value
        ):
            # The wait ran out. The row is the authority: a terminal that landed
            # meanwhile is used; a turn still running gets the /task receipt.
            from services.task_execution_service import result_from_execution_row

            # #4538: the wait is over for the caller; flip before the read.
            await asyncio.to_thread(
                caller_wake_service.caller_stopped_waiting, name, execution_id)
            row_result = result_from_execution_row(execution_id)
            if row_result is not None and row_result.status in _SYNC_BACKLOG_TERMINAL:
                result = row_result
                adopted_row = True
            else:
                receipt = {
                    "status": "queued_timeout",
                    "execution_id": execution_id,
                    "task_execution_id": execution_id,
                    "agent_name": name,
                    "message": (
                        f"Chat turn on agent '{name}' did not complete in time. "
                        f"Execution {execution_id} may still be running; poll "
                        f"GET /api/agents/{name}/executions/{execution_id}."
                    ),
                    "async_mode": True,
                    # ent#1102: the one /chat answer that is a receipt rather
                    # than the reply, so it carries the wake verdict too.
                    **_wake_on_ending_receipt(
                        x_source_agent, name, declined=_wake_declined(request),
                        no_return_path=no_return),
                }
                idempotency_service.complete(idem, execution_id, receipt)
                idem_done = True
                raise ChatDispatchError(504, receipt["message"])

        if result.status != TaskExecutionStatus.SUCCESS:
            await _close_chat_activities(
                chat_activity_id,
                collaboration_activity_id,
                activity_state_for_terminal(result.status),
                result.error if result.status == TaskExecutionStatus.FAILED else None,
            )
            if result.status in ("failed", "cancelled"):
                # _map_task_failure releases the claim itself; a second release
                # in the finally could drop a retry's fresh claim.
                idem_done = True
            _map_task_failure(name, result, idem=idem)
            # A non-terminal status here means the dispatch never resolved.
            raise ChatDispatchError(503, result.error or "Chat turn did not complete")

        real_uuid = _valid_claude_session_id(turn.real_uuid)
        if turn.real_uuid is not None and real_uuid is None:
            logger.warning(
                f"[Chat] Discarding malformed claude_session_id from pulled turn "
                f"(execution_id={execution_id})"
            )
        if real_uuid and real_uuid != cached_uuid and not isolated_session:
            db.set_chat_session_claude_id(session.id, real_uuid)

        execution_time_ms = int((datetime.utcnow() - start_time).total_seconds() * 1000)
        execution_log = _parse_execution_log(result.execution_log)
        metadata = (result.raw_response or {}).get("metadata") or {}
        compact_events = metadata.get("compact_events") or []
        response_text = result.response or ""
        # ent#279: scrub staged secrets before the chat_messages write.
        _staged = get_staged_values()
        if _staged:
            response_text = scrub_text(_staged, response_text)

        # #3380: a row adopted after the wait ran out may be one the watchdog
        # claimed, which already wrote this reply into the thread.
        from services.cleanup_service import recovered_reply_written

        assistant_message = None if (
            adopted_row and recovered_reply_written(execution_id)
        ) else db.add_chat_message(
            session_id=session.id,
            agent_name=name,
            user_id=current_user.id,
            user_email=user_email,
            role="assistant",
            content=response_text,
            fields=ChatMessageFields(
                cost=result.cost,
                context_used=result.context_used,
                context_max=result.context_max,
                tool_calls=result.execution_log,
                execution_time_ms=execution_time_ms,
                subscription_id=_chat_subscription_id,
            ),
        )
        await _close_chat_activities(
            chat_activity_id,
            collaboration_activity_id,
            ActivityState.COMPLETED,
            details={
                "related_chat_message_id": assistant_message.id if assistant_message else None,
                "execution_time_ms": execution_time_ms,
                "execution_id": execution_id,
            },
        )

        response_data = {
            "response": response_text,
            "execution_log": execution_log,
            "metadata": {
                "cost_usd": result.cost,
                "session_id": real_uuid,
                "compact_events": compact_events,
            },
            "session": {
                "context_tokens": result.context_used,
                "context_window": result.context_max or DEFAULT_CONTEXT_WINDOW,
            },
            "execution": {
                "id": execution.id,
                "task_execution_id": execution_id,
                "queue_status": queue_result,
                "was_queued": True,
                "compaction": _compaction_summary({"compact_events": compact_events}),
            },
        }
        idempotency_service.complete(idem, execution_id, response_data)
        idem_done = True
        return response_data
    finally:
        if not idem_done:
            idempotency_service.fail(idem)


# ===========================================================================
# /task dispatch lifecycle (#1483). NOTE: this service is NEVER a /task terminal
# applier — the sync-immediate and backlog paths delegate to
# task_execution_service.execute_task (the single applier). This section owns
# only the endpoint normalization + dispatch orchestration + chat-specific
# post-processing (RD1).
# ===========================================================================

_TaskDerivation = namedtuple(
    "_TaskDerivation", ["triggered_by", "is_self_task", "reserved_event_dispatch"]
)


_NO_INHERITED_CONTEXT = (None, None, None, None, None)


def _inherited_channel_context(
    request, *, current_user=None, x_source_agent=None
) -> tuple:
    """ent#224/ent#265: resolve the originating channel/thread + binding agent
    from the CALLER's execution — consumed at ROW CREATION time (D0).

    When agent A (answering in Slack/Telegram) delegates to agent B, B's row
    would carry no channel context and B's completion would have nowhere to go —
    that is exactly the reported failure. If the caller passes its own
    ``parent_execution_id`` we copy the destination down onto the CHILD ROW
    ITSELF, so B's terminal can report into A's thread. (The former
    ``run_async_task`` → ``execute_task(source_channel=…)`` threading was dead:
    ``execute_task`` writes channel columns only in its no-``execution_id``
    creation branch, and the /task path always pre-creates the row.)

    The 4th element is ``source_channel_agent`` (ent#265 D1): the agent whose
    channel binding owns the context — the parent's own binding agent when set,
    else the parent's agent name. Transitive across A→B→C, so the completion
    always delivers through the bot the user actually addressed. Returned only
    when the parent actually HAS ``source_channel`` — never a dangling agent
    pointer on a channel-less child.

    Provenance guard (ent#265 security): ``db.get_execution(parent_id)`` is a
    global lookup with no ownership check, and inheriting the context hands the
    child's terminal an outbound destination (someone else's chat) plus the bot
    token that reaches it — so the caller must own the parent context:
      * **agent-scoped principal** (``current_user.agent_name``) must BE the
        parent's executing agent;
      * **human principal** must be the parent agent's OWNER (or an admin);
      * **connector principal** (consumption-only, ent#46) never inherits.
    A failed guard means NO inheritance (info log) — fail-open to no-context,
    never to someone else's chat.

    Two deliberate choices, both load-bearing:

    * **The arm is selected by the AUTHENTICATED PRINCIPAL, never by the raw
      ``X-Source-Agent`` header.** The SELF-EXEC-001 spoof guard in
      ``derive_source_and_trigger`` only fires when ``current_user.agent_name``
      is set, so for a human caller the header is unvalidated client input
      (``routers/chat.py`` documents the identical trap for the resume-session
      IDOR). Keying the agent arm off the header let any human satisfy it by
      naming the parent's own agent — the row itself tells you that name — which
      turned the human arm into a no-op. ``x_source_agent`` is therefore
      logged, never trusted.
    * **The human arm is owner-or-admin (``can_user_share_agent``), not any
      accessor.** Posting into a channel chat is a proactive-send capability,
      and every other proactive surface is owner-gated (`OwnedAgentByName` for
      group sends) or per-recipient-consented (#321). A share recipient can
      already read the owner's execution ids (`GET /api/executions` is
      accessor-scoped), so an accessor arm would let them route a report into
      the owner's Telegram DM or group.

    Fail-open: any miss returns (None, None, None, None) and behaviour is
    unchanged.
    """
    parent_id = getattr(request, "parent_execution_id", None)
    if not parent_id:
        return _NO_INHERITED_CONTEXT
    try:
        from database import db

        parent = db.get_execution(parent_id)
        if parent is None:
            return _NO_INHERITED_CONTEXT
        parent_agent = getattr(parent, "agent_name", None)
        # --- Provenance guard (principal-selected arms) -------------------
        if current_user is None:
            logger.info(
                "[ent#265] channel-context inheritance refused: no caller "
                "principal to evaluate against parent execution %s",
                parent_id,
            )
            return _NO_INHERITED_CONTEXT
        if connector_service.is_connector_principal(current_user):
            logger.info(
                "[ent#265] channel-context inheritance refused: connector keys "
                "are consumption-only (parent execution %s)",
                parent_id,
            )
            return _NO_INHERITED_CONTEXT
        agent_principal = getattr(current_user, "agent_name", None)
        if agent_principal:
            if parent_agent != agent_principal:
                logger.info(
                    "[ent#265] channel-context inheritance refused: parent "
                    "execution %s belongs to '%s', caller agent is '%s' "
                    "(header claimed '%s')",
                    parent_id,
                    parent_agent,
                    agent_principal,
                    x_source_agent,
                )
                return _NO_INHERITED_CONTEXT
        elif not db.can_user_share_agent(current_user.username, parent_agent):
            logger.info(
                "[ent#265] channel-context inheritance refused: caller "
                "'%s' does not own parent agent '%s' (execution %s, header "
                "claimed '%s')",
                current_user.username,
                parent_agent,
                parent_id,
                x_source_agent,
            )
            return _NO_INHERITED_CONTEXT
        # --- The parent must be work that is STILL HAPPENING (ent#457 review) --
        #
        # Everything inherited below is read off `parent`, which the CALLER
        # names. So any check that compares two inherited values is a tautology:
        # the first version of this guard compared the inherited client against
        # the inherited session and could not fail, because both came from this
        # same row. That is the defect it was written to fix, one level up.
        #
        # The only thing here the caller does not choose is TIME. ent#265's
        # premise is that A delegates *during* a turn it is currently serving,
        # so a parent that has already finished is not that. Requiring `running`
        # removes "any historical execution of any client of this agent" from
        # the attack surface, which is what made the portal case reachable: an
        # agent shared with clients X and Y could cite any of X's past portal
        # turns while serving Y and file a report into X's thread.
        #
        # HONEST RESIDUAL: this does not make the portal leg airtight. If X has
        # a turn genuinely in flight at the same moment, A can still name it.
        # The window shrinks from "all history" to "a concurrent live turn",
        # which is a real narrowing and not a proof. Closing it properly needs
        # the child to learn its own client from something other than the
        # caller's argument — a trusted runtime injection of the executing
        # turn's identity, which is the #1084 `execution_id` work and is not
        # this change.
        parent_status = str(getattr(parent, "status", "") or "").lower()
        if parent_status != "running":
            logger.info(
                "[ent#457] channel-context inheritance refused: parent "
                "execution %s is '%s', not running — inheritance is for work "
                "delegated DURING a live turn, and an already-finished parent "
                "is how a past turn's destination gets reused",
                parent_id,
                parent_status or "unknown",
            )
            return _NO_INHERITED_CONTEXT

        src_channel = getattr(parent, "source_channel", None)
        if not src_channel:
            return _NO_INHERITED_CONTEXT
        return (
            src_channel,
            getattr(parent, "source_channel_chat_id", None),
            getattr(parent, "source_channel_thread", None),
            getattr(parent, "source_channel_agent", None) or parent_agent,
            # ent#457 review: the client the context belongs to, carried down
            # with it. The guard above establishes that the CALLER owns the
            # parent agent — it cannot establish which of that agent's clients
            # the work is for, and for the portal leg the destination is a
            # per-client thread. Falling back to the parent's own
            # `source_user_email` covers the root turn, whose row predates the
            # column being set by anything but the portal creation sites.
            getattr(parent, "source_channel_client", None)
            or getattr(parent, "source_user_email", None),
        )
    except Exception:  # noqa: BLE001 — never fail a dispatch over provenance
        return _NO_INHERITED_CONTEXT


async def run_async_task(
    agent_name: str,
    request: ParallelTaskRequest,
    execution_id: str,
    collaboration_activity_id: Optional[str],
    x_source_agent: Optional[str],
    user_id: Optional[int] = None,
    user_email: Optional[str] = None,
    subscription_id: Optional[str] = None,
    is_self_task: bool = False,
    self_task_activity_id: Optional[str] = None,
    images: Optional[list] = None,
    dispatch_gate_checked: bool = False,
    triggered_by_override: Optional[str] = None,
    expected_form: Optional[str] = None,
):
    """
    Async /task background wrapper (issue #95).

    Delegates the full execution lifecycle to TaskExecutionService (single path
    for slot / activity / sanitization / retry / release) and layers on the
    chat-endpoint-specific post-task side effects:
      - authenticated chat_session persistence (THINK-001)
      - chat_response_ready WebSocket broadcast
      - collaboration activity completion (agent-to-agent call)

    Caller (the async branch) has already pre-acquired the capacity slot so that
    429-at-capacity is returned synchronously. The service releases the slot in
    its finally block.
    """
    start_time = datetime.utcnow()
    task_service = get_task_execution_service()
    # #1578: a reserved agent.task.* dispatch persists triggered_by="event" (the
    # recursion-break sentinel); every other async task keeps the derived value.
    triggered_by = triggered_by_override or ("agent" if x_source_agent else "manual")

    # Outer try/finally so a sync long-poll waiter (issue #498) is always
    # signaled even if the post-task side effects below raise.
    result = None
    chat_session_id = None
    # ent#265 (D0): inherited channel context is persisted at ROW CREATION
    # (create_task_execution_and_activities) — threading it into execute_task
    # here was dead code, because the pre-created execution_id skips the
    # creation branch that writes the channel columns.
    try:
        result = await task_service.execute_task(
            agent_name=agent_name,
            message=request.message,
            triggered_by=triggered_by,
            source_user_id=user_id,
            source_user_email=user_email,
            source_agent_name=x_source_agent,
            model=request.model,
            timeout_seconds=request.timeout_seconds,
            resume_session_id=request.resume_session_id,
            allowed_tools=request.allowed_tools,
            system_prompt=request.system_prompt,
            execution_id=execution_id,
            subscription_id=subscription_id,
            parent_activity_id=collaboration_activity_id,
            extra_activity_details={
                "parallel_mode": True,
                "async_mode": True,
                "model": request.model,
                "timeout_seconds": request.timeout_seconds,
            },
            slot_already_held=True,  # Router pre-acquired to preserve 429-upfront contract
            images=images or [],
            dispatch_gate_checked=dispatch_gate_checked,  # #526: True when router gated at acquire()
            # ent#751: every caller of run_async_task (the /task async path and the
            # backlog drain) is downstream of the /task admission seam's skill gate,
            # and every enqueue into the backlog happens after a gate check.
            gate_checked=True,
            max_turns=request.max_turns,  # #2328: the caller's per-task turn cap
            expected_form=expected_form,  # #1512: an approved run's frozen form
        )

        execution_time_ms = int((datetime.utcnow() - start_time).total_seconds() * 1000)

        chat_session_id = await run_post_turn_delivery(
            agent_name=agent_name,
            request=request,
            result=result,
            execution_id=execution_id,
            collaboration_activity_id=collaboration_activity_id,
            user_id=user_id,
            user_email=user_email,
            subscription_id=subscription_id,
            is_self_task=is_self_task,
            self_task_activity_id=self_task_activity_id,
            execution_time_ms=execution_time_ms,
        )

        logger.info(
            f"[Task Async] Completed background task for agent '{agent_name}', "
            f"execution_id={execution_id}, status={result.status}"
        )
    finally:
        # Issue #498: signal any sync HTTP caller waiting on this execution.
        # No-op when no waiter is registered (the common async path).
        signal_sync_waiter(execution_id, result, chat_session_id)


async def run_post_turn_delivery(
    *,
    agent_name,
    request,
    result,
    execution_id,
    collaboration_activity_id,
    user_id,
    user_email,
    subscription_id,
    is_self_task,
    self_task_activity_id,
    execution_time_ms,
):
    """Apply what the caller asked to happen with a finished turn's result:
    chat-session persistence, collaboration-activity completion, self-task
    finalisation. Each step is guarded and self-isolating (see the helpers).
    Returns the chat_session_id the turn was saved to, or None.

    #2329: the push path (`run_async_task`) and the pull sink
    (`pull_coordination_service.apply_task_result`) both call this, so a pulled
    turn honours the same delivery settings as a pushed one. Driven by the
    request's settings only, never by the trigger.
    """
    chat_session_id = await chat_persistence_service.persist_and_broadcast_chat_session(
        agent_name=agent_name,
        request=request,
        result=result,
        execution_id=execution_id,
        user_id=user_id,
        user_email=user_email,
        subscription_id=subscription_id,
        execution_time_ms=execution_time_ms,
    )
    await complete_collaboration_activity(
        collaboration_activity_id,
        result,
        execution_id,
        execution_time_ms,
    )
    await finalize_self_task(
        is_self_task=is_self_task,
        self_task_activity_id=self_task_activity_id,
        agent_name=agent_name,
        request=request,
        result=result,
        execution_id=execution_id,
        user_id=user_id,
        user_email=user_email,
        execution_time_ms=execution_time_ms,
    )
    return chat_session_id


async def complete_collaboration_activity(
    collaboration_activity_id,
    result,
    execution_id,
    execution_time_ms,
):
    """Post-task block 2: complete the agent-to-agent collaboration activity.
    No-op when there is no collaboration activity; self-isolating on error."""
    if not collaboration_activity_id:
        return
    try:
        await activity_service.complete_activity(
            activity_id=collaboration_activity_id,
            # #1332: a cancelled collaboration turn reads as CANCELLED, not FAILED.
            status=activity_state_for_terminal(result.status),
            details={
                "response_length": len(result.response or ""),
                "execution_time_ms": execution_time_ms,
                "execution_id": execution_id,
            },
            error=(
                result.error if result.status == TaskExecutionStatus.FAILED else None
            ),
        )
    except Exception as e:
        logger.warning(f"[Task Async] collaboration activity completion failed: {e}")


async def finalize_self_task(
    *,
    is_self_task,
    self_task_activity_id,
    agent_name: str,
    request,
    result,
    execution_id,
    user_id,
    user_email,
    execution_time_ms,
):
    """Post-task block 3 (SELF-EXEC-001): complete the self-task activity,
    inject the result into the originating chat session when requested, and
    broadcast the completion event. No-op unless this is a self-task. Kept WHOLE
    (RD9): its shared activity_status/result must not fracture across modules."""
    if not (is_self_task and self_task_activity_id):
        return

    # #1332: a cancelled self-task turn reads as CANCELLED, not FAILED.
    activity_status = activity_state_for_terminal(result.status)

    # Complete the self-task activity
    try:
        await activity_service.complete_activity(
            activity_id=self_task_activity_id,
            status=activity_status,
            details={
                "response_length": len(result.response or ""),
                "execution_time_ms": execution_time_ms,
                "execution_id": execution_id,
                "inject_result": request.inject_result,
            },
            error=(
                result.error if result.status == TaskExecutionStatus.FAILED else None
            ),
        )
    except Exception as e:
        logger.warning(f"[Task Async] self-task activity completion failed: {e}")

    # Inject result into chat session if requested
    if (
        request.inject_result
        and request.chat_session_id
        and result.status == TaskExecutionStatus.SUCCESS
    ):
        try:
            # Validate session exists and belongs to user
            session = db.get_chat_session(request.chat_session_id)
            if session and session.user_id == user_id:
                # Add self-task result as a chat message
                db.add_chat_message(
                    session_id=request.chat_session_id,
                    agent_name=agent_name,
                    user_id=user_id,
                    user_email=user_email or "",
                    role="assistant",
                    content=result.response or "",
                    fields=ChatMessageFields(
                        cost=result.cost,
                        context_used=result.context_used,
                        context_max=result.context_max,
                        execution_time_ms=execution_time_ms,
                        source="self_task",  # Mark as self-task result
                    ),
                )
                logger.info(
                    f"[Self-Task] Injected result into chat session {request.chat_session_id}"
                )
            else:
                logger.warning(
                    f"[Self-Task] Cannot inject result: session {request.chat_session_id} not found or not owned by user"
                )
        except Exception as e:
            logger.warning(
                f"[Self-Task] Failed to inject result into chat session: {e}"
            )

    # Broadcast self-task completion event
    if _websocket_manager:
        try:
            await _websocket_manager.broadcast(
                json.dumps(
                    {
                        "type": "agent_activity",
                        "agent_name": agent_name,
                        "activity_type": "self_task",
                        # #1332: mirror the activity DB state (cancelled stays cancelled)
                        # so the WS event and the persisted row never disagree.
                        "activity_state": activity_status.value,
                        "timestamp": utc_now_iso(),
                        # trinity-enterprise#1856: a trigger. The answer, its
                        # cost and its duration are read from the execution.
                        # It names the row's trigger: an event without one
                        # sends no id (`event_bus.thin_event`).
                        "details": {
                            "execution_id": execution_id,
                            "triggered_by": "self_task",
                        },
                    }
                )
            )
        except Exception as e:
            logger.warning(f"[Self-Task] WebSocket broadcast failed: {e}")


def derive_source_and_trigger(
    *, name, x_source_agent, x_via_mcp, x_event_trigger, x_internal_secret, current_user
) -> "_TaskDerivation":
    """SELF-EXEC-001 spoof guard (403), self-task detection, triggered_by
    derivation, and the #1578 reserved-event tag (internal-secret gated, C-003).
    HTTP-free — the spoof guard raises ChatDispatchError(403).

    ent#614: the router now resolves ``x_source_agent`` through
    ``dependencies.resolve_source_agent`` before this runs, so the value here is
    an agent key's own name, the event loopback's vouched name, or None — and a
    non-agent principal's header was already refused with a 403. The guard
    below is kept as belt-and-braces for a caller that bypasses the router
    (the same shape as ``reject_agent_principal`` under ``require_admin``)."""
    # SELF-EXEC-001: verify X-Source-Agent matches the MCP key's agent scope.
    if x_source_agent and current_user.agent_name:
        if x_source_agent != current_user.agent_name:
            raise ChatDispatchError(
                403,
                f"Source agent header '{x_source_agent}' doesn't match API key scope '{current_user.agent_name}'",
            )

    is_self_task = x_source_agent is not None and x_source_agent == name

    if x_source_agent:
        triggered_by = "self_task" if is_self_task else "agent"
    elif x_via_mcp:
        triggered_by = "mcp"
    else:
        triggered_by = "manual"

    # #1578 recursion-break: honored ONLY with a valid backend-internal secret.
    reserved_event_dispatch = (
        x_event_trigger == RESERVED_EVENT_TRIGGER_HEADER_VALUE
        and verify_internal_dispatch_secret(x_internal_secret)
    )
    if reserved_event_dispatch:
        triggered_by = RESERVED_EVENT_TRIGGER

    return _TaskDerivation(
        triggered_by=triggered_by,
        is_self_task=is_self_task,
        reserved_event_dispatch=reserved_event_dispatch,
    )


async def process_task_file_uploads(*, request, name, container, current_user) -> list:
    """(#364) File upload processing before the async/sync fork. Mutates
    request.message with the file block; returns the decoded image data. Raises
    ChatDispatchError(502) when ALL writes fail — and, matching the original,
    does NOT touch the idempotency claim on that path (RD11; the caller has
    already begun the claim, which is intentionally left in place)."""
    image_data: list = []
    if request.files:
        uploader = current_user.email or current_user.username
        raw_files = [
            {
                "name": f.name,
                "mimetype": f.mimetype,
                "size": f.size,
                "data": decode_web_file(f.dict()),
                "id": f"f{i}",
            }
            for i, f in enumerate(request.files)
        ]
        file_descs, _upload_dir, all_writes_failed, image_data = (
            await process_file_uploads(
                raw_files=raw_files,
                agent_name=name,
                container=container,
                session_id=str(current_user.id),
                uploader=uploader,
                source="web",
                max_files=WEB_MAX_FILES,
                max_file_size=WEB_MAX_FILE_SIZE,
                max_image_size=WEB_MAX_IMAGE_SIZE,
                max_total_image_size=WEB_MAX_TOTAL_IMAGE_SIZE,
            )
        )
        if all_writes_failed:
            raise ChatDispatchError(
                502, "File upload failed: could not write to agent workspace."
            )
        if file_descs:
            file_block = "\n".join(file_descs)
            request.message = f"{request.message}\n\n{file_block}"
    return image_data


async def create_task_execution_and_activities(
    *,
    request,
    name: str,
    current_user,
    x_source_agent,
    triggered_by,
    is_self_task,
    idem,
    chain_depth=None,
    wake_terms=None,
):
    """Create the execution record (#95/#96), attach the idempotency claim, and
    track the collaboration / self-task activity (mirrors the /chat pattern).
    Returns (execution_id, subscription_id, collaboration_activity_id,
    self_task_activity_id).

    ``wake_terms`` (#4538, ``caller_wake_service.call_terms``) is what the call
    said about its own wake. It is kept for the new row before anything can run
    it, and only for an agent's call to another agent: nobody else is woken."""
    # SUB-004: subscription snapshot at creation time (best-effort).
    try:
        subscription_id = db.get_agent_subscription_id(name)
    except Exception:
        subscription_id = None

    # ent#224/ent#265 (D0): resolve inherited channel context HERE, at the
    # single row-creation point both the async and sync /task branches route
    # through, and persist it on the row itself. The provenance guard evaluates
    # the AUTHENTICATED principal (current_user) — x_source_agent is passed for
    # logging only, because for a human caller it is unvalidated client input.
    src_channel, src_chat_id, src_thread, src_channel_agent, src_channel_client = (
        _inherited_channel_context(
            request,
            current_user=current_user,
            x_source_agent=x_source_agent,
        )
    )

    execution = db.create_task_execution(
        agent_name=name,
        message=request.message,
        triggered_by=triggered_by,
        fields=TaskExecutionFields(
            source_user_id=turn_tier_service.turn_origin_user_id(db, current_user),
            source_user_email=turn_tier_service.turn_origin_email(db, current_user, recorded_email(current_user)),
            source_agent_name=x_source_agent,
            source_mcp_key_id=getattr(current_user, "mcp_key_id", None),
            source_mcp_key_name=getattr(current_user, "mcp_key_name", None),
            model_used=request.model,
            subscription_id=subscription_id,
            source_channel=src_channel,
            source_channel_chat_id=src_chat_id,
            source_channel_thread=src_thread,
            source_channel_agent=src_channel_agent,
            source_channel_client=src_channel_client,
            # #2806: stamped once here; a backlog-queued row keeps it when drained.
            chain_depth=chain_depth,
            run_context=dispatch_admission_service.run_context_of(current_user),
            # ent#1225: the caller's running turn, which this run's wake continues.
            continues_execution_id=turn_tier_service.turn_origin_execution_id(db, current_user),
        ),
    )
    execution_id = execution.id if execution else None
    # ent#1105: an edition may attribute this execution to a project (inert in OSS).
    execution_attribution.record_row(
        execution, principal=current_user,
        requested_project_id=getattr(request, "project_id", None))
    idempotency_service.attach_execution(idem, execution_id)
    wake_declined = False
    if wake_terms and x_source_agent and not is_self_task:
        await asyncio.to_thread(
            caller_wake_service.record_call_terms, name, execution_id, wake_terms)
        wake_declined = wake_terms.get("declined") is True

    collaboration_activity_id = None
    self_task_activity_id = None
    if x_source_agent:
        if is_self_task:
            self_task_activity_id = await activity_service.track_activity(
                agent_name=name,  # Activity belongs to the agent running the self-task
                activity_type=ActivityType.SELF_TASK,
                user_id=current_user.id,
                triggered_by="self_task",
                related_execution_id=execution_id,
                details={
                    "agent_name": name,
                    "action": "self_task",
                    "message_preview": request.message[:100],
                    "execution_id": execution_id,
                    "parallel_mode": True,
                    "inject_result": request.inject_result,
                    "chat_session_id": request.chat_session_id,
                },
            )
            if _websocket_manager:
                await _websocket_manager.broadcast(
                    json.dumps(
                        {
                            "type": "agent_activity",
                            "agent_name": name,
                            "activity_type": "self_task",
                            "activity_state": "started",
                            "timestamp": utc_now_iso(),
                            # trinity-enterprise#1856: a trigger, never the prompt.
                            "details": {
                                "execution_id": execution_id,
                                "triggered_by": "self_task",
                            },
                        }
                    )
                )
        else:
            await broadcast_collaboration_event(
                source_agent=x_source_agent, target_agent=name, action="parallel_task"
            )
            collaboration_activity_id = await activity_service.track_activity(
                agent_name=x_source_agent,  # Activity belongs to source agent (the caller)
                activity_type=ActivityType.AGENT_COLLABORATION,
                user_id=current_user.id,
                triggered_by="agent",
                related_execution_id=execution_id,
                details={
                    "source_agent": x_source_agent,
                    "target_agent": name,
                    "action": "parallel_task",
                    "message_preview": request.message[:100],
                    "execution_id": execution_id,
                    "parallel_mode": True,
                    # #4538: the caller declined this run's wake.
                    **({"wake": "declined"} if wake_declined else {}),
                },
            )

    return (
        execution_id,
        subscription_id,
        collaboration_activity_id,
        self_task_activity_id,
    )


def _circuit_open_dispatch_error(name, execution_id, exc) -> ChatDispatchError:
    """Byte-identical mirror of routers.chat._raise_circuit_open_503, but returns
    the domain error instead of raising HTTP — closes the pre-created row FAILED
    (the /task path has a row) then builds the 503 + X-Circuit-Open/Retry-After.
    The router's _raise_circuit_open_503 is used ONLY on /chat (no row), so the
    FAILED-write is never double-written (RD-E12)."""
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
    return ChatDispatchError(
        503,
        {"error": "circuit_open", "retry_after_seconds": retry_after},
        headers={"X-Circuit-Open": "true", "Retry-After": str(retry_after)},
    )


def _ephemeral_dispatch_error(name, execution_id, exc) -> ChatDispatchError:
    """Byte-identical mirror of routers.chat._raise_ephemeral_exhausted_410 (with
    the /task row FAILED-write)."""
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
    return ChatDispatchError(
        410,
        {
            "error": f"Ephemeral agent '{name}' budget is spent ({exc.reason}); it is being discarded.",
            "code": "ephemeral_budget_exhausted",
        },
    )


def _queue_wait_fields(
    agent_name: str, execution_id: str, *, pull: Optional[bool] = None
) -> dict:
    """The three queue-wait keys both receipts carry (#4257).

    `queued_at` (when the row was admitted), `queue_position` (how many of this
    agent's queued rows sit ahead of it, head = 0) and `wait_reason` (which of
    the five states it is in — see `queue_stall_service.WAIT_REASONS`).

    Best-effort by design: this runs on the dispatch path, and a receipt that
    is already correct must not fail because a diagnostic read did. Any error
    degrades to `None`/absent rather than raising, and the row itself stays the
    source of truth either way.
    """
    out: dict = {"queued_at": None, "queue_position": None, "wait_reason": None}
    try:
        from database import db
        from services import queue_stall_service, settings_service
        from services.pull_pilot import is_pull_pilot_agent

        row = db.get_execution(execution_id)
        queued_at = getattr(row, "queued_at", None) if row is not None else None
        out["queued_at"] = queued_at
        out["queue_position"] = db.count_queued_ahead(
            agent_name, queued_at, execution_id
        )
        is_pilot = is_pull_pilot_agent(agent_name) if pull is None else bool(pull)
        leased = 0
        if is_pilot:
            leased = int(db.count_active_leased_by_agent([agent_name]).get(agent_name, 0))
        max_parallel = int(settings_service.get_effective_max_parallel_tasks(agent_name))
        out["wait_reason"] = queue_stall_service.classify_wait(
            is_pilot=is_pilot,
            leased_running=leased,
            max_parallel=max_parallel,
            # On a push agent, reaching `queued_persistent` IS the slot meter
            # refusing admission a moment ago, so this row is `capacity` by
            # construction. (The monitor reads the same agent differently 60 s
            # later: a row STILL queued then is a drain that has not landed.
            # Both are true of the same row at different instants.) The
            # physical lease count is the pilot term and is 0 for a push row
            # by construction, so it must not be the push answer.
            slot_free=False,
        )
    except Exception:  # noqa: BLE001 — a diagnostic never breaks a receipt
        logger.debug(
            "[#4257] could not read queue wait fields for %s", execution_id,
            exc_info=True,
        )
    return out


async def _acquire_task_capacity(
    *,
    mode_label,
    name,
    request,
    execution_id,
    triggered_by,
    collaboration_activity_id,
    is_self_task,
    self_task_activity_id,
    user_id,
    user_email,
    subscription_id,
    x_source_agent,
    idem,
    script_door=False,
):
    """Pre-acquire the /task capacity slot (queue_persistent overflow) shared by
    the async and sync branches. On a deny it releases the idempotency claim and
    raises a ChatDispatchError (429 capacity-full / 503 circuit / 410 ephemeral).
    Returns (cap_result, effective_timeout).

    ``script_door`` (#1512, trinity#5252 review item 3): a pull pilot's script
    call (`script_playbook_service.pilot_door_form`). It takes a push slot with
    ``reject`` and no overflow, as the runner itself does — never the worker's
    queue, which would hand the call to the model."""
    capacity = get_capacity_manager()
    max_parallel_tasks = db.get_max_parallel_tasks(name)
    cb_enabled = dispatch_breaker_active(name)  # #526: combined global + per-agent gate
    effective_timeout = request.timeout_seconds
    if effective_timeout is None:
        effective_timeout = db.get_execution_timeout(name)

    # An if/else over two literals, not a ternary, so the producer census in
    # test_2048_pull_pilot_reach.py still reads this module's policies.
    if script_door:
        overflow_policy = "reject"
    else:
        overflow_policy = "queue_persistent"
    try:
        cap_result = await capacity.acquire(
            agent_name=name,
            execution_id=execution_id or f"temp-{datetime.utcnow().timestamp()}",
            max_concurrent=max_parallel_tasks,
            message_preview=request.message[:100] if request.message else "",
            timeout_seconds=effective_timeout,
            overflow_policy=overflow_policy,
            breaker_enabled=cb_enabled,
            overflow_payload=None if script_door else PersistentTaskPayload(
                request=request,
                effective_timeout=effective_timeout,
                user_id=user_id,
                user_email=user_email,
                subscription_id=subscription_id,
                x_source_agent=x_source_agent,
                triggered_by=triggered_by,
                collaboration_activity_id=collaboration_activity_id,
                is_self_task=is_self_task,
                self_task_activity_id=self_task_activity_id,
            ),
        )
    except CapacityFull:
        # Both capacity AND backlog are full — surface 429 with prior shape.
        if execution_id:
            db.update_execution_status(
                execution_id=execution_id,
                status=TaskExecutionStatus.FAILED,
                result=ExecutionResult(
                    error=(
                        f"Agent at capacity ({max_parallel_tasks}/{max_parallel_tasks} parallel tasks running)"
                        + ("" if script_door else " and backlog is full")
                    ),
                ),
            )
        idempotency_service.fail(idem)
        raise ChatDispatchError(
            429,
            (
                f"Agent '{name}' is at capacity ({max_parallel_tasks} parallel tasks)"
                + ("" if script_door else " and its backlog is full")
                + ". Try again later."
            ),
            headers=_error_code_headers(TaskExecutionErrorCode.CAPACITY),  # #2919
        )
    except CircuitOpen as e:
        # #526: dispatch breaker open — raised before the queue_persistent enqueue.
        logger.warning(
            f"[{mode_label}] Agent '{name}' dispatch circuit open, rejecting"
        )
        idempotency_service.fail(idem)
        raise _circuit_open_dispatch_error(name, execution_id, e)
    except EphemeralBudgetExhausted as e:
        # trinity-enterprise#69: ghost budget spent — 410, no enqueue.
        idempotency_service.fail(idem)
        raise _ephemeral_dispatch_error(name, execution_id, e)

    return cap_result, effective_timeout


# #2661: the statuses a sync backlog long-poll may reconstruct a result from
# (the ones a row cannot leave). `TaskExecutionStatus` is a str-Enum, so the
# stored string `db.get_execution` returns compares equal to the member.
_SYNC_BACKLOG_TERMINAL = (
    TaskExecutionStatus.SUCCESS,
    TaskExecutionStatus.FAILED,
    TaskExecutionStatus.CANCELLED,
    TaskExecutionStatus.SKIPPED,
)


# #3993: a terminal failure stored as the idempotency snapshot. A turn limit is
# deterministic (#3988), so a replay of the same key must answer the same 422
# rather than run the task again. Neither receipt-shaped (#3245 never reclaims
# it) nor a success body: the routers' replay branches re-raise it.
_STORED_ERROR_KEY = "stored_error"


def _stored_error_snapshot(result, status_code: int) -> dict:
    code = getattr(result, "error_code", None)
    return {_STORED_ERROR_KEY: {
        "status_code": status_code,
        "detail": result.error,
        "error_code": getattr(code, "value", code),
    }}


def stored_error(snapshot) -> Optional[dict]:
    """The stored terminal error a replay must re-raise, or None (#3993)."""
    if not isinstance(snapshot, dict):
        return None
    stored = snapshot.get(_STORED_ERROR_KEY)
    if not isinstance(stored, dict) or not isinstance(stored.get("status_code"), int):
        return None
    return stored


def _map_task_failure(name, result, *, idem):
    """Shared /task failure translation (#679): a non-success terminal maps to
    422 (turn limit, #3988) / 429 (at-capacity) / 504 (timed out) / 400 (model
    refused, #3012) / 403 (turn refused, ent#926) / 502 (turn check
    unavailable, ent#978) / 503. Raises ChatDispatchError.

    #3988: the turn limit answers 422 — the agent's own status — and always
    carries ``X-Trinity-Error-Code: max_turns``, which is what tells it apart
    from the 422 this route already answers for invalid input (#2806).

    #3993: a turn limit completes the claim with the stored 422 instead; every
    other failure releases it.

    #2661: releases the idempotency claim before raising. Both sync branches
    call this AFTER `begin()` and BEFORE `complete()`, and nothing else covered
    the raising path — so every failed/cancelled/timed-out sync `/task` left its
    claim `in_flight` for the full 24h TTL. The user-visible effect was the
    inverse of what idempotency is for: a legitimate retry of the same message
    answered 409 for a day against a task that had died minutes earlier, while
    the ONLY way to get through was to reword the message — which derives a
    different key and dispatches a genuine duplicate.

    `idem` is keyword-only and REQUIRED, not defaulted: a default would let a
    third call site be added later that silently reintroduces the wedge, and the
    wedge is invisible until someone retries a full day later.
    """
    if result.status in ("failed", "cancelled"):
        # #2889: the producer-side code. The backlog-reconstruct path reads it
        # from the row's `[code]` prefix (#3114); a row with no prefix has none,
        # and the at-capacity branch below fills `capacity` (#2919).
        code_headers = _error_code_headers(getattr(result, "error_code", None))
        if getattr(getattr(result, "error_code", None), "value", None) == (
            TaskExecutionErrorCode.MAX_TURNS.value
        ):
            # #3993: terminal, not released. A retry of the same key would burn
            # a full turn budget on the same failure, so the claim completes
            # with the 422 and a replay answers it without running again.
            idempotency_service.complete(
                idem, getattr(result, "execution_id", None), _stored_error_snapshot(result, 422))
            # #3988: checked before the prose matches below — the detail carries
            # the CLI's raw text, and a "timed out" in it would answer 504, which
            # the MCP client reads as its own wait running out.
            raise ChatDispatchError(422, result.error, headers=code_headers)
        idempotency_service.fail(idem)
        words = failure_words(result)  # #1512: never a script's own output
        if "at capacity" in words or getattr(
            getattr(result, "error_code", None), "value", None
        ) == TaskExecutionErrorCode.CAPACITY.value:
            # #2919: the capacity rejection carries no code, so `capacity`
            # fills the ABSENT one. A code the result already carries is the
            # producer's structured verdict on a turn that ran (e.g. #2638
            # `billing`) and wins over this substring match on its prose.
            raise ChatDispatchError(
                429, f"Agent '{name}' is at capacity. Try again later.",
                headers=code_headers or _error_code_headers(TaskExecutionErrorCode.CAPACITY),
            )
        elif "timed out" in words:
            # #4891: the run exists (failed, transcript kept), so the answer
            # names it; without the id the caller had no handle to read it by.
            # Still a plain string with "timed out" in it, as readers expect.
            _eid = getattr(result, "execution_id", None)
            _detail = (f"{result.error} (execution {_eid})"
                       if isinstance(_eid, str) and _eid else result.error)
            raise ChatDispatchError(504, _detail, headers=code_headers)
        elif getattr(getattr(result, "error_code", None), "value", None) == (
            TaskExecutionErrorCode.MODEL_SOURCE_REFUSED.value
        ):
            # trinity-enterprise#1597: same 400 as the /chat path.
            raise ChatDispatchError(
                400, model_source_provider.refusal_sentence(result.error or ""),
                headers=code_headers)
        elif getattr(getattr(result, "error_code", None), "value", None) == (
            TaskExecutionErrorCode.MODEL_UNSUPPORTED.value
        ):
            # #3012: same 400 as the /chat path — a refused model is not an
            # unavailable agent, and a caller must not wait-and-retry it.
            raise ChatDispatchError(400, result.error, headers=code_headers)
        elif getattr(getattr(result, "error_code", None), "value", None) == (
            TaskExecutionErrorCode.TURN_REFUSED.value
        ):
            # ent#926: same 403 as the /chat path — a refusal, never retried.
            raise ChatDispatchError(403, result.error, headers=code_headers)
        elif getattr(getattr(result, "error_code", None), "value", None) == (
            TaskExecutionErrorCode.TURN_CHECK_UNAVAILABLE.value
        ):
            # ent#978: same 502 and words as the /chat path — the turn did not start.
            raise ChatDispatchError(502, TURN_CHECK_UNAVAILABLE_MESSAGE, headers=code_headers)
        else:
            raise ChatDispatchError(
                503,
                result.error or "Failed to execute task. The agent may be unavailable.",
                headers=code_headers,
            )


def _wake_declined(request) -> bool:
    """#4538: the call itself declined its wake. Only a real ``False`` does."""
    return getattr(request, "wake", None) is False


def _no_return_path(current_user, x_source_agent, target_name) -> bool:
    """#4818: whether the turn this call came from has no way to hear of
    anything after it ends (``caller_wake_service.no_return_path``), read off
    the same link the callee row records. False with no agent caller or on a
    self-call, which are woken by nobody anyway. Database reads: call it
    through a thread, once per dispatch, and hand the one answer to both the
    call terms and the receipt — two reads could disagree."""
    if not x_source_agent or x_source_agent == target_name:
        return False
    try:
        link = turn_tier_service.turn_origin_execution_id(db, current_user)
    except Exception:  # noqa: BLE001 — unknown is the old receipt and wake
        return False
    return caller_wake_service.no_return_path(x_source_agent, link)


def _wake_on_ending_receipt(x_source_agent, target_name, *, declined=False,
                            no_return_path=False) -> dict:
    """ent#1102: what a RECEIPT tells the delegating caller about its wake.

    A receipt is the one answer that is not the answer, so it is the moment the
    caller decides whether to arm a reminder or simply end its turn. That choice
    needs the policy, and only the backend can read it — the MCP client cannot
    see the per-agent tri-state or the instance default. So the dispatch answer
    carries the verdict and the layer that made it, in the SAME
    ``{effective, source}`` shape ``GET /agent-info`` already publishes, so one
    vocabulary covers the receipt, the audit row and the agent's own read.

    Returns ``{}`` — no claim at all — when there is nobody to wake (a human's
    call) or the caller IS the callee: ``resolveWake`` on the client already
    stands those down by itself, and a field that contradicted it would be
    worse than silence. A policy that cannot be read is also silence rather
    than a promise: ``resolve`` already fails closed, and a receipt that says
    ``on_ending`` and then goes quiet costs exactly what ent#1102 removed.

    ``declined`` (#4538): the call said ``wake: false``. That is its own layer,
    ``source: "call"``, answered before the policy is read: the receipt
    confirms the caller's choice whatever the owner's switch says.

    ``no_return_path`` (#4818): the call came from a turn whose caller nothing
    reaches after the turn (a public-link visitor, a paid or an inbound A2A
    call), and its wake is not run. Its own layer, ``source: "conversation"``,
    answered after the caller's own decline and before the policy: with the
    switch off the agent must still read the result in its turn rather than
    set a reminder whose turn cannot reach the visitor either.
    """
    if not x_source_agent or x_source_agent == target_name:
        return {}
    if declined:
        return {"wake_on_ending": {"effective": False, "source": "call"}}
    if no_return_path:
        return {"wake_on_ending": {"effective": False, "source": "conversation"}}
    try:
        verdict = wake_policy.resolve(x_source_agent)
    except Exception:  # noqa: BLE001 — a receipt never fails over its own footnote
        logger.warning(
            "[ent#1102] wake policy unreadable for caller '%s'; receipt stays silent",
            x_source_agent,
        )
        return {}
    return {"wake_on_ending": {"effective": verdict.enabled, "source": verdict.source}}


async def _dispatch_async(
    *,
    request,
    name,
    current_user,
    execution_id,
    subscription_id,
    collaboration_activity_id,
    self_task_activity_id,
    is_self_task,
    triggered_by,
    reserved_event_dispatch,
    image_data,
    idem,
    x_source_agent,
    no_return_path=False,
):
    """Async branch (#95): pre-acquire capacity, then either report queued-202 or
    spawn the background task and report accepted-202."""
    script_form = await script_playbook_service.pilot_door_form(
        name, request.message, triggered_by=triggered_by)
    cap_result, _effective_timeout = await _acquire_task_capacity(
        mode_label="Task Async",
        name=name,
        request=request,
        execution_id=execution_id,
        triggered_by=triggered_by,
        collaboration_activity_id=collaboration_activity_id,
        is_self_task=is_self_task,
        self_task_activity_id=self_task_activity_id,
        user_id=current_user.id,
        user_email=recorded_email(current_user),
        subscription_id=subscription_id,
        x_source_agent=x_source_agent,
        idem=idem,
        script_door=script_form is not None,
    )

    if cap_result.state == "queued_persistent":
        # #3625: on a pull pilot the queue is the only route, so "queued" says
        # nothing about load. Reserve "at capacity" for a push overflow.
        if cap_result.pull:
            logger.info(
                f"[Task Async] Agent '{name}' (pull) — execution {execution_id} "
                f"queued for worker claim"
            )
            queued_message = (
                f"Task queued for the worker pool of agent '{name}'. Poll GET "
                f"/api/agents/{name}/executions/{execution_id} for results."
            )
        else:
            logger.info(
                f"[Task Async] Agent '{name}' at capacity — execution {execution_id} queued to backlog"
            )
            queued_message = (
                f"Agent at capacity; task queued. Poll GET "
                f"/api/agents/{name}/executions/{execution_id} for results."
            )
        _queued_payload = {
            "status": "queued",
            "execution_id": execution_id,
            "agent_name": name,
            "message": queued_message,
            "async_mode": True,
            # #4257: a receipt that only says "queued" leaves the caller no way
            # to tell a first-poll start from a wait that will not end. These
            # three answer "how deep, since when, and waiting on what".
            **_queue_wait_fields(name, execution_id, pull=cap_result.pull),
            # ent#1102: a queued receipt is a receipt — the caller needs the
            # wake verdict here exactly as it does on `accepted`.
            **_wake_on_ending_receipt(x_source_agent, name, declined=_wake_declined(request),
                                      no_return_path=no_return_path),
        }
        idempotency_service.complete(idem, execution_id, _queued_payload)
        return _queued_payload

    # Issue #279: done callback surfaces unhandled BG task exceptions.
    def _on_task_done(task: asyncio.Task):
        if task.cancelled():
            logger.warning(
                f"[Task Async] Background task cancelled for agent '{name}', execution_id={execution_id}"
            )
        elif exc := task.exception():
            logger.error(
                f"[Task Async] Unhandled exception in background task for agent '{name}', execution_id={execution_id}: {exc}"
            )

    bg_task = asyncio.create_task(
        run_async_task(
            agent_name=name,
            request=request,
            execution_id=execution_id,
            collaboration_activity_id=collaboration_activity_id,
            x_source_agent=x_source_agent,
            user_id=current_user.id,
            user_email=recorded_email(current_user),
            subscription_id=subscription_id,
            is_self_task=is_self_task,
            self_task_activity_id=self_task_activity_id,
            images=image_data,
            dispatch_gate_checked=True,  # #526: router already gated at acquire()
            triggered_by_override=(
                RESERVED_EVENT_TRIGGER if reserved_event_dispatch else None
            ),  # #1578 recursion-break
            expected_form=script_form,  # #1512: a pilot's script call, frozen at its door
        )
    )
    bg_task.add_done_callback(_on_task_done)

    logger.info(
        f"[Task Async] Started background task for agent '{name}', execution_id={execution_id}"
    )
    _accepted_payload = {
        "status": "accepted",
        "execution_id": execution_id,
        "agent_name": name,
        "message": "Task accepted. Poll GET /api/agents/{name}/executions/{execution_id} for results.",
        "async_mode": True,
        # ent#1102: whether a turn is coming when this run ends, and which
        # layer decided. Absent when there is no caller to wake.
        **_wake_on_ending_receipt(x_source_agent, name, declined=_wake_declined(request),
                                  no_return_path=no_return_path),
    }
    idempotency_service.complete(idem, execution_id, _accepted_payload)
    return _accepted_payload


async def _dispatch_sync_backlog(*, name, execution_id, sync_effective_timeout, idem, pull=False,
                                 x_source_agent=None, declined=False, no_return_path=False):
    """Sync backlog long-poll (#498): wait for the drain terminal, or reconstruct
    a minimal result from the row (non-drain terminal flip), translate failure,
    and build the response. Side effects were handled inside the drain — not repeated.

    ``x_source_agent`` / ``declined`` / ``no_return_path`` are what the
    ``queued_timeout`` receipt needs for its wake verdict (#4818): that receipt
    is stored, and a replay answers with it.
    """
    sync_wait_cap = 2 * sync_effective_timeout
    # #3625: a pull pilot always queues; "at capacity" only on a push overflow.
    queued_how = "(pull) —" if pull else "at capacity —"
    logger.info(
        f"[Task Sync] Agent '{name}' {queued_how} execution {execution_id} "
        f"queued to backlog; long-polling up to {sync_wait_cap}s"
    )
    try:
        wait_payload = await wait_for_sync_terminal(execution_id, timeout=sync_wait_cap)
        timed_out = False
    except asyncio.TimeoutError:
        # #2661: do NOT raise here. The wait can miss a terminal that landed
        # (a lost wakeup, or one that lands inside the cap's last tick), so the
        # row is the authority — read it below and only 504 when it is still
        # non-terminal. Raising straight from this except was one of the two
        # exits that left the idempotency claim `in_flight` for its 24h TTL.
        wait_payload = None
        timed_out = True
        # #4538: this handler stopped holding the call open, so the caller's
        # wait ends here — before the row is read: a terminal that lands in
        # between is a wake beside the inline answer, never a lost wake.
        await asyncio.to_thread(caller_wake_service.caller_stopped_waiting, name, execution_id)

    if wait_payload is not None and wait_payload.get("result") is not None:
        result = wait_payload["result"]
        sync_chat_session_id = wait_payload.get("chat_session_id")
    else:
        row = db.get_execution(execution_id)
        if row is None:
            # Nothing is running under this key that anyone can find, so a
            # retry must be allowed to dispatch afresh (#2661) — release, the
            # same verdict `_map_task_failure` gives a failed row.
            idempotency_service.fail(idem)
            raise ChatDispatchError(
                503, f"Execution {execution_id} disappeared while waiting"
            )
        if timed_out and row.status not in _SYNC_BACKLOG_TERMINAL:
            # Still queued/running past the long-poll cap. The claim must NOT
            # be released — a retry would dispatch a second execution beside
            # the live one, which is the duplicate idempotency exists to stop.
            # Nor may it stay `in_flight`: nothing downstream completes it, so
            # a retry after the row terminates would still answer 409 for a
            # day (the #2661 wedge). Complete it with a RECEIPT — the same
            # shape the async paths store (`_queued_payload`) and the same
            # `queued_timeout` vocabulary the MCP client speaks — so a replay
            # returns 200 + the execution to poll, and the row stays the
            # single source of truth for the outcome.
            receipt = {
                "status": "queued_timeout",
                "execution_id": execution_id,
                "task_execution_id": execution_id,
                "agent_name": name,
                # #4257: the same three keys as the async receipt — a sync
                # caller that timed out waiting is the one who most needs to
                # know whether anything is moving. Divergent receipts would
                # make the MCP client's answer depend on which door it used.
                **_queue_wait_fields(name, execution_id),
                "message": (
                    f"Sync task on agent '{name}' did not complete within "
                    f"{sync_wait_cap}s. Execution {execution_id} may still be "
                    f"running; poll GET /api/agents/{name}/executions/{execution_id}."
                ),
                "async_mode": True,
                # ent#1102/#4818: a receipt, so it carries the wake verdict as
                # the async and the pulled /chat receipts do. The wait just
                # ended (`caller_stopped_waiting`), so the wake now stands
                # unless declined or there is no return path.
                **_wake_on_ending_receipt(x_source_agent, name, declined=declined,
                                          no_return_path=no_return_path),
            }
            idempotency_service.complete(idem, execution_id, receipt)
            raise ChatDispatchError(504, receipt["message"])
        from services.task_execution_service import TaskExecutionResult, _split_error_code

        # #3114: a pull-sink terminal stores `[code] text`; keep the code so
        # `_map_task_failure` answers the producer's status, not a blanket 503.
        error_code, error = _split_error_code(row.error)
        result = TaskExecutionResult(
            execution_id=execution_id,
            status=row.status,
            response=row.response or "",
            cost=row.cost,
            context_used=row.context_used,
            context_max=row.context_max,
            session_id=row.claude_session_id,
            error=error,
            error_code=error_code,
            script_run=isinstance(getattr(row, "script_run", None), str),  # #1512
            raw_response={
                "response": row.response or "",
                "cost": row.cost,
                "execution_id": execution_id,
                "claude_session_id": row.claude_session_id,
            },
        )
        # #2329: the pull sink signals `result=None` with the session it saved
        # the turn to; the DB-poll wake (another worker) carries none.
        sync_chat_session_id = (wait_payload or {}).get("chat_session_id")

    _map_task_failure(name, result, idem=idem)

    sync_response_data = result.raw_response or {}
    if sync_chat_session_id:
        sync_response_data["chat_session_id"] = sync_chat_session_id
    sync_response_data["task_execution_id"] = execution_id
    idempotency_service.complete(idem, execution_id, sync_response_data)
    return sync_response_data


async def _dispatch_sync_immediate(
    *,
    request,
    name,
    current_user,
    execution_id,
    subscription_id,
    triggered_by,
    collaboration_activity_id,
    image_data,
    idem,
    x_source_agent,
    expected_form=None,
):
    """Sync immediate path (EXEC-024): delegate to the single applier
    (task_execution_service.execute_task), complete the collaboration activity,
    translate failure, persist to the chat session (#1444), and build the response."""
    task_execution_service = get_task_execution_service()
    result = await task_execution_service.execute_task(
        agent_name=name,
        message=request.message,
        triggered_by=triggered_by,
        source_user_id=turn_tier_service.turn_origin_user_id(db, current_user),
        source_user_email=turn_tier_service.turn_origin_email(db, current_user, recorded_email(current_user)),
        source_agent_name=x_source_agent,
        source_mcp_key_id=getattr(current_user, "mcp_key_id", None),
        source_mcp_key_name=getattr(current_user, "mcp_key_name", None),
        model=request.model,
        timeout_seconds=request.timeout_seconds,  # TIMEOUT-001: None = use agent's config
        resume_session_id=request.resume_session_id,
        allowed_tools=request.allowed_tools,
        system_prompt=request.system_prompt,
        execution_id=execution_id,
        slot_already_held=True,  # Issue #498: router pre-acquired
        images=image_data,
        dispatch_gate_checked=True,  # #526: router already gated at acquire()
        gate_checked=True,  # ent#751: the /task admission seam ran the skill gate
        max_turns=request.max_turns,  # #2328: the caller's per-task turn cap
        expected_form=expected_form,  # #1512: a pilot's script call, frozen at its door
    )

    if collaboration_activity_id:
        await activity_service.complete_activity(
            activity_id=collaboration_activity_id,
            # #1332: a cancelled collaboration turn reads as CANCELLED, not FAILED.
            status=activity_state_for_terminal(result.status),
            details={
                "response_length": len(result.response),
                "execution_id": execution_id,
            },
            error=result.error if result.status == TaskExecutionStatus.FAILED else None,
        )

    _map_task_failure(name, result, idem=idem)

    response_data = result.raw_response
    if "response" not in (response_data or {}):
        # #1512 (trinity#5252 review, item 1): a script playbook's terminal has
        # no agent response body, so answer from the result itself, in the
        # shape the backlog long-poll reconstructs from the row.
        response_data = {
            **(response_data or {}),
            "response": result.response or "",
            "cost": result.cost,
            "execution_id": execution_id,
            "claude_session_id": result.session_id,
        }

    # Persist to chat session if requested (#1444: guarded on SUCCESS).
    if request.save_to_session:
        chat_session_id = await chat_persistence_service.persist_chat_session(
            agent_name=name,
            request=request,
            result=result,
            user_id=current_user.id,
            user_email=current_user.email or current_user.username,
            subscription_id=subscription_id,
        )
        if chat_session_id:
            response_data["chat_session_id"] = chat_session_id
        elif result.status == TaskExecutionStatus.SUCCESS:
            # Fail-loud (#1444): never 500 a completed, billed turn.
            response_data["chat_persist_failed"] = True

    response_data["task_execution_id"] = execution_id
    idempotency_service.complete(idem, execution_id, response_data)
    return response_data


async def _dispatch_sync(
    *,
    request,
    name,
    current_user,
    execution_id,
    subscription_id,
    collaboration_activity_id,
    self_task_activity_id,
    is_self_task,
    triggered_by,
    image_data,
    idem,
    x_source_agent,
    no_return_path=False,
):
    """Sync branch (#498): pre-acquire; on immediate admit run the single
    applier, else long-poll the backlog drain."""
    script_form = await script_playbook_service.pilot_door_form(
        name, request.message, triggered_by=triggered_by)
    cap_result, sync_effective_timeout = await _acquire_task_capacity(
        mode_label="Task Sync",
        name=name,
        request=request,
        execution_id=execution_id,
        triggered_by=triggered_by,
        collaboration_activity_id=collaboration_activity_id,
        is_self_task=is_self_task,
        self_task_activity_id=self_task_activity_id,
        user_id=current_user.id,
        user_email=recorded_email(current_user),
        subscription_id=subscription_id,
        x_source_agent=x_source_agent,
        idem=idem,
        script_door=script_form is not None,
    )

    if cap_result.state != "admitted":
        return await _dispatch_sync_backlog(
            name=name,
            execution_id=execution_id,
            sync_effective_timeout=sync_effective_timeout,
            idem=idem,
            pull=cap_result.pull,
            x_source_agent=x_source_agent,
            declined=_wake_declined(request),
            no_return_path=no_return_path,
        )
    return await _dispatch_sync_immediate(
        request=request,
        name=name,
        current_user=current_user,
        execution_id=execution_id,
        subscription_id=subscription_id,
        triggered_by=triggered_by,
        collaboration_activity_id=collaboration_activity_id,
        image_data=image_data,
        idem=idem,
        x_source_agent=x_source_agent,
        expected_form=script_form,
    )


async def dispatch_parallel_task(
    *,
    request,
    name,
    current_user,
    container,
    x_source_agent,
    x_via_mcp,
    idempotency_key,
    x_event_trigger,
    x_internal_secret,
    x_trinity_execution_id=None,
):
    """The /task dispatch orchestrator (Invariant #1). Owns derive → idempotency
    (via dispatch_admission_service) → file upload → create-row+activities →
    async/sync fork. Returns a response dict OR a ChatAdmissionReplay (router maps
    to 200/409); raises ChatDispatchError for the HTTP error cases. The router
    keeps the resume-validation + #1068 timeout guards ahead of this call (their
    order + the redis-via-router #1068 helper are boundary concerns — RD10)."""
    # #4818: whether the turn this call came from can hear of anything after
    # it ends — read once (a primary-key read), for both the terms and the
    # receipt.
    no_return = await asyncio.to_thread(_no_return_path, current_user, x_source_agent, name)
    # #4538: what the call says about its own wake, stamped before anything
    # else — the caller's wait runs from its send, not from the row's insert.
    wake_terms = caller_wake_service.call_terms(
        request, sync=not request.async_mode, no_return_path=no_return)
    derivation = derive_source_and_trigger(
        name=name,
        x_source_agent=x_source_agent,
        x_via_mcp=x_via_mcp,
        x_event_trigger=x_event_trigger,
        x_internal_secret=x_internal_secret,
        current_user=current_user,
    )

    # #2806: chain-depth guard — keyed on the principal, ahead of the claim,
    # the uploads, the row and the capacity acquire, so a refused hop leaves
    # nothing behind. Raises InterAgentDepthExceeded (the router maps it).
    chain_depth = await dispatch_admission_service.enforce_inter_agent_depth(
        current_user=current_user,
        target=name,
        endpoint=f"/api/agents/{name}/task",
        x_via_mcp=x_via_mcp,
    )

    # trinity-enterprise#751: the skill gate, at the same point and for the same
    # reason as the depth guard — nothing claimed, uploaded, written or acquired
    # when a gated request raises its approval. Every `execute_task` this
    # request reaches downstream (sync, async, backlog drain) passes
    # `gate_checked=True`, so the gate must read what is DISPATCHED — `message`
    # — and not only the caller-supplied `user_message`, which nothing checks
    # against `message` (reading it alone let any caller hide a gated command in
    # `message` behind a harmless `user_message`) — and the caller's
    # `system_prompt`, which the executor receives appended to its own. A
    # Chat-tab history that mentions a gated skill re-gates later turns: the
    # safe direction. A part identical to an earlier one is read (and shown on
    # the card) once. trinity#3274: the approved run gets the message and the
    # system prompt apart (`frozen_replay`), never this join; and the key's
    # name and the email, which the executor's prompt carries beside the
    # request, are scanned as context.
    gate_parts = []
    for part in (request.message, request.user_message, request.system_prompt):
        if part and part not in gate_parts:
            gate_parts.append(part)
    gate_text = "\n".join(gate_parts)
    try:
        gate = await skill_gate_service.enforce(
            name,
            request_text=gate_text,
            context_text=skill_gate_service.requester_context_text(
                mcp_key_name=getattr(current_user, "mcp_key_name", None),
                source_email=recorded_email(current_user)),
            requester=skill_gate_service.requester_from_principal(
                current_user, source_agent=x_source_agent,
                # The platform-injected turn (#2392) first; the model-typed
                # parent_execution_id only as a fallback. Either is kept only when
                # it is one of the requesting agent's own executions.
                execution_id=x_trinity_execution_id or getattr(request, "parent_execution_id", None)),
            triggered_by=derivation.triggered_by,
            occurrence_key=idempotency_key,
            dispatch={
                **skill_gate_service.frozen_dispatch(
                    triggered_by=derivation.triggered_by,
                    model=request.model,
                    timeout_seconds=request.timeout_seconds,
                    allowed_tools=request.allowed_tools,
                    source_user_id=turn_tier_service.turn_origin_user_id(db, current_user),
                    source_user_email=turn_tier_service.turn_origin_email(db, current_user, recorded_email(current_user)),
                    source_agent_name=x_source_agent,
                    source_mcp_key_id=getattr(current_user, "mcp_key_id", None),
                    source_mcp_key_name=getattr(current_user, "mcp_key_name", None),
                    chain_depth=chain_depth,
                    run_context=dispatch_admission_service.run_context_of(current_user),
                    max_turns=request.max_turns,
                    continues_execution_id=turn_tier_service.turn_origin_execution_id(db, current_user),
                ),
                **skill_gate_service.frozen_replay(request.message, request.system_prompt),
                **skill_gate_service.frozen_wake(request),
                # ent#1105: a held request keeps the project it would have run for.
                **skill_gate_service.frozen_project(
                    agent_name=name, principal=current_user,
                    requested_project_id=getattr(request, "project_id", None),
                    triggered_by=derivation.triggered_by),
            },
        )
    except SkillApprovalRequired as held:
        # trinity#3526: nothing ran, so nothing below saves this turn — keep the
        # request and its notice in the sender's conversation here. A person's
        # own request only: an agent key resolves to its owner's id.
        from dependencies import is_person_principal
        if request.save_to_session and is_person_principal(current_user):
            held.chat_session_id = chat_persistence_service.persist_held_request(
                name, request, held, current_user.id,
                current_user.email or current_user.username)
        raise

    # RELIABILITY-006 (#525): idempotency begin/replay (shared with /chat, RD2).
    idem, replay = dispatch_admission_service.begin_task_idempotency(
        name=name,
        idempotency_key=idempotency_key,
        current_user=current_user,
    )
    if replay is not None:
        await dispatch_admission_service.audit_idempotent_replay(
            name=name,
            endpoint=f"/api/agents/{name}/task",
            x_via_mcp=x_via_mcp,
            x_source_agent=x_source_agent,
            current_user=current_user,
            idempotency_key=idempotency_key,
            idem=idem,
        )
        return replay

    image_data = await process_task_file_uploads(
        request=request,
        name=name,
        container=container,
        current_user=current_user,
    )

    (
        execution_id,
        subscription_id,
        collaboration_activity_id,
        self_task_activity_id,
    ) = await create_task_execution_and_activities(
        request=request,
        name=name,
        current_user=current_user,
        x_source_agent=x_source_agent,
        triggered_by=derivation.triggered_by,
        is_self_task=derivation.is_self_task,
        idem=idem,
        chain_depth=chain_depth,
        wake_terms=wake_terms,
    )
    # trinity-enterprise#752: clear the run the agent receives for the skills
    # it was self-approved for (the in-container hook's clearance), + audit.
    await skill_gate_service.record_self_approval(
        name, gate, execution_id=execution_id, current_user=current_user,
        endpoint=f"/api/agents/{name}/task", request_text=gate_text,
        triggered_by=derivation.triggered_by)

    if request.async_mode:
        return await _dispatch_async(
            request=request,
            name=name,
            current_user=current_user,
            execution_id=execution_id,
            subscription_id=subscription_id,
            collaboration_activity_id=collaboration_activity_id,
            self_task_activity_id=self_task_activity_id,
            is_self_task=derivation.is_self_task,
            triggered_by=derivation.triggered_by,
            reserved_event_dispatch=derivation.reserved_event_dispatch,
            image_data=image_data,
            idem=idem,
            x_source_agent=x_source_agent,
            no_return_path=no_return,
        )
    return await _dispatch_sync(
        request=request,
        name=name,
        current_user=current_user,
        execution_id=execution_id,
        subscription_id=subscription_id,
        collaboration_activity_id=collaboration_activity_id,
        self_task_activity_id=self_task_activity_id,
        is_self_task=derivation.is_self_task,
        triggered_by=derivation.triggered_by,
        image_data=image_data,
        idem=idem,
        x_source_agent=x_source_agent,
        no_return_path=no_return,
    )


# ===========================================================================
# Execution termination (#1483, RD5). Decomposed off the CC-22 router handler.
# The agent-proxy stays inline (NOT task_execution_service.terminate_execution_on_agent,
# which returns a bool and swallows connect/timeout — reusing it would drop the
# router's 502/504/404 surfacing, a behavior change). HTTP-free: raises
# ChatDispatchError, mapped 1:1 by the thin router handler.
# ===========================================================================


async def _record_cancel_event(name, current_user, task_execution_id, details):
    """#3588: record the ``execution_cancelled`` EVENT — a point in time, not a
    span — by creating the activity and completing it in the same breath.
    ``track_activity`` hard-codes STARTED, so before this the row sat ``started``
    until the 120-minute sweep fabricated its duration (the #1804 class).

    Fail-open, and called LAST at every cancel site (after the terminal CAS and
    the real activity closes): the cancel has already won by the time this runs,
    and an activity-write error must neither 500 the terminate nor skip a close.

    NOT a terminal-activity close: the dispatch/companion closes are owned by
    ``close_execution_activity`` — this writes the event row only, so the #1804
    parity guard must never read its ``complete_activity`` as a site's
    compliance close.

    ent#155: ``user_id`` is legitimately NULL for a public-link visitor and a
    Workspace client — ``details.actor_kind`` (in ``details``) says who acted.
    """
    try:
        activity_id = await activity_service.track_activity(
            agent_name=name,
            activity_type=ActivityType.EXECUTION_CANCELLED,
            user_id=getattr(current_user, "id", None),
            triggered_by="user",
            related_execution_id=task_execution_id,
            details=details,
        )
        # COMPLETED, not CANCELLED: the row records the cancel EVENT, which
        # succeeded; the work's own state lives on the dispatch activity
        # (closed CANCELLED via the #1332 mapping). No completed_at override —
        # this runs inline at the terminate instant, so "now" IS the instant.
        await activity_service.complete_activity(
            activity_id=activity_id, status=ActivityState.COMPLETED
        )
    except Exception as e:
        logger.warning(
            f"[Terminate] cancel-event record failed for {task_execution_id}: {e}"
        )


async def _cancel_queued_if_queued(
    name, execution_id, task_execution_id, current_user, actor_kind="operator",
    on_ended=None,
):
    """BACKLOG-001: if the execution is still queued in the backlog, cancel it
    directly (no container interaction, no slot to release) and return the
    cancelled-while-queued payload. Returns None if not queued (fall through to
    the normal terminate path) OR if it transitioned out of queued between the
    read and the update."""
    try:
        _exec_row = db.get_execution(task_execution_id)
    except Exception:
        _exec_row = None
    # #2433 (adjacent, pre-existing): this branch never asks the agent either,
    # so it must be agent-scoped itself — a queued row of ANOTHER agent is not
    # this caller's to cancel.
    if (
        _exec_row
        and _exec_row.status == TaskExecutionStatus.QUEUED
        and getattr(_exec_row, "agent_name", name) == name
    ):
        cancelled = db.cancel_queued_execution(
            task_execution_id, reason="Cancelled by user while queued"
        )
        if cancelled:
            # #3588: `cancel_queued_execution` wins a terminal CAS, so this
            # site owes the #1804 owner close like every other terminal
            # writer. A queued row has NO dispatch activity (CHAT_START opens
            # at dispatch, which it never reached) — the lookup finds nothing,
            # harmlessly — but its #2329 metadata companions (the caller's
            # collaboration row, a self-task row) leaked `started` here.
            await activity_service.close_execution_activity(
                task_execution_id,
                TaskExecutionStatus.CANCELLED,
                error="Cancelled by user while queued",
            )
            await _record_cancel_event(
                name,
                current_user,
                task_execution_id,
                details={
                    "execution_id": execution_id,
                    "task_execution_id": task_execution_id,
                    "status": "cancelled_while_queued",
                    # ent#155: a public-link visitor and a Workspace client are
                    # both real people cancelling their own turn, and neither
                    # has a `users` row — so `user_id` is legitimately NULL and
                    # this is what says who acted.
                    "actor_kind": actor_kind,
                },
            )
            if on_ended is not None:
                await on_ended("cancelled_while_queued")
            return {"status": "cancelled_while_queued", "execution_id": execution_id}
    return None


async def _cancel_pending_retry(
    name, execution_id, task_execution_id, current_user, actor_kind="operator",
    on_ended=None,
):
    """trinity-enterprise#1480: end a scheduled run that waits on its retry
    (``pending_retry`` with ``retry_scheduled_at`` set). CANCELLED, the retry
    time cleared; the scheduler runs nothing for the row when its trigger
    fires. Returns None when the row is not a waiting retry of this agent — a
    retry the scheduler has already taken is the retry's own row's to end."""
    eid = task_execution_id or execution_id
    try:
        row = await asyncio.to_thread(db.get_execution, eid)
    except Exception:
        row = None
    if (
        not row
        or row.status != TaskExecutionStatus.PENDING_RETRY
        or getattr(row, "agent_name", None) != name
    ):
        return None
    if not await asyncio.to_thread(
        db.cancel_pending_retry_execution, eid, reason="Cancelled by user while waiting to retry",
    ):
        return None
    await activity_service.close_execution_activity(
        eid, TaskExecutionStatus.CANCELLED, error="Cancelled by user while waiting to retry",
    )
    await _record_cancel_event(
        name,
        current_user,
        eid,
        details={
            "execution_id": execution_id,
            "task_execution_id": task_execution_id,
            "status": "cancelled_pending_retry",
            "actor_kind": actor_kind,
        },
    )
    if on_ended is not None:
        await on_ended("cancelled_pending_retry")
    return {"status": "cancelled_pending_retry", "execution_id": execution_id}


# #4475: one audit row per ended turn. The CANCELLED CAS cannot decide it:
# the request that started the turn sees the agent stop and usually writes the
# terminal first, so the terminate that ended the work loses the CAS. The row
# is decided on the arm's own outcome instead, and this first-claim keeps a
# repeat or concurrent terminate from writing a second row. When two people
# terminate the same turn at once, only the first is recorded.
_TERMINATE_AUDIT_KEY_PREFIX = "terminate_audit:"
_TERMINATE_AUDIT_TTL_SECONDS = 86400


def _terminate_audit_key(name, execution_id):
    return f"{_TERMINATE_AUDIT_KEY_PREFIX}{name}:{execution_id}"


async def _audit_terminate_once(name, execution_id, on_ended, outcome):
    """Await ``on_ended(outcome)`` unless another call already recorded this
    turn. ``execution_id`` must be an id this arm verified belongs to ``name``.

    Fail-open: with Redis unreachable the row is written, because a duplicate
    security record costs less than a missing one. The hook returns the audit
    event id; if it returns None (``platform_audit_service.log`` swallows a
    failed insert) or raises, the claim is released so a later terminate can
    still record the turn.
    """
    if on_ended is None:
        return
    from redis_breaker_util import get_breaker_redis

    key = _terminate_audit_key(name, execution_id)
    client = None
    try:
        client = get_breaker_redis()
        if client is not None and not client.set(
            key, "1", nx=True, ex=_TERMINATE_AUDIT_TTL_SECONDS
        ):
            return
    except Exception as e:  # noqa: BLE001
        client = None
        logger.warning(f"[Terminate] audit claim for {execution_id} failed ({e}); writing the row")
    def _release():
        if client is not None:
            try:
                client.delete(key)
            except Exception:  # noqa: BLE001
                pass

    try:
        event_id = await on_ended(outcome)
    except BaseException:
        _release()
        raise
    if event_id is None:
        _release()


async def _close_dispatch_activity_cancelled(task_execution_id, cancel_won):
    """#1332 (Path B): close the still-open dispatch activity as CANCELLED
    immediately (operator-terminate writes the CANCELLED row first and never
    reaches apply_result). Gate on the CAS result so the activity never disagrees
    with the row. Best-effort — a close failure never fails the terminate.

    #1804: folded onto the shared ``close_execution_activity`` owner — this was
    the fifth hand-rolled copy of the lookup-then-close idiom, and a hand-rolled
    copy is invisible to the parity guard. Behaviour is unchanged: the terminal
    it passes is CANCELLED on a won CAS and the row's REAL terminal on a lost
    one, the helper applies the same ``activity_state_for_terminal`` mapping,
    and the error is still dropped for a COMPLETED close.
    """
    try:
        if cancel_won:
            close_status = TaskExecutionStatus.CANCELLED
        else:
            reconciled = db.get_execution(task_execution_id)
            close_status = (
                reconciled.status if reconciled else TaskExecutionStatus.CANCELLED
            )
        close_error = (
            None
            if close_status == TaskExecutionStatus.SUCCESS
            else "Execution terminated by user"
        )
        await activity_service.close_execution_activity(
            task_execution_id, close_status, error=close_error
        )
    except Exception as e:
        # The helper is already fail-open; this keeps the reconcile read
        # (db.get_execution) inside the same guarantee.
        logger.warning(
            f"[Terminate] Failed to close dispatch activity for "
            f"{task_execution_id} as cancelled: {e}"
        )


# The agent's terminate route answers its 5xx with one of its own sentences
# (docker/base-image/agent_server/routers/chat.py): `termination_unconfirmed:
# ...` (#3408), which tells the caller the termination can be retried, or the
# process registry's `Termination failed: <class>`. An agent on an older base
# image answered the registry's raw exception text there instead, so at a 5xx
# only those sentences are passed on (abilityai/trinity#4284).
_AGENT_TERMINATE_5XX = re.compile(
    r"termination_unconfirmed: |Termination failed(: [A-Za-z_][A-Za-z0-9_.]*)?\Z"
)


def _terminate_refusal_detail(name: str, status: int, detail) -> str:
    """What the caller is told when the agent refused a terminate.

    A 4xx is the agent's refusal and is relayed as the agent wrote it. A 5xx
    is relayed only when it is one of the agent's own sentences; anything else
    answers a fixed sentence with the agent's status, and the body goes to the
    log, masked.
    """
    if status < 500:
        return detail if detail is not None else "Termination failed"
    if isinstance(detail, str) and _AGENT_TERMINATE_5XX.match(detail):
        return detail
    logger.warning(
        "[Terminate] agent '%s' answered %s: %s", name, status, masked_text(str(detail)),
    )
    return f"Termination failed (the agent answered {status} — details in backend logs)"


async def _proxy_terminate_and_finalize(
    name, execution_id, task_execution_id, current_user, actor_kind="operator",
    on_ended=None,
):
    """Proxy the terminate to the agent container, force-release capacity on a
    terminal outcome, write the #679 CANCELLED CAS (only when we actually
    terminated a running turn), close the #1332 dispatch activity, and track the
    termination activity. Raises ChatDispatchError (404/non-200/502/504)."""
    try:
        async with agent_httpx_client(name, timeout=15.0) as client:
            response = await client.post(
                f"http://agent-{name}:8000/api/executions/{execution_id}/terminate"
            )

        result = response.json()

        if response.status_code == 404:
            raise ChatDispatchError(404, "Execution not found in agent")
        if response.status_code != 200:
            raise ChatDispatchError(
                response.status_code,
                _terminate_refusal_detail(name, response.status_code, result.get("detail")),
            )

        # Release capacity for THIS execution (CAPACITY-CONSOLIDATE #428).
        #
        # ent#155 review (N1): this was `force_release(name)`, documented in
        # `capacity_manager` as "Emergency: clear all running slots and the
        # in-memory queue" — it DELs `agent:slots:{name}` wholesale, every
        # per-slot metadata key, and the overflow LIST. That was tolerable while
        # the only caller was an operator terminating from Agent Detail. ent#155
        # gives the same code path to a public-link visitor and a Workspace
        # client, so on an agent with `max_parallel_tasks > 1` one person
        # stopping THEIR OWN turn dropped slot accounting for every other
        # in-flight execution on that agent and discarded the queued overflow.
        #
        # `release_if_matches` is the per-execution form, and TOCTOU-safe: the
        # ZSET model is keyed by execution_id, so it is a no-op if this turn no
        # longer holds the slot. Nothing else's accounting is touched.
        #
        # `already_finished` no longer releases at all: nothing was cancelled,
        # the agent's own terminal already ran its own release, and firing an
        # emergency clear on a no-op branch was the part with no defensible
        # reading at all.
        # Set by the CANCELLED CAS below; it decides the status row and the
        # activity close only. The audit row is decided on the agent's
        # `terminated` answer (#4475, see `_audit_terminate_once`).
        cancel_won = False
        if result.get("status") == "terminated" and task_execution_id:
            try:
                capacity = get_capacity_manager()
                released = await capacity.release_if_matches(name, task_execution_id)
                logger.info(
                    "[Terminate] Released capacity for execution %s on '%s' (released=%s)",
                    task_execution_id,
                    name,
                    released,
                )
            except Exception as e:
                logger.warning(
                    f"[Terminate] Failed to release capacity for {name}: {e}"
                )

            # #679: write CANCELLED only when we actually terminated a running
            # turn. On `already_finished` the agent's genuine terminal already
            # stands — leave it. Capacity is force-released in both cases.
            if task_execution_id and result.get("status") == "terminated":
                cancel_won = db.update_execution_status(
                    execution_id=task_execution_id,
                    status=TaskExecutionStatus.CANCELLED,
                    result=ExecutionResult(
                        error="Execution terminated by user",
                    ),
                )
                if cancel_won:
                    logger.info(
                        f"[Terminate] Updated database execution {task_execution_id} to cancelled"
                    )
                else:
                    logger.info(
                        f"[Terminate] CANCELLED write for {task_execution_id} lost the CAS — "
                        f"row already terminal; leaving it and closing the activity in its real state"
                    )
                await _close_dispatch_activity_cancelled(task_execution_id, cancel_won)

        # #3588: recorded AFTER the CAS + dispatch close, and completed in the
        # same breath. Deliberately also on `already_finished` (nothing was
        # cancelled, the agent's terminal stands): the row records the cancel
        # ATTEMPT, labelled by `details.status`.
        await _record_cancel_event(
            name,
            current_user,
            task_execution_id,
            details={
                "execution_id": execution_id,
                "task_execution_id": task_execution_id,
                "status": result.get("status"),
                "returncode": result.get("returncode"),
                "actor_kind": actor_kind,
            },
        )
        # #4475: keyed on `execution_id`, the id the agent just answered for.
        # `task_execution_id` is caller-supplied and never seen by the agent.
        if result.get("status") == "terminated":
            await _audit_terminate_once(name, execution_id, on_ended, "terminated")
        return result

    except httpx.ConnectError:
        raise ChatDispatchError(502, f"Failed to connect to agent '{name}'")
    except httpx.TimeoutException:
        raise ChatDispatchError(504, f"Timeout connecting to agent '{name}'")


async def terminate_execution(
    *, name, execution_id, task_execution_id, current_user=None, actor_kind="operator",
    on_ended=None,
):
    """Terminate a running execution: cancel-if-queued (BACKLOG-001), else
    container-gate then proxy-terminate + finalize. Returns the result dict
    (or the cancelled-while-queued payload); raises ChatDispatchError.

    ent#155: `current_user` is OPTIONAL because the cancel trigger is no longer
    operator-only. A public-link visitor and a Workspace client are both people
    stopping a turn they themselves started, and neither has a `users` row — so
    the caller-identity gate belongs to the ROUTE (the public link token, or the
    portal roster + started-by-this-caller check), and this function only needs
    to know that someone authorised got here. It records `actor_kind` on the
    activity so a NULL `user_id` is legible rather than mysterious.

    The cancel SEMANTICS are unchanged and deliberately so: CANCELLED, not
    FAILED (#679/#1332), neutral for the dispatch breaker, and CAS-guarded — a
    cancel that lands after the row is already terminal loses and leaves the
    real terminal alone.

    #3180/#4475: `on_ended`, when given, is awaited once per ended turn with
    the arm's status: the queued cancel won its CAS, the parked cancel found the
    turn parked, or the agent answered `terminated`. The parked and container
    arms do not wait on their CANCELLED CAS, which the request that started the
    turn often wins; a first-claim per agent and execution id
    (`_audit_terminate_once`) keeps a repeat terminate from calling it again.
    `already_finished` and every error arm do not call it. The response is
    unchanged either way.
    """
    # ent#551 QA: two voice-dispatched turns were cancelled ~3 s after their
    # call ended and nothing in the log said by whom — uvicorn access logging
    # is off, and this path logged only its outcome. Name the requester here,
    # once, for every arm.
    logger.info(
        "[Terminate] requested for %s on '%s' by %s%s",
        task_execution_id or execution_id, name, actor_kind,
        f" (user {getattr(current_user, 'username', None) or getattr(current_user, 'id', '?')})" if current_user else "",
    )

    # Agent scope for the DB half, checked ONCE for every arm. The route proves
    # `name`; `task_execution_id` is caller-supplied (a query param on the
    # operator route) and is the id the CANCELLED CAS and the activity close
    # are keyed on. The proxy's 404 scopes only `execution_id` — the id the
    # AGENT is asked about — so without this a caller authorised on agent A
    # could pass agent B's row id and flip it to CANCELLED without B ever being
    # contacted (found by the #2433 security verification: the queued and
    # parked arms carried their own belts, the proxy arm carried none). Fail
    # CLOSED — an unreadable row cannot prove ownership of a cross-tenant
    # terminal write. Uniform 404, the same detail the proxy answers for an id
    # the agent does not know, so a foreign id is indistinguishable from an
    # unknown one (Invariant #8).
    if task_execution_id:
        try:
            _owner_row = db.get_execution(task_execution_id)
        except Exception as e:
            logger.warning(
                f"[Terminate] Could not read execution {task_execution_id} to verify agent scope: {e}"
            )
            raise ChatDispatchError(503, "Could not verify execution ownership; retry")
        if _owner_row is not None and getattr(_owner_row, "agent_name", None) != name:
            logger.warning(
                f"[Terminate] Refusing terminate of {task_execution_id} via '{name}': row belongs to "
                f"'{getattr(_owner_row, 'agent_name', None)}'"
            )
            raise ChatDispatchError(404, "Execution not found in agent")

    queued = await _cancel_queued_if_queued(
        name, execution_id, task_execution_id, current_user, actor_kind=actor_kind,
        on_ended=on_ended,
    )
    if queued is not None:
        return queued

    # ent#1480: a scheduled run waiting on its retry is ended here — the agent
    # does not know it (it would 404), and the scheduler's trigger would still
    # run the retry. Before the container gate: a stopped agent's waiting retry
    # can be ended too.
    waiting = await _cancel_pending_retry(
        name, execution_id, task_execution_id, current_user, actor_kind=actor_kind,
        on_ended=on_ended,
    )
    if waiting is not None:
        return waiting

    # #2433: parked in the backend agent-call queue? The agent has never heard
    # of it (it would 404), so cancel it HERE: flag the dispatcher (this worker
    # or, via the cross-worker cancel key, the one that owns it) so the grant
    # refuses to POST, and finalize CANCELLED now. Before this the only
    # "cancel" a parked row ever got was the watchdog's wrong one.
    parked = await _cancel_inflight_if_parked(
        name, execution_id, task_execution_id, current_user, actor_kind=actor_kind,
        on_ended=on_ended,
    )
    if parked is not None:
        return parked

    # #1512: a script playbook run is not in the agent's process registry
    # (the agent would 404); it is ended through the runner's terminate arm.
    script = await _terminate_script_run(
        name, execution_id, task_execution_id, current_user, actor_kind=actor_kind,
        on_ended=on_ended,
    )
    if script is not None:
        return script

    container = get_agent_container(name)
    if not container:
        raise ChatDispatchError(404, "Agent not found")
    if container.status != "running":
        raise ChatDispatchError(503, "Agent is not running")

    return await _proxy_terminate_and_finalize(
        name, execution_id, task_execution_id, current_user, actor_kind=actor_kind,
        on_ended=on_ended,
    )


async def _terminate_script_run(
    name, execution_id, task_execution_id, current_user, actor_kind="operator",
    on_ended=None,
):
    """#1512: end a script playbook run — the row of THIS agent with
    `script_run` set. Returns None for any other row (the arms below apply).
    `script_playbook_service.terminate` kills the run's processes and settles
    CANCELLED through the one-terminal claim and `apply_result`; a run that
    already ended keeps its terminal (`already_finished`)."""
    eid = task_execution_id or execution_id
    if not eid:
        return None
    # The script record first: a model row stops here, before any other read,
    # so its terminate path makes the same reads it made before this arm.
    try:
        record = await asyncio.to_thread(db.get_execution_script_run, eid)
    except Exception:  # noqa: BLE001 — unreadable: the agent arm decides
        return None
    # The record is a dict for a script row and None for a model row; anything
    # else is not proof of a script run.
    if not isinstance(record, dict):
        return None
    try:
        row = await asyncio.to_thread(db.get_execution, eid)
    except Exception:  # noqa: BLE001
        return None
    if row is None or getattr(row, "agent_name", None) != name:
        return None
    won = await script_playbook_service.terminate(name, eid)
    await _close_dispatch_activity_cancelled(eid, won)
    if not won:
        return {"status": "already_finished", "execution_id": execution_id}
    await _record_cancel_event(
        name, current_user, eid,
        details={"execution_id": execution_id, "task_execution_id": task_execution_id,
                 "status": "terminated", "actor_kind": actor_kind, "script_run": True},
    )
    await _audit_terminate_once(name, eid, on_ended, "terminated")
    return {"status": "terminated", "execution_id": execution_id}


async def _cancel_inflight_if_parked(
    name, execution_id, task_execution_id, current_user, actor_kind="operator",
    on_ended=None,
):
    """#2433: cancel an execution whose backend dispatcher is still PARKED in
    the agent-call queue (never dispatched). Returns the cancelled payload, or
    None when the execution is not parked anywhere — including an in-flight
    entry already in its ``calling`` phase, where the agent has the turn and
    the normal proxy-terminate path applies.

    Cross-worker: the parked coroutine may live in the other uvicorn worker.
    ``cancel_inflight`` flags a local entry; otherwise the in-flight marker is
    read and the cancel key set, which that worker's grant checks before it
    POSTs. Either way the row is finalized CANCELLED here (the CAS-guarded
    #679 shape), the slot released, the activity closed — the dispatcher's own
    late FAILED write then loses the CAS, exactly like a late agent reply.
    """
    eid = task_execution_id or execution_id
    if not eid:
        return None
    # Agent-scoped, both halves: the caller is authorised on `name`, never on a
    # bare execution id (the operator route resolves `name` through
    # `get_authorized_agent` and takes the id from the path verbatim). The
    # agent-proxy path is scoped for free — a foreign id 404s on the agent —
    # so this branch, which never asks the agent, must scope itself.
    phase = agent_call_limiter.cancel_inflight(eid, agent_name=name)
    if phase is None:
        phase = await agent_call_limiter.request_cross_worker_cancel(
            eid, agent_name=name
        )
    if phase != "parked":
        return None
    if task_execution_id:
        try:
            _row = db.get_execution(task_execution_id)
        except Exception:
            _row = None
        if _row is not None and _row.agent_name != name:
            # Belt: the registry/marker said `name`, the row disagrees — never
            # write a terminal across agents. Fall through to the proxy path.
            logger.warning(
                f"[Terminate] Refusing parked cancel of {task_execution_id}: row belongs to "
                f"'{_row.agent_name}', request was for '{name}'"
            )
            return None

    cancel_won = False
    if task_execution_id:
        try:
            capacity = get_capacity_manager()
            released = await capacity.release_if_matches(name, task_execution_id)
            logger.info(
                "[Terminate] Released capacity for parked execution %s on '%s' (released=%s)",
                task_execution_id,
                name,
                released,
            )
        except Exception as e:
            logger.warning(
                f"[Terminate] Failed to release capacity for parked {task_execution_id}: {e}"
            )
        cancel_won = db.update_execution_status(
            execution_id=task_execution_id,
            status=TaskExecutionStatus.CANCELLED,
            result=ExecutionResult(
                error="Execution cancelled by user while queued in the backend agent-call queue",
            ),
        )
        logger.info(
            f"[Terminate] Cancelled parked execution {task_execution_id} on '{name}' "
            f"(cas_won={cancel_won})"
        )
        await _close_dispatch_activity_cancelled(task_execution_id, cancel_won)

    # #3588: after the CAS + dispatch close; created and completed together.
    await _record_cancel_event(
        name,
        current_user,
        task_execution_id,
        details={
            "execution_id": execution_id,
            "task_execution_id": task_execution_id,
            "status": "cancelled_while_parked",
            "actor_kind": actor_kind,
        },
    )
    # #4475: the parked dispatcher reads the cancel key and writes CANCELLED
    # itself, so it can win the CAS; this cancel still ended the turn. A repeat
    # while still parked answers the same and is deduplicated by the claim.
    await _audit_terminate_once(name, eid, on_ended, "cancelled_while_parked")
    return {"status": "cancelled_while_parked", "execution_id": execution_id}
