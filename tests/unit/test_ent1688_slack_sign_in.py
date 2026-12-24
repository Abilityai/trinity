"""abilityai/trinity-enterprise#1688 — a Slack sender signs in with an emailed code,
and their direct messages are then rated as their account.

`login you@example.com` in a direct message, the 6-digit code back, and for 30
days `door_match` may match that address. The Slack profile address keeps
letting people in and never names an account.

Every test sends Slack events through the real adapter, router, access gate,
door match and database (`_slack_world`). Slack's HTTP client, the email sender,
the container lookup and the dispatch are replaced. The router logs and drops an
exception, so the exact reply is asserted and any ERROR log fails the test.
"""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

_UNIT = Path(__file__).resolve().parent
_BACKEND = _UNIT.parents[1] / "src" / "backend"
for _p in (str(_BACKEND), str(_UNIT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _slack_world import CHANNEL, SHARED_TOKEN, TEAM, SlackWorld  # noqa: E402
from db_harness import db_backend, run as _run, scalar  # noqa: E402,F401

pytestmark = pytest.mark.unit

AGENT = "zq1688-agent"
OWNER, ADMIN, MATE, OTHER = ("zq1688-owner@example.com", "zq1688-admin@example.com",
                             "zq1688-mate@example.com", "zq1688-other@example.com")
GUEST = "zq1688-guest@example.com"      # shared with, no account
OWNER_TIER, VISITOR = ("owner", None, None), ("share", "visitor", None)

SENT = "I sent a 6-digit code to {}. Reply with the code here. It expires in 10 minutes."
USAGE = "Send `login your@email.com` and I'll email you a 6-digit code. Then reply with the code."
BAD_ADDRESS = "That doesn't look like an email address. Try `login you@example.com`."
NOT_WAITING = "I'm not waiting for a code from you. Send `login your@email.com` first."
INVALID = "Invalid or expired code. Try again or request a new one."
LOCKED = "Too many attempts. Try again in a few minutes."
SUSPENDED = "This account is suspended. Contact the agent's owner."
UNAVAILABLE = "Sign-in is unavailable right now. Try again in a few minutes."
UNREADABLE = "I couldn't check your sign-in just now. Please try again in a moment."
IN_CHANNEL = "Sign in from a direct message to me, not here."
NOT_SENT = "I couldn't send the email to {}. Ask the agent's owner to check email delivery."
MATCHED = ("You're signed in as {}. For 30 days your direct messages here count as coming from that "
           "account. Send `logout` to go back.")
ADMITTED = "You're signed in as {}. You can chat normally now. Send `logout` to sign out."
PENDING = ("You're signed in as {}. Your access request is pending approval. I'll let you know once the "
           "agent owner responds.")
SIGNED_OUT = "You're signed out. Send `login your@email.com` to sign in again."
NOT_SIGNED_IN = "You're not signed in. Send `login your@email.com` to sign in."
WHO_MATCHED = "You're signed in as {}. Send `logout` to sign out."
WHO_OLD = ("Your sign-in as {0} is older than 30 days, so your messages no longer count as coming from that "
           "account. Send `login {0}` to renew it.")
WHO_VISITOR = ("You're signed in as {}, but I can't match that address to an account with access to this agent, "
               "so I treat you as a visitor here.")


@pytest.fixture(autouse=True)
def _real_routers_auth(monkeypatch):
    if not getattr(sys.modules.get("routers.auth"), "__file__", None):
        import importlib
        import module_split_guard
        module_split_guard.evict(monkeypatch, "routers.auth")
        importlib.import_module("routers.auth")


@pytest.fixture
def slack(db_backend, monkeypatch, caplog):
    import fakeredis
    import routers.auth as ra
    from adapters import slack_adapter
    from services import login_policy_gate, rate_limiter

    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", secrets.token_hex(32))
    from database import db
    from db_models import UserCreate
    from services import turn_tier_service as tts

    for email, role in ((OWNER, "creator"), (ADMIN, "admin"), (MATE, "user"), (OTHER, "user")):
        db.create_user(UserCreate(username=email.split("@")[0], role=role, email=email))
    db.register_agent_owner(AGENT, "zq1688-owner")
    db.share_agent(AGENT, "zq1688-owner", MATE)
    db.share_agent(AGENT, "zq1688-owner", GUEST)
    db.set_access_policy(AGENT, require_email=False, open_access=True)
    tts.clear_person_match_providers()
    tts.clear_person_tier_providers()

    world = SlackWorld(monkeypatch, db, AGENT)
    world.redis = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(ra, "get_redis_client", lambda: world.redis)
    monkeypatch.setattr(rate_limiter, "_redis_client", fakeredis.FakeRedis())
    login_policy_gate.clear_provider()
    world.codes, world.mail_ok = {}, True

    async def _mail(email, code, *a, **k):
        world.codes[email] = code
        return world.mail_ok

    monkeypatch.setattr(slack_adapter.email_service, "send_verification_code", _mail)
    world.errors_expected = False
    with caplog.at_level(logging.ERROR):
        yield world
    login_policy_gate.clear_provider()
    errors = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert world.errors_expected or not errors, errors


def _user_id(email):
    return scalar("SELECT id FROM users WHERE email=:e", e=email)


def _rated(slack, turn):
    from services import turn_tier_service
    return turn_tier_service.turn_actor(slack.db, turn.agent, turn.id)


def _tier_of(slack, email):
    return OWNER_TIER if email in (OWNER, ADMIN) else ("share", "person", _user_id(email))


def _say(slack, text, user="U1", **kw):
    """A message the bot answers itself: one reply, no turn."""
    turn, replies = slack.send(text, user=user, **kw)
    assert turn is None, f"{text!r} reached the agent"
    assert len(replies) == 1, replies
    return replies[0]


def _ask(slack, text="hello", user="U1", **kw):
    """A message the agent answers."""
    turn, replies = slack.send(text, user=user, **kw)
    assert turn is not None, replies
    assert replies == []
    return turn


def _sign_in(slack, email, user="U1", **kw):
    assert _say(slack, f"login {email}", user, **kw).text == SENT.format(email)
    return _say(slack, slack.codes[email], user, **kw).text


def _row(user="U1", team=TEAM):
    return scalar("SELECT verified_email FROM slack_sign_ins WHERE team_id=:t AND slack_user_id=:u",
                  t=team, u=user)


def _wrong(code):
    return f"{(int(code) + 1) % 1000000:06d}"


def _age(days, user="U1"):
    at = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    _run("UPDATE slack_sign_ins SET verified_at=:a WHERE slack_user_id=:u", a=at, u=user)


def _old_accounts():
    _run("UPDATE users SET created_at='2020-01-01T00:00:00Z'")


# -- the match ----------------------------------------------------------------

@pytest.mark.parametrize("email", [OWNER, ADMIN, MATE])
def test_an_emailed_code_makes_the_direct_messages_that_accounts(slack, email):
    assert _sign_in(slack, email) == MATCHED.format(email)
    assert _rated(slack, _ask(slack)) == _tier_of(slack, email)


@pytest.mark.parametrize("email", [OWNER, ADMIN, MATE])
def test_the_profile_address_alone_is_a_visitor(slack, email):
    slack.http.profiles["U1"] = email
    turn = _ask(slack)
    assert turn.kw["source_channel_client"] == email
    assert _rated(slack, turn) == VISITOR


def test_a_signed_in_address_with_no_access_is_a_visitor(slack):
    assert _sign_in(slack, OTHER) == ADMITTED.format(OTHER)
    assert _rated(slack, _ask(slack)) == VISITOR


@pytest.mark.parametrize("days,expected", [(29, OWNER_TIER), (30, VISITOR), (31, VISITOR)])
def test_a_sign_in_identifies_for_under_thirty_days(slack, days, expected):
    _old_accounts()
    _sign_in(slack, OWNER)
    _age(days)
    assert _rated(slack, _ask(slack)) == expected


def test_signing_in_again_renews_it(slack):
    _old_accounts()
    _sign_in(slack, OWNER)
    _age(31)
    _sign_in(slack, OWNER)
    assert _rated(slack, _ask(slack)) == OWNER_TIER


def test_a_sign_in_never_names_an_account_made_after_it(slack):
    _sign_in(slack, OWNER)
    _run("UPDATE users SET created_at='2099-01-01T00:00:00Z' WHERE email=:e", e=OWNER)
    assert _rated(slack, _ask(slack)) == VISITOR


def test_an_unreadable_sign_in_time_matches_nobody(slack):
    _sign_in(slack, OWNER)
    _run("UPDATE slack_sign_ins SET verified_at='soon'")
    assert _rated(slack, _ask(slack)) == VISITOR


def test_a_channel_message_of_a_signed_in_person_stays_a_visitors(slack):
    _sign_in(slack, OWNER)
    assert _rated(slack, _ask(slack, "<@UBOT> hello", dm=False)) == VISITOR
    raw = slack.event("and now", user="U1", dm=False, thread="1700.5")
    slack.db.register_slack_active_thread(TEAM, CHANNEL, "1700.5", AGENT)
    raw["event"].update(type="message", channel_type="channel")
    asyncio.run(slack.deliver(raw))
    assert _rated(slack, slack.turns[-1]) == VISITOR


def test_signing_in_does_not_open_a_channel(slack):
    _restricted(slack)
    _sign_in(slack, OWNER)
    assert "direct message instead" in _say(slack, "<@UBOT> hello", dm=False).text


def test_a_sign_in_belongs_to_one_slack_user_in_one_workspace(slack):
    _sign_in(slack, OWNER)
    assert _rated(slack, _ask(slack, user="U2")) == VISITOR
    slack.db.create_slack_workspace("T0OTHER", "W2", "xoxb-other", None)
    slack.db.bind_slack_channel_to_agent("T0OTHER", "C0OTHER", "room", AGENT, None, True)
    assert _rated(slack, _ask(slack, user="U1", team="T0OTHER")) == VISITOR


def test_the_match_is_decided_again_for_every_read_of_a_message(slack):
    """A link time left on the message by an earlier read must not vouch."""
    _sign_in(slack, OWNER)
    message = slack.adapter.parse_message(slack.event("hello", user="U1"))
    message.metadata[slack.adapter.CHAT_LINK_VERIFIED_AT_KEY] = "2026-01-01T00:00:00Z"
    slack.http.profiles["U1"] = OWNER
    assert asyncio.run(slack.adapter.resolve_verified_email(message)) == OWNER
    assert slack.adapter.CHAT_LINK_VERIFIED_AT_KEY not in message.metadata
    assert slack.adapter.email_identifies_sender(message, OWNER) is False


def test_only_the_signed_in_address_identifies(slack):
    _sign_in(slack, OWNER)
    message = asyncio.run(slack.deliver(slack.event("hello", user="U1")))
    assert slack.adapter.email_identifies_sender(message, OWNER) is True
    assert slack.adapter.email_identifies_sender(message, ADMIN) is False
    message.metadata["is_dm"] = False
    assert slack.adapter.email_identifies_sender(message, OWNER) is False


# -- which address a direct message uses --------------------------------------

def _restricted(slack):
    slack.db.set_access_policy(AGENT, require_email=True, open_access=False)


def test_signing_in_with_another_address_keeps_the_access_the_profile_gives(slack):
    _restricted(slack)
    slack.http.profiles["U1"] = MATE
    assert _sign_in(slack, OTHER) == ADMITTED.format(OTHER)
    turn = _ask(slack)
    assert turn.kw["source_channel_client"] == MATE
    assert _rated(slack, turn) == VISITOR


def test_a_seat_match_the_gate_would_refuse_does_not_replace_the_profile(slack):
    """A seated person's address can match without passing the access gate."""
    from services import turn_tier_service
    seated = _user_id(OTHER)
    turn_tier_service.register_person_match_provider(lambda db, person, agent: person == seated)
    slack.http.profiles["U1"] = MATE
    _sign_in(slack, OTHER)
    assert _rated(slack, _ask(slack)) == ("share", "person", seated)
    _restricted(slack)
    assert _ask(slack).kw["source_channel_client"] == MATE


def test_a_shared_address_without_an_account_lets_the_person_in(slack):
    _restricted(slack)
    slack.http.profiles["U1"] = OTHER
    assert _sign_in(slack, GUEST) == ADMITTED.format(GUEST)
    turn = _ask(slack)
    assert turn.kw["source_channel_client"] == GUEST
    assert _rated(slack, turn) == VISITOR


def test_an_address_without_access_files_a_request(slack):
    _restricted(slack)
    assert _sign_in(slack, OTHER) == PENDING.format(OTHER)
    assert scalar("SELECT COUNT(*) FROM access_requests WHERE email=:e AND channel='slack'", e=OTHER) == 1


@pytest.mark.parametrize("profile,signed", [(MATE, OWNER), (OWNER, MATE)])
def test_a_suspended_account_behind_either_address_is_refused(slack, profile, signed):
    slack.http.profiles["U1"] = profile
    _sign_in(slack, signed)
    _run("UPDATE users SET suspended_at='2026-12-01T00:00:00Z' WHERE email=:e", e=MATE)
    assert slack.send("hello", user="U1") == (None, [])


# -- the words ----------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "login {}", "LOGIN {}", "/login {}", "<@UBOT> login {}", "login <mailto:{0}|{0}>", "login {}.",
])
def test_the_ways_to_ask_for_a_code(slack, text):
    assert _say(slack, text.format(OWNER)).text == SENT.format(OWNER)
    assert list(slack.codes) == [OWNER]


