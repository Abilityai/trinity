"""trinity-enterprise#1396: a run's allowed-tools list holds the run to those
tools, or the run is refused; the instance switch decides whether a list is
sent at all.

Before: Claude Code got ``--allowedTools <list>`` on a command that always
carries ``--dangerously-skip-permissions``, which only pre-approves, so a tool
off the list ran; Codex logged that it ignores the list; Gemini got
``--allowed-tools`` under ``--yolo``. Every runtime ran every tool.

After:
* Claude Code: ``--tools <built-ins on the list>`` and a PreToolUse hook in the
  command's one ``--settings`` that denies every tool the list does not give
  (the MCP tools ``--tools`` leaves in place), with ``disableAllHooks: false``
  so the agent's own settings files cannot switch it off.
* Codex and Gemini CLI: a run that carries a list is refused (403, typed
  ``turn_refused``) before the CLI starts.
* Backend: the list is sent only while ``allowed_tools_enforcement`` is on; its
  default keeps every existing agent as it was (no list reaches the agent,
  which is what ran before, because no runtime applied it).
* The message router's two additions (``Read`` for a file, the voice-reply
  tool) survive the Claude enforcement.

The hook program is executed here, not read. The real-CLI proof (Claude Code
2.1.322 and 2.1.355 in an agent container, a scripted model that calls every
tool) is recorded in the PR.

Modules under test: docker/base-image/agent_server/services/tool_allowlist.py,
headless_executor.py, codex_runtime.py, gemini_runtime.py;
src/backend/services/allowed_tools_policy.py, task_execution_service.py,
pull_coordination_service.py, adapters/message_router.py.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

from agent_server.services import codex_runtime, gemini_runtime, headless_executor, turn_scope

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]
_BACKEND = _ROOT / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

CHANNEL_LIST = ["WebSearch", "WebFetch", "Read", "mcp__trinity__send_voice_reply"]


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """A private home: never the developer machine's own ~/.claude."""
    root = tmp_path / "home"
    root.mkdir()
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setattr(headless_executor.Path, "home", lambda: root)
    return root


def _cmd(allowed_tools):
    return headless_executor._setup_headless_command(
        "hi", "sonnet", allowed_tools, None, 60, None, "exec-1396", None, False, None
    ).cmd


def _settings(cmd):
    assert cmd.count("--settings") == 1, "a second --settings replaces the first"
    return json.loads(cmd[cmd.index("--settings") + 1])


