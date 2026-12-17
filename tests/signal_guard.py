"""Process-signal safety net for the unit suite (trinity-enterprise#620).

Several unit files exercise the agent server's process-killing code —
`terminate_process_group`, `_drain_bounded`, the cgroup orphan sweep — with
mocked processes, relying on monkeypatches to keep the real `os.kill` /
`os.killpg` from running. Those patches are fragile: a later-collected file
that re-registers the `agent_server` package leaves a second module copy, the
patch lands on the copy, and the REAL killer runs. That SIGKILLed a
developer's whole desktop session (twice) and the GitHub Actions runner on
every CI shard before it was understood (#728 class).

This module wraps `os.kill` and `os.killpg` themselves — `os` is one module,
so no package copy can bypass it — and applies two rules:

  1. NEVER signal the test session itself: our own process group, this
     process, or any ancestor of it. Those kills take pytest / the xdist
     controller / the runner shell down and are never a legitimate test.
  2. Otherwise, only signal a process in the SESSION'S OWN CGROUP (or a
     cgroup nested under it). A subprocess a test spawned stays in that
     cgroup even after `setsid` reparents it to init — the case a
     parent-chain check gets wrong — while a foreign process (systemd
     --user, PID 1, an unrelated container) sits in a different cgroup.
     This is the same membership the production sweep keys on.
  3. AND the target must be a process THIS SESSION STARTED (#5297). Inside an
     agent container every execution shares one cgroup (`0::/`), so rule 2
     alone let a test that reached the real orphan sweep SIGKILL the sibling
     executions' runtimes and MCP servers. "Started by this session" is: the
     target descends from this process by its parent chain, OR its initial
     environment carries this session's random token (`_TOKEN_VAR`, set at
     install and inherited by every child; `subprocess.Popen` with an explicit
     `env=` gets it added). The token is what keeps a test's own process
     killable after it detaches (`setsid`, double fork, reparented to init).
     A sibling started before OR after the session never inherits it.
     Rejected: a start-time rule (a sibling can start after the session), the
     cgroup rule alone (shared in a container), a parent chain alone (a
     detached child loses it), a child subreaper (leaves zombies that read as
     alive to the liveness probes these tests poll), and an off switch of any
     kind. The token cannot turn the guard off: it only vouches for processes
     that carry this session's own random value.

A member that fails rules 2-3 gets a SECOND LOOK before the signal is refused
(#5297): the guard reads the members again, every few ms for at most
`_SECOND_LOOK_S`, and refuses only if a failing member is still there (not gone,
not a zombie) on the last read. An exiting process of the test's own (its parent
gone, its environment unreadable past `exit_mm`) is gone or a zombie within
moments; a live sibling is still there. Nothing is delivered while waiting, the
decision is made on that last fresh read, members are told apart by pid plus
start time (a reused pid is a new member), and an unreadable member is still
refused when the time is up. This replaces chasing each `/proc` shape of an
exiting process (a PF_EXITING rule, the earlier "is it gone now?" re-checks).

A refused signal raises `ForeignProcessSignal` (NOT an `OSError`, which the
production code swallows) AND is recorded, so the autouse fixture in
tests/unit/conftest.py fails the test loudly even when the caller swallowed
the exception.

Linux/cgroup-v2 only. Where `/proc/self/cgroup` is unreadable the guard is a
pass-through (it cannot answer the membership question, and a guard that
guesses would refuse legitimate child cleanup).
"""
from __future__ import annotations

import os
import secrets
import subprocess
import time
from pathlib import Path
from typing import List, Optional, Set

_PROC = Path("/proc")
_real_kill = os.kill
_real_killpg = os.killpg
_installed = False
# Saved now, not looked up per call: tests patch `time`, and the guard's wait
# must not change with them.
_monotonic = time.monotonic
_sleep = time.sleep

#: The second look (#5297): how long a member that fails the rule may take to
#: finish exiting before the signal is refused, and the pause between reads.
#: An exiting process is gone or a zombie within moments; a sibling is not.
_SECOND_LOOK_S = 0.5
_SECOND_LOOK_STEP_S = 0.005
_session_cgroup: Optional[str] = None
_session_pid: Optional[int] = None

#: The per-session token variable (rule 3). Its VALUE is random per session, so
#: a process outside the session cannot carry it by accident, and setting the
#: variable anywhere disables nothing.
_TOKEN_VAR = "TRINITY_TEST_SESSION_TOKEN"
_token_entry: Optional[bytes] = None

#: Every refused signal since the last `consume_violations()` — the autouse
#: fixture turns a non-empty list into a test failure.
violations: List[str] = []


class ForeignProcessSignal(RuntimeError):
    """A test tried to signal a process outside the test session."""


