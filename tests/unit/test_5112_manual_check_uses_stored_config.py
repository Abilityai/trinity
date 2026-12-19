"""On-request health checks use the stored monitoring config (#5112).

`POST /agents/{name}/check`, `POST /check-all` and `GET /agents/{name}` (no
stored check yet) passed the built-in DEFAULT_CONFIG to the health check, so a
stored `stuck_execution_threshold` was ignored and the stored state flipped
between the loop's answer and the manual one.
"""

from __future__ import annotations

import asyncio
import importlib
import json
from types import SimpleNamespace

import pytest

from db_harness import db_backend  # noqa: F401

pytestmark = pytest.mark.unit

_THRESHOLD = 7200


@pytest.fixture
def router(db_backend):  # noqa: F811
    from database import db

    mod = importlib.import_module("routers.monitoring")
    stored = mod.DEFAULT_CONFIG.model_copy(
        update={"enabled": True, "stuck_execution_threshold": _THRESHOLD}
    )
    db.set_setting(mod.monitoring_service.MONITORING_CONFIG_KEY, json.dumps(stored.model_dump()))
    assert _THRESHOLD != mod.DEFAULT_CONFIG.stuck_execution_threshold
    return mod


def test_manual_check_passes_stored_config(router, monkeypatch):
    seen = []

    async def fake_check(agent_name, config, store_results=False):
        seen.append(config)
        raise _Stop

    monkeypatch.setattr(router, "perform_health_check", fake_check)
    with pytest.raises(_Stop):
        asyncio.run(
            router.trigger_health_check("a1", current_user=SimpleNamespace(email="x"))
        )
    assert seen[0].stuck_execution_threshold == _THRESHOLD


def test_check_all_passes_stored_config(router, monkeypatch):
    seen = []

    async def fake_fleet(names, config, store_results=False):
        seen.append(config)

    monkeypatch.setattr(router, "perform_fleet_health_check", fake_fleet)
    monkeypatch.setattr(
        "services.docker_service.list_all_agents_fast",
        lambda: [SimpleNamespace(name="a1", status="running", ephemeral=False)],
    )
    tasks = []
    bg = SimpleNamespace(add_task=lambda fn, *a: tasks.append(fn))
    asyncio.run(
        router.trigger_fleet_health_check(bg, current_user=SimpleNamespace(email="x"))
    )
    asyncio.run(tasks[0]())
    assert seen[0].stuck_execution_threshold == _THRESHOLD


class _Stop(Exception):
    pass
