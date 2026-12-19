"""Business health honours MonitoringConfig.stuck_execution_threshold.

`check_business_health` compared execution start times against a hard-coded
30 minutes, so raising `stuck_execution_threshold` (e.g. for 60-minute runs)
had no effect: agents were still marked degraded at 30 minutes.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import types
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")

_BACKEND = Path(__file__).resolve().parent.parent.parent / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

pytestmark = pytest.mark.unit


def _stub_module(name: str, **attrs) -> types.ModuleType:
    mod = types.ModuleType(name)
    for k, v in attrs.items():
        setattr(mod, k, v)
    return mod


def _started(minutes_ago: float) -> str:
    when = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return when.isoformat().replace("+00:00", "Z")


class _Response:
    def __init__(self, payload):
        self.status_code = 200
        self._payload = payload

    def json(self):
        return self._payload


class _FakeAgentClient:
    def __init__(self, executions):
        self._executions = executions

    async def get(self, url):
        if url.endswith("/health"):
            return _Response({"runtime_available": True})
        if url.endswith("/api/chat/session"):
            return _Response({"context_used": 0, "context_max": 200000})
        if url.endswith("/api/executions/running"):
            return _Response({"executions": self._executions})
        raise AssertionError(f"unexpected agent URL {url}")


@pytest.fixture
def monitoring_service(monkeypatch):
    fake_docker = _stub_module("docker")
    fake_docker.from_env = MagicMock(side_effect=Exception("stubbed"))
    monkeypatch.setitem(sys.modules, "docker", fake_docker)

    fake_db_module = _stub_module("database")
    fake_db_module.db = MagicMock()
    monkeypatch.setitem(sys.modules, "database", fake_db_module)

    monkeypatch.setitem(
        sys.modules,
        "services.docker_service",
        _stub_module(
            "services.docker_service",
            docker_client=None,
            get_agent_container=MagicMock(return_value=None),
            list_all_agents_fast=MagicMock(return_value=[]),
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "services.docker_utils",
        _stub_module("services.docker_utils", container_exec_run=AsyncMock()),
    )

    class _ClosedCircuit:
        def __init__(self, agent_name):
            self.state = "closed"

    monkeypatch.setitem(
        sys.modules,
        "services.agent_client",
        _stub_module("services.agent_client", CircuitState=_ClosedCircuit),
    )

    spec = importlib.util.spec_from_file_location(
        "monitoring_service_under_test_stuck_threshold",
        str(_BACKEND / "services" / "monitoring_service.py"),
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(
        sys.modules, "monitoring_service_under_test_stuck_threshold", module
    )
    spec.loader.exec_module(module)
    return module


def _serve_executions(monkeypatch, module, executions):
    @asynccontextmanager
    async def fake_client(agent_name, timeout=None):
        yield _FakeAgentClient(executions)

    monkeypatch.setattr(module, "agent_httpx_client", fake_client)


def _business(module, *args):
    return asyncio.run(module.check_business_health("agent-x", 1.0, *args))


def test_running_45_min_is_not_stuck_when_threshold_is_3600(monitoring_service, monkeypatch):
    """a 45 min run is healthy under a 60 min threshold."""
    _serve_executions(monkeypatch, monitoring_service, [{"started_at": _started(45)}])

    result = _business(monitoring_service, 3600)

    assert result.active_execution_count == 1
    assert result.stuck_execution_count == 0
    assert result.status == "healthy"


def test_running_61_min_is_stuck_when_threshold_is_3600(monitoring_service, monkeypatch):
    """a 61 min run is still flagged under a 60 min threshold."""
    _serve_executions(monkeypatch, monitoring_service, [{"started_at": _started(61)}])

    result = _business(monitoring_service, 3600)

    assert result.stuck_execution_count == 1
    assert result.status == "degraded"


def test_default_threshold_still_flags_31_min(monitoring_service, monkeypatch):
    """with no argument the 30 min behaviour is unchanged."""
    _serve_executions(
        monkeypatch,
        monitoring_service,
        [{"started_at": _started(31)}, {"started_at": _started(10)}],
    )

    result = _business(monitoring_service)

    assert result.active_execution_count == 2
    assert result.stuck_execution_count == 1
    assert result.status == "degraded"


def test_perform_health_check_passes_configured_threshold(monitoring_service, monkeypatch):
    """perform_health_check hands config.stuck_execution_threshold on."""
    from db_models import (
        AgentHealthStatus,
        DockerHealthCheck,
        MonitoringConfig,
        NetworkHealthCheck,
    )

    module = monitoring_service
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    _serve_executions(monkeypatch, module, [{"started_at": _started(45)}])

    async def fake_network(name, _timeout):
        return NetworkHealthCheck(
            agent_name=name, reachable=True, latency_ms=1.0, checked_at=now
        )

    seen = {"received": []}
    real_business = module.check_business_health

    async def spy_business(*args, **kwargs):
        seen["received"].append(kwargs.get("stuck_threshold_s", args[2:3] and args[2]))
        result = await real_business(*args, **kwargs)
        seen["result"] = result
        return result

    monkeypatch.setattr(module, "check_network_health", fake_network)
    monkeypatch.setattr(module, "check_business_health", spy_business)
    monkeypatch.setattr(
        module,
        "check_docker_health",
        lambda name: DockerHealthCheck(
            agent_name=name, container_status="running", checked_at=now
        ),
    )
    monkeypatch.setattr(
        module, "aggregate_health", lambda *_a, **_k: (AgentHealthStatus.HEALTHY, [])
    )

    def run(threshold):
        config = MonitoringConfig(stuck_execution_threshold=threshold)
        asyncio.run(
            module.perform_health_check("agent-x", store_results=False, config=config)
        )
        return seen["result"]

    assert run(3600).stuck_execution_count == 0
    assert run(1800).stuck_execution_count == 1
    assert seen["received"] == [3600, 1800]
