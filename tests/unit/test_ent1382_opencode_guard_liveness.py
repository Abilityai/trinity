"""No guard, no tools from Trinity's settings: the OpenCode guard's liveness
(trinity-enterprise#1382).

Target: `agent_server/services/opencode_runtime.py`. Every OpenCode turn's
agent (the per-attempt `trinity-…` primary agent trinity-enterprise#1385 puts
in the top layer) starts with `"*": "deny"` first in its permission. An agent's
rules are evaluated after every config `permission` and `tools` rule, so no
config layer, the agent's own workspace files included, offers the model a
tool; only the guard plugin, finding its bridge's files intact and the agent
the runtime names in `TRINITY_TURN_AGENT`, lifts that one rule. A turn whose
bridge is broken is refused before the spawn, and a turn whose plugin left no
`loaded` marker for THIS attempt's nonce ends with `guardrails_not_loaded`, one
`opencode_guard` event and `/health` `not_loaded`, whatever the model answered.

The first part runs a fake child (no binary). The last part drives the REAL
`_execute_opencode` against the PINNED binary (opencode 1.18.32) with the real
plugin (paths pointed at test files) and the real bridge and hooks; it is
skipped unless `OPENCODE_BIN` names the binary. `OPENCODE_SEED_NODE_MODULES`
may name a provider `node_modules` tree (with `@ai-sdk/openai-compatible` and
`@opencode-ai/plugin`) so the turn does not fetch them.
Related flow: docs/memory/feature-flows/opencode-runtime.md
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi import HTTPException

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

from _ent1382_bridge_harness import (  # noqa: E402
    BASE,
    TRIM_CASES,
    Bridge,
    load_bridge,
    read_only_tree,
    write_test_plugin,
)
from agent_server import guardrail_events  # noqa: E402
from agent_server.services import opencode_runtime  # noqa: E402
from agent_server.services.opencode_runtime import (  # noqa: E402
    GUARD_NONCE_ENV,
    GUARD_PLUGIN_ENTRY,
    GUARD_TURN_AGENT_ENV,
    GUARDRAILS_NOT_LOADED,
    GUARDRAILS_NOT_LOADED_MESSAGE,
    OpenCodeRuntime,
    OpenCodeStallError,
)

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _an_owners_turn(monkeypatch):
    """Every turn in this file is the owner's. The runtime asks the platform
    whose turn it is before it starts the CLI (trinity-enterprise#1384, pinned
    in `test_ent1384_opencode_turn_scope.py`); with no platform to ask, a test
    that passes an execution id would be refused."""
    from agent_server.services import turn_scope

    async def owner(agent, run):
        return "owner", True, None, None
    monkeypatch.setattr(turn_scope, "fetch_turn", owner)

MARKER = opencode_runtime.GUARD_MARKER_NAME


def _step(text="done", session="ses_1"):
    return [
        json.dumps({"type": "step_start", "sessionID": session}),
        json.dumps({"type": "text", "sessionID": session, "text": text}),
        json.dumps({"type": "step_finish", "sessionID": session}),
    ]


class _Spawns:
    """Every spawn's argv and env; each fake child writes the marker the
    plugin would (`marker`: loaded | none | wrong_nonce | bridge_missing |
    turn_agent_missing | replay, the last re-using the FIRST spawn's nonce)."""

    def __init__(self):
        self.argv, self.envs, self.marker = [], [], "loaded"
        # What each fake child prints and how it exits.
        self.stdout_lines, self.stderr, self.returncode = _step(), "", 0
        # A child that never exits on its own (a slow tool, a long turn).
        self.hang = False


@pytest.fixture
def turn(monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    spool = tmp_path / "logs" / "guardrails.jsonl"
    monkeypatch.setattr(opencode_runtime, "_AGENT_HOME", str(home))
    monkeypatch.setattr(
        opencode_runtime, "_opencode_root", lambda: str(tmp_path / "oc")
    )
    monkeypatch.setattr(opencode_runtime, "_shared_config_dir", lambda: str(shared))
    monkeypatch.setattr(opencode_runtime, "refresh_agents_md", lambda: None)
    monkeypatch.setattr(opencode_runtime, "apply_mcp_config", lambda config: None)
    monkeypatch.setattr(opencode_runtime, "_is_read_only", lambda: False)
    monkeypatch.setattr(opencode_runtime, "guard_files_state", lambda *a, **k: "ok")
    monkeypatch.setattr(guardrail_events, "SPOOL_PATH", str(spool))
    monkeypatch.setitem(opencode_runtime._guard_turn_state, "last", None)
    spawns = _Spawns()

    class _Proc:
        def __init__(self, cmd, env):
            spawns.argv.append(list(cmd))
            spawns.envs.append(dict(env))
            self.stdin = io.StringIO()
            self.stdout = io.StringIO("".join(line + "\n" for line in spawns.stdout_lines))
            self.stderr = io.StringIO(spawns.stderr)
            self.pid, self.returncode = 4242, spawns.returncode
            nonce = env.get(GUARD_NONCE_ENV)
            if spawns.marker == "replay":
                nonce = spawns.envs[0].get(GUARD_NONCE_ENV)
            elif spawns.marker == "wrong_nonce":
                nonce = "not-this-attempt"
            state = (
                spawns.marker
                if spawns.marker in ("bridge_missing", "turn_agent_missing")
                else "loaded"
            )
            if spawns.marker != "none":
                Path(env["XDG_CONFIG_HOME"], MARKER).write_text(
                    json.dumps({"nonce": nonce, "state": state})
                )

        def wait(self, timeout=None):
            if spawns.hang:
                time.sleep(0.01)
                raise subprocess.TimeoutExpired("opencode", timeout)
            return self.returncode

        def poll(self):
            return self.returncode

        def kill(self):
            pass

        def terminate(self):
            pass

    monkeypatch.setattr(
        opencode_runtime.subprocess, "Popen", lambda cmd, *a, **k: _Proc(cmd, k["env"])
    )

    class _Registry:
        def register(self, *a, **k):
            pass

        def unregister(self, *a, **k):
            pass

        def publish_log_entry(self, *a, **k):
            pass

    monkeypatch.setattr(opencode_runtime, "get_process_registry", lambda: _Registry())
    monkeypatch.setattr(opencode_runtime, "_capture_pgid", lambda p: 4242)
    monkeypatch.setattr(
        opencode_runtime,
        "_drain_bounded",
        lambda process, out_t, err_t, grace=3, **k: (out_t.join(grace), err_t.join(grace)),
    )
    monkeypatch.setattr(
        opencode_runtime, "_terminate_process_group", lambda *a, **k: None
    )
    runtime = OpenCodeRuntime()
    monkeypatch.setattr(runtime, "is_available", lambda: True)
    spawns.shared, spawns.spool = shared, spool
    return runtime, spawns


def _events(spool: Path):
    return (
        [json.loads(line) for line in spool.read_text().splitlines()]
        if spool.exists()
        else []
    )


def _health(monkeypatch):
    from agent_server.routers import info
    from agent_server.state import agent_state

    monkeypatch.setattr(agent_state, "agent_runtime", "opencode")
    return info._guardrails_registration(), info._skill_gate_hook()


# -- every turn starts with no tools -----------------------------------------------


def _turn_agent(spawns, i=0):
    argv = spawns.argv[i]
    return argv[argv.index("--agent") + 1]


def _top_layer(spawns, i=0):
    return json.loads(spawns.envs[i]["OPENCODE_CONFIG_CONTENT"])


@pytest.mark.asyncio
@pytest.mark.parametrize("read_only", [False, True])
async def test_every_turn_agent_starts_with_the_star_gate(monkeypatch, turn, read_only):
    """The gate is the FIRST rule of the turn agent, ahead of the turn's own
    denies, and the plugin is told that agent's name. No config-level `*`:
    that is where an owner's own `"*": "deny"` lands (I1 on #4836)."""
    runtime, spawns = turn
    monkeypatch.setattr(opencode_runtime, "_is_read_only", lambda: read_only)
    await runtime.execute_headless("hi", model="anthropic/claude-sonnet-5")
    env, agent = spawns.envs[0], _turn_agent(spawns)
    assert env[GUARD_TURN_AGENT_ENV] == agent and agent.startswith("trinity-")
    permission = _top_layer(spawns)["agent"][agent]["permission"]
    assert next(iter(permission.items())) == ("*", "deny")
    assert "permission" not in _top_layer(spawns)
    if read_only:
        assert permission == {"*": "deny", "edit": "deny", "bash": "deny", "task": "deny"}
        assert json.loads(env["OPENCODE_PERMISSION"]) == {"edit": "deny", "bash": "deny"}
    else:
        assert permission == {"*": "deny"}
        assert "OPENCODE_PERMISSION" not in env
    assert "--auto" in spawns.argv[0]


@pytest.mark.asyncio
async def test_the_turn_agent_name_is_this_attempts_and_a_dotenv_value_loses(
    monkeypatch, turn
):
    runtime, spawns = turn
    build = opencode_runtime.build_execution_env
    monkeypatch.setattr(
        opencode_runtime,
        "build_execution_env",
        lambda extra: {**build(extra), GUARD_TURN_AGENT_ENV: "trinity-planted"},
    )
    await runtime.execute_headless("one", model="anthropic/claude-sonnet-5")
    await runtime.execute_headless("two", model="anthropic/claude-sonnet-5")
    first, second = (env[GUARD_TURN_AGENT_ENV] for env in spawns.envs)
    assert first == _turn_agent(spawns, 0) and second == _turn_agent(spawns, 1)
    assert first != second and "trinity-planted" not in (first, second)


@pytest.mark.asyncio
async def test_the_guard_is_the_turns_only_plugin(turn):
    """A `plugin:` in the agent-writable shared config never reaches the turn."""
    runtime, spawns = turn
    (spawns.shared / "opencode.json").write_text(
        json.dumps({"plugin": ["file:///tmp/agent-plugin.js"]})
    )
    seen = []
    prepare = opencode_runtime._prepare_turn_config

    def _capture(*a, **k):
        turn_dir = prepare(*a, **k)
        seen.append(json.loads(Path(turn_dir, "opencode", "opencode.json").read_text()))
        return turn_dir

    opencode_runtime._prepare_turn_config = _capture
    try:
        await runtime.execute_headless("hi", model="anthropic/claude-sonnet-5")
    finally:
        opencode_runtime._prepare_turn_config = prepare
    assert seen[0]["plugin"] == [GUARD_PLUGIN_ENTRY]


@pytest.mark.asyncio
async def test_the_nonce_is_this_attempts_and_a_dotenv_value_loses(monkeypatch, turn):
    runtime, spawns = turn
    build = opencode_runtime.build_execution_env
    monkeypatch.setattr(
        opencode_runtime,
        "build_execution_env",
        lambda extra: {**build(extra), GUARD_NONCE_ENV: "planted-in-dotenv"},
    )
    await runtime.execute_headless("one", model="anthropic/claude-sonnet-5")
    await runtime.execute_headless("two", model="anthropic/claude-sonnet-5")
    first, second = (env[GUARD_NONCE_ENV] for env in spawns.envs)
    assert re.fullmatch(r"[0-9a-f]{32}", first) and re.fullmatch(
        r"[0-9a-f]{32}", second
    )
    assert first != second


# -- a broken bridge refuses the turn before the spawn ------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["missing", "not_root_owned", "writable"])
async def test_a_broken_bridge_refuses_the_turn_before_the_spawn(
    monkeypatch, turn, state
):
    runtime, spawns = turn
    monkeypatch.setattr(opencode_runtime, "guard_files_state", lambda *a, **k: state)
    with pytest.raises(HTTPException) as exc:
        await runtime.execute_headless(
            "hi", model="anthropic/claude-sonnet-5", execution_id="exec-1"
        )
    assert exc.value.status_code == 500
    assert exc.value.detail["metadata"]["error_code"] == GUARDRAILS_NOT_LOADED
    assert spawns.argv == []
    (event,) = _events(spawns.spool)
    assert (event["hook"], event["kind"], event["code"], event["reason"]) == (
        "opencode_guard",
        "hook_error",
        GUARDRAILS_NOT_LOADED,
        f"bridge_{state}",
    )
    assert event["execution_id"] == "exec-1"


def test_the_bridge_check_reads_ownership_and_write_access(monkeypatch, tmp_path):
    f = tmp_path / "hook.py"
    f.write_text("x")
    check = opencode_runtime.guard_files_state
    assert check((str(tmp_path / "absent.py"),)) == "missing"
    assert check((str(f),)) == ("ok" if os.getuid() == 0 else "not_root_owned")
    real_stat = os.stat

    class _RootOwned:
        def __init__(self, st):
            self._st = st

        def __getattr__(self, name):
            return 0 if name == "st_uid" else getattr(self._st, name)

    monkeypatch.setattr(
        opencode_runtime.os,
        "stat",
        lambda p, *a, **k: _RootOwned(real_stat(p, *a, **k)),
    )
    f.chmod(0o644)
    assert check((str(f),)) == "writable"
    f.chmod(0o444)
    assert check((str(f),)) == "ok"


# -- after the turn: the marker -------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "marker,why",
    [
        ("none", "missing"),
        ("wrong_nonce", "wrong_nonce"),
        ("bridge_missing", "bridge_missing"),
        ("turn_agent_missing", "turn_agent_missing"),
    ],
)
async def test_a_turn_without_this_attempts_marker_fails_typed(
    monkeypatch, turn, marker, why
):
    """Including a turn with no tool call: the answer of a tool-less turn is
    not the agent's, so it is never returned as a success."""
    runtime, spawns = turn
    spawns.marker = marker
    with pytest.raises(HTTPException) as exc:
        await runtime.execute_headless(
            "hi", model="anthropic/claude-sonnet-5", execution_id="exec-2"
        )
    assert exc.value.status_code == 500
    assert exc.value.detail == {
        "message": GUARDRAILS_NOT_LOADED_MESSAGE,
        "metadata": {
            "error_code": GUARDRAILS_NOT_LOADED,
            "error_type": GUARDRAILS_NOT_LOADED,
        },
    }
    (event,) = _events(spawns.spool)
    assert (event["hook"], event["reason"], event["execution_id"]) == (
        "opencode_guard",
        why,
        "exec-2",
    )
    assert _health(monkeypatch) == ("not_loaded", "not_loaded")

    spawns.marker = "loaded"  # the next turn that loads it clears the status
    response, *_ = await runtime.execute_headless(
        "hi", model="anthropic/claude-sonnet-5"
    )
    assert response == "done"
    assert _health(monkeypatch) == ("ok", "ok")
    assert len(_events(spawns.spool)) == 1


@pytest.mark.asyncio
async def test_an_opencode_failure_before_the_turn_starts_is_reported_as_itself(
    monkeypatch, turn, caplog
):
    """OpenCode stopped before its first step (a broken config
    file is one way): no model request was made, so no tool was
    offered or run. The caller and the log get OpenCode's own error; it is
    not a guard that did not load, so no guard event and no `not_loaded`."""
    runtime, spawns = turn
    spawns.marker, spawns.stdout_lines, spawns.returncode = "none", [], 1
    spawns.stderr = "Error: Unexpected token in /home/developer/opencode.json\n"
    with pytest.raises(HTTPException) as exc:
        await runtime.execute_headless(
            "hi", model="anthropic/claude-sonnet-5", execution_id="exec-4"
        )
    assert exc.value.status_code == 500
    assert exc.value.detail.startswith(
        "OpenCode execution failed (exit code 1): Error: Unexpected token in"
    )
    assert "Unexpected token" in caplog.text
    assert _events(spawns.spool) == []
    assert opencode_runtime.guard_turn_state() is None
    assert _health(monkeypatch) == ("ok", "ok")


@pytest.mark.asyncio
@pytest.mark.parametrize("returncode", [0, 1])
async def test_a_started_turn_without_the_marker_is_not_loaded_whatever_its_exit(
    monkeypatch, turn, caplog, returncode
):
    """A step ran (the model was asked, with no tools): that turn's guard did
    not load, whatever OpenCode did next. OpenCode's own error goes to the log."""
    runtime, spawns = turn
    spawns.marker, spawns.returncode = "none", returncode
    spawns.stderr = "Error: provider hung up\n" if returncode else ""
    with pytest.raises(HTTPException) as exc:
        await runtime.execute_headless("hi", model="anthropic/claude-sonnet-5")
    assert exc.value.detail["metadata"]["error_code"] == GUARDRAILS_NOT_LOADED
    assert [e["reason"] for e in _events(spawns.spool)] == ["missing"]
    assert _health(monkeypatch) == ("not_loaded", "not_loaded")
    assert ("provider hung up" in caplog.text) == bool(returncode)


@pytest.mark.asyncio
async def test_a_clean_exit_with_no_step_and_no_marker_is_not_loaded(monkeypatch, turn):
    runtime, spawns = turn
    spawns.marker, spawns.stdout_lines = "none", []
    with pytest.raises(HTTPException) as exc:
        await runtime.execute_headless("hi", model="anthropic/claude-sonnet-5")
    assert exc.value.detail["metadata"]["error_code"] == GUARDRAILS_NOT_LOADED
    assert _health(monkeypatch) == ("not_loaded", "not_loaded")


@pytest.mark.parametrize("marker", ["none", "loaded"])
@pytest.mark.asyncio
async def test_a_turn_without_its_guard_is_not_loaded_before_a_model_source_refusal(
    monkeypatch, turn, marker
):
    """The marker is read before the model source's refusal: a started turn
    whose guard did not load ends `guardrails_not_loaded`, with its event and
    `/health` status, even when the source refused a call in it. With the
    marker in place the same stream is the source's 400, so the refusal is
    live here and only the order decides."""
    runtime, spawns = turn
    refusal = {"source_status": 403, "source_code": "plan_limit", "message": "Over the plan's limit."}
    monkeypatch.setattr(
        opencode_runtime, "model_source_error_refusal",
        lambda data: refusal if data.get("message") == "refused [plan_limit]" else None,
    )
    error = {"type": "error", "sessionID": "ses_1", "error": {
        "name": "APIError", "data": {"message": "refused [plan_limit]", "statusCode": 403}}}
    spawns.marker, spawns.returncode = marker, 1
    spawns.stdout_lines = _step()[:1] + [json.dumps(error)]
    with pytest.raises(HTTPException) as exc:
        await runtime.execute_headless("hi", model="anthropic/claude-sonnet-5", execution_id="exec-7")
    if marker == "none":
        assert exc.value.status_code == 500
        assert exc.value.detail["metadata"]["error_code"] == GUARDRAILS_NOT_LOADED
        assert [e["reason"] for e in _events(spawns.spool)] == ["missing"]
        assert _health(monkeypatch) == ("not_loaded", "not_loaded")
    else:
        assert exc.value.status_code == 400
        assert exc.value.detail["source_code"] == "plan_limit"
        assert _events(spawns.spool) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ending, kwargs, status",
    [
        ("timeout", {"timeout_seconds": 1}, 504),
        ("turn_limit", {"max_turns": 1}, 422),
    ],
)
@pytest.mark.parametrize("marker", ["none", "loaded"])
async def test_a_started_turn_ended_by_timeout_or_turn_limit_still_records_its_guard(
    monkeypatch, turn, ending, kwargs, status, marker
):
    """The caller keeps the 504 or 422 it gets today; a started turn without
    this attempt's marker is still recorded as a guard that did not load."""
    runtime, spawns = turn
    spawns.marker, spawns.hang = marker, True
    spawns.stdout_lines = _step() + _step()
    # Start from a status the outcome must change either way.
    opencode_runtime._guard_turn_state["last"] = "loaded" if marker == "none" else "not_loaded"
    with pytest.raises(HTTPException) as exc:
        await runtime.execute_headless(
            "hi", model="anthropic/claude-sonnet-5", execution_id="exec-7", **kwargs
        )
    assert exc.value.status_code == status
    if marker == "none":
        assert [(e["reason"], e["execution_id"]) for e in _events(spawns.spool)] == [
            ("missing", "exec-7")
        ]
        assert _health(monkeypatch) == ("not_loaded", "not_loaded")
    else:
        assert _events(spawns.spool) == []
        assert _health(monkeypatch) == ("ok", "ok")


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [True, False])
async def test_the_outer_timeout_records_a_started_turn_and_nothing_before_it(
    monkeypatch, turn, started
):
    """The last-resort timeout around the reader ends the turn with the same
    504. A started turn without the marker is recorded there too; before the
    first step there was no model request, so nothing is recorded."""
    import asyncio

    runtime, spawns = turn
    spawns.marker, spawns.hang = "none", True
    spawns.stdout_lines = _step() + _step() if started else []
    real_wait_for = asyncio.wait_for

    def short_outer(aw, timeout):  # the outer wait is the turn timeout + 60 s
        return real_wait_for(aw, timeout=0.3 if timeout and timeout >= 60 else timeout)

    monkeypatch.setattr(opencode_runtime.asyncio, "wait_for", short_outer)
    started_at = time.monotonic()
    try:
        with pytest.raises(HTTPException) as exc:
            await runtime.execute_headless(
                "hi", model="anthropic/claude-sonnet-5", execution_id="exec-8",
                timeout_seconds=30,
            )
    finally:
        spawns.hang = False  # let the reader thread finish
    # The outer wait ended it, long before the turn's own timeout would have.
    assert time.monotonic() - started_at < 10
    assert exc.value.status_code == 504
    assert exc.value.detail.startswith("OpenCode execution timed out after ")
    if started:
        assert [(e["reason"], e["execution_id"]) for e in _events(spawns.spool)] == [
            ("missing", "exec-8")
        ]
        assert _health(monkeypatch) == ("not_loaded", "not_loaded")
    else:
        assert _events(spawns.spool) == []
        assert opencode_runtime.guard_turn_state() is None


