"""A member of the test's own process group that is mid-exit is not foreign (#5297).

Captured at a real refusal in `test_subprocess_pgroup.py::TestDrainReaderThreads`
(1 in ~6 runs in an agent container): the harness grandchild had just been
SIGKILLed. `/proc/<pid>/status` read `State: R`, `PPid: 1` and had NO `VmSize:`
line; `maps` was empty; `environ` failed with EACCES; the `stat` flags were
`0x40044c` (PF_EXITING set). The kernel had already dropped its memory map
(`exit_mm`), so the session token could no longer be read from its environment,
and its parent was gone, so the parent chain no longer led to pytest. It was
not yet a zombie, so the `_is_gone` re-check did not rescue it either. The group
the test started was refused.

The rule: a member counts as exiting only when BOTH hold — the kernel flags it
PF_EXITING (and it is not a kernel thread), and a readable `status` shows no
memory map. Anything less stays refused: the decoy with an empty environment
(memory map present), a kernel thread (never has a memory map), a member whose
`status` is unreadable, and a member that is exiting but still holds its map
(its environment is still readable then, so the token check already applies).

Every `/proc` read goes to a fake tree under `tmp_path`, and the guard's REAL
killers are replaced by recorders, so nothing here is ever delivered.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

import signal_guard as sg

pytestmark = pytest.mark.skipif(
    os.kill is not sg.guarded_kill,
    reason="signal guard not installed (no readable /proc cgroup on this host)",
)

# Above the kernel's pid_max ceiling (4194304), so it can never name a real process.
_PID = 4_194_999
_PF_EXITING = 0x00000004
_PF_KTHREAD = 0x00200000
_CAPTURED_FLAGS = 0x40044C  # the flags read at the real refusal


@pytest.fixture(autouse=True)
def _own_violations():
    yield
    sg.consume_violations()


@pytest.fixture
def delivered(monkeypatch):
    """The guard's real killers, replaced by recorders that deliver nothing."""
    calls: list = []
    monkeypatch.setattr(sg, "_real_kill", lambda pid, sig: calls.append(("kill", pid, sig)))
    monkeypatch.setattr(sg, "_real_killpg", lambda pg, sig: calls.append(("killpg", pg, sig)))
    return calls


def _fake_member(monkeypatch, tmp_path: Path, *, flags: int, vm: bool,
                 status_readable: bool = True, environ: bytes | None = None) -> None:
    """A member of the group: in the session cgroup, parent gone (PPid 1),
    no session token reachable, with the given exit-state evidence."""
    proc = tmp_path / "proc"
    d = proc / str(_PID)
    d.mkdir(parents=True)
    (d / "cgroup").write_text(f"0::{sg._session_cgroup}\n")
    lines = ["Name:\tpython", "State:\tR (running)", f"Tgid:\t{_PID}", "PPid:\t1"]
    if vm:
        lines += ["VmSize:\t   12345 kB", "VmRSS:\t    6789 kB"]
    lines.append("Threads:\t1")
    if status_readable:
        (d / "status").write_text("\n".join(lines) + "\n")
    else:
        (d / "status").mkdir()  # any read fails with an OSError that is not "gone"
    (d / "stat").write_text(
        f"{_PID} (python) R 1 {_PID} {_PID} 0 -1 {flags} 0 0 0 0 0 0 0 0 20 0 1 0\n"
    )
    if environ is None:
        (d / "environ").mkdir()  # unreadable, as EACCES was at the real refusal
    else:
        (d / "environ").write_bytes(environ)
    monkeypatch.setattr(sg, "_PROC", proc)
    monkeypatch.setattr(sg, "_pgid_members", lambda g: [_PID] if g == _PID else [])


def test_an_exiting_member_of_the_tests_own_group_is_not_refused(monkeypatch, tmp_path, delivered):
    """The captured state. Red without the exiting-member rule: refused with
    'did not start (#5297)'."""
    _fake_member(monkeypatch, tmp_path, flags=_CAPTURED_FLAGS, vm=False)
    os.killpg(_PID, 9)
    assert delivered == [("killpg", _PID, 9)]
    assert sg.consume_violations() == []


def test_an_exiting_process_signalled_directly_is_not_refused(monkeypatch, tmp_path, delivered):
    _fake_member(monkeypatch, tmp_path, flags=_CAPTURED_FLAGS, vm=False)
    os.kill(_PID, 9)
    assert delivered == [("kill", _PID, 9)]
    assert sg.consume_violations() == []


@pytest.mark.parametrize("case", [
    # The decoy's shape: an empty environment, memory map present, not exiting.
    dict(flags=0x400100, vm=True, environ=b""),
    # An empty environment alone is not exiting, even with the map gone.
    dict(flags=0x400100, vm=False, environ=b""),
    # Exiting but still holding its map: its environment is readable, the
    # token check applies, and this one carries no token.
    dict(flags=_CAPTURED_FLAGS, vm=True, environ=b"PATH=/usr/bin\0"),
    # A kernel thread never has a memory map; PF_EXITING does not make it ours.
    dict(flags=_PF_KTHREAD | _PF_EXITING, vm=False),
    dict(flags=_PF_KTHREAD, vm=False),
    # Exiting per the flags, but its status cannot be read: no evidence of the map.
    dict(flags=_CAPTURED_FLAGS, vm=False, status_readable=False),
], ids=["decoy-empty-env", "empty-env-no-map", "exiting-with-map",
        "kthread-exiting", "kthread", "status-unreadable"])
def test_a_member_without_proof_of_exit_stays_refused(monkeypatch, tmp_path, delivered, case):
    _fake_member(monkeypatch, tmp_path, **case)
    with pytest.raises(sg.ForeignProcessSignal, match="did not start"):
        os.killpg(_PID, 9)
    with pytest.raises(sg.ForeignProcessSignal, match="not started by the test session"):
        os.kill(_PID, 9)
    assert delivered == []
    assert len(sg.consume_violations()) == 2


def test_an_unreadable_stat_is_not_exiting(monkeypatch, tmp_path, delivered):
    _fake_member(monkeypatch, tmp_path, flags=_CAPTURED_FLAGS, vm=False)
    stat = sg._PROC / str(_PID) / "stat"
    stat.unlink()
    stat.mkdir()
    with pytest.raises(sg.ForeignProcessSignal):
        os.killpg(_PID, 9)
    assert delivered == []


def test_an_exiting_process_outside_the_session_cgroup_stays_refused(monkeypatch, tmp_path, delivered):
    """Exiting is not membership: rule 2 still applies. The session cgroup is
    pinned to a non-root path, since inside a container it is `/` and every
    cgroup nests under it."""
    monkeypatch.setattr(sg, "_session_cgroup", "/session.scope")
    _fake_member(monkeypatch, tmp_path, flags=_CAPTURED_FLAGS, vm=False)
    (sg._PROC / str(_PID) / "cgroup").write_text("0::/elsewhere.scope\n")
    with pytest.raises(sg.ForeignProcessSignal):
        os.killpg(_PID, 9)
    with pytest.raises(sg.ForeignProcessSignal):
        os.kill(_PID, 9)
    assert delivered == []
