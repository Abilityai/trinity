"""trinity-enterprise#1512: `PUT /api/agents/{name}/run-limits` changes an
agent's run limits and nothing else.

`PUT /guardrails` replaces the whole override set, so a caller that only
meant to raise a turn limit (the MCP `set_agent_run_limits` tool, the
assistant) would have wiped the agent's extra deny lists and visitor-shell
switch. This route merges the three limit fields over what is stored, keeps
every other guardrail and the tool-access profile, and drops the
`run_limits_declared` record for the fields it wrote only, so they read
`set_by_hand` and a later `apply_system` never overwrites them.

It is a path added by #1512, so it never lowers a turn limit below the
platform default (operator ruling 2026-12-05): a turn limit below it is
raised to it and the answer says so (`raised`), never refused — the same rule
as a template or manifest, so the MCP tool and the assistant behave alike. The gate is the guardrails
PUT's: a person who owns the agent, or an agent key holding `agents.manage`
on a sibling its owner owns, never on itself.

The real router over the real DB (`db_harness`).
"""
from __future__ import annotations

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

OWNER = "rls1512-owner"
OTHER = "rls1512-other"
AGENT = "rls1512-agent"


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
    db.create_user(UserCreate(username=OWNER, role="operator", email="rls1512-owner@example.com"))
    db.create_user(UserCreate(username=OTHER, role="operator", email="rls1512-other@example.com"))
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
    other_id = db.get_user_by_username(OTHER)["id"]
    who = {"p": _Principal(id=owner_id, username=OWNER,
                           email="rls1512-owner@example.com", role="operator")}
    app.dependency_overrides[dependencies.get_current_user] = lambda: who["p"]
    yield SimpleNamespace(client=TestClient(app), container=container, who=who,
                          owner_id=owner_id, other_id=other_id)
    app.dependency_overrides.clear()


def _put(world, body):
    return world.client.put(f"/api/agents/{AGENT}/run-limits", json=body)


class TestMerge:
    def test_it_changes_the_limit_and_keeps_every_other_guardrail(self, world):
        db.set_guardrails_config(AGENT, {
            "extra_bash_deny": ["rm -rf /data"],
            "visitor_shell": False,
            "max_turns_chat": 250,
        })
        res = _put(world, {"max_turns_task": 400})
        assert res.status_code == 200, res.text
        stored = db.get_guardrails_config(AGENT)
        assert stored["max_turns_task"] == 400
        assert stored["max_turns_chat"] == 250
        assert stored["extra_bash_deny"] == ["rm -rf /data"]
        assert stored["visitor_shell"] is False

    def test_a_stored_tool_access_profile_survives(self, world):
        db.set_guardrails_config(AGENT, {"tool_access": {"profile": "no_web"},
                                         "disallowed_tools": ["WebFetch", "WebSearch"]})
        assert _put(world, {"execution_timeout_sec": 7200}).status_code == 200
        stored = db.get_guardrails_config(AGENT)
        assert stored["tool_access"] == {"profile": "no_web"}
        assert stored["disallowed_tools"] == ["WebFetch", "WebSearch"]
        assert stored["execution_timeout_sec"] == 7200

    def test_the_written_field_reads_set_by_hand_and_the_others_stay_declared(self, world):
        db.set_guardrails_config(AGENT, run_limits.stored_with_declared(
            {}, {"max_turns_task": 300, "execution_timeout_sec": 3600}))
        res = _put(world, {"max_turns_task": 300})
        assert res.status_code == 200, res.text
        limits = res.json()["run_limits"]["limits"]
        assert limits["max_turns_task"] == {"value": 300, "source": "set_by_hand"}
        assert limits["execution_timeout_sec"] == {"value": 3600, "source": "declared"}
        assert limits["max_turns_chat"] == {"value": 200, "source": "default"}

    def test_the_answer_says_it_applies_on_the_next_restart(self, world):
        body = _put(world, {"max_turns_chat": 300}).json()
        assert body["agent_name"] == AGENT
        assert body["restart_required"] is True
        assert "restart" in body["message"].lower()

    def test_a_gemini_agent_is_told_its_turn_limit_is_not_enforced(self, world):
        world.container.attrs["Config"]["Labels"]["trinity.agent-runtime"] = "gemini"
        body = _put(world, {"max_turns_task": 300}).json()
        assert body["run_limits"]["turn_limit_enforced"] is False
        assert "Gemini" in body["run_limits"]["note"]


class TestRefusals:
    def _code(self, res):
        detail = res.json()["detail"]
        return detail["code"] if isinstance(detail, dict) else None

    @pytest.mark.parametrize("field", ["max_turns_task", "max_turns_chat"])
    def test_a_turn_limit_below_the_default_is_raised_to_it_and_said(self, world, field):
        res = _put(world, {field: 120})
        assert res.status_code == 200, res.text
        body = res.json()
        assert db.get_guardrails_config(AGENT)[field] == 200
        assert body["run_limits"]["limits"][field]["value"] == 200
        assert body["raised"] == [{"field": field, "declared": 120, "applied": 200}]
        assert "120" in body["message"] and "200" in body["message"]

    def test_the_default_itself_is_accepted_and_nothing_is_raised(self, world):
        res = _put(world, {"max_turns_task": 200})
        assert res.status_code == 200
        assert res.json()["raised"] == []

    def test_a_shorter_time_limit_is_allowed(self, world):
        assert _put(world, {"execution_timeout_sec": 600}).status_code == 200

    def test_out_of_range_is_named(self, world):
        res = _put(world, {"max_turns_task": 501})
        assert res.status_code == 422 and self._code(res) == "run_limits_out_of_range"

    def test_an_unknown_field_is_named(self, world):
        res = _put(world, {"extra_bash_deny": []})
        assert res.status_code == 422 and self._code(res) == "run_limits_unknown_field"

    @pytest.mark.parametrize("body", [{}, {"max_turns_task": "300"}, {"max_turns_task": True}])
    def test_an_empty_or_malformed_body_is_named(self, world, body):
        res = _put(world, body)
        assert res.status_code == 422 and self._code(res) == "run_limits_invalid"


class TestGate:
    def test_a_person_who_does_not_own_the_agent_is_refused(self, world):
        world.who["p"] = _Principal(id=world.other_id, username=OTHER,
                                    email="rls1512-other@example.com", role="operator")
        res = _put(world, {"max_turns_task": 300})
        assert res.status_code in (403, 404), res.text
        # a new agent's own (abilityai/trinity-enterprise#1624): nothing written
        assert db.get_guardrails_config(AGENT) == {"visitor_shell": False}

    def test_the_agent_itself_cannot_raise_its_own_limits(self, world):
        world.who["p"] = _Principal(id=world.owner_id, username=OWNER, email=None,
                                    role="operator", agent_name=AGENT, mcp_scope="agent")
        res = _put(world, {"max_turns_task": 300})
        assert res.status_code == 403, res.text
        assert db.get_guardrails_config(AGENT) == {"visitor_shell": False}

