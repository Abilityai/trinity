"""The unit suite never signals a sibling process in its own cgroup (#5297).

Inside an agent container every execution shares one cgroup, so the signal
guard's cgroup rule let a test that reached the real orphan sweep SIGKILL the
other executions' runtimes and MCP servers. These tests stand up a DECOY: a
process in the same cgroup and under the same uid, started after the session,
that is not a child of pytest and does not carry the session's token — the
shape of a sibling execution. It must survive every signal a test sends it,
including one sent by the real sweep. A process a test started must stay
killable, also once it has detached from its parent.
"""
from __future__ import annotations

import importlib.util
import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

import signal_guard as sg

pytestmark = pytest.mark.skipif(
    os.kill is not sg.guarded_kill,
    reason="signal guard not installed (no readable /proc cgroup on this host)",
)

_SWEEP = (
    Path(__file__).resolve().parents[2]
    / "docker" / "base-image" / "agent_server" / "utils" / "orphan_sweep.py"
)
_SH = "/bin/sh"


@pytest.fixture(autouse=True)
def _own_violations():
    """Refusals made ON PURPOSE here must not fail the test at teardown."""
    yield
    sg.consume_violations()


def _alive(pid: int) -> bool:
    return not sg._is_gone(pid)


def _wait_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.02)
    return False


def _read_pid(path: Path, timeout: float = 5.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        text = path.read_text().strip() if path.exists() else ""
        if text:
            return int(text)
        time.sleep(0.02)
    raise AssertionError("helper never reported the detached pid")


@pytest.fixture
def decoy(tmp_path):
    """A sibling: same cgroup, same uid, NOT a descendant of this process and
    no session token in its environment. Started with `os.posix_spawn` and an
    empty environment (not `subprocess.Popen`, which the guard tags), in its
    own process group; the shell in between exits so `sleep` is reparented
    away from pytest, exactly as a sibling execution never was ours."""
    pidfile = tmp_path / "decoy.pid"
    sh = os.posix_spawn(
        _SH, [_SH, "-c", f"sleep 300 >/dev/null 2>&1 & echo $! > {pidfile}"],
        {}, setpgroup=0,
    )
    os.waitpid(sh, 0)
    pid = _read_pid(pidfile)
    assert not sg._descends_from_session(pid), "decoy must not be our descendant"
    assert not sg._carries_session_token(pid), "decoy must not carry the token"
    assert sg._in_session_cgroup(pid), "decoy must share the session cgroup"
    yield pid
    # The decoy is this test's own fixture; end it with the real killer.
    try:
        sg._real_kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def test_a_sibling_in_the_session_cgroup_cannot_be_killed(decoy):
    with pytest.raises(sg.ForeignProcessSignal, match="not started by the test session"):
        os.kill(decoy, signal.SIGKILL)
    assert _alive(decoy)
    assert len(sg.consume_violations()) == 1


def test_a_siblings_process_group_cannot_be_killed(decoy):
    with pytest.raises(sg.ForeignProcessSignal, match="did not start"):
        os.killpg(os.getpgid(decoy), signal.SIGKILL)
    assert _alive(decoy)


def test_the_liveness_probe_still_reaches_a_sibling(decoy):
    os.kill(decoy, 0)  # delivers nothing; must not be refused
    assert sg.consume_violations() == []


def test_the_real_sweep_cannot_kill_a_sibling(decoy, monkeypatch):
    """The path from #5297: a test reaches `kill_cgroup_orphans` inside an
    agent container. The sweep's own fences pass there; the guard is the last
    thing between it and the sibling. Its cgroup read is narrowed to the
    decoy (PID 1 kept so the container-root fence passes) — nothing else in
    this container is ever offered to it."""
    monkeypatch.syspath_prepend(str(_SWEEP.parent))
    spec = importlib.util.spec_from_file_location("orphan_sweep_5297", _SWEEP)
    sweep = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(sweep)
    monkeypatch.setattr(sweep, "is_agent_container", lambda: True)
    monkeypatch.setattr(sweep, "read_cgroup_procs", lambda *a, **k: [1, decoy])
    monkeypatch.setattr(sweep, "resolve_allowlist", lambda *a, **k: {1, os.getpid()})

    with pytest.raises(sg.ForeignProcessSignal):
        sweep.kill_cgroup_orphans()
    assert _alive(decoy), "the sweep killed a sibling process"


def test_a_sibling_carrying_another_sessions_token_is_still_refused(tmp_path):
    """The token vouches only for THIS session's random value; the variable
    name alone, set by anyone, turns nothing off."""
    pidfile = tmp_path / "pid"
    sh = os.posix_spawn(
        _SH, [_SH, "-c", f"sleep 300 >/dev/null 2>&1 & echo $! > {pidfile}"],
        {sg._TOKEN_VAR: "0" * 32}, setpgroup=0,
    )
    os.waitpid(sh, 0)
    pid = _read_pid(pidfile)
    try:
        with pytest.raises(sg.ForeignProcessSignal):
            os.kill(pid, signal.SIGKILL)
        assert _alive(pid)
    finally:
        sg._real_kill(pid, signal.SIGKILL)


def test_a_child_this_test_started_stays_killable_after_it_detaches(tmp_path):
    """Detached (new session, parent gone, reparented away from pytest) and
    started with an explicit env that names no token: still ours."""
    pidfile = tmp_path / "pid"
    proc = subprocess.Popen(
        [_SH, "-c", f"sleep 300 >/dev/null 2>&1 & echo $! > {pidfile}"],
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        start_new_session=True,
    )
    proc.wait()
    pid = _read_pid(pidfile)
    assert not sg._descends_from_session(pid), "child should have detached"
    os.kill(pid, signal.SIGKILL)
    assert _wait_gone(pid)
    assert sg.consume_violations() == []


def test_a_detached_child_inheriting_the_environment_is_killable_by_group(tmp_path):
    pidfile = tmp_path / "pid"
    sh = os.posix_spawn(
        _SH, [_SH, "-c", f"sleep 300 >/dev/null 2>&1 & echo $! > {pidfile}"],
        dict(os.environ), setpgroup=0,
    )
    os.waitpid(sh, 0)
    pid = _read_pid(pidfile)
    assert not sg._descends_from_session(pid)
    os.killpg(os.getpgid(pid), signal.SIGKILL)
    assert _wait_gone(pid)
    assert sg.consume_violations() == []
