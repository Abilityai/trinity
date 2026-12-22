"""Unit tests for MCP inline email auth (#848) — the backend half.

Four internal endpoints the MCP server calls for a keyless session. The tests
below are organised around the two properties the feature must not lose:

  * ``/request`` is not an open email relay AND its unknown-address branch is
    indistinguishable from the known one (byte-identical body, no code row, no
    audit row, silent rate-limit skip).
  * The internal secret authenticates the CALLER, never the action — every data
    call re-gates on the asserted email's own access, and nothing ever returns a
    credential.

True unit tests: no Docker, no running backend, no real Redis. The DB is a
throwaway sqlite seeded with just the tables these paths touch.
"""
from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import pytest


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_SECRET = "unit-internal-secret"
_HDR = {"X-Internal-Secret": _SECRET}

_OWNER = "owner@example.com"
_SHARED = "shared@example.com"
_UNKNOWN = "nobody@example.com"


@pytest.fixture()
def inline_db(tmp_path, monkeypatch):
    """Fresh sqlite with the tables inline auth reads/writes."""
    db_file = tmp_path / "trinity-848.db"
    monkeypatch.setenv("TRINITY_DB_PATH", str(db_file))

    import db.connection as conn_mod
    monkeypatch.setattr(conn_mod, "DB_PATH", str(db_file))

    from db.engine import get_engine
    from db.tables import (
        metadata as oss_metadata,
        users,
        agent_ownership,
        agent_sharing,
        email_login_codes,
        email_whitelist,
        enterprise_connectors,
        mcp_api_keys,
        idempotency_keys,
        schedule_executions,
        system_settings,
    )
    oss_metadata.create_all(
        get_engine(),
        tables=[
            users, agent_ownership, agent_sharing, email_login_codes,
            email_whitelist, enterprise_connectors, mcp_api_keys, idempotency_keys,
            # trinity-enterprise#1412: the chat creates its row before dispatch
            # (and resolves the model it stamps on it from the settings).
            schedule_executions, system_settings,
        ],
    )

    from sqlalchemy import insert
    with get_engine().begin() as conn:
        conn.execute(insert(users).values(
            id=1, username=_OWNER, role="creator", email=_OWNER,
            created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z",
        ))
        conn.execute(insert(agent_ownership).values(
            agent_name="agent-a", owner_id=1, created_at="2026-01-01T00:00:00Z",
        ))
        conn.execute(insert(agent_ownership).values(
            agent_name="agent-b", owner_id=1, created_at="2026-01-01T00:00:00Z",
        ))
        # agent-a is shared with an address that has NO user account yet — the
        # exact user inline auth exists to onboard.
        conn.execute(insert(agent_sharing).values(
            agent_name="agent-a", shared_with_email=_SHARED, shared_by_id=1,
            created_at="2026-01-01T00:00:00Z",
        ))
        conn.execute(insert(enterprise_connectors).values(
            agent_name="agent-a", enabled=1, created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        ))
        # agent-b is shared too, but its connector is DISABLED.
        conn.execute(insert(agent_sharing).values(
            agent_name="agent-b", shared_with_email=_SHARED, shared_by_id=1,
            created_at="2026-01-01T00:00:00Z",
        ))
        conn.execute(insert(enterprise_connectors).values(
            agent_name="agent-b", enabled=0, created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z",
        ))
    yield str(db_file)


@pytest.fixture()
def client(inline_db, monkeypatch):
    monkeypatch.setenv("INTERNAL_API_SECRET", _SECRET)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import config
    from routers.mcp_auth import router

    # #848 is default-OFF; the router 404s the whole surface unless the flag is
    # on. Patch the resolved module attribute rather than the env var — config
    # reads os.getenv at import time, and the unit conftest's module eviction
    # makes "which import won" unpredictable.
    monkeypatch.setattr(config, "MCP_INLINE_AUTH_ENABLED", True)

    app = FastAPI()
    app.include_router(router)
    return TestClient(app, raise_server_exceptions=True)


@pytest.fixture
def client_flag_off(inline_db, monkeypatch):
    """The same surface with inline auth disabled — the default posture."""
    monkeypatch.setenv("INTERNAL_API_SECRET", _SECRET)
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import config
    from routers.mcp_auth import router

    monkeypatch.setattr(config, "MCP_INLINE_AUTH_ENABLED", False)

    app = FastAPI()
    app.include_router(router)
    return TestClient(app, raise_server_exceptions=True)


@pytest.fixture(autouse=True)
def _reset_global_request_limiter(client, monkeypatch):
    """Neutralise the coarse global /request ceiling for most tests.

    ``rate_limiter`` falls back to a MODULE-LEVEL in-process bucket when Redis
    is absent, so its state is shared by every test in this file and the ~60/min
    budget is exhausted part-way through the run — silently, because an
    over-limit /request is a deliberate no-op with the same 202. Tests would
    then fail for a reason unrelated to what they assert.

    The ceiling itself is covered explicitly by
    ``TestGlobalRequestRateLimit``, which opts back in.
    """
    # Through the router's live reference, not a fresh import: the unit
    # conftest evicts backend modules before every test, so a fresh import can
    # hand back a different module object and the patch would land on nothing.
    # Same trap the ``audit_rows``/``sent_emails`` fixtures document.
    import routers.mcp_auth as router_mod
    svc = router_mod.mcp_auth_service
    RateLimitResult = type(svc.rate_limiter.check("__probe__", 10**6, 1))

    monkeypatch.setattr(
        svc.rate_limiter,
        "check",
        lambda *a, **k: RateLimitResult(allowed=True, remaining=999, retry_after=0, limit=999),
    )


@pytest.fixture(autouse=True)
def _no_redis_limiters(client, monkeypatch):
    """The auth limiters fail open when Redis is absent; pin that explicitly so
    a developer machine with a live Redis can't make these tests flaky (several
    tests here deliberately burn OTP attempts). Resolved after ``client`` for
    the same module-eviction reason as ``audit_rows``."""
    import routers.auth as auth_mod
    monkeypatch.setattr(auth_mod, "get_redis_client", lambda: None)


@pytest.fixture(autouse=True)
def audit_rows(client, monkeypatch):
    """Capture audit writes instead of hitting the DB.

    Patches the singleton *as the router module holds it*, and only after the
    client is built. The unit conftest evicts backend modules from
    ``sys.modules`` before every test, so a singleton resolved by an earlier
    import is not necessarily the one the router will call — patch the live
    reference, not a freshly-imported one.
    """
    import routers.mcp_auth as router_mod
    rows = []

    async def _log(**kwargs):
        rows.append(kwargs)

    monkeypatch.setattr(router_mod.platform_audit_service, "log", _log)
    return rows


@pytest.fixture()
def sent_emails(client, monkeypatch):
    """Intercept the fire-and-forget code dispatch (no real mail, ever).

    Depends on ``client`` so it patches the same service module the router
    imported — see ``audit_rows``.
    """
    sent = []

    async def _dispatch(email, code):
        sent.append((email, code))

    import services.mcp_auth_service as svc
    monkeypatch.setattr(svc, "_dispatch_code_email", _dispatch)
    return sent


def _code_rows():
    from db.engine import get_engine
    from db.tables import email_login_codes
    from sqlalchemy import select
    with get_engine().connect() as conn:
        return conn.execute(select(email_login_codes)).mappings().all()


