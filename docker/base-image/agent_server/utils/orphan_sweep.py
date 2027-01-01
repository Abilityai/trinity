"""Cgroup-bound orphan sweep — single cleanup mechanism (#817).

Replaces the prior three-pass pile-up:

    1. ``terminate_process_group``   — caught pgid members
    2. ``_kill_orphan_pipe_writers`` — caught processes still holding
                                       claude's stdout pipe write end
                                       (Issue #618, npx MCP servers)
    3. ``kill_processes_by_env_tag`` — caught processes that inherited
                                       ``TRINITY_EXECUTION_ID`` (#827)

Each pass was bolted on after the previous one missed a class. Eugene's
2026-05-13 production capture proved a fourth class can still escape:
no shared pgid, no shared pipe FDs, no env tag (env scrubbed via
``env -i`` / ``sudo`` / re-exec into a clean shell). The only feature
such an orphan still shares with the agent it leaked from is **cgroup
membership** — Docker's cgroup is the container boundary, and any
process whose CPU is being attributed to the container is by definition
inside that cgroup.

This module reads ``/sys/fs/cgroup/cgroup.procs`` (cgroup v2 unified
hierarchy, the modern default on every supported Docker host) and
SIGKILLs every PID that is NOT on the allowlist computed by
:mod:`orphan_allowlist`. One mechanism, one decision per PID, no
escape routes.

The graceful-shutdown side of claude termination — SIGTERM the pgid,
wait a few seconds for it to flush stream-json output — still happens
in :mod:`subprocess_pgroup`. This module is invoked *after* that, to
clean up anything that survived.

Concurrency model: the sweep is best-effort and idempotent. Multiple
calls from different threads / executions are safe — the worst that
happens is duplicate ``os.kill(pid, SIGKILL)`` calls, which the kernel
silently no-ops once the process is gone (ESRCH).
"""
from __future__ import annotations

import logging
import os
import signal
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional, Union

# Same flat-vs-relative dance as subprocess_pgroup.py: when this module
# is loaded by the unit tests (sys.path-injected, no package context),
# the relative import fails. Fall back to flat so the test suite can
# import this file standalone.
try:
    from .orphan_allowlist import resolve_allowlist, _read_cmdline
except ImportError:  # pragma: no cover - exercised by unit tests
    from orphan_allowlist import resolve_allowlist, _read_cmdline  # type: ignore[no-redef]

# ent#292: sanitize a cmdline before it reaches a log sink.
#
# The redaction RULE lives in exactly one place — `credential_sanitizer` — and
# is imported lazily here rather than at module scope. Two reasons, and the
# first is not stylistic:
#
# 1. A second copy of a security regex is how this bug happened. #1595 fixed
#    the same credential in git stderr with a local regex; the argv sink kept
#    its own behaviour and was missed. Duplicating the pattern here would set
#    up the identical drift for whoever improves it next.
#
# 2. It must be a LAZY import. This module is loaded three ways —
#    package-relative in production, flat by `subprocess_pgroup`'s test, and
#    during a full-suite collection where `src/backend` is also on sys.path
#    carrying a DIFFERENT `credential_sanitizer` without `sanitize_cmdline`. An
#    import-time dependency therefore aborted collection outright.
#
# When the helper genuinely cannot be reached, the cmdline is DROPPED rather
# than logged raw. Diagnostics degrade; the credential never leaks. That is the
# right trade for a log line whose whole purpose is answering "which process
# keeps dying?" — a placeholder still says a process was reaped.
_CMD_UNAVAILABLE = "<redacted: sanitizer unavailable>"


def _safe_cmdline(cmd: str) -> str:
    """Redact credentials from a process cmdline, or drop it entirely."""
    try:
        from .credential_sanitizer import sanitize_cmdline
    except Exception:  # pragma: no cover - flat/standalone load
        try:
            from credential_sanitizer import sanitize_cmdline  # type: ignore[no-redef]
        except Exception:
            return _CMD_UNAVAILABLE
    try:
        return sanitize_cmdline(cmd or "")
    except Exception:  # pragma: no cover - redaction must never break a sweep
        return _CMD_UNAVAILABLE


logger = logging.getLogger(__name__)


# Cgroup v2 unified hierarchy. Trinity's supported runtime is modern
# Linux + recent Docker (Desktop or production). cgroup v1 hosts will
# return ENOENT here; we log once and skip the sweep — accepting the
# leak is preferable to misidentifying PIDs in a hierarchy we don't
# understand. The agent-server health check still works; only the
# orphan defense degrades.
_CGROUP_PROCS_PATH = Path("/sys/fs/cgroup/cgroup.procs")


