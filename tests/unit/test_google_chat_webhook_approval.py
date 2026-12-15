"""GCHAT-APPROVAL — approval-gated Google Chat webhook bindings (no network).

A binding with `requires_approval` never posts on an agent's word. Every post
is held: the exact text and card are stored and an operator-queue approval ask
is raised. It is sent once, only after a person approves; reject, cancel or
expiry means never. Proves:

- the flag and the approval-notice target are settings of the binding (set
  through `set_webhook`, the person-only PUT route), shown by describe and the
  agent's target list;
- every agent post path is held: plain text, a card, an answer link, a run
  link; the binding's Test button and the queue notices are refused/skipped;
- the held post is stored exactly as it will be sent, and the ask carries a
  preview, Approve/Reject options and an expiry;
- the approval notice is a card in the notice binding with a "Review in
  Trinity" button to the ask;
- approve sends it exactly once (a replayed ending or a reconcile sends
  nothing more); reject, cancel and expiry send nothing; a failed delivery is
  recorded and never retried;
- reconcile settles a post whose ask ended while no observer heard it;
- turning the flag off lets new posts through; a post already held still
  waits for its own decision.
"""

import json
import secrets
from types import SimpleNamespace

import pytest

from db_harness import db_backend  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

AGENT = "ops-agent"
NOTICE_AGENT = "keeper"
SPACE = "spaces/AAAAexample1"
URL = f"https://chat.googleapis.com/v1/{SPACE}/messages?key=AIzaFAKEkey-not-real_0123456789&token=fakeTokenValue-not-real%3D"
NOTICE_URL = "https://chat.googleapis.com/v1/spaces/BBBBexample2/messages?key=AIzaFAKEkey2-not-real_0123&token=fakeToken2-not-real%3D"
BASE = "https://trinity.example.com"


@pytest.fixture
def world(db_backend, monkeypatch):
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", secrets.token_hex(32))
    monkeypatch.setenv("FRONTEND_URL", BASE)
    from database import db
    from services import google_chat_webhook as client
    from services import google_chat_webhook_approval as approval
    from services import google_chat_webhook_binding_service as svc
    from services import rate_limiter

    calls = {"posts": [], "fail": None, "asks": {}}

    async def fake_post(url, text, *, thread_key=None, card=None, client=None, sleep=None):
        if calls["fail"]:
            raise calls["fail"]
        calls["posts"].append({"url": url, "text": text, "thread_key": thread_key, "card": card})
        return {"name": f"{SPACE}/messages/m{len(calls['posts'])}"}

    def fake_raise(agent_name, ask):
        row = {"id": f"oq-{len(calls['asks']) + 1}", "agent_name": agent_name, "status": "pending",
               "response": None, "resolved_to": None, **ask}
        calls["asks"][row["id"]] = row
        return {"id": row["id"], "request_id": ask["request_id"], "status": "pending"}

    monkeypatch.setattr(client, "post_message", fake_post)
    monkeypatch.setattr(approval, "_raise", fake_raise)
    monkeypatch.setattr(db, "get_operator_queue_item", lambda i: calls["asks"].get(i))
    monkeypatch.setattr(rate_limiter, "enforce", lambda *a, **k: None)
    svc.set_webhook(AGENT, "analytics-users", webhook_url=URL)
    svc.set_webhook(NOTICE_AGENT, "ops-alerts", webhook_url=NOTICE_URL)
    return SimpleNamespace(db=db, svc=svc, client=client, approval=approval, calls=calls)


def _gate(w, notice=True):
    kw = {"requires_approval": True}
    if notice:
        kw["approval_notice"] = f"{NOTICE_AGENT}/ops-alerts"
        kw["may_use_source"] = lambda agent: True
    w.svc.set_webhook(AGENT, "analytics-users", **kw)


def _card(**kw):
    from models import GoogleChatCard
    base = dict(kind="alert", severity="info", title="Warehouse upgrade tonight", agent=None,
                summary="The warehouse will be unavailable from 22:00 to 22:30 UTC.",
                links=[{"label": "Status", "url": f"{BASE}/agents/{AGENT}"}])
    return GoogleChatCard(**{**base, **kw})


