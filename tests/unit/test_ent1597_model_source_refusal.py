"""abilityai/trinity-enterprise#1597 checkpoint 4: a managed model source's refusal is typed.

Measured on Claude Code 2.1.322 (orchestrator, 2026-12-17): only the source's
message is printed, never its JSON body. The source ends every refusal message
with one space and its code in square brackets, so the printed shapes are:

    API Error: Request rejected (429) · <message> [code]
    Failed to authenticate. API Error: 403 <message> [code]
    API Error: 400 <message> [code]
    API Error: 503 <message> [code] This is a server-side issue…

On a container whose baseline marks the managed source, a printed error whose
bracket names a code from the set the platform wrote into the baseline
(``TRINITY_MODEL_SOURCE_CODES``, never a list in this repository) is answered
400 ``model_source_refused`` in BOTH executors, before the rate-limit, auth,
diagnose and zero-token handling (amendments E1, E2). A 401 is retried by
Claude Code for about three minutes, so the run stops on the first
``api_retry`` event of class ``authentication_failed``. With no marker every
case below keeps today's answer.

The codes here are invented for the test; the real set is the provider's.
"""
from __future__ import annotations

import json
import os
import sys
import time
import uuid

import pytest
from fastapi import HTTPException

from agent_server.models import ExecutionMetadata
from agent_server.services import claude_code, error_classifier, execution_env, jsonl_recovery
from agent_server.services import headless_executor as he
from agent_server.services.stream_parser import process_stream_line
from agent_server.state import agent_state

pytestmark = pytest.mark.unit

_CODES = "cap_reached,level_missing,length_required,meter_down,caller_busy"
_MANAGED = {
    "AGENT_RUNTIME": "claude-code",
    "TRINITY_MODEL_SOURCE": "managed",
    "TRINITY_MODEL_SOURCE_CODES": _CODES,
    "ANTHROPIC_AUTH_TOKEN": "source-token",
}

T429 = "API Error: Request rejected (429) · Today's allowance is used. [cap_reached]"
T403 = "Failed to authenticate. API Error: 403 This level is not on the plan. [level_missing]"
T400 = "API Error: 400 A length limit is required. [length_required]"
T503 = ("API Error: 503 The meter is down. [meter_down] This is a server-side issue, "
        "usually temporary — try again in a moment.")


@pytest.fixture
def managed(monkeypatch):
    for k, v in _MANAGED.items():
        monkeypatch.setitem(execution_env.INITIAL_ENV, k, v)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "source-token")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)


@pytest.fixture
def unmanaged(monkeypatch):
    for k in ("TRINITY_MODEL_SOURCE", "TRINITY_MODEL_SOURCE_CODES"):
        monkeypatch.delitem(execution_env.INITIAL_ENV, k, raising=False)
    monkeypatch.setitem(execution_env.INITIAL_ENV, "AGENT_RUNTIME", "claude-code")


def _assistant_error(kind: str, text: str) -> dict:
    return {"type": "assistant", "error": kind,
            "message": {"content": [{"type": "text", "text": text}],
                        "usage": {"input_tokens": 0, "output_tokens": 0}}}


def _result_error(text: str) -> dict:
    return {"type": "result", "subtype": "success", "is_error": True, "result": text,
            "num_turns": 1, "total_cost_usd": 0, "duration_ms": 5}


def _parsed(events) -> ExecutionMetadata:
    metadata = ExecutionMetadata()
    for event in events:
        process_stream_line(json.dumps(event), [], metadata, {}, [])
    return metadata


# --------------------------------------------------------------------------- #
# The recogniser
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("text,status,code,message", [
    (T429, 429, "cap_reached", "Today's allowance is used."),
    (T403, 403, "level_missing", "This level is not on the plan."),
    (T400, 400, "length_required", "A length limit is required."),
    (T503, 503, "meter_down", "The meter is down."),
])
def test_each_printed_shape_is_recognised(managed, text, status, code, message):
    refusal = error_classifier.model_source_refusal(None, text)
    assert refusal == {"source_status": status, "source_code": code, "message": message}