# ---------------------------------------------------------------------------
# /request — not an email relay, and enumeration-safe
# ---------------------------------------------------------------------------

class TestRequestEnumerationSafety:
    def test_known_and_unknown_return_byte_identical_responses(self, client, sent_emails):
        """The whole point. Same status, same bytes — a caller cannot tell
        whether the address is registered here."""
        known = client.post("/api/internal/mcp-auth/request",
                            json={"email": _SHARED}, headers=_HDR)
        unknown = client.post("/api/internal/mcp-auth/request",
                              json={"email": _UNKNOWN}, headers=_HDR)

        assert known.status_code == unknown.status_code == 202
        assert known.content == unknown.content
        assert known.json() == {"status": "ok"}
        # No expires_in_seconds / message differential leaking back in.
        assert set(known.json().keys()) == {"status"}

    def test_unknown_email_sends_nothing_and_creates_no_code(self, client, sent_emails):
        """An unauthenticated caller must not be able to make Trinity email an
        arbitrary address — the open-relay property."""
        r = client.post("/api/internal/mcp-auth/request",
                        json={"email": _UNKNOWN}, headers=_HDR)
        assert r.status_code == 202
        assert sent_emails == []
        assert _code_rows() == []

    def test_known_shared_email_gets_a_code(self, client, sent_emails):
        """An address on an agent's sharing allow-list is 'known' even with no
        user account — that is the onboarding case the feature exists for."""
        r = client.post("/api/internal/mcp-auth/request",
                        json={"email": _SHARED}, headers=_HDR)
        assert r.status_code == 202
        assert [e for e, _c in sent_emails] == [_SHARED]
        rows = _code_rows()
        assert len(rows) == 1 and rows[0]["email"] == _SHARED

    def test_existing_user_email_gets_a_code(self, client, sent_emails):
        client.post("/api/internal/mcp-auth/request",
                    json={"email": _OWNER}, headers=_HDR)
        assert [e for e, _c in sent_emails] == [_OWNER]

    def test_email_is_normalized(self, client, sent_emails):
        client.post("/api/internal/mcp-auth/request",
                    json={"email": f"  {_SHARED.upper()}  "}, headers=_HDR)
        assert [e for e, _c in sent_emails] == [_SHARED]

    def test_emits_no_audit_row(self, client, sent_emails, audit_rows):
        """An audit row is itself an enumeration oracle — the known branch must
        not write one the unknown branch doesn't."""
        client.post("/api/internal/mcp-auth/request",
                    json={"email": _SHARED}, headers=_HDR)
        client.post("/api/internal/mcp-auth/request",
                    json={"email": _UNKNOWN}, headers=_HDR)
        assert audit_rows == []

    def test_rate_limit_caps_at_3_per_10_min_with_same_response(self, client, sent_emails):
        """Over-limit is a silent skip, never a 429 — a status differential on
        the 4th request would tell the caller the first 3 were 'real'."""
        bodies = []
        for _ in range(5):
            r = client.post("/api/internal/mcp-auth/request",
                            json={"email": _SHARED}, headers=_HDR)
            assert r.status_code == 202
            bodies.append(r.content)
    
        assert len(sent_emails) == 3, "cap is 3 sends per 10-minute window"
        assert len(set(bodies)) == 1, "every response identical, limited or not"

    def test_known_email_lookup_failure_fails_closed(self, client, sent_emails, monkeypatch):
        """If we cannot answer 'do we know this address', we must not email it."""
        import services.mcp_auth_service as svc
        monkeypatch.setattr(
            svc.db, "get_user_by_email",
            lambda _e: (_ for _ in ()).throw(RuntimeError("db down")),
        )
        r = client.post("/api/internal/mcp-auth/request",
                        json={"email": _SHARED}, headers=_HDR)
        assert r.status_code == 202
        assert sent_emails == []


# ---------------------------------------------------------------------------
# /verify
# ---------------------------------------------------------------------------

def _issue_code(email: str) -> str:
    from database import db
    return db.create_login_code(email, expiry_minutes=10)["code"]


class TestVerify:
    def test_bad_code_returns_401_and_audits_login_failed(self, client, audit_rows):
        r = client.post("/api/internal/mcp-auth/verify",
                        json={"email": _SHARED, "code": "000000"}, headers=_HDR)
        assert r.status_code == 401

        failures = [a for a in audit_rows if a["event_action"] == "login_failed"]
        assert len(failures) == 1
        assert failures[0]["source"] == "mcp"
        assert failures[0]["details"] == {"method": "mcp_inline", "email": _SHARED}

    def test_success_returns_accessible_agents(self, client):
        code = _issue_code(_SHARED)
        r = client.post("/api/internal/mcp-auth/verify",
                        json={"email": _SHARED, "code": code}, headers=_HDR)
        assert r.status_code == 200
        body = r.json()
        assert body["verified"] is True
        assert body["username"] == _SHARED
        # agent-a only: agent-b is shared but its connector is disabled.
        assert [a["name"] for a in body["agents"]] == ["agent-a"]

    def test_success_returns_no_credential_of_any_kind(self, client):
        """§7.6: session, not a minted key. Scan the WHOLE payload — a nested
        token would pass a top-level key check."""
        code = _issue_code(_SHARED)
        r = client.post("/api/internal/mcp-auth/verify",
                        json={"email": _SHARED, "code": code}, headers=_HDR)
        assert r.status_code == 200

        raw = json.dumps(r.json()).lower()
        for forbidden in ("token", "api_key", "apikey", "secret",
                          "trinity_mcp_", "password", "bearer", "access_token"):
            assert forbidden not in raw, f"credential-ish field {forbidden!r} in verify payload"

        def _keys(node):
            if isinstance(node, dict):
                for k, v in node.items():
                    yield k
                    yield from _keys(v)
            elif isinstance(node, list):
                for item in node:
                    yield from _keys(item)

        assert set(_keys(r.json())) == {"verified", "username", "agents", "name", "description"}

    def test_first_login_creates_user_with_role_user_never_creator(self, client):
        """#314 regression: an access grant must not silently promote."""
        code = _issue_code(_SHARED)
        r = client.post("/api/internal/mcp-auth/verify",
                        json={"email": _SHARED, "code": code}, headers=_HDR)
        assert r.status_code == 200

        from database import db
        user = db.get_user_by_email(_SHARED)
        assert user is not None
        assert user["role"] == "user", "inline login must never mint a creator"

    def test_success_audits_login_success(self, client, audit_rows):
        code = _issue_code(_SHARED)
        client.post("/api/internal/mcp-auth/verify",
                    json={"email": _SHARED, "code": code}, headers=_HDR)
        ok = [a for a in audit_rows if a["event_action"] == "login_success"]
        assert len(ok) == 1
        assert ok[0]["source"] == "mcp"
        assert ok[0]["target_id"] == _SHARED

    def test_code_is_single_use(self, client):
        code = _issue_code(_SHARED)
        first = client.post("/api/internal/mcp-auth/verify",
                            json={"email": _SHARED, "code": code}, headers=_HDR)
        second = client.post("/api/internal/mcp-auth/verify",
                             json={"email": _SHARED, "code": code}, headers=_HDR)
        assert first.status_code == 200
        assert second.status_code == 401

    def test_verified_unknown_email_gets_no_agents(self, client):
        """A code issued for an address nothing is shared with verifies fine but
        reaches nothing — access is the sharing gate, not the code."""
        code = _issue_code(_UNKNOWN)
        r = client.post("/api/internal/mcp-auth/verify",
                        json={"email": _UNKNOWN, "code": code}, headers=_HDR)
        assert r.status_code == 200
        assert r.json()["agents"] == []


