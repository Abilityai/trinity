"""trinity-enterprise#1396 on OpenCode: a run's allowed-tools list holds the
turn to those tools.

Before: `execute_headless` logged "not enforced by this build" and dropped the
list, and `/health` reported `allowed_tools: not_enforced`. Every tool ran.

After: the turn's own primary agent (the top config layer, evaluated after every
config file, last match wins) carries, after the guard's `"*"` gate, a catch-all
`"**": "deny"`, then `allow` for each listed tool's OpenCode id, then the turn's
own denies. The guard plugin lifts only `"*"`, so the catch-all stays. `task` is
never allowed under a list; a specific Trinity tool does not allow `call_tool`
(which reaches every Trinity tool by name), the whole `mcp__trinity` server does.

Driven through the real `execute_headless` with a fake `opencode` process (the
`test_ent1385` harness), reading the `OPENCODE_CONFIG_CONTENT` the spawn got.
The real binary is in `test_lilu257_opencode_runtime.py`
(`test_real_binary_an_allow_list_*`).

Modules under test: docker/base-image/agent_server/services/tool_allowlist.py
(`opencode_allow_ids`), opencode_authority.py (`top_layer`), opencode_runtime.py,
routers/info.py.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

from test_ent1385_opencode_authority import _MODEL, spawn  # noqa: E402,F401 - the harness fixture

from agent_server.services import opencode_authority, opencode_runtime  # noqa: E402

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture
def turn(spawn):  # noqa: F811 - the harness fixture, taken by name
    return spawn


def _permission(s):
    return s.content()["agent"][s.agent()]["permission"]


async def _run(runtime, **kw):
    return await runtime.execute_headless("hello", model=_MODEL, **kw)


async def test_a_listed_turn_denies_everything_but_its_tools(turn):
    runtime, s, _ = turn
    await _run(runtime, allowed_tools=["WebFetch", "Read", "mcp__trinity__send_voice_reply"])
    permission = _permission(s)
    assert list(permission.items()) == [
        ("*", "deny"),                              # the guard's gate, lifted by the plugin
        (opencode_authority.ALLOW_LIST_CATCH_ALL, "deny"),
        ("webfetch", "allow"),
        ("read", "allow"),
        ("trinity_send_voice_reply", "allow"),
    ]
    # No shell on this turn, so no git call OpenCode makes reaches a remote.
    assert s.last["env"]["GIT_ALLOW_PROTOCOL"] == "none"


async def test_an_unlisted_turn_is_as_before(turn):
    runtime, s, _ = turn
    await _run(runtime)
    assert _permission(s) == {"*": "deny"}
    assert "GIT_ALLOW_PROTOCOL" not in s.last["env"]


async def test_a_guardrail_deny_still_wins_over_the_list(turn, monkeypatch):
    runtime, s, _ = turn
    monkeypatch.setattr(opencode_runtime, "_is_read_only", lambda: True)
    await _run(runtime, allowed_tools=["Write", "Bash", "Read"])
    permission = _permission(s)
    assert permission["edit"] == permission["bash"] == "deny"
    assert permission["read"] == "allow"


async def test_a_subagent_is_never_allowed_under_a_list(turn):
    runtime, s, _ = turn
    await _run(runtime, allowed_tools=["Task", "Agent", "Read"])
    permission = _permission(s)
    assert "task" not in permission or permission["task"] == "deny"
    assert permission["read"] == "allow"


async def test_a_trinity_tool_does_not_open_call_tool_but_the_whole_server_does(turn):
    runtime, s, _ = turn
    await _run(runtime, allowed_tools=["mcp__trinity__list_agents"])
    assert "trinity_call_tool" not in _permission(s)
    await _run(runtime, allowed_tools=["mcp__trinity"])
    assert _permission(s)["trinity_*"] == "allow"


async def test_write_and_edit_share_one_permission(turn):
    runtime, s, _ = turn
    await _run(runtime, allowed_tools=["Write"])
    assert _permission(s)["edit"] == "allow"
    assert "write" not in _permission(s)


async def test_a_list_with_no_opencode_tool_gives_none(turn):
    runtime, s, _ = turn
    await _run(runtime, allowed_tools=["NotebookEdit"])
    assert _permission(s) == {"*": "deny", opencode_authority.ALLOW_LIST_CATCH_ALL: "deny"}


async def test_health_reports_the_list_as_config():
    from agent_server.routers import info

    assert info._FIXED_CONTROLS["allowed_tools"] == "config"
