"""abilityai/trinity-enterprise#1856 — the live event streams carry no turn text.

`/ws` and `/ws/events` deliver an `agent_activity` event to every connection that
may see the agent. The event used to carry the first characters of the prompt
(`details.message_preview`, and again inside `action`), of a task's answer
(`details.response_preview`) and the run's error text, so a person the agent is
only shared with, their own key, and an agent whose owner is only shared on the
target read what the HTTP routes refuse them (the viewer tier).

The event is now a trigger: identifiers, a fixed label and five `details` keys.
One function says so (`event_bus.thin_event`) and it runs where the activity
event is built, where any event enters the stream, and on both ways out.

Two more events sent what a route refuses, and are cut by the same function:
`watchdog_recovery` (the run's error text) and `agent_shared` /
`agent_unshared` (the other person's email).

Everything below goes through the real pieces: `ActivityService` on a seeded
database, `EventBus.publish`, an in-memory stream, `StreamDispatcher._fanout` /
`_catchup`, and slots built by the two doors' own identity resolvers.
"""
from __future__ import annotations

import ast
import asyncio
import json
import sys
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
while str(_BACKEND) in sys.path:
    sys.path.remove(str(_BACKEND))
sys.path.insert(0, str(_BACKEND))
_TESTS = str(Path(__file__).resolve().parents[1])
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)

from db_harness import db_backend, seed_agent, seed_user  # noqa: E402,F401

from models import ActivityState, ActivityType, User  # noqa: E402
from services import event_bus as event_bus_mod  # noqa: E402
from services.event_bus import (  # noqa: E402
    SCOPE_ALL, SCOPE_SCOPED, EventBus, StreamDispatcher, _ClientSlot,
)

pytestmark = pytest.mark.unit

OWNER, HOLDER, ADMIN = "stream-owner", "stream-holder", "stream-admin"
OWNER_EMAIL, HOLDER_EMAIL, ADMIN_EMAIL = (
    "stream-owner@example.test", "stream-holder@example.test", "stream-admin@example.test")
TARGET, CALLER = "s-target-agent", "s-caller-agent"

# Every piece of turn text carries this word, so one search finds any of it.
WORD = "codeword"
PROMPT = f"{WORD}-5517 is the owner's prompt. Do not use any tool. " * 4
ANSWER = f"{WORD}-9024 is the answer to the owner's task. " * 8
ERROR = f"{WORD}-3310 Traceback: the tool printed the owner's file"

# What an event may carry (the literal on purpose: widening it is a decision).
EVENT_KEYS = {"type", "agent_name", "activity_id", "activity_type", "activity_state",
              "action", "timestamp", "details", "_eid"}
DETAIL_KEYS = {"execution_id", "related_execution_id", "source_agent", "target_agent",
               "triggered_by"}


def _run(sql: str, **binds) -> None:
    from sqlalchemy import text
    from db.engine import get_engine

    with get_engine().begin() as conn:
        conn.execute(text(sql), binds)


@pytest.fixture
def fleet(db_backend):  # noqa: F811 — the db_harness fixture, by name
    """OWNER owns TARGET. HOLDER is only shared on TARGET and owns CALLER, which
    holds a call permission to TARGET. ADMIN owns nothing."""
    from database import db

    seed_user(1, OWNER, role="creator")
    seed_user(2, HOLDER, role="creator")
    seed_user(3, ADMIN, role="admin")
    _run("UPDATE users SET email = :e WHERE id = 1", e=OWNER_EMAIL)
    _run("UPDATE users SET email = :e WHERE id = 2", e=HOLDER_EMAIL)
    _run("UPDATE users SET email = :e WHERE id = 3", e=ADMIN_EMAIL)
    seed_agent(TARGET, owner_id=1)
    seed_agent(CALLER, owner_id=2)
    assert db.share_agent(TARGET, OWNER, HOLDER_EMAIL) is not None
    db.add_agent_permission(CALLER, TARGET, created_by=HOLDER)
    return db


# ---------------------------------------------------------------------------
# The stream, the two managers, the slots
# ---------------------------------------------------------------------------


class _Stream:
    """`trinity:events`, in memory: what `EventBus` writes, the dispatcher reads."""

    def __init__(self):
        self.entries = []

    async def ping(self):
        return True

    async def aclose(self):
        return None

    def put(self, payload: dict, scope: str, agent_name: str = "") -> str:
        """An entry written without `publish`: stored before the upgrade, or by
        a worker that is not upgraded yet."""
        entry_id = f"{len(self.entries) + 1}-0"
        self.entries.append((entry_id, {"payload": json.dumps(payload), "scope": scope,
                                        "agent_name": agent_name}))
        return entry_id

    async def xadd(self, _key, fields, maxlen=None, approximate=False):
        entry_id = f"{len(self.entries) + 1}-0"
        self.entries.append((entry_id, dict(fields)))
        return entry_id

    async def xrange(self, _key, min=None, max=None, count=None):  # noqa: A002
        def number(entry_id: str) -> int:
            return int(entry_id.split("-")[0])

        rows = self.entries
        if min and min.startswith("("):
            rows = [row for row in rows if number(row[0]) > number(min[1:])]
        if max and max != "+":
            rows = [row for row in rows if number(row[0]) <= number(max)]
        return rows[:count] if count else rows


class _Ws:
    """`main.ConnectionManager.broadcast`: one line, pinned below."""

    def __init__(self, bus):
        self.bus = bus

    async def broadcast(self, message):
        await self.bus.publish(message, scope=SCOPE_ALL)


class _WsEvents:
    """`main.FilteredWebSocketManager.broadcast_filtered`: one line, pinned below."""

    def __init__(self, bus):
        self.bus = bus

    async def broadcast_filtered(self, event):
        await self.bus.publish(event, scope=SCOPE_SCOPED)


def test_the_two_managers_here_are_the_real_ones():
    """The shims above stand for main.py's managers (importing `main` builds the
    whole app). This reads the real methods, so a change there is seen here."""
    tree = ast.parse((_BACKEND / "main.py").read_text())
    found = {}
    for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef)):
        for fn in (n for n in cls.body if isinstance(n, ast.AsyncFunctionDef)):
            if (cls.name, fn.name) in (("ConnectionManager", "broadcast"),
                                       ("FilteredWebSocketManager", "broadcast_filtered")):
                calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
                found[cls.name] = [ast.unparse(c) for c in calls]
    assert found == {
        "ConnectionManager": ["event_bus.publish(message, scope=SCOPE_ALL)"],
        "FilteredWebSocketManager": ["event_bus.publish(event, scope=SCOPE_SCOPED)"],
    }


async def _send(_payload):  # pragma: no cover — never awaited here
    return None


def _ws_slot(username: str) -> _ClientSlot:
    """A `/ws` tab, with the identity the door resolves for its ticket."""
    from services.ws_identity_service import resolve_ws_identity

    identity = resolve_ws_identity(username)
    assert identity is not None
    return _ClientSlot(
        ws=object(), scope=SCOPE_ALL, send_func=_send, is_admin=identity["is_admin"],
        accessible_agents=set(identity["accessible_agents"]), email=identity["email"],
        allowed_types=identity["allowed_types"], allowed_fields=identity["allowed_fields"])


