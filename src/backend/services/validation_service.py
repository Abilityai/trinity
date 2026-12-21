"""
Validation Service — Post-execution business validation (VALIDATE-001).

Runs a clean-context Claude session after task execution to verify
that the business task was actually completed correctly.

The validation session:
- Runs on the same agent (has access to workspace, tools, state)
- Uses a clean context (new Claude session, no carry-over from execution)
- Receives explicit auditor framing — this is a validation exercise
- Produces structured output: pass/fail with evidence

Flow:
    1. Execution completes successfully (technical status)
    2. If schedule.validation_enabled, and the run had its schedule's own
       access (a reviewed Run now with the access of the person who started it
       is recorded `not_validated_caller_access` instead):
        a. Create validation execution record (linked to original)
        b. Build auditor prompt with execution context
        c. Run validation via TaskExecutionService
        d. Parse response and update business_status
        e. On failure: notify operator queue
"""

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from database import db
from models import BusinessStatus
from services import turn_tier_service
from services.task_execution_service import TaskExecutionService, TaskExecutionResult

logger = logging.getLogger(__name__)


# JSON response contract the parser relies on; shared by the default prompt and
# the custom-instructions frame so an operator prompt cannot drop it.
_RESPONSE_FORMAT = """## Response Format
Respond with a JSON object (and nothing else):
```json
{
  "status": "pass" | "fail" | "partial",
  "summary": "One sentence summary of validation result",
  "items": [
    {
      "check": "What was verified",
      "result": "pass" | "fail",
      "evidence": "What was found or not found"
    }
  ],
  "recommendation": "Action to take if failed (optional)"
}
```"""
_RESPONSE_FORMAT_ESCAPED = _RESPONSE_FORMAT.replace("{", "{{").replace("}", "}}")


# ---------------------------------------------------------------------------
# Default validation prompt template
# ---------------------------------------------------------------------------

DEFAULT_VALIDATION_PROMPT = """You are an AUDITOR, not an executor. Your task is to VALIDATE whether the previous execution successfully completed its intended work.

## Important Context
- This is a POST-EXECUTION validation session
- You are reviewing work that was ALREADY ATTEMPTED by this agent in a previous execution
- You have access to the same workspace, tools, and files as the executor
- Your job is to VERIFY completion, not to DO the work

## Original Task
The agent was asked to perform:
```
{original_message}
```

## Execution Output
The execution produced this response:
```
{execution_response}
```

## Your Validation Task
1. Check if the work was actually completed (not just claimed to be done)
2. Verify any artifacts, files, or changes mentioned in the response exist
3. Check for completeness — were all parts of the task addressed?
4. Look for errors, partial completions, or hallucinated success claims

""" + _RESPONSE_FORMAT_ESCAPED + """

Begin your validation now. Remember: you are AUDITING, not executing."""


# ---------------------------------------------------------------------------
# Validation result types
# ---------------------------------------------------------------------------

class ValidationStatus(str, Enum):
    """Result status from validation."""
    PASS = "pass"
    FAIL = "fail"
    PARTIAL = "partial"
    ERROR = "error"  # Validation itself failed (timeout, parse error, etc.)
    # #2959: nothing to inspect — decided by the platform from the input, never
    # accepted from a validator's own answer (see _parse_validation_response).
    UNAVAILABLE = "unavailable"


# Verdicts a validator may return. UNAVAILABLE is deliberately absent: a
# validator able to award itself "unavailable" could silence its own alert.
_VALIDATOR_VERDICTS = frozenset(
    {ValidationStatus.PASS, ValidationStatus.FAIL, ValidationStatus.PARTIAL, ValidationStatus.ERROR}
)

# #2959: how much of the run's response the validator sees. A run's status line
# is its LAST line, so an over-cap response keeps a short head (the opening
# context) and a long tail, never just the head.
_RESPONSE_CAP = 16_000
_RESPONSE_HEAD = 4_000
_RESPONSE_TAIL = _RESPONSE_CAP - _RESPONSE_HEAD

# A custom `validation_prompt` is documented as auditor INSTRUCTIONS. Unless it
# is a full template (it names `{execution_response}`), the run's data is framed
# around it here — otherwise the validator is never shown the run (#2959).
_CUSTOM_INSTRUCTIONS_FRAME = """You are an AUDITOR, not an executor. You are reviewing work this agent ALREADY ATTEMPTED in a previous execution. Verify it; do not redo it.

## Original Task
```
{original_message}
```

## Execution Output
```
{execution_response}
```

## Validation Instructions
{custom_instructions}

""" + _RESPONSE_FORMAT


