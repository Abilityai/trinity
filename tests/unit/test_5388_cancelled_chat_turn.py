"""A chat turn a person cancels is stored as cancelled, with no reply (#5388).

`gemini-cli` 0.62.0 exits 0 on SIGINT, whether it is still starting, waiting for
the model or part way through its answer, so a cancelled turn came back from the
agent's `/api/chat` as a finished one: the placeholder (or half an answer) was
saved as the reply and the run as a success. `codex` 0.147.0 exits 1, so its
cancelled turn came back as an error the backend stores as a failure when it
arrives before the terminate call's own answer.

Real here: the agent's chat router, process registry and runtimes, a child
process that is really interrupted, and, for the stored outcome, the backend's
chat route, terminate path and database. The model CLIs are stand-ins: a child
that writes each CLI's stream and exits on SIGINT with the code measured on the
pinned binary.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from agent_server.routers import chat as agent_chat
from agent_server.services import (
    codex_runtime,
    gemini_runtime,
    process_registry as registry_module,
    retained_results,
    turn_scope,
)
from agent_server.state import AgentState
from agent_server.utils import subprocess_pgroup

_UNIT = Path(__file__).resolve().parent
if str(_UNIT) not in sys.path:
    sys.path.insert(0, str(_UNIT))

from db_harness import db_backend, run as _hrun  # noqa: E402,F401 - `db_backend` backs `world`
from test_ent751_gate_entries import FIN, OWNER, world  # noqa: E402,F401 - `world` is a fixture
import test_ent1837_chat_conversation as _C  # noqa: E402
from test_ent1837_chat_conversation import w  # noqa: E402,F401 - `w` is a fixture

import services.agent_auth as _AUTH  # noqa: E402
import services.chat_execution_service as _CE  # noqa: E402
from database import db  # noqa: E402
from models import ActivityState, ChatMessageRequest  # noqa: E402

pytestmark = pytest.mark.unit

_REAL_WALK = _CE._walk_chat_dispatch
_REAL_POPEN = subprocess.Popen

PLACEHOLDER = "(No response from model)"
CANCELLED = "Execution cancelled by user"

# argv: ready-file, exit code on SIGINT (or "ignore"), "stay" | "end", then the
# lines to write.
_CHILD = """
import os, pathlib, signal, sys, time
ready, code, stay, *lines = sys.argv[1:]
signal.signal(signal.SIGINT, signal.SIG_IGN if code == "ignore" else lambda *_: os._exit(int(code)))
sys.stdin.read()
for line in lines:
    print(line, flush=True)
pathlib.Path(ready).touch()
if stay == "stay":
    time.sleep(60)
