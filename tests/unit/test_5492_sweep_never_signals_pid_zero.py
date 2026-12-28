"""#5492: the agent server never signals a number that is not another process.

`/sys/fs/cgroup/cgroup.procs` lists a member with no pid in the reader's PID
namespace as `0`. The orphan sweep passed it to `os.kill(0, SIGKILL)`, which
signals the CALLER's process group: the agent server killed itself, the
container restarted and the running turn was lost. `os.killpg` has the same
trap. One helper (`orphan_sweep.is_signal_target`) now decides, where the sweep
picks its targets and again right before every signal.

Fence: `signals` replaces `os.kill` and `os.killpg` with recorders BEFORE any
code under test runs. They forward only to a child the test itself started. The
suite's own guard (tests/signal_guard.py) is a pass-through where
`/proc/self/cgroup` is missing, so without this a failing test would signal the
pytest session there.
"""
from __future__ import annotations

import ast
import logging
import os
import signal
import subprocess
import threading
import time
import types
from pathlib import Path

import pytest

from agent_server.utils import (
    orphan_allowlist,
    orphan_sweep,
    registered_run,
    subprocess_pgroup,
)

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_ORPHAN = 4242
_LOGGER = orphan_sweep.logger.name


def _never_targets() -> list:
    return [0, -1, -4242, 1, os.getpid(), os.getpgrp()]


@pytest.fixture
def signals(monkeypatch):
    """Record every signal; deliver one only to a child listed in `children`."""
    log = types.SimpleNamespace(kill=[], killpg=[], children=set())
    real_kill, real_killpg = os.kill, os.killpg

    def kill(pid, sig):
        log.kill.append((pid, sig))
        if pid in log.children:
            real_kill(pid, sig)

    def killpg(pgid, sig):
        log.killpg.append((pgid, sig))
        if pgid in log.children:
            real_killpg(pgid, sig)

    monkeypatch.setattr(os, "kill", kill)
    monkeypatch.setattr(os, "killpg", killpg)
    return log


@pytest.fixture
def sweep(signals, monkeypatch, tmp_path):
    """The real sweep and the real reader over a file; `listed()` writes it."""
    procs = tmp_path / "cgroup.procs"
    marker = tmp_path / "agent-container"
    marker.write_text("trinity agent container\n")
    read = orphan_sweep.read_cgroup_procs
    monkeypatch.setattr(orphan_sweep, "read_cgroup_procs", lambda: read(procs))
    monkeypatch.setattr(orphan_sweep, "_AGENT_CONTAINER_MARKER", marker)
    monkeypatch.setattr(orphan_sweep, "_unlisted_seen", False, raising=False)

    def listed(*pids):
        procs.write_text("".join(f"{pid}\n" for pid in pids))

    return types.SimpleNamespace(listed=listed, read=lambda: read(procs), signals=signals)


def _allow(monkeypatch, *pids):
    monkeypatch.setattr(orphan_sweep, "resolve_allowlist", lambda *a, **k: set(pids))


# -- the sweep --------------------------------------------------------------------


def test_only_the_real_orphan_is_signalled(sweep, monkeypatch, caplog):
    """T1. The allowlist is empty on purpose: nothing but the helper stands
    between these entries and the signal."""
    _allow(monkeypatch)
    sweep.listed(*_never_targets(), _ORPHAN)
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        assert orphan_sweep.kill_cgroup_orphans(dry_run=True) == 1
        assert sweep.signals.kill == []
        assert orphan_sweep.kill_cgroup_orphans() == 1
    assert sweep.signals.kill == [(_ORPHAN, signal.SIGKILL)]
    assert sweep.signals.killpg == []
    kills = [r.getMessage() for r in caplog.records if "SIGKILL cgroup orphan" in r.getMessage()]
    assert len(kills) == 1 and f"pid={_ORPHAN} " in kills[0]


def test_protected_processes_stay_protected_beside_a_zero(sweep, monkeypatch):
    """T2. The real allowlist over a synthetic /proc: an in-flight run (200),
    its child (201) and the sweeper (100) survive; the orphan goes."""
    ppid = {1: 0, 100: 1, 200: 100, 201: 200, _ORPHAN: 1}
    monkeypatch.setattr(orphan_allowlist.os, "listdir", lambda path: [str(p) for p in ppid])
    monkeypatch.setattr(orphan_allowlist, "_read_ppid", ppid.get)
    monkeypatch.setattr(orphan_allowlist, "_read_pgid", lambda pid: None)
    monkeypatch.setattr(orphan_allowlist, "_read_comm", lambda pid: None)
    monkeypatch.setattr(orphan_allowlist, "_read_cmdline", lambda pid: None)
    monkeypatch.setattr(orphan_allowlist, "load_cmdline_patterns", lambda: [])
    sweep.listed(0, *ppid)
    assert orphan_sweep.kill_cgroup_orphans(extra_pids=lambda: [200], sweep_pid=100) == 1
    assert sweep.signals.kill == [(_ORPHAN, signal.SIGKILL)]


