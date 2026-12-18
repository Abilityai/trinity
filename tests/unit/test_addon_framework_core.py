"""ADDON-002 phase 1 — manifest v2, grants bound to a fingerprint, compatibility,
health, and the add-on principal.

Requirement: docs/memory/requirements/infrastructure.md §8.15. Feature flow:
docs/memory/feature-flows/addon-framework.md.

Real manifests in a temp directory, the real proxy behind httpx.MockTransport,
and the grant store replaced by an in-memory dict (the two raw read/write
seams), so every state transition runs the production code.
"""

from __future__ import annotations

import copy
import hashlib
import hmac
import json
from unittest.mock import AsyncMock

import httpx
import pytest

pytestmark = pytest.mark.unit


def _v2(**over):
    m = {
        "manifest_version": 2,
        "id": "guard",
        "name": "Guard",
        "version": "0.3.0",
        "base_url": "http://guard-panel:8790",
        "token_file": "guard.token",
        "trinity_version": ">=1.0.0 <2.0.0",
        "health": {"path": "/health", "interval_seconds": 60},
        "events": {"path": "/events", "types": ["audit.recorded", "agent.started"]},
        "policy_hooks": [
            {"site": "agent.start", "path": "/hooks/agent-start", "timeout_ms": 1500, "failure_mode": "fail_open"},
            {"site": "channel.outbound", "path": "/hooks/outbound", "timeout_ms": 800, "failure_mode": "fail_open"},
        ],
        "agent_tools": [
            {"name": "run_query", "description": "Run an allow-listed query.", "path": "/tools/run-query",
             "input_schema": {"type": "object", "properties": {"action": {"type": "string", "maxLength": 64}},
                              "required": ["action"]}},
        ],
        "agent_panels": [{"id": "posture", "title": "Posture", "path": "/agent-panels/posture"}],
        "reports": {"publish": True},
        "platform": ["emergency_stop"],
    }
    m.update(over)
    return m


def _v1(**over):
    m = {
        "manifest_version": 1,
        "id": "plain",
        "name": "Plain",
        "version": "1.0.0",
        "base_url": "http://plain-panel:8790",
        "nav": {"label": "Plain"},
        "panels": [{"id": "p", "title": "P", "path": "/panels/p"}],
    }
    m.update(over)
    return m


@pytest.fixture
def addons_dir(tmp_path, monkeypatch):
    d = tmp_path / "addons.d"
    d.mkdir()
    monkeypatch.setenv("TRINITY_ADDONS_DIR", str(d))
    (d / "guard.token").write_text("guard-secret-token\n")
    return d


def _put(d, name, data):
    (d / name).write_text(json.dumps(data))


@pytest.fixture
def grants(monkeypatch):
    from services import addon_registry_state as st
    store = {"raw": None}
    monkeypatch.setattr(st, "_read_grants_raw", lambda: store["raw"])

    def write(value):
        store["raw"] = value
    monkeypatch.setattr(st, "_write_grants_raw", write)
    monkeypatch.setattr(st, "running_version", lambda: "1.0.5")
    st.invalidate_cache()
    st.clear_health_cache()
    yield store
    st.invalidate_cache()


@pytest.fixture
def svc():
    from services import addon_service
    return addon_service


@pytest.fixture
def st():
    from services import addon_registry_state
    return addon_registry_state


def _loaded(svc, addon_id):
    return svc.load_registry().addons[addon_id]


# ---------------------------------------------------------------------------
# Manifest v2 validation
# ---------------------------------------------------------------------------