# ---------------------------------------------------------------------------
# /playbooks + /chat — the per-call authorization gate
# ---------------------------------------------------------------------------

_PLAYBOOKS = "/api/internal/mcp-auth/playbooks"
_CHAT = "/api/internal/mcp-auth/chat"
_RECEIPT = "/api/internal/mcp-auth/receipt"


class TestAccessGate:
    def test_playbooks_403_when_email_lacks_access(self, client):
        r = client.post(_PLAYBOOKS, json={"email": _UNKNOWN, "agent": "agent-a"},
                        headers=_HDR)
        assert r.status_code == 403

    def test_chat_403_when_email_lacks_access(self, client):
        r = client.post(_CHAT, json={"email": _UNKNOWN, "agent": "agent-a",
                                     "message": "hi"}, headers=_HDR)
        assert r.status_code == 403

    def test_playbooks_403_when_connector_disabled(self, client):
        """agent-b IS shared with this email — the connector being off is what
        denies it."""
        r = client.post(_PLAYBOOKS, json={"email": _SHARED, "agent": "agent-b"},
                        headers=_HDR)
        assert r.status_code == 403

    def test_chat_403_when_connector_disabled(self, client):
        r = client.post(_CHAT, json={"email": _SHARED, "agent": "agent-b",
                                     "message": "hi"}, headers=_HDR)
        assert r.status_code == 403

    def test_playbooks_403_for_unknown_agent(self, client):
        r = client.post(_PLAYBOOKS, json={"email": _SHARED, "agent": "no-such-agent"},
                        headers=_HDR)
        assert r.status_code == 403

    def test_denied_bodies_are_uniform(self, client):
        """No-access vs connector-disabled vs no-such-agent must not be
        distinguishable — that split enumerates the fleet."""
        a = client.post(_PLAYBOOKS, json={"email": _UNKNOWN, "agent": "agent-a"}, headers=_HDR)
        b = client.post(_PLAYBOOKS, json={"email": _SHARED, "agent": "agent-b"}, headers=_HDR)
        c = client.post(_PLAYBOOKS, json={"email": _SHARED, "agent": "nope"}, headers=_HDR)
        assert a.status_code == b.status_code == c.status_code == 403
        assert a.content == b.content == c.content

    def test_playbooks_allowed_returns_exposed_set(self, client):
        live = [
            {"name": "cso", "description": "audit", "user_invocable": True},
            {"name": "internal-only", "user_invocable": False},
        ]
        with patch("services.mcp_auth_service.fetch_live_playbooks",
                   new=AsyncMock(return_value=live)):
            r = client.post(_PLAYBOOKS, json={"email": _SHARED, "agent": "agent-a"},
                            headers=_HDR)
        assert r.status_code == 200
        assert [p["name"] for p in r.json()] == ["cso"]

    def test_chat_allowed_dispatches_and_returns_response(self, client):
        from services.task_execution_service import TaskExecutionResult
        result = TaskExecutionResult(
            execution_id="exec-1", status="success", response="hello there",
        )
        svc = AsyncMock()
        svc.execute_task = AsyncMock(return_value=result)
        with patch("services.task_execution_service.get_task_execution_service",
                   return_value=svc):
            r = client.post(_CHAT, json={"email": _SHARED, "agent": "agent-a",
                                         "message": "hi"}, headers=_HDR)
        assert r.status_code == 200
        assert r.json()["response"] == "hello there"
        assert r.json()["execution_id"] == "exec-1"

        kwargs = svc.execute_task.await_args.kwargs
        assert kwargs["agent_name"] == "agent-a"
        assert kwargs["source_user_email"] == _SHARED
        assert kwargs["triggered_by"] == "mcp"

    def test_chat_gate_runs_before_dispatch(self, client):
        """A denied caller must never reach the execution path at all."""
        svc = AsyncMock()
        with patch("services.task_execution_service.get_task_execution_service",
                   return_value=svc):
            r = client.post(_CHAT, json={"email": _UNKNOWN, "agent": "agent-a",
                                         "message": "hi"}, headers=_HDR)
        assert r.status_code == 403
        svc.execute_task.assert_not_awaited()


# ---------------------------------------------------------------------------
# Invariant #18 — idempotency on the chat trigger boundary
# ---------------------------------------------------------------------------

class TestChatIdempotency:
    def test_same_key_replays_without_a_second_dispatch(self, client):
        from services.task_execution_service import TaskExecutionResult
        result = TaskExecutionResult(
            execution_id="exec-1", status="success", response="once",
        )
        svc = AsyncMock()
        svc.execute_task = AsyncMock(return_value=result)
        body = {"email": _SHARED, "agent": "agent-a", "message": "hi",
                "idempotency_key": "k-1"}

        with patch("services.task_execution_service.get_task_execution_service",
                   return_value=svc):
            first = client.post(_CHAT, json=body, headers=_HDR)
            second = client.post(_CHAT, json=body, headers=_HDR)

        assert first.status_code == 200 and second.status_code == 200
        assert second.json()["response"] == "once"
        assert second.headers.get("X-Idempotent-Replay") == "true"
        assert svc.execute_task.await_count == 1

    def test_same_key_different_identity_does_not_replay(self, client):
        """The idempotency scope must include the verified email.

        Regression for the cross-user disclosure found in review: the scope was
        ``agent:{name}`` and the key is caller-supplied, so two different
        verified users of the SAME shared agent collided on one (scope, key).
        The second caller was served the first caller's stored response snapshot
        and execution_id — reachable by accident as well as by malice, since MCP
        clients derive deterministic keys from call args, so two users asking
        the same agent the same question collide by design.

        The original idempotency test used one identity for both calls, which is
        exactly why this shipped: it proved replay worked, never that it was
        scoped.
        """
        from services.task_execution_service import TaskExecutionResult

        svc = AsyncMock()
        svc.execute_task = AsyncMock(side_effect=[
            TaskExecutionResult(execution_id="exec-alice", status="success",
                                response="ALICE PRIVATE ANSWER"),
            TaskExecutionResult(execution_id="exec-bob", status="success",
                                response="bob answer"),
        ])
        key = "collision-key"

        with patch("services.task_execution_service.get_task_execution_service",
                   return_value=svc):
            alice = client.post(_CHAT, headers=_HDR, json={
                "email": _SHARED, "agent": "agent-a",
                "message": "alice secret question", "idempotency_key": key})
            bob = client.post(_CHAT, headers=_HDR, json={
                "email": _OWNER, "agent": "agent-a",
                "message": "bob totally different", "idempotency_key": key})

        assert alice.status_code == 200 and bob.status_code == 200
        assert bob.headers.get("X-Idempotent-Replay") != "true", \
            "a different identity must not replay another user's snapshot"
        assert bob.json()["response"] != "ALICE PRIVATE ANSWER", \
            "cross-user response disclosure"
        assert bob.json()["execution_id"] != "exec-alice", \
            "cross-user execution_id disclosure"
        assert svc.execute_task.await_count == 2, \
            "the second identity's turn must actually dispatch"


