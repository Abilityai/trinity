"""abilityai/trinity-enterprise#1396 — the channel tool list is a visitor's.

What a person can do through Slack, Telegram or WhatsApp depends on who is
writing, not on the channel. A turn whose sender the router matched to an
account (`source_matched_user_id`, abilityai/trinity-enterprise#1625) is rated as that
account, so its role decides what the turn may use: the owner or an admin has
everything, a seated person has the agent in full, a shared person keeps the
shared limits (no shell). Such a turn never carries the channel list
(`channel_allowed_tools`). Only a visitor, a sender with no account behind the
message, gets it: a direct-message sender who has not signed in with a code
(on Slack too, abilityai/trinity-enterprise#1688), and every message in a group
or a Slack channel.

Every test drives the real router (`_handle_message_inner`) with the real
adapters' identity code, through the #1625 harness: the dispatch records the
RUNNING row from the keywords the router handed it, and the row is rated by
the real `turn_actor` and answered by the real `turn_tier_answer`, the answer
the agent's guard asks for at tool time.

The pin that matters: for one message, "the router attached the list" and
"the rating says visitor" are the same fact. If they ever disagree, a matched
person loses tools they hold, or a visitor runs without the visitor's list.
"""

from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))

import test_ent1625_door_match_tier as h  # the #1625 router harness

# Its fixtures, bound here so pytest finds them in this module.
db_backend, world, channel, _real_routers_auth = h.db_backend, h.world, h.channel, h._real_routers_auth
ADMIN = h.ADMIN
AGENT = h.AGENT
MATE = h.MATE
OWNER = h.OWNER
OWNER_TIER = h.OWNER_TIER
SEATED = h.SEATED
STRANGER = h.STRANGER
TG = h.TG
VISITOR = h.VISITOR
WA = h.WA
_message = h._message
_rated = h._rated
_slack = h._slack
_slack_dm = h._slack_dm
_slack_user = h._slack_user
_telegram = h._telegram
_tg_dm = h._tg_dm
_turn = h._turn
_whatsapp = h._whatsapp
_EMAIL = h.EMAIL

pytestmark = pytest.mark.unit

DEFAULT_LIST = ["WebSearch", "WebFetch"]


def _sent(channel):
    """The list the router handed the dispatch for the last turn."""
    return channel.calls[-1].get("allowed_tools")


def _answer(world, eid):
    from services import turn_tier_service
    return turn_tier_service.turn_tier_answer(world.db, AGENT, eid)


def _slack_channel():
    """The same Slack sender in a channel: shared, so nobody is matched."""
    return _message("U0FAKE1", channel_id="C0FAKE1", metadata={"team_id": h.TEAM, "is_dm": False})


def _seat(world, who):
    """`who` is seated on the agent with reach: both private answers say so,
    and they can open the agent, as a seat lets them."""
    from services import turn_tier_service as T
    uid = world.ids[who]
    world.db.share_agent(AGENT, OWNER, _EMAIL[who])
    T.register_person_match_provider(lambda db, user_id, agent: user_id == uid and agent == AGENT)
    T.register_seat_reach_provider(lambda db, user_id, agent: user_id == uid and agent == AGENT)


def _visitor_shell_on(world):
    """The owner lets visitors run the shell: the setting a matched person
    must never inherit by losing the list."""
    assert world.db.set_guardrails_config(AGENT, {"visitor_shell": True})


# -- a matched person carries no list; their role decides --------------------

@pytest.mark.parametrize("who", [OWNER, ADMIN])
def test_owner_or_admin_on_telegram_after_login_has_no_list_and_full_reach(world, channel, who):
    eid = _turn(channel, _telegram(), _tg_dm(TG[who]))
    assert _sent(channel) is None
    assert _rated(world, eid) == OWNER_TIER
    assert _answer(world, eid)["shell"] is True


def test_owner_on_whatsapp_after_login_has_no_list(world, channel):
    eid = _turn(channel, _whatsapp(), _message(WA[OWNER], channel_id=WA[OWNER],
                                                metadata={"agent_name": AGENT}))
    assert _sent(channel) is None
    assert _rated(world, eid) == OWNER_TIER


@pytest.mark.parametrize("who", [OWNER, ADMIN])
def test_owner_or_admin_on_slack_after_sign_in_has_no_list_and_full_reach(world, channel, monkeypatch, who):
    """abilityai/trinity-enterprise#1688: the redeemed code matches the account."""
    world.db.set_slack_sign_in(h.TEAM, "U0FAKE1", _EMAIL[who])
    eid = _turn(channel, _slack(monkeypatch, _slack_user(_EMAIL[STRANGER])), _slack_dm())
    assert _sent(channel) is None
    assert _rated(world, eid) == OWNER_TIER
    assert _answer(world, eid)["shell"] is True


def test_seated_person_has_no_list_and_the_seat_reach_applies(world, channel):
    _seat(world, SEATED)
    eid = _turn(channel, _telegram(), _tg_dm(TG[SEATED]))
    assert _sent(channel) is None
    assert _rated(world, eid) == ("owner", "seat", world.ids[SEATED])
    assert _answer(world, eid)["shell"] is True


