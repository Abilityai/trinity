"""MON-002 — the maintenance-window routes.

  PUT    /api/monitoring/agents/{agent_name}/maintenance  {"minutes": 1..240, "reason": 1..200}
  DELETE /api/monitoring/agents/{agent_name}/maintenance
  GET    /api/monitoring/maintenance

Three parts:
  A. the auth tier: PUT and DELETE take the owner-tier dependency
     (OwnedAgentByName), whose behaviour for an agent key is proven here against
     a real (temp) schema: itself and an agent it spawned pass, an edge target
     and a sibling get the uniform 404 (the ent#629 manage reach). GET takes
     get_current_user and filters to the caller's accessible agents.
  B. validation (the request model, and a 422 through FastAPI).
  C. the handlers: replace, idempotent delete, list filtering, set_by, 503 when
     the store is down.

The router is loaded via importlib with stub dependencies, as in
test_monitoring_router_signatures.py, and the window store runs on fakeredis.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import fakeredis
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

pytestmark = pytest.mark.unit

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
while str(_BACKEND) in sys.path:
    sys.path.remove(str(_BACKEND))
sys.path.insert(0, str(_BACKEND))
_TESTS = str(Path(__file__).resolve().parents[1])
if _TESTS not in sys.path:
    sys.path.insert(0, _TESTS)

from db_harness import db_backend, seed_agent, seed_user  # noqa: E402,F401

_ROUTER = _BACKEND / "routers" / "monitoring.py"


# ===========================================================================
# A. Auth tier
# ===========================================================================


def _handler(name):
    tree = ast.parse(_ROUTER.read_text())
    return next(n for n in ast.walk(tree)
                if isinstance(n, ast.AsyncFunctionDef) and n.name == name)


def _route_of(fn):
    for dec in fn.decorator_list:
        if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute):
            return dec.func.attr.upper(), dec.args[0].value
    return None


class TestDeclaredTier:
    @pytest.mark.parametrize("name,route", [
        ("set_maintenance_window", ("PUT", "/agents/{agent_name}/maintenance")),
        ("end_maintenance_window", ("DELETE", "/agents/{agent_name}/maintenance")),
    ])
    def test_writes_are_owner_tier(self, name, route):
        fn = _handler(name)
        assert _route_of(fn) == route
        agent_arg = next(a for a in fn.args.args if a.arg == "agent_name")
        assert getattr(agent_arg.annotation, "id", None) == "OwnedAgentByName"

    def test_the_list_is_get_current_user_and_filtered(self):
        fn = _handler("list_maintenance_windows")
        assert _route_of(fn) == ("GET", "/maintenance")
        src = ast.unparse(fn)
        assert "Depends(get_current_user)" in src
        assert "get_accessible_agents" in src

    def test_the_static_route_precedes_the_agent_routes(self):
        """Invariant #4: /maintenance is registered before /agents/{agent_name}."""
        tree = ast.parse(_ROUTER.read_text())
        order = [_route_of(n) for n in tree.body
                 if isinstance(n, ast.AsyncFunctionDef) and _route_of(n)]
        paths = [p for _, p in order]
        assert paths.index("/maintenance") < paths.index("/agents/{agent_name}")


OWNER, OTHER = "owner", "other"
A, B, C, SPAWN, FOREIGN = "a-alpha", "a-beta", "a-gamma", "a-child", "o-delta"


@pytest.fixture
def fleet(db_backend, monkeypatch):
    """Owner (admin: the worst case) with A, B, C, SPAWN; A has an edge to B and
    spawned SPAWN. OTHER (role user) owns FOREIGN."""
    import dependencies
    from database import db

    seed_user(1, OWNER, role="admin")
    for name in (A, B, C, SPAWN):
        seed_agent(name, owner_id=1)
    seed_user(2, OTHER, role="user")
    seed_agent(FOREIGN, owner_id=2)
    db.add_agent_permission(A, B, created_by=OWNER)

    class _Key:
        id = "key-a"

    monkeypatch.setattr(dependencies.db, "get_agent_ephemeral_info",
                        lambda t: {"spawned_by_agent": A, "spawned_by_key_id": "key-a"} if t == SPAWN else None)
    monkeypatch.setattr(dependencies.db, "get_agent_mcp_api_key",
                        lambda agent: _Key() if agent == A else None)
    return dependencies


