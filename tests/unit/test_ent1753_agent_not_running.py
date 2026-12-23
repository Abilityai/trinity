"""An agent that cannot take the call because it is not running has a name
(abilityai/trinity-enterprise#1753). A 503 alone also means a run that started
and failed, so the MCP server could not say "it is stopped" to a person signed in
from an app. Through the real chat route; status, body and `Retry-After` stay."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ent1752_sign_in_chat_limit import AGENT, world  # noqa: E402, F401

pytestmark = pytest.mark.unit

CODE = "X-Trinity-Error-Code"


@pytest.mark.parametrize("container, starting, status, code", [
    (SimpleNamespace(status="exited"), False, 503, "agent_not_running"),
    (SimpleNamespace(status="exited"), True, 503, "agent_starting"),
    (SimpleNamespace(status="created", attrs={}), False, 503, "agent_starting"),
    (None, False, 404, "agent_not_running"),
    (None, True, 404, "agent_starting"),   # between remove and create
])
def test_the_chat_route_names_it(world, monkeypatch, container, starting, status, code):  # noqa: F811
    from services import agent_run_state
    monkeypatch.setattr(world.router, "get_agent_container", lambda _name: container)
    monkeypatch.setattr(agent_run_state, "is_starting", lambda _name: starting)
    answer = world.send()
    assert (answer.status_code, answer.headers[CODE]) == (status, code)
    assert isinstance(answer.json()["detail"], str), "the body other callers read is unchanged"
    assert ("Retry-After" in answer.headers) == (status == 503 and code == "agent_starting")
    assert world.seen["admitted"] == 0


@pytest.mark.parametrize("reason, status, starting, code", [
    ("not_running", 503, False, "agent_not_running"), ("not_running", 503, True, "agent_starting"),
    ("not_found", 404, False, "agent_not_running"), ("not_found", 404, True, "agent_starting"),
    ("unreachable", 504, False, "agent_starting"),
    ("unreachable", 503, False, None), ("agent_error", 500, False, "agent_error"),
    # The agent's own 401 is not the person's sign-in.
    ("agent_error", 401, False, "agent_error")])
def test_the_playbook_read_names_it(monkeypatch, reason, status, starting, code):
    import asyncio

    from fastapi import HTTPException
    from services import agent_run_state, agent_skills_listing, connector_service

    async def gone(_name):
        raise agent_skills_listing.SkillsListUnavailable(reason, status, "words", agent_text="x")
    monkeypatch.setattr(agent_skills_listing, "fetch_live", gone)
    monkeypatch.setattr(agent_run_state, "is_starting", lambda _name: starting)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(connector_service.fetch_live_playbooks(AGENT))
    assert refused.value.status_code == status
    assert (refused.value.headers or {}).get(CODE) == code
