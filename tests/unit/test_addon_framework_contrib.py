"""ADDON-002 phase 4 — contributions: reports, emergency stop, agent tools, agent panels.

Requirement: docs/memory/requirements/infrastructure.md §8.15 (8–10). Feature
flow: docs/memory/feature-flows/addon-framework.md §c, §f, §g, §h.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from unittest.mock import AsyncMock

import httpx
import pytest

pytestmark = pytest.mark.unit

TOKEN = "guard-secret-token"
KEY = hmac.new(TOKEN.encode(), b"trinity-addon-inbound-v1", hashlib.sha256).hexdigest()


def _v2(**over):
    m = {
        "manifest_version": 2,
        "id": "host-guard",
        "name": "Host Guard",
        "version": "0.3.0",
        "base_url": "http://guard-panel:8790",
        "token_file": "guard.token",
        "reports": {"publish": True},
        "platform": ["emergency_stop"],
        "agent_tools": [{
            "name": "run_query", "description": "Run an allow-listed query.", "path": "/tools/run-query",
            "input_schema": {"type": "object", "properties": {
                "action": {"type": "string", "maxLength": 64}, "limit": {"type": "integer", "minimum": 1, "maximum": 100}},
                "required": ["action"]},
        }],
        "agent_panels": [{"id": "posture", "title": "Posture", "path": "/agent-panels/posture"}],
    }
    m.update(over)
    return m


@pytest.fixture
def env(tmp_path, monkeypatch):
    from services import addon_registry_state as st, addon_service as svc
    d = tmp_path / "addons.d"
    d.mkdir()
    monkeypatch.setenv("TRINITY_ADDONS_DIR", str(d))
    (d / "guard.token").write_text(TOKEN)
    (d / "guard.json").write_text(json.dumps(_v2()))
    store = {"raw": None}
    monkeypatch.setattr(st, "_read_grants_raw", lambda: store["raw"])
    monkeypatch.setattr(st, "_write_grants_raw", lambda v: store.__setitem__("raw", v))
    monkeypatch.setattr(st, "running_version", lambda: "1.0.5")
    st.invalidate_cache()

    class Fake:
        def __init__(self):
            self.requests = []
            self.routes = {}

        def handler(self, request):
            self.requests.append(request)
            status, body = self.routes.get((request.method, request.url.path), (404, {"error": "nope"}))
            return httpx.Response(status, json=body)

    fake = Fake()
    monkeypatch.setattr(svc, "_transport", lambda: httpx.MockTransport(fake.handler))

    async def resolve(host):
        return ["172.30.9.7"]
    monkeypatch.setattr(svc, "_resolve", resolve)
    fake.enable = lambda: st.set_state(svc.load_registry().addons["host-guard"], enabled=True, actor="alice")
    fake.dir = d
    yield fake
    st.invalidate_cache()


def _app(*routers):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    app = FastAPI()
    for r in routers:
        app.include_router(r)
    return app, TestClient(app)


# ---------------------------------------------------------------------------
# §g reports and §h emergency stop — the add-on principal
# ---------------------------------------------------------------------------


@pytest.fixture
def inbound(env, monkeypatch):
    import routers.addon_api as mod
    from services import addon_identity
    audit = AsyncMock()
    monkeypatch.setattr(mod.platform_audit_service, "log", audit)
    monkeypatch.setattr(addon_identity.platform_audit_service, "log", audit)
    monkeypatch.setattr(mod.rate_limiter, "enforce", lambda *a, **kw: None)
    monkeypatch.setattr(mod.db, "get_agent_owner", lambda name: {"owner_username": "alice"} if name == "a1" else None)
    created = []

    async def create_report(**kw):
        created.append(kw)
        return {"id": "r1", "agent_name": kw["agent_name"], "report_type": kw["report_type"], "title": kw["title"],
                "payload": kw["payload"], "display_hint": kw.get("display_hint"), "schema_version": 1,
                "created_at": "2026-12-05T10:00:00Z", "user_id": None}
    monkeypatch.setattr(mod.report_service, "create_report", create_report)
    stops = []

    async def core(prefix=None):
        stops.append(prefix)
        return {"schedules_paused": 2, "agents_stopped": 3, "errors": []}
    monkeypatch.setattr(mod.fleet_ops_service, "emergency_stop_core", core)
    _, client = _app(mod.router)

    def call(method, path, body=None, key=KEY):
        return client.request(method, path, json=body, headers={"X-Trinity-Addon": "host-guard", "Authorization": f"Bearer {key}"})
    call.audit, call.created, call.stops, call.mod = audit, created, stops, mod
    return call


REPORT = {"agent_name": "a1", "report_type": "attestation.summary", "title": "Attestation", "payload": {"rows": []}, "display_hint": "table"}


class TestReports:
    def test_needs_an_enabled_addon(self, inbound):
        assert inbound("POST", "/api/addon-api/v1/reports", REPORT).status_code == 403
        assert inbound.created == []

    def test_publishes_with_the_addon_prefix_and_audits(self, inbound, env):
        env.enable()
        r = inbound("POST", "/api/addon-api/v1/reports", REPORT)
        assert r.status_code == 201, r.text
        assert inbound.created[0]["report_type"] == "addon.host_guard.attestation.summary"
        assert inbound.created[0]["user_id"] is None
        kw = inbound.audit.await_args.kwargs
        assert kw["actor_external_id"] == "addon:host-guard" and kw["details"]["status"] == 201

    def test_an_unknown_agent_is_404_and_audited(self, inbound, env):
        env.enable()
        r = inbound("POST", "/api/addon-api/v1/reports", {**REPORT, "agent_name": "ghost"})
        assert r.status_code == 404 and inbound.created == []
        assert inbound.audit.await_args.kwargs["details"]["status"] == 404

    def test_without_the_capability_the_scope_is_missing(self, inbound, env):
        env.dir.joinpath("guard.json").write_text(json.dumps(_v2(reports={"publish": False})))
        env.enable()
        r = inbound("POST", "/api/addon-api/v1/reports", REPORT)
        assert r.status_code == 403 and "reports.publish" in r.text


class TestEmergencyStop:
    def test_runs_the_shared_core_and_audits_the_reason(self, inbound, env):
        env.enable()
        r = inbound("POST", "/api/addon-api/v1/emergency-stop", {"reason": "panic button on host"})
        assert r.status_code == 200, r.text
        assert r.json() == {"schedules_paused": 2, "agents_stopped": 3, "errors": None}
        assert inbound.stops == [None]
        kw = inbound.audit.await_args.kwargs
        assert kw["event_action"] == "emergency_stop" and kw["source"] == "addon"
        assert kw["details"]["reason"] == "panic button on host" and kw["details"]["agents_stopped"] == 3

    def test_is_rate_limited(self, inbound, env, monkeypatch):
        from fastapi import HTTPException
        env.enable()

        def limited(*a, **kw):
            raise HTTPException(status_code=429, detail="slow down")
        monkeypatch.setattr(inbound.mod.rate_limiter, "enforce", limited)
        r = inbound("POST", "/api/addon-api/v1/emergency-stop", {"reason": "again"})
        assert r.status_code == 429 and inbound.stops == []
        assert inbound.audit.await_args.kwargs["details"]["status"] == 429

    def test_a_disabled_addon_cannot_stop_anything(self, inbound, env):
        r = inbound("POST", "/api/addon-api/v1/emergency-stop", {"reason": "x"})
        assert r.status_code == 403 and inbound.stops == []


@pytest.mark.asyncio
class TestEmergencyStopRefactor:
    async def test_the_admin_route_still_uses_the_same_core_and_audits_as_before(self, monkeypatch):
        from types import SimpleNamespace
        from services import fleet_ops_service as fo
        monkeypatch.setattr(fo, "emergency_stop_core", AsyncMock(return_value={"schedules_paused": 1, "agents_stopped": 0, "errors": []}))
        audit = AsyncMock()
        monkeypatch.setattr(fo.platform_audit_service, "log", audit)
        req = SimpleNamespace(client=None, scope={"path": "/api/ops/emergency-stop"}, state=SimpleNamespace())
        out = await fo.emergency_stop_impl(req, SimpleNamespace(id=1), None)
        assert out["schedules_paused"] == 1 and out["success"] is True
        assert audit.await_args.kwargs["event_action"] == "emergency_stop"


# ---------------------------------------------------------------------------
# §f agent tools
# ---------------------------------------------------------------------------


def _user(**kw):
    from models import User
    base = {"id": 1, "username": "alice", "role": "admin"}
    base.update(kw)
    return User(**base)


@pytest.fixture
def tools_api(env, monkeypatch):
    import routers.addon_tools as mod
    audit = AsyncMock()
    monkeypatch.setattr(mod.platform_audit_service, "log", audit)
    app, client = _app(mod.router)
    principal = {"user": None}
    app.dependency_overrides[mod.get_current_user] = lambda: principal["user"]

    def call(user, method, path, body=None):
        principal["user"] = user
        return client.request(method, path, json=body)
    call.audit = audit
    return call


AGENT = dict(agent_name="a1", mcp_scope="agent")


class TestAgentTools:
    def test_a_person_cannot_list_or_call(self, tools_api, env):
        env.enable()
        assert tools_api(_user(), "GET", "/api/addon-tools").status_code == 403
        assert tools_api(_user(), "POST", "/api/addon-tools/host-guard/run_query", {"arguments": {"action": "x"}}).status_code == 403

    def test_only_enabled_addons_are_listed(self, tools_api, env):
        assert tools_api(_user(**AGENT), "GET", "/api/addon-tools").json() == {"tools": []}
        env.enable()
        tools = tools_api(_user(**AGENT), "GET", "/api/addon-tools").json()["tools"]
        assert [(t["addon"], t["name"]) for t in tools] == [("host-guard", "run_query")]
        assert "guard-panel" not in json.dumps(tools) and "/tools/" not in json.dumps(tools)

    def test_a_call_carries_the_verified_agent_and_is_audited(self, tools_api, env):
        env.enable()
        env.routes[("POST", "/tools/run-query")] = (200, {"ok": True, "result": {"rows": 3}})
        r = tools_api(_user(**AGENT), "POST", "/api/addon-tools/host-guard/run_query",
                      {"arguments": {"action": "count_rows", "limit": 5}})
        assert r.status_code == 200, r.text
        assert r.json() == {"ok": True, "result": {"rows": 3}, "error": None}
        req = env.requests[-1]
        assert req.headers["x-trinity-agent"] == "a1" and req.headers["x-trinity-actor"] == "agent:a1"
        assert json.loads(req.content) == {"version": 1, "tool": "run_query", "arguments": {"action": "count_rows", "limit": 5}, "agent": "a1"}
        kw = tools_api.audit.await_args.kwargs
        assert kw["event_action"] == "addon_tool_call" and kw["actor_agent_name"] == "a1"
        assert kw["details"]["argument_keys"] == ["action", "limit"]
        assert "count_rows" not in json.dumps(kw["details"])

    @pytest.mark.parametrize("args, needle", [
        ({}, "action: required"),
        ({"action": "x", "limit": 1000}, "limit"),
        ({"action": "x", "extra": 1}, "extra"),
    ])
    def test_bad_arguments_are_422_before_anything_is_sent(self, tools_api, env, args, needle):
        env.enable()
        r = tools_api(_user(**AGENT), "POST", "/api/addon-tools/host-guard/run_query", {"arguments": args})
        assert r.status_code == 422 and needle in r.text
        assert env.requests == []

    def test_an_undeclared_tool_or_disabled_addon_is_404(self, tools_api, env):
        r = tools_api(_user(**AGENT), "POST", "/api/addon-tools/host-guard/run_query", {"arguments": {"action": "x"}})
        assert r.status_code == 404
        env.enable()
        r = tools_api(_user(**AGENT), "POST", "/api/addon-tools/host-guard/drop_tables", {"arguments": {}})
        assert r.status_code == 404

    def test_a_malformed_tool_answer_is_502(self, tools_api, env):
        env.enable()
        env.routes[("POST", "/tools/run-query")] = (200, {"result": 1})
        r = tools_api(_user(**AGENT), "POST", "/api/addon-tools/host-guard/run_query", {"arguments": {"action": "x"}})
        assert r.status_code == 502


# ---------------------------------------------------------------------------
# §c per-agent panels
# ---------------------------------------------------------------------------


@pytest.fixture
def admin_api(env, monkeypatch):
    import routers.addons as mod
    audit = AsyncMock()
    monkeypatch.setattr(mod.platform_audit_service, "log", audit)
    monkeypatch.setattr(mod.db, "get_agent_owner", lambda name: {"owner_username": "alice"} if name == "a1" else None)
    get_current_user = mod.require_admin.__globals__["get_current_user"]
    app, client = _app(mod.router)
    principal = {"user": None}
    app.dependency_overrides[get_current_user] = lambda: principal["user"]

    def call(user, method, path):
        principal["user"] = user
        return client.request(method, path)
    return call


class TestAgentPanels:
    def test_the_agent_name_goes_as_a_header_not_in_the_url(self, admin_api, env):
        env.enable()
        env.routes[("GET", "/agent-panels/posture")] = (200, {"blocks": [{"kind": "markdown", "payload": {"markdown": "ok"}}]})
        r = admin_api(_user(), "GET", "/api/addons/host-guard/agent-panels/posture?agent=a1")
        assert r.status_code == 200, r.text
        req = env.requests[-1]
        assert req.url.path == "/agent-panels/posture" and req.url.query == b""
        assert req.headers["x-trinity-agent"] == "a1"

    def test_an_unknown_agent_is_404_and_nothing_is_called(self, admin_api, env):
        env.enable()
        r = admin_api(_user(), "GET", "/api/addons/host-guard/agent-panels/posture?agent=ghost")
        assert r.status_code == 404 and env.requests == []

    def test_admin_only(self, admin_api, env):
        env.enable()
        r = admin_api(_user(**AGENT), "GET", "/api/addons/host-guard/agent-panels/posture?agent=a1")
        assert r.status_code == 403
