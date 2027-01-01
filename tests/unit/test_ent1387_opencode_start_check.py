"""A check at container start that OpenCode can run a turn
(abilityai/trinity-enterprise#1387).

Target: ``agent_server/services/opencode_start_check.py``, the agent server's
``/health`` (``runtime_start_check``) and the backend's health aggregation
(``monitoring_service``).

When an OpenCode agent's server starts, it runs one turn through the runtime's
public task entry point (``execute_headless``, with no execution id: the agent's
own workspace, state folder, settings and guardrails), with the model calls
pointed at a stand-in that the check serves on 127.0.0.1 inside the container,
so the check makes no call to a model provider. That holds for an agent with its
own provider and for an agent on a managed model source alike. ``/health`` then reads ``ok`` or why not: ``stalled`` (the turn wrote
nothing within the window, the class where OpenCode hangs before its first
step), ``failed`` (OpenCode ran but the turn did not complete), ``refused``
(the turn is refused before OpenCode starts). The backend marks an agent whose
check reads one of those three unhealthy, with a fixed reason.

These tests drive the runtime's real turn path with small stand-in programs
in place of the ``opencode`` binary, so they run anywhere.
``test_ent1387_opencode_start_check_real_binary`` below runs the same check on
the pinned binary when it is installed.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import signal
import sys
import textwrap
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

# conftest wires the real docker/base-image/agent_server as `agent_server`.
from agent_server.services import _runtime_config, execution_env, opencode_runtime
from agent_server.state import agent_state
from fastapi import HTTPException

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_BACKEND = _REPO / "src" / "backend"
_BIN = os.environ.get("OPENCODE_BIN") or shutil.which("opencode")
_REQUIRED = os.environ.get("TRINITY_REQUIRE_OPENCODE_BIN", "").strip().lower() in (
    "1",
    "true",
    "yes",
)


def _start_check():
    from agent_server.services import opencode_start_check

    return opencode_start_check


# -- programs standing in for the `opencode` binary ----------------------------

# Answers the way the pinned binary does: reads the turn's provider from its
# own config folder, asks the model there with that provider's driver (an
# OpenAI-compatible chat endpoint, or Anthropic Messages for a managed model
# source) and prints OpenCode's JSON events. It writes its argv, the address it
# asked and the headers it sent to `$PROBE_OUT`.
_ANSWERS = """
import json, os, re, sys, urllib.request
argv = sys.argv[1:]
model = argv[argv.index("-m") + 1]
provider_id, model_id = model.split("/", 1)
with open(os.path.join(os.environ["XDG_CONFIG_HOME"], "opencode", "opencode.json")) as fh:
    config = json.load(fh)
entry = config["provider"][provider_id]
options = entry["options"]
key = re.sub(r"[{]env:([A-Za-z0-9_]+)[}]", lambda m: os.environ.get(m.group(1), ""),
             options.get("apiKey", ""))
base = options["baseURL"].rstrip("/")
if entry.get("npm") == "@ai-sdk/anthropic":
    url = base + "/messages"
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01", **options.get("headers", {})}
else:
    url = base + "/chat/completions"
    headers = {"Authorization": "Bearer " + key}
message = sys.stdin.read()
instructions = {}
for path in config.get("instructions", []):
    with open(path) as fh:
        instructions[path] = fh.read()
with open(os.environ["PROBE_OUT"], "w") as fh:
    json.dump({"argv": argv, "url": url, "headers": headers, "instructions": instructions,
               "message": message}, fh)
request = urllib.request.Request(
    url,
    data=json.dumps({"model": model_id, "stream": True, "max_tokens": 16,
                     "messages": [{"role": "user", "content": "x"}]}).encode(),
    headers={**headers, "Content-Type": "application/json"},
)
text = ""
with urllib.request.urlopen(request, timeout=10) as response:
    for raw in response:
        line = raw.decode().strip()
        if not line.startswith("data: ") or line == "data: [DONE]":
            continue
        event = json.loads(line[6:])
        for choice in event.get("choices", []):
            text += (choice.get("delta") or {}).get("content") or ""
        delta = event.get("delta") or {}
        if event.get("type") == "content_block_delta" and delta.get("type") == "text_delta":
            text += delta.get("text") or ""
