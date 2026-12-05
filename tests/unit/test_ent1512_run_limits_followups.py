"""trinity-enterprise#1512 follow-ups from the second read of trinity#4953.

1. `PUT /api/agents/{name}/run-limits` leaves one `CONFIGURATION/run_limits`
   audit row: who set which limits, what they were before, and any turn limit
   raised to the platform default. A refused set leaves none.
2. A save in Settings › Guardrails sends every stored key back, so each limit a
   template or manifest declared came back in the body. `PUT /guardrails`
   dropped the `run_limits_declared` record, and every declared limit then read
   `set_by_hand`, so a later `apply_system` stopped updating limits the person
   never touched. Only a limit whose value the save changes (or clears) counts
   as set by hand now; an unchanged one stays declared.

The real router over the real DB (`db_harness`), the audit rows read back from
the real `audit_log` table.
"""
from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Optional

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from db_harness import db_backend  # noqa: E402,F401

import dependencies  # noqa: E402
import routers.agent_config as _CFG  # noqa: E402
from database import db  # noqa: E402
from db_models import UserCreate  # noqa: E402
from utils import run_limits  # noqa: E402

pytestmark = pytest.mark.unit

OWNER = "rlf1512-owner"
AGENT = "rlf1512-agent"
OWNER_EMAIL = "rlf1512-owner@example.com"


@dataclass
class _Principal:
    id: int
    username: str
    email: Optional[str]
    role: str
    agent_name: Optional[str] = None
    connector_agent: Optional[str] = None
    portal_delegate: bool = False
    mcp_scope: Optional[str] = None
    mcp_key_id: Optional[str] = None
    mcp_key_name: Optional[str] = None
    vouched_source_agent: Optional[str] = None


@pytest.fixture
def world(db_backend, monkeypatch):
    monkeypatch.setattr(dependencies, "get_breaker_redis", lambda: None)
    db.create_user(UserCreate(username=OWNER, role="operator", email=OWNER_EMAIL))
    db.register_agent_owner(AGENT, OWNER)
    container = SimpleNamespace(
        status="running",
        attrs={"Config": {"Env": [], "Labels": {"trinity.agent-runtime": "claude-code"}}})
    monkeypatch.setattr(_CFG, "get_agent_container", lambda _n: container)
    from services.agent_service import tool_access
    monkeypatch.setattr(tool_access, "get_agent_container", lambda _n: container, raising=False)
    app = FastAPI()
    app.include_router(_CFG.router)
    owner_id = db.get_user_by_username(OWNER)["id"]
    app.dependency_overrides[dependencies.get_current_user] = lambda: _Principal(
        id=owner_id, username=OWNER, email=OWNER_EMAIL, role="operator")
    yield SimpleNamespace(client=TestClient(app), owner_id=owner_id)
    app.dependency_overrides.clear()


def _rows(action: str) -> list[dict]:
    from db.engine import get_engine
    with get_engine().connect() as conn:
        rows = conn.execute(
            text("SELECT * FROM audit_log WHERE event_action = :a ORDER BY id"),
            {"a": action}).mappings().all()
    return [dict(r) for r in rows]


def _source(field: str) -> str:
    return run_limits.source_of(db.get_guardrails_config(AGENT), field)


# --------------------------------------------------------------------------- #
# 1. PUT /run-limits is audited
# --------------------------------------------------------------------------- #

class TestRunLimitsAudit:
    def test_a_set_writes_one_configuration_row_naming_the_change(self, world):
        db.set_guardrails_config(AGENT, {"max_turns_task": 250})
        res = world.client.put(f"/api/agents/{AGENT}/run-limits",
                               json={"max_turns_task": 400, "execution_timeout_sec": 3600})
        assert res.status_code == 200, res.text

        rows = _rows("run_limits")
        assert len(rows) == 1
        row = rows[0]
        assert row["event_type"] == "configuration"
        assert row["target_type"] == "agent"
        assert row["target_id"] == AGENT
        assert row["actor_type"] == "user"
        assert row["actor_email"] == OWNER_EMAIL
        assert row["endpoint"] == f"/api/agents/{AGENT}/run-limits"
        details = json.loads(row["details"])
        assert details["set"] == {"max_turns_task": 400, "execution_timeout_sec": 3600}
        assert details["previous"] == {"max_turns_task": 250, "execution_timeout_sec": None}
        assert details["raised"] == []

    def test_a_raised_turn_limit_is_in_the_row(self, world):
        res = world.client.put(f"/api/agents/{AGENT}/run-limits", json={"max_turns_chat": 50})
        assert res.status_code == 200, res.text
        details = json.loads(_rows("run_limits")[0]["details"])
        assert details["set"] == {"max_turns_chat": 200}
        assert details["raised"] == [
            {"field": "max_turns_chat", "declared": 50, "applied": 200}]

    def test_a_refused_set_writes_no_row(self, world):
        res = world.client.put(f"/api/agents/{AGENT}/run-limits", json={"max_turns_task": 9999})
        assert res.status_code == 422
        assert _rows("run_limits") == []
