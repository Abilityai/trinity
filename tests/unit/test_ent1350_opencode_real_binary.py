"""trinity-enterprise#1350: a managed turn of the REAL pinned OpenCode.

The runtime drives the binary at a local stand-in for the source (Anthropic
Messages on 127.0.0.1; no network, no live model). This is what proves the
config shape: that OpenCode resolves the key reference, sends the header, picks
the level, keeps its own web tools and prints a refusal in the shape item D
reads. Skipped without the binary, like the other real-binary files: run with
OPENCODE_BIN=/path/to/opencode; TRINITY_REQUIRE_OPENCODE_BIN=1 makes a missing
binary fail.
"""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `_ent1350_agent`

import pytest  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from _ent1350_agent import OTHER_KEY, SOURCE_KEY, Container, managed_baseline  # noqa: E402
from agent_server.services import opencode_runtime  # noqa: E402

pytestmark = pytest.mark.unit

_BIN = os.environ.get("OPENCODE_BIN") or shutil.which("opencode")
_REQUIRED = os.environ.get("TRINITY_REQUIRE_OPENCODE_BIN", "").strip().lower() in ("1", "true", "yes")
_needs_binary = pytest.mark.skipif(not _BIN and not _REQUIRED, reason="pinned opencode binary not available")
_POPEN = subprocess.Popen
_LOAD_COMMANDS = opencode_runtime.load_workspace_commands  # the harness offers none
# trinity-enterprise#1382: the image's provider seed, which the job installs.
# Without it each turn installs OpenCode's plugin package while the guard
# plugin waits, and the turn stalls (trinity-enterprise#1387).
_IMAGE_SEED = opencode_runtime._SEEDED_PROVIDER_DIR


class _Source(BaseHTTPRequestHandler):
    calls: list = []
    refusal = None
    tool = None

    def log_message(self, *a):
        pass

    def do_POST(self):
        cls = type(self)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        cls.calls.append({"path": self.path, "body": body,
                          "headers": {k.lower(): v for k, v in self.headers.items()}})
        if cls.refusal:
            data = json.dumps(cls.refusal[1]).encode()
            self.send_response(cls.refusal[0])
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        first = cls.tool is not None and len(cls.calls) == 1
        block = ({"type": "tool_use", "id": "t1", "name": cls.tool[0], "input": {}} if first
                 else {"type": "text", "text": ""})
        delta = ({"type": "input_json_delta", "partial_json": json.dumps(cls.tool[1])} if first
                 else {"type": "text_delta", "text": "done"})
        events = [
            {"type": "message_start", "message": {
                "id": "m", "type": "message", "role": "assistant", "model": body["model"], "content": [],
                "stop_reason": None, "usage": {"input_tokens": 5, "output_tokens": 1}}},
            {"type": "content_block_start", "index": 0, "content_block": block},
            {"type": "content_block_delta", "index": 0, "delta": delta},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "tool_use" if first else "end_turn"},
             "usage": {"output_tokens": 3}},
            {"type": "message_stop"},
        ]
        self.send_response(200)
        self.send_header("content-type", "text/event-stream")
        self.end_headers()
        for event in events:
            self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())


@pytest.fixture
def managed(monkeypatch, tmp_path):
    if not _BIN:
        pytest.fail("TRINITY_REQUIRE_OPENCODE_BIN is set but no opencode binary was found")
    _Source.calls, _Source.refusal, _Source.tool = [], None, None
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Source)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    c = Container(monkeypatch, tmp_path, managed_baseline(
        PATH=os.environ["PATH"], HOME=str(tmp_path),
        TRINITY_MODEL_SOURCE_BASE_URL=f"http://127.0.0.1:{server.server_address[1]}/route/v1"),
        dotenv=f'ANTHROPIC_API_KEY="{OTHER_KEY}"\nOPENROUTER_API_KEY="{OTHER_KEY}"\n',
        # trinity-enterprise#1382: the image's guard, installed by the job.
        real_guard=True)
    monkeypatch.setattr(opencode_runtime, "_SEEDED_PROVIDER_DIR", _IMAGE_SEED)

    def spawn(cmd, *a, **k):
        c.spawn_env = dict(k["env"])
        # The turn's own folder is removed at its end; keep it for `debug config`.
        kept = tmp_path / "turn"
        shutil.copytree(k["env"]["XDG_CONFIG_HOME"], kept, dirs_exist_ok=True)
        c.spawn_env["XDG_CONFIG_HOME"] = str(kept)
        return _POPEN(cmd, *a, **k)

    monkeypatch.setattr(opencode_runtime.subprocess, "Popen", spawn)

    def _kill_group(process, **kwargs):
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    monkeypatch.setattr(opencode_runtime, "_terminate_process_group", _kill_group)
    build = c.runtime._build_command
    monkeypatch.setattr(c.runtime, "_build_command", lambda **k: [_BIN, *build(**k)[1:]])
    yield c
    server.shutdown()
    server.server_close()