@pytest.mark.parametrize("text", [
    "API Error: 429 Request rejected · something [not_a_listed_code]",  # not in the set
    "API Error: 400 A plain refusal",                                   # 4xx, no bracket
    "the agent wrote [cap_reached] in its answer",                      # not a printed error
    "API Error: 403 refused [cap_reached]x",                            # not a trailing bracket
])
def test_other_text_is_not_a_refusal(managed, text):
    assert error_classifier.model_source_refusal(None, text) is None


def test_without_the_marker_nothing_is_a_refusal(unmanaged):
    for text in (T429, T403, T400, T503):
        assert error_classifier.model_source_refusal(None, text) is None


def test_env_file_codes_do_not_count(unmanaged, monkeypatch):
    """The set comes from the baseline the platform wrote, never the process env."""
    monkeypatch.setenv("TRINITY_MODEL_SOURCE", "managed")
    monkeypatch.setenv("TRINITY_MODEL_SOURCE_CODES", _CODES)
    assert error_classifier.model_source_refusal(None, T403) is None


def test_the_detail_is_typed_and_shows_no_bracket(managed):
    detail = error_classifier.model_source_refusal_detail(
        error_classifier.model_source_refusal(None, T403))
    assert detail["error_code"] == "model_source_refused"
    assert detail["source_code"] == "level_missing" and detail["source_status"] == 403
    assert "[" not in detail["message"]
    assert "authenticat" not in detail["message"].lower()


# --------------------------------------------------------------------------- #
# Headless executor: result path (E2 ordering)
# --------------------------------------------------------------------------- #

def _ctx(metadata, *, return_code=1, stderr=""):
    ctx = he.HeadlessRunContext(
        cmd=["claude", "--print"], task_session_id="task-1597",
        task_start_iso="2026-12-17T08:00:00Z", effective_timeout=900,
        images=None, prompt="hi",
    )
    ctx.return_code = return_code
    ctx.metadata = metadata
    ctx.verbose_output_lines = [stderr] if stderr else []
    return ctx


def _finalize(ctx):
    with pytest.raises(HTTPException) as exc:
        he._finalize_headless_result(ctx)
    return exc.value


_SHAPES = {
    # the stream parser's rate-limit branch (429 before anything else today)
    "rate_limit": lambda: _ctx(_parsed([_assistant_error("rate_limit", T429), _result_error(T429)])),
    # the stream parser's authentication_failed branch (503 today)
    "auth_stream": lambda: _ctx(_parsed([_assistant_error("authentication_failed", T403),
                                         _result_error(T403)])),
    # stderr only, exit 1, zero tokens: fallback auth / zero-token heuristic (503 today)
    "stderr_exit": lambda: _ctx(ExecutionMetadata(), stderr=T403),
    # the stderr real-time abort fired on the same line (503 today)
    "stderr_abort": lambda: _abort_ctx(T403),
    # a 503 after Claude Code's own retries: zero-token heuristic (503 today)
    "server_503": lambda: _ctx(_parsed([_result_error(T503)])),
}


def _abort_ctx(line):
    ctx = _ctx(ExecutionMetadata(), stderr=line)
    ctx.auth_abort_reason.append(line)
    ctx.auth_abort_event.set()
    return ctx


@pytest.mark.parametrize("shape", sorted(_SHAPES))
def test_headless_answers_a_typed_400_before_every_other_branch(managed, shape):
    exc = _finalize(_SHAPES[shape]())
    assert exc.status_code == 400
    assert exc.detail["error_code"] == "model_source_refused"


@pytest.mark.parametrize("shape,status", [
    ("rate_limit", 429), ("auth_stream", 503), ("stderr_exit", 503),
    ("stderr_abort", 503), ("server_503", 503)])
def test_headless_without_the_marker_is_todays_answer(unmanaged, shape, status):
    assert _finalize(_SHAPES[shape]()).status_code == status


def test_an_empty_exit_on_the_source_is_not_called_unauthenticated(managed):
    """E1: no API key and no OAuth token is normal on the source."""
    exc = _finalize(_ctx(ExecutionMetadata(), stderr=""))
    assert "No authentication configured" not in str(exc.detail)
    assert "model service ended the call without an answer" in str(exc.detail)
    assert not error_classifier._is_auth_failure_message(str(exc.detail))


