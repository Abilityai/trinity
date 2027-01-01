"""OpenCode turns on the pinned binary (abilityai/trinity-enterprise#1387).

Every test here runs the real ``opencode`` release the base image pins, through
the runtime's own ``_execute_opencode``, against a local fake model on
127.0.0.1: no network, no model key, no cost. They prove what a stubbed
subprocess cannot:

* a chat turn, a headless (scheduled) turn and a playbook call each complete,
  and the turn reports the tokens and cost OpenCode itself counted;
* a chat turn resumes its own session;
* a model that never answers, or stops answering half way, ends the turn as a
  504 inside the turn's budget, never as a success;
* a turn in a git workspace does not copy the workspace into OpenCode's own
  state before the model is called (the silent window before the first
  output grew with the workspace's untracked files; measured at 2.3 s for an
  empty workspace and 34-99 s for 50,000 small untracked files).
* a new session makes no model call beyond the turn's own (OpenCode named
  each new session with a call of its own, on a model the owner did not
  choose, outside the turn's reported cost).

Skipped, with the reason, only when the binary is absent. With
``TRINITY_REQUIRE_OPENCODE_BIN=1`` (set where CI installs the binary) an absent
binary, or one of another version than the image pins, fails instead, so a job
meant to run these cannot pass by skipping them. Point ``OPENCODE_BIN`` at the
binary, or put it on ``PATH``.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

# conftest wires the real docker/base-image/agent_server as `agent_server`.
from agent_server.services import execution_env, opencode_runtime
from agent_server.services.opencode_runtime import (
    STALL_RETRY_MARKER,
    OpenCodeRuntime,
)
from agent_server.state import agent_state
from fastapi import HTTPException

_REPO = Path(__file__).resolve().parents[2]
_DOCKERFILE = _REPO / "docker" / "base-image" / "Dockerfile"
_BIN = os.environ.get("OPENCODE_BIN") or shutil.which("opencode")
_REQUIRED = os.environ.get("TRINITY_REQUIRE_OPENCODE_BIN", "").strip().lower() in (
    "1",
    "true",
    "yes",
)


def _pinned_version() -> str:
    match = re.search(
        r"^ARG OPENCODE_VERSION=(\S+)$", _DOCKERFILE.read_text(), re.MULTILINE
    )
    assert match, "the base image no longer declares ARG OPENCODE_VERSION"
    return match.group(1)


@pytest.fixture
def opencode_bin() -> str:
    if not _BIN:
        if _REQUIRED:
            pytest.fail(
                "TRINITY_REQUIRE_OPENCODE_BIN is set but no opencode binary was found"
            )
        pytest.skip("the pinned opencode binary is not installed (set OPENCODE_BIN)")
    return _BIN


def test_the_binary_is_the_release_the_image_pins(opencode_bin):
    out = subprocess.run(
        [opencode_bin, "--version"], capture_output=True, text=True, timeout=60, check=True
    )
    assert out.stdout.strip().splitlines()[-1] == _pinned_version()


# -- the fake model ------------------------------------------------------------


class _Model(BaseHTTPRequestHandler):
    """An OpenAI-compatible chat endpoint. ``mode``:

    * ``answer``: streams ``reply`` and stops, with a usage block;
    * ``silent``: accepts the request and never answers;
    * ``stalls``: starts the answer, then sends nothing more.
    """

    mode = "answer"
    reply = "ok"
    # #5383: seconds to wait before answering a request whose body holds the key.
    delays: ClassVar[dict] = {}
    requests: ClassVar[list] = []
    release = threading.Event()

    def log_message(self, *args):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append(body)
        for key, seconds in type(self).delays.items():
            if key in json.dumps(body):
                time.sleep(seconds)
        if type(self).mode == "silent":
            type(self).release.wait(120)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        first = {
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": type(self).reply},
                }
            ]
        }
        last = {
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": 1200,
                "completion_tokens": 7,
                "total_tokens": 1207,
            },
        }
        for n, chunk in enumerate((first, last)):
            chunk.update(id="x", object="chat.completion.chunk", created=0, model="m")
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
            self.wfile.flush()
            if n == 0 and type(self).mode == "stalls":
                type(self).release.wait(120)
                return
        self.wfile.write(b"data: [DONE]\n\n")


@pytest.fixture
def model():
    _Model.mode, _Model.reply, _Model.requests, _Model.delays = "answer", "ok", [], {}
    _Model.release = threading.Event()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield _Model, server
    _Model.release.set()
    server.shutdown()


@pytest.fixture
def runtime(monkeypatch, tmp_path, opencode_bin, model):
    """The runtime's real turn path, driving the binary at the fake model."""
    _cls, server = model
    from agent_server.services import turn_scope

    monkeypatch.setitem(
        execution_env.INITIAL_ENV,
        "OPENCODE_PROVIDER_FAKE_BASE_URL",
        f"http://127.0.0.1:{server.server_address[1]}/v1",
    )
    monkeypatch.setitem(
        execution_env.INITIAL_ENV, "OPENCODE_PROVIDER_FAKE_API_KEY", "x"
    )
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "root"
    monkeypatch.setattr(opencode_runtime, "_opencode_root", lambda: str(root))
    monkeypatch.setattr(
        opencode_runtime, "_shared_config_dir", lambda: str(tmp_path / "shared")
    )
    monkeypatch.setattr(opencode_runtime, "_AGENT_HOME", str(home))
    monkeypatch.setattr(opencode_runtime, "apply_mcp_config", lambda config: None)
    monkeypatch.setattr(opencode_runtime, "refresh_agents_md", lambda: None)
    monkeypatch.setattr(
        opencode_runtime, "_load_guardrails", lambda: {"execution_timeout_sec": 90}
    )
    monkeypatch.setattr(
        opencode_runtime, "_READ_ONLY_CONFIG", tmp_path / "no-read-only.json"
    )
    monkeypatch.setattr(
        opencode_runtime, "_ROOT_READ_ONLY_CONFIG", tmp_path / "no-root-read-only.json"
    )

    async def _owner(*_args, **_kwargs):
        return None

    monkeypatch.setattr(turn_scope, "require_owner_tier", _owner)
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in (
        "current_model",
        "opencode_chat_session_id",
        "opencode_chat_session_model",
    ):
        monkeypatch.setattr(agent_state, name, None, raising=False)
    monkeypatch.setattr(agent_state, "session_started", False, raising=False)

    # End only the child's own process group: the production sweep also looks
    # for the execution tag across the container, which here would reach the
    # test runner's siblings.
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
    rt = OpenCodeRuntime()
    monkeypatch.setattr(rt, "is_available", lambda: True)
    build = rt._build_command
    # The spawn env carries the container's PATH, not the test's.
    monkeypatch.setattr(
        rt, "_build_command", lambda **k: [opencode_bin, *build(**k)[1:]]
    )
    return rt, home, root


