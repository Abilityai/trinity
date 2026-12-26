"""#5383 — two runs at once on an OpenCode agent must not kill each other.

Reproduced in a Linux container with the pinned OpenCode 1.18.32 and the real
cgroup sweep: every drain-time sweep that ran while a second task was starting
SIGKILLed that task's ``opencode --version`` availability probe (rc -9), and the
runtime then answered "OpenCode CLI is not available in this container". The
probe is a child of the agent server that nothing registered, so the sweep
cannot tell it from an orphan.

What these tests hold:

* the availability probe is on the sweep allowlist for as long as it runs, is
  not spawned again on every turn once the CLI has answered, and a probe killed
  by a signal is never read as "the CLI is not installed";
* a sweep that starts while a run is being spawned (between ``Popen`` and the
  registry entry) waits for the entry, so it cannot take the new run for an
  orphan;
* a process still in an in-flight run's process group survives a sweep even
  after its parent exited and it was reparented to PID 1.

Module under test: docker/base-image/agent_server/services/opencode_runtime.py,
agent_server/utils/orphan_sweep.py, agent_server/utils/orphan_allowlist.py.
"""
from __future__ import annotations

import asyncio
import importlib
import os
import stat
import threading
import time
from pathlib import Path

import pytest

from agent_server.services import opencode_runtime
from agent_server.services.process_registry import ProcessRegistry
from agent_server.utils import orphan_allowlist as oa
from agent_server.utils.orphan_sweep import spawn_guard

from unit import _ent1350_agent as agent

pytestmark = pytest.mark.unit

# Ends a hang, times nothing: a loaded runner may take seconds over one step.
_HANG_SEC = 30


# -- the availability probe -----------------------------------------------------


