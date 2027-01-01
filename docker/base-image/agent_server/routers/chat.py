"""
Chat endpoints for the agent server.

Now supports multiple runtimes (Claude Code, Gemini CLI) via runtime adapter.
"""
import json
import asyncio
import logging
from datetime import datetime

from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import StreamingResponse, JSONResponse

from ..models import ChatRequest, ModelRequest, ParallelTaskRequest
from ..state import agent_state
from ..runtime_names import normalize_runtime
from ..services.claude_code import get_execution_lock
from ..services import execution_env
from ..services.execution_env import AUTH_OVERRIDE_HEADER, auto_memory_spawn_kwargs
from ..services.runtime_adapter import get_runtime
from ..services.process_registry import get_process_registry, PENDING_CHAT_TIMEOUT_SECONDS
from ..services import result_callback
from ..services import retained_results
from ..utils.credential_sanitizer import add_credential_value

logger = logging.getLogger(__name__)
router = APIRouter()


def _accept_auth_override(request, runtime):
    """The request's per-spawn credential (#3470), or None when this runtime
    cannot honour one. Stages the value for log redaction. Never logs it."""
    override = getattr(request, "auth_override", None)
    if override is None or override.kind() is None:
        return None
    if not getattr(runtime, "supports_auth_override", False):
        logger.info("[#3470] auth_override ignored: runtime does not take a Claude credential")
        return None
    if execution_env.model_source_managed():
        # trinity-enterprise#1597 (D6a): not applied, so not reported as honoured.
        logger.info("[#3470] auth_override ignored: the agent is on a managed model source")
        return None
    add_credential_value(override.secret())
    return override


def _stamp_auth_override(response: Response, override) -> None:
    """Tell the backend the override WAS applied. A 429 body carries no
    metadata, so the header is the only signal that works on the failure path
    too; an older image never sets it, which is how the backend tells the two
    apart (`subscription_auto_switch.AUTH_OVERRIDE_HEADER`)."""
    # `response` is None only for a direct in-process call (tests); FastAPI
    # injects it for every HTTP request regardless of the default.
    if override is not None and response is not None:
        response.headers[AUTH_OVERRIDE_HEADER] = override.kind()


def _reraise_with_auth_override(exc: HTTPException, override) -> None:
    if override is not None:
        exc.headers = {**(exc.headers or {}), AUTH_OVERRIDE_HEADER: override.kind()}
    raise exc


def _retain_terminal(execution_id, envelope: dict) -> None:
    """#2944: keep this turn's terminal where the backend watchdog can claim it
    if the connection that was waiting for it is gone (a backend recreate
    mid-turn). Same envelope shape as the #1083 result callback. Best-effort —
    a retention failure never touches the response the caller is about to get.
    A missing id (the `temp-…` fallback) has no backend row to claim; no-op."""
    try:
        retained_results.record(execution_id, envelope)
    except Exception:  # noqa: BLE001
        logger.debug("[#2944] retain failed for %r", execution_id, exc_info=True)


def _cancelled_chat_turn(metadata=None) -> HTTPException:
    """#5388: what `/api/chat` answers for a turn a person cancelled. An error,
    not `/api/task`'s labelled 200: a backend that does not know the label would
    store a 200 as the reply. What the turn had cost travels with it."""
    detail = {"message": "Execution cancelled by user", "error_code": "cancelled"}
    cost = getattr(metadata, "cost_usd", None)
    if cost:
        detail["metadata"] = {"cost_usd": cost}
    return HTTPException(status_code=409, detail=detail)


