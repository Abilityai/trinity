"""Whose Session conversations and saved chat an agent's key reaches, and when it
reaches the container's shared state, which holds every user's turns.

An agent's key resolves to the agent's owner. It reaches the owner's
conversations only while no turn but the owner's own runs on its agent; while
any other turn runs it reaches nobody's, whatever turn the call names. An
admin's turn counts as the owner's. People who sign in, and keys a person holds,
are unchanged.

Real rows on a real database, the real `get_current_user`, real agent keys and
the real routes; the container and the model turn are stand-ins.
Related flows: docs/memory/feature-flows/session-tab.md,
docs/memory/feature-flows/persistent-chat-tracking.md
"""
from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_UNIT = Path(__file__).resolve().parent
if str(_UNIT) not in sys.path:
    sys.path.insert(0, str(_UNIT))

from db_harness import db_backend, run as _hrun, scalar as _scalar  # noqa: E402,F401 - a fixture
import test_ent1837_chat_conversation as _CHAT  # noqa: E402 - the chat route's harness
from test_ent751_gate_entries import FIN, OWNER, OWNER_EMAIL, REQ, world  # noqa: E402,F401 - a fixture
from test_ent1837_chat_conversation import SHARED, SHARED_EMAIL, w  # noqa: E402,F401 - a fixture

import dependencies  # noqa: E402
import services.chat_execution_service as _CE  # noqa: E402
from database import db  # noqa: E402
from db.write_params import ExecutionResult, TaskExecutionFields  # noqa: E402
from db_models import McpApiKeyCreate, ScheduleCreate, SessionMessageInsert, UserCreate  # noqa: E402
from routers import agents, chat, public, sessions  # noqa: E402
from services import turn_tier_service as T  # noqa: E402
from services.execution_envelope import TaskExecutionResult  # noqa: E402
from utils.read_narrowing import HEADER as NARROWED, ReadNarrowedMiddleware  # noqa: E402

pytestmark = pytest.mark.unit

TURN = "X-Trinity-Execution-Id"
PEOPLE = ("owner", "admin", "seated", "member", "shared", "outsider")
CONVERSATION = "conversation-of-the-owner"
# Taken before the harness replaces them with stand-ins.
_REAL_SYNC, _REAL_ASYNC = _CE._dispatch_sync, _CE._dispatch_async


# ---------------------------------------------------------------------------
# The world: one agent, and a note in everybody's conversations with it
# ---------------------------------------------------------------------------

@pytest.fixture
def rooms(db_backend, monkeypatch):  # noqa: F811
    tag = uuid.uuid4().hex[:8]
    mail = {who: f"{who}-{tag}@example.com" for who in PEOPLE}
    for who, email in mail.items():
        db.create_user(UserCreate(username=email, email=email, role="admin" if who == "admin" else "creator"))
    ids = {who: db.get_user_by_username(email)["id"] for who, email in mail.items()}
    agent, caller = f"rooms-{tag}", f"caller-{tag}"
    for name in (agent, caller):
        db.register_agent_owner(name, mail["owner"])
    for who in ("seated", "member", "shared"):
        db.share_agent(agent, mail["owner"], mail[who])
    monkeypatch.setattr(T, "_seat_reach_provider", lambda _db, uid, name: uid == ids["seated"] and name == agent)
    monkeypatch.setattr(T, "_person_tier_provider", lambda _db, uid, name: uid == ids["member"] and name == agent)

    async def _idle(*_a):
        return False

    monkeypatch.setattr(sessions, "is_session_tab_enabled", lambda: True)
    monkeypatch.setattr(sessions, "_is_turn_in_flight", _idle)
    monkeypatch.setattr(sessions, "get_session_cleanup_service", lambda: SimpleNamespace(reap_jsonl=AsyncMock()))
    monkeypatch.setattr(sessions, "get_agent_runtime", lambda name: "claude-code")
    monkeypatch.setattr(sessions.model_source_provider, "validate_dispatch", lambda name, model, *a, **k: model)
    monkeypatch.setattr(sessions.model_source_provider, "check_turn", AsyncMock())
    turn = AsyncMock(return_value=SimpleNamespace(real_uuid="kept", fallback_fired=False, fallback_reason=None, result=TaskExecutionResult(
        execution_id="run", status="success", response="the reply", cost=0.01, context_used=1,
        context_max=10, session_id="kept", execution_log="[]", raw_response={"metadata": {}})))
    monkeypatch.setattr(sessions, "run_resumable_turn", turn)
    monkeypatch.setattr(chat, "get_agent_container", lambda name: SimpleNamespace(status="running"))
    monkeypatch.setattr(chat, "get_agent_runtime", lambda name: "claude-code")
    monkeypatch.setattr(chat.model_source_provider, "validate_dispatch", lambda name, model, *a, **k: model)
    monkeypatch.setattr(chat.model_source_provider, "check_turn", AsyncMock())
    monkeypatch.setattr(chat, "is_pull_pilot_agent", lambda name: True)
    monkeypatch.setattr(public, "_validate_public_link", lambda token: {"agent_name": agent})
    task = AsyncMock(return_value={"response": "ok"})
    monkeypatch.setattr(chat.chat_execution_service, "dispatch_parallel_task", task)

    app = FastAPI()
    app.add_middleware(ReadNarrowedMiddleware)
    for module in (chat, sessions, public, agents):
        app.include_router(module.router)
    room = {}
    for who in PEOPLE:
        session = db.create_session(agent, ids[who], mail[who])
        db.add_session_message(SessionMessageInsert(
            session_id=session.id, agent_name=agent, user_id=ids[who], user_email=mail[who],
            role="assistant", content=f"note-{who}"))
        saved = db.get_or_create_chat_session(agent, ids[who], mail[who])
        db.add_chat_message(saved.id, agent, ids[who], mail[who], "assistant", f"note-{who}")
        room[who] = SimpleNamespace(session=session.id, saved=saved.id)
    run = db.create_task_execution(agent_name=agent, message="note", triggered_by="session",
                                   fields=TaskExecutionFields(source_user_id=ids["owner"])).id
    db.update_execution_status(run, "success", ExecutionResult(response="ok", claude_session_id=CONVERSATION))
    key = db.create_agent_mcp_api_key(agent, mail["owner"]).api_key
    return SimpleNamespace(agent=agent, caller=caller, mail=mail, ids=ids, room=room, key=key, turn=turn,
                           task=task, client=TestClient(app, raise_server_exceptions=False))