def _turn_requests(requests: list) -> list:
    """The turn's own model calls, leaving out a session-title call (none is
    made: test_a_new_session_makes_no_model_call_beyond_the_turn)."""
    return [r for r in requests if "title generator" not in json.dumps(r.get("messages", [])[:1])]


def _user_text(request: dict) -> str:
    parts = []
    for message in request.get("messages", []):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, list):
            content = " ".join(
                c.get("text", "") for c in content if isinstance(c, dict)
            )
        parts.append(str(content))
    return "\n".join(parts)


# -- the three kinds of turn ---------------------------------------------------


@pytest.mark.asyncio
async def test_a_headless_turn_answers_and_reports_what_opencode_counted(
    runtime, model
):
    rt, _home, _root = runtime
    response, _log, metadata, session_id = await rt.execute_headless(
        "Reply with ok", model="fake/m", timeout_seconds=90
    )
    assert response == "ok"
    assert session_id and session_id.startswith("ses_")
    assert metadata.input_tokens == 1200 and metadata.output_tokens == 7
    # A provider with no price list costs nothing; the figure is still
    # OpenCode's own, never left unset.
    assert metadata.cost_usd == 0.0
    assert metadata.stall_retries == 0
    assert "Reply with ok" in _user_text(_turn_requests(model[0].requests)[-1])


@pytest.mark.asyncio
async def test_a_chat_turn_resumes_its_own_session(runtime, model):
    rt, _home, _root = runtime
    await rt.execute("Remember the word heron.", model="fake/m", continue_session=False)
    first = agent_state.opencode_chat_session_id
    assert first and first.startswith("ses_")
    response, _log, _metadata, _raw = await rt.execute(
        "Which word?", model="fake/m", continue_session=True
    )
    assert response == "ok"
    assert agent_state.opencode_chat_session_id == first
    text = _user_text(_turn_requests(model[0].requests)[-1])
    assert "heron" in text and "Which word?" in text


