"""
Claude Code execution service — chat path + runtime adapter.

Implements the ``AgentRuntime`` interface for multi-provider support; owns
the interactive chat path (``execute_claude_code``) plus the execution lock
serializing concurrent /api/chat requests. The headless task path lives in
``headless_executor.py``; stream-json parsing in ``stream_parser.py``;
error classification + result recovery in ``error_classifier.py``;
JSONL fallback recovery in ``jsonl_recovery.py``; subprocess teardown in
``subprocess_lifecycle.py``; guardrails config in ``_runtime_config.py``.
Refactored per #122 (split of the original 2137-LOC monolith).
"""
import asyncio
import json
import logging
import os
import subprocess
import threading
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from fastapi import HTTPException

from ..models import ExecutionLogEntry, ExecutionMetadata
from ..model_context import resolve_context_window
from ..state import agent_state
from ..utils.credential_sanitizer import sanitize_dict, sanitize_subprocess_line, sanitize_text
from ._runtime_config import (
    _DEFAULT_EXECUTION_TIMEOUT_SEC,
    _DEFAULT_MAX_TURNS_CHAT,
    _load_guardrails,
    merged_disallowed_tools,
    resume_args,
    turn_settings_args,
)
from .execution_env import build_execution_env, auth_override_env_layers, auto_memory_env_layer
from . import managed_hooks
from .error_classifier import (
    _classify_signal_exit,
    _diagnose_exit_failure,
    _format_rate_limit_error,
    _is_rate_limit_message,
    _model_rejection_detail,
    _model_rejection_message,
    _stream_error_reason,
    model_source_refusal,
    model_source_refusal_detail,
    model_source_retry_refusal,
)
from . import chat_session_marker
from . import jsonl_recovery as _jsonl_recovery
from .headless_executor import (
    DEFAULT_CLAUDE_MODEL,
    _attempt_empty_result_recovery,
    _recover_completed_turn_into,
    _valid_session_id,
    execute_headless_task,
)
from .process_registry import get_process_registry
from .runtime_adapter import AgentRuntime, RuntimeCapabilities
from .stream_parser import process_stream_line
from .subprocess_lifecycle import (
    _capture_pgid,
    _drain_bounded,
    _safe_close_pipes,
    _terminate_process_group,
)
from ..utils.subprocess_pgroup import EXECUTION_TAG_NAME

__all__ = [
    "ClaudeCodeRuntime",
    "execute_claude_code",
    "execute_headless_task",
    "get_claude_runtime",
    "get_execution_lock",
]

logger = logging.getLogger(__name__)

# Thread pool for running blocking subprocess operations
# This allows FastAPI to handle other requests (like /api/activity polling) during execution
# max_workers=1 ensures only one execution at a time within this container
_executor = ThreadPoolExecutor(max_workers=1)

# Asyncio lock for execution serialization (safety net for parallel request prevention)
# The platform-level execution queue is the primary protection, but this is defense-in-depth
_execution_lock = asyncio.Lock()


