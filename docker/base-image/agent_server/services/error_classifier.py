"""Error classification and metadata recovery for Claude Code execution.

Extracted from `claude_code.py` per #122 (issue split). Three concerns live
here:

1. **Pattern detection** — ``_is_rate_limit_message``, ``_is_model_access_error``,
   ``_is_auth_failure_message`` decide what an error string is "about".

2. **Exit classification** — ``_diagnose_exit_failure`` and
   ``_classify_signal_exit`` translate a non-zero subprocess exit into a
   user-facing HTTP status + detail. Signal kills (SIGKILL/SIGTERM/SIGINT)
   must be classified BEFORE the auth-fallback heuristic gets a chance to
   misread "zero tokens processed" as an expired token (Issue #516).

3. **Empty-result recovery** — ``_recover_metadata_from_raw_messages`` and
   ``_classify_empty_result`` handle the stdout-pipe-race case where
   ``return_code == 0`` but the result line never reached the reader thread.
   The recovery prefers per-API-call usage on assistant messages over
   cumulative ``result.usage`` totals; the comment block in
   ``stream_parser.process_stream_line`` documents the invariant.
"""
from __future__ import annotations

import json
import logging
import os
import re
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple, TYPE_CHECKING

from ..utils.credential_sanitizer import sanitize_dict, sanitize_text
from . import execution_env

if TYPE_CHECKING:
    from ..models import ExecutionMetadata

logger = logging.getLogger(__name__)


def prompt_tokens_from_usage(usage: dict) -> int:
    """Total prompt size of one Claude API call, from its ``usage`` block.

    Anthropic reports the prompt in DISJOINT buckets: ``input_tokens`` is
    only the uncached part, while ``cache_read_input_tokens`` and
    ``cache_creation_input_tokens`` cover the rest. With prompt caching on,
    ``input_tokens`` alone is often 1-2 tokens, so all three are summed to
    get the context the call actually used.
    """
    return (
        (usage.get("input_tokens") or 0)
        + (usage.get("cache_read_input_tokens") or 0)
        + (usage.get("cache_creation_input_tokens") or 0)
    )


def _is_rate_limit_message(text: str) -> bool:
    """Check if a message indicates a subscription usage/rate limit error."""
    if not text:
        return False
    lower = text.lower()
    return any(pattern in lower for pattern in [
        "out of extra usage",
        "out of usage",
        "usage limit",
        "rate limit",
        "rate_limit",
        "resets ",  # "resets 1am (America/New_York)"
        "exceeded your",
        "quota exceeded",
    ])


def _is_model_access_error(text: str) -> bool:
    """Check if a message indicates a model access/subscription tier error."""
    if not text:
        return False
    lower = text.lower()
    return any(pattern in lower for pattern in [
        "model is not available",
        "not available on your subscription",
        "don't have access to",
        "model not found",
        "invalid model",
        "model access",
        "cannot access",
        "not supported by your plan",
    ])


# #3012: Claude Code refusing the requested model. Two shapes, both captured
# from the real CLI (exit 1, zero tokens, no API spend):
#   * CLI too old for the id: assistant ``error: "invalid_request"``,
#     ``api_error_code: "claude_code_version_too_old"``, text "API Error: 400
#     Claude Code 2.1.278 does not support this model; version 2.1.280 or newer
#     is required. ..."
#   * id the API does not know: assistant ``error: "model_not_found"``, text
#     "There's an issue with the selected model (...)".
# Both also print ``[claude-code:unrecognized_model] {"model": ...}`` on stderr.
# The backend's SUB-003 fallback classifier matches these same literals for
# agents still on an older image (src/backend/services/failure_classifier.py
# ``MODEL_REJECTION_MARKERS``; parity pinned by test_3012_model_rejection.py).
# A subscription switch cannot fix either, so the result must never be a 503.
MODEL_UNSUPPORTED_ERROR_CODE = "model_unsupported"
_UNRECOGNIZED_MODEL_MARKER = "[claude-code:unrecognized_model]"
_VERSION_TOO_OLD_TEXT = "does not support this model"


