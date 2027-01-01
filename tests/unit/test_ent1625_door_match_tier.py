"""abilityai/trinity-enterprise#1625 — a verified email on a channel, a public
link or a keyless MCP connection is rated as the matching account.

A Telegram or WhatsApp sender, a public-link visitor and a keyless MCP caller
carry no `source_user_id`, so `turn_tier_service.turn_actor` rated every
one of them a visitor, whatever address the door had verified. Each door now
decides the match at dispatch, right after its own access gate, and records the
matched account on the row (`schedule_executions.source_matched_user_id`); the
row is then rated as that account by the normal rules: the owner and an admin
are `owner`, a shared person is a shared `person`. Anything unverified,
multi-party or unmatched stays a visitor, and so does a Slack sender known by
the profile address only: that is the Slack workspace's word, not a code the
platform sent (a redeemed one matches, abilityai/trinity-enterprise#1688).

Every test drives the real door: the channel router's `_handle_message_inner`
with the real Slack, Telegram and WhatsApp adapters' identity code, the public
router's verify + chat routes over HTTP, and the inline MCP auth chat route.
The dispatch is replaced by a writer that records the RUNNING row from the
keywords the door handed it (`TaskExecutionFields` by name, as `execute_task`
does); the row is then rated by the real `turn_actor`, by id and from the
ledger. `execute_task`'s own pass-through is pinned separately below.
"""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import os
import secrets
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from db_harness import db_backend, run as _hrun, scalar as _hscalar  # noqa: E402,F401

# Imported at collection: a later-collected file installs a stub `routers.auth`
# when none is loaded yet, and `routers.public` imports from it. If an
# earlier-collected file already left that stub (it has no `__file__`), the
# imports wait, and `_real_routers_auth` loads the real module for each test.
_AUTH = sys.modules.get("routers.auth")
if _AUTH is None or getattr(_AUTH, "__file__", None):
    import routers.mcp_auth  # noqa: E402,F401
    import routers.public  # noqa: E402,F401

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _real_routers_auth(monkeypatch):
    """The real `routers.auth` for this test when a stub holds the slot; the
    stub and the package attribute are put back at teardown."""
    if not getattr(sys.modules.get("routers.auth"), "__file__", None):
        import importlib
        import module_split_guard
        module_split_guard.evict(monkeypatch, "routers.auth")
        importlib.import_module("routers.auth")

AGENT = "zq1625-agent"
OWNER, OWNER_EMAIL = "zq1625-owner", "zq1625-owner@example.com"
ADMIN, ADMIN_EMAIL = "zq1625-admin", "zq1625-admin@example.com"
MATE, MATE_EMAIL = "zq1625-mate", "zq1625-mate@example.com"
STRANGER, STRANGER_EMAIL = "zq1625-stranger", "zq1625-stranger@example.com"
SEATED, SEATED_EMAIL = "zq1625-seated", "zq1625-seated@example.com"
SUSPENDED, SUSPENDED_EMAIL = "zq1625-suspended", "zq1625-suspended@example.com"
# Shared, but no account holds the address.
PENDING_EMAIL = "zq1625-pending@example.com"

OWNER_TIER = ("owner", None, None)
VISITOR = ("share", "visitor", None)

# Telegram user ids / WhatsApp numbers bound by `/login` to each address.
TG = {OWNER: "2001", ADMIN: "2002", MATE: "2003", STRANGER: "2004", SEATED: "2005",
      SUSPENDED: "2006", "pending": "2007", "padded": "2008"}
WA = {k: f"whatsapp:+1555000{v}" for k, v in TG.items()}
EMAIL = {OWNER: OWNER_EMAIL, ADMIN: ADMIN_EMAIL, MATE: MATE_EMAIL, STRANGER: STRANGER_EMAIL,
         SEATED: SEATED_EMAIL, SUSPENDED: SUSPENDED_EMAIL, "pending": PENDING_EMAIL,
         # The chat link may hold the address as `/login` stored it.
         "padded": "  ZQ1625-Owner@Example.COM "}


def _tts():
    from services import turn_tier_service
    return turn_tier_service


def _seat_provider(seated_ids):
    """Register a stand-in for the private seat answer, if the seam exists."""
    register = getattr(_tts(), "register_person_match_provider", None)
    if register is not None:
        register(lambda db, user_id, agent: user_id in seated_ids and agent == AGENT)


@pytest.fixture
def world(db_backend, monkeypatch):
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", secrets.token_hex(32))
    from database import db
    from db_models import UserCreate

    for username, role in ((OWNER, "creator"), (ADMIN, "admin"), (MATE, "user"),
                           (STRANGER, "user"), (SEATED, "user"), (SUSPENDED, "user")):
        db.create_user(UserCreate(username=username, role=role, email=EMAIL[username]))
    db.register_agent_owner(AGENT, OWNER)
    db.share_agent(AGENT, OWNER, MATE_EMAIL)
    db.share_agent(AGENT, OWNER, SUSPENDED_EMAIL)
    db.share_agent(AGENT, OWNER, PENDING_EMAIL)
    # open_access: a stranger and a seated person reach the dispatch, so the
    # match (not the gate) is what is tested for them.
    db.set_access_policy(AGENT, require_email=False, open_access=True)

    db.create_telegram_binding(agent_name=AGENT, bot_token="tok-fake", bot_id="111")
    tg = db.get_telegram_binding(AGENT)["id"]
    db.create_whatsapp_binding(agent_name=AGENT, account_sid="AC" + "x" * 32, auth_token="tok-fake",
                               from_number="whatsapp:+15551230000")
    wa = db.get_whatsapp_binding(AGENT)["id"]
    for who, sender in TG.items():
        db.set_telegram_verified_email(tg, sender, EMAIL[who])
        db.set_whatsapp_verified_email(wa, WA[who], EMAIL[who])
    if "padded" in TG:
        # set_*_verified_email lower-cases only; keep the stray spaces.
        _hrun("UPDATE telegram_chat_links SET verified_email=:e WHERE telegram_user_id=:u",
              e=EMAIL["padded"].lower(), u=TG["padded"])

    ids = {u: db.get_user_by_username(u)["id"] for u in (OWNER, ADMIN, MATE, STRANGER, SEATED, SUSPENDED)}
    T = _tts()
    getattr(T, "clear_person_match_providers", lambda: None)()
    T.clear_person_tier_providers()
    yield SimpleNamespace(db=db, ids=ids, tg=tg, wa=wa)
    getattr(T, "clear_person_match_providers", lambda: None)()
    T.clear_person_tier_providers()


def _suspend(username):
    _hrun("UPDATE users SET suspended_at='2026-12-01T00:00:00Z' WHERE username=:u", u=username)


class _Dispatch:
    """Stands in for `dispatch_and_await_terminal`: records the RUNNING row
    from the keywords the door passed, by `TaskExecutionFields` field name, the
    way `execute_task` writes it."""

    def __init__(self):
        self.calls, self.ids = [], []
        self.fail = None

    async def __call__(self, *, agent_name, message, triggered_by, service=None,
                       wait_timeout=None, claim_budget=None, caller_waiting=False, **kw):
        from database import db
        from db.write_params import TaskExecutionFields

        self.calls.append(dict(kw, triggered_by=triggered_by, agent_name=agent_name))
        execution_id = kw.get("execution_id")
        if not execution_id:
            names = {f.name for f in dataclasses.fields(TaskExecutionFields)}
            execution_id = db.create_task_execution(
                agent_name=agent_name, message=message, triggered_by=triggered_by,
                fields=TaskExecutionFields(**{k: v for k, v in kw.items() if k in names}),
            ).id
        self.ids.append(execution_id)
        return SimpleNamespace(status="success", response="ok", error=None, cost=0.0,
                               execution_id=execution_id, context_used=None, context_max=None)


def _rated(world, execution_id):
    """`turn_actor` by id; the ledger row must rate the same, and `turn_person`
    must name the same person for a share turn."""
    T, db = _tts(), world.db
    by_id = T.turn_actor(db, AGENT, execution_id)
    ledger = [r for r in db.get_running_turn_attribution(AGENT) if r["id"] == execution_id]
    assert len(ledger) == 1
    assert T.turn_actor(db, AGENT, execution=ledger[0]) == by_id
    if by_id[0] == "share":
        assert T.turn_person(db, AGENT, ledger[0]) == by_id[2]
    return by_id


def _matched(execution_id):
    if not _has_column():
        return None
    return _hscalar("SELECT source_matched_user_id FROM schedule_executions WHERE id=:i", i=execution_id)


def _has_column():
    from db.tables import schedule_executions
    return "source_matched_user_id" in schedule_executions.c


# ---------------------------------------------------------------------------
# channels: the real router and the real adapters' identity code
# ---------------------------------------------------------------------------