# ---------------------------------------------------------------------------
# Default-OFF posture — the backend must not rely on the MCP server's gate
# ---------------------------------------------------------------------------

class TestInlineAuthFlagGate:
    """MCP_INLINE_AUTH_ENABLED must gate the BACKEND surface too.

    Regression for a review finding: the flag was implemented only in the
    mcp-server, so these endpoints answered on every install regardless — a
    surface that bypasses the email whitelist, creates accounts and dispatches
    agent chat. The backend's default-OFF posture must not depend on a different
    process behaving.
    """

    _CALLS = [
        ("/api/internal/mcp-auth/request", {"email": _SHARED}),
        ("/api/internal/mcp-auth/verify", {"email": _SHARED, "code": "123456"}),
        (_PLAYBOOKS, {"email": _SHARED, "agent": "agent-a"}),
        (_CHAT, {"email": _SHARED, "agent": "agent-a", "message": "hi"}),
        (_RECEIPT, {"email": _SHARED, "agent": "agent-a", "idempotency_key": "k"}),
    ]

    @pytest.mark.parametrize("path,body", _CALLS)
    def test_404_when_flag_off_even_with_a_valid_secret(
        self, client_flag_off, path, body
    ):
        r = client_flag_off.post(path, json=body, headers=_HDR)
        assert r.status_code == 404, (
            f"{path} answered {r.status_code} with the feature disabled"
        )

    def test_disabled_surface_creates_no_login_code(self, client_flag_off, sent_emails):
        client_flag_off.post("/api/internal/mcp-auth/request",
                             json={"email": _SHARED}, headers=_HDR)
        assert sent_emails == []


# ---------------------------------------------------------------------------
# C-003 — the internal-secret gate on all five endpoints
# ---------------------------------------------------------------------------

class TestInternalSecretGate:
    _CALLS = [
        ("/api/internal/mcp-auth/request", {"email": _SHARED}),
        ("/api/internal/mcp-auth/verify", {"email": _SHARED, "code": "123456"}),
        (_PLAYBOOKS, {"email": _SHARED, "agent": "agent-a"}),
        (_CHAT, {"email": _SHARED, "agent": "agent-a", "message": "hi"}),
        (_RECEIPT, {"email": _SHARED, "agent": "agent-a", "idempotency_key": "k"}),
    ]

    @pytest.mark.parametrize("path,body", _CALLS)
    def test_missing_secret_rejected(self, client, path, body, sent_emails):
        r = client.post(path, json=body)
        assert r.status_code in (401, 403)
        assert sent_emails == [], "a rejected call must not have any side effect"

    @pytest.mark.parametrize("path,body", _CALLS)
    def test_wrong_secret_rejected(self, client, path, body, sent_emails):
        r = client.post(path, json=body, headers={"X-Internal-Secret": "wrong"})
        assert r.status_code in (401, 403)
        assert sent_emails == []


# ---------------------------------------------------------------------------
# The coarse global ceiling on /request (the per-address cap sits behind the
# known-check, so it never bounds unknown-address lookups)
# ---------------------------------------------------------------------------

class TestGlobalRequestRateLimit:
    def test_over_limit_is_a_silent_skip_with_the_same_202(
        self, client, monkeypatch, sent_emails
    ):
        """Over-limit must not become its own oracle.

        A 429 here would tell a caller their earlier requests were "real", which
        is exactly the differential the constant response exists to deny.
        """
        import routers.mcp_auth as router_mod
        svc = router_mod.mcp_auth_service
        RateLimitResult = type(svc.rate_limiter.check("__probe2__", 10**6, 1))

        monkeypatch.setattr(
            svc.rate_limiter, "check",
            lambda *a, **k: RateLimitResult(
                allowed=False, remaining=0, retry_after=42, limit=60),
        )

        r = client.post("/api/internal/mcp-auth/request",
                        json={"email": _SHARED}, headers=_HDR)

        assert r.status_code == 202, "over-limit must not surface a distinct status"
        assert r.json() == {"status": "ok"}
        assert "Retry-After" not in r.headers, "a Retry-After header is a differential"
        assert sent_emails == [], "over-limit must not send"
        assert _code_rows() == [], "over-limit must not create a code row"

    def test_limit_is_checked_before_the_known_branch(self, client, monkeypatch):
        """The ceiling must bound UNKNOWN addresses too — that is its whole
        purpose, since the per-address cap is only reached after the
        known-check passes."""
        import routers.mcp_auth as router_mod
        svc = router_mod.mcp_auth_service

        seen = []
        real_check = svc.rate_limiter.check
        monkeypatch.setattr(
            svc.rate_limiter, "check",
            lambda key, *a, **k: (seen.append(key), real_check(key, 10**6, 1))[1],
        )

        client.post("/api/internal/mcp-auth/request",
                    json={"email": _UNKNOWN}, headers=_HDR)

        # ent#1253: the shared per-address budget is charged too, also before
        # the known-check.
        from services.channel_login_limit import _address_key
        assert seen == ["mcp_inline_auth:request", _address_key(_UNKNOWN)], \
            "the global limiter must run for an unknown address, not be skipped"


# ---------------------------------------------------------------------------
# trinity-enterprise#1412 — the chat is a full trigger boundary: its claim
# names the run while the run is in flight, and is never left pointing at a
# run that cannot answer.
# ---------------------------------------------------------------------------

def _execution(execution_id):
    from db.engine import get_engine
    from db.tables import schedule_executions
    from sqlalchemy import select
    with get_engine().connect() as conn:
        return conn.execute(
            select(schedule_executions).where(schedule_executions.c.id == execution_id)
        ).mappings().first()


def _claim(agent, email, key):
    """The live claim for (agent, email, key), read through the router's own
    idempotency service (module eviction: see ``audit_rows``)."""
    import routers.mcp_auth as router_mod
    idem = router_mod.idempotency_service
    return idem.peek(idem.make_inline_auth_scope(agent, email), key)


def _result(status="success", response="done", error=None, error_code=None):
    """An ``execute_task`` double that answers for the row it was handed."""
    from services.task_execution_service import TaskExecutionResult

    async def _run(**kwargs):
        return TaskExecutionResult(
            execution_id=kwargs["execution_id"], status=status, response=response,
            error=error, error_code=error_code,
        )
    return _run


def _service(execute):
    svc = AsyncMock()
    svc.execute_task = AsyncMock(side_effect=execute)
    return patch("services.task_execution_service.get_task_execution_service",
                 return_value=svc), svc


_BODY = {"email": _SHARED, "agent": "agent-a", "message": "long one",
         "idempotency_key": "k-1412"}


