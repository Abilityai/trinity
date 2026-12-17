"""abilityai/trinity#4891 — work for a stopped agent is refused up front.

Found in the owner-over-MCP walk of 2026-12-03. Four ways of giving an agent
work (chat, schedule trigger, fan-out, loop) disagreed about a stopped agent:
chat refused with a bare "Agent is not running", the other three accepted the
work and then failed it with `HTTP error: ConnectError`. Rulings (trinity-pm):

* every path that starts work refuses a stopped agent before anything is
  recorded, in one sentence that names the agent and the next step
  (`start_agent`), the same on every path;
* an agent its owner stopped is not `critical` in health;
* a timed-out sync call's answer carries the execution id;
* list rows of failed runs carry the short reason.

The routers are driven over HTTP with a real minted bearer on the real schema
(`tests/db_harness.py`), the shape `test_2973_depth_new_roots.py` uses. Only
Docker (the container lookup), the scheduler hop, the agent dispatch and the
loop's background turn are doubles.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.append(str(_REPO))

from db_harness import count as _count, db_backend, run as _hrun  # noqa: E402,F401

import routers.chat as _CHAT  # noqa: E402
import routers.fan_out as _FANOUT  # noqa: E402
import routers.loops as _LOOPS  # noqa: E402
import routers.schedules as _SCHED  # noqa: E402
import services.chat_execution_service as _CE  # noqa: E402
import services.dispatch_admission_service as _DISPATCH  # noqa: E402
import services.docker_service as _DOCKER  # noqa: E402
import services.loop_service as _LOOPSVC  # noqa: E402
from database import db  # noqa: E402
from db.write_params import TaskExecutionFields  # noqa: E402
from db_models import ScheduleCreate, UserCreate  # noqa: E402
import services.agent_run_state as _RS  # noqa: E402
from services.agent_run_state import not_running_detail, starting_detail  # noqa: E402
from services.chat_signals import ChatDispatchError  # noqa: E402

pytestmark = pytest.mark.unit

OWNER = "sa-owner"
A = "sa-agent"


# ---------------------------------------------------------------------------
# the one sentence
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", ["exited", "created", "dead"])
def test_the_refusal_names_the_agent_its_state_and_start_agent(status):
    text = not_running_detail("agent-a", status)
    assert "'agent-a'" in text
    assert "stopped" in text
    assert "start_agent" in text
    # One sentence: no full stop before the end.
    assert text.endswith(".") and text.count(". ") == 0
    # The readiness classifier and every existing reader match this prefix.
    assert text.startswith("Agent is not running")


def test_a_paused_agent_is_named_paused_not_stopped():
    text = not_running_detail("agent-a", "paused")
    assert "paused" in text and "stopped" not in text


# ---------------------------------------------------------------------------
# fixtures: real routers over HTTP
# ---------------------------------------------------------------------------


class _Container:
    def __init__(self, status, state_error=""):
        self.status = status
        self.attrs = {"State": {"Error": state_error}}


class _FakeRedis:
    """The three calls the "being started" marker makes, over a dict."""

    def __init__(self):
        self.data = {}
        self.ttl = {}

    def incr(self, key):
        self.data[key] = int(self.data.get(key, 0)) + 1
        return self.data[key]

    def decr(self, key):
        self.data[key] = int(self.data.get(key, 0)) - 1
        return self.data[key]

    def expire(self, key, seconds):
        self.ttl[key] = seconds

    def delete(self, key):
        self.data.pop(key, None)

    def get(self, key):
        value = self.data.get(key)
        return None if value is None else str(value)


@pytest.fixture(autouse=True)
def redis(monkeypatch):
    import redis_breaker_util

    fake = _FakeRedis()
    monkeypatch.setattr(redis_breaker_util, "get_breaker_redis", lambda: fake)
    return fake


@pytest.fixture
def world(db_backend, monkeypatch):
    db.create_user(UserCreate(username=OWNER, role="operator", email="sa-owner@example.com"))
    db.register_agent_owner(A, OWNER)

    capacity = SimpleNamespace(
        acquire=AsyncMock(return_value=SimpleNamespace(state="admitted", queue_position=None))
    )
    monkeypatch.setattr(_DISPATCH, "get_capacity_manager", lambda: capacity)
    monkeypatch.setattr(_DISPATCH, "dispatch_breaker_active", lambda _n: False)
    dispatch_async = AsyncMock(return_value={"status": "accepted"})
    dispatch_sync = AsyncMock(return_value={"status": "success"})
    monkeypatch.setattr(_CE, "_dispatch_async", dispatch_async)
    monkeypatch.setattr(_CE, "_dispatch_sync", dispatch_sync)

    state = SimpleNamespace(status="exited", error="", gone=False)
    lookup = lambda _n: None if state.gone else _Container(state.status, state.error)  # noqa: E731
    # Chat reads the container itself; every other path goes through the
    # docker_service lookup the shared gate uses.
    monkeypatch.setattr(_CHAT, "get_agent_container", lookup)
    monkeypatch.setattr(_DOCKER, "get_agent_container", lookup)

    spawned = []

    def _spawn(coro):
        spawned.append(coro)
        coro.close()

    monkeypatch.setattr(_LOOPSVC, "_spawn", _spawn)
    return SimpleNamespace(state=state, spawned=spawned,
                           dispatch_async=dispatch_async, dispatch_sync=dispatch_sync)


@pytest.fixture
def client(world):
    app = FastAPI()
    app.include_router(_LOOPS.agent_router)
    app.include_router(_SCHED.router)
    app.include_router(_CHAT.router)
    app.include_router(_FANOUT.router)
    return TestClient(app)


class _SchedulerHop:
    def __init__(self):
        self.posts = []

    def __call__(self, *a, **kw):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, json=None, timeout=None):
        self.posts.append(json)
        return SimpleNamespace(
            status_code=200,
            json=lambda: {"execution_id": "ex-1", "schedule_name": "s", "agent_name": A},
            text="",
        )


@pytest.fixture
def hop(world, monkeypatch):
    fake = _SchedulerHop()
    monkeypatch.setattr(_SCHED.httpx, "AsyncClient", fake)
    return fake


def _bearer() -> dict:
    return {"Authorization": f"Bearer {db.create_agent_mcp_api_key(A, OWNER).api_key}"}


def _schedule() -> str:
    return db.create_schedule(
        A, OWNER, ScheduleCreate(name="nightly", cron_expression="0 3 * * *", message="run")
    ).id


def _assert_refused(resp):
    assert resp.status_code == 503, resp.text
    assert resp.json()["detail"] == not_running_detail(A, "exited")


# ---------------------------------------------------------------------------
# every path that starts work answers the same refusal, and records nothing
# ---------------------------------------------------------------------------


def test_chat_refuses_a_stopped_agent_naming_start_agent(client, world):
    resp = client.post(f"/api/agents/{A}/chat", json={"message": "ping"}, headers=_bearer())
    _assert_refused(resp)
    assert _count("schedule_executions") == 0


def test_task_refuses_a_stopped_agent_naming_start_agent(client, world):
    resp = client.post(f"/api/agents/{A}/task", json={"message": "ping", "async_mode": True},
                       headers=_bearer())
    _assert_refused(resp)
    world.dispatch_async.assert_not_called()
    assert _count("schedule_executions") == 0


def test_schedule_trigger_refuses_a_stopped_agent_before_the_scheduler_hop(client, hop):
    resp = client.post(f"/api/agents/{A}/schedules/{_schedule()}/trigger", headers=_bearer())
    _assert_refused(resp)
    assert hop.posts == []


def test_loop_start_refuses_a_stopped_agent_and_records_no_loop(client, world):
    resp = client.post(f"/api/agents/{A}/loops", json={"message": "go", "max_runs": 3},
                       headers=_bearer())
    _assert_refused(resp)
    assert _count("agent_loops") == 0
    assert _count("schedule_executions") == 0
    assert world.spawned == []


def test_fan_out_refuses_a_stopped_agent_and_dispatches_nothing(client, world, monkeypatch):
    service = MagicMock()
    service.execute = AsyncMock()
    service.execute_async = AsyncMock()
    monkeypatch.setattr(_FANOUT, "get_fan_out_service", lambda: service)
    resp = client.post(
        f"/api/agents/{A}/fan-out",
        json={"agent": "self", "tasks": [{"id": "t1", "message": "m"}], "async_mode": True},
        headers={**_bearer(), "Idempotency-Key": "fo-1"},
    )
    _assert_refused(resp)
    service.execute.assert_not_called()
    service.execute_async.assert_not_called()
    assert _count("idempotency_keys") == 0
    assert _count("schedule_executions") == 0


def test_a_running_agent_is_not_refused(client, world, hop):
    world.state.status = "running"
    resp = client.post(f"/api/agents/{A}/schedules/{_schedule()}/trigger", headers=_bearer())
    assert resp.status_code == 200, resp.text
    assert len(hop.posts) == 1
    resp = client.post(f"/api/agents/{A}/loops", json={"message": "go", "max_runs": 3},
                       headers=_bearer())
    assert resp.status_code == 202, resp.text


def test_docker_unreadable_does_not_refuse(client, world, hop, monkeypatch):
    """No container read (Docker down, a blip) is not proof the agent is
    stopped: the gate stays out of the way rather than refusing work on a
    running fleet."""
    monkeypatch.setattr(_DOCKER, "get_agent_container", lambda _n: None)
    resp = client.post(f"/api/agents/{A}/schedules/{_schedule()}/trigger", headers=_bearer())
    assert resp.status_code == 200, resp.text


# ---------------------------------------------------------------------------
# a timed-out sync /task names its execution
# ---------------------------------------------------------------------------


def test_a_timed_out_sync_task_answer_carries_the_execution_id():
    result = SimpleNamespace(
        status="failed",
        error="Task execution timed out after 5 seconds",
        error_code=None,
        execution_id="exec-4891",
    )
    with patch.object(_CE, "idempotency_service"):
        with pytest.raises(ChatDispatchError) as exc:
            _CE._map_task_failure(A, result, idem=MagicMock())
    assert exc.value.status_code == 504
    assert "exec-4891" in exc.value.detail
    # Existing readers match the timeout by this phrase.
    assert "timed out" in exc.value.detail


# ---------------------------------------------------------------------------
# list rows of failed runs carry the short reason
# ---------------------------------------------------------------------------


def test_execution_list_rows_carry_a_short_error_for_failed_runs(client, world):
    failed = db.create_task_execution(agent_name=A, message="one", triggered_by="mcp").id
    long_reason = "HTTP error: ConnectError\n" + ("trace line\n" * 400)
    _hrun("UPDATE schedule_executions SET status='failed', error=:e WHERE id=:i",
          e=long_reason, i=failed)
    ok = db.create_task_execution(agent_name=A, message="two", triggered_by="mcp").id
    _hrun("UPDATE schedule_executions SET status='success' WHERE id=:i", i=ok)

    resp = client.get(f"/api/agents/{A}/executions", headers=_bearer())
    assert resp.status_code == 200, resp.text
    rows = {r["id"]: r for r in resp.json()}
    assert rows[failed]["error"] == "HTTP error: ConnectError"
    assert rows[ok]["error"] is None


def test_a_long_single_line_error_is_cut_short(client, world):
    failed = db.create_task_execution(agent_name=A, message="one", triggered_by="mcp").id
    _hrun("UPDATE schedule_executions SET status='failed', error=:e WHERE id=:i",
          e="x" * 5000, i=failed)
    resp = client.get(f"/api/agents/{A}/executions", headers=_bearer())
    (row,) = resp.json()
    assert len(row["error"]) <= 200
    assert row["error"].endswith("…")


# ---------------------------------------------------------------------------
# health: an owner's stop is `stopped`, not `critical`
# ---------------------------------------------------------------------------

_STUBBED = ["database", "services.agent_auth", "services.docker_service", "services.docker_utils"]


def _load_monitoring_service():
    """Standalone load (the #762 pattern `test_1439_clone_status_health.py`
    uses). The stubs go in through a MonkeyPatch context, which puts every
    sys.modules entry back on exit (tests/lint_sys_modules.py)."""
    fake_db = types.ModuleType("database")
    fake_db.db = MagicMock()
    fake_auth = types.ModuleType("services.agent_auth")
    fake_auth.agent_httpx_client = MagicMock()
    stubs = {
        "database": fake_db,
        "services.agent_auth": fake_auth,
        "services.docker_service": types.ModuleType("services.docker_service"),
        "services.docker_utils": types.ModuleType("services.docker_utils"),
    }
    assert set(stubs) == set(_STUBBED)
    with pytest.MonkeyPatch.context() as mp:
        for name, module in stubs.items():
            mp.setitem(sys.modules, name, module)
        spec = importlib.util.spec_from_file_location(
            "monitoring_service_4891_under_test",
            str(_BACKEND / "services" / "monitoring_service.py"),
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod


_MS = _load_monitoring_service()


def _health_inputs(container_status, *, restart_policy="unless-stopped", oom=False,
                   exit_code=143, state_error=None, starting=False):
    from db_models import BusinessHealthCheck, DockerHealthCheck, NetworkHealthCheck

    now = "2026-12-03T00:00:00Z"
    docker = DockerHealthCheck(agent_name="x", container_status=container_status,
                               restart_policy=restart_policy, oom_killed=oom,
                               exit_code=exit_code, state_error=state_error,
                               starting=starting, checked_at=now)
    network = NetworkHealthCheck(agent_name="x", reachable=False, error="ConnectError",
                                 checked_at=now)
    business = BusinessHealthCheck(agent_name="x", status="healthy", checked_at=now)
    return docker, network, business


def test_an_owner_stopped_agent_is_stopped_not_critical():
    status, issues = _MS.aggregate_health(*_health_inputs("exited"))
    assert status == "stopped"
    assert any("start_agent" in i for i in issues)


def test_a_never_started_container_is_stopped():
    status, _ = _MS.aggregate_health(*_health_inputs("created", restart_policy=None))
    assert status == "stopped"


@pytest.mark.parametrize(
    "container_status,restart_policy,oom",
    [
        # No restart policy that would have brought a crash back: an exited
        # container may have crashed, so it stays critical.
        ("exited", "no", False),
        ("exited", None, False),
        ("exited", "on-failure", False),
        # Killed for memory is a crash whatever the policy.
        ("exited", "unless-stopped", True),
        ("not_found", "unless-stopped", False),
        ("dead", "unless-stopped", False),
    ],
)
def test_a_crash_still_reads_critical(container_status, restart_policy, oom):
    status, _ = _MS.aggregate_health(
        *_health_inputs(container_status, restart_policy=restart_policy, oom=oom))
    assert status == "critical"


def test_check_docker_health_reads_the_restart_policy():
    container = SimpleNamespace(
        status="exited",
        attrs={"State": {"ExitCode": 143, "OOMKilled": False}, "RestartCount": 0,
               "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}}},
        stats=MagicMock(side_effect=RuntimeError("stopped")),
    )
    client = SimpleNamespace(containers=SimpleNamespace(get=lambda _n: container))
    with patch.object(_MS.docker_service, "get_docker_client", lambda: client), \
            patch.object(_MS, "_is_starting", lambda _n: False):
        check = _MS.check_docker_health("x")
    assert check.restart_policy == "unless-stopped"
    status, _ = _MS.aggregate_health(*(check,) + _health_inputs("exited")[1:])
    assert status == "stopped"


def test_fleet_summary_counts_stopped_in_its_own_bucket():
    from db_models import FleetHealthSummary

    assert FleetHealthSummary().stopped == 0
    import routers.monitoring as _MON
    from db_models import AgentHealthSummary

    summary = _MON._count_statuses([AgentHealthSummary(name="x", status="stopped")])
    assert (summary.stopped, summary.critical, summary.unknown) == (1, 0, 0)


# ---------------------------------------------------------------------------
# validation run uxc89V_UODM_Da7wO9Xh_w (2): being started is not stopped
# ---------------------------------------------------------------------------


def _assert_starting(resp):
    assert resp.status_code == 503, resp.text
    detail = resp.json()["detail"]
    assert detail == starting_detail(A)
    assert "start_agent" not in detail and "stopped" not in detail
    assert resp.headers.get("retry-after") == str(_RS.RETRY_AFTER_SECONDS)


def _post_every_path(client, monkeypatch):
    """One request per start path; returns {path: response}."""
    service = MagicMock()
    service.execute = AsyncMock()
    service.execute_async = AsyncMock()
    monkeypatch.setattr(_FANOUT, "get_fan_out_service", lambda: service)
    sid = _schedule()
    return {
        "chat": client.post(f"/api/agents/{A}/chat", json={"message": "p"}, headers=_bearer()),
        "task": client.post(f"/api/agents/{A}/task", json={"message": "p", "async_mode": True},
                            headers=_bearer()),
        "trigger": client.post(f"/api/agents/{A}/schedules/{sid}/trigger", headers=_bearer()),
        "loop": client.post(f"/api/agents/{A}/loops", json={"message": "go", "max_runs": 3},
                            headers=_bearer()),
        "fan_out": client.post(
            f"/api/agents/{A}/fan-out",
            json={"agent": "self", "tasks": [{"id": "t1", "message": "m"}], "async_mode": True},
            headers=_bearer()),
    }


def test_a_restarting_agent_is_told_to_retry_not_to_start_it(client, world, hop, monkeypatch):
    world.state.status = "restarting"
    for path, resp in _post_every_path(client, monkeypatch).items():
        _assert_starting(resp)
    assert hop.posts == []
    assert _count("agent_loops") == 0
    assert _count("schedule_executions") == 0


def test_the_stop_then_remove_window_of_a_recreate_is_not_stopped(client, world, hop, redis,
                                                                  monkeypatch):
    """Mid-recreate the old container is `exited` — exactly what an owner's
    stop looks like to Docker. The start path's marker is what tells them apart."""
    world.state.status = "exited"
    _RS.mark_starting(A)
    for path, resp in _post_every_path(client, monkeypatch).items():
        _assert_starting(resp)
    _RS.clear_starting(A)
    # The marker gone, the same container is a stop again.
    _assert_refused(client.post(f"/api/agents/{A}/loops", json={"message": "go", "max_runs": 3},
                                headers=_bearer()))