def _owned(dependencies, user, agent):
    try:
        dependencies.get_owned_agent_by_name(agent_name=agent, current_user=user)
        return 200
    except HTTPException as e:
        return e.status_code


class TestOwnerTierBehaviour:
    @pytest.mark.parametrize("target,expected", [
        (A, 200),        # itself
        (SPAWN, 200),    # an agent it spawned
        (B, 404),        # an edge is "may call", never "may manage"
        (C, 404),        # a sibling
    ])
    def test_an_agent_key(self, fleet, target, expected):
        from models import User
        key = User(id=1, username=OWNER, role="admin", mcp_scope="agent", agent_name=A)
        assert _owned(fleet, key, target) == expected

    def test_a_person(self, fleet):
        from models import User
        assert _owned(fleet, User(id=1, username=OWNER, role="admin"), C) == 200
        other = User(id=2, username=OTHER, role="user")
        assert _owned(fleet, other, FOREIGN) == 200
        assert _owned(fleet, other, A) == 404  # not theirs: the uniform 404


# ===========================================================================
# B. Validation
# ===========================================================================


class TestRequestModel:
    @pytest.mark.parametrize("body", [
        {"minutes": 0, "reason": "x"},
        {"minutes": 241, "reason": "x"},
        {"minutes": "5", "reason": "x"},
        {"minutes": 1.5, "reason": "x"},
        {"minutes": True, "reason": "x"},
        {"minutes": 5, "reason": ""},
        {"minutes": 5, "reason": "   "},
        {"minutes": 5, "reason": "x" * 201},
        {"minutes": 5},
        {"reason": "x"},
        {"minutes": 5, "reason": "x", "extra": 1},
    ])
    def test_rejected(self, body):
        from models import MaintenanceWindowRequest
        with pytest.raises(ValidationError):
            MaintenanceWindowRequest(**body)

    @pytest.mark.parametrize("minutes", [1, 240])
    def test_bounds_accepted(self, minutes):
        from models import MaintenanceWindowRequest
        req = MaintenanceWindowRequest(minutes=minutes, reason="  deploy  ")
        assert req.minutes == minutes and req.reason == "deploy"
        assert MaintenanceWindowRequest(minutes=5, reason="x" * 200).reason == "x" * 200


# ===========================================================================
# C. Handlers
# ===========================================================================


def _load_router(current_user_holder, monkeypatch):
    from models import User  # noqa: F401  (real models, loaded before stubbing)

    deps = types.ModuleType("dependencies")
    deps.get_current_user = lambda: current_user_holder["user"]
    deps.require_admin = lambda: None
    deps.AuthorizedAgentByName = str
    deps.OwnedAgentByName = str
    deps.get_authorized_agent = lambda: None
    deps.agent_principal_name = (
        lambda u: u.agent_name if getattr(u, "mcp_scope", None) == "agent" else None)

    agent_svc = types.ModuleType("services.agent_service")
    agent_svc.get_accessible_agents = MagicMock(return_value=[])

    mon_svc = types.ModuleType("services.monitoring_service")
    for attr in ("perform_health_check", "perform_fleet_health_check", "get_monitoring_service",
                 "start_monitoring_service", "stop_monitoring_service"):
        setattr(mon_svc, attr, MagicMock())
    mon_svc.DEFAULT_CONFIG = {}

    # Another file may leave a Mock under sys.modules["fastapi"] (see
    # test_monitoring_router_signatures.py); load the real one for this test
    # and let monkeypatch put back whatever was there.
    monkeypatch.delitem(sys.modules, "fastapi", raising=False)
    import fastapi as real_fastapi  # noqa: PLC0415

    spec = importlib.util.spec_from_file_location("routers.monitoring", str(_ROUTER))
    mod = importlib.util.module_from_spec(spec)
    # Undone per key at teardown; the stubs are only needed while the module
    # executes, but nothing else in this test imports these names.
    for name, stub in (("routers.monitoring", mod), ("dependencies", deps),
                       ("services.agent_service", agent_svc),
                       ("services.monitoring_service", mon_svc)):
        monkeypatch.setitem(sys.modules, name, stub)
    spec.loader.exec_module(mod)
    return mod, agent_svc.get_accessible_agents, real_fastapi