class TestChatRowIsCreatedBeforeDispatch:
    def test_the_row_exists_and_carries_its_attribution_when_dispatch_starts(self, client):
        seen = {}

        async def _run(**kwargs):
            seen["kwargs"] = kwargs
            seen["row"] = _execution(kwargs["execution_id"])
            seen["claim"] = _claim("agent-a", _SHARED, "k-1412")
            return await _result()(**kwargs)

        ctx, svc = _service(_run)
        with ctx:
            r = client.post(_CHAT, json=_BODY, headers=_HDR)

        assert r.status_code == 200
        row = seen["row"]
        assert row is not None, "dispatch started with no row to name"
        assert row["agent_name"] == "agent-a"
        assert row["triggered_by"] == "mcp"
        assert row["source_user_email"] == _SHARED
        assert row["source_mcp_key_id"] is None and row["source_agent_name"] is None
        assert row["model_used"], "a pre-created row is stamped here or never"
        assert seen["kwargs"]["model"] == row["model_used"]
        # The claim names the run WHILE it runs: that is what a receipt reads.
        assert seen["claim"].in_flight is True
        assert seen["claim"].execution_id == seen["kwargs"]["execution_id"]
        assert r.json()["execution_id"] == seen["kwargs"]["execution_id"]

    def test_every_attribution_keyword_reaches_the_row(self, client):
        """A door that creates its own row stamps whose turn it is itself:
        ``execute_task`` stamps nothing on a row it was handed. One keyword in,
        one column out — a new attribution column is one more keyword here."""
        import routers.mcp_auth as router_mod
        svc = router_mod.mcp_auth_service
        execution_id = svc.create_chat_execution(
            "agent-a", "hi", model="model-x", source_user_email=_SHARED,
        )
        row = _execution(execution_id)
        assert row["source_user_email"] == _SHARED
        assert row["model_used"] == "model-x"
        with pytest.raises(TypeError):
            svc.create_chat_execution("agent-a", "hi", model="m", not_a_column=1)

    def test_the_row_is_created_off_the_event_loop(self, client):
        """The model read, the insert and the claim update are synchronous
        database calls. On the loop they would hold every other request of the
        worker for as long as they take (#4674)."""
        import threading
        import routers.mcp_auth as router_mod
        svc_mod = router_mod.mcp_auth_service
        seen = {}
        real_create = svc_mod.create_chat_execution

        def _create(*args, **kwargs):
            seen["create"] = threading.get_ident()
            return real_create(*args, **kwargs)

        async def _run(**kwargs):
            seen["loop"] = threading.get_ident()
            return await _result()(**kwargs)

        ctx, _svc = _service(_run)
        with ctx, patch.object(svc_mod, "create_chat_execution", side_effect=_create):
            r = client.post(_CHAT, json=_BODY, headers=_HDR)
        assert r.status_code == 200
        assert seen["create"] != seen["loop"], "the row insert ran on the event loop"

    def test_the_new_row_is_offered_to_the_attribution_seam(self, client):
        """``execute_task`` offers only the rows it creates itself, so a door
        that creates its own must offer it, or this door's turns silently stop
        reaching an edition's attribution (they always did before this row
        was pre-created)."""
        import routers.mcp_auth as router_mod
        svc = router_mod.mcp_auth_service
        offered = []
        with patch.object(svc.execution_attribution, "record_row", side_effect=offered.append):
            execution_id = svc.create_chat_execution(
                "agent-a", "hi", model="model-x", source_user_email=_SHARED)
        assert [row.id for row in offered] == [execution_id]
        assert offered[0].source_user_email == _SHARED

    def test_a_model_that_cannot_be_resolved_refuses_the_turn_before_any_row(self, client):
        """Resolved strictly, before the row: a settings read that fails must
        not leave a row that nothing will ever close."""
        import routers.mcp_auth as router_mod
        svc_mod = router_mod.mcp_auth_service
        from db.engine import get_engine
        from db.tables import schedule_executions
        from sqlalchemy import func, select
        ctx, svc = _service(_result())
        with ctx, patch.object(svc_mod, "resolve_default_model",
                               side_effect=RuntimeError("settings unreadable")) as resolve:
            with pytest.raises(RuntimeError):
                client.post(_CHAT, json=_BODY, headers=_HDR)
        assert resolve.call_args.kwargs["strict"] is True
        with get_engine().connect() as conn:
            assert conn.execute(select(func.count()).select_from(schedule_executions)).scalar() == 0
        svc.execute_task.assert_not_awaited()
        assert _claim("agent-a", _SHARED, "k-1412") is None

    def test_a_row_that_cannot_be_created_releases_the_claim_and_dispatches_nothing(self, client):
        import routers.mcp_auth as router_mod
        ctx, svc = _service(_result())
        with ctx, patch.object(router_mod.mcp_auth_service.db, "create_task_execution",
                               return_value=None):
            with pytest.raises(RuntimeError):
                client.post(_CHAT, json=_BODY, headers=_HDR)
        svc.execute_task.assert_not_awaited()
        assert _claim("agent-a", _SHARED, "k-1412") is None, "an orphan claim blocks the retry"


class TestChatClaimWhileTheRunIsInFlight:
    def test_a_duplicate_answers_409_with_the_run_id_and_starts_nothing(self, client):
        """The first request is truly in flight (its dispatch is held) while the
        duplicate arrives. One dispatch, a 409 naming an existing row, then the
        stored answer."""
        import threading
        started, release = threading.Event(), threading.Event()
        first = {}

        async def _held(**kwargs):
            import asyncio
            first["execution_id"] = kwargs["execution_id"]
            started.set()
            while not release.is_set():
                await asyncio.sleep(0.01)
            return await _result(response="the answer")(**kwargs)

        ctx, svc = _service(_held)
        with ctx:
            t = threading.Thread(
                target=lambda: first.update(response=client.post(_CHAT, json=_BODY, headers=_HDR)))
            t.start()
            try:
                assert started.wait(10), "the first request never reached dispatch"
                dup = client.post(_CHAT, json=_BODY, headers=_HDR)
                read = client.post(_RECEIPT, json={
                    "email": _SHARED, "agent": "agent-a", "idempotency_key": "k-1412"}, headers=_HDR)
            finally:
                release.set()
                t.join(10)
            after = client.post(_CHAT, json=_BODY, headers=_HDR)

        assert dup.status_code == 409
        assert dup.json()["detail"]["execution_id"] == first["execution_id"]
        assert _execution(first["execution_id"]) is not None
        assert read.status_code == 200
        assert read.json() == {"state": "in_flight", "execution_id": first["execution_id"]}
        assert first["response"].status_code == 200
        assert after.headers.get("X-Idempotent-Replay") == "true"
        assert after.json()["response"] == "the answer"
        assert svc.execute_task.await_count == 1, "a duplicate must never dispatch"