def test_capitals_in_the_address_are_the_same_address(slack):
    assert _say(slack, f"login {OWNER.upper()}").text == SENT.format(OWNER)


@pytest.mark.parametrize("shape", ["{}", "login {}", "code {}", "{}.", "split", "`{}`"])
def test_the_ways_to_give_the_code(slack, shape):
    _say(slack, f"login {OWNER}")
    code = slack.codes[OWNER]
    text = f"{code[:3]} {code[3:]}" if shape == "split" else shape.format(code)
    assert _say(slack, text).text == MATCHED.format(OWNER)
    assert _row() == OWNER


@pytest.mark.parametrize("text", [
    "login page is broken", "please login", "whoami in linux", "logout button", "123456", "call 555 123 4567",
    "login <@U0OTHER>",
])
def test_ordinary_messages_reach_the_agent(slack, text):
    assert text in _ask(slack, text).message


@pytest.mark.parametrize("shape", ["login code {}", "login {} please", "login: {}"])
def test_a_code_among_other_words_is_still_a_code_while_one_is_awaited(slack, shape):
    _say(slack, f"login {OWNER}")
    assert _say(slack, shape.format(slack.codes[OWNER])).text == MATCHED.format(OWNER)


def test_a_longer_message_with_six_digits_reaches_the_agent_while_a_code_is_awaited(slack):
    _say(slack, f"login {OWNER}")
    _ask(slack, "please look at order 123456 and tell me what is wrong with it")


