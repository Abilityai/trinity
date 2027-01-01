"""Script playbook audit trail (#1512, checkpoint H8).

Three actions beside the execution record, through the existing
`platform_audit_service.log`:

* `script_run_started` (EXECUTION) — written BEFORE the exec, and strict: the
  service returns None when it could not write, and then nothing is exec'd
  and the row ends `script_audit_unavailable`.
* `script_run_finished` (EXECUTION) — after the terminal.
* `script_run_refused` (AUTHORIZATION) — for every named refusal the module
  can raise (resolver, controls, runner, audit), through the one refusal
  writer `fail_refused`.

The runner harness (a fake Docker API that runs the argv locally, recorders
for capacity, `apply_result` and the db writes) is imported from
`test_1512_script_runner.py`; here the REAL audit functions run and only the
audit store (`platform_audit_service.log`) is replaced.
"""
from __future__ import annotations

import ast
import asyncio
import inspect
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_1512_script_runner import (  # noqa: E402,F401 — fixtures + harness
    AGENT, EID, _call, _envelope, _script, svc, world,
)

pytestmark = pytest.mark.unit


class _Store:
    """`platform_audit_service.log` as a recorder; `fail` names actions whose
    write fails (the service then returns None), `raise_on` ones that raise."""

    def __init__(self, world):
        self.world = world
        self.rows = []
        self.fail = set()
        self.raise_on = set()

    async def log(self, event_type, event_action, source, **kw):
        self.world.log.append(event_action)
        if event_action in self.raise_on:
            raise RuntimeError("audit store down")
        if event_action in self.fail:
            return None
        self.rows.append({"event_type": getattr(event_type, "value", event_type),
                          "action": event_action, "source": source, **kw})
        return f"evt-{len(self.rows)}"

    def actions(self):
        return [r["action"] for r in self.rows]


@pytest.fixture
def store(svc, world, monkeypatch):
    """Undo the runner harness's audit stubs: the real audit functions run."""
    from services import platform_audit_service as pas
    for name in ("audit_started", "audit_finished", "audit_refused"):
        monkeypatch.setattr(svc, name, _ORIGINALS[name])
    s = _Store(world)
    monkeypatch.setattr(pas.platform_audit_service, "log", s.log)
    return s


def _originals():
    from services import script_playbook_service as m
    return {n: getattr(m, n) for n in ("audit_started", "audit_finished", "audit_refused")}


_ORIGINALS = _originals()


def _run(svc, call, **kw):
    kw.setdefault("execution_id", EID)
    kw.setdefault("activity_id", "act-1")
    return asyncio.run(svc.run(AGENT, call, **kw))


class TestStartAndFinish:
    def test_a_run_writes_start_before_the_exec_and_finish_after_the_terminal(
            self, svc, world, store, tmp_path):
        call = _call(svc, _script(tmp_path, "echo ok\n"), ("--secret-arg",))
        _run(svc, call)
        i = world.log.index
        assert i("script_run_started") < i("exec") < i("apply_result") < i("script_run_finished")
        assert store.actions() == ["script_run_started", "script_run_finished"]
        start, finish = store.rows
        assert start["event_type"] == "execution" and finish["event_type"] == "execution"
        assert start["details"] == {"execution_id": EID, "playbook": "nightly", "script": "run.sh",
                                    "sha256": call.sha256, "commit": "abc1234", "dirty": False,
                                    "argc": 1, "requester": None}
        assert finish["details"] == {"execution_id": EID, "playbook": "nightly", "status": "success",
                                     "exit_code": 0, "timed_out": False, "truncated": False,
                                     "result_format": "text"}
        for row in store.rows:
            assert row["target_id"] == AGENT and row["actor_agent_name"] == AGENT
            assert "--secret-arg" not in repr(row), "the caller's argument text is never audited"

    def test_a_failed_run_is_finished_with_its_status(self, svc, world, store, tmp_path):
        _run(svc, _call(svc, _script(tmp_path, "exit 4\n")))
        assert store.rows[-1]["details"]["status"] == "failed"
        assert store.rows[-1]["details"]["exit_code"] == 4

    @pytest.mark.parametrize("how", ["fail", "raise_on"])
    def test_no_start_row_means_no_exec(self, svc, world, store, tmp_path, how):
        getattr(store, how).add("script_run_started")
        marker = tmp_path / "ran"
        _run(svc, _call(svc, _script(tmp_path, f"touch '{marker}'\n")))
        assert world.exec_calls == [], "a run must not start without its start row"
        assert not marker.exists()
        env = _envelope(world)
        assert env.status == "failed" and env.error.startswith("script_audit_unavailable")
        assert store.actions() == ["script_run_refused"]
        assert store.rows[0]["details"]["reason"] == "script_audit_unavailable"
        assert world.released == [(AGENT, EID)]

    def test_an_unwritten_finish_row_does_not_undo_the_run(self, svc, world, store, tmp_path):
        store.fail.add("script_run_finished")
        result = _run(svc, _call(svc, _script(tmp_path, "true\n")))
        assert result == {"status": "success"}
        assert store.actions() == ["script_run_started"]