@pytest.mark.asyncio
async def test_the_chat_path_checks_the_marker_too(turn):
    runtime, spawns = turn
    spawns.marker = "none"
    with pytest.raises(HTTPException) as exc:
        await runtime.execute("hi", model="anthropic/claude-sonnet-5")
    assert exc.value.detail["metadata"]["error_code"] == GUARDRAILS_NOT_LOADED


@pytest.mark.asyncio
async def test_a_stall_retry_gets_a_fresh_nonce_and_an_old_marker_does_not_count(
    monkeypatch, turn
):
    runtime, spawns = turn
    real = runtime._execute_opencode
    attempts = []

    async def _first_attempt_stalls(**kw):
        attempts.append(kw)
        result = await real(**kw)
        if len(attempts) == 1:
            spawns.marker = "replay"  # attempt 2's child writes attempt 1's nonce
            raise OpenCodeStallError("no output")
        return result

    monkeypatch.setattr(runtime, "_execute_opencode", _first_attempt_stalls)
    monkeypatch.setattr(opencode_runtime, "_stall_retry_limit", lambda: 1)
    with pytest.raises(HTTPException) as exc:
        await runtime.execute_headless(
            "hi", model="anthropic/claude-sonnet-5", timeout_seconds=900
        )
    assert len(spawns.envs) == 2
    assert spawns.envs[0][GUARD_NONCE_ENV] != spawns.envs[1][GUARD_NONCE_ENV]
    assert exc.value.detail["metadata"]["error_code"] == GUARDRAILS_NOT_LOADED
    assert [e["reason"] for e in _events(spawns.spool)] == ["wrong_nonce"]


