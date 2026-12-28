"""A reusable step in the connect-code exchange (#1930).

``mcp_connect_service.complete_exchange`` is the exchange's last two steps (the
person re-check, then the mint and its audit) as one public function, taking
the audit ``source`` and, optionally, the minted key's ``description``. ``issue_code(..., replace_live=False)`` issues a code
without replacing the person's own live one.

The route's own behaviour is pinned by ``test_ent1912_connect_routes.py``
(including ``key_create`` ``source == "connect_code"`` through the real route).
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from types import SimpleNamespace

import fakeredis
import module_split_guard
import pytest
from starlette.requests import Request

pytestmark = pytest.mark.unit

_AUDIT = "services.platform_audit_service"
TAG = None


@pytest.fixture(autouse=True)
def svc(monkeypatch):
    stand_in = sys.modules.get(_AUDIT)
    if stand_in is not None and not getattr(stand_in, "__file__", None):
        module_split_guard.evict(monkeypatch, _AUDIT)
    importlib.import_module(_AUDIT)
    from services import mcp_connect_service as svc

    return svc


@pytest.fixture
def redis_client(svc, monkeypatch):
    global TAG
    TAG = svc.instance_tag("install-under-test")
    client = fakeredis.FakeRedis()
    monkeypatch.setattr(svc, "_redis", lambda: client)
    monkeypatch.setattr(svc, "instance_tag", lambda seed=None, mint=False: TAG)
    return client


@pytest.fixture
def audit(monkeypatch):
    rows = []

    async def log(*args, **kwargs):
        rows.append(kwargs)
        return "evt"

    audit_mod = importlib.import_module(_AUDIT)
    monkeypatch.setattr(audit_mod.platform_audit_service, "log", log)
    return rows


@pytest.fixture
def no_revocation(monkeypatch):
    import dependencies

    monkeypatch.setattr(dependencies, "is_token_revoked", lambda jti: False)
    monkeypatch.setattr(dependencies, "session_predates_user_revoke", lambda payload: False)


class _Store:
    def __init__(self, users):
        self.users = users
        self.minted = []

    def get_user_by_username(self, username):
        return self.users.get(username)

    def create_mcp_api_key(self, username, create):
        key = SimpleNamespace(
            id=f"k{len(self.minted) + 1}", api_key="trinity_mcp_secret", name=create.name,
            scope="user", description=create.description,
        )
        self.minted.append((username, key))
        return key


def _request():
    return Request({
        "type": "http", "method": "POST", "path": "/api/somewhere", "headers": [],
        "client": ("203.0.113.9", 1234), "query_string": b"",
    })


ADA = {"id": 1, "username": "ada", "email": "ada@example.com", "role": "creator", "suspended_at": None}


def _payload(**over):
    return {"user_id": 1, "username": "ada", "jti": None, "iat_ms": None, **over}


class TestCompleteExchange:
    def test_mints_and_audits_with_the_source_it_is_given(self, svc, audit, no_revocation):
        store = _Store({"ada": ADA})
        done = asyncio.run(svc.complete_exchange(
            _request(), _payload(), "abcd1234", "ada-laptop", source="elsewhere", store=store,
        ))
        assert [u for u, _ in store.minted] == ["ada"]
        assert store.minted[0][1].name == "ada-laptop"
        assert done.api_key == "trinity_mcp_secret"
        assert done.key_id == "k1" and done.key_name == "ada-laptop" and done.username == "ada"
        actions = [r["event_action"] for r in audit]
        assert actions == ["connect_code_exchange", "key_create"]
        assert audit[1]["details"]["source"] == "elsewhere"
        assert audit[0]["details"]["code_ref"] == "abcd1234"
        assert "trinity_mcp_secret" not in repr(audit)

    def test_the_given_description_is_the_one_stored(self, svc, audit, no_revocation):
        store = _Store({"ada": ADA})
        asyncio.run(svc.complete_exchange(
            _request(), _payload(), "abcd1234", "ada-laptop", source="elsewhere", store=store,
            description="Minted by another step",
        ))
        assert store.minted[0][1].description == "Minted by another step"

    def test_without_a_description_the_default_is_stored(self, svc, audit, no_revocation):
        store = _Store({"ada": ADA})
        asyncio.run(svc.complete_exchange(
            _request(), _payload(), "abcd1234", "ada-laptop", source="elsewhere", store=store,
        ))
        assert store.minted[0][1].description == svc.KEY_DESCRIPTION

    def test_suspended_person_is_refused_and_nothing_minted(self, svc, audit, no_revocation):
        store = _Store({"ada": {**ADA, "suspended_at": "t"}})
        with pytest.raises(svc.ExchangeRefused) as exc:
            asyncio.run(svc.complete_exchange(
                _request(), _payload(), "abcd1234", "ada-laptop", source="elsewhere", store=store,
            ))
        assert (exc.value.status, exc.value.reason) == (403, "connect_code_revoked")
        assert store.minted == []
        assert [r["event_action"] for r in audit] == ["connect_code_refused"]

    def test_mint_failure_is_connect_failed(self, svc, audit, no_revocation):
        store = _Store({"ada": ADA})
        store.create_mcp_api_key = lambda *a, **k: None
        with pytest.raises(svc.ExchangeRefused) as exc:
            asyncio.run(svc.complete_exchange(
                _request(), _payload(), "abcd1234", "ada-laptop", source="elsewhere", store=store,
            ))
        assert (exc.value.status, exc.value.reason) == (500, "connect_failed")


class TestIssueWithoutReplacing:
    def test_replace_live_false_leaves_the_live_code_readable(self, svc, redis_client):
        first = svc.issue_code(user_id=1, username="ada", jti="j", iat_ms=1)
        second = svc.issue_code(user_id=1, username="ada", iat_ms=2, replace_live=False)
        assert second.replaced_ref is None
        assert redis_client.exists(f"mcpconnect:live:{svc.code_hash(first.code)}")
        # The person's pointer still names their own code.
        assert redis_client.get("mcpconnect:user:1").decode() == svc.code_hash(first.code)
        # Both codes spend.
        assert svc.consume_code(first.code).outcome is svc.ConsumeOutcome.OK
        res = svc.consume_code(second.code)
        assert res.outcome is svc.ConsumeOutcome.OK
        assert res.payload["iat_ms"] == 2 and res.payload["jti"] is None

    def test_default_still_replaces(self, svc, redis_client):
        first = svc.issue_code(user_id=1, username="ada", jti="j", iat_ms=1)
        second = svc.issue_code(user_id=1, username="ada", jti="j", iat_ms=1)
        assert second.replaced_ref == first.code_ref
        assert svc.consume_code(first.code).outcome is svc.ConsumeOutcome.REPLACED
