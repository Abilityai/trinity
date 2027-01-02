"""The script playbook runner (#1512, checkpoints H1, H6, H7, H7b, H7c, H7d).

Ruled T13 shape: one BLOCKING exec, bounded inside the container by the
constant argv prefix `timeout -k <grace> <cap>`, on the runner's own small
thread pool; output read capped and marked when cut; the terminal only through
`TaskExecutionService.apply_result(release_slot=False)`; the slot acquired
before the exec and released exactly once; cancel; and a row a restart left
running failed by the existing recovery, never re-run.

Harness: `docker_service.docker_client` is replaced by a fake whose low-level
`api` RUNS the exec argv on this host with the Exec Create env, and streams
stdout/stderr back demuxed. So the real `timeout -k` prefix bounds a real
process, and the real caps cut real output. Capacity, the terminal applier and
the database writes are recorders on the shared singletons.
"""
from __future__ import annotations

import asyncio
import re
import hashlib
import contextlib
import json
import os
import subprocess
import sys
import time

import pytest
from hypothesis import given, settings, strategies as st

os.environ.setdefault("REDIS_URL", "redis://u:p@127.0.0.1:1/0")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "backend"))
_SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
for p in (_BACKEND, _SRC):
    if p not in sys.path:
        sys.path.insert(0, p)

pytestmark = pytest.mark.unit

AGENT = "agent-1512-runner"
EID = "exec-1512-runner"


@pytest.fixture
def svc():
    from services import script_playbook_service
    return script_playbook_service


def _script(tmp_path, body, name="run.sh"):
    p = tmp_path / name
    p.write_text("#!/bin/sh\n" + body)
    os.chmod(p, 0o755)
    return str(p)


