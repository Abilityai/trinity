"""abilityai/trinity-enterprise#1916: every Claude turn starts with file mentions
off, unless the platform says this turn may use them.

Runs the runtime's own entry points against a stand-in `claude` that records its
argv, with the platform's answer served over real HTTP.
"""
from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path

import pytest

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_2958_chat_session_isolation import shim  # noqa: E402,F401
from test_ent926_runtime_turn_scope import _Platform, platform  # noqa: E402,F401

from agent_server.services import turn_scope  # noqa: E402
from agent_server.services.claude_code import ClaudeCodeRuntime  # noqa: E402

pytestmark = pytest.mark.unit

SHELL_OFF = {"disableSkillShellExecution": True}
OFF = {**SHELL_OFF, "env": {"CLAUDE_CODE_DISABLE_FILE_MENTIONS": "1"}}


def _settings(argv):
    assert argv.count("--settings") == 1
    return json.loads(argv[argv.index("--settings") + 1])


def _chat(execution_id="exec-1", **kw):
    asyncio.run(ClaudeCodeRuntime().execute("hi", model="claude-sonnet-4-6", execution_id=execution_id, **kw))


def _isolated(execution_id="exec-1"):
    _chat(execution_id, isolated_session=True)


def _task(execution_id="exec-1"):
    asyncio.run(ClaudeCodeRuntime().execute_headless(
        "hi", model="claude-sonnet-4-6", execution_id=execution_id, timeout_seconds=60))


DOORS = pytest.mark.parametrize("spawn", [_chat, _isolated, _task])


@pytest.fixture
def answer(platform, monkeypatch):  # noqa: F811
    monkeypatch.setattr(turn_scope, "_agent_name", lambda: "agent-a")

    def set_reply(status, body):
        platform.reply = (status, body)
    yield set_reply
    platform.reply = (200, {"tier": "owner"})


@DOORS
def test_a_turn_the_platform_allows_keeps_its_mentions(shim, answer, spawn):  # noqa: F811
    answer(200, {"tier": "owner", "shell": True, "mentions": True})
    spawn()
    assert _settings(shim.runs()[-1]) == SHELL_OFF


@DOORS
@pytest.mark.parametrize("status, body", [
    pytest.param(200, {"tier": "share", "kind": "person", "shell": False, "mentions": False}, id="shared"),
    pytest.param(200, {"tier": "share", "kind": "visitor", "shell": True, "mentions": False}, id="visitor"),
    pytest.param(200, {"tier": "owner", "shell": True, "mentions": False}, id="owner-tier-not-their-words"),
    pytest.param(200, {"tier": "owner", "shell": True}, id="older-platform"),
    pytest.param(200, {"tier": "owner", "shell": True, "mentions": "yes"}, id="not-a-strict-true"),
    pytest.param(200, {"tier": "odd", "mentions": True}, id="unknown-tier"),
    pytest.param(200, b"not json", id="not-json"),
    pytest.param(404, {}, id="unknown-run"),
    pytest.param(500, {"tier": "owner", "mentions": True}, id="platform-error"),
])
def test_any_other_answer_turns_them_off_and_the_turn_still_runs(shim, answer, spawn, status, body):  # noqa: F811
    answer(status, body)
    spawn()
    assert _settings(shim.runs()[-1]) == OFF


@DOORS
def test_a_platform_that_does_not_answer_turns_them_off(shim, monkeypatch, spawn):  # noqa: F811
    monkeypatch.setattr(turn_scope, "_agent_name", lambda: "agent-a")
    monkeypatch.setenv("TRINITY_MCP_API_KEY", "agent-key")
    monkeypatch.setenv("TRINITY_BACKEND_URL", "http://127.0.0.1:9")
    spawn()
    assert _settings(shim.runs()[-1]) == OFF


def test_a_slow_platform_is_waited_for_once_and_then_turns_them_off(shim, monkeypatch):  # noqa: F811
    async def slow(agent, run):
        await asyncio.sleep(5)
        return "owner", {"mentions": True}
    monkeypatch.setattr(turn_scope, "_ask", slow)
    monkeypatch.setattr(turn_scope, "HTTP_TIMEOUT_SECONDS", 0.05)
    _task()
    assert _settings(shim.runs()[-1]) == OFF


@DOORS
def test_a_turn_with_no_run_id_asks_nobody_and_has_none(shim, answer, platform, spawn):  # noqa: F811
    answer(200, {"tier": "owner", "shell": True, "mentions": True})
    platform.seen.clear()
    spawn(None)
    assert platform.seen == []
    assert _settings(shim.runs()[-1]) == OFF


@pytest.mark.parametrize("mentions, expected", [(True, SHELL_OFF), (False, OFF)])
@pytest.mark.parametrize("isolated", [False, True])
def test_a_cold_retry_keeps_the_answer(shim, answer, isolated, mentions, expected):  # noqa: F811
    """The conversation to continue is gone, so the turn starts again without it."""
    answer(200, {"tier": "owner", "mentions": mentions})
    if isolated:
        _chat(isolated_session=True, resume_session_id=str(uuid.uuid4()))
    else:
        _chat()
        for conversation in shim.projects.glob("*.jsonl"):
            conversation.unlink()
        _chat()
    resumed, cold = shim.runs()[-2:]
    assert "--resume" in resumed and "--resume" not in cold
    assert _settings(resumed) == _settings(cold) == expected


def test_the_question_carries_the_agents_own_key_and_this_run(shim, answer, platform):  # noqa: F811
    answer(200, {"tier": "owner", "mentions": True})
    platform.seen.clear()
    _task("exec-9")
    assert platform.seen == [("/api/agents/agent-a/executions/exec-9/turn-tier", "Bearer agent-key")]
