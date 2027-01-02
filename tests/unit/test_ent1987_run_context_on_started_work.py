"""What admission notes about an agent's call is written on everything the call
starts (abilityai/trinity-enterprise#1987).

The run-context admitter may answer ``RunContextAdmitted(context)``. The platform
never reads ``context``; it stamps it on every execution the admitted call starts,
in the insert that makes the row, and offers it to the run-context recorder.

Each way an agent can start work is driven through its real route with a real
agent key, on the real schema: chat, task, fan-out, loop, session turn, a
schedule's manual trigger (the scheduler's own handler and the backend's own
dispatch route), and a task a skill approval held and let through. The admitter
is a stand-in: no module that registers one is needed or present. Doubles: the
capacity manager, the turn inside the container, the session's store and lock,
and what the skill gate reads from the container.
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_REPO = Path(__file__).resolve().parents[2]
_BACKEND = _REPO / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
if str(_REPO) not in sys.path:
    sys.path.append(str(_REPO))      # `src.scheduler`; appended, so `database` stays the backend's

from db_harness import db_backend, run as _hrun  # noqa: E402,F401

import routers.chat as _CHAT  # noqa: E402
import routers.fan_out as _FAN  # noqa: E402
import routers.internal as _INT  # noqa: E402
import routers.loops as _LOOPS  # noqa: E402
import routers.schedules as _SCHED  # noqa: E402
import routers.sessions as _SESS  # noqa: E402
import services.agent_run_state as _STATE  # noqa: E402
import services.ask_service as _ASK  # noqa: E402
import services.capacity_manager as _CM  # noqa: E402
import services.chat_execution_service as _CE  # noqa: E402
import services.dispatch_admission_service as _DISPATCH  # noqa: E402
import services.fan_out_service as _FANSVC  # noqa: E402
import services.loop_service as _LOOPSVC  # noqa: E402
import services.operator_queue_service as _OQS  # noqa: E402
import services.role_addressing as _ROLES  # noqa: E402
import services.session_turn_service as _STS  # noqa: E402
import services.skill_gate_service as _GATE  # noqa: E402
from database import db  # noqa: E402
from db_models import ScheduleCreate, UserCreate  # noqa: E402
from error_handlers import skill_gate_error  # noqa: E402
from services import approver_run_service, execution_attribution as _ATTR  # noqa: E402
from services.chat_signals import DelegationRefused, RUN_CONTEXT_CHECK_FAILED  # noqa: E402
from services.rate_limiter import RateLimitResult  # noqa: E402
from services.skill_gate_errors import SkillGateError  # noqa: E402

pytestmark = pytest.mark.unit

OWNER, OWNER_EMAIL = "rc-owner", "rc-owner@example.com"
A, B = "rc-a", "rc-b"
NOTE = 'note {"opaque": "to the platform"}'
SECRET = "internal-not-real"
KINDS = ["chat", "task", "fan-out", "loop", "session", "schedule", "approval", "chat approval"]


@pytest.fixture(autouse=True)
def _clean_slots():
    yield
    _DISPATCH.clear_run_context_admitter()
    _ATTR.clear_run_context_recorder()


class _Trigger:
    """The backend's POST as the scheduler's handler reads it."""
    content_type = "application/json"
    content_length = 1

    def __init__(self, schedule_id, body):
        self.match_info, self._body = {"schedule_id": schedule_id}, json.loads(json.dumps(body))

    async def json(self):
        return self._body


def _rows(agent=B):
    from db.engine import get_engine
    from sqlalchemy import text
    with get_engine().connect() as conn:
        return {r[0] for r in conn.execute(
            text("SELECT id FROM schedule_executions WHERE agent_name = :a"), {"a": agent})}


@pytest.fixture
def tes():
    """The module the code under test imports inside its functions: conftest's
    baseline restore can evict it between collection and a test."""
    import services.task_execution_service as module
    return module


@pytest.fixture
def work(db_backend, tes, tmp_path, monkeypatch):  # noqa: F811
    import src.scheduler.database as sdb
    import src.scheduler.main as smain

    db.create_user(UserCreate(username=OWNER, role="operator", email=OWNER_EMAIL))
    for agent in (A, B):
        db.register_agent_owner(agent, OWNER)
    db.add_agent_permission(A, B, created_by=OWNER)

    capacity = SimpleNamespace(
        acquire=AsyncMock(return_value=SimpleNamespace(state="admitted", queue_position=None)),
        release=AsyncMock())
    for module in (_CM, _DISPATCH, tes):
        monkeypatch.setattr(module, "get_capacity_manager", lambda: capacity)
    for module in (_DISPATCH, tes):
        monkeypatch.setattr(module, "dispatch_breaker_active", lambda _n: False)
    monkeypatch.setattr(_CHAT, "get_agent_container", lambda _n: SimpleNamespace(status="running"))
    monkeypatch.setattr(_STATE, "stopped_refusal", lambda _n: None)
    monkeypatch.setattr(_CE, "_dispatch_async", AsyncMock(return_value={"status": "accepted"}))
    monkeypatch.setattr(_CE, "run_chat_turn", AsyncMock(return_value={"response": "ok"}))
    monkeypatch.setattr(_CE, "run_async_task", AsyncMock())
    monkeypatch.setattr(_LOOPSVC, "_spawn", lambda coro: coro.close())
    monkeypatch.setattr(_FANSVC, "get_task_execution_service", lambda: SimpleNamespace(
        execute_task=AsyncMock(return_value=SimpleNamespace(status="queued", error_code=None))))
    monkeypatch.setattr(_INT, "_execute_task_internal_background", AsyncMock())
    monkeypatch.setattr(_INT, "_internal_secret_valid", lambda q: q.headers.get("X-Internal-Secret") == SECRET)
    monkeypatch.setattr("services.cleanup_service.is_startup_recovery_complete", lambda: True)
    # A session turn is the real engine, up to the slot.
    monkeypatch.setattr(_SESS, "_enabled_or_404", lambda: None)
    monkeypatch.setattr(_SESS, "_session_or_404",
                        lambda sid, user, name: SimpleNamespace(id=sid, subscription_id=None))
    monkeypatch.setattr(_SESS, "_InflightSentinel", lambda *a: contextlib.nullcontext())
    monkeypatch.setattr(_SESS.db, "add_session_message", MagicMock())
    monkeypatch.setattr(_STS, "ResumeLock", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(tes.TaskExecutionService, "_admission_gate",
                        AsyncMock(side_effect=RuntimeError("no container")))
    # The gate: one skill on B needs approval while `gated["on"]`.
    gated = {"on": False}

    async def _prints(agent, names):
        return {n: {"fingerprint": "f", "kind": "own"} for n in names}
    monkeypatch.setattr(_GATE, "list_skill_gates", lambda agent: (
        {"pay-invoice": _GATE.SkillGate()} if gated["on"] and agent == B else {}))
    monkeypatch.setattr(_GATE, "read_skill_fingerprints", _prints)
    monkeypatch.setattr(_GATE, "_wake_requester_agent", AsyncMock())
    for module in (_OQS, _GATE):
        monkeypatch.setattr(module.rate_limiter, "check", lambda *a, **k: RateLimitResult(True, 10, 0, 60))
    monkeypatch.setattr(_ASK, "_observers", [])
    monkeypatch.setattr(_ROLES, "owner_email", lambda agent: OWNER_EMAIL)
    monkeypatch.setattr(_OQS, "_workspace_attachment", lambda agent, email, **_: (None, False))

    app = FastAPI()
    app.add_exception_handler(SkillGateError, skill_gate_error)
    for router in (_CHAT.router, _FAN.router, _LOOPS.agent_router, _SCHED.router, _SESS.router, _INT.router):
        app.include_router(router)
    client = TestClient(app, raise_server_exceptions=False)

    # The scheduler process, over the same database.
    scheduler = smain.SchedulerApp.__new__(smain.SchedulerApp)
    scheduler._inflight_triggers = set()
    scheduler._execute_manual_trigger = AsyncMock()
    scheduler.scheduler_service = SimpleNamespace(
        db=sdb.SchedulerDatabase(str(tmp_path / "trinity.db")),
        lock_manager=SimpleNamespace(
            try_acquire_schedule_lock=lambda _s: SimpleNamespace(release=lambda: None)))

    class _Hop:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, json=None, timeout=None):
            answer = await scheduler._trigger_handler(_Trigger(url.split("/")[-2], json))
            return SimpleNamespace(status_code=answer.status, text=answer.text,
                                   json=lambda: globals()["json"].loads(answer.text))
    monkeypatch.setattr(_SCHED.httpx, "AsyncClient", lambda *a, **k: _Hop())

    key = db.create_agent_mcp_api_key(A, OWNER).api_key

    def post(path, body):
        return client.post(path, json=body, headers={
            "Authorization": f"Bearer {key}", "X-Source-Agent": A, "X-Via-MCP": "true"})

    def start(kind):
        """A starts one piece of work on B (its own schedule: an agent may trigger
        no other); returns the execution it made."""
        target, said = (A if kind == "schedule" else B), uuid.uuid4().hex
        before, base = _rows(target), f"/api/agents/{target}"
        if kind == "chat":
            r = post(f"{base}/chat", {"message": said})
        elif kind == "task":
            r = post(f"{base}/task", {"message": said, "async_mode": True})
        elif kind == "fan-out":
            r = post(f"{base}/fan-out", {"tasks": [{"id": "t1", "message": said}], "agent": target,
                                         "timeout_seconds": 10})
        elif kind == "loop":
            r = post(f"{base}/loops", {"message": said, "max_runs": 3})
        elif kind == "session":
            r = post(f"{base}/sessions/s1/message", {"message": said})
        elif kind == "schedule":
            sid = db.create_schedule(target, OWNER, ScheduleCreate(
                name=said, cron_expression="0 3 * * *", message=said)).id
            r = post(f"{base}/schedules/{sid}/trigger", {})
            assert r.status_code == 200, r.text
            sent = client.post("/api/internal/execute-task", headers={"X-Internal-Secret": SECRET}, json={
                "agent_name": target, "message": said, "triggered_by": "manual", "async_mode": True,
                "execution_id": r.json()["execution_id"]})
            assert sent.status_code == 200, sent.text
        else:
            gated["on"] = True
            r = (post(f"{base}/chat", {"message": f"/pay-invoice {said}"}) if kind == "chat approval" else
                 post(f"{base}/task", {"message": f"/pay-invoice {said}", "async_mode": True}))
            gated["on"] = False
            assert r.status_code == 202 and _rows(target) == before, r.text      # held: nothing ran
            held = r.json()["request_id"]
            ask = db.get_operator_queue_item_for_agent_by_request_id(target, held)

            async def _approve():
                _ASK.answer(ask, response=_GATE.APPROVE, response_text=None, actor=_ASK.Actor(email=OWNER_EMAIL))
                return await _GATE.resolve(held)
            assert asyncio.run(_approve()) == "dispatched"
        made = _rows(target) - before
        assert len(made) == 1, (kind, r.status_code, r.text)
        return made.pop()

    return SimpleNamespace(start=start, client=client, key=key, scheduler=scheduler)


def _note(answer=None):
    """Registers an admitter and a recorder; returns what the recorder is offered."""
    offered = {}
    _DISPATCH.register_run_context_admitter(
        lambda **kw: _DISPATCH.RunContextAdmitted(NOTE) if answer is None else answer(**kw))
    _ATTR.register_run_context_recorder(lambda c: offered.__setitem__(c.execution_id, c.run_context))
    return offered


@pytest.mark.parametrize("kind", KINDS)
def test_the_note_is_on_the_execution_however_it_is_started(work, kind):
    offered = _note()
    made = work.start(kind)
    assert db.get_execution(made).run_context == NOTE
    assert offered[made] == NOTE


@pytest.mark.parametrize("kind", KINDS)
def test_with_no_admitter_nothing_is_written(work, kind):
    """A build with no module registered, and a module that notes nothing."""
    assert db.get_execution(work.start(kind)).run_context is None
    offered = _note(answer=lambda **kw: None)
    made = work.start(kind)
    assert db.get_execution(made).run_context is None and offered[made] is None


def test_later_runs_of_a_loop_carry_the_starting_calls_note(work):
    _note()
    first = work.start("loop")
    (loop_id,) = {loop["id"] for loop in db.list_loops_for_agent(B)}
    _DISPATCH.clear_run_context_admitter()                       # the starting call is long over
    _hrun("UPDATE schedule_executions SET status = 'success' WHERE id = :i", i=first)
    _hrun("UPDATE agent_loop_runs SET status = 'completed', completed_at = started_at WHERE loop_id = :l", l=loop_id)
    _hrun("UPDATE agent_loops SET runs_completed = 1 WHERE id = :l", l=loop_id)
    before = _rows()
    assert asyncio.run(_LOOPSVC.get_loop_service()._dispatch_run(db.get_loop(loop_id), run_number=2)) is True
    (second,) = _rows() - before
    assert db.get_execution(second).run_context == NOTE


def test_a_retry_of_a_scheduled_run_keeps_the_note(work):
    import src.scheduler.service as ssvc
    _note()
    made = work.start("schedule")
    row = db.get_execution(made)
    _hrun("UPDATE schedule_executions SET status = 'pending_retry' WHERE id = :i", i=made)
    service = object.__new__(ssvc.SchedulerService)
    service.db = work.scheduler.scheduler_service.db
    service._call_backend_execute_task = AsyncMock(side_effect=RuntimeError("stop after the row"))
    before = _rows(A)
    with contextlib.suppress(Exception):
        asyncio.run(service._execute_retry(
            original_execution_id=made, failed_execution_id=made, schedule_id=row.schedule_id, agent_name=A,
            message="m", timeout_seconds=None, model=None, allowed_tools=None, next_attempt_number=2))
    (retry,) = _rows(A) - before
    assert db.get_execution(retry).run_context == NOTE


def test_work_held_for_approval_after_its_row_exists_keeps_the_note(work, tes, monkeypatch):
    """A loop's run meets the skill gate inside ``execute_task``, on the row it has."""
    _note()
    made = work.start("loop")
    monkeypatch.setattr(_GATE, "list_skill_gates", lambda agent: {"pay-invoice": _GATE.SkillGate()})
    with pytest.raises(SkillGateError) as held:
        asyncio.run(tes.get_task_execution_service().execute_task(
            agent_name=B, message="/pay-invoice 1", triggered_by="loop", execution_id=made, model="claude-x",
            timeout_seconds=10))
    assert db.get_gate_request(held.value.request_id)["dispatch"]["run_context"] == NOTE


