"""
trinity-enterprise#1681 — what the chat route answers a connector key, and what
it takes from one.

A connector key reaches one agent through `POST /api/agents/{name}/chat`
(`dependencies.py`, the connector fence). On that route a connector key:

  * is answered the reply and the run's identity, built from NAMED fields
    (`models.ConnectorChatAnswer`): on a fresh answer, on a replay, and on a
    replayed receipt;
  * is answered a failed turn with its code and one fixed sentence;
  * may send the message and the wait the connector tools send, nothing else.

Every other principal gets the answer the turn produced, unchanged.

Each behaviour is driven through the route handler (`routers.chat.chat_with_agent`)
with the three service calls it makes replaced, so the line that applies the
rule is the line under test.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[2]
_BACKEND = _REPO / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from fastapi import HTTPException  # noqa: E402

AGENT = "alpha"
RUN = "exec-1"

#: The whole answer of a connector key. A field joins it by being named here
#: and in `models.ConnectorChatAnswer`, never by appearing in a turn's answer.
NAMED = {"run_id", "agent", "status", "response", "started_at", "completed_at", "message"}

#: What a turn answers its caller: the reply, and the run's own records.
TURN_ANSWER = {
    "response": "the reply",
    "execution_log": [{"type": "system", "cwd": "/home/developer"},
                      {"type": "assistant", "tool": "Bash", "input": "ls"}],
    "execution_log_simplified": [{"tool": "Bash"}],
    "metadata": {"cost_usd": 0.07, "duration_ms": 1600, "input_tokens": 9,
                 "session_id": "s-1", "execution_id": "p-1"},
    "session": {"total_cost_usd": 1.5, "model": "sonnet", "context_tokens": 1000},
    "execution": {"id": RUN, "task_execution_id": RUN, "queue_status": "running",
                  "was_queued": False, "compaction": None},
    "timestamp": "2026-12-15T18:26:21",
    "chat_session_id": "cs-1",
}


def _principal(**over):
    base = dict(id=1, username="owner", email="o@example.com", role="admin",
                agent_name=None, connector_agent=None, mcp_scope=None,
                mcp_key_id=None, mcp_key_name=None)
    base.update(over)
    return SimpleNamespace(**base)


CONNECTOR = _principal(connector_agent=AGENT, mcp_scope="connector",
                       mcp_key_id="k-1", mcp_key_name=f"connector-{AGENT}-key")
SESSION = _principal()                                         # the Chat tab
PERSONAL_KEY = _principal(mcp_scope="user", mcp_key_id="k-2")
AGENT_KEY = _principal(agent_name="caller", mcp_scope="agent", mcp_key_id="k-3")


def _row(started="2026-12-15T18:26:17Z", completed="2026-12-15T18:26:21Z"):
    return SimpleNamespace(id=RUN, agent_name=AGENT, started_at=started, completed_at=completed)


@pytest.fixture
def world(monkeypatch):
    """The route with its three service calls replaced. `seen` records what the
    route handed on; `state` sets what the calls answer."""
    import routers.chat as chat_router
    from services import connector_service
    from services.chat_signals import ChatExecutionContext

    seen = {"admitted": 0, "ran": 0, "request": None}
    state = {"admission": None, "result": dict(TURN_ANSWER), "raises": None}

    monkeypatch.setattr(chat_router, "get_agent_container",
                        lambda name: SimpleNamespace(status="running"))
    monkeypatch.setattr(chat_router, "get_agent_runtime", lambda name: "claude-code")
    # ent#1597: the route validates through the model-source seam.
    monkeypatch.setattr(chat_router.model_source_provider, "validate_dispatch",
                        lambda name, model, runtime=None, **_: model)
    monkeypatch.setattr(chat_router, "check_requested_project", lambda *a, **k: None)
    monkeypatch.setattr(connector_service.db, "get_execution", lambda run_id: _row())

    async def _admit(*, request, **_):
        seen["admitted"] += 1
        seen["request"] = request
        if state["admission"] is not None:
            return state["admission"]
        return SimpleNamespace(idem=None, execution_id=RUN, capacity_result=None,
                               capacity=None, queue_result="admitted", chat_timeout=60,
                               chain_depth=None, gate=None)

    async def _prepare(**_):
        return ChatExecutionContext(
            execution=SimpleNamespace(id=RUN), task_execution_id=RUN, triggered_by="mcp",
            subscription_id=None, collaboration_activity_id=None, chat_activity_id=None,
            session=None, is_queued=False)

    async def _run(**_):
        seen["ran"] += 1
        if state["raises"] is not None:
            raise state["raises"]
        return state["result"]

    monkeypatch.setattr(chat_router.dispatch_admission_service, "admit_chat_request", _admit)
    monkeypatch.setattr(chat_router.chat_execution_service, "prepare_chat_execution", _prepare)
    monkeypatch.setattr(chat_router.chat_execution_service, "run_chat_turn", _run)
    return SimpleNamespace(router=chat_router, seen=seen, state=state)


def _chat(world, principal, *, source_agent=None, **fields):
    from models import ChatMessageRequest
    return asyncio.run(world.router.chat_with_agent(
        request=ChatMessageRequest(message="hi", **fields),
        name=AGENT, current_user=principal, x_source_agent=source_agent, x_via_mcp="true",
        idempotency_key="key-1", x_trinity_execution_id=None))


def _body(response):
    """A replay is a JSONResponse; a fresh answer is the dict itself."""
    import json
    return json.loads(response.body) if hasattr(response, "body") else response


# ---------------------------------------------------------------------------
# The answer
# ---------------------------------------------------------------------------

def test_a_connector_key_is_answered_the_named_fields(world):
    out = _chat(world, CONNECTOR)
    assert set(out) == NAMED
    assert out == {
        "run_id": RUN, "agent": AGENT, "status": "finished", "response": "the reply",
        "started_at": "2026-12-15T18:26:17Z", "completed_at": "2026-12-15T18:26:21Z",
        "message": "Finished.",
    }


def test_the_real_principal_of_a_connector_key_is_answered_the_named_fields(world):
    from models import User
    key = User(id=1, username="owner", role="admin", connector_agent=AGENT,
               mcp_scope="connector", mcp_key_id="k-1")
    assert set(_chat(world, key)) == NAMED


@pytest.mark.parametrize("bound,expected", [
    (AGENT, True), (None, False), ("", False), (object(), False),
])
def test_a_connector_principal_is_one_whose_bound_agent_is_a_name(bound, expected):
    from services import connector_service
    principal = _principal(connector_agent=bound)
    assert connector_service.is_connector_principal(principal) is expected


def test_a_principal_without_the_field_is_not_a_connector_key():
    from services import connector_service
    assert connector_service.is_connector_principal(SimpleNamespace(id=1)) is False


def test_a_replayed_answer_to_a_connector_key_has_the_same_fields(world):
    from services.chat_signals import ChatAdmissionReplay
    world.state["admission"] = ChatAdmissionReplay(
        execution_id=RUN, in_flight=False, snapshot=dict(TURN_ANSWER))
    response = _chat(world, CONNECTOR)
    assert response.headers["x-idempotent-replay"] == "true"
    out = _body(response)
    assert set(out) == NAMED
    assert (out["run_id"], out["response"], out["status"]) == (RUN, "the reply", "finished")
    assert world.seen["ran"] == 0


@pytest.mark.parametrize("snapshot", [
    # A turn that outlasted its caller's wait stores a receipt in place of an answer.
    {"status": "queued_timeout", "execution_id": RUN, "task_execution_id": RUN,
     "agent_name": AGENT, "message": "list_recent_executions(...)", "async_mode": True,
     "wake_on_ending": {"effective": False, "source": "call"}},
    # A claim that names its run and stored nothing else.
    None,
])
def test_a_replayed_receipt_names_the_run_and_nothing_else(world, snapshot):
    from services.chat_signals import ChatAdmissionReplay
    world.state["admission"] = ChatAdmissionReplay(
        execution_id=RUN, in_flight=False, snapshot=snapshot)
    out = _body(_chat(world, CONNECTOR))
    assert set(out) == {"status", "run_id", "execution_id", "agent", "message"}
    assert (out["status"], out["run_id"], out["execution_id"], out["agent"]) == (
        "queued_timeout", RUN, RUN, AGENT)
    assert "list_recent_executions" not in out["message"]


def test_a_field_added_to_a_turns_answer_does_not_reach_a_connector_key(world):
    world.state["result"] = {**TURN_ANSWER, "added_tomorrow": {"anything": 1}}
    assert set(_chat(world, CONNECTOR)) == NAMED


def test_the_answer_model_and_the_named_set_agree():
    from models import ConnectorChatAnswer
    assert set(ConnectorChatAnswer.model_fields) == NAMED


def test_the_runs_times_are_left_out_when_its_row_cannot_be_read(world, monkeypatch):
    from services import connector_service

    def _boom(run_id):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(connector_service.db, "get_execution", _boom)
    out = _chat(world, CONNECTOR)
    assert set(out) == NAMED
    assert (out["response"], out["started_at"], out["completed_at"]) == ("the reply", None, None)


# ---------------------------------------------------------------------------
# A failed turn
# ---------------------------------------------------------------------------

_AGENT_TEXT = "{'metadata': {'cost_usd': 0.07, 'input_tokens': 9}, 'cwd': '/home/developer'}"


@pytest.mark.parametrize("detail", [
    {"error": _AGENT_TEXT, "auto_switch": {"new_subscription": "team-b"},
     "message": "Rate limit hit. Subscription auto-switched to 'team-b'. Please retry.",
     "retry_after": 15},
    f"Failed to communicate with agent: {_AGENT_TEXT}",
])
def test_a_failed_turn_answers_a_connector_key_a_code_and_one_sentence(world, detail):
    from services.chat_signals import ChatDispatchError
    world.state["raises"] = ChatDispatchError(
        429, detail, headers={world.router.ERROR_CODE_HEADER: "billing"})
    with pytest.raises(HTTPException) as e:
        _chat(world, CONNECTOR)
    assert e.value.status_code == 429
    assert e.value.headers[world.router.ERROR_CODE_HEADER] == "billing"
    expected = {"error": "billing", "message": "The run failed or did not finish in this call."}
    if isinstance(detail, dict):
        expected["retry_after"] = 15
    assert e.value.detail == expected


def test_a_replayed_failure_answers_a_connector_key_the_same_way(world):
    from services import chat_execution_service
    from services.chat_signals import ChatAdmissionReplay
    snapshot = {chat_execution_service._STORED_ERROR_KEY: {
        "status_code": 422, "detail": {"error": _AGENT_TEXT, "message": "turn limit"},
        "error_code": "max_turns"}}
    world.state["admission"] = ChatAdmissionReplay(
        execution_id=RUN, in_flight=False, snapshot=snapshot)
    with pytest.raises(HTTPException) as e:
        _chat(world, CONNECTOR)
    assert e.value.status_code == 422
    assert e.value.detail == {"error": "max_turns",
                              "message": "The run failed or did not finish in this call."}


#: An OpenCode agent refuses every conversation that comes through a connector
#: key (a key's turn is a visitor's, and OpenCode refuses every visitor whatever
#: the visitor switch says, trinity-enterprise#1382). "Contact its owner" is no
#: use to the owner holding their own key, so the refusal says what is true and
#: what to do instead.
KEY_NOT_TAKEN = ("This agent doesn't take conversations through a connector key. "
                 "If it is yours, or you are an admin, connect with your own account instead "
                 "of the key: sign in from this app, or use your own MCP API key.")
NOT_TAKING = ("This agent isn't taking conversations from connected apps right now. "
              "Please contact its owner.")


def _signed_in():
    """A person signed in from an app, as `mcp_sign_in_gate.resolve_principal` makes one."""
    from utils.sign_in_token import grant_ref
    return _principal(mcp_scope="oauth", mcp_key_id=grant_ref("1382" * 8), mcp_key_name="claude.ai")


def _refuse(world, monkeypatch, runtime):
    from services.chat_signals import ChatDispatchError
    monkeypatch.setattr(world.router, "get_agent_runtime", lambda name: runtime)
    world.state["raises"] = ChatDispatchError(
        403, "the agent's own words", headers={world.router.ERROR_CODE_HEADER: "turn_refused"})


def _replay_refusal(world, monkeypatch, runtime):
    from services import chat_execution_service
    from services.chat_signals import ChatAdmissionReplay
    monkeypatch.setattr(world.router, "get_agent_runtime", lambda name: runtime)
    world.state["admission"] = ChatAdmissionReplay(execution_id=RUN, in_flight=False, snapshot={
        chat_execution_service._STORED_ERROR_KEY: {
            "status_code": 403, "detail": "the agent's own words", "error_code": "turn_refused"}})


@pytest.mark.parametrize("arrange", [_refuse, _replay_refusal], ids=["fresh", "replay"])
def test_a_connector_key_refused_on_opencode_is_told_to_connect_as_itself(world, monkeypatch, arrange):
    arrange(world, monkeypatch, "opencode")
    with pytest.raises(HTTPException) as e:
        _chat(world, CONNECTOR)
    assert e.value.status_code == 403
    assert e.value.detail == {"error": "turn_refused", "message": KEY_NOT_TAKEN}


@pytest.mark.parametrize("arrange", [_refuse, _replay_refusal], ids=["fresh", "replay"])
@pytest.mark.parametrize("runtime", ["claude-code", "gemini-cli", "codex"])
def test_a_connector_key_refused_elsewhere_keeps_its_sentence(world, monkeypatch, arrange, runtime):
    """On those runtimes the owner's visitor switch decides, so "contact its owner" holds."""
    arrange(world, monkeypatch, runtime)
    with pytest.raises(HTTPException) as e:
        _chat(world, CONNECTOR)
    assert e.value.detail == {"error": "turn_refused", "message": NOT_TAKING}