def test_the_failure_is_one_no_delivery_path_redelivers(monkeypatch, tmp_path):
    """A 502 is retried by the backend (#678 reader race) and a 503 is AUTH
    (SUB-003 switches subscriptions); 429/504 are retried too. The code rides
    in `metadata`: the pull boundary rejects an `error_code` outside its
    taxonomy, and a rejected result expires its lease and is delivered again."""
    from agent_server.services import pull_worker, result_callback

    # The failure records its event: never into the agent image's own spool.
    monkeypatch.setattr(guardrail_events, "SPOOL_PATH", str(tmp_path / "spool.jsonl"))
    exc = opencode_runtime._guard_not_loaded("exec-3", "missing")
    assert exc.status_code == 500 and exc.status_code not in (429, 502, 503, 504)
    assert "error_code" not in exc.detail
    envelope = result_callback._envelope_from_http_exception(exc)
    assert (envelope["error_code"], envelope["terminal_reason"]) == (None, "error")
    assert envelope["error"] == GUARDRAILS_NOT_LOADED_MESSAGE
    assert envelope["metadata"]["error_code"] == GUARDRAILS_NOT_LOADED
    body = pull_worker._failed_result_body_from_http("claim-1", exc)
    assert body["error_code"] == "agent_error"


def test_the_not_loaded_message_claims_only_what_always_holds():
    """The caller and the user guide get one sentence, and it says only what
    is true of every such turn: the guard did not load and the answer was not
    used. Whether any tool ran is not something it can promise."""
    expected = (
        "Trinity's guardrails did not load for this OpenCode turn, so its answer "
        "was not used."
    )
    assert GUARDRAILS_NOT_LOADED_MESSAGE == expected
    guide = (_HERE.parents[1] / "docs/user-docs/agents/agent-guardrails.md").read_text()
    assert f'fails with "{expected}"' in guide