def test_an_approval_run_as_the_approvers_own_turn_keeps_the_note(work, monkeypatch):
    _note()
    person = db.get_user_by_username(OWNER)["id"]
    monkeypatch.setattr(_GATE, "approver_lift", lambda record, row: approver_run_service.Approver(person=person))
    made = db.get_execution(work.start("approval"))
    assert (made.triggered_by, made.source_user_id) == (approver_run_service.TRIGGER, person)
    assert made.source_agent_name is None and made.run_context == NOTE


def test_a_session_turn_retried_cold_keeps_the_note(tes, monkeypatch):
    calls = []

    async def _execute_task(**kw):
        calls.append(kw["run_context"])
        return SimpleNamespace(status="failed", error=_STS.RESUME_NOT_FOUND_MARKERS[0], session_id=None,
                               execution_id="x", error_code=None)
    monkeypatch.setattr(_STS, "ResumeLock", lambda *a, **k: contextlib.nullcontext())
    monkeypatch.setattr(_STS, "supports_session_resume", lambda _a: True)
    monkeypatch.setattr(tes, "get_task_execution_service", lambda: SimpleNamespace(execute_task=_execute_task))
    asyncio.run(_STS.run_resumable_turn(
        agent_name=B, session_key="s1", message="m", cached_uuid="stale", triggered_by="session", lock_ttl=30,
        run_context=NOTE))
    assert calls == [NOTE, NOTE]


