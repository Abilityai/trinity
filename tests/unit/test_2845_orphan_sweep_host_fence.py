"""The cgroup orphan sweep refuses to run anywhere but a Trinity agent container.

Run outside a container, `kill_cgroup_orphans()` reads the HOST's root
`/sys/fs/cgroup/cgroup.procs` and SIGKILLs everything it finds that it can:
it took down a developer's whole desktop session (`systemd --user`, twice)
and the GitHub Actions runner on every CI shard ("The runner has received a
shutdown signal") when a unit test's monkeypatch landed on the wrong module
copy and the real drain ran (trinity-enterprise#620, the #728 class). The
test-side fixes live in test_drain_bounded.py and tests/lint_sys_modules.py;
this is the production fence that does not depend on them: a container's
root cgroup lists PID 1, a host's never does.

PID 1 alone is not enough. A CI job that runs inside a container (a GitLab
Docker executor, a GitHub `container:` job, `docker run … pytest`) sees its
OWN container's root cgroup, which lists PID 1 (the job shell). The fence
passed there, and a test that reached the real sweep SIGKILLed the sibling
xdist workers: thousands of tests never ran and none of them reported a
failure. The signal guard (tests/signal_guard.py) cannot catch it, because the
siblings share the session cgroup. So the sweep now also requires the marker
file the agent base image writes, `/opt/trinity/agent-container`: a positive
fact about the environment, not an inference from the cgroup.

Loaded straight from the file (no `agent_server` package registration), so
this file can never be the evictor it guards against.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

_SWEEP = Path(__file__).resolve().parents[2] / "docker" / "base-image" / "agent_server" / "utils" / "orphan_sweep.py"


_DOCKERFILE = Path(__file__).resolve().parents[2] / "docker" / "base-image" / "Dockerfile"


@pytest.fixture
def sweep(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(_SWEEP.parent))
    spec = importlib.util.spec_from_file_location("orphan_sweep_fence_2845", _SWEEP)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    # Nothing in this file may ever signal a real process.
    sent = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    mod._sent = sent
    # Point the marker at a scratch path. Absent unless a test creates it, so
    # no test here depends on what the machine running it happens to have.
    mod._marker = tmp_path / "agent-container"
    # raising=False keeps the regression tests meaningful against a module
    # that predates the marker: they then FAIL on behaviour, not on setup.
    monkeypatch.setattr(mod, "_AGENT_CONTAINER_MARKER", mod._marker, raising=False)
    return mod


def _in_agent_container(sweep):
    sweep._marker.write_text("trinity agent container\n")


def test_pid_1_is_the_container_root_signal(sweep):
    assert sweep.cgroup_is_container_root([1, 7, 42]) is True
    assert sweep.cgroup_is_container_root([7, 42]) is False
    assert sweep.cgroup_is_container_root([]) is False


def test_a_host_root_cgroup_is_never_swept(sweep, monkeypatch, caplog):
    """The host shape: a populated list without PID 1 (systemd keeps itself
    in init.scope). Nothing is killed, even a pid outside the allowlist."""
    monkeypatch.setattr(sweep, "read_cgroup_procs", lambda *a, **k: [4242, 4243, os.getpid()])
    monkeypatch.setattr(sweep, "resolve_allowlist", lambda *a, **k: {os.getpid()})
    with caplog.at_level("WARNING"):
        killed = sweep.kill_cgroup_orphans()
    assert killed == 0
    assert sweep._sent == []
    assert any("not a Trinity agent container" in r.getMessage() for r in caplog.records)


def test_a_container_root_cgroup_is_still_swept(sweep, monkeypatch):
    """The fence must not disable the real thing: in an agent container (the
    marker present, PID 1 listed) the orphan outside the allowlist is
    (dry-run) counted exactly as before."""
    _in_agent_container(sweep)
    monkeypatch.setattr(sweep, "read_cgroup_procs", lambda *a, **k: [1, 4242, os.getpid()])
    monkeypatch.setattr(sweep, "resolve_allowlist", lambda *a, **k: {1, os.getpid()})
    assert sweep.kill_cgroup_orphans(dry_run=True) == 1
    assert sweep._sent == []  # dry_run
    assert sweep.kill_cgroup_orphans() == 1
    assert [pid for pid, _ in sweep._sent] == [4242]


def test_an_unreadable_cgroup_file_still_skips(sweep, monkeypatch):
    monkeypatch.setattr(sweep, "read_cgroup_procs", lambda *a, **k: None)
    assert sweep.kill_cgroup_orphans() == 0
    assert sweep._sent == []


def test_a_ci_job_container_is_never_swept(sweep, monkeypatch, caplog):
    """The CI-container shape: PID 1 IS listed (the job shell is the
    container's init), the sibling test workers sit beside this process in
    the same root cgroup, and there is no agent-container marker. Nothing is
    killed, and the refusal names the missing marker."""
    worker_a, worker_b = 4242, 4243           # sibling xdist workers
    monkeypatch.setattr(sweep, "read_cgroup_procs", lambda *a, **k: [1, worker_a, worker_b, os.getpid()])
    monkeypatch.setattr(sweep, "resolve_allowlist", lambda *a, **k: {1, os.getpid()})
    with caplog.at_level("WARNING"):
        assert sweep.kill_cgroup_orphans() == 0
        assert sweep.kill_cgroup_orphans(dry_run=True) == 0
    assert sweep._sent == []
    assert any("not a Trinity agent container" in r.getMessage() for r in caplog.records)


def test_the_marker_is_checked_before_the_cgroup_is_read(sweep, monkeypatch):
    """Outside an agent container the sweep does not even look at the
    cgroup: the refusal cannot depend on what that file says."""
    def _must_not_read(*a, **k):
        raise AssertionError("read the cgroup outside an agent container")
    monkeypatch.setattr(sweep, "read_cgroup_procs", _must_not_read)
    assert sweep.kill_cgroup_orphans() == 0


def test_the_marker_alone_does_not_open_the_fence(sweep, monkeypatch, caplog):
    """Both facts are required: a marker where the root cgroup.procs does not
    list PID 1 (a host that somehow has the file) is still refused."""
    _in_agent_container(sweep)
    monkeypatch.setattr(sweep, "read_cgroup_procs", lambda *a, **k: [4242, os.getpid()])
    monkeypatch.setattr(sweep, "resolve_allowlist", lambda *a, **k: {os.getpid()})
    with caplog.at_level("WARNING"):
        assert sweep.kill_cgroup_orphans() == 0
    assert sweep._sent == []
    assert any("not a container root" in r.getMessage() for r in caplog.records)


def test_is_agent_container_reads_only_the_marker(sweep):
    assert sweep.is_agent_container() is False
    sweep._marker.mkdir()                     # a directory is not the marker
    assert sweep.is_agent_container() is False
    sweep._marker.rmdir()
    _in_agent_container(sweep)
    assert sweep.is_agent_container() is True


def test_the_image_writes_the_marker_the_sweep_reads(sweep):
    """The marker is a contract between two files. Renamed on one side only,
    the sweep would silently stop running in every agent container, so the
    path the module reads must be the path the Dockerfile writes."""
    spec = importlib.util.spec_from_file_location("orphan_sweep_fence_2845_real", _SWEEP)
    real = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real)
    path = str(real._AGENT_CONTAINER_MARKER)
    assert path == "/opt/trinity/agent-container"
    assert f"> {path}" in _DOCKERFILE.read_text(), (
        f"docker/base-image/Dockerfile must create {path}")