class TestManifestV2:
    def test_a_full_v2_manifest_loads(self, addons_dir, svc, grants):
        _put(addons_dir, "guard.json", _v2())
        reg = svc.load_registry()
        assert reg.errors == []
        m = reg.addons["guard"].manifest
        assert m.manifest_version == 2
        assert [h.site for h in m.policy_hooks] == ["agent.start", "channel.outbound"]

    def test_v1_stays_valid(self, addons_dir, svc, grants):
        _put(addons_dir, "plain.json", _v1())
        assert list(svc.load_registry().addons) == ["plain"]

    @pytest.mark.parametrize("field, value", [
        ("events", {"path": "/e", "types": ["audit.recorded"]}),
        ("trinity_version", ">=1.0.0"),
        ("platform", ["emergency_stop"]),
        ("health", {"path": "/health"}),
    ])
    def test_a_v1_manifest_with_a_v2_field_is_refused(self, addons_dir, svc, grants, field, value):
        _put(addons_dir, "plain.json", _v1(**{field: value}))
        reg = svc.load_registry()
        assert reg.addons == {}
        assert field in reg.errors[0].error and "manifest_version 2" in reg.errors[0].error

    def test_a_newer_manifest_version_is_refused_by_name(self, addons_dir, svc, grants):
        _put(addons_dir, "guard.json", _v2(manifest_version=3))
        assert "newer than this Trinity understands" in svc.load_registry().errors[0].error

    @pytest.mark.parametrize("over, needle", [
        ({"trinity_version": "~1.0"}, "trinity_version"),
        ({"trinity_version": ">=1.0.0 <2"}, "trinity_version"),
        ({"events": {"path": "/e", "types": ["agent.exploded"]}}, "agent.exploded"),
        ({"events": {"path": "/e", "types": []}}, "types"),
        ({"policy_hooks": [{"site": "kernel.boot", "path": "/h"}]}, "kernel.boot"),
        ({"policy_hooks": [{"site": "agent.start", "path": "/h", "timeout_ms": 5000}]}, "timeout_ms"),
        ({"policy_hooks": [{"site": "agent.start", "path": "/a"}, {"site": "agent.start", "path": "/b"}]}, "duplicate"),
        ({"policy_hooks": [{"site": "agent.start", "path": "/h", "failure_mode": "maybe"}]}, "failure_mode"),
        ({"platform": ["reboot_host"]}, "platform"),
        ({"agent_tools": [{"name": "Bad-Name", "description": "x", "path": "/t",
                           "input_schema": {"type": "object", "properties": {"a": {"type": "string"}}}}]}, "name"),
        ({"agent_tools": [{"name": "t", "description": "x", "path": "/../t",
                           "input_schema": {"type": "object", "properties": {"a": {"type": "string"}}}}]}, "path"),
        ({"health": {"path": "/health", "interval_seconds": 5}}, "interval_seconds"),
        ({"agent_panels": [{"id": "p", "title": "P", "path": "//x"}]}, "path"),
    ])
    def test_bad_v2_fields_are_refused_with_a_reason(self, addons_dir, svc, grants, over, needle):
        _put(addons_dir, "guard.json", _v2(**over))
        reg = svc.load_registry()
        assert reg.addons == {}, reg.addons
        assert needle in reg.errors[0].error


# ---------------------------------------------------------------------------
# Capabilities, fingerprint, state
# ---------------------------------------------------------------------------