text = REPLY if REPLY is not None else text
session = {"sessionID": "ses_probe"}
print(json.dumps({"type": "step_start", **session}), flush=True)
print(json.dumps({"type": "text", "part": {"text": text}, **session}), flush=True)
print(json.dumps({"type": "step_finish", "part": {"reason": "stop", "cost": 0,
      "tokens": {"input": 1, "output": 1}}, **session}), flush=True)
"""

# Asks the stand-in, then prints an answer of its own.
_ASKS_THEN_INVENTS = "REPLY = 'ok'\n" + _ANSWERS
_ANSWERS = "REPLY = None\n" + _ANSWERS

# Hangs before its first output, as the stalling OpenCode did.
_SILENT = """
import time
time.sleep(600)
"""

# Exits with an error before its first step.
_ERRORS = """
import sys
sys.stderr.write("Error: Unexpected error, check log file\\n")
sys.exit(1)
"""

# Prints a complete turn without asking any model.
_INVENTS = """
import json, sys
sys.stdin.read()
print(json.dumps({"type": "step_start", "sessionID": "ses_x"}), flush=True)
print(json.dumps({"type": "text", "part": {"text": "ok"}, "sessionID": "ses_x"}), flush=True)
print(json.dumps({"type": "step_finish", "part": {"reason": "stop"}, "sessionID": "ses_x"}), flush=True)
"""


def _program(tmp_path: Path, name: str, body: str) -> str:
    path = tmp_path / name
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
    path.chmod(0o755)
    return str(path)


@pytest.fixture
def turn_path(monkeypatch, tmp_path):
    """The runtime's real turn path, with a program of the test's choosing in
    place of the binary. Returns ``(runtime, use)``; ``use(path)`` picks it."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(opencode_runtime, "_opencode_root", lambda: str(tmp_path / "root"))
    monkeypatch.setattr(opencode_runtime, "_shared_config_dir", lambda: str(tmp_path / "shared"))
    monkeypatch.setattr(opencode_runtime, "_AGENT_HOME", str(home))
    monkeypatch.setattr(opencode_runtime, "apply_mcp_config", lambda config: None)
    monkeypatch.setattr(opencode_runtime, "refresh_agents_md", lambda: None)
    monkeypatch.setattr(opencode_runtime, "_load_guardrails", dict)
    monkeypatch.setattr(opencode_runtime, "_READ_ONLY_CONFIG", tmp_path / "no-ro.json")
    monkeypatch.setattr(opencode_runtime, "_ROOT_READ_ONLY_CONFIG", tmp_path / "no-root-ro.json")
    monkeypatch.setattr(execution_env, "ENV_FILE", tmp_path / "no.env")
    monkeypatch.setitem(execution_env.INITIAL_ENV, "PROBE_OUT", str(tmp_path / "probe.json"))
    monkeypatch.setenv("HOME", str(tmp_path))
    # The turn's own HOME is the agent home, as in the image, never the runner's.
    monkeypatch.setitem(execution_env.INITIAL_ENV, "HOME", str(home))
    # What a real container has: on a runtime whose turns run through a
    # guardrail bridge, the bridge's root-owned files are intact and its plugin
    # loads. A test tree has neither, so where the runtime checks them, they
    # read as in the image.
    if hasattr(opencode_runtime, "guard_files_state"):
        monkeypatch.setattr(opencode_runtime, "guard_files_state", lambda *a, **k: "ok")
    if hasattr(opencode_runtime, "guard_marker_state"):
        monkeypatch.setattr(opencode_runtime, "guard_marker_state", lambda *a, **k: "loaded")

    def _kill_group(process, **kwargs):
        try:
            os.killpg(kwargs.get("pgid") or process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    monkeypatch.setattr(opencode_runtime, "_terminate_process_group", _kill_group)
    monkeypatch.setattr(
        opencode_runtime,
        "_drain_bounded",
        lambda process, out_t, err_t, grace=3, **k: (out_t.join(grace), err_t.join(grace)),
    )
    rt = opencode_runtime.OpenCodeRuntime()
    # The check runs only where the binary answers (`runtime_available`).
    monkeypatch.setattr(rt, "is_available", lambda: True)
    build = rt._build_command
    chosen: dict[str, str] = {}
    monkeypatch.setattr(rt, "_build_command", lambda **k: [chosen["bin"], *build(**k)[1:]])
    monkeypatch.setattr(_start_check(), "_state", {"value": None})

    def use(path: str) -> None:
        chosen["bin"] = path

    return rt, use


# -- the check -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_container_that_can_run_a_turn_passes(turn_path, tmp_path):
    rt, use = turn_path
    use(_program(tmp_path, "answers", _ANSWERS))
    check = _start_check()
    assert await check.run_check(rt, timeout_seconds=30) == "ok"
    assert check.state() == "ok"
    probe = json.loads((tmp_path / "probe.json").read_text())
    # The turn asked the check's own stand-in, inside the container: no model
    # provider is called and nothing is spent.
    assert probe["url"].startswith("http://127.0.0.1:")
    model = probe["argv"][probe["argv"].index("-m") + 1]
    assert model == f"{check.PROVIDER_ID}/{check.MODEL_ID}"
    # The turn carries platform instructions the way every real turn does: a
    # sealed descriptor named in the config (a file in the turn's folder on a
    # host without memfd, such as a macOS test run), and the Execution Context
    # block at the start of the message.
    [path] = probe["instructions"]
    if opencode_runtime.memfd_supported():
        assert path == opencode_runtime.INSTRUCTIONS_FD_PATH
    else:
        assert path.endswith(os.path.join("opencode", "trinity-instructions.md"))
    assert probe["instructions"][path].strip()
    assert probe["message"].startswith("<trinity-turn-context>")


@pytest.mark.asyncio
async def test_the_check_turn_leaves_opencode_no_plugin_install(turn_path, tmp_path):
    """A turn whose model is still answering when OpenCode's own plugin install
    ends hangs (FR-8f); every turn first gives an existing `~/.opencode` what
    makes OpenCode skip that install. The check's turn takes the same step."""
    rt, use = turn_path
    use(_program(tmp_path, "answers", _ANSWERS))
    folder = tmp_path / "home" / ".opencode"
    folder.mkdir()
    (folder / "package.json").write_text(json.dumps({"dependencies": {"left-pad": "1.3.0"}}))
    assert await _start_check().run_check(rt, timeout_seconds=30) == "ok"
    assert (folder / "node_modules").is_dir()
    root = json.loads((folder / "package-lock.json").read_text())["packages"][""]
    assert {"@opencode-ai/plugin", "left-pad"} <= set(root["dependencies"])


# What the platform writes into the container baseline of an agent on a
# managed model source (the company's gateway models, trinity-enterprise#1350).
# The source's address is a closed port on this host, so a turn sent there fails
# at once.
_SOURCE_KEY = "source-key-placeholder-0123456789"
_SOURCE_URL = "http://127.0.0.1:9/route/v1"
_MANAGED_BASELINE = {
    "AGENT_RUNTIME": "opencode",
    "TRINITY_MODEL_SOURCE": "managed",
    "TRINITY_MODEL_SOURCE_BASE_URL": _SOURCE_URL,
    "TRINITY_MODEL_SOURCE_API_KEY": _SOURCE_KEY,
    "TRINITY_MODEL_SOURCE_MODELS": "level-a,level-b,level-c",
    "TRINITY_MODEL_SOURCE_MODEL": "level-b",
    "TRINITY_MODEL_SOURCE_SMALL_MODEL": "level-a",
    "TRINITY_MODEL_SOURCE_HEADERS": "x-source-note: on",
}


@pytest.fixture
def on_managed_source(monkeypatch):
    for name, value in _MANAGED_BASELINE.items():
        monkeypatch.setitem(execution_env.INITIAL_ENV, name, value)
    assert execution_env.model_source_managed()


@pytest.mark.asyncio
async def test_an_agent_on_a_managed_model_source_passes(turn_path, tmp_path, on_managed_source):
    """An agent on the company's gateway models runs every turn on the managed
    provider at one of the levels its container lists, and any other model is
    refused. The check's turn takes that path too: the agent's own level on the
    managed provider, sent to the check's stand-in in place of the source, with
    the check's key and none of the source's headers."""
    rt, use = turn_path
    use(_program(tmp_path, "answers", _ANSWERS))
    check = _start_check()
    assert await check.run_check(rt, timeout_seconds=30) == "ok"
    probe = json.loads((tmp_path / "probe.json").read_text())
    assert probe["argv"][probe["argv"].index("-m") + 1] == "managed/level-b"
    assert probe["url"].startswith("http://127.0.0.1:") and probe["url"].endswith("/v1/messages")
    assert probe["url"] != _SOURCE_URL + "/messages"
    assert _SOURCE_KEY not in json.dumps(probe)
    assert "x-source-note" not in probe["headers"]


@pytest.mark.asyncio
async def test_a_real_turn_on_the_managed_source_still_goes_to_the_source(
    turn_path, tmp_path, on_managed_source
):
    """The stand-in is the check's own turn only: a turn the platform sends
    afterwards asks the source at its own address, with its own key."""
    rt, use = turn_path
    use(_program(tmp_path, "answers", _ANSWERS))
    assert await _start_check().run_check(rt, timeout_seconds=30) == "ok"
    with pytest.raises(HTTPException):
        await rt.execute_headless("hello", timeout_seconds=30)
    probe = json.loads((tmp_path / "probe.json").read_text())
    assert probe["url"] == _SOURCE_URL + "/messages"
    assert probe["headers"]["x-api-key"] == _SOURCE_KEY


@pytest.mark.asyncio
async def test_a_turn_whose_instructions_cannot_be_sealed_is_not_ok(turn_path, tmp_path, monkeypatch):
    """Every real turn carries the platform instructions through a sealed
    descriptor, and is refused when it cannot be made. The check's turn takes
    the same step, so that state does not read ok."""
    rt, use = turn_path
    use(_program(tmp_path, "answers", _ANSWERS))

    def _cannot_seal(_text):
        raise opencode_runtime.OpenCodeInstructionsError("instructions could not be sealed (test)")

    monkeypatch.setattr(opencode_runtime, "sealed_instructions_fd", _cannot_seal)
    monkeypatch.setattr(opencode_runtime, "memfd_supported", lambda: True)  # as on Linux
    assert await _start_check().run_check(rt, timeout_seconds=30) == "refused"


@pytest.mark.asyncio
async def test_an_answer_that_is_not_the_stand_ins_reads_failed(turn_path, tmp_path):
    """The program asks the stand-in and then prints a different answer: the
    word itself is compared, not only that the stand-in was asked."""
    rt, use = turn_path
    use(_program(tmp_path, "asks-then-invents", _ASKS_THEN_INVENTS))
    assert await _start_check().run_check(rt, timeout_seconds=30) == "failed"
    assert json.loads((tmp_path / "probe.json").read_text())["url"].startswith("http://127.0.0.1:")


@pytest.mark.asyncio
async def test_a_stand_in_that_cannot_start_reads_failed(turn_path, monkeypatch):
    rt, _use = turn_path
    check = _start_check()

    def _no_port(*_a, **_k):
        raise OSError("no free port")

    monkeypatch.setattr(check, "_StandIn", _no_port)
    assert await check.run_check(rt, timeout_seconds=30) == "failed"
    assert check.state() == "failed"


class _Recorder:
    """A runtime whose turn ends as the test says, recording what it was given."""

    def __init__(self, outcome):
        self.outcome = outcome
        self.calls = []

    async def execute_headless(self, **kwargs):
        self.calls.append(kwargs)
        if isinstance(self.outcome, BaseException):
            raise self.outcome
        return self.outcome, [], None, None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "env, guardrails, window",
    [
        (None, {}, 300),  # the default a real turn gets
        ("120", {}, 120),  # OPENCODE_STALL_TIMEOUT_SEC, as on a real turn
        (None, {"execution_timeout_sec": 200}, 200),  # the agent's turn timeout caps it
    ],
)
async def test_the_window_is_the_one_a_real_turn_gets(monkeypatch, env, guardrails, window):
    """A real turn is abandoned only after `OPENCODE_STALL_TIMEOUT_SEC` (300 s
    by default, never more than the agent's turn timeout) with no output. The
    check's turn gets exactly that window, so a container whose turns are slow
    to start but within it does not read stalled."""
    check = _start_check()
    monkeypatch.setattr(check, "_state", {"value": None})
    monkeypatch.setattr(_runtime_config, "_load_guardrails", lambda: guardrails)
    if env is None:
        monkeypatch.delenv("OPENCODE_STALL_TIMEOUT_SEC", raising=False)
    else:
        monkeypatch.setenv("OPENCODE_STALL_TIMEOUT_SEC", env)
    assert check.check_window_seconds() == window
    runtime = _Recorder(HTTPException(status_code=500, detail="x"))
    await check.run_check(runtime)
    timeout = runtime.calls[0]["timeout_seconds"]
    # The runtime derives the turn's stall window from the time it is given,
    # as on a real turn: it comes out at exactly the window.
    assert opencode_runtime._stall_timeout_seconds(timeout) == window