class ClaudeCodeRuntime(AgentRuntime):
    """Claude Code implementation of AgentRuntime interface."""

    # #3470: a SUB-003 re-issue may carry the credential for THAT spawn.
    supports_auth_override = True
    # #4156: a turn serving someone other than the owner spawns with the shared
    # auto-memory off (`execution_env.auto_memory_env_layer`).
    supports_auto_memory_switch = True

    # trinity-enterprise#1837: `execute` takes `resume_session_id`, the
    # conversation an isolated turn continues.
    supports_isolated_resume = True

    @classmethod
    def capabilities(cls) -> RuntimeCapabilities:
        # Claude is the reference runtime: full continuity (--resume of the
        # chat's own session id, #2958), the
        # Session tab's cached-UUID --resume machinery, MCP, and native cost
        # reporting (Claude Code emits total_cost_usd directly). (#1187)
        return RuntimeCapabilities(
            chat_continuity=True,
            session_tab_resume=True,
            mcp_support=True,
            cost_reporting="native",
        )

    def is_available(self) -> bool:
        """Check if Claude Code CLI is installed."""
        try:
            result = subprocess.run(
                ["claude", "--version"],
                capture_output=True,
                text=True,
                timeout=5
            )
            return result.returncode == 0
        except Exception:
            return False

    def get_default_model(self) -> str:
        """Get default Claude model."""
        return DEFAULT_CLAUDE_MODEL

    def get_context_window(self, model: Optional[str] = None) -> int:
        """Fallback context window for Claude models (#1521).

        Resolves via the shared catalog: ``[1m]`` → 1M, else the 200K safe floor.
        This is a FALLBACK — the authoritative window is the runtime-reported
        ``modelUsage.contextWindow`` captured in ``stream_parser``.
        """
        return resolve_context_window(model)

    def configure_mcp(self, mcp_servers: Dict) -> bool:
        """
        Configure MCP servers via .mcp.json file.
        Claude Code reads from ~/.mcp.json automatically.
        """
        try:
            mcp_config_path = Path.home() / ".mcp.json"
            config = {"mcpServers": mcp_servers}
            mcp_config_path.write_text(json.dumps(config, indent=2))
            logger.info(f"Configured {len(mcp_servers)} MCP servers for Claude Code")
            return True
        except Exception as e:
            logger.error(f"Failed to configure MCP: {e}")
            return False

    async def execute(
        self,
        prompt: str,
        model: Optional[str] = None,
        continue_session: bool = False,
        stream: bool = False,
        system_prompt: Optional[str] = None,
        execution_id: Optional[str] = None,
        isolated_session: bool = False,
        auth_override=None,
        disable_auto_memory: bool = False,
        resume_session_id: Optional[str] = None,
    ) -> Tuple[str, List[ExecutionLogEntry], ExecutionMetadata, List[Dict]]:
        """Execute Claude Code with the given prompt.

        Returns: (response_text, execution_log, metadata, raw_messages)
            - execution_log: Simplified ExecutionLogEntry objects for activity tracking
            - raw_messages: Full Claude Code JSON transcript for execution log viewer
        """
        # trinity-enterprise#1176: a turn whose rule lives in a hook Claude Code
        # is skipping does not start.
        await managed_hooks.require_hooks_or_owner(execution_id)
        start = await managed_hooks.turn_start(execution_id)
        # Note: continue_session is handled internally: execute_claude_code
        # resumes the chat's own session id (agent_state.chat_session_id, #2958).
        return await execute_claude_code(prompt, stream, model, system_prompt=system_prompt,
                                         execution_id=execution_id, isolated_session=isolated_session,
                                         auth_override=auth_override,
                                         disable_auto_memory=disable_auto_memory,
                                         resume_session_id=resume_session_id,
                                         file_mentions=start.file_mentions, denied=start.denied)

    async def execute_headless(
        self,
        prompt: str,
        model: Optional[str] = None,
        allowed_tools: Optional[List[str]] = None,
        system_prompt: Optional[str] = None,
        timeout_seconds: int = 900,
        max_turns: Optional[int] = None,
        execution_id: Optional[str] = None,
        resume_session_id: Optional[str] = None,
        persist_session: bool = False,
        images: Optional[List[Dict]] = None,
        auth_override=None,
        disable_auto_memory: bool = False,
    ) -> Tuple[str, List[ExecutionLogEntry], ExecutionMetadata, str]:
        """Execute Claude Code in headless mode for parallel tasks.

        Args:
            resume_session_id: Optional session ID to resume (EXEC-023)
            persist_session: If True, write the JSONL so the next --resume can find it (Session tab)
            images: Optional list of vision images: [{"media_type": str, "data": base64_str}] (#562)
            auth_override: #3470 per-spawn credential (SUB-003 re-issue); Claude only
        """
        await managed_hooks.require_hooks_or_owner(execution_id)  # trinity-enterprise#1176
        start = await managed_hooks.turn_start(execution_id)
        return await execute_headless_task(
            prompt, model, allowed_tools, system_prompt, timeout_seconds,
            max_turns, execution_id, resume_session_id,
            persist_session=persist_session, images=images,
            auth_override=auth_override,
            disable_auto_memory=disable_auto_memory,
            file_mentions=start.file_mentions, denied=start.denied,
        )