@router.post("/api/chat")
async def chat(request: ChatRequest, response: Response = None):
    """
    Send a message to Claude Code and get response with execution log.

    This endpoint uses an asyncio lock to ensure only one execution happens
    at a time. This is a safety net - the platform-level execution queue
    should prevent parallel requests, but this provides defense-in-depth.
    """
    # #2433: the backend's row is already `running` and its slot is held while
    # this request waits on the execution lock below — and nothing registered
    # it, so the watchdog's proof-of-life (running ∪ recently-completed) missed
    # it and orphaned it after 60s. Register it as ACCEPTED before the wait;
    # `register()` promotes the entry at spawn, the discard below is the belt.
    registry = get_process_registry()
    registry.register_pending(
        request.execution_id,
        timeout_seconds=PENDING_CHAT_TIMEOUT_SECONDS,
        metadata={"type": "chat"},
    )

    # Acquire execution lock - only one execution at a time
    # The platform-level queue should prevent this, but this is a safety net
    # The discard is paired with the register STRUCTURALLY: a request
    # cancelled while awaiting the execution lock (client disconnect) never
    # reached the body, so an inner `finally` could not drop its entry.
    try:
        async with get_execution_lock():
            logger.info(f"[Chat] Execution lock acquired for a message of {len(request.message)} chars")

            # Add user message to history
            agent_state.add_message("user", request.message)

            # Execute via runtime adapter (supports Claude Code or Gemini CLI)
            runtime = get_runtime()
            # Use request.model if provided, otherwise use the model set via /api/model endpoint
            effective_model = request.model or agent_state.current_model
            # #3470: a SUB-003 re-issue's per-spawn credential (Claude only).
            auth_override = _accept_auth_override(request, runtime)
            execute_kwargs = {"auth_override": auth_override} if auth_override is not None else {}
            # #4156: a turn serving someone other than the owner (Claude only).
            execute_kwargs.update(auto_memory_spawn_kwargs(runtime, getattr(request, "disable_auto_memory", False)))
            # trinity-enterprise#1837: the conversation an isolated turn
            # continues. Handed over only with `isolated_session`, so an id
            # can never replace the agent's own conversation.
            execute_kwargs.update(_isolated_resume_kwargs(runtime, request))
            # #1020: feed the richer /health signal — count this execution and
            # record success/failure (drives consecutive_failures).
            agent_state.record_task_start()

            def cancelled() -> bool:
                return bool(request.execution_id) and registry.was_terminated(request.execution_id)

            try:
                response_text, execution_log, metadata, raw_messages = await runtime.execute(
                    prompt=request.message,
                    model=effective_model,
                    continue_session=True,
                    stream=request.stream,
                    system_prompt=request.system_prompt,
                    execution_id=request.execution_id,
                    isolated_session=request.isolated_session,
                    **execute_kwargs,
                )
            except HTTPException as exc:
                # #5388: the rule of `/api/task` (#679). A cancelled run can end
                # as any error; 503/429 stay what they are, the backend acts on them.
                is_cancel = exc.status_code not in (503, 429) and cancelled()
                agent_state.record_task_finish(success=None if is_cancel else False)
                # #2944: the failure terminal is retained too — a watchdog that
                # finds it writes the REAL error instead of the orphan string.
                envelope = result_callback._envelope_from_http_exception(exc)
                _retain_terminal(
                    request.execution_id,
                    result_callback._cancelled_override(envelope) if is_cancel else envelope,
                )
                if is_cancel:
                    logger.info(f"[Chat] Turn {request.execution_id} cancelled by user (status {exc.status_code})")
                    exc = _cancelled_chat_turn()
                _reraise_with_auth_override(exc, auth_override)
            except BaseException:
                agent_state.record_task_finish(success=False)
                raise
            # #5388: a CLI can also exit 0 on the cancel (Gemini CLI always
            # does), so what it returned is not an answer.
            if cancelled():
                logger.info(f"[Chat] Turn {request.execution_id} cancelled by user")
                agent_state.record_task_finish(success=None)
                _retain_terminal(
                    request.execution_id,
                    result_callback._cancelled_override(result_callback._success_envelope(
                        response_text, raw_messages, metadata,
                        getattr(metadata, "session_id", None),
                    )),
                )
                _reraise_with_auth_override(_cancelled_chat_turn(metadata), auth_override)
            agent_state.record_task_finish(success=True)
            # #2944: retained BEFORE the response is sent — the send is the part
            # that can fail when the backend went away. `/api/chat` carries no
            # top-level session_id; the persisted one rides `metadata`.
            _retain_terminal(
                request.execution_id,
                result_callback._success_envelope(
                    response_text, raw_messages, metadata,
                    getattr(metadata, "session_id", None),
                ),
            )

            # Add assistant response to history
            agent_state.add_message("assistant", response_text)

            # Update session-level stats — of the shared chat session, which an
            # isolated turn (trinity-enterprise#752) never ran in.
            if not request.isolated_session:
                if metadata.cost_usd:
                    agent_state.session_total_cost += metadata.cost_usd
                agent_state.session_total_output_tokens += metadata.output_tokens
                # Context window usage: metadata.input_tokens should contain the complete total
                # (from modelUsage.inputTokens which includes all turns and cached tokens)
                # However, on a resumed session Claude Code may sometimes report only new tokens
                # (a fresh session resets the counter first — claude_code.py, #2958)
                # Fix: Context should monotonically increase during a session, so keep the max
                if metadata.input_tokens > agent_state.session_context_tokens:
                    agent_state.session_context_tokens = metadata.input_tokens
                    logger.debug(f"Context updated to {metadata.input_tokens} tokens")
                elif metadata.input_tokens > 0 and metadata.input_tokens < agent_state.session_context_tokens:
                    # Claude reported fewer tokens than before - likely only new input, not cumulative
                    # Keep the previous (higher) value as context should only grow
                    logger.warning(
                        f"Context tokens decreased from {agent_state.session_context_tokens} to {metadata.input_tokens}. "
                        f"Keeping previous value (likely --continue reporting issue)"
                    )
                agent_state.session_context_window = metadata.context_window

            logger.info(f"[Chat] Execution lock releasing after completion")
            _stamp_auth_override(response, auth_override)

            # Return enhanced response with execution log and session stats
            # Use raw_messages (full Claude Code JSON transcript) for execution log viewer compatibility
            # Also include simplified execution_log for backward compatibility with activity tracking
            return {
                "response": response_text,
                "execution_log": raw_messages,  # Full Claude Code stream-json format for UI
                "execution_log_simplified": [entry.model_dump() for entry in execution_log],  # For activity tracking
                "metadata": metadata.model_dump(),
                "session": _session_block(request, metadata, effective_model),
                "timestamp": datetime.now().isoformat()
            }
    finally:
        # Promoted at spawn; this only drops an entry that never spawned.
        registry.discard_pending(request.execution_id)


