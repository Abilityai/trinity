"""The doors around the script runner (trinity#5252 review, items 1 and 3;
smaller item 4) — abilityai/trinity-enterprise#1549 / #1512.

1. A sync ``/task`` to a script playbook answers the script's output. The real
   `_dispatch_sync_immediate` → real `execute_task` → the real runner on a fake
   Docker that runs the script on this host → the real `apply_result`. Before
   the fix the caller received ``{"task_execution_id": …}`` only, because the
   door answers ``result.raw_response`` and a script terminal carries none.

3. On a pull pilot, ``/task`` (async and sync) and an approved gated run do
   not queue a script call for the agent's worker (which would hand it to the
   model). The pilot's real state: ``PULL_MODE_PILOT_AGENTS`` names the agent,
   the real `CapacityManager.acquire` decides, and the request reaches the
   door with no slot held.

Smaller 4. The two ``expected_form`` hand-offs — `run_async_task` →
   `execute_task`, and the backlog drain → `run_async_task` — each pinned by a
   test that goes red when its line is deleted.
"""
from __future__ import annotations

import asyncio
import os
import sys
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

sys.path.insert(0, os.path.dirname(__file__))
from test_1512_script_runner import (  # noqa: E402,F401 — shared fake world
    AGENT, EID, _call, _script, svc, world,
)

pytestmark = pytest.mark.unit


def _user():
    return SimpleNamespace(id=1, email="u@example.com", username="u",
                           mcp_key_id=None, mcp_key_name=None, agent_name=None)


def _request(message="/nightly world", **kw):
    from models import ParallelTaskRequest
    kw.setdefault("async_mode", False)
    return ParallelTaskRequest(message=message, **kw)


@contextmanager
def _execute_task_seams(ce):
    """The module seams of the REAL `execute_task` / `apply_result` the chat
    layer dispatches through (the test_2328 `_wire` shape). No agent HTTP call
    is allowed: a script call never reaches a model process."""
    import config

    from services.task_execution_service import TaskExecutionService

    seams = TaskExecutionService.execute_task.__globals__
    mock_db = MagicMock()
    mock_db.get_max_parallel_tasks.return_value = 3
    mock_db.get_execution_timeout.return_value = 900
    mock_db.get_execution.return_value = MagicMock(id=EID, status="running")
    mock_db.update_execution_status.return_value = True  # CAS won
    activity = MagicMock(track_activity=AsyncMock(return_value="act-1"),
                         complete_activity=AsyncMock(),
                         close_execution_activity=AsyncMock())
    post = AsyncMock(side_effect=AssertionError("a model process was called"))
    with (
        patch.object(config, "DISPATCH_ASYNC", False),
        patch.dict(seams, {
            "db": mock_db,
            "get_capacity_manager": lambda: MagicMock(release=AsyncMock(), acquire=AsyncMock()),
            "activity_service": activity,
            "agent_post_with_retry": post,
            "dispatch_breaker_active": lambda *a, **k: False,
            "_record_dispatch_terminal": AsyncMock(),
            "platform_audit_service": MagicMock(log=AsyncMock()),
        }),
    ):
        yield SimpleNamespace(db=mock_db, post=post)


# ---------------------------------------------------------------------------
# 1. A sync /task to a script playbook answers the script's output
# ---------------------------------------------------------------------------

class TestSyncTaskAnswersTheScriptOutput:
    def test_the_sync_task_answer_carries_the_scripts_stdout(
            self, svc, world, tmp_path, monkeypatch):
        import importlib
        from services import task_execution_service as tes

        ce = importlib.import_module("services.chat_execution_service")
        # The world stubs the terminal applier; this test needs the real one,
        # since the answer is what it returns.
        # (`ce` may have been first imported under that stub, so both names.)
        real = tes.TaskExecutionService()
        monkeypatch.setattr(tes, "get_task_execution_service", lambda: real)
        monkeypatch.setattr(ce, "get_task_execution_service", lambda: real)
        path = _script(tmp_path, 'echo "hello args=$*"\n')

        async def resolve(agent, message):
            return _call(svc, path, ("world",))
        monkeypatch.setattr(svc, "resolve", resolve)
        monkeypatch.setattr(svc, "check_controls", AsyncMock())

        with _execute_task_seams(ce) as m:
            answer = asyncio.run(ce._dispatch_sync_immediate(
                request=_request(),
                name=AGENT,
                current_user=_user(),
                execution_id=EID,
                subscription_id=None,
                triggered_by="mcp",
                collaboration_activity_id=None,
                image_data=None,
                idem=SimpleNamespace(enabled=False, replay=False),
                x_source_agent=None,
            ))
        m.post.assert_not_awaited()
        assert world.exec_calls, "the script was not run"
        assert answer["response"] == "hello args=world\n"
        assert answer["task_execution_id"] == EID
        assert answer["execution_id"] == EID
