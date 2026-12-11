"""GCHAT-WEBHOOK — webhook bindings and the agent post path (no network).

`services/google_chat_webhook_binding_service.py` against the real schema; the
HTTP client (`google_chat_webhook.post_message`) is replaced by a recorder, so
nothing is posted to Google. Proves:

- set: only Google Chat webhook URLs; names are slugs; at most MAX per agent;
  a new binding needs a URL, a settings change does not; GET shows the space
  and a masked URL, never the key or token;
- the message prefix labels every post (agent posts, the test message), is one
  line and at most 100 characters;
- the Test message says it is a test and asks people to ignore it;
- an agent post: enabled binding only, thread key passed through for
  threading (when Google refuses the thread and the client posts without it,
  the post succeeds, the result says so and last_error records why), 429 surfaces as 429 with a retry hint, any other failure as 502
  whose body carries the HTTP status only;
- a post that needs an answer (`answer_item_id`) is a card with one "Answer in
  Trinity" button deep-linking the item, plus a text fallback with the URL; a
  plain post has no button; a run link is an "Open in Trinity" button.
"""

import json
import secrets

import pytest

from db_harness import db_backend  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

AGENT = "ops-agent"
SPACE = "spaces/AAAAexample1"
KEY = "AIzaFAKEkey-not-real_0123456789"
TOKEN = "fakeTokenValue-not-real%3D"
URL = f"https://chat.googleapis.com/v1/{SPACE}/messages?key={KEY}&token={TOKEN}"
PREFIX = "[Please ignore - Trinity testing]"
BASE = "https://trinity.example.com"


@pytest.fixture
def world(db_backend, monkeypatch):
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", secrets.token_hex(32))
    monkeypatch.setenv("FRONTEND_URL", BASE + "/")
    from database import db
    from services import google_chat_webhook as client
    from services import google_chat_webhook_binding_service as svc
    from services import rate_limiter

    calls = {"posts": [], "fail": None}

    async def fake_post(url, text, *, thread_key=None, card=None, client=None, sleep=None):
        if calls["fail"]:
            raise calls["fail"]
        calls["posts"].append({"url": url, "text": text, "thread_key": thread_key, "card": card})
        if thread_key == "refused":
            return {"name": f"{SPACE}/messages/m{len(calls['posts'])}", "thread": {"name": f"{SPACE}/threads/tx"},
                    "thread_refused": True}
        return {"name": f"{SPACE}/messages/m{len(calls['posts'])}",
                "thread": {"name": f"{SPACE}/threads/t-{thread_key or 'new'}"}}

    monkeypatch.setattr(client, "post_message", fake_post)
    monkeypatch.setattr(rate_limiter, "enforce", lambda *a, **k: None)
    return db, svc, client, calls


def _set(svc, name="alerts", **kw):
    kw.setdefault("webhook_url", URL)
    return svc.set_webhook(AGENT, name, **kw)