# The positive fact the sweep requires before it reads the cgroup at all
# (#2845 follow-up): the agent base image writes this root-owned file
# (docker/base-image/Dockerfile) and nothing else does. A host, a CI runner and
# a CI job container never have it, so the sweep cannot reach their processes
# however their cgroup looks.
_AGENT_CONTAINER_MARKER = Path("/opt/trinity/agent-container")


# #5383: a child the agent server has just spawned is a live child of the agent
# server and nothing else until its owner records it (a registry entry, a
# transient pid). A sweep that reads the cgroup in that window cannot tell it
# from an orphan and SIGKILLs it: measured on OpenCode, where the next task's
# `opencode --version` probe was killed by another run's drain and the task was
# refused "CLI is not available". A spawner holds this guard from just before
# `Popen` until the pid is recorded; a sweep holds it while it reads the cgroup,
# builds the allowlist and kills, so it sees either no process or a recorded
# one. Re-entrant, so a sweep inside a guarded spawn cannot deadlock.
_SPAWN_GUARD = threading.RLock()


@contextmanager
def spawn_guard() -> Iterator[None]:
    """Hold off every sweep until the child spawned inside is recorded."""
    with _SPAWN_GUARD:
        yield


# #5492: whether the previous sweep saw a cgroup entry with no pid here, so the
# skip is logged once per appearance. Read and written under `_SPAWN_GUARD`.
_unlisted_seen = False


# Cap the per-sweep log volume. A truly broken container could have
# dozens of orphans; we log each one's identity up to this cap then a
# count-only summary. Matches the same pattern in the legacy
# pipe-writer sweep so operators see consistent log shape.
_LOG_DETAIL_CAP = 10

# #1153: cap the cmdline length in each per-kill log line. Long enough to
# identify the victim (the misdiagnosis this fixes was "which process died?"),
# short enough not to flood the log with a giant argv.
_CMDLINE_LOG_CAP = 200


def is_signal_target(pid: object) -> bool:
    """May this number be handed to ``os.kill`` or ``os.killpg``? (#5492)

    Only another process, or another process's group. ``0`` and a negative
    number address whole groups: ``os.kill(0, SIGKILL)`` kills the caller's own
    group, the agent server with it. ``1`` is the container's main process (and
    the group ``startup.sh`` leads); this process and its own group are the
    agent server. Every raw signal in the agent server asks this right before
    it is sent, whatever list or record the number came from.
    """
    return isinstance(pid, int) and pid > 1 and pid not in (os.getpid(), os.getpgrp())


def read_cgroup_procs(path: Path = _CGROUP_PROCS_PATH) -> Optional[list[int]]:
    """Read every PID in the container's cgroup.

    Returns the list (in file order, which is kernel-iteration order —
    not stable, but we don't depend on stability) or ``None`` if the
    cgroup file is missing / unreadable. ``None`` lets callers skip
    the sweep cleanly on cgroup v1 hosts or read errors.

    The list is raw. It can hold ``0``, which is how the kernel writes a member
    that has no pid in this PID namespace, and it must keep PID 1, which
    :func:`cgroup_is_container_root` looks for. An entry is not a signal
    target until :func:`is_signal_target` says so (#5492).
    """
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    except OSError as exc:
        logger.warning(
            "[OrphanSweep] Cannot read %s: %s — skipping sweep",
            path, exc,
        )
        return None

    pids: list[int] = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            pids.append(int(line))
        except ValueError:
            # Kernel never emits non-integer lines; defensive only.
            continue
    return pids


def is_agent_container() -> bool:
    """True only inside a Trinity agent container.

    Read from the marker file the agent base image writes, never inferred
    from the cgroup: a CI job that runs in a container sees its own
    container's root cgroup, PID 1 (the job shell) included, so
    `cgroup_is_container_root` passes there and the sweep would SIGKILL the
    job's sibling processes — pytest-xdist workers, which share the session
    cgroup, so the unit suite's signal guard allows the kill too. That is what
    happened on a containerised runner: thousands of tests never ran, and
    none of them reported a failure.
    """
    try:
        return _AGENT_CONTAINER_MARKER.is_file()
    except OSError:
        return False