async def _execute_claude_code_once(
    prompt: str,
    stream: bool,
    model: Optional[str],
    system_prompt: Optional[str],
    execution_id: str,
    resume_session_id: Optional[str],
    attempt_state: Optional[Dict] = None,
    cli_model: Optional[str] = None,
    auth_override=None,
    disable_auto_memory: bool = False,
    file_mentions: bool = False,
    denied=None,
) -> tuple[str, List[ExecutionLogEntry], ExecutionMetadata, List[Dict]]:
    """
    Run ONE chat subprocess. ``execute_claude_code`` owns the session choice.

    Uses streaming subprocess to update session activity in REAL-TIME as tools execute.

    Uses: claude --print --output-format stream-json
    Uses --resume <resume_session_id> when the chat has its own session (#2958)
    Uses --model to select Claude model (sonnet, opus, haiku, or full model name)

    Args:
        prompt: User message
        stream: Whether to stream (unused currently)
        model: Model override (already resolved into agent_state.current_model)
        system_prompt: Platform instructions appended via --append-system-prompt
        resume_session_id: the session to resume (the chat's own, or the one
            an isolated turn was given), or None for a cold start
        attempt_state: filled with this attempt's ``execution_log`` so the
            caller can tell whether a failed attempt ran a tool
        cli_model: the model for THIS turn when it must not come from the
            shared ``agent_state.current_model`` (an isolated turn, #752)

    Returns: (response_text, execution_log, metadata, raw_messages)
        - execution_log: Simplified ExecutionLogEntry objects for activity tracking
        - raw_messages: Full Claude Code JSON transcript for execution log viewer
    """

    try:
        # Note: Claude Code will use whatever authentication is available:
        # 1. OAuth session from /login (Claude Pro/Max subscription) - stored in ~/.claude.json
        # 2. ANTHROPIC_API_KEY environment variable (API billing)
        # We don't require ANTHROPIC_API_KEY since users may be logged in with their subscription.

        # Build command
        # Use stream-json for detailed execution log (requires --verbose)
        cmd = ["claude", "--print", "--output-format", "stream-json", "--verbose", "--dangerously-skip-permissions"]
        # ent#1492: skill shell lines off even when the managed files are skipped.
        # ent#1916: and file mentions off, unless this turn may use them.
        # ent#1636: and the files the owner keeps from this turn closed.
        cmd.extend(turn_settings_args(file_mentions, denied.rules if denied else ()))

        # GUARD-003: apply turn cap + disallowed tools from guardrails config.
        guardrails = _load_guardrails()
        max_turns_chat = int(guardrails.get("max_turns_chat") or _DEFAULT_MAX_TURNS_CHAT)
        cmd.extend(["--max-turns", str(max_turns_chat)])
        logger.info(f"[Chat] Limiting to {max_turns_chat} agentic turns")
        # GUARD-003 deny-list ∪ the platform denials (#2454) ∪ the skill tools on a
        # gated agent whose skill-gate hook is skipped (trinity-enterprise#1176) ∪ the
        # tools the owner keeps from this turn (trinity-enterprise#1636).
        disallowed_tools = merged_disallowed_tools(
            guardrails, extra=managed_hooks.gated_fallback_denials(), denied=denied.tools if denied else ())
        if disallowed_tools:
            cmd.extend(["--disallowedTools", ",".join(disallowed_tools)])
            # Without what the owner keeps: a log line is not theirs alone.
            logger.info(f"[Chat] Disallowed tools: {[t for t in disallowed_tools if not denied or t not in denied.tools]}")
        # GUARD-003 (#313): wall-clock cap so a stuck claude subprocess
        # (billing error, stalled stream, max-turns evasion) doesn't hang
        # the chat session until the container is killed externally.
        timeout_seconds = int(
            guardrails.get("execution_timeout_sec") or _DEFAULT_EXECUTION_TIMEOUT_SEC
        )

        # Add MCP config if .mcp.json exists (for agent-to-agent collaboration via Trinity MCP)
        mcp_config_path = Path.home() / ".mcp.json"
        if mcp_config_path.exists():
            cmd.extend(["--mcp-config", str(mcp_config_path)])

        # Add model selection if set
        turn_model = cli_model or agent_state.current_model
        if turn_model:
            cmd.extend(["--model", turn_model])
            logger.info(f"Using model: {turn_model}")

        # #2958: resume the chat's OWN session by id. Never `--continue`, which
        # takes the newest JSONL in the shared project dir whoever wrote it —
        # a scheduled run's near-full context, paid for by an auto-compaction.
        if resume_session_id:
            cmd.extend(resume_args(resume_session_id))
            logger.info(f"Resuming chat session {resume_session_id}")
        else:
            logger.info("Starting new conversation session")

        # Add platform system prompt if provided
        if system_prompt:
            cmd.extend(["--append-system-prompt", system_prompt])
            logger.info(f"Appending system prompt ({len(system_prompt)} chars)")

        # Initialize tracking structures
        execution_log: List[ExecutionLogEntry] = []
        if attempt_state is not None:
            attempt_state["execution_log"] = execution_log
        raw_messages: List[Dict] = []  # Capture ALL raw JSON messages for execution log viewer
        # Issue #640: track stdout JSON parse failures so operators can see when
        # the wire was corrupted (interleaved/truncated lines that json.loads
        # silently dropped before #639's recovery path could capture them).
        # Mutable single-element box so the reader thread and the main thread
        # share the same state without locking.
        parse_fail_state: Dict[str, object] = {"count": 0, "first_sample": None}
        # trinity-enterprise#1597: a refusal the stdout reader stopped the run on.
        source_refusal: Dict[str, object] = {}
        metadata = ExecutionMetadata()
        # #1521: seed the fallback context window from the model catalog BEFORE
        # the stream runs. The stream parser overwrites this from the runtime's
        # modelUsage.contextWindow (the primary) when present; when it isn't
        # (salvage / partial-metadata paths), this catalog value is the real
        # denominator — NOT the flat 200K Pydantic default (get_context_window
        # is never called for Claude, so this seed is the only fallback hook).
        metadata.context_window = resolve_context_window(cli_model or model or agent_state.current_model)
        tool_start_times: Dict[str, datetime] = {}
        response_parts: List[str] = []
        # #678: capture turn-start timestamp so JSONL recovery can scope
        # records to this turn (the resumed JSONL accumulates across all
        # turns of the session). Mirror format from headless_executor.py:217.
        task_start_iso = datetime.utcnow().isoformat() + "Z"

        # Mark session as potentially running (will be set to running when first tool starts)
        logger.info(f"Starting Claude Code with streaming: {' '.join(cmd[:5])}...")

        # Use Popen for real-time streaming instead of blocking run().
        # Issue #407: start_new_session=True puts claude (and hook children
        # it spawns) into their own process group so we can reap the whole
        # tree on exit — hook grandchildren can otherwise outlive claude
        # and wedge readline() forever via inherited pipe FDs.
        # Issue #817: TRINITY_EXECUTION_ID env var is inherited by every
        # descendant across fork/exec/setsid/double-fork. Cleanup uses it
        # to identify and kill orphans that escape both the pgid sweep
        # and the FD-based pipe-writer sweep.
        # #3470: a SUB-003 re-issue's credential is a layer of THIS spawn only.
        auth_extra, auth_drop = auth_override_env_layers(auth_override)
        process = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,  # Line buffered
            start_new_session=True,
            env=build_execution_env({
                **auth_extra,
                # #4156: above `.env`, so the file cannot turn it back on.
                **auto_memory_env_layer(disable_auto_memory),
                EXECUTION_TAG_NAME: execution_id,
                # #2127: same ceiling as the headless path. The chat path has no
                # early-finalize to gate (it plainly waits for the process), so
                # it never had the #2127 kill — but it spawns the same CLI, which
                # stops waiting for background subagents after its own 10-minute
                # default and finalizes with the fan-out unfinished. Applying the
                # ceiling to only the reported path is the recurring
                # one-of-two-call-sites escape (#686, #1264).
                "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS": str(int(timeout_seconds * 1000)),
            }, drop=auth_drop),
        )
        # Issue #407: capture pgid now — after wait() reaps the parent,
        # the pid is gone and we lose the ability to signal the group.
        process_pgid = _capture_pgid(process)

        # Register process for potential termination
        registry = get_process_registry()
        registry.register(execution_id, process, metadata={
            "type": "chat",
            "message_preview": prompt[:100],
            "pgid": process_pgid,
        })

        # Write prompt to stdin and close it.
        # #2433 review: the `finally: registry.unregister()` further down starts
        # after this write, so a BrokenPipeError here (the `register()` above
        # SIGKILLs the group when a cancel landed while the execution was
        # pending) leaks the entry — which since #2433 is reported to the
        # backend as agent-known for a full RECENTLY_COMPLETED TTL, blocking
        # orphan recovery for that row. Same guard as the Gemini paths.
        try:
            process.stdin.write(prompt)
            process.stdin.close()
        except BaseException:
            # #3408: since #3307 `unregister()` keeps a live child, so a write
            # that fails while the child lives (an unencodable prompt, say) must
            # end it first: no reader exists yet and its stdin is still open.
            # The kill waits up to ~2s, so it runs off the event loop; this
            # coroutine's `loop` is assigned only further down.
            # Best-effort and logged, never raised: the caller must see the
            # handoff error, and the pipes close even if the kill fails.
            def _abort_handoff():
                try:
                    _terminate_process_group(process, graceful_timeout=0, pgid=process_pgid, execution_tag=execution_id)
                except Exception:
                    logger.exception(f"[Chat] killing {execution_id} after its failed handoff raised")
                finally:
                    for pipe in (process.stdin, process.stdout, process.stderr):
                        try:
                            pipe.close()
                        except Exception:  # noqa: BLE001 — a close after a failed write flushes again
                            logger.debug(f"[Chat] pipe close after failed handoff of {execution_id} raised", exc_info=True)

            try:
                teardown = asyncio.get_running_loop().run_in_executor(None, _abort_handoff)
            except Exception:
                # The executor refused (shut down, or no thread to start): log it,
                # keep the live child owned, and still re-raise the handoff error.
                logger.exception(f"[Chat] could not start the teardown of {execution_id} after its failed handoff")
                teardown = None
            if teardown is None:
                registry.unregister(execution_id)
            else:
                try:
                    await asyncio.shield(teardown)
                finally:
                    # Release only once the child is dead: now, or, if this await
                    # was cancelled mid-teardown, when the teardown ends.
                    if teardown.done():
                        registry.unregister(execution_id)
                    else:
                        teardown.add_done_callback(lambda _: registry.unregister(execution_id))
            raise

        stderr_lines: List[str] = []

        def read_stdout():
            """Read stdout (stream-json); parse and publish log entries."""
            try:
                for line in iter(process.stdout.readline, ''):
                    if not line:
                        break
                    # Issue #630: per-line try/except so one bad line does
                    # not kill the reader and cost us the result line later
                    # in the stream.
                    try:
                        try:
                            raw_msg = json.loads(line.strip())
                        except json.JSONDecodeError:
                            # Issue #640: track parse failures so the
                            # empty-result path can report them. Capture
                            # only the first sample (sanitized + length-
                            # capped) — flooding logs on a long corrupted
                            # task would harm signal more than help.
                            parse_fail_state["count"] = int(parse_fail_state["count"]) + 1  # type: ignore[arg-type]
                            if parse_fail_state["first_sample"] is None:
                                sample = sanitize_subprocess_line(line).rstrip("\n")
                                if len(sample) > 300:
                                    sample = sample[:299] + "…"
                                parse_fail_state["first_sample"] = sample
                            raw_msg = None

                        if isinstance(raw_msg, dict):
                            # SECURITY: Sanitize credentials from output before storing
                            raw_msg = sanitize_dict(raw_msg)
                            raw_messages.append(raw_msg)
                            try:
                                registry.publish_log_entry(execution_id, raw_msg)
                            except Exception as pub_err:  # noqa: BLE001
                                logger.warning(
                                    f"publish_log_entry failed (continuing): {pub_err}"
                                )
                            # trinity-enterprise#1597: stop on the first 401
                            # retry on a managed model source.
                            retry_refusal = model_source_retry_refusal(raw_msg)
                            if retry_refusal is not None:
                                logger.warning("[Chat] Model source refused the key; stopping the run")
                                source_refusal["refusal"] = retry_refusal
                                _terminate_process_group(process, graceful_timeout=2, pgid=process_pgid, execution_tag=execution_id)
                                break
                        sanitized_line = sanitize_subprocess_line(line)
                        process_stream_line(sanitized_line, execution_log, metadata, tool_start_times, response_parts,
                                            execution_id=execution_id)
                    except Exception as line_err:  # noqa: BLE001
                        logger.warning(
                            f"Per-line stdout processing error (continuing): {line_err}"
                        )
            except Exception as e:
                logger.error(f"Error reading Claude output: {e}")

        def read_stderr():
            """Read stderr line by line (captured for error reporting)."""
            try:
                for line in iter(process.stderr.readline, ''):
                    if not line:
                        break
                    stderr_lines.append(line)
            except Exception as e:
                logger.error(f"Error reading Claude stderr: {e}")

        def read_subprocess_output():
            """Runs in thread pool. Starts stdout/stderr reader threads, waits
            for subprocess (bounded by timeout_seconds — GUARD-003 #313),
            drains readers with process-group cleanup if hook grandchildren
            still hold pipes open (Issue #407)."""
            stdout_thread = threading.Thread(target=read_stdout, daemon=True)
            stderr_thread = threading.Thread(target=read_stderr, daemon=True)
            stdout_thread.start()
            stderr_thread.start()

            try:
                return_code = process.wait(timeout=timeout_seconds)
            except subprocess.TimeoutExpired:
                logger.error(
                    f"[Chat] Session {execution_id} timed out after {timeout_seconds}s "
                    f"— killing process group"
                )
                _terminate_process_group(process, graceful_timeout=5, pgid=process_pgid, execution_tag=execution_id)
                _drain_bounded(process, stdout_thread, stderr_thread,
                               grace=3, pgid=process_pgid,
                               execution_tag=execution_id)
                raise

            _drain_bounded(process, stdout_thread, stderr_thread,
                           grace=5, pgid=process_pgid,
                           execution_tag=execution_id)

            stderr = ''.join(stderr_lines)
            stderr = sanitize_text(stderr) if stderr else stderr
            return stderr, return_code

        # Run the blocking subprocess reading in a thread pool to allow FastAPI
        # to handle other requests (like /api/activity polling) during execution.
        # Outer asyncio.wait_for is a safety net with a small grace period for
        # drain/cleanup after the inner process.wait() already bounded itself.
        loop = asyncio.get_event_loop()
        waiter_abandoned = threading.Event()

        def read_owned_subprocess_output():
            try:
                return read_subprocess_output()
            finally:
                if waiter_abandoned.is_set():
                    loop.call_soon_threadsafe(lambda: registry.unregister(execution_id))

        # Unlike headless execution, chat has already spawned its child before
        # submitting the reader. Even a queued reader must run to reap it.
        worker = loop.run_in_executor(_executor, read_owned_subprocess_output)
        # A timeout/cancel can end the HTTP waiter before this worker. Consume
        # its eventual exception without changing what an active await sees.
        worker.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        try:
            try:
                stderr_output, return_code = await asyncio.wait_for(
                    asyncio.shield(worker),
                    timeout=timeout_seconds + 60
                )
            except asyncio.CancelledError:
                waiter_abandoned.set()
                raise
            except asyncio.TimeoutError:
                waiter_abandoned.set()
                logger.error(
                    f"[Chat] Outer timeout on session {execution_id} "
                    f"— killing process group as last resort"
                )
                # _terminate_process_group does up to 4s of process.wait() (SIGTERM grace + SIGKILL grace);
                # off-load to the executor so the event loop stays responsive while we tear down.
                await loop.run_in_executor(
                    None,
                    lambda: _terminate_process_group(process, graceful_timeout=2, pgid=process_pgid, execution_tag=execution_id),
                )
                await loop.run_in_executor(None, _safe_close_pipes, process)
                raise HTTPException(
                    status_code=504,
                    detail=f"Chat execution timed out after {timeout_seconds} seconds"
                )
            except subprocess.TimeoutExpired:
                logger.error(f"[Chat] Session {execution_id} timed out after {timeout_seconds}s")
                raise HTTPException(
                    status_code=504,
                    detail=f"Chat execution timed out after {timeout_seconds} seconds"
                )

            # #2958: authoritative compact_events from the JSONL, read BEFORE the
            # error checks so the #678 structured 502 body carries them too.
            # Stdout's compact_boundary has no compactMetadata (the numbers are
            # null placeholders). Off the event loop: a chat JSONL now grows
            # for the life of the session (the read is capped at 10 MB).
            compact_sid = _valid_session_id(metadata.session_id)
            if compact_sid:
                jsonl_compacts = await loop.run_in_executor(
                    None,
                    lambda: _jsonl_recovery._extract_compact_events_from_jsonl(
                        compact_sid, since_iso=task_start_iso
                    ),
                )
                if jsonl_compacts:
                    metadata.compact_events = jsonl_compacts
                    for ev in jsonl_compacts:
                        logger.info(
                            f"event=session_auto_compact "
                            f"claude_session_id={compact_sid} "
                            f"trigger={ev.trigger} "
                            f"pre_tokens={ev.pre_tokens} "
                            f"post_tokens={ev.post_tokens} "
                            f"duration_ms={ev.duration_ms}"
                        )

            # trinity-enterprise#1597: a managed model source's refusal outranks
            # every branch below. Mirrors headless_executor._finalize_headless_result.
            if source_refusal or return_code != 0 or metadata.error_type:
                refusal = source_refusal.get("refusal") or model_source_refusal(metadata, stderr_output)
                if refusal is not None:
                    logger.error(
                        f"[Chat] Model source refused the call: "
                        f"status={refusal.get('source_status')} code={refusal.get('source_code')}"
                    )
                    raise HTTPException(status_code=400, detail=model_source_refusal_detail(refusal))

            # Check for rate limit detected during stream parsing (takes priority)
            if metadata.error_type == "rate_limit":
                error_detail = _format_rate_limit_error(metadata)
                logger.error(f"Claude Code rate limit: {error_detail}")
                raise HTTPException(
                    status_code=429,
                    detail=error_detail
                )

            # Stream parser sets ``metadata.error_type = "authentication_failed"``
            # from the assistant message's ``error`` field. Surface it before the
            # generic non-zero-exit-code fallback below so the 503 detail carries
            # the actual claude error message rather than `_diagnose_exit_failure`'s
            # generic wording. Mirrors the symmetric check in headless_executor.
            if metadata.error_type == "authentication_failed":
                auth_msg = sanitize_text(metadata.error_message or "Authentication failed")
                logger.error(f"[Chat] Auth failure (stream-parser signal): {auth_msg[:200]}")
                raise HTTPException(
                    status_code=503,
                    detail=f"Authentication failure: {auth_msg[:300]}. Check subscription token or API key configuration."
                )

            # #3012: Claude Code refused the model. Mirrors the check in
            # headless_executor._finalize_headless_result — a 400 with
            # error_code "model_unsupported", never the generic 500.
            model_rejection = _model_rejection_message(
                metadata, stderr_output if return_code != 0 else ""
            )
            if model_rejection is not None:
                logger.error(f"[Chat] Model rejected by Claude Code: {model_rejection[:200]}")
                raise HTTPException(status_code=400, detail=_model_rejection_detail(model_rejection))

            # Check for errors
            if return_code != 0:
                # Issue #906: Signal terminations (SIGKILL/SIGTERM/SIGINT — OOM,
                # timeout, operator cancel) must be classified before the
                # auth-fallback heuristic in `_diagnose_exit_failure`, which
                # would otherwise misread "zero tokens processed" as an
                # expired subscription token. Mirrors the symmetric check
                # in headless_executor (Issue #516).
                signal_exit = _classify_signal_exit(return_code, metadata)
                if signal_exit is not None:
                    status_code, detail = signal_exit
                    logger.warning(f"[Chat] {detail}")
                    raise HTTPException(status_code=status_code, detail=detail)

                error_detail = stderr_output[:500] if stderr_output else ""
                # #3340: an error the stream named outranks stderr. Mirrors
                # headless_executor._finalize_headless_result.
                if _stream_error_reason(metadata) or not error_detail:
                    error_detail = _diagnose_exit_failure(return_code, metadata)
                # Also check if stderr contains a rate limit message
                if _is_rate_limit_message(error_detail) or _is_rate_limit_message(stderr_output):
                    raise HTTPException(
                        status_code=429,
                        detail=f"Subscription usage limit: {error_detail[:300]}"
                    )
                logger.error(f"Claude Code failed (exit {return_code}): {error_detail}")
                raise HTTPException(
                    status_code=500,
                    detail=f"Claude Code execution failed (exit code {return_code}): {error_detail[:300]}"
                )

            # #1673 / #2968: an `is_error` result with a clean exit (the
            # stream parser marks it `execution_error`) is a failure, whatever
            # text it carries — a failed `--resume` (#2958), an `API Error: …`
            # in the result field, or a partial answer cut off mid-turn. Parity
            # with headless_executor._finalize_headless_result: first the #1870
            # completed-turn recovery, gated on on-disk `stop_reason=end_turn`
            # evidence (never on the stdout text, which would re-open #1673),
            # so a finished answer the CLI mislabelled is kept; otherwise 502
            # (not 503 — clear of SUB-003's auth auto-switch) with the
            # sanitized cause. The structured body matches the #678/#1853
            # shape so the backend salvages cost/context onto the FAILED row.
            # Off the event loop, like the compact read above: it parses the
            # session JSONL. The reader threads are done, so nothing else
            # touches `metadata` / `response_parts` while it mutates them.
            if metadata.error_type == "execution_error":
                recovered = await loop.run_in_executor(
                    None,
                    lambda: _recover_completed_turn_into(
                        metadata=metadata,
                        response_parts=response_parts,
                        session_id=metadata.session_id or resume_session_id,
                        since_iso=task_start_iso,
                        label=execution_id,
                    ),
                )
                if not recovered:
                    err = sanitize_text(metadata.error_message or "Execution error")
                    logger.error(f"[Chat] Claude Code execution error: {err[:300]}")
                    meta = sanitize_dict(metadata.model_dump())
                    meta["session_id"] = _valid_session_id(metadata.session_id)
                    raise HTTPException(
                        status_code=502,
                        detail={"message": f"Execution error: {err[:300]}", "metadata": meta},
                    )

            # #678: empty-result recovery before falling through to the
            # generic 500. Tries JSONL metadata back-fill then text
            # recovery; raises a structured 502 dict body when truly empty.
            # Parity with the async path's _finalize_headless_result.
            parse_fail_count_for_recovery = int(parse_fail_state["count"])  # type: ignore[arg-type]
            parse_fail_sample = parse_fail_state.get("first_sample")  # type: ignore[union-attr]
            hard_failure = _attempt_empty_result_recovery(
                metadata=metadata,
                raw_messages=raw_messages,
                response_parts=response_parts,
                parse_failure_count=parse_fail_count_for_recovery,
                parse_failure_sample=parse_fail_sample if isinstance(parse_fail_sample, str) else None,
                task_start_iso=task_start_iso,
            )
            if hard_failure is not None:
                status_code, body = hard_failure
                logger.error(f"[Chat] {body['message']}")
                raise HTTPException(status_code=status_code, detail=body)

            # Build final response text
            response_text = "\n".join(response_parts) if response_parts else ""
            # SECURITY: Sanitize credentials from response text
            response_text = sanitize_text(response_text)

            if not response_text:
                raise HTTPException(
                    status_code=500,
                    detail="Claude Code returned empty response"
                )

            # Count unique tools used
            tool_use_count = len([e for e in execution_log if e.type == "tool_use"])
            metadata.tool_count = tool_use_count
            metadata.execution_id = execution_id  # Track execution_id in metadata

            # Log metadata for debugging
            # NOTE: input_tokens already includes cached tokens - cache_creation and cache_read are billing subsets, NOT additional
            parse_fail_count = int(parse_fail_state["count"])  # type: ignore[arg-type]
            logger.info(f"Claude response: cost=${metadata.cost_usd}, duration={metadata.duration_ms}ms, tools={metadata.tool_count}, context={metadata.input_tokens}/{metadata.context_window}, raw_messages={len(raw_messages)}, parse_failures={parse_fail_count}, execution_id={execution_id}")
            # Issue #640: surface stream-json parse failures even when the
            # response built successfully. They mean some lines were dropped —
            # the response may be incomplete in subtle ways (e.g. a tool_result
            # missing) and operators should know.
            if parse_fail_count:
                sample = parse_fail_state["first_sample"]
                logger.warning(
                    f"[Chat] {parse_fail_count} stdout line(s) failed JSON parse "
                    f"(first sample: {sample!r}). Likely cause: stdio MCP child "
                    f"interleaved with claude on the agent-server pipe. "
                    f"execution_id={execution_id}"
                )

            return response_text, execution_log, metadata, raw_messages
        finally:
            # Always unregister process when done
            registry.unregister(execution_id)

    except HTTPException:
        raise
    except Exception as e:
        # trinity#4284: an exception we did not raise ourselves. Its text goes to
        # the log, scrubbed; the answer names only the class.
        logger.error(
            "Claude Code execution error (%s): %s",
            type(e).__name__, sanitize_text("".join(traceback.format_exception(e))),
        )
        raise HTTPException(status_code=500, detail=f"Execution error: {type(e).__name__}") from e