def test_an_empty_exit_without_the_marker_is_todays_diagnosis(unmanaged, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    exc = _finalize(_ctx(ExecutionMetadata(), stderr=""))
    assert "No authentication configured" in str(exc.detail)


# --------------------------------------------------------------------------- #
# A stub `claude` for the readers of both executors
# --------------------------------------------------------------------------- #

_SHIM = r"""#!__PYTHON__
import json, os, sys, time
sys.stdin.read()
for line in json.loads(os.environ.get("SHIM_STREAM", "[]")):
    sys.stdout.write(json.dumps(line) + "\n"); sys.stdout.flush()
err = os.environ.get("SHIM_STDERR")
if err:
    sys.stderr.write(err + "\n"); sys.stderr.flush()
time.sleep(float(os.environ.get("SHIM_SLEEP", "0")))
sys.exit(int(os.environ.get("SHIM_EXIT", "0")))
"""

_RETRY_401 = {"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 10,
              "retry_delay_ms": 600, "error_status": 401, "error": "authentication_failed"}
_RETRY_429 = dict(_RETRY_401, error_status=429, error="rate_limit")


@pytest.fixture
def shim(tmp_path, monkeypatch, no_orphan_sweep):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    exe = bin_dir / "claude"
    exe.write_text(_SHIM.replace("__PYTHON__", sys.executable))
    exe.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    projects = tmp_path / "projects"
    projects.mkdir()
    old_path = execution_env.INITIAL_ENV.get("PATH", os.environ.get("PATH", ""))
    monkeypatch.setitem(execution_env.INITIAL_ENV, "PATH", str(bin_dir) + os.pathsep + old_path)
    monkeypatch.setitem(execution_env.INITIAL_ENV, "HOME", str(home))
    for key in ("SHIM_STREAM", "SHIM_STDERR", "SHIM_SLEEP", "SHIM_EXIT"):
        monkeypatch.delitem(execution_env.INITIAL_ENV, key, raising=False)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("TRINITY_CHAT_SESSION_FILE", str(tmp_path / "marker.json"))
    monkeypatch.setattr(jsonl_recovery, "_JSONL_PROJECTS_DIR", str(projects))
    monkeypatch.setattr(agent_state, "claude_code_available", True)
    monkeypatch.setattr(agent_state, "current_model", None)
    monkeypatch.setattr(agent_state, "session_started", False)
    monkeypatch.setattr(agent_state, "chat_session_id", None)
    monkeypatch.setattr(agent_state, "chat_session_model", None)
    monkeypatch.setattr(agent_state, "conversation_history", [])
    monkeypatch.setattr(agent_state, "session_activity", agent_state._create_empty_activity())
    monkeypatch.setattr(agent_state, "tool_outputs", {})
    return exe


def _script(monkeypatch, *, stream=(), stderr="", sleep=0, exit_code=0):
    monkeypatch.setitem(execution_env.INITIAL_ENV, "SHIM_STREAM", json.dumps(list(stream)))
    monkeypatch.setitem(execution_env.INITIAL_ENV, "SHIM_STDERR", stderr)
    monkeypatch.setitem(execution_env.INITIAL_ENV, "SHIM_SLEEP", str(sleep))
    monkeypatch.setitem(execution_env.INITIAL_ENV, "SHIM_EXIT", str(exit_code))


async def _chat():
    return await claude_code.execute_claude_code(
        "hello", model="level-x", execution_id=f"exec-{uuid.uuid4().hex[:12]}")


_INIT = {"type": "system", "subtype": "init", "session_id": "15970000-0000-4000-8000-000000000001",
         "permissionMode": "bypassPermissions"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream,stderr,exit_code", [
    ([_INIT, _assistant_error("rate_limit", T429), _result_error(T429)], "", 1),
    ([_INIT, _assistant_error("authentication_failed", T403), _result_error(T403)], "", 1),
    ([_INIT], T403, 1),
    ([_INIT, _result_error(T503)], "", 1),
])
async def test_chat_answers_a_typed_400(managed, shim, monkeypatch, stream, stderr, exit_code):
    _script(monkeypatch, stream=stream, stderr=stderr, exit_code=exit_code)
    with pytest.raises(HTTPException) as exc:
        await _chat()
    assert exc.value.status_code == 400
    assert exc.value.detail["error_code"] == "model_source_refused"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream,stderr,status", [
    ([_INIT, _assistant_error("rate_limit", T429), _result_error(T429)], "", 429),
    ([_INIT, _assistant_error("authentication_failed", T403), _result_error(T403)], "", 503),
])
async def test_chat_without_the_marker_is_todays_answer(unmanaged, shim, monkeypatch,
                                                        stream, stderr, status):
    _script(monkeypatch, stream=stream, stderr=stderr, exit_code=1)
    with pytest.raises(HTTPException) as exc:
        await _chat()
    assert exc.value.status_code == status