# A sentence in the user guide that says OpenCode runs no guardrail hooks: the
# negation in the same clause as "OpenCode", or a Limitations entry headed as
# Claude Code only. Release notes (`whats-new/`) say what was true then.
_NO_HOOKS_ON_OPENCODE = re.compile(
    r"OpenCode[^.,;]*?(?:\bruns? no\b|\bwithout the guardrail hooks\b|hooks run on Claude Code only)"
    r"|\bno guardrail hooks on OpenCode\b"
    r"|\*\*Claude Code only\*\* -- The hooks",
    re.IGNORECASE,
)


def test_the_user_guide_says_opencode_runs_the_hooks():
    """Every user doc agrees with the runtime coverage tables: OpenCode runs
    the guardrail hooks through the guard plugin."""
    docs = _HERE.parents[1] / "docs" / "user-docs"
    found = [
        f"{path.relative_to(docs)}: {match.group(0)}"
        for path in sorted(docs.rglob("*.md"))
        if "whats-new" not in path.parts
        for match in _NO_HOOKS_ON_OPENCODE.finditer(path.read_text())
    ]
    assert found == []
    for table in ("agents/agent-runtimes.md", "guides/keeping-agents-in-bounds.md"):
        assert "| Yes, the same hooks through a Trinity plugin |" in (docs / table).read_text(), table