@pytest.mark.asyncio
@pytest.mark.parametrize("status, verdict", [(504, "stalled"), (500, "failed"), (503, "failed"), (429, "failed")])
async def test_a_turn_that_runs_out_of_time_reads_stalled(monkeypatch, status, verdict):
    check = _start_check()
    monkeypatch.setattr(check, "_state", {"value": None})
    monkeypatch.setattr(_runtime_config, "_load_guardrails", dict)
    runtime = _Recorder(HTTPException(status_code=status, detail="x"))
    assert await check.run_check(runtime) == verdict


@pytest.mark.asyncio
async def test_a_turn_that_writes_nothing_reads_stalled(turn_path, tmp_path):
    rt, use = turn_path
    use(_program(tmp_path, "silent", _SILENT))
    started = time.monotonic()
    check = _start_check()
    assert await check.run_check(rt, timeout_seconds=3) == "stalled"
    assert time.monotonic() - started < 30
    assert check.state() == "stalled"


@pytest.mark.asyncio
async def test_a_turn_that_ends_in_an_error_reads_failed(turn_path, tmp_path):
    rt, use = turn_path
    use(_program(tmp_path, "errors", _ERRORS))
    assert await _start_check().run_check(rt, timeout_seconds=30) == "failed"


@pytest.mark.asyncio
async def test_an_answer_the_stand_in_did_not_give_reads_failed(turn_path, tmp_path):
    """Output alone is not a turn: the answer must be the one the check's
    stand-in gave, so a turn that never reached a model does not pass."""
    rt, use = turn_path
    use(_program(tmp_path, "invents", _INVENTS))
    assert await _start_check().run_check(rt, timeout_seconds=30) == "failed"