@pytest.mark.asyncio
async def test_chat_stops_on_the_first_401_retry(managed, shim, monkeypatch):
    _script(monkeypatch, stream=[_INIT, _RETRY_401], sleep=30, exit_code=1)
    started = time.monotonic()
    with pytest.raises(HTTPException) as exc:
        await _chat()
    assert time.monotonic() - started < 15
    assert exc.value.status_code == 400
    assert exc.value.detail["error_code"] == "model_source_refused"
    assert exc.value.detail["source_status"] == 401


def _headless_run(shim_exe):
    ctx = he.HeadlessRunContext(
        cmd=[str(shim_exe)], task_session_id=f"task-{uuid.uuid4().hex[:8]}",
        task_start_iso="2026-12-17T08:00:00Z", effective_timeout=25,
        images=None, prompt="hi",
    )
    started = time.monotonic()
    he._run_headless_subprocess(ctx)
    return ctx, time.monotonic() - started


def test_headless_stops_on_the_first_401_retry(managed, shim, monkeypatch):
    _script(monkeypatch, stream=[_INIT, _RETRY_401], sleep=30, exit_code=1)
    ctx, elapsed = _headless_run(shim)
    assert elapsed < 15
    exc = _finalize(ctx)
    assert exc.status_code == 400
    assert exc.detail["error_code"] == "model_source_refused"
    assert exc.detail["source_status"] == 401


# A source sentence can carry a word the real-time stderr abort matches.
T403_ABORT_WORD = ("Failed to authenticate. API Error: 403 This agent is unauthorized "
                   "for that level. [level_missing]")


def test_headless_stderr_abort_does_not_fire_on_a_refusal_line(managed, shim, monkeypatch):
    assert error_classifier._is_auth_failure_message(T403_ABORT_WORD)
    _script(monkeypatch, stream=[_INIT], stderr=T403_ABORT_WORD, exit_code=1)
    ctx, _ = _headless_run(shim)
    assert not ctx.auth_abort_event.is_set()
    assert _finalize(ctx).status_code == 400


def test_headless_other_retries_and_unmanaged_401_do_not_stop(unmanaged, shim, monkeypatch):
    """Without the marker a 401 retry is today's (Claude Code keeps retrying);
    a 429 retry never stops the run here."""
    _script(monkeypatch, stream=[_INIT, _RETRY_401, _RETRY_429], sleep=1, exit_code=0)
    ctx, elapsed = _headless_run(shim)
    assert elapsed >= 0.9
    assert ctx.return_code == 0


# --------------------------------------------------------------------------- #
# Addendum 08:20Z (b): unreachable — a connection error or a 5xx with no bracket
# --------------------------------------------------------------------------- #
# Claude Code's own ten retries run first (no early stop); the run that ENDS on
# one of these is typed `unreachable`, never auth, never a subscription walk.

U503 = ("API Error: 503 Service Unavailable This is a server-side issue, usually "
        "temporary — try again in a moment.")
U502 = "API Error: 502 Bad Gateway"
UCONN = "API Error: Connection error."
UREFUSED = "API Error: Unable to connect to API (ECONNREFUSED)"


@pytest.mark.parametrize("text,status", [(U503, 503), (U502, 502), (UCONN, None), (UREFUSED, None)])
def test_unreachable_is_typed(managed, text, status):
    refusal = error_classifier.model_source_refusal(None, text)
    assert refusal is not None
    assert refusal["source_code"] == "unreachable"
    assert refusal["source_status"] == status
    assert not error_classifier._is_auth_failure_message(refusal["message"])
    assert "[" not in refusal["message"]


def test_a_bracket_outranks_unreachable(managed):
    """A 503 that carries a listed code is that code, not unreachable."""
    assert error_classifier.model_source_refusal(None, T503)["source_code"] == "meter_down"
    both = error_classifier.model_source_refusal(None, UCONN + "\n" + T503)
    assert both["source_code"] == "meter_down"