def _end(w, ask_id, disposition, response=None):
    row = w.calls["asks"][ask_id]
    row["status"] = {"answered": "responded"}.get(disposition, disposition)
    row["response"] = response
    from services import ask_service
    return ask_service.EndingEvent(disposition, (dict(row),), "person@example.com")


def _posts_to(w, url):
    return [p for p in w.calls["posts"] if p["url"] == url]


class TestSettings:
    async def test_flag_and_notice_are_binding_settings(self, world):
        _gate(world)
        hook = world.svc.describe(AGENT)["webhooks"][0]
        assert hook["requires_approval"] is True and hook["approval_notice"] == f"{NOTICE_AGENT}/ops-alerts"
        assert world.svc.list_targets(AGENT)["webhooks"][0]["requires_approval"] is True

    async def test_a_url_rebind_keeps_the_flag(self, world):
        _gate(world)
        world.svc.set_webhook(AGENT, "analytics-users", webhook_url=URL)
        assert world.svc.describe(AGENT)["webhooks"][0]["requires_approval"] is True

    @pytest.mark.parametrize("notice", ["keeper", "keeper/", "/ops-alerts", "Keeper/ops-alerts", "keeper/missing",
                                        f"{AGENT}/analytics-users"])
    async def test_bad_notice_targets_are_refused(self, world, notice):
        with pytest.raises(world.svc.GoogleChatWebhookBindingError) as e:
            world.svc.set_webhook(AGENT, "analytics-users", approval_notice=notice,
                                  may_use_source=lambda agent: True)
        assert e.value.status_code == 400

    async def test_a_notice_into_another_agents_space_needs_its_owner(self, world):
        """The notice posts into the target binding's space: the person setting it
        must own (and an agent key reach) that agent, or it reads as not found."""
        for allowed in (lambda agent: False, None):
            with pytest.raises(world.svc.GoogleChatWebhookBindingError) as e:
                world.svc.set_webhook(AGENT, "analytics-users", approval_notice=f"{NOTICE_AGENT}/ops-alerts",
                                      may_use_source=allowed)
            assert e.value.status_code == 400 and "not found" in e.value.detail
        world.svc.set_webhook("ops-agent", "own-notice", webhook_url=NOTICE_URL)
        world.svc.set_webhook(AGENT, "analytics-users", approval_notice=f"{AGENT}/own-notice")   # own agent: fine

    async def test_the_notice_target_can_be_cleared(self, world):
        _gate(world)
        world.svc.set_webhook(AGENT, "analytics-users", approval_notice="")
        assert world.svc.describe(AGENT)["webhooks"][0]["approval_notice"] is None


class TestHoldPreview:
    async def test_the_approver_sees_the_whole_post(self, world):
        _gate(world, notice=False)
        world.svc.set_webhook(AGENT, "analytics-users", enabled=True)
        text = "x" * 1500 + " END-OF-POST"
        out = await world.svc.post_agent_message(AGENT, "analytics-users", message=text)
        assert "END-OF-POST" in world.calls["asks"][out["ask_id"]]["question"]

    async def test_a_post_too_long_to_show_is_refused_not_held(self, world):
        _gate(world, notice=False)
        world.svc.set_webhook(AGENT, "analytics-users", enabled=True)
        with pytest.raises(world.svc.GoogleChatWebhookBindingError) as e:
            await world.svc.post_agent_message(AGENT, "analytics-users", message="y" * 3990)
        assert e.value.status_code == 400 and "too long" in e.value.detail
        assert world.calls["asks"] == {}


