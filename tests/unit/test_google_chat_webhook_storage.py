"""GCHAT-WEBHOOK — webhook bindings at rest (Invariant #12).

Round-trips bindings through the real schema (both backends via
`tests/db_harness.py`): the URL (whose key and token ARE the credential) is only
inside the AES-256-GCM envelope, plain reads never carry it, names are unique
per agent, settings update in place, and delete removes the row.
"""

import json
import secrets

import pytest

from db_harness import db_backend, scalar  # noqa: F401

pytestmark = pytest.mark.unit

AGENT = "ops-agent"
SPACE = "spaces/AAAAexample1"
KEY = "AIzaFAKEkey-not-real_0123456789"
TOKEN = "fakeTokenValue-not-real%3D"
URL = f"https://chat.googleapis.com/v1/{SPACE}/messages?key={KEY}&token={TOKEN}"


@pytest.fixture
def db(db_backend, monkeypatch):
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", secrets.token_hex(32))
    from database import db as _db
    return _db


def _create(db, name="alerts", url=URL, **kw):
    return db.create_google_chat_webhook(AGENT, name, webhook_url=url, space=SPACE, token_hint="AzD",
                                         message_prefix=kw.get("message_prefix", ""),
                                         notify_min_priority=kw.get("notify_min_priority"))


def test_url_is_encrypted_at_rest(db):
    _create(db)
    raw = scalar("SELECT webhook_url_encrypted FROM google_chat_webhooks WHERE agent_name = :a", a=AGENT)
    assert raw and KEY not in raw and TOKEN not in raw and "chat.googleapis.com" not in raw
    assert isinstance(json.loads(raw), dict)


def test_url_round_trips_only_through_the_accessor(db):
    hook = _create(db)
    assert db.get_google_chat_webhook_url(AGENT, "alerts") == URL
    assert "webhook_url_encrypted" not in hook and KEY not in json.dumps(hook) and TOKEN not in json.dumps(hook)
    assert hook["space"] == SPACE and hook["enabled"] is True and hook["message_prefix"] == ""
    assert hook["notify_min_priority"] is None


def test_names_are_unique_per_agent_and_replace(db):
    _create(db)
    other = URL.replace(KEY, "AIzaOTHERkey-not-real_000000000")
    _create(db, url=other)
    assert scalar("SELECT COUNT(*) FROM google_chat_webhooks WHERE agent_name = :a", a=AGENT) == 1
    assert db.get_google_chat_webhook_url(AGENT, "alerts") == other
    _create(db, name="digest")
    assert [h["name"] for h in db.list_google_chat_webhooks(AGENT)] == ["alerts", "digest"]


def test_settings_update_in_place_and_keep_the_url(db):
    _create(db)
    assert db.update_google_chat_webhook(AGENT, "alerts", message_prefix="[test]", enabled=False,
                                         notify_min_priority="high")
    hook = db.get_google_chat_webhook(AGENT, "alerts")
    assert hook["message_prefix"] == "[test]" and hook["enabled"] is False
    assert hook["notify_min_priority"] == "high"
    assert db.get_google_chat_webhook_url(AGENT, "alerts") == URL
    assert db.update_google_chat_webhook(AGENT, "alerts", message_prefix="", notify_min_priority="")
    hook = db.get_google_chat_webhook(AGENT, "alerts")
    assert hook["message_prefix"] == "" and hook["notify_min_priority"] is None
    assert not db.update_google_chat_webhook(AGENT, "nope", enabled=True)


def test_post_and_error_bookkeeping(db):
    _create(db)
    db.record_google_chat_webhook_error(AGENT, "alerts", "HTTP 403")
    assert db.get_google_chat_webhook(AGENT, "alerts")["last_error"] == "HTTP 403"
    db.record_google_chat_webhook_posted(AGENT, "alerts")
    hook = db.get_google_chat_webhook(AGENT, "alerts")
    assert hook["last_error"] is None and hook["last_posted_at"]


def test_delete(db):
    _create(db)
    assert db.delete_google_chat_webhook(AGENT, "alerts")
    assert db.get_google_chat_webhook(AGENT, "alerts") is None
    assert db.get_google_chat_webhook_url(AGENT, "alerts") is None
    assert not db.delete_google_chat_webhook(AGENT, "alerts")