def _run_of(r, trigger, who=None, **fields):
    if who:
        fields["source_user_id"] = r.ids[who]
    return db.create_task_execution(agent_name=r.agent, message="work", triggered_by=trigger,
                                    fields=TaskExecutionFields(**fields)).id


def _scheduled(r, who):
    schedule = db.create_schedule(r.agent, r.mail[who], ScheduleCreate(
        name=f"weekly-{who}", cron_expression="0 9 * * 1", message="work"))
    return db.create_schedule_execution(schedule.id, r.agent, "work", triggered_by="schedule").id


OTHERS = {
    "seated": lambda r: [_run_of(r, "chat", "seated")],
    "seated_schedule": lambda r: [_scheduled(r, "seated")],
    "member": lambda r: [_run_of(r, "chat", "member")],
    "shared": lambda r: [_run_of(r, "chat", "shared")],
    "shared_schedule": lambda r: [_scheduled(r, "shared")],
    "delegated": lambda r: [_run_of(r, "agent", "outsider", source_agent_name=r.caller)],
    "visitor": lambda r: [_run_of(r, "telegram")],
    "visitor_with_shell": lambda r: [_run_of(r, "telegram")],
    "nobody": lambda r: [_run_of(r, "agent", source_agent_name=r.caller)],
    "two_people": lambda r: [_run_of(r, "chat", "shared"), _run_of(r, "chat", "seated")],
    "owner_beside": lambda r: [_run_of(r, "chat", "member"), _run_of(r, "chat", "owner")],
}
OWNERS = {
    "owner": lambda r: [_run_of(r, "chat", "owner")],
    "owner_schedule": lambda r: [_scheduled(r, "owner")],
    "reminder": lambda r: [_run_of(r, "reminder")],
    "webhook": lambda r: [_run_of(r, "webhook")],
    "admin": lambda r: [_run_of(r, "chat", "admin")],
    "none": lambda r: [],
}


def _each_turn(r, turns):
    """Every turn of `turns` in its own time, once named by the call and once not."""
    for name, start in turns.items():
        db.set_guardrails_config(r.agent, {T.VISITOR_SHELL_KEY: name == "visitor_with_shell"})
        running = start(r)
        for eid in running:
            db.update_execution_status(eid, "running")
        for named in (running[-1:] or [None]) + [None]:
            headers = {"Authorization": f"Bearer {r.key}", **({TURN: named} if named else {})}
            yield f"{name}/{'named' if named else 'not named'}", headers
        for eid in running:
            db.update_execution_status(eid, "success")