_IO = ("enrich_message", "handle_verification", "record_inbound_activity", "indicate_processing",
       "indicate_done", "send_response", "on_response_sent", "prompt_auth", "prompt_group_auth",
       "note_untagged_seen", "group_context_enabled", "set_group_verified", "is_group_verified")


def _quiet(adapter, *, group_verified=False):
    for name in _IO:
        setattr(adapter, name, AsyncMock(return_value=None))
    adapter.handle_verification = AsyncMock(return_value=True)
    adapter.group_context_enabled = AsyncMock(return_value=False)
    adapter.is_group_verified = AsyncMock(return_value=group_verified)
    return adapter


@pytest.fixture
def channel(world, monkeypatch):
    import adapters.message_router as mr
    import services.task_execution_service as tes

    dispatch = _Dispatch()
    monkeypatch.setattr(tes, "dispatch_and_await_terminal", dispatch)
    monkeypatch.setattr(mr, "get_agent_container", lambda name: SimpleNamespace(status="running"))
    monkeypatch.setattr(mr, "_check_rate_limit", lambda *a, **k: True)
    monkeypatch.setattr(mr, "build_public_channel_caller_prompt", lambda *a, **k: None)
    monkeypatch.setattr(mr, "build_voice_capability_prompt", lambda *a, **k: None)
    monkeypatch.setattr(mr, "format_user_memory_block", lambda *a, **k: None)
    monkeypatch.setattr(mr.memory_service, "recall_for_turn", AsyncMock(return_value=[]))

    async def _resolve(self, adapter, message, channel):
        return AGENT, "bot-token"

    monkeypatch.setattr(mr.ChannelMessageRouter, "_resolve_agent_and_token", _resolve)
    monkeypatch.setattr(mr.ChannelMessageRouter, "_finalize_response", AsyncMock())
    monkeypatch.setattr(mr.ChannelMessageRouter, "_arm_progress_driver", lambda *a, **k: None)
    return dispatch


def _turn(dispatch, adapter, message):
    from adapters.message_router import ChannelMessageRouter

    before = len(dispatch.ids)
    asyncio.run(ChannelMessageRouter()._handle_message_inner(adapter, message))
    assert len(dispatch.ids) == before + 1, "the door did not dispatch the turn"
    return dispatch.ids[-1]


def _message(sender, *, channel_id, metadata, thread_id=None):
    from adapters.base import NormalizedMessage
    return NormalizedMessage(sender_id=sender, text="hello", channel_id=channel_id,
                             thread_id=thread_id, timestamp="1", metadata=metadata)


# -- Slack -------------------------------------------------------------------

TEAM = "T0FAKE1"


def _slack_user(email, **over):
    """A `users.info` user object for a full member of the connected workspace."""
    user = {"id": "U0FAKE1", "team_id": TEAM, "deleted": False, "is_bot": False,
            "is_restricted": False, "is_ultra_restricted": False, "is_email_confirmed": True,
            "profile": {"email": email}}
    user.update(over)
    return user


def _slack(monkeypatch, user, ok=True):
    from adapters.slack_adapter import SlackAdapter
    from services.slack_service import slack_service

    class _Resp:
        def json(self):
            return {"ok": ok, "user": user} if ok else {"ok": False, "error": "user_not_found"}

    class _Client:
        async def get(self, url, headers=None, params=None):
            assert url.endswith("/users.info")
            return _Resp()

    monkeypatch.setattr(slack_service, "_client", _Client())
    adapter = _quiet(SlackAdapter())
    adapter.get_bot_token = lambda message: "xoxb-fake"
    return adapter


def _slack_dm(team=TEAM):
    return _message("U0FAKE1", channel_id="D0FAKE1", metadata={"team_id": team, "is_dm": True})


@pytest.mark.parametrize("who", [OWNER, ADMIN, MATE])
def test_slack_dm_with_only_a_profile_address_stays_a_visitor(world, channel, monkeypatch, who):
    """The address `users.info` reports for a confirmed full member of the
    connected workspace still lets the sender in, but it is the workspace's
    word, not a code the platform sent, so the turn is never rated as the
    account it names, not even the owner's or an admin's."""
    adapter = _slack(monkeypatch, _slack_user(EMAIL[who]))
    eid = _turn(channel, adapter, _slack_dm())
    # The real identity path resolved the address (so the visitor below is the
    # rule, not a profile that failed to read).
    assert channel.calls[-1]["source_channel_client"] == EMAIL[who].lower()
    assert _rated(world, eid) == VISITOR
    assert not _matched(eid)


@pytest.mark.parametrize("who,expected", [
    (OWNER, lambda w: OWNER_TIER),
    (ADMIN, lambda w: OWNER_TIER),
    (MATE, lambda w: ("share", "person", w.ids[MATE])),
    (STRANGER, lambda w: VISITOR),
])
def test_slack_dm_of_a_sender_who_redeemed_a_code_is_rated_as_the_account(world, channel, monkeypatch, who, expected):
    """abilityai/trinity-enterprise#1688: the sign-in decides, whatever the profile says."""
    world.db.set_slack_sign_in(TEAM, "U0FAKE1", EMAIL[who])
    eid = _turn(channel, _slack(monkeypatch, _slack_user(STRANGER_EMAIL)), _slack_dm())
    assert _rated(world, eid) == expected(world)


# -- Telegram ----------------------------------------------------------------

def _telegram():
    from adapters.telegram_adapter import TelegramAdapter
    return _quiet(TelegramAdapter())


def _tg_dm(sender, chat_type="private"):
    return _message(sender, channel_id=sender, metadata={"agent_name": AGENT, "chat_type": chat_type})


@pytest.mark.parametrize("who,expected", [
    (OWNER, lambda w: OWNER_TIER),
    (ADMIN, lambda w: OWNER_TIER),
    (MATE, lambda w: ("share", "person", w.ids[MATE])),
    (STRANGER, lambda w: VISITOR),
    ("pending", lambda w: VISITOR),
    ("padded", lambda w: OWNER_TIER),
])
def test_telegram_dm_with_a_code_verified_link_is_rated_as_the_account(world, channel, who, expected):
    eid = _turn(channel, _telegram(), _tg_dm(TG[who]))
    assert _rated(world, eid) == expected(world)


def test_telegram_dm_with_no_verified_link_is_a_visitor(world, channel):
    eid = _turn(channel, _telegram(), _tg_dm("2999"))
    assert _rated(world, eid) == VISITOR


@pytest.mark.parametrize("chat_type", ["channel", None])
def test_telegram_a_chat_that_is_not_private_never_matches(world, channel, chat_type):
    eid = _turn(channel, _telegram(), _tg_dm(TG[OWNER], chat_type=chat_type))
    assert _rated(world, eid) == VISITOR


@pytest.mark.parametrize("mode", ["none", "any_verified"])
def test_telegram_group_never_matches_even_the_owner_who_unlocked_it(world, channel, mode):
    world.db.set_access_policy(AGENT, require_email=False, open_access=True, group_auth_mode=mode)
    message = _message(TG[OWNER], channel_id="-1001",
                       metadata={"agent_name": AGENT, "is_group": True, "chat_type": "supergroup"})
    eid = _turn(channel, _telegram(), message)          # the unlocking message
    assert _rated(world, eid) == VISITOR
    later = _message(TG[MATE], channel_id="-1001",
                     metadata={"agent_name": AGENT, "is_group": True, "chat_type": "supergroup"})
    adapter = _telegram()
    adapter.is_group_verified = AsyncMock(return_value=True)
    eid2 = _turn(channel, adapter, later)
    assert _rated(world, eid2) == VISITOR


# -- WhatsApp ----------------------------------------------------------------

def _whatsapp():
    from adapters.whatsapp_adapter import WhatsAppAdapter
    return _quiet(WhatsAppAdapter())


@pytest.mark.parametrize("who,expected", [
    (OWNER, lambda w: OWNER_TIER),
    (ADMIN, lambda w: OWNER_TIER),
    (MATE, lambda w: ("share", "person", w.ids[MATE])),
    (STRANGER, lambda w: VISITOR),
    ("pending", lambda w: VISITOR),
])
def test_whatsapp_dm_with_a_code_verified_link_is_rated_as_the_account(world, channel, who, expected):
    message = _message(WA[who], channel_id=WA[who], metadata={"agent_name": AGENT})
    eid = _turn(channel, _whatsapp(), message)
    assert _rated(world, eid) == expected(world)


# -- shared to every channel -------------------------------------------------

