"""A run an agent's key starts without naming a running turn
(abilityai/trinity-enterprise#1803).

An agent's key resolves to the agent's owner. A request that names no running
turn of that agent does not say who is behind it, so while a turn that is not
the owner's own runs there (a visitor's, a shared person's, a seated person's,
a member's, a delegated one) the run it starts records nobody and is rated a
shared person with nobody behind it. The rule asks about the key's agent, never
about the target, so a call to another agent and the call back are rated the
same way. The label the request chose (`manual`, `mcp`, `a2a`) lifts nothing.

Unchanged: a request that names its running turn, an agent on which only the
owner's own turns run, and every caller that is not an agent's key.

Real users, agents, keys, permissions, the real `get_current_user` and the real
`turn_actor` on a real database. Task and fan-out go over HTTP; chat, A2A and the
room wake are called at the function that says who the run is for. Doubles: the
capacity manager, Docker, the hop to the container and the room's own reads.
"""
# ruff: noqa: E402, F811 - the path is set first; pytest fixtures are imported by name
from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

_UNIT = Path(__file__).resolve().parent
if str(_UNIT) not in sys.path:
    sys.path.insert(0, str(_UNIT))

from database import db
from db_models import McpApiKeyCreate
from routers import a2a as a2a_router
from services import chat_execution_service as CE
from services import fan_out_service as FO
from services import turn_tier_service as T
from test_ent1857_agent_handoff_admin_role import (  # noqa: F401 - three of them are fixtures
    _agent, _headers, _no_providers, _person, _principal, _rate, _row, _row_for, client, post)

pytestmark = pytest.mark.unit

OWNER = (T.OWNER, None, None)
VISITOR = (T.SHARE, T.VISITOR, None)
NOBODY = (T.SHARE, T.PERSON, None)

KINDS = ["visitor", "visitor-with-the-shell", "shared-person", "seated", "member", "delegated"]
RUNNING = pytest.mark.parametrize("kind", KINDS)
# How a request reaches `/task`: through the platform's MCP tool, which says
# which agent calls, or plainly, which leaves the row labelled `manual`.
LABELLED = pytest.mark.parametrize("labelled", [True, False], ids=["mcp-tool", "plain-request"])


@pytest.fixture
def e():
    """`a` and `b` belong to one owner and may call each other. `mate` is shared
    `a` only; `guest` can open neither."""
    owner, mate, guest = (_person("creator", "owner"), _person("operator", "mate"),
                          _person("operator", "guest"))
    a, b = _agent("a", owner), _agent("b", owner)
    db.share_agent(a.name, owner.username, mate.username)
    for caller, callee in ((a, b), (b, a)):
        db.add_agent_permission(caller.name, callee.name, created_by=owner.username)
    return SimpleNamespace(owner=owner, mate=mate, guest=guest, a=a, b=b)


def _start(e, kind):
    """A turn of this kind, running on `a`, and how it is rated."""
    a, mate = e.a.name, e.mate.id
    theirs = lambda _db, uid, agent: (uid, agent) == (mate, a)  # noqa: E731
    if kind.startswith("visitor"):
        db.set_guardrails_config(a, {"visitor_shell": kind == "visitor-with-the-shell"})
        turn, rated = _row(a, "telegram", source_channel="telegram"), VISITOR
    elif kind == "shared-person":
        turn, rated = _row(a, "chat", source_user_id=mate), (T.SHARE, T.PERSON, mate)
    elif kind == "seated":
        T.register_seat_reach_provider(theirs)
        turn, rated = _row(a, "chat", source_user_id=mate), (T.OWNER, T.SEAT, mate)
    elif kind == "member":
        T.register_person_tier_provider(theirs)
        turn, rated = _row(a, "chat", source_user_id=mate), (T.OWNER, T.MEMBER, mate)
    else:
        turn = _row(a, source_user_id=e.guest.id, source_agent_name=e.b.name, source_mcp_key_id=e.b.key_id)
        rated = (T.OWNER, T.DELEGATED, e.guest.id)
    assert _rate(turn) == rated, "the turn is not the one this case is about"
    return turn


def _end(row):
    assert db.update_execution_status(row.id, "success")


