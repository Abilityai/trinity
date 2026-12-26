"""A turn held to the owner's list reads runs as its person (trinity-enterprise#1636).

The agent's key read every run's log in a member's and a delegated turn. A log
holds what the owner's turn read, so while the owner keeps files or tools the
key reads that person's runs only, as it does in a shared or a seated turn.
Real rows, real keys and the real routes on a real database.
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
from test_ent1636_turn_answer import TURNS, _keep, _turn, world  # noqa: E402,F401

import dependencies as dep  # noqa: E402
from database import db  # noqa: E402
from db.write_params import ExecutionResult, TaskExecutionFields  # noqa: E402
from routers import executions, schedules  # noqa: E402
from services import turn_tier_service as T  # noqa: E402

pytestmark = pytest.mark.unit

HELD_AT_OWNER_TIER = ["member", "delegated"]


@pytest.fixture
def runs(world, monkeypatch):  # noqa: F811
    """The owner's and the member's finished runs, the agent's key, and a reader."""
    app = FastAPI()
    for router in (executions.router, schedules.router):
        app.include_router(router)
    client = TestClient(app)
    monkeypatch.setitem(executions.viewer_own_rows.__globals__, "list_all_agents_fast",
                        lambda: [{"name": n} for n in (world.agent, world.hub)])
    key = db.create_agent_mcp_api_key(world.agent, world.email["owner"]).api_key
    done = {}
    for who in ("owner", "member"):
        done[who] = _turn(world, "chat", who)
        db.update_execution_status(done[who], "success", ExecutionResult(
            response="r", execution_log=f'[{{"text": "{who}"}}]'))

    def get(path, turn=None):
        headers = {"Authorization": f"Bearer {key}", **({"X-Trinity-Execution-Id": turn} if turn else {})}
        return client.get(path, headers=headers)
    return SimpleNamespace(done=done, get=get, base=f"/api/agents/{world.agent}/executions")


def _start(w, name):
    eid = TURNS[name][0](w)
    db.update_execution_status(eid, "running")
    return eid


def _reads(r, turn, run):
    codes = {r.get(f"{r.base}/{run}{tail}", turn).status_code for tail in ("", "/log")}
    listed = {run in {row["id"] for row in r.get(path, turn).json()} for path in (r.base, "/api/executions")}
    assert len(codes) == 1 and len(listed) == 1, (codes, listed)
    return codes.pop(), listed.pop()


@pytest.mark.parametrize("name", HELD_AT_OWNER_TIER)
def test_the_owners_runs_are_closed_to_a_held_turn(world, runs, name):  # noqa: F811
    turn = _start(world, name)
    assert _reads(runs, turn, runs.done["owner"]) == (200, True)     # no list: as before
    _keep(world)
    assert _reads(runs, turn, runs.done["owner"]) == (404, False)
    assert _reads(runs, None, runs.done["owner"]) == (404, False)    # and with the turn left out


def test_a_member_still_reads_their_own_runs(world, runs):  # noqa: F811
    _keep(world)
    assert _reads(runs, _start(world, "member"), runs.done["member"]) == (200, True)


@pytest.mark.parametrize("name", HELD_AT_OWNER_TIER)
def test_a_held_turn_reads_its_own_row_and_the_runs_it_started(world, runs, name):  # noqa: F811
    _keep(world)
    turn = _start(world, name)
    started = db.create_task_execution(agent_name=world.hub, message="x", triggered_by="agent", fields=TaskExecutionFields(
        source_user_id=world.ids["mate"], source_agent_name=world.agent, continues_execution_id=turn)).id
    db.add_agent_permission(world.agent, world.hub, world.email["owner"])
    for name_, run in ((world.agent, turn), (world.hub, started)):
        assert runs.get(f"/api/agents/{name_}/executions/{run}/log", turn).status_code == 200


def test_a_later_message_of_a_member_reads_the_result_of_an_earlier_run(world, runs):  # noqa: F811
    """On an agent the member cannot open: their rows are not listed there."""
    _keep(world)
    db.add_agent_permission(world.agent, world.hub, world.email["owner"])
    earlier = db.create_task_execution(
        agent_name=world.hub, message="x", triggered_by="agent", fields=TaskExecutionFields(
            source_user_id=world.ids["member"], source_agent_name=world.agent)).id
    db.update_execution_status(earlier, "success", ExecutionResult(response="done"))
    resp = runs.get(f"/api/agents/{world.hub}/executions/{earlier}", _start(world, "member"))
    assert resp.status_code == 200 and resp.json()["response"] == "done"


