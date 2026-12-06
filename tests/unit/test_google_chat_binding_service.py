"""GCHAT-001 — binding validation and the agent post path (no network).

Covers `services/google_chat_binding_service.py` against the real schema (both
backends via `tests/db_harness.py`), with Google's token and REST calls
replaced by recorders:

- a bad key, a subscription bound to another agent, a subscription the
  service account cannot consume, and a bad space are refused with named
  reasons; a good binding is stored and described without its key;
- an agent post needs the binding's proactive consent, an allowed space and a
  thread of that space; a post lands in the session its thread maps to, so a
  reply in that thread continues the conversation with the post in context;
- settings normalise spaces (ids, Chat URLs) and emails.
"""

import json
import secrets

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from db_harness import db_backend  # noqa: F401

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

AGENT = "ops-agent"
ALERTS = "spaces/AAAAalerts"
SUB = "projects/example-project/subscriptions/chat-events"


@pytest.fixture(scope="module")
def sa_key():
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                          serialization.NoEncryption()).decode()
    return json.dumps({
        "type": "service_account", "project_id": "example-project", "private_key_id": "kid-1",
        "private_key": pem, "client_email": "trinity-chat@example-project.iam.gserviceaccount.com",
        "token_uri": "https://oauth2.googleapis.com/token",
    })


@pytest.fixture
def world(db_backend, monkeypatch):
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", secrets.token_hex(32))
    from database import db
    from services import google_chat_binding_service as svc
    from services import google_chat_service, rate_limiter
    from services.google_chat_auth import token_cache

    calls = {"posts": [], "perms": ["pubsub.subscriptions.consume"]}

    async def fake_token(key, scopes=None, client=None):
        return "ya29.token"

    async def fake_perms(token, subscription, client=None):
        return list(calls["perms"])

    async def fake_create(token, space, text, thread_name=None, client=None):
        calls["posts"].append({"space": space, "text": text, "thread_name": thread_name})
        return {"name": f"{space}/messages/out-{len(calls['posts'])}",
                "thread": {"name": thread_name or f"{space}/threads/new-{len(calls['posts'])}"}}

    monkeypatch.setattr(token_cache, "get_token", fake_token)
    monkeypatch.setattr(google_chat_service, "check_subscription_permissions", fake_perms)
    monkeypatch.setattr(google_chat_service, "create_message", fake_create)
    monkeypatch.setattr(rate_limiter, "enforce", lambda *a, **k: None)
    return db, svc, calls


async def _bind(svc, sa_key, **over):
    kw = dict(service_account_key=sa_key, project_id="example-project", subscription="chat-events",
              allowed_spaces=[ALERTS], allowed_emails=[], allow_direct_messages=True, allow_proactive=True)
    kw.update(over)
    return await svc.bind(AGENT, **kw)


class TestBind:
    async def test_a_good_binding_is_stored_and_described_without_the_key(self, world, sa_key):
        db, svc, _ = world
        out = await _bind(svc, sa_key)
        assert out["configured"] is True
        assert out["subscription"] == SUB
        assert out["service_account_email"] == "trinity-chat@example-project.iam.gserviceaccount.com"
        assert "PRIVATE KEY" not in json.dumps(out)
        assert db.get_google_chat_credentials(AGENT)["subscription"] == SUB

    async def test_a_bad_key_is_refused(self, world):
        _, svc, _ = world
        with pytest.raises(svc.GoogleChatBindingError) as e:
            await _bind(svc, '{"type": "authorized_user"}')
        assert e.value.status_code == 400

    async def test_a_subscription_bound_elsewhere_is_409(self, world, sa_key):
        db, svc, _ = world
        await svc.bind("other-agent", service_account_key=sa_key, project_id="example-project",
                       subscription=SUB, allowed_spaces=[], allowed_emails=[],
                       allow_direct_messages=True, allow_proactive=False)
        with pytest.raises(svc.GoogleChatBindingError) as e:
            await _bind(svc, sa_key)
        assert e.value.status_code == 409 and "other-agent" in str(e.value.detail)

    async def test_missing_consume_permission_is_named(self, world, sa_key):
        _, svc, calls = world
        calls["perms"] = []
        with pytest.raises(svc.GoogleChatBindingError) as e:
            await _bind(svc, sa_key)
        assert e.value.status_code == 400 and "Pub/Sub Subscriber" in e.value.detail

    async def test_spaces_and_emails_are_normalised(self, world, sa_key):
        _, svc, _ = world
        out = await _bind(svc, sa_key, allowed_spaces=["AAAAalerts", "https://chat.google.com/room/BBBB", ALERTS],
                          allowed_emails=[" Dana@Example.com "])
        assert out["allowed_spaces"] == [ALERTS, "spaces/BBBB"]
        assert out["allowed_emails"] == ["dana@example.com"]

    async def test_a_bad_space_or_email_is_refused(self, world, sa_key):
        _, svc, _ = world
        for over in ({"allowed_spaces": ["spaces/../x"]}, {"allowed_emails": ["not-an-email"]}):
            with pytest.raises(svc.GoogleChatBindingError) as e:
                await _bind(svc, sa_key, **over)
            assert e.value.status_code == 400


