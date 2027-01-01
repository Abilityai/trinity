"""The connector key's read of its own claim (trinity-enterprise#1412).

A connector run can outlast the MCP server's wait. The MCP server then reads
which run its idempotency key started, through
``GET /api/agents/{agent}/connector/receipt?key=``, and answers a receipt. This
file pins that route, driven through the real router:

  * it answers from the claim ``/chat`` makes, in the CALLER's scope — another
    key holding the same idempotency key reads nothing;
  * it is a read: it takes no claim, so asking never makes a key look claimed;
  * a disabled connector is refused;
  * the route's path is one of the exact pairs the connector fence admits, and
    no neighbour of it is.

Related flow: docs/memory/feature-flows/mcp-connector.md
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_BACKEND_STR = str(Path(__file__).resolve().parent.parent.parent / "src" / "backend")
while _BACKEND_STR in sys.path:
    sys.path.remove(_BACKEND_STR)
sys.path.insert(0, _BACKEND_STR)

pytestmark = pytest.mark.unit

AGENT = "agent-1"
RUN = "0f8fad5b-d9cb-469f-a165-70867728950e"
KEY = "mcp:conn:6d0a3b52"


def _connector_key(key_id="key-1", agent=AGENT):
    from models import User
    return User(id=1, username="owner", role="creator", connector_agent=agent,
                mcp_scope="connector", mcp_key_id=key_id)


@pytest.fixture()
def receipt_db(tmp_path, monkeypatch):
    db_file = tmp_path / "trinity-1412.db"
    monkeypatch.setenv("TRINITY_DB_PATH", str(db_file))
    import db.connection as conn_mod
    monkeypatch.setattr(conn_mod, "DB_PATH", str(db_file))

    from db.engine import get_engine
    from db.tables import metadata, enterprise_connectors, idempotency_keys
    metadata.create_all(get_engine(), tables=[enterprise_connectors, idempotency_keys])
    from sqlalchemy import insert
    with get_engine().begin() as conn:
        conn.execute(insert(enterprise_connectors).values(
            agent_name=AGENT, enabled=1, created_at="2026-01-01T00:00:00Z",
            updated_at="2026-01-01T00:00:00Z"))
    yield


@pytest.fixture()
def api(receipt_db):
    """The real connector router, with authentication answered by the test:
    who is calling is the variable, everything after it is production code."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import connector

    app = FastAPI()
    app.include_router(connector.router)
    caller = {"user": _connector_key()}
    # Overridden through the router's OWN references: the unit conftest evicts
    # backend modules between tests, so a fresh `import dependencies` can be a
    # different module object than the one this router bound.
    app.dependency_overrides[connector.get_current_user] = lambda: caller["user"]
    app.dependency_overrides[
        connector.AuthorizedAgentByName.__metadata__[0].dependency] = lambda: AGENT
    client = TestClient(app)
    client.caller = caller
    client.connector = connector
    return client


def _read(api, key=KEY):
    return api.get(f"/api/agents/{AGENT}/connector/receipt", params={"key": key})


def _claim_as(api, user, key=KEY):
    """Claim ``key`` the way ``/chat`` admission does for this principal."""
    idem = api.connector.idempotency_service
    return idem, idem.begin(idem.make_caller_scope(AGENT, user), key)


class TestReceiptRead:
    def test_no_claim_reads_none(self, api):
        r = _read(api)
        assert r.status_code == 200
        assert r.json() == {"state": "none", "execution_id": None}

    def test_a_call_in_flight_names_its_run(self, api):
        idem, decision = _claim_as(api, api.caller["user"])
        idem.attach_execution(decision, RUN)
        assert _read(api).json() == {"state": "in_flight", "execution_id": RUN}

    def test_a_call_that_answered_reads_completed(self, api):
        idem, decision = _claim_as(api, api.caller["user"])
        idem.complete(decision, RUN, {"response": "done"})
        body = _read(api).json()
        assert body == {"state": "completed", "execution_id": RUN}, "a result must never ride on the receipt"

    def test_another_key_holding_the_same_idempotency_key_reads_nothing(self, api):
        idem, decision = _claim_as(api, _connector_key("key-1"))
        idem.attach_execution(decision, RUN)
        api.caller["user"] = _connector_key("key-2")
        assert _read(api).json() == {"state": "none", "execution_id": None}

    def test_the_read_takes_no_claim(self, api):
        _read(api)
        _read(api)
        assert _read(api).json()["state"] == "none", "asking must never make the key look claimed"
        idem, decision = _claim_as(api, api.caller["user"])
        assert decision.replay is False, "a read left a claim behind: the chat would answer 409"

    def test_a_disabled_connector_is_refused(self, api):
        api.connector.db.upsert_connector_config(AGENT, enabled=False)
        assert _read(api).status_code == 403

    def test_the_key_is_required_and_bounded(self, api):
        assert api.get(f"/api/agents/{AGENT}/connector/receipt").status_code == 422
        assert _read(api, key="k" * 256).status_code == 422


class TestConnectorFenceAdmitsExactlyTheRead:
    """The fence in ``get_current_user`` and the route must name the same path."""

    @pytest.fixture
    def deps(self, monkeypatch):
        import dependencies as deps
        monkeypatch.setattr(deps.db, "validate_mcp_api_key", lambda *_a, **_k: {
            "scope": "connector", "agent_name": AGENT,
            "user_id": "owner", "user_email": "owner@example.com",
        })
        monkeypatch.setattr(deps.db, "get_user_by_email", lambda *_a, **_k: {
            "id": 1, "username": "owner", "email": "owner@example.com", "role": "creator",
        })
        return deps

    def _auth(self, deps, method, path):
        request = SimpleNamespace(method=method, scope={"path": path})
        return asyncio.run(deps.get_current_user(request, token="trinity_mcp_fake"))

    def test_the_route_own_path_passes_the_fence(self, deps):
        from routers import connector
        path = connector.router.url_path_for("get_connector_receipt", agent_name=AGENT)
        assert self._auth(deps, "GET", path).connector_agent == AGENT

    def test_the_result_read_path_passes_the_fence(self, deps):
        user = self._auth(deps, "GET", f"/api/agents/{AGENT}/connector/result")
        assert user.connector_agent == AGENT

    @pytest.mark.parametrize("method,path", [
        ("GET", "/api/agents/agent-2/connector/receipt"),
        ("GET", "/api/agents/agent-2/connector/result"),
        ("POST", f"/api/agents/{AGENT}/connector/receipt"),
        ("DELETE", f"/api/agents/{AGENT}/connector/result"),
        ("GET", f"/api/agents/{AGENT}/connector/result/extra"),
        ("GET", f"/api/agents/{AGENT}/connector"),
        ("GET", f"/api/agents/{AGENT}/executions"),
        ("GET", f"/api/agents/{AGENT}/executions/{RUN}"),
    ])
    def test_nothing_beside_them_does(self, deps, method, path):
        from fastapi import HTTPException
        with pytest.raises(HTTPException) as exc:
            self._auth(deps, method, path)
        assert exc.value.status_code == 403
