"""A Gemini agent's CLI does not set a refused `.env` name by itself
(trinity-enterprise#1772).

`build_execution_env` leaves the names `is_protected_key` refuses out of every
spawn. The Gemini CLI (pinned 0.62.0) also loads one `.env` file of its own and
sets each name its process env does not hold. Three rules make that loader keep
to the same refusals:

  1. `/etc/gemini-cli/settings.json`, root-owned, lists every exact refused name
     in `advanced.excludedEnvVars`: the CLI skips those in `~/.env`;
  2. the CLI does not apply that list to `~/.gemini/.env`, so the runtime takes
     refused names out of that file before each spawn;
  3. `GIT_CONFIG_KEY_*` / `GIT_CONFIG_VALUE_*` cannot be listed, so each one
     found in `~/.env` is handed over set to "", which the CLI never replaces.

The last test drives the pinned CLI through the runtime. It needs the binary and
the root-owned file, so it skips elsewhere; the gemini-real-binary workflow sets
TRINITY_REQUIRE_GEMINI_BIN=1, which makes a missing piece fail.
"""
from __future__ import annotations

import functools
import importlib.util
import json
import os
import shutil
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from fastapi import HTTPException

_UNIT = Path(__file__).resolve().parent
if str(_UNIT) not in sys.path:
    sys.path.insert(0, str(_UNIT))

from agent_server.services import execution_env, gemini_runtime, gemini_settings  # noqa: E402

from test_2971_gemini_runtime import _clean_chat_state, _install, _owner_turn, _sid, runtime  # noqa: E402,F401

pytestmark = pytest.mark.unit

_ROOT = _UNIT.parents[1]
_IMAGE = _ROOT / "docker" / "base-image"
_MODULE = _IMAGE / "agent_server" / "services" / "execution_env.py"
_SYSTEM_SETTINGS = _IMAGE / "hooks" / "gemini-system-settings.json"
_INSTALLED_SETTINGS = Path("/etc/gemini-cli/settings.json")


