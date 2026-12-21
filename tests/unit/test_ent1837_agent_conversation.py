"""The agent's half of "a chat turn continues only its own person's
conversation" (trinity-enterprise#1837).

The agent never knows the person. The platform tells it one of three things
on `/api/chat`:

* nothing new: the turn runs in the agent's own conversation, as always;
* `isolated_session`: the turn runs outside it, in a fresh conversation;
* `isolated_session` and `resume_session_id`: the turn continues the
  conversation that id names, and nothing else.

A turn outside the agent's own conversation never reads it and never moves
it, on every runtime. Continuing a given id exists on Claude Code and Gemini
CLI; on Codex and OpenCode such a turn is fresh (a stated limit).

Every test goes through the agent's real `/api/chat` handler and the real
runtime. Claude Code runs against the fake `claude` of the session-isolation
harness (`test_2958_chat_session_isolation`), which keeps one JSONL per
session and honours `--resume`; Gemini CLI against the captured `Popen` of
`test_2971_gemini_runtime`; Codex and OpenCode with their one CLI call
recorded.
"""
from __future__ import annotations

import json
import sys
import uuid
from asyncio import Lock
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_UNIT = Path(__file__).resolve().parent
if str(_UNIT) not in sys.path:
    sys.path.insert(0, str(_UNIT))

from agent_server.models import ChatRequest, ExecutionMetadata  # noqa: E402
from agent_server.routers import chat as chat_router  # noqa: E402
from agent_server.services import claude_code, gemini_runtime, managed_hooks  # noqa: E402
from agent_server.services.codex_runtime import CodexRuntime  # noqa: E402
from agent_server.services.opencode_runtime import OpenCodeRuntime  # noqa: E402
from agent_server.state import agent_state  # noqa: E402

from test_2958_chat_session_isolation import M1, shim  # noqa: E402,F401 - `shim` is a fixture
from test_2971_gemini_runtime import (  # noqa: E402,F401 - the two autouse fixtures
    FakeGemini, _clean_chat_state, _owner_turn)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio, pytest.mark.usefixtures("no_orphan_sweep")]


# ---------------------------------------------------------------------------
# The route, with the runtime under test behind it
# ---------------------------------------------------------------------------

@pytest.fixture
def route(monkeypatch):
    """The real `/api/chat` handler; `use(runtime)` puts a runtime behind it."""
    monkeypatch.setattr(chat_router, "_retain_terminal", lambda *args: None)
    monkeypatch.setattr(chat_router, "get_execution_lock", Lock)
    monkeypatch.setattr(agent_state, "record_task_start", lambda: None)
    monkeypatch.setattr(agent_state, "record_task_finish", lambda **kwargs: None)
    monkeypatch.setattr(agent_state, "conversation_history", [])
    monkeypatch.setattr(agent_state, "current_model", None)
    monkeypatch.setattr(agent_state, "session_started", False)
    monkeypatch.setattr(agent_state, "session_context_tokens", 0)
    monkeypatch.setattr(agent_state, "session_context_window", 0)
    monkeypatch.setattr(agent_state, "session_total_cost", 0.0)
    monkeypatch.setattr(agent_state, "session_total_output_tokens", 0)

    def use(runtime):
        monkeypatch.setattr(chat_router, "get_runtime", lambda: runtime)
        return runtime

    return use


async def _turn(message, *, isolated=False, resume=None, model=None):
    """One `/api/chat` request, as the platform sends it."""
    fields = {"message": message, "execution_id": f"exec-{uuid.uuid4().hex[:12]}"}
    if model:
        fields["model"] = model
    if isolated:
        fields["isolated_session"] = True
    if resume is not None:
        fields["resume_session_id"] = resume
    return await chat_router.chat(ChatRequest(**fields))


def _sid():
    return str(uuid.uuid4())


def _resumed(argv):
    return argv[argv.index("--resume") + 1] if "--resume" in argv else None


