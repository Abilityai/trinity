"""One sample at container start of whether OpenCode can run a turn
(abilityai/trinity-enterprise#1387).

An OpenCode turn can hang before its first step and write nothing
(``docs/memory/requirements/runtimes.md`` FR-8), and such a container looked
healthy until a turn failed. After the agent server starts (once the boot grace
of the periodic orphan sweep has passed, 90 s by default), this module runs one
turn through the runtime's own turn path (``_execute_opencode``: the agent's
workspace, its OpenCode state folder, its settings, MCP servers, guardrails and
platform instructions, the pinned binary) and records whether it completed. The
turn may stay silent exactly as long as a real turn on this agent may
(``check_window_seconds``).

The turn's model is a stand-in served on 127.0.0.1 inside the container for the
length of the check, so the check calls no model provider and costs nothing.
The stand-in answers with a random word, behind a key chosen for this check,
and the turn passes only when that word comes back. It is one sample: a pass
does not rule out a stall that comes and goes, and the agent's own provider
(its package, address, key and time to first token) is not reached. FR-8g lists
what else a real turn does that this turn does not.

``/health`` reads the result as ``runtime_start_check`` (OpenCode only):

* ``checking`` while it runs, ``not_run`` when no check ran (the binary is
  missing, which ``runtime_available`` already reports);
* ``ok``: the turn completed with the stand-in's answer;
* ``stalled``: no output within the window, or the turn did not end within the
  check's time;
* ``failed``: the turn did not complete for another reason;
* ``refused``: the turn was refused before OpenCode started (the agent's own
  OpenCode settings or provider declarations, or instructions that could not be
  sealed; every real turn is refused the same way).

The backend's health check marks an agent whose check reads ``stalled``,
``failed`` or ``refused`` unhealthy, with a fixed reason per value. The result
holds until the container starts again.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from fastapi import HTTPException

from ..runtime_names import OPENCODE_RUNTIMES, normalize_runtime
from ..state import agent_state
from .opencode_provider import (
    OPENAI_COMPATIBLE_NPM,
    OpenCodeProviderConfigError,
    provider_env_name,
)

logger = logging.getLogger(__name__)

CHECKING = "checking"
NOT_RUN = "not_run"
OK = "ok"
STALLED = "stalled"
FAILED = "failed"
REFUSED = "refused"
STATES = (CHECKING, NOT_RUN, OK, STALLED, FAILED, REFUSED)

#: The stand-in provider and model the check's turn runs on. Not a provider
#: OpenCode knows, so nothing else resolves to it.
PROVIDER_ID = "trinity_start_check"
MODEL_ID = "reply"

#: Time the check's turn has after its window to finish. The stand-in answers
#: at once, so a turn that has started needs a few seconds at most.
AFTER_FIRST_OUTPUT_SEC = 60

#: The largest request body the stand-in reads.
_MAX_BODY = 8 * 1024 * 1024

_PROMPT = "Start check: reply with the answer you are given."

#: Instructions for the check's turn. Their text does not matter to the
#: stand-in; they make the turn carry instructions and an Execution Context
#: block the way every real turn does (a sealed descriptor, #5156).
_INSTRUCTIONS = "You are answering the platform's start check for this agent."
_TURN_CONTEXT = "This turn is the container-start check. No person sent it."

#: The wait before the check (tests replace it).
_sleep = asyncio.sleep

_state: dict[str, str | None] = {"value": None}
_tasks: list[asyncio.Task[str]] = []


def state() -> str:
    """The latest check's result, or ``not_run``."""
    return _state["value"] or NOT_RUN


class _StandIn(ThreadingHTTPServer):
    """An OpenAI-compatible chat endpoint on 127.0.0.1 that streams one answer."""

    daemon_threads = True

    def __init__(self, key: str, answer: str) -> None:
        super().__init__(("127.0.0.1", 0), _StandInHandler)
        self.key = key
        self.answer = answer

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/v1"