def test_a_person_signed_in_from_an_app_is_not_told_about_keys(world, monkeypatch):
    """A signed-in person refused on OpenCode is a share, not a key: the key
    sentence would send them to the way in they are already using."""
    _refuse(world, monkeypatch, "opencode")
    with pytest.raises(HTTPException) as e:
        _chat(world, _signed_in())
    assert e.value.detail == {"error": "turn_refused", "message": NOT_TAKING}


def test_another_failure_of_a_key_on_opencode_keeps_the_failure_sentence(world, monkeypatch):
    from services.chat_signals import ChatDispatchError
    monkeypatch.setattr(world.router, "get_agent_runtime", lambda name: "opencode")
    world.state["raises"] = ChatDispatchError(
        504, {"error": "timeout"}, headers={world.router.ERROR_CODE_HEADER: "timeout"})
    with pytest.raises(HTTPException) as e:
        _chat(world, CONNECTOR)
    assert e.value.detail == {"error": "timeout",
                              "message": "The run failed or did not finish in this call."}


# ---------------------------------------------------------------------------
# The request
# ---------------------------------------------------------------------------

#: Every field of the chat request, classified. A field added to the request
#: model fails `test_every_request_field_is_classified` until it is put in one.
KEPT = {"message", "caller_wait_ms"}
REFUSED = {"model", "project_id", "wake"}