def _model_rejection_message(
    metadata: Optional["ExecutionMetadata"], stderr: str = ""
) -> Optional[str]:
    """The runtime's own words when Claude Code refused the model, else None.

    Prefers the API sentence the stream parser recorded; falls back to the
    stderr marker line when the assistant event carried no text. Pass
    ``stderr`` only for a non-zero exit — the marker is a failure signal.

    Only a turn that spent nothing qualifies: a refused model never reaches
    the API. A turn that did work and then carries the marker (a subagent's
    refused ``model:``, a late SIGKILL) keeps its own classification.
    """
    if metadata is not None and (
        metadata.cost_usd or metadata.input_tokens or metadata.output_tokens
    ):
        return None
    if metadata is not None:
        msg = metadata.error_message or ""
        if metadata.error_type == "model_not_found" or _VERSION_TOO_OLD_TEXT in msg.lower():
            return sanitize_text(msg or f"Model not found ({metadata.error_type})")
    for line in (stderr or "").splitlines():
        if _UNRECOGNIZED_MODEL_MARKER in line:
            return sanitize_text(line.strip())
    return None


def _model_rejection_detail(message: str) -> Dict[str, str]:
    """Structured 400 body for a model rejection — ``error_code`` lets the
    async callback and pull worker label it without a status-code guess."""
    return {
        "message": f"Model unsupported: {message[:400]}",
        "error_code": MODEL_UNSUPPORTED_ERROR_CODE,
    }


# --------------------------------------------------------------------------- #
# trinity-enterprise#1597: a managed model source's refusal
# --------------------------------------------------------------------------- #
# Claude Code prints only the source's message, never its JSON body (measured on
# 2.1.322): `API Error: Request rejected (429) · <message>`, `Failed to
# authenticate. API Error: 403 <message>`, `API Error: 400 <message>`,
# `API Error: 503 <message> This is a server-side issue…`. The source ends each
# refusal message with one space and its code in square brackets. The set of
# codes comes from the container baseline the platform wrote — this image knows
# no code names — and the check runs only when the baseline marks the source.
# A refusal is answered 400 `model_source_refused`, BEFORE the rate-limit, auth,
# diagnose and zero-token branches, in both executors: none of those read it
# right, and the backend answers a 503 or 429 by walking subscriptions.

MODEL_SOURCE_REFUSED_ERROR_CODE = "model_source_refused"
MODEL_SOURCE_CODES_ENV = "TRINITY_MODEL_SOURCE_CODES"
_MODEL_SOURCE_CODE_RE = re.compile(r"[a-z0-9_]{1,64}")
_MODEL_SOURCE_BRACKET_RE = re.compile(r" \[([a-z0-9_]{1,64})\](?=\s|$)")
_MODEL_SOURCE_END_RE = re.compile(r" \[([a-z0-9_]{1,64})\]$")
_MODEL_SOURCE_STATUS_RE = re.compile(r"API Error: (?:Request rejected \((\d{3})\)|(\d{3})\b)")
_MODEL_SOURCE_PREFIX_RE = re.compile(
    r"^.*?API Error:\s*(?:Request rejected \(\d{3}\)\s*·?\s*|\d{3}\s+)?")
_MODEL_SOURCE_LINE_MAX = 64 * 1024
_MODEL_SOURCE_KEY_REFUSED = "The model source did not accept the key this agent holds."
# Addendum 08:20Z (b): a run that ENDS on a connection error, or on a 5xx whose
# printed message carries no listed bracket, is the source being unreachable.
# Claude Code's own ten retries have already run by then (no early stop here).
MODEL_SOURCE_UNREACHABLE_CODE = "unreachable"
_MODEL_SOURCE_UNREACHABLE = "The model service could not be reached. Try again in a minute."
_MODEL_SOURCE_CONNECTION_RE = re.compile(
    r"Connection error|ECONNREFUSED|ECONNRESET|ENOTFOUND|EAI_AGAIN|Unable to connect")