"""

_SID = "5388aaaa-0000-4000-8000-000000000001"
GEMINI = {
    # Interrupted while it starts: nothing on stdout.
    "starting": [],
    "waiting": [{"type": "init", "session_id": _SID}],
    "half-an-answer": [
        {"type": "init", "session_id": _SID},
        {"type": "message", "role": "assistant", "content": "Half an", "delta": True},
    ],
    "after-a-tool": [
        {"type": "init", "session_id": _SID},
        {"type": "tool_use", "tool_name": "read_file", "tool_id": "t1", "parameters": {}},
        {"type": "tool_result", "tool_id": "t1", "status": "success", "output": "the file's text"},
    ],
}
CODEX = {
    "waiting": [{"type": "thread.started", "thread_id": _SID}, {"type": "turn.started"}],
    "half-an-answer": [
        {"type": "thread.started", "thread_id": _SID}, {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "i1", "type": "agent_message", "text": "Half an"}},
    ],
}
# (runtime, stream, exit code on SIGINT)
CANCELS = [
    *(pytest.param("gemini", lines, 0, id=f"gemini-{name}") for name, lines in GEMINI.items()),
    *(pytest.param("codex", lines, 1, id=f"codex-{name}") for name, lines in CODEX.items()),
]


class _AgentUnderTest:
    """The agent server's chat router over real children."""

    def __init__(self, monkeypatch, tmp_path):
        self.monkeypatch, self.tmp = monkeypatch, tmp_path
        self.children = []
        self.ready = tmp_path / "ready"
        self.registry = registry_module.ProcessRegistry()
        self.state = AgentState()
        self.pool = ThreadPoolExecutor(max_workers=1)
        for module in (agent_chat, gemini_runtime, codex_runtime, registry_module):
            monkeypatch.setattr(module, "get_process_registry", lambda: self.registry)
        for module in (agent_chat, gemini_runtime, codex_runtime):
            monkeypatch.setattr(module, "agent_state", self.state)
        # A unit test owns only its children, never the surrounding cgroup.
        for module in (gemini_runtime, registry_module, subprocess_pgroup):
            monkeypatch.setattr(module, "kill_cgroup_orphans", lambda **kw: 0)
        for module in (gemini_runtime, codex_runtime):
            monkeypatch.setattr(module, "_executor", self.pool)
            monkeypatch.setattr(module.chat_session_marker, "write", lambda *a, **k: None)
        monkeypatch.setattr(gemini_runtime.gemini_settings, "ensure_usage_statistics_disabled", lambda: None)
        monkeypatch.setenv("GEMINI_API_KEY", "fake-key-for-test")
        codex_home = tmp_path / "codex"
        codex_home.mkdir()
        monkeypatch.setattr(codex_runtime, "_load_openai_api_key", lambda: None)
        monkeypatch.setattr(codex_runtime, "_ensure_codex_home", lambda: str(codex_home))
        monkeypatch.setattr(codex_runtime, "_has_subscription_auth", lambda _home: True)
        monkeypatch.setattr(codex_runtime, "refresh_agents_md", lambda: None)
        monkeypatch.setattr(retained_results, "RETAINED_DIR", tmp_path / "retained")
        monkeypatch.setattr(turn_scope, "fetch_turn", AsyncMock(return_value=("owner", True, None, None)))
        lock = asyncio.Lock()
        monkeypatch.setattr(agent_chat, "get_execution_lock", lambda: lock)
        self.app = FastAPI()
        self.app.include_router(agent_chat.router)

    def runs(self, runtime, lines, *, code=0, stay=True):
        rt = {"gemini": gemini_runtime.GeminiRuntime, "codex": codex_runtime.CodexRuntime}[runtime]()
        self.monkeypatch.setattr(rt, "is_available", lambda: True)
        self.monkeypatch.setattr(agent_chat, "get_runtime", lambda: rt)

        def spawn(_cmd, **kwargs):
            child = _REAL_POPEN(
                [sys.executable, "-c", _CHILD, str(self.ready), str(code), "stay" if stay else "end",
                 *map(json.dumps, lines)], **kwargs)
            self.children.append(child)
            return child

        self.monkeypatch.setattr(subprocess, "Popen", spawn)

    async def until_ready(self):
        """The child took the prompt and wrote its lines; it is now only waiting."""
        deadline = time.monotonic() + 15
        while not self.ready.exists():
            assert time.monotonic() < deadline, "control: the child never got going"
            await asyncio.to_thread(time.sleep, 0.02)

    def client(self):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url="http://agent")

    async def _post(self, path, execution_id, cancel, extra):
        async with self.client() as http:
            turn = asyncio.create_task(http.post(
                path, json={"message": "hello", "execution_id": execution_id, **extra}))
            if cancel:
                await self.until_ready()
                stop = await http.post(f"/api/executions/{execution_id}/terminate")
                assert stop.json() == {"status": "terminated", "execution_id": execution_id}, (
                    "control: the turn was running and was stopped")
            return await asyncio.wait_for(turn, 20)

    def turn(self, *, path="/api/chat", execution_id="e-5388", cancel=True, **extra):
        return asyncio.run(self._post(path, execution_id, cancel, extra))

    def kept(self, execution_id="e-5388"):
        """What a backend that lost the connection reads afterwards (#2944)."""
        return retained_results.get(execution_id)["envelope"]

    def close(self):
        for child in self.children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)
        self.pool.shutdown(wait=True, cancel_futures=True)