# --- the note is the platform's: nobody else writes or reads it ----------------------------------

def test_a_request_cannot_set_it_and_no_answer_shows_it(work):
    _note()
    said = uuid.uuid4().hex
    headers = {"Authorization": f"Bearer {work.key}", "X-Source-Agent": A, "X-Run-Context": "mine"}
    sent = work.client.post(f"/api/agents/{B}/task", headers=headers,
                            json={"message": said, "async_mode": True, "run_context": "mine"})
    assert sent.status_code == 200, sent.text
    (made,) = _rows()
    row = db.get_execution(made)
    assert row.run_context == NOTE
    assert "run_context" not in row.model_dump() and NOTE not in repr(row)
    _hrun("UPDATE schedule_executions SET source_agent_name = :a WHERE id = :i", a=A, i=made)
    for path in (f"/api/agents/{B}/executions", f"/api/agents/{B}/executions/{made}"):
        read = work.client.get(path, headers=headers)
        assert read.status_code == 200 and "run_context" not in read.text, (path, read.text)


def _agent():
    return SimpleNamespace(agent_name=A, mcp_scope="agent", email=None, id=1, _acting_execution_id="x")


def test_the_principal_keeps_the_latest_admitted_calls_note_only(monkeypatch):
    who, answers = _agent(), [_DISPATCH.RunContextAdmitted(NOTE), None]
    _DISPATCH.register_run_context_admitter(lambda **kw: answers.pop(0))
    _DISPATCH.admit_run_context(current_user=who, target=B, caller=A)
    assert _DISPATCH.run_context_of(who) == NOTE
    _DISPATCH.admit_run_context(current_user=who, target=B, caller=A)
    assert _DISPATCH.run_context_of(who) is None
    assert _DISPATCH.run_context_of(MagicMock()) is None