def model_source_codes() -> frozenset:
    """The source's refusal codes, from the container baseline; empty when the
    container is not on a managed model source."""
    if not execution_env.model_source_managed():
        return frozenset()
    raw = execution_env.INITIAL_ENV.get(MODEL_SOURCE_CODES_ENV, "")
    return frozenset(
        code for code in (part.strip() for part in raw.split(","))
        if _MODEL_SOURCE_CODE_RE.fullmatch(code)
    )


def model_source_refusal(
    metadata: Optional["ExecutionMetadata"], text: str = ""
) -> Optional[Dict[str, Any]]:
    """``{source_status, source_code, message}`` when Claude Code printed a
    refusal of the managed model source, else None. Reads the stream parser's
    error first, then ``text`` (stderr). The bracket is never in ``message``."""
    # ent#1597: the marker alone decides; an empty code list only means no
    # bracket names a code, and the unreachable branch below still runs.
    if not execution_env.model_source_managed():
        return None
    codes = model_source_codes()
    sources = [metadata.error_message or "" if metadata is not None else "", text or ""]
    for source in sources:
        for line in source.splitlines():
            if "API Error:" not in line:
                continue
            line = line[:_MODEL_SOURCE_LINE_MAX]
            hits = [m for m in _MODEL_SOURCE_BRACKET_RE.finditer(line) if m.group(1) in codes]
            if not hits:
                continue
            hit = hits[-1]
            status = _MODEL_SOURCE_STATUS_RE.search(line)
            message = _MODEL_SOURCE_PREFIX_RE.sub("", line[:hit.start()], count=1).strip()
            return {
                "source_status": int(status.group(1) or status.group(2)) if status else None,
                "source_code": hit.group(1),
                "message": sanitize_text(message)[:400],
            }
    # No listed bracket anywhere: a 5xx or a refused connection is unreachable.
    for source in sources:
        for line in source.splitlines():
            if "API Error" not in line:
                continue
            line = line[:_MODEL_SOURCE_LINE_MAX]
            status = _MODEL_SOURCE_STATUS_RE.search(line)
            code = int(status.group(1) or status.group(2)) if status else None
            if (code is not None and 500 <= code <= 599) or (
                code is None and _MODEL_SOURCE_CONNECTION_RE.search(line)
            ):
                return {
                    "source_status": code,
                    "source_code": MODEL_SOURCE_UNREACHABLE_CODE,
                    "message": _MODEL_SOURCE_UNREACHABLE,
                }
    return None


def model_source_error_refusal(data: Any) -> Optional[Dict[str, Any]]:
    """The same triple from the ``error.data`` of an OpenCode ``error`` event
    (trinity-enterprise#1350), or None. The source's sentence ends in its code:
    read in ``message``, else in the provider's own JSON (``responseBody``).
    Only a listed code counts; anything else is classified as before."""
    codes = model_source_codes()
    if not codes or not isinstance(data, dict):
        return None
    texts = [data.get("message")]
    try:
        body = json.loads(data.get("responseBody") or "")
        inner = body.get("error") if isinstance(body, dict) else None
        texts.append(inner.get("message") if isinstance(inner, dict) else None)
    except (TypeError, ValueError, RecursionError):
        pass
    for text in texts:
        if not isinstance(text, str):
            continue
        text = text[:_MODEL_SOURCE_LINE_MAX].strip()
        hit = _MODEL_SOURCE_END_RE.search(text)
        if hit and hit.group(1) in codes:
            status = data.get("statusCode")
            return {
                "source_status": status if type(status) is int else None,
                "source_code": hit.group(1),
                "message": sanitize_text(text[:hit.start()].strip())[:400],
            }
    return None


def model_source_retry_refusal(event: Any) -> Optional[Dict[str, Any]]:
    """A refusal from Claude Code's ``api_retry`` stream event. A 401 is retried
    for about three minutes and prints nothing until then, so on the managed
    source the run stops on the first retry of class ``authentication_failed``.
    """
    if not (
        isinstance(event, dict)
        and event.get("type") == "system"
        and event.get("subtype") == "api_retry"
        and event.get("error") == "authentication_failed"
        and execution_env.model_source_managed()
    ):
        return None
    status = event.get("error_status")
    return {
        "source_status": status if isinstance(status, int) else 401,
        "source_code": None,
        "message": _MODEL_SOURCE_KEY_REFUSED,
    }


