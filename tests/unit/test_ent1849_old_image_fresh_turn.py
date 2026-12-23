"""A chat turn outside the agent's own conversation is never sent to an agent
that would run it inside (trinity-enterprise#1849).

The backend sends such a turn with `isolated_session`. An agent on an older
base image can accept that field and ignore it, and answers as if all were
well. The backend now reads what the agent's `/api/chat` accepts first, uses
the task form where that is always fresh, and refuses the turn when neither
form keeps it apart or when it cannot tell.

Real database, principals, chat route, admission, payload, dispatch loop and
finalizer (the world of `test_ent1837_chat_conversation`). The agent is a
stand-in behind the HTTP client: it publishes the request schema of its image
and keeps conversations as that image does, read from the released agent
servers. It answers with everything said in the conversation the turn ran in.
"""
from __future__ import annotations

import asyncio
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException

_UNIT = Path(__file__).resolve().parent
if str(_UNIT) not in sys.path:
    sys.path.insert(0, str(_UNIT))

from db_harness import db_backend, run as _hrun  # noqa: E402,F401 - `db_backend` backs `world`
from test_ent751_gate_entries import FIN, OWNER, REQ, world  # noqa: E402,F401 - `world` is a fixture
import test_ent1837_chat_conversation as _C  # noqa: E402
from test_ent1837_chat_conversation import w  # noqa: E402,F401 - `w` is a fixture

import services.agent_auth as _AUTH  # noqa: E402
import services.chat_execution_service as _CE  # noqa: E402
import services.chat_isolation as _ISO  # noqa: E402
import services.credential_sink as _SINK  # noqa: E402
import services.docker_service as _DOCKER  # noqa: E402
from database import db  # noqa: E402
from models import ActivityState, ChatMessageRequest  # noqa: E402

pytestmark = pytest.mark.unit

# `w` stubs both; the real ones run here.
_REAL_WALK = _CE._walk_chat_dispatch
_REAL_FIELDS = _ISO._chat_request_fields

CODEWORD, PLANTED = _C.CODEWORD, _C.PLANTED
OUTDATED = (
    "This turn did not run. This agent is on an old base image that keeps one conversation "
    "for everyone who uses it. The agent's owner can fix this: update the base image, then "
    "stop and start the agent."
)
UNCHECKED = (
    "This turn did not run. Trinity could not check whether this agent keeps each person's "
    "conversation apart. Try again in a moment."
)

# What `ChatRequest` accepts, per image generation.
FIELDS = {
    "0.9": ("message", "stream", "model", "system_prompt", "execution_id"),
    "1.0": ("message", "stream", "model", "system_prompt", "execution_id", "isolated_session"),
    "new": ("message", "stream", "model", "system_prompt", "execution_id", "isolated_session",
            "resume_session_id"),
}


class _Agent:
    def __init__(self):
        self.runs("claude-code", "new")
        self.own, self.store, self.calls = None, {}, []
        self.schema = None      # a callable replaces the schema's answer
        self.task_status = "success"
        self.answers = []       # queued replies, before the normal ones

    def runs(self, runtime, image):
        self.runtime, self.image = runtime, image
        self.env, self.label = runtime, runtime

    # -- the wire -----------------------------------------------------------
    def handle(self, request):
        path = request.url.path
        if path == "/openapi.json":
            self.calls.append((path, None))
            if self.schema is not None:
                return self.schema()
            return httpx.Response(200, json={"components": {"schemas": {"ChatRequest": {
                "properties": {name: {} for name in FIELDS[self.image]}}}}})
        body = json.loads(request.content)
        self.calls.append((path, body))
        if self.answers:
            return self.answers.pop(0)
        return httpx.Response(200, json={"/api/chat": self._chat, "/api/task": self._task}[path](body))

    def _say(self, sid, message):
        said = self.store.setdefault(sid, [])
        said.append(message)
        return " | ".join(said)

    def _chat(self, body):
        keeps_apart = self.image == "new" or (
            self.image == "1.0" and self.runtime in ("claude-code", "opencode"))
        if body.get("isolated_session") and keeps_apart:
            given = body.get("resume_session_id") if self.image == "new" else None
            sid = given if given in self.store else str(uuid.uuid4())
        else:
            sid = self.own if self.own in self.store else str(uuid.uuid4())
            self.own = sid
        return {"response": self._say(sid, body["message"]), "execution_log": [],
                "execution_log_simplified": [],
                "metadata": {"session_id": sid, "cost_usd": 0.01, "output_tokens": 1},
                "session": {"context_tokens": 10, "context_window": 200000}}

    def _task(self, body):
        sid = str(uuid.uuid4())
        if self.image == "0.9" and self.runtime != "codex":
            self.own = sid      # the next chat turn continues the newest on disk
        return {"response": self._say(sid, body["message"]),
                "execution_log": [{"type": "assistant", "message": {"content": [
                    {"type": "tool_use", "name": "Read", "input": {"file": "a"}}]}}],
                "metadata": {"session_id": sid, "cost_usd": 0.02, "input_tokens": 77,
                             "context_window": 1000, "output_tokens": 3},
                "session_id": sid, "status": self.task_status, "timestamp": "2026-12-22T00:00:00"}

    # -- what the tests read ------------------------------------------------
    @property
    def turns(self):
        return [(path, body) for path, body in self.calls if path != "/openapi.json"]

    @property
    def schema_reads(self):
        return sum(path == "/openapi.json" for path, _ in self.calls)


