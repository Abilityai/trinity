"""GCHAT-001 — Google Chat binding storage: encrypted at rest (Invariant #12).

Round-trips a binding through the real schema (both backends via
`tests/db_harness.py`) and proves:

- the service-account key, project id and subscription are stored only inside
  the AES-256-GCM envelope — none of them, and no fragment of the private key,
  appears in the row;
- the decrypted credentials come back intact;
- the plain binding read never carries the envelope or the key;
- allow-lists round-trip as lists and settings update in place;
- a subscription can be found (for the one-agent-per-subscription rule);
- delete removes the row.
"""

import json
import secrets

import pytest

from db_harness import db_backend, scalar  # noqa: F401

pytestmark = pytest.mark.unit

AGENT = "ops-agent"
FAKE_PEM = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQ-not-a-real-key\n-----END PRIVATE KEY-----\n"
SA_KEY = json.dumps({
    "type": "service_account",
    "project_id": "example-project",
    "private_key_id": "kid-0001",
    "private_key": FAKE_PEM,
    "client_email": "trinity-chat@example-project.iam.gserviceaccount.com",
    "token_uri": "https://oauth2.googleapis.com/token",
})
SUB = "projects/example-project/subscriptions/chat-events"


@pytest.fixture
def db(db_backend, monkeypatch):
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", secrets.token_hex(32))
    from database import db as _db
    return _db


def _create(db, agent=AGENT, sub=SUB):
    return db.create_google_chat_binding(
        agent_name=agent,
        credentials={"service_account_key": SA_KEY, "project_id": "example-project", "subscription": sub},
        allowed_spaces=["spaces/AAAAalerts"],
        allowed_emails=["dana@example.com"],
        allow_direct_messages=False,
        allow_proactive=True,
    )


def test_credentials_are_encrypted_at_rest(db):
    _create(db)
    raw = scalar("SELECT credentials_encrypted FROM google_chat_bindings WHERE agent_name = :a", a=AGENT)
    assert raw
    for plain in ("not-a-real-key", "BEGIN PRIVATE KEY", "kid-0001", "chat-events", "example-project",
                  "iam.gserviceaccount.com"):
        assert plain not in raw
    envelope = json.loads(raw)  # a JSON envelope, not a bare string
    assert isinstance(envelope, dict)


def test_credentials_round_trip(db):
    _create(db)
    creds = db.get_google_chat_credentials(AGENT)
    assert creds == {"service_account_key": SA_KEY, "project_id": "example-project", "subscription": SUB}


def test_plain_read_carries_no_secret(db):
    binding = _create(db)
    assert binding["agent_name"] == AGENT
    assert "credentials_encrypted" not in binding
    assert "not-a-real-key" not in json.dumps(binding)
    assert binding["allowed_spaces"] == ["spaces/AAAAalerts"]
    assert binding["allowed_emails"] == ["dana@example.com"]
    assert binding["allow_direct_messages"] is False
    assert binding["allow_proactive"] is True
    assert binding["enabled"] is True


def test_rebinding_replaces_credentials_and_keeps_one_row(db):
    _create(db)
    _create(db, sub="projects/example-project/subscriptions/other")
    assert scalar("SELECT COUNT(*) FROM google_chat_bindings WHERE agent_name = :a", a=AGENT) == 1
    assert db.get_google_chat_credentials(AGENT)["subscription"].endswith("/other")


def test_settings_update_in_place(db):
    _create(db)
    assert db.update_google_chat_settings(
        AGENT, allowed_spaces=["spaces/B"], allowed_emails=[], allow_direct_messages=True,
        allow_proactive=False, enabled=False)
    b = db.get_google_chat_binding(AGENT)
    assert b["allowed_spaces"] == ["spaces/B"] and b["allowed_emails"] == []
    assert b["allow_direct_messages"] is True and b["allow_proactive"] is False and b["enabled"] is False
    assert db.get_all_google_chat_bindings(enabled_only=True) == []
    assert not db.update_google_chat_settings("nobody", enabled=True)


def test_event_and_error_bookkeeping(db):
    _create(db)
    db.record_google_chat_error(AGENT, "pull failed: 403")
    assert db.get_google_chat_binding(AGENT)["last_error"] == "pull failed: 403"
    db.record_google_chat_event(AGENT)
    b = db.get_google_chat_binding(AGENT)
    assert b["last_error"] is None and b["last_event_at"]


def test_find_agent_by_subscription(db):
    _create(db)
    assert db.find_google_chat_agent_by_subscription(SUB) == AGENT
    assert db.find_google_chat_agent_by_subscription("projects/x/subscriptions/y") is None


def test_delete(db):
    _create(db)
    assert db.delete_google_chat_binding(AGENT)
    assert db.get_google_chat_binding(AGENT) is None
    assert db.get_google_chat_credentials(AGENT) is None
    assert not db.delete_google_chat_binding(AGENT)
