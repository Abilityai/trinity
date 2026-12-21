"""
Domain signals shared across the chat/task service split (#1483).

A dependency-free leaf module: the chat services return / raise these instead of
touching FastAPI, and the thin router (``routers/chat.py``) maps them 1:1 to
HTTP. This keeps Invariant #1 ("services hold no HTTP") intact — the split moved
business logic out of the router, and the router keeps only the domain→HTTP
translation.

  * ``ChatAdmission`` / ``ChatExecutionContext`` — the handoff NamedTuples the
    ``/chat`` slices pass forward (relocated verbatim from ``routers/chat.py``;
    they are ``NamedTuple``, not Pydantic ``BaseModel``, so Invariant #14 does
    not apply).
  * ``ChatAdmissionReplay`` — an idempotent-replay outcome: the admission gate
    matched a prior request. The router builds the 200 ``JSONResponse`` (with the
    ``X-Idempotent-Replay`` header) or the 409 in-flight error.
  * ``ChatDispatchError`` — an HTTP-free error carrying the exact
    (status_code, detail, headers) the router raises as an ``HTTPException``.
    The service builds the domain payload (an error dict/string); the status code
    is a mapping hint, not a FastAPI import.
  * ``InterAgentDepthExceeded`` — an agent-to-agent hop past the configured
    chain depth (#2806). Each router maps it explicitly to a named 403.
"""
from __future__ import annotations

from typing import NamedTuple, Optional

from services.execution_envelope import TaskExecutionErrorCode


def chat_trigger(
    x_source_agent: Optional[str], x_via_mcp: Optional[str], *, connector_key: bool = False,
) -> str:
    """``triggered_by`` of a ``POST /chat`` turn (#96, #3127): ``agent`` for
    agent-to-agent, ``mcp`` for a user's MCP call, ``chat`` otherwise. Admission
    (pull routing), the skill gate and the execution row read the same value.

    A connector key's turn is always ``mcp`` (#5227), with or without
    ``X-Via-MCP``: its row names nobody, and ``mcp`` with nobody on it is a
    visitor's turn, so the owner's visitor switch decides the shell for every
    caller of the key."""
    if connector_key:
        return "mcp"
    if x_source_agent:
        return "agent"
    if x_via_mcp:
        return "mcp"
    return "chat"


class ChatAdmission(NamedTuple):
    """Result of the chat admission gate (#1026 slice 1) when a request is
    cleared to proceed. Carries the values the rest of the endpoint needs."""
    idem: object
    execution_id: str
    capacity_result: object
    capacity: object
    queue_result: str
    chat_timeout: int
    # #2806: the depth to stamp on the child row — None for a non-agent
    # principal (a root). Last, with a default, so the NamedTuple stays
    # positionally compatible.
    chain_depth: Optional[int] = None
    # trinity-enterprise#752: the skill gate's decision (a
    # `skill_gate_service.GateDecision`), recorded by the row's setup once the
    # execution the agent will receive exists — never under this admission's
    # capacity-slot id. Last, with a default, for the same reason.
    gate: Optional[object] = None


class ChatExecutionContext(NamedTuple):
    """Execution-setup handoff for chat_with_agent (#1026 slice 2). Carries the
    records/ids the downstream execute+finalize body consumes. As with
    ChatAdmission (slice 1), every field here is referenced downstream — leaving
    one out strands a local and NameErrors the admitted path."""
    execution: object
    task_execution_id: object
    triggered_by: str
    subscription_id: object
    collaboration_activity_id: object
    chat_activity_id: object
    session: object
    is_queued: bool
    # trinity-enterprise#752: a self-approved turn of a gated skill runs in its
    # own session, never the agent's shared one (the next caller would resume
    # it with the skill loaded). With a default.
    # trinity-enterprise#1837: true for every turn outside the agent's own
    # conversation (`chat_conversation.conversation_for`).
    isolated_session: bool = False
    # trinity-enterprise#1837: such a turn continues the caller's own
    # conversation, kept on their chat session (a person's direct turn).
    person_conversation: bool = False


class ChatAdmissionReplay(NamedTuple):
    """Idempotent-replay signal (RELIABILITY-006, #525). The router turns this
    into the 200 replay ``JSONResponse`` (``snapshot`` or a default body) or, when
    ``in_flight``, the 409 ``request_in_progress`` error."""
    execution_id: str
    in_flight: bool
    snapshot: object  # dict | None (None ⇒ router supplies the endpoint's default)


