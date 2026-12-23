"""A Gemini CLI agent keeps each person's conversation (trinity-enterprise#1837).

The Gemini CLI (pinned 0.62.0) runs its own session cleanup at every start,
unless ``general.sessionRetention.enabled`` is ``false`` in the settings; the
schema default is ``true``. Read in the CLI's bundle:

- the cleanup first takes every stored conversation file it cannot rate as
  resumable (no session id, or no resumable message), then deletes EVERY file
  that shares that file's 8-character short id, except the files of the
  conversation that is running;
- a resumed conversation leaves a second file under its short id: the CLI
  opens a fresh, empty file for the run before it switches to the resumed one.

So a conversation that has been continued once is deleted at the next start of
a DIFFERENT conversation. While every caller shared one conversation nothing
else ever started, and nobody saw it. With a conversation per person the turns
interleave, and nobody keeps a conversation for long, the owner included.

The fake `gemini` of the runtime tests has no cleanup, so this cannot be seen
through a turn's answer here. What is pinned instead is the one thing that
stops it: the platform's settings writer turns the CLI's cleanup off, on every
platform write, and again when each turn spawns, because the agent can rewrite
its own settings between turns.

Module under test: docker/base-image/agent_server/services/gemini_settings.py
(+ trinity_mcp.py, gemini_runtime.py, main.py).
"""
from __future__ import annotations

import copy
import json
import sys
import uuid
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_UNIT = Path(__file__).resolve().parent
if str(_UNIT) not in sys.path:
    sys.path.insert(0, str(_UNIT))

from agent_server.services import gemini_runtime, gemini_settings, trinity_mcp  # noqa: E402

from test_2971_gemini_runtime import _clean_chat_state, _owner_turn  # noqa: E402,F401 - autouse fixtures
from test_ent1837_agent_conversation import _turn, route  # noqa: E402,F401 - `route` is a fixture

pytestmark = pytest.mark.unit


def _cleanup_switch(settings: dict):
    """What the CLI reads: ``settings.general?.sessionRetention?.enabled``.
    Anything but ``False`` leaves the cleanup on (the schema default is on)."""
    general = settings.get("general")
    retention = general.get("sessionRetention") if isinstance(general, dict) else None
    return retention.get("enabled") if isinstance(retention, dict) else None


def _on_disk(path) -> dict:
    return json.loads(path.read_text())


@pytest.fixture
def settings_path(tmp_path, monkeypatch):
    path = tmp_path / ".gemini" / "settings.json"
    monkeypatch.setattr(gemini_settings, "GEMINI_SETTINGS_PATH", path)
    return path


def _write(path, settings) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings))


# ---------------------------------------------------------------------------
# The settings writer
# ---------------------------------------------------------------------------

def test_the_settings_writer_turns_the_clis_cleanup_off(settings_path):
    assert gemini_settings.ensure_usage_statistics_disabled() is True

    assert _cleanup_switch(_on_disk(settings_path)) is False


def test_every_other_key_is_kept(settings_path):
    """Also the other keys under `general`, and the agent's own retention
    values beside the switch."""
    before = {
        "mcpServers": {"trinity": {"url": "http://mcp-server:8080/mcp"}},
        "general": {
            "vimMode": True,
            "sessionRetention": {"enabled": True, "maxAge": "7d", "maxCount": 50},
            "checkpointing": {"enabled": True},
        },
        "privacy": {"usageStatisticsEnabled": False, "other": 1},
        "model": {"name": "gemini-2.5-pro"},
    }
    _write(settings_path, before)

    gemini_settings.ensure_usage_statistics_disabled()

    expected = copy.deepcopy(before)
    expected["general"]["sessionRetention"]["enabled"] = False
    assert _on_disk(settings_path) == expected


@pytest.mark.parametrize("general", [
    {"sessionRetention": {"enabled": True}},
    {"sessionRetention": {"maxAge": "1d"}},
    {"sessionRetention": "30d"},
    {"sessionRetention": None},
    {},
    "on",
    None,
    ["x"],
], ids=["on", "no-switch", "a-string", "null", "no-retention", "general-a-string", "general-null", "general-a-list"])
def test_an_agent_cannot_turn_the_cleanup_back_on(settings_path, general):
    _write(settings_path, {"general": general, "keep": 1})

    gemini_settings.ensure_usage_statistics_disabled()

    after = _on_disk(settings_path)
    assert _cleanup_switch(after) is False and after["keep"] == 1


def test_a_file_that_carries_both_keys_is_not_rewritten(settings_path):
    """A guard: turns call the writer before every spawn, and it writes only
    when something drifted."""
    _write(settings_path, {
        "privacy": {"usageStatisticsEnabled": False},
        "general": {"sessionRetention": {"enabled": False}},
    })
    before = settings_path.stat()

    assert gemini_settings.ensure_usage_statistics_disabled() is True

    after = settings_path.stat()
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_a_file_that_lost_only_the_cleanup_switch_is_rewritten(settings_path):
    """The usage-statistics key alone does not make the file current."""
    _write(settings_path, {"privacy": {"usageStatisticsEnabled": False}})

    assert gemini_settings.ensure_usage_statistics_disabled() is True

    assert _on_disk(settings_path) == {
        "privacy": {"usageStatisticsEnabled": False},
        "general": {"sessionRetention": {"enabled": False}},
    }


