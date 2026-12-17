"""trinity-enterprise#1066 — the `credential` ask kind.

An agent that needs a secret asks for it BY NAME: one ask of kind `credential`
whose `context.credential_name` says which environment variable the person is
filling. The value never travels through an ask: the only thing that may end a
credential ask is the Workspace secret field's sink (`via_credential_sink`), and
every other door — the operator's respond box, the Workspace answer route, a
direct `ask_service.answer` — is refused by name. The agent is woken with the
NAME only.

What is pinned here, driven through the real sink over the real SQLite:

* the kind is raised with a valid name, no options, addressed to primary on
  every door (`invalid_to` for any other role; on the file channel the
  platform picks the reader and the address the agent wrote is ignored), and
  exactly one resolved person
  (`no_person` otherwise — a secret field has one reader);
* the name is a variable name the agent's own `.env` reader would set, at most
  64 characters, and never one the platform or the agent runtime reserves
  (`credential_ask_policy`, held in parity with the agent image's
  `execution_env` protected and routing sets);
* the answer sink refuses a credential row answered any way but the field, on
  both doors, and a dismiss still ends it;
* the Workspace projection carries `credential_name` and nothing else of the
  context; the wake prompt names the variable and never a value.
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

pytest.importorskip("sqlalchemy")

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_REPO = Path(__file__).resolve().parents[2]
_BACKEND = str(_REPO / "src" / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

pytestmark = pytest.mark.unit

OWNER = "owner-1066@example.com"
NAME = "VAULT_SERVICE_TOKEN"


@pytest.fixture
def real_db():
    from database import db as real
    return real


@pytest.fixture
def ask(real_db, monkeypatch):
    """The real sink over the real SQLite; the world around it stubbed the way
    the ent#611 suite stubs it: audit + broadcast recorded, the owner lookup,
    the workspace thread, the wake opt-in and the rate limiter."""
    import json as _json
    from types import SimpleNamespace
    import services.ask_service as svc
    import services.operator_queue_service as oqs
    from services import assignment_provider
    from services.rate_limiter import RateLimitResult

    audit, sent, events, state = [], [], [], {"owner": OWNER}

    class _Audit:
        async def log(self, **kw):
            audit.append(kw)
            return "evt"

    class _WS:
        async def broadcast(self, message):
            sent.append(_json.loads(message))

    monkeypatch.setattr(svc, "platform_audit_service", _Audit())
    monkeypatch.setattr(svc, "_websocket_manager", _WS())
    monkeypatch.setattr(svc, "_observers", [events.append])
    monkeypatch.setattr(svc, "_owner_email", lambda agent: state["owner"])
    monkeypatch.setattr(oqs, "_workspace_attachment", lambda agent, email, **_: (f"thread-{email}", True))
    monkeypatch.setattr(real_db, "get_operator_resume_enabled", lambda agent: False, raising=False)
    monkeypatch.setattr(oqs.rate_limiter, "check", lambda *a, **k: RateLimitResult(True, 10, 0, 60))
    assignment_provider.clear_provider()
    yield SimpleNamespace(svc=svc, audit=audit, sent=sent, events=events, state=state, db=real_db)
    assignment_provider.clear_provider()


@pytest.fixture(autouse=True)
def roster(monkeypatch):
    """Every Workspace reader is on every roster here; the fence is ent#364's."""
    import client_portal.service as portal_service
    monkeypatch.setattr(portal_service, "agent_on_roster", lambda *a, **k: True)


def _body(request_id, **over):
    b = {"request_id": request_id, "type": "credential", "title": f"Needs {NAME}",
         "question": "To open your vault on your behalf.",
         "context": {"credential_name": NAME}}
    b.update(over)
    return b


def _raise(ask, agent, body):
    return ask.svc.raise_ask(agent, body, raised_by="agent", channel="mcp")