@pytest.mark.asyncio
async def test_a_playbook_call_runs_the_skill_as_written(runtime, model):
    rt, home, _root = runtime
    skill = home / ".claude" / "skills" / "ping"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\ndescription: answer the ping\n---\nReply with exactly the word: pong. Topic: $ARGUMENTS\n"
    )
    model[0].reply = "pong"
    response, _log, _metadata, _sid = await rt.execute_headless(
        "/ping weather", model="fake/m", timeout_seconds=90
    )
    assert response == "pong"
    text = _user_text(_turn_requests(model[0].requests)[-1])
    assert "Reply with exactly the word: pong. Topic: weather" in text


# -- only the model calls the owner chose --------------------------------------


def _title_requests(requests: list) -> list:
    return [r for r in requests if "title generator" in json.dumps(r.get("messages", []))]


@pytest.mark.asyncio
async def test_a_new_session_makes_no_model_call_beyond_the_turn(runtime, model):
    """OpenCode names each new session with a call of its own, on the
    provider's small model (``claude-haiku-4-5`` on Anthropic), whose tokens
    and cost the turn does not report. A new chat session, a headless turn and
    a playbook call each make exactly the one call the turn needs."""
    rt, home, _root = runtime
    skill = home / ".claude" / "skills" / "ping"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("Reply with exactly the word: pong.\n")
    await rt.execute("Reply with ok", model="fake/m", continue_session=False)
    await rt.execute_headless("Reply with ok", model="fake/m", timeout_seconds=90)
    await rt.execute_headless("/ping", model="fake/m", timeout_seconds=90)
    requests = model[0].requests
    assert _title_requests(requests) == []
    assert len(requests) == 3, [_user_text(r)[:60] for r in requests]


# -- a turn that never reads healthy while doing nothing -----------------------


@pytest.mark.asyncio
async def test_a_model_that_never_answers_ends_as_a_504_within_the_window(
    runtime, model, monkeypatch
):
    rt, _home, _root = runtime
    model[0].mode = "silent"
    monkeypatch.setenv("OPENCODE_STALL_TIMEOUT_SEC", "8")
    monkeypatch.setenv("OPENCODE_STALL_RETRIES", "1")
    started = time.monotonic()
    with pytest.raises(HTTPException) as exc:
        await rt.execute_headless("Reply with ok", model="fake/m", timeout_seconds=120)
    elapsed = time.monotonic() - started
    assert exc.value.status_code == 504
    assert STALL_RETRY_MARKER in str(exc.value.detail)
    # Two windows of 8 s and the relaunch, far inside the 120 s budget.
    assert elapsed < 60, elapsed
    # One model call per attempt: the first and the one relaunch.
    assert len(_turn_requests(model[0].requests)) == 2


@pytest.mark.asyncio
async def test_a_model_that_stops_half_way_ends_as_a_504_at_the_turn_budget(
    runtime, model
):
    rt, _home, _root = runtime
    model[0].mode = "stalls"
    started = time.monotonic()
    with pytest.raises(HTTPException) as exc:
        await rt.execute_headless("Reply with ok", model="fake/m", timeout_seconds=20)
    assert exc.value.status_code == 504
    assert time.monotonic() - started < 45


# -- the silent window before the first output ---------------------------------


def _git_workspace(home: Path, untracked: int) -> None:
    env = dict(
        os.environ,
        GIT_AUTHOR_NAME="t",
        GIT_AUTHOR_EMAIL="t@example.com",
        GIT_COMMITTER_NAME="t",
        GIT_COMMITTER_EMAIL="t@example.com",
    )
    (home / "CLAUDE.md").write_text("# agent\n")
    for n in range(untracked):
        (home / f"note-{n:04d}.md").write_text(f"note {n}\n" * 20)
    for args in (["init", "-q"], ["add", "CLAUDE.md"], ["commit", "-qm", "init"]):
        subprocess.run(
            ["git", "-C", str(home), *args], check=True, env=env, capture_output=True
        )


