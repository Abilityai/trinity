"""A person's shell in a Codex agent uses the folder the agent's turns use
(abilityai/trinity-enterprise#1901).

`codex` keeps its login in CODEX_HOME. The turns run with the value of
`codex_runtime._codex_home()`; a terminal session and an SSH session get the same
one, so a plain `codex login` there is the login the turns read. Only on an agent
that runs on Codex: `startup.sh` makes the folder there and nowhere else, and the
CLI refuses to start when CODEX_HOME names a folder that does not exist.
"""
from __future__ import annotations

import ast
import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the sibling below

from test_ent863_terminal_close import (  # noqa: E402,F401 - fixtures, by name
    AGENT, _Browser, _Docker, _finish, _until, _wire_agent_door, db_backend, lc, people, terminal,
)

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[2]

# The container's own environment, and what `codex` must then use.
CODEX = {
    "as created": {"AGENT_RUNTIME": "codex", "TMPDIR": "/home/developer/.tmp"},
    "no TMPDIR": {"AGENT_RUNTIME": "codex"},
    "empty TMPDIR": {"AGENT_RUNTIME": "codex", "TMPDIR": ""},
    "own TMPDIR": {"AGENT_RUNTIME": "codex", "TMPDIR": "/data/scratch"},
    "own CODEX_HOME": {"AGENT_RUNTIME": "codex", "TMPDIR": "/data/scratch", "CODEX_HOME": "/data/my codex"},
}
OTHERS = {
    "claude": {"AGENT_RUNTIME": "claude-code", "TMPDIR": "/home/developer/.tmp"},
    "gemini": {"AGENT_RUNTIME": "gemini-cli", "TMPDIR": "/home/developer/.tmp"},
    "opencode": {"AGENT_RUNTIME": "opencode", "TMPDIR": "/home/developer/.tmp"},
    "unnamed": {"TMPDIR": "/home/developer/.tmp"},
}


def _of_the_turns(env, monkeypatch):
    """What the agent's turns use in a container with this environment."""
    from agent_server.services.codex_runtime import _codex_home
    for name in ("CODEX_HOME", "TMPDIR"):
        monkeypatch.delenv(name, raising=False)
        if name in env:
            monkeypatch.setenv(name, env[name])
    return _codex_home()


# --- the terminal ------------------------------------------------------------

def _terminal_env(monkeypatch, env, mode):
    """The variables the real door starts the terminal's shell with."""
    docker = _Docker()
    decode = _wire_agent_door(monkeypatch, docker)
    container = SimpleNamespace(
        id="cid-1", name=f"agent-{AGENT}", status="running",
        attrs={"Config": {"Env": [f"{k}={v}" for k, v in env.items()]}})
    door = terminal.TerminalSessionManager.handle_terminal_session
    monkeypatch.setitem(door.__globals__, "get_agent_container", lambda *_a, **_k: container)

    async def scenario():
        browser = _Browser()
        task = asyncio.ensure_future(
            terminal.TerminalSessionManager().handle_terminal_session(browser, AGENT, mode, decode))
        await _until(browser.started, "the session to start")
        await browser.inbox.put({"type": "websocket.disconnect"})
        docker.peer.close()
        await _finish(task)
    asyncio.run(scenario())
    return docker.created[0]["environment"]


@pytest.mark.parametrize("mode", ["bash", "codex"])
@pytest.mark.parametrize("env", CODEX.values(), ids=CODEX)
def test_a_terminal_on_a_codex_agent(people, lc, monkeypatch, env, mode):  # noqa: F811
    given = _terminal_env(monkeypatch, {**env, "OF_THE_CONTAINER": "x"}, mode)
    assert given.get("CODEX_HOME") == _of_the_turns(env, monkeypatch)
    # Nothing else of the container's environment is passed on.
    assert set(given) == {"CODEX_HOME", "TERM", "COLORTERM", terminal.TERMINAL_SESSION_ENV}


@pytest.mark.parametrize("env", OTHERS.values(), ids=OTHERS)
def test_a_terminal_on_another_agent(people, lc, monkeypatch, env):  # noqa: F811
    assert "CODEX_HOME" not in _terminal_env(monkeypatch, env, "bash")