@pytest.mark.parametrize("text,reply", [
    ("login", USAGE), ("login bob@nowhere", BAD_ADDRESS), ("login 123456", NOT_WAITING),
    ("whoami", NOT_SIGNED_IN), ("logout", NOT_SIGNED_IN),
])
def test_the_short_answers(slack, text, reply):
    assert _say(slack, text).text == reply
    assert slack.codes == {}


def test_logout_goes_back_to_who_they_were(slack):
    slack.http.profiles["U1"] = OWNER
    _sign_in(slack, OWNER)
    assert _say(slack, "logout").text == SIGNED_OUT
    assert _row() is None
    turn = _ask(slack)
    assert turn.kw["source_channel_client"] == OWNER
    assert _rated(slack, turn) == VISITOR


def test_logout_forgets_an_awaited_code(slack):
    _say(slack, f"login {OWNER}")
    _say(slack, "logout")
    assert _say(slack, f"login {slack.codes[OWNER]}").text == NOT_WAITING


def test_whoami_names_the_state(slack):
    _old_accounts()
    _sign_in(slack, OWNER)
    assert _say(slack, "whoami").text == WHO_MATCHED.format(OWNER)
    _age(30)
    assert _say(slack, "whoami").text == WHO_OLD.format(OWNER)
    _sign_in(slack, OTHER)
    assert _say(slack, "whoami").text == WHO_VISITOR.format(OTHER)