@pytest.mark.parametrize("door", ["telegram", "whatsapp"])
def test_channel_seated_person_is_matched_only_through_the_seat_answer(world, channel, door):
    def turn():
        if door == "telegram":
            return _turn(channel, _telegram(), _tg_dm(TG[SEATED]))
        return _turn(channel, _whatsapp(), _message(WA[SEATED], channel_id=WA[SEATED],
                                                     metadata={"agent_name": AGENT}))
    assert _rated(world, turn()) == VISITOR             # no seat answer: unmatched
    _seat_provider({world.ids[SEATED]})
    assert _rated(world, turn()) == ("share", "person", world.ids[SEATED])


def test_channel_a_seat_answer_that_raises_matches_nobody(world, channel):
    register = getattr(_tts(), "register_person_match_provider", None)
    assert register is not None, "the seat seam is missing"

    def boom(db, user_id, agent):
        raise RuntimeError("seat store down")

    register(boom)
    eid = _turn(channel, _telegram(), _tg_dm(TG[SEATED]))
    assert _rated(world, eid) == VISITOR


def test_channel_a_seat_answer_that_is_merely_truthy_matches_nobody(world, channel):
    register = getattr(_tts(), "register_person_match_provider", None)
    assert register is not None, "the seat seam is missing"
    register(lambda db, user_id, agent: "yes")
    eid = _turn(channel, _telegram(), _tg_dm(TG[SEATED]))
    assert _rated(world, eid) == VISITOR


def test_channel_suspended_shared_account_is_refused_at_the_gate_as_before(world, channel):
    _suspend(SUSPENDED)
    from adapters.message_router import ChannelMessageRouter
    asyncio.run(ChannelMessageRouter()._handle_message_inner(_telegram(), _tg_dm(TG[SUSPENDED])))
    assert channel.ids == []


def test_channel_a_lookup_that_fails_at_dispatch_refuses_the_turn(world, channel, monkeypatch):
    """Neither "visitor" (who may hold the shell) nor "matched" is safe when
    the account cannot be read: nothing runs and the sender gets the failure
    line."""
    import adapters.message_router as mr
    T = _tts()
    assert hasattr(T, "door_match"), "no dispatch-time match"
    # The gate reads accounts through its own helpers; the match reads the
    # account itself, after the gate.
    def down(email):
        raise RuntimeError("db down")

    monkeypatch.setattr(mr.db, "get_user_by_email", down)
    adapter = _telegram()
    from adapters.message_router import ChannelMessageRouter
    asyncio.run(ChannelMessageRouter()._handle_message_inner(adapter, _tg_dm(TG[MATE])))
    assert channel.ids == []
    adapter.send_response.assert_awaited()


# ---------------------------------------------------------------------------
# public link: the real verify and chat routes over HTTP
# ---------------------------------------------------------------------------