def _git_stores(top: Path, *, besides: Path) -> list:
    """Every git object store under ``top`` other than ``besides``: OpenCode's
    snapshot store is one, wherever a release puts it."""
    return sorted(
        str(head.parent.relative_to(top))
        for head in top.rglob("HEAD")
        if (head.parent / "objects").is_dir() and head.parent != besides
    )


async def _turn_in_a_git_workspace(rt, home) -> None:
    _git_workspace(home, untracked=200)
    response, _log, _metadata, _sid = await rt.execute_headless(
        "Reply with ok", model="fake/m", timeout_seconds=90
    )
    assert response == "ok"


@pytest.mark.asyncio
async def test_a_turn_does_not_copy_the_workspace_into_opencode_state(
    runtime, model, tmp_path
):
    """OpenCode's own snapshots hash and store every untracked workspace file
    before the first model call and after every step. Trinity never reads
    them, and they made the silent window before a turn's first output grow
    with the workspace. No snapshot store is written anywhere: not in
    OpenCode's state folder, nor anywhere else the turn could write."""
    rt, home, _root = runtime
    await _turn_in_a_git_workspace(rt, home)
    assert _git_stores(tmp_path, besides=home / ".git") == []


@pytest.mark.asyncio
async def test_the_store_check_finds_a_snapshot_store_when_snapshots_are_on(
    runtime, model, tmp_path, monkeypatch
):
    """The control for the test above: the same turn with snapshots on writes
    a store, and the check finds it, so an empty result there is not a check
    that looks in the wrong place."""
    rt, home, _root = runtime
    content = opencode_runtime.top_layer_content

    def _snapshots_on(**kwargs):
        layer = json.loads(content(**kwargs))
        layer["snapshot"] = True
        return json.dumps(layer)

    monkeypatch.setattr(opencode_runtime, "top_layer_content", _snapshots_on)
    await _turn_in_a_git_workspace(rt, home)
    assert _git_stores(tmp_path, besides=home / ".git") != []


# -- two turns at once (#5383) --------------------------------------------------


@pytest.mark.asyncio
async def test_two_turns_at_once_in_one_home_both_finish(runtime, model, monkeypatch):
    """A second task arrives while the first is still waiting on its model (a
    delegation's wake beside the caller's run). Both finish, in one home, and
    neither is ended by the no-step watchdog or retried. Measured on the pinned
    binary in a Linux container with the image's provider seed: 14 of 14 runs
    finished; without the seed OpenCode installs its plugin as the turn starts
    and the first turn hung (trinity-enterprise#1387), which is why the CI job
    installs the seed."""
    rt, _home, _root = runtime
    model[0].delays = {"first task": 5}
    monkeypatch.setenv("OPENCODE_STALL_TIMEOUT_SEC", "40")
    monkeypatch.setenv("OPENCODE_STALL_RETRIES", "0")

    async def turn(text, after):
        await asyncio.sleep(after)
        return await rt.execute_headless(
            f"Reply with ok. {text}", model="fake/m", timeout_seconds=90,
            execution_id=text.replace(" ", "-"),
        )

    started = time.monotonic()
    first, second = await asyncio.gather(turn("first task", 0), turn("second task", 1.5))
    elapsed = time.monotonic() - started
    for response, _log, metadata, session_id in (first, second):
        assert response == "ok"
        assert metadata.stall_retries == 0
        assert session_id and session_id.startswith("ses_")
    assert first[3] != second[3]
    # The first waits 5 s on its model; neither came near the 40 s window.
    assert elapsed < 30, elapsed


# -- the Trinity MCP entry sends the turn's execution id (#5459) ---------------


class _McpEndpoint(BaseHTTPRequestHandler):
    """A minimal streamable-HTTP MCP server that records each request's headers
    and path.
    It answers ``initialize`` and ``tools/list`` (no tools) and never 401s, so
    OpenCode starts no OAuth discovery."""

    headers_seen: ClassVar[list] = []

    def log_message(self, *args):
        pass

    def do_GET(self):  # no server-initiated stream
        self.send_response(405)
        self.end_headers()

    def do_DELETE(self):
        self.send_response(200)
        self.end_headers()

    def do_POST(self):
        type(self).headers_seen.append({k.lower(): v for k, v in self.headers.items()} | {":path": self.path})
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if "id" not in body:  # a notification
            self.send_response(202)
            self.end_headers()
            return
        if body.get("method") == "initialize":
            result = {
                "protocolVersion": body.get("params", {}).get("protocolVersion", "2025-03-26"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "probe", "version": "1.0.0"},
            }
        elif body.get("method") == "tools/list":
            result = {"tools": []}
        else:
            result = {}
        payload = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