def _cgroup_of(pid: int) -> Optional[str]:
    """The unified (v2) cgroup path of `pid`, e.g. `/user.slice/....scope`."""
    try:
        for line in (_PROC / str(pid) / "cgroup").read_text().splitlines():
            # v2 unified line: "0::/path"
            if line.startswith("0::"):
                return line[3:]
    except OSError:
        return None
    return None


def _in_session_cgroup(pid: int) -> bool:
    if _session_cgroup is None:
        return True  # no membership question we can answer → pass through
    cg = _cgroup_of(pid)
    if cg is None:
        return False
    return cg == _session_cgroup or cg.startswith(_session_cgroup.rstrip("/") + "/")


def _carries_session_token(pid: int) -> bool:
    if _token_entry is None:
        return False
    try:
        env = (_PROC / str(pid) / "environ").read_bytes()
    except OSError:
        return False  # unreadable (another uid) → not ours: fail closed
    return _token_entry in env.split(b"\0")


def _descends_from_session(pid: int) -> bool:
    root = _session_pid if _session_pid is not None else os.getpid()
    seen: Set[int] = set()
    cur: Optional[int] = pid
    while cur is not None and cur > 1 and cur not in seen:
        if cur == root or cur == os.getpid():
            return True
        seen.add(cur)
        cur = _ppid(cur)
    return False


def _started_by_session(pid: int) -> bool:
    """Rule 3 (#5297): the session started this process."""
    return _descends_from_session(pid) or _carries_session_token(pid)


def _is_gone(pid: int) -> bool:
    """The process no longer exists (or is a zombie the group kill cannot
    reach anyway). Distinct from "cgroup unreadable": a LIVE pid whose cgroup
    we cannot read is treated as foreign (fail closed); a pid that vanished
    between the `/proc` walk and the membership read is simply not a member.

    This is the flake behind `test_subprocess_pgroup` on CI: the harness's
    parent exits (that is the scenario) while `guarded_killpg` is still
    reading its cgroup, `_cgroup_of` answers None, and the group read as
    "contains a process outside the session cgroup" — refusing a kill of a
    group that was entirely ours a millisecond earlier."""
    if not (_PROC / str(pid)).exists():
        return True
    try:
        for line in (_PROC / str(pid) / "status").read_text().splitlines():
            if line.startswith("State:"):
                return line.split()[1] == "Z"
    except FileNotFoundError:
        return True
    except (OSError, IndexError):
        # A LIVE pid whose status we cannot read (EACCES under `hidepid=`, a
        # malformed line) is NOT "gone": say so, keep it in `live`, and let the
        # cgroup check treat it as foreign. Fail closed, per the docstring above.
        return False
    return False


def _ppid(pid: int) -> Optional[int]:
    try:
        for line in (_PROC / str(pid) / "status").read_text().splitlines():
            if line.startswith("PPid:"):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def _is_self_or_ancestor(pid: int) -> bool:
    """`pid` is this process or one of its parents — killing it ends the
    session (pytest, the xdist controller, the runner shell).

    PID 1 always counts: it is every process's last ancestor, and the walk
    below stops before reaching it. On a host PID 1 sits in another cgroup and
    rule 2 refuses it anyway; in a CI job container it is the job shell, in
    the session's own cgroup, so without this the real signal was sent (and
    failed with EPERM as a non-root test user, or killed the job as root)."""
    if pid == 1:
        return True
    me = os.getpid()
    seen: Set[int] = set()
    cur: Optional[int] = me
    while cur is not None and cur > 1 and cur not in seen:
        if cur == pid:
            return True
        seen.add(cur)
        cur = _ppid(cur)
    return False


def _pgid_members(pgid: int) -> List[int]:
    out: List[int] = []
    try:
        for entry in _PROC.iterdir():
            if not entry.name.isdigit():
                continue
            pid = int(entry.name)
            try:
                if os.getpgid(pid) == pgid:
                    out.append(pid)
            except OSError:
                continue
    except OSError:
        pass
    return out


def _refuse(kind: str, target: int, sig: int, why: str) -> None:
    msg = (
        f"{kind}({target}, {sig}) refused: {why} (test session pid {os.getpid()}). "
        "A test reached the REAL process killer — usually a monkeypatch that "
        "landed on the wrong module copy (tests/lint_sys_modules.py, "
        "test_drain_bounded.py::_patch). Unguarded, this SIGKILLs the CI runner "
        "/ your desktop session (trinity-enterprise#620)."
    )
    violations.append(msg)
    raise ForeignProcessSignal(msg)


def _start_time(pid: int) -> Optional[int]:
    """`/proc/<pid>/stat` field 22: with the pid, the identity of a process."""
    try:
        stat = (_PROC / str(pid) / "stat").read_text()
        return int(stat[stat.rindex(")") + 2:].split()[19])
    except (OSError, ValueError, IndexError):
        return None


