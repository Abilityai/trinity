"""An emailed schedule on an instance that cannot send mail (#4969).

A schedule stored as emailed before turning result mail on was refused where
nothing can be delivered (abilityai/trinity-enterprise#1401), or one whose
instance lost its email provider later, kept reading "Each run's result is
emailed" while each run only reached the backend log through the console
provider and was counted as mailed. Pinned, on the real email service (the
console provider and no relay, the open-source default), the real routes and
the real terminal chokepoint:

1. every schedule read says no mail goes (`email_results_undeliverable`), to
   every viewer, on list, get and a response built outside a handler; the
   setting is kept and still reads as emailed;
2. a finished run of such a schedule sends nothing (no console "mail") and
   records why on the schedule, through the terminal chokepoint and through
   the scheduler's dropped-retry notice alike; the setting is kept;
3. once a provider exists the read stops saying so with no restart, the same
   run reported again is mailed once and clears the note, and a later run is
   mailed;
4. a run already mailed and reported again after the provider went away gets
   no note and no second mail;
5. the existing order still holds: a person who lost access is still cleared,
   and a failed attempt the scheduler will retry leaves the note alone;
6. a delivery check that itself raises claims nothing: the read does not say
   no mail goes, and the run is still handed to the send path; a relay that
   cannot say whether it is available counts as no relay, as the send treats it;
7. a schedule that is not emailed, or an instance that can deliver, reads false;
8. the read asks the instance once per request, in a worker thread, only when
   it needs the answer, and its query count does not grow with the number of
   emailed schedules.

Module: src/backend/services/schedule_result_email.py, src/backend/routers/schedules.py
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from database import db
from models import User
from query_counter import count_queries
from routers import schedules as schedules_router
from services import email_service as email_module
from services import schedule_result_email as sre
from services.settings_service import settings_service
from unit import test_ent1391_schedule_result_email as t1391
from unit.test_ent1391_schedule_result_email import (
    _dropped, _person, call, created, finish, run_row, set_retries, stored,
)

# The #1391 suite's fixtures, shared (bound here so pytest finds them).
client, world = t1391.client, t1391.world

pytestmark = pytest.mark.unit

CONSOLE_LINE = "EMAIL (console mode)"


@pytest.fixture
def instance(monkeypatch):
    """The real email service on the console provider with no relay, so the
    real `can_deliver()` answers no. ``.provider = True`` stands in for a
    provider set up later (it delivers); ``"raise"`` makes the check itself
    fail. Every `send_html` call is recorded, and without a provider it goes
    on to the real one (the console). ``.checks`` says where each delivery
    check ran."""
    monkeypatch.setattr(settings_service, "get_email_provider", lambda: "console")
    monkeypatch.setattr(email_module, "_relay", None)
    service = email_module.email_service
    real_can, real_send = service.can_deliver, service.send_html
    state = SimpleNamespace(provider=False, sent=[], checks=[])

    def can_deliver():
        try:
            asyncio.get_running_loop()
            state.checks.append("on the loop")
        except RuntimeError:
            state.checks.append("in a thread")
        if state.provider == "raise":
            raise RuntimeError("provider settings unreadable")
        return True if state.provider is True else real_can()

    async def send_html(to, subject, **kw):
        state.sent.append({"to": to, "subject": subject, **kw})
        if state.provider is True:
            return True
        return await real_send(to, subject, **kw)

    monkeypatch.setattr(service, "can_deliver", can_deliver)
    monkeypatch.setattr(service, "send_html", send_html)
    assert real_can() is False
    return state


def emailed_before_the_rule(sid, user_id):
    """What `enable` stored before it refused an instance that cannot deliver."""
    db.set_schedule_email_results(sid, user_id)


def read(client, world, who, sid):
    resp = call(client, world, who, "GET", f"/{sid}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def listed(client, world, who, sid):
    resp = call(client, world, who, "GET")
    assert resp.status_code == 200, resp.text
    [row] = [r for r in resp.json() if r["id"] == sid]
    return row


def _user(person, role):
    return User(id=person.id, username=person.username, email=person.email, role=role)


# ---- 1. the read says so, to every viewer -------------------------------------------------

def test_every_read_says_no_mail_goes_and_keeps_the_setting(client, world, instance):
    sid = created(client, world)
    emailed_before_the_rule(sid, world.owner.id)
    for who in ("owner", "mate", "key"):
        for row in (read(client, world, who, sid), listed(client, world, who, sid)):
            assert row.get("email_results_undeliverable") is True, (who, row)
            assert row["email_results"] is True, (who, row)
            assert row["can_email_results"] is False, (who, row)
            if who != "key":                                    # a key's "you" is its acting person
                assert row["email_results_to_me"] is (who == "owner"), (who, row)
    assert stored(sid)["email_results_user_id"] == world.owner.id


def test_a_response_built_outside_a_handler_says_the_same(client, world, instance):
    sid = created(client, world)
    emailed_before_the_rule(sid, world.owner.id)
    schedule = db.get_schedule(sid)
    for user in (_user(world.owner, "creator"), _user(world.mate, "operator")):
        built = schedules_router._schedule_response(schedule, world.agent, user)
        assert (built.email_results, getattr(built, "email_results_undeliverable", None), built.can_email_results) == (
            True, True, False), user.username


# ---- 2. a run sends nothing and says why -----------------------------------------------------

def test_a_finished_run_sends_nothing_and_records_why(client, world, instance, caplog):
    sid = created(client, world)
    emailed_before_the_rule(sid, world.owner.id)
    with caplog.at_level(logging.INFO):
        finish(world, run_row(world, sid, response="the result"))
    assert CONSOLE_LINE not in caplog.text
    assert instance.sent == []
    row = stored(sid)
    assert (row["email_results_user_id"], row["email_results_error"]) == (world.owner.id, sre.NO_PROVIDER)
    seen = read(client, world, "owner", sid)
    assert (seen["email_results"], seen["email_results_error"]) == (True, sre.NO_PROVIDER)
    # The leg itself does not report it as mailed.
    with caplog.at_level(logging.INFO):
        mailed = asyncio.run(sre.deliver(execution_id=run_row(world, sid, response="again"), status="success"))
    assert mailed is False and CONSOLE_LINE not in caplog.text and instance.sent == []


def test_a_dropped_retry_notice_sends_nothing_and_records_why(client, world, instance):
    sid = created(client, world)
    emailed_before_the_rule(sid, world.owner.id)
    set_retries(sid, 2)
    first = run_row(world, sid, status="failed", error="network blip", attempt=1)
    finish(world, first, status="failed")                       # held back for the retry
    resp = _dropped(first)
    assert resp.status_code == 200 and resp.json() == {"mailed": False}
    assert instance.sent == []
    row = stored(sid)
    assert (row["email_results_user_id"], row["email_results_error"]) == (world.owner.id, sre.NO_PROVIDER)


# ---- 3. a provider set up later ---------------------------------------------------------------

def test_once_a_provider_exists_mail_resumes_by_itself(client, world, instance):
    sid = created(client, world)
    emailed_before_the_rule(sid, world.owner.id)
    eid = run_row(world, sid, response="the result")
    finish(world, eid)
    assert instance.sent == [] and stored(sid)["email_results_error"] == sre.NO_PROVIDER

    instance.provider = True                                    # an admin set one up; no restart
    assert read(client, world, "owner", sid).get("email_results_undeliverable") is False
    finish(world, eid)                                          # the same run reported again
    assert [m["to"] for m in instance.sent] == [world.owner.email]
    assert stored(sid)["email_results_error"] is None
    finish(world, eid)                                          # once only
    assert len(instance.sent) == 1
    finish(world, run_row(world, sid, response="next"))
    assert len(instance.sent) == 2


# ---- 4. a run already mailed ------------------------------------------------------------------

def test_a_run_already_mailed_gets_no_note_after_the_provider_went(client, world, instance):
    instance.provider = True
    sid = created(client, world)
    emailed_before_the_rule(sid, world.owner.id)
    done = run_row(world, sid, response="ok")
    finish(world, done)
    failed = run_row(world, sid, status="failed", error="blip", attempt=1)
    finish(world, failed, status="failed")                      # no retries: mailed now
    assert len(instance.sent) == 2 and stored(sid)["email_results_error"] is None

    instance.provider = False                                   # the provider went away
    finish(world, done)                                         # a second completion report
    finish(world, failed, status="failed")
    assert _dropped(failed).json() == {"mailed": False}         # and a dropped-retry notice
    assert len(instance.sent) == 2
    assert stored(sid)["email_results_error"] is None


# ---- 5. the existing order -------------------------------------------------------------------

def test_a_person_who_lost_access_is_still_cleared(client, world, instance):
    stranger = _person("operator")                              # manages nothing here
    sid = created(client, world)
    emailed_before_the_rule(sid, stranger.id)
    finish(world, run_row(world, sid, response="ok"))
    row = stored(sid)
    assert (row["email_results_user_id"], row["email_results_error"]) == (None, sre.LOST_ACCESS)
    assert instance.sent == []


def test_a_failed_attempt_with_a_retry_coming_leaves_the_note_alone(client, world, instance):
    sid = created(client, world)
    emailed_before_the_rule(sid, world.owner.id)
    earlier = "You reached today's limit of result emails for this address."
    db.record_schedule_email_results_outcome(sid, earlier)
    set_retries(sid, 2)
    finish(world, run_row(world, sid, status="failed", error="network blip", attempt=1), status="failed")
    assert stored(sid)["email_results_error"] == earlier
    assert instance.sent == []


# ---- 6. a check that cannot answer claims nothing ----------------------------------------------

def test_a_delivery_check_that_raises_claims_nothing(client, world, instance):
    instance.provider = "raise"
    sid = created(client, world)
    emailed_before_the_rule(sid, world.owner.id)
    for who in ("owner", "mate"):
        row = read(client, world, who, sid)
        assert (row.get("email_results_undeliverable"), row["can_email_results"]) == (False, False), who
    finish(world, run_row(world, sid, response="ok"))
    assert len(instance.sent) == 1                              # handed to the send path as before
    assert stored(sid)["email_results_error"] != sre.NO_PROVIDER


def test_a_relay_that_cannot_say_whether_it_is_available_counts_as_none(client, world, instance, monkeypatch):
    def available():
        raise RuntimeError("relay status unreadable")
    relay_send = AsyncMock(return_value=True)
    monkeypatch.setattr(email_module, "_relay", {"available": available, "send": relay_send})
    assert email_module.email_service.can_deliver() is False   # the real check, through the relay
    sid = created(client, world)
    emailed_before_the_rule(sid, world.owner.id)
    assert read(client, world, "owner", sid).get("email_results_undeliverable") is True
    finish(world, run_row(world, sid, response="ok"))
    assert instance.sent == [] and relay_send.await_count == 0
    assert stored(sid)["email_results_error"] == sre.NO_PROVIDER


# ---- 7. nothing to say -----------------------------------------------------------------------

def test_a_schedule_not_emailed_or_an_instance_that_delivers_reads_false(client, world, instance):
    sid = created(client, world)
    for who in ("owner", "mate"):
        assert read(client, world, who, sid).get("email_results_undeliverable") is False
    emailed_before_the_rule(sid, world.owner.id)
    instance.provider = True
    for who in ("owner", "mate"):
        assert read(client, world, who, sid).get("email_results_undeliverable") is False


# ---- 8. cost ---------------------------------------------------------------------------------

def test_the_read_asks_once_per_request_in_a_thread_and_does_not_grow(client, world, instance):
    sids = [created(client, world, name=f"Digest {n}") for n in range(5)]
    instance.checks.clear()
    assert call(client, world, "mate", "GET").status_code == 200
    assert instance.checks == []                                # nothing emailed: nothing to ask

    emailed_before_the_rule(sids[0], world.owner.id)
    counts = {}
    for who in ("mate", "owner"):
        instance.checks.clear()
        with count_queries() as small:
            assert call(client, world, who, "GET").status_code == 200
        assert instance.checks == ["in a thread"], (who, instance.checks)
        counts[who] = small
    for sid in sids[1:]:
        emailed_before_the_rule(sid, world.owner.id)
    for who in ("mate", "owner"):
        instance.checks.clear()
        with count_queries() as large:
            rows = call(client, world, who, "GET").json()
        assert instance.checks == ["in a thread"], (who, instance.checks)
        assert large.count == counts[who].count, large.report()
        assert all(r.get("email_results_undeliverable") for r in rows if r["id"] in sids)