@pytest.fixture
def api(monkeypatch):
    from models import User
    holder = {"user": User(id=1, username="alice", role="user")}
    mod, accessible, real_fastapi = _load_router(holder, monkeypatch)

    spec = importlib.util.spec_from_file_location(
        "monitoring_maintenance_routes_under_test", str(_BACKEND / "services" / "monitoring_maintenance.py"))
    maint = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "monitoring_maintenance_routes_under_test", maint)
    spec.loader.exec_module(maint)
    client = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(maint, "get_breaker_redis", lambda: client)
    monkeypatch.setattr(mod, "monitoring_maintenance", maint)

    from fastapi.testclient import TestClient
    app = real_fastapi.FastAPI()
    app.include_router(mod.router)
    return types.SimpleNamespace(client=TestClient(app), holder=holder, maint=maint,
                                 accessible=accessible, redis=client)


URL = "/api/monitoring/agents/{}/maintenance"


class TestHandlers:
    def test_put_opens_a_window(self, api):
        r = api.client.put(URL.format("agent-a"), json={"minutes": 10, "reason": "deploy"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == {"agent_name", "until", "reason", "set_by"}
        assert body["agent_name"] == "agent-a" and body["reason"] == "deploy"
        assert body["set_by"] == "alice" and body["until"].endswith("Z")
        assert 590 <= api.redis.ttl(api.maint.KEY_PREFIX + "agent-a") <= 600

    @pytest.mark.parametrize("body", [
        {"minutes": 0, "reason": "x"}, {"minutes": 241, "reason": "x"},
        {"minutes": 5, "reason": ""}, {"minutes": 5, "reason": "x" * 201}, {},
    ])
    def test_put_validates(self, api, body):
        assert api.client.put(URL.format("agent-a"), json=body).status_code == 422
        assert api.maint.get_window("agent-a") is None

    def test_put_again_replaces(self, api):
        first = api.client.put(URL.format("agent-a"), json={"minutes": 120, "reason": "long"}).json()
        second = api.client.put(URL.format("agent-a"), json={"minutes": 5, "reason": "short"}).json()
        assert second["until"] < first["until"]
        assert api.maint.get_window("agent-a")["reason"] == "short"
        assert api.redis.ttl(api.maint.KEY_PREFIX + "agent-a") <= 300

    def test_an_agent_key_is_named_in_set_by(self, api):
        from models import User
        api.holder["user"] = User(id=1, username="alice", role="admin", mcp_scope="agent", agent_name="agent-a")
        body = api.client.put(URL.format("agent-a"), json={"minutes": 5, "reason": "self"}).json()
        assert body["set_by"] == "agent:agent-a"

    def test_delete_is_idempotent(self, api):
        api.client.put(URL.format("agent-a"), json={"minutes": 5, "reason": "x"})
        first = api.client.delete(URL.format("agent-a"))
        assert first.status_code == 200 and first.json() == {"agent_name": "agent-a", "ended": True}
        second = api.client.delete(URL.format("agent-a"))
        assert second.status_code == 200 and second.json() == {"agent_name": "agent-a", "ended": False}

    def test_list_filters_to_accessible_agents(self, api):
        for name in ("agent-a", "agent-b", "agent-c"):
            api.maint.set_window(name, 600, "deploy", "alice")
        api.accessible.return_value = [{"name": "agent-a"}, {"name": "agent-c"}, {"name": "agent-z"}]
        r = api.client.get("/api/monitoring/maintenance")
        assert r.status_code == 200
        windows = r.json()["windows"]
        assert [w["agent_name"] for w in windows] == ["agent-a", "agent-c"]
        assert set(windows[0]) == {"agent_name", "until", "reason", "set_by"}
        api.accessible.assert_called_once_with(api.holder["user"])

    def test_list_empty(self, api):
        assert api.client.get("/api/monitoring/maintenance").json() == {"windows": []}

    @pytest.mark.parametrize("method,url,kw", [
        ("put", URL.format("agent-a"), {"json": {"minutes": 5, "reason": "x"}}),
        ("delete", URL.format("agent-a"), {}),
        ("get", "/api/monitoring/maintenance", {}),
    ])
    def test_store_down_is_503(self, api, monkeypatch, method, url, kw):
        monkeypatch.setattr(api.maint, "get_breaker_redis", lambda: None)
        assert getattr(api.client, method)(url, **kw).status_code == 503
