"""Script playbooks — the seams (#1512, checkpoint F).

Where a call joins the runner, driven through each caller's own layer:

  * ``TaskExecutionService.execute_task`` — the one push entry every producer
    the issue names reaches: the schedule and its manual trigger (the
    scheduler's ``/api/internal/execute-task``), an agent's ``/task``, an MCP
    ``chat_with_agent(parallel=true)`` (``/task``) and fan-out. Each is driven
    with the kwargs that producer sends. A script call reaches the runner
    after the gate backstop and never the admission gate or the agent's HTTP
    call; a playbook with no ``script:`` takes the old path, untouched.
  * ``chat_execution_service.run_chat_turn`` — ``/chat`` (and MCP's sequential
    ``chat_with_agent``), push and pull pilot.
  * ``chat_execution_service.terminate_execution`` — the terminate route
    reaches ``script_playbook_service.terminate`` for a row with
    ``script_run`` set, and only for one.
  * The one-terminal ruling (2026-12-08): a cancel and a natural exit both
    arriving leave exactly one terminal, over the real schema, and one
    ``script_run_finished`` row.

Premise 13 (a push-style slot on a pull-dispatch agent counts against the
max_parallel the pull worker honours) is settled per caller below: the runner
takes its slot from the agent's ``max_parallel_tasks`` with ``reject`` and no
overflow payload — never the pull queue — and a pull pilot's claim
(`pull_coordination_service.claim_next_task`) reads no slot at all, so a
script run is counted against push slots only.
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@127.0.0.1:1/0")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "backend"))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

pytestmark = pytest.mark.unit

AGENT = "agent-1512-seams"
EID = "exec-1512-seams"
SCRIPT_MSG = "/nightly --full"
MODEL_MSG = "/notes summarise today"   # a playbook with no `script:`
PLAIN_MSG = "summarise today"


def _await(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _ok(eid=EID):
    from services.execution_envelope import TaskExecutionResult
    return TaskExecutionResult(execution_id=eid, status="success", response="ran\n")


class _Script:
    """The script playbook side, recorded: `resolve` answers like the real one
    for a folder whose SKILL.md declares `script:` (`/nightly`) and one whose
    does not (`/notes`); `run` is the runner, recorded, never exec'd."""

    def __init__(self, log):
        self.log = log
        self.resolved = []
        self.runs = []

    async def resolve(self, agent, message):
        from services import script_playbook_service as svc
        self.resolved.append(message)
        self.log.append("resolve")
        if not message.startswith("/nightly"):
            return None
        return svc.ScriptCall(name="nightly", script="run.sh",
                              path="/home/developer/.claude/skills/nightly/run.sh",
                              argv=("/home/developer/.claude/skills/nightly/run.sh", "--full"),
                              names=("nightly",))

    async def run(self, agent, call, **kw):
        self.log.append("runner")
        self.runs.append((agent, call, kw))
        return _ok(kw["execution_id"])


@pytest.fixture
def script(monkeypatch):
    from services import script_playbook_service as svc
    log = []
    s = _Script(log)
    monkeypatch.setattr(svc, "resolve", s.resolve)
    monkeypatch.setattr(svc, "run", s.run)
    monkeypatch.setattr(svc, "check_controls", AsyncMock())
    return s


# ---------------------------------------------------------------------------
# execute_task — every producer the issue names but /chat
# ---------------------------------------------------------------------------

# The kwargs each producer sends (`routers/internal.py` for the scheduler's
# cron tick and its run-now, `chat_execution_service.dispatch_parallel_task`
# for /task from an agent or MCP, `fan_out_service` for a subtask).
CALLERS = {
    "schedule": dict(triggered_by="schedule",
                     schedule_context={"name": "nightly", "cron": "0 3 * * *", "next_run": None}),
    "manual": dict(triggered_by="manual",
                   schedule_context={"name": "nightly", "cron": "0 3 * * *", "next_run": None}),
    "agent": dict(triggered_by="agent", source_agent_name="caller-agent",
                  slot_already_held=True, gate_checked=True),
    "mcp": dict(triggered_by="mcp", source_mcp_key_id="key-1", source_mcp_key_name="k",
                slot_already_held=True, gate_checked=True),
    "fan_out": dict(triggered_by="fan_out", fan_out_id="fo-1"),
}


