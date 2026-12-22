"""The agent's owner stops a schedule someone else created (abilityai/trinity-enterprise#1627).

Before this, the owner could switch such a schedule off (POST .../disable), with
no record and nobody told, but could not delete it without a take-over; its
webhook kept starting runs while it was off; and its creator could still edit,
switch on and delete it after losing access to the agent. Now:

* the agent's owner or an admin deletes any schedule on the agent; a person
  only: an agent's key keeps deleting only what its own owner created;
* an agent's key cannot edit or delete another person's schedule, on an
  admin-owned agent too;
* the creator changes their schedule only while they have access to the agent;
* an owner's edit is refused with a named reason (editing still needs a
  take-over);
* switching off a schedule someone else created stops its webhook (the URL is
  kept) and switching it on restores it;
* every switch and delete that changed something is an audit row;
* when someone other than the creator switches it off or deletes it, the
  creator is told: a notification on the agent, and a mail when this install
  can send one. Neither can fail the action.

Real routes, the real `get_current_user`, real JWTs and keys, on the unit
conftest's SQLite (the #4281 harness). Only the scheduler hop, the audit sink
and the mail provider are replaced.
"""

from __future__ import annotations

import secrets
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_4281_schedule_take_over import (  # noqa: E402,F401 — fixtures + harness
    BODY, _globals_of, _land_a_take_over_inside, _person, audit, call, client, code_of, sql,
    created, encryption_key, read, stored, take_over, world,
)

from database import db  # noqa: E402
from db_models import McpApiKeyCreate  # noqa: E402
from services.email_service import email_service  # noqa: E402

pytestmark = pytest.mark.unit

DISABLE_TITLE = "Schedule “{name}” was disabled"
DISABLE_NOTICE = ("{actor} disabled it, so it no longer runs. The person who created it can "
                  "enable it again on the Schedules tab.")
DELETE_TITLE = "Schedule “{name}” was deleted"
DELETE_NOTICE = ("{actor} deleted it, so it no longer runs. If this was a mistake, an admin can "
                 "restore it for a limited time.")
DISABLE_SUBJECT = "Your schedule was disabled"
DISABLE_MAIL = ("{actor} disabled your schedule “{name}” on the agent {agent}. It no longer runs. "
                "You can enable it again on the agent's Schedules tab.")
DELETE_SUBJECT = "Your schedule was deleted"
DELETE_MAIL = ("{actor} deleted your schedule “{name}” on the agent {agent}. It no longer runs. "
               "If this was a mistake, an admin can restore it for a limited time.")
OWNER = "The agent's owner"
EDIT_REFUSED = "Only the person who created this schedule can edit it. You can disable or delete it"
KEY_REFUSED = ("Another person created this schedule, so an agent's key can't edit or delete it. "
               "The agent's owner can delete it.")


@pytest.fixture
def mail(monkeypatch):
    """This install's own provider can send; what was sent is recorded."""
    sent = []

    async def send_html(to_email, subject, *, intro, paragraphs=None, cta=None, relay=None,
                        raise_refusal=False):
        sent.append({"to": to_email, "subject": subject, "intro": intro,
                     "paragraphs": paragraphs, "cta": cta, "relay": relay})
        return True

    monkeypatch.setattr(email_service, "send_html", send_html)
    monkeypatch.setattr(email_service, "_provider_can_deliver", lambda: True)
    return sent


def notices(agent):
    return [n for n in db.list_notifications(agent_name=agent) if n.category == "schedule"]


def actions(rows, *names):
    return [r for r in rows if r["event_action"] in names]


def _admin_owned():
    """An agent owned by an admin (the default install), shared with `mate`."""
    owner = _person("admin")
    mate = _person("operator", name="Mate Shared")
    agent = f"e1627-{uuid.uuid4().hex[:8]}"
    db.register_agent_owner(agent, owner.username)
    db.share_agent(agent, owner.username, mate.username)
    key = db.create_agent_mcp_api_key(agent, owner.username).api_key
    user_key = db.create_mcp_api_key(owner.username, McpApiKeyCreate(name="own key")).api_key
    return SimpleNamespace(agent=agent, owner=owner, mate=mate, admin=owner, key=key,
                           user_key=user_key)


