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
from test_ent751_gate_dispatch import db_backend, gate  # noqa: E402,F401 — real gate world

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


# ---------------------------------------------------------------------------
# 3. On a pull pilot, a script call is never queued for the agent's worker
# ---------------------------------------------------------------------------

class _Slots:
    """The push slot counter, recorded (Redis in production)."""

    def __init__(self):
        self.acquired = []

    def register_on_release(self, cb):
        pass

    async def acquire_slot(self, **kw):
        self.acquired.append(kw["execution_id"])
        return True

    async def release_slot(self, agent, eid):
        pass


class _Backlog:
    """The durable queue a pilot's worker claims from, recorded."""

    def __init__(self):
        self.enqueued = []

    async def enqueue(self, **kw):
        self.enqueued.append(kw)
        return True


@pytest.fixture
def pilot(monkeypatch):
    """The state a pull pilot's `/task` is really in: the agent is in
    `PULL_MODE_PILOT_AGENTS`, the REAL `CapacityManager.acquire` decides
    between a push slot and the worker's queue, and no slot is held yet."""
    from database import db
    from services import capacity_manager as cm
    from services import settings_service

    monkeypatch.setenv("PULL_MODE_PILOT_AGENTS", AGENT)
    monkeypatch.setattr(settings_service, "clamp_to_ceiling", lambda n: n)
    monkeypatch.setattr(db, "get_agent_ephemeral_info", lambda name: None, raising=False)
    slots, backlog = _Slots(), _Backlog()
    manager = cm.CapacityManager(slot_service=slots, backlog_service=backlog)
    monkeypatch.setattr(cm, "get_capacity_manager", lambda: manager)
    import services.chat_execution_service as ce
    monkeypatch.setattr(ce, "get_capacity_manager", lambda: manager)
    return SimpleNamespace(manager=manager, slots=slots, backlog=backlog)


class _Door:
    """The script door, recorded: `/nightly` is a script playbook on the
    agent, `/notes` a model-run one. The runner never execs."""

    def __init__(self):
        self.asked = []
        self.runs = []

    async def resolve(self, agent, message):
        from services import script_playbook_service as svc
        self.asked.append(message)
        if not message.startswith("/nightly"):
            return None
        return svc.ScriptCall(name="nightly", script="run.sh", path="/s/nightly/run.sh",
                              argv=("/s/nightly/run.sh",), names=("nightly",))

    async def run(self, agent, call, **kw):
        from services.execution_envelope import TaskExecutionResult
        self.runs.append(kw)
        return TaskExecutionResult(execution_id=kw["execution_id"], status="success",
                                   response="ran\n")


@pytest.fixture
def door(monkeypatch):
    from services import script_playbook_service as svc
    d = _Door()
    monkeypatch.setattr(svc, "resolve", d.resolve)
    monkeypatch.setattr(svc, "run", d.run)
    monkeypatch.setattr(svc, "check_controls", AsyncMock())
    return d


@pytest.fixture
def chat_layer(monkeypatch):
    import importlib
    ce = importlib.import_module("services.chat_execution_service")
    mock_db = MagicMock()
    mock_db.get_max_parallel_tasks.return_value = 3
    mock_db.get_execution_timeout.return_value = 900
    monkeypatch.setattr(ce, "db", mock_db)
    monkeypatch.setattr(ce, "dispatch_breaker_active", lambda name: False)
    monkeypatch.setattr(ce, "run_post_turn_delivery", AsyncMock(return_value=None))
    monkeypatch.setattr(ce, "_queue_wait_fields", lambda *a, **k: {})
    # The real applier: `ce` may have been first imported under the runner
    # world's stub of it.
    from services.task_execution_service import TaskExecutionService
    real = TaskExecutionService()
    monkeypatch.setattr(ce, "get_task_execution_service", lambda: real)
    return ce


def _door_kwargs(ce, message):
    return dict(
        # 1 s: a sync call the bug queues waits 2x this for a worker, not 30 min.
        request=_request(message, timeout_seconds=1),
        name=AGENT,
        current_user=_user(),
        execution_id=EID,
        subscription_id=None,
        collaboration_activity_id=None,
        self_task_activity_id=None,
        is_self_task=False,
        triggered_by="mcp",
        image_data=None,
        idem=SimpleNamespace(enabled=False, replay=False),
        x_source_agent=None,
    )