def _execute(script, message, pilot=False, **kw):
    import config
    from services.task_execution_service import TaskExecutionService

    mock_db = MagicMock()
    mock_db.get_max_parallel_tasks.return_value = 4
    mock_db.get_execution_timeout.return_value = 300
    mock_db.update_execution_status.return_value = True
    capacity = MagicMock()
    capacity.acquire = AsyncMock(return_value=MagicMock(state="admitted"))
    capacity.release = AsyncMock()
    activity = MagicMock(track_activity=AsyncMock(return_value="act-1"),
                         complete_activity=AsyncMock())
    post = AsyncMock(side_effect=AssertionError("a model process was called"))
    log = script.log

    async def backstop(self, **_kw):
        log.append("backstop")

    async def admission(self, **_kw):
        log.append("admission")
        raise _StopAtAdmission()

    env = {"PULL_MODE_PILOT_AGENTS": AGENT if pilot else ""}
    with (
        patch.dict(os.environ, env),
        patch.object(config, "DISPATCH_ASYNC", False),
        patch("services.task_execution_service.db", mock_db),
        patch("services.task_execution_service.get_capacity_manager", return_value=capacity),
        patch("services.task_execution_service.activity_service", activity),
        patch("services.task_execution_service.agent_post_with_retry", post),
        patch("services.task_execution_service.dispatch_breaker_active", return_value=False),
        patch("services.task_execution_service._record_dispatch_terminal", AsyncMock()),
        patch.object(TaskExecutionService, "_skill_gate_backstop", backstop),
        patch.object(TaskExecutionService, "_admission_gate", admission),
    ):
        try:
            result = _await(TaskExecutionService().execute_task(
                agent_name=AGENT, message=message, execution_id=EID,
                timeout_seconds=300, model="sonnet", **kw))
        except _StopAtAdmission:
            result = None
    return result, SimpleNamespace(db=mock_db, capacity=capacity, post=post,
                                   activity=activity)


class _StopAtAdmission(BaseException):
    """The model path reached admission: everything past it is today's code."""


@pytest.mark.parametrize("caller", sorted(CALLERS))
class TestExecuteTaskCallers:
    def test_a_script_playbook_reaches_the_runner_and_no_model(self, script, caller):
        result, m = _execute(script, SCRIPT_MSG, **CALLERS[caller])
        assert result.status == "success" and result.response == "ran\n"
        assert script.log == ["backstop" if not CALLERS[caller].get("gate_checked") else "resolve",
                              *(["resolve"] if not CALLERS[caller].get("gate_checked") else []),
                              "runner"]
        m.post.assert_not_awaited()
        m.capacity.acquire.assert_not_awaited()  # admission never ran
        (agent, call, kw), = script.runs
        assert agent == AGENT and call.name == "nightly"
        assert kw["execution_id"] == EID and kw["triggered_by"] == CALLERS[caller]["triggered_by"]
        assert kw["activity_id"] == "act-1"  # the dispatch activity, closed by the terminal

    def test_premise_13_the_slot_is_the_agents_push_slot_never_the_pull_queue(
            self, script, caller):
        """Per caller, also on a pull pilot: the runner is handed the agent's
        own `max_parallel_tasks` and owns its slot unless the caller already
        holds it — nothing about the call is queued for the agent's worker."""
        result, m = _execute(script, SCRIPT_MSG, pilot=True, **CALLERS[caller])
        assert result.status == "success"
        (_a, _c, kw), = script.runs
        assert kw["max_parallel"] == 4
        assert kw["slot_held"] is bool(CALLERS[caller].get("slot_already_held"))
        m.capacity.acquire.assert_not_awaited()
        m.db.enqueue_persistent_task.assert_not_called()

    def test_a_playbook_with_no_script_is_unchanged(self, script, caller):
        result, m = _execute(script, MODEL_MSG, **CALLERS[caller])
        assert result is None  # stopped at admission: today's path
        assert script.runs == [] and "admission" in script.log
        assert script.resolved == [MODEL_MSG]

    def test_a_message_that_calls_no_playbook_costs_no_read(self, script, caller):
        _execute(script, PLAIN_MSG, **CALLERS[caller])
        assert script.resolved == [] and script.runs == []
        assert script.log[-1] == "admission"


def test_the_schedule_name_reaches_the_script_env(script):
    _execute(script, SCRIPT_MSG, **CALLERS["schedule"])
    (_a, _c, kw), = script.runs
    assert kw["schedule_env"] == {"TRINITY_SCHEDULE_NAME": "nightly"}


def test_a_resolver_refusal_ends_the_row_through_fail_refused(monkeypatch):
    from services import script_playbook_service as svc
    seen = []

    async def resolve(agent, message):
        raise svc.ScriptPlaybookRefusal("script_outside_playbook", "../x")

    async def refused(agent, playbook, refusal, *, execution_id, activity_id=None, **_):
        seen.append((agent, playbook, refusal.reason, execution_id))
        return SimpleNamespace(status="failed", execution_id=execution_id)
    monkeypatch.setattr(svc, "resolve", resolve)
    monkeypatch.setattr(svc, "fail_refused", refused)
    s = _Script([])
    result, m = _execute(s, SCRIPT_MSG, **CALLERS["schedule"])
    assert result.status == "failed"
    assert seen == [(AGENT, "nightly", "script_outside_playbook", EID)]
    m.post.assert_not_awaited()
    m.capacity.acquire.assert_not_awaited()