def _isolated_resume_kwargs(runtime, request) -> dict:
    """`resume_session_id` for a runtime that continues a given conversation
    (trinity-enterprise#1837), or ``{}``: for a turn in the agent's own
    conversation whatever the request carries, for a request with no id, and
    for a runtime without it (the turn is fresh there)."""
    resume = getattr(request, "resume_session_id", None)
    if (
        request.isolated_session
        and resume
        and getattr(runtime, "supports_isolated_resume", False)
    ):
        return {"resume_session_id": resume}
    return {}


def _session_block(request, metadata, effective_model) -> dict:
    """The `session` numbers of a chat answer. For a turn outside the agent's
    own conversation (trinity-enterprise#1837) they are that turn's own: the
    cost and context size of the agent's own conversation are its owner's."""
    if request.isolated_session:
        return {
            "total_cost_usd": metadata.cost_usd or 0.0,
            "context_tokens": metadata.input_tokens,
            "context_window": metadata.context_window,
            "message_count": 2,  # this turn's message and its reply
            "model": effective_model,
        }
    return {
        "total_cost_usd": agent_state.session_total_cost,
        "context_tokens": agent_state.session_context_tokens,
        "context_window": agent_state.session_context_window,
        "message_count": len(agent_state.conversation_history),
        "model": agent_state.current_model,
    }


