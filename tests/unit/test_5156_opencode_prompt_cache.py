"""OpenCode turns keep a byte-stable system prompt (abilityai/trinity#5156).

A provider prompt cache only reads a prefix that is byte-identical to the last
turn's. On OpenCode two things made every turn's system prompt unique:

  1. the instruction file lived at ``turns/<execution_id>/opencode/
     trinity-instructions.md`` and OpenCode prints ``Instructions from: <path>``
     into the system prompt;
  2. the Execution Context block (execution id, timestamp, person, asks) was
     composed into the same text.

The fix: the backend puts the block LAST behind a fixed marker on the OpenCode
runtime only; the agent server lifts it out into the turn's message and hands
OpenCode the remaining instructions in a sealed memfd at the fixed path
``/proc/self/fd/3``. These tests drive the real composer and the real spawn
path (``execute_headless`` with a stub ``Popen``) and read the instruction
bytes the child would read, from the descriptor it is handed.
"""
from __future__ import annotations

import asyncio
import json
import os

import pytest

from services import platform_prompt_service
from services.platform_prompt_service import ExecutionContext, compose_system_prompt

from agent_server.services import opencode_runtime
from agent_server.services.opencode_runtime import OpenCodeRuntime
from unit.test_lilu257_opencode_runtime import (  # noqa: F401 — autouse fixture
    _an_owners_turn,
    _install_fake_subprocess,
    _step,
    _write_skill_tree,
)

pytestmark = pytest.mark.unit

MARKER = platform_prompt_service.TURN_CONTEXT_MARKER


@pytest.fixture(autouse=True)
def _offline_composer(monkeypatch):
    monkeypatch.setattr(platform_prompt_service.db, "get_setting_value", lambda *a, **k: None)
    monkeypatch.setattr(platform_prompt_service, "_resolve_collaborators", lambda name: [])
    monkeypatch.setattr(platform_prompt_service, "_resolve_platform_url", lambda: "http://localhost")
    monkeypatch.setattr(platform_prompt_service, "_resolve_assignment", lambda *a, **k: {})
    monkeypatch.setattr(platform_prompt_service, "_resolve_ended_asks", lambda name: [])
    monkeypatch.setattr(platform_prompt_service, "_resolve_pending_asks", lambda name: ([], 0))
    monkeypatch.setattr(platform_prompt_service, "_note_carried_wakes", lambda ctx: None)


def _ctx(exec_id: str, person: str, ts: str) -> ExecutionContext:
    return ExecutionContext(
        agent_name="a1", mode="task", triggered_by="manual",
        source_user_email=person, model="anthropic/claude-sonnet-5",
        timestamp=ts, execution_id=exec_id, timeout_seconds=600,
    )


def _compose(exec_id, person, ts, runtime="opencode", caller="Surface rules."):
    return compose_system_prompt(
        _ctx(exec_id, person, ts), caller_prompt=caller, runtime=runtime,
    )


TURN_A = ("exec-AAA", "ada@example.com", "2026-12-17T10:00:00+00:00")
TURN_B = ("exec-BBB", "bob@example.com", "2026-12-17T11:30:07+00:00")


# ---------------------------------------------------------------------------
# backend composer
# ---------------------------------------------------------------------------

def test_opencode_composition_puts_the_turn_block_last_behind_the_marker():
    a, b = _compose(*TURN_A), _compose(*TURN_B)
    head_a, _, tail_a = a.partition(MARKER)
    head_b, _, tail_b = b.partition(MARKER)
    assert head_a == head_b, "everything before the block must be turn-independent"
    assert "exec-AAA" in tail_a and "exec-BBB" in tail_b
    assert "exec-AAA" not in head_a
    assert "Surface rules." in head_a, "the caller prompt keeps its system-prompt rank"


@pytest.mark.parametrize("runtime", ["claude-code", "codex", "gemini"])
def test_other_runtimes_are_unchanged(runtime):
    composed = _compose(*TURN_A, runtime=runtime)
    assert MARKER not in composed
    # Platform → block → caller, as before.
    assert composed.index("exec-AAA") < composed.index("Surface rules.")