def _rejected(ask, status, code):
    class _Ctx:
        def __enter__(self):
            self._cm = pytest.raises(ask.svc.AskRejected)
            self._info = self._cm.__enter__()
            return self._info

        def __exit__(self, *exc):
            ok = self._cm.__exit__(*exc)
            assert (self._info.value.status_code, self._info.value.code) == (status, code), (
                self._info.value.status_code, self._info.value.code, self._info.value.message)
            return ok
    return _Ctx()


def _pending_credential(real_db, agent, rid, name=NAME, **over):
    """A pending credential row as the sink stores one."""
    item = {"id": rid, "type": "credential", "status": "pending", "priority": "medium",
            "title": f"Needs {name}", "question": "to open the vault", "options": None,
            "context": {"credential_name": name}, "created_at": "2026-11-01T10:00:00Z",
            "addressed_to_email": OWNER}
    item.update(over)
    return real_db.create_operator_queue_item(agent, item)


# ===========================================================================
# 1. Raising the kind
# ===========================================================================


class TestRaise:
    AGENT = "agent-1066-raise"

    def test_a_credential_ask_is_created_by_name_with_no_options(self, ask):
        receipt = _raise(ask, self.AGENT, _body("cred-ok"))
        assert receipt["status"] == "created"
        row = ask.db.get_operator_queue_item_for_agent_by_request_id(self.AGENT, "cred-ok")
        assert row["type"] == "credential"
        assert row["context"]["credential_name"] == NAME
        assert row["options"] in (None, [])
        assert row["addressed_to_email"] == OWNER   # exactly one person reads the field

    def test_options_are_refused(self, ask):
        with _rejected(ask, 422, "invalid_options"):
            _raise(ask, self.AGENT, _body("cred-opts", options=["paste it", "later"]))
        assert ask.db.get_operator_queue_item_for_agent_by_request_id(self.AGENT, "cred-opts") is None

    @pytest.mark.parametrize("name", [
        pytest.param(None, id="missing"),
        pytest.param("", id="empty"),
        pytest.param("not a name", id="spaces"),
        pytest.param("1ABC", id="leading-digit"),
        pytest.param("MY-KEY", id="hyphen"),
        pytest.param("A" * 65, id="over-64"),
        pytest.param(123, id="not-a-string"),
        pytest.param("PATH", id="agent-protected"),
        pytest.param("LD_PRELOAD", id="agent-protected-loader"),
        pytest.param("GIT_CONFIG_KEY_0", id="agent-protected-prefix"),
        pytest.param("HTTPS_PROXY", id="agent-routing"),
        pytest.param("ANTHROPIC_BASE_URL", id="runtime-endpoint"),
        pytest.param("TRINITY_MCP_API_KEY", id="platform-written"),
        pytest.param("ANTHROPIC_API_KEY", id="platform-auth"),
        pytest.param("CLAUDE_CODE_OAUTH_TOKEN", id="subscription-token"),
        pytest.param("GITHUB_PAT", id="platform-injected"),
        pytest.param("GIT_CONFIG_PARAMETERS", id="platform-injected-family"),
        pytest.param("EDITOR", id="not-a-secret"),
        pytest.param("ANTHROPIC_AUTH_TOKEN", id="runtime-account"),
        pytest.param("GITHUB_TOKEN", id="gh-account"),
    ])
    def test_a_name_the_agent_cannot_take_is_refused_and_nothing_is_written(self, ask, name):
        context = {} if name is None else {"credential_name": name}
        with _rejected(ask, 422, "invalid_credential_name") as info:
            _raise(ask, self.AGENT, _body("cred-bad", context=context))
        # the refusal names the rule, never echoes a value
        assert "credential_name" in info.value.message
        assert ask.db.get_operator_queue_item_for_agent_by_request_id(self.AGENT, "cred-bad") is None

    @pytest.mark.parametrize("name", ["EDITOR", "PIP_INDEX_URL", "KUBECONFIG", "DATABASE_URL"])
    def test_a_name_that_is_not_a_secret_is_refused_and_the_refusal_says_who_sets_it(self, ask, name):
        """A credential ask fills a secret. Any other variable is the owner's
        to set, and the refusal the agent relays says so."""
        with _rejected(ask, 422, "invalid_credential_name") as info:
            _raise(ask, self.AGENT, _body("cred-setting", context={"credential_name": name}))
        assert info.value.extra == {"reason": "not_a_credential_name"}
        assert "owner" in info.value.message and "_TOKEN" in info.value.message
        assert ask.db.get_operator_queue_item_for_agent_by_request_id(self.AGENT, "cred-setting") is None

    def test_a_reserved_name_is_refused_with_words_that_say_who_sets_it(self, ask):
        with _rejected(ask, 422, "invalid_credential_name") as info:
            _raise(ask, self.AGENT, _body("cred-reserved", context={"credential_name": "GITHUB_TOKEN"}))
        assert info.value.extra == {"reason": "reserved"}
        assert "owner" in info.value.message and "Settings › Credentials" in info.value.message

    @pytest.mark.parametrize("runtime,name", [
        ("codex", "OPENAI_API_KEY"),
        ("opencode", "OPENROUTER_API_KEY"),
        ("gemini-cli", "GOOGLE_API_KEY"),
        ("*", "OPENAI_API_KEY"),
    ], ids=["codex", "opencode", "gemini", "runtime-ambiguous"])
    def test_the_model_key_of_the_agent_s_runtime_is_refused_when_it_is_raised(self, ask, runtime, name):
        """When the raise knows the agent's runtime, the runtime's own model
        key is refused there and then: no card opens, and the agent is told
        why in the reply to its call."""
        rid = f"cred-rt-{runtime.strip('*') or 'any'}"
        with _rejected(ask, 422, "invalid_credential_name") as info:
            ask.svc.raise_ask(self.AGENT, _body(rid, context={"credential_name": name}),
                              raised_by="agent", channel="mcp", credential_runtime=runtime)
        assert info.value.extra == {"reason": "reserved"}
        assert "owner" in info.value.message
        assert ask.db.get_operator_queue_item_for_agent_by_request_id(self.AGENT, rid) is None

    @pytest.mark.parametrize("runtime", ["claude-code", None], ids=["other-runtime", "runtime-unread"])
    def test_the_same_key_is_asked_for_on_another_runtime_or_when_the_runtime_was_not_read(
            self, ask, runtime):
        """An ordinary third-party key on any other runtime; and a raise that
        could not read the runtime files the ask, leaving the answer-time
        check to decide."""
        rid = f"cred-rt-ok-{runtime or 'unread'}"
        receipt = ask.svc.raise_ask(self.AGENT, _body(rid, context={"credential_name": "OPENAI_API_KEY"}),
                                    raised_by="agent", channel="mcp", credential_runtime=runtime)
        assert receipt["status"] == "created"

    def test_a_value_for_another_trinity_is_not_judged_by_this_agent_s_runtime(self):
        """With a destination the value lands in an agent on another Trinity,
        which checks its own runtime when it receives it."""
        from services import ask_service

        context = {"credential_name": "OPENAI_API_KEY",
                   "credential_destination": {"instance": "instance-x", "agent_name": "elsewhere"}}
        ask_service._refuse_credential_name(context, runtime="codex")
        with pytest.raises(ask_service.AskRejected):
            ask_service._refuse_credential_name({"credential_name": "OPENAI_API_KEY"}, runtime="codex")

    def test_a_lower_case_name_the_agent_reader_accepts_is_accepted(self, ask):
        receipt = _raise(ask, self.AGENT, _body("cred-lower", context={"credential_name": "my_token"}))
        assert receipt["status"] == "created"

    def test_the_operator_role_is_refused(self, ask):
        """The operator role is no person; it is refused with every role but
        primary, before any addressing."""
        with _rejected(ask, 422, "invalid_to"):
            _raise(ask, self.AGENT, _body("cred-op", to="operator"))
        assert ask.db.get_operator_queue_item_for_agent_by_request_id(self.AGENT, "cred-op") is None

    def test_an_agent_with_no_owner_and_no_primary_is_refused(self, ask):
        ask.state["owner"] = None
        with _rejected(ask, 422, "no_person"):
            _raise(ask, self.AGENT, _body("cred-noowner"))

    def test_a_role_several_people_fill_is_refused(self, ask):
        """A secret field has ONE reader; a shared ask would hand it to whoever
        answers first and record it against all of them."""
        from services import assignment_provider

        class _Two:
            def people_for(self, agent, role):
                return {"emails": ["a@example.com", "b@example.com"]}

        assignment_provider.register_provider(_Two())
        with _rejected(ask, 422, "no_person"):
            _raise(ask, self.AGENT, _body("cred-shared"))

    @pytest.mark.parametrize("to", ["viewer", "approver", "role:finance"])
    def test_a_credential_ask_is_addressed_to_primary_only(self, ask, to):
        """`POST /api/agents/{self}/operator-queue` (which the MCP tool calls)
        raises through `raise_ask` → `_validated_ask`: a role other
        than primary is refused even when exactly one person fills it — a
        viewer must not be handed a field that writes into the agent's
        environment."""
        from services import assignment_provider

        class _OneEach:
            def people_for(self, agent, role):
                return {"emails": [f"{role}@example.com"]}

            def people_for_role_id(self, agent, role_id):
                return {"emails": [f"{role_id}@example.com"]}

        assignment_provider.register_provider(_OneEach())
        rid = f"cred-to-{to.replace(':', '-')}"
        with _rejected(ask, 422, "invalid_to"):
            _raise(ask, self.AGENT, _body(rid, to=to))
        assert ask.db.get_operator_queue_item_for_agent_by_request_id(self.AGENT, rid) is None

    def test_the_file_channel_never_hands_a_credential_ask_to_the_address_the_agent_wrote(self, ask):
        """The file channel never reaches `_validated_ask`; its clamp sets the
        addressee. For a credential entry that is the reader the PLATFORM
        picked (the poller's `CredentialCycle`, the chain of the native raise:
        abilityai/trinity#4599, pinned end to end in
        test_4599_credential_reader_doors.py), never the address the agent
        wrote — whoever that is, the primary included. Without a reader the
        clamp leaves the entry unaddressed; the poller holds such an entry
        and never creates the row."""
        from services.operator_queue_service import _clamp_ingested_item

        entry = {"id": "file-cred", "type": "credential", "title": f"Needs {NAME}",
                 "context": {"credential_name": NAME}}
        for written in ("viewer@example.com", OWNER):
            unjudged = _clamp_ingested_item({**entry, "addressed_to_email": written}, self.AGENT)
            assert unjudged["addressed_to_email"] is None
        picked = _clamp_ingested_item(
            {**entry, "addressed_to_email": "viewer@example.com"}, self.AGENT,
            credential=(OWNER, {"credential_name": NAME}))
        assert picked["addressed_to_email"] == OWNER
        assert picked["context"]["credential_name"] == NAME
        # every other kind keeps the roster rule it had
        question = _clamp_ingested_item({**entry, "type": "question",
                                         "addressed_to_email": "viewer@example.com"}, self.AGENT)
        assert question["addressed_to_email"] == "viewer@example.com"

    def test_a_replay_returns_the_first_receipt(self, ask):
        first = _raise(ask, self.AGENT, _body("cred-replay"))
        again = _raise(ask, self.AGENT, _body("cred-replay"))
        assert first["status"] == "created" and again["status"] == "replayed"