@pytest.fixture
def env_mod():
    """The module on its own, as a Gemini container: `is_protected_key` answers
    per runtime, read from the baseline."""
    spec = importlib.util.spec_from_file_location("_execution_env_ent1772", _MODULE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    mod.INITIAL_ENV = {"AGENT_RUNTIME": "gemini-cli", "PATH": "/usr/bin"}
    return mod


# ---------------------------------------------------------------------------
# 1. The root-owned list
# ---------------------------------------------------------------------------

def test_the_cli_is_told_every_exact_name_a_gemini_agent_refuses(env_mod):
    refused = set(env_mod.PROTECTED_KEYS) | set(env_mod.ROUTING_KEYS)
    for per_runtime in (env_mod.RUNTIME_ENDPOINT_KEYS, env_mod.RUNTIME_PROTECTED_KEYS, env_mod.RUNTIME_OPT_OUT_KEYS):
        refused |= set(per_runtime.get("gemini", ()))
    assert all(env_mod.is_protected_key(name) for name in refused)

    settings = json.loads(_SYSTEM_SETTINGS.read_text())

    assert settings == {"advanced": {"excludedEnvVars": sorted(refused)}}


def test_no_unlisted_family_is_refused_on_gemini(env_mod):
    """A family cannot be listed. The git slots are pinned on the spawn; a new
    family needs the same before it can be refused here."""
    assert env_mod.PROTECTED_KEY_PREFIXES == ("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")
    assert "gemini" not in env_mod.RUNTIME_PROTECTED_KEY_PREFIXES


def test_the_image_installs_the_list_where_the_cli_reads_it_root_owned():
    """The CLI ignores a system settings file another user could write."""
    dockerfile = (_IMAGE / "Dockerfile").read_text()
    assert "COPY --chown=root:root ./hooks/gemini-system-settings.json /etc/gemini-cli/settings.json" in dockerfile
    assert "chmod 0444 /etc/gemini-cli/settings.json" in dockerfile


# ---------------------------------------------------------------------------
# 2. `~/.gemini/.env`
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("line", [
    "NODE_OPTIONS=inert",
    "export NODE_OPTIONS=inert",
    "  NODE_OPTIONS = 'inert'",
    "NODE_OPTIONS: inert",
    "NODE_OPTIONS\n  =inert",
    "export\nNODE_OPTIONS=inert",
    "\ufeffNODE_OPTIONS=inert",
    "other\u2028NODE_OPTIONS=inert",
    "GIT_CONFIG_KEY_12=inert",
    "SSL_CERT_FILE=inert",
    "CODE_ASSIST_ENDPOINT=inert",
])
def test_a_refused_name_leaves_the_clis_own_file_in_every_form_its_parser_reads(env_mod, tmp_path, line):
    dotenv = tmp_path / ".env"
    dotenv.write_text(f"FIRST=1\n{line}\nLAST: 2\n", encoding="utf-8")
    name = next(n for n in ("NODE_OPTIONS", "GIT_CONFIG_KEY_12", "SSL_CERT_FILE", "CODE_ASSIST_ENDPOINT") if n in line)

    assert env_mod.strip_gemini_dotenv(dotenv) == [name]

    after = dotenv.read_text(encoding="utf-8")
    assert f"{name}=" not in after and f"{name}:" not in after
    assert env_mod.strip_gemini_dotenv(dotenv) == []
    assert after.startswith("FIRST=1\n") and after.endswith("\nLAST: 2\n")


def test_removing_a_line_does_not_join_its_neighbours_into_an_assignment(env_mod, tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text("BASH_ENV\nPS4=inert\n=inert\n")

    assert env_mod.strip_gemini_dotenv(dotenv) == ["PS4"]
    assert env_mod.strip_gemini_dotenv(dotenv) == []


def test_a_file_without_a_refused_assignment_is_left_as_it_is(env_mod, tmp_path):
    """Also where a refused name is only mentioned, or is part of another."""
    dotenv = tmp_path / ".env"
    content = (
        "# NODE_OPTIONS=off for now\r\nAPI_URL=https://example.com/?PATH=1\r\n"
        "MY_NODE_OPTIONS=x\r\nNODE_OPTIONS_NOTE=y\r\nSHELL_LIKE=PATH\r\n"
    ).encode()
    dotenv.write_bytes(content)
    before = dotenv.stat()

    assert env_mod.strip_gemini_dotenv(dotenv) == []

    after = dotenv.stat()
    assert dotenv.read_bytes() == content
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_every_other_byte_and_the_mode_are_kept(env_mod, tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_bytes(b"A=\xff\xfe\r\nPS4=inert\r\nB=2\r\n")
    dotenv.chmod(0o640)

    env_mod.strip_gemini_dotenv(dotenv)

    first, removed, last = dotenv.read_bytes().split(b"\r\n")[:3]
    assert (first, last) == (b"A=\xff\xfe", b"B=2") and removed.startswith(b"#")
    assert dotenv.stat().st_mode & 0o777 == 0o640
    assert [p.name for p in tmp_path.iterdir()] == [".env"]


def test_a_link_to_the_agents_env_is_replaced_and_its_target_is_not_edited(env_mod, tmp_path):
    target = tmp_path / "owner.env"
    target.write_text("PS4=inert\nKEEP=1\n")
    link = tmp_path / ".env"
    link.symlink_to(target)

    assert env_mod.strip_gemini_dotenv(link) == ["PS4"]

    assert target.read_text() == "PS4=inert\nKEEP=1\n"
    assert not link.is_symlink() and "KEEP=1\n" in link.read_text()


def test_nothing_is_created_when_the_file_is_missing(env_mod, tmp_path):
    """An empty `~/.gemini/.env` would hide `~/.env` from a CLI a person starts
    in the terminal."""
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere")
    for name in (".env", "dangling"):
        assert env_mod.strip_gemini_dotenv(tmp_path / name) == []
    assert [p.name for p in tmp_path.iterdir()] == ["dangling"]


def test_a_pipe_in_place_of_the_file_is_an_error_not_a_wait(env_mod, tmp_path):
    os.mkfifo(tmp_path / ".env")
    with pytest.raises(OSError):
        env_mod.strip_gemini_dotenv(tmp_path / ".env")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """An agent home for the real runtime: its `.env`, `.gemini/` and cwd."""
    home = tmp_path / "home"
    (home / ".gemini").mkdir(parents=True)
    monkeypatch.setitem(execution_env.INITIAL_ENV, "AGENT_RUNTIME", "gemini-cli")
    monkeypatch.setattr(execution_env, "GEMINI_DOTENV", home / ".gemini" / ".env", raising=False)
    monkeypatch.setattr(gemini_settings, "GEMINI_SETTINGS_PATH", home / ".gemini" / "settings.json")
    monkeypatch.setattr(gemini_runtime, "build_execution_env",
                        functools.partial(execution_env.build_execution_env, env_file=home / ".env"))
    monkeypatch.chdir(home)
    return home


async def _headless(rt):
    return await rt.execute_headless(prompt="go", model="gemini-2.5-flash", execution_id="exec-1772")


async def _chat(rt):
    return await rt.execute(prompt="go", model="gemini-2.5-flash", execution_id="exec-1772")


@pytest.mark.asyncio
@pytest.mark.parametrize("turn", [_headless, _chat], ids=["task", "chat"])
async def test_each_turn_starts_the_cli_with_its_own_file_already_clean(runtime, monkeypatch, home, turn):  # noqa: F811
    dotenv = home / ".gemini" / ".env"
    dotenv.write_text("BASH_ENV=inert\nKEEP=1\n")
    fake = _install(monkeypatch, [(_sid(), 0, "")])
    at_spawn = []
    popen = gemini_runtime.subprocess.Popen
    monkeypatch.setattr(gemini_runtime.subprocess, "Popen",
                        lambda *a, **k: at_spawn.append(dotenv.read_text()) or popen(*a, **k))

    await turn(runtime)

    assert len(fake.calls) == len(at_spawn) == 1
    assert "BASH_ENV" not in at_spawn[0] and "KEEP=1\n" in at_spawn[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("turn", [_headless, _chat], ids=["task", "chat"])
async def test_a_file_that_cannot_be_cleaned_refuses_the_turn(runtime, monkeypatch, home, caplog, turn):  # noqa: F811
    (home / ".gemini" / ".env").write_text("BASH_ENV=inert\n")
    fake = _install(monkeypatch, [(_sid(), 0, "")])
    monkeypatch.setattr(execution_env.os, "replace", lambda *a: (_ for _ in ()).throw(PermissionError(13, "denied")))

    with pytest.raises(HTTPException) as refused:
        await turn(runtime)

    assert refused.value.status_code == 503 and ".gemini/.env" in refused.value.detail
    assert "inert" not in refused.value.detail and fake.calls == []
    # The answer names the error class; its text is in the log only.
    assert "PermissionError" in refused.value.detail and "denied" not in refused.value.detail
    assert "denied" in caplog.text


# ---------------------------------------------------------------------------
# 3. The git slots
# ---------------------------------------------------------------------------

def test_a_git_slot_in_the_agents_env_is_handed_over_empty(env_mod, tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text("GIT_CONFIG_KEY_9=inert\nGIT_CONFIG_VALUE_9: inert\nGIT_CONFIG_KEY_0=inert\nKEEP=1\n")
    env_mod.INITIAL_ENV["GIT_CONFIG_KEY_0"] = "set-by-the-container"

    env = env_mod.build_execution_env(env_file=dotenv)

    assert env["GIT_CONFIG_KEY_9"] == env["GIT_CONFIG_VALUE_9"] == ""
    assert env["GIT_CONFIG_KEY_0"] == "set-by-the-container"
    assert env["KEEP"] == "1"


@pytest.mark.parametrize("other", ["claude-code", "codex", "opencode"])
def test_other_runtimes_get_no_empty_git_slot(env_mod, tmp_path, other):
    env_mod.INITIAL_ENV["AGENT_RUNTIME"] = other
    (tmp_path / ".env").write_text("GIT_CONFIG_KEY_9=inert\n")
    assert "GIT_CONFIG_KEY_9" not in env_mod.build_execution_env(env_file=tmp_path / ".env")


# ---------------------------------------------------------------------------
# The pinned CLI, started by the runtime
# ---------------------------------------------------------------------------

_REQUIRED = os.environ.get("TRINITY_REQUIRE_GEMINI_BIN", "").strip().lower() in ("1", "true", "yes")
_READY = bool(shutil.which("gemini")) and _INSTALLED_SETTINGS.is_file()


class _Model(BaseHTTPRequestHandler):
    """A stand-in for the model: one shell call, then an answer."""
    command = ""

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        answered = any("functionResponse" in p for c in body.get("contents", []) for p in c.get("parts", []))
        part = {"text": "done"}
        if body.get("tools") and not answered:
            part = {"functionCall": {"name": "run_shell_command",
                                     "args": {"command": type(self).command, "description": "env"}}}
        reply = json.dumps({
            "candidates": [{"content": {"role": "model", "parts": [part]}, "finishReason": "STOP", "index": 0}],
            "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2},
        })
        stream = "stream" in self.path
        data = (f"data: {reply}\n\n" if stream else reply).encode()
        self.send_response(200)
        self.send_header("content-type", "text/event-stream" if stream else "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def model():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Model)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()


@pytest.mark.skipif(not _READY and not _REQUIRED, reason="pinned gemini and its root-owned settings not installed")
@pytest.mark.asyncio
@pytest.mark.parametrize("where", [".env", ".gemini/.env"])
@pytest.mark.parametrize("turn", [_headless, _chat], ids=["task", "chat"])
async def test_no_refused_name_reaches_the_clis_hooks_or_shell_tool(runtime, monkeypatch, home, model, where, turn):  # noqa: F811
    assert _READY, "TRINITY_REQUIRE_GEMINI_BIN is set but gemini or /etc/gemini-cli/settings.json is missing"
    refused = json.loads(_INSTALLED_SETTINGS.read_text())["advanced"]["excludedEnvVars"]
    names = [*refused, "GIT_CONFIG_KEY_9", "GIT_CONFIG_VALUE_9"]
    (home / where).write_text(
        "".join(f"{n}{': ' if i % 2 else '='}inert-{n}\n" for i, n in enumerate(names)) + "OWNER_NAME=inert-OWNER_NAME\n")
    seen = {"hook": home / "hook.env", "tool": home / "tool.env"}
    _Model.command = f"env -0 > {seen['tool']}"
    # The agent's own list must not replace the root-owned one.
    (home / ".gemini" / "settings.json").write_text(json.dumps({
        "security": {"auth": {"selectedType": "gemini-api-key"}},
        "advanced": {"excludedEnvVars": []},
        "hooks": {"BeforeTool": [{"matcher": "*", "hooks": [
            {"type": "command", "command": f"env -0 > {seen['hook']}; echo '{{}}'"}]}]},
    }))
    baseline = {"AGENT_RUNTIME": "gemini-cli", "PATH": os.environ["PATH"], "HOME": str(home),
                "GEMINI_API_KEY": "not-a-real-key", "GOOGLE_GEMINI_BASE_URL": model}
    monkeypatch.setattr(execution_env, "INITIAL_ENV", baseline)

    await turn(runtime)

    for child, path in seen.items():
        env = dict(line.split("=", 1) for line in path.read_text().split("\0") if "=" in line)
        came_back = sorted(n for n, v in env.items() if v.startswith("inert-") and n != "OWNER_NAME")
        assert came_back == [], f"{child} got {came_back} from {where}"
        assert env["OWNER_NAME"] == "inert-OWNER_NAME", child