def test_the_reader_keeps_pid_1_so_the_fence_still_opens(sweep, monkeypatch):
    """T3. Dropping PID 1 in the reader would make the host fence refuse every
    sweep in every agent container."""
    _allow(monkeypatch, 1)
    sweep.listed(0, 1, _ORPHAN)
    assert 1 in sweep.read()
    assert orphan_sweep.kill_cgroup_orphans() == 1


@pytest.mark.parametrize("index", range(6))
def test_the_send_refuses_by_itself(signals, index):
    """T4. The second guard, without the first: a later caller cannot bring
    the 0 back."""
    assert orphan_sweep._sigkill(_never_targets()[index]) is False
    assert signals.kill == [] and signals.killpg == []


@pytest.mark.parametrize("which", ["own_pid", "own_group"])
def test_own_pid_and_own_group_are_refused_separately(signals, monkeypatch, which):
    """T10. A pytest that leads its process group has one number for both, and
    either check could go unnoticed. So the group gets a number of its own."""
    group = _ORPHAN + 1
    monkeypatch.setattr(os, "getpgrp", lambda: group)
    assert orphan_sweep._sigkill(os.getpid() if which == "own_pid" else group) is False
    assert signals.kill == []
    assert orphan_sweep._sigkill(_ORPHAN) is True, "control: another process is a target"
    assert signals.kill == [(_ORPHAN, signal.SIGKILL)]


@pytest.mark.parametrize("value", [None, str(_ORPHAN), float(_ORPHAN)])
def test_only_an_int_is_a_target(signals, value):
    """T11. An unread pid or a raw line of the list is refused, not compared."""
    assert orphan_sweep.is_signal_target(value) is False
    assert orphan_sweep._sigkill(value) is False
    assert signals.kill == []


def test_a_skipped_zero_is_logged_once_per_appearance(sweep, monkeypatch, caplog):
    """T5. Quiet, and again only after a sweep that did not see one."""
    _allow(monkeypatch, 1)

    def skipped_lines(*pids):
        caplog.clear()
        sweep.listed(*pids)
        orphan_sweep.kill_cgroup_orphans()
        assert [r for r in caplog.records if r.levelno > logging.INFO] == []
        return [r for r in caplog.records if "skipped" in r.getMessage()]

    with caplog.at_level(logging.INFO, logger=_LOGGER):
        first = skipped_lines(0, 0, 1)
        assert len(first) == 1 and first[0].levelno == logging.INFO
        assert skipped_lines(0, 1) == []
        assert skipped_lines(1) == []
        assert len(skipped_lines(0, 1)) == 1
    assert sweep.signals.kill == []


# -- process groups ---------------------------------------------------------------


@pytest.mark.parametrize("which", ["init", "self"])
def test_a_group_signal_refuses_what_the_helper_refuses(signals, which):
    """T6. The process is a fake whose pid equals the pgid, so the #4064 rule
    (`pgid == process.pid`) lets it through and only the helper refuses."""
    number = 1 if which == "init" else os.getpid()
    sent = []
    fake = types.SimpleNamespace(pid=number, send_signal=sent.append)
    subprocess_pgroup._signal_group_or_process(fake, number, signal.SIGKILL)
    assert signals.killpg == []
    assert sent == [signal.SIGKILL]


@pytest.fixture
def spawned(signals, monkeypatch):
    """Every child `run_registered` starts, on the recorder's forward list."""
    children = []
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        child = real_popen(*args, **kwargs)
        children.append(child)
        signals.children.add(child.pid)
        return child

    monkeypatch.setattr(registered_run.subprocess, "Popen", popen)
    yield children
    for child in children:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


@pytest.mark.parametrize("which", ["zero", "own_group"])
def test_a_timeout_never_signals_the_callers_group(spawned, signals, monkeypatch, which):
    """T7. The child's group reads as 0, or as the agent server's own."""
    group = 0 if which == "zero" else os.getpgrp()
    monkeypatch.setattr(registered_run, "_get_registry", lambda: None)
    monkeypatch.setattr(os, "getpgid", lambda pid: group)
    with pytest.raises(subprocess.TimeoutExpired):
        registered_run.run_registered(["sleep", "60"], timeout=0.2)
    assert signals.killpg == []
    assert spawned[0].returncode == -signal.SIGTERM, "the child itself must still end"