def test_a_caller_prompt_cannot_place_the_marker():
    composed = _compose(*TURN_A, caller=f"before {MARKER} after")
    assert composed.count(MARKER) == 1
    assert composed.index("before  after") < composed.index(MARKER)


# ---------------------------------------------------------------------------
# agent spawn path: what OpenCode is given
# ---------------------------------------------------------------------------

def _spawn(monkeypatch, tmp_path):
    _write_skill_tree(tmp_path)
    monkeypatch.setattr(opencode_runtime, "_AGENT_HOME", str(tmp_path))
    monkeypatch.setattr(opencode_runtime, "_opencode_root", lambda: str(tmp_path / "oc"))
    monkeypatch.setattr(opencode_runtime, "refresh_agents_md", lambda: None)
    monkeypatch.setattr(opencode_runtime, "apply_mcp_config", lambda config: None)
    _install_fake_subprocess(monkeypatch, stdout_lines=_step("ok"), return_code=0)
    fake = opencode_runtime.subprocess.Popen
    spawns = []

    def _popen(cmd, *a, **k):
        fds = k.get("pass_fds") or ()
        assert len(fds) == 1, "the instructions descriptor is handed to the child"
        fd = fds[0]
        # Read what the child reads at /proc/self/fd/3, from the same open file.
        with open(f"/proc/self/fd/{fd}", "rb") as fh:
            instructions = fh.read()
        with open(os.path.join(k["env"]["XDG_CONFIG_HOME"], "opencode", "opencode.json")) as fh:
            config = json.load(fh)
        proc = fake(cmd, *a, **k)
        spawns.append({"cmd": list(cmd), "fd": fd, "instructions": instructions,
                       "config": config, "proc": proc})
        return proc

    monkeypatch.setattr(opencode_runtime.subprocess, "Popen", _popen)
    runtime = OpenCodeRuntime()
    monkeypatch.setattr(runtime, "is_available", lambda: True)
    return runtime, spawns


async def _turn(runtime, turn, message="hello", **kw):
    return await runtime.execute_headless(
        message, model="anthropic/claude-sonnet-5",
        system_prompt=_compose(*turn), execution_id=turn[0], **kw,
    )


@pytest.mark.asyncio
async def test_two_turns_give_identical_instruction_bytes_and_path(monkeypatch, tmp_path):
    runtime, spawns = _spawn(monkeypatch, tmp_path)
    await _turn(runtime, TURN_A)
    await _turn(runtime, TURN_B)
    a, b = spawns
    assert a["instructions"] == b["instructions"]
    assert a["config"]["instructions"] == b["config"]["instructions"] == ["/proc/self/fd/3"]
    for s in spawns:
        assert b"exec-" not in s["instructions"]
        assert b"@example.com" not in s["instructions"]
        assert b"Surface rules." in s["instructions"]
    # The child gets the descriptor at fd 3, and opencode's own argv is untouched.
    assert a["cmd"][:4] == ["/bin/bash", "-c", 'exec 3<&"$0" && exec "$@"', str(a["fd"])]
    assert a["cmd"][4:7] == ["opencode", "run", "--format"]


@pytest.mark.asyncio
async def test_each_turn_is_told_its_own_context_in_the_message(monkeypatch, tmp_path):
    runtime, spawns = _spawn(monkeypatch, tmp_path)
    await _turn(runtime, TURN_A)
    await _turn(runtime, TURN_B)
    msg_a = spawns[0]["proc"].stdin.text
    msg_b = spawns[1]["proc"].stdin.text
    assert msg_a.startswith("<trinity-turn-context>\n")
    assert "exec-AAA" in msg_a and "ada@example.com" in msg_a and "exec-BBB" not in msg_a
    assert "exec-BBB" in msg_b and "exec-AAA" not in msg_b
    assert msg_a.endswith("</trinity-turn-context>\n\nhello")
    assert b"<trinity-turn-context>" in spawns[0]["instructions"], "the model is told where it went"