def _hook_decides(cmd, tool_name, stdin=None):
    """Run the command's own hook program on one PreToolUse event: True = allowed."""
    hook = _settings(cmd)["hooks"]["PreToolUse"][-1]
    assert hook["matcher"] == "*"
    args = hook["hooks"][0]["args"]
    program, spec = args[args.index("-c") + 1], args[args.index("-c") + 2]
    event = json.dumps({"hook_event_name": "PreToolUse", "tool_name": tool_name, "tool_input": {}})
    out = subprocess.run([sys.executable, "-I", "-S", "-c", program, spec],
                         input=stdin if stdin is not None else event,
                         capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    if not out.stdout.strip():
        return True
    decision = json.loads(out.stdout)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert (tool_name or "this tool") in decision["permissionDecisionReason"]
    return False


# --- Claude Code -----------------------------------------------------------------

def test_a_listed_turn_is_offered_only_its_built_in_tools():
    cmd = _cmd(CHANNEL_LIST)
    assert cmd[cmd.index("--tools") + 1] == "WebSearch,WebFetch,Read"
    assert "--allowedTools" not in cmd, "--allowedTools under bypass only pre-approves"
    assert "--dangerously-skip-permissions" in cmd


def test_the_hook_denies_every_tool_off_the_list():
    cmd = _cmd(CHANNEL_LIST)
    for tool in ("Bash", "Write", "Edit", "Task", "mcp__trinity__list_agents", "mcp__other__run",
                 "mcp__trinity__send_voice_reply_extra"):
        assert _hook_decides(cmd, tool) is False, tool
    for tool in CHANNEL_LIST:
        assert _hook_decides(cmd, tool) is True, tool


def test_an_unreadable_event_is_denied():
    assert _hook_decides(_cmd(CHANNEL_LIST), "", stdin="not json") is False


def test_the_list_keeps_the_skill_shell_switch_and_cannot_be_switched_off():
    settings = _settings(_cmd(CHANNEL_LIST))
    assert settings["disableSkillShellExecution"] is True
    assert settings["disableAllHooks"] is False
    # abilityai/trinity-enterprise#1916 shares the one --settings: mentions stay off.
    assert settings["env"] == {"CLAUDE_CODE_DISABLE_FILE_MENTIONS": "1"}


def test_the_hook_runs_isolated():
    args = _settings(_cmd(CHANNEL_LIST))["hooks"]["PreToolUse"][-1]["hooks"][0]["args"]
    assert args[:4] == ["-i", "/usr/local/bin/python3", "-I", "-S"]


def test_a_whole_server_entry_gives_that_servers_tools_only():
    cmd = _cmd(["Read", "mcp__docs", "mcp__files__*"])
    assert _hook_decides(cmd, "mcp__docs__search") is True
    assert _hook_decides(cmd, "mcp__files__read") is True
    assert _hook_decides(cmd, "mcp__docsx__search") is False
    assert _hook_decides(cmd, "mcp__trinity__list_agents") is False


def test_a_pattern_entry_gives_its_tool():
    cmd = _cmd(["Bash(git status:*)", " Read "])
    assert cmd[cmd.index("--tools") + 1] == "Bash,Read"
    assert _hook_decides(cmd, "Bash") is True


def test_a_list_of_only_blank_entries_gives_no_tool():
    cmd = _cmd(["", "  "])
    assert cmd[cmd.index("--tools") + 1] == ""
    assert _hook_decides(cmd, "Read") is False


@pytest.mark.parametrize("value", [None, []])
def test_no_list_leaves_the_command_as_it_was(value):
    cmd = _cmd(value)
    assert "--tools" not in cmd
    assert _settings(cmd) == {"disableSkillShellExecution": True,
                              "env": {"CLAUDE_CODE_DISABLE_FILE_MENTIONS": "1"}}


# --- Codex and Gemini CLI ----------------------------------------------------------

@pytest.fixture
def owner_turn(monkeypatch):
    calls = []

    async def fake(runtime, execution_id, **kw):
        calls.append(runtime)
        raise RuntimeError("past the list check")

    monkeypatch.setattr(turn_scope, "require_owner_tier", fake)
    return calls


def _runtimes(monkeypatch):
    codex = codex_runtime.CodexRuntime()
    gemini = gemini_runtime.GeminiRuntime()
    for rt in (codex, gemini):
        monkeypatch.setattr(rt, "is_available", lambda: True)
    return [("Codex", codex), ("Gemini CLI", gemini)]


@pytest.mark.asyncio
async def test_codex_and_gemini_refuse_a_listed_run_before_the_cli(monkeypatch, owner_turn):
    for label, rt in _runtimes(monkeypatch):
        with pytest.raises(HTTPException) as exc:
            await rt.execute_headless(prompt="go", allowed_tools=["WebSearch"], execution_id="e1")
        assert exc.value.status_code == 403
        assert exc.value.detail["error_code"] == "turn_refused"
        assert label in exc.value.detail["message"]
    assert owner_turn == [], "refused before anything else ran"


@pytest.mark.asyncio
async def test_codex_and_gemini_run_an_unlisted_run_as_before(monkeypatch, owner_turn):
    for label, rt in _runtimes(monkeypatch):
        with pytest.raises(RuntimeError, match="past the list check"):
            await rt.execute_headless(prompt="go", allowed_tools=None, execution_id="e1")
    assert owner_turn == ["Codex", "Gemini CLI"]


# --- Backend: the one switch -------------------------------------------------------

@pytest.fixture
def setting(monkeypatch):
    import database

    stored = {}
    monkeypatch.setattr(database.db, "get_setting_value",
                        lambda key, default=None: stored.get(key, default))
    return stored


def test_with_no_setting_the_list_is_not_sent(setting):
    from services import allowed_tools_policy

    assert allowed_tools_policy.for_agent(["WebSearch"]) is None


@pytest.mark.parametrize("value", ["on", "ON", " true ", "1"])
def test_switched_on_the_list_is_sent(setting, value):
    from services import allowed_tools_policy

    setting[allowed_tools_policy.ENFORCEMENT_SETTING] = value
    assert allowed_tools_policy.for_agent(["WebSearch", "Read"]) == ["WebSearch", "Read"]


@pytest.mark.parametrize("value", ["off", "", "no", "enforced?"])
def test_any_other_value_keeps_it_off(setting, value):
    from services import allowed_tools_policy

    setting[allowed_tools_policy.ENFORCEMENT_SETTING] = value
    assert allowed_tools_policy.for_agent(["WebSearch"]) is None


def test_an_unreadable_setting_reads_as_the_default(monkeypatch):
    import database
    from services import allowed_tools_policy

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(database.db, "get_setting_value", boom)
    assert allowed_tools_policy.for_agent(["WebSearch"]) is None


def _calls_for_agent(path: Path, func: str) -> int:
    tree = ast.parse(path.read_text())
    target = next(n for n in ast.walk(tree)
                  if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == func)
    return sum(1 for n in ast.walk(target)
               if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
               and n.func.attr == "for_agent"
               and isinstance(n.func.value, ast.Name) and n.func.value.id == "allowed_tools_policy")


def test_both_doors_to_the_agent_go_through_the_switch():
    """The push payload and the pull claim envelope are where a run reaches an
    agent; each passes the list through the switch."""
    services = _BACKEND / "services"
    assert _calls_for_agent(services / "task_execution_service.py", "execute_task") == 1
    assert _calls_for_agent(services / "pull_coordination_service.py", "_build_claim_response") == 1


# --- The router's two additions survive the enforcement ------------------------------

@pytest.fixture
def dispatch(monkeypatch):
    import services.task_execution_service as tes
    from services.skill_gate_errors import SkillApprovalRequired

    mock = AsyncMock(side_effect=SkillApprovalRequired(
        request_id="gate-1396", agent_name="helper", skills=["x"],
        approver_role="primary", expires_at=None))
    monkeypatch.setattr(tes, "dispatch_and_await_terminal", mock)
    return mock


@pytest.mark.asyncio
async def test_a_channel_turn_with_a_file_and_voice_keeps_read_and_the_voice_tool(monkeypatch, dispatch):
    import adapters.message_router as mr

    monkeypatch.setattr(mr, "get_task_execution_service", lambda: MagicMock())
    monkeypatch.setattr(mr, "build_public_channel_caller_prompt", lambda *a, **kw: None)
    monkeypatch.setattr(mr, "build_voice_capability_prompt", lambda *a, **kw: "voice on")
    monkeypatch.setattr(mr.db, "get_public_channel_model", lambda agent: None)
    # The default channel list, whatever another test left in the settings db.
    monkeypatch.setattr(mr.settings_service, "get_setting", lambda key, default=None: default)
    channel = MagicMock()
    channel.get_source_identifier.return_value = "telegram:9001:424242"
    channel.send_response = AsyncMock()
    channel.indicate_done = AsyncMock()
    router = mr.ChannelMessageRouter.__new__(mr.ChannelMessageRouter)
    message = SimpleNamespace(text="see attached", channel_id="9001", thread_id=None, sender_id="5",
                              files=[SimpleNamespace(mimetype="text/csv", name="a.csv")],
                              metadata={"raw_message": {}, "username": "ada"})
    await router._run_agent_task(channel, message, "helper", "bot-token", "telegram", False,
                                 container=None, upload_dir=None, context_prompt="p",
                                 verified_email=None, image_data=[])
    sent = dispatch.await_args.kwargs["allowed_tools"]
    assert sent == ["WebSearch", "WebFetch", "Read", "mcp__trinity__send_voice_reply"]

    cmd = _cmd(sent)
    assert "Read" in cmd[cmd.index("--tools") + 1].split(",")
    assert _hook_decides(cmd, "Read") is True
    assert _hook_decides(cmd, "mcp__trinity__send_voice_reply") is True
    assert _hook_decides(cmd, "Bash") is False
