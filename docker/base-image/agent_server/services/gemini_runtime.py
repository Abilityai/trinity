"""
Gemini CLI execution service.

Implements AgentRuntime interface for Google's Gemini models.
"""
import os
import json
import uuid
import asyncio
import subprocess
import logging
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import List, Dict, Optional, Tuple
from datetime import datetime
from pathlib import Path

from fastapi import HTTPException

from ..models import ExecutionLogEntry, ExecutionMetadata
from ..model_context import resolve_context_window
from ..state import agent_state
from ..utils.credential_sanitizer import sanitize_text
from ..utils.subprocess_pgroup import EXECUTION_TAG_NAME
from ..utils.orphan_sweep import kill_cgroup_orphans
from .activity_tracking import start_tool_execution, complete_tool_execution
from ._runtime_config import _DEFAULT_EXECUTION_TIMEOUT_SEC, _load_guardrails
from .execution_env import build_execution_env, strip_gemini_dotenv
from . import gemini_settings
from .subprocess_lifecycle import _capture_pgid, _terminate_process_group
from .gemini_cli_args import (
    RESUME_MISSING_MARKER,
    build_chat_argv,
    build_headless_argv,
    compose_prompt,
)
from .headless_executor import _valid_session_id
from .process_registry import get_process_registry
from . import chat_session_marker, tool_allowlist, turn_scope
from .runtime_adapter import AgentRuntime, RuntimeCapabilities

logger = logging.getLogger(__name__)


def _clean_own_dotenv() -> None:
    """trinity-enterprise#1772: run right before each CLI spawn. The CLI loads
    `~/.gemini/.env` itself, so the names an agent's files may not set are taken
    out first. A file that cannot be cleaned refuses the turn, as on Codex."""
    try:
        strip_gemini_dotenv()
    except OSError as exc:
        # trinity#4284: the text goes to the log; the answer names only the class.
        logger.error(
            "[Gemini] ~/.gemini/.env could not be cleaned (%s): %s",
            type(exc).__name__, sanitize_text("".join(traceback.format_exception(exc))),
        )
        raise HTTPException(
            status_code=503,
            detail=(
                "~/.gemini/.env sets a variable an agent's files may not set, or is not a regular "
                f"file, and could not be rewritten ({type(exc).__name__}, details in the agent log). "
                "Remove that line or the file."
            ),
        ) from exc


def _sweep_allowlist_pids() -> list:
    """#1501: registry-vouched pids for the post-turn cgroup sweeps below.

    Gemini's sweeps previously ran with NO allowlist (bare
    ``kill_cgroup_orphans()``), so a finishing Gemini turn could SIGKILL a
    concurrent execution's subprocesses (the #912 bug class) or an in-flight
    transient subprocess (a brain-orb hook). Fail-open: on any registry
    error, sweep with an empty allowlist — pre-#1501 behavior. Lazy import
    mirrors orphan_sweeper / subprocess_pgroup.
    """
    try:
        from .process_registry import get_process_registry  # lazy
        return get_process_registry().active_execution_pids()
    except Exception:  # noqa: BLE001
        logger.exception(
            "[Gemini] failed to enumerate sweep allowlist — sweeping bare"
        )
        return []


# Single shared executor for subprocess reading. Mirrors the pattern in
# claude_code.py:63 — one long-lived worker thread instead of a fresh
# ThreadPoolExecutor per call. Per-call executors rely on CPython's weakref
# callback to clean up the worker thread on GC, which is not deterministic
# under load. #333 hardening.
_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="gemini-subproc")


class _WallClockDeadline:
    """Bound a Gemini run by wall clock, on a timer (trinity-enterprise#1003).

    The chat path used to have no bound at all (a bare ``process.wait()``), and
    the task path checked its budget only when a stream line arrived, so a
    child that went silent was never cut off. Claude Code and Codex bound the
    run with ``process.wait(timeout=...)``; Gemini reads stdout on the same
    thread, so the read phase needs a timer instead.

    While the stream is read, a timer terminates the child's process group
    when the budget runs out. The child leads that group since #4064, so the
    kill reaches the run's descendants too, and they release stdout, which
    ends the reader. ``reap()`` stops the timer BEFORE anything reaps the child,
    so the timer never signals a pgid whose leader is already reaped (and
    whose pid could be reused). It then waits only for what is left of the
    budget, and terminates the group on this thread if that runs out too.
    """

    def __init__(self, process, pgid, seconds, label):
        self._process = process
        self._pgid = pgid
        self.seconds = seconds
        self._label = label
        self._ends_at = time.monotonic() + seconds
        self._lock = threading.Lock()
        self._finished = False
        self.expired = threading.Event()
        self._timer = threading.Timer(seconds, self._on_timer)
        self._timer.daemon = True

    def start(self):
        self._timer.start()

    def _terminate(self):
        self.expired.set()
        logger.error(
            f"[Gemini] {self._label} exceeded its {self.seconds}s wall-clock "
            f"budget — terminating its process group"
        )
        try:
            _terminate_process_group(self._process, graceful_timeout=5, pgid=self._pgid)
        except Exception:
            logger.exception(f"[Gemini] terminating {self._label} after its timeout raised")

    def _on_timer(self):
        # Under the lock, `poll()` is the only reaper (`reap()` takes the lock
        # first), so a live answer means the pgid still names this run.
        with self._lock:
            if self._finished or self._process.poll() is not None:
                return
            self._terminate()

    def finish(self):
        """Stop the timer. No signal is sent from it after this returns."""
        self._timer.cancel()
        with self._lock:
            self._finished = True

    def reap(self) -> int:
        """Stop the timer and reap the child within what is left of the budget.

        Returns the exit code. Raises ``TimeoutError`` when the budget ran out
        (on the timer or here); the child's group has then been terminated,
        and its exit is waited for briefly. An exit that is never observed
        keeps the child registered, so it can be stopped again (#3307).
        """
        self.finish()
        if not self.expired.is_set():
            try:
                return self._process.wait(timeout=max(0.0, self._ends_at - time.monotonic()))
            except subprocess.TimeoutExpired:
                self._terminate()
        try:
            self._process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            logger.error(f"[Gemini] {self._label} did not exit after its timeout kill — it stays registered")
        raise TimeoutError(f"exceeded {self.seconds}s timeout")