def _task(client, caller, target, *, turn=None, labelled=True):
    """`/task` with `caller`'s key; the stored row."""
    message = "m" + uuid.uuid4().hex
    resp = client.post(f"/api/agents/{target.name}/task", json={"message": message, "async_mode": True},
                       headers=_headers(caller.token, source=caller.name if labelled else None, turn=turn))
    assert resp.status_code == 200, resp.text
    row = _row_for(target.name, message)
    assert row.triggered_by == ("manual" if not labelled else
                                "self_task" if caller.name == target.name else "agent")
    return row


def _ended_owner_turn(e):
    turn = _row(e.a.name, "chat", source_user_id=e.owner.id)
    assert _rate(turn) == OWNER
    _end(turn)
    return turn.id


def _queued_owner_turn(e):
    turn = _row(e.a.name, "chat", source_user_id=e.owner.id)
    from db_harness import run
    run("UPDATE schedule_executions SET status = 'queued' WHERE id = :i", i=turn.id)
    return turn.id


def _another_agents_turn(e):
    return _row(e.b.name, "chat", source_user_id=e.owner.id).id


# What a request can send that names no running turn of `a`.
NAMES_NO_RUNNING_TURN = {
    "no-id": lambda e: None,
    "manual": lambda e: "manual",
    "made-up-id": lambda e: "no-such-turn",
    "an-ended-turn": _ended_owner_turn,
    "a-queued-turn": _queued_owner_turn,
    "another-agents-turn": _another_agents_turn,
}


# --- beside a turn that is not the owner's own ------------------------------------

@RUNNING
@LABELLED
@pytest.mark.parametrize("target", ["a", "b"], ids=["its-own-agent", "another-agent"])
def test_a_task_that_names_no_running_turn_is_nobodys(client, e, kind, target, labelled):
    _start(e, kind)
    for what, make in NAMES_NO_RUNNING_TURN.items():
        row = _task(client, e.a, getattr(e, target), turn=make(e), labelled=labelled)
        assert (row.source_user_id, row.source_user_email) == (None, None), what
        assert _rate(row) == NOBODY, what
        _end(row)   # so the next case is judged on the first turn alone


@LABELLED
def test_the_runs_rating_outlives_the_turn_it_was_started_beside(client, e, labelled):
    turn = _start(e, "visitor-with-the-shell")
    row = _task(client, e.a, e.a, labelled=labelled)
    _end(turn)
    assert _rate(row) == NOBODY
    assert T.shell_allowed(db, e.a.name, *_rate(row)[:2]) is False


def test_several_such_turns_give_the_run_to_none_of_them(client, e):
    _start(e, "shared-person")
    _row(e.a.name, "telegram", source_channel="telegram")
    _row(e.a.name, "chat", source_user_id=e.owner.id)
    row = _task(client, e.a, e.a)
    assert row.source_user_id is None and _rate(row) == NOBODY


def test_one_request_gets_one_answer(client, e):
    """A start that is held, queued or carried on in the background records who
    it is for more than once. The turn beside it may end in between."""
    turn = _start(e, "seated")
    sender = _principal(client, e.a.token)
    assert T.turn_origin_user_id(db, sender) is None
    _end(turn)
    assert T.turn_origin_user_id(db, sender) is None
    assert T.turn_origin_email(db, sender, sender.email) is None
    assert T.turn_origin_execution_id(db, sender) is None
    assert T.turn_origin_is_unnamed_person(db, sender) is True


def test_turns_that_cannot_be_read_count_as_not_the_owners(client, e, monkeypatch):
    def unreadable(*_a, **_k):
        raise RuntimeError("unreadable")
    monkeypatch.setattr(db, "get_running_turn_attribution", unreadable)
    assert T.turn_origin_user_id(db, _principal(client, e.a.token)) is None


# --- through another agent and back -----------------------------------------------

@RUNNING
@LABELLED
@pytest.mark.parametrize("names_its_turn", [True, False], ids=["b-names-its-turn", "b-names-none"])
def test_the_way_through_another_agent_does_not_give_the_owners_rating(
        client, e, kind, labelled, names_its_turn):
    _start(e, kind)
    there = _task(client, e.a, e.b, labelled=labelled)
    back = _task(client, e.b, e.a, turn=there.id if names_its_turn else None, labelled=labelled)
    assert _rate(there) == NOBODY
    assert _rate(back) == NOBODY


@LABELLED
def test_the_called_agent_answers_for_the_person_it_was_called_for(client, e, labelled):
    """The first call names its turn, so `b` works for the shared person at its
    own tier (the delegation rule). A call `b` then makes without naming that
    turn is not the owner's."""
    turn = _start(e, "shared-person")
    there = _task(client, e.a, e.b, turn=turn.id)
    assert _rate(there) == (T.OWNER, T.DELEGATED, e.mate.id)
    assert _rate(_task(client, e.b, e.a, labelled=labelled)) == NOBODY