@pytest.mark.asyncio
async def test_a_turn_refused_before_it_starts_reads_refused(turn_path, tmp_path, monkeypatch):
    """A provider declared with no address refuses every turn before OpenCode
    starts (a named 400 to the caller)."""
    rt, use = turn_path
    use(_program(tmp_path, "answers", _ANSWERS))
    monkeypatch.setitem(execution_env.INITIAL_ENV, "OPENCODE_PROVIDER_BROKEN_API_KEY", "k")
    assert await _start_check().run_check(rt, timeout_seconds=30) == "refused"


@pytest.mark.asyncio
async def test_the_agents_env_cannot_move_the_stand_in(turn_path, tmp_path, monkeypatch):
    """The stand-in's address and key are set after the agent's `.env`, so a
    `.env` line of the same name does not send the check's turn elsewhere."""
    rt, use = turn_path
    use(_program(tmp_path, "answers", _ANSWERS))
    check = _start_check()
    name = f"OPENCODE_PROVIDER_{check.PROVIDER_ID.upper()}_BASE_URL"
    (tmp_path / "no.env").write_text(f"{name}=http://192.0.2.1:9/v1\n")
    assert await check.run_check(rt, timeout_seconds=30) == "ok"
    assert json.loads((tmp_path / "probe.json").read_text())["url"].startswith("http://127.0.0.1:")


