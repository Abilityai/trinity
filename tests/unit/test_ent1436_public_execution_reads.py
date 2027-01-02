"""
abilityai/trinity-enterprise#1436 — what a public link's execution routes require.

`GET /api/public/executions/{token}/{execution_id}/status`, `.../stream` and
`POST .../terminate` answer for a turn the public link itself started
(`triggered_by == "public"` and no `source_channel`), and for nothing else on
the agent. On a link whose agent requires an email they also take the
visitor's session (the `session_token` query parameter) and answer only for
that visitor's own turn. One function, `_visitor_execution`, decides for all
three.

Every refusal that depends on the execution id is the one
`404 Execution not found`. The `401` for a missing or invalid session is
decided before the execution is read, so it is the same for every id.

Also here: `GET /api/public/sessions/{token}/{session_id}` answers one
`404 Session not found` for a session that does not exist, a session on
another agent and a session that belongs to another person.

Driven over HTTP: the real `routers.public` router mounted on a bare app, so
the query parameter is bound by FastAPI as in production. Stubbed: the rate
limit, the link lookup, the row read, the session lookup, the container lookup
and the agent client. No Docker, no agent.
"""
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

pytestmark = pytest.mark.unit

AGENT = "fin"
LINK = {"id": "link-1", "agent_name": AGENT}
VISITOR = "visitor@example.com"
OTHER_VISITOR = "second-visitor@example.com"
# session token -> the email that session was verified for, on LINK. The third
# is stored the way a verification row may hold it: mixed case, stray space.
SESSIONS = {"S-visitor": VISITOR, "S-other": OTHER_VISITOR, "S-mixed": "  Mixed.Case@Example.com "}

NOT_FOUND = {"detail": "Execution not found"}
SESSION_REQUIRED = {"detail": "Session token required for this link"}
SESSION_INVALID = {"detail": "Invalid or expired session. Please verify your email again."}

READS = ["status", "stream"]
ROUTES = READS + ["terminate"]


def _row(**over):
    row = dict(id="e1", agent_name=AGENT, triggered_by="public", source_channel=None,
               status="running", response=None, error=None, source_user_email=VISITOR)
    row.update(over)
    return SimpleNamespace(**row)


class _AgentResponse:
    status_code = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_text(self):
        yield 'data: {"type": "assistant"}\n\n'
        yield 'data: {"type": "stream_end"}\n\n'


class _AgentClient:
    """Stands in for `agent_httpx_client`; counts every time it is opened."""

    def __init__(self):
        self.opened = 0

    def __call__(self, *a, **k):
        self.opened += 1
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def stream(self, method, url):
        return _AgentResponse()


@pytest.fixture
def link(monkeypatch):
    """The router over HTTP, with one link on agent `fin`.

    `state.rows` is what `db.get_execution` finds; `state.requires_email`
    is the agent's email requirement.
    """
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import routers.public as pub

    state = SimpleNamespace(
        rows={}, requires_email=False, row_reads=[], session_checks=[],
        container_reads=0, agent=_AgentClient(), terminated=[], pub=pub,
    )

    async def _terminate(**kwargs):
        state.terminated.append(kwargs["execution_id"])
        return {"status": "terminated", "execution_id": kwargs["execution_id"]}

    def _get_execution(execution_id):
        state.row_reads.append(execution_id)
        return state.rows.get(execution_id)

    def _validate_session(link_id, token):
        state.session_checks.append(token)
        email = SESSIONS.get(token) if link_id == LINK["id"] else None
        return (email is not None, email)

    def _container(name):
        state.container_reads += 1
        return SimpleNamespace(status="running")

    monkeypatch.setattr(pub, "_get_client_ip", lambda request: "1.2.3.4")
    monkeypatch.setattr(pub, "check_public_link_rate_limit", lambda ip: None)
    monkeypatch.setattr(pub, "_validate_public_link", lambda token: LINK)
    # #1028: the router reaches the service through the module object.
    monkeypatch.setattr(pub.public_chat_service, "agent_requires_email",
                        lambda name: state.requires_email)
    monkeypatch.setattr(pub.db, "get_execution", _get_execution)
    monkeypatch.setattr(pub.db, "validate_session", _validate_session)
    monkeypatch.setattr(pub.db, "get_gate_requests_by_origin_executions", lambda ids: {})
    monkeypatch.setattr(pub, "get_agent_container", _container)
    monkeypatch.setattr(pub, "agent_httpx_client", state.agent)
    monkeypatch.setattr(pub, "pull_queue_allowance", lambda name: 0)
    monkeypatch.setattr(pub, "_terminate_execution", _terminate)

    app = FastAPI()
    app.include_router(pub.router)
    state.app = app
    state.http = TestClient(app)
    return state