class TestChatClaimWhenTheWaitEnds:
    _TIMED_OUT = dict(status="failed", response="",
                      error="Execution timed out after 1020s waiting for the queued execution")

    def test_a_wait_that_ends_on_a_live_run_keeps_the_claim_as_a_receipt(self, client):
        ctx, svc = _service(_result(**self._TIMED_OUT))   # the row stays RUNNING
        with ctx:
            first = client.post(_CHAT, json=_BODY, headers=_HDR)
            claim = _claim("agent-a", _SHARED, "k-1412")
            again = client.post(_CHAT, json=_BODY, headers=_HDR)

        assert first.status_code == 504
        assert claim is not None and claim.in_flight is False
        assert claim.snapshot["status"] == "queued_timeout"
        assert claim.snapshot["execution_id"] == claim.execution_id == first.json()["detail"]["execution_id"]
        assert again.status_code == 200 and again.json()["status"] == "queued_timeout"
        assert again.headers.get("X-Idempotent-Replay") == "true"
        assert svc.execute_task.await_count == 1, "a live run must not be started twice"

    def test_a_timeout_on_a_run_that_ended_releases_the_claim(self, client):
        import routers.mcp_auth as router_mod
        from models import TaskExecutionStatus

        async def _dead(**kwargs):
            router_mod.mcp_auth_service.db.update_execution_status(
                kwargs["execution_id"], TaskExecutionStatus.FAILED)
            return await _result(**self._TIMED_OUT)(**kwargs)

        ctx, svc = _service(_dead)
        with ctx:
            first = client.post(_CHAT, json=_BODY, headers=_HDR)
            assert _claim("agent-a", _SHARED, "k-1412") is None
            client.post(_CHAT, json=_BODY, headers=_HDR)
        assert first.status_code == 504
        assert svc.execute_task.await_count == 2, "a dead run's key must be free again"

    @pytest.mark.parametrize("verdict", ["maybe_alive", "indeterminate", "succeeded"])
    def test_only_a_run_known_to_be_over_frees_the_key(self, client, verdict):
        """"Timed out" says the WAIT ended. The key is freed only when the run
        is known to be over without an answer. A run that may still report
        back, one whose state could not be read, and one that succeeded in the
        meantime all keep the claim as a receipt: a retry reads that run."""
        import routers.mcp_auth as router_mod
        idem = router_mod.mcp_auth_service.idempotency_service
        ctx, svc = _service(_result(**self._TIMED_OUT))
        with ctx, patch.object(idem, "execution_liveness", return_value=idem.Liveness(verdict)):
            first = client.post(_CHAT, json=_BODY, headers=_HDR)
            again = client.post(_CHAT, json=_BODY, headers=_HDR)
        detail = first.json()["detail"]
        assert first.status_code == 504
        assert isinstance(detail, dict) and detail["error"] == "wait_ended", detail
        assert again.status_code == 200 and again.json()["status"] == "queued_timeout"
        assert svc.execute_task.await_count == 1, f"a {verdict} run was started twice"

    @pytest.mark.parametrize("verdict", ["ended", "gone"])
    def test_a_run_known_to_be_over_frees_the_key(self, client, verdict):
        import routers.mcp_auth as router_mod
        idem = router_mod.mcp_auth_service.idempotency_service
        ctx, svc = _service(_result(**self._TIMED_OUT))
        with ctx, patch.object(idem, "execution_liveness", return_value=idem.Liveness(verdict)):
            first = client.post(_CHAT, json=_BODY, headers=_HDR)
        assert first.status_code == 504 and first.json()["detail"] == "Request timed out. Please try again."
        assert _claim("agent-a", _SHARED, "k-1412") is None

    @pytest.mark.parametrize("status,error,code", [
        ("failed", "boom", 502), ("failed", "Agent at capacity", 429), ("cancelled", "", 502),
    ])
    def test_a_run_that_ended_without_an_answer_releases_the_claim(self, client, status, error, code):
        ctx, svc = _service(_result(status=status, response="", error=error))
        with ctx:
            r = client.post(_CHAT, json=_BODY, headers=_HDR)
        assert r.status_code == code
        assert _claim("agent-a", _SHARED, "k-1412") is None

    def test_a_gated_request_frees_the_key_so_a_repeat_is_a_new_request(self, client):
        """The skill gate stops this door's turn inside ``execute_task`` and
        raises its answer. Nothing ran, so the key is free again. On THIS door
        a repeat is therefore a new request to the gate (its occurrence is the
        row, and each call has its own row); only the connector key's ``/chat``
        passes the key to the gate as the occurrence."""
        from services.skill_gate_errors import SkillApprovalRequired

        async def _gated(**kwargs):
            raise SkillApprovalRequired(
                request_id="gate-1", agent_name="agent-a", skills=["report"],
                approver_role="primary", expires_at=None)

        ctx, svc = _service(_gated)
        with ctx:
            for _ in range(2):
                with pytest.raises(SkillApprovalRequired):
                    client.post(_CHAT, json=_BODY, headers=_HDR)
                assert _claim("agent-a", _SHARED, "k-1412") is None
        assert svc.execute_task.await_count == 2

    def test_an_interrupted_request_releases_the_claim(self, client):
        """A cancel is not an ``Exception``: a release written in ``except
        Exception`` leaves the key claimed for a day."""
        import asyncio
        import concurrent.futures

        async def _cancelled(**kwargs):
            raise asyncio.CancelledError()

        ctx, svc = _service(_cancelled)
        with ctx:
            # The test client hands the cancel back through a concurrent future.
            with pytest.raises((asyncio.CancelledError, concurrent.futures.CancelledError)):
                client.post(_CHAT, json=_BODY, headers=_HDR)
        assert _claim("agent-a", _SHARED, "k-1412") is None


class TestChatClaimIsTakenBackWhenItsRunIsDead:
    """This door takes a dead claim back by the rule ``/chat`` and ``/task``
    use (#3298 a claim left in flight by a dead process, #3245 a receipt whose
    run ended without an answer), through the admission module's public entry
    point. Without it such a key answers 409, or the dead run's receipt, for
    the whole life of the claim."""

    _TIMED_OUT = dict(status="failed", response="",
                      error="Execution timed out after 1020s waiting for the queued execution")

    def _much_later(self):
        """Past any claim lease, with the agent's timeout readable."""
        from contextlib import ExitStack
        from datetime import timedelta
        import routers.mcp_auth as router_mod
        from utils.helpers import utc_now
        admission = router_mod.dispatch_admission_service
        stack = ExitStack()
        stack.enter_context(patch.object(admission.db, "get_execution_timeout", return_value=900))
        stack.enter_context(patch.object(
            admission.idempotency_service, "_now",
            return_value=utc_now() + timedelta(days=20)))
        return stack

    def _orphan(self, execution_id=None):
        """A claim a request took and never settled (its process died)."""
        import routers.mcp_auth as router_mod
        idem = router_mod.idempotency_service
        decision = idem.begin(idem.make_inline_auth_scope("agent-a", _SHARED), "k-1412")
        assert decision.replay is False
        if execution_id:
            idem.attach_execution(decision, execution_id)

    def _row(self, status):
        import routers.mcp_auth as router_mod
        from models import TaskExecutionStatus
        svc_mod = router_mod.mcp_auth_service
        execution_id = svc_mod.create_chat_execution(
            "agent-a", "long one", model="model-x", source_user_email=_SHARED)
        if status is not None:
            svc_mod.db.update_execution_status(execution_id, TaskExecutionStatus(status))
        return execution_id

    def test_a_claim_that_named_no_run_is_taken_back_after_its_lease(self, client):
        self._orphan()
        ctx, svc = _service(_result())
        with ctx:
            young = client.post(_CHAT, json=_BODY, headers=_HDR)
            with self._much_later():
                retried = client.post(_CHAT, json=_BODY, headers=_HDR)
        assert young.status_code == 409, "a young claim is somebody's request in flight"
        assert retried.status_code == 200
        assert svc.execute_task.await_count == 1

    def test_a_claim_whose_run_ended_is_taken_back_after_its_lease(self, client):
        self._orphan(self._row("failed"))
        ctx, svc = _service(_result())
        with ctx, self._much_later():
            retried = client.post(_CHAT, json=_BODY, headers=_HDR)
        assert retried.status_code == 200
        assert svc.execute_task.await_count == 1

    @pytest.mark.parametrize("status", [None, "success"])
    def test_a_claim_whose_run_is_alive_or_succeeded_is_held(self, client, status):
        """Running, or already did the work: starting it again is the duplicate
        the key exists to prevent, however old the claim is."""
        run_id = self._row(status)
        self._orphan(run_id)
        ctx, svc = _service(_result())
        with ctx, self._much_later():
            retried = client.post(_CHAT, json=_BODY, headers=_HDR)
        assert retried.status_code == 409
        assert retried.json()["detail"]["execution_id"] == run_id
        svc.execute_task.assert_not_awaited()

    def test_a_receipt_is_taken_back_once_its_run_ended_without_an_answer(self, client):
        import routers.mcp_auth as router_mod
        from models import TaskExecutionStatus
        ctx, svc = _service(_result(**self._TIMED_OUT))     # the row stays live: a receipt is stored
        with ctx:
            first = client.post(_CHAT, json=_BODY, headers=_HDR)
            run_id = first.json()["detail"]["execution_id"]
            replayed = client.post(_CHAT, json=_BODY, headers=_HDR)
            router_mod.mcp_auth_service.db.update_execution_status(run_id, TaskExecutionStatus.FAILED)
            again = client.post(_CHAT, json=_BODY, headers=_HDR)
        assert replayed.json()["execution_id"] == run_id and svc.execute_task.await_count == 2
        assert again.status_code == 504
        assert again.json()["detail"]["execution_id"] != run_id, "the dead run's receipt came back"

    def test_a_receipt_whose_run_succeeded_is_never_started_again(self, client):
        import routers.mcp_auth as router_mod
        from models import TaskExecutionStatus
        ctx, svc = _service(_result(**self._TIMED_OUT))
        with ctx:
            first = client.post(_CHAT, json=_BODY, headers=_HDR)
            run_id = first.json()["detail"]["execution_id"]
            router_mod.mcp_auth_service.db.update_execution_status(run_id, TaskExecutionStatus.SUCCESS)
            again = client.post(_CHAT, json=_BODY, headers=_HDR)
        assert again.status_code == 200 and again.json()["execution_id"] == run_id
        assert svc.execute_task.await_count == 1, "a run that did the work was started again"