# -- where it is read: /health ---------------------------------------------------


def _health() -> dict[str, Any]:
    from agent_server.routers import info

    return asyncio.run(info.health_check())


def _health_async_free() -> dict[str, Any]:
    """The payload's start-check field, read without an event loop of its own
    (for tests already inside one)."""
    from agent_server.routers import info

    return info._runtime_start_check()


@pytest.mark.parametrize("value", ["checking", "ok", "stalled", "failed", "refused"])
def test_health_reads_the_check_on_opencode(monkeypatch, value):
    monkeypatch.setattr(agent_state, "agent_runtime", "opencode")
    monkeypatch.setattr(_start_check(), "_state", {"value": value})
    assert _health()["runtime_start_check"] == value


def test_health_reads_not_run_before_any_check(monkeypatch):
    monkeypatch.setattr(agent_state, "agent_runtime", "opencode")
    monkeypatch.setattr(_start_check(), "_state", {"value": None})
    assert _health()["runtime_start_check"] == "not_run"


@pytest.mark.parametrize("runtime", ["claude-code", "codex", "gemini-cli"])
def test_other_runtimes_health_payload_is_unchanged(monkeypatch, runtime):
    monkeypatch.setattr(agent_state, "agent_runtime", runtime)
    assert "runtime_start_check" not in _health()