@pytest.fixture
def old(w, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AGENT_AUTH_SECRET", "s1849-agent-secret")
    monkeypatch.setattr(_CE, "_walk_chat_dispatch", _REAL_WALK)
    monkeypatch.setattr(_ISO, "_chat_request_fields", _REAL_FIELDS)
    agent = _Agent()
    real_client = httpx.AsyncClient
    monkeypatch.setattr(_AUTH, "httpx", SimpleNamespace(
        AsyncClient=lambda **kw: real_client(transport=httpx.MockTransport(agent.handle), **kw)))
    monkeypatch.setattr(_SINK, "get_agent_container", lambda name: SimpleNamespace(
        labels={"trinity.agent-runtime": agent.label} if agent.label else {},
        attrs={"Config": {"Env": [f"AGENT_RUNTIME={agent.env}"] if agent.env else []}}))
    # The other reader of the runtime: the label alone, Claude Code without one.
    monkeypatch.setattr(_DOCKER, "get_agent_runtime", lambda name: agent.label or "claude-code")

    real_sleep = asyncio.sleep
    monkeypatch.setattr(asyncio, "sleep", lambda _s, *a: real_sleep(0, *a))
    w.agent = agent
    return w


def _refused(w, principal, message="hi", **kw):  # noqa: F811
    with pytest.raises(HTTPException) as e:
        _C._say(w, principal, message, **kw)
    return e.value


def _last_row():
    rows = db.get_agent_executions(FIN, limit=1)
    return db.get_execution(rows[0].id)


def _code(error):
    return (error.headers or {}).get("X-Trinity-Error-Code")


IGNORES_THE_FIELD = pytest.mark.parametrize("runtime", ["gemini-cli", "codex"])


# ---------------------------------------------------------------------------
# 1. An image that accepts the field and ignores it: fresh, as a task
# ---------------------------------------------------------------------------

@IGNORES_THE_FIELD
def test_another_person_does_not_read_the_owners_conversation(old, runtime):
    old.agent.runs(runtime, "1.0")
    _C._say(old, _C._person(OWNER), f"remember {CODEWORD}")
    reply = _C._say(old, _C._person(_C.ADMIN), "was a codeword mentioned?")
    assert CODEWORD not in reply and "was a codeword mentioned?" in reply


@IGNORES_THE_FIELD
def test_the_owner_does_not_continue_what_another_person_wrote(old, runtime):
    old.agent.runs(runtime, "1.0")
    owner = _C._person(OWNER)
    _C._say(old, owner, f"remember {CODEWORD}")
    _C._say(old, _C._person(_C.ADMIN), PLANTED)
    reply = _C._say(old, owner, "what was it?")
    assert PLANTED not in reply and CODEWORD in reply


@IGNORES_THE_FIELD
def test_a_connector_keys_turns_are_fresh(old, runtime):
    old.agent.runs(runtime, "1.0")
    _C._say(old, _C._person(OWNER), f"remember {CODEWORD}")
    key = _C._connector_key(old.ids[OWNER])
    first, second = _C._say(old, key, "step one"), _C._say(old, key, "step two")
    assert CODEWORD not in first
    assert "step one" not in second and "step two" in second


@IGNORES_THE_FIELD
def test_another_owners_agent_gets_a_fresh_turn(old, runtime):
    old.agent.runs(runtime, "1.0")
    _C._say(old, _C._person(OWNER), f"remember {CODEWORD}")
    caller = _C._agent_key(_C.OTHER_AGENT, _C.OTHER_OWNER,
                           turn=_C._cron_run(_C.OTHER_AGENT, _C.OTHER_OWNER))
    assert CODEWORD not in _C._say(old, caller, "step one", source_agent=_C.OTHER_AGENT)


@IGNORES_THE_FIELD
def test_the_owners_self_approved_gated_turn_stays_out_of_the_agents_conversation(old, runtime):
    old.agent.runs(runtime, "1.0")
    owner = _C._person(OWNER)
    _C._say(old, owner, f"remember {CODEWORD}")
    assert CODEWORD not in _C._say(old, owner, "/pay-invoice 100 EUR")
    assert "/pay-invoice" not in _C._say(old, owner, "what was it?")


def test_the_task_carries_the_turn_and_nothing_that_names_a_conversation(old):
    old.agent.runs("gemini-cli", "1.0")
    _C._say(old, _C._person(_C.ADMIN), "hi")
    (path, body), = old.agent.turns
    assert path == "/api/task"
    assert body["message"] == "hi" and body["execution_id"] and body["system_prompt"]
    assert body["disable_auto_memory"] is True
    assert body["timeout_seconds"] == db.get_execution_timeout(FIN)
    assert not {"stream", "isolated_session", "resume_session_id", "async_result",
                "persist_session"} & set(body)


def test_a_task_never_names_a_conversation_to_continue():
    # The chat path clears the kept conversation before it builds the payload,
    # so no turn reaches this strip with an id today. A Codex task honours one.
    kept = {"message": "hi", "model": "m", "system_prompt": "s", "execution_id": "e",
            "disable_auto_memory": True}
    chat = {**kept, "stream": False, "isolated_session": True, "resume_session_id": "someone"}
    assert _ISO.task_payload(chat) == kept
    assert chat["resume_session_id"] == "someone"      # the chat's own payload is not changed


def test_the_answer_reads_like_a_chat_answer(old):
    old.agent.runs("codex", "1.0")
    answer = asyncio.run(old.router.chat_with_agent(
        request=ChatMessageRequest(message="hi"), name=FIN, current_user=_C._person(_C.ADMIN),
        x_source_agent=None, x_via_mcp="true", idempotency_key="i-shape-1849",
        x_trinity_execution_id=None))
    assert answer["response"] == "hi"
    assert answer["session"] == {"total_cost_usd": 0.02, "context_tokens": 77,
                                 "context_window": 1000, "message_count": 2, "model": None}
    assert answer["execution_log_simplified"] == [
        {"type": "tool_use", "tool": "Read", "input": {"file": "a"}}]
    row = _last_row()
    assert (row.status, row.response, row.context_used, row.context_max) == ("success", "hi", 77, 1000)
    assert row.claude_session_id == answer["session_id"]
    assert "status" not in answer                      # a task's own label


def test_nothing_is_kept_and_an_id_kept_earlier_is_forgotten(old):
    """A person's turn on an image that ignores the field answered with the id
    of the conversation everyone shared, and that id was kept as theirs."""
    admin = _C._person(_C.ADMIN)
    _C._say(old, admin, "one")                         # a current image keeps theirs
    assert _C._kept_id(old.ids[_C.ADMIN]) is not None
    old.agent.runs("gemini-cli", "1.0")
    _C._say(old, admin, "two")
    assert _C._kept_id(old.ids[_C.ADMIN]) is None


# ---------------------------------------------------------------------------
# 2. An image that does not know the field: refused, on every runtime
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("runtime", ["claude-code", "gemini-cli", "codex"])
def test_an_image_without_the_field_refuses_the_turn(old, runtime):
    old.agent.runs(runtime, "0.9")
    owner = _C._person(OWNER)
    _C._say(old, owner, f"remember {CODEWORD}")
    before = len(old.agent.turns)

    error = _refused(old, _C._person(_C.ADMIN), PLANTED)

    assert (error.status_code, error.detail, _code(error)) == (409, OUTDATED, "agent_image_outdated")
    assert len(old.agent.turns) == before              # no turn reached the agent
    row = _last_row()
    assert (row.status, row.error) == ("failed", OUTDATED)
    assert PLANTED not in _C._say(old, owner, "what was it?")


def test_a_refused_turn_frees_what_it_held(old, monkeypatch):
    """The slot, both activities and the idempotency claim: the same request
    sent again after the agent's image is updated runs."""
    released = []
    capacity = old.world.capacity
    real = capacity.release

    async def _release(*a, **k):
        released.append(a)
        return await real(*a, **k)

    monkeypatch.setattr(capacity, "release", _release)
    done = AsyncMock()
    monkeypatch.setattr(_CE.activity_service, "complete_activity", done)
    old.agent.runs("codex", "0.9")
    admin = _C._person(_C.ADMIN)

    def _send():
        return asyncio.run(old.router.chat_with_agent(
            request=ChatMessageRequest(message="hi"), name=FIN, current_user=admin,
            x_source_agent=None, x_via_mcp="true", idempotency_key="i-again-1849",
            x_trinity_execution_id=None))

    with pytest.raises(HTTPException):
        _send()
    assert len(released) == 1
    assert [c.kwargs["status"] for c in done.await_args_list] == [ActivityState.FAILED]
    old.agent.runs("codex", "new")
    assert _send()["response"] == "hi"


def test_an_agents_refused_call_closes_the_callers_activity_too(old, monkeypatch):
    done = AsyncMock()
    monkeypatch.setattr(_CE.activity_service, "complete_activity", done)
    old.agent.runs("codex", "0.9")
    caller = _C._agent_key(_C.OTHER_AGENT, _C.OTHER_OWNER,
                           turn=_C._cron_run(_C.OTHER_AGENT, _C.OTHER_OWNER))
    _refused(old, caller, source_agent=_C.OTHER_AGENT)
    assert [c.kwargs["status"] for c in done.await_args_list] == [ActivityState.FAILED] * 2


# ---------------------------------------------------------------------------
# 3. Fail closed
# ---------------------------------------------------------------------------

def _raises(exc):
    def _answer():
        raise exc
    return _answer


@pytest.mark.parametrize("schema", [
    pytest.param(_raises(httpx.ConnectError("booting")), id="unreachable"),
    pytest.param(_raises(httpx.ReadTimeout("slow")), id="timeout"),
    pytest.param(lambda: httpx.Response(401, json={"detail": "no"}), id="401"),
    pytest.param(lambda: httpx.Response(500, text="boom"), id="500"),
    pytest.param(lambda: httpx.Response(200, text="<html>"), id="not-json"),
    pytest.param(lambda: httpx.Response(200, json={"paths": {}}), id="no-chat-request"),
])
def test_an_agent_that_cannot_be_read_gets_no_turn(old, schema):
    old.agent.schema = schema
    error = _refused(old, _C._person(_C.ADMIN))
    assert (error.status_code, error.detail, _code(error)) == (502, UNCHECKED, "isolation_check_failed")
    assert old.agent.turns == []
    assert _last_row().error == UNCHECKED


def test_an_agent_that_never_answers_the_check_is_given_up_on(old, monkeypatch):
    """The whole read has one limit: the sweep for a run that never started
    acts after 60 s, and the caller is waiting."""
    assert _ISO.SCHEMA_READ_TIMEOUT_SECONDS <= 15
    monkeypatch.setattr(_ISO, "SCHEMA_READ_TIMEOUT_SECONDS", 0.05)

    async def _hang(_name):
        try:
            await asyncio.wait_for(asyncio.Event().wait(), 1)
        except asyncio.TimeoutError:
            return frozenset(FIELDS["new"])            # an answer that comes too late

    monkeypatch.setattr(_ISO, "_read_schema", _hang)
    assert _refused(old, _C._person(_C.ADMIN)).status_code == 502


def test_a_starting_agent_is_asked_again(old):
    """The dispatch retries a connection three times; so does the check."""
    left = [httpx.ConnectError("booting"), httpx.ConnectError("booting")]

    def _boot():
        if left:
            raise left.pop()
        old.agent.schema = None
        return old.agent.handle(httpx.Request("GET", "http://a/openapi.json"))

    old.agent.schema = _boot
    assert _C._say(old, _C._person(_C.ADMIN), "hi") == "hi"


@pytest.mark.parametrize("env, label", [
    pytest.param("gemini-cli", None, id="label-missing"),
    pytest.param("gemini-cli", "claude-code", id="env-and-label-disagree"),
    pytest.param("something-new", "something-new", id="a-runtime-nobody-listed"),
])
def test_a_runtime_that_is_not_known_to_start_fresh_gets_a_task(old, env, label):
    old.agent.runs("gemini-cli", "1.0")
    old.agent.env, old.agent.label = env, label
    _C._say(old, _C._person(OWNER), f"remember {CODEWORD}")
    assert CODEWORD not in _C._say(old, _C._person(_C.ADMIN), "hi")
    path, body = old.agent.turns[-1]
    assert path == "/api/task"
    assert "model" not in body                         # never a Claude id for a Gemini CLI agent


def test_a_container_that_cannot_be_read_gets_a_task(old, monkeypatch):
    old.agent.runs("gemini-cli", "1.0")

    def _away(_name):
        raise RuntimeError("docker away")

    monkeypatch.setattr(_SINK, "get_agent_container", _away)
    _C._say(old, _C._person(_C.ADMIN), "hi")
    assert old.agent.turns[-1][0] == "/api/task"


# ---------------------------------------------------------------------------
# 4. What a connector key reads
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("image, schema, status, code, sentence", [
    pytest.param("0.9", None, 409, "agent_image_outdated", OUTDATED, id="old-image"),
    pytest.param("new", lambda: httpx.Response(500), 502, "isolation_check_failed", UNCHECKED,
                 id="cannot-tell"),
])
def test_a_connector_key_is_told_why(old, image, schema, status, code, sentence):
    old.agent.runs("claude-code", image)
    old.agent.schema = schema
    error = _refused(old, _C._connector_key(old.ids[OWNER]))
    assert (error.status_code, error.detail) == (status, {"error": code, "message": sentence})


def test_a_connector_key_reads_no_agent_text_through_the_two_codes():
    from services import connector_service

    out = connector_service.chat_error_detail("the agent's own words", "agent_image_outdated")
    assert out["message"] == OUTDATED
    other = connector_service.chat_error_detail("the agent's own words", "agent_error")
    assert other["message"] == "The run failed or did not finish in this call."


# ---------------------------------------------------------------------------
# 5. Cancel, and the subscription walk
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("cancel_first", [False, True], ids=["answer-first", "terminate-first"])
def test_a_cancelled_turn_is_not_a_success(old, monkeypatch, cancel_first):
    """A task answers a cancelled turn 200 with `status: "cancelled"`."""
    done = AsyncMock()
    monkeypatch.setattr(_CE.activity_service, "complete_activity", done)
    committed = AsyncMock()
    monkeypatch.setattr(_CE, "_commit_chat_walk", committed)
    old.agent.runs("gemini-cli", "1.0")
    old.agent.task_status = "cancelled"
    if cancel_first:
        real = old.agent._task

        def _task(body):
            _hrun("UPDATE schedule_executions SET status = 'cancelled' WHERE id = :i",
                  i=body["execution_id"])
            return real(body)

        old.agent._task = _task

    error = _refused(old, _C._person(_C.ADMIN), "stop me")

    assert error.status_code == 409
    row = _last_row()
    assert row.status == "cancelled" and not row.response
    assert [c.kwargs["status"] for c in done.await_args_list] == [ActivityState.CANCELLED]
    committed.assert_not_awaited()                     # no trial subscription is kept for it


def test_a_turn_cancelled_while_the_agent_is_checked_does_not_start(old):
    """The stop finds no process yet, so nothing else would hold the turn."""
    def _stopped():
        _hrun("UPDATE schedule_executions SET status = 'cancelled' WHERE status = 'running'")
        old.agent.schema = None
        return old.agent.handle(httpx.Request("GET", "http://a/openapi.json"))

    old.agent.schema = _stopped
    assert _refused(old, _C._person(_C.ADMIN)).status_code == 409
    assert old.agent.turns == []
    assert _last_row().status == "cancelled"


def test_a_re_issued_task_gets_the_time_the_turn_has_left(old, monkeypatch):
    """The walk sends the turn again with another credential: still as a task,
    and no longer than what is left."""
    from services import subscription_auto_switch as sas

    walk = SimpleNamespace(active=None, override_supported=None, attempts=[], stop_reason=None,
                           committed=None, summary=lambda: {}, trail_text=lambda: "",
                           ran_on=lambda: (None, None))
    monkeypatch.setattr(sas, "start_subscription_walk", lambda *a, **k: walk)
    monkeypatch.setattr(sas, "note_override_honoured", lambda *a, **k: True)
    monkeypatch.setattr(sas, "advance_subscription_walk",
                        AsyncMock(return_value=SimpleNamespace(kind="subscription")))
    monkeypatch.setattr(_CE, "_commit_chat_walk", AsyncMock())
    from datetime import datetime, timedelta

    clock = {"now": datetime(2026, 12, 22)}

    class _Clock(datetime):
        @classmethod
        def utcnow(cls):
            return clock["now"]

    monkeypatch.setattr(_CE, "datetime", _Clock)
    old.agent.runs("gemini-cli", "1.0")

    def _limited():
        clock["now"] += timedelta(seconds=100)
        return httpx.Response(429, json={"detail": "usage limit reached"})

    class _Late(list):
        def pop(self, _i=0):
            super().pop(0)
            return _limited()

    old.agent.answers = _Late(["x"])
    _C._say(old, _C._person(_C.ADMIN), "hi")

    assert [path for path, _ in old.agent.turns] == ["/api/task", "/api/task"]
    first, second = (body["timeout_seconds"] for _, body in old.agent.turns)
    assert first == db.get_execution_timeout(FIN)
    assert second == first - 100
    assert isinstance(second, int)


# ---------------------------------------------------------------------------
# 6. What does not change
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("image", ["0.9", "1.0", "new"])
@pytest.mark.parametrize("runtime", ["claude-code", "gemini-cli", "codex", "opencode"])
def test_the_owners_own_turn_is_todays(old, runtime, image):
    """No check, no new field, the same route, one conversation."""
    old.agent.runs(runtime, image)
    owner = _C._person(OWNER)
    _C._say(old, owner, f"remember {CODEWORD}")
    assert CODEWORD in _C._say(old, owner, "what was it?")
    assert old.agent.schema_reads == 0
    assert {path for path, _ in old.agent.turns} == {"/api/chat"}
    assert set(old.agent.turns[-1][1]) == {"message", "stream", "system_prompt", "execution_id"}


def test_an_agent_that_acts_for_the_owner_is_not_checked(old):
    old.agent.runs("gemini-cli", "0.9")
    _C._say(old, _C._person(OWNER), f"remember {CODEWORD}")
    assert CODEWORD in _C._say(old, _C._agent_key(REQ, OWNER), "what was it?", source_agent=REQ)
    assert old.agent.schema_reads == 0


@pytest.mark.parametrize("runtime", ["claude-code", "opencode"])
def test_a_runtime_that_honours_the_field_stays_on_the_chat_route(old, runtime):
    old.agent.runs(runtime, "1.0")
    _C._say(old, _C._person(OWNER), f"remember {CODEWORD}")
    assert CODEWORD not in _C._say(old, _C._person(_C.ADMIN), "hi")
    path, body = old.agent.turns[-1]
    assert path == "/api/chat" and body["isolated_session"] is True


@pytest.mark.parametrize("runtime", ["claude-code", "gemini-cli"])
def test_a_current_image_keeps_a_persons_conversation(old, runtime):
    old.agent.runs(runtime, "new")
    admin = _C._person(_C.ADMIN)
    _C._say(old, admin, "my word is QUINCE")
    assert "QUINCE" in _C._say(old, admin, "what is my word?")
    assert {path for path, _ in old.agent.turns} == {"/api/chat"}


def test_a_script_playbook_still_runs_on_an_old_image(old, monkeypatch):
    """The backend runs it; no conversation is involved."""
    old.agent.runs("codex", "0.9")
    monkeypatch.setattr(_CE, "_script_chat_turn", AsyncMock(return_value={"response": "ran"}))
    assert _C._say(old, _C._person(_C.ADMIN), "/nightly") == "ran"
    assert old.agent.calls == []


# ---------------------------------------------------------------------------
# 7. The contract with the agent server
# ---------------------------------------------------------------------------

def test_the_real_agent_server_publishes_both_fields():
    """The backend reads support from this schema. If a field is renamed, or
    the schema is no longer served, every such turn would be refused."""
    from agent_server.main import app

    assert app.openapi_url == "/openapi.json"
    fields = app.openapi()["components"]["schemas"]["ChatRequest"]["properties"]
    assert {"isolated_session", "resume_session_id"} <= set(fields)


def test_every_runtime_of_the_agent_server_is_known_to_start_fresh():
    """The schema proves the field, not the behaviour. A current image is
    trusted on every runtime, and `test_ent1837_agent_conversation` runs each
    of these four through the real route. A fifth fails here until it has a
    test there too."""
    from agent_server.services import (  # noqa: F401 - each defines its runtime
        claude_code, codex_runtime, gemini_runtime, opencode_runtime, runtime_adapter)

    def _under(cls):
        return {s for c in cls.__subclasses__() for s in {c} | _under(c)}

    assert {c.__name__ for c in _under(runtime_adapter.AgentRuntime)
            if c.__module__.startswith("agent_server.")} == {
        "ClaudeCodeRuntime", "GeminiRuntime", "CodexRuntime", "OpenCodeRuntime"}
