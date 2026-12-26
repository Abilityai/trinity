"""Ending one run: an agent key ends runs only where it may manage (trinity-enterprise#1480).

`POST /api/agents/{name}/executions/{id}/terminate` is what the new MCP tool
`cancel_execution` calls. Its agent gate was `get_authorized_agent`, the USE tier,
so an agent holding only a "may call" edge to a sibling could end that sibling's
runs. The issue's rule: "an agent key only where it may manage" — itself or an
agent it spawned, never through a permission edge (ent#629's owner tier).

Driven at the route with the REAL `agent_may_reach` over stubbed edge/spawn
lookups; "passed the gate" is the service being called. A person (owner/admin)
and a shared person (their own turns, ent#875) are unchanged.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

import dependencies as dep
from routers import chat

pytestmark = pytest.mark.unit

CALLER, PEER, CHILD = "caller-agent", "peer-agent", "child-agent"


def _p(username, uid, scope=None, role="user", agent_name=None):
    return SimpleNamespace(
        id=uid, username=username, role=role, mcp_scope=scope, email=f"{username}@example.com",
        agent_name=agent_name, connector_agent=None, portal_delegate=False,
        is_event_loopback=False, vouched_source_agent=None, mcp_key_id=None, mcp_key_name=None,
    )


def agent_key():
    return _p("owner", 1, scope="agent", agent_name=CALLER)


@pytest.fixture
def ended(monkeypatch):
    calls = []

    async def fake_terminate(**kw):
        calls.append(kw)
        return {"status": "terminated", "execution_id": kw["execution_id"]}
    monkeypatch.setattr(chat.chat_execution_service, "terminate_execution", fake_terminate)
    # The fleet: CALLER holds a "may call" edge to PEER, and spawned CHILD.
    monkeypatch.setattr(dep, "_has_edge", lambda a, t: (a, t) == (CALLER, PEER))
    monkeypatch.setattr(dep, "_spawned_by_caller", lambda a, t, **k: (a, t) == (CALLER, CHILD))
    monkeypatch.setattr(dep.db, "can_user_share_agent", lambda u, a: u in ("owner", "admin"))
    # trinity-enterprise#1844: every agent here is the key owner's by record.
    monkeypatch.setattr(dep.db, "get_agent_owner", lambda name: {"owner_username": "owner", "is_system": False})
    monkeypatch.setattr(chat.db, "get_execution",
                        lambda eid: SimpleNamespace(id=eid, agent_name=PEER, source_user_id=1))
    return calls


def run(coro):
    return asyncio.run(coro)


def test_an_edge_alone_does_not_let_an_agent_key_end_a_siblings_run(ended):
    with pytest.raises(HTTPException) as exc:
        run(chat.terminate_agent_execution("e1", None, PEER, agent_key()))
    assert (exc.value.status_code, exc.value.detail) == (404, "Execution not found in agent")
    # #5129: the same 404, marked as a refusal so cancel_execution answers not_found
    # instead of reading back the run the caller may see but not end.
    assert exc.value.headers == {"X-Trinity-Error-Code": "not_yours"}
    assert ended == [], "the run must never be reached"


@pytest.mark.parametrize("target", [CALLER, CHILD])
def test_an_agent_key_ends_its_own_runs_and_its_spawned_agents_runs(ended, target):
    out = run(chat.terminate_agent_execution("e1", None, target, agent_key()))
    assert out["status"] == "terminated" and len(ended) == 1


@pytest.mark.parametrize("who", [_p("owner", 1), _p("owner", 1, scope="user"), _p("admin", 2, role="admin")])
def test_a_person_still_ends_a_run_on_an_agent_they_manage(ended, who):
    out = run(chat.terminate_agent_execution("e1", None, PEER, who))
    assert out["status"] == "terminated" and len(ended) == 1