def _read(link, route, execution_id="e1", session_token=None):
    """One of the three routes over HTTP (`terminate` is the POST)."""
    params = {"session_token": session_token} if session_token is not None else None
    send = link.http.post if route == "terminate" else link.http.get
    return send(f"/api/public/executions/tok/{execution_id}/{route}", params=params)


# ---------------------------------------------------------------------------
# Origin: only a turn the public link started
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("triggered_by", ["manual", "schedule", "loop", "agent", "session", "mcp", None])
def test_an_execution_the_link_did_not_start_is_not_found(link, route, triggered_by):
    link.rows["e1"] = _row(triggered_by=triggered_by, source_user_email=None, status="success",
                           response="a finished run's reply")

    answer = _read(link, route)

    assert answer.status_code == 404
    assert answer.json() == NOT_FOUND
    assert link.terminated == []


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("source_channel", ["portal", "room", "telegram"])
def test_a_turn_recorded_for_another_surface_is_not_found(link, route, source_channel):
    """The Workspace records its turns with the same origin and stamps its
    channel; a public link's own turns carry none."""
    link.rows["e1"] = _row(source_channel=source_channel, status="success", response="a reply")

    answer = _read(link, route)

    assert (answer.status_code, answer.json()) == (404, NOT_FOUND)
    assert link.agent.opened == 0
    assert link.terminated == []


@pytest.mark.parametrize("route", ROUTES)
def test_a_row_that_cannot_say_which_surface_it_is_for_is_never_served(link, route):
    """The channel is read directly: a missing field is an error, not "none"."""
    row = _row(source_user_email="anonymous (1.2.3.4)")
    del row.source_channel
    link.rows["e1"] = row

    with pytest.raises(AttributeError):
        _read(link, route)
    assert link.agent.opened == 0
    assert link.terminated == []


@pytest.mark.parametrize("route", ROUTES)
def test_the_refusal_is_the_same_as_for_an_unknown_id_and_for_another_agents_turn(link, route):
    link.rows["other-origin"] = _row(id="other-origin", triggered_by="schedule")
    link.rows["other-agent"] = _row(id="other-agent", agent_name="someone-elses-agent")

    answers = [_read(link, route, execution_id=i) for i in ("other-origin", "other-agent", "no-such-id")]

    assert [(a.status_code, a.json()) for a in answers] == [(404, NOT_FOUND)] * 3


def test_a_refused_stream_reads_no_container_and_opens_no_agent_connection(link):
    link.rows["e1"] = _row(triggered_by="schedule")

    answer = _read(link, "stream")

    assert answer.status_code == 404
    assert link.container_reads == 0
    assert link.agent.opened == 0


# ---------------------------------------------------------------------------
# Visitor: on a link whose agent requires an email
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("route", ROUTES)
def test_an_email_link_requires_the_session(link, route):
    link.requires_email = True
    link.rows["e1"] = _row()

    answer = _read(link, route)

    assert answer.status_code == 401
    assert answer.json() == SESSION_REQUIRED
    # #3406: the link's own 401 never carries the platform's Bearer challenge.
    assert "www-authenticate" not in answer.headers


@pytest.mark.parametrize("route", ROUTES)
def test_an_email_link_refuses_a_session_that_is_not_valid(link, route):
    link.requires_email = True
    link.rows["e1"] = _row()

    answer = _read(link, route, session_token="expired-or-made-up")

    assert answer.status_code == 401
    assert answer.json() == SESSION_INVALID
    assert "www-authenticate" not in answer.headers


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("session_token, expected", [
    (None, SESSION_REQUIRED),
    ("expired-or-made-up", SESSION_INVALID),
])
def test_the_session_answer_is_the_same_for_every_execution_id(link, route, session_token, expected):
    """The 401 is decided before the execution is read."""
    link.requires_email = True
    link.rows["e1"] = _row()
    link.rows["other-origin"] = _row(id="other-origin", triggered_by="schedule")

    answers = [_read(link, route, execution_id=i, session_token=session_token)
               for i in ("e1", "other-origin", "no-such-id")]

    assert [(a.status_code, a.json()) for a in answers] == [(401, expected)] * 3
    assert link.row_reads == []
    assert link.terminated == []