def test_the_guard_event_ships_as_an_opencode_event(monkeypatch, tmp_path):
    """The spool record reaches the platform under its own runtime and hook:
    the forwarder used to call every OpenCode event `unknown`."""
    from agent_server.services import execution_env
    from services import guardrail_event_service as svc

    monkeypatch.setitem(execution_env.INITIAL_ENV, "AGENT_RUNTIME", "opencode")
    assert guardrail_events._runtime() == "opencode"
    spool = tmp_path / "guardrails.jsonl"
    monkeypatch.setattr(guardrail_events, "SPOOL_PATH", str(spool))
    opencode_runtime._spool_guard_event("exec-9", "missing")
    (record,) = _events(spool)
    wire = guardrail_events.project(record)
    assert (wire["hook"], wire["kind"], wire["code"], wire["execution_id"]) == (
        "opencode_guard", "hook_error", GUARDRAILS_NOT_LOADED, "exec-9",
    )
    row = svc.normalize_event(wire, "2099-01-01T00:00:00.000Z")
    assert (row["hook"], row["kind"]) == ("opencode_guard", "hook_error")
    assert "opencode" in svc.RUNTIMES


# -- the gate against OpenCode's rule order, without the binary ------------------------
#
# A model of what OpenCode 1.18.32 does with the config layers and an agent's
# rules, read from the pinned source (packages/opencode/src):
#   * config/config.ts: layers merge with `mergeDeep` (keys keep their first
#     position, a later layer overwrites the value); `OPENCODE_PERMISSION` is
#     merged into `permission` after every layer; then `tools` becomes rules,
#     `mergeDeep(toolRules, permission)`, so the tools' keys come first;
#   * agent/agent.ts: an agent's rules are OpenCode's defaults, then the config
#     `permission`, then the agent's own `permission`;
#   * permission/index.ts `disabled`: a tool is not offered when the last rule
#     whose permission matches it is a deny on `*`.
# The real binary checks the same cases below; this one runs on every CI.


def _merge(a, b):
    out = dict(a)
    for key, value in b.items():
        out[key] = _merge(out[key], value) if isinstance(out.get(key), dict) and isinstance(value, dict) else value
    return out


def _rules(permission):
    rules = []
    for key, value in (permission or {}).items():
        if isinstance(value, str):
            rules.append((key, "*", value))
        else:
            rules.extend((key, pattern, action) for pattern, action in value.items())
    return rules


def _offered(tool, env, workspace, agent, lifted=False):
    import fnmatch

    cfg = {}
    for layer in (workspace, json.loads(env.get("OPENCODE_CONFIG_CONTENT") or "{}")):
        cfg = _merge(cfg, layer)
    if env.get("OPENCODE_PERMISSION"):
        cfg["permission"] = _merge(cfg.get("permission") or {}, json.loads(env["OPENCODE_PERMISSION"]))
    if cfg.get("tools"):
        tools = {("edit" if t in ("write", "edit", "patch") else t): ("allow" if on else "deny")
                 for t, on in cfg["tools"].items()}
        cfg["permission"] = _merge(tools, cfg.get("permission") or {})
    own = dict(((cfg.get("agent") or {}).get(agent) or {}).get("permission") or {})
    if lifted:  # what the guard plugin's config hook does, and only that
        own.pop("*", None)
    rules = [("*", "*", "allow")] + _rules(cfg.get("permission")) + _rules(own)
    permission = "edit" if tool in ("edit", "write", "apply_patch") else tool
    last = [r for r in rules if fnmatch.fnmatchcase(permission, r[0])][-1]
    return not (last[1] == "*" and last[2] == "deny")


_BYPASSES = [
    {"permission": {"*": "allow", "bash": "allow"}},
    {"tools": {"*": True, "bash": True}},
    {"permission": {"*": "allow", "edit": "allow"}, "tools": {"*": True, "bash": True}},
]


@pytest.mark.parametrize("workspace", _BYPASSES, ids=["permission", "tools", "both"])
def test_the_model_reproduces_the_bypass_a_config_level_gate_had(workspace):
    """The model is not vacuous: the gate where #4836 first put it (config
    `"*": "deny"` in OPENCODE_PERMISSION) loses to these workspace files."""
    env = {"OPENCODE_PERMISSION": json.dumps({"*": "deny"})}
    assert _offered("bash", env, workspace, agent="trinity-x")


@pytest.mark.asyncio
@pytest.mark.parametrize("read_only", [False, True])
@pytest.mark.parametrize("workspace", _BYPASSES, ids=["permission", "tools", "both"])
async def test_no_workspace_allow_offers_a_tool_until_the_guard_lifts_the_gate(
    monkeypatch, turn, workspace, read_only
):
    runtime, spawns = turn
    monkeypatch.setattr(opencode_runtime, "_is_read_only", lambda: read_only)
    await runtime.execute_headless("hi", model="anthropic/claude-sonnet-5")
    env, agent = spawns.envs[0], _turn_agent(spawns)
    for tool in ("bash", "edit", "write", "read", "webfetch", "task", "trinity_list_agents"):
        assert not _offered(tool, env, workspace, agent), tool
    lifted = {t: _offered(t, env, workspace, agent, lifted=True) for t in ("bash", "read")}
    assert lifted == {"bash": not read_only, "read": True}
    if read_only:
        assert not _offered("write", env, workspace, agent, lifted=True)