class TestState:
    def test_capabilities_are_the_non_ui_fields(self, addons_dir, svc, grants, st):
        _put(addons_dir, "guard.json", _v2())
        assert st.capabilities(_loaded(svc, "guard").manifest) == [
            "events", "policy_hooks", "agent_tools", "reports", "platform"]

    def test_fingerprint_ignores_cosmetics_and_tracks_capabilities(self, addons_dir, svc, grants, st):
        _put(addons_dir, "guard.json", _v2())
        a = st.fingerprint(_loaded(svc, "guard").manifest)
        _put(addons_dir, "guard.json", _v2(name="Guard renamed", description="new words", version="0.3.1"))
        assert st.fingerprint(_loaded(svc, "guard").manifest) == a
        _put(addons_dir, "guard.json", _v2(events={"path": "/events", "types": ["audit.recorded", "agent.started", "execution.finished"]}))
        assert st.fingerprint(_loaded(svc, "guard").manifest) != a

    def test_v1_and_capability_free_v2_are_enabled_by_default(self, addons_dir, svc, grants, st):
        _put(addons_dir, "plain.json", _v1())
        bare = {k: v for k, v in _v2().items() if k not in ("events", "policy_hooks", "agent_tools", "reports", "platform")}
        _put(addons_dir, "guard.json", bare)
        assert st.state_of(_loaded(svc, "plain"))[0] == "enabled"
        assert st.state_of(_loaded(svc, "guard"))[0] == "enabled"

    def test_a_v2_addon_with_capabilities_starts_pending(self, addons_dir, svc, grants, st):
        _put(addons_dir, "guard.json", _v2())
        state, reason = st.state_of(_loaded(svc, "guard"))
        assert state == "pending_approval" and "approve" in reason
        assert st.scopes(_loaded(svc, "guard")) == []
        assert st.enabled_addons() == []

    def test_enabling_grants_and_a_capability_change_makes_it_stale(self, addons_dir, svc, grants, st):
        _put(addons_dir, "guard.json", _v2())
        st.set_state(_loaded(svc, "guard"), enabled=True, actor="alice")
        assert st.state_of(_loaded(svc, "guard"))[0] == "enabled"
        assert st.scopes(_loaded(svc, "guard")) == ["platform.emergency_stop", "reports.publish"]
        assert [a.manifest.id for a in st.enabled_addons()] == ["guard"]
        _put(addons_dir, "guard.json", _v2(platform=[], reports={"publish": True},
                                           events={"path": "/events", "types": ["audit.recorded", "execution.finished"]}))
        st.invalidate_cache()
        state, reason = st.state_of(_loaded(svc, "guard"))
        assert state == "approval_stale" and "changed" in reason
        assert st.scopes(_loaded(svc, "guard")) == []

    def test_disabling_any_addon_makes_it_inert(self, addons_dir, svc, grants, st):
        _put(addons_dir, "plain.json", _v1())
        st.set_state(_loaded(svc, "plain"), enabled=False, actor="alice")
        assert st.state_of(_loaded(svc, "plain"))[0] == "disabled"
        assert st.enabled_addons() == []

    def test_an_unreadable_grant_store_keeps_capabilities_inert(self, addons_dir, svc, grants, st, monkeypatch):
        _put(addons_dir, "guard.json", _v2())
        st.set_state(_loaded(svc, "guard"), enabled=True, actor="alice")

        def boom():
            raise RuntimeError("db down")
        monkeypatch.setattr(st, "_read_grants_raw", boom)
        st.invalidate_cache()
        assert st.state_of(_loaded(svc, "guard"))[0] == "pending_approval"

    def test_the_grant_store_is_a_reserved_setting(self, st):
        from services import reserved_settings
        assert reserved_settings.managed_by(st.GRANTS_KEY)


class TestCompatibility:
    @pytest.mark.parametrize("rng, version, ok", [
        (">=1.0.0 <2.0.0", "1.0.5", True),
        (">=1.0.0 <2.0.0", "2.0.0", False),
        (">1.0.5", "1.0.5", False),
        ("==1.0.5", "1.0.5", True),
        ("<=0.9.0", "1.0.5", False),
        (">=1.0.0", "1.2.0-rc1", True),
    ])
    def test_ranges(self, st, rng, version, ok):
        assert st.version_satisfies(version, rng) is ok

    def test_an_incompatible_addon_cannot_be_enabled(self, addons_dir, svc, grants, st, monkeypatch):
        monkeypatch.setattr(st, "running_version", lambda: "1.0.5")
        _put(addons_dir, "guard.json", _v2(trinity_version=">=2.0.0"))
        state, reason = st.state_of(_loaded(svc, "guard"))
        assert state == "incompatible" and "1.0.5" in reason
        from services.addon_service import AddonError
        with pytest.raises(AddonError) as exc:
            st.set_state(_loaded(svc, "guard"), enabled=True, actor="alice")
        assert exc.value.status_code == 409

    def test_an_unknown_running_version_is_compatible(self, addons_dir, svc, grants, st, monkeypatch):
        monkeypatch.setattr(st, "running_version", lambda: "unknown")
        _put(addons_dir, "guard.json", _v2(trinity_version=">=9.0.0"))
        ok, reason = st.compatibility(_loaded(svc, "guard").manifest)
        assert ok and "unknown" in reason


class TestFailureModes:
    def test_security_sites_are_fail_closed_unless_an_admin_says_otherwise(self, addons_dir, svc, grants, st):
        _put(addons_dir, "guard.json", _v2())
        g = _loaded(svc, "guard")
        assert st.effective_failure_mode(g, "agent.start") == "fail_closed"       # manifest said fail_open
        assert st.effective_failure_mode(g, "channel.outbound") == "fail_open"    # not a security site
        st.set_state(g, enabled=True, actor="alice", hook_failure_modes={"agent.start": "fail_open"})
        assert st.effective_failure_mode(_loaded(svc, "guard"), "agent.start") == "fail_open"

    def test_an_override_for_an_undeclared_site_is_refused(self, addons_dir, svc, grants, st):
        _put(addons_dir, "guard.json", _v2())
        from services.addon_service import AddonError
        with pytest.raises(AddonError) as exc:
            st.set_state(_loaded(svc, "guard"), enabled=True, actor="alice",
                         hook_failure_modes={"credentials.inject": "fail_open"})
        assert exc.value.status_code == 422


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------