class TestAReceiptWhoseRunFinishedAnswersItsReply:
    """The wait of this door ends long before a long run does, and the run
    never writes to the claim. So a repeat of the call reads the run the
    receipt names: once it finished with success the repeat is answered with
    that run's reply, as a call that waited to the end would have been. Without
    this the receipt came back for the whole life of the claim, and where no
    result read is served the reply could not be read at all."""

    _TIMED_OUT = dict(status="failed", response="",
                      error="Execution timed out after 1020s waiting for the queued execution")

    def _outlasted(self, client):
        """One call whose wait ended on a live run. Returns that run's id."""
        first = client.post(_CHAT, json=_BODY, headers=_HDR)
        assert first.status_code == 504 and first.json()["detail"]["error"] == "wait_ended"
        return first.json()["detail"]["execution_id"]

    def _finish(self, run_id, response="the long answer", status="success"):
        import routers.mcp_auth as router_mod
        from db.write_params import ExecutionResult
        from models import TaskExecutionStatus
        assert router_mod.mcp_auth_service.db.update_execution_status(
            run_id, TaskExecutionStatus(status), ExecutionResult(response=response)) is True

    def test_a_repeat_after_the_run_finished_answers_that_runs_reply(self, client):
        ctx, svc = _service(_result(**self._TIMED_OUT))
        with ctx:
            run_id = self._outlasted(client)
            while_running = client.post(_CHAT, json=_BODY, headers=_HDR)
            self._finish(run_id)
            again = client.post(_CHAT, json=_BODY, headers=_HDR)

        assert while_running.json()["status"] == "queued_timeout", "a live run is still a receipt"
        assert again.status_code == 200
        assert again.json() == {
            "agent": "agent-a", "response": "the long answer", "execution_id": run_id}
        assert again.headers.get("X-Idempotent-Replay") == "true", \
            "the reply of an earlier run must say it is one"
        assert svc.execute_task.await_count == 1, "the finished run was started again"

    def test_the_gate_still_runs_before_the_reply_is_read(self, client):
        """Access taken away after the run started: no reply, the usual 403."""
        import routers.mcp_auth as router_mod
        ctx, _svc = _service(_result(**self._TIMED_OUT))
        with ctx:
            run_id = self._outlasted(client)
            self._finish(run_id)
            router_mod.mcp_auth_service.db.upsert_connector_config("agent-a", enabled=False)
            again = client.post(_CHAT, json=_BODY, headers=_HDR)
        assert again.status_code == 403
        assert again.json()["detail"] == "This address cannot access that agent."

    def test_another_address_with_the_same_key_never_reads_it(self, client):
        """The claim is scoped to (agent, verified email): the owner's call
        with the same key is its own request and starts its own run."""
        ctx, svc = _service(_result(**self._TIMED_OUT))
        with ctx:
            run_id = self._outlasted(client)
            self._finish(run_id)
            other = client.post(_CHAT, json={**_BODY, "email": _OWNER}, headers=_HDR)
        assert other.status_code == 504
        assert other.json()["detail"]["execution_id"] != run_id
        assert svc.execute_task.await_count == 2

    @pytest.mark.parametrize("status", ["cancelled"])
    def test_a_run_that_ended_without_success_is_never_answered_as_a_reply(self, client, status):
        """A cancelled run keeps its partial text on the row (#679). That is
        not this call's answer: the receipt is taken back and the repeat runs."""
        ctx, svc = _service(_result(**self._TIMED_OUT))
        with ctx:
            run_id = self._outlasted(client)
            self._finish(run_id, response="half an answer", status=status)
            again = client.post(_CHAT, json=_BODY, headers=_HDR)
        assert again.status_code == 504 and again.json()["detail"]["execution_id"] != run_id
        assert svc.execute_task.await_count == 2

    def test_a_stored_reply_is_replayed_as_it_was_stored(self, client):
        """Only a RECEIPT is read again. A call that was answered replays the
        answer it was given, whatever the row holds now."""
        ctx, svc = _service(_result(response="what the caller was told"))
        with ctx:
            first = client.post(_CHAT, json=_BODY, headers=_HDR)
            self._finish(first.json()["execution_id"], response="what the row says now")
            again = client.post(_CHAT, json=_BODY, headers=_HDR)
        assert again.json()["response"] == "what the caller was told"
        assert svc.execute_task.await_count == 1

    def test_a_row_that_cannot_be_read_answers_the_receipt(self, client):
        """A read error must not turn a replay into a 500: the receipt is
        still true of what this door knows."""
        import services.task_execution_service as tes
        ctx, svc = _service(_result(**self._TIMED_OUT))
        with ctx:
            run_id = self._outlasted(client)
            self._finish(run_id)
            with patch.object(tes, "result_from_execution_row", side_effect=RuntimeError("db down")):
                again = client.post(_CHAT, json=_BODY, headers=_HDR)
        assert again.status_code == 200
        assert again.json()["status"] == "queued_timeout" and again.json()["execution_id"] == run_id
        assert svc.execute_task.await_count == 1

    def test_a_claim_that_names_another_agents_run_never_answers_its_text(self, client):
        """The door records the id itself, so this state is not reachable
        through it. If a claim ever named a run of another agent, the repeat
        must still answer the receipt and never that run's text."""
        import routers.mcp_auth as router_mod
        idem = router_mod.idempotency_service
        svc_mod = router_mod.mcp_auth_service
        foreign = svc_mod.create_chat_execution(
            "agent-b", "theirs", model="model-x", source_user_email=_OWNER)
        self._finish(foreign, response="another agent's answer")
        decision = idem.begin(idem.make_inline_auth_scope("agent-a", _SHARED), "k-1412")
        idem.complete(decision, foreign, svc_mod.chat_receipt("agent-a", foreign))

        ctx, svc = _service(_result())
        with ctx:
            again = client.post(_CHAT, json=_BODY, headers=_HDR)
        assert again.status_code == 200 and again.json()["status"] == "queued_timeout"
        assert "response" not in again.json()
        svc.execute_task.assert_not_awaited()

    def test_the_receipt_read_still_names_the_run(self, client):
        """`/receipt` is a read of the claim and is not changed by this."""
        ctx, _svc = _service(_result(**self._TIMED_OUT))
        with ctx:
            run_id = self._outlasted(client)
            self._finish(run_id)
            client.post(_CHAT, json=_BODY, headers=_HDR)
            r = client.post(_RECEIPT, json={"email": _SHARED, "agent": "agent-a",
                                            "idempotency_key": "k-1412"}, headers=_HDR)
        assert r.json() == {"state": "completed", "execution_id": run_id}