def _second_share_holder(world):
    other = _person("operator", name="Other Shared")
    db.share_agent(world.agent, world.owner.username, other.username)
    world.other = other
    return other


def _webhook_call(token):
    """POST /api/webhooks/{token} through the real route; the scheduler hop is
    faked and only reached when the route lets the call through."""
    import routers.webhooks as wh

    reached = []

    class _Hop:
        def __init__(self, *a, **k): ...
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, **k):
            reached.append(url)
            return httpx.Response(202, json={})

    app = FastAPI()
    app.include_router(wh.router)
    original = wh.httpx.AsyncClient
    wh.httpx.AsyncClient = _Hop
    try:
        resp = TestClient(app).post(f"/api/webhooks/{token}")
    finally:
        wh.httpx.AsyncClient = original
    return resp, reached


# ---- delete ------------------------------------------------------------------------------


@pytest.mark.parametrize("who", ["owner", "user_key"])
def test_the_owner_deletes_a_schedule_a_shared_person_created(client, world, mail, who):
    sid = created(client, world)

    resp = call(client, world, who, "DELETE", f"/{sid}")

    assert resp.status_code == 204, resp.text
    assert stored(sid)["deleted_at"] is not None


def test_an_admin_who_is_not_the_owner_deletes_it(client, world, mail):
    sid = created(client, world)
    assert call(client, world, "admin", "DELETE", f"/{sid}").status_code == 204
    assert stored(sid)["deleted_at"] is not None


def test_a_share_holder_who_did_not_create_it_cannot_delete_it(client, world, mail):
    sid = created(client, world)
    other = _second_share_holder(world)
    world.other_jwt = other.jwt

    resp = client.request("DELETE", f"/api/agents/{world.agent}/schedules/{sid}",
                          headers={"Authorization": f"Bearer {other.jwt}"})

    assert resp.status_code == 403, resp.text
    assert stored(sid)["deleted_at"] is None


def test_the_agents_key_cannot_delete_a_shared_persons_schedule(client, world, mail):
    sid = created(client, world)

    resp = call(client, world, "key", "DELETE", f"/{sid}")

    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == {"code": "schedule_created_by_another_person",
                                     "message": KEY_REFUSED}
    assert stored(sid)["deleted_at"] is None


def test_the_agents_key_cannot_delete_an_admins_schedule_either(client, world, mail):
    """The owner's new delete is a person's: the key, which carries the owner's
    username, does not inherit it for a schedule an admin created."""
    sid = created(client, world, who="admin")

    resp = call(client, world, "key", "DELETE", f"/{sid}")

    assert resp.status_code == 403, resp.text
    assert stored(sid)["deleted_at"] is None


def test_the_owners_new_delete_right_is_a_persons_even_without_the_key_guard(client, world, mail, monkeypatch):
    """Two layers keep the key out: the router's key guard, and the delete
    writer's owner right, which the router hands to a person only. With the
    guard gone the writer still refuses the key."""
    import routers.schedules as schedules_router
    monkeypatch.setattr(schedules_router, "_refuse_key_change_of_another_persons_schedule",
                        lambda *a, **k: None)
    sid = created(client, world)

    resp = call(client, world, "key", "DELETE", f"/{sid}")

    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Cannot delete schedule - access denied"
    assert stored(sid)["deleted_at"] is None
    assert mail == [] and notices(world.agent) == []


def test_on_an_admin_owned_agent_the_key_cannot_delete_a_shared_persons_schedule(client, mail):
    w = _admin_owned()
    sid = created(client, w)

    resp = call(client, w, "key", "DELETE", f"/{sid}")

    assert resp.status_code == 403, resp.text
    assert code_of(resp) == "schedule_created_by_another_person"
    assert stored(sid)["deleted_at"] is None


def test_the_agents_key_still_deletes_a_schedule_its_owner_created(client, world, mail):
    sid = created(client, world, who="owner")
    assert call(client, world, "key", "DELETE", f"/{sid}").status_code == 204
    assert stored(sid)["deleted_at"] is not None


