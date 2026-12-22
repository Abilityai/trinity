"""The orphan sweep must never signal pid 0 (or pid 1).

cgroup v2 lists a process whose pid is not visible in the reader's pid namespace as `0` in
`cgroup.procs`. `docker exec` produces exactly that: runc's helper joins the container cgroup
before it enters the container's pid namespace. A sweep that runs in that window sees pid 0,
finds it missing from the allowlist and calls `os.kill(0, SIGKILL)`, which signals the
caller's own process group: the agent server and everything it started. Observed on a v1.1.0
deployment: "[OrphanSweep] SIGKILL cgroup orphan: pid=0 pgid=1 cmd=?" followed by
"agent server exited (code 137)", four times in two days on one agent and once on three others.
"""
import importlib.util
import os
from pathlib import Path

import pytest

_SWEEP = Path(__file__).resolve().parents[2] / "docker" / "base-image" / "agent_server" / "utils" / "orphan_sweep.py"


@pytest.fixture
def sweep(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(_SWEEP.parent))
    spec = importlib.util.spec_from_file_location("orphan_sweep_pid0", _SWEEP)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    sent = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    mod._sent = sent
    marker = tmp_path / "agent-container"
    marker.write_text("trinity agent container\n")
    monkeypatch.setattr(mod, "_AGENT_CONTAINER_MARKER", marker, raising=False)
    return mod


def test_pid_0_from_a_racing_docker_exec_is_never_signalled(sweep, monkeypatch):
    monkeypatch.setattr(sweep, "read_cgroup_procs", lambda *a, **k: [1, 0, 4242, os.getpid()])
    monkeypatch.setattr(sweep, "resolve_allowlist", lambda *a, **k: {1, os.getpid()})
    assert sweep.kill_cgroup_orphans() == 1
    assert sweep._sent and all(pid > 1 for pid, _ in sweep._sent), sweep._sent
    assert [pid for pid, _ in sweep._sent] == [4242]


def test_dry_run_does_not_count_pid_0(sweep, monkeypatch):
    monkeypatch.setattr(sweep, "read_cgroup_procs", lambda *a, **k: [1, 0, 0, os.getpid()])
    monkeypatch.setattr(sweep, "resolve_allowlist", lambda *a, **k: {1, os.getpid()})
    assert sweep.kill_cgroup_orphans(dry_run=True) == 0
    assert sweep.kill_cgroup_orphans() == 0
    assert sweep._sent == []


def test_negative_and_pid_1_are_never_signalled_even_if_not_allowlisted(sweep, monkeypatch):
    monkeypatch.setattr(sweep, "read_cgroup_procs", lambda *a, **k: [1, -1, 0, os.getpid()])
    monkeypatch.setattr(sweep, "resolve_allowlist", lambda *a, **k: {os.getpid()})
    assert sweep.kill_cgroup_orphans() == 0
    assert sweep._sent == []