def test_a_created_replacement_is_being_started(client, world, hop, monkeypatch):
    world.state.status = "created"
    for path, resp in _post_every_path(client, monkeypatch).items():
        _assert_starting(resp)


def test_a_created_container_whose_start_failed_is_stopped(client, world, hop):
    world.state.status = "created"
    world.state.error = "driver failed programming external connectivity: port is already allocated"
    resp = client.post(f"/api/agents/{A}/loops", json={"message": "go", "max_runs": 3},
                       headers=_bearer())
    assert resp.status_code == 503
    assert "start_agent" in resp.json()["detail"]


def test_no_container_mid_recreate_is_being_started(client, world, hop, redis):
    """The remove->create gap: no container at all, but a start is running."""
    world.state.gone = True
    _RS.mark_starting(A)
    resp = client.post(f"/api/agents/{A}/schedules/{_schedule()}/trigger", headers=_bearer())
    _assert_starting(resp)
    assert hop.posts == []


def test_no_container_and_no_start_keeps_its_old_behaviour(client, world, hop):
    world.state.gone = True
    resp = client.post(f"/api/agents/{A}/schedules/{_schedule()}/trigger", headers=_bearer())
    assert resp.status_code == 200, resp.text


@pytest.mark.parametrize(
    "status,error,starting,expected",
    [
        ("running", "", False, _RS.RUNNING),
        ("running", "", True, _RS.RUNNING),
        ("restarting", "", False, _RS.STARTING),
        ("exited", "", True, _RS.STARTING),
        ("created", "", False, _RS.STARTING),
        ("created", "OCI runtime create failed", False, _RS.STOPPED),
        ("exited", "", False, _RS.STOPPED),
        ("dead", "", False, _RS.STOPPED),
        (None, "", True, _RS.STARTING),
        (None, "", False, _RS.UNKNOWN),
    ],
)
def test_run_state_classification(redis, monkeypatch, status, error, starting, expected):
    container = None if status is None else _Container(status, error)
    monkeypatch.setattr(_DOCKER, "get_agent_container", lambda _n: container)
    if starting:
        _RS.mark_starting("x")
    assert _RS.run_state("x").state == expected