# ---------------------------------------------------------------------------
# Claude Code
# ---------------------------------------------------------------------------

@pytest.fixture
def claude(shim, route, monkeypatch):
    async def _hooks_ok(_execution_id):
        return None

    monkeypatch.setattr(managed_hooks, "require_hooks_or_owner", _hooks_ok)
    route(claude_code.get_claude_runtime())
    return shim


def _said(shim, sid):
    """What was said in a conversation: one line per turn that ran in it."""
    return [json.loads(line)["message"] for line in shim.jsonl(sid).read_text().splitlines()]


async def test_claude_code_a_turn_continues_only_the_conversation_it_is_given(claude):
    own = (await _turn("owner one", model=M1))["metadata"]["session_id"]

    first = await _turn("person one", model=M1, isolated=True)
    theirs = first["metadata"]["session_id"]
    second = await _turn("person two", model=M1, isolated=True, resume=theirs)

    assert theirs != own
    assert second["metadata"]["session_id"] == theirs
    assert _said(claude, theirs) == ["person one", "person two"]
    assert _said(claude, own) == ["owner one"]
    # The agent's own conversation is where it was, in memory and on disk.
    assert agent_state.chat_session_id == own and claude.marker_id() == own

    again = await _turn("owner two", model=M1)
    assert again["metadata"]["session_id"] == own
    assert _said(claude, own) == ["owner one", "owner two"]
    assert _said(claude, theirs) == ["person one", "person two"]


async def test_claude_code_a_conversation_that_is_gone_starts_fresh_once(claude):
    """The id's file was reaped: one cold retry, and the agent's own
    conversation is not what pays for it."""
    own = (await _turn("owner one", model=M1))["metadata"]["session_id"]
    gone = _sid()

    reply = await _turn("person one", model=M1, isolated=True, resume=gone)

    tried, retried = claude.runs()[-2:]
    assert _resumed(tried) == gone
    assert _resumed(retried) is None
    assert reply["metadata"]["session_id"] not in (gone, own)
    assert agent_state.chat_session_id == own and claude.marker_id() == own
    assert (await _turn("owner two", model=M1))["metadata"]["session_id"] == own


async def test_claude_code_an_id_without_isolated_session_is_ignored(claude):
    """A caller's id can never replace the agent's own conversation."""
    own = (await _turn("owner one", model=M1))["metadata"]["session_id"]
    theirs = (await _turn("person one", model=M1, isolated=True))["metadata"]["session_id"]

    reply = await _turn("owner two", model=M1, resume=theirs)

    assert reply["metadata"]["session_id"] == own
    assert _said(claude, theirs) == ["person one"]


async def test_claude_code_the_runtime_reads_the_id_only_for_an_isolated_turn(claude):
    """The same rule one layer down, for any caller of the runtime."""
    own = (await _turn("owner one", model=M1))["metadata"]["session_id"]
    theirs = (await _turn("person one", model=M1, isolated=True))["metadata"]["session_id"]

    _text, _log, metadata, _raw = await claude_code.execute_claude_code(
        "owner two", model=M1, execution_id="exec-runtime-1837", resume_session_id=theirs)

    assert metadata.session_id == own
    assert _said(claude, theirs) == ["person one"]


async def test_claude_code_an_id_that_is_not_an_id_is_not_resumed(claude):
    """Not handed to the CLI at all: the turn is one fresh run, not a failed
    resume and a retry."""
    await _turn("person one", model=M1, isolated=True, resume="--continue")
    (only,) = claude.runs()
    assert "--resume" not in only and "--continue" not in only