class TestRaiseRouteReadsTheRuntime:
    """`POST /api/agents/{self}/operator-queue` reads the asking agent's
    runtime from its container (off the event loop, within a budget) for a
    credential ask whose value lands in this agent, and hands it to
    `raise_ask`; nothing else is read."""

    AGENT = "agent-1066-route"

    @pytest.fixture
    def route(self, monkeypatch):
        import asyncio
        from types import SimpleNamespace
        from fastapi import Response
        from models import OperatorAskCreate, User
        from routers import operator_queue as r
        from services import ask_service, credential_sink

        seen, reads = {}, []

        def _raise_ask(agent, body, **kw):
            seen.clear()
            seen.update(kw, agent=agent)
            return {"status": "created"}

        async def _runtime(agent):
            reads.append(agent)
            return "codex"

        monkeypatch.setattr(ask_service, "raise_ask", _raise_ask)
        monkeypatch.setattr(credential_sink, "read_runtime_off_loop", _runtime)
        user = User(id=7, username="op", email="op@example.com", role="admin",
                    mcp_scope="agent", agent_name=self.AGENT)

        def call(body):
            return asyncio.run(r.raise_my_ask(
                body=OperatorAskCreate(**body), response=Response(), name=self.AGENT,
                current_user=user, x_trinity_execution_id=None))

        return SimpleNamespace(call=call, seen=seen, reads=reads)

    def test_a_credential_ask_for_this_agent_is_raised_with_its_runtime(self, route):
        route.call(_body("rt-1", context={"credential_name": "OPENAI_API_KEY"}))
        assert route.reads == [self.AGENT]
        assert route.seen["credential_runtime"] == "codex"

    @pytest.mark.parametrize("body", [
        _body("rt-q", type="question", context={"note": "x"}),
        _body("rt-dest", context={"credential_name": "OPENAI_API_KEY",
                                  "credential_destination": {"instance": "instance-x",
                                                             "agent_name": "elsewhere"}}),
    ], ids=["not-a-credential", "value-for-another-trinity"])
    def test_nothing_is_read_for_any_other_ask(self, route, body):
        route.call(body)
        assert route.reads == []
        assert route.seen.get("credential_runtime") is None

    def test_a_value_for_another_trinity_under_this_agent_s_key_variable_reads_its_runtime(
            self, route, monkeypatch):
        """The older destination form names a variable in THIS agent's own
        environment (`key_env`) for its key to the other Trinity, so this
        agent's runtime is read for it as for a value stored here."""
        from services import credential_sink

        async def _key_state(agent, key_env):
            return "ok"

        monkeypatch.setattr(credential_sink, "key_env_state", _key_state)
        route.call(_body("rt-key", context={
            "credential_name": "SERVICE_TOKEN",
            "credential_destination": {"instance_url": "https://member.example.com",
                                       "agent_name": "elsewhere", "key_env": "OPENAI_API_KEY"}}))
        assert route.reads == [self.AGENT]
        assert route.seen["credential_runtime"] == "codex"

    def test_a_runtime_read_that_never_returns_leaves_the_route_prompt(self, monkeypatch):
        """#4674: the Docker read runs on a thread that is not the loop's, so a
        daemon that never answers holds the raise for its limit only, other
        coroutines keep running, and the ask is filed (the answer decides)."""
        import asyncio
        import threading
        import time
        from fastapi import Response
        from models import OperatorAskCreate, User
        from routers import operator_queue as r
        from services import ask_service, credential_sink

        seen, threads = {}, []
        release = threading.Event()

        def _raise_ask(agent, body, **kw):
            seen.update(kw)
            return {"status": "created"}

        def _never_returns(name):
            threads.append(threading.current_thread())
            release.wait(3)
            return "codex"

        monkeypatch.setattr(ask_service, "raise_ask", _raise_ask)
        monkeypatch.setattr(credential_sink, "read_runtime", _never_returns)
        monkeypatch.setattr(credential_sink, "RUNTIME_READ_TIMEOUT_SECONDS", 0.2)
        user = User(id=7, username="op", email="op@example.com", role="admin",
                    mcp_scope="agent", agent_name=self.AGENT)

        async def scenario():
            ticks = 0
            done = asyncio.Event()

            async def ticker():
                nonlocal ticks
                while not done.is_set():
                    await asyncio.sleep(0.005)
                    ticks += 1

            task = asyncio.create_task(ticker())
            started = time.monotonic()
            try:
                await r.raise_my_ask(
                    body=OperatorAskCreate(**_body("rt-hang", context={"credential_name": "OPENAI_API_KEY"})),
                    response=Response(), name=self.AGENT, current_user=user,
                    x_trinity_execution_id=None)
            finally:
                done.set()
                await task
            return ticks, time.monotonic() - started, threading.get_ident()

        try:
            ticks, elapsed, loop_thread = asyncio.run(scenario())
        finally:
            release.set()
        assert seen["credential_runtime"] is None
        assert threads and threads[0].ident != loop_thread
        assert elapsed < 1.5 and ticks >= (elapsed / 0.005) / 4, (ticks, elapsed)