def _sha(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return "0" * 64


def _call(svc, path, args=()):
    # The sha256 the resolver records: the file as it is when the call is made.
    return svc.ScriptCall(name="nightly", script="run.sh", path=path,
                          argv=(path, *args), names=("nightly",), sha256=_sha(path))


# ---------------------------------------------------------------------------
# The fake Docker low-level API: runs the exec locally.
# ---------------------------------------------------------------------------

class _Api:
    def __init__(self, world):
        self.w = world
        self.execs = {}

    def exec_create(self, cid, cmd, **kw):
        self.w.log.append("exec")
        self.w.exec_calls.append((cid, list(cmd), kw))
        eid = f"x{len(self.execs)}"
        self.execs[eid] = (list(cmd), kw)
        return {"Id": eid}

    def exec_start(self, exec_id, stream, demux):
        assert stream is True and demux is True
        cmd, kw = self.execs[exec_id]
        env = {"PATH": os.environ["PATH"], **(kw.get("environment") or {})}
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        self.w.procs.append(proc)
        if self.w.during_exec:
            self.w.during_exec()
        out, err = proc.communicate(timeout=60)
        self.execs[exec_id] = (cmd, kw, proc.returncode)
        for i in range(0, len(out), 4096):
            yield out[i:i + 4096], None
        for i in range(0, len(err), 4096):
            yield None, err[i:i + 4096]

    def exec_inspect(self, exec_id):
        return {"ExitCode": self.execs[exec_id][2]}


class _Client:
    def __init__(self, world):
        self.api = _Api(world)
        self.containers = self

    def get(self, name):
        if self_world_missing(name):
            raise RuntimeError("No such container")
        return type("C", (), {"id": "cid-" + name})()


_MISSING = set()


def self_world_missing(name):
    return name in _MISSING


class _World:
    def __init__(self):
        self.log = []
        self.exec_calls = []
        self.procs = []
        self.during_exec = None
        self.acquired = []
        self.released = []
        self.envelopes = []
        self.script_runs = []
        self.dispatched = []
        self.inflight = []
        self.acquire_raises = None
        self.apply_raises = None
        self.audit_raises = None
        self.started_audits = []
        self.finished_audits = []
        self.refused_audits = []
        self.claimed = set()


@pytest.fixture
def world(svc, monkeypatch):
    from database import db
    from services import agent_call_limiter, capacity_manager, docker_service
    from services import task_execution_service

    w = _World()
    _MISSING.clear()
    monkeypatch.setattr(docker_service, "docker_client", _Client(w))

    class _Cap:
        async def acquire(self, **kw):
            w.log.append("acquire")
            w.acquired.append(kw)
            if w.acquire_raises:
                raise w.acquire_raises

        async def release(self, agent, eid):
            w.log.append("release")
            w.released.append((agent, eid))

    class _Svc:
        async def apply_result(self, agent, envelope, *, activity_id=None, breaker_enabled=False,
                               release_slot=False):
            w.log.append("apply_result")
            w.envelopes.append((envelope, activity_id, release_slot))
            if w.apply_raises:
                raise w.apply_raises
            return {"status": envelope.status}

    monkeypatch.setattr(capacity_manager, "get_capacity_manager", lambda: _Cap())
    monkeypatch.setattr(task_execution_service, "get_task_execution_service", lambda: _Svc())

    @contextlib.asynccontextmanager
    async def track(eid, agent, http_timeout=None):
        w.log.append("inflight+")
        w.inflight.append((eid, agent, http_timeout))
        try:
            yield None
        finally:
            w.log.append("inflight-")
    monkeypatch.setattr(agent_call_limiter, "track_inflight_dispatch", track)

    def set_script_run(eid, record, *, claim_terminal=False, unclaimed_only=False):
        # The one-terminal claim, as the real UPDATE: one winner per row.
        if unclaimed_only and eid in w.claimed:
            return False
        if claim_terminal:
            if eid in w.claimed:
                return False
            w.claimed.add(eid)
        w.script_runs.append((eid, dict(record)))
        return True

    def mark_dispatched(eid, async_dispatch=False):
        w.log.append("dispatched")
        w.dispatched.append(eid)
        return True
    def get_script_run(eid):
        for e, rec in reversed(w.script_runs):
            if e == eid:
                return rec
        return None
    monkeypatch.setattr(db, "set_execution_script_run", set_script_run, raising=False)
    monkeypatch.setattr(db, "get_execution_script_run", get_script_run, raising=False)
    monkeypatch.setattr(db, "mark_execution_dispatched", mark_dispatched, raising=False)

    async def commit(container, call):
        return {"commit": "abc1234", "dirty": False}
    monkeypatch.setattr(svc, "_record_commit", commit)
    # The agent's secret values are read by an exec of their own; that reader
    # has its own test (test_1512_script_review_fixes.py, H5).
    monkeypatch.setattr(svc, "_agent_secret_values", lambda api, container: [])

    async def started(agent, call, *, execution_id, record):
        w.log.append("audit_started")
        w.started_audits.append(execution_id)
        if w.audit_raises:
            raise w.audit_raises

    async def finished(agent, call, *, execution_id, record, status, reason=None):
        w.finished_audits.append((execution_id, status))

    async def refused(agent, playbook, refusal, *, execution_id):
        w.refused_audits.append((execution_id, refusal.reason))
    monkeypatch.setattr(svc, "audit_started", started)
    monkeypatch.setattr(svc, "audit_finished", finished)
    monkeypatch.setattr(svc, "audit_refused", refused)
    return w


def _run(svc, call, **kw):
    kw.setdefault("execution_id", EID)
    kw.setdefault("activity_id", "act-1")
    return asyncio.run(svc.run(AGENT, call, **kw))


def _envelope(world):
    (env, activity_id, release_slot), = world.envelopes
    assert activity_id == "act-1"
    assert release_slot is False, "the runner's finally owns the slot (H7)"
    return env


# ---------------------------------------------------------------------------
# H1 — the argv
# ---------------------------------------------------------------------------

class TestArgv:
    def test_the_prefix_is_constant_and_the_caller_text_is_positional(self, svc):
        call = _call(svc, "/s/nightly/run.sh", ("$(id)", "; rm -rf ~", "--x"))
        assert svc.run_argv(call, 120, "n0nce") == [
            "sh", "-c", svc._RUN_SCRIPT, svc._ARGV0_RUN, "n0nce", call.sha256, "5", "120",
            "/s/nightly/run.sh", "$(id)", "; rm -rf ~", "--x"]

    @settings(max_examples=200, deadline=None)
    @given(st.text(min_size=0, max_size=300).filter(lambda t: "\x00" not in t))
    def test_no_caller_byte_reaches_anything_but_positional_argv(self, rest):
        from services import script_playbook_service as svc
        try:
            args = svc.split_args(rest)
        except svc.ScriptPlaybookRefusal:
            return
        call = _call(svc, "/s/nightly/run.sh", args)
        argv = svc.run_argv(call, 37, "n0nce")
        # The shell is the constant guard only; the caller's text is
        # positional argv after the resolved file, never part of `-c`.
        assert argv[:9] == ["sh", "-c", svc._RUN_SCRIPT, svc._ARGV0_RUN, "n0nce", call.sha256,
                            str(svc.KILL_GRACE_S), "37", "/s/nightly/run.sh"]
        assert tuple(argv[9:]) == args

    @pytest.mark.parametrize("timeout,cap", [
        (None, 120), (900, 120), (120, 120), (30, 30), (1, 1), (0, 120), (-5, 120), ("x", 120)])
    def test_the_cap_is_the_smaller_of_120s_and_the_execution_timeout(self, svc, timeout, cap):
        assert svc.effective_cap(timeout) == cap

    def test_the_env_names_the_run_and_carries_no_caller_shell_text(self, svc):
        call = _call(svc, "/p/run.sh", ("a b", "c"))
        env = svc.run_env(call, execution_id=EID, triggered_by="schedule",
                          schedule_env={"TRINITY_SCHEDULE_ID": "s1", "OTHER": "x"})
        assert env == {"TRINITY_EXECUTION_ID": EID, "TRINITY_PLAYBOOK": "nightly",
                       "TRINITY_TRIGGERED_BY": "schedule", "TRINITY_ARGS_JSON": '["a b", "c"]',
                       "TRINITY_SCHEDULE_ID": "s1", "PYTHONPATH": "/app"}


# ---------------------------------------------------------------------------
# A run end to end
# ---------------------------------------------------------------------------

class TestRun:
    def test_exit_zero_is_success_through_apply_result(self, svc, world, tmp_path):
        path = _script(tmp_path, 'echo "hello $1"; echo "log line" >&2\n')
        _run(svc, _call(svc, path, ("world",)), timeout_seconds=900)
        env = _envelope(world)
        assert env.status == "success"
        assert env.response == "hello world\n"
        assert env.metadata == {} and env.execution_id == EID
        (cid, argv, kw), = world.exec_calls
        assert argv[:3] == ["sh", "-c", svc._RUN_SCRIPT]
        assert argv[5:] == [_sha(path), "5", "120", path, "world"]
        assert kw["user"] == "developer" and kw["workdir"] == "/home/developer"
        assert kw["environment"]["TRINITY_EXECUTION_ID"] == EID
        record = world.script_runs[-1][1]
        assert record == {"playbook": "nightly", "script": "run.sh", "sha256": _sha(path),
                          "commit": "abc1234",
                          "dirty": False, "exit_code": 0, "timed_out": False,
                          "truncated": False, "result_format": "text", "terminal": "success"}

    def test_the_slot_is_taken_before_the_exec_and_released_once_after(self, svc, world, tmp_path):
        _run(svc, _call(svc, _script(tmp_path, "true\n")))
        assert world.log == ["acquire", "dispatched", "audit_started", "inflight+", "exec",
                             "inflight-", "apply_result", "release"]
        assert world.released == [(AGENT, EID)]

    def test_a_script_call_is_never_queued_for_a_pull_worker(self, svc, world, tmp_path):
        """H7b: admitted with `reject` and no overflow payload — the pull gate
        in `capacity.acquire` only queues a `queue_persistent` payload."""
        _run(svc, _call(svc, _script(tmp_path, "true\n")), max_parallel=3)
        (kw,), = [world.acquired]
        assert kw["overflow_policy"] == "reject"
        assert kw["overflow_payload"] is None
        assert kw["max_concurrent"] == 3 and kw["execution_id"] == EID

    def test_json_stdout_is_marked_json(self, svc, world, tmp_path):
        _run(svc, _call(svc, _script(tmp_path, "echo '{\"ok\": true}'\n")))
        assert world.script_runs[-1][1]["result_format"] == "json"
        assert json.loads(_envelope(world).response) == {"ok": True}

    def test_a_non_zero_exit_fails_and_keeps_its_output(self, svc, world, tmp_path):
        _run(svc, _call(svc, _script(tmp_path, "echo partial; echo boom >&2; exit 3\n")))
        env = _envelope(world)
        assert env.status == "failed"
        assert env.error_code.value == "agent_error"
        assert env.error.startswith("script exited 3")
        assert "boom" in env.error and "partial" in env.error
        assert world.script_runs[-1][1]["exit_code"] == 3
        assert world.released == [(AGENT, EID)]

    def test_the_in_container_bound_ends_the_script(self, svc, world, tmp_path):
        path = _script(tmp_path, "echo started; exec sleep 30\n")
        t0 = time.monotonic()
        _run(svc, _call(svc, path), timeout_seconds=1)
        assert time.monotonic() - t0 < 15
        env = _envelope(world)
        assert env.status == "failed" and env.error_code.value == "timeout"
        assert world.script_runs[-1][1]["timed_out"] is True
        assert "started" in env.error
        assert world.procs[0].returncode in (124, 137)

    def test_output_over_the_cap_is_cut_and_marked(self, svc, world, tmp_path, monkeypatch):
        monkeypatch.setattr(svc, "STDOUT_CAP", 1000)
        path = _script(tmp_path, "head -c 50000 /dev/zero | tr '\\0' 'a'\n")
        _run(svc, _call(svc, path))
        resp = _envelope(world).response
        assert resp.startswith("a" * 1000)
        assert resp.endswith("[output cut at 1000 bytes]")
        assert len(resp) < 1100
        assert world.script_runs[-1][1]["truncated"] is True
        assert world.script_runs[-1][1]["result_format"] == "text"

    def test_stderr_over_its_cap_is_cut_and_marked(self, svc, world, tmp_path, monkeypatch):
        monkeypatch.setattr(svc, "STDERR_CAP", 100)
        path = _script(tmp_path, "head -c 5000 /dev/zero | tr '\\0' 'e' >&2; exit 1\n")
        _run(svc, _call(svc, path))
        assert "[output cut at 100 bytes]" in _envelope(world).error

    def test_a_secret_printed_by_the_script_is_redacted(self, svc, world, tmp_path):
        secret = "sk-ant-api03-" + "A1b2C3d4" * 12
        _run(svc, _call(svc, _script(tmp_path, f"echo 'token={secret}'\n")))
        assert secret not in _envelope(world).response
        world.envelopes.clear()
        world.claimed.clear()  # a second run on a fresh row
        _run(svc, _call(svc, _script(tmp_path, f"echo '{secret}' >&2; exit 2\n", "f.sh")))
        assert secret not in _envelope(world).error

    def test_the_run_is_registered_in_flight_for_the_whole_exec(self, svc, world, tmp_path):
        """H7d: the watchdog asks the in-flight marker before failing a row
        its agent does not know; the marker outlives the in-container bound."""
        _run(svc, _call(svc, _script(tmp_path, "true\n")), timeout_seconds=60)
        (eid, agent, bound), = world.inflight
        assert (eid, agent) == (EID, AGENT)
        assert bound >= 60 + svc.KILL_GRACE_S
        i = world.log.index
        assert i("inflight+") < i("exec") < i("inflight-")

    def test_the_runner_uses_its_own_pool(self, svc, world, tmp_path, monkeypatch):
        """The exec blocks a thread for up to the cap: it must be one of the
        runner's own, never the shared Docker pool or the loop's default."""
        import threading
        from services import docker_utils
        pool = svc._ensure_pool()
        assert pool is not docker_utils._docker_executor
        assert pool._max_workers == svc._pool_size()
        names, readers = [], []
        real = svc._exec_blocking

        def on_thread(*a):
            names.append(threading.current_thread().name)
            return real(*a)
        monkeypatch.setattr(svc, "_exec_blocking", on_thread)
        # The stream itself is read on the exec's own daemon reader (review H3).
        world.during_exec = lambda: readers.append(threading.current_thread().name)
        _run(svc, _call(svc, _script(tmp_path, "true\n")))
        assert names and names[0].startswith("script-run")
        assert readers and readers[0] == "script-read"


class TestSlotAndRefusals:
    def test_capacity_full_runs_nothing_and_releases_nothing(self, svc, world, tmp_path):
        from services.capacity_manager import CapacityFull
        world.acquire_raises = CapacityFull(AGENT, 1, "rejected")
        _run(svc, _call(svc, _script(tmp_path, "true\n")))
        assert world.exec_calls == [] and world.released == []
        env = _envelope(world)
        assert env.status == "failed" and env.error_code.value == "capacity"
        assert env.error.startswith("script_capacity")
        assert world.refused_audits == [(EID, "script_capacity")]

    def test_no_start_row_means_no_exec(self, svc, world, tmp_path):
        world.audit_raises = svc.ScriptPlaybookRefusal("script_audit_unavailable", "x")
        _run(svc, _call(svc, _script(tmp_path, "true\n")))
        assert world.exec_calls == []
        env = _envelope(world)
        assert env.error.startswith("script_audit_unavailable")
        assert env.error_code.value == "turn_refused"
        assert world.released == [(AGENT, EID)]

    def test_a_setup_failure_ends_the_row_and_releases_once(self, svc, world, tmp_path, monkeypatch):
        from database import db

        def boom(eid, async_dispatch=False):
            raise RuntimeError("db down")
        monkeypatch.setattr(db, "mark_execution_dispatched", boom, raising=False)
        _run(svc, _call(svc, _script(tmp_path, "true\n")))
        assert world.exec_calls == []
        assert _envelope(world).error.startswith("script_run_unavailable")
        assert world.released == [(AGENT, EID)]

    def test_an_exec_that_cannot_start_fails_and_releases_once(self, svc, world, tmp_path):
        _MISSING.add(f"agent-{AGENT}")
        _run(svc, _call(svc, _script(tmp_path, "true\n")))
        env = _envelope(world)
        assert env.status == "failed" and "could not be started" in env.error
        assert world.released == [(AGENT, EID)]

    def test_a_terminal_writer_that_raises_still_releases_once(self, svc, world, tmp_path):
        world.apply_raises = RuntimeError("db down")
        with pytest.raises(RuntimeError):
            _run(svc, _call(svc, _script(tmp_path, "true\n")))
        assert world.released == [(AGENT, EID)]

    def test_a_run_without_an_execution_row_is_a_programming_error(self, svc, world, tmp_path):
        with pytest.raises(ValueError):
            _run(svc, _call(svc, _script(tmp_path, "true\n")), execution_id="")
        assert world.acquired == []


# ---------------------------------------------------------------------------
# H6 — the terminal goes through apply_result only
# ---------------------------------------------------------------------------

class TestTerminalWriter:
    def test_the_module_writes_no_execution_status_itself(self, svc):
        """Pin on top of the behavioural tests above: the only terminal writer
        the module calls is `apply_result` (AST, live consumer = this file)."""
        import ast
        import inspect
        tree = ast.parse(inspect.getsource(svc))
        calls = {n.func.attr for n in ast.walk(tree)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)}
        assert "apply_result" in calls
        for writer in ("update_execution_status", "mark_execution_failed_by_watchdog",
                       "close_execution_activity", "complete_activity"):
            assert writer not in calls, writer


