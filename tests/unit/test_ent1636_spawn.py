"""How a turn starts on an agent whose owner keeps files and tools for
themselves (trinity-enterprise#1636).

Claude Code: the runtime's own entry points against a stand-in `claude` that
records its argv, with the platform's answer served over real HTTP. Codex,
Gemini CLI and OpenCode: a turn held to the list does not start.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_2958_chat_session_isolation import shim  # noqa: E402,F401
from test_ent926_runtime_turn_scope import _Platform, platform  # noqa: E402,F401

from agent_server import denied_access as rules  # noqa: E402
from agent_server.services import managed_hooks, turn_scope  # noqa: E402
from agent_server.services.claude_code import ClaudeCodeRuntime  # noqa: E402
from agent_server.services.codex_runtime import CodexRuntime  # noqa: E402
from agent_server.services.gemini_runtime import GeminiRuntime  # noqa: E402
from agent_server.services.opencode_runtime import OpenCodeRuntime  # noqa: E402

pytestmark = pytest.mark.unit

PATHS, TOOLS = ["ledger", "My Docs/a file.txt"], ["WebFetch", "Task", "mcp__stripe"]
REV = rules.revision(PATHS, TOOLS)
SEAT = {"tier": "owner", "kind": "seat", "shell": True, "mentions": False, "bound": True}
SHARED = {"tier": "share", "kind": "person", "shell": False, "mentions": False, "bound": True}
OWNER = {"tier": "owner", "kind": None, "shell": True, "mentions": True, "bound": False}


def _chat(execution_id="exec-1", **kw):
    asyncio.run(ClaudeCodeRuntime().execute("hi", model="claude-sonnet-4-6", execution_id=execution_id, **kw))


def _isolated(execution_id="exec-1"):
    _chat(execution_id, isolated_session=True)


def _task(execution_id="exec-1"):
    asyncio.run(ClaudeCodeRuntime().execute_headless(
        "hi", model="claude-sonnet-4-6", execution_id=execution_id, timeout_seconds=60))


DOORS = pytest.mark.parametrize("spawn", [_chat, _isolated, _task])


@pytest.fixture
def agent(platform, monkeypatch, tmp_path):  # noqa: F811
    """(set the platform's answer, the container's list file)."""
    path = tmp_path / "denied.json"
    rules.write({"seq": 1, "paths": PATHS, "tools": TOOLS}, str(path))
    real = rules.load
    monkeypatch.setattr(rules, "load", lambda: real(str(path)))
    monkeypatch.setattr(turn_scope, "_agent_name", lambda: "agent-a")

    def answer(body, status=200):
        platform.reply = (status, body)
    answer.list = path
    yield answer
    platform.reply = (200, {"tier": "owner"})


def _flag(argv, name):
    assert argv.count(name) == 1
    return argv[argv.index(name) + 1]


def _held(argv):
    """What the CLI was started without: (deny rules, tools)."""
    settings = json.loads(_flag(argv, "--settings"))
    assert settings["disableSkillShellExecution"] is True
    return settings.get("permissions", {}).get("deny", []), _flag(argv, "--disallowedTools").split(",")


@DOORS
@pytest.mark.parametrize("turn", [SEAT, SHARED], ids=["seat", "shared"])
def test_a_bound_turn_starts_without_what_the_owner_keeps(shim, agent, platform, spawn, turn):  # noqa: F811
    agent({**turn, "denied_rev": REV})
    platform.seen.clear()
    spawn()
    deny, tools = _held(shim.runs()[-1])
    assert "Read(//home/developer/ledger/**)" in deny and "Edit(//home/developer/ledger)" in deny
    assert "Read(//home/developer/My Docs/a file.txt)" in deny
    assert {"WebFetch", "Task", "Agent", "mcp__stripe"} <= set(tools)
    assert "ScheduleWakeup" in tools                       # the platform's own denials stay
    assert len(platform.seen) == 1                         # one question for the whole start


@DOORS
def test_the_names_are_not_in_the_log_or_the_turns_environment(shim, agent, spawn, caplog, monkeypatch):  # noqa: F811
    from agent_server.services import execution_env
    monkeypatch.setitem(execution_env.INITIAL_ENV, "AGENT_GUARDRAILS", "{}")
    assert "AGENT_GUARDRAILS" not in execution_env.build_execution_env()
    agent({**SEAT, "denied_rev": REV})
    with caplog.at_level("INFO"):
        spawn()
    assert "Disallowed tools" in caplog.text and "ScheduleWakeup" in caplog.text
    assert "WebFetch" not in caplog.text and "stripe" not in caplog.text and "ledger" not in caplog.text


@DOORS
def test_the_owners_own_turn_starts_with_everything(shim, agent, spawn):  # noqa: F811
    agent(OWNER)
    spawn()
    deny, tools = _held(shim.runs()[-1])
    assert deny == [] and "WebFetch" not in tools


@DOORS
def test_a_turn_with_no_run_id_is_not_held(shim, agent, spawn):  # noqa: F811
    spawn(None)
    assert _held(shim.runs()[-1])[0] == []


@pytest.mark.parametrize("isolated", [False, True])
def test_a_cold_retry_is_held_too(shim, agent, isolated):  # noqa: F811
    agent({**SEAT, "denied_rev": REV})
    if isolated:
        _chat(isolated_session=True, resume_session_id=str(uuid.uuid4()))
    else:
        _chat()
        for conversation in shim.projects.glob("*.jsonl"):
            conversation.unlink()
        _chat()
    resumed, cold = shim.runs()[-2:]
    assert "--resume" in resumed and "--resume" not in cold
    assert _held(resumed) == _held(cold) and _held(cold)[0]


@DOORS
def test_the_files_stay_closed_whatever_the_answer_says_of_mentions(shim, agent, spawn):  # noqa: F811
    """The second layer: the deny rules do not lean on the mention answer. They
    are also what keeps an `@file` line in CLAUDE.md from loading a kept file."""
    agent({**SEAT, "mentions": True, "denied_rev": REV})
    spawn()
    assert "Read(//home/developer/ledger/**)" in _held(shim.runs()[-1])[0]


def _refused(shim, spawn):  # noqa: F811
    before = len(shim.runs())
    with pytest.raises(HTTPException) as exc:
        spawn()
    assert len(shim.runs()) == before                      # the CLI never started
    return exc.value.status_code, exc.value.detail


@DOORS
@pytest.mark.parametrize("copy", ["older", "missing", "broken"])
def test_a_container_without_the_platforms_list_does_not_start_a_bound_turn(shim, agent, spawn, copy):  # noqa: F811
    if copy == "missing":
        agent.list.unlink()
    elif copy == "broken":
        agent.list.chmod(0o644)
        agent.list.write_text("{")
    agent({**SEAT, "denied_rev": "0" * 16})
    status, detail = _refused(shim, spawn)
    assert status == 403 and detail["error_code"] == "turn_refused"
    assert "save the list again or restart" in detail["message"]
    agent(OWNER)
    spawn()


def test_a_list_the_platform_cannot_read_does_not_start_one(shim, agent):  # noqa: F811
    agent({**SEAT, "denied_rev": "unknown"})
    assert _refused(shim, _task)[0] == 403


def test_an_emptied_list_that_did_not_reach_the_container_holds_nothing(shim, agent):  # noqa: F811
    agent(SEAT)
    _task()
    assert _held(shim.runs()[-1])[0] == []


def test_a_run_the_platform_does_not_know_is_held(shim, agent):  # noqa: F811
    agent({}, 404)
    _task()
    assert _held(shim.runs()[-1])[0]


@DOORS
def test_no_answer_starts_nothing_while_the_container_holds_a_list(shim, agent, monkeypatch, spawn):  # noqa: F811
    monkeypatch.setenv("TRINITY_BACKEND_URL", "http://127.0.0.1:9")
    status, detail = _refused(shim, spawn)
    assert status == 502 and detail["error_code"] == "turn_check_unavailable"
    agent.list.unlink()
    spawn()                                                # no list: the turn runs as before


def test_skipped_hooks_start_no_bound_turn(shim, agent, monkeypatch):  # noqa: F811
    """The shell is held by a hook alone, and a seated turn has the shell."""
    monkeypatch.setattr(managed_hooks, "state", lambda: managed_hooks.SKIPPED)
    agent({**SEAT, "denied_rev": REV})
    status, detail = _refused(shim, _task)
    assert status == 403 and "guardrails are not running" in detail["message"]
    agent(SEAT)
    _task()                                                # no list
    agent(OWNER)
    _task()


# ---- a runtime that cannot hold one path ---------------------------------------------------

@pytest.mark.parametrize("runtime, name", [(CodexRuntime, "Codex"), (GeminiRuntime, "Gemini CLI"),
                                           (OpenCodeRuntime, "OpenCode")])
@pytest.mark.parametrize("door", ["execute", "execute_headless"])
def test_the_other_runtimes_do_not_start_a_bound_turn(agent, monkeypatch, runtime, name, door):
    monkeypatch.setattr(runtime, "is_available", lambda self: True)
    agent({**SEAT, "shell": False, "reason": "denied_access", "denied_rev": REV})
    with pytest.raises(HTTPException) as exc:
        asyncio.run(getattr(runtime(), door)("hi", execution_id="exec-1"))
    assert exc.value.status_code == 403 and exc.value.detail["error_code"] == "turn_refused"
    message = exc.value.detail["message"]
    assert "kept some of its files or tools for themselves" in message and name in message


def test_there_the_owners_turn_passes(agent):
    agent(OWNER)
    asyncio.run(turn_scope.require_owner_tier("Codex", "exec-1"))