class TestHold:
    async def test_a_card_post_is_held_with_an_approval_ask(self, world):
        _gate(world)
        world.svc.set_webhook(AGENT, "analytics-users", enabled=True)
        out = await world.svc.post_agent_message(AGENT, "analytics-users", message="Warehouse upgrade tonight",
                                                 card=_card(), thread_key="deploy-1")
        assert out["sent"] is False and out["held"] is True and out["status"] == "pending_approval"
        assert _posts_to(world, URL) == []
        ask = world.calls["asks"][out["ask_id"]]
        assert ask["type"] == "approval" and ask["options"] == ["Approve", "Reject"]
        assert ask["request_id"].startswith("gate-chatpost-")
        assert ask["title"] == "Approve a Google Chat post to Analytics Users"
        assert "Warehouse upgrade tonight" in ask["question"] and "22:00 to 22:30 UTC" in ask["question"]
        assert "exactly once" in ask["question"]
        assert ask["expires_at"]
        held = world.db.get_google_chat_held_post(out["held_id"])
        assert held["status"] == "pending" and held["text"] == "Warehouse upgrade tonight"
        assert held["thread_key"] == "deploy-1"
        assert json.loads(held["card_json"])["cardsV2"][0]["card"]["header"]["title"] == "Info · Warehouse upgrade tonight"

    @pytest.mark.parametrize("kw", [{}, {"run_execution_id": "exec-1"}])
    async def test_every_agent_post_path_is_held(self, world, kw):
        _gate(world, notice=False)
        world.svc.set_webhook(AGENT, "analytics-users", enabled=True)
        out = await world.svc.post_agent_message(AGENT, "analytics-users", message="hello", **kw)
        assert out["held"] is True and _posts_to(world, URL) == []

    async def test_an_answer_link_post_is_held_too(self, world, monkeypatch):
        _gate(world, notice=False)
        world.svc.set_webhook(AGENT, "analytics-users", enabled=True)
        item = {"id": "oq-x", "agent_name": AGENT, "status": "pending", "title": "t", "resolved_to": None}
        world.calls["asks"]["oq-x"] = item
        out = await world.svc.post_agent_message(AGENT, "analytics-users", message="hi", answer_item_id="oq-x")
        assert out["held"] is True and _posts_to(world, URL) == []

    async def test_the_test_button_is_refused(self, world):
        _gate(world)
        with pytest.raises(world.svc.GoogleChatWebhookBindingError) as e:
            await world.svc.test_webhook(AGENT, "analytics-users")
        assert e.value.status_code == 409
        assert world.calls["posts"] == []

    async def test_queue_notices_skip_an_approval_binding(self, world):
        _gate(world, notice=False)
        world.svc.set_webhook(AGENT, "analytics-users", notify_min_priority="low")
        from services import google_chat_webhook_notify as notify
        assert notify._subscribed(AGENT, {"priority": "critical"}) == []

    async def test_the_approval_notice_is_a_review_card(self, world):
        _gate(world)
        world.svc.set_webhook(AGENT, "analytics-users", enabled=True)
        out = await world.svc.post_agent_message(AGENT, "analytics-users", message="Warehouse upgrade tonight",
                                                 card=_card())
        notices = _posts_to(world, NOTICE_URL)
        assert len(notices) == 1
        assert notices[0]["text"] == "Approval needed: ops-agent wants to post to Analytics Users"
        c = notices[0]["card"]["cardsV2"][0]["card"]
        assert c["header"]["title"] == "Approval needed · post to Analytics Users"
        assert c["header"]["subtitle"] == "ops-agent"
        blob = json.dumps(c)
        assert "Warehouse upgrade tonight" in blob and "22:00 to 22:30 UTC" in blob
        buttons = [b for s in c["sections"] for w in s["widgets"] if "buttonList" in w
                   for b in w["buttonList"]["buttons"]]
        assert [b["text"] for b in buttons] == ["Review in Trinity"]
        assert buttons[0]["onClick"]["openLink"]["url"] == f"{BASE}/operations?tab=needs-response&item={out['ask_id']}"

    async def test_a_failed_notice_never_blocks_the_hold(self, world, monkeypatch):
        _gate(world)
        world.svc.set_webhook(AGENT, "analytics-users", enabled=True)
        orig = world.client.post_message

        async def notice_fails(url, text, **kw):
            if url == NOTICE_URL:
                raise world.client.GoogleChatWebhookError("Google Chat answered HTTP 500", status=500)
            return await orig(url, text, **kw)

        monkeypatch.setattr(world.client, "post_message", notice_fails)
        out = await world.svc.post_agent_message(AGENT, "analytics-users", message="hi")
        assert out["held"] is True