# ---------------------------------------------------------------------------
# Cancel
# ---------------------------------------------------------------------------

class TestCancel:
    def test_cancel_during_the_exec_ends_the_script_and_writes_cancelled(
            self, svc, world, tmp_path, monkeypatch):
        """The cancel script runs for real here: it finds the run's processes
        by TRINITY_EXECUTION_ID in their environment and signals them.

        Independent of the machine (second review on #5252): the sweep reads
        every process on the host, twice, so its duration is the host's. The
        grace is short, and the proof is the script's own process ended by a
        signal — a `sleep 30` that ran out would exit 0 — not a wall clock."""
        from services import docker_service
        monkeypatch.setattr(svc, "KILL_GRACE_S", 1)

        async def local_exec(container, command, timeout=60, *, environment=None, user="developer"):
            out = subprocess.run(command, capture_output=True, timeout=30)
            return {"exit_code": out.returncode, "output": out.stdout.decode(), "timed_out": False}
        monkeypatch.setattr(docker_service, "execute_command_in_container", local_exec)

        counted = []

        def during():
            time.sleep(0.3)
            counted.append(asyncio.run(svc.cancel(AGENT, EID)))
        world.during_exec = during
        _run(svc, _call(svc, _script(tmp_path, "exec sleep 30\n")), timeout_seconds=60)
        (proc,) = world.procs
        assert proc.returncode != 0, "the script ran to its end: the cancel never reached it"
        assert counted and counted[0] >= 1
        env = _envelope(world)
        assert env.status == "cancelled"
        assert world.released == [(AGENT, EID)]
        assert EID not in svc._cancelled

    def test_cancel_passes_the_id_as_a_positional_parameter(self, svc, monkeypatch):
        from services import docker_service
        seen = []

        async def fake(container, command, timeout=60, *, environment=None, user="developer"):
            seen.append(list(command))
            return {"exit_code": 0, "output": "0\n", "timed_out": False}
        monkeypatch.setattr(docker_service, "execute_command_in_container", fake)
        monkeypatch.setattr(svc, "KILL_GRACE_S", 0)
        assert asyncio.run(svc.cancel(AGENT, EID)) == 0
        # TERM, then (review S5) KILL after the grace even when none was found.
        term, kill = seen
        assert term[:3] == ["sh", "-c", svc._CANCEL_SCRIPT] and term[-1] == EID
        assert kill[:3] == ["sh", "-c", svc._KILL_SCRIPT] and kill[-1] == EID
        svc._cancelled.discard(EID)

    @pytest.mark.parametrize("eid", ["-rfAb3xYz0123456789abc", "_Ab3xYz0123456789abcde"])
    def test_an_id_leading_with_dash_is_a_real_id_sent_only_as_dollar_one(
            self, svc, monkeypatch, eid):
        """`token_urlsafe(16)` ids may lead with `-` or `_` (about one in 32).
        The id reaches the shell only as `$1` after the constant script and
        `$0`, never as an option."""
        from services import docker_service
        seen = []

        async def fake(container, command, timeout=60, *, environment=None, user="developer"):
            seen.append(list(command))
            return {"exit_code": 0, "output": "0\n", "timed_out": False}
        monkeypatch.setattr(docker_service, "execute_command_in_container", fake)
        monkeypatch.setattr(svc, "KILL_GRACE_S", 0)
        assert asyncio.run(svc.cancel(AGENT, eid)) == 0
        assert seen == [["sh", "-c", svc._CANCEL_SCRIPT, svc._ARGV0, eid],
                        ["sh", "-c", svc._KILL_SCRIPT, svc._ARGV0, eid]]
        svc._cancelled.discard(eid)

    @pytest.mark.parametrize("bad", ["", "a b", "x;rm", "$(id)", "a/b", "a" * 200])
    def test_a_malformed_id_is_never_sent(self, svc, monkeypatch, bad):
        from services import docker_service

        sent = []

        async def fake(*a, **k):
            sent.append(a)
            return {"exit_code": 0, "output": "1\n", "timed_out": False}
        monkeypatch.setattr(docker_service, "execute_command_in_container", fake)
        assert asyncio.run(svc.cancel(AGENT, bad)) == 0
        assert sent == [], "no exec for a malformed id"
        assert bad not in svc._cancelled