class TestSet:
    async def test_a_good_url_is_stored_and_described_masked(self, world):
        db, svc, _, _ = world
        out = _set(svc, message_prefix=PREFIX)
        hook = out["webhooks"][0]
        assert hook["name"] == "alerts" and hook["space"] == SPACE
        assert hook["message_prefix"] == PREFIX
        assert hook["masked_url"].startswith(f"https://chat.googleapis.com/v1/{SPACE}/messages?key=****")
        text = json.dumps(out)
        assert KEY not in text and TOKEN not in text
        assert db.get_google_chat_webhook_url(AGENT, "alerts") == URL

    @pytest.mark.parametrize("bad", ["https://evil.example/v1/spaces/x/messages?key=a&token=b",
                                     URL.replace("https", "http"), "not a url"])
    async def test_a_non_chat_url_is_refused_without_echo(self, world, bad):
        _, svc, _, _ = world
        with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
            _set(svc, webhook_url=bad)
        assert e.value.status_code == 400 and KEY not in str(e.value.detail)

    @pytest.mark.parametrize("name", ["", "Has Space", "../x", "x" * 41])
    async def test_names_are_slugs(self, world, name):
        _, svc, _, _ = world
        with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
            _set(svc, name=name)
        assert e.value.status_code == 400

    async def test_a_new_binding_needs_a_url_a_settings_change_does_not(self, world):
        db, svc, _, _ = world
        with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
            svc.set_webhook(AGENT, "alerts", message_prefix="x")
        assert e.value.status_code == 400
        _set(svc)
        out = svc.set_webhook(AGENT, "alerts", message_prefix=PREFIX, enabled=False, notify_min_priority="high")
        hook = out["webhooks"][0]
        assert hook["message_prefix"] == PREFIX and hook["enabled"] is False and hook["notify_min_priority"] == "high"
        assert db.get_google_chat_webhook_url(AGENT, "alerts") == URL

    async def test_copy_url_from_another_binding_never_shows_the_url(self, world):
        """A person can point a new binding at the same space as one they own,
        without the URL ever passing through their hands (GCHAT-WEBHOOK copy)."""
        db, svc, _, _ = world
        svc.set_webhook("fleet-agent", "alerts", webhook_url=URL)
        out = svc.set_webhook(AGENT, "preview", copy_url_from="fleet-agent/alerts",
                              may_use_source=lambda agent: agent == "fleet-agent")
        hook = out["webhooks"][0]
        assert hook["name"] == "preview" and hook["space"] == SPACE
        assert db.get_google_chat_webhook_url(AGENT, "preview") == URL
        assert KEY not in json.dumps(out) and TOKEN not in json.dumps(out)

    async def test_copy_url_from_is_refused_unless_the_person_owns_the_source(self, world):
        _, svc, _, _ = world
        svc.set_webhook("fleet-agent", "alerts", webhook_url=URL)
        for src, allowed in (("fleet-agent/alerts", lambda a: False), ("fleet-agent/missing", lambda a: True),
                             ("not a ref", lambda a: True)):
            with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
                svc.set_webhook(AGENT, "preview", copy_url_from=src, may_use_source=allowed)
            assert e.value.status_code in (400, 404)
        with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
            svc.set_webhook(AGENT, "preview", copy_url_from="fleet-agent/alerts", webhook_url=URL,
                            may_use_source=lambda a: True)
        assert e.value.status_code == 400
        with pytest.raises(svc.GoogleChatWebhookBindingError) as e:   # no ownership check given: refused
            svc.set_webhook(AGENT, "preview", copy_url_from="fleet-agent/alerts")
        assert e.value.status_code == 404

    async def test_cap_per_agent(self, world):
        _, svc, _, _ = world
        for i in range(svc.MAX_WEBHOOKS_PER_AGENT):
            _set(svc, name=f"w{i}")
        with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
            _set(svc, name="one-more")
        assert e.value.status_code == 400

    @pytest.mark.parametrize("bad", ["two\nlines", "x" * 101])
    async def test_a_bad_prefix_is_refused(self, world, bad):
        _, svc, _, _ = world
        with pytest.raises(svc.GoogleChatWebhookBindingError):
            _set(svc, message_prefix=bad)

    async def test_bad_priority_is_refused(self, world):
        _, svc, _, _ = world
        with pytest.raises(svc.GoogleChatWebhookBindingError):
            _set(svc, notify_min_priority="urgent-ish")

    async def test_delete(self, world):
        db, svc, _, _ = world
        _set(svc)
        svc.delete_webhook(AGENT, "alerts")
        assert svc.describe(AGENT)["webhooks"] == []
        with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
            svc.delete_webhook(AGENT, "alerts")
        assert e.value.status_code == 404


class TestTestButton:
    async def test_the_test_message_says_ignore_and_carries_the_prefix(self, world):
        _, svc, _, calls = world
        _set(svc, message_prefix=PREFIX)
        out = await svc.test_webhook(AGENT, "alerts")
        assert out["ok"] is True
        text = calls["posts"][0]["text"]
        assert text.startswith(PREFIX + " ")
        assert "test" in text.lower() and "ignore" in text.lower()
        assert calls["posts"][0]["card"] is None

    async def test_a_refused_test_is_502_with_status_only(self, world):
        _, svc, client, calls = world
        _set(svc)
        calls["fail"] = client.GoogleChatWebhookError("Google Chat answered HTTP 403", status=403)
        with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
            await svc.test_webhook(AGENT, "alerts")
        assert e.value.status_code == 502 and "403" in e.value.detail
        assert svc.describe(AGENT)["webhooks"][0]["last_error"]

    async def test_a_failure_without_a_status_is_502_with_fixed_words(self, world):
        # #4284: no exception text in a 5xx body; the reason stays on the binding.
        _, svc, client, calls = world
        _set(svc)
        calls["fail"] = client.GoogleChatWebhookError("Could not reach Google Chat (ConnectError) sentinel-xyz")
        with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
            await svc.test_webhook(AGENT, "alerts")
        assert e.value.status_code == 502
        assert e.value.detail == "Could not deliver the message to Google Chat; details in backend logs."
        assert "sentinel-xyz" not in e.value.detail and "ConnectError" not in e.value.detail
        assert "sentinel-xyz" in svc.describe(AGENT)["webhooks"][0]["last_error"]