@router.post("/api/task")
async def execute_task(request: ParallelTaskRequest, response: Response = None):
    """
    Execute a stateless task in parallel mode (no conversation context).

    Unlike /api/chat, this endpoint:
    - Does NOT acquire execution lock (parallel allowed)
    - Does NOT resume the chat's own session (stateless) by default — and
      the chat never resumes a task's session either (#2958)
    - Each call is independent and can run concurrently

    Use this for:
    - Agent delegation from orchestrators
    - Batch processing without context pollution
    - Parallel task execution
    - Resuming previous sessions with resume_session_id (EXEC-023)

    Note: Does NOT update conversation history or session state.
    """
    if request.resume_session_id:
        logger.info(f"[Task] Resuming session {request.resume_session_id} ({len(request.message)} chars)")
    else:
        logger.info(f"[Task] Executing parallel task ({len(request.message)} chars)")

    # #1083 fire-and-forget: when the backend requests async AND this is the
    # Claude runtime, accept with 202 and run the turn in a detached task that
    # reports the terminal to the backend's result-callback endpoint. The detached
    # task owns its own record_task_start/finish. try_spawn_async returns False
    # (→ synchronous handling below) for non-Claude runtimes, a missing
    # execution_id, or absent callback creds — the non-202 fallback.
    if result_callback.try_spawn_async(request):
        return JSONResponse(
            status_code=202,
            content={"execution_id": request.execution_id, "status": "accepted"},
        )

    # Execute via runtime adapter in headless mode (no lock, no chat session)
    runtime = get_runtime()
    # #3470: a SUB-003 re-issue's per-spawn credential (Claude only). The 202
    # path above never carries one — the walk is inline-only (#1083 boundary).
    auth_override = _accept_auth_override(request, runtime)
    execute_kwargs = {"auth_override": auth_override} if auth_override is not None else {}
    # #4156: a turn serving someone other than the owner (Claude only).
    execute_kwargs.update(auto_memory_spawn_kwargs(runtime, getattr(request, "disable_auto_memory", False)))
    # #2433: register as ACCEPTED before anything can queue. The headless
    # executor's `Popen` + `registry.register()` run inside a pool thread, so a
    # request beyond the pool size was counted in /health `active_tasks` but
    # invisible to /api/executions/running — the watchdog orphaned it (false
    # FAILED, released slot) and the turn ran anyway. `register()` promotes the
    # entry; the `finally` below discards whatever never spawned.
    registry = get_process_registry()
    registry.register_pending(
        request.execution_id,
        timeout_seconds=request.timeout_seconds or 900,
        metadata={"type": "task"},
    )
    # #1020: feed the richer /health signal — count this execution and record
    # success/failure (drives consecutive_failures, consumed by #526).
    agent_state.record_task_start()
    try:
        response_text, raw_messages, metadata, session_id = await runtime.execute_headless(
            prompt=request.message,
            model=request.model,
            allowed_tools=request.allowed_tools,
            system_prompt=request.system_prompt,
            timeout_seconds=request.timeout_seconds or 900,  # Default 15 minutes for research tasks
            max_turns=request.max_turns,
            execution_id=request.execution_id,  # Use provided ID for process registry (enables termination)
            resume_session_id=request.resume_session_id,  # Resume previous session (EXEC-023)
            persist_session=bool(request.persist_session),  # Session tab: write JSONL for future --resume
            images=request.images,  # Vision images from channel adapters (#562)
            **execute_kwargs,
        )
    except HTTPException as exc:
        # #679 (F3): a terminated turn that surfaces a non-auth/non-rate terminal
        # is a user cancel, not a failure. SIGINT→graceful-exit-0 with no output,
        # or SIGKILL escalation, lands here as a 504 (signal exits) / 502 (empty
        # result) / 500 — relabel ALL of them to a `cancelled` 200, mirroring the
        # async result-callback's `_is_auth_or_rate` guard. 503/429/auth and any
        # unterminated terminal re-raise unchanged (Issue 6/C6) so SUB-003 + the
        # AUTH dispatch breaker still fire. The label is what matters — the cancel
        # is non-billable, so we drop metadata (dict detail → empty response).
        is_cancel = (
            exc.status_code not in (503, 429)
            and bool(request.execution_id)
            and get_process_registry().was_terminated(request.execution_id)
        )
        # #679 (F4): a cancel is neutral for the failure counter (never trips the
        # dispatch breaker); a genuine failure still increments it.
        agent_state.record_task_finish(success=None if is_cancel else False)
        # #2944: retain the terminal the caller is about to receive — the
        # failure as the callback would type it, or the cancel relabel.
        failed_envelope = result_callback._envelope_from_http_exception(exc)
        _retain_terminal(
            request.execution_id,
            result_callback._cancelled_override(failed_envelope) if is_cancel else failed_envelope,
        )
        if is_cancel:
            logger.info(f"[Task] Task {request.execution_id} cancelled by user (status {exc.status_code})")
            _stamp_auth_override(response, auth_override)
            return {
                "response": exc.detail if isinstance(exc.detail, str) else "",
                "execution_log": [],
                "metadata": {},
                "session_id": None,
                "status": "cancelled",
                "timestamp": datetime.now().isoformat(),
            }
        _reraise_with_auth_override(exc, auth_override)
    except BaseException:
        agent_state.record_task_finish(success=False)
        raise
    finally:
        # #2433: promoted entries are already gone; this only drops an entry
        # that never spawned (pre-spawn cancel, spawn failure).
        registry.discard_pending(request.execution_id)

    # #679 graceful path: Claude catches SIGINT, emits a final message, and exits
    # 0 — the return code can't distinguish that from genuine success. Cross-check
    # the cancel marker, keyed off the backend `execution_id` (NEVER the returned
    # session_id, which can differ on a resumed/forked turn). Compute BEFORE
    # record_task_finish so the cancel is recorded neutrally (F4).
    cancelled = bool(request.execution_id) and get_process_registry().was_terminated(request.execution_id)
    agent_state.record_task_finish(success=None if cancelled else True)
    if cancelled:
        logger.info(f"[Task] Task {request.execution_id} cancelled by user")
    else:
        logger.info(f"[Task] Task {session_id} completed successfully")

    # #2944: retained BEFORE the return — returning is the step that goes to a
    # dead socket when the backend was recreated mid-turn (the reported $32 run).
    success_envelope = result_callback._success_envelope(
        response_text, raw_messages, metadata, session_id
    )
    _retain_terminal(
        request.execution_id,
        result_callback._cancelled_override(success_envelope) if cancelled else success_envelope,
    )

    _stamp_auth_override(response, auth_override)
    # raw_messages contains the full Claude Code JSON stream (init, assistant, user, result)
    # This is the complete execution transcript showing thinking, tool calls, and results
    return {
        "response": response_text,
        "execution_log": raw_messages,  # Full JSON transcript from Claude Code
        "metadata": metadata.model_dump(),
        "session_id": session_id,
        "status": "cancelled" if cancelled else "success",
        "timestamp": datetime.now().isoformat()
    }