def test_every_request_field_is_classified():
    from models import ChatMessageRequest
    from services import connector_service
    assert set(ChatMessageRequest.model_fields) == KEPT | REFUSED
    assert connector_service.CHAT_REQUEST_FIELDS == KEPT
    # What the connector tools send is refused nothing.
    assert connector_service.refused_chat_fields(
        ChatMessageRequest(message="hi", caller_wait_ms=25000)) == []


@pytest.mark.parametrize("field,value", [
    ("model", "opus"), ("project_id", "p1"), ("wake", True), ("wake", False),
])
def test_a_connector_key_is_refused_a_field_the_tools_do_not_send(world, monkeypatch, field, value):
    def _tripwire(*a, **k):
        raise AssertionError("reached past the refusal")

    monkeypatch.setattr(world.router, "check_requested_project", _tripwire)
    monkeypatch.setattr(world.router, "get_agent_container", _tripwire)
    with pytest.raises(HTTPException) as e:
        _chat(world, CONNECTOR, **{field: value})
    assert e.value.status_code == 422
    assert e.value.detail["error"] == "connector_field_not_allowed"
    assert e.value.detail["fields"] == [field]
    assert field in e.value.detail["message"]
    assert world.seen["admitted"] == 0 and world.seen["ran"] == 0


def test_a_connector_key_sends_the_message_and_its_wait(world):
    out = _chat(world, CONNECTOR, caller_wait_ms=25000)
    assert set(out) == NAMED
    assert world.seen["request"].message == "hi"
    assert world.seen["request"].caller_wait_ms == 25000