# -- when it runs -----------------------------------------------------------------


class _App:
    def __init__(self):
        self.handlers = []

    def on_event(self, name):
        def register(fn):
            self.handlers.append((name, fn))
            return fn

        return register


def test_the_check_is_scheduled_at_start_on_opencode_only(monkeypatch):
    check = _start_check()
    monkeypatch.setattr(agent_state, "agent_runtime", "opencode")
    app = _App()
    check.schedule_start_check(app)
    assert [name for name, _fn in app.handlers] == ["startup"]
    monkeypatch.setattr(agent_state, "agent_runtime", "claude-code")
    app = _App()
    check.schedule_start_check(app)
    assert app.handlers == []


class _Clock:
    """Stands in for the check's sleep: records each wait and returns at once,
    or holds the wait until the test releases it."""

    def __init__(self, hold=False):
        self.waits = []
        self.released = asyncio.Event()
        if not hold:
            self.released.set()

    async def sleep(self, seconds):
        self.waits.append(seconds)
        await self.released.wait()


async def _settle():
    for _ in range(10):
        await asyncio.sleep(0)


def _scheduled(monkeypatch, *, available=True, hold=False):
    """Schedule the check on an OpenCode agent with the clock and the turn
    under the test's control. Returns ``(check, app, clock, runs)``."""
    check = _start_check()
    monkeypatch.setattr(agent_state, "agent_runtime", "opencode")
    monkeypatch.setattr(agent_state, "runtime_available", available)
    monkeypatch.setattr(check, "_state", {"value": None})
    monkeypatch.delenv("TRINITY_ORPHAN_SWEEP_STARTUP_DELAY", raising=False)
    clock = _Clock(hold=hold)
    monkeypatch.setattr(check, "_sleep", clock.sleep)
    runs = []

    async def _run_check(*_args, **_kwargs):
        runs.append(len(clock.waits))
        return "ok"

    monkeypatch.setattr(check, "run_check", _run_check)
    app = _App()
    check.schedule_start_check(app)
    return check, app, clock, runs


