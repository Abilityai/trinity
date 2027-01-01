"""The signal guard takes a second look before it refuses (#5297).

An exiting process of the test's own group can fail the "started by this
session" rule for a moment: its parent is gone and, past `exit_mm`, its
environment no longer shows the session token. Within moments it is gone or a
zombie. A live sibling stays. So the guard reads the members again for at most
`_SECOND_LOOK_S` and refuses only if a failing member is still there on the
last read. Nothing is delivered while it waits; members are told apart by pid
plus start time, so a reused pid is a new member, judged from the start.

Every `/proc` read goes to a fake tree under `tmp_path`, and the guard's REAL
killers are replaced by recorders, so nothing here is ever delivered. The
guard's own pause (`sg._sleep`) is the hook that changes the fake tree between
reads.
"""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

import pytest

import signal_guard as sg

pytestmark = pytest.mark.skipif(
    os.kill is not sg.guarded_kill,
    reason="signal guard not installed (no readable /proc cgroup on this host)",
)

# Above the kernel's pid_max ceiling (4194304), so they never name a real process.
_A = 4_194_901
_B = 4_194_902
_GROUP = _A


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


@pytest.fixture
def proc(monkeypatch, tmp_path):
    root = tmp_path / "proc"
    root.mkdir()
    monkeypatch.setattr(sg, "_PROC", root)
    monkeypatch.setattr(
        sg, "_pgid_members",
        lambda g: sorted(int(p.name) for p in root.iterdir()) if g == _GROUP else [],
    )
    return root


def _write(root: Path, pid: int, *, start: int, ours: bool, state: str = "S") -> None:
    """A process in the session cgroup whose parent is gone (PPid 1). It is
    ours only by the session token in its environment."""
    d = root / str(pid)
    d.mkdir(exist_ok=True)
    (d / "cgroup").write_text(f"0::{sg._session_cgroup}\n")
    (d / "status").write_text(f"Name:\tsleep\nState:\t{state}\nPPid:\t1\n")
    (d / "stat").write_text(
        f"{pid} (sleep) {state} 1 {_GROUP} {_GROUP} 0 -1 4194560 0 0 0 0 0 0 0 0 20 0 1 0 {start} 0\n"
    )
    env = b"PATH=/usr/bin\0" + ((sg._token_entry + b"\0") if ours else b"")
    (d / "environ").write_bytes(env)


def _exiting(root: Path, pid: int, *, start: int) -> None:
    """Ours, mid-exit: the environment (and with it the token) is unreadable."""
    _write(root, pid, start=start, ours=False, state="R")
    env = root / str(pid) / "environ"
    env.unlink()
    env.mkdir()  # any read fails, as EACCES does past exit_mm


def _on_pause(monkeypatch, change) -> list:
    """Run `change` at the guard's first pause; record every pause."""
    pauses: list = []

    def _sleep(s):
        pauses.append(s)
        if len(pauses) == 1:
            change()
    monkeypatch.setattr(sg, "_sleep", _sleep)
    return pauses


def test_a_member_that_vanishes_on_the_second_look_is_allowed(monkeypatch, proc, delivered):
    _write(proc, _A, start=100, ours=True)
    _exiting(proc, _B, start=200)
    pauses = _on_pause(monkeypatch, lambda: shutil.rmtree(proc / str(_B)))
    os.killpg(_GROUP, 9)
    assert pauses, "the guard decided on the first read"
    assert delivered == [("killpg", _GROUP, 9)]
    assert sg.consume_violations() == []


def test_a_member_that_turns_zombie_on_the_second_look_is_allowed(monkeypatch, proc, delivered):
    _write(proc, _A, start=100, ours=True)
    _exiting(proc, _B, start=200)
    _on_pause(monkeypatch, lambda: (proc / str(_B) / "status").write_text(
        "Name:\tsleep\nState:\tZ (zombie)\nPPid:\t1\n"))
    os.killpg(_GROUP, 9)
    assert delivered == [("killpg", _GROUP, 9)]
    assert sg.consume_violations() == []


def test_a_single_pid_that_vanishes_on_the_second_look_is_allowed(monkeypatch, proc, delivered):
    _exiting(proc, _B, start=200)
    _on_pause(monkeypatch, lambda: shutil.rmtree(proc / str(_B)))
    os.kill(_B, 9)
    assert delivered == [("kill", _B, 9)]  # the real call answers ESRCH
    assert sg.consume_violations() == []


def test_a_sibling_that_stays_is_refused_and_nothing_is_delivered(monkeypatch, proc, delivered):
    _write(proc, _A, start=100, ours=True)
    _write(proc, _B, start=200, ours=False)
    seen_while_waiting: list = []
    monkeypatch.setattr(sg, "_sleep", lambda s: seen_while_waiting.append(list(delivered)))
    t0 = time.monotonic()
    with pytest.raises(sg.ForeignProcessSignal, match="did not start"):
        os.killpg(_GROUP, 9)
    with pytest.raises(sg.ForeignProcessSignal, match="not started by the test session"):
        os.kill(_B, 9)
    assert seen_while_waiting and all(d == [] for d in seen_while_waiting)
    assert delivered == []
    assert time.monotonic() - t0 >= 2 * sg._SECOND_LOOK_S  # it did wait, both times
    assert len(sg.consume_violations()) == 2


def test_a_reused_pid_is_a_new_member_and_is_refused(monkeypatch, proc, delivered):
    """A is ours on the first read; B is exiting. By the second read B is gone
    and A's pid belongs to a new process (another start time) that is not ours.
    Remembering A by pid alone would let the signal through."""
    _write(proc, _A, start=100, ours=True)
    _exiting(proc, _B, start=200)

    def reuse():
        shutil.rmtree(proc / str(_B))
        _write(proc, _A, start=999, ours=False)
    _on_pause(monkeypatch, reuse)
    with pytest.raises(sg.ForeignProcessSignal, match="did not start"):
        os.killpg(_GROUP, 9)
    assert delivered == []


def test_an_unreadable_member_is_still_refused_when_the_time_is_up(monkeypatch, proc, delivered):
    _write(proc, _A, start=100, ours=True)
    _write(proc, _B, start=200, ours=True)
    (proc / str(_B) / "cgroup").unlink()
    (proc / str(_B) / "cgroup").mkdir()
    monkeypatch.setattr(sg, "_sleep", lambda s: None)
    with pytest.raises(sg.ForeignProcessSignal):
        os.killpg(_GROUP, 9)
    assert delivered == []


def test_a_patched_time_changes_nothing(monkeypatch, proc, delivered):
    """Tests patch `time`; the guard uses the clock and sleep saved at import."""
    def boom(*a, **k):
        raise AssertionError("the guard used the patched time module")
    _write(proc, _A, start=100, ours=True)
    _write(proc, _B, start=200, ours=False)
    monkeypatch.setattr(time, "sleep", boom)
    monkeypatch.setattr(time, "monotonic", boom)
    with pytest.raises(sg.ForeignProcessSignal, match="did not start"):
        os.killpg(_GROUP, 9)
    assert delivered == []
    monkeypatch.undo()
