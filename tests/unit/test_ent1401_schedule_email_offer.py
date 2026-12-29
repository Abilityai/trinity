"""The Schedules tab can switch emailed results back on (abilityai/trinity-enterprise#1401).

The server says, on every schedule read, whether THIS caller may try to turn
result mail on for themselves (`ScheduleResponse.can_email_results`), and the
turn-on route refuses where that read says no. One rule decides both
(`schedule_result_email.can_start`), so the control a client shows and the
answer it gets cannot disagree.

Pinned:

1. the read carries the verdict on list, get and create (and a response built
   outside a handler): true for a person at
   the owner tier with an address on an instance that can deliver (a JWT or
   the person's own user-scoped key); false for a person the agent is shared
   with, the agent's own key, an account with no address, and an instance that
   cannot deliver (the real `can_deliver()` on the console provider included);
2. on an instance that cannot deliver, turning it on is refused with
   `email_unavailable` before anything is sent, stored or audited;
3. the read is true exactly when the turn-on is accepted, over every
   combination of delivery and address; availability that changes between the
   read and the press is refused at the press;
4. a schedule already emailed on an instance that can no longer deliver still
   reads as emailed, offers no start, and can always be stopped;
5. a schedule whose mail stopped by itself can be turned on again, and that
   clears why it stopped;
5b. a delivery check that fails (raises) offers nothing on the read and is the
   same `email_unavailable` refusal on the turn-on, never a 500;
6. neither the read nor the turn-on asks `can_deliver()` on the event loop.

Module: src/backend/services/schedule_result_email.py, src/backend/routers/schedules.py
"""
from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text

from database import db
from db.engine import get_engine
from db_models import McpApiKeyCreate
from services import email_service as email_module
from services.settings_service import settings_service
from unit import test_ent1391_schedule_result_email as t1391
from unit.test_ent1391_schedule_result_email import BODY, call, created, email_me, stored

# The #1391 suite's fixtures, shared (bound here so pytest finds them).
client, world, mails, audited = t1391.client, t1391.world, t1391.mails, t1391.audited

pytestmark = pytest.mark.unit


@pytest.fixture
def delivery(mails, monkeypatch):
    """Whether this instance can deliver, as `email_service.can_deliver()` answers."""
    state = {"on": True}
    monkeypatch.setattr(email_module.email_service, "can_deliver", lambda: state["on"])
    return state


def _offer(resp):
    assert resp.status_code in (200, 201), resp.text
    body = resp.json()
    assert "can_email_results" in body, body
    return body["can_email_results"]


def _list_offer(client, world, who, sid):
    resp = call(client, world, who, "GET")
    assert resp.status_code == 200, resp.text
    [row] = [r for r in resp.json() if r["id"] == sid]
    assert "can_email_results" in row, row
    return row["can_email_results"]


def _clear_email(user_id):
    with get_engine().begin() as conn:
        conn.execute(text("UPDATE users SET email = NULL WHERE id = :id"), {"id": user_id})


# ---- 1. the read carries the verdict -----------------------------------------------------

def test_the_owner_reads_true_on_list_get_and_create(client, world, delivery):
    resp = call(client, world, "owner", "POST", json=BODY)
    assert _offer(resp) is True
    sid = resp.json()["id"]
    assert _offer(call(client, world, "owner", "GET", f"/{sid}")) is True
    assert _list_offer(client, world, "owner", sid) is True


def test_the_owners_own_user_key_reads_true(client, world, delivery):
    sid = created(client, world)
    user_key = db.create_mcp_api_key(world.owner.username, McpApiKeyCreate(name="own key")).api_key
    resp = client.get(f"/api/agents/{world.agent}/schedules/{sid}",
                      headers={"Authorization": f"Bearer {user_key}"})
    assert _offer(resp) is True


def test_a_shared_person_and_the_agent_key_read_false(client, world, delivery):
    sid = created(client, world)
    assert _offer(call(client, world, "mate", "GET", f"/{sid}")) is False
    assert _list_offer(client, world, "mate", sid) is False
    assert _offer(call(client, world, "key", "GET", f"/{sid}")) is False
    assert _list_offer(client, world, "key", sid) is False


def test_an_instance_that_cannot_deliver_reads_false(client, world, delivery):
    sid = created(client, world)
    delivery["on"] = False
    assert _offer(call(client, world, "owner", "GET", f"/{sid}")) is False
    assert _list_offer(client, world, "owner", sid) is False


def test_an_account_with_no_address_reads_false(client, world, delivery):
    sid = created(client, world)
    _clear_email(world.owner.id)
    assert _offer(call(client, world, "owner", "GET", f"/{sid}")) is False


def test_the_console_provider_with_no_relay_reads_false(client, world, monkeypatch):
    """The real `can_deliver()`, not a stand-in: the open-source default."""
    monkeypatch.setattr(settings_service, "get_email_provider", lambda: "console")
    monkeypatch.setattr(email_module, "_relay", None)
    assert email_module.email_service.can_deliver() is False
    sid = created(client, world)
    assert _offer(call(client, world, "owner", "GET", f"/{sid}")) is False
    assert _list_offer(client, world, "owner", sid) is False


def test_a_response_built_outside_a_handler_reads_the_same_verdict(client, world, delivery):
    """`_schedule_response` with no view (a sync caller) reads it itself."""
    from models import User
    from routers import schedules as schedules_router

    sid = created(client, world)
    schedule = db.get_schedule(sid)
    owner = User(id=world.owner.id, username=world.owner.username, email=world.owner.email, role="creator")
    mate = User(id=world.mate.id, username=world.mate.username, email=world.mate.email, role="operator")
    assert schedules_router._schedule_response(schedule, world.agent, owner).can_email_results is True
    assert schedules_router._schedule_response(schedule, world.agent, mate).can_email_results is False
    delivery["on"] = False
    assert schedules_router._schedule_response(schedule, world.agent, owner).can_email_results is False