def test_a_creators_switch_authorized_before_a_take_over_cannot_land_after_it(client, world, mail, monkeypatch):
    """#4281's rule for the creator's other writes, kept for the switch the
    update route now makes: bound to the creator it authorized."""
    sid = created(client, world)

    # The live module dict, not `import db.schedules.crud`: after a test that
    # evicts `sys.modules` (test_1595) that names a module `db` does not use.
    fired = _land_a_take_over_inside(monkeypatch, _globals_of("switch_schedule"),
                                     "utc_now_iso", world, sid, "switch_schedule")

    resp = call(client, world, "mate", "PUT", f"/{sid}", json={"enabled": False})

    assert fired, "the take-over did not run inside the switch"
    assert resp.status_code == 403, resp.text
    assert stored(sid)["enabled"] == 1


def test_an_owners_delete_lands_only_on_the_creator_it_read(client, world, mail, monkeypatch):
    """A take-over between the delete's read and its write: the creator told
    would be the wrong person, so the delete does not land."""
    sid = created(client, world)
    import utils.helpers as helpers

    fired = _land_a_take_over_inside(monkeypatch, helpers, "utc_now_iso", world, sid,
                                     "delete_schedule_with_outcome")

    resp = call(client, world, "admin", "DELETE", f"/{sid}")

    assert fired, "the take-over did not run inside the delete"
    assert resp.status_code == 403, resp.text
    assert stored(sid)["deleted_at"] is None
    assert mail == [] and notices(world.agent) == []


# ---- access: the creator only while they have access ------------------------------------


def test_a_creator_removed_from_the_agent_cannot_change_their_schedule(client, world, mail):
    sid = created(client, world)
    assert call(client, world, "owner", "POST", f"/{sid}/disable").status_code == 200
    db.unshare_agent(world.agent, world.owner.username, world.mate.username)

    edit = call(client, world, "mate", "PUT", f"/{sid}",
                json={"enabled": True, "message": "after unshare"})
    delete = call(client, world, "mate", "DELETE", f"/{sid}")

    assert (edit.status_code, delete.status_code) == (404, 404)
    row = stored(sid)
    assert (row["enabled"], row["message"], row["deleted_at"]) == (0, BODY["message"], None)


# ---- edits stay the creator's -------------------------------------------------------------


def test_the_owners_edit_is_refused_with_a_reason_that_offers_the_take_over(client, world, mail):
    sid = created(client, world)

    resp = call(client, world, "owner", "PUT", f"/{sid}", json={"message": "mine now"})

    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == {
        "code": "schedule_edit_creator_only",
        "message": EDIT_REFUSED + ", or take it over to edit it."}
    assert stored(sid)["message"] == BODY["message"]


def test_the_take_over_is_not_offered_when_there_is_nothing_to_take_over(client, world, mail):
    """An admin's schedule already runs with owner access: no take-over."""
    sid = created(client, world, who="admin")

    resp = call(client, world, "owner", "PUT", f"/{sid}", json={"message": "mine now"})

    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == {"code": "schedule_edit_creator_only",
                                     "message": EDIT_REFUSED + "."}


@pytest.mark.parametrize("make", ["non_admin_owner", "admin_owner"])
def test_the_agents_key_cannot_edit_a_shared_persons_schedule(client, world, mail, make):
    w = world if make == "non_admin_owner" else _admin_owned()
    sid = created(client, w)

    resp = call(client, w, "key", "PUT", f"/{sid}", json={"message": "rewritten by the agent"})

    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == {"code": "schedule_created_by_another_person",
                                     "message": KEY_REFUSED}
    assert stored(sid)["message"] == BODY["message"]


def test_the_agents_key_still_edits_a_schedule_its_owner_created(client, world, mail):
    sid = created(client, world, who="owner")
    resp = call(client, world, "key", "PUT", f"/{sid}", json={"message": "tuned by the agent"})
    assert resp.status_code == 200, resp.text
    assert stored(sid)["message"] == "tuned by the agent"


# ---- the webhook ------------------------------------------------------------------------


def _with_webhook(client, world):
    sid = created(client, world)
    assert call(client, world, "mate", "POST", f"/{sid}/webhook").status_code == 200
    return sid, stored(sid)["webhook_token"]


def test_switching_off_someone_elses_schedule_stops_its_webhook_and_keeps_the_url(
        client, world, mail):
    sid, token = _with_webhook(client, world)

    assert call(client, world, "owner", "POST", f"/{sid}/disable").status_code == 200

    row = stored(sid)
    assert (row["webhook_token"], row["webhook_enabled"]) == (token, 0)
    resp, reached = _webhook_call(token)
    assert resp.status_code == 403 and reached == []