def _events_slot(username: str, email: str, agent: str = None) -> _ClientSlot:
    """A `/ws/events` connection, with the roster the door resolves for its key."""
    from database import db
    from services.ws_identity_service import event_stream_identity

    key = {"scope": "agent" if agent else "user", "agent_name": agent,
           "user_email": email, "user_id": username, "id": f"key-{username}-{agent}"}
    is_admin, agents = event_stream_identity(key, db.get_user_by_username(username))
    return _ClientSlot(ws=object(), scope=SCOPE_SCOPED, send_func=_send,
                       is_admin=is_admin, accessible_agents=set(agents))


# The issue's table: who received another person's text, and through which door.
BELOW_OWNER = {
    "a shared person's /ws tab": lambda: _ws_slot(HOLDER),
    "the same person's user key on /ws/events": lambda: _events_slot(HOLDER, HOLDER_EMAIL),
    "an agent's key, its owner only shared on the target": (
        lambda: _events_slot(HOLDER, HOLDER_EMAIL, agent=CALLER)),
}
OWNER_TIER = {
    "the owner's /ws tab": lambda: _ws_slot(OWNER),
    "the owner's user key on /ws/events": lambda: _events_slot(OWNER, OWNER_EMAIL),
    "an admin's /ws tab": lambda: _ws_slot(ADMIN),
    "an admin's user key on /ws/events": lambda: _events_slot(ADMIN, ADMIN_EMAIL),
}


def _received(slot: _ClientSlot) -> list:
    out = []
    while not slot.queue.empty():
        out.append(slot.queue.get_nowait()[1])
    return out


class _Wire:
    """The real path of one event: service → manager → `publish` → stream → fan-out."""

    def __init__(self):
        from services.activity_service import ActivityService

        self.stream = _Stream()
        self.bus = EventBus()
        self.bus._redis = self.stream
        self.dispatcher = StreamDispatcher()
        self.dispatcher._redis = self.stream
        self.service = ActivityService()
        self.service.set_websocket_manager(_Ws(self.bus))
        self.service.set_filtered_websocket_manager(_WsEvents(self.bus))
        self._delivered = 0

    async def __aenter__(self):
        await self.bus.start()
        return self

    async def __aexit__(self, *_exc):
        await self.bus.stop()

    async def deliver(self) -> None:
        """Everything published so far, through the live fan-out."""
        await asyncio.wait_for(self.bus._outbound.join(), timeout=2.0)
        for entry_id, fields in self.stream.entries[self._delivered:]:
            await self.dispatcher._fanout(entry_id, fields)
        self._delivered = len(self.stream.entries)

    async def owners_turns(self) -> dict:
        """The owner's task, start to answer, then a second one that fails: the
        `details` and `error` the chat and task paths hand `ActivityService`."""
        done = await self.service.track_activity(
            agent_name=TARGET, activity_type=ActivityType.CHAT_START, user_id=1,
            triggered_by="user", related_execution_id="exec-done",
            details={"message_preview": PROMPT[:100], "source_agent": None,
                     "execution_id": "exec-done", "triggered_by": "user",
                     "parallel_mode": True, "model": "a-model", "timeout_seconds": 900})
        await self.service.complete_activity(
            done, ActivityState.COMPLETED,
            details={"session_id": "s-1", "cost_usd": 0.12, "execution_time_ms": 900,
                     "tool_count": 2, "context_used": 5000, "context_max": 200000,
                     "response_preview": ANSWER[:200]})
        failed = await self.service.track_activity(
            agent_name=TARGET, activity_type=ActivityType.CHAT_START, user_id=1,
            triggered_by="user", related_execution_id="exec-failed",
            details={"message_preview": PROMPT[:100], "execution_id": "exec-failed",
                     "triggered_by": "user"})
        await self.service.complete_activity(failed, ActivityState.FAILED, error=ERROR)
        return {"done": done, "failed": failed}


def _assert_thin(payloads: list) -> None:
    assert WORD not in json.dumps(payloads)
    for payload in payloads:
        assert set(payload) <= EVENT_KEYS, set(payload) - EVENT_KEYS
        assert set(payload["details"]) <= DETAIL_KEYS, set(payload["details"]) - DETAIL_KEYS


# ---------------------------------------------------------------------------
# 1–3. Below the owner tier: the event arrives, the text does not
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("who", sorted(BELOW_OWNER))
async def test_below_the_owner_tier_a_turn_is_seen_and_its_text_is_not(fleet, who):
    async with _Wire() as wire:
        slot = BELOW_OWNER[who]()
        assert TARGET in slot.accessible_agents  # the door does show them the agent
        wire.dispatcher._clients = {"listener": slot}

        ids = await wire.owners_turns()
        await wire.deliver()

        received = _received(slot)
        assert [(p["activity_id"], p["activity_state"]) for p in received] == [
            (ids["done"], "started"), (ids["done"], "completed"),
            (ids["failed"], "started"), (ids["failed"], "failed"),
        ]
        _assert_thin(received)
        assert [p["action"] for p in received] == [
            "Processing chat", "Completed: chat_start",
            "Processing chat", "Completed: chat_start",
        ]


# ---------------------------------------------------------------------------
# 4. The owner tier: the same trigger, and the text by refetch
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("who", sorted(OWNER_TIER))
async def test_the_owner_tier_gets_the_same_trigger_with_the_id_to_refetch(fleet, who):
    async with _Wire() as wire:
        slot = OWNER_TIER[who]()
        wire.dispatcher._clients = {"listener": slot}

        await wire.owners_turns()
        await wire.deliver()

        received = _received(slot)
        assert len(received) == 4
        _assert_thin(received)
        assert [p["details"]["execution_id"] for p in (received[0], received[2])] == [
            "exec-done", "exec-failed"]
        # Every event carries the id, also the one that says the run ended: a
        # listener that asked only for ended runs has nothing else to read by.
        assert [p["details"]["related_execution_id"] for p in received] == [
            "exec-done", "exec-done", "exec-failed", "exec-failed"]
        assert [p["details"]["triggered_by"] for p in received] == ["user"] * 4


def _person(user_id: int, username: str, email: str, role: str = "creator") -> User:
    return User(id=user_id, username=username, email=email, role=role)