class TestRealAskSink:
    async def test_the_hold_raises_a_real_gate_approval(self, world, monkeypatch):
        """Through the real ask sink (not the seam): a gate raise under the
        reserved prefix, Approve/Reject, platform-minted, so no agent answers it."""
        import importlib
        from services import google_chat_webhook_approval as fresh
        importlib.reload(fresh)   # undo the fixture's seam on _raise
        from services import operator_queue_service as oqs
        real_get = world.db.__class__.get_operator_queue_item
        monkeypatch.setattr(world.db, "get_operator_queue_item", lambda i: real_get(world.db, i))
        _gate(world, notice=False)
        receipt = fresh._raise(AGENT, {
            "request_id": f"{fresh.REQUEST_PREFIX}abc123", "type": "approval", "priority": "high",
            "title": "Approve a Google Chat post to Analytics Users", "question": "preview",
            "options": [fresh.APPROVE, fresh.REJECT], "expires_at": "2099-01-01T00:00:00Z"})
        row = world.db.get_operator_queue_item(receipt["id"])
        assert row["type"] == "approval" and row["status"] == "pending"
        assert oqs.is_platform_minted(row)

    def _fresh(self, world, monkeypatch, owner):
        import importlib
        from services import google_chat_webhook_approval as fresh
        from services import role_addressing
        importlib.reload(fresh)
        monkeypatch.setattr(role_addressing, "owner_email", lambda a: owner)
        real_get = world.db.__class__.get_operator_queue_item
        monkeypatch.setattr(world.db, "get_operator_queue_item", lambda i: real_get(world.db, i))
        _gate(world, notice=False)
        return fresh

    def _ask(self, fresh, suffix):
        return {"request_id": f"{fresh.REQUEST_PREFIX}{suffix}", "type": "approval", "priority": "high",
                "title": "Approve a Google Chat post", "question": "preview",
                "options": [fresh.APPROVE, fresh.REJECT], "expires_at": "2099-01-01T00:00:00Z"}

    async def test_the_approval_waits_on_the_owner_who_can_decide_it(self, world, monkeypatch):
        """An ask addressed to nobody could never be approved: the owner decides it."""
        from services import ask_service
        fresh = self._fresh(world, monkeypatch, "owner@example.com")
        row = world.db.get_operator_queue_item(fresh._raise(AGENT, self._ask(fresh, "own1"))["id"])
        assert ask_service._resolved_people(row) == ["owner@example.com"]
        assert ask_service._decider_seat(row) == ask_service.PRIMARY_SEAT

    async def test_an_owner_without_email_leaves_it_to_an_instance_admin(self, world, monkeypatch):
        """The default admin owner has no email: the platform seats the admins,
        so a person who is an instance admin can decide it (never nobody)."""
        from services import ask_service
        fresh = self._fresh(world, monkeypatch, None)
        row = world.db.get_operator_queue_item(fresh._raise(AGENT, self._ask(fresh, "adm1"))["id"])
        assert ask_service._resolved_people(row) == []
        assert ask_service._admin_seated(row)

    async def test_the_family_can_be_readdressed_by_its_rule(self, world, monkeypatch):
        from services import ask_service
        fresh = self._fresh(world, monkeypatch, None)
        fresh.register()
        resolver = ask_service.readdress_resolver_for(f"{fresh.REQUEST_PREFIX}x")
        assert resolver is not None
        assert fresh.decider(AGENT)["seat"] == ask_service.ADMIN_SEAT