def test_shared_person_has_no_list_and_still_no_shell(world, channel):
    """The list's absence does not widen a shared person: with the owner's
    `visitor_shell` on, a visitor's turn has the shell, and the shared
    person's turn, which carries no list, still has none."""
    _visitor_shell_on(world)
    eid = _turn(channel, _telegram(), _tg_dm(TG[MATE]))
    assert _sent(channel) is None
    assert _rated(world, eid) == ("share", "person", world.ids[MATE])
    answer = _answer(world, eid)
    assert answer["shell"] is False
    assert answer["kind"] == "person"

    visitor = _turn(channel, _telegram(), _tg_dm("2999"))
    assert _sent(channel) == DEFAULT_LIST
    assert _answer(world, visitor)["shell"] is True    # the switch is really on


# -- a visitor gets the list -------------------------------------------------

def test_unmatched_telegram_sender_gets_the_list(world, channel):
    eid = _turn(channel, _telegram(), _tg_dm("2999"))
    assert _sent(channel) == DEFAULT_LIST
    assert _rated(world, eid) == VISITOR


def test_a_stranger_with_a_login_but_no_access_gets_the_list(world, channel):
    eid = _turn(channel, _telegram(), _tg_dm(TG[STRANGER]))
    assert _sent(channel) == DEFAULT_LIST
    assert _rated(world, eid) == VISITOR


@pytest.mark.parametrize("who", [OWNER, ADMIN, MATE])
def test_a_slack_sender_known_by_the_profile_address_only_gets_the_list(world, channel, monkeypatch, who):
    adapter = _slack(monkeypatch, _slack_user(_EMAIL[who]))
    eid = _turn(channel, adapter, _slack_dm())
    assert _sent(channel) == DEFAULT_LIST
    assert _rated(world, eid) == VISITOR


def test_a_slack_channel_message_gets_the_list_even_from_a_signed_in_owner(world, channel, monkeypatch):
    world.db.set_slack_sign_in(h.TEAM, "U0FAKE1", _EMAIL[OWNER])
    eid = _turn(channel, _slack(monkeypatch, _slack_user(_EMAIL[OWNER])), _slack_channel())
    assert _sent(channel) == DEFAULT_LIST
    assert _rated(world, eid) == VISITOR


def test_a_group_message_gets_the_list_even_from_the_owner(world, channel):
    world.db.set_access_policy(AGENT, require_email=False, open_access=True, group_auth_mode="none")
    message = _message(TG[OWNER], channel_id="-1001",
                       metadata={"agent_name": AGENT, "is_group": True, "chat_type": "supergroup"})
    eid = _turn(channel, _telegram(), message)
    assert _sent(channel) == DEFAULT_LIST
    assert _rated(world, eid) == VISITOR


# -- the router's match and the rating are one fact ---------------------------

def _cases(world, monkeypatch):
    def tg(sender, chat_type="private"):
        return _telegram(), _tg_dm(sender, chat_type=chat_type)
    yield "tg-owner", tg(TG[OWNER])
    yield "tg-admin", tg(TG[ADMIN])
    yield "tg-mate", tg(TG[MATE])
    yield "tg-stranger", tg(TG[STRANGER])
    yield "tg-unlinked", tg("2999")
    yield "tg-not-private", tg(TG[OWNER], chat_type="channel")
    yield "wa-owner", (_whatsapp(), _message(WA[OWNER], channel_id=WA[OWNER],
                                             metadata={"agent_name": AGENT}))
    yield "wa-unlinked", (_whatsapp(), _message("whatsapp:+15559999999",
                                                channel_id="whatsapp:+15559999999",
                                                metadata={"agent_name": AGENT}))
    yield "slack-owner", (_slack(monkeypatch, _slack_user(_EMAIL[OWNER])), _slack_dm())
    yield "slack-owner-signed-in", (_slack(monkeypatch, _slack_user(_EMAIL[OWNER])), _slack_dm())
    yield "slack-channel-signed-in", (_slack(monkeypatch, _slack_user(_EMAIL[OWNER])), _slack_channel())


def test_the_list_is_attached_exactly_when_the_rating_says_visitor(world, channel, monkeypatch):
    from services import turn_tier_service as T
    _seat(world, SEATED)
    cases = list(_cases(world, monkeypatch))
    cases.append(("tg-seated", (_telegram(), _tg_dm(TG[SEATED]))))
    seen = set()
    for name, (adapter, message) in cases:
        eid = _turn(channel, adapter, message)
        call = channel.calls[-1]
        # The router's channel is a door the rating reads the match on.
        assert call["triggered_by"] in T.DOOR_TRIGGERS, name
        tier, kind, _ = _rated(world, eid)
        visitor = (tier, kind) == ("share", "visitor")
        assert (_sent(channel) is not None) is visitor, name
        assert (call.get("source_matched_user_id") is None) is visitor, name
        seen.add(visitor)
        if name == "slack-owner":
            # The same sender after signing in (#1688), then in a channel.
            world.db.set_slack_sign_in(h.TEAM, "U0FAKE1", _EMAIL[OWNER])
    assert seen == {True, False}