def _rows(r):
    """Every conversation of the agent: whose, how many messages, open or not."""
    out = {}
    for who in PEOPLE:
        kept = db.get_session(r.room[who].session)
        saved = db.get_chat_session(r.room[who].saved)
        out[who] = (kept and (kept.message_count, kept.cached_claude_session_id), saved.message_count, saved.status,
                    len(db.list_sessions(agent_name=r.agent, user_id=r.ids[who])))
    return out


def _door(r, name, who="owner"):
    """One route on `who`'s conversation: method, path, body."""
    at, room = f"/api/agents/{r.agent}", r.room[who]
    return {
        "list": ("GET", f"{at}/sessions", None),
        "open": ("GET", f"{at}/sessions/{room.session}", None),
        "message": ("POST", f"{at}/sessions/{room.session}/message", {"message": "more"}),
        "reset": ("POST", f"{at}/sessions/{room.session}/reset", None),
        "delete": ("DELETE", f"{at}/sessions/{room.session}", None),
        "create": ("POST", f"{at}/session", {}),
        "saved": ("GET", f"{at}/chat/history/persistent", None),
        "saved_list": ("GET", f"{at}/chat/sessions", None),
        "saved_open": ("GET", f"{at}/chat/sessions/{room.saved}", None),
        "saved_close": ("POST", f"{at}/chat/sessions/{room.saved}/close", None),
        "history": ("GET", f"{at}/chat/history", None),
        "link_list": ("GET", "/api/public/sessions/link", None),
        "link_open": ("GET", f"/api/public/sessions/link/{room.saved}", None),
        "continue": ("POST", f"{at}/task", {"message": "more", "resume_session_id": CONVERSATION}),
    }[name]


LISTS = ("list", "saved", "saved_list", "history", "link_list")
BY_ID = ("open", "message", "reset", "delete", "saved_open", "saved_close", "link_open", "continue")
DOORS = LISTS + BY_ID + ("create",)
OWNER_TIER = ("history", "saved_open", "saved_close")


def _call(r, door, headers, who="owner"):
    method, path, body = _door(r, door, who)
    return r.client.request(method, path, headers=headers, json=body)


def _shows(r, answer):
    return [who for who in PEOPLE
            if any(mark in answer.text for mark in (f"note-{who}", r.room[who].session, r.room[who].saved))]


# ---------------------------------------------------------------------------
# 1. In a turn that is not the owner's
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("door", DOORS)
def test_in_another_turn_the_key_reaches_nobodys_conversation(rooms, door):
    r, before, wrong, reached = rooms, _rows(rooms), {}, set()
    for turn, headers in _each_turn(r, OTHERS):
        answer = _call(r, door, headers)
        if answer.status_code == 403 and door in OWNER_TIER:
            continue  # such a route refuses the whole turn before the handler
        reached.add(turn.split("/")[0])
        expected = 200 if door in LISTS else 403 if door == "create" else 404
        if answer.status_code != expected or _shows(r, answer) or not answer.headers.get(NARROWED):
            wrong[turn] = (answer.status_code, _shows(r, answer))
    assert wrong == {}
    assert {"member", "delegated"} <= reached
    assert door in OWNER_TIER or reached == set(OTHERS)
    assert _rows(r) == before
    r.turn.assert_not_called()
    r.task.assert_not_called()


@pytest.mark.parametrize("door", DOORS)
def test_an_owner_who_is_an_admin_is_covered_too(rooms, door):
    """An agent's key carries its owner's role."""
    r = rooms
    _hrun("UPDATE users SET role = 'admin' WHERE id = :i", i=r.ids["owner"])
    before = _rows(r)
    for turn, headers in _each_turn(r, {"member": OTHERS["member"], "seated": OTHERS["seated"]}):
        answer = _call(r, door, headers)
        assert answer.status_code in ((200, 403) if door in LISTS else (403, 404)), (turn, answer.status_code)
        assert _shows(r, answer) == [], turn
    assert _rows(r) == before
    r.turn.assert_not_called()
    r.task.assert_not_called()


@pytest.mark.parametrize("door", ("open", "saved_open", "saved_close", "link_open", "reset", "message", "delete"))
def test_in_another_turn_the_key_does_not_reach_that_turns_person(rooms, door):
    r, before = rooms, _rows(rooms)
    for who in ("seated", "member", "shared"):
        for turn, headers in _each_turn(r, {who: OTHERS[who]}):
            answer = _call(r, door, headers, who)
            assert answer.status_code in (403, 404) and _shows(r, answer) == [], (turn, answer.status_code)
    assert _rows(r) == before


