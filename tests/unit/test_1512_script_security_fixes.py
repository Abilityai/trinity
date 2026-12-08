"""Security-pass fixes for script playbooks (#1512): S1–S6 and the runner pool.

Each test reproduces the reviewer's probe on the fake world of
`test_1512_script_runner.py` (a fake Docker low-level API that runs the exec
argv on this host, or a scripted stream where the probe needs one).
"""
from __future__ import annotations

import asyncio
import os
import sys
import threading
import time

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@127.0.0.1:1/0")
os.environ.setdefault("SECRET_KEY", "test-secret")
sys.path.insert(0, os.path.dirname(__file__))

from test_1512_script_runner import (  # noqa: E402,F401 — shared fake world
    AGENT, EID, _call, _run, _script, svc, world,
)

pytestmark = pytest.mark.unit


def _install_api(monkeypatch, api):
    from services import docker_service
    client = type("Cl", (), {"api": api, "containers": type(
        "Cs", (), {"get": staticmethod(lambda n: type("C", (), {"id": "cid", "attrs": {}})())})()})()
    monkeypatch.setattr(docker_service, "docker_client", client)


class _WritingHolderApi:
    """The script ended, but a child it left behind writes every 50 ms: the
    stream never runs empty and never ends until the child is killed."""

    def __init__(self):
        self.release = threading.Event()
        self.created = 0

    def exec_create(self, cid, cmd, **kw):
        self.created += 1
        return {"Id": "writer"}

    def exec_start(self, exec_id, stream, demux):
        t0 = time.monotonic()
        while not self.release.is_set() and time.monotonic() - t0 < 30:
            yield b"y\n", None
            time.sleep(0.05)

    def exec_inspect(self, exec_id):
        return {"Running": False, "ExitCode": 0}


class TestS1WritingHolder:
    def test_a_child_that_keeps_writing_cannot_hold_the_runner(self, svc, world, tmp_path, monkeypatch):
        monkeypatch.setattr(svc, "KILL_GRACE_S", 0)
        monkeypatch.setattr(svc, "_READ_SLACK_S", 0)
        api = _WritingHolderApi()
        _install_api(monkeypatch, api)
        swept = []

        async def sweep(container, script, *params):
            swept.append(script)
            if script == svc._KILL_SCRIPT:
                api.release.set()
            return {"exit_code": 0, "output": "1"}
        monkeypatch.setattr(svc, "_exec", sweep)
        t0 = time.monotonic()
        try:
            _run(svc, _call(svc, _script(tmp_path, "true\n")), timeout_seconds=1)
        finally:
            api.release.set()
        assert time.monotonic() - t0 < 6
        assert svc._KILL_SCRIPT in swept, "the writing child is killed"
        # The runner thread let go: its permit is back.
        got, deadline = False, time.monotonic() + 3
        while not got and time.monotonic() < deadline:
            got = svc._run_workers.acquire(blocking=False)
            time.sleep(0 if got else 0.05)
        assert got, "the runner's permit was not returned"
        svc._run_workers.release()

    def test_the_outer_timeout_also_runs_the_kill_sweep(self, svc, world, tmp_path, monkeypatch):
        """The outer await gives up first (in-container bound failed): the
        KILL sweep still runs."""
        monkeypatch.setattr(svc, "_OUTER_SLACK_S", 0)
        monkeypatch.setattr(svc, "KILL_GRACE_S", 0)
        release = threading.Event()

        def stuck(container_name, argv, env, cap, *a, **kw):
            try:
                release.wait(10)
                return svc.RunOutput(0, "", "", False, False, False)
            finally:
                svc._give_permit(container_name)
        monkeypatch.setattr(svc, "_exec_owned", stuck)
        swept = []

        async def sweep(container, script, *params):
            swept.append(script)
            release.set()
            return {"exit_code": 0, "output": "1"}
        monkeypatch.setattr(svc, "_exec", sweep)
        try:
            _run(svc, _call(svc, _script(tmp_path, "true\n")), timeout_seconds=1)
        finally:
            release.set()
        assert svc._KILL_SCRIPT in swept


def _finish_reasons(svc, world, monkeypatch):
    rows = []

    async def finished(agent, call, *, execution_id, record, status, reason=None):
        world.finished_audits.append((execution_id, status))
        rows.append({"status": status, "reason": reason, "record": dict(record)})
    monkeypatch.setattr(svc, "audit_finished", finished)
    return rows


