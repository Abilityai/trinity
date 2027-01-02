"""abilityai/trinity-enterprise#1916: in a Workspace chat only what the person typed
may mention a file. The platform puts lines before it that can quote anybody.

Drives the real `portal_chat` and reads the message handed to `execute_task`.
"""
from __future__ import annotations

import asyncio

import pytest

from unit.test_2694_voice_delta_context import (  # noqa: F401
    AGENT, ALICE, CACHED, SESSION, portal, spoken, typed)

pytestmark = pytest.mark.unit

TYPED = "compare it with @typed.txt"


@pytest.fixture(autouse=True)
def _line():
    from services import turn_context
    turn_context.clear_providers()
    turn_context.register_provider(lambda ctx: '[Ask] {"title": "Look at @ask.txt today"}')
    yield
    turn_context.clear_providers()


@pytest.fixture
def send(portal, monkeypatch):  # noqa: F811
    svc, state = portal

    async def inbox(agent, email, message):
        return "[Client Portal] files: @file.txt\n\n", []
    monkeypatch.setattr(svc, "collect_inbox_context", inbox)
    state.history = [typed("user", "hi"), typed("assistant", "see @reply.txt"),
                     spoken("c1", 0, "assistant", text="open @spoken.txt")]
    state.delta = state.history[2:]

    def go(resumed, **kw):
        state.cached = CACHED if resumed else None
        asyncio.run(svc.portal_chat(AGENT, TYPED, ALICE, session_id=SESSION,
                                    reply_context="[Replying to] see @quoted.txt\n\n", **kw))
        return state.recorder.calls[0]["message"]
    return go


@pytest.mark.parametrize("resumed, lines", [
    (True, ["spoken", "ask", "file", "quoted"]),
    (False, ["reply", "spoken", "ask", "file", "quoted"]),
])
def test_the_lines_around_the_message_are_plain_and_the_typed_text_is_not_touched(send, resumed, lines):
    sent = send(resumed)
    for name in lines:
        assert f" \\@{name}.txt" in sent and f" @{name}.txt" not in sent, name
    assert sent.endswith(TYPED)


def test_a_voice_calls_wording_is_plain_too(send):
    assert send(True, voice_call_id="call-1").endswith("compare it with \\@typed.txt")


def test_the_senders_own_pass_changes_nothing_more(send):
    """A turn that may not use mentions gets the rule again at the sender."""
    from services.file_mentions import without_mentions

    sent = send(True, voice_call_id="call-1")
    assert without_mentions(sent) == sent