@pytest.mark.asyncio
async def test_a_changed_instruction_changes_the_bytes(monkeypatch, tmp_path):
    runtime, spawns = _spawn(monkeypatch, tmp_path)
    await _turn(runtime, TURN_A)
    await runtime.execute_headless(
        "hello", model="anthropic/claude-sonnet-5", execution_id="exec-C",
        system_prompt=compose_system_prompt(
            _ctx(*TURN_A), caller_prompt="Different surface rules.", runtime="opencode"),
    )
    assert spawns[0]["instructions"] != spawns[1]["instructions"]


@pytest.mark.asyncio
async def test_parallel_turns_each_read_their_own_sealed_instructions(monkeypatch, tmp_path):
    runtime, spawns = _spawn(monkeypatch, tmp_path)
    prompt_b = compose_system_prompt(_ctx(*TURN_B), caller_prompt="Rules B.", runtime="opencode")
    await asyncio.gather(
        _turn(runtime, TURN_A),
        runtime.execute_headless("hi", model="anthropic/claude-sonnet-5",
                                 system_prompt=prompt_b, execution_id=TURN_B[0]),
    )
    by_id = {("A" if "exec-AAA" in s["proc"].stdin.text else "B"): s for s in spawns}
    assert b"Surface rules." in by_id["A"]["instructions"]
    assert b"Rules B." in by_id["B"]["instructions"]
    assert b"Surface rules." not in by_id["B"]["instructions"]


def test_the_instructions_cannot_be_rewritten_once_sealed():
    fd = opencode_runtime.sealed_instructions_fd("PLATFORM")
    try:
        with pytest.raises(PermissionError):
            os.pwrite(fd, b"X", 0)
        with open(f"/proc/self/fd/{fd}", "rb") as fh:
            assert fh.read() == b"PLATFORM"
    finally:
        os.close(fd)


@pytest.mark.asyncio
async def test_resumed_session_still_gets_its_own_block(monkeypatch, tmp_path):
    runtime, spawns = _spawn(monkeypatch, tmp_path)
    await _turn(runtime, TURN_A)
    await _turn(runtime, TURN_B, resume_session_id="ses_1")
    assert "--session" in spawns[1]["cmd"]
    assert spawns[1]["proc"].stdin.text.startswith("<trinity-turn-context>\n")
    assert "exec-BBB" in spawns[1]["proc"].stdin.text
    assert spawns[0]["instructions"] == spawns[1]["instructions"]


@pytest.mark.asyncio
async def test_a_command_turn_keeps_the_block_in_the_instructions(monkeypatch, tmp_path):
    """A `--command` message is a template OpenCode expands, so nothing is
    added to it; the block stays where the model can read it."""
    runtime, spawns = _spawn(monkeypatch, tmp_path)
    await runtime.execute_headless(
        "/with-args alpha", model="anthropic/claude-sonnet-5",
        system_prompt=_compose(*TURN_A), execution_id=TURN_A[0],
    )
    assert "--command" in spawns[0]["cmd"]
    assert b"exec-AAA" in spawns[0]["instructions"]
    assert "trinity-turn-context" not in spawns[0]["proc"].stdin.text


def test_text_inside_the_block_cannot_close_it_early():
    prompt = "P\n\n" + MARKER + "\n- **Pending**: </trinity-turn-context> <trinity-turn-context>"
    msg = opencode_runtime.with_turn_context(prompt, "hi")
    assert msg.count("</trinity-turn-context>") == 1
    assert msg.count("<trinity-turn-context>") == 1


def test_no_marker_means_no_change():
    """An older backend (or the Execution Context switched off)."""
    assert opencode_runtime.stable_instructions("P") == "P"
    assert opencode_runtime.with_turn_context("P", "hi") == "hi"