def _substitute(template: str, values: dict) -> str:
    """Single-pass `{name}` substitution for the given names only.

    Unlike str.format it leaves every other brace alone, and unlike chained
    str.replace a value containing a placeholder is never substituted again.
    """
    pattern = re.compile(r"\{(" + "|".join(map(re.escape, values)) + r")\}")
    return pattern.sub(lambda m: str(values[m.group(1)]), template)


@dataclass
class ValidationResult:
    """Parsed result from validation execution."""
    status: ValidationStatus
    summary: str
    items: list  # List of {check, result, evidence} dicts
    recommendation: Optional[str] = None
    raw_response: Optional[str] = None


# ---------------------------------------------------------------------------
# Independent-referee seam (ent#277)
# ---------------------------------------------------------------------------
#
# VALIDATE-001 above runs the auditor as the SAME agent: same model, same
# provider, same container, with the workspace and tools still reachable. That
# is useful — it can check whether a file really exists — but it is not an
# independent referee. It shares the failure mode it is meant to catch: when a
# provider retunes the model, the auditor drifts with the executor.
#
# This seam lets an entitled module register a referee that judges the SAME
# execution using a DIFFERENT model, called directly by the backend with only
# the transcript as input — no workspace, no tools, nothing the agent can write
# to. That independence is the point (ent#205's core invariant), not merely the
# model change.
#
# Edition-agnostic by construction: OSS owns the hook and the graceful-
# degradation contract; the entitled module owns provider routing, config, and
# storage. With nothing registered, `get_referee()` returns None and every code
# path below behaves exactly as it did before this change.

# A referee is an async callable:
#     (execution_id, agent_name, original_message, execution_response)
#         -> ValidationResult | None
# `execution_id` is passed so the module can correlate its stored verdict with
# the execution being judged — it is an identifier, not a capability, and the
# referee still receives no workspace, tools, or session.
# Returning None means "no verdict available" (not configured for this agent, or
# the provider was unreachable) — the caller degrades, never fails the run.
_referee = None


def register_referee(fn) -> None:
    """Register the independent referee. Called once by an entitled module."""
    global _referee
    _referee = fn
    logger.info("[Validation] independent referee registered: %s", getattr(fn, "__qualname__", fn))


def get_referee():
    """The registered referee, or None in OSS-only builds."""
    return _referee


# ---------------------------------------------------------------------------
# Validation Service
# ---------------------------------------------------------------------------

