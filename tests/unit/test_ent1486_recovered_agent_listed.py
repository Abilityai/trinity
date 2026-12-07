"""A recovered agent shows in the agent list before it is started (trinity-enterprise#1486).

#834's recovery is metadata-only: the row is live again, the container comes back at `start`. The list is
built from Docker, so the recovered agent stayed invisible until someone started it by name. It is now listed
as stopped with `needs_start`, the shape `GET /api/agents/{name}` already answers, and only when Docker
answered: with Docker unreadable (#2196) nothing is made up.

Drives the real `get_accessible_agents` with Docker and the DB stubbed.
"""
from __future__ import annotations

import types

import pytest

import services.agent_service.helpers as helpers


def _meta(owner="admin", **extra):
    return {"owner_username": owner, "is_shared_with_user": False, "is_system": False, **extra}


@pytest.fixture
def world(monkeypatch):
    state = {
        "containers": [{"name": "alive", "status": "running"}],
        "states": {"alive": "running"},
        "metadata": {"alive": _meta(), "recovered": _meta(), "theirs": _meta(owner="bob")},
        "role": "admin",
    }
    monkeypatch.setattr(helpers, "list_all_agents_fast", lambda: [dict(c) for c in state["containers"]])
    monkeypatch.setattr(helpers, "agent_container_states", lambda: state["states"])
    monkeypatch.setattr(helpers, "principal_reach", lambda user: None)
    monkeypatch.setattr(helpers, "db", types.SimpleNamespace(
        get_user_by_username=lambda name: {"role": state["role"], "email": f"{name}@example.com"},
        get_all_agent_metadata=lambda email: state["metadata"]))
    return state


def _user(name="admin", role="admin"):
    return types.SimpleNamespace(username=name, role=role, agent_name=None, mcp_scope=None)


def test_a_recovered_agent_with_no_container_is_listed_stopped_and_needing_a_start(world):
    rows = {a["name"]: a for a in helpers.get_accessible_agents(_user())}
    assert set(rows) == {"alive", "recovered", "theirs"}          # an admin sees every live agent
    assert rows["recovered"]["status"] == "stopped" and rows["recovered"]["needs_start"] is True
    assert rows["recovered"]["owner"] == "admin" and rows["recovered"]["is_owner"] is True
    assert "needs_start" not in rows["alive"]


def test_a_user_sees_only_the_container_less_agents_they_may_access(world):
    world["role"] = "user"
    names = [a["name"] for a in helpers.get_accessible_agents(_user("bob", "user"))]
    assert names == ["theirs"]


def test_with_docker_unreadable_nothing_is_made_up(world):
    world["states"] = None
    names = [a["name"] for a in helpers.get_accessible_agents(_user())]
    assert names == ["alive"]


def test_an_agent_whose_container_docker_reports_is_not_listed_twice(world):
    world["states"] = {"alive": "running", "recovered": "stopped"}        # the fast list missed it
    names = [a["name"] for a in helpers.get_accessible_agents(_user())]
    assert names.count("recovered") == 0 and names.count("alive") == 1