class FakeAddon:
    def __init__(self):
        self.requests = []
        self.routes = {}

    def on(self, method, path, status=200, body=None):
        self.routes[(method, path)] = (status, body)

    def handler(self, request):
        self.requests.append(request)
        if (request.method, request.url.path) not in self.routes:
            return httpx.Response(404, json={"error": "no such path"})
        status, body = self.routes[(request.method, request.url.path)]
        return httpx.Response(status, json=body)


@pytest.fixture
def fake(addons_dir, svc, grants, monkeypatch):
    f = FakeAddon()
    monkeypatch.setattr(svc, "_transport", lambda: httpx.MockTransport(f.handler))

    async def resolve(host):
        return ["172.30.9.7"]
    monkeypatch.setattr(svc, "_resolve", resolve)
    _put(addons_dir, "guard.json", _v2())
    return f


@pytest.mark.asyncio
class TestHealth:
    async def test_health_is_read_and_cached(self, fake, svc, st):
        fake.on("GET", "/health", body={"status": "ok", "message": "fine",
                                        "checks": [{"name": "attest", "status": "ok"}],
                                        "compliance": {"status": "pass", "summary": "12/12 controls"}})
        g = _loaded(svc, "guard")
        h = await st.get_health(g)
        assert h.status == "ok" and h.compliance.status == "pass"
        await st.get_health(g)
        assert len(fake.requests) == 1
        await st.get_health(g, force=True)
        assert len(fake.requests) == 2

    async def test_an_unreachable_addon_is_down_with_the_reason(self, fake, svc, st):
        fake.on("GET", "/health", status=503, body={"error": "attestation stale"})
        h = await st.get_health(_loaded(svc, "guard"))
        # #4284: the add-on's 5xx text goes to the backend log, not the answer.
        assert h.status == "down" and "503" in h.message and "attestation stale" not in h.message

    async def test_a_malformed_answer_is_down(self, fake, svc, st):
        fake.on("GET", "/health", body={"status": "great"})
        h = await st.get_health(_loaded(svc, "guard"))
        assert h.status == "down" and "invalid" in h.message

    async def test_no_health_declared_is_none(self, addons_dir, svc, grants, st):
        _put(addons_dir, "plain.json", _v1())
        assert await st.get_health(_loaded(svc, "plain")) is None


# ---------------------------------------------------------------------------
# Identity: the add-on principal
# ---------------------------------------------------------------------------


def _derive(token, label):
    return hmac.new(token.encode(), label.encode(), hashlib.sha256).hexdigest()


class TestDerivedKeys:
    def test_three_keys_from_one_token_are_all_different(self, addons_dir, svc, grants):
        from services import addon_identity as ident
        g = _loaded(svc, "guard") if (addons_dir / "guard.json").exists() else None
        _put(addons_dir, "guard.json", _v2())
        g = _loaded(svc, "guard")
        inbound, events = ident.inbound_key(g), ident.event_key(g)
        assert inbound == _derive("guard-secret-token", "trinity-addon-inbound-v1")
        assert events == _derive("guard-secret-token", "trinity-addon-events-v1")
        assert len({inbound, events, "guard-secret-token"}) == 3