@pytest.mark.parametrize("door", BY_ID)
def test_a_conversation_that_exists_and_one_that_does_not_answer_alike(rooms, door):
    r = rooms
    for turn, headers in _each_turn(r, {"member": OTHERS["member"]}):
        there = _call(r, door, headers)
        method, path, body = _door(r, door)
        for known in (r.room["owner"].session, r.room["owner"].saved):
            path = path.replace(known, "no-such-conversation")
        if door == "continue":
            body = {**body, "resume_session_id": "no-such-conversation"}
        missing = r.client.request(method, path, headers=headers, json=body)
        assert (there.status_code, there.json(), there.headers.get(NARROWED)) == (
            missing.status_code, missing.json(), missing.headers.get(NARROWED)), turn
        assert there.headers.get(NARROWED)


def test_a_new_conversation_is_refused_with_a_reason(rooms):
    for _turn, headers in _each_turn(rooms, {"shared": OTHERS["shared"]}):
        answer = _call(rooms, "create", headers)
        assert answer.status_code == 403
        assert answer.json()["detail"]["code"] == "no_conversation_in_this_turn"


@pytest.mark.parametrize("door", ("list", "open", "saved", "create"))
def test_a_ledger_that_cannot_be_read_reaches_nothing(rooms, monkeypatch, door):
    def _broken(*_a, **_k):
        raise RuntimeError("no database")

    before = _rows(rooms)
    monkeypatch.setattr(db, "get_running_turn_attribution", _broken, raising=False)
    answer = _call(rooms, door, {"Authorization": f"Bearer {rooms.key}"})
    assert _shows(rooms, answer) == [] and answer.status_code in (200, 403, 404)
    assert _rows(rooms) == before


# ---------------------------------------------------------------------------
# 2. What does not change
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("door", LISTS + ("open", "saved_open", "link_open", "message", "create", "reset", "continue"))
def test_in_the_owners_turn_the_key_reaches_the_owners(rooms, door):
    for turn, headers in _each_turn(rooms, OWNERS):
        answer = _call(rooms, door, headers)
        assert answer.status_code == 200, (turn, answer.text)
        assert NARROWED not in answer.headers, turn
        if door in LISTS + ("open", "saved_open", "link_open"):
            assert _shows(rooms, answer) == ["owner"], turn
        if door == "create":
            assert answer.json()["user_id"] == rooms.ids["owner"]


def test_in_the_owners_turn_a_message_is_stored_in_the_owners_session(rooms):
    for _turn, headers in _each_turn(rooms, {"owner": OWNERS["owner"]}):
        assert _call(rooms, "message", headers).status_code == 200
    stored = db.get_session_messages(rooms.room["owner"].session)
    assert [m.content for m in stored][1:] == ["more", "the reply"] * 2
    assert {m.user_id for m in stored} == {rooms.ids["owner"]}


@pytest.mark.parametrize("who", ("owner", "seated", "member", "shared"))
@pytest.mark.parametrize("credential", ("signed in", "own key"))
def test_a_person_reaches_their_own_while_another_turn_runs(rooms, who, credential):
    r = rooms
    token = (dependencies.create_access_token({"sub": r.mail[who]}) if credential == "signed in"
             else db.create_mcp_api_key(r.mail[who], McpApiKeyCreate(name="mine")).api_key)
    headers = {"Authorization": f"Bearer {token}"}
    for _turn, _key in _each_turn(r, {"two_people": OTHERS["two_people"]}):
        for door in LISTS + ("open", "saved_open", "link_open", "message", "create"):
            answer = _call(r, door, headers, who)
            assert answer.status_code == 200, (door, answer.text)
            assert NARROWED not in answer.headers
            if door not in ("message", "create"):
                assert _shows(r, answer) == [who], door


def test_an_admin_person_still_opens_saved_chat(rooms):
    headers = {"Authorization": f"Bearer {dependencies.create_access_token({'sub': rooms.mail['admin']})}"}
    for _turn, _key in _each_turn(rooms, {"shared": OTHERS["shared"]}):
        assert "note-owner" in _call(rooms, "saved_open", headers).text
        assert _call(rooms, "open", headers).status_code == 404


# ---------------------------------------------------------------------------
# 3. What a chat turn continues, and where its words are kept
# ---------------------------------------------------------------------------

def _running(agent, *, user_id=None, email=None, trigger="chat"):
    eid = db.create_task_execution(
        agent_name=agent, message="work", triggered_by=trigger,
        fields=TaskExecutionFields(source_user_id=user_id, source_user_email=email)).id
    db.update_execution_status(eid, "running")
    return eid