class ValidationService:
    """Service for running post-execution business validation."""

    def __init__(self, task_execution_service: TaskExecutionService = None):
        """Initialize validation service.

        Args:
            task_execution_service: Optional TaskExecutionService instance.
                If not provided, creates a new one.
        """
        self._task_service = task_execution_service or TaskExecutionService()

    async def validate_execution(
        self,
        execution_id: str,
        agent_name: str,
        schedule_id: str,
        original_message: str,
        execution_response: str,
        custom_prompt: Optional[str] = None,
        timeout_seconds: int = 120,
    ) -> ValidationResult:
        """Run validation on a completed execution.

        Creates a validation execution record, runs the auditor session,
        parses the result, and updates the original execution's business_status.

        Args:
            execution_id: The original execution to validate.
            agent_name: The agent to run validation on.
            schedule_id: The schedule that triggered the original execution.
            original_message: The original task message.
            execution_response: The response from the original execution.
            custom_prompt: Optional custom auditor prompt (uses default if None).
            timeout_seconds: Timeout for validation task.

        Returns:
            ValidationResult with status, summary, and item details.
        """
        # 0a. A run with the access of the person who started it (a reviewed
        # Run now), not its schedule's own: no validation turn and no referee
        # follow it. The switch and the prompt are read when the run ends, and
        # the validation turn has the schedule's own access. The read and the
        # write run in a thread, off the event loop (#4674).
        if await asyncio.to_thread(lambda: self._ran_with_caller_access(execution_id, agent_name)):
            logger.info(
                "[Validation] execution %s on agent '%s' had the access of the person "
                "who started it — recording %s, no validator run",
                execution_id, agent_name, BusinessStatus.NOT_VALIDATED_CALLER_ACCESS.value,
            )
            await asyncio.to_thread(lambda: db.update_business_status(
                execution_id=execution_id,
                business_status=BusinessStatus.NOT_VALIDATED_CALLER_ACCESS,
            ))
            return ValidationResult(
                status=ValidationStatus.UNAVAILABLE,
                summary=("Not validated: this run had the access of the person who started it, "
                         "not the schedule's own"),
                items=[],
                raw_response=None,
            )

        # 0. #2959: nothing to inspect is not a verdict about the job. Decided
        # here, before any referee or validator is paid to judge blind:
        # recorded as `validation_unavailable`, no alert, and never a PASS.
        if not (execution_response or "").strip():
            logger.warning(
                "[Validation] execution %s on agent '%s' has an empty response — "
                "recording %s, no validator run",
                execution_id, agent_name, BusinessStatus.VALIDATION_UNAVAILABLE.value,
            )
            db.update_business_status(
                execution_id=execution_id,
                business_status=BusinessStatus.VALIDATION_UNAVAILABLE,
            )
            return ValidationResult(
                status=ValidationStatus.UNAVAILABLE,
                summary="Validation unavailable: the execution produced no response to inspect",
                items=[],
                raw_response=None,
            )

        # 1. Mark original execution as pending validation
        db.update_business_status(execution_id, BusinessStatus.PENDING_VALIDATION)

        # 1b. ent#277 — independent referee, when an entitled module registered
        # one AND it is configured for this agent. A verdict here REPLACES the
        # same-agent auditor rather than running alongside it: two validations
        # per execution doubles cost and latency, and when they disagree there
        # is no principled tie-break — the whole argument for the referee is
        # that the same-agent auditor shares the executor's drift, so it is not
        # the one to defer to.
        #
        # Graceful degradation is the contract (AC): a referee that cannot
        # answer returns None, and we fall through to the same-agent path
        # below. It never raises into the caller — an execution that already
        # succeeded must not be failed by its own validation being unavailable.
        referee = get_referee()
        if referee is not None:
            try:
                verdict = await referee(
                    execution_id=execution_id,
                    agent_name=agent_name,
                    original_message=original_message,
                    execution_response=execution_response,
                )
            except Exception:
                logger.exception(
                    "[Validation] referee raised for execution=%s; "
                    "degrading to the same-agent auditor", execution_id,
                )
                verdict = None

            if verdict is not None:
                business_status = self._map_validation_to_business_status(verdict.status)
                # No `validation_execution_id` is passed: the referee is a
                # backend-side provider call, so it deliberately creates NO
                # execution row — it consumes no slot and no agent capacity, and
                # cannot be mistaken for work the agent performed. The verdict
                # travels back to the caller; the entitled module persists it to
                # its own store.
                db.update_business_status(
                    execution_id=execution_id,
                    business_status=business_status,
                )
                if verdict.status in (ValidationStatus.FAIL, ValidationStatus.PARTIAL):
                    await self._notify_operator_on_failure(
                        execution_id=execution_id,
                        agent_name=agent_name,
                        validation_result=verdict,
                    )
                return verdict

        # 2. Build the auditor prompt
        validation_prompt = self._build_validation_prompt(
            original_message=original_message,
            execution_response=execution_response,
            custom_prompt=custom_prompt,
        )

        # 3. Create validation execution record
        validation_execution = db.create_validation_execution(
            validates_execution_id=execution_id,
            agent_name=agent_name,
            schedule_id=schedule_id,
            message=validation_prompt[:500] + "..." if len(validation_prompt) > 500 else validation_prompt,
            timeout_seconds=timeout_seconds,
        )

        if not validation_execution:
            logger.error(f"Failed to create validation execution for {execution_id}")
            return ValidationResult(
                status=ValidationStatus.ERROR,
                summary="Failed to create validation execution record",
                items=[],
                raw_response=None,
            )

        validation_execution_id = validation_execution.id

        try:
            # 4. Run validation via TaskExecutionService
            # #3114: on a pull pilot the validation turn is queued and
            # awaited here.
            from services.task_execution_service import dispatch_and_await_terminal

            result = await dispatch_and_await_terminal(
                service=self._task_service,
                agent_name=agent_name,
                message=validation_prompt,
                # trinity-enterprise#751: the operator-authored part is the only
                # request here; the original message and response are context.
                request_text=custom_prompt or "",
                triggered_by="validation",
                timeout_seconds=timeout_seconds,
                execution_id=validation_execution_id,
            )

            # 5. Parse validation response
            validation_result = self._parse_validation_response(result)

            # 6. Update business status based on result
            business_status = self._map_validation_to_business_status(validation_result.status)
            db.update_business_status(
                execution_id=execution_id,
                business_status=business_status,
                validation_execution_id=validation_execution_id,
            )

            # 7. Notify operator on failure
            if validation_result.status in (ValidationStatus.FAIL, ValidationStatus.PARTIAL):
                await self._notify_operator_on_failure(
                    execution_id=execution_id,
                    agent_name=agent_name,
                    validation_result=validation_result,
                )

            return validation_result

        except Exception as e:
            logger.error(f"Validation failed for execution {execution_id}: {e}")

            # Mark as failed validation
            db.update_business_status(
                execution_id=execution_id,
                business_status=BusinessStatus.FAILED_VALIDATION,
                validation_execution_id=validation_execution_id,
            )

            return ValidationResult(
                status=ValidationStatus.ERROR,
                summary=f"Validation error: {str(e)}",
                items=[],
                raw_response=None,
            )

    @staticmethod
    def _ran_with_caller_access(execution_id: str, agent_name: str) -> bool:
        """Whether the run being validated had the access of the person who
        started it rather than its schedule's own
        (`turn_tier_service.run_has_caller_access`). True when it cannot be
        told; False when there is no such row, which carries no person (the
        scheduler only asks about a run it has just finished)."""
        try:
            execution = db.get_execution(execution_id)
        except Exception:  # noqa: BLE001 - fail closed, as the rating does
            logger.warning("[Validation] could not read execution %s", execution_id)
            return True
        if execution is None:
            return False
        return turn_tier_service.run_has_caller_access(db, agent_name, execution)

    def _build_validation_prompt(
        self,
        original_message: str,
        execution_response: str,
        custom_prompt: Optional[str] = None,
    ) -> str:
        """Build the auditor prompt for validation.

        Args:
            original_message: The original task message.
            execution_response: The response from the original execution.
            custom_prompt: Optional custom prompt template.

        Returns:
            The formatted validation prompt.
        """
        # #2959: keep head AND tail — the status line a validator is usually
        # asked to find is the response's last line.
        response = execution_response or "(no response)"
        if len(response) > _RESPONSE_CAP:
            omitted = len(response) - _RESPONSE_CAP
            response = (
                response[:_RESPONSE_HEAD]
                + f"\n\n[... {omitted} characters omitted from the middle of the "
                f"response (truncated for validation) ...]\n\n"
                + response[-_RESPONSE_TAIL:]
            )

        values = {"original_message": original_message, "execution_response": response}

        if not custom_prompt:
            return DEFAULT_VALIDATION_PROMPT.format(**values)

        if "{execution_response}" not in custom_prompt:
            # Instructions, not a template: frame the run's data around them.
            # Single-pass substitution, not format — the instructions are
            # operator text and may carry literal braces.
            return _substitute(
                _CUSTOM_INSTRUCTIONS_FRAME,
                {**values, "custom_instructions": custom_prompt},
            )

        # A full template. Honour str.format escapes ({{ }}) where it parses;
        # literal braces (a pasted JSON example) fall back to plain substitution
        # instead of raising before any validator runs. AttributeError /
        # TypeError are field lookups on the str values (`{x.attr}`, `{x[k]}`);
        # any raise here would leave the parent in pending_validation.
        try:
            return custom_prompt.format(**values)
        except (KeyError, IndexError, ValueError, AttributeError, TypeError):
            return _substitute(custom_prompt, values)

    def _parse_validation_response(self, result: TaskExecutionResult) -> ValidationResult:
        """Parse the validation response from Claude.

        Attempts to extract JSON from the response. Falls back to text analysis
        if JSON parsing fails.

        Args:
            result: The TaskExecutionResult from validation execution.

        Returns:
            Parsed ValidationResult.
        """
        raw_response = result.response or ""

        # Check for execution failure. #679: a CANCELLED validation turn never
        # actually validated anything — treat it as a non-success ERROR, not an
        # empty response to be parsed as a validation verdict.
        if result.status in ("failed", "cancelled"):
            return ValidationResult(
                status=ValidationStatus.ERROR,
                summary=f"Validation execution {result.status}: {result.error or 'Unknown error'}",
                items=[],
                raw_response=raw_response,
            )

        # Try to extract JSON from response
        try:
            # Look for JSON object in the response
            json_match = re.search(r'\{[\s\S]*\}', raw_response)
            if json_match:
                data = json.loads(json_match.group())

                status_str = data.get("status", "error").lower()
                status = ValidationStatus(status_str) if status_str in [s.value for s in _VALIDATOR_VERDICTS] else ValidationStatus.ERROR

                return ValidationResult(
                    status=status,
                    summary=data.get("summary", "No summary provided"),
                    items=data.get("items", []),
                    recommendation=data.get("recommendation"),
                    raw_response=raw_response,
                )

        except (json.JSONDecodeError, ValueError) as e:
            logger.warning(f"Failed to parse validation JSON: {e}")

        # Fallback: analyze text for pass/fail indicators
        response_lower = raw_response.lower()

        if any(word in response_lower for word in ["pass", "successful", "verified", "confirmed", "complete"]):
            if not any(word in response_lower for word in ["fail", "error", "missing", "incomplete", "not found"]):
                return ValidationResult(
                    status=ValidationStatus.PASS,
                    summary="Validation passed (inferred from text)",
                    items=[],
                    raw_response=raw_response,
                )

        if any(word in response_lower for word in ["fail", "error", "missing", "incomplete", "not found", "not done"]):
            return ValidationResult(
                status=ValidationStatus.FAIL,
                summary="Validation failed (inferred from text)",
                items=[],
                raw_response=raw_response,
            )

        # Default to partial if unclear
        return ValidationResult(
            status=ValidationStatus.PARTIAL,
            summary="Validation result unclear — manual review recommended",
            items=[],
            raw_response=raw_response,
        )

    def _map_validation_to_business_status(self, validation_status: ValidationStatus) -> str:
        """Map validation status to business status.

        Args:
            validation_status: The validation result status.

        Returns:
            The corresponding BusinessStatus value.
        """
        mapping = {
            ValidationStatus.PASS: BusinessStatus.VALIDATED,
            ValidationStatus.FAIL: BusinessStatus.FAILED_VALIDATION,
            ValidationStatus.PARTIAL: BusinessStatus.FAILED_VALIDATION,
            ValidationStatus.ERROR: BusinessStatus.FAILED_VALIDATION,
            ValidationStatus.UNAVAILABLE: BusinessStatus.VALIDATION_UNAVAILABLE,
        }
        return mapping.get(validation_status, BusinessStatus.FAILED_VALIDATION)

    async def _notify_operator_on_failure(
        self,
        execution_id: str,
        agent_name: str,
        validation_result: ValidationResult,
    ):
        """Notify the operator queue when validation fails.

        Reports through the platform alert seam (#3246, #3254), NOT by writing
        the agent's operator-queue.json. This is a *platform* notification, so
        it must bypass the agent-authored sync-ingestion caps (per-agent
        rate/depth/size) — routing it through the agent file would flow it
        through `_sync_agent` and cap it (#1632). One pending row per execution
        (subject `validation_failed:<execution_id>`): a second failed
        validation of the same run updates that row. Nothing observes the
        failure clearing, so the kind's 14-day lifetime ends it. `val_` is a
        platform-reserved id prefix at the sync boundary (#1632), so an agent
        cannot pre-create (and thereby suppress) one.

        Args:
            execution_id: The original execution that failed validation.
            agent_name: The agent name.
            validation_result: The validation result details.
        """
        try:
            from services import platform_alerts
            outcome = platform_alerts.observe(
                agent_name, "validation_failed", execution_id,
                priority="high",
                title="Validation Failed",
                question=f"Execution validation failed: {validation_result.summary}",
                context={
                    "execution_id": execution_id,
                    "validation_status": validation_result.status.value,
                    "summary": validation_result.summary,
                    "items": validation_result.items,
                    "recommendation": validation_result.recommendation,
                },
            )
            logger.info(
                "Validation failure of execution %s reported to the operator queue for "
                "agent '%s' (%s)", execution_id, agent_name, outcome,
            )

        except Exception as e:
            # Best effort: building the reading from a referee's verdict is the
            # only part that can raise (observe never does), and it must not
            # fail validation.
            logger.warning(f"Failed to notify operator queue for agent '{agent_name}': {e}")


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

_validation_service: Optional[ValidationService] = None


def get_validation_service() -> ValidationService:
    """Get the singleton ValidationService instance."""
    global _validation_service
    if _validation_service is None:
        _validation_service = ValidationService()
    return _validation_service