def model_source_refusal_detail(refusal: Dict[str, Any]) -> Dict[str, Any]:
    """Structured 400 body, the #3012 shape: ``error_code`` lets the callback,
    the pull worker and the backend label it without a status-code guess."""
    # "(<status>, <code>)" is the one contract the callback and pull paths
    # carry (they keep only the message); the backend parses it back.
    status = refusal.get("source_status")
    code = refusal.get("source_code")
    head = f"Model source refused the call ({status if isinstance(status, int) else '-'}, {code or '-'})"
    return {
        "message": f"{head}: {refusal.get('message') or ''}"[:500],
        "error_code": MODEL_SOURCE_REFUSED_ERROR_CODE,
        "source_status": refusal.get("source_status"),
        "source_code": refusal.get("source_code"),
    }


def _is_auth_failure_message(text: str) -> bool:
    """Check if a message indicates an authentication/token failure.

    These patterns indicate the subscription token is expired, revoked,
    or otherwise invalid. When detected during execution, we should
    abort immediately rather than waiting for the full timeout.

    Issue #285: Expired tokens can cause Claude Code to hang instead of
    failing fast. Real-time detection in stderr allows early abort.

    The patterns also cover diagnostic messages this module emits itself
    (``_diagnose_exit_failure``'s "No authentication configured..." +
    "Subscription token may be expired" strings) so the classification
    pipeline in headless_executor / claude_code stays consistent whether
    the auth signal came from claude's stderr/stdout or from our own
    fallback diagnostic.
    """
    if not text:
        return False
    lower = text.lower()
    return any(pattern in lower for pattern in [
        "subscription token may be expired",
        "token may be expired",
        "token expired",
        "token revoked",
        "invalid token",
        "authentication failed",
        "auth failed",
        "setup-token",  # "Generate a new one with 'claude setup-token'"
        "oauth token",
        "unauthorized",
        "invalid credentials",
        "credentials expired",
        # Patterns matching this module's own _diagnose_exit_failure output
        # so the auth pipeline classifies its own diagnostic strings.
        "no authentication configured",
        "set anthropic_api_key",
    ])


def _format_rate_limit_error(metadata: "ExecutionMetadata") -> str:
    """Format a clear, actionable rate limit error message."""
    base_msg = metadata.error_message or "Subscription usage limit reached"
    return (
        f"Subscription usage limit: {base_msg}. "
        f"To resolve: (1) wait for the usage reset, "
        f"(2) set an ANTHROPIC_API_KEY on this agent for pay-per-use billing, "
        f"or (3) assign a different subscription token in Settings → Subscriptions."
    )


# Surfaced when a result is flagged is_error but carries no reportable cause.
# Deliberately NOT the bare "Execution error": ``headless_executor`` renders the
# detail as f"Execution error: {…}", which would read "Execution error:
# Execution error". Word choice is load-bearing — it must trip none of
# is_auth_failure / _is_resume_not_found / _is_rate_limit_message. Pinned by
# tests/unit/test_1849_ede_diagnostic_filtered.py.
_NO_ERROR_DETAIL = "Claude Code reported no error detail"


def _stream_error_reason(metadata: Optional["ExecutionMetadata"]) -> str:
    """The error text the stream parser recorded for this run, else "".

    #3340: Claude Code names an API error in its stream ("API Error: 400 Output
    blocked by content filtering policy") and exits 1 with nothing on stderr.
    The ``_NO_ERROR_DETAIL`` placeholder is not a reason.
    """
    message = ((metadata.error_message if metadata else "") or "").strip()
    if not message or message.startswith(_NO_ERROR_DETAIL):
        return ""
    return sanitize_text(message)