def _caller(w, whose, named, monkeypatch):  # noqa: F811
    """REQ's key while a turn of `whose` runs on REQ."""
    if whose == "member":
        monkeypatch.setattr(T, "_person_tier_provider", lambda _db, uid, name: uid == w.ids[SHARED])
    ids = {"owner": (w.ids[OWNER], OWNER_EMAIL), "visitor": (None, None)}
    uid, email = ids.get(whose, (w.ids[SHARED], SHARED_EMAIL))
    eid = _running(REQ, user_id=uid, email=email, trigger="telegram" if whose == "visitor" else "chat")
    return eid, _CHAT._agent_key(REQ, OWNER, turn=eid if named else None)


def _words(user_id, *, record=False):
    """What is kept for this person with the agent: their chat, or the separate record."""
    return [m.content for s in db.get_agent_chat_sessions(FIN, user_id=user_id, status="connector" if record else None)
            for m in db.get_chat_messages(s.id, connector_record=record)]


NAMED = pytest.mark.parametrize("named", (True, False), ids=("named", "not-named"))
WHOSE = pytest.mark.parametrize("whose", ("shared", "member", "visitor"))


@WHOSE
@NAMED
def test_a_chat_turn_handed_over_leaves_the_owners_conversation_alone(w, monkeypatch, whose, named):  # noqa: F811
    _CHAT._say(w, _CHAT._person(OWNER), "my note")
    mine = _words(w.ids[OWNER])
    _eid, key = _caller(w, whose, named, monkeypatch)
    reply = _CHAT._say(w, key, "step one", source_agent=REQ)
    assert "my note" not in reply
    assert _CHAT._wire(w.agent.last) == (True, None)
    assert _words(w.ids[OWNER]) == mine
    assert any("step one" in m for m in _words(w.ids[OWNER], record=True))
    assert "step one" not in _CHAT._say(w, _CHAT._person(OWNER), "anything new?")


@NAMED
def test_a_chat_turn_for_the_owner_is_kept_in_the_owners_chat(w, monkeypatch, named):  # noqa: F811
    _CHAT._say(w, _CHAT._person(OWNER), "my note")
    _eid, key = _caller(w, "owner", named, monkeypatch)
    assert "my note" in _CHAT._say(w, key, "step one", source_agent=REQ)
    assert "step one" in _words(w.ids[OWNER]) and _words(w.ids[OWNER], record=True) == []


def test_a_turn_that_ends_during_the_chat_call_changes_nothing(w, monkeypatch):  # noqa: F811
    """The answer is taken once, so the conversation and the place its words
    are kept never disagree."""
    _CHAT._say(w, _CHAT._person(OWNER), "my note")
    mine = _words(w.ids[OWNER])
    eid, key = _caller(w, "shared", False, monkeypatch)
    create = db.create_task_execution

    def _ends(**fields):
        row = create(**fields)
        db.update_execution_status(eid, "success")
        return row

    monkeypatch.setattr(db, "create_task_execution", _ends, raising=False)
    reply = _CHAT._say(w, key, "step one", source_agent=REQ)
    assert "my note" not in reply and _words(w.ids[OWNER]) == mine


def _pulled(monkeypatch, w):  # noqa: F811
    resumed = []

    async def _engine(**kw):
        resumed.append(kw["cached_uuid"])
        return SimpleNamespace(real_uuid=str(uuid.uuid4()), result=TaskExecutionResult(
            execution_id=kw["execution_id"], status="success", response="ok", cost=0.01, context_used=10,
            context_max=200000, session_id=None, execution_log="[]", raw_response={"metadata": {}}))

    monkeypatch.setattr(_CE.session_turn_service, "run_resumable_turn", _engine)
    monkeypatch.setattr(w.router.dispatch_admission_service.pull_pilot, "pull_owns_dispatch", lambda *a, **k: True)
    return resumed


@NAMED
def test_on_a_pull_agent_a_chat_turn_handed_over_does_the_same(w, monkeypatch, named):  # noqa: F811
    resumed = _pulled(monkeypatch, w)
    _CHAT._say(w, _CHAT._person(OWNER), "my note")
    mine, kept = _words(w.ids[OWNER]), _CHAT._kept_id(w.ids[OWNER])
    assert kept
    _eid, key = _caller(w, "shared", named, monkeypatch)
    _CHAT._say(w, key, "step one", source_agent=REQ)
    assert resumed == [None, None]
    assert _words(w.ids[OWNER]) == mine and _CHAT._kept_id(w.ids[OWNER]) == kept


