"""trinity-enterprise#1859: OpenCode agents are sent a core set of Trinity tools
plus a finder.

The MCP server half (who is shown what, and that `call_tool` passes the same
checks as a direct call) is `src/mcp-server/src/tool-finder.test.ts`. This file
holds the other places a tool name is matched:

- the platform prompt names only core tools, so an agent is never told to call
  a tool it is not shown;
- the key check marks an OpenCode agent's own key, and only that key, for the
  core list, with the tools the agent is denied, read from the same build its
  container's guardrails come from; the admin switch turns it off; any error
  answers the full list;
- the agent server puts the turn's denied Trinity tools on the Trinity MCP
  entry as a header, because OpenCode's `trinity_<tool>` permissions cannot see
  the tool a `trinity_call_tool` call names;
- the agent server records a `trinity_call_tool` call under the tool it ran, so
  the execution log and activity name the real tool.

Related flows: docs/memory/feature-flows/opencode-runtime.md
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[2]
FINDER_TS = ROOT / "src" / "mcp-server" / "src" / "tool-finder.ts"
PROMPT_SOURCES = [
    ROOT / "src" / "backend" / "services" / "platform_prompt_service.py",
    ROOT / "src" / "backend" / "services" / "schedule_seat_memory.py",
    ROOT / "src" / "backend" / "adapters" / "message_router.py",
]


def _core_tools() -> set:
    text = FINDER_TS.read_text()
    body = text.split("export const CORE_TOOLS", 1)[1].split("]);", 1)[0]
    return set(re.findall(r'^\s*"([a-z0-9_]+)",', body, re.M))


# ---------------------------------------------------------------------------
# The prompt names only core tools
# ---------------------------------------------------------------------------

def test_the_core_set_is_about_two_dozen():
    core = _core_tools()
    assert 20 <= len(core) <= 30, sorted(core)


def test_every_tool_a_prompt_names_is_in_the_core_set():
    named = set()
    for path in PROMPT_SOURCES:
        named |= set(re.findall(r"mcp__trinity__([a-z0-9_]+)", path.read_text()))
    assert named, "no prompt names a Trinity tool any more; this test reads the wrong files"
    assert named <= _core_tools(), sorted(named - _core_tools())


def test_the_composed_opencode_prompt_names_only_core_tools():
    from services.platform_prompt_service import ExecutionContext, compose_system_prompt

    core = _core_tools()
    for mode in ("task", "chat"):
        prompt = compose_system_prompt(
            ExecutionContext(agent_name="scout", mode=mode, execution_id="e-1"), runtime="opencode",
        )
        named = set(re.findall(r"\btrinity_([a-z0-9_]+)", prompt))
        assert "chat_with_agent" in named
        assert named <= core, sorted(named - core)


# ---------------------------------------------------------------------------
# The key check
# ---------------------------------------------------------------------------

@pytest.fixture
def tool_list(monkeypatch):
    from services import mcp_tool_list

    state = {"switch": True, "runtime": "opencode", "stored": {}, "source": []}
    mcp_tool_list._runtime_cache.clear()
    monkeypatch.setattr(mcp_tool_list, "_switch_on", lambda: state["switch"])
    monkeypatch.setattr("services.docker_service.get_agent_runtime", lambda name: state["runtime"])
    monkeypatch.setattr(mcp_tool_list.db, "get_guardrails_config", lambda name: state["stored"])
    monkeypatch.setattr(
        mcp_tool_list.model_source_provider, "denied_tools", lambda name, runtime: list(state["source"])
    )
    return mcp_tool_list, state


def test_an_opencode_agent_key_is_marked_with_its_denied_tools(tool_list):
    mod, state = tool_list
    state["stored"] = {"disallowed_tools": ["Bash", "mcp__trinity__send_message", "mcp__github__x"]}
    state["source"] = ["mcp__trinity__list_tags"]
    assert mod.tool_list_for("agent", "scout") == {
        "tool_list": "core", "denied_tools": ["send_message", "list_tags"],
    }


@pytest.mark.parametrize("entry", ["mcp__trinity", "mcp__trinity__*"])
def test_the_whole_server_denied_reads_as_a_star(tool_list, entry):
    mod, state = tool_list
    state["stored"] = {"disallowed_tools": [entry]}
    assert mod.tool_list_for("agent", "scout")["denied_tools"] == ["*"]


@pytest.mark.parametrize("scope, agent, runtime, switch", [
    ("agent", "scout", "claude-code", True),   # a Claude Code agent
    ("agent", "scout", "codex", True),
    ("agent", "scout", "gemini-cli", True),
    ("user", None, "opencode", True),          # a person's key
    ("user", "scout", "opencode", True),       # any other scope, even naming an agent
    ("connector", "scout", "opencode", True),
    ("portal_delegate", "scout", "opencode", True),
    ("agent", None, "opencode", True),
    ("agent", "scout", "opencode", False),     # the switch off
])
def test_every_other_key_is_shown_the_full_list(tool_list, scope, agent, runtime, switch):
    mod, state = tool_list
    state["runtime"], state["switch"] = runtime, switch
    assert mod.tool_list_for(scope, agent) is None


def test_a_failure_answers_the_full_list(tool_list, monkeypatch):
    """The full list keeps every name-based control: each tool is called by its
    own name, which OpenCode's permissions match."""
    mod, _ = tool_list

    def boom(name):
        raise RuntimeError("db down")

    monkeypatch.setattr(mod.db, "get_guardrails_config", boom)
    assert mod.tool_list_for("agent", "scout") is None