# --- the other ways an agent's key starts a run -----------------------------------

@RUNNING
def test_a_fan_out_is_nobodys(client, e, kind, monkeypatch):
    _start(e, kind)
    monkeypatch.setattr(FO, "get_task_execution_service", lambda: SimpleNamespace(
        execute_task=AsyncMock(return_value=SimpleNamespace(status="success", error_code=None))))
    monkeypatch.setattr(FO, "wait_for_fan_out_batch", AsyncMock(return_value=None))
    resp = client.post(f"/api/agents/{e.a.name}/fan-out", headers=_headers(e.a.token),
                       json={"tasks": [{"id": "x", "message": "one"}]})
    assert resp.status_code == 200, resp.text
    legs = db.get_fan_out_executions(e.a.name, resp.json()["fan_out_id"])
    assert [_rate(db.get_execution(leg["id"])) for leg in legs] == [NOBODY]


def _chat(client, e, *, turn=None, source=None, via=None):
    """The real `/chat` row, for the principal the real auth entry point builds."""
    from models import ChatMessageRequest
    context = asyncio.run(CE.prepare_chat_execution(
        name=e.a.name, request=ChatMessageRequest(message="hello"),
        current_user=_principal(client, e.a.token, turn), x_source_agent=source, x_via_mcp=via,
        idem=SimpleNamespace(enabled=False, replay=False),
        chat_execution_id=f"q-{uuid.uuid4().hex[:10]}",
        capacity_result=SimpleNamespace(state="admitted"), queue_result="running"))
    return db.get_execution(context.task_execution_id)


@RUNNING
@pytest.mark.parametrize("via", ["true", None], ids=["mcp-header", "no-header"])
def test_a_chat_is_nobodys(client, e, kind, via):
    """With the MCP header and no calling agent the row is labelled `mcp`, as a
    keyless visitor's is: it gets no visitor's shell either."""
    _start(e, kind)
    row = _chat(client, e, via=via)
    assert row.triggered_by == ("mcp" if via else "chat")
    assert _rate(row) == NOBODY


@RUNNING
def test_a_room_post_wakes_the_agent_for_nobody(post, e, kind):
    _start(e, kind)
    assert _rate(post(e.b.name, e.a.token)) == NOBODY


@RUNNING
def test_an_a2a_task_is_nobodys_and_its_sender_can_still_read_it(client, e, kind):
    _start(e, kind)
    sender = _principal(client, e.a.token)
    row = db.get_execution(a2a_router._mint_a2a_execution(e.b.name, "hi", sender, model="m"))
    assert row.triggered_by == "a2a" and _rate(row) == NOBODY
    assert a2a_router._bearer_started_by(row, sender) is True
    assert a2a_router._bearer_started_by(row, _principal(client, e.b.token)) is False
    assert a2a_router._bearer_started_by(row, _principal(client, e.owner.token)) is False


def test_an_a2a_run_dispatched_without_a_row_is_nobodys(client, e, monkeypatch):
    """The streaming answer has no row before the dispatch, which then writes it."""
    _start(e, "shared-person")
    sent = {}

    async def dispatch(**kwargs):
        sent.update(kwargs)
    monkeypatch.setattr(a2a_router, "dispatch_and_await_terminal", dispatch)
    asyncio.run(a2a_router._run_a2a_task(e.b.name, "hi", _principal(client, e.a.token)))
    assert (sent["source_user_id"], sent["source_user_email"]) == (None, None)
    assert sent["source_mcp_key_id"] == e.a.key_id


def test_an_a2a_task_sent_in_a_named_turn_is_that_persons(client, e):
    turn = _start(e, "shared-person")
    sender = _principal(client, e.a.token, turn.id)
    row = db.get_execution(a2a_router._mint_a2a_execution(e.b.name, "hi", sender, model="m"))
    assert _rate(row) == (T.SHARE, T.PERSON, e.mate.id)
    assert a2a_router._bearer_started_by(row, sender) is True


@RUNNING
def test_a_phone_call_asks_as_for_any_turn_nobody_is_named_in(client, e, kind):
    _start(e, kind)
    assert T.turn_origin_is_unnamed_person(db, _principal(client, e.a.token)) is True