@pytest.mark.parametrize("bad", ["", None, 7, b"bytes", "x" * (_DISPATCH.RUN_CONTEXT_MAX_CHARS + 1)])
def test_a_note_that_cannot_be_kept_refuses_the_call(bad):
    """A lost note would admit the work without what it was admitted under."""
    who = _agent()
    _DISPATCH.register_run_context_admitter(lambda **kw: _DISPATCH.RunContextAdmitted(bad))
    with pytest.raises(DelegationRefused) as refused:
        _DISPATCH.admit_run_context(current_user=who, target=B, caller=A)
    assert refused.value.code == RUN_CONTEXT_CHECK_FAILED
    assert _DISPATCH.run_context_of(who) is None


def test_the_scheduler_takes_every_note_the_backend_can_make_and_never_part_of_one():
    from src.scheduler import models as m
    longest = "x" * _DISPATCH.RUN_CONTEXT_MAX_CHARS
    for sent, kept in ((longest, longest), (NOTE, NOTE), (longest + "x", None), ("", None), (7, None), (None, None)):
        assert m.ExecutionOrigin.from_payload({"run_context": sent}).run_context == kept


# Calls that carry the depth alone, and why that loses nothing.
_DEPTH_ALONE = {
    # handed the principal too, and read the note off it where they write
    "prepare_chat_execution", "run_chat_turn", "run_pulled_chat_turn",
    "create_task_execution_and_activities", "ChatAdmission",
    # an event's delivery is a call of its own, admitted when it arrives
    "trigger_subscription",
    # turns the platform starts on its own, which no admitted call asked for:
    # a caller's wake (and its audit row), and the gate's notice to a requester
    "_dispatch_wake", "_audit", "skill_gate_service.execute_task",
}