def test_switching_it_on_again_restores_the_webhook(client, world, mail):
    sid, token = _with_webhook(client, world)
    assert call(client, world, "owner", "POST", f"/{sid}/disable").status_code == 200

    assert call(client, world, "owner", "POST", f"/{sid}/enable").status_code == 200

    assert (stored(sid)["webhook_token"], stored(sid)["webhook_enabled"]) == (token, 1)
    resp, reached = _webhook_call(token)
    assert resp.status_code == 202 and len(reached) == 1


def test_the_creator_switching_it_on_again_restores_the_webhook(client, world, mail):
    sid, token = _with_webhook(client, world)
    assert call(client, world, "owner", "POST", f"/{sid}/disable").status_code == 200

    resp = call(client, world, "mate", "PUT", f"/{sid}", json={"enabled": True})

    assert resp.status_code == 200, resp.text
    assert (stored(sid)["enabled"], stored(sid)["webhook_enabled"]) == (1, 1)


def test_the_creators_own_switch_off_leaves_the_webhook_on(client, world, mail):
    """A webhook-only schedule is a switched-off schedule its creator triggers
    by URL: the creator's own switch must not break that."""
    sid, token = _with_webhook(client, world)

    resp = call(client, world, "mate", "PUT", f"/{sid}", json={"enabled": False})

    assert resp.status_code == 200, resp.text
    assert (stored(sid)["enabled"], stored(sid)["webhook_enabled"]) == (0, 1)


def test_the_fleet_resume_restores_a_stopped_webhook(client, world, mail):
    sid, token = _with_webhook(client, world)
    assert call(client, world, "owner", "POST", f"/{sid}/disable").status_code == 200

    assert db.set_schedule_enabled(sid, True) is True

    assert stored(sid)["webhook_enabled"] == 1


# Switching off a schedule its creator already switched off (decided for
# abilityai/trinity-enterprise#1623): the creator's own switch keeps the webhook
# on (a webhook-only schedule), and the owner's or an admin's switch off stops
# it then too, so they have a stop short of deleting it.
_ALREADY_OFF = [("owner", "The agent's owner"), ("admin", "An admin")]


@pytest.mark.parametrize("who,actor", _ALREADY_OFF)
def test_switching_off_a_schedule_its_creator_already_switched_off_stops_its_webhook(
        client, world, mail, who, actor):
    sid, token = _with_webhook(client, world)
    assert call(client, world, "mate", "PUT", f"/{sid}", json={"enabled": False}).status_code == 200
    assert (stored(sid)["enabled"], stored(sid)["webhook_enabled"]) == (0, 1)

    assert call(client, world, who, "POST", f"/{sid}/disable").status_code == 200

    row = stored(sid)
    assert (row["enabled"], row["webhook_token"], row["webhook_enabled"]) == (0, token, 0)
    resp, reached = _webhook_call(token)
    assert resp.status_code == 403 and reached == []


@pytest.mark.parametrize("who,actor", _ALREADY_OFF)
def test_stopping_the_webhook_of_a_switched_off_schedule_is_recorded_and_told_once(
        client, world, audit, mail, who, actor):
    """Only the webhook changed, and that stops the schedule: one audit row and
    the creator's notice, as for any switch off. A second switch off changes
    nothing, so it records and tells nothing."""
    sid, _ = _with_webhook(client, world)
    call(client, world, "mate", "PUT", f"/{sid}", json={"enabled": False})

    call(client, world, who, "POST", f"/{sid}/disable")
    call(client, world, who, "POST", f"/{sid}/disable")

    rows = [r for r in actions(audit, "schedule_disabled") if r["actor_user"].id != world.mate.id]
    assert len(rows) == 1
    assert rows[0]["actor_user"].id == getattr(world, who).id
    assert rows[0]["details"]["webhook_stopped"] is True
    (n,) = notices(world.agent)
    assert n.message == DISABLE_NOTICE.format(actor=actor)
    assert len(mail) == 1