# ---------------------------------------------------------------------------
# H7c — never retried by the scheduler
# ---------------------------------------------------------------------------

@pytest.fixture
def sched_db(tmp_path):
    import sqlite3
    from datetime import datetime
    from scheduler.database import SchedulerDatabase
    path = str(tmp_path / "scheduler.db")
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE agent_schedules (
            id TEXT PRIMARY KEY, agent_name TEXT NOT NULL, name TEXT NOT NULL,
            cron_expression TEXT NOT NULL, message TEXT NOT NULL,
            enabled INTEGER DEFAULT 1, timezone TEXT DEFAULT 'UTC',
            description TEXT, owner_id INTEGER, created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL, last_run_at TEXT, next_run_at TEXT,
            model TEXT, timeout_seconds INTEGER, max_retries INTEGER DEFAULT 0,
            retry_delay_seconds INTEGER DEFAULT 60, deleted_at TEXT);
        CREATE TABLE schedule_executions (
            id TEXT PRIMARY KEY, schedule_id TEXT, agent_name TEXT NOT NULL,
            status TEXT NOT NULL, started_at TEXT NOT NULL, completed_at TEXT,
            duration_ms INTEGER, message TEXT NOT NULL, response TEXT, error TEXT,
            triggered_by TEXT NOT NULL, context_used INTEGER, context_max INTEGER,
            cost REAL, tool_calls TEXT, execution_log TEXT, claude_session_id TEXT,
            source_user_id INTEGER, source_user_email TEXT, source_agent_name TEXT,
            source_mcp_key_id TEXT, source_mcp_key_name TEXT, model_used TEXT,
            skip_reason TEXT, attempt_number INTEGER DEFAULT 1,
            retry_of_execution_id TEXT, retry_scheduled_at TEXT, claim_token TEXT,
            chain_depth INTEGER, run_context TEXT, subscription_id TEXT, script_run TEXT);
        CREATE TABLE agent_ownership (
            agent_name TEXT PRIMARY KEY, owner_id INTEGER NOT NULL,
            autonomy_enabled INTEGER DEFAULT 0, created_at TEXT, deleted_at TEXT,
            subscription_id TEXT);
    """)
    now = datetime.utcnow().isoformat()
    conn.execute("INSERT INTO agent_ownership (agent_name, owner_id, autonomy_enabled, created_at) "
                 "VALUES ('test-agent', 1, 1, ?)", (now,))
    conn.execute("INSERT INTO agent_schedules (id, agent_name, name, cron_expression, message, "
                 "created_at, updated_at, max_retries) VALUES ('schedule-1', 'test-agent', "
                 "'Nightly', '0 9 * * *', '/nightly', ?, ?, 3)", (now, now))
    conn.commit()
    conn.close()
    return SchedulerDatabase(database_path=path)


class TestNoRetry:
    def _service(self, db):
        from unittest.mock import MagicMock
        from scheduler.service import SchedulerService
        service = SchedulerService(database=db, lock_manager=MagicMock())
        service._redis = MagicMock()
        service._schedule_retry_job = MagicMock()
        return service

    def _failed(self, db, script_run):
        import sqlite3
        from scheduler.models import ExecutionStatus
        run = db.create_execution(schedule_id="schedule-1", agent_name="test-agent",
                                  message="/nightly", triggered_by="schedule")
        db.update_execution_status(run.id, ExecutionStatus.FAILED, error="script exited 3")
        if script_run is not None:
            conn = sqlite3.connect(db.database_path if hasattr(db, "database_path") else db.db_path)
            conn.execute("UPDATE schedule_executions SET script_run = ? WHERE id = ?",
                         (script_run, run.id))
            conn.commit()
            conn.close()
        return db.get_execution(run.id)

    def test_a_failed_script_run_is_not_retried(self, sched_db):
        service = self._service(sched_db)
        execution = self._failed(sched_db, json.dumps({"playbook": "nightly", "exit_code": 3}))
        assert execution.script_run
        asyncio.run(service._maybe_schedule_retry(execution, error_msg="script exited 3"))
        service._schedule_retry_job.assert_not_called()

    def test_a_failed_model_run_is_still_retried(self, sched_db):
        service = self._service(sched_db)
        execution = self._failed(sched_db, None)
        asyncio.run(service._maybe_schedule_retry(execution, error_msg="script exited 3"))
        service._schedule_retry_job.assert_called_once()


# ---------------------------------------------------------------------------
# Recovery — a row a backend restart left running is failed, never re-run
# ---------------------------------------------------------------------------

class TestRestartRecovery:
    def test_startup_recovery_fails_a_script_row_its_agent_never_knew(self, monkeypatch):
        from datetime import datetime, timedelta, timezone
        from services import cleanup_service

        old = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat().replace("+00:00", "Z")
        row = {"id": EID, "agent_name": AGENT, "started_at": old,
               "claude_session_id": "dispatched",
               "script_run": json.dumps({"playbook": "nightly", "script": "run.sh"})}
        failed, released, posted = [], [], []

        class _Db:
            def get_running_executions(self):
                return [row]

            def mark_execution_failed_by_watchdog(self, execution_id, error_message):
                failed.append((execution_id, error_message))
                return True

        class _Resp:
            def __init__(self, code, body):
                self.status_code, self._b = code, body

            def json(self):
                return self._b

        class _AgentClient:
            async def get(self, path, timeout=None):
                if path == "/api/executions/running":
                    return _Resp(200, {"executions": []})
                return _Resp(404, {})

            async def post(self, *a, **k):
                posted.append(a)
                raise AssertionError("recovery must never re-run a script")

        class _Cap:
            async def release(self, agent, eid):
                released.append((agent, eid))

        async def absent(ids):
            return {i: "absent" for i in ids}

        async def no_slots():
            return {}

        async def no_close(*a, **k):
            return False

        from services import agent_client, activity_service as act_mod
        monkeypatch.setattr(cleanup_service, "db", _Db())
        monkeypatch.setattr(cleanup_service, "get_capacity_manager", lambda: _Cap())
        monkeypatch.setattr(cleanup_service, "_inflight_verdicts", absent)
        monkeypatch.setattr(cleanup_service, "_reconcile_orphaned_slots", no_slots)
        monkeypatch.setattr(agent_client, "get_agent_client", lambda name: _AgentClient())
        from services import docker_service
        monkeypatch.setattr(docker_service, "get_agent_container",
                            lambda name: type("C", (), {"status": "running"})())
        monkeypatch.setattr(act_mod.activity_service, "close_execution_activity", no_close)

        stats = asyncio.run(cleanup_service.recover_orphaned_executions())
        assert failed and failed[0][0] == EID
        assert stats["recovered"] == 1
        assert released == [(AGENT, EID)]
        assert posted == []


# ---------------------------------------------------------------------------
# The folder record (review item 2): the script's sha256 taken at resolve is
# re-checked inside the same exec that starts it.
# ---------------------------------------------------------------------------

class TestScriptChanged:
    def test_a_script_changed_after_resolve_is_refused_and_never_runs(self, svc, world, tmp_path):
        marker = tmp_path / "ran"
        path = _script(tmp_path, f"touch {marker}\n")
        call = _call(svc, path)
        # Changed on disk between the resolve and the run.
        with open(path, "a") as f:
            f.write("echo changed\n")
        _run(svc, call)
        assert not marker.exists(), "a changed script must never run"
        env = _envelope(world)
        assert env.status == "failed"
        assert env.error.startswith("script_changed")
        assert world.refused_audits == [(EID, "script_changed")]
        # Review S6a: a started run closes with a finish row too.
        assert world.finished_audits == [(EID, "failed")]
        assert world.released == [(AGENT, EID)]

    def test_a_call_without_a_recorded_hash_never_runs(self, svc, world, tmp_path):
        marker = tmp_path / "ran"
        path = _script(tmp_path, f"touch {marker}\n")
        call = svc.ScriptCall(name="nightly", script="run.sh", path=path, argv=(path,),
                              names=("nightly",))
        _run(svc, call)
        assert not marker.exists()
        assert world.refused_audits == [(EID, "script_changed")]

    def test_a_script_that_exits_87_itself_is_an_ordinary_failure(self, svc, world, tmp_path):
        """Only the guard's own nonce marks a mismatch; a script cannot forge it."""
        path = _script(tmp_path, "echo forged >&2; exit 87\n")
        _run(svc, _call(svc, path))
        env = _envelope(world)
        assert env.status == "failed" and env.error.startswith("script exited 87")
        assert world.refused_audits == []

    def test_the_unchanged_script_runs_and_its_hash_is_on_the_record(self, svc, world, tmp_path):
        path = _script(tmp_path, "echo ok\n")
        _run(svc, _call(svc, path))
        assert _envelope(world).status == "success"
        assert world.script_runs[-1][1]["sha256"] == _sha(path)