def test_a_recovered_reply_of_such_a_turn_stays_out_of_the_owners_chat(w, monkeypatch):  # noqa: F811
    """The watchdog writes a reply it recovered beside the words of its turn."""
    from services import cleanup_service

    _CHAT._say(w, _CHAT._person(OWNER), "my note")
    mine = _words(w.ids[OWNER])
    _eid, key = _caller(w, "shared", False, monkeypatch)
    _CHAT._say(w, key, "step one", source_agent=REQ)
    row = _scalar("SELECT id FROM schedule_executions WHERE agent_name = :a AND source_agent_name = :c", a=FIN, c=REQ)
    _hrun("UPDATE schedule_executions SET status = 'success', response = 'recovered' WHERE id = :i", i=row)
    assert cleanup_service._write_recovered_chat_reply(FIN, row) is True
    assert "recovered" in _words(w.ids[OWNER], record=True)
    assert _words(w.ids[OWNER]) == mine


@NAMED
@pytest.mark.parametrize("whose, narrowed", (("member", False), ("shared", True)))
def test_what_the_key_reads_of_runs_does_not_change(w, monkeypatch, whose, narrowed, named):  # noqa: F811
    """Reads of runs keep their own rule for which turns narrow them."""
    _eid, key = _caller(w, whose, named, monkeypatch)
    assert dependencies.conversation_user_id(key) == dependencies.NO_ROWS_USER_ID
    assert (dependencies.acting_turn_user_id(key) is not None) is narrowed


def test_a_task_hands_on_no_conversation(rooms):
    """What the route dispatches in another person's turn, and in the owner's."""
    r = rooms
    asked = {"message": "work", "save_to_session": True, "create_new_session": True, "inject_result": True,
             "chat_session_id": r.room["owner"].saved}

    def _sent(turns):
        for _turn, headers in _each_turn(r, turns):
            assert r.client.post(f"/api/agents/{r.agent}/task", headers=headers, json=asked).status_code == 200
            sent = r.task.call_args.kwargs["request"]
            yield sent.save_to_session, sent.create_new_session, sent.inject_result, sent.chat_session_id

    assert set(_sent({"shared": OTHERS["shared"]})) == {(False, False, False, None)}
    assert set(_sent({"owner": OWNERS["owner"]})) == {(True, True, True, r.room["owner"].saved)}


def test_a_plain_task_is_not_marked_as_narrowed(rooms):
    """A task that touches no conversation asks nothing about them."""
    r = rooms
    for turn, headers in _each_turn(r, {"shared": OTHERS["shared"]}):
        answer = r.client.post(f"/api/agents/{r.agent}/task", headers=headers, json={"message": "work"})
        assert answer.status_code == 200 and NARROWED not in answer.headers, turn


# ---------------------------------------------------------------------------
# 4. What a task saves
# ---------------------------------------------------------------------------

class _Tasks:
    """The task service: the run succeeds at once."""

    async def execute_task(self, **kw):
        db.update_execution_status(kw["execution_id"], "success", ExecutionResult(response="the result"))
        return TaskExecutionResult(
            execution_id=kw["execution_id"], status="success", response="the result", cost=0.01, context_used=1,
            context_max=10, session_id="s", execution_log="[]", raw_response={"response": "the result"})


@pytest.fixture
def tasks(w, monkeypatch):  # noqa: F811
    monkeypatch.setattr(_CE, "_dispatch_sync", _REAL_SYNC)
    monkeypatch.setattr(_CE, "_dispatch_async", _REAL_ASYNC)
    monkeypatch.setattr(_CE, "get_task_execution_service", _Tasks)
    monkeypatch.setattr(w.router.model_source_provider, "check_turn", AsyncMock())
    state = SimpleNamespace(queue=False, payload=None)

    class _Capacity:
        async def acquire(self, **kw):
            state.payload = kw.get("overflow_payload")
            if not state.queue:
                return SimpleNamespace(state="admitted", pull=False)
            p = state.payload
            from services.backlog_service import BacklogService
            assert await BacklogService().enqueue(
                agent_name=kw["agent_name"], execution_id=kw["execution_id"],
                **{k: v for k, v in vars(p).items()})
            return SimpleNamespace(state="queued_persistent", pull=True)

    monkeypatch.setattr(_CE, "get_capacity_manager", _Capacity)
    return state


async def _finish_background():
    for _ in range(20):
        others = [t for t in asyncio.all_tasks() if t is not asyncio.current_task()]
        if not others:
            return
        await asyncio.gather(*others, return_exceptions=True)