@pytest.mark.parametrize("route", ROUTES)
def test_another_visitors_turn_is_not_found(link, route):
    link.requires_email = True
    link.rows["e1"] = _row(source_user_email=VISITOR)

    theirs = _read(link, route, session_token="S-other")
    unknown = _read(link, route, execution_id="no-such-id", session_token="S-other")

    assert (theirs.status_code, theirs.json()) == (404, NOT_FOUND)
    assert (unknown.status_code, unknown.json()) == (404, NOT_FOUND)
    assert link.agent.opened == 0
    assert link.terminated == []


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("recorded", [None, "", "anonymous (1.2.3.4)"])
def test_a_turn_with_no_verified_visitor_is_not_found_on_an_email_link(link, route, recorded):
    link.requires_email = True
    link.rows["e1"] = _row(source_user_email=recorded)

    answer = _read(link, route, session_token="S-visitor")

    assert (answer.status_code, answer.json()) == (404, NOT_FOUND)


# ---------------------------------------------------------------------------
# The visitor's own turn still polls and streams
# ---------------------------------------------------------------------------

def test_the_visitors_own_turn_polls_on_an_email_link(link):
    link.requires_email = True
    link.rows["e1"] = _row(status="success", response="the reply")

    answer = _read(link, "status", session_token="S-visitor")

    assert answer.status_code == 200
    assert answer.json() == {"execution_id": "e1", "status": "success", "response": "the reply",
                             "error": None, "gate": None}
    assert link.session_checks == ["S-visitor"]


def test_the_visitors_own_turn_streams_on_an_email_link(link):
    link.requires_email = True
    link.rows["e1"] = _row()

    answer = _read(link, "stream", session_token="S-visitor")

    assert answer.status_code == 200
    assert answer.headers["content-type"].startswith("text/event-stream")
    assert '"type": "assistant"' in answer.text
    assert link.agent.opened == 1


@pytest.mark.parametrize("route", READS)
@pytest.mark.parametrize("recorded", ["Visitor@Example.com", "  visitor@example.com "])
def test_the_email_match_ignores_case_and_surrounding_space(link, route, recorded):
    link.requires_email = True
    link.rows["e1"] = _row(source_user_email=recorded)

    assert _read(link, route, session_token="S-visitor").status_code == 200


def test_an_open_links_own_turn_polls_with_no_session(link):
    link.rows["e1"] = _row(status="success", response="the reply",
                           source_user_email="anonymous (1.2.3.4)")

    answer = _read(link, "status")

    assert answer.status_code == 200
    assert answer.json()["response"] == "the reply"


def test_an_open_links_own_turn_streams_with_no_session(link):
    link.rows["e1"] = _row(source_user_email="anonymous (1.2.3.4)")

    answer = _read(link, "stream")

    assert answer.status_code == 200
    assert '"type": "assistant"' in answer.text
    assert link.agent.opened == 1


@pytest.mark.parametrize("route", READS)
def test_an_open_link_checks_no_session_even_when_one_is_sent(link, route):
    link.rows["e1"] = _row(source_user_email="anonymous (1.2.3.4)")

    assert _read(link, route, session_token="anything").status_code == 200
    assert link.session_checks == []


# ---------------------------------------------------------------------------
# The turn the page starts is a turn the page can read
# ---------------------------------------------------------------------------