def _fake_cli(tmp_path: Path, body: str) -> Path:
    """An ``opencode`` on PATH whose ``--version`` runs ``body`` (sh)."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    script = bin_dir / "opencode"
    script.write_text("#!/bin/sh\n" + body + "\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return bin_dir


@pytest.fixture
def cli(tmp_path, monkeypatch):
    """Point PATH at a fake CLI and forget any earlier answer."""

    def install(body: str) -> Path:
        bin_dir = _fake_cli(tmp_path, body)
        monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
        return bin_dir

    monkeypatch.setattr(opencode_runtime, "_CLI_ANSWERED", False, raising=False)
    # A probe that times out is read as "installed": a slow start of the fake
    # must not answer for it.
    monkeypatch.setattr(opencode_runtime, "_PROBE_TIMEOUT_SEC", 2 * _HANG_SEC)
    registry = ProcessRegistry()
    monkeypatch.setattr(opencode_runtime, "get_process_registry", lambda: registry)
    install.registry = registry
    return install


def _runtime():
    return opencode_runtime.OpenCodeRuntime()


def test_a_probe_killed_by_a_signal_is_not_reported_absent(cli):
    # Exactly what the sweep did to the probe: SIGKILL mid-run.
    cli("kill -9 $$")
    assert _runtime().is_available() is True


def test_a_missing_cli_is_still_reported_absent(cli, tmp_path, monkeypatch):
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    assert _runtime().is_available() is False


def test_a_cli_that_fails_is_still_reported_absent(cli):
    cli("echo broken >&2; exit 1")
    assert _runtime().is_available() is False


def test_the_probe_is_on_the_sweep_allowlist_while_it_runs(cli, tmp_path):
    pid_file, release = tmp_path / "probe.pid", tmp_path / "release"
    # The probe runs until the test has read the allowlist.
    cli(f'echo $$ > "{pid_file}"; while [ ! -e "{release}" ]; do sleep 0.05; done; echo 1.18.32')
    result = {}
    worker = threading.Thread(target=lambda: result.setdefault("ok", _runtime().is_available()))
    worker.start()
    try:
        deadline = time.monotonic() + _HANG_SEC
        while not pid_file.exists() or not pid_file.read_text().strip():
            assert time.monotonic() < deadline, "the fake CLI never started"
            time.sleep(0.02)
        probe_pid = int(pid_file.read_text())
        # Read as a sweep does (#5473): the probe writes its pid before the
        # spawner has recorded it, and the spawner holds the guard until then.
        with spawn_guard():
            assert probe_pid in cli.registry.active_execution_pids()
    finally:
        release.touch()
        worker.join(_HANG_SEC)
    assert result == {"ok": True}
    # And it is dropped again once the probe has ended.
    assert probe_pid not in cli.registry.active_execution_pids()


def test_the_cli_is_not_probed_again_once_it_answered(cli, tmp_path):
    count = tmp_path / "count"
    cli(f'echo x >> "{count}"; echo 1.18.32')
    rt = _runtime()
    assert rt.is_available() is True
    assert rt.is_available() is True
    assert _runtime().is_available() is True
    assert count.read_text().count("x") == 1


def test_a_failed_probe_is_asked_again(cli, tmp_path):
    count = tmp_path / "count"
    cli(f'echo x >> "{count}"; exit 1')
    assert _runtime().is_available() is False
    assert _runtime().is_available() is False
    assert count.read_text().count("x") == 2


# -- a sweep during a spawn ------------------------------------------------------


class _LiveProc(agent._Proc):
    """Alive (``poll() is None``) until the turn waits on it, and the wait holds
    until the sweep under test has finished, so the sweep reads a live run."""

    def __init__(self, *a, sweep_done: threading.Event, **k):
        super().__init__(*a, **k)
        self._waited = False
        self._sweep_done = sweep_done

    def poll(self):
        return self._rc if self._waited else None

    def wait(self, timeout=None):
        self._sweep_done.wait(_HANG_SEC)
        self._waited = True
        return self._rc


@pytest.mark.asyncio
async def test_a_sweep_during_a_spawn_does_not_take_the_new_run_for_an_orphan(
    monkeypatch, tmp_path
):
    """Another run's drain sweeps while this run is between ``Popen`` and its
    registry entry. The new run's pid must be in that sweep's allowlist."""
    box = agent.Container(monkeypatch, tmp_path, agent.managed_baseline())
    registry = ProcessRegistry()
    box.registry = registry
    monkeypatch.setattr(opencode_runtime, "get_process_registry", lambda: registry)
    # The drain-time sweep reads the registry through a call-time import.
    pr = importlib.import_module("agent_server.services.process_registry")
    monkeypatch.setattr(pr, "get_process_registry", lambda: registry)

    sweep = importlib.import_module("agent_server.utils.orphan_sweep")
    pgroup = importlib.import_module("agent_server.utils.subprocess_pgroup")
    seen: list = []
    killed: list = []
    monkeypatch.setattr(sweep, "is_agent_container", lambda: True)
    monkeypatch.setattr(sweep, "read_cgroup_procs", lambda *a, **k: [1, 4242])
    monkeypatch.setattr(sweep, "cgroup_is_container_root", lambda pids: True)

    def allowlist(sweep_pid, *, extra_pids=()):
        seen.append(set(extra_pids))
        return {1} | set(extra_pids)

    monkeypatch.setattr(sweep, "resolve_allowlist", allowlist)
    monkeypatch.setattr(sweep.os, "kill", lambda pid, sig: killed.append(pid))

    sweep_done = threading.Event()

    def other_runs_drain():
        try:
            asyncio.run(pgroup.drain_reader_threads(agent._Proc([], "", 0)))
        finally:
            sweep_done.set()

    def popen(cmd, *a, **k):
        box.calls.append({"cmd": list(cmd), "env": dict(k["env"]),
                          "raw": "{}", "top": k["env"]["OPENCODE_CONFIG_CONTENT"]})
        sweeper = threading.Thread(target=other_runs_drain, daemon=True)
        sweeper.start()
        # Give the sweep every chance to run before this spawn registers.
        sweeper.join(0.5)
        return _LiveProc(box.out["stdout"], box.out["stderr"], box.out["rc"],
                         sweep_done=sweep_done)

    monkeypatch.setattr(opencode_runtime.subprocess, "Popen", popen)
    await box.run()
    assert sweep_done.wait(_HANG_SEC)
    assert seen and 4242 in seen[-1], seen
    assert killed == []


# -- the allowlist ---------------------------------------------------------------


_PPID = {1: 0, 100: 1, 200: 100, 300: 1, 400: 1}
_PGID = {1: 1, 100: 1, 200: 200, 300: 200, 400: 400}


@pytest.fixture
def fake_proc(monkeypatch):
    monkeypatch.setattr(oa.os, "listdir", lambda path: [str(pid) for pid in _PPID])
    monkeypatch.setattr(oa, "_read_ppid", lambda pid: _PPID.get(pid))
    monkeypatch.setattr(oa, "_read_pgid", lambda pid: _PGID.get(pid), raising=False)
    monkeypatch.setattr(oa, "_read_comm", lambda pid: None)
    monkeypatch.setattr(oa, "_read_cmdline", lambda pid: None)
    monkeypatch.setattr(oa.os, "getpgrp", lambda: 1)


def test_a_reparented_member_of_an_in_flight_run_group_survives(fake_proc):
    # 200 is an in-flight run (its own group). 300 was started inside that run
    # and its parent exited, so it is a child of PID 1 now, still in group 200.
    allowed = oa.resolve_allowlist(100, extra_pids=[200, 200], cmdline_patterns=[])
    assert 300 in allowed
    # 400 belongs to no in-flight run: still an orphan.
    assert 400 not in allowed


def test_the_sweepers_own_group_is_never_expanded(fake_proc, monkeypatch):
    # A pid named in the allowlist that leads the sweeper's own group must not
    # protect that whole group: it holds every child of the agent server,
    # orphans included.
    monkeypatch.setattr(oa.os, "getpgrp", lambda: 200)
    allowed = oa.resolve_allowlist(100, extra_pids=[200], cmdline_patterns=[])
    assert 300 not in allowed