def test_a_connector_key_cannot_name_a_source_agent(world):
    """The header is refused for every principal that is not that agent
    (`dependencies.resolve_source_agent`); a connector key is one of them."""
    with pytest.raises(HTTPException) as e:
        _chat(world, CONNECTOR, source_agent="some-agent")
    assert e.value.status_code == 403
    assert world.seen["admitted"] == 0


def test_a_connector_keys_calling_turn_header_is_not_kept():
    from services import skill_gate_service
    requester = skill_gate_service.requester_from_principal(
        CONNECTOR, source_agent=None, execution_id="someone-elses-turn")
    assert requester.kind == skill_gate_service.KIND_CONNECTOR
    assert getattr(requester, "execution_id", None) is None


# ---------------------------------------------------------------------------
# Everyone else, unchanged
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("principal,source", [
    pytest.param(SESSION, None, id="a signed-in session (the Chat tab)"),
    pytest.param(PERSONAL_KEY, None, id="a personal key"),
    pytest.param(AGENT_KEY, "caller", id="an agent calling an agent"),
])
def test_other_principals_get_the_turns_own_answer(world, principal, source):
    out = _chat(world, principal, source_agent=source)
    assert out is world.state["result"]
    assert out["execution_log"] == TURN_ANSWER["execution_log"]
    assert out["metadata"] == TURN_ANSWER["metadata"]