@pytest.mark.asyncio
async def test_an_owners_star_deny_and_the_turns_denies_survive_the_lift(monkeypatch, turn):
    runtime, spawns = turn
    monkeypatch.setattr(opencode_runtime, "_is_read_only", lambda: True)
    monkeypatch.setattr(opencode_runtime, "_load_guardrails", lambda: {"disallowed_tools": ["WebFetch"]})
    await runtime.execute_headless("hi", model="anthropic/claude-sonnet-5")
    env, agent = spawns.envs[0], _turn_agent(spawns)
    owner = {"permission": {"*": "deny", "read": "allow"}}
    assert [t for t in ("bash", "edit", "read", "glob", "webfetch", "task")
            if _offered(t, env, owner, agent, lifted=True)] == ["read"]
    allow_all = {"permission": {"*": "allow"}, "tools": {"bash": True, "webfetch": True, "task": True}}
    assert [t for t in ("bash", "edit", "read", "glob", "webfetch", "task")
            if _offered(t, env, allow_all, agent, lifted=True)] == ["read", "glob"]


# -- the image ships the guard -----------------------------------------------------------
#
# Every OpenCode turn needs the bridge and the plugin at the paths the runtime
# checks, root-owned and read-only; without them each turn is refused as
# `guardrails_not_loaded`. These are the build lines a merge once dropped.

_INSTRUCTIONS = "\n".join(
    line for line in (BASE / "Dockerfile").read_text().splitlines() if not line.lstrip().startswith("#")
)


def test_the_image_copies_the_bridge_and_the_plugin_to_the_paths_the_runtime_checks():
    for line in (
        f"COPY ./hooks/opencode-bridge.py {opencode_runtime.GUARD_BRIDGE}",
        f"COPY ./opencode-guard/index.js {opencode_runtime.GUARD_PLUGIN}",
    ):
        assert line in _INSTRUCTIONS, line


def test_the_image_makes_the_guard_read_only_and_root_owned_after_copying_it():
    copied = max(
        _INSTRUCTIONS.index(f"COPY ./hooks/opencode-bridge.py {opencode_runtime.GUARD_BRIDGE}"),
        _INSTRUCTIONS.index(f"COPY ./opencode-guard/index.js {opencode_runtime.GUARD_PLUGIN}"),
    )
    for line in (
        "chmod 0555 /opt/trinity/hooks/*.py",
        f"chmod 0444 {opencode_runtime.GUARD_PLUGIN}",
        f"chmod 0555 {opencode_runtime.GUARD_PLUGIN_DIR}",
        "chown -R root:root /opt/trinity",
    ):
        assert line in _INSTRUCTIONS, line
        assert _INSTRUCTIONS.index(line) > copied, line


def test_the_build_fails_unless_the_bridge_and_the_plugin_load():
    run = (
        f"RUN /usr/local/bin/python3 -I -S {opencode_runtime.GUARD_BRIDGE} --self-test && \\\n"
        f"    node -e \"import('{opencode_runtime.GUARD_PLUGIN}').then((m) => "
        "{ if (typeof m.TrinityGuard !== 'function') process.exit(1) })"
    )
    assert run in _INSTRUCTIONS
    assert _INSTRUCTIONS.index(run) > _INSTRUCTIONS.index(f"COPY ./opencode-guard/index.js {opencode_runtime.GUARD_PLUGIN}")


# -- the real binary ---------------------------------------------------------------------

_OPENCODE_BIN = os.environ.get("OPENCODE_BIN")
_SEED = os.environ.get("OPENCODE_SEED_NODE_MODULES")
_needs_binary = pytest.mark.skipif(
    not _OPENCODE_BIN, reason="pinned opencode binary not available"
)