class TestFolderRecord:
    """`commit` / `dirty` cover the WHOLE playbook folder, not the script's
    own directory: a SKILL.md edit beside a script in `bin/` is dirty."""

    def _repo(self, tmp_path):
        import subprocess
        home = tmp_path / "home"
        folder = home / ".claude" / "skills" / "nightly"
        (folder / "bin").mkdir(parents=True)
        (folder / "SKILL.md").write_text("---\nscript: bin/run.sh\n---\n")
        (folder / "bin" / "run.sh").write_text("#!/bin/sh\n")
        for cmd in (["init", "-q"], ["add", "."],
                    ["-c", "user.email=t@example.com", "-c", "user.name=t", "commit", "-qm", "x"]):
            subprocess.run(["git", "-C", str(home), *cmd], check=True, capture_output=True)
        return home, folder

    def _record(self, svc, monkeypatch, home, folder):
        import subprocess
        from services import docker_service
        seen = []

        async def fake(container, command, timeout=60, *, environment=None, user="developer"):
            seen.append(list(command))
            argv = [str(home) if a == "/home/developer" else a for a in command]
            out = subprocess.run(argv, capture_output=True)
            return {"exit_code": out.returncode, "output": out.stdout.decode(), "timed_out": False}
        monkeypatch.setattr(docker_service, "execute_command_in_container", fake)
        monkeypatch.setattr(svc, "SKILLS_ROOT", str(folder.parent))
        call = svc.ScriptCall(name="nightly", script="bin/run.sh",
                              path=str(folder / "bin" / "run.sh"),
                              argv=(str(folder / "bin" / "run.sh"),), names=("nightly",))
        return asyncio.run(svc._record_commit("agent-x", call)), seen

    def test_a_skill_md_edit_beside_a_script_in_a_subfolder_is_dirty(self, svc, monkeypatch, tmp_path):
        home, folder = self._repo(tmp_path)
        (folder / "SKILL.md").write_text("---\nscript: bin/run.sh\n---\nedited\n")
        record, seen = self._record(svc, monkeypatch, home, folder)
        assert record["dirty"] is True
        assert re.fullmatch(r"[0-9a-f]{40}", record["commit"])
        assert seen[-1][-1] == str(folder), "status is asked over the playbook folder"

    def test_a_clean_folder_is_not_dirty(self, svc, monkeypatch, tmp_path):
        home, folder = self._repo(tmp_path)
        record, _ = self._record(svc, monkeypatch, home, folder)
        assert record["dirty"] is False