@pytest.mark.parametrize("principal", [SESSION, PERSONAL_KEY, AGENT_KEY],
                         ids=["session", "personal key", "agent key"])
def test_other_principals_keep_every_request_field(world, principal):
    source = "caller" if principal is AGENT_KEY else None
    out = _chat(world, principal, source_agent=source, model="opus", wake=False)
    assert out is world.state["result"]
    assert (world.seen["request"].model, world.seen["request"].wake) == ("opus", False)


_OTHERS = [
    pytest.param(SESSION, None, id="a signed-in session (the Chat tab)"),
    pytest.param(PERSONAL_KEY, None, id="a personal key"),
    pytest.param(AGENT_KEY, "caller", id="an agent calling an agent"),
]


@pytest.mark.parametrize("principal,source", _OTHERS)
def test_other_principals_get_a_replay_as_stored(world, principal, source):
    from services.chat_signals import ChatAdmissionReplay
    world.state["admission"] = ChatAdmissionReplay(
        execution_id=RUN, in_flight=False, snapshot=dict(TURN_ANSWER))
    response = _chat(world, principal, source_agent=source)
    assert response.headers["x-idempotent-replay"] == "true"
    assert _body(response) == TURN_ANSWER


@pytest.mark.parametrize("principal,source", _OTHERS)
def test_other_principals_get_a_failure_as_the_turn_raised_it(world, principal, source):
    from services.chat_signals import ChatDispatchError
    detail = {"error": "raw", "auto_switch": {"new_subscription": "team-b"}, "retry_after": 15}
    world.state["raises"] = ChatDispatchError(429, detail)
    with pytest.raises(HTTPException) as e:
        _chat(world, principal, source_agent=source)
    assert (e.value.status_code, e.value.detail) == (429, detail)
    assert e.value.detail is detail


@pytest.mark.parametrize("principal,source", _OTHERS)
def test_other_principals_get_a_replayed_failure_as_stored(world, principal, source):
    from services import chat_execution_service
    from services.chat_signals import ChatAdmissionReplay
    detail = {"error": "raw", "message": "turn limit"}
    world.state["admission"] = ChatAdmissionReplay(
        execution_id=RUN, in_flight=False,
        snapshot={chat_execution_service._STORED_ERROR_KEY: {
            "status_code": 422, "detail": detail, "error_code": "max_turns"}})
    with pytest.raises(HTTPException) as e:
        _chat(world, principal, source_agent=source)
    assert (e.value.status_code, e.value.detail) == (422, detail)


# ---------------------------------------------------------------------------
# The keyless door already answers a named model
# ---------------------------------------------------------------------------

def test_the_keyless_chat_answers_its_own_named_model():
    import routers.mcp_auth as mcp_auth
    from models import McpInlineChatResponse
    assert set(McpInlineChatResponse.model_fields) == {"agent", "response", "execution_id"}
    route = next(r for r in mcp_auth.router.routes
                 if r.path.endswith("/chat") and "POST" in r.methods)
    assert route.response_model is McpInlineChatResponse