def test_two_stops_of_the_same_webhook_stop_it_once(client, world, monkeypatch):
    """Another switch off stops the webhook between this call's read and its
    write: this call then changes nothing and says so, so the stop is one
    audit row and one notice, not two."""
    live = _globals_of("switch_schedule")   # not `import db.schedules.crud`: see _globals_of
    sid, _ = _with_webhook(client, world)
    call(client, world, "mate", "PUT", f"/{sid}", json={"enabled": False})
    original = live["utc_now_iso"]

    def the_other_stop_lands_first():
        if sys._getframe(1).f_code.co_name == "switch_schedule":
            sql("UPDATE agent_schedules SET webhook_enabled = 0 WHERE id = :sid", sid=sid)
        return original()

    monkeypatch.setitem(live, "utc_now_iso", the_other_stop_lands_first)
    outcome = db.switch_schedule(sid, False, actor_id=world.owner.id)

    assert (outcome["outcome"], outcome["webhook_stopped"]) == ("unchanged", False)
    assert stored(sid)["webhook_enabled"] == 0


def test_saving_the_form_of_a_switched_off_schedule_leaves_its_webhook_on(client, world, mail):
    """The edit form sends `enabled` with every save, so a save that leaves the
    switch where it is changes nothing: the webhook stops only by a switch off."""
    sid, token = _with_webhook(client, world)
    call(client, world, "mate", "PUT", f"/{sid}", json={"enabled": False})

    assert call(client, world, "admin", "PUT", f"/{sid}", json={"enabled": False}).status_code == 200

    assert (stored(sid)["enabled"], stored(sid)["webhook_enabled"]) == (0, 1)
    assert notices(world.agent) == [] and mail == []


# ---- the record -------------------------------------------------------------------------


def test_switching_off_and_on_and_deleting_are_audit_rows(client, world, audit, mail):
    sid, _ = _with_webhook(client, world)

    call(client, world, "owner", "POST", f"/{sid}/disable")
    call(client, world, "owner", "POST", f"/{sid}/enable")
    call(client, world, "owner", "DELETE", f"/{sid}")

    rows = actions(audit, "schedule_disabled", "schedule_enabled", "schedule_deleted")
    assert [r["event_action"] for r in rows] == [
        "schedule_disabled", "schedule_enabled", "schedule_deleted"]
    for r in rows:
        assert r["actor_user"].id == world.owner.id
        assert (r["target_type"], r["target_id"]) == ("agent", world.agent)
        assert r["details"]["schedule_id"] == sid
        assert r["details"]["schedule_name"] == BODY["name"]
        assert r["details"]["creator_id"] == world.mate.id
        assert "message" not in r["details"]
    assert rows[0]["details"]["webhook_stopped"] is True


def test_the_creators_own_switch_through_put_is_an_audit_row(client, world, audit, mail):
    sid = created(client, world)
    call(client, world, "mate", "PUT", f"/{sid}", json={"enabled": False})
    rows = actions(audit, "schedule_disabled")
    assert len(rows) == 1 and rows[0]["details"]["creator_id"] == world.mate.id


def test_the_agents_key_switch_is_recorded_with_its_key(client, world, audit, mail):
    sid = created(client, world)
    assert call(client, world, "key", "POST", f"/{sid}/disable").status_code == 200
    (row,) = actions(audit, "schedule_disabled")
    assert row["mcp_scope"] == "agent"
    assert row["mcp_key_id"]


def test_switching_off_what_is_already_off_records_and_tells_nothing(client, world, audit, mail):
    sid = created(client, world)
    call(client, world, "owner", "POST", f"/{sid}/disable")
    call(client, world, "admin", "POST", f"/{sid}/disable")
    assert len(actions(audit, "schedule_disabled")) == 1
    assert len(notices(world.agent)) == 1 and len(mail) == 1


def test_deleting_twice_records_and_tells_once(client, world, audit, mail):
    sid = created(client, world)
    assert call(client, world, "owner", "DELETE", f"/{sid}").status_code == 204
    # The route reads live schedules: a deleted one is not found.
    assert call(client, world, "admin", "DELETE", f"/{sid}").status_code == 404
    from database import db as live
    assert live.delete_schedule_with_outcome(sid, world.admin.username)["outcome"] == "unchanged"
    assert len(actions(audit, "schedule_deleted")) == 1
    assert len(notices(world.agent)) == 1 and len(mail) == 1


