"""A failed run keeps its transcript and usage (#2887).

Two failure classes wrote a bare FAILED row (status and error, nothing else):

1. **Turn limit.** The agent had the transcript, the cost, ``num_turns`` and the
   session id in hand and answered 422 with a plain string, dropping all of it.
2. **Timeout declared by the backend.** The backend's HTTP read gives up 10 s
   after the agent's own deadline, while the agent can need far longer to kill
   the process and drain its readers. The backend wrote its terminal first and
   the agent's 504, transcript included, went to a closed socket.

What changed:

- the 422 body is structured, built by the one builder the 502 and 504 bodies
  use (``headless_executor._failure_detail``);
- the result-callback envelope and the pull worker's failed body carry the
  transcript and session id of a structured failure, and the pull sink persists
  them;
- after its own timeout terminal the backend reads the terminal the agent
  retained (#2944) and fills the row's EMPTY evidence columns
  (``services/timeout_salvage.py``); that terminal's error names the backend.

Modules under test:
    docker/base-image/agent_server/services/headless_executor.py
    docker/base-image/agent_server/services/result_callback.py
    docker/base-image/agent_server/services/pull_worker.py
    src/backend/services/timeout_salvage.py
    src/backend/services/task_execution_service.py
    src/backend/db/schedules/executions.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

# conftest.py preloads the real agent_server namespace package.
from agent_server.models import ExecutionMetadata  # noqa: E402
from agent_server.services import headless_executor as he  # noqa: E402
from agent_server.services.headless_executor import (  # noqa: E402
    HeadlessRunContext,
    _finalize_headless_result,
)
from agent_server.services.pull_worker import _failed_result_body_from_http  # noqa: E402
from agent_server.services.result_callback import _envelope_from_http_exception  # noqa: E402
from agent_server.services.stream_parser import process_stream_line  # noqa: E402

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from db_harness import db_backend, run as _hrun, scalar as _hscalar  # noqa: E402,F401

pytestmark = pytest.mark.unit

_UUID = "22222222-2222-2222-2222-222222222222"
# A value-shape credential (Anthropic key) that ``sanitize_execution_log`` redacts.
_SECRET = "sk-ant-0123456789abcdef0123456789abcdef"

_TRANSCRIPT = [
    {"type": "system", "subtype": "init", "session_id": _UUID},
    {"type": "assistant", "message": {"content": [
        {"type": "tool_use", "id": "tu-1", "name": "Bash", "input": {"command": "make build"}},
    ]}},
    {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "tu-1", "content": f"token={_SECRET}"},
    ]}},
]


# --------------------------------------------------------------------------
# The agent: a turn that hit its turn limit
# --------------------------------------------------------------------------
def _turn_limit_ctx(*, cap: int = 3, session_uuid: str = "", source: str = "guardrail"):
    """A run context as the real stream parser leaves it after `error_max_turns`."""
    metadata = ExecutionMetadata()
    process_stream_line(json.dumps({
        "type": "result", "subtype": "error_max_turns", "is_error": True,
        "num_turns": cap, "terminal_reason": "max_turns",
        "errors": [f"Reached maximum number of turns ({cap})"],
        "total_cost_usd": 0.37, "duration_ms": 9000, "result": "",
        "session_id": _UUID,
    }), [], metadata, {}, [])
    ctx = HeadlessRunContext(
        cmd=["claude", "--print"], task_session_id="task-2887",
        task_start_iso="2026-11-30T11:00:00Z", effective_timeout=900,
        images=None, prompt="hi", max_turns_source=source,
        claude_session_uuid=session_uuid,
    )
    ctx.return_code = 1
    ctx.metadata = metadata
    ctx.verbose_output_lines = []
    ctx.raw_messages = list(_TRANSCRIPT)
    return ctx


def _raised_422(ctx) -> dict:
    with pytest.raises(HTTPException) as exc:
        _finalize_headless_result(ctx)
    assert exc.value.status_code == 422
    return exc.value.detail


class TestTurnLimitBody:
    def test_the_422_carries_the_transcript_and_the_usage(self):
        detail = _raised_422(_turn_limit_ctx(cap=3))

        assert isinstance(detail, dict), "the 422 body is a plain string again"
        assert detail["execution_log"] == _TRANSCRIPT
        meta = detail["metadata"]
        assert meta["cost_usd"] == pytest.approx(0.37)
        assert meta["num_turns"] == 3
        assert meta["session_id"] == _UUID

    def test_the_message_is_the_text_the_string_body_carried(self):
        detail = _raised_422(_turn_limit_ctx(cap=3))

        assert detail["message"] == (
            "Task exceeded turn limit: Reached maximum number of turns (3). "
            "The task used every turn it is allowed and stopped before it finished. To let "
            "it finish, raise \"Max turns (task)\" in the agent's Settings › Guardrails, or "
            "split the work into smaller tasks."  # trinity-enterprise#1512
        )

    def test_the_per_task_wording_keeps_its_prefix(self):
        message = _raised_422(_turn_limit_ctx(source="per_task"))["message"]

        assert message.startswith("Task exceeded turn limit: ")
        assert "The caller's per-task max_turns" in message

    def test_the_body_names_no_error_code(self):
        # The callback and pull readers let a body's own `error_code` override
        # the class they derive from the 422 status.
        assert "error_code" not in _raised_422(_turn_limit_ctx())

    def test_an_untrusted_fallback_session_id_is_dropped(self):
        ctx = _turn_limit_ctx(session_uuid="not-a-uuid\ninjected")
        ctx.metadata.session_id = None

        assert _raised_422(ctx)["metadata"]["session_id"] is None

    def test_the_three_failure_bodies_come_from_one_builder(self):
        ctx = _turn_limit_ctx()
        turn_limit = he._max_turns_422_detail(ctx, "m")
        execution_error = he._execution_error_502_detail(ctx, "m")
        timeout = he._timeout_504_detail(ctx, "m", "max_duration")

        assert turn_limit == execution_error == he._failure_detail(ctx, "m")
        assert {k: timeout[k] for k in turn_limit} == turn_limit
        assert timeout["termination_reason"] == "max_duration"


# --------------------------------------------------------------------------
# The agent: the other two ways a failure leaves it
# --------------------------------------------------------------------------
class TestCallbackEnvelope:
    def test_a_structured_failure_keeps_its_transcript_and_session(self):
        detail = _raised_422(_turn_limit_ctx())

        envelope = _envelope_from_http_exception(HTTPException(422, detail=detail))

        assert envelope["status"] == "failed"
        assert envelope["terminal_reason"] == "max_turns" and envelope["error_code"] is None
        assert envelope["error"] == detail["message"]
        assert envelope["execution_log"] == _TRANSCRIPT
        assert envelope["session_id"] == _UUID

    def test_a_timeout_body_keeps_them_too(self):
        detail = he._timeout_504_detail(_turn_limit_ctx(), "Task execution timed out after 900 seconds",
                                        "max_duration")

        envelope = _envelope_from_http_exception(HTTPException(504, detail=detail))

        assert envelope["execution_log"] == _TRANSCRIPT
        assert envelope["session_id"] == _UUID

    def test_a_string_body_is_the_envelope_it_always_was(self):
        envelope = _envelope_from_http_exception(HTTPException(503, detail="Not logged in"))

        assert set(envelope) == {"status", "error", "error_code", "terminal_reason", "metadata"}


class TestPullWorkerBody:
    def test_a_structured_failure_keeps_its_transcript_and_session(self):
        detail = _raised_422(_turn_limit_ctx())

        body = _failed_result_body_from_http("tok", HTTPException(422, detail=detail))

        assert body["status"] == "failed" and body["error_code"] == "max_turns"
        assert body["content"] == detail["message"]
        assert body["execution_log"] == _TRANSCRIPT
        assert body["session_id"] == _UUID

    def test_a_string_body_carries_neither(self):
        body = _failed_result_body_from_http("tok", HTTPException(503, detail="Not logged in"))

        assert body["execution_log"] is None and body["session_id"] is None


# --------------------------------------------------------------------------
# The backend: a real row
# --------------------------------------------------------------------------
@pytest.fixture
def tmp_db(db_backend, monkeypatch):
    for mod in ("db.connection", "db.schedules", "database"):
        monkeypatch.delitem(sys.modules, mod, raising=False)
    return db_backend


def _seed(execution_id: str, status: str = "running", **cols):
    started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    names = ["id", "schedule_id", "agent_name", "status", "started_at", "message", "triggered_by"]
    values = {"id": execution_id, "schedule_id": "__manual__", "agent_name": "a",
              "status": status, "started_at": started, "message": "m", "triggered_by": "manual"}
    for key, value in cols.items():
        names.append(key)
        values[key] = value
    _hrun(
        f"INSERT INTO schedule_executions ({', '.join(names)}) "
        f"VALUES ({', '.join(':' + n for n in names)})",
        **values,
    )


def _col(execution_id: str, column: str):
    return _hscalar(f"SELECT {column} FROM schedule_executions WHERE id='{execution_id}'")


def _ops():
    from db.schedules import ScheduleOperations

    return ScheduleOperations(user_ops=MagicMock(), agent_ops=MagicMock())


def _agent_response(status: int, detail):
    return SimpleNamespace(status_code=status, json=lambda: {"detail": detail},
                           text=json.dumps({"detail": detail}))


def test_a_turn_limit_row_keeps_the_transcript_session_and_cost(tmp_db):
    """The real 422 body, through the backend's own reader and applier, onto a
    real row."""
    from models import TaskExecutionStatus
    from services.execution_classification import _extract_agent_error
    from services.execution_envelope import TaskExecutionErrorCode, TerminalEnvelope
    from unit.test_1853_error_telemetry_salvage import _apply_with_real_db

    _seed("e-2887-turns")
    detail = _raised_422(_turn_limit_ctx())

    error, metadata, log = _extract_agent_error(_agent_response(422, detail), "HTTP error")
    assert error == detail["message"]
    result = _apply_with_real_db(TerminalEnvelope(
        execution_id="e-2887-turns", status=TaskExecutionStatus.FAILED, error=error,
        error_code=TaskExecutionErrorCode.MAX_TURNS, metadata=metadata,
        execution_log=log, session_id=metadata.get("session_id"),
    ))

    assert result.status == TaskExecutionStatus.FAILED
    assert _col("e-2887-turns", "status") == "failed"
    assert _col("e-2887-turns", "error") == detail["message"]
    assert _col("e-2887-turns", "claude_session_id") == _UUID
    assert _col("e-2887-turns", "cost") == pytest.approx(0.37)
    stored = _col("e-2887-turns", "execution_log")
    assert "make build" in stored
    assert _SECRET not in stored, "the transcript was stored without the secret scrub"
    assert json.loads(_col("e-2887-turns", "tool_calls"))[0]["tool"] == "Bash"


class TestBackfill:
    def test_it_fills_the_empty_columns_of_a_failed_row(self, tmp_db):
        _seed("e-fill", status="failed", error="Task execution timed out after 600 seconds")

        wrote = _ops().backfill_failed_execution_evidence(
            "e-fill", execution_log="[1]", tool_calls="[2]", claude_session_id=_UUID,
            cost=0.5, context_used=1200, context_max=200000)

        assert wrote is True
        assert _col("e-fill", "execution_log") == "[1]"
        assert _col("e-fill", "tool_calls") == "[2]"
        assert _col("e-fill", "claude_session_id") == _UUID
        assert _col("e-fill", "cost") == pytest.approx(0.5)
        assert _col("e-fill", "context_used") == 1200
        # Not a terminal write.
        assert _col("e-fill", "status") == "failed"
        assert _col("e-fill", "error") == "Task execution timed out after 600 seconds"

    def test_a_value_the_terminal_recorded_is_not_replaced(self, tmp_db):
        _seed("e-keep", status="failed", cost=0.11, claude_session_id="kept")

        _ops().backfill_failed_execution_evidence(
            "e-keep", execution_log="[1]", claude_session_id=_UUID, cost=9.99)

        assert _col("e-keep", "cost") == pytest.approx(0.11)
        assert _col("e-keep", "claude_session_id") == "kept"
        assert _col("e-keep", "execution_log") == "[1]"

    @pytest.mark.parametrize("status", ["running", "success", "cancelled", "queued"])
    def test_a_row_that_is_not_failed_is_left_alone(self, tmp_db, status):
        _seed("e-other", status=status)

        wrote = _ops().backfill_failed_execution_evidence("e-other", execution_log="[1]", cost=1.0)

        assert wrote is False
        assert _col("e-other", "execution_log") is None
        assert _col("e-other", "cost") is None

    def test_a_row_that_already_has_a_transcript_is_left_alone(self, tmp_db):
        _seed("e-has", status="failed", execution_log="[0]")

        wrote = _ops().backfill_failed_execution_evidence(
            "e-has", execution_log="[1]", claude_session_id=_UUID)

        assert wrote is False
        assert _col("e-has", "execution_log") == "[0]"
        assert _col("e-has", "claude_session_id") is None

    def test_nothing_to_write_writes_nothing(self, tmp_db):
        _seed("e-none", status="failed")

        assert _ops().backfill_failed_execution_evidence("e-none") is False


# --------------------------------------------------------------------------
# The backend: the agent answers after the backend has given up
# --------------------------------------------------------------------------
def _retained(status: str = "cancelled") -> dict:
    """What the agent retains once it has torn the timed-out turn down."""
    return {
        "status": status,
        "error": "Task execution timed out after 600 seconds",
        "execution_log": list(_TRANSCRIPT),
        "session_id": _UUID,
        "metadata": {"cost_usd": 0.42, "input_tokens": 1500, "context_window": 200000,
                     "session_id": _UUID, "num_turns": 7},
        "retained_at": "2026-11-30T11:10:00+00:00",
    }


def _run_salvage(monkeypatch, answers, *, window: float = 150.0, attempt_started_at=None):
    """Run the real salvage against a real row, with the agent's answers to
    `GET /api/executions/{id}/result` given in order. Returns (outcome, asked)."""
    from services import cleanup_service, timeout_salvage

    asked = []
    answers = list(answers)

    async def fake_fetch(get, agent_name, execution_id):
        asked.append((agent_name, execution_id))
        return answers.pop(0) if answers else ("none", None)

    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(cleanup_service, "_fetch_retained_result", fake_fetch)
    monkeypatch.setattr(timeout_salvage, "SALVAGE_WINDOW_S", window)
    monkeypatch.setattr(timeout_salvage.asyncio, "sleep", no_sleep)
    real_db = _ops()
    with (
        patch("services.agent_client.get_agent_client", return_value=MagicMock()),
        patch("database.db", real_db),
    ):
        outcome = asyncio.run(timeout_salvage.salvage(
            "a", "e-late", attempt_started_at=attempt_started_at))
    return outcome, asked


class TestSalvageAfterBackendTimeout:
    def test_a_reply_later_than_the_http_slack_still_lands_on_the_row(self, tmp_db, monkeypatch):
        # The backend has already written its terminal: bare, as before.
        _seed("e-late", status="failed",
              error="Task execution timed out after 600 seconds"
                    " (the agent had not answered; ended by the platform)")

        # The agent is still tearing the turn down for two polls, then has it.
        outcome, asked = _run_salvage(
            monkeypatch, [("none", None), ("error", None), ("found", _retained())])

        assert outcome == "filled"
        assert asked == [("a", "e-late")] * 3
        stored = _col("e-late", "execution_log")
        assert "make build" in stored
        assert _SECRET not in stored, "the recovered transcript skipped the secret scrub"
        assert json.loads(_col("e-late", "tool_calls"))[0]["tool"] == "Bash"
        assert _col("e-late", "claude_session_id") == _UUID
        assert _col("e-late", "cost") == pytest.approx(0.42)
        assert _col("e-late", "context_used") == 1500
        assert _col("e-late", "context_max") == 200000

    def test_the_terminal_stays_the_backends(self, tmp_db, monkeypatch):
        error = ("Task execution timed out after 600 seconds"
                 " (the agent had not answered; ended by the platform)")
        _seed("e-late", status="failed", error=error)

        # The agent's record says the turn succeeded in the end.
        _run_salvage(monkeypatch, [("found", dict(_retained("success"), response="done"))])

        assert _col("e-late", "status") == "failed"
        assert _col("e-late", "error") == error
        assert _col("e-late", "response") is None

    def test_an_agent_image_without_the_route_is_asked_once(self, tmp_db, monkeypatch):
        _seed("e-late", status="failed")

        outcome, asked = _run_salvage(monkeypatch, [("old_image", None), ("found", _retained())])

        assert outcome == "old_image"
        assert len(asked) == 1
        assert _col("e-late", "execution_log") is None

    def test_it_gives_up_when_the_window_ends(self, tmp_db, monkeypatch):
        _seed("e-late", status="failed")

        outcome, asked = _run_salvage(monkeypatch, [], window=0.0)

        assert outcome == "gave_up"
        assert len(asked) == 1
        assert _col("e-late", "execution_log") is None

    def test_a_row_another_writer_finished_is_not_touched(self, tmp_db, monkeypatch):
        # The backend's FAILED lost the row to a late SUCCESS before the read.
        _seed("e-late", status="success", execution_log="[0]")

        outcome, _ = _run_salvage(monkeypatch, [("found", _retained())])

        assert outcome == "nothing"
        assert _col("e-late", "execution_log") == "[0]"

    # A retry reuses the execution id, and the agent still holds the record of
    # the attempt before it (the #678 reader-race retry, a SUB-003 switch).
    _RETRY_STARTED = datetime(2026, 11, 30, 11, 5, 0)          # naive UTC, as the state's is
    _OTHER_SESSION = "44444444-4444-4444-4444-444444444444"

    def _first_attempts_record(self) -> dict:
        """Attempt 1's failure, retained before the retry started: no
        transcript, its own session id and cost."""
        return {
            "status": "failed", "error": "Execution error: empty result",
            "session_id": self._OTHER_SESSION,
            "metadata": {"cost_usd": 9.99, "session_id": self._OTHER_SESSION},
            "retained_at": "2026-11-30T11:04:00+00:00",
        }

    def test_an_earlier_attempts_record_is_not_used(self, tmp_db, monkeypatch):
        _seed("e-late", status="failed")

        outcome, asked = _run_salvage(
            monkeypatch,
            [("found", self._first_attempts_record()),
             ("found", self._first_attempts_record()),
             ("found", _retained())],                 # retained 11:10, after the retry started
            attempt_started_at=self._RETRY_STARTED)

        assert outcome == "filled"
        assert len(asked) == 3, "the poll stopped at the earlier attempt's record"
        assert _col("e-late", "claude_session_id") == _UUID
        assert _col("e-late", "cost") == pytest.approx(0.42)
        assert "make build" in _col("e-late", "execution_log")

    def test_only_an_earlier_attempts_record_leaves_the_row_bare(self, tmp_db, monkeypatch):
        _seed("e-late", status="failed")

        outcome, _ = _run_salvage(
            monkeypatch, [("found", self._first_attempts_record())], window=0.0,
            attempt_started_at=self._RETRY_STARTED)

        assert outcome == "gave_up"
        assert _col("e-late", "claude_session_id") is None
        assert _col("e-late", "cost") is None

    def test_a_record_with_no_time_is_not_shown_to_be_this_attempts(self, tmp_db, monkeypatch):
        _seed("e-late", status="failed")
        undated = dict(_retained())
        undated.pop("retained_at")

        outcome, _ = _run_salvage(monkeypatch, [("found", undated)], window=0.0,
                                  attempt_started_at=self._RETRY_STARTED)

        assert outcome == "gave_up"
        assert _col("e-late", "execution_log") is None

    def test_a_record_retained_at_the_attempts_start_is_this_attempts(self, tmp_db, monkeypatch):
        _seed("e-late", status="failed")
        at_start = dict(_retained(), retained_at="2026-11-30T11:05:00+00:00")

        outcome, _ = _run_salvage(monkeypatch, [("found", at_start)],
                                  attempt_started_at=self._RETRY_STARTED)

        assert outcome == "filled"

    def test_a_failing_read_never_raises(self, tmp_db, monkeypatch):
        from services import cleanup_service, timeout_salvage

        async def boom(get, agent_name, execution_id):
            raise RuntimeError("agent client exploded")

        monkeypatch.setattr(cleanup_service, "_fetch_retained_result", boom)
        with patch("services.agent_client.get_agent_client", return_value=MagicMock()):
            assert asyncio.run(timeout_salvage.salvage("a", "e-late")) == "error"

    def test_schedule_without_a_loop_or_an_id_does_nothing(self):
        from services import timeout_salvage

        assert timeout_salvage.schedule("a", None) is None
        assert timeout_salvage.schedule("a", "e-1") is None  # no running loop here


# --------------------------------------------------------------------------
# The backend: its own timeout terminal
# --------------------------------------------------------------------------
def _handle_timeout(*, timeout_seconds: int, elapsed_s: int, won):
    """Run the real `_handle_timeout`. Returns (result, the error written, the
    salvages scheduled)."""
    from datetime import timedelta

    from services import timeout_salvage
    from services.task_execution_service import TaskExecutionService

    state = SimpleNamespace(
        start_time=datetime.utcnow() - timedelta(seconds=elapsed_s),
        applied_timeout_seconds=None,
    )
    _handle_timeout.attempt_started_at = state.start_time
    write = AsyncMock(return_value=won)
    scheduled = []
    with (
        patch("services.task_execution_service.terminate_execution_on_agent", new=AsyncMock()),
        patch("services.task_execution_service._write_terminal_and_gate", new=write),
        patch.object(timeout_salvage, "schedule",
                     side_effect=lambda agent, eid, **kw: scheduled.append((agent, eid, kw))),
    ):
        result = asyncio.run(TaskExecutionService()._handle_timeout(
            agent_name="a", execution_id="e-t", activity_id="act",
            timeout_seconds=timeout_seconds, state=state,
            exc=RuntimeError("read timed out"),
        ))
    return result, write.await_args.kwargs["error"], scheduled


class TestBackendTimeoutTerminal:
    def test_it_names_the_backend_and_keeps_the_sentence(self):
        from services.task_execution_service import BACKEND_TIMEOUT_NOTE

        result, written, _ = _handle_timeout(timeout_seconds=600, elapsed_s=610, won=True)

        assert written == "Task execution timed out after 600 seconds" + BACKEND_TIMEOUT_NOTE
        assert written.startswith("Task execution timed out after 600 seconds")
        assert result.error == written
        assert result.error_code == "timeout"

    def test_the_agents_own_504_text_does_not_carry_the_note(self):
        from services.task_execution_service import BACKEND_TIMEOUT_NOTE

        agent_text = he._timeout_504_detail(
            _turn_limit_ctx(), "Task execution timed out after 600 seconds", "max_duration",
        )["message"]

        assert BACKEND_TIMEOUT_NOTE not in agent_text

    def test_an_upstream_cutoff_is_not_called_a_timeout(self):
        from services.task_execution_service import BACKEND_TIMEOUT_NOTE

        result, written, _ = _handle_timeout(timeout_seconds=3600, elapsed_s=5, won=True)

        assert result.error_code == "network"
        assert BACKEND_TIMEOUT_NOTE not in written

    def test_the_terminal_that_stands_starts_the_read(self):
        _, _, scheduled = _handle_timeout(timeout_seconds=600, elapsed_s=610, won=True)

        # With the start of the attempt that timed out, so an earlier
        # attempt's record under the same id is not taken for this one's.
        assert scheduled == [("a", "e-t", {"attempt_started_at": _handle_timeout.attempt_started_at})]

    @pytest.mark.parametrize("won", [False, MagicMock()])
    def test_a_terminal_that_lost_the_row_starts_nothing(self, won):
        # False: another writer finished the row. A stand-in that is merely
        # truthy must not start a read against an agent either.
        _, _, scheduled = _handle_timeout(timeout_seconds=600, elapsed_s=610, won=won)

        assert scheduled == []