class TestS5CancelInTheWorkerWindow:
    def test_a_cancel_during_the_secrets_read_runs_nothing(self, svc, world, tmp_path, monkeypatch):
        """The reviewer's probe: the cancel lands while the secret values are
        read. No exec, CANCELLED, and the finish row says nothing was exec'd."""
        rows = _finish_reasons(svc, world, monkeypatch)

        async def no_procs(container, script, *params):
            return {"exit_code": 0, "output": "0"}
        monkeypatch.setattr(svc, "_exec", no_procs)
        monkeypatch.setattr(svc, "KILL_GRACE_S", 0)

        def secrets_then_cancel(api, container):
            asyncio.run(svc.cancel(AGENT, EID))
            return []
        monkeypatch.setattr(svc, "_agent_secret_values", secrets_then_cancel)
        marker = tmp_path / "ran"
        _run(svc, _call(svc, _script(tmp_path, f"touch {marker}\n")))
        assert "exec" not in world.log
        assert not marker.exists()
        assert [e.status for e, _a, _r in world.envelopes] == ["cancelled"]
        assert [r["reason"] for r in rows] == ["cancelled_before_exec"]
        assert world.released == [(AGENT, EID)]

    def test_the_worker_checks_the_cancel_right_before_the_exec(self, svc, world, tmp_path, monkeypatch):
        """A cancel after the runner's last look but before exec_create: the
        worker sees it and creates no exec."""
        rows = _finish_reasons(svc, world, monkeypatch)
        from services import docker_service
        real_get = docker_service.docker_client.get

        def get_then_cancel(name):
            svc._cancel_event(EID).set()
            return real_get(name)
        monkeypatch.setattr(docker_service.docker_client, "get", get_then_cancel)
        marker = tmp_path / "ran"
        _run(svc, _call(svc, _script(tmp_path, f"touch {marker}\n")))
        assert "exec" not in world.log
        assert not marker.exists()
        assert [e.status for e, _a, _r in world.envelopes] == ["cancelled"]
        assert [r["reason"] for r in rows] == ["cancelled_before_exec"]

    def test_cancel_kills_after_the_grace_even_when_nothing_was_found(self, svc, monkeypatch):
        sent = []

        async def sweep(container, script, *params):
            sent.append(script)
            return {"exit_code": 0, "output": "0"}
        monkeypatch.setattr(svc, "_exec", sweep)
        monkeypatch.setattr(svc, "KILL_GRACE_S", 0)
        asyncio.run(svc.cancel(AGENT, EID))
        svc._cancelled.discard(EID)
        assert sent == [svc._CANCEL_SCRIPT, svc._KILL_SCRIPT]


class TestS2SplitValueUnderTheCut:
    def test_a_value_split_by_the_buffer_end_never_comes_back_under_the_cut(
            self, svc, world, tmp_path, monkeypatch):
        """The reviewer's probe, scaled: three whole copies of a 2000-char
        value just before the buffer's end, a fourth split by it. Redacting
        the three shortens the text, so the fourth's head would slide under
        the cap."""
        import random
        rnd = random.Random(1512)
        secret = "".join(rnd.choice("abcdefghijklmnopqrstuvwxyz0123456789") for _ in range(2000))
        cap = 10_000
        monkeypatch.setattr(svc, "STDOUT_CAP", cap)
        monkeypatch.setattr(svc, "_agent_secret_values", lambda api, container: [secret])
        buf_end = cap + svc._Capped.LOOKAHEAD
        pad = buf_end - 1000 - 3 * 2001
        sec = tmp_path / "v"
        sec.write_text(secret)
        body = (f"head -c {pad} /dev/zero | tr '\\\\0' 'p'; "
                f"for i in 1 2 3 4; do cat {sec}; echo; done\n")
        _run(svc, _call(svc, _script(tmp_path, body)))
        (env, _a, _r), = world.envelopes
        assert "[output cut at" in env.response
        for k in (40, 200, 1000):
            assert secret[:k] not in env.response, f"{k} chars of the value came back"


class TestS6aScriptChangedTrail:
    def test_a_changed_script_has_started_refused_and_finished_rows(
            self, svc, world, tmp_path, monkeypatch):
        rows = _finish_reasons(svc, world, monkeypatch)
        path = _script(tmp_path, "true\n")
        call = _call(svc, path)
        with open(path, "a") as f:
            f.write("echo changed\n")
        _run(svc, call)
        assert world.started_audits == [EID]
        assert world.refused_audits == [(EID, "script_changed")]
        assert [(r["status"], r["reason"]) for r in rows] == [("failed", "script_changed")]
        assert rows[0]["record"]["exit_code"] == 87
        claimed = [rec for e, rec in world.script_runs if e == EID and rec.get("terminal")]
        assert claimed, "the terminal was claimed"
        last = claimed[-1]
        assert last["sha256"] == call.sha256 and last["commit"] == "abc1234"
        assert last["refused"] == "script_changed"


class TestS6bRestartAfterClaim:
    def _recover(self, svc, monkeypatch, record):
        from services import cleanup_service, activity_service as act_mod
        from test_1512_script_review_fixes import _StubDb, _recording_finish
        finished = _recording_finish(svc, monkeypatch)
        stub = _StubDb(record)
        monkeypatch.setattr(cleanup_service, "db", stub)
        monkeypatch.setattr(svc, "db", stub)

        async def no_close(*a, **k):
            return False
        monkeypatch.setattr(act_mod.activity_service, "close_execution_activity", no_close)

        class _Cap:
            async def release(self, agent, eid):
                pass
        import json
        row = {"id": EID, "script_run": json.dumps(record)}
        assert asyncio.run(cleanup_service._recover_execution(row, AGENT, _Cap())) is True
        return finished

    def test_a_record_claimed_before_the_backend_died_still_gets_its_finish_row(
            self, svc, monkeypatch):
        """The backend died between the claim and the terminal write: restart
        recovery (no runner can be alive) writes the finish row anyway."""
        finished = self._recover(svc, monkeypatch, {
            "playbook": "nightly", "script": "run.sh", "terminal": "success"})
        assert finished == [(EID, "failed", "backend_restart")]


