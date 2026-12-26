"""Honest guardrail status on OpenCode (trinity-enterprise#1382).

Target: the agent server's `/health` (`agent_server/routers/info.py`). On
OpenCode the hooks run through the guard bridge, so `guardrails_registration`
and `skill_gate_hook` describe the bridge's files (and read `not_loaded` after
a turn whose guard did not load), and a new OpenCode-only `guardrail_controls`
names how every control is delivered: enum values only, the same for every
agent on the image (`/health` is unauthenticated). Codex and Gemini run no
hooks, so `guardrails_registration` reads `unsupported_runtime` instead of an
`ok` about a file nothing there reads; everything else in their payload, and
all of Claude Code's, is what `dev` returns.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""

import asyncio
import os
import re
from pathlib import Path

import pytest

from agent_server.routers import info
from agent_server.services import opencode_runtime
from agent_server.state import agent_state

pytestmark = pytest.mark.unit

# The payload keys `dev` returns (taken from c71b8ed2e), `diagnostics` aside.
DEV_KEYS = {
    "active_tasks",
    "agent_name",
    "claude_available",
    "clone_status",
    "consecutive_failures",
    "guardrails_registration",
    "last_task_at",
    "message_count",
    "runtime",
    "runtime_available",
    "skill_gate_hook",
    "status",
    "vendor_telemetry_opt_out",
    "diagnostics",
}
CONTROLS = {
    "bash_deny",
    "path_deny",
    "output_scanner",
    "skill_gate",
    "peer_skill_check",  # C1 C2 C4 C10 C12
    "read_only",
    "disallowed_tools",
    "allowed_tools",
    "max_turns_chat",  # C5 C6 C7 C8
}
STATES = {"hook", "off", "config", "not_enforced"}


@pytest.fixture
def opencode(monkeypatch):
    monkeypatch.setattr(agent_state, "agent_runtime", "opencode")
    monkeypatch.setitem(opencode_runtime._guard_turn_state, "last", None)
    states = {}

    def _state(paths=opencode_runtime.GUARD_FILES):
        for path in paths:
            if path in states:
                return states[path]
        return "ok"

    monkeypatch.setattr(opencode_runtime, "guard_files_state", _state)
    return states


def _body():
    return asyncio.run(info.health_check())


@pytest.mark.parametrize("state", ["ok", "missing", "not_root_owned", "writable"])
def test_both_fields_describe_the_bridge(opencode, state):
    opencode[opencode_runtime.GUARD_BRIDGE] = state
    body = _body()
    assert (body["guardrails_registration"], body["skill_gate_hook"]) == (state, state)


def test_each_field_checks_its_own_hooks(opencode):
    opencode["/opt/trinity/hooks/output-scanner.py"] = "missing"
    assert (info._guardrails_registration(), info._skill_gate_hook()) == (
        "missing",
        "ok",
    )
    del opencode["/opt/trinity/hooks/output-scanner.py"]
    opencode["/opt/trinity/hooks/_skill_gate.py"] = "writable"
    assert (info._guardrails_registration(), info._skill_gate_hook()) == (
        "ok",
        "writable",
    )


def test_a_turn_whose_guard_did_not_load_reads_not_loaded(opencode):
    opencode_runtime._guard_turn_state["last"] = "not_loaded"
    body = _body()
    assert (body["guardrails_registration"], body["skill_gate_hook"]) == (
        "not_loaded",
        "not_loaded",
    )
    opencode_runtime._guard_turn_state["last"] = "loaded"
    assert _body()["guardrails_registration"] == "ok"


def test_the_allowed_words_are_the_ones_the_requirement_names():
    """`guardrail_controls` may report only the words RT-OPENCODE-GUARD FR-14
    lists, and the code allows no word that no control reports."""
    text = (Path(__file__).resolve().parents[2] / "docs/memory/requirements/runtimes.md").read_text()
    fr14 = text.split("**FR-14", 1)[1].split("\n\n", 1)[0]
    listed = fr14.split("names how each control is delivered (", 1)[1].split(")", 1)[0]
    assert set(info.GUARDRAIL_CONTROL_STATES) == set(re.findall(r"`([a-z_]+)`", listed)) == STATES


def test_the_controls_map_names_every_control_with_enum_values_only(opencode):
    controls = _body()["guardrail_controls"]
    assert set(controls) == CONTROLS
    assert set(controls.values()) <= STATES
    # The agent's OpenCode settings do not get around the bridge-carried
    # controls (the gate sits on the turn agent), and what OpenCode would run
    # or read with no tool call is refused or pinned (opencode_authority), so
    # they read `hook`, as the hooks do on Claude Code.
    for name in (
        "bash_deny",
        "path_deny",
        "output_scanner",
        "skill_gate",
        "peer_skill_check",
    ):
        assert controls[name] == "hook"
    # Read-only's and the guardrail denies are deny rules on the turn's own
    # agent, which the agent's own OpenCode settings cannot re-allow.
    assert controls["read_only"] == controls["disallowed_tools"] == "config"
    assert controls["allowed_tools"] == "config"  # trinity-enterprise#1396
    assert controls["max_turns_chat"] == "not_enforced"
    # `shell_line_commands`: a count, test_ent1382_opencode_shell_line_warning.py.
    # `runtime_start_check`: OpenCode's container-start check
    # (trinity-enterprise#1387, test_ent1387_opencode_start_check.py).
    assert set(_body()) == DEV_KEYS | {
        "read_only_enforcement", "guardrail_controls", "shell_line_commands", "runtime_start_check",
    }
    assert _body()["read_only_enforcement"] == "config"


def test_a_broken_bridge_turns_the_carried_controls_off(opencode):
    opencode[opencode_runtime.GUARD_PLUGIN] = "writable"
    controls = _body()["guardrail_controls"]
    assert {
        controls[n]
        for n in (
            "bash_deny",
            "path_deny",
            "output_scanner",
            "skill_gate",
            "peer_skill_check",
        )
    } == {"off"}
    assert controls["read_only"] == "config"


def test_the_fields_read_the_real_files_list():
    assert opencode_runtime.GUARD_BASE_FILES == (
        "/opt/trinity/opencode-guard",
        "/opt/trinity/opencode-guard/index.js",
        "/opt/trinity/hooks/opencode-bridge.py",
        "/opt/trinity/hooks/lib.py",
    )
    assert set(opencode_runtime.GUARD_FILES) == set(
        opencode_runtime.GUARD_BASE_FILES
        + opencode_runtime.GUARD_HOOK_FILES
        + opencode_runtime.GUARD_SKILL_FILES
    )


@pytest.mark.parametrize("runtime", ["codex", "gemini-cli"])
def test_codex_and_gemini_say_they_run_no_hooks_and_nothing_else_changes(
    monkeypatch, runtime
):
    monkeypatch.setattr(agent_state, "agent_runtime", runtime)
    body = _body()
    assert body["guardrails_registration"] == "unsupported_runtime"
    assert body["skill_gate_hook"] == "unsupported_runtime"
    assert body["vendor_telemetry_opt_out"] == "unsupported_runtime"
    assert set(body) == DEV_KEYS


@pytest.mark.parametrize("runtime", ["claude-code", "claude"])
def test_claude_code_is_unchanged(monkeypatch, tmp_path, runtime):
    monkeypatch.setattr(agent_state, "agent_runtime", runtime)
    reg = tmp_path / "managed-settings.json"
    monkeypatch.setattr(info, "GUARDRAIL_REGISTRATION", str(reg))
    assert info._guardrails_registration() == "missing"
    reg.write_text("{}")
    assert info._guardrails_registration() == (
        "ok" if os.getuid() == 0 else "not_root_owned"
    )
    body = _body()
    assert set(body) == DEV_KEYS
    assert "guardrail_controls" not in body and "read_only_enforcement" not in body