def test_whoami_for_an_account_made_after_the_sign_in_says_to_renew(slack):
    _sign_in(slack, OWNER)
    _run("UPDATE users SET created_at='2099-01-01T00:00:00Z' WHERE email=:e", e=OWNER)
    assert _say(slack, "whoami").text == (
        f"You signed in as {OWNER} before that account was made, so your messages don't count as coming "
        f"from it. Send `login {OWNER}` to renew it.")


def test_an_address_with_underscores_is_shown_as_typed(slack):
    email = "first_middle_last@example.com"
    assert _say(slack, f"login {email}").text == SENT.format(email)


def test_a_signed_in_message_is_stored_nowhere(slack):
    _sign_in(slack, OWNER)
    assert scalar("SELECT COUNT(*) FROM public_chat_messages") == 0
    assert scalar("SELECT COUNT(*) FROM schedule_executions") == 0


# -- in a channel -------------------------------------------------------------

@pytest.mark.parametrize("text", [f"<@UBOT> login {OWNER}", "<@UBOT> login 123456"])
def test_signing_in_from_a_channel_is_refused_in_the_thread(slack, text):
    reply = _say(slack, text, dm=False, ts="1700.7")
    assert (reply.text, reply.thread, reply.channel) == (IN_CHANNEL, "1700.7", CHANNEL)
    assert slack.codes == {}


def test_a_code_typed_in_a_channel_is_refused_and_forgotten(slack):
    _say(slack, f"login {OWNER}")
    code = slack.codes[OWNER]
    assert _say(slack, f"<@UBOT> {code}", dm=False).text == IN_CHANNEL
    assert _say(slack, f"login {code}").text == NOT_WAITING
    assert _row() is None


@pytest.mark.parametrize("text", ["login", "whoami", "logout", "123456"])
def test_the_bare_words_in_a_channel_reach_the_agent(slack, text):
    _ask(slack, f"<@UBOT> {text}", dm=False)


# -- the code -----------------------------------------------------------------

def test_a_code_works_once(slack):
    _sign_in(slack, OWNER)
    code = slack.codes[OWNER]
    _say(slack, "logout")
    _say(slack, f"login {OWNER}")
    assert _say(slack, code).text == INVALID


def test_after_signing_in_six_digits_are_an_ordinary_message_again(slack):
    _sign_in(slack, OWNER)
    assert "123456" in _ask(slack, "123456").message


def test_a_wrong_code_is_charged_to_the_address(slack):
    import routers.auth as ra
    _say(slack, f"login {OWNER}")
    wrong = _wrong(slack.codes[OWNER])
    for _ in range(ra.LOGIN_ACCOUNT_LIMIT):
        assert _say(slack, wrong).text == INVALID
    assert _say(slack, slack.codes[OWNER]).text == LOCKED
    assert _row() is None


def test_guesses_sent_at_once_do_not_pass_the_budget(slack, monkeypatch):
    """Each guess runs in a thread; checking and counting must be one step."""
    import time
    import routers.auth as ra
    _say(slack, f"login {OWNER}")
    wrong = _wrong(slack.codes[OWNER])
    checked = []

    def _verify(*a, **k):
        checked.append(1)
        time.sleep(0.02)

    monkeypatch.setattr(slack.db, "verify_login_code", _verify)

    async def burst():
        await asyncio.gather(*(slack.deliver(slack.event(wrong, user="U1")) for _ in range(12)))

    asyncio.run(burst())
    assert len(checked) == ra.LOGIN_ACCOUNT_LIMIT


def test_the_right_code_clears_the_count(slack):
    import routers.auth as ra
    _say(slack, f"login {OWNER}")
    _say(slack, _wrong(slack.codes[OWNER]))
    assert slack.redis.get(ra._account_key(OWNER)) == "1"
    _say(slack, slack.codes[OWNER])
    assert slack.redis.get(ra._account_key(OWNER)) is None


def test_the_code_opens_nothing_else(slack):
    """Not a web sign-in, and not somebody else's Slack."""
    _say(slack, f"login {OWNER}")
    code = slack.codes[OWNER]
    assert slack.db.verify_login_code(OWNER, code) is None
    _say(slack, f"login {OWNER}", "U2")
    assert _say(slack, code, "U2").text == INVALID
    assert _say(slack, code, "U1").text == MATCHED.format(OWNER)


def test_a_web_code_does_not_open_slack(slack):
    _say(slack, f"login {OWNER}")
    web = slack.db.create_login_code(OWNER)["code"]
    assert _say(slack, web).text == INVALID


def test_a_suspended_account_cannot_sign_in(slack):
    _say(slack, f"login {MATE}")
    _run("UPDATE users SET suspended_at='2026-12-01T00:00:00Z' WHERE email=:e", e=MATE)
    assert _say(slack, slack.codes[MATE]).text == SUSPENDED
    assert _row() is None


def test_the_fourth_request_for_an_address_sends_nothing(slack):
    from services.channel_login_limit import OVER_LIMIT_REPLY
    for n in range(3):
        _say(slack, f"login {OWNER}", f"U{n}")
    slack.codes.clear()
    assert _say(slack, f"login {OWNER}", "U9").text == OVER_LIMIT_REPLY
    assert slack.codes == {}


def test_while_the_policy_refuses_codes_a_member_hears_the_same_and_gets_none(slack):
    from adapters import slack_sign_in
    from services import login_policy_gate
    login_policy_gate.register_provider(SimpleNamespace(email_code_allowed=lambda: False))
    outsider = "zq1688-outsider@example.com"

    async def both():
        for user, email in (("U1", OWNER), ("U2", outsider)):
            await slack.deliver(slack.event(f"login {email}", user=user))
        await asyncio.gather(*list(slack_sign_in._code_tasks))

    asyncio.run(both())
    assert [p.text for p in slack.http.posts] == [SENT.format(OWNER), SENT.format(outsider)]
    assert list(slack.codes) == [outsider]
    code = slack.db.create_login_code(OWNER, purpose=f"slack_sign_in:{TEAM}:U1")["code"]
    assert _say(slack, code).text == INVALID