class TestS6cWhoAskedAndHonestExit:
    def test_the_start_row_names_who_asked_as_the_execution_row_has_it(self, svc, monkeypatch):
        from types import SimpleNamespace
        from database import db
        rows = []

        async def audit(event_type, action, agent_name, details):
            rows.append((action, details))
            return "evt-1"
        monkeypatch.setattr(svc, "_audit", audit)
        monkeypatch.setattr(db, "get_execution", lambda eid: SimpleNamespace(
            id=eid, triggered_by="agent", source_user_id=7, source_user_email="user@example.com",
            source_agent_name="caller-agent", source_mcp_key_id="key-1",
            source_mcp_key_name="ops key"), raising=False)
        call = svc.ScriptCall(name="nightly", script="run.sh", path="/p", argv=("/p",),
                              names=("nightly",), sha256="0" * 64)
        asyncio.run(svc.audit_started(AGENT, call, execution_id=EID, record={}))
        (action, details), = rows
        assert action == "script_run_started"
        assert details["requester"] == {
            "triggered_by": "agent", "user_id": 7, "agent_name": "caller-agent",
            "mcp_key_id": "key-1"}

    def test_an_outer_timeout_records_no_made_up_exit_code(self, svc, world, tmp_path, monkeypatch):
        rows = _finish_reasons(svc, world, monkeypatch)
        monkeypatch.setattr(svc, "_OUTER_SLACK_S", 0)
        monkeypatch.setattr(svc, "KILL_GRACE_S", 0)
        release = threading.Event()

        def stuck(container_name, argv, env, cap, *a, **kw):
            try:
                release.wait(10)
                return svc.RunOutput(0, "", "", False, False, False)
            finally:
                svc._give_permit(container_name)
        monkeypatch.setattr(svc, "_exec_owned", stuck)

        async def sweep(container, script, *params):
            release.set()
            return {"exit_code": 0, "output": "1"}
        monkeypatch.setattr(svc, "_exec", sweep)
        try:
            _run(svc, _call(svc, _script(tmp_path, "true\n")), timeout_seconds=1)
        finally:
            release.set()
        (row,) = rows
        assert row["record"]["exit_code"] is None
        assert row["record"]["timed_out"] is True


class TestRunnerPoolPerAgent:
    def test_two_long_scripts_on_one_agent_leave_another_agents_script_running(
            self, svc, world, tmp_path):
        long_path = _script(tmp_path, "sleep 3\n", "long.sh")
        short_path = _script(tmp_path, "echo ok\n", "short.sh")

        async def go():
            a1 = asyncio.create_task(svc.run("agent-a", _call(svc, long_path), execution_id="exec-a1"))
            a2 = asyncio.create_task(svc.run("agent-a", _call(svc, long_path), execution_id="exec-a2"))
            await asyncio.sleep(1.0)
            await svc.run("agent-a", _call(svc, short_path), execution_id="exec-a3")
            await svc.run("agent-b", _call(svc, short_path), execution_id="exec-b1")
            await asyncio.gather(a1, a2)
        asyncio.run(go())
        by_id = {env.execution_id: env for env, _a, _r in world.envelopes}
        assert by_id["exec-b1"].status == "success", by_id["exec-b1"].error
        assert by_id["exec-a1"].status == "success" and by_id["exec-a2"].status == "success"
        a3 = by_id["exec-a3"]
        assert a3.status == "failed" and str(a3.error).startswith("script_capacity")
        assert "agent" in str(a3.error)

    def test_the_pool_size_is_a_setting_with_a_default_of_8(self, svc, monkeypatch):
        from database import db
        monkeypatch.delenv("SCRIPT_RUNNER_POOL_SIZE", raising=False)
        monkeypatch.setattr(db, "get_setting_value", lambda key, default=None: None, raising=False)
        assert svc._pool_size() == 8
        monkeypatch.setattr(db, "get_setting_value",
                            lambda key, default=None: "12" if key == "script_runner_pool_size" else None,
                            raising=False)
        assert svc._pool_size() == 12


class TestS4BoundedEnvRead:
    def test_the_env_read_is_bounded_in_bytes_and_values(self, svc):
        seen = []

        class _Api:
            def exec_create(self, cid, cmd, **kw):
                seen.append(list(cmd))
                return {"Id": "e"}

            def exec_start(self, exec_id, stream=False, demux=False):
                return "".join(f"K{i}=value-{i:08d}\n" for i in range(5000)).encode()

        container = type("C", (), {"id": "cid", "attrs": {}})()
        values = svc._agent_secret_values(_Api(), container)
        (cmd,) = seen
        assert cmd[:3] == ["head", "-c", str(1024 * 1024)] and cmd[-1] == "/home/developer/.env"
        assert len(values) <= svc.MAX_ENV_VALUES < 5000