@pytest.fixture
def agent(monkeypatch, tmp_path):
    value = _AgentUnderTest(monkeypatch, tmp_path)
    try:
        yield value
    finally:
        value.close()


# ---------------------------------------------------------------------------
# 1. What the agent answers
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("runtime, lines, code", CANCELS)
def test_a_cancelled_chat_turn_is_not_an_answer(agent, runtime, lines, code):
    agent.runs(runtime, lines, code=code)
    agent.state.consecutive_failures = 2

    answer = agent.turn()

    assert agent.children[0].returncode == code, "control: the child ended on the signal"
    assert answer.status_code == 409
    assert answer.json()["detail"]["error_code"] == "cancelled"
    assert answer.json()["detail"]["message"] == CANCELLED
    assert [m.role for m in agent.state.conversation_history] == ["user"]
    assert agent.state.consecutive_failures == 2, "a cancel says nothing about the agent's health"
    assert agent.state.active_task_count == 0
    kept = agent.kept()
    assert kept["status"] == "cancelled" and kept["error_code"] is None
    assert PLACEHOLDER not in json.dumps(kept)


def test_a_gemini_turn_that_had_to_be_killed_is_cancelled_too(agent):
    """It does not exit on the signal, so it ends with an error instead."""
    agent.runs("gemini", GEMINI["half-an-answer"], code="ignore")
    real = agent.registry.terminate
    agent.monkeypatch.setattr(agent.registry, "terminate", lambda eid: real(eid, graceful_timeout=0.3))

    answer = agent.turn()

    assert agent.children[0].returncode == -9, "control: the child was killed"
    assert (answer.status_code, answer.json()["detail"]["error_code"]) == (409, "cancelled")
    assert agent.state.consecutive_failures == 0 and agent.kept()["status"] == "cancelled"


def test_a_gemini_turn_cancelled_while_it_waits_for_another_is_cancelled_too(agent):
    """There is no process yet: the one that starts is killed as it registers."""
    agent.runs("gemini", GEMINI["half-an-answer"])

    async def run():
        async with agent.client() as http, agent_chat.get_execution_lock():
            turn = asyncio.create_task(http.post(
                "/api/chat", json={"message": "hello", "execution_id": "e-5388"}))
            while "e-5388" not in agent.registry.list_pending_ids():
                await asyncio.sleep(0.01)
            stop = await http.post("/api/executions/e-5388/terminate")
            agent_chat.get_execution_lock().release()
            try:
                return stop, await asyncio.wait_for(turn, 20)
            finally:
                await agent_chat.get_execution_lock().acquire()

    stop, answer = asyncio.run(run())
    assert stop.json()["status"] == "terminated"
    assert (answer.status_code, answer.json()["detail"]["error_code"]) == (409, "cancelled")
    assert agent.kept()["status"] == "cancelled"


@pytest.mark.parametrize("lines, reply", [
    (GEMINI["starting"], PLACEHOLDER),
    (GEMINI["waiting"], PLACEHOLDER),
    (GEMINI["after-a-tool"], "the file's text"),
    (GEMINI["half-an-answer"], "Half an"),
], ids=["nothing", "no-text", "tool-only", "text"])
def test_a_turn_nobody_cancelled_answers_as_before(agent, lines, reply):
    agent.runs("gemini", lines, stay=False)
    agent.state.consecutive_failures = 2

    answer = agent.turn(cancel=False)

    assert answer.status_code == 200 and answer.json()["response"] == reply
    assert agent.state.conversation_history[-1].content == reply
    assert agent.state.consecutive_failures == 0
    assert agent.kept()["status"] == "success"


