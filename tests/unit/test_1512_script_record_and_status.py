"""A script run records no model, and its own output never picks the HTTP
status (trinity#5252 review, smaller items 2 and 3; #1512 "cost and model
empty").

Status: the readers of a failed run match "at capacity" / "timed out" in the
error text. A script's stderr and stdout ride in that text, so a script that
printed either phrase was answered 429 "Agent is at capacity. Try again
later" (hiding the error and inviting a second run of something that may have
acted) or 504. They now read the platform's own first line of a script run.
"""
from __future__ import annotations

import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_1512_script_runner import AGENT, EID, _call, _script, svc, world  # noqa: E402,F401
from test_1549_review_doors import _execute_task_seams, _request, _user  # noqa: E402

pytestmark = pytest.mark.unit

ROW_AGENT = "agent-1512-no-model"


@pytest.fixture
def real_db():
    from database import db
    return db


def _row(real_db, model="claude-sonnet-5-5"):
    from db.write_params import TaskExecutionFields
    return real_db.create_task_execution(
        agent_name=ROW_AGENT, message="/nightly", triggered_by="manual",
        fields=TaskExecutionFields(model_used=model)).id


class TestNoModelOnAScriptRow:
    """Every door stamps the model before the script step (the scheduler and
    the loops at creation, `execute_task` on resolve); the write that marks
    the row as a script run clears it."""

    def test_the_start_record_clears_the_model(self, real_db):
        eid = _row(real_db)
        assert real_db.get_execution(eid).model_used == "claude-sonnet-5-5"
        assert real_db.set_execution_script_run(eid, {"playbook": "p"}, unclaimed_only=True)
        assert real_db.get_execution(eid).model_used is None

    def test_a_refusal_that_only_claims_clears_it_too(self, real_db):
        eid = _row(real_db)
        assert real_db.set_execution_script_run(
            eid, {"playbook": "p", "refused": "script_not_found", "terminal": "failed"},
            claim_terminal=True)
        assert real_db.get_execution(eid).model_used is None

    def test_a_lost_claim_changes_nothing(self, real_db):
        from models import TaskExecutionStatus
        eid = _row(real_db)
        real_db.update_execution_status(execution_id=eid, status=TaskExecutionStatus.SUCCESS)
        assert not real_db.set_execution_script_run(
            eid, {"playbook": "p", "terminal": "cancelled"}, claim_terminal=True)
        assert real_db.get_execution(eid).model_used == "claude-sonnet-5-5"

    def test_a_later_stamp_does_not_put_a_model_back(self, real_db):
        eid = _row(real_db)
        real_db.set_execution_script_run(eid, {"playbook": "p"})
        assert real_db.stamp_model_used_if_null(eid, "claude-sonnet-5-5") is False
        assert real_db.get_execution(eid).model_used is None


def _sync_task(svc, world, tmp_path, monkeypatch, body):
    """The real sync `/task` door → `execute_task` → runner → `apply_result`."""
    import importlib
    from services import task_execution_service as tes

    ce = importlib.import_module("services.chat_execution_service")
    real = tes.TaskExecutionService()
    monkeypatch.setattr(tes, "get_task_execution_service", lambda: real)
    monkeypatch.setattr(ce, "get_task_execution_service", lambda: real)
    path = _script(tmp_path, body)

    async def resolve(agent, message):
        return _call(svc, path)
    monkeypatch.setattr(svc, "resolve", resolve)
    monkeypatch.setattr(svc, "check_controls", AsyncMock())
    with _execute_task_seams(ce):
        with pytest.raises(ce.ChatDispatchError) as exc:
            asyncio.run(ce._dispatch_sync_immediate(
                request=_request("/nightly"), name=AGENT, current_user=_user(),
                execution_id=EID, subscription_id=None, triggered_by="mcp",
                collaboration_activity_id=None, image_data=None,
                idem=SimpleNamespace(enabled=False, replay=False), x_source_agent=None))
    return exc.value