# --- SSH ---------------------------------------------------------------------

def _start_script():
    tree = ast.parse((_ROOT / "src/backend/services/ssh_service.py").read_text())
    command = next(ast.literal_eval(n.value) for n in tree.body if isinstance(n, ast.Assign)
                   and n.targets[0].id == "SSHD_START_CMD")
    assert command[:2] == ["sh", "-c"] and len(command) == 3
    return command[2]


def _sshd_arguments(tmp_path, env, *, running=False):
    """Run the real start command with stand-ins for `sshd` and `pgrep`. Returns
    sshd's arguments, or None when it was not started."""
    bin_dir, out = tmp_path / "bin", tmp_path / "arguments"
    bin_dir.mkdir()
    for name, body in (("sshd", f'printf "%s\\n" started "$@" > {out}'),
                       ("pgrep", f"exit {0 if running else 1}")):
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / name).chmod(0o755)
    script = _start_script()
    assert "/usr/sbin/sshd" in script and "/var/run/sshd" in script
    script = script.replace("/usr/sbin/sshd", str(bin_dir / "sshd"))
    script = script.replace("/var/run/sshd", str(tmp_path / "run"))
    done = subprocess.run(
        [shutil.which("dash") or "sh", "-c", script], capture_output=True, text=True, timeout=20,
        env={**env, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"})
    assert done.returncode == 0, done.stderr
    return out.read_text().splitlines()[1:] if out.exists() else None


@pytest.mark.parametrize("env", CODEX.values(), ids=CODEX)
def test_an_ssh_session_on_a_codex_agent(tmp_path, monkeypatch, env):
    """sshd passes none of the container's environment on, so it is told the one
    value. Quoted: sshd splits the option at spaces."""
    home = _of_the_turns(env, monkeypatch)
    assert _sshd_arguments(tmp_path, env) == ["-o", f'SetEnv="CODEX_HOME={home}"']


@pytest.mark.parametrize("env", OTHERS.values(), ids=OTHERS)
def test_an_ssh_session_on_another_agent(tmp_path, env):
    assert _sshd_arguments(tmp_path, env) == []


@pytest.mark.parametrize("home", ['/data/a"b', '/data/x" "OTHER=y', "/data/a\\b", "/data/a\nb"],
                         ids=["quote", "second variable", "backslash", "line break"])
def test_a_value_the_ssh_option_cannot_hold_is_left_out(tmp_path, home):
    """sshd would refuse the option and not start, or read more than one variable.
    Without it the session starts, and the person names the folder themselves."""
    assert _sshd_arguments(tmp_path, {"AGENT_RUNTIME": "codex", "CODEX_HOME": home}) == []


@pytest.mark.parametrize("home", ["/data/$(id)", "/data/`id`", "/data/it's # here", "/data/дім"])
def test_a_value_is_passed_on_as_it_is(tmp_path, home):
    env = {"AGENT_RUNTIME": "codex", "CODEX_HOME": home}
    assert _sshd_arguments(tmp_path, env) == ["-o", f'SetEnv="CODEX_HOME={home}"']


def test_a_running_ssh_server_is_left_alone(tmp_path):
    assert _sshd_arguments(tmp_path, CODEX["as created"], running=True) is None


def test_no_sshd_setting_of_the_image_takes_the_place_of_ours():
    """sshd uses the first `SetEnv` it reads and ignores the others."""
    assert "setenv" not in (_ROOT / "docker/base-image/sshd_trinity.conf").read_text().lower()


# --- the condition -----------------------------------------------------------

def test_the_folder_is_made_for_the_same_agents():
    """`startup.sh` makes the folder under the same condition and by the same rule."""
    startup = (_ROOT / "docker/base-image/startup.sh").read_text()
    block = startup[startup.index('if [ "${AGENT_RUNTIME}" = "codex" ]; then'):]
    block = block[:block.index("\nfi\n")]
    assert 'CODEX_HOME_DIR="${CODEX_HOME:-${AGENT_TMPDIR}/codex}"' in block
    assert 'mkdir -p "${CODEX_HOME_DIR}"' in block
    assert 'AGENT_TMPDIR="${TMPDIR:-/home/developer/.tmp}"' in startup