def test_the_marker_survives_a_nested_start_and_clears_after_the_last(redis):
    seen = []

    @_RS.marks_starting
    async def inner(agent_name):
        seen.append(("inner", _RS.is_starting(agent_name)))

    @_RS.marks_starting
    async def outer(agent_name):
        await inner(agent_name)
        seen.append(("outer-after-inner", _RS.is_starting(agent_name)))

    asyncio.run(outer("x"))
    assert seen == [("inner", True), ("outer-after-inner", True)]
    assert _RS.is_starting("x") is False
    assert redis.ttl == {"agent_starting:x": _RS.STARTING_TTL_SECONDS}


def test_the_marker_clears_when_the_start_raises(redis):
    @_RS.marks_starting
    async def boom(agent_name):
        raise RuntimeError("no")

    with pytest.raises(RuntimeError):
        asyncio.run(boom(agent_name="x"))
    assert _RS.is_starting("x") is False


def test_redis_unreadable_reads_as_not_starting(monkeypatch):
    import redis_breaker_util

    monkeypatch.setattr(redis_breaker_util, "get_breaker_redis", lambda: None)
    _RS.mark_starting("x")
    assert _RS.is_starting("x") is False


class _Seen(Exception):
    pass


def _record_marker_then_stop(seen, name):
    def _probe(*_a, **_k):
        seen.append(_RS.is_starting(name))
        raise _Seen()
    return _probe