# Gemini pricing per 1K tokens (as of Dec 2024, from ai.google.dev/pricing)
# Free tier has limits, but we calculate what it *would* cost
# Note: Prices are for standard context (≤200K tokens)
GEMINI_PRICING = {
    "gemini-3-pro": {
        "input": 0.002,     # $2.00 per 1M = $0.002 per 1K
        "output": 0.012,    # $12.00 per 1M = $0.012 per 1K
    },
    "gemini-3-flash": {
        "input": 0.0005,    # $0.50 per 1M = $0.0005 per 1K
        "output": 0.003,    # $3.00 per 1M = $0.003 per 1K
    },
    "gemini-2.5-pro": {
        "input": 0.00125,   # $1.25 per 1M = $0.00125 per 1K
        "output": 0.01,     # $10.00 per 1M = $0.01 per 1K
    },
    "gemini-2.5-flash": {
        "input": 0.0003,    # $0.30 per 1M = $0.0003 per 1K
        "output": 0.0025,   # $2.50 per 1M = $0.0025 per 1K
    },
    # Historical (retired by Google; kept only so cost calc of older
    # executions still resolves — not offered in the /api/model lists, #1137)
    "gemini-2.0-flash": {
        "input": 0.0001,    # $0.10 per 1M = $0.0001 per 1K
        "output": 0.0004,   # $0.40 per 1M = $0.0004 per 1K
    },
    "gemini-2.0-flash-lite": {
        "input": 0.000075,  # $0.075 per 1M = $0.000075 per 1K
        "output": 0.0003,   # $0.30 per 1M = $0.0003 per 1K
    },
    # Default to 2.5 Pro pricing for unknown models
    "default": {
        "input": 0.00125,
        "output": 0.01,
    }
}


def calculate_gemini_cost(input_tokens: int, output_tokens: int, model: Optional[str] = None) -> float:
    """
    Calculate estimated cost for Gemini API usage.

    Note: Free tier doesn't actually charge, but we calculate
    what it would cost for tracking/comparison purposes.
    """
    # Get pricing for model or use default
    model_key = model.lower() if model else "default"
    pricing = GEMINI_PRICING.get(model_key, GEMINI_PRICING["default"])

    input_cost = (input_tokens / 1000) * pricing["input"]
    output_cost = (output_tokens / 1000) * pricing["output"]

    return round(input_cost + output_cost, 6)


class _ResumeMissing(HTTPException):
    """A chat ``--resume <id>`` whose session the CLI cannot find (#2971)."""