@pytest.fixture
def public(world, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import routers.public as pub
    import services.public_chat_service as pcs
    import services.task_execution_service as tes

    dispatch = _Dispatch()
    monkeypatch.setattr(tes, "dispatch_and_await_terminal", dispatch)
    codes = {}

    async def _send(email, code, agent_name=None):
        codes[email] = code
        return True

    monkeypatch.setattr(pub.email_service, "send_verification_code", _send)
    monkeypatch.setattr(pub, "check_public_link_rate_limit", lambda ip: None)
    monkeypatch.setattr(pub, "check_login_rate_limit", lambda *a, **k: None)
    monkeypatch.setattr(pub, "record_login_attempt", lambda *a, **k: None)
    monkeypatch.setattr(pub, "_get_client_ip", lambda request: "203.0.113.9")
    monkeypatch.setattr(pub.login_policy_gate, "email_code_allowed", lambda: True)
    monkeypatch.setattr(pub.login_policy_gate, "email_code_allowed_for", lambda email: True)
    monkeypatch.setattr(pcs, "get_agent_container", lambda name: SimpleNamespace(status="running"))
    monkeypatch.setattr(pcs.memory_service, "recall_for_turn", AsyncMock(return_value=[]))
    background = []

    async def _background(**kwargs):
        background.append(kwargs)

    monkeypatch.setattr(pcs, "_execute_public_chat_background", _background)
    world.db.set_access_policy(AGENT, require_email=True, open_access=True)
    link = world.db.create_public_link(AGENT, OWNER)
    app = FastAPI()
    app.include_router(pub.router)
    return SimpleNamespace(http=TestClient(app), token=link["token"], codes=codes,
                           dispatch=dispatch, background=background)


def _session(public, email, confirm_as=None):
    r = public.http.post("/api/public/verify/request", json={"token": public.token, "email": email})
    assert r.status_code == 200, r.text
    r = public.http.post("/api/public/verify/confirm", json={
        "token": public.token, "email": confirm_as or email, "code": public.codes[email]})
    assert r.status_code == 200 and r.json()["verified"], r.text
    return r.json()["session_token"]


def _public_chat(public, session_token=None, async_mode=False, **extra):
    body = {"message": "hello", "async_mode": async_mode, **extra}
    if session_token:
        body["session_token"] = session_token
    return public.http.post(f"/api/public/chat/{public.token}", json=body)


def _public_turn(public, email, async_mode=False):
    r = _public_chat(public, _session(public, email), async_mode=async_mode)
    assert r.status_code == 200, r.text
    if async_mode:
        return r.json()["execution_id"]
    return public.dispatch.ids[-1]


@pytest.mark.parametrize("async_mode", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize("who,expected", [
    (OWNER, lambda w: OWNER_TIER),
    (ADMIN, lambda w: OWNER_TIER),
    (MATE, lambda w: ("share", "person", w.ids[MATE])),
    (STRANGER, lambda w: VISITOR),
    ("pending", lambda w: VISITOR),
])
def test_public_link_confirmed_session_is_rated_as_the_account(world, public, who, expected, async_mode):
    eid = _public_turn(public, EMAIL[who], async_mode=async_mode)
    assert _rated(world, eid) == expected(world)


def test_public_link_async_background_dispatch_carries_the_match(world, public):
    """The async row is written by the route; the background turn's dispatch
    carries the same match, so a gated request freezes it."""
    _public_turn(public, OWNER_EMAIL, async_mode=True)
    assert public.background[-1].get("source_matched_user_id") == world.ids[OWNER]


def test_public_link_async_background_turn_hands_the_match_to_its_dispatch(world, monkeypatch):
    """The real background coroutine: its dispatch (the one a skill gate
    freezes for an approved replay) carries the match the route decided."""
    import services.public_chat_service as pcs
    import services.task_execution_service as tes
    seen = {}

    async def _dispatch(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(status="failed", response=None, error="stub", cost=0.0,
                               execution_id=kwargs.get("execution_id"))

    monkeypatch.setattr(tes, "dispatch_and_await_terminal", _dispatch)
    asyncio.run(pcs._execute_public_chat_background(
        agent_name=AGENT, context_prompt="hello", source_email=OWNER_EMAIL, execution_id="e-bg",
        chat_session_id="s-bg", session_identifier=OWNER_EMAIL, identifier_type="email",
        verified_email=OWNER_EMAIL, request_text="hello",
        source_matched_user_id=world.ids[OWNER]))
    assert seen.get("source_matched_user_id") == world.ids[OWNER]


def test_public_link_oddly_cased_address_matches_the_one_account(world, public):
    eid = _public_turn(public, "ZQ1625-Owner@Example.COM")
    assert _rated(world, eid) == OWNER_TIER


def test_public_link_a_code_requested_but_never_confirmed_runs_nothing(world, public):
    r = public.http.post("/api/public/verify/request", json={"token": public.token, "email": OWNER_EMAIL})
    assert r.status_code == 200
    assert _public_chat(public).status_code == 401
    assert _public_chat(public, "not-a-session").status_code == 401
    assert public.dispatch.ids == []


def test_public_link_a_session_for_one_address_cannot_claim_another(world, public):
    tok = _session(public, STRANGER_EMAIL)
    r = _public_chat(public, tok, email=OWNER_EMAIL, source_matched_user_id=world.ids[OWNER],
                     source_user_id=world.ids[OWNER])
    assert r.status_code == 200, r.text
    assert _rated(world, public.dispatch.ids[-1]) == VISITOR


def test_public_link_without_an_email_requirement_is_a_visitor(world, public):
    world.db.set_access_policy(AGENT, require_email=False, open_access=True)
    r = _public_chat(public)
    assert r.status_code == 200, r.text
    assert _rated(world, public.dispatch.ids[-1]) == VISITOR


def test_public_link_seated_person_is_matched_only_through_the_seat_answer(world, public):
    assert _rated(world, _public_turn(public, SEATED_EMAIL)) == VISITOR
    _seat_provider({world.ids[SEATED]})
    assert _rated(world, _public_turn(public, SEATED_EMAIL)) == ("share", "person", world.ids[SEATED])


@pytest.mark.parametrize("who", [SUSPENDED, ADMIN, OWNER])
def test_public_link_suspended_account_is_refused_before_the_match(world, public, who):
    """trinity#5226: the door reads the account's suspension itself, on every
    request that carries a session, so a session minted before the suspension
    reaches neither the dispatch nor the match (the match's own refusal is
    pinned by `test_door_match_refuses_a_suspended_admin`)."""
    tok = _session(public, EMAIL[who])
    _suspend(who)
    r = _public_chat(public, tok)
    assert r.status_code == 401, r.text
    assert public.dispatch.ids == []


def test_public_link_a_lookup_that_fails_at_dispatch_refuses_the_turn(world, public, monkeypatch):
    import services.public_chat_service as pcs
    assert hasattr(_tts(), "door_match"), "no dispatch-time match"
    tok = _session(public, MATE_EMAIL)
    def down(email):
        raise RuntimeError("db down")

    monkeypatch.setattr(pcs.db, "get_user_by_email", down)
    r = _public_chat(public, tok)
    assert r.status_code == 503
    assert public.dispatch.ids == []


# ---------------------------------------------------------------------------
# keyless MCP (inline email auth): the real internal chat route
# ---------------------------------------------------------------------------

_SECRET = "unit-internal-secret"


@pytest.fixture
def mcp(world, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    import config
    import services.task_execution_service as tes

    monkeypatch.setenv("INTERNAL_API_SECRET", _SECRET)
    monkeypatch.setattr(config, "MCP_INLINE_AUTH_ENABLED", True)
    from routers.mcp_auth import router

    dispatch = _Dispatch()
    monkeypatch.setattr(tes, "dispatch_and_await_terminal", dispatch)
    world.db.upsert_connector_config(AGENT, enabled=True)
    app = FastAPI()
    app.include_router(router)
    return SimpleNamespace(http=TestClient(app), dispatch=dispatch)


def _mcp_chat(mcp, email, **extra):
    return mcp.http.post("/api/internal/mcp-auth/chat", headers={"X-Internal-Secret": _SECRET},
                         json={"email": email, "agent": AGENT, "message": "hello", **extra})


@pytest.mark.parametrize("who,expected", [
    (OWNER, lambda w: OWNER_TIER),
    (ADMIN, lambda w: OWNER_TIER),
    (MATE, lambda w: ("share", "person", w.ids[MATE])),
])
def test_keyless_mcp_caller_is_rated_as_the_account(world, mcp, who, expected):
    r = _mcp_chat(mcp, EMAIL[who])
    assert r.status_code == 200, r.text
    assert _rated(world, r.json()["execution_id"]) == expected(world)


def test_keyless_mcp_padded_address_matches_the_one_account(world, mcp):
    r = _mcp_chat(mcp, "  ZQ1625-Admin@Example.COM ")
    assert r.status_code == 200, r.text
    assert _rated(world, r.json()["execution_id"]) == OWNER_TIER


def test_keyless_mcp_body_cannot_name_the_account(world, mcp):
    r = _mcp_chat(mcp, MATE_EMAIL, source_matched_user_id=world.ids[OWNER],
                  source_user_id=world.ids[OWNER], triggered_by="schedule")
    assert r.status_code == 200, r.text
    assert _rated(world, r.json()["execution_id"]) == ("share", "person", world.ids[MATE])


@pytest.mark.parametrize("who", [STRANGER, SEATED, SUSPENDED])
def test_keyless_mcp_gate_is_unchanged_no_access_runs_nothing(world, mcp, who):
    if who == SUSPENDED:
        _suspend(SUSPENDED)
    _seat_provider({world.ids[SEATED]})
    assert _mcp_chat(mcp, EMAIL[who]).status_code == 403
    assert mcp.dispatch.ids == []


def test_keyless_mcp_a_lookup_that_fails_at_dispatch_refuses_the_turn(world, mcp, monkeypatch):
    import services.mcp_auth_service as svc
    assert hasattr(_tts(), "door_match"), "no dispatch-time match"
    def down(email):
        raise RuntimeError("db down")

    monkeypatch.setattr(svc.db, "get_user_by_email", down)
    assert _mcp_chat(mcp, MATE_EMAIL).status_code == 502
    assert mcp.dispatch.ids == []


# ---------------------------------------------------------------------------
# a sign-in code redeemed on a door is charged to the address's attempt budget
# ---------------------------------------------------------------------------
# A matched owner or admin gets the owner tier, so the code a door redeems is
# an owner sign-in. Telegram and WhatsApp `/login <code>` and the public-link
# confirm charge the same per-address budget as the web sign-in
# (`routers.auth`, LOGIN_ACCOUNT_LIMIT failures per window), the way keyless
# MCP already does; a success clears it, as a web sign-in success does.

WEB_IP = "198.51.100.7"
_SENDER = {"telegram": "2999901", "whatsapp": "whatsapp:+15559990001"}
_LOCKED_REPLY = "Too many attempts. Try again in a few minutes."


@pytest.fixture
def limits(world, monkeypatch):
    """The real login limiter, on an in-memory Redis."""
    import fakeredis
    import routers.auth as ra
    from services import login_policy_gate

    r = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(ra, "_redis_client", r, raising=False)
    monkeypatch.setattr(ra, "get_redis_client", lambda: r)
    monkeypatch.setattr(login_policy_gate, "email_code_allowed_for", lambda email: True)
    return SimpleNamespace(ra=ra, redis=r, limit=ra.LOGIN_ACCOUNT_LIMIT,
                           spent=lambda email: r.get(ra._account_key(email)))


def _web_sign_in_locked(limits, email):
    """Whether the web sign-in for `email` is refused by the shared budget."""
    from fastapi import HTTPException
    try:
        limits.ra.check_login_rate_limit(WEB_IP, account=email)
    except HTTPException as exc:
        return exc.status_code == 429
    return False


def _wrong(code, n):
    """`n` six-digit codes that are not `code`."""
    out, guess = [], int(code)
    while len(out) < n:
        guess = (guess + 1) % 1000000
        out.append(f"{guess:06d}")
    return out


class _ChannelLogin:
    """`/login <code>` from one sender, through the adapter's real handler."""

    def __init__(self, world, door):
        import adapters.telegram_adapter as ta
        import adapters.whatsapp_adapter as wa
        self.world, self.door, self.sender = world, door, _SENDER[door]
        self.mod = ta if door == "telegram" else wa
        self.binding = world.tg if door == "telegram" else world.wa

    def ask_for(self, email):
        """What `/login <email>` leaves behind, and the code mailed to the address."""
        self.mod._set_pending_login(self.binding, self.sender, email)
        return self.world.db.create_login_code(email)["code"]

    def send(self, code):
        from adapters.base import NormalizedMessage
        adapter = self.mod.TelegramAdapter() if self.door == "telegram" else self.mod.WhatsAppAdapter()
        text = f"/login {code}"
        message = NormalizedMessage(sender_id=self.sender, text=text, channel_id=self.sender,
                                    thread_id=None, timestamp="1",
                                    metadata={"agent_name": AGENT, "chat_type": "private"})
        return asyncio.run(adapter._handle_login_command(message, text))

    def linked(self):
        get = (self.world.db.get_telegram_verified_email if self.door == "telegram"
               else self.world.db.get_whatsapp_verified_email)
        return get(self.binding, self.sender)

    def turn(self, channel):
        if self.door == "telegram":
            return _turn(channel, _telegram(), _tg_dm(self.sender))
        return _turn(channel, _whatsapp(), _message(self.sender, channel_id=self.sender,
                                                    metadata={"agent_name": AGENT}))


@pytest.mark.parametrize("door", ["telegram", "whatsapp"])
def test_channel_login_code_guesses_stop_at_the_address_budget(world, channel, limits, door):
    """Wrong codes until the budget is spent, then the RIGHT code: refused, the
    chat link is not written, and the sender's next message is a visitor's."""
    login = _ChannelLogin(world, door)
    code = login.ask_for(OWNER_EMAIL)
    for guess in _wrong(code, limits.limit):
        assert "Invalid or expired code" in login.send(guess)
    assert login.send(code) == _LOCKED_REPLY
    assert login.linked() is None
    assert _rated(world, login.turn(channel)) == VISITOR


@pytest.mark.parametrize("door", ["telegram", "whatsapp"])
def test_channel_wrong_codes_count_against_the_addresses_web_sign_in(world, limits, door):
    login = _ChannelLogin(world, door)
    code = login.ask_for(OWNER_EMAIL)
    assert not _web_sign_in_locked(limits, OWNER_EMAIL)
    for guess in _wrong(code, limits.limit):
        login.send(guess)
    assert _web_sign_in_locked(limits, OWNER_EMAIL)


@pytest.mark.parametrize("door", ["telegram", "whatsapp"])
def test_channel_right_code_within_the_budget_signs_in_and_clears_it(world, channel, limits, door):
    """Web sign-in failures and channel failures share one budget. A right code
    inside it signs in, and clears the budget as a web sign-in success does."""
    for _ in range(limits.limit - 2):
        limits.ra.record_login_attempt(WEB_IP, success=False, account=OWNER_EMAIL)
    login = _ChannelLogin(world, door)
    code = login.ask_for(OWNER_EMAIL)
    assert "Invalid or expired code" in login.send(_wrong(code, 1)[0])
    assert "Verified" in login.send(code)
    assert login.linked() == OWNER_EMAIL
    assert limits.spent(OWNER_EMAIL) is None
    assert _rated(world, login.turn(channel)) == OWNER_TIER


@pytest.fixture
def public_limits(public, limits, monkeypatch):
    """The public door with its real login limiter, and a new client address on
    every request (a caller rotating through an IPv6 range)."""
    import itertools
    import routers.public as pub

    addresses = (f"2001:db8::{n:x}" for n in itertools.count(1))
    monkeypatch.setattr(pub, "check_login_rate_limit", limits.ra.check_login_rate_limit)
    monkeypatch.setattr(pub, "record_login_attempt", limits.ra.record_login_attempt)
    monkeypatch.setattr(pub, "_get_client_ip", lambda request: next(addresses))
    return public


def _confirm(public, email, code):
    return public.http.post("/api/public/verify/confirm",
                            json={"token": public.token, "email": email, "code": code})


def _request_code(public, email):
    r = public.http.post("/api/public/verify/request", json={"token": public.token, "email": email})
    assert r.status_code == 200, r.text
    return public.codes[email]


def test_public_link_confirm_guesses_stop_at_the_address_budget_whatever_the_ip(world, public_limits, limits):
    """Every guess from a new client address, half of them with the address
    upper-cased: once the budget is spent the RIGHT code gets no session."""
    public = public_limits
    code = _request_code(public, OWNER_EMAIL)
    for i, guess in enumerate(_wrong(code, limits.limit)):
        r = _confirm(public, OWNER_EMAIL.upper() if i % 2 else OWNER_EMAIL, guess)
        assert r.status_code == 200 and r.json()["verified"] is False, r.text
    r = _confirm(public, OWNER_EMAIL, code)
    assert r.status_code == 429, r.text
    assert "session_token" not in r.text
    assert _public_chat(public).status_code == 401
    assert public.dispatch.ids == []
    assert _web_sign_in_locked(limits, OWNER_EMAIL)


def test_public_link_right_code_within_the_budget_signs_in_and_clears_it(world, public_limits, limits):
    public = public_limits
    for _ in range(limits.limit - 2):
        limits.ra.record_login_attempt(WEB_IP, success=False, account=MATE_EMAIL)
    code = _request_code(public, MATE_EMAIL)
    assert _confirm(public, MATE_EMAIL, _wrong(code, 1)[0]).json()["verified"] is False
    r = _confirm(public, MATE_EMAIL, code)
    assert r.status_code == 200 and r.json()["verified"], r.text
    assert limits.spent(MATE_EMAIL) is None
    r = _public_chat(public, r.json()["session_token"])
    assert r.status_code == 200, r.text
    assert _rated(world, public.dispatch.ids[-1]) == ("share", "person", world.ids[MATE])


# ---------------------------------------------------------------------------
# the rating of a matched row: live, never above the account, never a visitor
# ---------------------------------------------------------------------------

def _door_row(world, trigger, user, email, **fields):
    from db.write_params import TaskExecutionFields
    if _has_column():
        fields["source_matched_user_id"] = world.ids[user] if user else None
    return world.db.create_task_execution(
        agent_name=AGENT, message="m", triggered_by=trigger,
        fields=TaskExecutionFields(source_user_email=email, **fields)).id


@pytest.mark.parametrize("change,expected", [
    ("unshare", lambda w: ("share", "person", w.ids[MATE])),
    ("suspend", lambda w: ("share", "person", None)),
    ("delete", lambda w: ("share", "person", None)),
])
def test_a_matched_share_changed_mid_turn_never_becomes_a_visitor(world, change, expected):
    eid = _door_row(world, "telegram", MATE, MATE_EMAIL, source_channel="telegram")
    assert _rated(world, eid) == ("share", "person", world.ids[MATE])
    if change == "unshare":
        world.db.unshare_agent(AGENT, OWNER, MATE_EMAIL)
    elif change == "suspend":
        _suspend(MATE)
    else:
        _hrun("DELETE FROM users WHERE username=:u", u=MATE)
    assert _rated(world, eid) == expected(world)


def test_a_matched_admin_suspended_mid_turn_loses_owner_tier(world):
    eid = _door_row(world, "mcp", ADMIN, ADMIN_EMAIL)
    assert _rated(world, eid) == OWNER_TIER
    _suspend(ADMIN)
    assert _rated(world, eid) == ("share", "person", None)


def test_a_matched_admin_demoted_mid_turn_is_rated_by_the_live_role(world):
    eid = _door_row(world, "public", ADMIN, ADMIN_EMAIL)
    _hrun("UPDATE users SET role='user' WHERE username=:u", u=ADMIN)
    assert _rated(world, eid) == ("share", "person", world.ids[ADMIN])


@pytest.mark.parametrize("who", [OWNER, MATE])
def test_an_unreadable_account_at_rating_is_a_shared_person_with_nobody_behind_it(world, monkeypatch, who):
    """The matched account cannot be read when the turn is rated: a shared
    person with nobody behind it (no shell), never the owner and never a
    visitor, whom the visitor switch may give the shell."""
    eid = _door_row(world, "telegram", who, EMAIL[who], source_channel="telegram")
    ledger = [r for r in world.db.get_running_turn_attribution(AGENT) if r["id"] == eid]

    def down(_user_id):
        raise RuntimeError("db down")

    monkeypatch.setattr(world.db, "get_user_by_id", down)
    T = _tts()
    assert T.turn_actor(world.db, AGENT, eid) == ("share", "person", None)
    assert T.turn_actor(world.db, AGENT, execution=ledger[0]) == ("share", "person", None)


@pytest.mark.parametrize("trigger", ["chat", "agent", "fan_out", "self_task", "a2a", "paid", "schedule"])
def test_the_column_counts_only_on_a_door_trigger(world, trigger):
    """Defence in depth: an id on any other row's column is not read."""
    if not _has_column():
        pytest.fail("no source_matched_user_id column")
    eid = _door_row(world, trigger, OWNER, OWNER_EMAIL)
    expected = (OWNER_TIER if trigger == "schedule"
                else VISITOR if trigger in ("a2a", "paid") else ("share", "person", None))
    assert _rated(world, eid) == expected


def test_a_public_row_without_the_column_stays_a_visitor_whatever_its_email(world):
    """A Workspace feedback filing is `public` with a verified email and no
    `source_channel`: it carries no match, so it is rated as before."""
    eid = _door_row(world, "public", None, OWNER_EMAIL)
    assert _rated(world, eid) == VISITOR


def test_a_continuation_of_a_matched_owner_turn_rates_as_it(world):
    origin = _door_row(world, "telegram", OWNER, OWNER_EMAIL, source_channel="telegram")
    from db.write_params import TaskExecutionFields
    wake = world.db.create_task_execution(agent_name=AGENT, message="m", triggered_by="caller_wake",
                                          fields=TaskExecutionFields(continues_execution_id=origin)).id
    assert _rated(world, wake) == OWNER_TIER


@pytest.mark.parametrize("who,expected_child", [
    (MATE, lambda w: w.ids[MATE]),
    (OWNER, lambda w: w.ids[OWNER]),      # the owner's own: the agent's owner, as on the Workspace
    (ADMIN, lambda w: w.ids[OWNER]),
])
def test_a_child_turn_of_a_matched_turn_carries_that_person(world, who, expected_child):
    from models import User
    eid = _door_row(world, "slack", who, EMAIL[who], source_channel="slack")
    key = User(id=world.ids[OWNER], username=OWNER, email=OWNER_EMAIL, role="creator",
               agent_name=AGENT, mcp_scope="agent", mcp_key_id="k-1", mcp_key_name="agent-key")
    key._acting_execution_id = eid
    assert _tts().turn_origin_user_id(world.db, key) == expected_child(world)


def test_a_child_turn_of_a_visitor_turn_carries_nobody(world):
    from models import User
    eid = _door_row(world, "slack", None, OWNER_EMAIL, source_channel="slack")
    key = User(id=world.ids[OWNER], username=OWNER, email=OWNER_EMAIL, role="creator",
               agent_name=AGENT, mcp_scope="agent", mcp_key_id="k-1", mcp_key_name="agent-key")
    key._acting_execution_id = eid
    assert _tts().turn_origin_user_id(world.db, key) is None


@pytest.mark.parametrize("who,expected", [
    (MATE, lambda w: ("owner", "delegated", w.ids[MATE])),
    (None, lambda w: ("share", "person", None)),
])
def test_a_matched_persons_call_into_a_sibling_they_cannot_open_follows_the_delegation_rule(world, who, expected):
    """A matched shared person's door turn calls another agent of the same
    owner, one the person cannot open. The child carries the person, as a
    Workspace person's child does, so the existing delegation rule runs it at
    that agent's owner tier with the person named. A visitor's child carries
    nobody, and is a shared person with nobody behind it there."""
    from db.write_params import TaskExecutionFields
    from models import User
    T, callee = _tts(), "zq1625-callee"
    world.db.register_agent_owner(callee, OWNER)
    assert world.db.can_user_access_agent(MATE, callee) is False
    parent = _door_row(world, "telegram", who, EMAIL[who] if who else OWNER_EMAIL,
                       source_channel="telegram")
    key = User(id=world.ids[OWNER], username=OWNER, email=OWNER_EMAIL, role="creator",
               agent_name=AGENT, mcp_scope="agent", mcp_key_id="k-1", mcp_key_name="agent-key")
    key._acting_execution_id = parent
    child = world.db.create_task_execution(
        agent_name=callee, message="m", triggered_by="agent",
        fields=TaskExecutionFields(source_user_id=T.turn_origin_user_id(world.db, key),
                                   source_agent_name=AGENT)).id
    assert T.turn_actor(world.db, callee, child) == expected(world)


def test_overlap_a_matched_share_is_a_separate_person_and_a_matched_owner_is_none(world):
    T = _tts()
    _door_row(world, "public", None, "anonymous (203.0.113.9)")
    assert T.running_share_people(world.db, AGENT) == {None}
    _door_row(world, "telegram", MATE, MATE_EMAIL, source_channel="telegram")
    _door_row(world, "mcp", OWNER, OWNER_EMAIL)
    assert T.running_share_people(world.db, AGENT) == {None, world.ids[MATE]}


def test_turn_tier_answer_a_matched_share_has_no_shell_and_the_owner_has_it(world):
    T = _tts()
    mate = _door_row(world, "whatsapp", MATE, MATE_EMAIL, source_channel="whatsapp")
    owner = _door_row(world, "whatsapp", OWNER, OWNER_EMAIL, source_channel="whatsapp")
    assert T.turn_tier_answer(world.db, AGENT, mate)["shell"] is False
    assert T.turn_tier_answer(world.db, AGENT, mate)["kind"] == "person"
    assert T.turn_tier_answer(world.db, AGENT, owner)["shell"] is True
    assert T.turn_tier_answer(world.db, AGENT, owner)["tier"] == "owner"


# ---------------------------------------------------------------------------
# a chat link matches only while its /login is under 30 days old
# ---------------------------------------------------------------------------

_LINK = {"telegram": ("telegram_chat_links", "telegram_user_id", TG),
         "whatsapp": ("whatsapp_chat_links", "wa_user_phone", WA)}
_PEOPLE = [
    (OWNER, lambda w: OWNER_TIER),
    (ADMIN, lambda w: OWNER_TIER),
    (MATE, lambda w: ("share", "person", w.ids[MATE])),
]


def _ago(days, *, shape="z", seconds=0):
    """A time `days` (+ `seconds`) before now, written the way a row may hold it."""
    from datetime import datetime, timedelta, timezone
    t = datetime.now(timezone.utc) - timedelta(days=days, seconds=seconds)
    if shape == "z":
        return t.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    if shape == "offset":
        return t.isoformat()                          # ...+00:00
    if shape == "naive":
        return t.replace(tzinfo=None).isoformat()     # no zone: read as UTC
    raise ValueError(shape)


def _backdate_account(who, days=400):
    """The account signed up long before it linked a chat."""
    _hrun("UPDATE users SET created_at=:c WHERE username=:u", c=_ago(days), u=who)


def _set_link_verified_at(world, door, who, value):
    """Rewrite the chat link's `verified_at`; the account is made older than
    any link here (a test that needs it younger sets it afterwards)."""
    table, column, ids = _LINK[door]
    binding = world.tg if door == "telegram" else world.wa
    _hrun(f"UPDATE {table} SET verified_at=:v WHERE binding_id=:b AND {column}=:u",
          v=value, b=binding, u=ids[who])
    _backdate_account(who)


def _chat_turn(channel, door, who):
    if door == "telegram":
        return _turn(channel, _telegram(), _tg_dm(TG[who]))
    return _turn(channel, _whatsapp(), _message(WA[who], channel_id=WA[who],
                                                 metadata={"agent_name": AGENT}))


@pytest.mark.parametrize("door", ["telegram", "whatsapp"])
@pytest.mark.parametrize("who,expected", _PEOPLE)
def test_chat_link_verified_29_days_ago_still_matches(world, channel, door, who, expected):
    _set_link_verified_at(world, door, who, _ago(29))
    eid = _chat_turn(channel, door, who)
    assert _rated(world, eid) == expected(world)
    assert _matched(eid) == world.ids[who]


@pytest.mark.parametrize("door", ["telegram", "whatsapp"])
@pytest.mark.parametrize("who,expected", _PEOPLE)
def test_chat_link_verified_31_days_ago_is_a_visitor(world, channel, door, who, expected):
    _set_link_verified_at(world, door, who, _ago(31))
    eid = _chat_turn(channel, door, who)
    assert _rated(world, eid) == VISITOR
    assert not _matched(eid)


@pytest.mark.parametrize("door", ["telegram", "whatsapp"])
@pytest.mark.parametrize("who,expected", _PEOPLE)
def test_chat_link_verified_in_the_future_is_a_visitor(world, channel, door, who, expected):
    """A `verified_at` one day ahead matches nobody: no clock-skew allowance.
    The account is 400 days old, so it predates the link and only the
    future check stands between the link and a match (counted from a time
    ahead, the link would otherwise match for more than 30 days). The turn
    still runs, as a visitor's: it is not refused."""
    _set_link_verified_at(world, door, who, _ago(-1))
    eid = _chat_turn(channel, door, who)
    assert eid, "the turn was not dispatched"
    assert _rated(world, eid) == VISITOR
    assert not _matched(eid)


@pytest.mark.parametrize("door", ["telegram", "whatsapp"])
@pytest.mark.parametrize("who,expected", _PEOPLE)
def test_chat_link_with_no_verified_at_is_a_visitor(world, channel, door, who, expected):
    _set_link_verified_at(world, door, who, None)
    eid = _chat_turn(channel, door, who)
    assert _rated(world, eid) == VISITOR
    assert not _matched(eid)


@pytest.mark.parametrize("door", ["telegram", "whatsapp"])
@pytest.mark.parametrize("who,expected", _PEOPLE)
def test_chat_link_never_matches_an_account_created_after_it(world, channel, door, who, expected):
    """The link was proven before the account existed: whoever created the
    account later is not who redeemed the code."""
    _set_link_verified_at(world, door, who, _ago(2))
    _hrun("UPDATE users SET created_at=:c WHERE username=:u", c=_ago(1), u=who)
    eid = _chat_turn(channel, door, who)
    assert _rated(world, eid) == VISITOR
    assert not _matched(eid)


@pytest.mark.parametrize("door", ["telegram", "whatsapp"])
@pytest.mark.parametrize("who,expected", _PEOPLE)
def test_chat_link_a_fresh_login_renews_an_old_link(world, channel, limits, door, who, expected):
    """An old link is a visitor until the sender redeems a new code through the
    real `/login <code>` handler, which rewrites `verified_at`."""
    import adapters.telegram_adapter as ta
    import adapters.whatsapp_adapter as wa
    from adapters.base import NormalizedMessage

    _set_link_verified_at(world, door, who, _ago(45))
    assert _rated(world, _chat_turn(channel, door, who)) == VISITOR

    mod, binding, sender = ((ta, world.tg, TG[who]) if door == "telegram"
                            else (wa, world.wa, WA[who]))
    mod._set_pending_login(binding, sender, EMAIL[who])
    code = world.db.create_login_code(EMAIL[who])["code"]
    adapter = mod.TelegramAdapter() if door == "telegram" else mod.WhatsAppAdapter()
    text = f"/login {code}"
    message = NormalizedMessage(sender_id=sender, text=text, channel_id=sender, thread_id=None,
                                timestamp="1", metadata={"agent_name": AGENT, "chat_type": "private"})
    assert "Verified" in asyncio.run(adapter._handle_login_command(message, text))

    eid = _chat_turn(channel, door, who)
    assert _rated(world, eid) == expected(world)
    assert _matched(eid) == world.ids[who]


@pytest.mark.parametrize("door", ["telegram", "whatsapp"])
@pytest.mark.parametrize("value", ["not-a-time", "", "2026-13-45T99:99:99Z"])
def test_chat_link_an_unreadable_verified_at_is_a_visitor_not_a_refusal(world, channel, door, value):
    eid = _chat_turn(channel, door, OWNER)          # dispatched: not refused
    assert _rated(world, eid) == OWNER_TIER
    _set_link_verified_at(world, door, OWNER, value)
    eid = _chat_turn(channel, door, OWNER)
    assert _rated(world, eid) == VISITOR
    assert not _matched(eid)


@pytest.mark.parametrize("door", ["telegram", "whatsapp"])
def test_chat_link_an_unreadable_account_created_at_is_a_visitor(world, channel, door):
    _hrun("UPDATE users SET created_at=:c WHERE username=:u", c="not-a-time", u=OWNER)
    eid = _chat_turn(channel, door, OWNER)
    assert _rated(world, eid) == VISITOR
    assert not _matched(eid)


@pytest.mark.parametrize("door", ["telegram", "whatsapp"])
def test_chat_link_age_must_be_strictly_under_30_days(world, channel, door):
    """Exactly 30 days old (written before the turn, so older still when the
    turn is matched) is a visitor; a minute short of it still matches."""
    _set_link_verified_at(world, door, OWNER, _ago(30))
    assert _rated(world, _chat_turn(channel, door, OWNER)) == VISITOR
    _set_link_verified_at(world, door, OWNER, _ago(30, seconds=-60))
    assert _rated(world, _chat_turn(channel, door, OWNER)) == OWNER_TIER


@pytest.mark.parametrize("door", ["telegram", "whatsapp"])
@pytest.mark.parametrize("shape", ["naive", "offset", "z"])
def test_chat_link_verified_at_is_compared_as_a_time_whatever_its_shape(world, channel, door, shape):
    """A naive value is read as UTC and a `+00:00` value as itself, never
    compared as text."""
    _set_link_verified_at(world, door, ADMIN, _ago(29, shape=shape))
    assert _rated(world, _chat_turn(channel, door, ADMIN)) == OWNER_TIER
    _set_link_verified_at(world, door, ADMIN, _ago(31, shape=shape))
    assert _rated(world, _chat_turn(channel, door, ADMIN)) == VISITOR


@pytest.mark.parametrize("door", ["telegram", "whatsapp"])
def test_chat_link_the_account_created_time_is_compared_as_a_time(world, channel, door):
    """An account created the same instant the link was verified, written in
    another shape, is not "after" it."""
    from datetime import datetime, timedelta, timezone
    t = datetime.now(timezone.utc) - timedelta(days=3)
    _set_link_verified_at(world, door, MATE, t.strftime("%Y-%m-%dT%H:%M:%S.%fZ"))
    _hrun("UPDATE users SET created_at=:c WHERE username=:u",
          c=t.replace(tzinfo=None).isoformat(), u=MATE)
    assert _rated(world, _chat_turn(channel, door, MATE)) == ("share", "person", world.ids[MATE])


def _expire_the_owners_chat_links(world):
    """The owner's own chat links long expired, and the account years old."""
    for door in ("telegram", "whatsapp"):
        _set_link_verified_at(world, door, OWNER, _ago(400))
    _hrun("UPDATE users SET created_at=:c WHERE username=:u", c=_ago(900), u=OWNER)


def test_public_link_match_carries_no_chat_link_age(world, public):
    """A public link's proof is its session, not a chat link: still matched."""
    _expire_the_owners_chat_links(world)
    assert _rated(world, _public_turn(public, OWNER_EMAIL)) == OWNER_TIER


def test_keyless_mcp_match_carries_no_chat_link_age(world, mcp):
    """A keyless caller's proof is its connection, not a chat link: still matched."""
    _expire_the_owners_chat_links(world)
    r = _mcp_chat(mcp, OWNER_EMAIL)
    assert r.status_code == 200, r.text
    assert _rated(world, r.json()["execution_id"]) == OWNER_TIER


def test_door_match_on_the_chat_link_path_a_missing_verified_at_is_no_match(world):
    T = _tts()
    _backdate_account(OWNER)
    assert T.door_match(world.db, AGENT, OWNER_EMAIL) == world.ids[OWNER]
    assert T.door_match(world.db, AGENT, OWNER_EMAIL, link_verified_at=None) is None
    assert T.door_match(world.db, AGENT, OWNER_EMAIL, link_verified_at=_ago(1)) == world.ids[OWNER]


# ---------------------------------------------------------------------------
# the dispatch-time match itself
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("email,who", [
    (OWNER_EMAIL, OWNER), (ADMIN_EMAIL, ADMIN), (MATE_EMAIL, MATE), (" Zq1625-Mate@EXAMPLE.com ", MATE),
    (STRANGER_EMAIL, None), (PENDING_EMAIL, None), ("", None), (None, None), ("not-an-address", None),
    ("zq1625-mate+x@example.com", None),
])
def test_door_match(world, email, who):
    T = _tts()
    assert hasattr(T, "door_match")
    expected = world.ids[who] if who else None
    assert T.door_match(world.db, AGENT, email) == expected


def test_door_match_refuses_a_suspended_admin(world):
    _suspend(ADMIN)
    assert _tts().door_match(world.db, AGENT, ADMIN_EMAIL) is None


def test_door_match_an_account_with_no_access_to_this_agent_is_unmatched(world):
    world.db.register_agent_owner("zq1625-other", STRANGER)
    assert _tts().door_match(world.db, AGENT, STRANGER_EMAIL) is None
    assert _tts().door_match(world.db, "zq1625-other", STRANGER_EMAIL) == world.ids[STRANGER]


# ---------------------------------------------------------------------------
# execute_task passes the match through; the skill gate freezes it
# ---------------------------------------------------------------------------

def test_execute_task_records_the_match_and_hands_it_to_the_gate(world, monkeypatch):
    import services.task_execution_service as tes
    from services.task_execution_service import TaskExecutionService

    seen = {}

    async def _backstop(self, **kwargs):
        seen.update(kwargs["fields"])

    async def _deny(self, **kwargs):
        return False, SimpleNamespace(status="failed", execution_id=kwargs["execution_id"])

    monkeypatch.setattr(TaskExecutionService, "_skill_gate_backstop", _backstop)
    monkeypatch.setattr(TaskExecutionService, "_admission_gate", _deny)
    monkeypatch.setattr(tes, "build_pull_queue_payload", lambda **kw: None)
    monkeypatch.setattr(tes, "dispatch_breaker_active", lambda name: False)
    monkeypatch.setattr(tes, "get_capacity_manager", lambda: SimpleNamespace())

    result = asyncio.run(TaskExecutionService().execute_task(
        agent_name=AGENT, message="hello", triggered_by="telegram", model="fake-model",
        timeout_seconds=60, source_user_email=MATE_EMAIL, source_channel="telegram",
        **{"source_matched_user_id": world.ids[MATE]}))
    assert seen.get("source_matched_user_id") == world.ids[MATE]
    assert _rated(world, result.execution_id) == ("share", "person", world.ids[MATE])


def test_the_gate_reads_the_match_off_a_row_created_in_advance(world, monkeypatch):
    """A producer that creates its row first and calls `execute_task` without
    the match (the column is on the row): the skill gate fills it from the row
    (`_ROW_ATTRIBUTION`), so the request it holds replays as the account."""
    import services.task_execution_service as tes
    from db.write_params import TaskExecutionFields
    from services import skill_gate_service as sg
    from services.task_execution_service import TaskExecutionService

    row = world.db.create_task_execution(
        agent_name=AGENT, message="hello", triggered_by="public",
        fields=TaskExecutionFields(source_user_email=MATE_EMAIL,
                                   **{"source_matched_user_id": world.ids[MATE]}))
    held = {}

    class _Held(Exception):
        pass

    async def _enforce(agent_name, **kwargs):
        held.update(kwargs["dispatch"])
        raise _Held()

    monkeypatch.setattr(sg, "read_gates", lambda agent_name: {"pay-invoice": {"approver": OWNER}})
    monkeypatch.setattr(sg, "enforce", _enforce)
    monkeypatch.setattr(tes, "build_pull_queue_payload", lambda **kw: None)
    monkeypatch.setattr(tes, "dispatch_breaker_active", lambda name: False)
    monkeypatch.setattr(tes, "get_capacity_manager", lambda: SimpleNamespace())
    # execute_task turns the stand-in's exception into a failed result; what
    # matters is what the gate was handed.
    asyncio.run(TaskExecutionService().execute_task(
        agent_name=AGENT, message="hello", triggered_by="public", model="fake-model",
        timeout_seconds=60, execution_id=row.id))
    assert held, "the skill gate was not reached"
    assert held.get("source_matched_user_id") == world.ids[MATE]


@pytest.mark.parametrize("who,shell", [(MATE, False), (OWNER, True)])
def test_a_held_request_replays_with_the_match(world, who, shell):
    from services import skill_gate_service as sg
    frozen = sg.frozen_dispatch(triggered_by="telegram", source_user_email=EMAIL[who],
                                source_channel="telegram",
                                **{"source_matched_user_id": world.ids[who]})
    record = {"request_id": "r-1625", "agent_name": AGENT, "triggered_by": "telegram",
              "dispatch": frozen, "request_text": "run it"}
    expected = ("share", "person", world.ids[MATE]) if who == MATE else OWNER_TIER
    assert _tts().turn_actor(world.db, AGENT, execution=sg._replay_actor(record, frozen)) == expected
    assert sg._replays_without_shell(record) is (not shell)


@pytest.mark.parametrize("who", [MATE, OWNER])
def test_an_approved_replay_writes_a_row_rated_as_the_matched_account(world, monkeypatch, who):
    """The row the approved run actually executes under, written by
    `_dispatch_approved` from the frozen request, is rated as the matched
    account: a shared person stays a shared person (no shell), never a
    visitor. The approval does not lift to its approver here."""
    from services import skill_gate_service as sg
    import services.capacity_manager as cm
    import services.chat_execution_service as ce
    import services.platform_prompt_service as pps
    import services.task_execution_service as tes

    class _Cap:
        async def acquire(self, **kw):
            return SimpleNamespace(state="admitted", queue_position=None)

    async def _run(**kw):
        return None

    monkeypatch.setattr(cm, "get_capacity_manager", lambda: _Cap())
    monkeypatch.setattr(ce, "run_async_task", _run)
    monkeypatch.setattr(tes, "dispatch_breaker_active", lambda name: False)
    monkeypatch.setattr(pps, "build_public_channel_caller_prompt", lambda agent: None)
    monkeypatch.setattr(sg, "_approver_of", lambda record: None)
    frozen = sg.frozen_dispatch(triggered_by="telegram", source_user_email=EMAIL[who],
                                source_channel="telegram",
                                **{"source_matched_user_id": world.ids[who]})
    record = {"request_id": f"r-1625-{who}", "agent_name": AGENT, "triggered_by": "telegram",
              "dispatch": frozen, "request_text": "run it"}
    eid = f"e-1625-replay-{who}"
    assert asyncio.run(sg._dispatch_approved(record, eid)) == "admitted"
    assert _matched(eid) == world.ids[who]
    expected = ("share", "person", world.ids[MATE]) if who == MATE else OWNER_TIER
    assert _rated(world, eid) == expected


# ---------------------------------------------------------------------------
# only the three doors (and the pass-through) ever write the column
# ---------------------------------------------------------------------------

_NAME = "source_matched_user_id"
# (file relative to src/backend, enclosing function or class) for every place
# the name appears as a keyword, a string, a parameter, an attribute or a field.
# An AST scan: a name built at run time (`**{"source_matched_" + "user_id": x}`)
# or a whole request passed on (`**dict(body)`) is not seen. No such pass-through
# exists today: every `**` call into `execute_task` builds its keywords itself.
_ALLOWED = {
    # the doors
    ("adapters/message_router.py", "_run_agent_task"),
    ("services/public_chat_service.py", "run_public_chat"),
    ("services/public_chat_service.py", "_execute_public_chat_background"),
    ("services/mcp_auth_service.py", "dispatch_chat"),
    # keyless MCP stamps it on the row it creates in advance
    ("services/mcp_auth_service.py", "_open_turn"),
    # the pass-through, the gate's read of a row created in advance, and the gated replay
    ("services/task_execution_service.py", "execute_task"),
    ("services/task_execution_service.py", "<module>"),
    ("services/skill_gate_service.py", "<module>"),
    ("services/skill_gate_service.py", "_dispatch_approved"),
    ("services/skill_gate_service.py", "_replay_actor"),
    # the row: write params, model, reads
    ("db/write_params.py", "TaskExecutionFields"),
    ("db_models.py", "ScheduleExecution"),
    ("db/tables.py", "<module>"),
    ("db/schedules/executions.py", "_row_to_schedule_execution"),
    ("db/schedules/executions.py", "get_running_turn_attribution"),
    ("db/schedules/executions.py", "get_turn_attribution"),
    # the pull claim reads it back, so the claimed row rates as the pushed one
    ("db/schedules/queue.py", "claim_next_queued"),
    # the rating
    ("services/turn_tier_service.py", "<module>"),
    ("services/turn_tier_service.py", "_door_person"),
}


def _occurrences():
    found = set()
    for path in _BACKEND.rglob("*.py"):
        rel = path.relative_to(_BACKEND).as_posix()
        if rel.startswith(("enterprise/", "migrations/")) or "/tests/" in rel:
            continue
        if rel in ("db/migrations.py", "db/schema.py"):
            continue
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError:
            continue
        for scope, node in _walk(tree, "<module>"):
            hit = ((isinstance(node, ast.keyword) and node.arg == _NAME)
                   or (isinstance(node, ast.Constant) and node.value == _NAME)
                   or (isinstance(node, ast.arg) and node.arg == _NAME)
                   or (isinstance(node, ast.Attribute) and node.attr == _NAME)
                   or (isinstance(node, ast.Name) and node.id == _NAME))
            if hit:
                found.add((rel, scope))
    return found


def _walk(node, scope):
    for child in ast.iter_child_nodes(node):
        inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) else scope
        yield inner, child
        yield from _walk(child, inner)


def test_only_the_doors_write_the_matched_account():
    found = _occurrences()
    assert {("adapters/message_router.py", "_run_agent_task"),
            ("services/public_chat_service.py", "run_public_chat"),
            ("services/mcp_auth_service.py", "dispatch_chat"),
            ("services/mcp_auth_service.py", "_open_turn")} <= found, \
        "a door no longer records the match: the scan went blind"
    assert found <= _ALLOWED, sorted(found - _ALLOWED)


def test_no_request_model_accepts_the_matched_account():
    import models
    import db_models
    from pydantic import BaseModel
    for module in (models, db_models):
        for name, cls in vars(module).items():
            if isinstance(cls, type) and issubclass(cls, BaseModel) and cls is not BaseModel:
                if name == "ScheduleExecution":
                    continue
                assert _NAME not in cls.model_fields, f"{module.__name__}.{name}"


# ---------------------------------------------------------------------------
# schema: both tracks
# ---------------------------------------------------------------------------

SQLITE_MIGRATION = "execution_source_matched_user"
ALEMBIC_REVISION = "0128_execution_source_matched_user"
ALEMBIC_PARENT = "0127_operator_queue_raise_history"


def test_the_sqlite_migration_is_registered_once_and_is_idempotent():
    import sqlite3
    from db import migrations
    names = [name for name, _fn in migrations.MIGRATIONS]
    assert names.count(SQLITE_MIGRATION) == 1
    assert names.index(SQLITE_MIGRATION) > names.index("execution_continues_execution_id")
    fn = dict(migrations.MIGRATIONS)[SQLITE_MIGRATION]
    conn = sqlite3.connect(":memory:")
    cur = conn.cursor()
    cur.execute("CREATE TABLE schedule_executions (id TEXT PRIMARY KEY)")
    fn(cur, conn)
    fn(cur, conn)
    cols = {r[1]: r[2] for r in cur.execute("PRAGMA table_info(schedule_executions)")}
    assert cols.get(_NAME) == "INTEGER"


def test_the_alembic_revision_issues_the_same_ddl():
    import importlib.util
    path = os.path.join(_BACKEND, "migrations", "versions", f"{ALEMBIC_REVISION}.py")
    spec = importlib.util.spec_from_file_location("rev_1625_matched_user", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert (mod.revision, mod.down_revision) == (ALEMBIC_REVISION, ALEMBIC_PARENT)

    class _Op:
        def __init__(self):
            self.sent = []

        def execute(self, sql):
            self.sent.append(" ".join(str(sql).split()))

    op = _Op()
    mod.op = op
    mod.upgrade()
    assert op.sent == [f"ALTER TABLE schedule_executions ADD COLUMN IF NOT EXISTS {_NAME} INTEGER"]
    op.sent.clear()
    mod.downgrade()
    assert op.sent == [f"ALTER TABLE schedule_executions DROP COLUMN IF EXISTS {_NAME}"]


def test_the_fresh_schema_has_the_column(world):
    assert _has_column()
    eid = _door_row(world, "mcp", MATE, MATE_EMAIL)
    assert world.db.get_execution(eid).source_matched_user_id == world.ids[MATE]