class TestDecision:
    async def _held(self, world, **kw):
        _gate(world, notice=False)
        world.svc.set_webhook(AGENT, "analytics-users", enabled=True)
        return await world.svc.post_agent_message(AGENT, "analytics-users", message="Warehouse upgrade tonight",
                                                  card=_card(), thread_key="deploy-1", **kw)

    async def test_approve_of_a_platform_ask_sends(self, world):
        """A platform-minted ask is terminal: the sink records an answer as
        'acknowledged', not 'responded' (found on DEV, where Approve rejected)."""
        out = await self._held(world)
        row = world.calls["asks"][out["ask_id"]]
        row["status"], row["response"] = "acknowledged", "Approve"
        from services import ask_service
        await world.approval.settle_event(ask_service.EndingEvent("answered", (dict(row),), "person@example.com"))
        assert world.db.get_google_chat_held_post(out["held_id"])["status"] == "sent"

    async def test_approve_sends_exactly_once(self, world):
        out = await self._held(world)
        event = _end(world, out["ask_id"], "answered", "Approve")
        await world.approval.settle_event(event)
        await world.approval.settle_event(event)       # a replayed ending
        await world.approval.reconcile()               # and a sweep
        sent = _posts_to(world, URL)
        assert len(sent) == 1
        held = world.db.get_google_chat_held_post(out["held_id"])
        assert sent[0]["text"] == held["text"] and sent[0]["card"] == json.loads(held["card_json"])
        assert sent[0]["thread_key"] == "deploy-1"
        assert held["status"] == "sent" and held["decided_by"] == "person@example.com"

    @pytest.mark.parametrize("disposition,response,status", [
        ("answered", "Reject", "rejected"), ("cancelled", None, "rejected"), ("dismissed", None, "rejected"),
        ("expired", None, "expired")])
    async def test_reject_cancel_and_expiry_send_nothing(self, world, disposition, response, status):
        out = await self._held(world)
        await world.approval.settle_event(_end(world, out["ask_id"], disposition, response))
        await world.approval.reconcile()
        assert _posts_to(world, URL) == []
        assert world.db.get_google_chat_held_post(out["held_id"])["status"] == status

    async def test_a_failed_delivery_is_recorded_and_never_retried(self, world):
        out = await self._held(world)
        world.calls["fail"] = world.client.GoogleChatWebhookError("Google Chat answered HTTP 500", status=500)
        await world.approval.settle_event(_end(world, out["ask_id"], "answered", "Approve"))
        world.calls["fail"] = None
        await world.approval.reconcile()
        held = world.db.get_google_chat_held_post(out["held_id"])
        assert held["status"] == "failed" and "500" in held["detail"]
        assert _posts_to(world, URL) == []
        assert world.svc.describe(AGENT)["webhooks"][0]["last_error"]

    async def test_reconcile_settles_an_ending_no_observer_heard(self, world):
        out = await self._held(world)
        _end(world, out["ask_id"], "answered", "Approve")   # ended, observer never called
        await world.approval.reconcile()
        assert len(_posts_to(world, URL)) == 1

    async def test_an_unrelated_ending_is_ignored(self, world):
        from services import ask_service
        event = ask_service.EndingEvent("answered", ({"id": "x", "request_id": "other-1", "status": "responded",
                                                       "response": "Approve"},), "p@example.com")
        await world.approval.settle_event(event)
        assert world.calls["posts"] == []

    async def test_a_pending_ask_settles_nothing(self, world):
        out = await self._held(world)
        await world.approval.reconcile()
        assert world.db.get_google_chat_held_post(out["held_id"])["status"] == "pending"

    async def test_turning_the_flag_off_lets_new_posts_through_but_not_the_held_one(self, world):
        out = await self._held(world)
        world.svc.set_webhook(AGENT, "analytics-users", requires_approval=False)
        direct = await world.svc.post_agent_message(AGENT, "analytics-users", message="direct")
        assert direct["sent"] is True and len(_posts_to(world, URL)) == 1
        assert world.db.get_google_chat_held_post(out["held_id"])["status"] == "pending"
        await world.approval.settle_event(_end(world, out["ask_id"], "answered", "Approve"))
        assert len(_posts_to(world, URL)) == 2

    async def test_the_observer_is_registered(self, world):
        from services import ask_service
        world.approval.register()
        assert world.approval.on_ending in ask_service._observers