class TestAgentPost:
    async def test_plain_post_with_thread_key_and_prefix(self, world):
        _, svc, _, calls = world
        _set(svc, message_prefix=PREFIX)
        out = await svc.post_agent_message(AGENT, "alerts", message="Disk at 91%", thread_key="disk-db1")
        assert out["sent"] is True and out["thread_key"] == "disk-db1"
        post = calls["posts"][0]
        assert post["text"] == f"{PREFIX} Disk at 91%"
        assert post["thread_key"] == "disk-db1"
        assert post["card"] is None  # informational: no button

    async def test_a_refused_thread_is_sent_unthreaded_and_recorded(self, world):
        _, svc, _, calls = world
        _set(svc)
        out = await svc.post_agent_message(AGENT, "alerts", message="Disk at 91%", thread_key="refused")
        assert out["sent"] is True and out["thread_refused"] is True
        hook = svc.describe(AGENT)["webhooks"][0]
        assert hook["last_posted_at"]
        assert hook["last_error"] == "Posted without a thread: Google Chat refused threading (HTTP 403)"
        await svc.post_agent_message(AGENT, "alerts", message="again", thread_key="fine")
        assert svc.describe(AGENT)["webhooks"][0]["last_error"] is None

    async def test_disabled_or_unknown_binding_is_404(self, world):
        _, svc, _, calls = world
        _set(svc, enabled=False)
        for name in ("alerts", "missing"):
            with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
                await svc.post_agent_message(AGENT, name, message="hi")
            assert e.value.status_code == 404
        assert calls["posts"] == []

    async def test_empty_too_long_and_bad_thread_key(self, world):
        _, svc, _, _ = world
        _set(svc)
        for kw in ({"message": "  "}, {"message": "x" * 4001}, {"message": "hi", "thread_key": "a b"}):
            with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
                await svc.post_agent_message(AGENT, "alerts", **kw)
            assert e.value.status_code == 400

    async def test_an_answer_card_does_not_spend_the_text_limit_on_its_link(self, world, monkeypatch):
        # The link rides on the card's button only, so a full-length message still fits.
        db, svc, client, calls = world
        _set(svc, message_prefix=PREFIX)
        item = {"id": "oq-1", "agent_name": AGENT, "status": "pending", "title": "t", "resolved_to": None}
        monkeypatch.setattr(db, "get_operator_queue_item", lambda i: item)
        await svc.post_agent_message(AGENT, "alerts", message="x" * 4000, answer_item_id="oq-1")
        assert calls["posts"][0]["text"] == f"{PREFIX} " + "x" * 4000
        assert len(calls["posts"][0]["text"]) <= client.TEXT_LIMIT

    async def test_429_is_429_with_retry_after(self, world):
        _, svc, client, calls = world
        _set(svc)
        calls["fail"] = client.GoogleChatWebhookRateLimited(7)
        with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
            await svc.post_agent_message(AGENT, "alerts", message="hi")
        assert e.value.status_code == 429 and e.value.headers == {"Retry-After": "7"}

    async def test_answer_item_is_a_card_with_one_answer_button(self, world, monkeypatch):
        db, svc, _, calls = world
        _set(svc, message_prefix=PREFIX)
        item = {"id": "oq-123", "agent_name": AGENT, "status": "pending", "title": "Approve the restart?",
                "priority": "high", "type": "approval", "resolved_to": None}
        monkeypatch.setattr(db, "get_operator_queue_item", lambda i: item if i == "oq-123" else None)
        await svc.post_agent_message(AGENT, "alerts", message="Restart db1?", answer_item_id="oq-123",
                                     thread_key="restart-db1")
        post = calls["posts"][0]
        link = f"{BASE}/operations?tab=needs-response&item=oq-123"
        assert post["text"] == f"{PREFIX} Restart db1?"  # the button carries the URL; no second copy
        assert "http" not in post["text"]
        buttons = _buttons(post["card"])
        assert [b["text"] for b in buttons] == ["Answer in Trinity"]
        assert buttons[0]["onClick"]["openLink"]["url"] == link

    async def test_answer_item_of_another_agent_or_not_pending_is_refused(self, world, monkeypatch):
        db, svc, _, calls = world
        _set(svc)
        rows = {"theirs": {"id": "theirs", "agent_name": "other", "status": "pending"},
                "done": {"id": "done", "agent_name": AGENT, "status": "responded"},
                # #715: a row about a person is the same uniform 404, even on this agent
                "person": {"id": "person", "agent_name": AGENT, "status": "pending",
                           "request_id": "workspace-problem-dana"}}
        monkeypatch.setattr(db, "get_operator_queue_item", lambda i: rows.get(i))
        for item_id, status in (("theirs", 404), ("done", 409), ("nope", 404), ("person", 404)):
            with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
                await svc.post_agent_message(AGENT, "alerts", message="hi", answer_item_id=item_id)
            assert e.value.status_code == status
        assert calls["posts"] == []

    async def test_run_link_is_an_open_button_not_an_answer_button(self, world):
        _, svc, _, calls = world
        _set(svc)
        await svc.post_agent_message(AGENT, "alerts", message="Nightly check done", run_execution_id="exec-9")
        assert calls["posts"][0]["text"] == "Nightly check done" and "http" not in calls["posts"][0]["text"]
        buttons = _buttons(calls["posts"][0]["card"])
        assert [b["text"] for b in buttons] == ["Open in Trinity"]
        assert buttons[0]["onClick"]["openLink"]["url"] == f"{BASE}/agents/{AGENT}/executions/exec-9"

    async def test_a_structured_card_is_rendered_with_the_short_text(self, world):
        _, svc, _, calls = world
        _set(svc)
        from models import GoogleChatCard
        card = GoogleChatCard(kind="alert", severity="P1", title="Coordinator down", agent=AGENT, test=True,
                              links=[{"label": "Open in Trinity", "url": f"{BASE}/operations?tab=needs-response"}])
        out = await svc.post_agent_message(AGENT, "alerts", message="P1 ops-agent: Coordinator down", card=card,
                                           thread_key="p1-1")
        post = calls["posts"][0]
        assert out["sent"] is True and post["thread_key"] == "p1-1"
        assert post["text"] == "P1 ops-agent: Coordinator down"
        c = post["card"]["cardsV2"][0]["card"]
        assert c["header"]["title"] == "P1 · Coordinator down"
        assert c["header"]["subtitle"].startswith("TEST")

    async def test_card_links_must_point_into_trinity(self, world, monkeypatch):
        _, svc, _, calls = world
        _set(svc)
        from models import GoogleChatCard
        for url in ("https://evil.example/x", "https://trinity.example.com.evil.example/x", "http://trinity.example.com/x"):
            card = GoogleChatCard(title="t", links=[{"label": "Open", "url": url}])
            with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
                await svc.post_agent_message(AGENT, "alerts", message="t", card=card)
            assert e.value.status_code == 400 and "FRONTEND_URL" in e.value.detail
        monkeypatch.delenv("FRONTEND_URL")
        card = GoogleChatCard(title="t", links=[{"label": "Open", "url": f"{BASE}/x"}])
        with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
            await svc.post_agent_message(AGENT, "alerts", message="t", card=card)
        assert e.value.status_code == 400
        assert calls["posts"] == []

    async def test_card_row_links_must_point_into_trinity(self, world):
        _, svc, _, calls = world
        _set(svc)
        from models import GoogleChatCard
        card = GoogleChatCard(kind="digest", title="t", items=[{"title": "r", "url": "https://evil.example/x"}])
        with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
            await svc.post_agent_message(AGENT, "alerts", message="t", card=card)
        assert e.value.status_code == 400 and "FRONTEND_URL" in e.value.detail
        assert calls["posts"] == []

    async def test_a_card_is_not_combined_with_an_answer_or_run_link(self, world):
        _, svc, _, calls = world
        _set(svc)
        from models import GoogleChatCard
        for kw in ({"answer_item_id": "oq-1"}, {"run_execution_id": "exec-1"}):
            with pytest.raises(svc.GoogleChatWebhookBindingError) as e:
                await svc.post_agent_message(AGENT, "alerts", message="t", card=GoogleChatCard(title="t"), **kw)
            assert e.value.status_code == 400
        assert calls["posts"] == []

    async def test_list_targets_never_carries_the_url(self, world):
        _, svc, _, _ = world
        _set(svc)
        out = svc.list_targets(AGENT)
        assert out["count"] == 1 and out["webhooks"][0]["name"] == "alerts"
        assert KEY not in json.dumps(out) and TOKEN not in json.dumps(out)


def _buttons(card):
    assert card is not None
    out = []
    for c in card["cardsV2"]:
        for section in c["card"]["sections"]:
            for w in section["widgets"]:
                out.extend((w.get("buttonList") or {}).get("buttons", []))
    return out