def test_an_email_that_does_not_go_out_is_said(slack):
    slack.mail_ok = False
    assert _say(slack, f"login {OWNER}").text == NOT_SENT.format(OWNER)
    _ask(slack, "123456")


@pytest.mark.parametrize("text", [f"login {OWNER}", "login 123456", "123456"])
def test_without_redis_no_code_is_made_and_none_reaches_the_agent(slack, monkeypatch, text):
    import routers.auth as ra
    monkeypatch.setattr(ra, "get_redis_client", lambda: None)
    assert _say(slack, text).text == UNAVAILABLE
    assert scalar("SELECT COUNT(*) FROM email_login_codes") == 0


def test_no_code_is_made_when_the_awaited_address_cannot_be_stored(slack, monkeypatch):
    real = slack.redis.set

    def _set(key, *a, **k):
        if "pending" in key:
            raise RuntimeError("redis is read-only")
        return real(key, *a, **k)

    monkeypatch.setattr(slack.redis, "set", _set)
    monkeypatch.setattr(slack.redis, "setex", _set)
    assert _say(slack, f"login {OWNER}").text == UNAVAILABLE
    assert scalar("SELECT COUNT(*) FROM email_login_codes") == 0


# -- delivery -----------------------------------------------------------------

@pytest.mark.parametrize("wrong", [True, False])
def test_one_message_delivered_twice_is_answered_once(slack, wrong):
    import routers.auth as ra
    _say(slack, f"login {OWNER}")
    code = slack.codes[OWNER]
    raw = slack.event(_wrong(code) if wrong else code, user="U1", ts="1700000000.424242")
    before = len(slack.http.posts)

    async def twice():
        await asyncio.gather(slack.deliver(raw), slack.deliver(raw))

    asyncio.run(twice())
    assert [p.text for p in slack.http.posts[before:]] == [INVALID if wrong else MATCHED.format(OWNER)]
    assert slack.turns == []
    assert slack.redis.get(ra._account_key(OWNER)) == ("1" if wrong else None)


def test_a_blocked_sender_hears_nothing(slack, monkeypatch):
    monkeypatch.setattr(slack.db, "is_channel_client_blocked", lambda agent, channel, sender: sender == "U1")
    assert slack.send(f"login {OWNER}", user="U1") == (None, [])
    assert slack.codes == {}


def test_signing_in_works_while_the_agent_is_stopped(slack):
    slack.status = "exited"
    assert _sign_in(slack, OWNER) == MATCHED.format(OWNER)


def test_an_unreadable_sign_in_refuses_the_message(slack, monkeypatch):
    """On an open agent the gate would otherwise answer it as a visitor's."""
    _sign_in(slack, OWNER)

    def down(*a):
        raise RuntimeError("db down")

    monkeypatch.setattr(slack.db, "get_slack_sign_in", down)
    assert _say(slack, "hello").text == UNREADABLE


def test_a_failing_address_lookup_refuses_the_message(slack, monkeypatch):
    _sign_in(slack, OWNER)

    def down(*a):
        raise RuntimeError("db down")

    monkeypatch.setattr(slack.db, "is_email_account_suspended", down)
    assert _say(slack, "hello").text == UNREADABLE


