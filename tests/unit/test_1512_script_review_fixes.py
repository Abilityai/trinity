"""Review fixes for script playbooks (#1512): H1–H6 and the F2 items.

Each test drives the runner (`script_playbook_service.run` / `terminate` /
`resolve`) on the same fake world as `test_1512_script_runner.py`: a fake
Docker low-level API that runs the exec argv on this host.
"""
from __future__ import annotations

import asyncio
import os
import sys

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@127.0.0.1:1/0")
os.environ.setdefault("SECRET_KEY", "test-secret")
sys.path.insert(0, os.path.dirname(__file__))

from test_1512_script_runner import (  # noqa: E402,F401 — shared fake world
    AGENT, EID, _call, _run, _script, svc, world,
)

pytestmark = pytest.mark.unit


def _claims_view(world, monkeypatch):
    """The read side of the fake claim: a claimed row's record names its terminal."""
    from database import db

    def get_script_run(eid):
        for e, rec in reversed(world.script_runs):
            if e == eid:
                return rec
        return None
    monkeypatch.setattr(db, "get_execution_script_run", get_script_run, raising=False)


class TestH1CancelBeforeExec:
    def test_a_cancel_during_the_start_audit_stops_the_run(self, svc, world, tmp_path, monkeypatch):
        """terminate wins the claim while the start row is being written: the
        script is never exec'd, one terminal stands, one finish row."""
        _claims_view(world, monkeypatch)

        async def no_procs(container, script, *params):
            return {"exit_code": 0, "output": "0"}
        monkeypatch.setattr(svc, "_exec", no_procs)

        real_started = svc.audit_started

        async def started_then_cancel(agent, call, *, execution_id, record):
            await real_started(agent, call, execution_id=execution_id, record=record)
            assert await svc.terminate(AGENT, execution_id) is True
        monkeypatch.setattr(svc, "audit_started", started_then_cancel)

        marker = tmp_path / "ran"
        _run(svc, _call(svc, _script(tmp_path, f"touch {marker}\n")))
        assert "exec" not in world.log
        assert not marker.exists()
        assert [e.status for e, _a, _r in world.envelopes] == ["cancelled"]
        assert world.finished_audits == [(EID, "cancelled")]
        assert world.released == [(AGENT, EID)]

    def test_a_cancel_flag_set_before_the_exec_stops_the_run(self, svc, world, tmp_path, monkeypatch):
        """cancel() reached this worker before terminate's claim: the run
        settles CANCELLED itself and never execs."""
        _claims_view(world, monkeypatch)
        real_started = svc.audit_started

        async def started_then_flag(agent, call, *, execution_id, record):
            await real_started(agent, call, execution_id=execution_id, record=record)
            svc._cancelled.add(execution_id)
        monkeypatch.setattr(svc, "audit_started", started_then_flag)

        _run(svc, _call(svc, _script(tmp_path, "true\n")))
        assert "exec" not in world.log
        assert [e.status for e, _a, _r in world.envelopes] == ["cancelled"]
        assert world.finished_audits == [(EID, "cancelled")]
        assert world.released == [(AGENT, EID)]

    def test_the_start_record_never_overwrites_a_claimed_terminal(self, svc, world, tmp_path, monkeypatch):
        _claims_view(world, monkeypatch)
        world.claimed.add(EID)
        world.script_runs.append((EID, {"playbook": "nightly", "terminal": "cancelled"}))
        _run(svc, _call(svc, _script(tmp_path, "true\n")))
        assert "exec" not in world.log
        assert all(rec.get("terminal") == "cancelled" for e, rec in world.script_runs if e == EID)
        assert world.envelopes == []
        assert world.released == [(AGENT, EID)]


class TestH2BusyPool:
    def test_no_free_worker_refuses_capacity_before_the_start_row(
            self, svc, world, tmp_path, monkeypatch):
        """Every runner worker is busy (two long runs): refused
        `script_capacity`, no start row, no exec, no synthesised timeout, the
        slot released once."""
        import threading
        monkeypatch.setattr(svc, "_OUTER_SLACK_S", 0)
        gate = threading.Event()
        busy = []
        for _ in range(svc.RUN_WORKERS):
            if hasattr(svc, "_run_workers"):
                assert svc._run_workers.acquire(blocking=False)
            busy.append(svc._run_pool.submit(gate.wait, 30))
        try:
            _run(svc, _call(svc, _script(tmp_path, "true\n")), timeout_seconds=1)
        finally:
            gate.set()
            for f in busy:
                f.result(timeout=10)
            if hasattr(svc, "_run_workers"):
                for _ in busy:
                    svc._run_workers.release()
        assert "exec" not in world.log
        assert world.started_audits == []
        (env, _a, _r), = world.envelopes
        assert "timed out" not in str(env.error)
        assert env.status == "failed" and str(env.error).startswith("script_capacity")
        assert world.refused_audits == [(EID, "script_capacity")]
        assert world.released == [(AGENT, EID)]

    def test_the_worker_is_returned_after_each_run(self, svc, world, tmp_path):
        for i in range(svc.RUN_WORKERS + 1):
            world.envelopes.clear()
            world.claimed.clear()
            _run(svc, _call(svc, _script(tmp_path, "true\n")))
            (env, _a, _r), = world.envelopes
            assert env.status == "success", i


class _HeldOpenApi:
    """An exec whose script exited 0 but left a child holding stdout: the
    stream yields the output, then never ends while the child lives."""

    def __init__(self, release_after):
        import threading
        self.release = threading.Event()
        self.release_after = release_after
        self.inspects = 0

    def exec_create(self, cid, cmd, **kw):
        return {"Id": "held"}

    def exec_start(self, exec_id, stream, demux):
        yield b"done\n", None
        self.release.wait(self.release_after)

    def exec_inspect(self, exec_id):
        self.inspects += 1
        return {"Running": False, "ExitCode": 0}


class TestH3HeldStream:
    def test_a_child_holding_stdout_does_not_pin_the_runner(self, svc, world, tmp_path, monkeypatch):
        import time
        from services import docker_service
        monkeypatch.setattr(svc, "_OUTER_SLACK_S", 0)
        api = _HeldOpenApi(release_after=20)
        client = type("Cl", (), {"api": api, "containers": type(
            "Cs", (), {"get": staticmethod(lambda n: type("C", (), {"id": "cid"})())})()})()
        monkeypatch.setattr(docker_service, "docker_client", client)
        swept = []

        async def sweep(container, script, *params):
            swept.append((script, params))
            api.release.set()  # the KILL ends the child, the stream closes
            return {"exit_code": 0, "output": "1"}
        monkeypatch.setattr(svc, "_exec", sweep)
        t0 = time.monotonic()
        try:
            _run(svc, _call(svc, _script(tmp_path, "true\n")), timeout_seconds=10)
        finally:
            api.release.set()
        assert time.monotonic() - t0 < 8
        (env, _a, _r), = world.envelopes
        assert env.status == "success" and env.response.startswith("done")
        assert any("KILL" in script for script, _p in swept), "the held-open child is killed"
        assert svc._run_workers.acquire(blocking=False)
        svc._run_workers.release()