# #2958: statuses that are never a dead-session symptom — a rate limit, an auth
# failure or a timeout is retried by nobody here, and a cold retry would only
# double the cost of the same failure. #3012: 400 is a model the CLI refused —
# a cold retry sends the same --model and is refused the same way.
_NO_COLD_RETRY_STATUSES = frozenset({400, 429, 503, 504})


def _reset_session_counters() -> None:
    """A fresh session starts from zero context. Without this a cold start
    reports the old session's ~170k tokens as `context_used` — the same false
    "degraded" signal #2958 is about. The displayed history is kept."""
    agent_state.session_context_tokens = 0
    agent_state.session_total_cost = 0.0
    agent_state.session_total_output_tokens = 0


def _cold_retry_reason(
    resume_session_id: Optional[str],
    exc: HTTPException,
    attempt_state: Dict,
    execution_id: str,
) -> Optional[str]:
    """Return why a failed resume turn may be retried cold, or None.

    Decided by the FILESYSTEM after the failure, never by the CLI's error text
    (that sits behind an `[ede_diagnostic]` header since #1849 and has broken a
    substring matcher before). Checking after the failure leaves no gap between
    check and use: the file is gone at the moment we know the resume failed.
    """
    if not resume_session_id:
        return None
    if exc.status_code in _NO_COLD_RETRY_STATUSES:
        return None
    jsonl = Path(_jsonl_recovery._JSONL_PROJECTS_DIR) / f"{resume_session_id}.jsonl"
    if jsonl.exists():
        return None
    # A turn that ran a tool may have had side effects; never repeat them.
    if any(e.type == "tool_use" for e in attempt_state.get("execution_log") or []):
        return None
    if get_process_registry().was_terminated(execution_id):
        return None
    return "resume_jsonl_missing"