@pytest.mark.parametrize("name", ["owner", "admin", "owner_schedule"])
def test_the_owners_own_turn_reads_everything(world, runs, name):  # noqa: F811
    _keep(world)
    turn = _start(world, name)
    for who in ("owner", "member"):
        assert _reads(runs, turn, runs.done[who]) == (200, True)


@pytest.mark.parametrize("tier, kind, held", [
    (T.OWNER, None, False), (T.OWNER, T.MEMBER, True), (T.OWNER, T.DELEGATED, True), (T.OWNER, T.SEAT, True),
    (T.SHARE, T.PERSON, True), (T.SHARE, T.VISITOR, True), (T.UNKNOWN, None, False)])
def test_whose_reads_are_a_persons(world, tier, kind, held):  # noqa: F811
    """A rating nobody could make opens nothing by id: the answer also grants."""
    assert T.reads_as_person(db, world.agent, tier, kind) is T.held_to_person(tier, kind)
    _keep(world)
    assert T.reads_as_person(db, world.agent, tier, kind) is held


def test_the_owners_runs_beside_a_held_turn_read_as_its_person(world, runs):  # noqa: F811
    """The price of not trusting the header, as for a shared person's turn."""
    _keep(world)
    owners = _start(world, "owner")
    assert _reads(runs, owners, runs.done["owner"]) == (200, True)
    held = _start(world, "member")
    assert _reads(runs, owners, runs.done["owner"]) == (404, False)
    db.update_execution_status(held, "success")
    assert _reads(runs, owners, runs.done["owner"]) == (200, True)


def test_a_held_turn_that_has_ended_still_reads_as_its_person_by_its_name(world, runs):  # noqa: F811
    _keep(world)
    turn = _start(world, "member")
    db.update_execution_status(turn, "success")
    assert _reads(runs, turn, runs.done["owner"]) == (404, False)
    assert _reads(runs, turn, runs.done["member"]) == (200, True)


def test_a_wake_of_a_held_turn_reads_what_that_turn_started(world, runs):  # noqa: F811
    _keep(world)
    root = _start(world, "member")
    db.add_agent_permission(world.agent, world.hub, world.email["owner"])
    started = db.create_task_execution(agent_name=world.hub, message="x", triggered_by="agent", fields=TaskExecutionFields(
        source_user_id=world.ids["mate"], source_agent_name=world.agent, continues_execution_id=root)).id
    db.update_execution_status(root, "success")
    wake = _turn(world, "caller_wake", continues_execution_id=root)
    db.update_execution_status(wake, "running")
    assert runs.get(f"/api/agents/{world.hub}/executions/{started}/log", wake).status_code == 200


@pytest.mark.parametrize("name", HELD_AT_OWNER_TIER)
def test_without_a_list_such_a_turn_has_no_reach_of_its_own(world, runs, name):  # noqa: F811
    """`acting_turn_reach` answers None before it asks whose conversation the
    turn is, so a member's earlier run is read as before: whole, by the agent's
    own access, the same answer the owner's turn gets."""
    db.add_agent_permission(world.agent, world.hub, world.email["owner"])
    earlier = db.create_task_execution(
        agent_name=world.hub, message="x", triggered_by="agent", fields=TaskExecutionFields(
            source_user_id=world.ids["member"], source_agent_name=world.agent)).id
    db.update_execution_status(earlier, "success", ExecutionResult(response="done"))
    path = f"/api/agents/{world.hub}/executions/{earlier}"
    owners = _start(world, "owner")
    before = runs.get(path, owners)
    db.update_execution_status(owners, "success")
    turn = _start(world, name)
    key = SimpleNamespace(id=world.ids["owner"], username=world.email["owner"], role="creator", mcp_scope="agent",
                          agent_name=world.agent, _acting_execution_id=turn)
    for scope in (None, world.ids["member"]):
        assert dep.acting_turn_reach(key, scope) is None
    now = runs.get(path, turn)
    assert before.status_code == now.status_code == 200 and now.json() == before.json()
    _keep(world)
    assert dep.acting_turn_reach(key, world.ids["member"]) is not None    # the list is what opens it