class _StandInHandler(BaseHTTPRequestHandler):
    server: _StandIn

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def do_POST(self) -> None:
        if self.headers.get("Authorization") != f"Bearer {self.server.key}":
            self.send_error(401)
            return
        try:
            length = min(int(self.headers.get("Content-Length") or 0), _MAX_BODY)
        except ValueError:
            length = 0
        self.rfile.read(length)
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        chunks: tuple[dict[str, Any], ...] = (
            {"choices": [{"index": 0, "delta": {"role": "assistant", "content": self.server.answer}}]},
            {
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )
        for chunk in chunks:
            chunk.update(id="start-check", object="chat.completion.chunk", created=0, model=MODEL_ID)
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()


def _stand_in_env(server: _StandIn) -> dict[str, str]:
    return {
        provider_env_name(PROVIDER_ID, "BASE_URL"): server.base_url,
        provider_env_name(PROVIDER_ID, "API_KEY"): server.key,
        provider_env_name(PROVIDER_ID, "NPM"): OPENAI_COMPATIBLE_NPM,
        provider_env_name(PROVIDER_ID, "MODELS"): MODEL_ID,
    }


def _turn_timeout_seconds() -> int:
    """The agent's own turn timeout, as a chat turn reads it."""
    from ._runtime_config import _DEFAULT_EXECUTION_TIMEOUT_SEC, _load_guardrails

    return int(_load_guardrails().get("execution_timeout_sec") or _DEFAULT_EXECUTION_TIMEOUT_SEC)


def check_window_seconds() -> int:
    """How long the check's turn may write nothing before it reads ``stalled``:
    the window a real turn on this agent gets before it is abandoned
    (``OPENCODE_STALL_TIMEOUT_SEC``, 300 s by default, never more than the
    agent's turn timeout)."""
    from .opencode_runtime import _stall_timeout_seconds

    return _stall_timeout_seconds(_turn_timeout_seconds())


async def run_check(runtime: Any = None, *, timeout_seconds: int | None = None) -> str:
    """Run the check's turn and record the result; returns it."""
    from .opencode_runtime import (
        TURN_CONTEXT_MARKER,
        OpenCodeInstructionsError,
        OpenCodeModelShapeError,
        OpenCodeStallError,
        get_opencode_runtime,
    )

    if timeout_seconds is None:
        # The runtime derives the turn's stall window from this time
        # (`_stall_timeout_seconds`), and it comes out at `check_window_seconds()`.
        timeout_seconds = min(_turn_timeout_seconds(), check_window_seconds() + AFTER_FIRST_OUTPUT_SEC)
    _state["value"] = CHECKING
    started = time.monotonic()
    answer = secrets.token_hex(8)
    server: _StandIn | None = None
    result = FAILED
    try:
        server = _StandIn(secrets.token_hex(16), answer)
        threading.Thread(target=server.serve_forever, name="opencode-start-check", daemon=True).start()
        runtime = runtime or get_opencode_runtime()
        response, *_rest = await runtime._execute_opencode(
            prompt=_PROMPT,
            model=f"{PROVIDER_ID}/{MODEL_ID}",
            system_prompt=f"{_INSTRUCTIONS}\n\n{TURN_CONTEXT_MARKER}\n{_TURN_CONTEXT}",
            session_id=None,
            timeout_seconds=timeout_seconds,
            execution_id=f"start-check-{uuid.uuid4().hex[:12]}",
            concurrent_reader=True,
            extra_env=_stand_in_env(server),
        )
        # The word is random and only the stand-in has it, so getting it back
        # is the proof the turn reached the stand-in and its answer came through.
        result = OK if (response or "").strip() == answer else FAILED
    except OpenCodeStallError:
        result = STALLED
    except HTTPException as exc:
        result = STALLED if exc.status_code == 504 else FAILED
    except (OpenCodeProviderConfigError, OpenCodeModelShapeError, OpenCodeInstructionsError):
        result = REFUSED
    except Exception:
        logger.exception("[OpenCode] start check: the turn ended with an error")
        result = FAILED
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
    _state["value"] = result
    elapsed = time.monotonic() - started
    if result == OK:
        logger.info("[OpenCode] start check: a turn completed in %.1fs", elapsed)
    else:
        logger.error(
            "[OpenCode] start check: %s after %.1fs; this agent is reported unhealthy "
            "until it is started again (see the lines above for OpenCode's own output)",
            result, elapsed,
        )
    return result


async def _check_after_boot_grace() -> str:
    """A turn's cleanup ends every process in the container that no turn or
    platform rule keeps (``utils/orphan_sweep``), and ``startup.sh`` is still
    running boot steps when the server comes up. The check's turn starts once
    the grace the periodic orphan sweep gives those steps has passed."""
    from .orphan_sweeper import _startup_delay_seconds

    await _sleep(_startup_delay_seconds())
    return await run_check()


def schedule_start_check(app: Any) -> None:
    """Run the check after the server starts, on OpenCode agents only. The
    server answers ``/health`` (``checking``) until it has a result."""
    if normalize_runtime(agent_state.agent_runtime) not in OPENCODE_RUNTIMES:
        return

    async def _start_check() -> None:
        if not agent_state.runtime_available:
            return
        _state["value"] = CHECKING
        _tasks.append(asyncio.get_running_loop().create_task(_check_after_boot_grace()))

    app.on_event("startup")(_start_check)