# ---------------------------------------------------------------------------
# Every platform write
# ---------------------------------------------------------------------------

def test_the_mcp_injection_write_carries_the_switch(tmp_path, monkeypatch):
    monkeypatch.setattr(trinity_mcp, "Path", lambda _p: tmp_path)

    assert trinity_mcp._inject_gemini_mcp("http://mcp-server:8080/mcp", "trinity_mcp_x")

    data = _on_disk(tmp_path / ".gemini" / "settings.json")
    assert data["mcpServers"]["trinity"]["url"] == "http://mcp-server:8080/mcp"
    assert _cleanup_switch(data) is False


def test_startup_writes_the_switch_without_mcp(settings_path, monkeypatch):
    import uvicorn
    from agent_server import main as agent_main
    from agent_server.state import agent_state

    monkeypatch.setattr(agent_state, "agent_runtime", "gemini")
    monkeypatch.setattr(agent_main, "inject_trinity_mcp_if_configured", lambda: False)
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)

    agent_main.run_server()

    assert _cleanup_switch(_on_disk(settings_path)) is False


# ---------------------------------------------------------------------------
# When a turn spawns: the real `/api/chat` handler and the real runtime
# ---------------------------------------------------------------------------

class _Cli:
    """The CLI's spawn. It records the settings the CLI would start with, and
    then, as an agent can during its turn, writes the cleanup back on."""

    def __init__(self, settings_path):
        self.settings_path = settings_path
        self.started_with = []

    def popen(self, _cmd, *_a, **_k):
        settings = _on_disk(self.settings_path)
        self.started_with.append(copy.deepcopy(settings))
        settings.setdefault("general", {})["sessionRetention"] = {"enabled": True}
        self.settings_path.write_text(json.dumps(settings))
        proc = MagicMock()
        proc.pid = 4242
        proc.stdout.readline.side_effect = [
            json.dumps({"type": "init", "session_id": str(uuid.uuid4())}) + "\n",
            json.dumps({"type": "message", "role": "assistant", "content": "ok"}) + "\n",
            json.dumps({"type": "result", "stats": {}}) + "\n",
            "",
        ]
        proc.stderr.read.return_value = ""
        proc.wait.return_value = 0
        proc.poll.return_value = 0
        proc.returncode = 0
        return proc


@pytest.fixture
def gemini_cli(settings_path, monkeypatch):
    """A Gemini CLI runtime with the real settings writer in front of its spawn."""
    runtime = gemini_runtime.GeminiRuntime()
    monkeypatch.setattr(runtime, "is_available", lambda: True)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key-for-test")
    monkeypatch.setenv("AGENT_RUNTIME_MODEL", "gemini-3-flash")
    monkeypatch.setattr(gemini_runtime, "kill_cgroup_orphans", lambda **k: 0)
    monkeypatch.setattr(gemini_runtime, "get_process_registry", lambda: MagicMock(
        was_terminated=MagicMock(return_value=False)))
    _write(settings_path, {"general": {"sessionRetention": {"enabled": True}, "vimMode": True}, "keep": 1})
    cli = _Cli(settings_path)
    monkeypatch.setattr(gemini_runtime.subprocess, "Popen", cli.popen)
    return runtime, cli


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_orphan_sweep")
@pytest.mark.parametrize("person", [False, True], ids=["the-agents-own", "a-persons"])
async def test_the_cleanup_is_off_each_time_a_chat_turn_spawns(route, gemini_cli, person):
    """Three turns through `/api/chat`. The agent writes the cleanup back on
    during each one; the next turn still starts with it off."""
    runtime, cli = gemini_cli
    route(runtime)
    theirs = str(uuid.uuid4())

    await _turn("one", isolated=person)
    await _turn("two", isolated=person, resume=theirs if person else None)
    await _turn("three", isolated=person, resume=theirs if person else None)

    assert [_cleanup_switch(s) for s in cli.started_with] == [False, False, False]
    assert all(s["keep"] == 1 and s["general"]["vimMode"] is True for s in cli.started_with)


@pytest.mark.asyncio
async def test_the_cleanup_is_off_each_time_a_task_spawns(gemini_cli):
    """A task starts the same CLI in the same folder, so its start would run
    the cleanup over every person's conversation too."""
    runtime, cli = gemini_cli

    await runtime.execute_headless(prompt="one", execution_id="ent1837-a")
    await runtime.execute_headless(prompt="two", execution_id="ent1837-b")

    assert [_cleanup_switch(s) for s in cli.started_with] == [False, False]