@pytest.mark.asyncio
async def test_the_text_is_read_through_the_timeline_route_which_narrows_by_tier(fleet, monkeypatch):
    """What the event no longer carries, the owner re-reads over HTTP. The same
    route gives the person the agent is only shared with none of it."""
    from routers.activities import get_activity_timeline
    from services.agent_service import helpers

    # The route's roster is read from Docker: both agents have a container here,
    # whatever this host runs.
    monkeypatch.setitem(helpers.get_accessible_agents.__globals__, "list_all_agents_fast",
                        lambda: [{"name": TARGET}, {"name": CALLER}])
    assert TARGET in helpers.accessible_agent_names(_person(2, HOLDER, HOLDER_EMAIL))

    async with _Wire() as wire:
        await wire.owners_turns()

    async def timeline(user: User) -> list:
        answer = await get_activity_timeline(
            start_time=None, end_time=None, activity_types=None, limit=100, current_user=user)
        return answer["activities"]

    owners = {row["related_execution_id"]: row for row in
              await timeline(_person(1, OWNER, OWNER_EMAIL))}
    done, failed = owners["exec-done"], owners["exec-failed"]
    done_details = done["details"] if isinstance(done["details"], dict) else json.loads(done["details"])
    assert done_details["message_preview"] == PROMPT[:100]
    assert done_details["response_preview"] == ANSWER[:200]
    assert failed["error"] == ERROR

    assert await timeline(_person(2, HOLDER, HOLDER_EMAIL)) == []


# ---------------------------------------------------------------------------
# 5. Replay, and an entry the cut at `publish` never saw
# ---------------------------------------------------------------------------


def _stored_with_text(scope: str, state: str = "started") -> dict:
    """An `agent_activity` as it sat in the stream before this change."""
    return {
        "type": "agent_activity", "agent_name": TARGET, "activity_id": f"act-old-{scope}-{state}",
        "activity_type": "chat_start", "activity_state": state,
        "action": f"Processing: {PROMPT[:50]}...", "timestamp": "2026-12-21T10:00:00Z",
        "details": {"message_preview": PROMPT[:100], "response_preview": ANSWER[:200],
                    "execution_id": "exec-old", "triggered_by": "user", "cost_usd": 0.4,
                    "context": {"used": 1, "max": 2, "percentage": 50.0}},
        "error": ERROR if state == "failed" else None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("who", sorted({**BELOW_OWNER, **OWNER_TIER}))
async def test_replay_of_an_entry_stored_with_text_is_cut_the_same_way(fleet, who):
    slot = {**BELOW_OWNER, **OWNER_TIER}[who]()
    stream = _Stream()
    cursor = stream.put({"type": "agent_started", "name": TARGET}, slot.scope, TARGET)
    for state in ("started", "failed"):
        stream.put(_stored_with_text(slot.scope, state), slot.scope, TARGET)
    dispatcher = StreamDispatcher()
    dispatcher._redis = stream

    await dispatcher._catchup("listener", slot, cursor)

    received = _received(slot)
    assert [p["activity_state"] for p in received] == ["started", "failed"]
    _assert_thin(received)
    assert [p["details"] for p in received] == [
        {"execution_id": "exec-old", "triggered_by": "user"}] * 2
    assert [p["action"] for p in received] == ["Processing chat", "Completed: chat_start"]


@pytest.mark.asyncio
@pytest.mark.parametrize("who", sorted(BELOW_OWNER))
async def test_live_delivery_cuts_an_entry_another_worker_stored_with_text(fleet, who):
    """During a rolling restart a worker on the old code still writes the text."""
    slot = BELOW_OWNER[who]()
    stream = _Stream()
    entry_id = stream.put(_stored_with_text(slot.scope, "failed"), slot.scope, TARGET)
    dispatcher = StreamDispatcher()
    dispatcher._clients = {"listener": slot}

    await dispatcher._fanout(entry_id, stream.entries[0][1])

    (received,) = _received(slot)
    _assert_thin([received])
    assert received["_eid"] == entry_id


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", [SCOPE_ALL, SCOPE_SCOPED])
async def test_nothing_published_keeps_the_text_in_the_stream(scope):
    """`publish` is the one way into the stream, so the text is not at rest
    there either, whoever built the event."""
    stream = _Stream()
    bus = EventBus()
    bus._redis = stream
    await bus.start()
    try:
        rich = _stored_with_text(scope, "failed")
        await bus.publish(json.dumps(rich) if scope == SCOPE_ALL else rich, scope=scope)
        await asyncio.wait_for(bus._outbound.join(), timeout=2.0)
    finally:
        await bus.stop()

    ((_, fields),) = stream.entries
    assert WORD not in json.dumps(fields)
    assert fields["agent_name"] == (TARGET if scope == SCOPE_SCOPED else "")
    assert json.loads(fields["payload"])["details"] == {
        "execution_id": "exec-old", "triggered_by": "user"}


# ---------------------------------------------------------------------------
# 6. Where the events are built
# ---------------------------------------------------------------------------


class _Recorder:
    def __init__(self):
        self.sent = []

    async def broadcast(self, message):
        self.sent.append(json.loads(message))

    async def broadcast_filtered(self, event):
        self.sent.append(event)


@pytest.mark.asyncio
async def test_the_activity_service_hands_the_managers_a_trigger(fleet):
    """The source: what leaves `ActivityService` before any transport sees it."""
    from services.activity_service import ActivityService

    ws, ws_events = _Recorder(), _Recorder()
    service = ActivityService()
    service.set_websocket_manager(ws)
    service.set_filtered_websocket_manager(ws_events)

    activity_id = await service.track_activity(
        agent_name=CALLER, activity_type=ActivityType.AGENT_COLLABORATION, user_id=2,
        triggered_by="agent", related_execution_id="exec-collab",
        details={"source_agent": CALLER, "target_agent": TARGET, "action": "chat",
                 "message_preview": PROMPT[:100], "execution_id": "exec-collab",
                 "queue_status": "running"})
    await service.complete_activity(activity_id, ActivityState.FAILED, error=ERROR,
                                    details={"response_length": 12, "execution_id": "exec-collab"})

    for sent in (ws.sent, ws_events.sent):
        assert [p["activity_state"] for p in sent] == ["started", "failed"]
        _assert_thin(sent)
        assert sent[0]["details"] == {
            "source_agent": CALLER, "target_agent": TARGET, "execution_id": "exec-collab",
            "related_execution_id": "exec-collab", "triggered_by": "agent"}
        # The end event carries the row's own id and trigger, whatever the caller passed.
        assert sent[1]["details"] == {
            "execution_id": "exec-collab", "related_execution_id": "exec-collab",
            "triggered_by": "agent"}
        assert sent[0]["action"] == "Agent collaboration"
        assert "error" not in sent[1]


def _agent_activity_literals():
    """Every dict literal in the backend that is an `agent_activity` event."""
    for path in sorted(_BACKEND.rglob("*.py")):
        if "/tests/" in str(path) or "/venv/" in str(path):
            continue
        source = path.read_text()
        if '"agent_activity"' not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Dict):
                continue
            keys = {k.value: v for k, v in zip(node.keys, node.values)
                    if isinstance(k, ast.Constant)}
            kind = keys.get("type")
            if isinstance(kind, ast.Constant) and kind.value == "agent_activity":
                yield path.relative_to(_BACKEND), node.lineno, keys


