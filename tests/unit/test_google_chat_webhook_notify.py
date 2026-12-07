"""GCHAT-WEBHOOK — operator-queue items in the bound Google Chat space.

`services/google_chat_webhook_notify.py` is the seam between the operator
queue and a webhook binding whose `notify_min_priority` is set:

- a new pending item at or above that priority becomes a card with one
  "Answer in Trinity" button deep-linking THAT item (not a list), plus a
  plain-text fallback carrying the URL, labelled with the binding's prefix,
  in thread `trinity-oq-<id>`;
- below the threshold, on a binding with notifications off, or a disabled
  binding: nothing is posted;
- an item addressed to people links to their Workspace inbox item;
- when the item ends, a follow-up in the same thread says it was answered,
  cancelled or expired, never by whom (#715), with no button; a row about a
  person gets no follow-up;
- `trinity_links` builds every URL from FRONTEND_URL and never invents a host;
  with it unset, posts carry no button and say where to answer instead.

Nothing reaches Google: the HTTP client is a recorder.
"""

import secrets

import pytest

from db_harness import db_backend  # noqa: F401

pytestmark = [pytest.mark.unit]

AGENT = "ops-agent"
SPACE = "spaces/AAAAexample1"
URL = f"https://chat.googleapis.com/v1/{SPACE}/messages?key=AIzaFAKEkey-not-real_0123456789&token=fakeTokenValue-not-real%3D"
PREFIX = "[Please ignore - Trinity testing]"
BASE = "https://trinity.example.com"


def _item(**over):
    row = {"id": "oq-7", "agent_name": AGENT, "status": "pending", "type": "question", "priority": "high",
           "title": "Which window for the db1 restart?", "resolved_to": None}
    row.update(over)
    return row


class TestLinks:
    def test_item_links_use_frontend_url(self, monkeypatch):
        from services import trinity_links
        monkeypatch.setenv("FRONTEND_URL", BASE + "/")
        assert trinity_links.operator_item_url(_item()) == f"{BASE}/operations?tab=needs-response&item=oq-7"
        assert trinity_links.operator_item_url(_item(resolved_to='["dana@example.com"]')) == \
            f"{BASE}/workspace/inbox?item=ask%3Aoq-7"
        assert trinity_links.agent_url("ops agent") == f"{BASE}/agents/ops%20agent"
        assert trinity_links.execution_url(AGENT, "e/1") == f"{BASE}/agents/{AGENT}/executions/e%2F1"

    def test_ids_are_encoded(self, monkeypatch):
        from services import trinity_links
        monkeypatch.setenv("FRONTEND_URL", BASE)
        assert trinity_links.operator_item_url(_item(id="a&b=c")).endswith("item=a%26b%3Dc")

    def test_no_frontend_url_means_no_link(self, monkeypatch):
        from services import trinity_links
        monkeypatch.delenv("FRONTEND_URL", raising=False)
        assert trinity_links.operator_item_url(_item()) is None
        assert trinity_links.agent_url(AGENT) is None

    @pytest.mark.parametrize("bad", ["ftp://x", "javascript:alert(1)", "not a url"])
    def test_a_non_http_base_is_ignored(self, monkeypatch, bad):
        from services import trinity_links
        monkeypatch.setenv("FRONTEND_URL", bad)
        assert trinity_links.operator_item_url(_item()) is None


@pytest.fixture
def world(db_backend, monkeypatch):
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", secrets.token_hex(32))
    monkeypatch.setenv("FRONTEND_URL", BASE)
    from database import db
    from services import google_chat_webhook as client
    from services import google_chat_webhook_binding_service as svc
    from services import google_chat_webhook_notify as notify

    posts = []

    async def fake_post(url, text, *, thread_key=None, card=None, client=None, sleep=None):
        posts.append({"text": text, "thread_key": thread_key, "card": card})
        return {"name": "m"}

    monkeypatch.setattr(client, "post_message", fake_post)
    svc.set_webhook(AGENT, "alerts", webhook_url=URL, message_prefix=PREFIX, notify_min_priority="high")
    return db, svc, notify, posts


def _buttons(card):
    if not card:
        return []
    return [b for c in card["cardsV2"] for s in c["card"]["sections"] for w in s["widgets"]
            for b in (w.get("buttonList") or {}).get("buttons", [])]