def cgroup_is_container_root(cgroup_pids: Iterable[int]) -> bool:
    """True only when the `cgroup.procs` just read is a CONTAINER's root.

    Inside an agent container (private cgroup namespace, the Docker default
    on cgroup v2) `/sys/fs/cgroup/cgroup.procs` lists every process in the
    container, PID 1 (startup.sh / the agent server) included. On a host or a
    CI runner the same path is the MACHINE's root cgroup: systemd moves
    itself into `init.scope` and every user process into a slice, so PID 1 is
    never listed there — and the pids that ARE listed belong to whatever the
    host left at the root. Sweeping that list is not "cleanup", it is killing
    unrelated processes: run outside a container, this sweep SIGKILLed a
    developer's `systemd --user` (whole desktop session gone, twice in one
    afternoon) and the GitHub Actions runner on every CI shard ("The runner
    has received a shutdown signal"). The test that reached it was a unit
    test whose monkeypatch landed on the wrong module copy
    (trinity-enterprise#620 / #728 class) — the tests are fixed, but a fence
    that depends on every future test being written correctly is not a
    fence. PID 1 in the list is the one fact that separates the two
    environments and is free to check.
    """
    return 1 in set(cgroup_pids)


def kill_cgroup_orphans(
    *,
    extra_pids: Union[Iterable[int], Callable[[], Iterable[int]]] = (),
    sweep_pid: Optional[int] = None,
    dry_run: bool = False,
) -> int:
    """Single-pass cleanup. SIGKILLs everything in the container cgroup
    that isn't on the allowlist. Refuses (returns 0) outside a Trinity
    agent container (:func:`is_agent_container`) and where the root
    `cgroup.procs` is not a container root (:func:`cgroup_is_container_root`).

    Args:
        extra_pids: PIDs to preserve along with their descendants.
            Typical caller: active claude PIDs/pgids from
            :class:`ProcessRegistry`, so in-flight executions and
            their tool subprocesses stay alive while other tasks'
            orphans get reaped. Pass the callable (#5383) rather than
            its result: it is then read under :func:`spawn_guard`,
            after every spawn in progress has recorded its pid.
        sweep_pid: pid attributed to this sweep (defaults to the
            caller's pid). The allowlist protects this pid and its
            parent chain.
        dry_run: if True, identify orphans and log them but do not
            send SIGKILL. Used by the canary mode and tests.

    Returns the number of PIDs the sweep would kill (or did kill).
    Returns 0 on cgroup-unavailable hosts; the sweep is a no-op there
    and the legacy pgid SIGTERM/SIGKILL in :mod:`subprocess_pgroup`
    remains the only cleanup, matching pre-#817 behavior for those
    environments.
    """
    sweep_pid = sweep_pid if sweep_pid is not None else os.getpid()
    with _SPAWN_GUARD:
        return _kill_cgroup_orphans(extra_pids, sweep_pid, dry_run)


def _note_unlisted_entries(cgroup_pids: list[int]) -> None:
    """#5492: log entries that are no pid here (``0``), once per appearance:
    not again while consecutive sweeps keep seeing one."""
    global _unlisted_seen
    count = sum(1 for pid in cgroup_pids if pid < 1)
    if count and not _unlisted_seen:
        logger.info(
            "[OrphanSweep] skipped %d cgroup entr%s with no pid in this "
            "container (listed as 0): not a signal target",
            count, "y" if count == 1 else "ies",
        )
    _unlisted_seen = bool(count)


def _sigkill(pid: int) -> bool:
    """The only ``os.kill`` in the agent server. False, and nothing is sent,
    for a number that is not another process (#5492)."""
    if not is_signal_target(pid):
        return False
    os.kill(pid, signal.SIGKILL)
    return True