@router.get("/api/chat/history")
async def get_chat_history():
    """Get conversation history"""
    return agent_state.conversation_history


@router.get("/api/chat/session")
async def get_session_info():
    """Get current session information including token usage"""
    return {
        "session_started": agent_state.session_started,
        "message_count": len(agent_state.conversation_history),
        "total_cost_usd": agent_state.session_total_cost,
        "context_tokens": agent_state.session_context_tokens,
        "context_window": agent_state.session_context_window,
        "context_percent": round(
            (agent_state.session_context_tokens / agent_state.session_context_window) * 100, 1
        ) if agent_state.session_context_window > 0 else 0,
        "model": agent_state.current_model
    }


# Abilityai/lilu#257: per-runtime model surfaces, keyed on the NORMALIZED name.
# The previous shape was `if gemini: … else: <Claude>`, so a CODEX agent was
# offered Claude aliases on GET and had `-m gpt-5.6-sol` REJECTED on PUT as an
# "Invalid Claude model" — a latent Codex bug, fixed here rather than worked
# around, because adding a fourth runtime to the same `else` would have made it
# two.
_GEMINI_MODELS = ["gemini-3-pro", "gemini-3-flash", "gemini-2.5-pro", "gemini-2.5-flash"]
_CLAUDE_ALIASES = ["sonnet", "opus", "haiku", "fable"]