@pytest.mark.asyncio
async def test_the_startup_handler_runs_the_check_without_holding_the_start(monkeypatch):
    _check, app, clock, runs = _scheduled(monkeypatch)
    await asyncio.wait_for(app.handlers[0][1](), timeout=2)  # returns at once
    await _settle()
    assert runs == [1]  # after one wait
    assert clock.waits == [90.0]


@pytest.mark.asyncio
async def test_the_check_waits_out_the_boot_grace_and_reads_checking_meanwhile(monkeypatch):
    """A turn's cleanup sweeps the container for processes no turn owns, and
    `startup.sh` is still running boot steps when the server comes up. The
    check's turn therefore starts only after the grace the periodic orphan
    sweep gives those steps (`TRINITY_ORPHAN_SWEEP_STARTUP_DELAY`, 90 s), and
    `/health` reads `checking` from the start."""
    _check, app, clock, runs = _scheduled(monkeypatch, hold=True)
    monkeypatch.setenv("TRINITY_ORPHAN_SWEEP_STARTUP_DELAY", "45")
    await app.handlers[0][1]()
    await _settle()
    assert clock.waits == [45.0] and runs == []
    assert _health_async_free()["runtime_start_check"] == "checking"
    clock.released.set()
    await _settle()
    assert runs == [1]


@pytest.mark.asyncio
async def test_no_check_runs_when_the_binary_is_missing(monkeypatch):
    """`runtime_available` already reads false there, and the backend marks that
    agent unhealthy as "Runtime not available". The wait would return at once,
    so a check scheduled anyway would be seen here."""
    _check, app, clock, runs = _scheduled(monkeypatch, available=False)
    await app.handlers[0][1]()
    await _settle()
    assert runs == [] and clock.waits == []
    assert _health_async_free()["runtime_start_check"] == "not_run"


# -- the backend: unhealthy, with the reason ---------------------------------------

_STUBBED = ["database", "services.agent_auth", "services.docker_service", "services.docker_utils"]