def _kill_cgroup_orphans(extra_pids, sweep_pid: int, dry_run: bool) -> int:
    if not is_agent_container():
        # Checked before the cgroup is read: outside an agent container the
        # refusal must not depend on what that file happens to say.
        logger.warning(
            "[OrphanSweep] %s is absent — not a Trinity agent container "
            "(host, CI runner or CI job container?); refusing to sweep",
            _AGENT_CONTAINER_MARKER,
        )
        return 0

    cgroup_pids = read_cgroup_procs()
    if cgroup_pids is None:
        # cgroup v1 or read error — sweep is unavailable. Log was
        # already emitted by read_cgroup_procs.
        return 0

    if not cgroup_is_container_root(cgroup_pids):
        # Fence, not a heuristic: the sweep is only correct where the root
        # `cgroup.procs` it just read IS this container. See the helper.
        logger.warning(
            "[OrphanSweep] %s does not list PID 1 — not a container root "
            "cgroup (host or CI runner?); refusing to sweep %d pid(s)",
            _CGROUP_PROCS_PATH, len(cgroup_pids),
        )
        return 0

    if callable(extra_pids):
        extra_pids = list(extra_pids())
    allowlist = resolve_allowlist(sweep_pid, extra_pids=extra_pids)

    _note_unlisted_entries(cgroup_pids)
    orphan_pids = [
        pid for pid in cgroup_pids if pid not in allowlist and is_signal_target(pid)
    ]
    if not orphan_pids:
        return 0

    # Log identity before killing — once SIGKILL lands, /proc/<pid> is
    # gone and we lose the ability to attribute the leak. Cap to
    # _LOG_DETAIL_CAP entries; tail with count-only summary.
    #
    # #1153: a real kill is logged at WARNING with the victim's pid +
    # (length-capped) cmdline. A single such line would have turned a
    # weeks-long "which process keeps dying?" misdiagnosis into a 5-minute
    # fix. dry_run (canary/tests) stays at INFO — nothing actually dies.
    label = "would kill" if dry_run else "SIGKILL"
    log_kill = logger.info if dry_run else logger.warning
    for i, pid in enumerate(orphan_pids):
        if i >= _LOG_DETAIL_CAP:
            break
        # ent#292: argv carries a live credential. Trinity writes git remotes
        # as `https://oauth2:<PAT>@github.com/...`, so every reaped git helper
        # logged a working PAT verbatim — into the container log, then into
        # Vector's persisted archives and any snapshot of that volume.
        # Sanitize BEFORE the length cap: truncating first can slice a token
        # mid-value and leave a partial secret that no pattern then matches.
        cmd = _safe_cmdline(_read_cmdline(pid) or "?")[:_CMDLINE_LOG_CAP]
        try:
            pgid_str = str(os.getpgid(pid))
        except OSError:
            pgid_str = "?"
        log_kill(
            "[OrphanSweep] %s cgroup orphan: pid=%s pgid=%s cmd=%s",
            label, pid, pgid_str, cmd,
        )
    if len(orphan_pids) > _LOG_DETAIL_CAP:
        log_kill(
            "[OrphanSweep] %s %d additional orphan PID(s) (detail capped at %d)",
            label, len(orphan_pids) - _LOG_DETAIL_CAP, _LOG_DETAIL_CAP,
        )

    if dry_run:
        return len(orphan_pids)

    killed = 0
    for pid in orphan_pids:
        try:
            if _sigkill(pid):
                killed += 1
        except ProcessLookupError:
            # Already gone — fine, counts as success.
            killed += 1
        except PermissionError:
            # We run as developer:1000 inside the container; every
            # other process in the cgroup runs as the same UID, so
            # EPERM should never happen. If it does, log and move on.
            logger.warning(
                "[OrphanSweep] EPERM signalling pid=%s — different UID?",
                pid,
            )
        except OSError as exc:
            logger.warning(
                "[OrphanSweep] os.kill(%s, SIGKILL) raised: %s", pid, exc,
            )

    return killed


def cgroup_available() -> bool:
    """Return True iff the cgroup v2 procs file is readable.

    Cheaper than running a full sweep when callers just want to know
    whether the new mechanism is active. Used by startup logging and
    by tests that should be skipped in environments without cgroup v2.
    """
    try:
        with open(_CGROUP_PROCS_PATH) as f:
            f.read(1)
        return True
    except OSError:
        return False


# Convenience for callers that want to wait briefly after SIGKILL for
# the kernel to reap. The cleanup paths already do this for the parent
# claude process via ``process.wait(timeout=...)``; here we just need
# a coarse "did the cgroup actually shrink" check used by tests.
def wait_for_cgroup_count(
    expected_max: int,
    *,
    timeout_seconds: float = 5.0,
    poll_interval: float = 0.2,
) -> int:
    """Poll the cgroup procs count until it drops to ``expected_max``
    or the timeout elapses. Returns the final observed count.

    Used in tests after :func:`kill_cgroup_orphans` to confirm the
    sweep actually reaped its targets, since SIGKILL delivery is
    asynchronous from the caller's POV.
    """
    deadline = time.monotonic() + timeout_seconds
    last = -1
    while time.monotonic() < deadline:
        pids = read_cgroup_procs() or []
        last = len(pids)
        if last <= expected_max:
            return last
        time.sleep(poll_interval)
    return last