class TestAgentPost:
    async def test_consent_is_required(self, world, sa_key):
        _, svc, calls = world
        await _bind(svc, sa_key, allow_proactive=False)
        with pytest.raises(svc.GoogleChatBindingError) as e:
            await svc.post_agent_message(AGENT, space=ALERTS, message="hi", thread_name=None)
        assert e.value.status_code == 403 and e.value.detail["code"] == "proactive_not_allowed"
        assert calls["posts"] == []

    async def test_only_allowed_spaces(self, world, sa_key):
        _, svc, _ = world
        await _bind(svc, sa_key)
        with pytest.raises(svc.GoogleChatBindingError) as e:
            await svc.post_agent_message(AGENT, space="spaces/OTHER", message="hi", thread_name=None)
        assert e.value.status_code == 404

    async def test_thread_must_belong_to_the_space(self, world, sa_key):
        _, svc, _ = world
        await _bind(svc, sa_key)
        with pytest.raises(svc.GoogleChatBindingError) as e:
            await svc.post_agent_message(AGENT, space=ALERTS, message="hi",
                                         thread_name="spaces/OTHER/threads/t1")
        assert e.value.status_code == 400

    async def test_a_post_seeds_its_thread_session(self, world, sa_key):
        db, svc, calls = world
        await _bind(svc, sa_key)
        out = await svc.post_agent_message(AGENT, space=ALERTS, message="**Verdict changed:** degraded",
                                           thread_name=None)
        assert out["sent"] is True
        thread = out["thread_name"]
        assert thread == f"{ALERTS}/threads/new-1"
        assert calls["posts"][0]["text"] == "*Verdict changed:* degraded"  # Chat formatting

        # A reply in that thread resolves to the same session, which holds the post.
        from adapters.google_chat_adapter import GoogleChatAdapter, session_key_for_thread
        key = session_key_for_thread(ALERTS, thread)
        session = db.get_public_chat_session_by_identifier(AGENT, key)
        assert session is not None
        assert GoogleChatAdapter().is_active_thread(AGENT, key) is True
        sid = session.id if hasattr(session, "id") else session["id"]
        ctx = db.build_public_chat_context(sid, "why?")
        assert "Verdict changed" in ctx

    async def test_a_follow_up_goes_into_the_given_thread(self, world, sa_key):
        _, svc, calls = world
        await _bind(svc, sa_key)
        t = f"{ALERTS}/threads/thread-0001"
        out = await svc.post_agent_message(AGENT, space=ALERTS, message="update", thread_name=t)
        assert calls["posts"][0]["thread_name"] == t and out["thread_name"] == t

    async def test_list_spaces(self, world, sa_key):
        _, svc, _ = world
        assert svc.list_spaces(AGENT)["configured"] is False
        await _bind(svc, sa_key)
        listed = svc.list_spaces(AGENT)
        assert listed["spaces"] == [{"channel_type": "google_chat", "space": ALERTS, "allow_proactive": True}]


class TestSettings:
    async def test_update_and_delete(self, world, sa_key):
        db, svc, _ = world
        await _bind(svc, sa_key)
        out = svc.update_settings(AGENT, allowed_spaces=["CCCC"], allow_proactive=False, enabled=False)
        assert out["allowed_spaces"] == ["spaces/CCCC"] and out["enabled"] is False
        svc.delete(AGENT)
        assert db.get_google_chat_binding(AGENT) is None
        with pytest.raises(svc.GoogleChatBindingError):
            svc.delete(AGENT)