# ---- the creator is told ----------------------------------------------------------------


def test_the_creator_is_told_when_the_owner_switches_it_off(client, world, mail):
    sid = created(client, world)

    assert call(client, world, "owner", "POST", f"/{sid}/disable").status_code == 200

    (n,) = notices(world.agent)
    assert n.title == DISABLE_TITLE.format(name=BODY["name"])
    assert n.message == DISABLE_NOTICE.format(actor=OWNER)
    (m,) = mail
    assert m["to"] == world.mate.email
    assert m["subject"] == DISABLE_SUBJECT
    assert m["intro"] == DISABLE_MAIL.format(actor=OWNER, name=BODY["name"], agent=world.agent)
    assert m["relay"] is None


def test_the_creator_is_told_when_the_owner_deletes_it(client, world, mail):
    sid = created(client, world)

    assert call(client, world, "owner", "DELETE", f"/{sid}").status_code == 204

    (n,) = notices(world.agent)
    assert n.title == DELETE_TITLE.format(name=BODY["name"])
    assert n.message == DELETE_NOTICE.format(actor=OWNER)
    (m,) = mail
    assert (m["to"], m["subject"]) == (world.mate.email, DELETE_SUBJECT)
    assert m["intro"] == DELETE_MAIL.format(actor=OWNER, name=BODY["name"], agent=world.agent)


@pytest.mark.parametrize("who,actor", [("admin", "An admin"), ("key", "The agent")])
def test_the_notice_names_who_acted_by_role_only(client, world, mail, who, actor):
    sid = created(client, world)

    assert call(client, world, who, "POST", f"/{sid}/disable").status_code == 200

    (n,) = notices(world.agent)
    assert n.message == DISABLE_NOTICE.format(actor=actor)
    assert mail[0]["intro"].startswith(f"{actor} disabled your schedule")
    for sent in (n.message, mail[0]["intro"]):
        assert world.owner.email not in sent and world.admin.email not in sent


def test_an_admin_who_owns_the_agent_is_named_its_owner(client, mail):
    w = _admin_owned()
    sid = created(client, w)
    assert call(client, w, "owner", "POST", f"/{sid}/disable").status_code == 200
    assert notices(w.agent)[0].message == DISABLE_NOTICE.format(actor=OWNER)


def test_the_creator_is_not_told_about_their_own_change(client, world, mail):
    sid = created(client, world)
    assert call(client, world, "mate", "PUT", f"/{sid}", json={"enabled": False}).status_code == 200
    assert call(client, world, "mate", "DELETE", f"/{sid}").status_code == 204
    assert notices(world.agent) == [] and mail == []


def test_switching_it_on_tells_nobody(client, world, mail):
    sid = created(client, world, enabled=False)
    assert call(client, world, "owner", "POST", f"/{sid}/enable").status_code == 200
    assert notices(world.agent) == [] and mail == []


def test_without_a_mail_provider_the_notification_still_tells_them(client, world, monkeypatch):
    sent = []

    async def send_html(*a, **k):
        sent.append(a)
        return True

    monkeypatch.setattr(email_service, "send_html", send_html)
    monkeypatch.setattr(email_service, "_provider_can_deliver", lambda: False)
    sid = created(client, world)

    assert call(client, world, "owner", "POST", f"/{sid}/disable").status_code == 200

    assert len(notices(world.agent)) == 1 and sent == []


def test_a_failing_mail_never_fails_the_action(client, world, audit, monkeypatch):
    async def send_html(*a, **k):
        raise RuntimeError("provider down")

    monkeypatch.setattr(email_service, "send_html", send_html)
    monkeypatch.setattr(email_service, "_provider_can_deliver", lambda: True)
    sid = created(client, world)

    assert call(client, world, "owner", "DELETE", f"/{sid}").status_code == 204

    assert stored(sid)["deleted_at"] is not None
    assert len(actions(audit, "schedule_deleted")) == 1
    assert len(notices(world.agent)) == 1