def test_a_resolved_call_goes_through_execute_with_its_controls(monkeypatch):
    """`dispatch` hands a resolved call to `execute()`: the controls run
    before the runner, and a control refusal never reaches it."""
    from services import script_playbook_service as svc
    s = _Script([])
    monkeypatch.setattr(svc, "resolve", s.resolve)
    monkeypatch.setattr(svc, "run", s.run)

    async def controls(agent, call, *, execution_id, current_user=None):
        raise svc.ScriptPlaybookRefusal("script_no_shell", "tier share")
    refused = []

    async def fail_refused(agent, playbook, refusal, *, execution_id, activity_id=None, **_):
        refused.append((refusal.reason, activity_id))
        return SimpleNamespace(status="failed")
    monkeypatch.setattr(svc, "check_controls", controls)
    monkeypatch.setattr(svc, "fail_refused", fail_refused)
    _execute(s, SCRIPT_MSG, **CALLERS["agent"])
    assert s.runs == [] and refused == [("script_no_shell", "act-1")]


# ---------------------------------------------------------------------------
# /chat — push and pull pilot
# ---------------------------------------------------------------------------

def _chat(script, message, *, pull=False, monkeypatch):
    from services import chat_execution_service as ce
    mock_db = MagicMock()
    mock_db.get_max_parallel_tasks.return_value = 4
    mock_db.get_execution_script_run.return_value = {"playbook": "nightly", "terminal": "success"}
    monkeypatch.setattr(ce, "db", mock_db)
    walk = AsyncMock(side_effect=AssertionError("a model process was called"))
    monkeypatch.setattr(ce, "_walk_chat_dispatch", walk)
    monkeypatch.setattr(ce, "build_chat_payload", MagicMock(return_value={}))
    pulled = AsyncMock(return_value={"pulled": True})
    monkeypatch.setattr(ce, "run_pulled_chat_turn", pulled)
    idem = SimpleNamespace(complete=MagicMock(), fail=MagicMock())
    monkeypatch.setattr(ce.idempotency_service, "complete", idem.complete)
    monkeypatch.setattr(ce.idempotency_service, "fail", idem.fail)
    monkeypatch.setattr(ce.activity_service, "complete_activity", AsyncMock())
    monkeypatch.setattr(ce.caller_wake_service, "drain_after_slot_release", MagicMock())
    capacity = None if pull else MagicMock(release=AsyncMock())
    user = SimpleNamespace(id=7, email="u@example.com", username="u")
    out = None
    try:
        out = _await(ce.run_chat_turn(
            name=AGENT, request=SimpleNamespace(message=message), current_user=user,
            x_source_agent=None, triggered_by="mcp", task_execution_id=EID,
            _chat_subscription_id=None, chat_activity_id="chat-act",
            collaboration_activity_id=None, session=SimpleNamespace(id="sess-1"),
            execution=SimpleNamespace(id=EID), queue_result="running", is_queued=False,
            chat_timeout=300, idem="idem-1", capacity=capacity))
    except AssertionError:
        out = "model"
    return out, SimpleNamespace(db=mock_db, walk=walk, pulled=pulled, idem=idem,
                                capacity=capacity)


@pytest.mark.parametrize("pull", [False, True], ids=["push", "pull-pilot"])
class TestChat:
    def test_a_script_playbook_reaches_the_runner_and_no_model(self, script, pull, monkeypatch):
        out, m = _chat(script, SCRIPT_MSG, pull=pull, monkeypatch=monkeypatch)
        assert out["response"] == "ran\n"
        assert out["script_run"] == {"playbook": "nightly", "terminal": "success"}
        assert out["execution"]["task_execution_id"] == EID
        m.walk.assert_not_awaited()
        m.pulled.assert_not_awaited()  # never queued for the agent's worker
        (_a, _c, kw), = script.runs
        assert kw["activity_id"] == "chat-act" and kw["max_parallel"] == 4
        assert kw["slot_held"] is (not pull)  # premise 13: the /chat admission slot
        m.idem.complete.assert_called_once_with("idem-1", EID, out)  # replayable
        (_, kwargs), = m.db.add_chat_message.call_args_list
        assert kwargs["role"] == "assistant" and kwargs["content"] == "ran\n"
        if not pull:
            m.capacity.release.assert_awaited_once_with(AGENT, EID)

    def test_a_playbook_with_no_script_is_unchanged(self, script, pull, monkeypatch):
        out, m = _chat(script, MODEL_MSG, pull=pull, monkeypatch=monkeypatch)
        assert script.runs == []
        if pull:
            assert out == {"pulled": True}
            m.pulled.assert_awaited_once()
        else:
            assert out == "model"
            m.walk.assert_awaited_once()
        m.db.add_chat_message.assert_not_called()


def test_a_failed_script_on_chat_answers_through_the_task_translation(script, monkeypatch):
    from services import chat_execution_service as ce
    from services.execution_envelope import TaskExecutionErrorCode, TaskExecutionResult

    async def refused_run(agent, call, **kw):
        return TaskExecutionResult(execution_id=EID, status="failed", response="",
                                   error="script_no_shell: tier share",
                                   error_code=TaskExecutionErrorCode.TURN_REFUSED)
    from services import script_playbook_service as svc
    monkeypatch.setattr(svc, "run", refused_run)
    with pytest.raises(ce.ChatDispatchError) as e:
        _chat(script, SCRIPT_MSG, monkeypatch=monkeypatch)
    assert e.value.status_code == 403


# ---------------------------------------------------------------------------
# The terminate route
# ---------------------------------------------------------------------------

def _terminate(monkeypatch, *, script_run):
    from services import agent_call_limiter
    from services import chat_execution_service as ce
    from services import script_playbook_service as svc
    mock_db = MagicMock()
    mock_db.get_execution.return_value = SimpleNamespace(agent_name=AGENT, status="running")
    mock_db.get_execution_script_run.return_value = script_run
    monkeypatch.setattr(ce, "db", mock_db)
    monkeypatch.setattr(ce, "_cancel_queued_if_queued", AsyncMock(return_value=None))
    monkeypatch.setattr(ce, "_cancel_pending_retry", AsyncMock(return_value=None))
    monkeypatch.setattr(agent_call_limiter, "cancel_inflight", lambda *a, **k: "calling")
    proxy = AsyncMock(return_value={"status": "terminated", "via": "agent"})
    monkeypatch.setattr(ce, "_proxy_terminate_and_finalize", proxy)
    monkeypatch.setattr(ce, "get_agent_container", lambda n: SimpleNamespace(status="running"))
    term = AsyncMock(return_value=True)
    monkeypatch.setattr(svc, "terminate", term)
    monkeypatch.setattr(ce, "_close_dispatch_activity_cancelled", AsyncMock())
    monkeypatch.setattr(ce, "_record_cancel_event", AsyncMock())
    ended = AsyncMock()
    monkeypatch.setattr(ce, "_audit_terminate_once", ended)
    out = _await(ce.terminate_execution(name=AGENT, execution_id=EID, task_execution_id=EID))
    return out, term, proxy


def test_terminate_reaches_the_script_runner_for_a_script_row(monkeypatch):
    out, term, proxy = _terminate(monkeypatch, script_run={"playbook": "nightly"})
    assert out == {"status": "terminated", "execution_id": EID}
    term.assert_awaited_once_with(AGENT, EID)
    proxy.assert_not_awaited()


def test_terminate_of_a_model_row_is_unchanged(monkeypatch):
    out, term, proxy = _terminate(monkeypatch, script_run=None)
    assert out["via"] == "agent"
    term.assert_not_awaited()
    proxy.assert_awaited_once()


def test_a_running_script_is_not_read_as_parked(monkeypatch, tmp_path):
    """The in-flight entry defaults to `parked`; were it left so, the parked
    arm (earlier on the terminate route) would write CANCELLED and the
    script would run on."""
    from services import agent_call_limiter
    from services import capacity_manager, task_execution_service
    from services import script_playbook_service as svc
    from database import db
    seen = []
    entry = SimpleNamespace(phase="parked")

    @contextlib.asynccontextmanager
    async def track(eid, agent, http_timeout=None):
        yield entry
    monkeypatch.setattr(agent_call_limiter, "track_inflight_dispatch", track)

    def exec_blocking(container, argv, env, cap, *_rest):
        seen.append(entry.phase)
        return svc.RunOutput(0, "", "", False, False, False)
    # #4406: the run reads the client once and refuses without one.
    monkeypatch.setattr(svc.docker_service, "get_docker_client", lambda: MagicMock())
    monkeypatch.setattr(svc, "_exec_blocking", exec_blocking)
    monkeypatch.setattr(svc, "_record_commit", AsyncMock(return_value={}))
    monkeypatch.setattr(svc, "audit_started", AsyncMock())
    monkeypatch.setattr(svc, "audit_finished", AsyncMock())
    monkeypatch.setattr(db, "set_execution_script_run", lambda *a, **k: True)
    monkeypatch.setattr(db, "mark_execution_dispatched", lambda *a, **k: True)
    monkeypatch.setattr(capacity_manager, "get_capacity_manager",
                        lambda: MagicMock(acquire=AsyncMock(), release=AsyncMock()))
    monkeypatch.setattr(task_execution_service, "get_task_execution_service",
                        lambda: MagicMock(apply_result=AsyncMock(return_value=_ok())))
    call = svc.ScriptCall(name="nightly", script="run.sh", path="/x/run.sh",
                          argv=("/x/run.sh",), names=("nightly",))
    _await(svc.run(AGENT, call, execution_id=EID))
    assert seen == ["calling"]


def test_4406_no_exec_when_the_secret_lookup_saw_no_docker_client(monkeypatch):
    """#4406: the secret lookup and the exec use one client read. Were each
    to read get_docker_client() on its own, a reconnect between them would
    give the lookup None (no secrets, nothing redacted) and the exec a live
    client: the script would run with its output unredacted."""
    from services import agent_call_limiter, docker_service
    from services import capacity_manager, task_execution_service
    from services import script_playbook_service as svc
    from database import db
    client = SimpleNamespace(api=MagicMock(), containers=MagicMock())
    reads = iter([None])
    monkeypatch.setattr(docker_service, "get_docker_client", lambda: next(reads, client))
    execs = []

    @contextlib.asynccontextmanager
    async def track(eid, agent, http_timeout=None):
        yield SimpleNamespace(phase="parked")
    monkeypatch.setattr(agent_call_limiter, "track_inflight_dispatch", track)

    def exec_blocking(container, argv, env, cap, secret_values=(), *_rest):
        execs.append(list(secret_values))
        return svc.RunOutput(0, "", "", False, False, False)
    monkeypatch.setattr(svc, "_exec_blocking", exec_blocking)
    monkeypatch.setattr(svc, "_record_commit", AsyncMock(return_value={}))
    monkeypatch.setattr(svc, "audit_started", AsyncMock())
    monkeypatch.setattr(svc, "audit_finished", AsyncMock())
    monkeypatch.setattr(svc, "audit_refused", AsyncMock())
    monkeypatch.setattr(db, "set_execution_script_run", lambda *a, **k: True)
    monkeypatch.setattr(db, "mark_execution_dispatched", lambda *a, **k: True)
    monkeypatch.setattr(capacity_manager, "get_capacity_manager",
                        lambda: MagicMock(acquire=AsyncMock(), release=AsyncMock()))
    applied = AsyncMock(return_value=_ok())
    monkeypatch.setattr(task_execution_service, "get_task_execution_service",
                        lambda: MagicMock(apply_result=applied))
    call = svc.ScriptCall(name="nightly", script="run.sh", path="/x/run.sh",
                          argv=("/x/run.sh",), names=("nightly",))
    _await(svc.run(AGENT, call, execution_id=EID))
    assert execs == []
    envelope = applied.await_args.args[1]
    assert envelope.error.startswith("script_run_unavailable")


# ---------------------------------------------------------------------------
# One terminal stands (ruling 2026-12-08) — over the real schema
# ---------------------------------------------------------------------------

@pytest.fixture
def real(monkeypatch):
    """The real database; `apply_result` reduced to its status CAS (the
    write under test), and the audit sink recorded."""
    from database import db
    from services import script_playbook_service as svc
    from services import task_execution_service
    from db.write_params import ExecutionResult

    class _Svc:
        async def apply_result(self, agent, envelope, *, activity_id=None, release_slot=False,
                               breaker_enabled=False):
            db.update_execution_status(execution_id=envelope.execution_id,
                                       status=envelope.status,
                                       result=ExecutionResult(error=envelope.error,
                                                              response=envelope.response))
            return SimpleNamespace(status=envelope.status)
    monkeypatch.setattr(task_execution_service, "get_task_execution_service", lambda: _Svc())
    actions = []

    async def audit(event_type, action, agent_name, details):
        actions.append((action, details.get("execution_id"), details.get("status")))
        return "evt-1"
    monkeypatch.setattr(svc, "_audit", audit)
    monkeypatch.setattr(svc, "cancel", AsyncMock(return_value=1))
    row = db.create_task_execution(agent_name=AGENT, message=SCRIPT_MSG, triggered_by="schedule")
    db.set_execution_script_run(row.id, {"playbook": "nightly", "script": "run.sh"})
    return SimpleNamespace(db=db, svc=svc, eid=row.id, actions=actions)


def _exit_envelope(eid, status="failed", error="exit 143"):
    from services.execution_envelope import TerminalEnvelope
    return TerminalEnvelope(execution_id=eid, status=status, error=error, metadata={})


def _finished(real):
    return [a for a in real.actions if a[0] == "script_run_finished"]


def _call():
    from services import script_playbook_service as svc
    return svc.ScriptCall(name="nightly", script="run.sh", path="/x/run.sh",
                          argv=("/x/run.sh",), names=("nightly",))


class TestOneTerminal:
    def test_cancel_first_then_the_exit_changes_nothing(self, real):
        assert _await(real.svc.terminate(AGENT, real.eid)) is True
        after_cancel = (real.db.get_execution(real.eid).status,
                        real.db.get_execution_script_run(real.eid))
        result, won = _await(real.svc._settle(AGENT, _exit_envelope(real.eid),
                                              {"playbook": "nightly", "exit_code": 143},
                                              activity_id=None))
        assert won is False and result.status == "cancelled"
        assert (real.db.get_execution(real.eid).status,
                real.db.get_execution_script_run(real.eid)) == after_cancel
        assert after_cancel[0] == "cancelled"
        assert after_cancel[1]["terminal"] == "cancelled"
        assert _finished(real) == [("script_run_finished", real.eid, "cancelled")]

    def test_exit_first_then_the_cancel_changes_nothing(self, real):
        result, won = _await(real.svc._settle(AGENT, _exit_envelope(real.eid, error="exit 3"),
                                              {"playbook": "nightly", "exit_code": 3},
                                              activity_id=None))
        assert won is True
        before = (real.db.get_execution(real.eid).status,
                  real.db.get_execution(real.eid).error,
                  real.db.get_execution_script_run(real.eid))
        assert _await(real.svc.terminate(AGENT, real.eid)) is False
        assert (real.db.get_execution(real.eid).status,
                real.db.get_execution(real.eid).error,
                real.db.get_execution_script_run(real.eid)) == before
        assert before[0] == "failed" and before[2]["terminal"] == "failed"
        assert _finished(real) == []  # _settle alone writes no audit; terminate lost

    def test_through_the_runner_a_late_exit_writes_no_second_finished_row(
            self, real, monkeypatch):
        """The run's own coroutine, cancelled from another worker: its exit
        (143) arrives after the terminate route settled CANCELLED."""
        from services import agent_call_limiter, capacity_manager
        svc = real.svc

        @contextlib.asynccontextmanager
        async def track(eid, agent, http_timeout=None):
            yield None
        monkeypatch.setattr(agent_call_limiter, "track_inflight_dispatch", track)

        def exec_blocking(container, argv, env, cap, *_rest):
            # The terminate lands mid-exec, from a worker with no local flag.
            asyncio.run(svc.terminate(AGENT, real.eid))
            svc._cancelled.discard(real.eid)
            return svc.RunOutput(143, "", "Terminated", False, False, False)
        monkeypatch.setattr(svc, "_exec_blocking", exec_blocking)
        # #4406: the run reads the client once and refuses without one.
        monkeypatch.setattr(svc.docker_service, "get_docker_client", lambda: MagicMock())
        monkeypatch.setattr(svc, "_record_commit", AsyncMock(return_value={}))
        monkeypatch.setattr(svc, "audit_started", AsyncMock())
        monkeypatch.setattr(capacity_manager, "get_capacity_manager",
                            lambda: MagicMock(acquire=AsyncMock(), release=AsyncMock()))
        out = _await(svc.run(AGENT, _call(), execution_id=real.eid))
        assert out.status == "cancelled"
        assert real.db.get_execution(real.eid).status == "cancelled"
        assert real.db.get_execution_script_run(real.eid)["terminal"] == "cancelled"
        assert _finished(real) == [("script_run_finished", real.eid, "cancelled")]

    @pytest.mark.parametrize("lead", ["-", "_"])
    def test_an_execution_id_starting_with_dash_or_underscore_runs_and_cancels(
            self, real, monkeypatch, lead):
        """Execution ids are `token_urlsafe(16)`: about one in 32 starts with
        `-` or `_`. Such a run is a real run — the runner and the cancel take
        it like any other (the flaky late-exit test was this, not a race)."""
        import secrets
        from db.schedules import _common
        monkeypatch.setattr(_common.ScheduleCommonMixin, "_generate_id",
                            staticmethod(lambda: lead + secrets.token_urlsafe(16)[1:]))
        row = real.db.create_task_execution(agent_name=AGENT, message=SCRIPT_MSG,
                                            triggered_by="schedule")
        assert row.id.startswith(lead)
        real.db.set_execution_script_run(row.id, {"playbook": "nightly", "script": "run.sh"})
        self.test_through_the_runner_a_late_exit_writes_no_second_finished_row(
            SimpleNamespace(db=real.db, svc=real.svc, eid=row.id, actions=real.actions),
            monkeypatch)

    def test_a_refusal_after_a_terminal_writes_nothing(self, real):
        assert _await(real.svc.terminate(AGENT, real.eid)) is True
        _await(real.svc.fail_refused(AGENT, "nightly", real.svc.ScriptPlaybookRefusal(
            "script_capacity", "x"), execution_id=real.eid))
        assert real.db.get_execution(real.eid).status == "cancelled"
        assert [a for a in real.actions if a[0] == "script_run_refused"] == []

    def test_the_claim_is_one_atomic_write_on_the_real_table(self, real):
        db = real.db
        assert db.set_execution_script_run(real.eid, {"terminal": "success"},
                                           claim_terminal=True) is True
        assert db.set_execution_script_run(real.eid, {"terminal": "cancelled"},
                                           claim_terminal=True) is False
        assert db.get_execution_script_run(real.eid) == {"terminal": "success"}

    def test_a_row_another_writer_ended_cannot_be_claimed(self, real):
        from db.write_params import ExecutionResult
        real.db.update_execution_status(execution_id=real.eid, status="failed",
                                        result=ExecutionResult(error="watchdog"))
        assert real.db.set_execution_script_run(real.eid, {"terminal": "cancelled"},
                                                claim_terminal=True) is False

    def test_a_claim_must_name_its_terminal(self, real):
        with pytest.raises(ValueError):
            real.db.set_execution_script_run(real.eid, {"playbook": "x"}, claim_terminal=True)


# ---------------------------------------------------------------------------
# The runner permit and a cancelled request (review V1)
# ---------------------------------------------------------------------------

class TestPermitUnderCancel:
    def test_a_run_cancelled_while_the_pool_is_built_holds_no_permit(self, monkeypatch):
        """The task running `run()` is cancelled while it waits on the one
        thread hop before the permit (the settings read that builds the
        pool). The thread finishes after the cancel; afterwards the agent
        holds no run and the pool has every permit."""
        import threading
        from services import capacity_manager
        from services import script_playbook_service as svc

        monkeypatch.setattr(svc, "_run_pool", None)
        monkeypatch.setattr(svc, "_run_workers", None)
        monkeypatch.setattr(svc, "_agent_runs", {})
        monkeypatch.setattr(svc, "_pool_size", lambda: 8)
        monkeypatch.setattr(capacity_manager, "get_capacity_manager",
                            lambda: MagicMock(acquire=AsyncMock(), release=AsyncMock()))
        monkeypatch.setattr(svc, "_record_commit",
                            AsyncMock(side_effect=AssertionError("set-up ran past the cancel")))
        entered, gate = threading.Event(), threading.Event()
        real_ensure = svc._ensure_pool

        def ensure_pool():
            if threading.current_thread() is not threading.main_thread():
                entered.set()
                gate.wait(5)
            return real_ensure()
        monkeypatch.setattr(svc, "_ensure_pool", ensure_pool)

        async def scenario():
            task = asyncio.ensure_future(svc.run(AGENT, _call(), execution_id=EID))
            while not entered.is_set():
                await asyncio.sleep(0.005)
            task.cancel()
            await asyncio.sleep(0.01)
            gate.set()
            with pytest.raises(asyncio.CancelledError):
                await task
            await asyncio.get_running_loop().shutdown_default_executor()

        _await(scenario())
        assert svc._agent_runs == {}
        assert svc._run_workers._value == 8


# ---------------------------------------------------------------------------
# expected_form — the caller states the form it built the message for
# ---------------------------------------------------------------------------

def _refusals(monkeypatch):
    from services import script_playbook_service as svc
    seen = []

    async def refused(agent, playbook, refusal, *, execution_id, activity_id=None, **_):
        seen.append((playbook, refusal.reason, execution_id))
        return SimpleNamespace(status="failed", execution_id=execution_id)
    monkeypatch.setattr(svc, "fail_refused", refused)
    return seen


class TestExpectedForm:
    def test_said_script_found_model_is_refused_before_any_model_turn(self, script, monkeypatch):
        seen = _refusals(monkeypatch)
        result, m = _execute(script, MODEL_MSG, expected_form="script", **CALLERS["agent"])
        assert result.status == "failed"
        assert seen == [("notes", "script_form_mismatch", EID)]
        assert "admission" not in script.log and script.runs == []
        m.post.assert_not_awaited()

    def test_said_model_found_script_is_refused_before_the_script_runs(self, script, monkeypatch):
        seen = _refusals(monkeypatch)
        result, m = _execute(script, SCRIPT_MSG, expected_form="model", **CALLERS["agent"])
        assert result.status == "failed"
        assert seen == [("nightly", "script_form_mismatch", EID)]
        assert script.runs == [] and "admission" not in script.log
        m.post.assert_not_awaited()

    def test_a_matching_form_runs_as_today(self, script, monkeypatch):
        seen = _refusals(monkeypatch)
        result, _m = _execute(script, SCRIPT_MSG, expected_form="script", **CALLERS["agent"])
        assert result.status == "success" and len(script.runs) == 1
        result, _m = _execute(script, MODEL_MSG, expected_form="model", **CALLERS["agent"])
        assert result is None and "admission" in script.log
        assert seen == []

    def test_absent_changes_nothing(self, script, monkeypatch):
        seen = _refusals(monkeypatch)
        result, _m = _execute(script, SCRIPT_MSG, **CALLERS["agent"])
        assert result.status == "success" and len(script.runs) == 1
        result, _m = _execute(script, MODEL_MSG, **CALLERS["agent"])
        assert result is None and script.log[-1] == "admission"
        assert seen == []


class TestFormInvalid:
    """P2r: an ``expected_form`` that is neither ``script`` nor ``model`` is
    refused before anything is read or run (never treated as absent)."""

    @pytest.mark.parametrize("form", ["Script", "scirpt", "", "MODEL", 1])
    @pytest.mark.parametrize("msg", [SCRIPT_MSG, MODEL_MSG, PLAIN_MSG])
    def test_an_unknown_form_is_refused_before_anything_runs(self, script, monkeypatch, form, msg):
        seen = _refusals(monkeypatch)
        result, m = _execute(script, msg, expected_form=form, **CALLERS["agent"])
        assert result.status == "failed"
        assert [s[1] for s in seen] == ["script_form_mismatch"]
        assert script.resolved == [] and script.runs == [] and "admission" not in script.log
        m.post.assert_not_awaited()


class TestFormUnreadable:
    """A container the door cannot read (stopped, gone) is "cannot tell", never
    the other form: with a stated form the row ends ``script_form_unreadable``
    and nothing runs; a playbook folder whose SKILL.md is gone is the same for
    a stated ``script``. Without the argument every caller gets today's answer.
    Drives the real `resolve` (only Docker and the file read are stubbed)."""

    def _door(self, monkeypatch, state="running", skill_md=None):
        from services import script_playbook_service as svc
        seen = _refusals(monkeypatch)
        monkeypatch.setattr(svc.docker_service, "agent_container_state", lambda _a: state)

        async def read(_c, _f):
            return skill_md
        monkeypatch.setattr(svc, "_read_skill_md", read)
        return svc, seen

    @pytest.mark.parametrize("state", ["stopped", "missing"])
    @pytest.mark.parametrize("form", ["script", "model"])
    def test_a_stopped_or_gone_container_is_refused_by_its_own_name(self, monkeypatch, state, form):
        svc, seen = self._door(monkeypatch, state=state)
        result = _await(svc.dispatch(AGENT, SCRIPT_MSG, execution_id=EID, expected_form=form))
        assert result.status == "failed"
        assert seen == [("nightly", "script_form_unreadable", EID)]

    def test_a_gone_skill_md_with_a_stated_script_form_is_cannot_tell(self, monkeypatch):
        svc, seen = self._door(monkeypatch, skill_md=None)
        result = _await(svc.dispatch(AGENT, SCRIPT_MSG, execution_id=EID, expected_form="script"))
        assert result.status == "failed" and seen == [("nightly", "script_form_unreadable", EID)]

    def test_a_gone_skill_md_with_a_stated_model_form_goes_on_as_today(self, monkeypatch):
        svc, seen = self._door(monkeypatch, skill_md=None)
        assert _await(svc.dispatch(AGENT, MODEL_MSG, execution_id=EID, expected_form="model")) is None
        assert seen == []

    @pytest.mark.parametrize("state,skill_md", [("stopped", None), ("missing", None), ("running", None)])
    def test_without_a_stated_form_nothing_changes(self, monkeypatch, state, skill_md):
        svc, seen = self._door(monkeypatch, state=state, skill_md=skill_md)
        assert _await(svc.dispatch(AGENT, SCRIPT_MSG, execution_id=EID)) is None
        assert seen == []

    def test_the_name_is_in_the_refusal_list(self):
        from services import script_playbook_service as svc
        assert "script_form_unreadable" in svc.REFUSAL_REASONS