def test_a_code_is_not_passed_on_when_the_sign_in_breaks(slack, monkeypatch):
    slack.errors_expected = True
    _say(slack, f"login {OWNER}")

    def down(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(slack.db, "verify_login_code", down)
    message = slack.adapter.parse_message(slack.event(slack.codes[OWNER], user="U1"))
    asyncio.run(slack.mr.ChannelMessageRouter().handle_message(slack.adapter, message))
    assert slack.turns == []


def _dedicated_bot(slack, monkeypatch):
    from adapters import per_agent_bot
    second = "zq1688-second"
    slack.db.register_agent_owner(second, "zq1688-owner")
    slack.db.set_access_policy(second, require_email=False, open_access=True)
    monkeypatch.setattr(per_agent_bot, "_resolver", lambda team, bot, app: second if bot == "UDEDICATED" else None)
    monkeypatch.setattr(per_agent_bot, "_token_provider", lambda agent: "xoxb-dedicated")
    return second


def test_two_bots_in_one_channel_both_get_a_message_with_six_digits(slack, monkeypatch):
    """Slack sends one channel message to each bot, with the same time stamp."""
    second = _dedicated_bot(slack, monkeypatch)
    ts = "1700000000.777777"
    assert _ask(slack, "check order 123456", dm=False, ts=ts).agent == AGENT
    assert _ask(slack, "check order 123456", dm=False, ts=ts, bot="UDEDICATED").agent == second


def test_two_bots_in_one_channel_refuse_a_typed_code_once(slack, monkeypatch):
    _dedicated_bot(slack, monkeypatch)
    _say(slack, f"login {OWNER}")
    ts = "1700000000.888888"
    assert _say(slack, slack.codes[OWNER], dm=False, ts=ts).text == IN_CHANNEL
    assert slack.send(slack.codes[OWNER], user="U1", dm=False, ts=ts, bot="UDEDICATED") == (None, [])


def test_a_dedicated_bot_answers_with_its_own_token_and_shares_the_sign_in(slack, monkeypatch):
    second = _dedicated_bot(slack, monkeypatch)
    reply = _say(slack, f"login {OWNER}", bot="UDEDICATED", channel="DDED")
    assert (reply.token, reply.channel) == ("xoxb-dedicated", "DDED")
    assert _say(slack, slack.codes[OWNER], bot="UDEDICATED", channel="DDED").token == "xoxb-dedicated"
    turn = _ask(slack, bot="UDEDICATED", channel="DDED")
    assert (turn.agent, _rated(slack, turn)) == (second, OWNER_TIER)
    turn = _ask(slack)
    assert (turn.agent, _rated(slack, turn)) == (AGENT, OWNER_TIER)
    assert _say(slack, "whoami").token == SHARED_TOKEN


# -- asking for an address ----------------------------------------------------

def test_an_agent_that_needs_an_address_says_how_to_sign_in(slack):
    _restricted(slack)
    assert _say(slack, "hello").text == (
        "This agent needs a verified email, and I can't see one on your Slack profile. "
        "Send `login your@email.com` and I'll email you a 6-digit code.")
    assert _say(slack, "<@UBOT> hello", dm=False).text == (
        "This agent needs a verified email, and I can't see one on your Slack profile. "
        "Write to me in a direct message instead.")


# -- the older code step (a workspace connected to one public link) -----------

@pytest.fixture
def older(slack, monkeypatch):
    from adapters import slack_adapter
    monkeypatch.setattr(slack_adapter, "SLACK_AUTO_VERIFY_EMAIL", False)
    monkeypatch.setattr(slack.db, "get_slack_connection_by_team",
                        lambda team: {"link_id": "L1", "require_email": True, "slack_bot_token": SHARED_TOKEN})
    _run("INSERT INTO agent_public_links (id, agent_name, token, created_by, created_at) "
         "VALUES ('L1', :a, 'tok', :u, '2026-01-01T00:00:00Z')", a=AGENT, u=str(_user_id(OWNER)))
    return slack


MISMATCH = "That code doesn't match. Please enter the 6-digit code from your email."


def _older_code(slack, email=OWNER, **kw):
    slack.send("hello", user="U1", **kw)
    _say(slack, email, **kw)
    return slack.codes[email]


def test_the_older_step_counts_wrong_codes_and_only_codes(older):
    import routers.auth as ra
    code = _older_code(older)
    assert _say(older, "what code?").text == MISMATCH
    assert older.redis.get(ra._account_key(OWNER)) is None
    for _ in range(ra.LOGIN_ACCOUNT_LIMIT):
        assert _say(older, _wrong(code)).text == MISMATCH
    assert _say(older, code).text == LOCKED
    assert scalar("SELECT COUNT(*) FROM slack_user_verifications") == 0


def test_the_older_step_refuses_a_suspended_account(older):
    code = _older_code(older, MATE)
    _run("UPDATE users SET suspended_at='2026-12-01T00:00:00Z' WHERE email=:e", e=MATE)
    assert _say(older, code).text == SUSPENDED
    assert scalar("SELECT COUNT(*) FROM slack_user_verifications") == 0
    assert _row() is None


def test_the_older_step_in_a_direct_message_signs_the_person_in(older):
    assert _say(older, _older_code(older)).text.startswith("Verified!")
    assert _row() == OWNER
    assert _rated(older, _ask(older)) == OWNER_TIER


def test_the_older_step_signs_nobody_in_while_guesses_cannot_be_counted(older, monkeypatch):
    import routers.auth as ra
    code = _older_code(older)
    monkeypatch.setattr(ra, "get_redis_client", lambda: None)
    assert _say(older, f"The code from my verification email is: {code}").text.startswith("Verified!")
    assert _row() is None


def test_the_older_step_in_a_channel_signs_nobody_in(older):
    _older_code(older, dm=False)
    _say(older, older.codes[OWNER], dm=False)
    assert scalar("SELECT COUNT(*) FROM slack_user_verifications") == 1
    assert _row() is None


def test_a_signed_in_person_passes_the_older_step(older):
    assert _sign_in(older, OWNER) == MATCHED.format(OWNER)
    assert _rated(older, _ask(older)) == OWNER_TIER


def test_starting_one_flow_ends_the_other(older):
    old = _older_code(older)
    _say(older, f"login {MATE}")
    assert _say(older, old).text == INVALID              # the sign-in's code is awaited now
    assert "verify your email" in _say(older, "hello").text  # the older step starts again
    assert _say(older, f"login {older.codes[MATE]}").text == NOT_WAITING


# -- storage ------------------------------------------------------------------

def test_deleting_the_workspace_deletes_its_sign_ins(slack):
    _sign_in(slack, OWNER)
    slack.db.delete_slack_workspace(TEAM)
    assert _row() is None


# -- the approval notice ------------------------------------------------------
# "I'll let you know once the agent owner responds." The address signed in with
# need not be on any Slack profile, so the notice goes to the Slack user the
# request recorded, from the bot they wrote to. The real route approves.

NOTICE = "✅ Access to {} approved by the agent owner. You can now message the agent here."


@pytest.fixture
def notices(slack, monkeypatch):
    """`decide(...)` answers the one pending request and returns what Slack was
    sent; `decide.audit` holds the notice's audit rows."""
    import routers.sharing as sharing
    from services import proactive_message_service as pms

    rows = []

    class _Audit:
        async def log(self, **kw):
            rows.append(kw)

    monkeypatch.setattr(pms, "platform_audit_service", _Audit())
    monkeypatch.setattr(sharing, "platform_audit_service", _Audit())
    monkeypatch.setattr(sharing, "manager", None)

    def decide(approve=True, agent=AGENT):
        rid = scalar("SELECT id FROM access_requests WHERE agent_name=:a AND status='pending'", a=agent)
        before = len(slack.http.posts)

        async def go():
            request = SimpleNamespace(client=None, scope={"path": "/x"}, state=SimpleNamespace())
            out = await sharing.decide_access_request_endpoint(
                agent, rid, sharing.AccessRequestDecision(approve=approve), request,
                SimpleNamespace(username="zq1688-owner", id=1, role="creator", email=None))
            await asyncio.gather(*[t for t in asyncio.all_tasks() if t is not asyncio.current_task()])
            return out

        decide.result = asyncio.run(go())
        decide.audit = [r["details"] for r in rows if "message_preview" in r["details"]]
        return [(p.token, p.channel, p.text) for p in slack.http.posts[before:]]

    return decide


def test_the_notice_reaches_a_person_whose_address_is_on_no_profile(slack, notices):
    _restricted(slack)
    assert _sign_in(slack, OTHER) == PENDING.format(OTHER)
    assert notices() == [(SHARED_TOKEN, "DU1", NOTICE.format(AGENT))]
    assert [a["success"] for a in notices.audit] == [True]
    assert notices.result.status == "approved"


def test_the_request_records_slacks_ids_and_not_what_was_typed(slack):
    _restricted(slack)
    _say(slack, "login <mailto:u9@example.com|u9@example.com>")
    _say(slack, slack.codes["u9@example.com"])
    row = slack.db.list_access_requests(AGENT)[0]
    assert (row["requester_channel_id"], row["requester_chat_id"]) == ("U1", "DU1")


def test_a_profile_address_that_belongs_to_somebody_else_now_does_not_get_the_notice(slack, notices):
    _restricted(slack)
    _sign_in(slack, OTHER)
    slack.http.profiles["U2"] = OTHER
    assert [n[1] for n in notices()] == ["DU1"]


def test_a_request_through_a_dedicated_bot_is_answered_by_that_bot(slack, notices, monkeypatch):
    second = _dedicated_bot(slack, monkeypatch)
    slack.db.set_access_policy(second, require_email=True, open_access=False)
    slack.http.dms["xoxb-dedicated", "U1"] = "DDED"
    assert _sign_in(slack, OTHER, bot="UDEDICATED", channel="DDED") == PENDING.format(OTHER)
    assert notices(agent=second) == [("xoxb-dedicated", "DDED", NOTICE.format(second))]


def test_a_request_through_the_shared_bot_is_not_answered_by_the_dedicated_one(slack, notices, monkeypatch):
    from adapters import per_agent_bot
    monkeypatch.setattr(per_agent_bot, "_token_provider", lambda agent: "xoxb-dedicated")
    _restricted(slack)
    _sign_in(slack, OTHER)
    assert [n[:2] for n in notices()] == [(SHARED_TOKEN, "DU1")]


def test_a_dedicated_bot_alone_can_answer(slack, notices, monkeypatch):
    second = _dedicated_bot(slack, monkeypatch)
    slack.db.set_access_policy(second, require_email=True, open_access=False)
    slack.http.dms["xoxb-dedicated", "U1"] = "DDED"
    _sign_in(slack, OTHER, bot="UDEDICATED", channel="DDED")
    slack.db.delete_slack_workspace(TEAM)
    assert [n[:2] for n in notices(agent=second)] == [("xoxb-dedicated", "DDED")]


def test_another_workspace_is_not_written_to(slack, notices):
    """Its bot can open a chat with the same id, and that is somebody else."""
    slack.db.create_slack_workspace("T0AAA", "A", "xoxb-other", None)
    _restricted(slack)
    _sign_in(slack, OTHER)
    assert [n[:2] for n in notices()] == [(SHARED_TOKEN, "DU1")]


def test_a_bot_that_is_gone_is_not_replaced_by_another(slack, notices):
    _restricted(slack)
    _sign_in(slack, OTHER)
    slack.http.profiles["U2"] = OTHER
    slack.http.dms[SHARED_TOKEN, "U1"] = "DNEWAPP"
    assert notices() == []
    assert notices.audit[0]["success"] is False
    assert notices.audit[0]["error"].startswith("recipient_not_found")
    assert notices.result.status == "approved"


@pytest.mark.parametrize("other_first", [True, False])
def test_a_request_from_a_channel_is_answered_in_a_direct_message(slack, notices, monkeypatch, other_first):
    """In the workspace of the channel, whatever order the workspaces are in."""
    slack.db.create_slack_workspace("T0AAA", "A", "xoxb-other", None)
    ordered = sorted(slack.db.get_all_slack_workspaces(), key=lambda w: (w["team_id"] == TEAM) == other_first)
    assert (ordered[0]["team_id"] != TEAM) == other_first
    monkeypatch.setattr(slack.db, "get_all_slack_workspaces", lambda: ordered)
    _restricted(slack)
    slack.http.profiles["U1"] = OTHER
    _say(slack, "hello", dm=False)
    assert scalar("SELECT requester_chat_id FROM access_requests WHERE email=:e", e=OTHER) == CHANNEL
    assert [n[:2] for n in notices()] == [(SHARED_TOKEN, "DU1")]


def test_a_channel_request_is_answered_by_the_agents_own_bot_first(slack, notices, monkeypatch):
    """The request does not say which bot was asked, so the agent's own goes first."""
    from adapters import per_agent_bot
    monkeypatch.setattr(per_agent_bot, "_token_provider", {AGENT: "xoxb-dedicated"}.get)
    _restricted(slack)
    slack.http.profiles["U1"] = OTHER
    _say(slack, "hello", dm=False)
    assert [n[:2] for n in notices()] == [("xoxb-dedicated", "DU1-xoxb-dedicated")]


def test_another_agents_dedicated_bot_is_not_used(slack, notices, monkeypatch):
    from adapters import per_agent_bot
    monkeypatch.setattr(per_agent_bot, "_token_provider", {"zq1688-second": "xoxb-dedicated"}.get)
    _restricted(slack)
    slack.http.profiles["U1"] = OTHER
    _say(slack, "hello", dm=False)
    assert [n[:2] for n in notices()] == [(SHARED_TOKEN, "DU1")]


def test_the_notice_follows_a_request_renewed_while_it_was_decided(slack, notices, monkeypatch):
    _restricted(slack)
    _sign_in(slack, OTHER)
    decide = slack.db.decide_access_request

    def renewed(*a):
        slack.db.upsert_access_request(AGENT, OTHER, "slack", identity={
            "requester_channel_id": "U5", "requester_chat_id": "DU5"})
        return decide(*a)

    monkeypatch.setattr(slack.db, "decide_access_request", renewed)
    assert [n[:2] for n in notices()] == [(SHARED_TOKEN, "DU5")]


def test_a_channel_request_skips_a_bot_that_does_not_know_the_person(slack, notices, monkeypatch):
    from adapters import per_agent_bot
    monkeypatch.setattr(per_agent_bot, "_token_provider", lambda agent: "xoxb-dedicated")
    slack.http.members["xoxb-dedicated"] = set()
    slack.errors_expected = True        # open_dm_channel logs Slack's refusal
    _restricted(slack)
    slack.http.profiles["U1"] = OTHER
    _say(slack, "hello", dm=False)
    assert [n[:2] for n in notices()] == [(SHARED_TOKEN, "DU1")]


def test_a_row_without_an_id_is_still_found_by_its_address(slack, notices):
    _restricted(slack)
    slack.db.upsert_access_request(AGENT, OTHER, "slack")
    slack.http.profiles["U7"] = OTHER
    assert [n[:2] for n in notices()] == [(SHARED_TOKEN, "DU7")]


def test_another_channels_request_never_goes_to_slack(slack, notices):
    """Telegram records an id too, and finds the person by its own chat link."""
    slack.db.upsert_access_request(AGENT, OTHER, "telegram", identity={"requester_channel_id": "U1"})
    assert notices() == []
    assert (notices.audit[0]["channel"], notices.audit[0]["success"]) == ("telegram", False)
    assert "No Telegram bot" in notices.audit[0]["error"]


def test_a_blocked_person_gets_no_notice(slack, notices):
    _restricted(slack)
    _sign_in(slack, OTHER)
    _run("INSERT INTO channel_client_blocks (id, agent_name, channel, client_id, blocked_at) "
         "VALUES ('b1', :a, 'slack', 'U1', '2026-12-01T00:00:00Z')", a=AGENT)
    assert notices() == []
    assert "recipient_blocked" in notices.audit[0]["error"]


@pytest.mark.parametrize("broken", ["open", "post"])
def test_a_failure_writes_the_audit_row_and_keeps_the_approval(slack, notices, monkeypatch, broken):
    from services.slack_service import slack_service

    async def fail(*a, **k):
        raise RuntimeError("slack is down")

    _restricted(slack)
    _sign_in(slack, OTHER)
    monkeypatch.setattr(slack_service, "open_dm_channel" if broken == "open" else "send_message", fail)
    assert notices() == []
    assert (notices.audit[0]["success"], notices.audit[0]["error"]) == (False, "slack is down")
    assert notices.result.status == "approved"
    assert slack.db.email_has_agent_access(AGENT, OTHER)


def test_a_denial_sends_nothing(slack, notices):
    _restricted(slack)
    _sign_in(slack, OTHER)
    assert notices(approve=False) == []
    assert notices.result.status == "denied" and notices.audit == []


REVISION = "0135_slack_sign_ins"


def test_both_migration_tracks_make_the_same_table():
    import importlib.util
    from db import migrations, schema

    assert [n for n, _ in migrations.MIGRATIONS].count("slack_sign_ins") == 1
    path = _BACKEND / "migrations" / "versions" / f"{REVISION}.py"
    spec = importlib.util.spec_from_file_location("rev_1688", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.revision == REVISION

    def shape(build):
        conn = sqlite3.connect(":memory:")
        build(conn)
        build(conn)     # both run again over an existing table
        return [r[1:] for r in conn.execute("PRAGMA table_info(slack_sign_ins)")]

    def alembic(conn):
        mod.op = SimpleNamespace(execute=conn.execute)
        mod.upgrade()

    fresh = shape(lambda c: c.execute(schema.TABLES["slack_sign_ins"]))
    assert [c[0] for c in fresh] == ["team_id", "slack_user_id", "verified_email", "verified_at"]
    assert shape(lambda c: dict(migrations.MIGRATIONS)["slack_sign_ins"](c.cursor(), c)) == fresh
    assert shape(alembic) == fresh


def test_the_typed_code_is_never_logged(slack, caplog):
    with caplog.at_level(logging.DEBUG):
        _say(slack, f"login {OWNER}")
        _say(slack, _wrong(slack.codes[OWNER]))
        _say(slack, slack.codes[OWNER])
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert slack.codes[OWNER] not in text and not re.search(r"login \d{6}", text)