def _diagnose_exit_failure(return_code: int, metadata: Optional["ExecutionMetadata"] = None) -> str:
    """Diagnose common Claude Code exit failures when stderr is empty."""
    # Check for rate limit detected during stream parsing
    if metadata and metadata.error_type == "rate_limit":
        return _format_rate_limit_error(metadata)

    # Check for billing errors (e.g., credit balance too low)
    if metadata and metadata.error_type == "billing_error":
        error_msg = metadata.error_message or "Billing error"
        return (
            f"{error_msg}. "
            f"To resolve: (1) add credits to your Anthropic account at console.anthropic.com, "
            f"or (2) assign a subscription token with available usage in Settings → Subscriptions."
        )

    # Check for model access errors detected during stream parsing
    if metadata and metadata.error_message and _is_model_access_error(metadata.error_message):
        return (
            f"Model access error: {metadata.error_message}. "
            f"The agent's configured model may not be available with the current subscription. "
            f"Try using a different model (sonnet, opus) or check subscription settings."
        )

    # #3340: the stream said why it failed — report that, not a guess from the
    # environment's shape. The callers run their auth checks on the result.
    stream_error = _stream_error_reason(metadata)
    if stream_error:
        return stream_error

    # Check for missing credentials
    if execution_env.model_source_managed():
        # trinity-enterprise#1597 (E1): no API key and no OAuth token is the
        # normal state on a managed model source; never call it unauthenticated.
        return (
            f"The model service ended the call without an answer (exit code {return_code}). "
            f"Check the agent container logs."
        )

    has_api_key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    has_oauth_token = bool(os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"))

    if not has_api_key and not has_oauth_token:
        return "No authentication configured. Set ANTHROPIC_API_KEY or assign a subscription token."
    if not has_api_key and has_oauth_token:
        # Issue #81: This error message was misleading when the actual issue was
        # model incompatibility. Now that we default to 'sonnet' for headless tasks,
        # this message is more likely to be accurate.
        # #904: stop declaring "token expired" as the diagnosis when we have
        # zero evidence — exit > 0 with no stderr happens on cgroup OOM kills
        # whose signal classification didn't fire (e.g. claude wrapping the
        # SIGKILL as a clean exit 1) just as often as on real token expiry.
        # The old wording fed SUB-003's substring matcher and triggered a
        # futile auto-switch on every OOM. Avoid any phrase that
        # `_is_auth_failure_message` matches (no "token expired",
        # "setup-token", "oauth token", etc.) so the result can't loop back
        # into the auth-503 path when used as `error_preview` in
        # `headless_executor.py`.
        return (
            f"Process failed with exit code {return_code} and no diagnostic output. "
            f"Most likely causes: OOM kill (raise the agent's memory limit), "
            f"schedule timeout (extend timeout_seconds), or container restart. "
            f"Check the agent container logs."
        )

    # Exit code hints
    hints = {
        1: "General error. Check agent logs for details.",
        2: "Misuse of command or invalid arguments.",
        126: "Claude Code command found but not executable.",
        127: "Claude Code command not found. Base image may need rebuilding.",
        137: "Process killed (SIGKILL). Likely out of memory — check agent resource limits.",
        139: "Segmentation fault.",
        143: "Process terminated (SIGTERM).",
    }
    return hints.get(return_code, f"Process exited with code {return_code}. Check agent container logs.")


# Signals that indicate external termination of the claude subprocess
# (timeout SIGKILL, OOM-kill, parent SIGTERM, operator cancel).
# Python subprocess returns these as negative numbers; shell wrappers
# may surface them as 128 + signum (130, 137, 143).
_SIGNAL_EXIT_NAMES = {
    2: "SIGINT",
    9: "SIGKILL",
    15: "SIGTERM",
}
_SHELL_ENCODED_SIGNAL_EXITS = {130, 137, 143}


def _classify_signal_exit(
    return_code: int,
    metadata: Optional["ExecutionMetadata"] = None,
) -> Optional[Tuple[int, str]]:
    """Classify a non-zero subprocess exit as an external signal kill.

    Issue #516: When claude is killed by SIGKILL/SIGTERM/SIGINT (schedule
    timeout, OOM-kill, parent cancel), the subprocess never emits its final
    `result` message and `process.wait()` returns a negative or 128+N exit
    code. Without this classification, the downstream auth-fallback heuristic
    misreads "zero tokens processed" as an expired subscription token and
    surfaces a confusing "Generate a new one with claude setup-token" error
    on every cron tick — masking the real cause (timeout/OOM/cancel).

    Mirrors the #361 max-turns special-case pattern: classify *before* the
    auth heuristics get a chance to misclassify.

    Returns ``(status_code, detail)`` for signal exits, or ``None`` if the
    return code is not a recognized signal termination (caller proceeds
    with normal error classification).
    """
    if return_code < 0:
        signum = -return_code
    elif return_code in _SHELL_ENCODED_SIGNAL_EXITS:
        signum = return_code - 128
    else:
        return None

    sig_name = _SIGNAL_EXIT_NAMES.get(signum, f"signal {signum}")
    tool_count = metadata.tool_count if metadata else 0
    num_turns = metadata.num_turns if (metadata and metadata.num_turns) else 0
    # #929: agent cap is now the schedule ceiling (write-time validation on
    # the backend), so the SIGKILL cause set is bounded: schedule timeout,
    # OOM, or operator cancel. Drop the misleading "schedule/agent" disjunction
    # — the agent cap never silently truncates a schedule under Approach A.
    detail = (
        f"Execution terminated by {sig_name} after {tool_count} tool calls "
        f"/ {num_turns} turns (exit code {return_code}). "
        f"Likely cause: schedule timeout exceeded, OOM kill, or operator cancel. "
        f"To allow longer runs raise the schedule's timeout_seconds "
        f"(bounded by the agent's execution_timeout_seconds cap); "
        f"for OOM raise the agent memory limit; otherwise split the skill into smaller steps."
    )
    return (504, detail)


def _recover_metadata_from_raw_messages(
    metadata: Optional["ExecutionMetadata"],
    raw_messages: Optional[List[Dict]],
) -> bool:
    """Back-fill ``metadata`` from a ``{"type": "result"}`` entry in
    ``raw_messages`` when ``process_stream_line`` failed to populate it.

    Issue #630: even when the reader thread successfully appends the result
    line to ``raw_messages``, ``process_stream_line`` may not run for that
    line if the reader is interrupted between the append and the parse
    (registry publish raising, permission-validation re-raise, any other
    in-loop exception). In that case ``metadata.cost_usd`` /
    ``duration_ms`` stay ``None`` even though Claude completed cleanly and
    the final stats are sitting in ``raw_messages[-1]``.

    This recovery pass scans ``raw_messages`` from the end (the result line
    is always last) and copies the fields ``process_stream_line`` would
    have set: ``cost_usd``, ``duration_ms``, ``num_turns``, and
    ``contextWindow`` from ``modelUsage``. ``error_type`` / response text
    are not back-filled — those drive control flow and would change
    behaviour beyond this defensive recovery.

    Token accounting (#122 finding 3): per-API-call usage on the LATEST
    assistant message is the authoritative source — ``result.usage`` and
    ``modelUsage.inputTokens`` are CUMULATIVE across every internal API
    call this turn made (a tool-using turn with 18 iterations has
    cache_read in result.usage = 18 × per-call cache_read = 1M+ tokens),
    so overwriting metadata.* with those values would break the
    context-window-pressure metric. We walk backward looking for an
    assistant message with a ``usage`` block and use that; only when none
    is found (raw_messages contains only init + result, or the reader
    exited before any assistant message arrived) do we fall back to
    ``result.usage`` so callers get *some* token signal rather than zero.

    Returns ``True`` if recovery populated metadata, ``False`` otherwise.
    Safe to call when metadata is already populated — short-circuits.
    """
    if metadata is None or not raw_messages:
        return False
    if metadata.cost_usd is not None or metadata.duration_ms is not None:
        return False

    for msg in reversed(raw_messages):
        if not isinstance(msg, dict) or msg.get("type") != "result":
            continue

        cost = msg.get("total_cost_usd")
        dur = msg.get("duration_ms")
        if cost is None and dur is None:
            return False  # malformed result entry — nothing to recover

        metadata.cost_usd = cost
        metadata.duration_ms = dur
        metadata.num_turns = msg.get("num_turns")

        # Prefer per-call usage on the latest assistant message — see
        # docstring for the cumulative-vs-per-call invariant.
        per_call_usage_found = False
        for prior in reversed(raw_messages):
            if not isinstance(prior, dict) or prior.get("type") != "assistant":
                continue
            asst_msg = prior.get("message")
            if not isinstance(asst_msg, dict):
                continue
            usage = asst_msg.get("usage")
            if not isinstance(usage, dict) or not usage:
                continue
            metadata.input_tokens = prompt_tokens_from_usage(usage)
            metadata.output_tokens = usage.get("output_tokens", 0) or 0
            metadata.cache_creation_tokens = usage.get("cache_creation_input_tokens", 0) or 0
            metadata.cache_read_tokens = usage.get("cache_read_input_tokens", 0) or 0
            per_call_usage_found = True
            break

        if not per_call_usage_found:
            # Fallback path: no assistant message had usage data, so the
            # cumulative result.usage is the only token signal we have.
            usage = msg.get("usage", {}) if isinstance(msg.get("usage"), dict) else {}
            if usage:
                metadata.input_tokens = (
                    usage.get("input_tokens", metadata.input_tokens) or metadata.input_tokens
                )
                metadata.output_tokens = (
                    usage.get("output_tokens", metadata.output_tokens) or metadata.output_tokens
                )
                metadata.cache_creation_tokens = (
                    usage.get("cache_creation_input_tokens", metadata.cache_creation_tokens)
                    or metadata.cache_creation_tokens
                )
                metadata.cache_read_tokens = (
                    usage.get("cache_read_input_tokens", metadata.cache_read_tokens)
                    or metadata.cache_read_tokens
                )

        # contextWindow always comes from modelUsage (it's per-model
        # capacity, not per-call usage). Only fall back to cumulative
        # token totals from modelUsage when we had no per-call data.
        model_usage = msg.get("modelUsage", {})
        if isinstance(model_usage, dict):
            for _, model_data in model_usage.items():
                if not isinstance(model_data, dict):
                    continue
                if "contextWindow" in model_data:
                    metadata.context_window = model_data["contextWindow"]
                if not per_call_usage_found:
                    model_in = model_data.get("inputTokens")
                    if isinstance(model_in, int) and model_in > metadata.input_tokens:
                        metadata.input_tokens = model_in
                    model_out = model_data.get("outputTokens")
                    if isinstance(model_out, int) and model_out > metadata.output_tokens:
                        metadata.output_tokens = model_out
                break  # first model wins, mirrors process_stream_line

        return True

    return False


def _classify_empty_result(
    metadata: Optional["ExecutionMetadata"] = None,
    raw_message_count: int = 0,
    raw_messages: Optional[List[Dict]] = None,
    parse_failure_count: int = 0,
    parse_failure_sample: Optional[str] = None,
) -> Optional[Tuple[int, Dict[str, Any]]]:
    """Classify a clean (return_code == 0) exit that produced no result message.

    Issue #520: When the claude subprocess exits 0 but the final
    ``{"type":"result"}`` JSON line was dropped before the reader thread
    captured it (typical cause: an MCP tool / child subprocess inherited
    stdout, kept the pipe open past claude's exit, the reader leaked,
    pgroup unwind closed the pipe, the result line went with it), the
    metadata fields populated *only* by the result message — ``cost_usd``
    and ``duration_ms`` — stay ``None``. Returning HTTP 200 here would
    have agent-server log "completed successfully" while backend silently
    reaps the execution as an orphan minutes later, masking the real
    failure with misleading diagnostics.

    Sibling of ``_classify_signal_exit`` (issue #516): both classify
    "subprocess plumbing dropped the result" cases that the success path
    would otherwise mishandle. The two-field check (``cost_usd`` AND
    ``duration_ms`` both ``None``) is conservative — single-field
    nullability could be a Claude format quirk; both-None is a strong
    signal that the terminal ``result`` message never arrived.

    When the result line is lost, metadata.tool_count / num_turns are also
    None (populated only by that line). Derive honest counts from
    raw_messages when available so the 502 detail is accurate. (#531)

    Issue #630: before classifying, attempt
    ``_recover_metadata_from_raw_messages`` — covers the case where the
    result line *was* parsed and appended to raw_messages but
    process_stream_line failed to run for it (reader-thread exit between
    append and parse). When recovery succeeds, metadata is populated and
    the function falls through to the success path.

    Issue #640: ``parse_failure_count`` / ``parse_failure_sample`` come from
    the stdout reader's tally of lines that ``json.loads`` rejected. A
    non-zero count is the strongest signal we have that the result was lost
    to wire interleaving rather than to the reader thread leaking past
    claude's exit. The detail string surfaces both the count and the first
    failed line (sanitized + length-capped) so the next debug session has
    a concrete trace instead of just a generic "child held stdout" guess.

    Returns ``(status_code, detail_dict)`` for empty-result exits, or
    ``None`` if metadata looks well-formed (caller proceeds with the
    normal response-building path).

    Issue #678: the detail is a **dict** (was a string until 2026-05-11),
    carrying partial metadata + raw_messages_count + parse_failure_count
    so the backend HTTPError handler can salvage cost/context/model_name
    onto the failure row instead of writing all-null telemetry. Both
    ``detail["message"]`` and ``detail["metadata"]`` are sanitized via
    ``sanitize_text`` / ``sanitize_dict`` because
    ``ExecutionMetadata.error_message`` is populated directly from
    Claude's output text (`stream_parser.py`) and can leak tokens.
    """
    if metadata is None:
        return None
    if metadata.cost_usd is not None or metadata.duration_ms is not None:
        return None

    if _recover_metadata_from_raw_messages(metadata, raw_messages):
        logger.warning(
            "[Headless Task] Recovered result metadata from raw_messages "
            "(stream parser missed the result line; cost=%s duration=%sms turns=%s)",
            metadata.cost_usd, metadata.duration_ms, metadata.num_turns,
        )
        return None

    # tool_count is accumulated per-message during parsing, so it's reliable
    # even when the result line is lost. num_turns is populated only by the
    # result line — fall back to counting assistant messages in raw_messages
    # when it's None. (#531)
    tool_count = metadata.tool_count or 0
    if metadata.num_turns is not None:
        num_turns = metadata.num_turns
    elif raw_messages:
        num_turns = sum(1 for m in raw_messages if m.get("type") == "assistant")
    else:
        num_turns = 0

    # Issue #640: summarise what raw_messages we did capture — when the
    # result is lost, the message-type histogram tells operators whether the
    # reader caught most of the stream (e.g. assistant-heavy → likely lost
    # only the trailing result line) or stopped near the start (e.g. corrupt
    # init line → reader bailed early on a different failure).
    if raw_messages:
        type_counts = Counter(m.get("type", "?") for m in raw_messages)
        type_summary = ",".join(f"{t}={c}" for t, c in type_counts.most_common(6))
    else:
        type_summary = "<none>"

    message = (
        f"Execution completed without a result message after {tool_count} tool calls "
        f"/ {num_turns} turns (raw_messages={raw_message_count} types={type_summary}, "
        f"parse_failures={parse_failure_count}). "
        f"Likely cause: a tool or child subprocess inherited stdout and prevented "
        f"the claude reader thread from capturing the final result block. "
        f"Check agent-server logs for 'Reader thread(s) stuck after process exit', "
        f"'Orphan pipe-writer SIGKILL' (#618), or 'I/O operation on closed file' "
        f"near this execution. "
        f"This is a transient infrastructure failure; retry the task."
    )
    if parse_failure_count and parse_failure_sample:
        message += f" First malformed stdout line: {parse_failure_sample!r}"

    # #678: structured body so the backend HTTPError handler can salvage
    # partial telemetry onto the failure row. Sanitize before returning —
    # `metadata.error_message` is populated directly from Claude output
    # in stream_parser.py and can carry leaked credentials.
    partial_metadata: Dict[str, Any] = {}
    if metadata is not None:
        partial_metadata = sanitize_dict(metadata.model_dump())

    body: Dict[str, Any] = {
        "message": sanitize_text(message),
        "metadata": partial_metadata,
        "raw_message_count": raw_message_count,
        "parse_failure_count": parse_failure_count,
        "recovery_attempted": True,
    }
    return (502, body)