def _model_surface(runtime: str) -> dict:
    """``{available_models, note, validate}`` for one runtime.

    ``validate`` returns ``None`` when the id is acceptable, or the operator-
    facing reason it is not — a NAMED 400, never a generic reject.
    """
    if runtime in ("gemini-cli", "gemini"):
        return {
            "available_models": _GEMINI_MODELS,
            "note": "Gemini models. 3-pro is the most capable; 3-flash is the fast default.",
            "validate": lambda m: None if (m in _GEMINI_MODELS or m.startswith("gemini-"))
            else f"Invalid Gemini model: {m}. Use: {', '.join(_GEMINI_MODELS)}.",
        }
    if runtime == "codex":
        return {
            "available_models": ["gpt-5.6-sol"],
            "note": "OpenAI Codex model ids (e.g. gpt-5.6-sol). Any id the pinned "
                    "Codex CLI accepts is allowed.",
            # Codex ids are an OpenAI-side catalog that moves faster than this
            # file; validating the SHAPE (non-empty, no leading '-') is honest,
            # whereas an allowlist here would reject tomorrow's model.
            "validate": lambda m: None if (m and not m.startswith("-"))
            else f"Invalid Codex model: {m!r}. Expected an OpenAI model id.",
        }
    if runtime == "opencode" and execution_env.model_source_managed():
        return _managed_opencode_surface()
    if runtime == "opencode":
        return {
            "available_models": _opencode_available_models(),
            "note": "OpenCode takes a 'provider/model' id (e.g. "
                    "anthropic/claude-sonnet-5, ollama/qwen3.6:27b, "
                    "openrouter/<model>). Listed: the agent's pinned model plus "
                    "every model declared by opencode.json or an "
                    "OPENCODE_PROVIDER_<ID>_MODELS setting.",
            "validate": _validate_opencode_model,
        }
    return {
        "available_models": _CLAUDE_ALIASES,
        "note": "Claude model aliases (Anthropic API): each resolves to the current generation of its family — today sonnet (Sonnet 5.6), opus (Opus 5.6), haiku (Haiku 5.5), fable (Fable 5.2). Add [1m] suffix for the 1M extended-context beta (e.g. sonnet[1m]).",
        "validate": lambda m: None if (
            m in ["sonnet", "opus", "haiku", "fable",
                  "sonnet[1m]", "opus[1m]", "haiku[1m]", "fable[1m]"]
            or m.startswith("claude-")
        ) else f"Invalid Claude model: {m}. Use aliases (sonnet, opus, haiku, fable) or full model names.",
    }


def _managed_opencode_surface() -> dict:
    """The levels of a managed model source (trinity-enterprise#1350)."""
    from ..services.opencode_provider import OpenCodeProviderConfigError
    from ..services.opencode_runtime import (
        OpenCodeModelShapeError,
        current_managed_source,
        managed_turn_model,
    )

    def refused(model: str):
        try:
            managed_turn_model(current_managed_source(), model)
        except (OpenCodeModelShapeError, OpenCodeProviderConfigError) as exc:
            return str(exc)
        return None

    try:
        levels = list(current_managed_source().models)
    except OpenCodeProviderConfigError as exc:
        logger.warning("[OpenCode] available_models: %s", exc)
        levels = []
    return {
        "available_models": levels,
        "note": "This agent runs on a managed model source. Listed: the levels it offers.",
        "validate": refused,
    }


def _opencode_available_models() -> list:
    """``provider/model`` ids from the provider map a turn would generate now.

    Built from the same spawn env and shared config a turn uses
    (Abilityai/lilu#653), so the list is what the next turn can route — not a
    second catalog. A provider declaration that cannot be built yields an
    empty list here (the turn itself reports the named reason); a read must
    never 500 on configuration.
    """
    from ..services.execution_env import build_execution_env
    from ..services.opencode_provider import (
        ENV_RUNTIME_MODEL,
        OpenCodeProviderConfigError,
        apply_provider_config,
        configured_models,
    )
    from ..services.opencode_runtime import _load_shared_config

    env = build_execution_env()
    try:
        config = apply_provider_config(
            _load_shared_config(), model=agent_state.current_model, env=env
        )
    except OpenCodeProviderConfigError as exc:
        logger.warning("[OpenCode] available_models: provider config unbuildable: %s", exc)
        return []
    models = configured_models(config)
    pinned = (env.get(ENV_RUNTIME_MODEL) or "").strip()
    if pinned and "/" in pinned and pinned not in models:
        models.insert(0, pinned)
    return models


def _validate_opencode_model(model: str):
    """Shape-check a `provider/model` id, returning the named reason on reject.

    Imported lazily: the runtime module pulls in the subprocess/parsing stack,
    and this router is imported on every agent boot regardless of runtime.
    """
    from ..services.opencode_runtime import (
        OpenCodeModelShapeError,
        validate_provider_model,
    )
    try:
        validate_provider_model(model)
    except OpenCodeModelShapeError as exc:
        return str(exc)
    return None


@router.get("/api/model")
async def get_model():
    """Get the current model being used"""
    runtime = normalize_runtime(agent_state.agent_runtime)
    surface = _model_surface(runtime)
    return {
        "model": agent_state.current_model,
        "runtime": agent_state.agent_runtime,
        "available_models": surface["available_models"],
        "note": surface["note"],
    }