class TestReceiptRead:
    _READ = {"email": _SHARED, "agent": "agent-a", "idempotency_key": "k-1412"}

    def test_no_claim_reads_none(self, client):
        r = client.post(_RECEIPT, json=self._READ, headers=_HDR)
        assert r.status_code == 200
        assert r.json() == {"state": "none", "execution_id": None}

    def test_a_finished_call_reads_completed_with_its_run(self, client):
        ctx, svc = _service(_result())
        with ctx:
            sent = client.post(_CHAT, json=_BODY, headers=_HDR)
            r = client.post(_RECEIPT, json=self._READ, headers=_HDR)
        assert r.json() == {"state": "completed", "execution_id": sent.json()["execution_id"]}
        assert svc.execute_task.await_count == 1, "a read never dispatches"

    def test_the_read_is_scoped_to_the_verified_email(self, client):
        """Another verified address with access to the same agent, holding the
        same key, learns nothing about this one's run."""
        ctx, _svc = _service(_result())
        with ctx:
            client.post(_CHAT, json=_BODY, headers=_HDR)
            other = client.post(_RECEIPT, json={**self._READ, "email": _OWNER}, headers=_HDR)
        assert other.json() == {"state": "none", "execution_id": None}

    def test_the_gate_runs_first(self, client):
        for body in ({**self._READ, "email": _UNKNOWN}, {**self._READ, "agent": "agent-b"}):
            r = client.post(_RECEIPT, json=body, headers=_HDR)
            assert r.status_code == 403
            assert r.json()["detail"] == "This address cannot access that agent."


# ---------------------------------------------------------------------------
# The administrator's email-login switch
# ---------------------------------------------------------------------------

def _switch_unreadable(monkeypatch):
    """Make the `email_auth_enabled` setting raise when read; every other
    setting reads as before. Patched through the router's live module, like
    the fixtures above. Returns a function that makes it readable again."""
    import routers.mcp_auth as router_mod
    db = router_mod.mcp_auth_service.db
    real = db.get_setting_value
    broken = [True]

    def _read(key, default=None):
        if broken[0] and key == "email_auth_enabled":
            raise RuntimeError("settings table unreadable")
        return real(key, default)

    monkeypatch.setattr(db, "get_setting_value", _read)
    return lambda: broken.__setitem__(0, False)


class TestEmailLoginSwitchedOff:
    """The administrator's email-login switch closes this door too, as it
    closes the web login: no code is sent and none is accepted."""

    def test_no_code_is_sent(self, client, sent_emails):
        from database import db
        db.set_setting("email_auth_enabled", "false")
        r = client.post("/api/internal/mcp-auth/request", json={"email": _SHARED}, headers=_HDR)
        assert (r.status_code, r.json()) == (202, {"status": "ok"}), "the answer says nothing"
        assert sent_emails == [] and _code_rows() == []

    def test_a_code_from_before_is_refused_and_not_spent(self, client):
        from database import db
        code = _issue_code(_SHARED)
        db.set_setting("email_auth_enabled", "false")
        body = {"email": _SHARED, "code": code}
        assert client.post("/api/internal/mcp-auth/verify", json=body, headers=_HDR).status_code == 401
        assert db.get_user_by_email(_SHARED) is None, "no account was made"
        db.set_setting("email_auth_enabled", "true")
        assert client.post("/api/internal/mcp-auth/verify", json=body, headers=_HDR).status_code == 200

    def test_unreadable_setting_sends_nothing(self, client, sent_emails, monkeypatch):
        _switch_unreadable(monkeypatch)
        r = client.post("/api/internal/mcp-auth/request", json={"email": _SHARED}, headers=_HDR)
        assert (r.status_code, r.json()) == (202, {"status": "ok"})
        assert sent_emails == [] and _code_rows() == []

    def test_unreadable_setting_accepts_nothing(self, client, monkeypatch):
        from database import db
        code = _issue_code(_SHARED)
        readable_again = _switch_unreadable(monkeypatch)
        body = {"email": _SHARED, "code": code}
        assert client.post("/api/internal/mcp-auth/verify", json=body, headers=_HDR).status_code == 401
        assert db.get_user_by_email(_SHARED) is None, "no account was made"
        readable_again()
        assert client.post("/api/internal/mcp-auth/verify", json=body, headers=_HDR).status_code == 200, \
            "the refused code was not spent"

    def test_switched_on_changes_nothing(self, client, sent_emails):
        from database import db
        db.set_setting("email_auth_enabled", "true")
        r = client.post("/api/internal/mcp-auth/request", json={"email": _SHARED}, headers=_HDR)
        assert (r.status_code, r.json()) == (202, {"status": "ok"})
        assert [e for e, _c in sent_emails] == [_SHARED]
        body = {"email": _SHARED, "code": sent_emails[0][1]}
        assert client.post("/api/internal/mcp-auth/verify", json=body, headers=_HDR).status_code == 200
        assert db.get_user_by_email(_SHARED) is not None, "first sign-in makes the account"

    def test_env_default_off_with_no_row(self, client, sent_emails, monkeypatch):
        """No setting row: the env default decides, as on the web login."""
        import routers.mcp_auth as router_mod
        monkeypatch.setattr(router_mod.config, "EMAIL_AUTH_ENABLED", False)
        r = client.post("/api/internal/mcp-auth/request", json={"email": _SHARED}, headers=_HDR)
        assert (r.status_code, r.json()) == (202, {"status": "ok"})
        assert sent_emails == [] and _code_rows() == []

    def test_env_default_off_with_no_row_accepts_nothing(self, client, monkeypatch):
        """No setting row: the env default closes the verify step too."""
        from database import db
        import routers.mcp_auth as router_mod
        code = _issue_code(_SHARED)
        body = {"email": _SHARED, "code": code}
        monkeypatch.setattr(router_mod.config, "EMAIL_AUTH_ENABLED", False)
        assert client.post("/api/internal/mcp-auth/verify", json=body, headers=_HDR).status_code == 401
        assert db.get_user_by_email(_SHARED) is None, "no account was made"
        monkeypatch.setattr(router_mod.config, "EMAIL_AUTH_ENABLED", True)
        assert client.post("/api/internal/mcp-auth/verify", json=body, headers=_HDR).status_code == 200, \
            "the refused code was not spent"
