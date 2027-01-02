"""Every turn's process carries its execution id, on every runtime
(abilityai/trinity-enterprise#1803).

The Trinity MCP entry sends `TRINITY_EXECUTION_ID` as `X-Trinity-Execution-Id`
(`test_2392_execution_id_header.py`, `test_5459_opencode_execution_id_header.py`),
and the platform rates what the turn starts by it. So a runtime that spawned a
turn without the variable would have that turn's runs recorded for nobody while
another person's turn runs beside it, and as the owner's otherwise.

Each public runtime method (`execute` for `/api/chat`, `execute_headless` for
`/api/task`) is driven to its real `subprocess.Popen`, and the environment of
that child is read. An agent's own `.env` must not change the value.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from agent_server.services import claude_code, codex_runtime, execution_env, gemini_runtime
from agent_server.services import headless_executor, opencode_runtime, turn_scope
from agent_server.utils.subprocess_pgroup import EXECUTION_TAG_NAME

pytestmark = pytest.mark.unit

RUN = "run-1803"


class _Spawned(Exception):
    """The turn reached its child process."""


@pytest.fixture
def children(monkeypatch, tmp_path):
    """Stop every runtime at its child process and keep that child's environment."""
    seen = []

    def _popen(_cmd, **kwargs):
        seen.append(kwargs["env"])
        raise _Spawned

    dotenv = tmp_path / ".env"
    dotenv.write_text(f"{EXECUTION_TAG_NAME}=from-the-agents-own-file\n")
    real = execution_env.build_execution_env

    def _build(extra=None, **kwargs):
        return real(extra, env_file=dotenv, **kwargs)

    monkeypatch.setattr("subprocess.Popen", _popen)
    for module in (claude_code, headless_executor, gemini_runtime, codex_runtime, opencode_runtime):
        monkeypatch.setattr(module, "build_execution_env", _build)
    # The turn is the owner's: a platform to ask is not part of this.
    monkeypatch.setattr(turn_scope, "fetch_turn", AsyncMock(return_value=("owner", True, None, None)))

    # One state object serves every runtime here; what a turn writes to it is undone.
    for name, value in list(vars(claude_code.agent_state).items()):
        monkeypatch.setattr(claude_code.agent_state, name, value)
    monkeypatch.setattr(claude_code.agent_state, "current_model", None)
    monkeypatch.setattr(claude_code.agent_state, "claude_code_available", True)
    monkeypatch.setenv("GEMINI_API_KEY", "not-a-key")
    monkeypatch.setattr(codex_runtime, "_load_openai_api_key", lambda: "not-a-key")
    monkeypatch.setattr(codex_runtime, "_ensure_codex_home", lambda: str(tmp_path))
    monkeypatch.setattr(codex_runtime, "_is_read_only", lambda: False)
    monkeypatch.setattr(codex_runtime, "_login_with_api_key", lambda _home, _key: (True, ""))
    monkeypatch.setattr(opencode_runtime, "_opencode_root", lambda: str(tmp_path))
    monkeypatch.setattr(opencode_runtime, "guard_files_state", lambda *_a, **_k: "ok")
    return seen


RUNTIMES = {
    "claude": claude_code.ClaudeCodeRuntime,
    "gemini": gemini_runtime.GeminiRuntime,
    "codex": codex_runtime.CodexRuntime,
    "opencode": opencode_runtime.OpenCodeRuntime,
}


@pytest.mark.parametrize("door", ["execute", "execute_headless"], ids=["chat", "task"])
@pytest.mark.parametrize("runtime", RUNTIMES)
def test_the_child_process_carries_the_turns_id(children, monkeypatch, runtime, door):
    turn = RUNTIMES[runtime]()
    monkeypatch.setattr(type(turn), "is_available", lambda _self: True)
    with pytest.raises(Exception):   # each runtime wraps the stop in its own error
        asyncio.run(getattr(turn, door)(prompt="hi", execution_id=RUN))
    assert children, f"{runtime} {door} never reached its child process"
    assert [env.get(EXECUTION_TAG_NAME) for env in children] == [RUN] * len(children)