@router.put("/api/model")
async def set_model(request: ModelRequest):
    """Set the model to use for subsequent messages"""
    from fastapi import HTTPException

    runtime = normalize_runtime(agent_state.agent_runtime)
    reason = _model_surface(runtime)["validate"](request.model or "")
    if reason:
        raise HTTPException(status_code=400, detail=reason)

    agent_state.current_model = request.model
    logger.info(f"Model changed to: {request.model}")
    return {
        "status": "success",
        "model": agent_state.current_model,
        "note": "Model will be used for subsequent messages"
    }


@router.delete("/api/chat/history")
async def clear_chat_history():
    """Clear conversation history and reset session.

    #2958: also forgets the chat's own session id and its keep-set marker. No
    lock is taken (a turn may hold it for up to 30 min); a turn in flight across
    the reset drops its capture via the generation counter instead."""
    agent_state.reset_session()
    return {
        "status": "cleared",
        "session_reset": True,
        "session": {
            "total_cost_usd": 0.0,
            "context_tokens": 0,
            "context_window": agent_state.session_context_window,
            "message_count": 0
        }
    }


# ============================================================================
# Execution Termination Endpoints
# ============================================================================

@router.post("/api/executions/{execution_id}/terminate")
async def terminate_execution(execution_id: str):
    """
    Terminate a running execution by ID.

    Sends SIGINT for graceful termination, then SIGKILL if needed.
    This allows Claude Code to finish its current operation gracefully.
    """
    registry = get_process_registry()
    # registry.terminate() does up to 7s of synchronous process.wait() (SIGINT grace + SIGKILL grace);
    # run in the default executor so the event loop stays responsive to concurrent /health probes.
    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(None, registry.terminate, execution_id)

    if result["success"]:
        logger.info(f"[Terminate] Execution {execution_id} terminated successfully")
        return {"status": "terminated", "execution_id": execution_id}
    elif result["reason"] == "not_found":
        raise HTTPException(status_code=404, detail="Execution not found")
    elif result["reason"] == "already_finished":
        return {"status": "already_finished", "execution_id": execution_id, "returncode": result.get("returncode")}
    elif result["reason"] == "termination_unconfirmed":
        # #3408: the child outlived SIGINT and SIGKILL and is still registered.
        # Name the reason but keep a 500: the backend reads a 2xx as stopped,
        # which frees the execution's capacity, and a 404 as already gone, which
        # makes an A2A cancel report success. Both would be false here.
        raise HTTPException(
            status_code=500,
            detail=(
                f"termination_unconfirmed: execution {execution_id} did not exit after "
                "SIGINT and SIGKILL; it remains registered and termination can be retried"
            ),
        )
    else:
        raise HTTPException(status_code=500, detail=result.get("error", "Termination failed"))


@router.get("/api/executions/running")
async def list_running_executions():
    """
    List all currently running executions, plus IDs that finished within
    the recently-completed window (#921).

    The backend watchdog (cleanup_service) reads this endpoint to decide
    "is this execution still being tracked by the agent?" It treats either
    a currently-running entry OR a recently-completed ID as proof-of-life,
    so the race between the agent's `finally: unregister()` and the
    backend's `update_execution_status(SUCCESS)` write never produces a
    false orphan recovery.
    """
    registry = get_process_registry()
    return {
        "executions": registry.list_running(),
        # #921: backend unions this with the `executions` list when computing
        # the set of agent-known execution_ids. Older backend versions that
        # don't read this field still work — they just lose the race window
        # protection (pre-#921 behaviour).
        "recently_completed_ids": registry.list_recently_completed_ids(),
        # #2433: ids ACCEPTED (handler entry, async spawn, chat-lock wait) but
        # not yet spawned. The backend unions these too, so "accepted, not yet
        # running" is proof of life instead of an orphan verdict. Older
        # backends ignore the field (same degrade contract as #921).
        "pending_ids": registry.list_pending_ids(),
    }


@router.get("/api/executions/{execution_id}/status")
async def get_execution_status(execution_id: str):
    """
    Get status of a specific execution.

    Returns running state, return code (if finished), and metadata.
    """
    registry = get_process_registry()
    status = registry.get_status(execution_id)
    if not status:
        raise HTTPException(status_code=404, detail="Execution not found")
    return status