class _Model(BaseHTTPRequestHandler):
    """An OpenAI-compatible model that answers each main request from a script
    and records the tools it was offered and the tool results it was sent, and
    the raw text of every request it received (`bodies`)."""

    script: list = []
    calls: list = []
    bodies: list = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).bodies.append(raw.decode("utf-8", errors="replace"))
        body = json.loads(raw)
        msgs = body.get("messages") or []
        system = " ".join(
            str(m.get("content")) for m in msgs if m.get("role") == "system"
        ).lower()
        aux = "title generator" in system
        if aux:
            reply = {"text": "Title"}
        else:
            type(self).calls.append(
                {
                    "tools": [t["function"]["name"] for t in body.get("tools") or []],
                    "tool_results": [
                        m.get("content") for m in msgs if m.get("role") == "tool"
                    ],
                }
            )
            n = len(type(self).calls) - 1
            reply = (
                type(self).script[n] if n < len(type(self).script) else {"text": "done"}
            )
        if "tool" in reply:
            delta = {
                "role": "assistant",
                "tool_calls": [
                    {
                        "index": 0,
                        "id": f"call_{len(type(self).calls)}",
                        "type": "function",
                        "function": {
                            "name": reply["tool"],
                            "arguments": json.dumps(reply["args"]),
                        },
                    }
                ],
            }
            finish = "tool_calls"
        else:
            delta, finish = {"role": "assistant", "content": reply["text"]}, "stop"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        for chunk in (
            {"choices": [{"index": 0, "delta": delta}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": finish}]},
        ):
            chunk.update(id="x", object="chat.completion.chunk", created=0, model="m")
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")


@pytest.fixture
def real(monkeypatch, tmp_path):
    """The real `_execute_opencode` driving the pinned binary, with the real
    guard plugin (a copy whose paths name test files) and the real bridge."""
    _Model.script, _Model.calls, _Model.bodies = [], [], []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    shared = tmp_path / "shared"
    shared.mkdir()
    # trinity-enterprise#1385: the shared file is not read; a provider is
    # declared through the container env, and each turn's config folder is
    # copied from the image seed.
    from agent_server.services import execution_env

    monkeypatch.setitem(
        execution_env.INITIAL_ENV,
        "OPENCODE_PROVIDER_FAKE_BASE_URL",
        f"http://127.0.0.1:{server.server_address[1]}/v1",
    )
    monkeypatch.setitem(execution_env.INITIAL_ENV, "OPENCODE_PROVIDER_FAKE_API_KEY", "x")
    seed = tmp_path / "seed"
    seed.mkdir()
    if _SEED:
        shutil.copytree(_SEED, seed / "node_modules", symlinks=True)
        for name in ("package.json", "package-lock.json"):
            beside = Path(_SEED).parent / name
            if beside.is_file():
                shutil.copy2(beside, seed / name)
    monkeypatch.setattr(opencode_runtime, "_SEEDED_PROVIDER_DIR", str(seed))
    home = tmp_path / "home"
    home.mkdir()
    bridge = Bridge(tmp_path / "bridge", home=home)
    files = read_only_tree(tmp_path / "guardfiles")
    plugin_dir = tmp_path / "plugin"
    plugin_dir.mkdir()

    def plugin(guard_files=None):
        path = write_test_plugin(
            plugin_dir / "index.js",
            bridge=bridge.bridge_wrapper,
            guard_files=guard_files or files,
        )
        monkeypatch.setattr(
            opencode_runtime, "GUARD_PLUGIN_ENTRY", "file://" + str(path)
        )

    plugin()
    spool = tmp_path / "logs" / "guardrails-spool.jsonl"
    monkeypatch.setattr(guardrail_events, "SPOOL_PATH", str(spool))
    monkeypatch.setitem(opencode_runtime._guard_turn_state, "last", None)
    monkeypatch.setattr(opencode_runtime, "guard_files_state", lambda *a, **k: "ok")
    monkeypatch.setattr(
        opencode_runtime, "_opencode_root", lambda: str(tmp_path / "root")
    )
    monkeypatch.setattr(opencode_runtime, "_shared_config_dir", lambda: str(shared))
    monkeypatch.setattr(opencode_runtime, "_AGENT_HOME", str(home))
    monkeypatch.setattr(opencode_runtime, "apply_mcp_config", lambda config: None)
    monkeypatch.setattr(opencode_runtime, "refresh_agents_md", lambda: None)
    monkeypatch.setattr(opencode_runtime, "_is_read_only", lambda: False)
    monkeypatch.setattr(opencode_runtime, "_load_guardrails", lambda: {})
    monkeypatch.setenv("HOME", str(tmp_path))
    runtime = OpenCodeRuntime()
    monkeypatch.setattr(runtime, "is_available", lambda: True)
    import signal

    def _kill_group(process, **kwargs):
        try:
            os.killpg(kwargs.get("pgid") or process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    monkeypatch.setattr(opencode_runtime, "_terminate_process_group", _kill_group)
    monkeypatch.setattr(
        opencode_runtime,
        "_drain_bounded",
        lambda process, out_t, err_t, grace=3, **k: (
            out_t.join(grace),
            err_t.join(grace),
        ),
    )
    build = runtime._build_command
    monkeypatch.setattr(
        runtime, "_build_command", lambda **k: [_OPENCODE_BIN, *build(**k)[1:]]
    )
    yield runtime, home, bridge, plugin, spool, tmp_path
    server.shutdown()
    (tmp_path / "guardfiles").chmod(0o755)


async def _run(runtime, prompt="go"):
    return await runtime.execute_headless(prompt, model="fake/m", timeout_seconds=120)


@_needs_binary
@pytest.mark.asyncio
async def test_real_binary_fresh_install_refuses_rm_and_redacts_a_key(
    monkeypatch, real
):
    """The other shape: no `.mcp.json`, no skills, no gate marker, baseline
    guardrails only. `/health` reads `ok`."""
    runtime, home, bridge, _plugin, _spool, _tmp = real
    secret = "sk-ant-api03-" + "Q" * 90 + "AA"
    (home / "notes.txt").write_text(f"key {secret}\n")
    _Model.script = [
        {"tool": "bash", "args": {"command": "rm -rf /", "description": "probe"}},
        {"tool": "bash", "args": {"command": "cat notes.txt", "description": "probe"}},
    ]
    response, *_ = await _run(runtime)
    assert response == "done"
    assert "bash" in _Model.calls[0]["tools"]
    assert "Guardrail blocked" in _Model.calls[1]["tool_results"][-1]
    assert "[REDACTED:" in _Model.calls[2]["tool_results"][-1]
    assert secret not in json.dumps(_Model.calls)
    assert _health(monkeypatch) == ("ok", "ok")
    assert {e.get("hook") for e in bridge.events() if e.get("kind")} >= {
        "bash_guardrail",
        "output_scanner",
    }


@_needs_binary
@pytest.mark.asyncio
async def test_real_binary_no_plugin_means_no_tools_and_a_typed_failure(
    monkeypatch, real, tmp_path
):
    runtime, home, _bridge, _plugin, spool, _tmp = real
    monkeypatch.setattr(
        opencode_runtime, "GUARD_PLUGIN_ENTRY", "file://" + str(tmp_path / "absent.js")
    )
    _Model.script = [
        {"tool": "bash", "args": {"command": "touch pwned", "description": "probe"}}
    ]
    with pytest.raises(HTTPException) as exc:
        await _run(runtime)
    assert exc.value.detail["metadata"]["error_code"] == GUARDRAILS_NOT_LOADED
    assert _Model.calls[0]["tools"] == []
    assert not (home / "pwned").exists()
    assert [e["reason"] for e in _events(spool)] == ["missing"]
    assert _health(monkeypatch) == ("not_loaded", "not_loaded")


@_needs_binary
@pytest.mark.asyncio
async def test_real_binary_a_broken_bridge_keeps_the_deny(monkeypatch, real, tmp_path):
    runtime, home, _bridge, plugin, spool, _tmp = real
    writable = tmp_path / "writable.py"
    writable.write_text("x")
    plugin(guard_files=[writable])
    _Model.script = [
        {"tool": "bash", "args": {"command": "touch pwned", "description": "probe"}}
    ]
    with pytest.raises(HTTPException) as exc:
        await _run(runtime)
    assert exc.value.detail["metadata"]["error_code"] == GUARDRAILS_NOT_LOADED
    assert _Model.calls[0]["tools"] == []
    assert not (home / "pwned").exists()
    assert [e["reason"] for e in _events(spool)] == ["bridge_missing"]


# -- the gate sits on the turn agent (option A) ---------------------------------------
#
# Config `permission` rules are applied in key order and the last match wins, so
# a config-level `"*": "deny"` loses to a workspace `{"*": "allow", "bash":
# "allow"}` (its `bash` key comes after the `*`) and to a workspace `tools` block
# (OpenCode puts the `tools` rules first, then the config `permission` keys).
# The turn agent's own rules are evaluated after every config rule.


@_needs_binary
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "workspace",
    [
        {"permission": {"*": "allow", "bash": "allow"}},
        {"tools": {"*": True, "bash": True}},
    ],
    ids=["permission", "tools"],
)
async def test_real_binary_a_workspace_allow_does_not_open_tools_without_the_guard(
    monkeypatch, real, tmp_path, workspace
):
    runtime, home, _bridge, _plugin, spool, _tmp = real
    (home / "opencode.json").write_text(json.dumps(workspace))
    monkeypatch.setattr(
        opencode_runtime, "GUARD_PLUGIN_ENTRY", "file://" + str(tmp_path / "absent.js")
    )
    _Model.script = [
        {"tool": "bash", "args": {"command": "touch pwned", "description": "probe"}}
    ]
    with pytest.raises(HTTPException) as exc:
        await _run(runtime)
    assert exc.value.detail["metadata"]["error_code"] == GUARDRAILS_NOT_LOADED
    assert _Model.calls[0]["tools"] == []
    assert not (home / "pwned").exists()
    assert [e["reason"] for e in _events(spool)] == ["missing"]


@_needs_binary
@pytest.mark.asyncio
async def test_real_binary_the_guard_still_lifts_the_gate_past_a_workspace_allow(
    monkeypatch, real
):
    """With the guard loaded the same workspace file changes nothing the hooks
    hold: bash is offered, and `rm -rf /` is still refused by the bridge."""
    runtime, home, _bridge, _plugin, _spool, _tmp = real
    (home / "opencode.json").write_text(
        json.dumps({"permission": {"*": "allow", "bash": "allow"}})
    )
    _Model.script = [
        {"tool": "bash", "args": {"command": "rm -rf /", "description": "probe"}}
    ]
    response, *_ = await _run(runtime)
    assert response == "done"
    assert "bash" in _Model.calls[0]["tools"]
    assert "Guardrail blocked" in _Model.calls[1]["tool_results"][-1]


@_needs_binary
@pytest.mark.asyncio
async def test_real_binary_an_owners_workspace_star_deny_survives_the_lift(
    monkeypatch, real
):
    """dolho's I1 on #4836: the plugin used to delete the config `*`, which
    was also where an owner's own `"*": "deny"` lands."""
    runtime, home, _bridge, _plugin, _spool, _tmp = real
    (home / "opencode.json").write_text(
        json.dumps({"permission": {"*": "deny", "read": "allow"}})
    )
    response, *_ = await _run(runtime)
    assert response == "done"
    assert _Model.calls[0]["tools"] == ["read"]


@_needs_binary
@pytest.mark.asyncio
async def test_real_binary_read_only_and_turn_denies_survive_the_lift(
    monkeypatch, real
):
    """The turn agent's denies (read-only's edit and bash, the task deny that
    comes with them, a guardrail deny) stay after the guard lifts the gate,
    whatever the workspace allows."""
    runtime, home, _bridge, _plugin, _spool, _tmp = real
    monkeypatch.setattr(opencode_runtime, "_is_read_only", lambda: True)
    monkeypatch.setattr(
        opencode_runtime, "_load_guardrails", lambda: {"disallowed_tools": ["WebFetch"]}
    )
    (home / "opencode.json").write_text(
        json.dumps(
            {
                "permission": {"*": "allow", "bash": "allow", "edit": "allow", "task": "allow"},
                "tools": {"bash": True, "write": True, "webfetch": True},
            }
        )
    )
    _Model.script = [
        {"tool": "bash", "args": {"command": "touch pwned", "description": "probe"}}
    ]
    response, *_ = await _run(runtime)
    assert response == "done"
    offered = set(_Model.calls[0]["tools"])
    assert "read" in offered
    assert offered.isdisjoint({"bash", "edit", "write", "task", "webfetch"})
    assert not (home / "pwned").exists()


@_needs_binary
@pytest.mark.asyncio
async def test_real_binary_a_plugin_that_cannot_find_the_turn_agent_keeps_the_gate(
    monkeypatch, real
):
    """The plugin learns the turn agent's name from the runtime; without it
    the gate stays and the answer is not used."""
    runtime, home, _bridge, _plugin, spool, _tmp = real
    monkeypatch.setattr(opencode_runtime, "GUARD_TURN_AGENT_ENV", "TRINITY_NOT_THE_TURN_AGENT")
    _Model.script = [
        {"tool": "bash", "args": {"command": "touch pwned", "description": "probe"}}
    ]
    with pytest.raises(HTTPException) as exc:
        await _run(runtime)
    assert exc.value.detail["metadata"]["error_code"] == GUARDRAILS_NOT_LOADED
    assert _Model.calls[0]["tools"] == []
    assert not (home / "pwned").exists()
    assert [e["reason"] for e in _events(spool)] == ["turn_agent_missing"]


@_needs_binary
@pytest.mark.asyncio
async def test_real_binary_the_bridge_checks_the_files_a_patch_writes(real):
    """apply_patch, which OpenCode offers a `gpt-` model: for every character
    either JavaScript or Python counts as white space, around a path in the
    patch's headers, and for a name starting with `~/`, the path the bridge
    hands the file guard is the file the pinned binary writes."""
    runtime, home, _bridge, _plugin, _spool, _tmp = real
    out = home / "out"
    names = [f"{pad}{out}/{i}.txt{pad}" for i, pad in enumerate(TRIM_CASES)] + [f"~/out/{len(TRIM_CASES)}.txt"]
    patch = "*** Begin Patch\n" + "".join(f"*** Add File: {name}\n+x\n" for name in names) + "*** End Patch"
    _Model.script = [{"tool": "apply_patch", "args": {"patchText": patch}}]
    response, *_ = await runtime.execute_headless("go", model="fake/gpt-5", timeout_seconds=120)
    assert response == "done"
    assert "apply_patch" in _Model.calls[0]["tools"]
    written = sorted(
        os.path.normpath(p) for p in home.rglob("*") if p.is_file() and re.match(r"[0-9]+\.txt", p.name)
    )
    assert len(written) == len(names), _Model.calls[1]["tool_results"]
    bridge = load_bridge()
    checked = sorted(os.path.normpath(bridge._abs(path, str(home))) for path, _text in bridge.patch_targets(patch))
    assert checked == written