@pytest.mark.parametrize("cancel", [True, False])
def test_only_a_finished_gemini_turn_names_the_conversation_to_continue(agent, cancel):
    agent.runs("gemini", GEMINI["half-an-answer"], stay=cancel)
    agent.turn(cancel=cancel)
    assert agent.state.chat_session_id == (None if cancel else _SID)


def test_a_turn_that_failed_on_its_own_is_still_a_failure(agent):
    agent.runs("codex", CODEX["waiting"], stay=False)
    agent.monkeypatch.setattr(agent_chat.get_runtime(), "execute", AsyncMock(
        side_effect=HTTPException(status_code=500, detail="it broke")))
    answer = agent.turn(cancel=False)
    assert (answer.status_code, answer.json()["detail"]) == (500, "it broke")
    assert agent.state.consecutive_failures == 1
    assert agent.kept()["status"] == "failed"


@pytest.mark.parametrize("status", [503, 429])
def test_a_credential_refusal_keeps_its_status_when_the_turn_was_also_cancelled(agent, status):
    """As on the task route: the backend acts on these two."""
    agent.runs("gemini", [])
    agent.monkeypatch.setattr(agent.registry, "was_terminated", lambda _id: True)
    agent.monkeypatch.setattr(agent_chat.get_runtime(), "execute", AsyncMock(
        side_effect=HTTPException(status_code=status, detail="refused")))
    assert agent.turn(cancel=False).status_code == status
    assert agent.kept()["status"] == "failed"


@pytest.mark.parametrize("lines", [GEMINI["waiting"], GEMINI["after-a-tool"]], ids=["no-text", "tool-only"])
def test_a_cancelled_gemini_task_carries_no_made_up_reply(agent, lines):
    """The task route already says `cancelled`; a pulled run stores the text that
    comes with it on the row."""
    agent.runs("gemini", lines)
    answer = agent.turn(path="/api/task").json()
    assert (answer["status"], answer["response"]) == ("cancelled", "")
    assert agent.kept()["response"] == ""


def test_a_gemini_task_nobody_cancelled_keeps_the_placeholder(agent):
    agent.runs("gemini", GEMINI["waiting"], stay=False)
    answer = agent.turn(path="/api/task", cancel=False).json()
    assert (answer["status"], answer["response"]) == ("success", PLACEHOLDER)


# ---------------------------------------------------------------------------
# 2. What is stored, whichever answer reaches the backend first
# ---------------------------------------------------------------------------

class _Wire(httpx.ASGITransport):
    """The network between the two. One answer is held until the other one has
    been dealt with, so both orders of the two writers are run on purpose."""

    def __init__(self, app, hold, released):
        super().__init__(app=app)
        self.hold, self.released = hold, released

    async def handle_async_request(self, request):
        answer = await super().handle_async_request(request)
        if request.url.path.endswith(self.hold):
            await asyncio.wait_for(self.released.wait(), 20)
        return answer


def _cancel_a_chat_turn(w, agent, monkeypatch, first):  # noqa: F811
    """One turn through the backend's chat route, cancelled through its terminate."""
    monkeypatch.setenv("AGENT_AUTH_SECRET", "s5388-agent-secret")
    monkeypatch.setattr(_CE, "_walk_chat_dispatch", _REAL_WALK)
    monkeypatch.setattr(_CE, "get_agent_container", lambda name: SimpleNamespace(status="running"))
    person = _C._person(OWNER)
    real_client = httpx.AsyncClient

    async def run():
        released = asyncio.Event()
        hold = "/terminate" if first == "turn" else "/api/chat"
        monkeypatch.setattr(_AUTH, "httpx", SimpleNamespace(AsyncClient=lambda **kw: real_client(
            transport=_Wire(agent.app, hold, released), **kw)))
        turn = asyncio.create_task(w.router.chat_with_agent(
            request=ChatMessageRequest(message="hello"), name=FIN, current_user=person,
            x_source_agent=None, x_via_mcp="true", idempotency_key=f"i-{uuid.uuid4().hex[:10]}",
            x_trinity_execution_id=None))
        await agent.until_ready()
        row_id = db.get_agent_executions(FIN, limit=1)[0].id
        stop = asyncio.create_task(_CE.terminate_execution(
            name=FIN, execution_id=row_id, task_execution_id=row_id))
        order = [turn, stop] if first == "turn" else [stop, turn]
        outcome = {}
        for task in order:
            outcome[task] = (await asyncio.gather(task, return_exceptions=True))[0]
            released.set()
        return row_id, outcome[turn], outcome[stop]

    return asyncio.run(run())