def test_no_hand_built_activity_event_builds_text_into_itself():
    """Two self-task broadcasts are built by hand (`chat_execution_service`).
    `publish` would cut them anyway; this keeps the text out of the source."""
    sites = list(_agent_activity_literals())
    assert {str(path) for path, _, _ in sites} == {
        "services/activity_service.py", "services/chat_execution_service.py"}
    assert len(sites) == 3
    for path, line, keys in sites:
        where = f"{path}:{line}"
        assert set(keys) <= EVENT_KEYS, f"{where}: {set(keys) - EVENT_KEYS}"
        if "action" in keys:
            assert isinstance(keys["action"], ast.Constant), f"{where}: `action` is built from data"
        details = keys.get("details")
        if isinstance(details, ast.Dict):
            names = {k.value for k in details.keys if isinstance(k, ast.Constant)}
            assert len(names) == len(details.keys), f"{where}: `details` spreads another dict"
            assert names <= DETAIL_KEYS, f"{where}: {names - DETAIL_KEYS}"


@pytest.mark.asyncio
async def test_a_hand_built_self_task_event_with_text_does_not_reach_a_shared_person(fleet):
    """The two shapes `chat_execution_service` used to send, sent again."""
    async with _Wire() as wire:
        slot = _ws_slot(HOLDER)
        wire.dispatcher._clients = {"listener": slot}
        manager = _Ws(wire.bus)
        await manager.broadcast(json.dumps({
            "type": "agent_activity", "agent_name": TARGET, "activity_type": "self_task",
            "activity_state": "started", "action": f"Background task: {PROMPT[:50]}...",
            "timestamp": "2026-12-22T10:00:00Z",
            "details": {"execution_id": "exec-self", "triggered_by": "self_task",
                        "chat_session_id": "chat-1",
                        "message_preview": PROMPT[:100], "inject_result": True}}))
        await manager.broadcast(json.dumps({
            "type": "agent_activity", "agent_name": TARGET, "activity_type": "self_task",
            "activity_state": "completed", "action": "Background task completed",
            "timestamp": "2026-12-22T10:00:09Z",
            "details": {"execution_id": "exec-self", "triggered_by": "self_task",
                        "cost_usd": 0.2,
                        "response_preview": ANSWER[:200], "result_injected": True}}))
        await wire.deliver()

        received = _received(slot)
        _assert_thin(received)
        assert [(p["action"], p["details"]) for p in received] == [
            ("Background task", {"execution_id": "exec-self", "triggered_by": "self_task"}),
            ("Completed: self_task", {"execution_id": "exec-self", "triggered_by": "self_task"}),
        ]


@pytest.mark.asyncio
async def test_a_self_tasks_own_events_name_their_trigger_and_keep_their_id(fleet, monkeypatch):
    """Through the two real producers, start and end: each sends the service's
    event and a hand-built one, and every one names the row's trigger."""
    from types import SimpleNamespace

    from models import ParallelTaskRequest
    from services import chat_execution_service as chat

    async with _Wire() as wire:
        monkeypatch.setattr(chat, "activity_service", wire.service)
        monkeypatch.setattr(chat, "_websocket_manager", _Ws(wire.bus))
        slot = _ws_slot(OWNER)
        wire.dispatcher._clients = {"listener": slot}
        request = ParallelTaskRequest(message=PROMPT)

        run_id, _, _, activity = await chat.create_task_execution_and_activities(
            request=request, name=TARGET, current_user=_person(1, OWNER, OWNER_EMAIL),
            x_source_agent=TARGET, triggered_by="self_task", is_self_task=True,
            idem=SimpleNamespace(enabled=False))
        assert run_id and activity
        await chat.finalize_self_task(
            is_self_task=True, self_task_activity_id=activity, agent_name=TARGET, request=request,
            result=SimpleNamespace(status="success", response=ANSWER, error=None),
            execution_id=run_id, user_id=1, user_email=OWNER_EMAIL, execution_time_ms=9)
        await wire.deliver()

        received = _received(slot)
        _assert_thin(received)
        assert [(p["activity_type"], p["activity_state"], "activity_id" in p) for p in received] == [
            ("self_task", "started", True), ("self_task", "started", False),
            ("self_task", "completed", True), ("self_task", "completed", False)]
        for payload in received:
            assert payload["details"]["triggered_by"] == "self_task"
            assert payload["details"]["execution_id"] == run_id


# ---------------------------------------------------------------------------
# 7. `thin_event`, row by row
# ---------------------------------------------------------------------------


def test_the_allowlist_is_the_one_this_file_states():
    assert set(event_bus_mod.ACTIVITY_DETAIL_KEYS) == DETAIL_KEYS


@pytest.mark.parametrize("details", [None, "the prompt itself", ["a", "list"], 7])
def test_details_that_are_not_an_object_become_an_empty_one(details):
    thin = event_bus_mod.thin_event({"type": "agent_activity", "agent_name": TARGET,
                                     "details": details})
    assert thin["details"] == {}


def test_an_unknown_top_level_key_is_dropped():
    thin = event_bus_mod.thin_event({
        "type": "agent_activity", "agent_name": TARGET, "activity_state": "started",
        "activity_type": "chat_start", "prompt": PROMPT, "error": ERROR, "details": {}})
    assert set(thin) == {"type", "agent_name", "activity_state", "activity_type",
                         "action", "details"}


def test_the_cut_is_the_same_the_second_time():
    once = event_bus_mod.thin_event({**_stored_with_text(SCOPE_ALL, "failed"), "_eid": "9-0"})
    assert event_bus_mod.thin_event(once) == once
    assert once["_eid"] == "9-0"  # the replay cursor is the dispatcher's own


def test_the_cut_does_not_change_the_dict_it_was_given():
    rich = _stored_with_text(SCOPE_ALL, "failed")
    before = json.dumps(rich, sort_keys=True)
    event_bus_mod.thin_event(rich)
    assert json.dumps(rich, sort_keys=True) == before


@pytest.mark.parametrize("payload", [
    {"type": "agent_report", "agent_name": TARGET, "report_id": "r-1"},
    {"event": "agent_started", "type": "agent_started", "name": TARGET, "data": {"name": TARGET}},
    {"type": "agent_notification", "agent_name": TARGET, "title": "a title"},
    {"type": "resync_required", "reason": "trimmed"},
    {"raw": "not json"},
    "a string",
    None,
])
def test_every_other_event_passes_whole(payload):
    assert event_bus_mod.thin_event(payload) is payload


@pytest.mark.parametrize("activity_type, state, label", [
    ("chat_start", "started", "Processing chat"),
    ("self_task", "started", "Background task"),
    ("agent_collaboration", "started", "Agent collaboration"),
    ("schedule_end", "started", "Schedule completed"),
    ("model_change", "started", "Activity: model_change"),
    ("chat_start", "completed", "Completed: chat_start"),
    ("chat_start", "failed", "Completed: chat_start"),
    ("chat_start", ActivityState.CANCELLED, "Completed: chat_start"),
    (ActivityType.CHAT_START.value, ActivityState.STARTED, "Processing chat"),
    (None, "started", "Activity: activity"),
    ({"text": PROMPT}, "started", "Activity: activity"),
])
def test_the_label_is_made_from_the_type_and_the_state_only(activity_type, state, label):
    assert event_bus_mod.activity_action_label(activity_type, state) == label


# ---------------------------------------------------------------------------
# `agent_collaboration`: already thin, and kept so
# ---------------------------------------------------------------------------