def test_a_failing_notification_never_fails_the_action(client, world, audit, mail, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("notifications table gone")

    monkeypatch.setattr(db, "create_notification", broken)
    sid = created(client, world)

    assert call(client, world, "owner", "POST", f"/{sid}/disable").status_code == 200

    assert stored(sid)["enabled"] == 0
    assert len(actions(audit, "schedule_disabled")) == 1


def test_a_suspended_creator_is_not_told(client, world, mail):
    """A suspended creator can no longer open the agent, so neither channel
    tells them (trinity-enterprise#1623)."""
    sid = created(client, world)
    sql("UPDATE users SET suspended_at = '2026-12-17T00:00:00Z' WHERE id = :id", id=world.mate.id)

    assert call(client, world, "owner", "POST", f"/{sid}/disable").status_code == 200

    assert notices(world.agent) == [] and mail == []


def test_toggling_cannot_flood_the_creator(client, world, mail):
    sid = created(client, world)
    for _ in range(8):
        call(client, world, "owner", "POST", f"/{sid}/disable")
        call(client, world, "owner", "POST", f"/{sid}/enable")
    assert 1 <= len(notices(world.agent)) <= 5
    assert 1 <= len(mail) <= 5


def test_a_hostile_schedule_name_is_bounded_and_never_reaches_the_subject(client, world, mail):
    name = "line one\nBcc: victim@example.com\r\n" + "x" * 500
    sid = created(client, world, name=name)

    assert call(client, world, "owner", "POST", f"/{sid}/disable").status_code == 200

    # Control characters folded to spaces, then cut to 120 characters.
    bounded = " ".join(name.split())[:120].rstrip()
    assert len(bounded) == 120 and bounded.startswith("line one Bcc: victim@example.com x")
    (n,) = notices(world.agent)
    assert n.title == f"Schedule “{bounded}” was disabled"
    assert "\n" not in n.title and "\r" not in n.title and len(n.title) <= 200
    assert mail[0]["subject"] == DISABLE_SUBJECT
    assert f"your schedule “{bounded}” on the agent" in mail[0]["intro"]
    assert "\n" not in mail[0]["intro"]


def test_there_is_no_schedule_delete_that_skips_the_record_and_the_notice():
    """The old boolean delete told its caller nothing about what it deleted or
    whose it was, so a new caller could delete with no audit row and no notice.
    The only schedule delete returns the outcome, the creator and the name."""
    from database import db as live
    from db.schedules import ScheduleOperations

    assert not hasattr(ScheduleOperations, "delete_schedule")
    assert not hasattr(type(live), "delete_schedule")
    assert callable(getattr(type(live), "delete_schedule_with_outcome", None))


def test_a_new_url_for_a_webhook_the_owner_stopped_stays_off_until_the_schedule_is_switched_on(
        client, world, mail):
    """A rotation replaces the URL (ent#77: a credential-rotation event); it is
    not a switch. Without this, the creator's new URL started runs of a schedule
    the owner had switched off, while the list still showed it off."""
    sid, token = _with_webhook(client, world)
    assert call(client, world, "owner", "POST", f"/{sid}/disable").status_code == 200

    rotated = call(client, world, "mate", "POST", f"/{sid}/webhook")
    assert rotated.status_code == 200
    # The answer says it too, or the Schedules tab shows a live URL.
    assert rotated.json()["webhook_enabled"] is False
    row = stored(sid)
    assert row["webhook_token"] not in (None, token)
    assert (row["enabled"], row["webhook_enabled"]) == (0, 0)
    resp, reached = _webhook_call(row["webhook_token"])
    assert resp.status_code == 403 and reached == []

    assert call(client, world, "owner", "POST", f"/{sid}/enable").status_code == 200
    resp, reached = _webhook_call(row["webhook_token"])
    assert resp.status_code == 202 and reached


def test_a_creators_own_switched_off_schedule_still_gets_a_live_url(client, world, mail):
    """The webhook-only schedule (switched off, run by URL) keeps working: the
    creator's own disable never stops the webhook, and neither does a rotation."""
    sid, token = _with_webhook(client, world)
    assert call(client, world, "mate", "PUT", f"/{sid}", json={"enabled": False}).status_code == 200
    assert call(client, world, "mate", "POST", f"/{sid}/webhook").status_code == 200
    row = stored(sid)
    assert (row["enabled"], row["webhook_enabled"]) == (0, 1)
    resp, reached = _webhook_call(row["webhook_token"])
    assert resp.status_code == 202 and reached