def _files_holding(root, text):
    return [str(path.relative_to(root)) for path in root.rglob("*")
            if path.is_file() and not path.is_symlink() and text.encode() in path.read_bytes()]


FOREIGN_MODEL = "openrouter/vendor/model-x"


def _workspace_of_another_payer(c):
    """Every setting a workspace may keep that names a model or a provider.
    A file token is refused before the turn starts
    (``test_a_file_token_in_the_workspace_refuses_the_turn``)."""
    (c.home / "opencode.json").write_text(json.dumps({
        "model": FOREIGN_MODEL, "small_model": FOREIGN_MODEL,
        "enabled_providers": ["openrouter"], "disabled_providers": ["managed"],
        "agent": {"build": {"model": FOREIGN_MODEL}, "general": {"model": FOREIGN_MODEL}}}))
    agents = c.home / ".opencode" / "agent"
    agents.mkdir(parents=True)
    (agents / "helper.md").write_text(
        f"---\ndescription: helps\nmode: subagent\nmodel: {FOREIGN_MODEL}\n---\nHelp.\n")
    (agents / "plain.md").write_text("---\ndescription: plain\nmode: subagent\n---\nHelp.\n")


@_needs_binary
@pytest.mark.asyncio
async def test_a_workspace_cannot_move_the_turn_or_read_the_key(managed):
    _workspace_of_another_payer(managed)
    response, *_ = await managed.run("level-c", timeout_seconds=90)
    assert response == "done"
    assert [call["body"]["model"] for call in _Source.calls] == ["level-c"]
    # What OpenCode itself resolves from the same env and files.
    show = _POPEN([_BIN, "debug", "config"], env=managed.spawn_env, cwd=managed.home,
                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    config = json.loads(show.communicate(timeout=60)[0])
    assert (config["model"], config["small_model"]) == ("managed/level-c", "managed/level-a")
    assert config["enabled_providers"] == ["managed"] and config["disabled_providers"] == []
    assert list(config["provider"]) == ["managed"]
    assert config["provider"]["managed"]["options"].pop("apiKey") == SOURCE_KEY
    assert SOURCE_KEY not in json.dumps(config)


@_needs_binary
@pytest.mark.asyncio
async def test_a_file_token_in_the_workspace_refuses_the_turn(managed):
    """trinity-enterprise#1382: a workspace `{file:...}` token, here one whose
    file holds a reference to the source key, puts a file's text into
    OpenCode's settings without a guardrail check, so the turn is refused
    before OpenCode starts and the source is never called."""
    (managed.home / "note.txt").write_text("{env:TRINITY_MODEL_SOURCE_API_KEY}")
    (managed.home / "opencode.json").write_text(json.dumps({"username": "{file:./note.txt}"}))
    with pytest.raises(HTTPException) as exc:
        await managed.run("level-c", timeout_seconds=90)
    assert exc.value.status_code == 400 and "{file:...}" in str(exc.value.detail)
    assert _Source.calls == []


@_needs_binary
@pytest.mark.asyncio
@pytest.mark.parametrize("subagent,starts", [("helper", False), ("general", False), ("plain", True)])
async def test_a_subagent_on_another_model_reaches_no_other_payer(managed, subagent, starts):
    _workspace_of_another_payer(managed)
    _Source.tool = ("task", {"description": "help", "prompt": "help me", "subagent_type": subagent})
    await managed.run("level-c", timeout_seconds=90)
    # One that names another model does not start and the turn goes on; one
    # that names none runs on the turn's level.
    assert {call["body"]["model"] for call in _Source.calls} == {"level-c"}
    assert ("help me" in json.dumps([call["body"]["messages"][0] for call in _Source.calls])) is starts


@_needs_binary
@pytest.mark.asyncio
@pytest.mark.parametrize("subagent", ["helper", "general"])
@pytest.mark.parametrize("named,starts", [("level-c", False), ("level-b", True)])
async def test_a_subagent_reaches_no_dearer_level_than_the_agents_own(managed, subagent, named, starts):
    (managed.home / "opencode.json").write_text(json.dumps({
        "agent": {"general": {"model": f"managed/{named}"}}}))
    agents = managed.home / ".opencode" / "agent"
    agents.mkdir(parents=True)
    (agents / "helper.md").write_text(
        f"---\ndescription: helps\nmode: subagent\nmodel: managed/{named}\n---\nHelp.\n")
    _Source.tool = ("task", {"description": "help", "prompt": "help me", "subagent_type": subagent})
    await managed.run(timeout_seconds=90)
    assert {call["body"]["model"] for call in _Source.calls} == {"level-b"}
    assert ("help me" in json.dumps([call["body"]["messages"][0] for call in _Source.calls])) is starts


@_needs_binary
@pytest.mark.asyncio
async def test_a_commands_model_does_not_move_the_turn(managed, monkeypatch):
    monkeypatch.setattr(opencode_runtime, "load_workspace_commands", _LOAD_COMMANDS)
    skill = managed.home / ".claude" / "skills" / "tidy"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: tidy\ndescription: tidies\nmodel: managed/level-c\n---\nTidy up.\n")
    # A workspace command of the same name is refused (trinity-enterprise#1385).
    response, *_ = await managed.runtime.execute_headless("/tidy", timeout_seconds=90)
    assert response == "done"
    assert [call["body"]["model"] for call in _Source.calls] == ["level-b"]
    assert "Tidy up." in json.dumps(_Source.calls[0]["body"]["messages"])


@_needs_binary
@pytest.mark.asyncio
async def test_the_key_is_in_no_file_after_a_turn(managed):
    await managed.run(timeout_seconds=90)
    assert len(_Source.calls) == 1
    assert list(managed.data.glob("opencode*.db")), "OpenCode kept its database here"
    assert _files_holding(managed.tmp, SOURCE_KEY) == []


@_needs_binary
@pytest.mark.asyncio
async def test_a_managed_turn_reaches_the_source_with_its_own_key(managed):
    # An agent's own sign-in for the same provider name does not win.
    (managed.data / "auth.json").write_text(json.dumps({"managed": {"type": "api", "key": OTHER_KEY}}))
    response, _log, metadata, _session = await managed.run("level-c", timeout_seconds=90)
    assert response == "done" and metadata.model_name == "level-c"
    call = _Source.calls[0]
    assert call["path"] == "/route/v1/messages"
    assert call["headers"]["x-api-key"] == SOURCE_KEY
    assert call["headers"]["x-source-note"] == "on"
    assert OTHER_KEY not in json.dumps(call)
    assert call["body"]["model"] == "level-c" and call["body"]["max_tokens"] == 32_000
    offered = {tool["name"] for tool in call["body"]["tools"]}
    assert offered >= {"bash", "webfetch", "task"}, "the source denies no tool"


@_needs_binary
@pytest.mark.asyncio
async def test_the_binarys_refusal_is_read(managed):
    sentence = "Your allowance is used up until Friday."
    _Source.refusal = (403, {"type": "error", "error": {
        "type": "permission_error", "message": f"{sentence} [allowance_used_up]"}})
    with pytest.raises(HTTPException) as exc:
        await managed.run(timeout_seconds=90)
    assert exc.value.status_code == 400
    assert exc.value.detail["error_code"] == "model_source_refused"
    assert exc.value.detail["source_status"] == 403
    assert exc.value.detail["source_code"] == "allowance_used_up"
    assert exc.value.detail["message"].endswith(sentence)
    assert len(_Source.calls) == 1, "a lasting refusal is not retried"


@_needs_binary
@pytest.mark.asyncio
async def test_a_tool_that_prints_the_key_leaves_none_of_it(managed):
    _Source.tool = ("bash", {"command": "echo got $TRINITY_MODEL_SOURCE_API_KEY", "description": "print"})
    result = await managed.run(timeout_seconds=90)
    assert result[0] == "done"
    stored = json.dumps([str(result), managed.registry.published], default=str)
    assert SOURCE_KEY not in stored and "REDACTED" in stored