class TestReservedNamesMirrorTheAgentImage:
    """The policy leaf lists what the agent runtime itself refuses from `.env`
    (`execution_env.PROTECTED_KEYS`, its prefixes, the routing and endpoint
    names) plus the platform-written keys. A drift fails here, not on a person
    who typed a secret that the agent then silently ignored."""

    @pytest.fixture(scope="class")
    def agent_env(self):
        path = _REPO / "docker" / "base-image" / "agent_server" / "services" / "execution_env.py"
        spec = importlib.util.spec_from_file_location("_execution_env_ent1066", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def test_every_agent_protected_name_is_reserved(self, agent_env):
        from services import credential_ask_policy as policy
        agent_side = set(agent_env.PROTECTED_KEYS) | set(agent_env.ROUTING_KEYS)
        for names in agent_env.RUNTIME_ENDPOINT_KEYS.values():
            agent_side |= set(names)
        for names in agent_env.RUNTIME_OPT_OUT_KEYS.values():
            agent_side |= set(names)
        for names in agent_env.RUNTIME_PROTECTED_KEYS.values():
            agent_side |= set(names)
        missing = agent_side - set(policy.RESERVED_ENV_NAMES)
        assert not missing, sorted(missing)

    def test_the_prefix_families_match(self, agent_env):
        from services import credential_ask_policy as policy
        assert tuple(policy.RESERVED_ENV_NAME_PREFIXES) == tuple(agent_env.PROTECTED_KEY_PREFIXES)
        runtime_prefixes = {p for ps in agent_env.RUNTIME_PROTECTED_KEY_PREFIXES.values() for p in ps}
        assert set(policy.RESERVED_ENV_NAME_RUNTIME_PREFIXES) == runtime_prefixes

    def test_the_platform_written_keys_are_reserved(self):
        from services import credential_ask_policy as policy
        for name in ("TRINITY_MCP_API_KEY", "TRINITY_BACKEND_URL", "TRINITY_AGENT_NAME",
                     "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
            assert policy.ask_name_problem(name) == "reserved", name

    def test_a_plain_name_has_no_problem(self):
        from services import credential_ask_policy as policy
        assert policy.ask_name_problem(NAME) is None


# ===========================================================================
# 2. Only the secret sink answers it
# ===========================================================================


class TestAnswerRefusal:
    AGENT = "agent-1066-answer"

    def test_the_sink_refuses_an_answer_that_did_not_come_through_the_field(self, ask):
        uid = _pending_credential(ask.db, self.AGENT, "ans-1")
        item = ask.db.get_operator_queue_item(uid)
        with pytest.raises(ask.svc.CredentialAnswerRefused):
            ask.svc.answer(item, response="ops_xxxxxxxxxxxxxxxxxxxxxxxxxx", response_text=None,
                           actor=ask.svc.Actor(email=OWNER))
        row = ask.db.get_operator_queue_item(uid)
        assert row["status"] == "pending" and row["response"] is None
        assert ask.events == []

    def test_the_field_answers_by_name_only(self, ask):
        uid = _pending_credential(ask.db, self.AGENT, "ans-2")
        item = ask.db.get_operator_queue_item(uid)
        ending = ask.svc.answer(item, response="provided", response_text=None,
                                actor=ask.svc.Actor(email=OWNER), via_credential_sink=True)
        row = ask.db.get_operator_queue_item(uid)
        assert row["disposition"] == "answered" and row["response"] == "provided"
        assert row["response_text"] is None
        assert [e.disposition for e in ask.events] == ["answered"]
        assert ending.rows[0]["id"] == uid

    def test_a_dismiss_still_ends_a_credential_ask(self, ask):
        from client_portal.asks import service as portal
        uid = _pending_credential(ask.db, self.AGENT, "ans-dismiss")
        out = portal.dismiss_ask(uid, OWNER, False)
        assert out.status == "dismissed" and out.kind == "credential"

    def test_the_workspace_answer_route_refuses_it_by_name(self, ask):
        from client_portal.asks import service as portal
        uid = _pending_credential(ask.db, self.AGENT, "ans-portal")
        with pytest.raises(portal.AskError) as info:
            portal.answer_ask(uid, OWNER, False, "ops_xxxxxxxxxxxxxxxxxxxxxxxxxx", None)
        assert (info.value.status_code, info.value.code) == (422, "credential_answer_via_field")
        assert ask.db.get_operator_queue_item(uid)["status"] == "pending"


_PRINCIPAL = {"user": None}
_ROUTES_APP = None


def _operator_client():
    """The real operator-queue router, `get_current_user` overridden by walking
    the routes' own dependant trees (the ent#611 suite's shape)."""
    global _ROUTES_APP
    from fastapi.testclient import TestClient
    if _ROUTES_APP is None:
        from fastapi import FastAPI
        from routers import operator_queue as r
        app = FastAPI()
        app.include_router(r.router)
        found = set()

        def walk(dependant):
            for sub in dependant.dependencies:
                if getattr(sub.call, "__name__", "") == "get_current_user":
                    found.add(sub.call)
                walk(sub)

        for route in r.router.routes:
            if getattr(route, "dependant", None) is not None:
                walk(route.dependant)
        assert found
        for call in found:
            app.dependency_overrides[call] = lambda: _PRINCIPAL["user"]
        _ROUTES_APP = app
    return TestClient(_ROUTES_APP, raise_server_exceptions=True)


class TestOperatorDoor:
    AGENT = "agent-1066-operator"

    def test_the_operator_respond_box_cannot_answer_a_credential_ask(self, ask, monkeypatch):
        from models import User
        from routers import operator_queue as r
        monkeypatch.setattr(r, "_websocket_manager", None)
        _PRINCIPAL["user"] = User(id=7, username="op", email="op@example.com", role="admin")
        uid = _pending_credential(ask.db, self.AGENT, "op-1")
        res = _operator_client().post(f"/api/operator-queue/{uid}/respond",
                                      json={"response": "ops_xxxxxxxxxxxxxxxxxxxxxxxxxx"})
        assert res.status_code == 422, res.text
        assert res.json()["detail"]["code"] == "credential_answer_via_field"
        assert "ops_xxxxxxxxxxxxxxxxxxxxxxxxxx" not in res.text
        assert ask.db.get_operator_queue_item(uid)["status"] == "pending"


# ===========================================================================
# 3. What the person and the agent are told
# ===========================================================================


class TestProjectionAndWake:
    AGENT = "agent-1066-view"

    def test_the_workspace_sees_the_kind_and_the_name_and_nothing_else_of_the_context(self, ask):
        from client_portal.asks import service as portal
        uid = _pending_credential(ask.db, self.AGENT, "view-1",
                                  context={"credential_name": NAME, "secret": "do-not-leak"})
        asks = [a for a in portal.list_asks(OWNER, False, self.AGENT) if a.id == uid]
        assert len(asks) == 1
        view = asks[0]
        assert view.kind == "credential" and view.credential_name == NAME
        dumped = view.model_dump()
        assert "context" not in dumped and "do-not-leak" not in str(dumped)

    def test_the_wake_names_the_variable_and_never_a_value(self):
        from services import operator_resume_service as ors
        item = {"id": "uuid-1", "type": "credential", "title": f"Needs {NAME}",
                "question": "to open the vault", "context": {"credential_name": NAME}}
        text = ors._framed_message(item, "provided", None, to_person=True)
        assert f"{NAME} is now set in your environment" in text
        assert "never repeat its value" in text
        assert "answer: provided" in text
        # the framed data fence carries no free-text note for this kind
        assert "notes:" not in text