@router.get("/api/executions/{execution_id}/result")
async def get_execution_retained_result(execution_id: str):
    """#2944: the terminal this agent retained for a finished turn.

    Read by the backend cleanup watchdog BEFORE it fails a `running` row it can
    no longer find a dispatcher for — a backend recreate mid-turn destroys the
    coroutine that was awaiting `/api/task` / `/api/chat`, and this is where the
    result went instead of the dead socket.

    Returns:
        - 200: the #1083-shaped envelope (`status`, `response`, `error`,
          `error_code`, `terminal_reason`, `metadata`, `execution_log`,
          `session_id`) plus `retained_at` (ISO) and `truncated_log`.
        - 404 `{"detail": {"code": "no_retained_result"}}` when nothing is
          retained — for a malformed id too. The CODED body is how the backend
          tells "asked, nothing there" from an older image's bare FastAPI
          `{"detail": "Not Found"}` (no route at all), which it must keep
          treating as the pre-#2944 orphan path.
    """
    record = retained_results.get(execution_id)
    if record is None:
        raise HTTPException(status_code=404, detail={"code": "no_retained_result"})
    return {
        **record["envelope"],
        "retained_at": record.get("retained_at_iso"),
        "truncated_log": bool(record.get("truncated_log")),
    }


@router.get("/api/executions/{execution_id}/last-error")
async def get_execution_last_error(execution_id: str):
    """
    Get the last error from an execution's log buffer.

    Used by the cleanup service to preserve error context when marking
    stale executions as failed. Returns the most recent error found
    in the execution's log buffer (if any).

    Returns:
        - 200: {"error_type": str, "error_message": str} if error found
        - 200: {"error_type": null, "error_message": null} if no error
        - 404: Execution not found in buffer
    """
    registry = get_process_registry()

    # Check if execution exists (running or recently completed with buffer)
    if not registry.is_execution_running(execution_id):
        buffered = registry.get_buffered_logs(execution_id)
        if buffered is None:
            raise HTTPException(status_code=404, detail="Execution not found")

    # Extract last error from buffer
    error_info = registry.get_last_error(execution_id)
    if error_info:
        return error_info

    # No error found in buffer
    return {"error_type": None, "error_message": None}


# ============================================================================
# Live Execution Streaming Endpoints
# ============================================================================

@router.get("/api/executions/{execution_id}/stream")
async def stream_execution_log(execution_id: str):
    """
    Stream execution log entries via Server-Sent Events (SSE).

    Sends log entries in real-time as they are produced by Claude Code.
    If the execution is already running, first sends all buffered entries,
    then streams new ones.

    SSE Event format:
    - data: JSON-encoded log entry from Claude Code
    - Final message: {"type": "stream_end"}

    Note: This endpoint has no authentication - security is handled by the
    backend proxy which validates user access before proxying to agent.
    """
    registry = get_process_registry()

    # Check if execution exists
    if not registry.is_execution_running(execution_id):
        # Try to get buffered logs for recently completed execution
        buffered = registry.get_buffered_logs(execution_id)
        if buffered is None:
            raise HTTPException(status_code=404, detail="Execution not found")

        # Return buffered logs as static stream (for completed executions)
        async def static_generator():
            for entry in buffered:
                yield f"data: {json.dumps(entry)}\n\n"
            yield f"data: {json.dumps({'type': 'stream_end'})}\n\n"

        return StreamingResponse(
            static_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no"
            }
        )

    # Subscribe to live stream
    queue = registry.subscribe_logs(execution_id)
    if queue is None:
        raise HTTPException(status_code=404, detail="Execution not found")

    async def event_generator():
        """Generate SSE events from the log queue."""
        try:
            while True:
                try:
                    # Wait for next entry with timeout (allows checking if client disconnected)
                    entry = await asyncio.wait_for(queue.get(), timeout=30.0)

                    yield f"data: {json.dumps(entry)}\n\n"

                    # Check if stream ended
                    if entry.get("type") == "stream_end":
                        break
                except asyncio.TimeoutError:
                    # Send keepalive comment
                    yield ": keepalive\n\n"
        finally:
            # Unsubscribe when client disconnects
            registry.unsubscribe_logs(execution_id, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )
