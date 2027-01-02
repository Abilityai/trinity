"""#5389 — an OpenCode run's record says what the run used.

Three values were wrong on the run and schedule pages of an OpenCode agent:

* the model: the schedule's saved Claude model, although the run used the
  agent's own (the row is stamped at INSERT and was never corrected);
* the context: over 100%, because OpenCode reports its cache tokens summed over
  the steps of the turn and the backend read them as one window's use;
* the cost: a run with no reported cost was summed as 0 and read as free.

Claude Code, Codex and Gemini CLI keep what they record, which every test here
pins beside the OpenCode case.

Harness: the real OpenCode stream parser, the real terminal writers
(`TaskExecutionService.apply_result`, `pull_coordination_service.
apply_task_result`, the chat finalizers, the timeout backfill) over the unit
database (`db_harness`: SQLite, PostgreSQL when TEST_POSTGRES_URL is set), and
the real route handlers.

Modules under test: src/backend/services/opencode_run_record.py,
src/backend/services/execution_classification.py, src/backend/db/schedules/,
src/backend/routers/schedules.py,
docker/base-image/agent_server/services/opencode_runtime.py.
"""
from __future__ import annotations

import asyncio
import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from db_harness import (  # noqa: E402
    db_backend,  # noqa: F401 - the parametrized backend fixture
    run as _sql,
    seed_agent,
    seed_execution,
    seed_schedule,
    seed_user,
)
from unit._write_params import flat_kwargs
from unit.test_2328_per_task_max_turns_wire import AGENT as WIRE_AGENT
from unit.test_2328_per_task_max_turns_wire import EXEC as WIRE_EXEC
from unit.test_2328_per_task_max_turns_wire import _wire, chat_layer  # noqa: F401

from agent_server.services.opencode_runtime import OpenCodeRuntime, parse_opencode_jsonl

pytestmark = pytest.mark.unit

AGENT = "agent-5389"
SID = "sid-5389"
PIN = "claude-sonnet-5-5"          # what the schedule was saved with
LEVEL = "included-large"           # what the run used
OTHERS = ("claude-code", "codex", "gemini-cli")

# One turn of six model calls. Every call re-sends the session, so each reads
# most of it from the cache: the calls' cached input adds up to 426,227 tokens,
# while the last call, the window's real use, holds 91,300.
_STEPS = [(900, 44_000), (700, 62_000), (800, 71_000), (600, 78_000), (500, 81_227), (1_300, 90_000)]
_LAST_CALL = sum(_STEPS[-1])
_SUMMED_CACHE = sum(cached for _, cached in _STEPS)


def _stream(cost=0):
    lines = []
    for fresh, cached in _STEPS:
        lines += [
            {"type": "step_start", "sessionID": "ses_5389"},
            {"type": "text", "part": {"type": "text", "text": "done"}},
            {"type": "step_finish", "part": {
                "type": "step-finish", "cost": cost, "reason": "stop",
                "tokens": {"input": fresh, "output": 40, "reasoning": 0,
                           "cache": {"read": cached, "write": 0}}}},
        ]
    return [json.dumps(line) for line in lines]


def _opencode_metadata(model=LEVEL, **over) -> dict:
    """The metadata the agent sends back for that turn on a managed source."""
    _, _, metadata, _, _ = parse_opencode_jsonl(_stream(), model, unpriced=True)
    return {**metadata.model_dump(), **over}


def test_the_stream_is_the_reported_case():
    """The fixture reproduces the issue: the old reading is 213% of 200K."""
    assert _SUMMED_CACHE == 426_227
    meta = _opencode_metadata()
    assert meta["cache_read_tokens"] == _SUMMED_CACHE
    assert meta["input_tokens"] == _LAST_CALL
    assert meta["cost_usd"] is None


# --------------------------------------------------------------------------- #
# A database with one agent per runtime
# --------------------------------------------------------------------------- #
@pytest.fixture
def ops(db_backend):  # noqa: F811
    seed_user(1, "owner", "user")
    from db.agents import AgentOperations
    from db.schedules import ScheduleOperations
    from db.users import UserOperations

    user_ops = UserOperations()
    return ScheduleOperations(user_ops, AgentOperations(user_ops))


def _agent(runtime, name=AGENT, model=None):
    seed_agent(name)
    _sql("UPDATE agent_ownership SET runtime = :r, runtime_model = :m WHERE agent_name = :a",
         r=runtime, m=model, a=name)


def _ago(hours=0.1) -> str:
    when = datetime.now(timezone.utc) - timedelta(hours=hours)
    return when.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _run(exec_id, *, agent=AGENT, status="success", cost=None, **columns):
    seed_execution(SID, agent_name=agent, exec_id=exec_id, started_at=_ago(),
                   status=status, cost=cost)
    for column, value in columns.items():
        _sql(f"UPDATE schedule_executions SET {column} = :v WHERE id = :i", v=value, i=exec_id)
    return exec_id


def _db(ops):
    """The facade the writers use, with the calls this test reads being real."""
    db = MagicMock()
    for name in ("update_execution_status", "get_execution", "backfill_failed_execution_evidence",
                 "set_run_model", "stamp_model_used_if_null"):
        if hasattr(ops, name):
            setattr(db, name, getattr(ops, name))
    db.get_recorded_runtime = ops._agent_ops.get_recorded_runtime
    return db


def _apply(ops, envelope_kw, agent=AGENT):
    from services import task_execution_service as tes

    with (
        patch.object(tes, "db", _db(ops)),
        patch.object(tes, "get_capacity_manager", return_value=MagicMock(release=AsyncMock())),
        patch.object(tes, "activity_service", MagicMock(complete_activity=AsyncMock())),
        patch.object(tes, "_record_dispatch_terminal", AsyncMock()),
        patch.object(tes, "_spawn_bg", lambda coro: coro.close()),
        patch.object(tes.event_dispatch_service, "spawn_task_terminal_event", MagicMock()),
        patch.object(tes.channel_completion_report, "spawn_completion_report", MagicMock()),
        patch.object(tes, "schedule_tier_alerts",
                     MagicMock(run_restriction_by_id=lambda *a: (None, None))),
    ):
        return asyncio.run(tes.TaskExecutionService().apply_result(
            agent, tes.TerminalEnvelope(**envelope_kw), activity_id=None,
            breaker_enabled=False, release_slot=False))


def _envelope(status, metadata, exec_id="run-1"):
    return dict(execution_id=exec_id, status=status, response="done", error="it stopped",
                metadata=metadata)


# --------------------------------------------------------------------------- #
# The terminal write: push, pull, chat, timeout
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("status", ["success", "failed"])
def test_a_finished_run_records_its_model_and_one_windows_use(ops, status):
    _agent("opencode")
    _run("run-1", status="running", model_used=PIN)
    result = _apply(ops, _envelope(status, _opencode_metadata()))
    row = ops.get_execution("run-1")
    assert row.status == status
    assert row.model_used == LEVEL
    assert (row.context_used, row.context_max) == (_LAST_CALL, 200_000)
    assert (result.context_used, result.context_max) == (_LAST_CALL, 200_000)
    assert row.cost is None


@pytest.mark.parametrize("status", ["success", "failed"])
@pytest.mark.parametrize("runtime", [*OTHERS, None])
def test_another_runtimes_run_records_what_it_did_before(ops, runtime, status):
    """Cache tokens win over input tokens, and the model stays as stamped,
    whatever the runtime named. `None`: no runtime on record."""
    _agent(runtime)
    _run("run-1", status="running", model_used=PIN)
    _apply(ops, _envelope(status, {
        "input_tokens": 12, "cache_read_tokens": 30_000, "cache_creation_tokens": 500,
        "context_window": 1_000_000, "model_name": "claude-sonnet-5-5-20261101", "cost_usd": 0.2}))
    row = ops.get_execution("run-1")
    assert row.model_used == PIN
    assert (row.context_used, row.context_max, row.cost) == (30_500, 1_000_000, 0.2)


@pytest.mark.parametrize("status", ["success", "failed"])
def test_use_beyond_the_assumed_window_leaves_the_window_unknown(ops, status):
    """200K is what the agent assumes for a model it does not know. A call that
    held more proves that wrong: the use is kept and no window is claimed."""
    _agent("opencode")
    _run("run-1", status="running")
    _apply(ops, _envelope(status, _opencode_metadata(input_tokens=240_000)))
    row = ops.get_execution("run-1")
    assert (row.context_used, row.context_max) == (240_000, None)


def test_a_turn_that_counted_nothing_records_no_use(ops):
    _agent("opencode")
    _run("run-1", status="running", model_used=PIN)
    _apply(ops, _envelope("success", {"cache_read_tokens": 426_227, "context_window": 200_000}))
    row = ops.get_execution("run-1")
    assert row.context_used is None
    assert row.model_used == PIN          # nothing reported, nothing rewritten


def test_a_script_run_keeps_no_model(ops):
    """A script playbook ran no model (#1512), whatever the metadata says."""
    _agent("opencode")
    _run("run-1", status="running", script_run='{"script": "x"}')
    _apply(ops, _envelope("success", _opencode_metadata()))
    assert ops.get_execution("run-1").model_used is None


def _pull(ops, runtime, status, metadata, tokens=999):
    import services.pull_coordination_service as pcs

    _agent(runtime)
    _run("run-1", status="running", model_used=PIN, claim_token="tok")
    with patch.object(pcs, "db", _db(ops)), \
         patch.object(pcs, "schedule_tier_alerts", MagicMock(run_restriction=lambda *a: (None, None))), \
         patch.object(pcs, "_spawn_post_turn_delivery", MagicMock()), \
         patch.object(pcs, "_spawn_breaker_verdict", MagicMock()):
        out = pcs.apply_task_result("run-1", "tok", status=status, content="done",
                                    tokens=tokens, metadata=metadata)
    assert out.kind == "applied"
    return ops.get_execution("run-1")


@pytest.mark.parametrize("status", ["success", "failed"])
@pytest.mark.parametrize("runtime,want", [
    ("opencode", (_LAST_CALL, 200_000, LEVEL)),
    ("claude-code", (_SUMMED_CACHE, 200_000, PIN)),
])
def test_a_pulled_run_records_the_same(ops, runtime, want, status):
    row = _pull(ops, runtime, status, _opencode_metadata())
    assert (row.context_used, row.context_max, row.model_used) == want


@pytest.mark.parametrize("runtime,used", [("opencode", None), ("claude-code", 150_000)])
def test_a_pulled_run_that_counted_nothing_does_not_take_the_workers_total(ops, runtime, used):
    """The worker's `tokens` is a total of the turn, not a window's use."""
    row = _pull(ops, runtime, "success", {"context_window": 200_000}, tokens=150_000)
    assert (row.context_used, row.context_max) == (used, 200_000)


@pytest.mark.parametrize("runtime,want", [
    ("opencode", (_LAST_CALL, 200_000)), ("codex", (_SUMMED_CACHE, 200_000))])
def test_a_timed_out_runs_backfill_records_the_same(ops, runtime, want):
    import database
    from services import timeout_salvage

    _agent(runtime)
    _run("run-1", status="failed")
    with patch.object(database, "db", _db(ops)):
        assert timeout_salvage._fill_row("run-1", {"metadata": _opencode_metadata()}, AGENT) is True
    row = ops.get_execution("run-1")
    assert (row.context_used, row.context_max) == want


def _chat_db(runtime):
    db = MagicMock()
    db.add_chat_message.return_value = MagicMock(id="m-1")
    db.get_execution.return_value = None
    db.get_recorded_runtime.return_value = (runtime, "")
    return db


@pytest.mark.parametrize("runtime,model", [("opencode", LEVEL), ("claude-code", None)])
def test_a_chat_turn_records_the_model_it_ran_on(runtime, model):
    from services import chat_execution_service as ces

    resp = MagicMock()
    resp.json.return_value = {
        "response": "done", "execution_log": [], "metadata": _opencode_metadata(),
        "session": {"context_tokens": _LAST_CALL, "context_window": 200_000}}
    db = _chat_db(runtime)
    with (patch.object(ces, "db", db), patch.object(ces, "get_staged_values", lambda: []),
          patch.object(ces, "activity_service", MagicMock(complete_activity=AsyncMock())),
          patch.object(ces.idempotency_service, "complete", lambda *a, **k: None)):
        asyncio.run(ces._finalize_chat_success(
            name=AGENT, response=resp, start_time=datetime.utcnow(), session=MagicMock(id="s"),
            current_user=MagicMock(id=1, email="u@example.com", username="u"),
            chat_activity_id="ca", collaboration_activity_id=None, task_execution_id="run-1",
            _chat_subscription_id=None, execution=MagicMock(id="q-1"), queue_result="done",
            is_queued=False, idem="idem-1"))
    kw = flat_kwargs(db.update_execution_status.call_args)
    assert kw["model_used"] == model
    assert (kw["context_used"], kw["context_max"]) == (_LAST_CALL, 200_000)


@pytest.mark.parametrize("runtime,want", [
    ("opencode", (_LAST_CALL, 200_000, LEVEL)), ("claude-code", (_SUMMED_CACHE, 200_000, None))])
def test_a_failed_chat_turn_records_the_same(runtime, want):
    from services import chat_execution_service as ces

    request = httpx.Request("POST", "http://agent:8000/api/chat")
    err = httpx.HTTPStatusError("502", request=request, response=httpx.Response(
        502, json={"detail": {"message": "no result", "metadata": _opencode_metadata()}}, request=request))
    db = _chat_db(runtime)
    with (patch.object(ces, "db", db), patch.object(ces, "get_staged_values", lambda: []),
          patch.object(ces, "activity_service", MagicMock(complete_activity=AsyncMock())),
          patch.object(ces, "_apply_sub003_autoswitch", AsyncMock())):
        asyncio.run(ces._finalize_http_failure(
            name=AGENT, e=err, task_execution_id="run-1", chat_activity_id="ca",
            collaboration_activity_id=None))
    kw = flat_kwargs(db.update_execution_status.call_args)
    assert (kw["context_used"], kw["context_max"], kw["model_used"]) == want


# --------------------------------------------------------------------------- #
# Dispatch: the row names the model the turn is sent with, not the saved one
# --------------------------------------------------------------------------- #
class _Source:
    """A managed model source: a saved model runs at the agent's own level."""

    def agent_env(self, agent_name, runtime):
        return None

    def is_managed(self, agent_name):
        return agent_name in (AGENT, WIRE_AGENT)

    def resolve_model(self, agent_name, requested, *, stored, owner_tier):
        return requested if requested in (LEVEL, "included-small") else LEVEL

    def on_other_choice(self, agent_name):
        pass


@pytest.fixture
def source():
    import services.model_source_provider as msp

    msp.clear_provider()
    msp.register_provider(_Source())
    with patch.object(msp, "check_turn", AsyncMock()):
        yield
    msp.clear_provider()


@pytest.mark.parametrize("runtime,pin,written", [
    ("opencode", PIN, [(WIRE_EXEC, LEVEL)]),
    ("opencode", "included-small", []),        # runs as saved: nothing to correct
    ("claude-code", PIN, []),
])
def test_dispatch_corrects_the_saved_model_on_the_row(chat_layer, source, runtime, pin, written):  # noqa: F811
    svc = chat_layer.get_task_execution_service()
    seams = type(svc).execute_task.__globals__
    with _wire(chat_layer) as payloads, \
         patch.dict(seams, {"_resolve_agent_runtime": lambda name: runtime}):
        asyncio.run(svc.execute_task(agent_name=WIRE_AGENT, message="weekly recon",
                                     triggered_by="schedule", model=pin, execution_id=WIRE_EXEC))
        calls = [c.args for c in seams["db"].set_run_model.call_args_list]
    assert payloads[0]["model"] == (pin if pin == "included-small" else LEVEL)
    assert calls == written


def _dispatch_saved_pin(svc, **kwargs):
    return svc.execute_task(agent_name=WIRE_AGENT, message="weekly recon", triggered_by="schedule",
                            model=PIN, execution_id=WIRE_EXEC, **kwargs)


@pytest.mark.parametrize("error", [None, RuntimeError("database is locked")])
def test_the_correction_runs_off_the_loop_before_the_turn_and_never_fails_it(
        chat_layer, source, error):  # noqa: F811
    svc = chat_layer.get_task_execution_service()
    seams = type(svc).execute_task.__globals__
    seen = []
    with _wire(chat_layer) as payloads, \
         patch.dict(seams, {"_resolve_agent_runtime": lambda name: "opencode"}):
        def write(*args):
            seen.append((threading.current_thread() is threading.main_thread(), len(payloads),
                         seams["db"].update_execution_status.called))
            if error:
                raise error
        seams["db"].set_run_model.side_effect = write
        result = asyncio.run(_dispatch_saved_pin(svc))
    assert seen == [(False, 0, False)]      # in a thread; nothing sent, nothing finished
    assert len(payloads) == 1
    assert result.status == "success"


def test_a_cancel_during_the_correction_releases_the_callers_slot(chat_layer, source):  # noqa: F811
    svc = chat_layer.get_task_execution_service()
    seams = type(svc).execute_task.__globals__
    writing, finish = threading.Event(), threading.Event()

    def write(*args):
        writing.set()
        finish.wait(5)

    async def cancel_mid_write():
        turn = asyncio.create_task(_dispatch_saved_pin(svc, slot_already_held=True))
        try:
            while not writing.is_set():
                assert not turn.done()
                await asyncio.sleep(0.01)
            turn.cancel()
            with pytest.raises(asyncio.CancelledError):
                await turn
        finally:
            finish.set()

    with _wire(chat_layer) as payloads, \
         patch.dict(seams, {"_resolve_agent_runtime": lambda name: "opencode"}):
        seams["db"].set_run_model.side_effect = write
        asyncio.run(asyncio.wait_for(cancel_mid_write(), 20))
        released = seams["get_capacity_manager"]().release
    assert payloads == []
    released.assert_awaited_once_with(WIRE_AGENT, WIRE_EXEC)


def test_the_corrected_model_replaces_the_saved_one(ops):
    _agent("opencode")
    _run("run-1", status="running", model_used=PIN)
    _run("run-2", status="running", script_run='{"script": "x"}')
    assert ops.set_run_model("run-1", LEVEL) is True
    assert ops.get_execution("run-1").model_used == LEVEL
    assert ops.set_run_model("run-2", LEVEL) is False      # no model ran
    assert ops.get_execution("run-2").model_used is None


# --------------------------------------------------------------------------- #
# The agent: what a turn that named no model reports, and the window
# --------------------------------------------------------------------------- #
def test_a_turn_that_names_no_model_reports_the_agents_own(monkeypatch):
    monkeypatch.setenv("AGENT_RUNTIME_MODEL", "openrouter/google/gemini-3-pro")
    runtime = OpenCodeRuntime()
    assert runtime.reported_model(None, managed=False) == "openrouter/google/gemini-3-pro"
    assert runtime.reported_model("ollama/gemma4:12b", managed=False) == "ollama/gemma4:12b"
    assert runtime.reported_model("managed/included-large", managed=True) == "included-large"


@pytest.mark.parametrize("model,window", [
    ("openrouter/google/gemini-3-pro", 1_000_000),
    ("openrouter/openai/gpt-5.6-sol", 1_050_000),
    ("openrouter/anthropic/claude-sonnet-5", 200_000),
    ("anthropic/claude-sonnet-5", 200_000),
    ("ollama/gemma4:12b", 200_000),
])
def test_the_window_is_the_models_own_through_an_aggregator(model, window):
    assert OpenCodeRuntime().get_context_window(model) == window


# --------------------------------------------------------------------------- #
# Cost: a total says when runs reported none
# --------------------------------------------------------------------------- #
def _finished_runs_without_cost(agent=AGENT):
    seed_schedule(SID, agent_name=agent)
    _run(f"{agent}-ok", agent=agent)
    _run(f"{agent}-bad", agent=agent, status="failed")
    _run(f"{agent}-stopped", agent=agent, status="cancelled")
    _run(f"{agent}-live", agent=agent, status="running")
    _run(f"{agent}-skipped", agent=agent, status="skipped")
    _run(f"{agent}-script", agent=agent, script_run='{"script": "x"}')
    _run(f"{agent}-priced", agent=agent, cost=0.0)


@pytest.mark.parametrize("runtime,missing", [("opencode", 3), *[(r, 0) for r in OTHERS], (None, 0)])
def test_every_total_counts_the_runs_that_reported_no_cost(ops, runtime, missing):
    """Three of the seven: finished, ran a model, reported no cost. A run still
    going, a skipped one and a script run are not missing a cost, and a
    reported 0 is a cost."""
    _agent(runtime)
    _finished_runs_without_cost()
    dual = ops.get_all_agents_execution_stats_dual()[0]
    single = ops.get_all_agents_execution_stats(24)[0]
    fleet = ops.get_fleet_execution_stats(None, 24)
    analytics = ops.get_schedule_analytics(SID, 24, agent_name=AGENT)
    assert dual["cost_unreported_count"] == missing
    assert single["cost_unreported_count"] == missing
    assert fleet["cost_unreported_count"] == missing
    assert fleet["deleted_agent_cost_unreported_count"] == 0
    assert analytics["cost"] == {"total": 0.0, "unreported_count": missing}
    assert sum(day["cost_unreported_count"] for day in analytics["timeline"]) == missing


def test_a_deleted_agents_runs_are_counted_in_their_own_line(ops):
    _agent("opencode")
    _finished_runs_without_cost()
    _sql("UPDATE agent_ownership SET deleted_at = :d WHERE agent_name = :a", d=_ago(), a=AGENT)
    fleet = ops.get_fleet_execution_stats(None, 24)
    assert fleet["cost_unreported_count"] == 3
    assert fleet["deleted_agent_cost_unreported_count"] == 3


def test_the_totals_reach_the_caller_through_the_response_models():
    from models import FleetExecutionStats, ScheduleAnalyticsResponse

    fleet = FleetExecutionStats(total=1, success_count=1, failed_count=0, running_count=0,
                                queued_count=0, total_cost=0, success_rate=100, hours=24,
                                cost_unreported_count=1, deleted_agent_cost_unreported_count=1)
    assert fleet.model_dump()["cost_unreported_count"] == 1
    assert fleet.model_dump()["deleted_agent_cost_unreported_count"] == 1
    analytics = ScheduleAnalyticsResponse(
        window_hours=24, total_executions=1, success_count=1, failed_count=0, cancelled_count=0,
        duration_ms={"p50": None, "p95": None, "p99": None},
        cost={"total": 0, "unreported_count": 1}, tool_calls={"top": [], "total_calls": 0},
        timeline=[{"date": "2027-01-01", "success": 1, "failed": 0, "cost": 0,
                   "cost_unreported_count": 1}]).model_dump()
    assert analytics["cost"]["unreported_count"] == 1
    assert analytics["timeline"][0]["cost_unreported_count"] == 1


# --------------------------------------------------------------------------- #
# The reads: each run row, and rows recorded before this change
# --------------------------------------------------------------------------- #
def _reads(ops, monkeypatch):
    """Every route that lists or opens a run, as the agent's owner."""
    import routers.executions as fleet_routes
    import routers.schedules as routes

    db = MagicMock()
    for name in ("get_schedule_executions", "get_agent_executions_summary", "get_execution",
                 "get_schedule", "get_fleet_executions", "get_opencode_run_gaps"):
        if hasattr(ops, name):
            setattr(db, name, getattr(ops, name))
    monkeypatch.setattr(routes, "db", db)
    monkeypatch.setattr(routes, "viewer_row_scope", lambda *a: None)
    monkeypatch.setattr(routes, "acting_person_view",
                        lambda *a: SimpleNamespace(workspace_email=None, scheduled_runs_for=None))
    monkeypatch.setattr(routes, "acting_turn_reach", lambda *a: None)
    monkeypatch.setattr(routes, "own_dispatch_reach", lambda *a: None)
    monkeypatch.setattr(routes, "names_its_own_running_turn", lambda *a: False)
    monkeypatch.setattr(routes.skill_gate_map_service, "self_approved_flags", lambda *a: {})
    monkeypatch.setattr(routes.execution_attribution, "annotate", lambda *a: {})
    monkeypatch.setattr(fleet_routes, "db", db)
    monkeypatch.setattr(fleet_routes, "accessible_agent_names", lambda *a: None)
    monkeypatch.setattr(fleet_routes, "acting_person_agents", lambda user, names: names)
    monkeypatch.setattr(fleet_routes, "viewer_own_rows", lambda *a: (None, None))
    user = MagicMock()

    async def read(exec_id):
        listed = await routes.get_schedule_executions(AGENT, SID, 50, user)
        tasks = await routes.get_agent_executions(AGENT, 50, user)
        opened = await routes.get_execution(AGENT, exec_id, user)
        fleet = await fleet_routes.list_fleet_executions(None, None, 24, None, None, 50, 0, user)
        by_id = lambda rows: next(  # noqa: E731
            r if isinstance(r, dict) else r.model_dump() for r in rows
            if (r["id"] if isinstance(r, dict) else r.id) == exec_id)
        return {"schedule": by_id(listed), "tasks": by_id(tasks),
                "detail": opened.model_dump(), "fleet": by_id(fleet)}
    return lambda exec_id: asyncio.run(read(exec_id))


@pytest.mark.parametrize("runtime,unreported", [("opencode", True), *[(r, False) for r in OTHERS]])
def test_each_run_says_when_it_reported_no_cost(ops, monkeypatch, runtime, unreported):
    _agent(runtime)
    _finished_runs_without_cost()
    read = _reads(ops, monkeypatch)
    for surface, row in read(f"{AGENT}-ok").items():
        assert row["cost"] is None, surface
        if surface != "fleet":                    # that list prints only a reported cost
            assert row["cost_unreported"] is unreported, surface
    for surface, row in read(f"{AGENT}-live").items():     # not yet: no total counts it
        assert bool(row.get("cost_unreported")) is (unreported and surface != "fleet"), surface
    for quiet in ("skipped", "script", "priced"):
        for surface, row in read(f"{AGENT}-{quiet}").items():
            assert not row.get("cost_unreported"), (quiet, surface)


@pytest.mark.parametrize("runtime,used,window,shown", [
    ("opencode", 426_227, 200_000, (None, None)),      # a sum over steps: no window's use
    ("opencode", 91_300, 200_000, (91_300, 200_000)),
    ("opencode", 200_000, 200_000, (200_000, 200_000)),
    ("opencode", 240_000, None, (240_000, None)),      # recorded with no window
    ("claude-code", 426_227, 200_000, (426_227, 200_000)),
    ("codex", 426_227, 200_000, (426_227, 200_000)),
])
def test_an_impossible_use_recorded_earlier_is_answered_as_unknown(
        ops, monkeypatch, runtime, used, window, shown):
    _agent(runtime)
    seed_schedule(SID, agent_name=AGENT)
    _run("old", cost=0.1, context_used=used, context_max=window)
    for surface, row in _reads(ops, monkeypatch)("old").items():
        assert (row["context_used"], row["context_max"]) == shown, surface


# --------------------------------------------------------------------------- #
# The schedule: which model its runs use
# --------------------------------------------------------------------------- #
def _run_model(pin, runtime, *, recorded_model="", default=None):
    from services import opencode_run_record as rec

    db = MagicMock()
    db.get_recorded_runtime.return_value = (runtime, recorded_model) if runtime else None
    settings = SimpleNamespace(get_platform_default_model=lambda runtime=None: default)
    return rec.schedule_run_model(db, AGENT, pin, settings=settings)