@pytest.fixture
def monitoring(monkeypatch):
    """monitoring_service.py loaded standalone (the #762 pattern of
    test_1439_clone_status_health.py), its load-time dependencies stubbed."""
    if str(_BACKEND) not in sys.path:
        monkeypatch.syspath_prepend(str(_BACKEND))
    fake_db = types.ModuleType("database")
    fake_db.db = MagicMock()  # type: ignore[attr-defined]
    fake_auth = types.ModuleType("services.agent_auth")
    fake_auth.agent_httpx_client = MagicMock()  # type: ignore[attr-defined]
    for name, module in (
        ("database", fake_db),
        ("services.agent_auth", fake_auth),
        ("services.docker_service", types.ModuleType("services.docker_service")),
        ("services.docker_utils", types.ModuleType("services.docker_utils")),
    ):
        monkeypatch.setitem(sys.modules, name, module)
    spec = importlib.util.spec_from_file_location(
        "monitoring_service_ent1387_under_test", str(_BACKEND / "services" / "monitoring_service.py")
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _layers(start_check=None):
    from db_models import BusinessHealthCheck, DockerHealthCheck, NetworkHealthCheck

    now = "2026-12-18T00:00:00Z"
    return (
        DockerHealthCheck(agent_name="a", container_status="running", checked_at=now),
        NetworkHealthCheck(agent_name="a", reachable=True, status_code=200, error=None, checked_at=now),
        BusinessHealthCheck(
            agent_name="a",
            status="healthy",
            runtime_available=True,
            claude_available=True,
            runtime_start_check=start_check,
            checked_at=now,
        ),
    )


@pytest.mark.parametrize(
    "value, reason",
    [
        ("stalled", "Runtime start check: a test turn produced no output"),
        ("failed", "Runtime start check: a test turn did not complete"),
        ("refused", "Runtime start check: every turn is refused before it starts"),
    ],
)
def test_a_check_that_did_not_pass_is_unhealthy_with_its_reason(monitoring, value, reason):
    status, issues = monitoring.aggregate_health(*_layers(value))
    assert status == "unhealthy"
    assert issues == [reason]
    # One fixed string per value: it cannot forge a second row in the
    # '; '-joined issues the health detail stores.
    assert "; " not in reason


@pytest.mark.parametrize("value", [None, "ok", "checking", "not_run", "something-else"])
def test_any_other_reading_leaves_the_agent_healthy(monitoring, value):
    status, issues = monitoring.aggregate_health(*_layers(value))
    assert status == "healthy" and issues == []


class _Response:
    def __init__(self, status_code: int, body: dict[str, Any]):
        self.status_code = status_code
        self._body = body

    def json(self):
        return self._body


class _Client:
    def __init__(self, health: dict[str, Any]):
        self.health = health

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, **_kwargs):
        if url.endswith("/health"):
            return _Response(200, self.health)
        return _Response(404, {})


@pytest.mark.asyncio
async def test_the_business_layer_reads_the_check_from_health(monitoring, monkeypatch):
    health = {"status": "healthy", "runtime_available": True, "runtime_start_check": "stalled"}
    monkeypatch.setattr(monitoring, "agent_httpx_client", lambda *a, **k: _Client(health))
    business = await monitoring.check_business_health("a")
    assert business.runtime_start_check == "stalled"
    assert business.status == "unhealthy"
    health["runtime_start_check"] = "ok"
    assert (await monitoring.check_business_health("a")).status == "healthy"


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [["stalled"], {"x": 1}, 3, None])
async def test_a_reading_that_is_not_a_word_is_ignored(monitoring, monkeypatch, value):
    """The field is read from the agent's container: a value of any other
    shape is treated as absent, never as a reason to fail the health check."""
    health = {"status": "healthy", "runtime_available": True, "runtime_start_check": value}
    monkeypatch.setattr(monitoring, "agent_httpx_client", lambda *a, **k: _Client(health))
    business = await monitoring.check_business_health("a")
    assert business.runtime_start_check is None and business.status == "healthy"


# -- the same check on the pinned binary -------------------------------------------


@pytest.fixture
def opencode_bin() -> str:
    if not _BIN:
        if _REQUIRED:
            pytest.fail("TRINITY_REQUIRE_OPENCODE_BIN is set but no opencode binary was found")
        pytest.skip("the pinned opencode binary is not installed (set OPENCODE_BIN)")
    return _BIN


@pytest.mark.asyncio
@pytest.mark.parametrize("managed", [False, True], ids=["own-provider", "managed-source"])
async def test_ent1387_opencode_start_check_real_binary(turn_path, opencode_bin, monkeypatch, managed):
    """The pinned binary runs the check's turn against the stand-in and passes,
    and the stand-in is what answered: on the stand-in provider for an agent with
    its own provider, and on the managed provider's own driver for an agent on a
    managed model source."""
    rt, use = turn_path
    use(opencode_bin)
    if managed:
        for name, value in _MANAGED_BASELINE.items():
            monkeypatch.setitem(execution_env.INITIAL_ENV, name, value)
    assert await _start_check().run_check(rt, timeout_seconds=90) == "ok"
