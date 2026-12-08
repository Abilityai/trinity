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


def _recording_finish(svc, monkeypatch):
    finished = []

    async def finished_row(agent, call, *, execution_id, record, status, reason=None):
        finished.append((execution_id, status, reason))
    monkeypatch.setattr(svc, "audit_finished", finished_row)
    return finished


class _StubDb:
    def __init__(self, record):
        self.record = record
        self.failed = []

    def mark_execution_failed_by_watchdog(self, execution_id, error_message):
        self.failed.append(execution_id)
        return True

    def get_execution_script_run(self, eid):
        return self.record


class TestH4FinishRowOnEveryPath:
    def test_restart_recovery_writes_the_finish_row(self, svc, monkeypatch):
        from services import cleanup_service, activity_service as act_mod
        finished = _recording_finish(svc, monkeypatch)
        stub = _StubDb({"playbook": "nightly", "script": "run.sh"})
        monkeypatch.setattr(cleanup_service, "db", stub)
        monkeypatch.setattr(svc, "db", stub)

        async def no_close(*a, **k):
            return False
        monkeypatch.setattr(act_mod.activity_service, "close_execution_activity", no_close)

        class _Cap:
            async def release(self, agent, eid):
                pass
        row = {"id": EID, "script_run": '{"playbook": "nightly", "script": "run.sh"}'}
        assert asyncio.run(cleanup_service._recover_execution(row, AGENT, _Cap())) is True
        assert finished == [(EID, "failed", "backend_restart")]

    def test_the_watchdog_writes_the_finish_row(self, svc, monkeypatch):
        from services import cleanup_service, activity_service as act_mod
        finished = _recording_finish(svc, monkeypatch)
        stub = _StubDb({"playbook": "nightly", "script": "run.sh"})
        monkeypatch.setattr(cleanup_service, "db", stub)
        monkeypatch.setattr(svc, "db", stub)

        async def no_close(*a, **k):
            return False
        monkeypatch.setattr(act_mod.activity_service, "close_execution_activity", no_close)

        class _Cap:
            async def release_if_matches(self, agent, eid):
                pass
        monkeypatch.setattr(cleanup_service, "get_capacity_manager", lambda: _Cap())
        service = cleanup_service.CleanupService()

        async def no_ws(*a, **k):
            return None
        monkeypatch.setattr(service, "_broadcast_watchdog_event", no_ws)
        assert asyncio.run(service._recover_execution(EID, AGENT, "stale", "auto_terminated"))
        assert finished == [(EID, "failed", "watchdog")]

    def test_a_model_row_gets_no_finish_row(self, svc, monkeypatch):
        from services import cleanup_service, activity_service as act_mod
        finished = _recording_finish(svc, monkeypatch)
        stub = _StubDb(None)
        monkeypatch.setattr(cleanup_service, "db", stub)
        monkeypatch.setattr(svc, "db", stub)

        async def no_close(*a, **k):
            return False
        monkeypatch.setattr(act_mod.activity_service, "close_execution_activity", no_close)

        class _Cap:
            async def release(self, agent, eid):
                pass
        assert asyncio.run(cleanup_service._recover_execution({"id": EID}, AGENT, _Cap()))
        assert finished == []

    def test_a_terminal_write_that_raises_still_writes_the_finish_row(
            self, svc, world, tmp_path, monkeypatch):
        world.apply_raises = RuntimeError("db down")
        finished = _recording_finish(svc, monkeypatch)
        with pytest.raises(RuntimeError):
            _run(svc, _call(svc, _script(tmp_path, "true\n")))
        assert len(finished) == 1 and finished[0][0] == EID
        assert finished[0][2] == "terminal_write_failed"
        assert world.released == [(AGENT, EID)]

    def test_the_finish_row_names_the_status_that_stood(self, svc, world, tmp_path, monkeypatch):
        """Another writer won the status CAS between the claim and the write:
        the row says cancelled, so the finish row says cancelled."""
        from database import db
        finished = _recording_finish(svc, monkeypatch)
        monkeypatch.setattr(db, "get_execution",
                            lambda eid: type("R", (), {"status": "cancelled"})(), raising=False)
        _run(svc, _call(svc, _script(tmp_path, "true\n")))
        assert finished == [(EID, "cancelled", None)]


