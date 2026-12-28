"""abilityai/trinity-enterprise#1688 — a Slack channel turn is not one-to-one.

A channel message carries `is_dm` False and never `is_group`, so three places in
the router that asked only `is_group` took it for a private conversation: the
writer's saved memory went into a turn the whole thread reads, the turn was
recorded as addressed to them alone, and it counted toward their memory.
"""
from __future__ import annotations

import asyncio
import secrets
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
for _p in (str(_BACKEND), str(Path(__file__).resolve().parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _slack_world import SlackWorld  # noqa: E402
from db_harness import db_backend, scalar  # noqa: E402,F401

pytestmark = pytest.mark.unit

AGENT, PERSON, SECRET = "zq1688-agent", "zq1688-person@example.com", "prefers the blue folder"


@pytest.fixture
def slack(db_backend, monkeypatch):
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", secrets.token_hex(32))
    from database import db
    from db_models import UserCreate

    db.create_user(UserCreate(username="zq1688-owner", role="creator", email="zq1688-owner@example.com"))
    db.register_agent_owner(AGENT, "zq1688-owner")
    db.share_agent(AGENT, "zq1688-owner", PERSON)
    db.get_or_create_public_user_memory(AGENT, PERSON)
    assert db.update_public_user_memory_conversation_summary(AGENT, PERSON, SECRET)
    world = SlackWorld(monkeypatch, db, AGENT)
    world.http.profiles["U1"] = PERSON
    return world


def _count():
    return scalar("SELECT message_count FROM public_user_memory WHERE user_email=:e", e=PERSON)


def _recorded_for(turn):
    return scalar("SELECT source_channel_client FROM schedule_executions WHERE id=:i", i=turn.id)


def _memory_reason(turn):
    from database import db
    from services import memory_subject
    return memory_subject.resolve(db.get_execution(turn.id)).reason


def test_a_channel_message_uses_nobodys_memory(slack):
    before = _count()
    turn, _ = slack.send("<@UBOT> hello", user="U1", dm=False)
    assert _memory_reason(turn) == "channel_not_one_to_one"
    assert SECRET not in (turn.kw.get("system_prompt") or "")
    assert not _recorded_for(turn)
    assert _count() == before


def test_a_reply_in_a_channel_thread_uses_nobodys_memory(slack):
    slack.send("<@UBOT> hello", user="U1", dm=False, ts="1700.1")
    before = _count()
    raw = slack.event("and now", user="U1", dm=False, thread="1700.1")
    raw["event"].update(type="message", channel_type="channel")
    asyncio.run(slack.deliver(raw))
    turn = slack.turns[-1]
    assert len(slack.turns) == 2
    assert SECRET not in (turn.kw.get("system_prompt") or "")
    assert not _recorded_for(turn)
    assert _count() == before


def test_a_direct_message_still_uses_the_persons_memory(slack):
    before = _count()
    turn, _ = slack.send("hello", user="U1")
    assert SECRET in turn.kw["system_prompt"]
    assert _recorded_for(turn) == PERSON
    assert _memory_reason(turn) == "channel_one_to_one"
    assert _count() == before + 1


def test_the_channel_writer_is_still_named_on_the_run(slack):
    """Only the one-to-one meaning goes; who wrote stays on the row."""
    turn, _ = slack.send("<@UBOT> hello", user="U1", dm=False)
    assert scalar("SELECT source_user_email FROM schedule_executions WHERE id=:i", i=turn.id) == PERSON


@pytest.mark.parametrize("metadata,is_group,expected", [
    ({"is_dm": True}, False, True),
    ({"is_dm": False}, False, False),
    ({}, False, True),       # a Telegram or WhatsApp direct chat says nothing about is_dm
    ({}, True, False),       # a Telegram group
])
def test_one_to_one_on_every_channel_shape(metadata, is_group, expected):
    from adapters.message_router import _is_one_to_one
    assert _is_one_to_one(SimpleNamespace(metadata=metadata), is_group) is expected