async def execute_claude_code(prompt: str, stream: bool = False, model: Optional[str] = None, system_prompt: Optional[str] = None, execution_id: Optional[str] = None, isolated_session: bool = False, auth_override=None, disable_auto_memory: bool = False, resume_session_id: Optional[str] = None, file_mentions: bool = False, denied=None) -> tuple[str, List[ExecutionLogEntry], ExecutionMetadata, List[Dict]]:
    """
    Execute one chat turn, resuming only the chat's OWN session (#2958).

    The chat records its session id after each successful turn and resumes it
    with ``--resume <id>``. A different effective model starts a fresh session.
    A resume whose JSONL is gone (reaped, deleted) gets ONE cold retry. A reset
    (``DELETE /api/chat/history``) during the turn discards the capture.

    ``isolated_session`` (trinity-enterprise#752, #1837): the turn runs outside
    the chat's own session and is NOT kept as it. The platform sets it for a
    self-approved turn of a gated skill and for every turn that does not serve
    the owner, so the next own turn resumes the chat's session as it was.
    ``resume_session_id`` names the conversation such a turn continues (a
    person's own, kept by the platform); it is read only for an isolated turn.

    Returns: (response_text, execution_log, metadata, raw_messages)
    """
    if not agent_state.claude_code_available:
        raise HTTPException(
            status_code=503,
            detail="Claude Code is not available in this container"
        )

    if isolated_session:
        return await _execute_isolated_turn(
            prompt, stream, model, system_prompt, execution_id or str(uuid.uuid4()),
            _valid_session_id(resume_session_id),
            auth_override=auth_override, disable_auto_memory=disable_auto_memory,
            file_mentions=file_mentions, denied=denied,
        )

    # Safety-net fallback: backend always resolves model before calling the agent
    # (#831), so this branch should only fire for direct agent-server calls.
    if not model and not agent_state.current_model:
        model = DEFAULT_CLAUDE_MODEL
        logger.debug("[Chat] No model specified, defaulting to %r", DEFAULT_CLAUDE_MODEL)

    # Update model if specified (persists for session)
    if model:
        agent_state.current_model = model
        logger.info(f"Model set to: {model}")
    effective_model = agent_state.current_model

    # Use provided execution_id if available (enables termination tracking from
    # backend). Minted here so a cold retry keeps the same id.
    execution_id = execution_id or str(uuid.uuid4())

    generation = agent_state.chat_session_generation
    resume = _valid_session_id(agent_state.chat_session_id)
    if resume and agent_state.chat_session_model != effective_model:
        # AC2: a model change never continues a session built under another
        # model (it would throw away the prompt cache mid-session).
        logger.info(
            f"event=chat_session_model_change agent={agent_state.agent_name} "
            f"old={agent_state.chat_session_model} new={effective_model}"
        )
        resume = None
    if not resume:
        _reset_session_counters()

    attempt_state: Dict = {}
    try:
        result = await _execute_claude_code_once(
            prompt, stream, model, system_prompt, execution_id, resume, attempt_state,
            auth_override=auth_override, disable_auto_memory=disable_auto_memory,
            file_mentions=file_mentions, denied=denied,
        )
    except HTTPException as exc:
        reason = _cold_retry_reason(resume, exc, attempt_state, execution_id)
        if reason is None:
            raise
        # Re-register as pending BEFORE the cancel check: a cancel that lands
        # in the gap is then recorded and `register()` kills at spawn.
        registry = get_process_registry()
        registry.register_pending(execution_id, metadata={"type": "chat"})
        if registry.was_terminated(execution_id):
            registry.discard_pending(execution_id)
            raise
        logger.warning(
            f"event=chat_resume_fallback agent={agent_state.agent_name} "
            f"session={resume} reason={reason}"
        )
        agent_state.chat_session_id = None
        agent_state.chat_session_model = None
        chat_session_marker.clear()
        _reset_session_counters()
        result = await _execute_claude_code_once(
            prompt, stream, model, system_prompt, execution_id, None, {},
            auth_override=auth_override, disable_auto_memory=disable_auto_memory,
            file_mentions=file_mentions, denied=denied,
        )

    _capture_chat_session(result[2], effective_model, generation)
    return result