def _is_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


def test_a_timeout_ends_the_grandchild_too(spawned, signals, monkeypatch, tmp_path):
    """T12. The child has to lead a group of its own (`start_new_session`).
    Without it only the child is signalled and git's workers outlive the
    timeout, which a limit on the elapsed time does not show."""
    note = tmp_path / "grandchild"
    monkeypatch.setattr(registered_run, "_get_registry", lambda: None)
    script = 'sleep 60 & echo $! > "$0"; wait'
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            registered_run.run_registered(["bash", "-c", script, str(note)], timeout=2)
        grandchild = int(note.read_text())
        signals.children.add(grandchild)
        deadline = time.monotonic() + 5
        while _is_alive(grandchild) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not _is_alive(grandchild), "the grandchild outlived the timeout"
    finally:
        pid = int(note.read_text() or 0) if note.exists() else 0
        if pid in signals.children and _is_alive(pid):
            os.kill(pid, signal.SIGKILL)


# -- later callers ----------------------------------------------------------------

_SIGNAL_HOMES = {
    ("docker/base-image/agent_server/utils/orphan_sweep.py", "_sigkill", "kill"),
    ("docker/base-image/agent_server/utils/subprocess_pgroup.py", "_signal_group_or_process", "killpg"),
}


def _signal_sites(source: str, name: str) -> set:
    """(file, innermost function, call) for every use of os.kill / os.killpg,
    a renamed `import os as x` and a `from os import kill` included."""
    found = set()
    tree = ast.parse(source)
    os_names = {"os"} | {
        alias.asname for node in ast.walk(tree) if isinstance(node, ast.Import)
        for alias in node.names if alias.name == "os" and alias.asname
    }

    def walk(node, func):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if (isinstance(node, ast.Attribute) and node.attr in ("kill", "killpg")
                and isinstance(node.value, ast.Name) and node.value.id in os_names):
            found.add((name, func, node.attr))
        if isinstance(node, ast.ImportFrom) and node.module == "os":
            found.update((name, func, a.name) for a in node.names if a.name in ("kill", "killpg"))
        for child in ast.iter_child_nodes(node):
            walk(child, func)

    walk(tree, "<module>")
    return found


@pytest.mark.parametrize("source", [
    "import os\ndef f(pid):\n    os.kill(pid, 9)\n",
    "import os as _os\ndef f(pid):\n    _os.kill(pid, 9)\n",
    "def f(pid):\n    import os as system\n    system.kill(pid, 9)\n",
    "def f(pid):\n    from os import kill as send\n    send(pid, 9)\n",
])
def test_the_source_walk_sees_every_spelling(source):
    """T8's own control: a renamed import must not hide a raw signal."""
    assert _signal_sites(source, "x.py") == {("x.py", "f", "kill")}


def test_every_raw_signal_goes_through_a_guarded_function():
    """T8. A source walk: its consumer is CI. A new `os.kill` / `os.killpg`
    belongs in one of the two guarded functions, not beside them. The private
    module is not walked here."""
    sites, walked = set(), 0
    for tree in ("docker/base-image", "src/backend", "src/scheduler"):
        for path in sorted((_REPO / tree).rglob("*.py")):
            rel = path.relative_to(_REPO).as_posix()
            if rel.startswith("src/backend/enterprise/") or {"venv", ".venv"} & set(path.parts):
                continue
            walked += 1
            sites |= _signal_sites(path.read_text(encoding="utf-8"), rel)
    assert walked > 100
    assert sites == _SIGNAL_HOMES


# -- the spawn guard ----------------------------------------------------------------


def _guard_is_held() -> bool:
    """Asked from another thread: the lock is re-entrant on this one."""
    got = []

    def probe():
        got.append(orphan_sweep._SPAWN_GUARD.acquire(blocking=False))
        if got[0]:
            orphan_sweep._SPAWN_GUARD.release()

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join(5)
    return got == [False]


def test_a_registered_child_is_spawned_and_recorded_under_the_guard(monkeypatch):
    """T9. A sweep must see either no child or a recorded one."""
    held = {}
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        held["spawn"] = _guard_is_held()
        return real_popen(*args, **kwargs)

    registry = types.SimpleNamespace(
        add_transient_pid=lambda pid, ttl_seconds=None: held.update(record=_guard_is_held()),
        remove_transient_pid=lambda pid: held.update(after=_guard_is_held()),
    )
    monkeypatch.setattr(registered_run.subprocess, "Popen", popen)
    monkeypatch.setattr(registered_run, "_get_registry", lambda: registry)
    assert registered_run.run_registered(["true"], timeout=10).returncode == 0
    assert held == {"spawn": True, "record": True, "after": False}