def _replies():
    from db.engine import get_engine
    from sqlalchemy import text
    with get_engine().connect() as conn:
        return [r[0] for r in conn.execute(text("SELECT content FROM chat_messages WHERE role = 'assistant'"))]


@pytest.mark.parametrize("first", ["turn", "terminate"])
@pytest.mark.parametrize("runtime, lines, code", CANCELS)
def test_a_cancelled_chat_turn_is_stored_as_cancelled(w, agent, monkeypatch, runtime, lines, code, first):  # noqa: F811
    agent.runs(runtime, lines, code=code)
    closed = AsyncMock()
    monkeypatch.setattr(_CE.activity_service, "complete_activity", closed)

    row_id, error, stop = _cancel_a_chat_turn(w, agent, monkeypatch, first)

    assert stop["status"] == "terminated", "control: the turn was running and was stopped"
    row = db.get_execution(row_id)
    assert row.status == "cancelled" and not row.response
    assert _replies() == []
    assert isinstance(error, HTTPException) and (error.status_code, error.detail) == (409, CANCELLED)
    states = [c.kwargs["status"] for c in closed.await_args_list if c.kwargs["activity_id"] == "act-1837"]
    assert ActivityState.CANCELLED in states and ActivityState.FAILED not in states


def _turn_nobody_cancels(w, agent, monkeypatch):  # noqa: F811
    monkeypatch.setenv("AGENT_AUTH_SECRET", "s5388-agent-secret")
    monkeypatch.setattr(_CE, "_walk_chat_dispatch", _REAL_WALK)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(_AUTH, "httpx", SimpleNamespace(AsyncClient=lambda **kw: real_client(
        transport=httpx.ASGITransport(app=agent.app), **kw)))
    return _C._say(w, _C._person(OWNER), "hello")


def test_a_finished_gemini_turn_is_stored_as_before(w, agent, monkeypatch):  # noqa: F811
    agent.runs("gemini", GEMINI["waiting"], stay=False)

    assert _turn_nobody_cancels(w, agent, monkeypatch) == PLACEHOLDER

    row = db.get_execution(db.get_agent_executions(FIN, limit=1)[0].id)
    assert (row.status, row.response) == ("success", PLACEHOLDER)
    assert _replies() == [PLACEHOLDER]


def test_another_conflict_from_the_agent_is_not_read_as_a_cancel(w, agent, monkeypatch):  # noqa: F811
    agent.runs("gemini", [])
    monkeypatch.setattr(agent_chat.get_runtime(), "execute", AsyncMock(
        side_effect=HTTPException(status_code=409, detail="something else")))

    with pytest.raises(HTTPException) as error:
        _turn_nobody_cancels(w, agent, monkeypatch)

    assert error.value.status_code == 503
    assert db.get_execution(db.get_agent_executions(FIN, limit=1)[0].id).status == "failed"


def test_what_a_cancelled_turn_had_cost_stays_on_its_row(w, agent, monkeypatch):  # noqa: F811
    """A CLI that reports its usage before it exits."""
    usage = {"type": "result", "total_cost_usd": 0.07, "stats": {"input_tokens": 9}}
    agent.runs("gemini", [*GEMINI["half-an-answer"], usage])
    row_id, _error, _stop = _cancel_a_chat_turn(w, agent, monkeypatch, "turn")
    row = db.get_execution(row_id)
    assert (row.status, row.cost) == ("cancelled", 0.07)
