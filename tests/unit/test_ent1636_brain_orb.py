"""Brain Orb hands a held caller nothing while the owner keeps files
(trinity-enterprise#1636).

Its search and its graph are what the agent's own scripts make of its notes, so
the platform cannot tell which file an answer came from.
Real people, real keys and the real routes on a real database; the agent is a stub.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
from db_harness import db_backend  # noqa: E402,F401
from test_ent1636_turn_answer import LIST, TURNS, _keep, world  # noqa: E402,F401

import routers.agent_brain_orb as bo  # noqa: E402
from database import db  # noqa: E402
from dependencies import create_access_token  # noqa: E402

pytestmark = pytest.mark.unit

ROUTES = [("GET", "data", {}), ("POST", "tool", {"json": {"tool": "kb_search", "args": {"query": "plans"}}})]


@pytest.fixture
def orb(world, monkeypatch):  # noqa: F811
    asked = []

    async def agent(name, method, path, **kw):
        asked.append((name, path))
        return SimpleNamespace(status_code=200, content=b'{"notes": []}')
    monkeypatch.setattr(bo, "_agent_request", agent)
    monkeypatch.setattr(bo.brain_orb_query, "normalise_tool_request", lambda body: body)
    app = FastAPI()
    app.include_router(bo.router)
    client = TestClient(app)

    def send(token, route, agent_name=world.agent, turn=None):
        method, tail, kw = route
        headers = {"Authorization": f"Bearer {token}", **({"X-Trinity-Execution-Id": turn} if turn else {})}
        before = len(asked)
        resp = client.request(method, f"/api/agents/{agent_name}/brain-orb/{tail}", headers=headers, **kw)
        assert (len(asked) > before) is (resp.status_code == 200)
        return resp
    return send


def _login(w, who):
    return create_access_token({"sub": w.email[who]})


def _start(w, name):
    eid = TURNS[name][0](w)
    db.update_execution_status(eid, "running")
    return eid


@pytest.mark.parametrize("route", ROUTES, ids=["data", "tool"])
@pytest.mark.parametrize("who, held", [("owner", False), ("admin", False), ("mate", True), ("seated", True),
                                       ("member", True)])
def test_a_person(orb, world, route, who, held):  # noqa: F811
    assert orb(_login(world, who), route).status_code == 200
    _keep(world, {**LIST, "paths": []})
    assert orb(_login(world, who), route).status_code == 200      # tools only: no file to hand out
    _keep(world)
    resp = orb(_login(world, who), route)
    assert resp.status_code == (403 if held else 200)
    if held:
        assert resp.json()["detail"]["code"] == "denied_access" and "ledger" not in resp.text


@pytest.mark.parametrize("route", ROUTES, ids=["data", "tool"])
@pytest.mark.parametrize("name", ["owner", "member", "delegated", "seat", "shared", "visitor"])
def test_the_agents_own_key(orb, world, route, name):  # noqa: F811
    key = db.create_agent_mcp_api_key(world.agent, world.email["owner"]).api_key
    turn = _start(world, name)
    assert orb(key, route, turn=turn).status_code == 200
    _keep(world)
    expected = 403 if TURNS[name][3] else 200
    assert orb(key, route, turn=turn).status_code == expected
    assert orb(key, route).status_code == expected                # the turn left out


@pytest.mark.parametrize("route", ROUTES, ids=["data", "tool"])
def test_another_agents_key_stands_as_the_turn_it_runs(orb, world, route):  # noqa: F811
    db.add_agent_permission(world.hub, world.agent, world.email["owner"])
    key = db.create_agent_mcp_api_key(world.hub, world.email["owner"]).api_key
    _keep(world)
    assert orb(key, route).status_code == 200                     # the owner's own agent, no turn
    eid = db.create_task_execution(agent_name=world.hub, message="x", triggered_by="telegram").id
    db.update_execution_status(eid, "running")
    assert orb(key, route).status_code == 403


@pytest.mark.parametrize("route", ROUTES, ids=["data", "tool"])
def test_a_list_nobody_can_read_closes_it(orb, world, route):  # noqa: F811
    _keep(world, "text")
    assert orb(_login(world, "mate"), route).status_code == 403
    assert orb(_login(world, "owner"), route).status_code == 200


@pytest.mark.parametrize("route", ROUTES, ids=["data", "tool"])
def test_a_held_turn_that_has_ended_is_refused_by_its_name(orb, world, route):  # noqa: F811
    key = db.create_agent_mcp_api_key(world.agent, world.email["owner"]).api_key
    _keep(world)
    turn = _start(world, "member")
    db.update_execution_status(turn, "success")
    assert orb(key, route, turn=turn).status_code == 403
    assert orb(key, route).status_code == 200


@pytest.mark.parametrize("route", ROUTES, ids=["data", "tool"])
def test_an_admins_agent_does_not_carry_the_role(orb, world, route):  # noqa: F811
    crew = f"crew-{world.agent}"
    db.register_agent_owner(crew, world.email["admin"])
    db.add_agent_permission(crew, world.agent, world.email["admin"])
    key = db.create_agent_mcp_api_key(crew, world.email["admin"]).api_key
    assert orb(key, route).status_code == 200
    _keep(world)
    assert orb(key, route).status_code == 403


def test_a_connector_key_is_a_visitor(world):  # noqa: F811
    from services import turn_tier_service as T
    key = SimpleNamespace(id=world.ids["owner"], mcp_scope="connector", connector_agent=world.agent, agent_name=None)
    assert T.paths_kept_from_caller(db, key, world.agent) == ()
    _keep(world)
    assert T.paths_kept_from_caller(db, key, world.agent) == ("ledger",)
