"""`POST /api/internal/agents/{name}/restart` (abilityai/trinity#5450).

An operator with host access and no admin login restarts one agent inside the
running backend, where the model-source provider is registered. Driven through
the real internal router, so the shared-secret gate is the real one.
"""
from __future__ import annotations

import os
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import routers.internal as internal
import services.fleet_ops_service as svc
from error_handlers import model_source_unavailable
from services.model_source_provider import ModelSourceUnavailable

pytestmark = pytest.mark.unit

SECRET = "internal-secret-placeholder"
URL = "/api/internal/agents/scout/restart"
HEADERS = {"X-Internal-Secret": SECRET}
STARTED = {
    "message": "Agent scout started",
    "recreated": True,
    "recreate_reason": "image_drift",
    "skills_result": {"status": "success"},
    "read_only_result": {"error": "unix:///var/run/docker.sock refused"},
}


@pytest.fixture
def world(monkeypatch):
    monkeypatch.setenv("INTERNAL_API_SECRET", SECRET)
    db = MagicMock()
    db.get_agent_owner.return_value = {"is_system": False}
    db.get_agent_ephemeral_info.return_value = {"is_ephemeral": False}
    monkeypatch.setattr(svc, "db", db)
    monkeypatch.setattr(svc, "get_agent_container",
                        MagicMock(return_value=MagicMock(status="running")))
    monkeypatch.setattr(svc, "restart_agent_internal", AsyncMock(return_value=dict(STARTED)))
    monkeypatch.setattr(svc, "platform_audit_service", MagicMock(log=AsyncMock()))
    monkeypatch.setattr(svc, "invalidate_context_stats_cache", MagicMock())
    app = FastAPI()
    app.include_router(internal.router)
    app.add_exception_handler(ModelSourceUnavailable, model_source_unavailable)
    svc.client = TestClient(app, raise_server_exceptions=False)
    yield svc
    del svc.client


@pytest.mark.parametrize("headers", [{}, {"X-Internal-Secret": "wrong"},
                                     {"Authorization": "Bearer trinity_mcp_x"}])
def test_without_the_secret_it_is_refused(world, headers):
    assert world.client.post(URL, headers=headers).status_code == 403
    world.restart_agent_internal.assert_not_awaited()


def test_with_the_secret_it_restarts_and_audits(world):
    r = world.client.post(URL, headers=HEADERS)
    assert r.status_code == 200
    assert r.json()["recreated"] is True
    assert r.json()["recreate_reason"] == "image_drift"
    assert "docker.sock" not in r.text
    world.restart_agent_internal.assert_awaited_once_with("scout")
    row = world.platform_audit_service.log.await_args.kwargs
    assert (row["event_action"], row["target_id"], row["endpoint"]) == ("restart", "scout", URL)
    assert row["details"] == {"result": "success", "recreated": True,
                              "recreate_reason": "image_drift"}


@pytest.mark.parametrize("owner,ephemeral,status", [
    (None, None, 404),
    ({"is_system": True}, {"is_ephemeral": False}, 409),
    ({"is_system": False}, {"is_ephemeral": True}, 409),
])
def test_unknown_system_and_ephemeral_agents_are_refused(world, owner, ephemeral, status):
    world.db.get_agent_owner.return_value = owner
    world.db.get_agent_ephemeral_info.return_value = ephemeral
    assert world.client.post(URL, headers=HEADERS).status_code == status
    world.restart_agent_internal.assert_not_awaited()


@pytest.mark.parametrize("container", [None, MagicMock(status="exited")])
def test_an_agent_that_is_not_running_is_left_as_it_is(world, container):
    """A stopped agent was stopped by someone; a restart must not revive it."""
    world.get_agent_container.return_value = container
    assert world.client.post(URL, headers=HEADERS).status_code == 409
    world.restart_agent_internal.assert_not_awaited()


def test_an_unreadable_ephemeral_flag_stops_the_restart(world):
    """A recreate destroys an ephemeral agent's workspace: unknown is not "no"."""
    world.db.get_agent_ephemeral_info.side_effect = RuntimeError("db down")
    assert world.client.post(URL, headers=HEADERS).status_code == 500
    world.restart_agent_internal.assert_not_awaited()


@pytest.mark.parametrize("error,status", [
    (ModelSourceUnavailable("Not now.", code="ceiling_reached"), 409),
    (HTTPException(status_code=404, detail="Agent not found"), 404),
    (RuntimeError("unix:///var/run/docker.sock refused"), 500),
])
def test_a_failed_restart_is_audited_and_leaks_nothing(world, error, status):
    """The stop has already happened, so the failure is on the record."""
    world.restart_agent_internal.side_effect = error
    r = world.client.post(URL, headers=HEADERS)
    assert r.status_code == status
    assert "docker.sock" not in r.text
    details = world.platform_audit_service.log.await_args.kwargs["details"]
    assert details == {"result": "failed", "error": type(error).__name__}