def _send_task(w, key, how, state, **fields):  # noqa: F811
    """One task through the real route, to the end of its delivery."""
    from models import ParallelTaskRequest
    from services import pull_coordination_service as pull
    from services.backlog_service import BacklogService

    state.queue = how in ("queued", "pulled")

    async def _go():
        answer = await w.router.execute_parallel_task(
            request=ParallelTaskRequest(message="work", user_message="step one", async_mode=how != "sync", **fields),
            name=FIN, current_user=key, x_source_agent=REQ, x_via_mcp="true", idempotency_key=uuid.uuid4().hex,
            x_event_trigger=None, x_internal_secret=None,
            x_trinity_execution_id=getattr(key, "_acting_execution_id", None))
        eid = answer.get("execution_id") or answer.get("task_execution_id")
        if how == "queued":
            meta = json.loads(db.get_execution(eid).backlog_metadata)
            await BacklogService()._spawn_drain(FIN, eid, meta)
        if how == "pulled":
            row = db.claim_next_queued(FIN, worker_id="w1", lease_seconds=900)
            assert row["id"] == eid
            assert pull.apply_task_result(eid, row["claim_token"], status="success", content="the result").kind == "applied"
        await _finish_background()
        return answer, eid

    return asyncio.run(_go())


HOW = pytest.mark.parametrize("how", ("sync", "async", "queued", "pulled"))


@HOW
@WHOSE
@NAMED
def test_a_task_in_another_turn_saves_nothing_in_the_owners_chat(w, tasks, monkeypatch, how, whose, named):  # noqa: F811
    open_chat = db.get_or_create_chat_session(FIN, w.ids[OWNER], OWNER_EMAIL)
    db.add_chat_message(open_chat.id, FIN, w.ids[OWNER], OWNER_EMAIL, "user", "my note")
    _eid, key = _caller(w, whose, named, monkeypatch)
    for asked in ({"save_to_session": True}, {"save_to_session": True, "create_new_session": True},
                  {"save_to_session": True, "chat_session_id": open_chat.id}):
        answer, eid = _send_task(w, key, how, tasks, **asked)
        assert db.get_execution(eid).status == "success"
        assert not answer.get("chat_session_id") and not answer.get("chat_persist_failed")
        if how in ("queued", "pulled"):
            kept = _scalar("SELECT backlog_metadata FROM schedule_executions WHERE id = :i", i=eid)
            assert open_chat.id not in (kept or "")
    assert _words(w.ids[OWNER]) == ["my note"]
    assert db.get_chat_session(open_chat.id).status == "active"


@HOW
def test_a_task_for_the_owner_is_saved_as_before(w, tasks, monkeypatch, how):  # noqa: F811
    _eid, key = _caller(w, "owner", True, monkeypatch)
    _send_task(w, key, how, tasks, save_to_session=True)
    assert _words(w.ids[OWNER]) == ["step one", "the result"]


@pytest.mark.parametrize("whose, injected", (("owner", True), ("shared", False), ("member", False)))
def test_a_result_is_put_into_the_owners_chat_only_in_the_owners_turn(w, tasks, monkeypatch, whose, injected):  # noqa: F811
    """A task an agent gives itself."""
    if whose == "member":
        monkeypatch.setattr(T, "_person_tier_provider", lambda _db, uid, name: uid == w.ids[SHARED])
    uid, email = (w.ids[OWNER], OWNER_EMAIL) if whose == "owner" else (w.ids[SHARED], SHARED_EMAIL)
    turn = _running(FIN, user_id=uid, email=email)
    key = _CHAT._agent_key(FIN, OWNER, turn=turn)
    chat_of_owner = db.get_or_create_chat_session(FIN, w.ids[OWNER], OWNER_EMAIL)
    from models import ParallelTaskRequest

    async def _go():
        await w.router.execute_parallel_task(
            request=ParallelTaskRequest(message="work", async_mode=True, inject_result=True,
                                        chat_session_id=chat_of_owner.id),
            name=FIN, current_user=key, x_source_agent=FIN, x_via_mcp="true", idempotency_key=uuid.uuid4().hex,
            x_event_trigger=None, x_internal_secret=None, x_trinity_execution_id=turn)
        await _finish_background()

    asyncio.run(_go())
    assert _words(w.ids[OWNER]) == (["the result"] if injected else [])


# ---------------------------------------------------------------------------
# 5. The container's shared state: every user's turns together
# ---------------------------------------------------------------------------

EVERYBODYS = "words-of-every-user"
SHARED_STATE = {
    "history": ("GET", "chat/history"),
    "activity": ("GET", "activity"),
    "activity_detail": ("GET", "activity/t1"),
    "activity_clear": ("DELETE", "activity"),
    "logs": ("GET", "logs"),
    "history_clear": ("DELETE", "chat/history"),
}


