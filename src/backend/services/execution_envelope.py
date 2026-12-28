"""Execution result vocabulary (#2314).

The three types every producer and consumer of an execution terminal shares:
the machine-readable error code, the result a caller receives, and the
normalized envelope ``apply_result`` finalizes from.

Carved out of ``task_execution_service`` because they are the one part of that
module with **no collaborators at all** — pure dataclasses and an enum, no
``db``, no HTTP, no capacity manager. That makes this module importable from
anywhere without an import cycle, which is what lets the phase modules beside
it name the same vocabulary instead of importing the service they belong to.

Re-exported from ``services.task_execution_service`` so every existing
``from services.task_execution_service import TaskExecutionResult`` keeps
working unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from datetime import datetime, timezone
from typing import Any, Optional


@dataclass
class TaskExecutionErrorCode(str, Enum):
    """Machine-readable error codes for task execution failures.

    Used by callers (message router, chat, etc.) to match error types
    without parsing human-readable error strings.
    """
    TIMEOUT = "timeout"              # Execution exceeded timeout_seconds
    CAPACITY = "capacity"            # All parallel slots in use
    AUTH = "auth"                    # No API key or subscription configured
    BILLING = "billing"             # Rate limit, credit, or billing issue
    AGENT_ERROR = "agent_error"     # Agent returned non-zero exit code
    NETWORK = "network"             # HTTP/connection error to agent container
    CIRCUIT_OPEN = "circuit_open"   # Circuit breaker open — agent known unhealthy (#767)
    RECONCILED = "reconciled"       # Terminal write lost the CAS; row reflects another writer's terminal (#671/H4)
    LEASE_EXPIRED = "lease_expired" # Fire-and-forget lease expired — no callback before slot TTL (#1083)
    SKILL_NOT_FOUND = "skill_not_found"  # Slash-command message didn't resolve to an installed skill (#1410)
    EPHEMERAL_EXHAUSTED = "ephemeral_exhausted"  # Ghost agent budget spent — expired TTL or exec count (trinity-enterprise#69)
    MODEL_UNSUPPORTED = "model_unsupported"  # Claude Code refused the model — CLI too old or unknown id; never a subscription fault (#3012)
    # The agent refused the turn for who it is for (ent#926): a Gemini/Codex
    # runtime cannot scope a shared person's (or a limited visitor's) turn. A
    # refusal, not an outage — answered 403 and never retried.
    TURN_REFUSED = "turn_refused"
    # The agent could not ask the platform whose turn it is, so the turn did not
    # start (trinity-enterprise#978). Answered 502 and typed; not a credential
    # fault, so no subscription walk and no AUTH breaker count. Retrying works.
    TURN_CHECK_UNAVAILABLE = "turn_check_unavailable"
    MAX_TURNS = "max_turns"          # The turn stopped at its turn cap — raise the cap or split the task; a retry repeats it (#3988, MESSAGE_ENVELOPE_SCHEMA §4)
    # Agent-to-agent hop past inter_agent_max_chain_depth (#2806). Refused before
    # a row exists, so it only ever appears on the X-Trinity-Error-Code header.
    INTER_AGENT_DEPTH_EXCEEDED = "inter_agent_depth_exceeded"
    # A managed model source refused the call (trinity-enterprise#1597): never a
    # subscription or key fault, never counted by the AUTH breaker, never walked.
    MODEL_SOURCE_REFUSED = "model_source_refused"
    # A chat turn outside the agent's own conversation was not sent
    # (trinity-enterprise#1849): the agent's image cannot keep it apart (409;
    # the owner rebuilds and restarts), or that could not be checked (502;
    # retrying works). Only a sync /chat answers them.
    AGENT_IMAGE_OUTDATED = "agent_image_outdated"
    ISOLATION_CHECK_FAILED = "isolation_check_failed"


@dataclass
class TaskExecutionResult:
    """Result of a task execution."""
    execution_id: str
    status: str                         # TaskExecutionStatus value
    response: str                       # Sanitized response text
    cost: Optional[float] = None
    context_used: Optional[int] = None
    context_max: Optional[int] = None
    session_id: Optional[str] = None    # Claude Code session ID
    execution_log: Optional[str] = None # Sanitized JSON transcript
    raw_response: dict = field(default_factory=dict)
    error: Optional[str] = None
    error_code: Optional[TaskExecutionErrorCode] = None
    # #1083: True when the turn was dispatched fire-and-forget (agent ACK'd 202)
    # and will be finalized by the result-callback endpoint. The persisted row
    # stays `running`; this flag is in-memory only so the caller (scheduler
    # async-poll) keeps polling instead of treating the ACK as a terminal.
    dispatched_async: bool = False
    # #2638: the SUB-003 switch that happened during this turn, if any — the
    # `handle_subscription_failure` / `ensure_serviceable_subscription` /
    # `fallback_to_api_key` result dict (`switched`, `new_subscription`,
    # `pre_dispatch`, `fallback`). In-memory only, like `dispatched_async`.
    #
    # It exists because "this failed" and "this failed on a subscription the
    # agent is no longer using" are different answers to the caller. Before it,
    # a turn that failed AFTER a successful switch was reported to the Workspace
    # as `retryable=False` — while the agent sat on a fresh subscription and a
    # re-send would very likely have worked (#2638 gap 4).
    subscription_switch: Optional[dict] = None
    # #1512: the run was a script playbook, so `error` is the platform's own
    # first line followed by what the script printed. See `failure_words`.
    script_run: bool = False


def failure_words(result) -> str:
    """The part of a failed result's ``error`` a status reader may match on.

    Readers answer 429 on "at capacity" and 504 on "timed out". A script's
    output rides in ``error`` below the platform's first line, and matching it
    would let the script pick the HTTP answer: "busy, try again" for a run that
    failed and may have acted. A model run's text is returned whole.
    """
    error = getattr(result, "error", None) or ""
    return error.partition("\n")[0] if getattr(result, "script_run", False) is True else error


@dataclass
class TerminalEnvelope:
    """Normalized, pre-classified terminal contract consumed by ``apply_result``
    (#1083).

    The single input shape for finalizing an execution, whether the terminal is
    produced inline (sync path) or arrives over the result-callback endpoint.
    ``apply_result`` derives every persisted field (cost rollup, context, tool
    calls, compact metadata, salvage) from these raw-ish inputs — it never
    re-runs the error classifier, so ``error_code`` MUST already be set by the
    producer (the substring/status classification stays in ``execute_task``).

    Fields:
        status: ``TaskExecutionStatus.SUCCESS`` or ``.FAILED`` — selects the
            success-style (reconcile-on-lost-CAS) vs failure-style applier.
        response: raw response text (success). Sanitized inside ``apply_result``.
        error: failure message (failure).
        error_code: pre-classified ``TaskExecutionErrorCode`` — only ``AUTH``
            feeds the dispatch breaker (D10).
        metadata: raw agent metadata dict (cost_usd, context_window, tokens,
            compact_events, session_id). Sanitized for the salvage path.
        execution_log: raw transcript list (success) or None.
        session_id: raw ``response_data['session_id']`` (may be None — the
            persisted ``claude_session_id`` falls back to ``metadata['session_id']``).
        retry_count: #678 in-line retry count for the terminal write.
        previous_attempt_cost: #678 R2 — failed-first-attempt cost rolled into
            the terminal cost write.
        execution_time_ms: wall-clock used for the activity-completion detail.
        completed_at: #3589 — the instant the PRODUCER says the turn ended
            (aware UTC), threaded to both terminal writers so ``duration_ms``
            measures the turn, not the turn plus however late the terminal
            reached the backend. ``None`` (the sync path, every current agent
            image) → the writers stamp now.
        raw_response: full response dict threaded back via ``TaskExecutionResult``
            (Session router consumes ``compact_events``); empty for callbacks.
    """
    execution_id: Optional[str]
    status: str
    response: Optional[str] = None
    error: Optional[str] = None
    error_code: Optional[TaskExecutionErrorCode] = None
    metadata: dict = field(default_factory=dict)
    execution_log: Any = None
    session_id: Optional[str] = None
    retry_count: Optional[int] = None
    previous_attempt_cost: float = 0.0
    execution_time_ms: Optional[int] = None
    completed_at: Optional[datetime] = None
    raw_response: dict = field(default_factory=dict)


def _aware_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Pydantic parses an ISO string without an offset to a NAIVE datetime;
    the writers subtract an aware ``started_at`` from it, so normalize here
    (naive = UTC, the ``parse_iso_timestamp`` convention)."""
    if dt is None:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def terminal_from_callback_payload(
    payload: Any, execution_id: str, agent_name: Optional[str] = None
) -> TerminalEnvelope:
    """Normalize an agent-reported terminal (the #1083 ``ExecutionResultEnvelope``
    shape) into the ``TerminalEnvelope`` ``apply_result`` consumes.

    ONE classification for both readers of that shape: the result-callback
    endpoint (``routers/agents.py``) and, since #2944, the cleanup watchdog
    claiming a terminal the agent retained after the backend lost the held-open
    connection. Two copies of this mapping would be two places for the
    auth-is-never-cancellation rule below to drift.

    #679: 3-way map — ``success``→SUCCESS, ``cancelled``→CANCELLED, everything
    else (incl. unknown forward-compat values) →FAILED.

    Finding 2 (CSO 2026-06-22): an auth/rate terminal must NOT be reclassified
    as a clean cancellation even when the agent labels it "cancelled". The agent
    side already guards this (``result_callback._is_auth_or_rate``), but the
    backend is the trust boundary — a buggy or mixed-version agent that reports
    ``status:"cancelled"`` carrying ``error_code:"auth"`` (or an auth/rate
    ``terminal_reason``) would otherwise silently dodge the AUTH dispatch
    breaker / SUB-003 auto-switch.

    ``payload`` is duck-typed (the Pydantic model or any object with the same
    attributes) so this leaf keeps importing nothing at module level; the
    status enum is resolved lazily for the same reason.
    """
    from models import TaskExecutionStatus  # noqa: WPS433 — leaf stays import-free at module level

    is_auth_or_rate = (
        getattr(payload, "error_code", None) == TaskExecutionErrorCode.AUTH.value
        or getattr(payload, "terminal_reason", None) in ("auth", "rate_limit")
    )
    raw_status = getattr(payload, "status", None)
    if raw_status == "success":
        status = TaskExecutionStatus.SUCCESS
    elif raw_status == "cancelled" and not is_auth_or_rate:
        status = TaskExecutionStatus.CANCELLED
    else:
        status = TaskExecutionStatus.FAILED

    error_code: Optional[TaskExecutionErrorCode] = None
    raw_code = getattr(payload, "error_code", None)
    if raw_code:
        try:
            error_code = TaskExecutionErrorCode(raw_code)
        except ValueError:
            # Unknown codes are non-fatal — apply_result only special-cases AUTH.
            error_code = None

    error_text = getattr(payload, "error", None)
    # trinity-enterprise#1597: a managed model source's refusal, typed or (an
    # older reading) labelled "auth" — coded, and stored tagged with its words.
    from services.failure_classifier import is_model_source_refusal  # noqa: WPS433

    if (
        error_code is not None
        and error_code.value == TaskExecutionErrorCode.MODEL_SOURCE_REFUSED.value
    ) or (
        error_code is not None
        and error_code.value == TaskExecutionErrorCode.AUTH.value
        and is_model_source_refusal(error_text or "")
    ):
        from services.model_source_provider import refusal_row_text  # noqa: WPS433

        error_code = TaskExecutionErrorCode.MODEL_SOURCE_REFUSED
        error_text = refusal_row_text(agent_name or "", error_text or "")

    # #3012: an agent image older than #3012 reports a model the CLI refused as
    # 503 → error_code "auth", which would trip the AUTH dispatch breaker. The
    # error text says what it really was.
    if error_code is not None and error_code.value == TaskExecutionErrorCode.AUTH.value:
        from services.failure_classifier import (  # noqa: WPS433 — leaf, lazy like above
            is_model_rejection,
            is_prompt_too_long,
            is_turn_check_unavailable,
        )

        reported = getattr(payload, "error", None) or ""
        if is_model_rejection(reported):
            error_code = TaskExecutionErrorCode.MODEL_UNSUPPORTED
        # #3849: the agent labels its prompt-length 503 "auth" too.
        elif is_prompt_too_long(reported):
            error_code = TaskExecutionErrorCode.AGENT_ERROR
        # trinity-enterprise#978: an image older than it answers "could not
        # check whose turn this is" 503, labelled "auth".
        elif is_turn_check_unavailable(reported):
            error_code = TaskExecutionErrorCode.TURN_CHECK_UNAVAILABLE

    # #3988: the callback names the agent's turn-limit 422 by terminal_reason
    # only (result_callback._STATUS_MAP: 422 → (None, "max_turns")). The agent's
    # only 422 is that answer, so the label is trusted as it is on pull.
    if error_code is None and getattr(payload, "terminal_reason", None) == "max_turns":
        error_code = TaskExecutionErrorCode.MAX_TURNS

    return TerminalEnvelope(
        execution_id=execution_id,
        status=status,
        response=getattr(payload, "response", None),
        error=error_text,
        error_code=error_code,
        metadata=getattr(payload, "metadata", None) or {},
        execution_log=getattr(payload, "execution_log", None),
        session_id=getattr(payload, "session_id", None),
        execution_time_ms=getattr(payload, "execution_time_ms", None),
        completed_at=_aware_utc(getattr(payload, "completed_at", None)),  # #3589
    )