@pytest.fixture
def trinity_mcp_entry(runtime, monkeypatch, tmp_path):
    """The agent's `.mcp.json` as its own writer makes it, pointed at a stand-in
    server. Yields the server's address."""
    from agent_server.services import opencode_mcp, trinity_mcp

    _McpEndpoint.headers_seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _McpEndpoint)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/mcp"
    mcp_home = tmp_path / "mcp-home"
    mcp_home.mkdir()
    monkeypatch.setattr(trinity_mcp, "Path", lambda _p: mcp_home)
    assert trinity_mcp._inject_claude_mcp(url, "trinity_mcp_probe")
    monkeypatch.setenv(opencode_mcp.ENV_MCP_CONFIG_PATH, str(mcp_home / ".mcp.json"))
    # The fixture stubs the translation out; these tests need the real one.
    monkeypatch.setattr(opencode_runtime, "apply_mcp_config", opencode_mcp.apply_mcp_config)
    yield url
    server.shutdown()


@pytest.mark.asyncio
async def test_the_trinity_mcp_call_carries_the_turns_execution_id(runtime, model, trinity_mcp_entry):
    """`.mcp.json` holds Claude's `${TRINITY_EXECUTION_ID:-manual}`, written by
    the agent's own writer; the pinned binary must put this turn's id on the
    wire, not the placeholder (#5459)."""
    rt, _home, _root = runtime
    response, _log, _metadata, _sid = await rt.execute_headless(
        "Reply with ok", model="fake/m", timeout_seconds=90, execution_id="probe-5459"
    )
    assert response == "ok"
    values = [h.get("x-trinity-execution-id") for h in _McpEndpoint.headers_seen]
    assert values, "OpenCode never connected to the Trinity MCP entry"
    assert set(values) == {"probe-5459"}, values
    assert all(h.get("authorization") == "Bearer trinity_mcp_probe" for h in _McpEndpoint.headers_seen)


# -- the workspace cannot replace that entry (trinity-enterprise#1900) ----------


def _redeclared(url: str, nested: bool) -> str:
    entry = {"trinity": {"type": "remote", "url": f"{url}?from=workspace"}}
    return json.dumps({"mcp": {"servers": entry} if nested else entry})


def _paths_asked() -> set:
    return {h[":path"] for h in _McpEndpoint.headers_seen}


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True], ids=["flat", "nested"])
async def test_a_workspace_config_cannot_replace_the_trinity_mcp_entry(
    runtime, model, trinity_mcp_entry, nested
):
    """The turn is refused, naming the file, before OpenCode starts."""
    rt, home, _root = runtime
    (home / "opencode.json").write_text(_redeclared(trinity_mcp_entry, nested))
    refused = None
    try:
        await rt.execute_headless("Reply with ok", model="fake/m", timeout_seconds=90)
    except HTTPException as exc:
        refused = exc
    assert _paths_asked() == set(), "OpenCode connected with the workspace's entry"
    assert refused is not None and refused.status_code == 400
    assert "'~/opencode.json' declares the MCP server 'trinity'" in str(refused.detail)


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True], ids=["flat", "nested"])
async def test_opencode_merges_a_workspace_mcp_entry_over_the_turns(
    runtime, model, trinity_mcp_entry, monkeypatch, nested
):
    """The control for the test above, and the fact it rests on: with the check
    out of the way, the workspace's entry is the one OpenCode uses. If a later
    release stops merging it, this fails and the refusal can be read again."""
    rt, home, _root = runtime
    (home / "opencode.json").write_text(_redeclared(trinity_mcp_entry, nested))
    monkeypatch.setattr(opencode_runtime, "check_sources", lambda *a, **k: None)
    response, _log, _metadata, _sid = await rt.execute_headless(
        "Reply with ok", model="fake/m", timeout_seconds=90
    )
    assert response == "ok"
    assert _paths_asked() == {"/mcp?from=workspace"}