def _fails(pid: int, started: Set[tuple]) -> bool:
    """`pid` is still there and is not ours on this read.

    Rule 3 is remembered per (pid, start time) in `started`, because what a
    process carries from its start does not change, while an exiting process
    stops showing it (its environment is unreadable past `exit_mm`). A reused
    pid has another start time: a new member, judged from the start. Rule 2
    and "still there" are read fresh every time."""
    start = _start_time(pid)
    ours = False
    if start is not None and _in_session_cgroup(pid):
        if (pid, start) in started:
            ours = True
        elif _started_by_session(pid) and _start_time(pid) == start:
            started.add((pid, start))
            ours = True
    return not ours and not _is_gone(pid)


def _second_look(read_members) -> tuple:
    """Read the members until none fails the rule, or for at most
    `_SECOND_LOOK_S`; return the LAST read and who fails on it. Delivers
    nothing. The decision is made on that last, fresh read: a failing member
    that exited (gone or zombie) drops out, one that stays is refused, and an
    unreadable one stays failing until the time is up."""
    started: Set[tuple] = set()
    deadline = _monotonic() + _SECOND_LOOK_S
    while True:
        members = read_members()
        failing = [m for m in members if _fails(m, started)]
        if not failing or _monotonic() >= deadline:
            return members, failing
        _sleep(_SECOND_LOOK_STEP_S)


def guarded_kill(pid: int, sig: int, /) -> None:
    if sig == 0:
        return _real_kill(pid, sig)  # liveness probe — delivers nothing
    if pid <= 0:
        return guarded_killpg(os.getpgrp() if pid == 0 else -pid, sig)
    if _is_self_or_ancestor(pid):
        _refuse("os.kill", pid, sig, "target is this process or an ancestor of it")
    _, failing = _second_look(lambda: [pid] if (_PROC / str(pid)).exists() else [])
    if not failing:
        return _real_kill(pid, sig)  # ours, or gone (the real ESRCH surfaces)
    _refuse("os.kill", pid, sig, "target is not in the test session's cgroup, "
            "or was not started by the test session (#5297)")


def guarded_killpg(pgid: int, sig: int, /) -> None:
    if sig == 0:
        return _real_killpg(pgid, sig)
    if pgid == os.getpgrp():
        _refuse("os.killpg", pgid, sig, "target is the test session's own process group")
    members, failing = _second_look(lambda: _pgid_members(pgid))
    if any(_is_self_or_ancestor(m) for m in members):
        _refuse("os.killpg", pgid, sig, "group contains this process or an ancestor")
    if not failing:
        return _real_killpg(pgid, sig)  # all ours, or empty (real ESRCH surfaces)
    _refuse("os.killpg", pgid, sig, "group contains a process outside the session cgroup, "
            "or one the test session did not start (#5297)")


def _tag_explicit_envs() -> None:
    """A child started with an explicit `env=` would not inherit the token;
    add it so that child, too, stays killable after it detaches."""
    orig = subprocess.Popen.__init__
    if getattr(orig, "_session_tagged", False):
        return

    def __init__(self, *args, **kwargs):  # type: ignore[no-untyped-def]
        env = kwargs.get("env")
        if env is not None and _token_entry is not None:
            env = dict(env)
            env[_TOKEN_VAR] = _token_entry.decode().split("=", 1)[1]
            kwargs["env"] = env
        orig(self, *args, **kwargs)

    __init__._session_tagged = True  # type: ignore[attr-defined]
    subprocess.Popen.__init__ = __init__  # type: ignore[method-assign]


def install() -> bool:
    """Install once; returns whether the guard is active (cgroup readable)."""
    global _installed, _session_cgroup
    if _installed:
        return True
    _session_cgroup = _cgroup_of(os.getpid())
    if _session_cgroup is None:
        return False
    global _session_pid, _token_entry
    _session_pid = os.getpid()
    # Always fresh, never inherited: a value already in the environment may
    # have been put there by an agent for every process it starts, siblings
    # included, and would then vouch for them. Each xdist worker makes its own.
    token = secrets.token_hex(16)
    os.environ[_TOKEN_VAR] = token
    _token_entry = f"{_TOKEN_VAR}={token}".encode()
    _tag_explicit_envs()
    os.kill = guarded_kill  # type: ignore[assignment]
    os.killpg = guarded_killpg  # type: ignore[assignment]
    _installed = True
    return True


def consume_violations() -> List[str]:
    out = list(violations)
    violations.clear()
    return out


__all__ = [
    "ForeignProcessSignal", "consume_violations", "guarded_kill",
    "guarded_killpg", "install", "violations",
]