def test_a_collaboration_event_keeps_its_two_agents_and_nothing_added_later():
    thin = event_bus_mod.thin_event({
        "type": "agent_collaboration", "source_agent": CALLER, "target_agent": TARGET,
        "action": "chat", "timestamp": "2026-12-22T10:00:00Z",
        "message_preview": PROMPT[:100], "_eid": "3-0"})
    assert thin == {"type": "agent_collaboration", "source_agent": CALLER,
                    "target_agent": TARGET, "action": "chat",
                    "timestamp": "2026-12-22T10:00:00Z", "_eid": "3-0"}


@pytest.mark.parametrize("action", [
    f"asked: {PROMPT[:50]}", "Chat", "two words", "x" * 41, "", None, 7, ["chat"],
    {"text": PROMPT},
])
def test_a_collaboration_action_that_is_not_a_word_is_dropped(action):
    thin = event_bus_mod.thin_event({
        "type": "agent_collaboration", "source_agent": CALLER, "target_agent": TARGET,
        "action": action})
    assert thin == {"type": "agent_collaboration", "source_agent": CALLER,
                    "target_agent": TARGET}


def test_every_collaboration_broadcast_sends_a_word_the_cut_keeps():
    """`action` is kept only when it is a word. A call site that built it from
    data would be cut silently: this says so first."""
    words = set()
    for path in sorted(_BACKEND.rglob("*.py")):
        if "/tests/" in str(path) or "/venv/" in str(path):
            continue
        source = path.read_text()
        if "broadcast_collaboration_event(" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if (isinstance(node, ast.Call)
                    and getattr(node.func, "id", None) == "broadcast_collaboration_event"):
                (action,) = [k.value for k in node.keywords if k.arg == "action"]
                assert isinstance(action, ast.Constant), f"{path}:{node.lineno}"
                words.add(action.value)
    assert words == {"chat", "parallel_task"}
    for word in words:
        thin = event_bus_mod.thin_event({"type": "agent_collaboration", "action": word})
        assert thin["action"] == word


@pytest.mark.asyncio
async def test_a_collaboration_event_goes_through_the_same_cut_on_the_way_out(fleet):
    slot = _ws_slot(HOLDER)
    stream = _Stream()
    entry_id = stream.put({
        "type": "agent_collaboration", "source_agent": CALLER, "target_agent": TARGET,
        "action": "chat", "message_preview": PROMPT[:100]}, SCOPE_ALL)
    dispatcher = StreamDispatcher()
    dispatcher._clients = {"listener": slot}

    await dispatcher._fanout(entry_id, stream.entries[0][1])

    (received,) = _received(slot)
    assert WORD not in json.dumps(received)
    assert received["source_agent"] == CALLER and received["target_agent"] == TARGET


# ---------------------------------------------------------------------------
# `watchdog_recovery`: the run's error text stays on the execution
# ---------------------------------------------------------------------------

WATCHDOG_ACTIONS = ("orphan_recovered", "auto_terminated", "result_recovered")


@pytest.mark.parametrize("action", WATCHDOG_ACTIONS)
def test_a_watchdog_event_keeps_the_agent_and_its_action_word(action):
    """Not the error text, and not the run's id: for a run a public link started
    the id is what the open link's own routes answer for."""
    thin = event_bus_mod.thin_event({
        "type": "watchdog_recovery", "agent_name": TARGET, "execution_id": "exec-w",
        "action": action, "reason": f"{ERROR}. Cleanup: timed out",
        "timestamp": "2026-12-22T10:00:00Z", "_eid": "4-0"})
    assert thin == {"type": "watchdog_recovery", "agent_name": TARGET, "action": action,
                    "timestamp": "2026-12-22T10:00:00Z", "_eid": "4-0"}


def test_every_watchdog_action_in_the_code_is_a_word_the_cut_keeps():
    source = (_BACKEND / "services" / "cleanup_service.py").read_text()
    for action in WATCHDOG_ACTIONS:
        assert f'"{action}"' in source
    sent = set()
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
        if name in ("_recover_execution", "broadcast") and node.args:
            sent |= {a.value for a in node.args
                     if isinstance(a, ast.Constant) and a.value in WATCHDOG_ACTIONS}
    assert sent == set(WATCHDOG_ACTIONS)


@pytest.mark.asyncio
async def test_the_watchdog_does_not_send_the_error_text(monkeypatch):
    """The source: the same call the watchdog makes after it fails a run."""
    import services.cleanup_service as cleanup_mod

    recorder = _Recorder()
    monkeypatch.setattr(cleanup_mod, "_ws_manager", recorder)

    await cleanup_mod.CleanupService()._broadcast_watchdog_event(
        "auto_terminated", TARGET, "exec-w", f"{ERROR}. Cleanup: timed out")

    (sent,) = recorder.sent
    assert WORD not in json.dumps(sent) and "exec-w" not in json.dumps(sent)
    assert set(sent) == {"type", "agent_name", "action", "timestamp"}
    assert (sent["agent_name"], sent["action"]) == (TARGET, "auto_terminated")


@pytest.mark.asyncio
async def test_a_stored_watchdog_event_reaches_a_shared_person_without_the_error(fleet):
    slot = _ws_slot(HOLDER)
    stream = _Stream()
    cursor = stream.put({"type": "agent_started", "name": TARGET}, SCOPE_ALL)
    rich = {"type": "watchdog_recovery", "agent_name": TARGET, "execution_id": "exec-w",
            "action": "auto_terminated", "reason": f"{ERROR}. Cleanup: timed out"}
    live_id = stream.put(rich, SCOPE_ALL)
    dispatcher = StreamDispatcher()
    dispatcher._redis = stream
    dispatcher._clients = {"listener": slot}

    await dispatcher._fanout(live_id, stream.entries[1][1])
    await dispatcher._catchup("listener", slot, cursor)

    received = _received(slot)
    assert len(received) == 2  # once live, once replayed
    assert WORD not in json.dumps(received) and "exec-w" not in json.dumps(received)
    for payload in received:
        assert set(payload) == {"type", "agent_name", "action", "_eid"}


# ---------------------------------------------------------------------------
# `agent_shared` / `agent_unshared`: the agent's name, not the other person
# ---------------------------------------------------------------------------

OTHER_EMAIL = "someone-else@example.test"


@pytest.mark.parametrize("payload", [
    {"event": "agent_shared", "data": {"name": TARGET, "shared_with": OTHER_EMAIL}},
    {"event": "agent_unshared", "data": {"name": TARGET, "removed_user": OTHER_EMAIL}},
    {"type": "agent_shared", "event": "agent_shared",
     "data": {"agent_name": TARGET, "shared_with": OTHER_EMAIL}, "by": OTHER_EMAIL},
])
def test_a_share_event_keeps_the_agent_and_drops_the_person(payload):
    thin = event_bus_mod.thin_event(payload)
    assert OTHER_EMAIL not in json.dumps(thin)
    assert event_bus_mod.event_kind_of(thin) == event_bus_mod.event_kind_of(payload)
    assert event_bus_mod.agent_names_in_payload(thin) == frozenset({TARGET})
    assert set(thin) <= {"event", "type", "data"}