# ---- 2. refused where nothing can be delivered ---------------------------------------------

def test_turning_it_on_where_nothing_can_be_delivered_is_refused(client, world, delivery, audited):
    sid = created(client, world)
    delivery["on"] = False
    audited.clear()
    resp = email_me(client, world, sid)
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["code"] == "email_unavailable"
    assert resp.json()["detail"]["message"].startswith("Nothing was set up")
    assert stored(sid)["email_results_user_id"] is None
    assert delivery is not None and audited == []


def test_nothing_is_sent_when_it_is_refused(client, world, delivery, mails):
    sid = created(client, world)
    delivery["on"] = False
    assert email_me(client, world, sid).status_code == 422
    assert mails.sent == []


# ---- 3. the read and the turn-on agree -----------------------------------------------------

@pytest.mark.parametrize("delivers", [True, False])
@pytest.mark.parametrize("has_address", [True, False])
def test_the_read_is_true_exactly_when_turning_it_on_is_accepted(client, world, delivery,
                                                                 delivers, has_address):
    sid = created(client, world)
    delivery["on"] = delivers
    if not has_address:
        _clear_email(world.owner.id)
    offered = _offer(call(client, world, "owner", "GET", f"/{sid}"))
    accepted = email_me(client, world, sid).status_code == 200
    assert offered is accepted
    assert accepted is (delivers and has_address)


def test_delivery_lost_between_the_read_and_the_press_is_refused(client, world, delivery, mails):
    sid = created(client, world)
    assert _offer(call(client, world, "owner", "GET", f"/{sid}")) is True
    delivery["on"] = False
    resp = email_me(client, world, sid)
    assert resp.status_code == 422 and resp.json()["detail"]["code"] == "email_unavailable"
    assert stored(sid)["email_results_user_id"] is None and mails.sent == []


# ---- 4. an upgraded instance: already emailed, can no longer deliver ----------------------

def test_an_emailed_schedule_without_delivery_reads_emailed_and_can_be_stopped(client, world, delivery):
    sid = created(client, world)
    assert email_me(client, world, sid).status_code == 200
    delivery["on"] = False
    read = call(client, world, "owner", "GET", f"/{sid}").json()
    assert (read["email_results"], read["email_results_to_me"], read["can_email_results"]) == (True, True, False)
    assert email_me(client, world, sid, enabled=False).status_code == 200
    assert stored(sid)["email_results_user_id"] is None


# ---- 5. a schedule whose mail stopped by itself ------------------------------------------

def test_a_schedule_whose_mail_stopped_can_be_turned_on_again(client, world, delivery):
    sid = created(client, world)
    why = "Result emails stopped: the person who turned them on no longer manages this agent."
    with get_engine().begin() as conn:
        conn.execute(text("UPDATE agent_schedules SET email_results_error = :e, "
                          "email_results_error_at = '2026-11-30T09:00:00Z' WHERE id = :sid"),
                     {"e": why, "sid": sid})
    assert stored(sid)["email_results_error"] == why
    before = call(client, world, "owner", "GET", f"/{sid}").json()
    assert (before["email_results"], before["email_results_error"], before["can_email_results"]) == (False, why, True)
    assert email_me(client, world, sid).status_code == 200
    row = stored(sid)
    assert (row["email_results_error"], row["email_results_error_at"]) == (None, None)
    assert call(client, world, "owner", "GET", f"/{sid}").json()["email_results_to_me"] is True


# ---- 5b. a check that fails offers and accepts nothing ---------------------------------------

def _raising(monkeypatch):
    def can_deliver():
        raise RuntimeError("provider settings unreadable")
    monkeypatch.setattr(email_module.email_service, "can_deliver", can_deliver)


def test_a_failed_delivery_check_reads_false(client, world, delivery, monkeypatch):
    sid = created(client, world)
    _raising(monkeypatch)
    assert _offer(call(client, world, "owner", "GET", f"/{sid}")) is False
    assert _list_offer(client, world, "owner", sid) is False


def test_a_failed_delivery_check_refuses_the_turn_on(client, world, delivery, mails, audited, monkeypatch):
    sid = created(client, world)
    _raising(monkeypatch)
    audited.clear()
    resp = email_me(client, world, sid)
    assert resp.status_code == 422, resp.text
    assert resp.json()["detail"]["code"] == "email_unavailable"
    assert stored(sid)["email_results_user_id"] is None
    assert mails.sent == [] and audited == []


# ---- 6. off the event loop ---------------------------------------------------------------

def test_neither_the_read_nor_the_turn_on_asks_on_the_event_loop(client, world, mails, monkeypatch):
    calls = []

    def can_deliver():
        try:
            asyncio.get_running_loop()
            calls.append("on the loop")
        except RuntimeError:
            calls.append("in a thread")
        return True

    monkeypatch.setattr(email_module.email_service, "can_deliver", can_deliver)
    sid = created(client, world)
    calls.clear()
    assert call(client, world, "owner", "GET").status_code == 200
    assert calls and set(calls) == {"in a thread"}, calls
    calls.clear()
    assert email_me(client, world, sid).status_code == 200
    assert calls and set(calls) == {"in a thread"}, calls
