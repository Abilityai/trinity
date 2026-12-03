"""No guard, no tools from Trinity's settings: the OpenCode guard's liveness
(trinity-enterprise#1382).

Target: `agent_server/services/opencode_runtime.py`. Every OpenCode turn starts
with `OPENCODE_PERMISSION` `"*": "deny"`, so Trinity's settings offer the model
no tool; only
the guard plugin, finding its bridge's files intact, lifts that one rule. A
turn whose bridge is broken is refused before the spawn, and a turn whose
plugin left no marker for THIS attempt's nonce ends with
`guardrails_not_loaded`, one `opencode_guard` event and `/health` `not_loaded`,
whatever the model answered.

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
    Bridge,
    read_only_tree,
    write_test_plugin,
)
from agent_server import guardrail_events  # noqa: E402
from agent_server.services import opencode_runtime  # noqa: E402
from agent_server.services.opencode_runtime import (  # noqa: E402
    GUARD_NONCE_ENV,
    GUARD_PLUGIN_ENTRY,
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
    replay, the last re-using the FIRST spawn's nonce)."""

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
            state = "bridge_missing" if spawns.marker == "bridge_missing" else "loaded"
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


@pytest.mark.asyncio
@pytest.mark.parametrize("read_only", [False, True])
async def test_every_turn_starts_with_the_star_deny(monkeypatch, turn, read_only):
    runtime, spawns = turn
    monkeypatch.setattr(opencode_runtime, "_is_read_only", lambda: read_only)
    await runtime.execute_headless("hi", model="anthropic/claude-sonnet-5")
    permission = json.loads(spawns.envs[0]["OPENCODE_PERMISSION"])
    expected = (
        {"*": "deny", "edit": "deny", "bash": "deny"} if read_only else {"*": "deny"}
    )
    assert permission == expected
    assert "--auto" in spawns.argv[0]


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


def test_the_failure_is_one_no_delivery_path_redelivers():
    """A 502 is retried by the backend (#678 reader race) and a 503 is AUTH
    (SUB-003 switches subscriptions); 429/504 are retried too. The code rides
    in `metadata`: the pull boundary rejects an `error_code` outside its
    taxonomy, and a rejected result expires its lease and is delivered again."""
    from agent_server.services import pull_worker, result_callback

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


# -- the real binary ---------------------------------------------------------------------

_OPENCODE_BIN = os.environ.get("OPENCODE_BIN")
_SEED = os.environ.get("OPENCODE_SEED_NODE_MODULES")
_needs_binary = pytest.mark.skipif(
    not _OPENCODE_BIN, reason="pinned opencode binary not available"
)


class _Model(BaseHTTPRequestHandler):
    """An OpenAI-compatible model that answers each main request from a script
    and records the tools it was offered and the tool results it was sent."""

    script: list = []
    calls: list = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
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
    _Model.script, _Model.calls = [], []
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