def test_start_restart_and_both_recreates_hold_the_marker(redis, monkeypatch):
    """The production wiring: each lifecycle start path is decorated, so the
    marker is set while its body runs and gone after."""
    from services.agent_service import lifecycle

    seen = []
    monkeypatch.setattr(lifecycle, "get_agent_container", _record_marker_then_stop(seen, A))
    with pytest.raises(_Seen):
        asyncio.run(lifecycle.start_agent_internal(A))
    with pytest.raises(_Seen):
        asyncio.run(lifecycle.restart_agent_internal(A))

    monkeypatch.setattr(lifecycle, "is_system_agent_name", _record_marker_then_stop(seen, A))
    with pytest.raises(_Seen):
        asyncio.run(lifecycle.recreate_missing_container(A))

    class _Old:
        @property
        def status(self):
            seen.append(_RS.is_starting(A))
            raise _Seen()

    with pytest.raises(_Seen):
        asyncio.run(lifecycle.recreate_container_with_updated_config(A, _Old(), OWNER))

    assert seen == [True, True, True, True]
    assert _RS.is_starting(A) is False


def test_internal_run_state_answers_the_shared_verdict(redis, monkeypatch):
    import routers.internal as _INTERNAL

    monkeypatch.setattr(_DOCKER, "get_agent_container", lambda _n: _Container("exited"))
    body = asyncio.run(_INTERNAL.internal_agent_run_state("x"))
    assert body == {"agent_name": "x", "state": "stopped",
                    "detail": not_running_detail("x", "exited")}
    _RS.mark_starting("x")
    assert asyncio.run(_INTERNAL.internal_agent_run_state("x"))["state"] == "starting"