class TestTheScriptsOutputDoesNotPickTheStatus:
    @pytest.mark.parametrize("stream", ["1", "2"])
    @pytest.mark.parametrize("said", ["upstream is at capacity", "curl: connection timed out"])
    def test_a_failed_script_answers_503_with_its_error(
            self, svc, world, tmp_path, monkeypatch, said, stream):
        err = _sync_task(svc, world, tmp_path, monkeypatch, f'echo "{said}" >&{stream}\nexit 3\n')
        assert err.status_code == 503
        assert "script exited 3" in err.detail and said in err.detail

    def test_the_platforms_own_timeout_still_answers_504(self):
        assert self._map("script timed out after 120s\n\nstderr:\nat capacity") == 504

    def test_the_platforms_own_capacity_refusal_still_answers_429(self):
        from services.execution_envelope import TaskExecutionErrorCode
        assert self._map("script_capacity: CapacityFull", TaskExecutionErrorCode.CAPACITY) == 429

    def test_a_model_run_is_read_as_before(self):
        assert self._map("first line\nAgent at capacity", script=False) == 429
        assert self._map("first line\nit timed out", script=False) == 504

    @staticmethod
    def _map(error, code=None, script=True):
        from services import chat_execution_service as ce
        from services.execution_envelope import TaskExecutionResult
        with pytest.raises(ce.ChatDispatchError) as exc:
            ce._map_task_failure("a", TaskExecutionResult(
                execution_id=EID, status="failed", response="", error=error, error_code=code,
                script_run=script), idem=SimpleNamespace(enabled=False, replay=False))
        return exc.value.status_code

    @pytest.mark.parametrize("said", ["at capacity", "timed out"])
    def test_the_public_chat_reads_the_platforms_line(self, said):
        from services import public_chat_service as pcs
        from services.execution_envelope import TaskExecutionResult
        with pytest.raises(pcs.PublicChatError) as exc:
            pcs.raise_for_failed_public_result("a", TaskExecutionResult(
                execution_id=EID, status="failed", response="", script_run=True,
                error=f"script exited 1\n\nstderr:\n{said}"))
        assert exc.value.status_code == 502


class TestAResultReadBackFromTheRowSaysItWasAScript:
    """The waits that rebuild the result from the row (a queued sync `/task`,
    `dispatch_and_await_terminal`) keep the mark."""

    def test_result_from_execution_row(self, real_db):
        from db.write_params import ExecutionResult
        from models import TaskExecutionStatus
        from services.task_execution_service import result_from_execution_row
        script, model = _row(real_db), _row(real_db)
        real_db.set_execution_script_run(script, {"playbook": "p"})
        for eid in (script, model):
            real_db.update_execution_status(
                execution_id=eid, status=TaskExecutionStatus.FAILED,
                result=ExecutionResult(error="x"))
        assert result_from_execution_row(script).script_run is True
        assert result_from_execution_row(model).script_run is False

    def test_a_run_settled_by_another_writer(self, real_db, svc):
        from db.write_params import ExecutionResult
        from models import TaskExecutionStatus
        eid = _row(real_db)
        real_db.set_execution_script_run(eid, {"playbook": "p"})
        real_db.update_execution_status(
            execution_id=eid, status=TaskExecutionStatus.FAILED,
                result=ExecutionResult(error="x"))
        assert svc._standing_result(eid, None).script_run is True

    @pytest.mark.parametrize("script_run,status", [('{"playbook": "p"}', 503), (None, 429)])
    def test_a_queued_sync_task_rebuilt_from_its_row(self, monkeypatch, script_run, status):
        from unittest.mock import MagicMock
        from services import chat_execution_service as ce
        row = SimpleNamespace(
            status="failed", response=None, cost=None, context_used=None, context_max=None,
            claude_session_id=None, script_run=script_run,
            error="script exited 1\n\nstderr:\nupstream is at capacity")
        monkeypatch.setattr(ce, "db", MagicMock(get_execution=lambda eid: row))
        monkeypatch.setattr(ce, "wait_for_sync_terminal", AsyncMock(return_value={"result": None}))
        with pytest.raises(ce.ChatDispatchError) as exc:
            asyncio.run(ce._dispatch_sync_backlog(
                name="a", execution_id=EID, sync_effective_timeout=5,
                idem=SimpleNamespace(enabled=False, replay=False)))
        assert exc.value.status_code == status