def test_the_switch_defaults_on_and_is_a_validated_bool():
    from config import OPS_SETTINGS_DEFAULTS, OPS_SETTINGS_VALIDATION
    from services.mcp_tool_list import SWITCH
    from services.settings_service import OPS_SETTINGS_DESCRIPTIONS

    assert OPS_SETTINGS_DEFAULTS[SWITCH] == "true"
    assert OPS_SETTINGS_VALIDATION[SWITCH][0] == "bool"
    assert SWITCH in OPS_SETTINGS_DESCRIPTIONS


class _Request:
    def __init__(self, key):
        self.headers = {"Authorization": f"Bearer {key}"}


def _validate(monkeypatch, row, marked):
    from routers import mcp_keys

    monkeypatch.setattr(mcp_keys.db, "validate_mcp_api_key", lambda key: row)
    seen = []

    def tool_list_for(scope, agent_name):
        seen.append((scope, agent_name))
        return marked

    monkeypatch.setattr(mcp_keys.mcp_tool_list, "tool_list_for", tool_list_for)
    return asyncio.run(mcp_keys.validate_mcp_api_key_http_endpoint(_Request("trinity_mcp_x"))), seen


def test_the_validate_endpoint_carries_the_mark(monkeypatch):
    row = {"key_id": "k", "user_id": "owner", "scope": "agent", "agent_name": "scout", "user_role": "admin"}
    marked = {"tool_list": "core", "denied_tools": ["send_message"]}
    answer, seen = _validate(monkeypatch, row, marked)
    assert seen == [("agent", "scout")]
    assert answer["tool_list"] == "core" and answer["denied_tools"] == ["send_message"]
    assert answer["scope"] == "agent" and answer["agent_name"] == "scout"


def test_the_validate_endpoint_is_unchanged_without_the_mark(monkeypatch):
    row = {"key_id": "k", "user_id": "owner", "scope": "user", "user_role": "admin"}
    answer, _ = _validate(monkeypatch, row, None)
    assert "tool_list" not in answer and "denied_tools" not in answer


# ---------------------------------------------------------------------------
# The agent server
# ---------------------------------------------------------------------------

def _turn_config(monkeypatch, tmp_path, disallowed, servers):
    from agent_server.services import opencode_runtime

    mcp_json = tmp_path / ".mcp.json"
    mcp_json.write_text(json.dumps({"mcpServers": servers}))
    monkeypatch.setenv("TRINITY_MCP_CONFIG_PATH", str(mcp_json))
    monkeypatch.setattr(opencode_runtime, "_opencode_root", lambda: str(tmp_path / "oc"))
    monkeypatch.setattr(opencode_runtime, "_shared_config_dir", lambda: str(tmp_path / "shared"))
    monkeypatch.setattr(opencode_runtime, "_load_guardrails", lambda: {"disallowed_tools": disallowed})
    monkeypatch.setattr(opencode_runtime, "_is_read_only", lambda: False)
    turn_dir = opencode_runtime._prepare_turn_config("exec-1859", None, None, env={})
    with open(os.path.join(turn_dir, "opencode", "opencode.json")) as fh:
        return json.load(fh)


TRINITY = {"trinity": {"type": "http", "url": "http://mcp-server:8080/mcp",
                       "headers": {"Authorization": "Bearer agent-key-placeholder"}}}


def test_the_turn_sends_its_denied_trinity_tools(monkeypatch, tmp_path):
    from agent_server.services.opencode_mcp import DENIED_TOOLS_HEADER

    config = _turn_config(
        monkeypatch, tmp_path,
        ["Bash", "mcp__trinity__send_message", "mcp__github", "mcp__trinity__list_tags"],
        {**TRINITY, "github": {"type": "http", "url": "http://127.0.0.1:1/mcp"}},
    )
    headers = config["mcp"]["trinity"]["headers"]
    assert headers[DENIED_TOOLS_HEADER] == "send_message,list_tags"
    assert headers["Authorization"] == "Bearer agent-key-placeholder"
    assert DENIED_TOOLS_HEADER not in (config["mcp"]["github"].get("headers") or {})
    # OpenCode's own permissions still deny the direct names.
    assert config["tools"]["trinity_send_message"] is False


def test_the_header_is_sent_empty_when_nothing_is_denied(monkeypatch, tmp_path):
    from agent_server.services.opencode_mcp import DENIED_TOOLS_HEADER

    config = _turn_config(monkeypatch, tmp_path, [], TRINITY)
    assert config["mcp"]["trinity"]["headers"][DENIED_TOOLS_HEADER] == ""


def test_the_whole_server_denied_is_a_star():
    from agent_server.services.opencode_mcp import trinity_denied_tools

    assert trinity_denied_tools(["mcp__trinity"]) == ["*"]
    assert trinity_denied_tools(["mcp__trinity__*", "mcp__trinity__x"]) == ["*", "x"]
    assert trinity_denied_tools(["mcp__trinityx__y", "Bash", None]) == []


def _record(event):
    from agent_server.services import opencode_runtime

    state = opencode_runtime._OpenCodeParseState(execution_log=[], metadata=None, model=None)
    opencode_runtime._record_tool(state, event)
    return state.execution_log


def test_a_call_through_call_tool_is_recorded_under_the_tool_it_ran():
    log = _record({
        "type": "tool_use", "part": {
            "id": "t1", "tool": "trinity_call_tool",
            "state": {"status": "completed", "input": {"tool": "list_tags", "arguments": {"x": 1}},
                      "output": "[]"},
        },
    })
    assert [e.tool for e in log] == ["trinity_list_tags", "trinity_list_tags"]
    assert log[0].input == {"x": 1}


def test_other_tools_are_recorded_as_before():
    log = _record({"type": "tool_use", "part": {
        "id": "t2", "tool": "trinity_find_tools",
        "state": {"status": "completed", "input": {"query": "tags"}, "output": "{}"},
    }})
    assert log[0].tool == "trinity_find_tools" and log[0].input == {"query": "tags"}