async def test_the_answers_session_numbers_are_the_turns_own(claude):
    """The `session` block carried the cost and context size of the agent's
    own conversation to every caller."""
    for _ in range(3):
        await _turn("owner", model=M1)
    owners = (agent_state.session_total_cost, agent_state.session_context_tokens,
              agent_state.session_total_output_tokens, len(agent_state.conversation_history))

    reply = await _turn("person one", model=M1, isolated=True)

    assert reply["session"]["total_cost_usd"] == pytest.approx(reply["metadata"]["cost_usd"])
    assert reply["session"]["total_cost_usd"] < owners[0]
    assert reply["session"]["context_tokens"] == reply["metadata"]["input_tokens"]
    assert reply["session"]["context_window"] == reply["metadata"]["context_window"]
    assert reply["session"]["message_count"] == 2
    # And the agent's own numbers did not move.
    assert (agent_state.session_total_cost, agent_state.session_context_tokens,
            agent_state.session_total_output_tokens) == owners[:3]


# ---------------------------------------------------------------------------
# The route hands the id only to a runtime that continues one
# ---------------------------------------------------------------------------

class _Recorder:
    """A runtime that records the keywords the route calls it with."""

    def __init__(self, *, continues_a_given_id):
        self.supports_isolated_resume = continues_a_given_id
        self.calls = []

    async def execute(self, **kwargs):
        self.calls.append(kwargs)
        return "ok", [], ExecutionMetadata(), []


@pytest.mark.parametrize("isolated, continues, handed", [
    (True, True, True),
    (False, True, False),     # an id without `isolated_session`
    (True, False, False),     # a runtime that does not continue a given id
], ids=["isolated", "not-isolated", "runtime-without-it"])
async def test_the_route_hands_the_id_over_only_with_isolated_session(route, isolated, continues, handed):
    runtime = route(_Recorder(continues_a_given_id=continues))
    theirs = _sid()

    await _turn("hello", isolated=isolated, resume=theirs)

    assert runtime.calls[-1].get("resume_session_id") == (theirs if handed else None)
    assert ("resume_session_id" in runtime.calls[-1]) is handed


# ---------------------------------------------------------------------------
# Gemini CLI
# ---------------------------------------------------------------------------

@pytest.fixture
def gemini(route, monkeypatch):
    runtime = gemini_runtime.GeminiRuntime()
    monkeypatch.setattr(runtime, "is_available", lambda: True)
    monkeypatch.setenv("GEMINI_API_KEY", "fake-key-for-test")
    monkeypatch.setenv("AGENT_RUNTIME_MODEL", "gemini-3-flash")
    monkeypatch.setattr(gemini_runtime, "kill_cgroup_orphans", lambda **k: 0)
    monkeypatch.setattr(gemini_runtime.gemini_settings, "ensure_usage_statistics_disabled", lambda: None)
    monkeypatch.setattr(gemini_runtime, "get_process_registry", lambda: MagicMock(
        was_terminated=MagicMock(return_value=False)))
    route(runtime)

    def install(script, **kw):
        fake = FakeGemini(script, **kw)
        monkeypatch.setattr(gemini_runtime.subprocess, "Popen", fake.popen)
        return fake

    return install


async def test_gemini_a_turn_outside_the_agents_conversation_never_reads_or_moves_it(gemini):
    own, theirs = _sid(), _sid()
    fake = gemini([(own, 0, ""), (theirs, 0, ""), (theirs, 0, ""), (own, 0, "")])

    await _turn("owner one")
    first = await _turn("person one", isolated=True)
    assert _resumed(fake.argv(1)) is None                  # fresh, not the agent's own
    assert first["metadata"]["session_id"] == theirs
    assert agent_state.chat_session_id == own

    await _turn("person two", isolated=True, resume=theirs)
    assert _resumed(fake.argv(2)) == theirs
    assert agent_state.chat_session_id == own

    await _turn("owner two")
    assert _resumed(fake.argv(3)) == own


async def test_gemini_a_conversation_that_is_gone_starts_fresh_once(gemini):
    own, gone, fresh = _sid(), _sid(), _sid()
    fake = gemini([
        (own, 0, ""),
        (None, 42, f'Error resuming session: Invalid session identifier "{gone}".'),
        (fresh, 0, ""),
        (own, 0, ""),
    ])

    await _turn("owner one")
    reply = await _turn("person one", isolated=True, resume=gone)

    assert _resumed(fake.argv(1)) == gone
    assert _resumed(fake.argv(2)) is None                  # the one cold retry
    assert reply["metadata"]["session_id"] == fresh
    assert agent_state.chat_session_id == own              # not cleared, not moved
    await _turn("owner two")
    assert _resumed(fake.argv(3)) == own