# ---------------------------------------------------------------------------
# validation run (3): health reads stopped only for a deliberate stop
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("exit_code", [0, 137, 143])
def test_a_stop_exit_code_under_a_restarting_policy_is_stopped(exit_code):
    status, _ = _MS.aggregate_health(*_health_inputs("exited", exit_code=exit_code))
    assert status == "stopped"


def test_a_failed_docker_restart_stays_critical():
    """Docker's own restart attempt failed: it leaves the container `exited`,
    stops retrying, and records why in State.Error."""
    status, _ = _MS.aggregate_health(*_health_inputs(
        "exited", exit_code=128,
        state_error="driver failed programming external connectivity: port is already allocated"))
    assert status == "critical"


@pytest.mark.parametrize("exit_code", [1, 2, 126, 127, 139, None])
def test_a_crash_exit_code_stays_critical(exit_code):
    status, _ = _MS.aggregate_health(*_health_inputs("exited", exit_code=exit_code))
    assert status == "critical"


def test_a_created_container_whose_start_failed_stays_critical():
    status, _ = _MS.aggregate_health(*_health_inputs(
        "created", restart_policy=None, exit_code=0, state_error="OCI runtime create failed"))
    assert status == "critical"


@pytest.mark.parametrize("container_status", ["exited", "created", "not_found"])
def test_mid_start_health_is_not_stopped_and_not_critical(container_status):
    status, issues = _MS.aggregate_health(*_health_inputs(
        container_status, exit_code=0, starting=True))
    assert status == "unknown"
    assert issues == ["Agent is being started"]


def test_a_start_docker_refused_is_critical_even_mid_start():
    status, _ = _MS.aggregate_health(*_health_inputs(
        "created", starting=True, state_error="OCI runtime create failed"))
    assert status == "critical"


def test_check_docker_health_reads_state_error_and_the_marker():
    container = SimpleNamespace(
        status="exited",
        attrs={"State": {"ExitCode": 128, "OOMKilled": False, "Error": "port is already allocated"},
               "RestartCount": 3, "HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}}},
        stats=MagicMock(side_effect=RuntimeError("stopped")),
    )
    client = SimpleNamespace(containers=SimpleNamespace(get=lambda _n: container))
    with patch.object(_MS.docker_service, "get_docker_client", lambda: client), \
            patch.object(_MS, "_is_starting", lambda _n: True):
        check = _MS.check_docker_health("x")
    assert check.state_error == "port is already allocated"
    assert check.starting is True
    status, _ = _MS.aggregate_health(*(check,) + _health_inputs("exited")[1:])
    assert status == "critical"