class TestRefusals:
    def test_the_catalog_is_every_reason_the_module_names(self, svc):
        """Pin on top of the behavioural test below: a reason added to the
        module without a catalog entry would never be shown to get its row."""
        named = set()
        for node in ast.walk(ast.parse(inspect.getsource(svc))):
            if (isinstance(node, ast.Call) and getattr(node.func, "id", None) == "ScriptPlaybookRefusal"
                    and node.args and isinstance(node.args[0], ast.Constant)):
                named.add(node.args[0].value)
        assert named == set(svc.REFUSAL_REASONS)

    @pytest.mark.parametrize("reason", sorted(__import__(
        "services.script_playbook_service", fromlist=["x"]).REFUSAL_REASONS))
    def test_every_named_refusal_writes_its_row_and_its_terminal(self, svc, world, store, reason):
        refusal = svc.ScriptPlaybookRefusal(reason, "detail")
        asyncio.run(svc.fail_refused(AGENT, "nightly", refusal, execution_id=EID,
                                     activity_id="act-1"))
        (row,) = store.rows
        assert row["action"] == "script_run_refused"
        assert row["event_type"] == "authorization"
        assert row["details"] == {"execution_id": EID, "playbook": "nightly", "reason": reason,
                                  "detail": "detail"}
        env = _envelope(world)
        assert env.status == "failed" and env.error == f"{reason}: detail"
        assert world.script_runs[-1] == (EID, {"playbook": "nightly", "refused": reason,
                                                "terminal": "failed"})
        assert world.exec_calls == []

    @pytest.mark.parametrize("reason", [
        "script_gate_refused", "skill_not_granted", "script_gate_unreadable", "script_no_shell",
        "script_refused_read_only", "script_refused_tool_profile"])
    def test_a_control_refusal_through_execute_runs_nothing_and_is_audited(
            self, svc, world, store, tmp_path, monkeypatch, reason):
        async def refuse(*a, **k):
            raise svc.ScriptPlaybookRefusal(reason, "x")
        monkeypatch.setattr(svc, "check_controls", refuse)
        asyncio.run(svc.execute(AGENT, _call(svc, _script(tmp_path, "true\n")),
                                execution_id=EID, activity_id="act-1"))
        assert world.acquired == [] and world.exec_calls == []
        assert store.actions() == ["script_run_refused"]
        assert store.rows[0]["details"]["reason"] == reason
        assert _envelope(world).error.startswith(reason)

    def test_execute_runs_when_every_control_allows(self, svc, world, store, tmp_path, monkeypatch):
        async def allow(*a, **k):
            return None
        monkeypatch.setattr(svc, "check_controls", allow)
        asyncio.run(svc.execute(AGENT, _call(svc, _script(tmp_path, "true\n")),
                                execution_id=EID, activity_id="act-1"))
        assert store.actions() == ["script_run_started", "script_run_finished"]

    def test_a_capacity_refusal_is_audited(self, svc, world, store, tmp_path):
        from services.capacity_manager import CapacityFull
        world.acquire_raises = CapacityFull(AGENT, 1, "rejected")
        _run(svc, _call(svc, _script(tmp_path, "true\n")))
        assert store.actions() == ["script_run_refused"]
        assert store.rows[0]["details"]["reason"] == "script_capacity"

    def test_an_unwritten_refusal_row_still_ends_the_row(self, svc, world, store):
        store.fail.add("script_run_refused")
        asyncio.run(svc.fail_refused(AGENT, "nightly", svc.ScriptPlaybookRefusal("script_no_shell"),
                                     execution_id=EID, activity_id="act-1"))
        assert _envelope(world).status == "failed"