def test_every_creator_that_passes_the_chain_depth_passes_the_note():
    """The two are found at the same moment and travel the same way, so a creator
    that carries one and drops the other starts work without its note."""
    dropped = set()
    for path in (_REPO / "src").rglob("*.py"):
        if "enterprise" in path.parts or "node_modules" in path.parts:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            keywords = {k.arg for k in node.keywords} if isinstance(node, ast.Call) else set()
            if "chain_depth" in keywords and "run_context" not in keywords:
                name = getattr(node.func, "attr", getattr(node.func, "id", "?"))
                dropped.add(f"{path.stem}.{name}" if name == "execute_task" else name)
    assert dropped == _DEPTH_ALONE


# --- the columns ---------------------------------------------------------------------------------

def test_both_tracks_add_the_same_two_columns(monkeypatch):
    import importlib.util
    import sqlite3

    from db import migrations, schema
    conn = sqlite3.connect(":memory:")
    for table in ("schedule_executions", "agent_loops"):
        conn.execute(f"CREATE TABLE {table} (id TEXT PRIMARY KEY)")
    migrate = dict(migrations.MIGRATIONS)["run_context"]
    migrate(conn.cursor(), conn)
    migrate(conn.cursor(), conn)                                  # again: nothing to add
    path = _BACKEND / "migrations" / "versions" / "0137_run_context.py"
    spec = importlib.util.spec_from_file_location("rev_0137_run_context", path)
    revision = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(revision)
    sent = []
    monkeypatch.setattr(revision, "op", SimpleNamespace(execute=sent.append))
    revision.upgrade()
    for table in ("schedule_executions", "agent_loops"):
        assert [(c[1], c[2]) for c in conn.execute(f"PRAGMA table_info({table})")][-1] == ("run_context", "TEXT")
        assert f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS run_context TEXT" in sent
        assert "run_context TEXT" in schema.TABLES[table]
    assert len(sent) == 2
    conn.close()