class GeminiRuntime(AgentRuntime):
    """Gemini CLI implementation of AgentRuntime interface."""

    # trinity-enterprise#1837: `execute` takes `resume_session_id`, the
    # conversation an isolated turn continues.
    supports_isolated_resume = True

    @classmethod
    def capabilities(cls) -> RuntimeCapabilities:
        # Gemini supports chat continuity (--resume) and MCP, but NOT the
        # Session-tab cached-UUID resume (execute_headless ignores
        # resume_session_id), and cost is derived from tokens. (#1187)
        return RuntimeCapabilities(
            chat_continuity=True,
            session_tab_resume=False,
            mcp_support=True,
            cost_reporting="estimated",
        )

    def is_available(self) -> bool:
        """Check if Gemini CLI is installed."""
        try:
            result = subprocess.run(
                ["gemini", "--version"],
                capture_output=True,
                text=True,
                timeout=5
            )
            return result.returncode == 0
        except subprocess.TimeoutExpired:
            # #5155: the CLI started but `--version` is slow (6-11 s on a loaded
            # host). That is not a missing CLI, so let the turn run.
            logger.warning("gemini --version took longer than 5 s; assuming Gemini CLI is installed")
            return True
        except Exception:
            return False

    def get_default_model(self) -> str:
        """Get default Gemini model."""
        return "gemini-3-flash"

    def get_context_window(self, model: Optional[str] = None) -> int:
        """Fallback context window for Gemini models (#1521).

        Resolves via the shared catalog; falls back to the default Gemini model
        id so a None model still resolves to Gemini's native 1M window. The
        runtime-reported ``modelUsage.contextWindow`` remains the primary.
        """
        return resolve_context_window(model or self.get_default_model())

    def configure_mcp(self, mcp_servers: Dict) -> bool:
        """
        Configure MCP servers via Gemini CLI commands.

        Gemini uses "gemini mcp add <name> <command> [args...]" instead of .mcp.json.
        Uses the shared implementation from trinity_mcp.py for consistency.
        """
        from .trinity_mcp import _configure_gemini_mcp_servers
        return _configure_gemini_mcp_servers(mcp_servers)

    async def execute(
        self,
        prompt: str,
        model: Optional[str] = None,
        continue_session: bool = False,
        stream: bool = False,
        system_prompt: Optional[str] = None,
        execution_id: Optional[str] = None,
        isolated_session: bool = False,
        resume_session_id: Optional[str] = None,
    ) -> Tuple[str, List[ExecutionLogEntry], ExecutionMetadata, List[Dict]]:
        """
        Execute a Gemini chat turn.

        #2971: the chat resumes ONLY its own session (``--resume <id>``), never
        a bare ``--resume`` — that takes the newest session in a store headless
        runs also write to (the #2958 class). The id is captured after a
        successful turn; a model change or ``reset_session()`` starts fresh; a
        resumed session that no longer exists gets one cold retry. The system
        prompt is prepended to the turn input (gemini-cli has no flag for it).

        ``isolated_session`` (trinity-enterprise#1837): a turn outside the
        chat's own session. It resumes ``resume_session_id`` when the platform
        names a conversation (a person's own), else it starts fresh, and it
        never reads or moves the chat's own session id, model, started flag or
        context figure. The id is read only for an isolated turn.

        Returns: (response_text, execution_log, metadata, raw_messages)
            - execution_log: Simplified ExecutionLogEntry objects for activity tracking
            - raw_messages: Full JSON transcript for execution log viewer
        """
        if not self.is_available():
            raise HTTPException(
                status_code=503,
                detail="Gemini CLI is not available in this container"
            )
        # ent#926: no hook scopes a shared person's turn here, so none runs.
        await turn_scope.require_owner_tier("Gemini CLI", execution_id)

        # Minted here so a cold retry keeps the same id (#817 tag, #2433 registry).
        execution_id = execution_id or str(uuid.uuid4())
        if isolated_session:
            return await self._execute_isolated_turn(
                prompt, model, system_prompt, execution_id,
                _valid_session_id(resume_session_id),
            )
        generation = agent_state.chat_session_generation
        resume = (
            _valid_session_id(agent_state.chat_session_id) if continue_session else None
        )
        if resume and agent_state.chat_session_model != model:
            logger.info(
                f"event=chat_session_model_change runtime=gemini "
                f"old={agent_state.chat_session_model} new={model}"
            )
            resume = None
        agent_state.session_started = True

        try:
            result = await self._execute_chat_once(
                prompt, model, system_prompt, execution_id, resume
            )
        except _ResumeMissing:
            # Re-register as pending BEFORE the cancel check (mirrors the
            # Claude path, #2958): a cancel landing in the gap is then
            # recorded and the retry's `register()` kills at spawn.
            registry = get_process_registry()
            registry.register_pending(execution_id, metadata={"type": "chat"})
            if registry.was_terminated(execution_id):
                registry.discard_pending(execution_id)
                raise HTTPException(
                    status_code=500,
                    detail="Gemini execution was cancelled",
                )
            logger.warning(
                f"event=chat_resume_fallback runtime=gemini session={resume} "
                f"reason=session_missing"
            )
            agent_state.chat_session_id = None
            agent_state.chat_session_model = None
            chat_session_marker.clear()
            result = await self._execute_chat_once(
                prompt, model, system_prompt, execution_id, None
            )

        # Capture the session a SUCCESSFUL turn ran in; a reset during the turn
        # drops it.
        sid = _valid_session_id(result[2].session_id)
        if sid and agent_state.chat_session_generation == generation:
            agent_state.chat_session_id = sid
            agent_state.chat_session_model = model
            # trinity-enterprise#1845: tell the sweep this one is in use.
            chat_session_marker.write(sid, model)
        return result

    async def _execute_isolated_turn(
        self,
        prompt: str,
        model: Optional[str],
        system_prompt: Optional[str],
        execution_id: str,
        resume: Optional[str],
    ) -> Tuple[str, List[ExecutionLogEntry], ExecutionMetadata, List[Dict]]:
        """A turn outside the chat's own session (trinity-enterprise#1837):
        ``resume`` or fresh, one cold retry when ``resume`` is gone, and
        nothing of the chat's own session read, captured or cleared."""
        try:
            return await self._execute_chat_once(
                prompt, model, system_prompt, execution_id, resume, own_session=False
            )
        except _ResumeMissing:
            # As on the chat's own path: pending BEFORE the cancel check.
            registry = get_process_registry()
            registry.register_pending(execution_id, metadata={"type": "chat"})
            if registry.was_terminated(execution_id):
                registry.discard_pending(execution_id)
                raise HTTPException(
                    status_code=500,
                    detail="Gemini execution was cancelled",
                )
            logger.warning(
                f"event=chat_resume_fallback runtime=gemini session={resume} "
                f"reason=session_missing isolated=true"
            )
            return await self._execute_chat_once(
                prompt, model, system_prompt, execution_id, None, own_session=False
            )

    async def _execute_chat_once(
        self,
        prompt: str,
        model: Optional[str],
        system_prompt: Optional[str],
        execution_id: str,
        resume: Optional[str],
        own_session: bool = True,
    ) -> Tuple[str, List[ExecutionLogEntry], ExecutionMetadata, List[Dict]]:
        """One Gemini CLI chat subprocess. Raises ``_ResumeMissing`` when
        ``resume`` names a session the CLI cannot find."""
        try:
            # Get GEMINI_API_KEY from environment
            api_key = os.getenv("GEMINI_API_KEY")
            if not api_key:
                raise HTTPException(
                    status_code=500,
                    detail="GEMINI_API_KEY not configured in agent container"
                )

            # Only flags the pinned gemini-cli accepts (#2971).
            cmd = build_chat_argv(model, resume)
            # trinity-enterprise#1003: the same wall-clock cap as the Claude
            # Code chat path (GUARD-003, #313), enforced on a timer below.
            timeout_seconds = int(
                _load_guardrails().get("execution_timeout_sec") or _DEFAULT_EXECUTION_TIMEOUT_SEC
            )
            if model:
                logger.info(f"Using Gemini model: {model}")
            logger.info(
                f"Resuming Gemini chat session {resume}" if resume
                else "Starting new Gemini session"
            )

            # Initialize tracking structures
            execution_log: List[ExecutionLogEntry] = []
            raw_messages: List[Dict] = []  # Capture ALL raw JSON messages for execution log viewer
            metadata = ExecutionMetadata()
            metadata.context_window = self.get_context_window(model)
            tool_start_times: Dict[str, datetime] = {}
            tool_names: Dict[str, str] = {}  # Map tool_id -> tool_name
            response_parts: List[str] = []

            logger.info(f"Starting Gemini CLI: {' '.join(cmd[:5])}...")

            # Issue #817: ensure execution_id is set so we can tag the
            # Gemini subprocess and any descendants. Tag is inherited at
            # every fork/exec/setsid, lets the post-wait sweep identify
            # and kill orphans the same way the Claude path does.
            # trinity-enterprise#986: the agent can rewrite its own settings
            # between turns, and only a turn creates the installation id, so the
            # usage-statistics opt-out is re-asserted here, synchronously, with
            # no await before the spawn.
            gemini_settings.ensure_usage_statistics_disabled()
            _clean_own_dotenv()
            # Use Popen for real-time streaming
            process = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,  # Line buffered
                env=build_execution_env({EXECUTION_TAG_NAME: execution_id}),
                # #4064: lead its own process group, like Claude/Codex. Without
                # it the child shared the agent server's group, and a terminate
                # resolved its pgid to the server's own (the container's PID-1
                # shell group), so a cancel could stop the whole container.
                start_new_session=True,
            )
            # #4064: capture now; after wait() reaps the child the pid is gone.
            process_pgid = _capture_pgid(process)
            # #2433: Gemini never registered with the process registry, so every
            # Gemini turn longer than the watchdog's 60s grace was false-orphaned
            # by the backend (absent from /api/executions/running), and a cancel
            # requested while the turn was still pending had nothing to consume
            # it. Register like the Claude/Codex paths; unregistered in the
            # `finally` around the reader below.
            _registered_id = execution_id
            get_process_registry().register(
                _registered_id, process, metadata={"type": "chat", "runtime": "gemini", "pgid": process_pgid}
            )

            # Write prompt to stdin and close it.
            # #2433 review: `register()` above may have just SIGKILLed the group
            # (a cancel that landed while the execution was still pending), so
            # this write can raise BrokenPipeError — and the `finally:
            # unregister()` below guards only the reader. Without this the
            # registry entry leaks, and a leaked entry is reported to the
            # backend as agent-known (bounded to one RECENTLY_COMPLETED TTL by
            # `list_recently_completed_ids`, but still that long with orphan
            # recovery blocked). Pair the register with the failure path here.
            try:
                process.stdin.write(compose_prompt(system_prompt, prompt))
                process.stdin.close()
            except BaseException:
                # #3408: since #3307 `unregister()` keeps a live child, so a
                # write that fails while the child lives must end it first (no
                # reader yet, stdin still open). The pid, not the group: since
                # #4064 the child leads its own group, but the post-turn cgroup
                # sweep already reaps descendants, so this path stays as #3408
                # shaped it. Off the event loop; `loop` is assigned only below.
                # Best-effort and logged, never raised: the caller must see the
                # handoff error, and the pipes close even if the kill fails.
                def _abort_handoff():
                    try:
                        process.kill()
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        logger.error(f"[Gemini] pid={process.pid} did not exit after SIGKILL ({_registered_id})")
                    except Exception:
                        logger.exception(f"[Gemini] killing {_registered_id} after its failed handoff raised")
                    finally:
                        for pipe in (process.stdin, process.stdout, process.stderr):
                            try:
                                pipe.close()
                            except Exception:  # noqa: BLE001 — a close after a failed write flushes again
                                logger.debug(f"[Gemini] pipe close after failed handoff of {_registered_id} raised", exc_info=True)

                try:
                    teardown = asyncio.get_running_loop().run_in_executor(None, _abort_handoff)
                except Exception:
                    # The executor refused (shut down, or no thread to start): log it,
                    # keep the live child owned, and still re-raise the handoff error.
                    logger.exception(f"[Gemini] could not start the teardown of {_registered_id} after its failed handoff")
                    teardown = None
                if teardown is None:
                    get_process_registry().unregister(_registered_id)
                else:
                    try:
                        await asyncio.shield(teardown)
                    finally:
                        # Release only once the child is dead: now, or, if this
                        # await was cancelled mid-teardown, when the teardown ends.
                        if teardown.done():
                            get_process_registry().unregister(_registered_id)
                        else:
                            teardown.add_done_callback(lambda _: get_process_registry().unregister(_registered_id))
                raise

            # Helper function that reads subprocess output (runs in thread pool)
            deadline = _WallClockDeadline(process, process_pgid, timeout_seconds, f"chat {execution_id}")

            def read_subprocess_output():
                """Blocking function to read subprocess output line by line"""
                deadline.start()
                try:
                    for line in iter(process.stdout.readline, ''):
                        if not line:
                            break
                        # Capture raw JSON for full execution log (same as Claude Code)
                        try:
                            raw_msg = json.loads(line.strip())
                            # #2971: the CLI echoes its whole stdin as the user
                            # message; record the caller's prompt, not the
                            # prepended platform system prompt.
                            if (
                                isinstance(raw_msg, dict)
                                and raw_msg.get("type") == "message"
                                and raw_msg.get("role") == "user"
                            ):
                                raw_msg["content"] = prompt
                            raw_messages.append(raw_msg)
                        except json.JSONDecodeError:
                            pass
                        # Process each line immediately
                        # Gemini CLI uses same stream-json format as Claude Code
                        self._process_stream_line(line, execution_log, metadata, tool_start_times, tool_names, response_parts, model)
                except Exception as e:
                    logger.error(f"Error reading Gemini output: {e}")

                # Wait for process to complete and get stderr
                stderr = process.stderr.read()
                try:
                    # trinity-enterprise#1003: bounded by what is left of the
                    # budget; raises TimeoutError once the group is terminated.
                    return_code = deadline.reap()
                finally:
                    # Issue #817 follow-up: cgroup-walk sweep for Gemini-
                    # spawned descendants that escaped via setsid, FD
                    # detachment, or env stripping. Best-effort — never
                    # fail the response on this path.
                    try:
                        killed = kill_cgroup_orphans(extra_pids=_sweep_allowlist_pids())
                        if killed:
                            logger.info(
                                f"[Gemini] Cgroup sweep killed {killed} orphan(s) "
                                f"after execution {execution_id} exit"
                            )
                    except Exception:
                        logger.exception(
                            f"[Gemini] cgroup sweep raised after {execution_id} — "
                            "continuing"
                        )

                return stderr, return_code

            # Run the blocking subprocess reading in a thread pool
            loop = asyncio.get_event_loop()
            # #3408: the child is spawned and its prompt written before the
            # reader is submitted, so the reader, even one still queued behind
            # the single shared worker, must run to drain and reap it. A
            # cancelled waiter shields the worker and hands it the release
            # (#3307's chat shape in claude_code.py). The wall-clock bound is
            # the reader's own deadline (trinity-enterprise#1003); there is no
            # outer timeout here, and none is added.
            waiter_abandoned = threading.Event()

            def read_owned_subprocess_output():
                try:
                    return read_subprocess_output()
                finally:
                    if waiter_abandoned.is_set():
                        loop.call_soon_threadsafe(
                            lambda: get_process_registry().unregister(_registered_id)
                        )

            worker = loop.run_in_executor(_executor, read_owned_subprocess_output)
            # The waiter can end before this worker. Consume its eventual
            # exception without changing what an active await sees.
            worker.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            try:
                stderr_output, return_code = await asyncio.shield(worker)
            except asyncio.CancelledError:
                waiter_abandoned.set()
                raise
            except TimeoutError:
                # Same status and detail as the Claude Code chat path.
                raise HTTPException(
                    status_code=504,
                    detail=f"Chat execution timed out after {timeout_seconds} seconds",
                )
            finally:
                # #2433: always unregister — a timeout/pipe error above must not
                # leave a dead handle that /api/executions/running keeps reporting.
                # #3307: retained (a no-op) while the child lives; the worker
                # above then releases it once the exit is observed.
                get_process_registry().unregister(_registered_id)

            # Check for errors
            if return_code != 0:
                if (
                    resume
                    and not response_parts
                    and RESUME_MISSING_MARKER in (stderr_output or "")
                ):
                    raise _ResumeMissing(
                        status_code=500,
                        detail=f"Gemini chat session {resume} not found",
                    )
                error_detail = stderr_output[:500] if stderr_output else ""
                if not error_detail:
                    has_key = bool(os.environ.get("GOOGLE_API_KEY"))
                    if not has_key:
                        error_detail = "No GOOGLE_API_KEY configured. Add it via credentials."
                    else:
                        error_detail = f"Process exited with code {return_code}. Check agent container logs."
                logger.error(f"Gemini CLI failed (exit {return_code}): {error_detail}")
                raise HTTPException(
                    status_code=500,
                    detail=f"Gemini execution failed (exit code {return_code}): {error_detail[:300]}"
                )

            # Build final response text
            logger.info(f"[Stream] Building response from {len(response_parts)} parts")
            response_text = "\n".join(response_parts) if response_parts else ""

            # Count unique tools used
            tool_use_count = len([e for e in execution_log if e.type == "tool_use"])
            metadata.tool_count = tool_use_count

            # Handle empty response gracefully
            # Sometimes Gemini returns success with no assistant message (tool result IS the response)
            if not response_text:
                logger.warning(f"[Stream] Empty response - parts were: {response_parts[:3] if response_parts else 'EMPTY'}")
                if tool_use_count > 0:
                    # Tools were used but no final message - use tool result as response
                    tool_results = [e for e in execution_log if e.type == "tool_result"]
                    if tool_results and tool_results[-1].output:
                        # Use the last tool result output as the response
                        response_text = tool_results[-1].output
                        logger.info(f"Using tool result as response ({len(response_text or '')} chars)")
                    else:
                        response_text = "(Task completed)"
                        logger.warning("Gemini returned empty response after tool execution")
                else:
                    # No response and no tools - unusual but not necessarily an error
                    response_text = "(No response from model)"
                    logger.warning("Gemini returned empty response with no tool calls")

            # Update context usage: of the chat's own session, which an
            # isolated turn (trinity-enterprise#1837) never ran in.
            if own_session:
                if metadata.input_tokens > agent_state.session_context_tokens:
                    agent_state.session_context_tokens = metadata.input_tokens
                agent_state.session_context_window = metadata.context_window

            logger.info(f"Gemini response: cost=${metadata.cost_usd}, duration={metadata.duration_ms}ms, tools={metadata.tool_count}, context={metadata.input_tokens}/{metadata.context_window}, raw_messages={len(raw_messages)}")

            return response_text, execution_log, metadata, raw_messages

        except HTTPException:
            raise
        except Exception as e:
            # trinity#4284: an exception we did not raise ourselves. Its text
            # goes to the log, scrubbed; the answer names only the class.
            logger.error(
                "Gemini execution error (%s): %s",
                type(e).__name__, sanitize_text("".join(traceback.format_exception(e))),
            )
            raise HTTPException(status_code=500, detail=f"Execution error: {type(e).__name__}") from e

    def _process_stream_line(
        self,
        line: str,
        execution_log: List[ExecutionLogEntry],
        metadata: ExecutionMetadata,
        tool_start_times: Dict[str, datetime],
        tool_names: Dict[str, str],
        response_parts: List[str],
        current_model: Optional[str] = None
    ) -> None:
        """
        Process a single line of stream-json output from Gemini CLI.

        Gemini CLI uses the same stream-json format as Claude Code, so we can
        reuse the parsing logic with minor adjustments.
        """
        if not line.strip():
            return

        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            logger.warning(f"Failed to parse line as JSON: {line[:100]}")
            return

        msg_type = msg.get("type")

        if msg_type == "init":
            metadata.session_id = msg.get("session_id")

        elif msg_type == "message":
            # Gemini CLI sends response text as {"type":"message","role":"assistant","content":"..."}
            role = msg.get("role")
            content = msg.get("content", "")
            logger.info(f"[Stream] message: role={role}, content_len={len(content) if content else 0}")
            if role == "assistant" and content:
                # Append to response parts (Gemini sends streaming deltas)
                response_parts.append(content)
                logger.info(f"[Stream] Appended assistant content, parts_count={len(response_parts)}")

        elif msg_type == "result":
            # Final result message with stats
            metadata.duration_ms = msg.get("duration_ms")
            metadata.num_turns = msg.get("num_turns")
            result_text = msg.get("result", "")
            if result_text:
                response_parts.clear()
                response_parts.append(result_text)

            # Extract token usage from stats field (Gemini CLI format)
            stats = msg.get("stats", {})
            if stats:
                metadata.input_tokens = stats.get("input_tokens", 0)
                # gemini-cli's output_tokens is the candidates count only. Thinking
                # tokens are billed as output but appear just in total_tokens.
                metadata.output_tokens = max(
                    stats.get("output_tokens", 0),
                    stats.get("total_tokens", 0) - metadata.input_tokens,
                )
                metadata.duration_ms = stats.get("duration_ms", metadata.duration_ms)

            # Fallback to usage field if stats not present
            usage = msg.get("usage", {})
            if not stats and usage:
                metadata.input_tokens = usage.get("input_tokens", 0)
                metadata.output_tokens = usage.get("output_tokens", 0)

            # Gemini might use different field names - adapt if needed
            model_usage = msg.get("modelUsage", {})
            detected_model = None
            for model_name, model_data in model_usage.items():
                detected_model = model_name
                if "contextWindow" in model_data:
                    metadata.context_window = model_data["contextWindow"]
                if "inputTokens" in model_data:
                    metadata.input_tokens = model_data["inputTokens"]
                if "outputTokens" in model_data:
                    metadata.output_tokens = model_data["outputTokens"]
                break

            # Calculate cost from tokens (Gemini CLI doesn't report cost directly)
            # Use reported cost if available, otherwise calculate
            reported_cost = msg.get("total_cost_usd", 0)
            if reported_cost and reported_cost > 0:
                metadata.cost_usd = reported_cost
            else:
                # Calculate estimated cost based on token usage
                # Priority: detected_model > current_model (UI selected) > env default
                model_for_pricing = detected_model or current_model or os.getenv("AGENT_RUNTIME_MODEL", "gemini-3-flash")
                metadata.cost_usd = calculate_gemini_cost(
                    metadata.input_tokens,
                    metadata.output_tokens,
                    model_for_pricing
                )

        elif msg_type == "tool_use":
            # Gemini CLI outputs tool_use at top level: {"type":"tool_use","tool_name":"...","tool_id":"...","parameters":{}}
            tool_id = msg.get("tool_id", str(uuid.uuid4()))
            tool_name = msg.get("tool_name") or msg.get("name", "Unknown")
            tool_input = msg.get("parameters") or msg.get("input", {})
            timestamp = datetime.now()

            tool_start_times[tool_id] = timestamp
            tool_names[tool_id] = tool_name  # Store for later lookup

            execution_log.append(ExecutionLogEntry(
                id=tool_id,
                type="tool_use",
                tool=tool_name,
                input=tool_input,
                timestamp=timestamp.isoformat()
            ))

            # Update session activity
            start_tool_execution(tool_id, tool_name, tool_input)
            logger.debug(f"Tool started: {tool_name} ({tool_id})")

        elif msg_type == "tool_result":
            # Gemini CLI outputs tool_result at top level: {"type":"tool_result","tool_id":"...","status":"success","output":"..."}
            tool_id = msg.get("tool_id", "")
            is_error = msg.get("status") == "error"
            tool_output = msg.get("output", "")
            timestamp = datetime.now()

            # Look up tool name from previous tool_use
            tool_name = tool_names.get(tool_id, "Unknown")

            # Calculate duration
            duration_ms = None
            if tool_id in tool_start_times:
                delta = timestamp - tool_start_times[tool_id]
                duration_ms = int(delta.total_seconds() * 1000)

            execution_log.append(ExecutionLogEntry(
                id=tool_id,  # Use same ID for correlation
                type="tool_result",
                tool=tool_name,
                output=tool_output,
                success=not is_error,
                duration_ms=duration_ms,
                timestamp=timestamp.isoformat()
            ))

            # Update session activity
            complete_tool_execution(tool_id, tool_output, is_error)
            logger.debug(f"Tool completed: {tool_name} ({tool_id}) success={not is_error}")

        elif msg_type in ("assistant", "user"):
            # Handle tool_use and tool_result blocks (Claude Code format - nested in message)
            message = msg.get("message", {})
            message_content = message.get("content", [])

            for content_block in message_content:
                block_type = content_block.get("type")

                if block_type == "tool_use":
                    # Tool is being called
                    tool_id = content_block.get("id", str(uuid.uuid4()))
                    tool_name = content_block.get("name", "Unknown")
                    tool_input = content_block.get("input", {})
                    timestamp = datetime.now()

                    tool_start_times[tool_id] = timestamp

                    execution_log.append(ExecutionLogEntry(
                        id=tool_id,
                        type="tool_use",
                        tool=tool_name,
                        input=tool_input,
                        timestamp=timestamp.isoformat()
                    ))

                    # Update session activity
                    start_tool_execution(tool_id, tool_name, tool_input)
                    logger.debug(f"Tool started: {tool_name} ({tool_id})")

                elif block_type == "tool_result":
                    # Tool result returned
                    tool_id = content_block.get("tool_use_id", "")
                    is_error = content_block.get("is_error", False)
                    timestamp = datetime.now()

                    # Extract output content
                    tool_output = ""
                    result_content = content_block.get("content", [])
                    if isinstance(result_content, list):
                        for item in result_content:
                            if isinstance(item, dict) and item.get("type") == "text":
                                tool_output = item.get("text", "")
                                break
                    elif isinstance(result_content, str):
                        tool_output = result_content

                    # Calculate duration
                    duration_ms = None
                    if tool_id in tool_start_times:
                        delta = timestamp - tool_start_times[tool_id]
                        duration_ms = int(delta.total_seconds() * 1000)

                    # Find tool name from tool_use entry
                    tool_name = "Unknown"
                    for entry in execution_log:
                        if entry.id == tool_id and entry.type == "tool_use":
                            tool_name = entry.tool
                            break

                    execution_log.append(ExecutionLogEntry(
                        id=tool_id,
                        type="tool_result",
                        tool=tool_name,
                        success=not is_error,
                        duration_ms=duration_ms,
                        timestamp=timestamp.isoformat()
                    ))

                    # Update session activity
                    complete_tool_execution(tool_id, not is_error, tool_output)
                    logger.debug(f"Tool completed: {tool_name} ({tool_id}) - success={not is_error}")

                elif block_type == "text":
                    # Gemini's text response
                    text = content_block.get("text", "")
                    if text:
                        response_parts.append(text)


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
    ) -> Tuple[str, List[ExecutionLogEntry], ExecutionMetadata, str]:
        """
        Execute Gemini CLI in headless mode for parallel tasks.

        Unlike execute(), this function:
        - Does NOT use --resume (stateless)
        - Each call is independent
        - Supports tool restrictions and custom system prompts (prepended to
          the turn input — gemini-cli has no system-prompt flag, #2971)
        - max_turns is logged, not enforced (no gemini-cli equivalent); the
          wall-clock timeout bounds the run

        Note: resume_session_id and persist_session are not supported by
        Gemini CLI (accepted for ABC parity, ignored at runtime).
        """
        # Note: resume_session_id and persist_session are ignored — Gemini CLI doesn't support resume
        if not self.is_available():
            raise HTTPException(
                status_code=503,
                detail="Gemini CLI is not available in this container"
            )
        # trinity-enterprise#1396: no switch here holds a headless run to a list
        # of tools, so a run that may use only some is refused, never run wider.
        tool_allowlist.refuse_if_listed(allowed_tools, "Gemini CLI")
        # ent#926: no hook scopes a shared person's turn here, so none runs.
        await turn_scope.require_owner_tier("Gemini CLI", execution_id)

        try:
            # Get GEMINI_API_KEY from environment
            api_key = os.getenv("GEMINI_API_KEY")
            if not api_key:
                raise HTTPException(
                    status_code=500,
                    detail="GEMINI_API_KEY not configured in agent container"
                )

            # Use provided execution_id or generate unique session ID for this task
            session_id = execution_id or str(uuid.uuid4())[:8]

            # Build command - stateless (no --resume). Only flags the pinned
            # gemini-cli accepts (#2971): the system prompt travels in the turn
            # input, and there is no per-run turn cap.
            cmd = build_headless_argv(model, allowed_tools)
            if max_turns is not None:
                logger.info(
                    f"[Headless Task {session_id}] max_turns={max_turns} requested; "
                    f"gemini-cli has no per-run turn cap — relying on the "
                    f"{timeout_seconds}s wall-clock timeout"
                )

            # Initialize tracking structures
            execution_log: List[ExecutionLogEntry] = []
            metadata = ExecutionMetadata()
            metadata.context_window = self.get_context_window(model)
            tool_start_times: Dict[str, datetime] = {}
            tool_names: Dict[str, str] = {}  # Map tool_id -> tool_name
            response_parts: List[str] = []

            logger.info(f"[Headless Task {session_id}] Starting Gemini CLI...")

            # Use Popen for real-time streaming with timeout.
            # Issue #817: TRINITY_EXECUTION_ID env var is inherited by every
            # descendant across fork/exec/setsid/double-fork. The post-wait
            # sweep below uses it to identify orphans the same way the Claude
            # path does.
            gemini_settings.ensure_usage_statistics_disabled()  # ent#986, as on the chat path
            _clean_own_dotenv()
            process = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
                env=build_execution_env({EXECUTION_TAG_NAME: session_id}),
                start_new_session=True,  # #4064: see the chat path above
            )
            process_pgid = _capture_pgid(process)
            # #2433: register under the backend's execution id (`session_id` IS
            # `execution_id` when the backend supplied one) so the watchdog's
            # proof-of-life sees the run and a cancel-while-pending is consumed
            # at spawn. See the chat path above.
            _registered_id = session_id
            get_process_registry().register(
                _registered_id, process, metadata={"type": "task", "runtime": "gemini", "pgid": process_pgid}
            )

            # Write prompt to stdin and close it.
            # #2433 review: `register()` above may have just SIGKILLed the group
            # (a cancel that landed while the execution was still pending), so
            # this write can raise BrokenPipeError — and the `finally:
            # unregister()` below guards only the reader. Without this the
            # registry entry leaks, and a leaked entry is reported to the
            # backend as agent-known (bounded to one RECENTLY_COMPLETED TTL by
            # `list_recently_completed_ids`, but still that long with orphan
            # recovery blocked). Pair the register with the failure path here.
            try:
                process.stdin.write(compose_prompt(system_prompt, prompt))
                process.stdin.close()
            except BaseException:
                # #3408: as on the chat path above: the pid, not the group.
                def _abort_handoff():
                    try:
                        process.kill()
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        logger.error(f"[Headless Task {session_id}] pid={process.pid} did not exit after SIGKILL")
                    except Exception:
                        logger.exception(f"[Headless Task {session_id}] kill after the failed handoff raised")
                    finally:
                        for pipe in (process.stdin, process.stdout, process.stderr):
                            try:
                                pipe.close()
                            except Exception:  # noqa: BLE001 — a close after a failed write flushes again
                                logger.debug(f"[Headless Task {session_id}] pipe close after failed handoff raised", exc_info=True)

                try:
                    teardown = asyncio.get_running_loop().run_in_executor(None, _abort_handoff)
                except Exception:
                    # The executor refused (shut down, or no thread to start): log it,
                    # keep the live child owned, and still re-raise the handoff error.
                    logger.exception(f"[Headless Task {session_id}] could not start the teardown after its failed handoff")
                    teardown = None
                if teardown is None:
                    get_process_registry().unregister(_registered_id)
                else:
                    try:
                        await asyncio.shield(teardown)
                    finally:
                        if teardown.done():
                            get_process_registry().unregister(_registered_id)
                        else:
                            teardown.add_done_callback(lambda _: get_process_registry().unregister(_registered_id))
                raise

            # trinity-enterprise#1003: the budget is enforced on a timer, so a
            # child that stops writing is still cut off. The per-line check
            # below stays as the early exit.
            deadline = _WallClockDeadline(process, process_pgid, timeout_seconds, f"task {session_id}")

            # Helper function that reads subprocess output
            def read_subprocess_output():
                """Blocking function to read subprocess output line by line with timeout"""
                start_time = time.time()
                deadline.start()
                try:
                    for line in iter(process.stdout.readline, ''):
                        if not line:
                            break
                        if time.time() - start_time > timeout_seconds:
                            process.kill()
                            raise TimeoutError(f"Task execution timed out after {timeout_seconds} seconds")
                        self._process_stream_line(line, execution_log, metadata, tool_start_times, tool_names, response_parts, model)
                    stderr = process.stderr.read()
                    try:
                        return_code = deadline.reap()
                    except TimeoutError:
                        raise TimeoutError(f"Task execution timed out after {timeout_seconds} seconds") from None
                except Exception as e:
                    # Stop the timer before the kill below reaps the child.
                    deadline.finish()
                    logger.error(f"[Headless Task {session_id}] Error: {e}")
                    # #3408: end the child and observe its exit before raising
                    # (the inner timeout and any per-line error). The waiter's
                    # `finally: unregister()` keeps a live child (#3307), so a
                    # raise with the child alive left its entry registered with
                    # nothing to release it. The pid, as on the handoff path (the
                    # cgroup sweep reaps descendants). An exit not observed keeps
                    # the entry, truthfully.
                    try:
                        process.kill()
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        logger.error(
                            f"[Headless Task {session_id}] Gemini child did not "
                            "exit after SIGKILL — it stays registered"
                        )
                    except Exception:
                        logger.exception(
                            f"[Headless Task {session_id}] killing the Gemini "
                            "child raised on error path — continuing"
                        )
                    # Issue #817 follow-up: even on error, run the cgroup
                    # sweep so leaked descendants don't survive the failed
                    # task. After the kill above the dead child is off the
                    # allowlist, so its descendants are no longer spared.
                    try:
                        kill_cgroup_orphans(extra_pids=_sweep_allowlist_pids())
                    except Exception:
                        logger.exception(
                            f"[Headless Task {session_id}] cgroup sweep "
                            "raised on error path — continuing"
                        )
                    raise

                # Issue #817 follow-up: cgroup sweep catches descendants
                # that escaped via setsid, FD detachment, or env
                # stripping. Best-effort.
                try:
                    killed = kill_cgroup_orphans(extra_pids=_sweep_allowlist_pids())
                    if killed:
                        logger.info(
                            f"[Headless Task {session_id}] Cgroup sweep "
                            f"killed {killed} orphan(s) after Gemini exit"
                        )
                except Exception:
                    logger.exception(
                        f"[Headless Task {session_id}] cgroup sweep raised "
                        "— continuing"
                    )

                return stderr, return_code

            # Run the blocking subprocess reading in a thread pool
            loop = asyncio.get_event_loop()
            # #3408: the child is spawned and its prompt written before the
            # reader is submitted, so the reader, even one still queued behind
            # the single shared worker, must run to drain and reap it. A
            # cancelled waiter shields the worker and hands it the release
            # (#3307's chat shape in claude_code.py). The wall-clock bound is
            # the reader's own deadline (trinity-enterprise#1003); there is no
            # outer timeout here, and none is added.
            waiter_abandoned = threading.Event()

            def read_owned_subprocess_output():
                try:
                    return read_subprocess_output()
                finally:
                    if waiter_abandoned.is_set():
                        loop.call_soon_threadsafe(
                            lambda: get_process_registry().unregister(_registered_id)
                        )

            worker = loop.run_in_executor(_executor, read_owned_subprocess_output)
            # The waiter can end before this worker. Consume its eventual
            # exception without changing what an active await sees.
            worker.add_done_callback(lambda done: None if done.cancelled() else done.exception())
            try:
                stderr_output, return_code = await asyncio.shield(worker)
            except asyncio.CancelledError:
                waiter_abandoned.set()
                raise
            finally:
                # #2433: always unregister — a timeout/pipe error above must not
                # leave a dead handle that /api/executions/running keeps reporting.
                # #3307: retained (a no-op) while the child lives; the worker
                # above then releases it once the exit is observed.
                get_process_registry().unregister(_registered_id)

            # Check for errors
            if return_code != 0:
                error_detail = stderr_output[:500] if stderr_output else ""
                if not error_detail:
                    has_key = bool(os.environ.get("GOOGLE_API_KEY"))
                    if not has_key:
                        error_detail = "No GOOGLE_API_KEY configured. Add it via credentials."
                    else:
                        error_detail = f"Process exited with code {return_code}. Check agent container logs."
                logger.error(f"[Headless Task {session_id}] Gemini CLI failed (exit {return_code}): {error_detail}")
                raise HTTPException(
                    status_code=500,
                    detail=f"Gemini execution failed (exit code {return_code}): {error_detail[:300]}"
                )

            # Build final response text
            response_text = "\n".join(response_parts) if response_parts else ""

            # Count unique tools used
            tool_use_count = len([e for e in execution_log if e.type == "tool_use"])
            metadata.tool_count = tool_use_count

            # Handle empty response gracefully
            if not response_text:
                if tool_use_count > 0:
                    # Use tool result as response if available
                    tool_results = [e for e in execution_log if e.type == "tool_result"]
                    if tool_results and tool_results[-1].output:
                        response_text = tool_results[-1].output
                        logger.info(f"[Headless Task {session_id}] Using tool result as response")
                    else:
                        response_text = "(Task completed)"
                        logger.warning(f"[Headless Task {session_id}] Gemini returned empty response after tool execution")
                else:
                    response_text = "(No response from model)"
                    logger.warning(f"[Headless Task {session_id}] Gemini returned empty response with no tool calls")

            # Use session_id from metadata if available, otherwise use our generated one
            final_session_id = metadata.session_id or session_id

            logger.info(f"[Headless Task {final_session_id}] Completed: cost=${metadata.cost_usd}, duration={metadata.duration_ms}ms, tools={metadata.tool_count}")

            return response_text, execution_log, metadata, final_session_id

        except HTTPException:
            raise
        except TimeoutError as e:
            # trinity#4284: the timeouts this path owns all read "Task execution
            # timed out after N seconds", so the answer is built from that value,
            # never from the caught exception. "timed out" stays: the backend reads it.
            logger.error("[Headless Task] Timeout: %s", sanitize_text(str(e)))
            raise HTTPException(
                status_code=504,
                detail=f"Task execution timed out after {timeout_seconds} seconds",
            ) from e
        except (BrokenPipeError, ConnectionResetError) as pipe_err:
            # Subprocess stdin pipe closed before write completed — Gemini CLI
            # child process exited early. Parallel surface to headless_executor.
            # 502 not 503 to avoid SUB-003 auto-switch collision (#474).
            logger.info(
                f"[Headless Task] Subprocess pipe closed before write completed: {pipe_err}. "
                f"This typically means the child Gemini process exited early."
            )
            raise HTTPException(
                status_code=502,
                detail="Agent subprocess closed before task could complete",
            )
        except Exception as e:
            # trinity#4284: as in the chat path above.
            logger.error(
                "[Headless Task] Execution error (%s): %s",
                type(e).__name__, sanitize_text("".join(traceback.format_exception(e))),
            )
            raise HTTPException(status_code=500, detail=f"Task execution error: {type(e).__name__}") from e


# Global Gemini runtime instance
_gemini_runtime = None

def get_gemini_runtime() -> GeminiRuntime:
    """Get or create the global Gemini runtime instance."""
    global _gemini_runtime
    if _gemini_runtime is None:
        _gemini_runtime = GeminiRuntime()
    return _gemini_runtime