@pytest.mark.parametrize("text", [U503, U502, UCONN, UREFUSED])
def test_unreachable_without_the_marker_is_not_typed(unmanaged, text):
    assert error_classifier.model_source_refusal(None, text) is None


def test_a_401_retry_is_still_the_only_retry_that_stops(managed):
    """(b) leaves Claude Code's own retries to run: a 503 or connection retry
    event stops nothing."""
    for event in (dict(_RETRY_401, error_status=503, error="server_error"),
                  dict(_RETRY_401, error_status=None, error="unknown")):
        assert error_classifier.model_source_retry_refusal(event) is None


_UNREACHABLE_SHAPES = {
    # a 503 after Claude Code's retries, through the stream (zero-token 503 today)
    "stream_503": lambda: _ctx(_parsed([_result_error(U503)])),
    # a refused connection printed on stderr, exit 1
    "stderr_conn": lambda: _ctx(ExecutionMetadata(), stderr=UCONN),
}


@pytest.mark.parametrize("shape", sorted(_UNREACHABLE_SHAPES))
def test_headless_types_unreachable(managed, shape):
    exc = _finalize(_UNREACHABLE_SHAPES[shape]())
    assert exc.status_code == 400
    assert exc.detail["error_code"] == "model_source_refused"
    assert exc.detail["source_code"] == "unreachable"


@pytest.mark.parametrize("shape", sorted(_UNREACHABLE_SHAPES))
def test_headless_unreachable_without_the_marker_is_todays_answer(unmanaged, shape):
    assert _finalize(_UNREACHABLE_SHAPES[shape]()).status_code != 400


@pytest.mark.asyncio
@pytest.mark.parametrize("stream,stderr", [
    ([_INIT, _result_error(U503)], ""),
    ([_INIT], UCONN),
])
async def test_chat_types_unreachable(managed, shim, monkeypatch, stream, stderr):
    _script(monkeypatch, stream=stream, stderr=stderr, exit_code=1)
    with pytest.raises(HTTPException) as exc:
        await _chat()
    assert exc.value.status_code == 400
    assert exc.value.detail["source_code"] == "unreachable"


# --------------------------------------------------------------------------- #
# ent#1597: "unreachable" depends only on the source marker, never on the code
# list being non-empty. A managed container whose baseline carries no list (or an
# empty one) still reads an uncoded 5xx or a refused connection as unreachable,
# never as an auth failure (503, the breaker) or a billing one (429).

@pytest.fixture(params=["absent", "empty"])
def managed_without_codes(request, managed, monkeypatch):
    if request.param == "absent":
        monkeypatch.delitem(execution_env.INITIAL_ENV, "TRINITY_MODEL_SOURCE_CODES")
    else:
        monkeypatch.setitem(execution_env.INITIAL_ENV, "TRINITY_MODEL_SOURCE_CODES", "")
    assert execution_env.model_source_managed()
    assert error_classifier.model_source_codes() == frozenset()


@pytest.mark.parametrize("text,status", [(U503, 503), (U502, 502), (UCONN, None)])
def test_unreachable_is_typed_with_no_code_list(managed_without_codes, text, status):
    refusal = error_classifier.model_source_refusal(None, text)
    assert refusal is not None
    assert refusal["source_code"] == "unreachable"
    assert refusal["source_status"] == status
    assert not error_classifier._is_auth_failure_message(refusal["message"])


@pytest.mark.parametrize("shape", sorted(_UNREACHABLE_SHAPES))
def test_headless_types_unreachable_with_no_code_list(managed_without_codes, shape):
    exc = _finalize(_UNREACHABLE_SHAPES[shape]())
    assert exc.status_code not in (429, 503)        # not billing, not auth
    assert exc.status_code == 400
    assert exc.detail["error_code"] == "model_source_refused"
    assert exc.detail["source_code"] == "unreachable"


def test_a_bracket_is_not_a_code_with_no_code_list(managed_without_codes):
    """An empty list names no code: a bracketed 503 is still only unreachable."""
    assert error_classifier.model_source_refusal(None, T503)["source_code"] == "unreachable"