async def _settle_background():
    for t in [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]:
        await t


class TestPilotTaskSendsAScriptCallToTheScriptDoor:
    def test_async_task_runs_the_script_and_queues_nothing_for_the_worker(
            self, pilot, door, chat_layer):
        async def go():
            with _execute_task_seams(chat_layer):
                answer = await chat_layer._dispatch_async(
                    reserved_event_dispatch=False, **_door_kwargs(chat_layer, "/nightly one"))
                await _settle_background()
            return answer
        answer = asyncio.run(go())
        assert pilot.backlog.enqueued == [], "the script call was queued for the pilot's worker"
        assert answer["status"] == "accepted"
        assert pilot.slots.acquired == [EID]          # a push slot, as the runner takes
        kw, = door.runs
        assert kw["execution_id"] == EID and kw["slot_held"] is True

    def test_sync_task_runs_the_script_and_queues_nothing_for_the_worker(
            self, pilot, door, chat_layer):
        async def go():
            with _execute_task_seams(chat_layer):
                return await chat_layer._dispatch_sync(**_door_kwargs(chat_layer, "/nightly one"))
        answer = asyncio.run(go())
        assert pilot.backlog.enqueued == []
        assert answer["response"] == "ran\n"
        assert len(door.runs) == 1

    def test_a_model_playbook_still_goes_to_the_pilots_worker(self, pilot, door, chat_layer):
        """The pilot's own path is unchanged for everything that is not a
        script call: queued for the worker, no push slot, no run."""
        async def go():
            return await chat_layer._dispatch_async(
                reserved_event_dispatch=False, **_door_kwargs(chat_layer, "/notes today"))
        answer = asyncio.run(go())
        assert answer["status"] == "queued"
        assert len(pilot.backlog.enqueued) == 1 and pilot.slots.acquired == []
        assert door.runs == []

    def test_a_non_pilot_is_not_asked_at_the_door(self, pilot, door, chat_layer, monkeypatch):
        """No extra exec for a push agent: the door decides only on a pilot."""
        monkeypatch.setenv("PULL_MODE_PILOT_AGENTS", "")

        async def go():
            return await chat_layer._dispatch_async(
                reserved_event_dispatch=False, **_door_kwargs(chat_layer, "/notes today"))
        with patch.object(chat_layer, "run_async_task", AsyncMock()):
            asyncio.run(go())
        assert door.asked == []