def _start_turn(link, monkeypatch, *, session_token=None):
    """Run the real `run_public_chat` in async mode; return the row it records.

    The writer (`services/public_chat_service.py`) and the reads' requirements
    (`routers/public.py`) live in two modules. This drives the writer, so a
    change to what it records fails here instead of on the page.
    """
    import asyncio

    from db_models import PublicChatRequest
    from services import public_chat_service as pcs
    from services import skill_gate_service

    recorded = {}

    def _create_task_execution(agent_name, message, triggered_by, fields):
        recorded.update(agent_name=agent_name, triggered_by=triggered_by,
                        source_user_email=fields.source_user_email,
                        source_channel=fields.source_channel)
        return SimpleNamespace(id="started-1")

    async def _recall(*a, **k):
        return []

    with monkeypatch.context() as m:
        m.setattr(pcs.db, "email_has_agent_access", lambda agent, email: True)
        m.setattr(pcs.db, "count_recent_messages_by_ip", lambda ip, minutes: 0)
        m.setattr(pcs.db, "count_recent_messages_by_token", lambda link_id, minutes: 0)
        m.setattr(pcs.db, "get_or_create_public_chat_session",
                  lambda **k: SimpleNamespace(id="chat-1"))
        m.setattr(pcs.db, "build_public_chat_context", lambda **k: "context")
        m.setattr(pcs.db, "add_public_chat_message", lambda **k: SimpleNamespace(id="m1"))
        m.setattr(pcs.db, "record_public_link_usage", lambda **k: None)
        m.setattr(pcs.db, "get_or_create_public_user_memory", lambda agent, email: {})
        m.setattr(pcs.db, "create_task_execution", _create_task_execution)
        m.setattr(pcs, "get_agent_container", lambda name: SimpleNamespace(status="running"))
        m.setattr(pcs.memory_service, "recall_for_turn", _recall)
        m.setattr(pcs, "format_user_memory_block", lambda memory, retrieved=None: None)
        m.setattr(skill_gate_service, "gate_hold_on_write", lambda agent, message: {})
        # The background run is not part of this: only the row it would adopt.
        m.setattr(pcs, "_execute_public_chat_background", lambda **k: None)
        m.setattr(pcs.asyncio, "create_task", lambda work: None)
        accepted = asyncio.run(pcs.run_public_chat(
            LINK, PublicChatRequest(message="hello", async_mode=True, session_token=session_token),
            "1.2.3.4",
        ))

    assert accepted["execution_id"] == "started-1"
    return _row(id="started-1", **{k: v for k, v in recorded.items() if k != "agent_name"},
                agent_name=recorded["agent_name"])


@pytest.mark.parametrize("route", READS)
@pytest.mark.parametrize("session_token", ["S-visitor", "S-mixed"])
def test_a_turn_started_on_an_email_link_reads_for_the_session_that_started_it(
        link, monkeypatch, route, session_token):
    link.requires_email = True
    link.rows["started-1"] = _start_turn(link, monkeypatch, session_token=session_token)

    own = _read(link, route, execution_id="started-1", session_token=session_token)
    other = _read(link, route, execution_id="started-1", session_token="S-other")

    assert own.status_code == 200
    assert (other.status_code, other.json()) == (404, NOT_FOUND)


@pytest.mark.parametrize("route", READS)
def test_a_turn_started_on_an_open_link_reads_with_no_session(link, monkeypatch, route):
    link.rows["started-1"] = _start_turn(link, monkeypatch)

    assert _read(link, route, execution_id="started-1").status_code == 200


# ---------------------------------------------------------------------------
# Stop: the same turns, and only those, reach the terminator
# ---------------------------------------------------------------------------

def test_the_visitors_own_turn_stops_on_an_email_link(link):
    link.requires_email = True
    link.rows["e1"] = _row()

    answer = _read(link, "terminate", session_token="S-visitor")

    assert (answer.status_code, answer.json()["status"]) == (200, "terminated")
    assert link.terminated == ["e1"]


def test_an_open_links_own_turn_stops_with_no_session(link):
    link.rows["e1"] = _row(source_user_email="anonymous (1.2.3.4)")

    answer = _read(link, "terminate")

    assert (answer.status_code, answer.json()["status"]) == (200, "terminated")
    assert link.terminated == ["e1"]


def test_a_finished_turn_of_the_visitors_own_is_a_no_op(link):
    link.rows["e1"] = _row(status="success", source_user_email="anonymous (1.2.3.4)")

    answer = _read(link, "terminate")

    assert (answer.status_code, answer.json()["status"]) == (200, "already_terminal")
    assert link.terminated == []