async def _execute_isolated_turn(
    prompt: str,
    stream: bool,
    model: Optional[str],
    system_prompt: Optional[str],
    execution_id: str,
    resume: Optional[str],
    *,
    auth_override=None,
    disable_auto_memory: bool = False,
    file_mentions: bool = False,
    denied=None,
) -> tuple[str, List[ExecutionLogEntry], ExecutionMetadata, List[Dict]]:
    """A turn outside the chat's own session (trinity-enterprise#752, #1837).

    It continues ``resume`` when the platform names a conversation (a person's
    own), else it starts fresh. Either way: no capture, no marker, no
    shared-model or session-counter change. The chat's own session id is never
    read here and never moved, also when ``resume`` is gone: that gets ONE cold
    retry, as the chat's own does, and the id that paid for it is the turn's.
    The turn's model is its own: the request's, else the chat's current one.
    """
    turn_model = model or agent_state.current_model or DEFAULT_CLAUDE_MODEL
    attempt_state: Dict = {}
    try:
        return await _execute_claude_code_once(
            prompt, stream, model, system_prompt, execution_id, resume, attempt_state,
            cli_model=turn_model, auth_override=auth_override,
            disable_auto_memory=disable_auto_memory, file_mentions=file_mentions, denied=denied,
        )
    except HTTPException as exc:
        reason = _cold_retry_reason(resume, exc, attempt_state, execution_id)
        if reason is None:
            raise
        # As on the chat's own path: pending BEFORE the cancel check.
        registry = get_process_registry()
        registry.register_pending(execution_id, metadata={"type": "chat"})
        if registry.was_terminated(execution_id):
            registry.discard_pending(execution_id)
            raise
        logger.warning(
            f"event=chat_resume_fallback agent={agent_state.agent_name} "
            f"session={resume} reason={reason} isolated=true"
        )
        return await _execute_claude_code_once(
            prompt, stream, model, system_prompt, execution_id, None, {},
            cli_model=turn_model, auth_override=auth_override,
            disable_auto_memory=disable_auto_memory, file_mentions=file_mentions, denied=denied,
        )


def _capture_chat_session(
    metadata: ExecutionMetadata, effective_model: Optional[str], generation: int
) -> None:
    """Record the session a SUCCESSFUL turn ran in. A failed turn never gets
    here, so it never moves the id (#2958 F1)."""
    if agent_state.chat_session_generation != generation:
        logger.info(
            f"event=chat_session_capture_discarded agent={agent_state.agent_name} "
            f"reason=reset_during_turn"
        )
        return
    sid = _valid_session_id(metadata.session_id)
    if not sid:
        return
    agent_state.chat_session_id = sid
    agent_state.chat_session_model = effective_model
    agent_state.session_started = True
    # A failed write keeps the in-memory id (T-C): a later reap of the
    # unprotected JSONL is absorbed by the cold retry.
    chat_session_marker.write(sid, effective_model)


def get_execution_lock():
    """Get the execution lock for chat endpoint"""
    return _execution_lock


# Global Claude Code runtime instance
_claude_runtime = None

def get_claude_runtime() -> ClaudeCodeRuntime:
    """Get or create the global Claude Code runtime instance."""
    global _claude_runtime
    if _claude_runtime is None:
        _claude_runtime = ClaudeCodeRuntime()
    return _claude_runtime