@pytest.mark.parametrize("data", [None, OTHER_EMAIL, [OTHER_EMAIL]])
def test_share_data_that_is_not_an_object_becomes_an_empty_one(data):
    assert event_bus_mod.thin_event({"event": "agent_shared", "data": data}) == {
        "event": "agent_shared", "data": {}}


def test_no_share_broadcast_in_the_open_tree_builds_the_person_in():
    """The cut covers any producer, also one outside this tree. The ones here
    do not build the email in the first place."""
    sites = []
    for path in sorted(_BACKEND.rglob("*.py")):
        relative = path.relative_to(_BACKEND)
        if relative.parts[0] in ("enterprise", "tests", "venv"):
            continue
        source = path.read_text()
        if "agent_shared" not in source and "agent_unshared" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Dict):
                continue
            keys = {k.value: v for k, v in zip(node.keys, node.values)
                    if isinstance(k, ast.Constant)}
            event = keys.get("event")
            if not (isinstance(event, ast.Constant)
                    and event.value in ("agent_shared", "agent_unshared")):
                continue
            data = keys.get("data")
            assert isinstance(data, ast.Dict), f"{relative}:{node.lineno}"
            names = {k.value for k in data.keys if isinstance(k, ast.Constant)}
            assert names == {"name"}, f"{relative}:{node.lineno}: {names}"
            sites.append(str(relative))
    assert sorted(sites) == ["routers/sharing.py"] * 3 + ["services/system_apply/seats.py"]


@pytest.mark.asyncio
async def test_a_share_event_with_an_email_reaches_no_client_with_it(fleet):
    """Through `publish` and the fan-out, to the owner and to a shared person."""
    async with _Wire() as wire:
        holder, owner = _ws_slot(HOLDER), _ws_slot(OWNER)
        wire.dispatcher._clients = {"holder": holder, "owner": owner}
        manager = _Ws(wire.bus)
        await manager.broadcast(json.dumps(
            {"event": "agent_shared", "data": {"name": TARGET, "shared_with": OTHER_EMAIL}}))
        await manager.broadcast(json.dumps(
            {"event": "agent_unshared", "data": {"name": TARGET, "removed_user": OTHER_EMAIL}}))
        await wire.deliver()

        assert OTHER_EMAIL not in json.dumps(wire.stream.entries)
        for slot in (holder, owner):
            received = _received(slot)
            assert [p["event"] for p in received] == ["agent_shared", "agent_unshared"]
            assert [p["data"] for p in received] == [{"name": TARGET}] * 2


# ---------------------------------------------------------------------------
# A caller who may not see the agent: nothing, as before
# ---------------------------------------------------------------------------

OUTSIDER, OUTSIDER_EMAIL, OUTSIDER_AGENT = (
    "stream-outsider", "stream-outsider@example.test", "s-outsider-agent")