# --- a row that names nobody, whatever label its request chose --------------------

@LABELLED
def test_what_a_visitors_named_turn_sends_on_is_a_shared_persons(client, e, labelled):
    turn = _start(e, "visitor-with-the-shell")
    assert _rate(_task(client, e.a, e.a, turn=turn.id, labelled=labelled)) == NOBODY


@pytest.mark.parametrize("trigger", ["manual", "mcp", "a2a"])
def test_a_key_that_is_gone_or_unreadable_still_lifts_nothing(e, trigger, monkeypatch):
    row = _row(e.a.name, trigger, source_mcp_key_id="no-such-key")
    assert _rate(row) == NOBODY

    def unreadable(_key_id):
        raise RuntimeError("unreadable")
    monkeypatch.setattr(db, "get_mcp_key_scope", unreadable)
    assert _rate(row) == NOBODY


def test_a_connector_keys_turn_is_still_a_visitors(e):
    key = db.regenerate_connector_key(e.a.name, e.owner.id)
    from db_harness import scalar
    key_id = scalar("SELECT id FROM mcp_api_keys WHERE agent_name = :a AND scope = 'connector'", a=e.a.name)
    assert key and _rate(_row(e.a.name, "mcp", source_mcp_key_id=key_id)) == VISITOR


@pytest.mark.parametrize("trigger, rated", [("manual", OWNER), ("mcp", VISITOR), ("a2a", VISITOR)])
def test_a_row_no_key_sent_reads_its_label_as_before(e, trigger, rated):
    assert _rate(_row(e.a.name, trigger)) == rated


@pytest.mark.parametrize("trigger", ["reminder", "loop"])
def test_what_the_agents_key_set_up_earlier_still_fires_as_the_owners(e, trigger):
    _start(e, "shared-person")
    assert _rate(_row(e.a.name, trigger, source_user_id=e.owner.id, source_mcp_key_id=e.a.key_id)) == OWNER


# --- what does not change ---------------------------------------------------------

@LABELLED
@pytest.mark.parametrize("target", ["a", "b"])
def test_a_task_that_names_its_running_turn_carries_that_turns_person(client, e, labelled, target):
    for kind in ("shared-person", "seated", "member", "delegated"):
        turn = _start(e, kind)
        row = _task(client, e.a, getattr(e, target), turn=turn.id, labelled=labelled)
        assert row.source_user_id == (e.guest if kind == "delegated" else e.mate).id, kind
        _end(row)
        _end(turn)
        T.clear_person_tier_providers()


@LABELLED
@RUNNING
def test_the_owners_turn_that_names_itself_keeps_its_rating_beside_another(client, e, kind, labelled):
    """What the owner's own and scheduled turns start through the platform's
    tools, which send the turn's id, is not touched."""
    _start(e, kind)
    mine = _row(e.a.name, "schedule")
    for target in (e.a, e.b):
        assert _rate(_task(client, e.a, target, turn=mine.id, labelled=labelled)) == OWNER


@LABELLED
@pytest.mark.parametrize("target", ["a", "b"])
def test_with_only_the_owners_turns_running_a_nameless_task_is_the_owners(client, e, labelled, target):
    _row(e.a.name, "chat", source_user_id=e.owner.id)
    _row(e.a.name, "schedule")
    _start(SimpleNamespace(a=e.b, b=e.a, mate=e.guest, guest=e.mate), "visitor")   # on the other agent
    assert _rate(_task(client, e.a, getattr(e, target), labelled=labelled)) == OWNER


@LABELLED
def test_once_the_other_turn_has_ended_a_nameless_task_is_the_owners(client, e, labelled):
    """Stated, not wished for: nothing on such a request says it is not the
    owner's own. Only a credential that ends with its turn would."""
    _end(_start(e, "visitor-with-the-shell"))
    assert _rate(_task(client, e.a, e.a, labelled=labelled)) == OWNER


def test_people_and_the_system_agent_are_not_held_by_a_turn_running_there(client, e):
    _start(e, "shared-person")
    key = db.create_mcp_api_key(e.owner.username, McpApiKeyCreate(name="mine"))
    for token in (e.owner.token, key.api_key):
        assert T.turn_origin_user_id(db, _principal(client, token)) == e.owner.id
    system = SimpleNamespace(id=e.owner.id, mcp_scope="system", agent_name=None)
    assert T.turn_origin_user_id(db, system) == e.owner.id