class TestH5RedactionByValue:
    def test_a_secret_with_no_shape_is_redacted_by_value(self, svc, world, tmp_path, monkeypatch):
        """The agent's own credential value, printed bare: gone from the
        response and from a failed run's error."""
        secret = "plainvalue-9f3c2a71q"
        monkeypatch.setattr(svc, "_agent_secret_values", lambda api, container: [secret],
                            raising=False)
        _run(svc, _call(svc, _script(tmp_path, f"echo '{secret}'\n")))
        (env, _a, _r), = world.envelopes
        assert secret not in env.response
        world.envelopes.clear()
        world.claimed.clear()
        _run(svc, _call(svc, _script(tmp_path, f"echo 'x {secret}' >&2; exit 3\n", "f.sh")))
        (env, _a, _r), = world.envelopes
        assert secret not in env.error

    def test_a_secret_split_by_the_cut_keeps_no_head(self, svc, world, tmp_path, monkeypatch):
        secret = "sk-ant-api03-" + "A1b2C3d4" * 12
        monkeypatch.setattr(svc, "STDOUT_CAP", 120)
        monkeypatch.setattr(svc, "_agent_secret_values", lambda api, container: [],
                            raising=False)
        # The cut lands inside the key: 100 bytes of padding, then the key.
        _run(svc, _call(svc, _script(tmp_path, f"printf '%0100d' 0; echo '{secret}'\n")))
        (env, _a, _r), = world.envelopes
        assert secret[:20] not in env.response
        assert "[output cut at 120 bytes]" in env.response

    def test_the_reader_takes_the_agent_env_file_and_secret_named_env(self, svc):
        class _Api:
            def exec_create(self, cid, cmd, **kw):
                assert cmd[-1] == "/home/developer/.env" and kw.get("user") == "developer"
                return {"Id": "e"}

            def exec_start(self, exec_id, stream=False, demux=False):
                return b"# c\nDB_URL='postgres://u:longpassword1@h/db'\nSHORT=abc\nPLAIN=opaquevalue77\n"

        container = type("C", (), {"id": "cid", "attrs": {"Config": {"Env": [
            "MY_API_TOKEN=tok-value-123456", "PATH=/usr/bin:/bin:/usr/local/bin", "HOME=/home/developer"]}}})()
        values = set(svc._agent_secret_values(_Api(), container))
        assert {"postgres://u:longpassword1@h/db", "opaquevalue77", "tok-value-123456"} <= values
        assert "abc" not in values and "/usr/bin:/bin:/usr/local/bin" not in values


class TestF2CancelEscalates:
    def test_cancel_sends_term_then_kill_after_the_grace(self, svc, monkeypatch):
        sent = []

        async def sweep(container, script, *params):
            sent.append(script)
            return {"exit_code": 0, "output": "1"}
        monkeypatch.setattr(svc, "_exec", sweep)
        monkeypatch.setattr(svc, "KILL_GRACE_S", 0)
        assert asyncio.run(svc.cancel(AGENT, EID)) == 1
        svc._cancelled.discard(EID)
        assert sent == [svc._CANCEL_SCRIPT, svc._KILL_SCRIPT]

    def test_nothing_signalled_sends_no_kill(self, svc, monkeypatch):
        sent = []

        async def sweep(container, script, *params):
            sent.append(script)
            return {"exit_code": 0, "output": "0"}
        monkeypatch.setattr(svc, "_exec", sweep)
        asyncio.run(svc.cancel(AGENT, EID))
        svc._cancelled.discard(EID)
        assert sent == [svc._CANCEL_SCRIPT]