async def test_gemini_an_id_without_isolated_session_is_ignored(gemini):
    own, theirs = _sid(), _sid()
    fake = gemini([(own, 0, ""), (own, 0, "")])

    await _turn("owner one")
    await _turn("owner two", resume=theirs)

    assert _resumed(fake.argv(1)) == own


async def test_gemini_an_isolated_turn_does_not_move_the_agents_context_figure(gemini):
    gemini([(_sid(), 0, "")], stats={"input_tokens": 100, "output_tokens": 40})
    agent_state.session_context_tokens = 5

    reply = await _turn("person one", isolated=True)

    assert agent_state.session_context_tokens == 5
    assert agent_state.session_started is False
    assert reply["session"]["context_tokens"] == reply["metadata"]["input_tokens"] == 100


# ---------------------------------------------------------------------------
# Codex and OpenCode: the fence; another person's turn is fresh every time
# ---------------------------------------------------------------------------

async def test_codex_a_turn_outside_the_agents_conversation_is_fresh_and_moves_nothing(route, monkeypatch):
    runtime = route(CodexRuntime())
    monkeypatch.setattr(runtime, "is_available", lambda: True)
    seen = []

    async def _cli(**kwargs):
        seen.append(kwargs["resume_thread_id"])
        return "ok", [], ExecutionMetadata(input_tokens=900), [], f"thr_{len(seen)}"

    monkeypatch.setattr(runtime, "_execute_codex", _cli)

    await _turn("owner one")                               # the agent's own: thr_1
    context = agent_state.session_context_tokens
    await _turn("person one", isolated=True)
    await _turn("person two", isolated=True, resume=_sid())  # no continuing conversation here

    assert seen == [None, None, None]
    assert runtime._chat_thread_id == "thr_1"
    assert agent_state.session_context_tokens == context

    await _turn("owner two")
    assert seen[-1] == "thr_1"


async def test_codex_an_isolated_first_turn_does_not_start_the_agents_conversation(route, monkeypatch):
    runtime = route(CodexRuntime())
    monkeypatch.setattr(runtime, "is_available", lambda: True)

    async def _cli(**kwargs):
        return "ok", [], ExecutionMetadata(), [], "thr_person"

    monkeypatch.setattr(runtime, "_execute_codex", _cli)

    await _turn("person one", isolated=True)

    assert runtime._chat_thread_id is None
    assert agent_state.session_started is False


async def test_opencode_a_turn_outside_the_agents_conversation_is_fresh_and_moves_nothing(route, monkeypatch):
    """A pin: OpenCode already ran an isolated turn fresh."""
    runtime = route(OpenCodeRuntime())
    monkeypatch.setattr(runtime, "is_available", lambda: True)
    monkeypatch.setattr(agent_state, "opencode_chat_session_id", None)
    monkeypatch.setattr(agent_state, "opencode_chat_session_model", None)
    seen = []

    async def _cli(**kwargs):
        seen.append(kwargs["session_id"])
        return "ok", [], ExecutionMetadata(), [], f"ses_{len(seen)}"

    monkeypatch.setattr(runtime, "_execute_with_stall_retry", _cli)

    await _turn("owner one", model="anthropic/x")          # the agent's own: ses_1
    await _turn("person one", model="anthropic/x", isolated=True)
    await _turn("person two", model="anthropic/x", isolated=True, resume=_sid())

    assert seen == [None, None, None]
    assert agent_state.opencode_chat_session_id == "ses_1"

    await _turn("owner two", model="anthropic/x")
    assert seen[-1] == "ses_1"
