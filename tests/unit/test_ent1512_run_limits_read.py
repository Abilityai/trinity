"""trinity-enterprise#1512: `GET /api/agents/{name}/guardrails` says what an
agent's run limits are, where each came from, and whether its runtime
enforces the turn limits.

`run_limits` beside `guardrails`: per field `{value, source}` where source is
`default` (unset: the platform baseline), `declared` (written by a template or
manifest and untouched since — the `run_limits_declared` record) or
`set_by_hand` (a person's Settings save or `PUT /guardrails`). Gemini and
Codex have no turn cap, so `turn_limit_enforced` is false and the note names
the runtime; the time limit is enforced on every runtime.

The real router over the real DB (`db_harness`); the container is a stand-in
carrying the runtime label.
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

from db_harness import db_backend  # noqa: E402,F401

import dependencies  # noqa: E402
import routers.agent_config as _CFG  # noqa: E402
from database import db  # noqa: E402
from db_models import UserCreate  # noqa: E402
from utils import run_limits  # noqa: E402

pytestmark = pytest.mark.unit

OWNER = "rl1512-owner"
AGENT = "rl1512-agent"
BASELINE = (Path(__file__).resolve().parents[2] / "docker" / "base-image" / "hooks"
            / "guardrails-baseline.json")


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
    db.create_user(UserCreate(username=OWNER, role="operator", email="rl1512-owner@example.com"))
    db.register_agent_owner(AGENT, OWNER)
    container = SimpleNamespace(
        status="running",
        attrs={"Config": {"Env": [], "Labels": {"trinity.agent-runtime": "claude-code"}}})
    monkeypatch.setattr(_CFG, "get_agent_container", lambda _n: container)
    from services.agent_service import tool_access
    monkeypatch.setattr(tool_access, "get_agent_container", lambda _n: container, raising=False)
    app = FastAPI()
    app.include_router(_CFG.router)
    uid = db.get_user_by_username(OWNER)["id"]
    app.dependency_overrides[dependencies.get_current_user] = lambda: _Principal(
        id=uid, username=OWNER, email="rl1512-owner@example.com", role="operator")
    yield SimpleNamespace(client=TestClient(app), container=container)
    app.dependency_overrides.clear()


def _read(world):
    res = world.client.get(f"/api/agents/{AGENT}/guardrails")
    assert res.status_code == 200, res.text
    return res.json()["run_limits"]


class TestSource:
    def test_an_untouched_agent_runs_on_the_defaults(self, world):
        body = _read(world)
        assert body["limits"] == {
            "max_turns_task": {"value": 200, "source": "default"},
            "max_turns_chat": {"value": 200, "source": "default"},
            "execution_timeout_sec": {"value": 1800, "source": "default"},
        }
        assert body["runtime"] == "claude-code" and body["turn_limit_enforced"] is True
        assert body["note"] is None

    def test_a_declared_limit_reads_declared(self, world):
        db.set_guardrails_config(AGENT, run_limits.stored_with_declared({}, {"max_turns_task": 300}))
        assert _read(world)["limits"]["max_turns_task"] == {"value": 300, "source": "declared"}

    def test_a_person_save_makes_it_set_by_hand(self, world):
        # A save that changes the value; one that sends the declared value back
        # unchanged keeps it declared (test_ent1512_run_limits_followups.py).
        db.set_guardrails_config(AGENT, run_limits.stored_with_declared({}, {"max_turns_task": 300}))
        put = world.client.put(f"/api/agents/{AGENT}/guardrails", json={"max_turns_task": 350})
        assert put.status_code == 200, put.text
        assert _read(world)["limits"]["max_turns_task"] == {"value": 350, "source": "set_by_hand"}

    def test_a_record_for_another_value_is_set_by_hand(self, world):
        db.set_guardrails_config(AGENT, {"max_turns_task": 120,
                                         run_limits.DECLARED_KEY: {"max_turns_task": 300}})
        assert _read(world)["limits"]["max_turns_task"]["source"] == "set_by_hand"


class TestRuntime:
    @pytest.mark.parametrize("runtime,name", [("gemini", "Gemini"), ("codex", "Codex")])
    def test_a_runtime_with_no_turn_cap_is_never_shown_as_enforced(self, world, runtime, name):
        world.container.attrs["Config"]["Labels"]["trinity.agent-runtime"] = runtime
        body = _read(world)
        assert body["runtime"] == runtime and body["turn_limit_enforced"] is False
        assert name in body["note"] and "time limit" in body["note"]

    @pytest.mark.parametrize("runtime", ["claude-code", "opencode"])
    def test_a_runtime_with_a_turn_cap_enforces_it(self, world, runtime):
        world.container.attrs["Config"]["Labels"]["trinity.agent-runtime"] = runtime
        assert _read(world)["turn_limit_enforced"] is True

    def test_an_unlabelled_container_is_claude_code(self, world):
        del world.container.attrs["Config"]["Labels"]["trinity.agent-runtime"]
        body = _read(world)
        assert body["runtime"] == "claude-code" and body["turn_limit_enforced"] is True


class TestDefaultsParity:
    def test_the_defaults_are_the_agent_images_baseline(self):
        baseline = json.loads(BASELINE.read_text())
        assert run_limits.DEFAULTS == {f: baseline[f] for f in run_limits.FIELDS}
