"""A turn held to the owner's list may not use the agent's key for what only the
owner may do (trinity-enterprise#1636).

A member's, a delegated and a visitor's turn with the shell passed the owner-tier
routes, which hand out or overwrite the agent's files without asking the list.
Real rows, real keys and the real `get_current_user` on a real database.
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
from test_ent1636_turn_answer import TURNS, _keep, world  # noqa: E402,F401

import dependencies as dep  # noqa: E402
from database import db  # noqa: E402
from routers import agent_data, agent_files  # noqa: E402
from services import route_tier_service as routes  # noqa: E402
from services import turn_tier_service as T  # noqa: E402

pytestmark = pytest.mark.unit

OPEN_BEFORE = {"owner", "admin", "owner_schedule", "reminder", "member", "delegated"}
OWNER_ROWS = [(row["method"], row["path"]) for row in routes.TABLE.values() if row["method"] != "WEBSOCKET"]
SHARE_FILE = ("POST", "/api/agents/{agent_name}/shared-files")


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(agent_data, "get_agent_container", lambda name: SimpleNamespace(status="stopped"))
    app = FastAPI()
    for router in (agent_data.router, agent_files.router):
        app.include_router(router)
    return TestClient(app)


def _start(w, name):
    eid = TURNS[name][0](w)
    db.update_execution_status(eid, "running")
    return eid


def _send(client, w, eid, verb="export", **kw):
    if not hasattr(w, "key"):
        w.key = db.create_agent_mcp_api_key(w.agent, w.email["owner"]).api_key
    headers = {"Authorization": f"Bearer {w.key}", **({"X-Trinity-Execution-Id": eid} if eid else {})}
    return client.post(f"/api/agents/{w.agent}/data/{verb}", headers=headers, **kw)


def _key(w, eid=None):
    key = SimpleNamespace(mcp_scope="agent", agent_name=w.agent, id=w.ids["owner"],
                          username=w.email["owner"], role="creator")
    key._acting_execution_id = eid
    return key


def _refused(w, key, method, path):
    request = SimpleNamespace(method=method, scope={"route": SimpleNamespace(path=path)},
                              path_params={"agent_name": w.agent, "name": w.agent})
    try:
        dep._enforce_standing_work_fence(request, key)
    except dep.HTTPException as e:
        assert e.status_code == 403
        return True
    return False


@pytest.mark.parametrize("verb", ["export", "import"])
@pytest.mark.parametrize("name", TURNS)
def test_a_held_turn_neither_takes_nor_replaces_the_agents_data(client, world, name, verb):  # noqa: F811
    """409 is the stopped container's answer: the request passed every gate."""
    _keep(world)
    eid = _start(world, name)
    files = {"files": {"tarball": ("a.tar", b"x")}} if verb == "import" else {}
    assert _send(client, world, eid, verb, **files).status_code == (403 if TURNS[name][3] else 409)


@pytest.mark.parametrize("name", TURNS)
def test_without_a_list_the_same_turns_pass_as_before(client, world, name):  # noqa: F811
    resp = _send(client, world, _start(world, name))
    assert resp.status_code == (409 if name in OPEN_BEFORE else 403)


def test_a_visitor_with_the_shell_is_held_by_the_list_alone(client, world):  # noqa: F811
    eid = _start(world, "visitor")
    db.set_guardrails_config(world.agent, {T.VISITOR_SHELL_KEY: True})
    assert _send(client, world, eid).status_code == 409
    _keep(world, **{T.VISITOR_SHELL_KEY: True})
    assert _send(client, world, eid).status_code == 403


def test_leaving_the_turn_out_or_naming_the_owners_does_not_help(client, world):  # noqa: F811
    _keep(world)
    owners = _start(world, "owner")
    assert _send(client, world, None).status_code == 409
    _start(world, "member")
    for eid in (None, owners):
        resp = _send(client, world, eid)
        assert resp.status_code == 403 and resp.json()["detail"] == dep.OWNER_TIER_TURN_REFUSED_LIST


def test_a_held_turn_that_has_ended_is_still_refused_by_its_name(client, world):  # noqa: F811
    """A process it left behind sends its id; nothing is running any more."""
    _keep(world)
    eid = _start(world, "member")
    db.update_execution_status(eid, "success")
    assert _send(client, world, eid).status_code == 403


def test_the_refusal_says_the_list_only_when_the_list_is_why(client, world):  # noqa: F811
    _keep(world)
    assert _send(client, world, _start(world, "member")).json()["detail"] == dep.OWNER_TIER_TURN_REFUSED_LIST
    assert _send(client, world, _start(world, "shared")).json()["detail"] == dep.OWNER_TIER_TURN_REFUSED


@pytest.mark.parametrize("name", ["owner", "member", "delegated", "seat", "shared", "visitor"])
def test_every_route_of_the_census(world, name):  # noqa: F811
    """With a list a held turn is refused every owner's route; without one the
    answer is the rule each route had."""
    key = _key(world, _start(world, name))
    tier, kind, _ = T.acting_turn(db, key)
    for method, path in OWNER_ROWS:
        request = SimpleNamespace(method=method, scope={"route": SimpleNamespace(path=path)})
        rule = routes.refused_in_restricted_turn(method, request)
        before = {None: False, "standing_work": T.restricts_standing_work(db, world.agent, tier, kind),
                  "owner_tier": T.restricts_owner_tier(db, world.agent, tier, kind)}[rule]
        if name == "seat" and routes.records_seat_turn_person(method, request):
            before = False
        assert _refused(world, key, method, path) is before, (method, path)
    _keep(world)
    for method, path in OWNER_ROWS:
        request = SimpleNamespace(method=method, scope={"route": SimpleNamespace(path=path)})
        held = TURNS[name][3] and routes.refused_in_restricted_turn(method, request) is not None
        if (name == "seat" and routes.records_seat_turn_person(method, request)) or (
                (method, path) == SHARE_FILE and name in OPEN_BEFORE):
            held = False
        assert _refused(world, key, method, path) is held, (method, path)


@pytest.mark.parametrize("name, passes", [("member", True), ("delegated", True), ("shared", False), ("seat", False)])
def test_share_file_asks_the_list_itself_so_the_list_alone_does_not_close_it(  # noqa: F811
        client, world, monkeypatch, name, passes):
    reached = []

    async def share(**kw):
        reached.append(kw["filename"])
        raise dep.HTTPException(status_code=418)
    monkeypatch.setattr(agent_files, "create_share", share)
    _keep(world)
    eid = _start(world, name)
    _send(client, world, eid)      # creates the key
    resp = client.post(f"/api/agents/{world.agent}/shared-files", json={"filename": "a.txt"}, headers={
        "Authorization": f"Bearer {world.key}", "X-Trinity-Execution-Id": eid})
    assert (resp.status_code, bool(reached)) == ((418, True) if passes else (403, False))


def test_a_turn_that_ends_during_the_refusal_does_not_blame_a_list_nobody_made(world):  # noqa: F811
    """The words read the ledger a second time; by then the turn can be over."""
    principal = dep.get_current_user.__globals__["User"](
        id=world.ids["owner"], username=world.email["owner"], role="creator", mcp_scope="agent", agent_name=world.agent)
    assert dep._turn_refusal_detail(principal, "owner_tier") == dep.OWNER_TIER_TURN_REFUSED
    _keep(world)
    assert dep._turn_refusal_detail(principal, "owner_tier") == dep.OWNER_TIER_TURN_REFUSED_LIST