def test_every_execution_route_of_the_link_goes_through_the_one_function():
    """Structural: a route under `/executions/{token}/{execution_id}/` that
    read the execution itself would have its own, separate requirements."""
    import ast

    source = (_BACKEND / "routers" / "public.py").read_text()
    tree = ast.parse(source)

    def _calls(fn, name):
        return [n for n in ast.walk(fn) if isinstance(n, ast.Call)
                and ((isinstance(n.func, ast.Name) and n.func.id == name)
                     or (isinstance(n.func, ast.Attribute) and n.func.attr == name))]

    def _is_execution_route(fn):
        for dec in fn.decorator_list:
            if (isinstance(dec, ast.Call) and dec.args and isinstance(dec.args[0], ast.Constant)
                    and "{execution_id}" in str(dec.args[0].value)):
                return True
        return False

    functions = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    routes = [fn for fn in functions if _is_execution_route(fn)]

    assert sorted(fn.name for fn in routes) == [
        "public_execution_status", "public_stream_execution", "public_terminate_execution"]
    for fn in routes:
        assert _calls(fn, "_visitor_execution"), f"{fn.name} does not call _visitor_execution"
    readers = sorted(fn.name for fn in functions if _calls(fn, "get_execution"))
    assert readers == ["_visitor_execution"]


# ---------------------------------------------------------------------------
# A stopped agent: only a readable turn learns it
# ---------------------------------------------------------------------------

def test_a_stopped_agent_answers_503_for_the_visitors_own_turn_and_404_otherwise(link, monkeypatch):
    monkeypatch.setattr(link.pub, "get_agent_container", lambda name: SimpleNamespace(status="exited"))
    link.rows["e1"] = _row(source_user_email="anonymous (1.2.3.4)")
    link.rows["other-origin"] = _row(id="other-origin", triggered_by="schedule")

    own = _read(link, "stream")
    refused = _read(link, "stream", execution_id="other-origin")

    assert (own.status_code, own.json()) == (503, {"detail": "Agent is not running"})
    assert (refused.status_code, refused.json()) == (404, NOT_FOUND)


# ---------------------------------------------------------------------------
# GET /api/public/sessions/{token}/{session_id}: one answer for every refusal
# ---------------------------------------------------------------------------

SESSION_NOT_FOUND = {"detail": "Session not found"}
OWNER_ID = 7


def _chat_session(agent_name=AGENT, user_id=OWNER_ID):
    return SimpleNamespace(id="c1", agent_name=agent_name, user_id=user_id,
                           model_dump=lambda: {"id": "c1", "agent_name": agent_name})


@pytest.fixture
def signed_in(link, monkeypatch):
    """The same app, with a signed-in person and a table of chat sessions."""
    link.chat_sessions = {}
    link.user = SimpleNamespace(id=OWNER_ID, username="owner", role="user")
    # Keyed on the object the router itself imported: another test may have
    # re-imported `dependencies`, and an override under that copy binds nothing.
    link.app.dependency_overrides[link.pub.get_current_user] = lambda: link.user
    monkeypatch.setattr(link.pub.db, "get_chat_session", lambda sid: link.chat_sessions.get(sid))
    monkeypatch.setattr(link.pub.db, "get_chat_messages", lambda sid, limit=100: [])
    return link


def _session_detail(signed_in, session_id="c1"):
    return signed_in.http.get(f"/api/public/sessions/tok/{session_id}")


def test_a_session_on_another_agent_and_another_persons_session_read_as_not_found(signed_in):
    signed_in.chat_sessions["on-another-agent"] = _chat_session(agent_name="someone-elses-agent")
    signed_in.chat_sessions["another-persons"] = _chat_session(user_id=OWNER_ID + 1)

    answers = [_session_detail(signed_in, i)
               for i in ("on-another-agent", "another-persons", "no-such-id")]

    assert [(a.status_code, a.json()) for a in answers] == [(404, SESSION_NOT_FOUND)] * 3


def test_an_admin_reads_another_persons_session_as_not_found_too(signed_in):
    """Strict-self, as before: the admin role opens nobody else's session."""
    signed_in.chat_sessions["c1"] = _chat_session(user_id=OWNER_ID)
    signed_in.user = SimpleNamespace(id=OWNER_ID + 1, username="admin", role="admin")

    answer = _session_detail(signed_in)

    assert (answer.status_code, answer.json()) == (404, SESSION_NOT_FOUND)


def test_a_persons_own_session_on_this_links_agent_still_opens(signed_in):
    signed_in.chat_sessions["c1"] = _chat_session()

    answer = _session_detail(signed_in)

    assert answer.status_code == 200
    assert answer.json()["session"]["id"] == "c1"
    assert answer.json()["messages"] == []