class ChatDispatchError(Exception):
    """HTTP-free domain error the thin router maps 1:1 to an ``HTTPException``.

    Carries the *already-computed* domain payload (``detail`` — a str or dict) plus
    the status code + optional headers so the router does a single
    ``raise HTTPException(status_code=e.status_code, detail=e.detail, headers=e.headers)``.
    No ``fastapi`` import in the service layer.
    """

    def __init__(self, status_code: int, detail, headers: Optional[dict] = None):
        super().__init__(detail if isinstance(detail, str) else str(detail))
        self.status_code = status_code
        self.detail = detail
        self.headers = headers


# The one spelling, shared with the X-Trinity-Error-Code vocabulary.
INTER_AGENT_DEPTH_EXCEEDED = TaskExecutionErrorCode.INTER_AGENT_DEPTH_EXCEEDED.value


class InterAgentDepthExceeded(Exception):
    """An agent-to-agent hop past ``inter_agent_max_chain_depth`` (#2806).

    Raised by ``dispatch_admission_service.enforce_inter_agent_depth`` before any
    idempotency claim, capacity slot or execution row exists. Not retryable:
    the depth only falls when the caller's own running turns finish, so the
    message tells the calling model to stop rather than retry or re-route.

    ``exhausted_by`` (#4357) names the hop that set the depth: the caller's
    deepest running row (``execution_id``, ``chain_depth``, ``triggered_by``,
    ``source_agent`` — its own row, no person or channel data), or
    ``{"kind": "event_claim", "chain_depth"}`` when the signed event loopback
    claim set it, or None when it could not be read.
    """

    # What lowers the depth. Worded so it never claims more than the guard does:
    # every hop counts from the deepest RUNNING row, whoever started the turn.
    RESETS = (
        "The depth falls when that execution finishes: every call you make counts "
        "from the deepest of your executions still running. A turn a person starts "
        "(a chat, an answered or cancelled ask) and a reminder start no depth of "
        "their own, and a wake when a run you delegated ends stands where you stood "
        "when you delegated."
    )

    def __init__(
        self, caller: Optional[str], target: str, depth: int, max_depth: int,
        exhausted_by: Optional[dict] = None,
    ):
        super().__init__(
            f"{INTER_AGENT_DEPTH_EXCEEDED}: {caller} -> {target} at depth {depth} > {max_depth}"
        )
        self.caller = caller
        self.target = target
        self.depth = depth
        self.max_depth = max_depth
        self.exhausted_by = exhausted_by

    def _hop_sentence(self) -> str:
        hop = self.exhausted_by
        if not hop:
            return ""
        if hop.get("kind") == "event_claim":
            return (
                f" The event that started this turn already carried depth "
                f"{hop.get('chain_depth')}."
            )
        via = f", called by `{hop['source_agent']}`" if hop.get("source_agent") else ""
        return (
            f" Your running execution `{hop.get('execution_id')}` "
            f"({hop.get('triggered_by') or 'unknown trigger'}{via}) stands at depth "
            f"{hop.get('chain_depth')}, so this call would be depth {self.depth}."
        )

    def detail(self) -> dict:
        return {
            "error": INTER_AGENT_DEPTH_EXCEEDED,
            "depth": self.depth,
            "max_depth": self.max_depth,
            "caller": self.caller,
            "target": self.target,
            "exhausted_by": self.exhausted_by,
            "resets": self.RESETS,
            "message": (
                f"Inter-agent chain depth limit reached ({self.depth} > {self.max_depth})."
                f"{self._hop_sentence()} "
                "Do not retry this call or route it through another agent; finish your "
                "turn with what you have and report back to your caller."
            ),
        }


# Run-context admission (an edition slot in dispatch_admission_service): the
# code a provider fault refuses with. A provider's own refusals carry its codes.
RUN_CONTEXT_CHECK_FAILED = "run_context_check_failed"


class DelegationRefused(Exception):
    """An agent-to-agent call refused by the run-context admission slot.

    Raised by ``dispatch_admission_service.admit_run_context`` (inside
    ``enforce_inter_agent_depth``) before any idempotency claim, capacity slot
    or execution row exists. Mapped to a named 403 by the same handler as
    ``InterAgentDepthExceeded``: every route that reaches it has already
    answered its access dependency, so the 403 discloses nothing about whether
    a target exists (Invariant #8).
    """

    def __init__(self, caller: Optional[str], target: str, code: str, message: str):
        super().__init__(f"{code}: {caller} -> {target}")
        self.caller = caller
        self.target = target
        self.code = code
        self.message = message

    def detail(self) -> dict:
        return {
            "error": self.code,
            "caller": self.caller,
            "target": self.target,
            "message": self.message,
        }