@pytest.fixture
def inbound_api(addons_dir, svc, grants, st, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import routers.addon_api as mod
    audit = AsyncMock()
    monkeypatch.setattr(mod.platform_audit_service, "log", audit)
    from services import addon_identity
    monkeypatch.setattr(addon_identity.platform_audit_service, "log", audit)
    app = FastAPI()
    app.include_router(mod.router)
    client = TestClient(app)
    _put(addons_dir, "guard.json", _v2())

    def call(method, path, addon="guard", key=None, body=None):
        headers = {}
        if addon is not None:
            headers["X-Trinity-Addon"] = addon
        if key is not None:
            headers["Authorization"] = f"Bearer {key}"
        return client.request(method, path, headers=headers, json=body)

    call.audit = audit
    call.key = _derive("guard-secret-token", "trinity-addon-inbound-v1")
    return call


class TestInboundIdentity:
    def test_a_credential_less_call_is_the_framework_probe(self, inbound_api):
        # Installers detect the framework from this answer (determinity-panel-apply
        # --init): keep the status and the words stable, and never audit it.
        r = inbound_api("GET", "/api/addon-api/v1/whoami", addon=None)
        assert r.status_code == 401 and r.json() == {"detail": "add-on credentials required"}
        assert not inbound_api.audit.await_count

    def test_whoami_needs_an_enabled_addon(self, inbound_api, svc, st):
        r = inbound_api("GET", "/api/addon-api/v1/whoami", key=inbound_api.key)
        assert r.status_code == 403 and "pending_approval" in r.text
        st.set_state(_loaded(svc, "guard"), enabled=True, actor="alice")
        r = inbound_api("GET", "/api/addon-api/v1/whoami", key=inbound_api.key)
        assert r.status_code == 200, r.text
        assert r.json() == {"id": "guard", "scopes": ["platform.emergency_stop", "reports.publish"]}

    @pytest.mark.parametrize("addon, key", [
        (None, "x"),
        ("guard", None),
        ("guard", "wrong"),
        ("guard", "guard-secret-token"),       # the raw token is not the inbound key
        ("nobody", "x"),
    ])
    def test_bad_credentials_are_401(self, inbound_api, svc, st, addon, key):
        st.set_state(_loaded(svc, "guard"), enabled=True, actor="alice")
        r = inbound_api("GET", "/api/addon-api/v1/whoami", addon=addon, key=key)
        assert r.status_code == 401, r.text

    def test_a_refused_call_from_a_known_addon_is_audited(self, inbound_api, svc, st):
        st.set_state(_loaded(svc, "guard"), enabled=True, actor="alice")
        inbound_api("GET", "/api/addon-api/v1/whoami", key="wrong")
        kw = inbound_api.audit.await_args.kwargs
        assert kw["actor_external_id"] == "addon:guard" and kw["details"]["status"] == 401
        assert kw["source"] == "addon"

    def test_an_addon_without_a_token_file_has_no_identity(self, inbound_api, addons_dir, svc, st):
        m = {k: v for k, v in _v2().items()
             if k not in ("token_file", "events", "reports", "platform", "policy_hooks", "agent_tools")}
        _put(addons_dir, "guard.json", m)
        assert st.state_of(_loaded(svc, "guard"))[0] == "enabled"
        r = inbound_api("GET", "/api/addon-api/v1/whoami", key=inbound_api.key)
        assert r.status_code == 401


# ---------------------------------------------------------------------------
# Admin router: state, listing, disabled pages
# ---------------------------------------------------------------------------


@pytest.fixture
def admin_api(fake, svc, st, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import routers.addons as mod
    get_current_user = mod.require_admin.__globals__["get_current_user"]
    audit = AsyncMock()
    monkeypatch.setattr(mod.platform_audit_service, "log", audit)
    app = FastAPI()
    app.include_router(mod.router)
    principal = {"user": None}
    app.dependency_overrides[get_current_user] = lambda: principal["user"]
    client = TestClient(app)

    def call(user, method, path, body=None):
        principal["user"] = user
        return client.request(method, path, json=body)

    call.audit = audit
    return call


def _user(role="admin", **kw):
    from models import User
    return User(id=1, username="alice", role=role, **kw)


class TestAdminRouter:
    def test_listing_carries_state_capabilities_hooks_and_health(self, admin_api, fake):
        fake.on("GET", "/health", body={"status": "degraded", "message": "egress observe"})
        body = admin_api(_user(), "GET", "/api/addons").json()
        a = body["addons"][0]
        assert a["state"] == "pending_approval"
        assert a["manifest_version"] == 2
        assert a["capabilities"] == ["events", "policy_hooks", "agent_tools", "reports", "platform"]
        hooks = {h["site"]: h for h in a["policy_hooks"]}
        assert hooks["agent.start"]["effective_failure_mode"] == "fail_closed"
        assert hooks["agent.start"]["security"] is True
        assert set(hooks["agent.start"]) >= {"wired", "declared_failure_mode", "timeout_ms"}
        assert [e["type"] for e in a["events"]["types"]] == ["audit.recorded", "agent.started"]
        assert a["health"]["status"] == "degraded"
        assert "guard-panel" not in json.dumps(body) and "guard-secret" not in json.dumps(body)

    def test_enable_is_admin_only_and_audited_with_the_fingerprint(self, admin_api, svc, st):
        r = admin_api(_user(agent_name="a1", mcp_scope="agent"), "PUT", "/api/addons/guard/state", {"enabled": True})
        assert r.status_code == 403
        r = admin_api(_user(role="creator"), "PUT", "/api/addons/guard/state", {"enabled": True})
        assert r.status_code == 403
        r = admin_api(_user(), "PUT", "/api/addons/guard/state", {"enabled": True})
        assert r.status_code == 200, r.text
        assert r.json()["state"] == "enabled"
        kw = admin_api.audit.await_args.kwargs
        assert kw["event_action"] == "addon_state_change" and kw["target_id"] == "guard"
        assert kw["details"]["enabled"] is True
        assert kw["details"]["fingerprint"] == st.fingerprint(_loaded(svc, "guard").manifest)
        assert kw["details"]["capabilities"] == ["events", "policy_hooks", "agent_tools", "reports", "platform"]

    def test_a_fail_open_override_on_a_security_site_is_audited(self, admin_api):
        r = admin_api(_user(), "PUT", "/api/addons/guard/state",
                      {"enabled": True, "hook_failure_modes": {"agent.start": "fail_open"}})
        assert r.status_code == 200, r.text
        assert admin_api.audit.await_args.kwargs["details"]["hook_failure_modes"] == {"agent.start": "fail_open"}

    def test_approval_defaults_every_hook_to_observe_and_audits_the_modes(self, admin_api, svc, st):
        r = admin_api(_user(), "PUT", "/api/addons/guard/state", {"enabled": True})
        assert r.status_code == 200, r.text
        assert {h["site"]: h["mode"] for h in r.json()["policy_hooks"]} == \
            {"agent.start": "observe", "channel.outbound": "observe"}
        details = admin_api.audit.await_args.kwargs["details"]
        assert details["hook_modes"] == {"agent.start": "observe", "channel.outbound": "observe"}
        assert details["grant_fingerprint"] == st.grant_fingerprint(
            _loaded(svc, "guard").manifest, details["hook_modes"])

    def test_enforce_is_chosen_per_hook_in_the_state_write(self, admin_api):
        r = admin_api(_user(), "PUT", "/api/addons/guard/state",
                      {"enabled": True, "hook_modes": {"agent.start": "enforce"}})
        assert r.status_code == 200, r.text
        assert {h["site"]: h["mode"] for h in r.json()["policy_hooks"]} == \
            {"agent.start": "enforce", "channel.outbound": "observe"}
        assert admin_api.audit.await_args.kwargs["details"]["hook_modes"]["agent.start"] == "enforce"

    def test_an_unknown_hook_mode_is_422(self, admin_api):
        r = admin_api(_user(), "PUT", "/api/addons/guard/state",
                      {"enabled": True, "hook_modes": {"agent.start": "audit"}})
        assert r.status_code == 422

    def test_pages_of_an_addon_that_is_not_enabled_are_409(self, admin_api, fake, addons_dir, st):
        _put(addons_dir, "guard.json", _v2(panels=[{"id": "o", "title": "O", "path": "/panels/o"}]))
        fake.on("GET", "/panels/o", body={"blocks": []})
        r = admin_api(_user(), "GET", "/api/addons/guard/panels/o")
        assert r.status_code == 409 and "pending_approval" in r.text
        assert admin_api(_user(), "PUT", "/api/addons/guard/state", {"enabled": True}).status_code == 200
        assert admin_api(_user(), "GET", "/api/addons/guard/panels/o").status_code == 200

    def test_health_refresh_route(self, admin_api, fake):
        fake.on("GET", "/health", body={"status": "ok"})
        r = admin_api(_user(), "GET", "/api/addons/guard/health")
        assert r.status_code == 200 and r.json()["status"] == "ok"