NO_ACCESS = {
    "another person's /ws tab": lambda: _ws_slot(OUTSIDER),
    "another person's user key on /ws/events": lambda: _events_slot(OUTSIDER, OUTSIDER_EMAIL),
    "an agent's key with no permission to the target": (
        lambda: _events_slot(OUTSIDER, OUTSIDER_EMAIL, agent=OUTSIDER_AGENT)),
    "a /ws slot with an empty roster": (
        lambda: _ClientSlot(ws=object(), scope=SCOPE_ALL, send_func=_send)),
    "a /ws/events slot with an empty roster": (
        lambda: _ClientSlot(ws=object(), scope=SCOPE_SCOPED, send_func=_send)),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("who", sorted(NO_ACCESS))
async def test_a_caller_who_may_not_see_the_agent_receives_nothing(fleet, who):
    """The cut narrows what an event carries. Who receives it is unchanged:
    live and replayed, a caller outside the agent's reach gets no event."""
    seed_user(4, OUTSIDER, role="creator")
    _run("UPDATE users SET email = :e WHERE id = 4", e=OUTSIDER_EMAIL)
    seed_agent(OUTSIDER_AGENT, owner_id=4)

    async with _Wire() as wire:
        slot = NO_ACCESS[who]()
        assert TARGET not in slot.accessible_agents
        wire.dispatcher._clients = {"listener": slot}
        cursor = wire.stream.put({"type": "agent_started", "name": "elsewhere"},
                                 slot.scope, "elsewhere")
        wire._delivered = 1

        await wire.owners_turns()
        await wire.deliver()
        assert len(wire.stream.entries) > 1  # the events were published
        assert _received(slot) == []

        await wire.dispatcher._catchup("listener", slot, cursor)
        assert _received(slot) == []



# ---------------------------------------------------------------------------
# A run a public link started: the event does not carry its id
# ---------------------------------------------------------------------------
#
# An open public link has no visitor identity. Its own routes (status, live
# transcript, stop) answer for the link plus the id of a public turn, with no
# sign-in. So that id is the visitor's key to the answer, and a listener who
# holds the link's address must not get it from the stream.

PUBLIC_RUN = "exec-of-a-visitor"
ANYONE = {**BELOW_OWNER, **OWNER_TIER}


# A stop is recorded as its own activity, with the trigger of the one who
# stopped ("user") and the id of the run that was stopped. The visitor's stop
# comes through the public route with no signed-in person; the owner's through
# the chat route. The details are the ones the terminate paths pass.
STOPPED_BY = {
    "not stopped": None,
    "the visitor stops it": lambda: (None, "visitor"),
    "the owner stops it": lambda: (_person(1, OWNER, OWNER_EMAIL), "operator"),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("stopped_by", list(STOPPED_BY))
@pytest.mark.parametrize("trigger_in_details", [True, False],
                         ids=["the details name the trigger", "only the row names it"])
@pytest.mark.parametrize("who", sorted(ANYONE))
async def test_a_public_links_run_is_seen_and_its_id_is_not(
        fleet, monkeypatch, who, trigger_in_details, stopped_by):
    from services import chat_execution_service

    async with _Wire() as wire:
        # The stop's own producer, on this wire.
        monkeypatch.setattr(chat_execution_service, "activity_service", wire.service)
        slot = ANYONE[who]()
        wire.dispatcher._clients = {"listener": slot}

        details = {"message_preview": PROMPT[:100], "execution_id": PUBLIC_RUN}
        if trigger_in_details:
            details["triggered_by"] = "public"
        activity = await wire.service.track_activity(
            agent_name=TARGET, activity_type=ActivityType.CHAT_START, user_id=None,
            triggered_by="public", related_execution_id=PUBLIC_RUN, details=details)
        expected = [("chat_start", "started", {"triggered_by": "public"})]
        if STOPPED_BY[stopped_by]:
            stopper, actor_kind = STOPPED_BY[stopped_by]()
            await chat_execution_service._record_cancel_event(
                TARGET, stopper, PUBLIC_RUN,
                details={"execution_id": PUBLIC_RUN, "task_execution_id": PUBLIC_RUN,
                         "status": "terminated", "actor_kind": actor_kind})
            await wire.service.complete_activity(activity, ActivityState.CANCELLED)
            expected += [("execution_cancelled", "started", {"triggered_by": "user"}),
                         ("execution_cancelled", "completed", {"triggered_by": "user"}),
                         ("chat_start", "cancelled", {"triggered_by": "public"})]
        else:
            await wire.service.complete_activity(
                activity, ActivityState.COMPLETED, details={"response_preview": ANSWER[:200]})
            expected += [("chat_start", "completed", {"triggered_by": "public"})]
        await wire.deliver()

        received = _received(slot)
        assert [(p["activity_type"], p["activity_state"], p["details"])
                for p in received] == expected
        _assert_thin(received)
        assert PUBLIC_RUN not in json.dumps(received)
        # ...and it is not at rest in the stream either.
        assert PUBLIC_RUN not in json.dumps(wire.stream.entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("row, in_details, sent", [
    ("public", "user", {"triggered_by": "public"}),
    ("user", "public", {"triggered_by": "user", "execution_id": PUBLIC_RUN,
                        "related_execution_id": PUBLIC_RUN}),
], ids=["a public row", "a person's row"])
async def test_the_rows_trigger_decides_whatever_the_details_say(fleet, row, in_details, sent):
    """The cut decides by this word, so a producer's details cannot replace it,
    on the start event or on the end event."""
    async with _Wire() as wire:
        slot = ANYONE[sorted(ANYONE)[0]]()
        wire.dispatcher._clients = {"listener": slot}
        details = {"execution_id": PUBLIC_RUN, "triggered_by": in_details}
        activity = await wire.service.track_activity(
            agent_name=TARGET, activity_type=ActivityType.CHAT_START, user_id=None,
            triggered_by=row, related_execution_id=PUBLIC_RUN, details=details)
        await wire.service.complete_activity(
            activity, ActivityState.COMPLETED, details=details)
        await wire.deliver()

        assert [p["details"] for p in _received(slot)] == [sent, sent]
        # The producer's own dict, and so the row, is left as it was.
        assert details == {"execution_id": PUBLIC_RUN, "triggered_by": in_details}


@pytest.mark.asyncio
async def test_a_stored_public_run_event_is_delivered_without_the_id(fleet):
    """Stored before the upgrade, or by a worker not upgraded yet: live and replayed."""
    slot = _ws_slot(HOLDER)
    stream = _Stream()
    cursor = stream.put({"type": "agent_started", "name": TARGET}, SCOPE_ALL)
    rich = {"type": "agent_activity", "agent_name": TARGET, "activity_id": "a-1",
            "activity_type": "chat_start", "activity_state": "started",
            "details": {"execution_id": PUBLIC_RUN, "related_execution_id": PUBLIC_RUN,
                        "triggered_by": "public", "message_preview": PROMPT[:100]}}
    live_id = stream.put(rich, SCOPE_ALL, TARGET)
    dispatcher = StreamDispatcher()
    dispatcher._redis = stream
    dispatcher._clients = {"listener": slot}

    await dispatcher._fanout(live_id, stream.entries[1][1])
    await dispatcher._catchup("listener", slot, cursor)

    received = _received(slot)
    assert len(received) == 2  # once live, once replayed
    assert PUBLIC_RUN not in json.dumps(received)
    assert [p["details"] for p in received] == [{"triggered_by": "public"}] * 2


# The two ids go only on the activity types whose event names the run's own
# trigger. Every `track_activity` call was read for this (the census below):
#   chat_start           the run's dispatch activity, and a signed-in chat's
#   agent_collaboration  the caller's arrow; the run is an agent's or an A2A call
#   self_task            the agent's own background task
# `execution_cancelled` records a stop under the stopper's trigger, with the id
# of the stopped run, which may be a public link's. No other type has a
# producer that sends an id.
ID_TYPES = ("agent_collaboration", "chat_start", "self_task")
NO_ID_TYPES = ("execution_cancelled", "chat_end", "tool_call", "schedule_start", "schedule_end",
               "file_access", "model_change", "credential_reload", "git_sync")


def _ids_of(activity_type, trigger="agent", state="started"):
    details = event_bus_mod.thin_event({
        "type": "agent_activity", "agent_name": TARGET, "activity_type": activity_type,
        "activity_state": state,
        "details": {"execution_id": "e-1", "related_execution_id": "e-1",
                    "triggered_by": trigger}})["details"]
    return {key: details[key] for key in ("execution_id", "related_execution_id")
            if key in details}


def test_the_types_that_keep_the_ids_are_the_ones_this_file_states():
    assert event_bus_mod._ID_ACTIVITY_TYPES == frozenset(ID_TYPES)
    # Every activity type there is has been placed on one side.
    assert {member.value for member in ActivityType} == set(ID_TYPES) | set(NO_ID_TYPES)


@pytest.mark.parametrize("activity_type", ID_TYPES)
def test_a_listed_type_keeps_both_ids(activity_type):
    assert _ids_of(activity_type) == {"execution_id": "e-1", "related_execution_id": "e-1"}
    assert _ids_of(ActivityType(activity_type), state="completed") == {
        "execution_id": "e-1", "related_execution_id": "e-1"}


@pytest.mark.parametrize("trigger", ["user", "agent", "public", "schedule", None])
@pytest.mark.parametrize("activity_type", [
    *NO_ID_TYPES, ActivityType.EXECUTION_CANCELLED, "a_type_added_later", None, 7,
    ["chat_start"], {"chat_start": 1}])
def test_a_type_outside_the_list_sends_neither_id_whatever_its_trigger(activity_type, trigger):
    assert _ids_of(activity_type, trigger) == {}
    assert _ids_of(activity_type, trigger, state="completed") == {}


def _activity_producers():
    """Every `track_activity(...)` call in the open tree: file, function, type."""
    for path in sorted(_BACKEND.rglob("*.py")):
        rel = str(path.relative_to(_BACKEND))
        if rel.startswith(("enterprise/", "venv/")) or "/tests/" in f"/{rel}":
            continue
        source = path.read_text()
        if "track_activity(" not in source:
            continue
        tree = ast.parse(source)
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(func):
                if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "track_activity"):
                    continue
                kinds = [kw.value for kw in node.keywords if kw.arg == "activity_type"]
                assert len(kinds) == 1 and isinstance(kinds[0], ast.Attribute), (
                    f"{rel}:{node.lineno}: the activity type is not a named member")
                yield rel, func.name, kinds[0].attr


# Read for this rule: does the event name the trigger of the run whose id it carries?
PRODUCERS_READ = {
    ("services/task_execution_service.py", "start_dispatch_activity", "CHAT_START"):
        "the run's own trigger, passed through",
    ("services/chat_execution_service.py", "prepare_chat_execution", "CHAT_START"):
        "a signed-in /chat: agent, mcp or user. A public link's run does not come this way",
    ("services/chat_execution_service.py", "prepare_chat_execution", "AGENT_COLLABORATION"):
        "the caller's arrow for an agent's /chat: the run is the agent's",
    ("services/chat_execution_service.py", "create_task_execution_and_activities", "AGENT_COLLABORATION"):
        "the caller's arrow for an agent's /task: the run is the agent's",
    ("services/chat_execution_service.py", "create_task_execution_and_activities", "SELF_TASK"):
        "the agent's own background task",
    ("services/aauth/inbound.py", "record_activity", "AGENT_COLLABORATION"):
        "an inbound A2A call: the run is that call's",
    ("services/dispatch_admission_service.py", "_record_depth_refusal", "AGENT_COLLABORATION"):
        "no id: the call was refused before a run existed",
    ("services/a2a_outbound_service.py", "_record_activity", "AGENT_COLLABORATION"):
        "no id: an outbound call",
    ("services/aauth/resource_call.py", "record_activity", "AGENT_COLLABORATION"):
        "no id: an outbound call",
    ("services/subscription_auto_switch.py", "_perform_auto_switch", "SCHEDULE_END"):
        "no id: a system event",
    ("services/chat_execution_service.py", "_record_cancel_event", "EXECUTION_CANCELLED"):
        "THE EXCEPTION: the stopper's trigger with the stopped run's id. Its type sends no id",
}


def test_every_activity_producer_was_read_for_whose_trigger_it_sends():
    """A new producer, or a producer of another type, fails here until someone
    reads whether its event names the trigger of the run whose id it carries.
    If it does not, its type must stay out of `_ID_ACTIVITY_TYPES`."""
    found = set(_activity_producers())
    assert found == set(PRODUCERS_READ), (
        f"new: {sorted(found - set(PRODUCERS_READ))}; gone: {sorted(set(PRODUCERS_READ) - found)}")
    sends_an_id_under_another_trigger = {
        kind for (_, _, kind), why in PRODUCERS_READ.items() if why.startswith("THE EXCEPTION")}
    assert sends_an_id_under_another_trigger == {"EXECUTION_CANCELLED"}
    for kind in sends_an_id_under_another_trigger:
        assert ActivityType[kind].value not in event_bus_mod._ID_ACTIVITY_TYPES


def test_only_a_public_links_run_loses_its_id():
    """Every other trigger keeps the id: its routes ask who the caller is."""
    def details_for(trigger):
        return event_bus_mod.thin_event({
            "type": "agent_activity", "agent_name": TARGET, "activity_type": "chat_start",
            "activity_state": "started",
            "details": {"execution_id": "e-1", "related_execution_id": "e-1",
                        "triggered_by": trigger}})["details"]

    assert details_for("public") == {"triggered_by": "public"}
    for trigger in ("user", "schedule", "agent", "manual", "mcp", "webhook", "a2a"):
        assert details_for(trigger) == {
            "execution_id": "e-1", "related_execution_id": "e-1", "triggered_by": trigger}


@pytest.mark.parametrize("state", ["started", "completed"])
@pytest.mark.parametrize("activity_type", ID_TYPES)
@pytest.mark.parametrize("named", [{}, {"triggered_by": None}, {"triggered_by": ""}],
                         ids=["absent", "null", "empty"])
def test_a_listed_type_that_names_no_trigger_sends_no_id(activity_type, named, state):
    """The public-link rule reads the trigger. An event that lost it may be about
    a visitor's run, so it sends no id."""
    thin = event_bus_mod.thin_event({
        "type": "agent_activity", "agent_name": TARGET, "activity_type": activity_type,
        "activity_state": state,
        "details": {"execution_id": "e-1", "related_execution_id": "e-1", **named}})
    assert thin["details"] == named


@pytest.mark.parametrize("trigger", [["public"], {"public": 1}, 7, True],
                         ids=["a list", "an object", "a number", "a boolean"])
def test_a_trigger_that_is_not_a_string_does_not_stop_the_cut(trigger):
    """A stored entry can hold any JSON value. The cut must not raise on one:
    a raise in the fan-out stalls delivery for every client. Such a value names
    no trigger, so no id goes with it."""
    thin = event_bus_mod.thin_event({
        "type": "agent_activity", "agent_name": TARGET, "activity_type": "chat_start",
        "activity_state": "started",
        "details": {"execution_id": "e-1", "triggered_by": trigger,
                    "message_preview": PROMPT[:100]}})
    assert thin["details"] == {"triggered_by": trigger}


# ---------------------------------------------------------------------------
# Review rows: control events, enum members, entries that are not events
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_control_event_passes_whole_in_and_out():
    """A control event is for the workers, never for a client. One whose kind
    is a name the cut knows must still reach the worker's handler with every key."""
    control = {"type": "agent_shared", "recheck": "user", "username": "someone",
               "data": {"name": TARGET, "shared_with": OTHER_EMAIL}}
    stream = _Stream()
    bus = EventBus()
    bus._redis = stream
    await bus.start()
    try:
        await bus.publish(dict(control), scope=event_bus_mod.SCOPE_CONTROL)
        await asyncio.wait_for(bus._outbound.join(), timeout=2.0)
    finally:
        await bus.stop()
    ((entry_id, fields),) = stream.entries
    assert json.loads(fields["payload"]) == control

    handled = []
    dispatcher = StreamDispatcher()
    dispatcher._redis = stream
    dispatcher.set_control_handler(handled.append)
    slot = _ClientSlot(ws=object(), scope=SCOPE_ALL, send_func=_send, is_admin=True)
    dispatcher._clients = {"an admin": slot}
    await dispatcher._fanout(entry_id, fields)
    assert handled == [control]
    assert _received(slot) == []  # and no client got it


def test_the_label_reads_an_enum_member_as_its_value():
    assert event_bus_mod.activity_action_label(
        ActivityType.CHAT_START, ActivityState.STARTED) == "Processing chat"
    assert event_bus_mod.activity_action_label(
        ActivityType.CHAT_START, ActivityState.COMPLETED) == "Completed: chat_start"
    assert event_bus_mod.activity_action_label(None, "started") == "Activity: activity"


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [
    json.dumps([["type", "agent_activity"], ["agent_name", TARGET],
                ["details", {"message_preview": PROMPT[:100]}]]),
    json.dumps(PROMPT[:100]),
    json.dumps(7),
], ids=["a list of pairs", "a string", "a number"])
async def test_an_entry_that_is_not_a_json_object_delivers_nothing_of_itself(fleet, stored):
    """`publish` always stores an object. Anything else in the stream is not an
    event: no client gets its content, live or replayed, and delivery goes on."""
    slot = _ws_slot(ADMIN)
    stream = _Stream()
    cursor = stream.put({"type": "agent_started", "name": TARGET}, SCOPE_ALL)
    stream.entries.append(("2-0", {"payload": stored, "scope": SCOPE_ALL, "agent_name": TARGET}))
    dispatcher = StreamDispatcher()
    dispatcher._redis = stream
    dispatcher._clients = {"listener": slot}

    await dispatcher._fanout("2-0", stream.entries[1][1])
    await dispatcher._catchup("listener", slot, cursor)

    received = _received(slot)
    assert WORD not in json.dumps(received)
    assert received == [{"_eid": "2-0"}] * 2