class TestPilotApprovedRunKeepsItsFrozenForm:
    """An approved gated run is admitted by `_dispatch_approved`, which on a
    pilot queues for the worker too — where the frozen `expected_form` is
    never checked. Over the real per-test database and the real row writer."""

    @pytest.fixture
    def approved(self, gate, pilot, door, monkeypatch):
        import services.chat_execution_service as _CE
        import services.skill_gate_service as _GATE
        import services.task_execution_service as _TES
        from test_ent751_gate_dispatch import _ORIGINAL_DISPATCH, FIN

        monkeypatch.setenv("PULL_MODE_PILOT_AGENTS", FIN)
        monkeypatch.setattr(_TES, "dispatch_breaker_active", lambda n: False)
        monkeypatch.setattr(_GATE, "_dispatch_approved", _ORIGINAL_DISPATCH)
        spawned = []

        async def _run_async_task(**kw):
            spawned.append(kw)
        monkeypatch.setattr(_CE, "run_async_task", _run_async_task)
        return SimpleNamespace(gate=_GATE, fin=FIN, spawned=spawned)

    def _record(self, approved, rid, text, expected_form):
        from database import db
        rec, _ = db.create_gate_request(
            request_id=rid, agent_name=approved.fin, skills=["nightly"],
            request_text=text, requester_kind="agent", requester_key="agent:disp-mkt",
            source_agent="disp-mkt",
            dispatch={"triggered_by": "agent", "model": "sonnet",
                      "source_agent_name": "disp-mkt", "expected_form": expected_form})
        return rec

    def _go(self, approved, record, eid):
        async def go():
            out = await approved.gate._dispatch_approved(record, eid)
            await asyncio.sleep(0)
            return out
        return asyncio.run(go())

    def test_an_approved_script_run_is_not_queued_for_the_worker(self, approved, pilot):
        rec = self._record(approved, "gate-1549-a", "/nightly one", "script")
        assert self._go(approved, rec, "exec-1549-a") == "admitted"
        assert pilot.backlog.enqueued == [], "the approved script run was queued for the worker"
        kw, = approved.spawned
        assert kw["expected_form"] == "script"

    def test_a_model_form_frozen_over_what_is_now_a_script_reaches_the_door(
            self, approved, pilot):
        """Frozen `model`, now a script playbook: the door (which refuses the
        mismatch) must see it, not the worker's model turn."""
        rec = self._record(approved, "gate-1549-b", "/nightly one", "model")
        assert self._go(approved, rec, "exec-1549-b") == "admitted"
        assert pilot.backlog.enqueued == []
        kw, = approved.spawned
        assert kw["expected_form"] == "model"

    def test_a_model_run_still_queues_for_the_worker(self, approved, pilot):
        rec = self._record(approved, "gate-1549-c", "/notes today", "model")
        assert self._go(approved, rec, "exec-1549-c") == "queued"
        assert len(pilot.backlog.enqueued) == 1
        assert pilot.backlog.enqueued[0]["expected_form"] == "model"


# ---------------------------------------------------------------------------
# Smaller 4. The two expected_form hand-offs, each pinned
# ---------------------------------------------------------------------------

class TestExpectedFormHandOffs:
    def test_run_async_task_hands_the_form_to_execute_task(self, monkeypatch):
        import importlib
        ce = importlib.import_module("services.chat_execution_service")
        seen = []

        class _Svc:
            async def execute_task(self, **kw):
                seen.append(kw)
                from services.execution_envelope import TaskExecutionResult
                return TaskExecutionResult(execution_id=EID, status="success", response="")
        monkeypatch.setattr(ce, "get_task_execution_service", lambda: _Svc())
        monkeypatch.setattr(ce, "run_post_turn_delivery", AsyncMock(return_value=None))
        asyncio.run(ce.run_async_task(
            agent_name=AGENT, request=_request(async_mode=True), execution_id=EID,
            collaboration_activity_id=None, x_source_agent=None, expected_form="script"))
        assert [kw.get("expected_form") for kw in seen] == ["script"]

    def test_the_backlog_drain_hands_the_queued_form_to_run_async_task(self, monkeypatch):
        """Through the real `BacklogService.enqueue` blob and the real
        `_spawn_drain` (the test_2328 shape)."""
        import json
        import services.chat_execution_service as ce
        from database import db
        from services.backlog_service import BacklogService

        written = {}

        def _to_queued(execution_id, metadata, queued_at, conversation_key=None):
            written[execution_id] = metadata
            return True
        monkeypatch.setattr(db, "get_queued_count", lambda agent: 0)
        monkeypatch.setattr(db, "get_max_backlog_depth", lambda agent: 50)
        monkeypatch.setattr(db, "update_execution_to_queued", _to_queued)
        monkeypatch.setenv("PULL_MODE_PILOT_AGENTS", "")
        assert asyncio.run(BacklogService().enqueue(
            agent_name=AGENT, execution_id=EID, request=_request(async_mode=True),
            effective_timeout=90, user_id=1, user_email="u@example.com",
            subscription_id=None, x_source_agent=None, triggered_by="manual",
            collaboration_activity_id=None, expected_form="script")) is True
        meta = json.loads(written[EID])

        drained = []

        async def _run_async_task(**kw):
            drained.append(kw)
        monkeypatch.setattr(ce, "run_async_task", _run_async_task)

        async def go():
            await BacklogService()._spawn_drain(AGENT, EID, meta)
            await _settle_background()
        asyncio.run(go())
        assert [kw.get("expected_form") for kw in drained] == ["script"]