class _Container:
    """A running container and its agent server; `asked` is what reached it."""

    status = "running"

    def __init__(self):
        self.asked = []

    def logs(self, tail):
        self.asked.append("logs")
        return EVERYBODYS.encode()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_a):
        return False

    async def get(self, url, **_k):
        self.asked.append(url)
        return SimpleNamespace(status_code=200, raise_for_status=lambda: None, json=lambda: [EVERYBODYS])

    delete = get


@pytest.fixture
def container(rooms, monkeypatch):
    """An ordinary agent: `/chat/history` answers from the container."""
    box = _Container()
    monkeypatch.setattr(chat, "is_pull_pilot_agent", lambda name: False)
    monkeypatch.setattr(chat, "agent_httpx_client", lambda name: box)
    for module in (chat, agents):
        monkeypatch.setattr(module, "get_agent_container", lambda name: box)
    return box


def _ask(r, route, headers):
    method, path = SHARED_STATE[route]
    return r.client.request(method, f"/api/agents/{r.agent}/{path}", headers=headers)


@pytest.mark.parametrize("route", SHARED_STATE)
@pytest.mark.parametrize("role", ("creator", "admin"))
def test_in_another_turn_the_key_does_not_reach_the_shared_state(rooms, container, route, role):
    r, wrong, refused_here = rooms, {}, set()
    _hrun("UPDATE users SET role = :r WHERE id = :i", r=role, i=r.ids["owner"])
    db.set_chat_session_claude_id(r.room["owner"].saved, CONVERSATION)
    for turn, headers in _each_turn(r, OTHERS):
        answer = _ask(r, route, headers)
        if answer.status_code != 403 or EVERYBODYS in answer.text:
            wrong[turn] = answer.status_code
        elif answer.json()["detail"] == dependencies.SHARED_STATE_OWNER_TIER_DETAIL:
            refused_here.add(turn.split("/")[0])  # the others: the route refuses the whole turn before the handler
    assert wrong == {}
    assert {"member", "delegated"} <= refused_here
    assert container.asked == []
    assert db.get_chat_session_claude_id(r.room["owner"].saved) == CONVERSATION


@pytest.mark.parametrize("route", SHARED_STATE)
def test_in_the_owners_turn_the_key_reaches_the_shared_state(rooms, container, route):
    for turn, headers in _each_turn(rooms, OWNERS):
        container.asked.clear()
        answer = _ask(rooms, route, headers)
        assert answer.status_code == 200 and EVERYBODYS in answer.text, (turn, answer.text)
        assert container.asked and NARROWED not in answer.headers, turn


@pytest.mark.parametrize("route", SHARED_STATE)
@pytest.mark.parametrize("who, status", (("owner", 200), ("admin", 200), ("shared", 403)))
def test_a_persons_answer_does_not_depend_on_the_running_turns(rooms, container, route, who, status):
    headers = {"Authorization": f"Bearer {dependencies.create_access_token({'sub': rooms.mail[who]})}"}
    if (who, route) == ("shared", "history_clear"):
        status = 404  # the owner gate, as before
    assert _ask(rooms, route, headers).status_code == status
    for _turn, _key in _each_turn(rooms, {"member": OTHERS["member"]}):
        answer = _ask(rooms, route, headers)
        assert answer.status_code == status and NARROWED not in answer.headers


@pytest.mark.parametrize("route", SHARED_STATE)
def test_a_ledger_that_cannot_be_read_does_not_open_the_shared_state(rooms, container, monkeypatch, route):
    def _broken(*_a, **_k):
        raise RuntimeError("no database")

    monkeypatch.setattr(db, "get_running_turn_attribution", _broken, raising=False)
    assert _ask(rooms, route, {"Authorization": f"Bearer {rooms.key}"}).status_code == 403
    assert container.asked == []


@pytest.mark.parametrize("route", SHARED_STATE)
def test_in_another_turn_the_key_does_not_reach_another_agents_shared_state(rooms, container, route):
    """An agent of the same owner that the key's agent may call: the turn
    decides, not the agent the route names."""
    r = rooms
    db.add_agent_permission(r.agent, r.caller, r.mail["owner"])
    method, path = SHARED_STATE[route]
    for turns, reached in (({"member": OTHERS["member"]}, False), ({"owner": OWNERS["owner"]}, route != "history_clear")):
        for turn, headers in _each_turn(r, turns):
            container.asked.clear()
            answer = r.client.request(method, f"/api/agents/{r.caller}/{path}", headers=headers)
            assert (answer.status_code == 200, bool(container.asked)) == (reached, reached), (turn, answer.status_code)