@pytest.mark.asyncio
class TestRaised:
    async def test_a_high_item_is_a_card_with_one_answer_button(self, world):
        _, _, notify, posts = world
        await notify.deliver_raised(_item())
        assert len(posts) == 1
        post = posts[0]
        link = f"{BASE}/operations?tab=needs-response&item=oq-7"
        assert post["thread_key"] == "trinity-oq-oq-7"
        assert post["text"].startswith(PREFIX + " ")
        assert "Which window for the db1 restart?" in post["text"] and "http" not in post["text"]
        buttons = _buttons(post["card"])
        assert [b["text"] for b in buttons] == ["Answer in Trinity"]
        assert buttons[0]["onClick"]["openLink"]["url"] == link

    async def test_critical_passes_a_high_threshold_medium_does_not(self, world):
        _, _, notify, posts = world
        await notify.deliver_raised(_item(priority="critical"))
        await notify.deliver_raised(_item(id="oq-8", priority="medium"))
        assert [p["thread_key"] for p in posts] == ["trinity-oq-oq-7"]

    async def test_notifications_off_or_disabled_post_nothing(self, world):
        _, svc, notify, posts = world
        svc.set_webhook(AGENT, "alerts", notify_min_priority="")
        await notify.deliver_raised(_item(priority="critical"))
        svc.set_webhook(AGENT, "alerts", notify_min_priority="low", enabled=False)
        await notify.deliver_raised(_item(priority="critical"))
        assert posts == []

    async def test_another_agents_item_posts_nothing(self, world):
        _, _, notify, posts = world
        await notify.deliver_raised(_item(agent_name="someone-else"))
        assert posts == []

    async def test_without_frontend_url_no_button_and_says_where(self, world, monkeypatch):
        _, _, notify, posts = world
        monkeypatch.delenv("FRONTEND_URL")
        await notify.deliver_raised(_item())
        assert _buttons(posts[0]["card"]) == []
        assert "Operations" in posts[0]["text"]

    async def test_a_burst_posts_every_item_one_at_a_time(self, world, monkeypatch):
        import asyncio
        _, _, notify, _ = world
        from services import google_chat_webhook as client
        state = {"in_flight": 0, "peak": 0, "posted": []}

        async def slow_post(url, text, *, thread_key=None, card=None, client=None, sleep=None):
            state["in_flight"] += 1
            state["peak"] = max(state["peak"], state["in_flight"])
            await asyncio.sleep(0.01)
            state["in_flight"] -= 1
            state["posted"].append(thread_key)
            return {"name": "m"}

        monkeypatch.setattr(client, "post_message", slow_post)
        await asyncio.gather(*(notify.deliver_raised(_item(id=f"oq-b{i}")) for i in range(8)))
        assert sorted(state["posted"]) == sorted(f"trinity-oq-oq-b{i}" for i in range(8))
        assert state["peak"] == 1

    async def test_a_long_title_is_shortened_but_the_button_keeps_the_link(self, world):
        _, _, notify, posts = world
        await notify.deliver_raised(_item(title="t" * 5000))
        assert len(posts[0]["text"]) < 1000 and "http" not in posts[0]["text"]
        link = f"{BASE}/operations?tab=needs-response&item=oq-7"
        assert _buttons(posts[0]["card"])[0]["onClick"]["openLink"]["url"] == link

    async def test_a_failed_post_never_raises(self, world, monkeypatch):
        db, _, notify, _ = world
        from services import google_chat_webhook as client

        async def boom(*a, **k):
            raise client.GoogleChatWebhookError("Google Chat answered HTTP 403", status=403)

        monkeypatch.setattr(client, "post_message", boom)
        await notify.deliver_raised(_item())  # no exception
        assert db.get_google_chat_webhook(AGENT, "alerts")["last_error"]


@pytest.mark.asyncio
class TestEnded:
    async def test_answered_follow_up_in_the_same_thread_without_button(self, world):
        _, _, notify, posts = world
        await notify.deliver_ended("answered", [_item(status="responded")])
        assert len(posts) == 1
        assert posts[0]["thread_key"] == "trinity-oq-oq-7"
        assert posts[0]["text"] == f"{PREFIX} Answered in Trinity."
        assert _buttons(posts[0]["card"]) == []

    @pytest.mark.parametrize("disposition, words", [("cancelled", "Resolved"), ("expired", "Expired"),
                                                    ("dismissed", "Resolved")])
    async def test_other_endings(self, world, disposition, words):
        _, _, notify, posts = world
        await notify.deliver_ended(disposition, [_item(status=disposition)])
        assert words in posts[0]["text"]

    async def test_items_below_threshold_get_no_follow_up(self, world):
        _, _, notify, posts = world
        await notify.deliver_ended("answered", [_item(priority="low")])
        assert posts == []

    async def test_a_row_about_a_person_gets_no_follow_up(self, world):
        from services.operator_queue_service import is_about_a_person
        _, _, notify, posts = world
        row = _item(status="responded", request_id="workspace-problem-dana")
        assert is_about_a_person(row)
        await notify.deliver_ended("answered", [row])
        assert posts == []

    async def test_the_observer_never_passes_who_ended(self, world, monkeypatch):
        from types import SimpleNamespace
        from services import operator_resume_service
        _, _, notify, posts = world
        scheduled = []
        monkeypatch.setattr(operator_resume_service, "spawn_on_loop", lambda fn: scheduled.append(fn))
        notify.on_ending(SimpleNamespace(rows=[_item(status="responded")], disposition="answered",
                                         actor_email="dana@example.com"))
        await scheduled[0]()
        assert posts and all("dana" not in p["text"] for p in posts)

    def test_the_observer_is_registered_with_the_ask_sink(self, world):
        from services import ask_service
        _, _, notify, _ = world
        notify.register()
        assert notify.on_ending in ask_service._observers