def test_a_schedule_names_the_model_its_runs_use(source):
    assert _run_model(PIN, "opencode") == (LEVEL, "agent")         # the saved one is not used
    assert _run_model("included-small", "opencode") == ("included-small", "schedule")
    assert _run_model(None, "opencode") == (LEVEL, "agent")


def test_a_schedule_off_a_managed_source_names_its_own_or_the_agents_model():
    import services.model_source_provider as msp

    msp.clear_provider()
    assert _run_model("ollama/gemma4:12b", "opencode") == ("ollama/gemma4:12b", "schedule")
    # A model OpenCode refuses is still what the run is sent with: it fails by that name.
    assert _run_model(PIN, "opencode") == (PIN, "schedule")
    assert _run_model(None, "opencode", default="openrouter/a/b") == ("openrouter/a/b", "agent")
    assert _run_model(None, "opencode", recorded_model="ollama/x") == ("ollama/x", "agent")
    assert _run_model(None, "opencode") == (None, "agent")


@pytest.mark.parametrize("runtime", [*OTHERS, None])
def test_another_runtimes_schedule_is_not_answered_for(source, runtime):
    assert _run_model(PIN, runtime) == (None, None)
    assert _run_model(None, runtime) == (None, None)


def test_a_source_that_refuses_the_saved_model_leaves_it_named(source, monkeypatch):
    import services.model_source_provider as msp
    from services.model_catalog import InvalidModelError

    def refuse(*a, **k):
        raise InvalidModelError("no")
    monkeypatch.setattr(msp._provider.__class__, "resolve_model", refuse)
    assert _run_model(PIN, "opencode") == (PIN, "schedule")
    assert _run_model(None, "opencode") == (None, "agent")


# --------------------------------------------------------------------------- #
# The schedule routes: the response names the model its runs use
# --------------------------------------------------------------------------- #
def _schedule_routes(runtime, saved):
    """The real list and get routes, with a real JWT, on an agent whose runtime
    is on record, over one schedule saved with ``saved``. The #4281 harness."""
    import uuid

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from database import db
    from db_models import ScheduleCreate, UserCreate
    from dependencies import create_access_token
    from routers import schedules as schedules_router

    username = f"p5389-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(UserCreate(username=username, email=username, role="creator", password="x"))
    agent = f"a5389-{uuid.uuid4().hex[:8]}"
    db.register_agent_owner(agent, username)
    db.set_recorded_runtime(agent, runtime, "")
    sid = db.create_schedule(agent, username, ScheduleCreate(
        name=f"brief-{uuid.uuid4().hex[:8]}", cron_expression="0 9 * * 1",
        message="Weekly brief", timezone="UTC", model=saved)).id
    app = FastAPI()
    app.include_router(schedules_router.router)
    client = TestClient(app)
    headers = {"Authorization": f"Bearer {create_access_token({'sub': username})}"}

    def read():
        listed = client.get(f"/api/agents/{agent}/schedules", headers=headers)
        opened = client.get(f"/api/agents/{agent}/schedules/{sid}", headers=headers)
        assert listed.status_code == opened.status_code == 200, (listed.text, opened.text)
        row = next(r for r in listed.json() if r["id"] == sid)
        return {surface: (body["run_model"], body["run_model_source"])
                for surface, body in (("list", row), ("get", opened.json()))}
    return read


@pytest.mark.parametrize("runtime,saved,answered", [
    ("opencode", PIN, (LEVEL, "agent")),                      # the reported case
    ("opencode", "included-small", ("included-small", "schedule")),
    ("opencode", None, (LEVEL, "agent")),
    *[(r, PIN, (None, None)) for r in OTHERS],
])
def test_the_schedule_routes_answer_the_model_the_runs_use(source, monkeypatch, runtime, saved, answered):
    """The wiring `schedule_run_model` → `_schedule_response` → the response:
    an OpenCode schedule's row names the agent's model, not the saved Claude one."""
    monkeypatch.setattr(_Source, "is_managed", lambda self, agent_name: True)
    read = _schedule_routes(runtime, saved)
    assert read() == {"list": answered, "get": answered}
