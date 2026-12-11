"""ADDON-001 — the add-on surface: manifest validation, the allowlisted proxy, admin gate, audit.

Requirement: docs/memory/requirements/infrastructure.md §8.14. Feature flow:
docs/memory/feature-flows/addon-surface.md.

Every test drives the real code: manifests are real files in a temp directory,
the proxy runs through httpx with a MockTransport standing in for the add-on
container, and the router is mounted on a FastAPI app with only
`get_current_user` overridden, so `require_admin` itself decides access.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import httpx
import pytest

pytestmark = pytest.mark.unit


def _manifest(**over):
    m = {
        "manifest_version": 1,
        "id": "example",
        "name": "Example",
        "version": "1.2.0",
        "description": "An example add-on.",
        "icon": "shield",
        "base_url": "http://example-panel:8790",
        "nav": {"label": "Example"},
        "panels": [{"id": "overview", "title": "Overview", "path": "/panels/overview", "refresh_seconds": 30}],
        "settings": {
            "path": "/settings",
            "schema": {
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["enforce", "observe"], "title": "Mode"},
                    "interval": {"type": "integer", "minimum": 5, "maximum": 1440},
                    "enabled": {"type": "boolean"},
                    "label": {"type": "string", "maxLength": 10},
                    "host": {"type": "string", "readOnly": True},
                },
                "required": ["mode"],
            },
        },
        "actions": [
            {"id": "refresh", "label": "Refresh", "path": "/actions/refresh"},
            {"id": "panic", "label": "Panic", "path": "/actions/panic", "danger": True, "confirm_text": "panic"},
        ],
    }
    m.update(over)
    return m


@pytest.fixture
def addons_dir(tmp_path, monkeypatch):
    d = tmp_path / "addons.d"
    d.mkdir()
    monkeypatch.setenv("TRINITY_ADDONS_DIR", str(d))
    return d


def _put(d, name, data):
    (d / name).write_text(json.dumps(data) if not isinstance(data, str) else data)


@pytest.fixture
def svc():
    from services import addon_service
    return addon_service


# ---------------------------------------------------------------------------
# Registration and manifest validation
# ---------------------------------------------------------------------------


class TestRegistry:
    def test_no_directory_means_no_addons(self, tmp_path, monkeypatch, svc):
        monkeypatch.setenv("TRINITY_ADDONS_DIR", str(tmp_path / "absent"))
        reg = svc.load_registry()
        assert reg.addons == {} and reg.errors == []

    def test_a_valid_manifest_loads(self, addons_dir, svc):
        _put(addons_dir, "example.json", _manifest())
        reg = svc.load_registry()
        assert list(reg.addons) == ["example"]
        assert reg.errors == []

    def test_the_summary_never_carries_base_url_or_token(self, addons_dir, svc):
        _put(addons_dir, "example.json", _manifest(token_file="example.token"))
        summary = svc.summarize(svc.load_registry().addons["example"]).model_dump()
        text = json.dumps(summary)
        assert "example-panel" not in text and "token" not in text
        assert summary["has_settings"] is True
        assert [a["id"] for a in summary["actions"]] == ["refresh", "panic"]

    def test_non_json_files_are_ignored(self, addons_dir, svc):
        _put(addons_dir, "README.md", "not a manifest")
        _put(addons_dir, "example.token", "secret")
        assert svc.load_registry().errors == []

    @pytest.mark.parametrize(
        "over, needle",
        [
            ({"id": "Bad_ID"}, "id"),
            ({"unknown_key": 1}, "unknown_key"),
            ({"manifest_version": 2}, "manifest_version"),
            ({"icon": "rocket"}, "icon"),
            ({"base_url": "https://example-panel"}, "http://"),
            ({"base_url": "http://10.0.0.5:80"}, "single-label"),
            ({"base_url": "http://169.254.169.254"}, "single-label"),
            ({"base_url": "http://example.com"}, "single-label"),
            ({"base_url": "http://2130706433"}, "number"),
            ({"base_url": "http://localhost:8790"}, "Trinity's own"),
            ({"base_url": "http://redis:6379"}, "Trinity's own"),
            ({"base_url": "http://trinity-backend:8000"}, "Trinity's own"),
            ({"base_url": "http://trinity-mcp-server:8080"}, "Trinity's own"),
            ({"base_url": "http://TRINITY-redis:6379"}, "Trinity's own"),
            ({"base_url": "http://backend:8000"}, "Trinity's own"),
            ({"base_url": "http://user:pw@example-panel"}, "credentials"),
            ({"base_url": "http://example-panel/api"}, "path"),
            ({"base_url": "http://example-panel?x=1"}, "path"),
            ({"token_file": "../etc/passwd"}, "token_file"),
            ({"panels": [{"id": "p", "title": "P", "path": "/../admin"}]}, "path"),
            ({"panels": [{"id": "p", "title": "P", "path": "//evil/x"}]}, "path"),
            ({"panels": [{"id": "p", "title": "P", "path": "/x?y=1"}]}, "path"),
            ({"panels": [{"id": "p", "title": "P", "path": "/a"}, {"id": "p", "title": "Q", "path": "/b"}]}, "duplicate"),
            ({"actions": [{"id": "x", "label": "X", "path": "/x", "danger": True}]}, "confirm_text"),
        ],
    )
    def test_a_bad_manifest_is_refused_with_a_reason(self, addons_dir, svc, over, needle):
        _put(addons_dir, "example.json", _manifest(**over))
        reg = svc.load_registry()
        assert reg.addons == {}
        assert len(reg.errors) == 1
        assert reg.errors[0].file == "example.json"
        assert needle in reg.errors[0].error

    @pytest.mark.parametrize(
        "prop, needle",
        [
            ({"type": "string", "pattern": "^(a+)+$"}, "pattern"),
            ({"type": "object"}, "type"),
            ({"type": "integer", "enum": ["a"]}, "enum"),
            ({"type": "string", "minimum": 1}, "minimum"),
            ({"type": "integer", "minimum": 5, "maximum": 1}, "greater"),
        ],
    )
    def test_unsupported_schema_keywords_are_refused(self, addons_dir, svc, prop, needle):
        m = _manifest()
        m["settings"]["schema"]["properties"] = {"field": prop}
        m["settings"]["schema"]["required"] = []
        _put(addons_dir, "example.json", m)
        reg = svc.load_registry()
        assert reg.addons == {} and needle in reg.errors[0].error

    def test_unparseable_json_is_refused(self, addons_dir, svc):
        _put(addons_dir, "broken.json", "{not json")
        reg = svc.load_registry()
        assert reg.addons == {} and "JSON" in reg.errors[0].error

    def test_an_oversized_manifest_is_refused_unread(self, addons_dir, svc):
        _put(addons_dir, "big.json", " " * (svc.MAX_MANIFEST_BYTES + 1))
        reg = svc.load_registry()
        assert "too large" in reg.errors[0].error

    def test_a_duplicate_id_loads_the_first_file_only(self, addons_dir, svc):
        _put(addons_dir, "a.json", _manifest(name="First"))
        _put(addons_dir, "b.json", _manifest(name="Second"))
        reg = svc.load_registry()
        assert reg.addons["example"].manifest.name == "First"
        assert reg.errors[0].file == "b.json" and "already" in reg.errors[0].error

    def test_at_most_max_manifests_are_read(self, addons_dir, svc):
        for i in range(svc.MAX_MANIFESTS + 2):
            _put(addons_dir, f"m{i:02d}.json", _manifest(id=f"addon-{i:02d}"))
        reg = svc.load_registry()
        assert len(reg.addons) == svc.MAX_MANIFESTS
        assert any("limit" in e.error for e in reg.errors)

    def test_a_changed_file_is_picked_up(self, addons_dir, svc):
        _put(addons_dir, "example.json", _manifest(name="One"))
        assert svc.load_registry().addons["example"].manifest.name == "One"
        _put(addons_dir, "example.json", _manifest(name="Two-longer"))
        assert svc.load_registry().addons["example"].manifest.name == "Two-longer"


# ---------------------------------------------------------------------------
# Settings validation (before anything is forwarded)
# ---------------------------------------------------------------------------


class TestSettingsValidation:
    @pytest.fixture
    def schema(self, addons_dir, svc):
        _put(addons_dir, "example.json", _manifest())
        return svc.load_registry().addons["example"].manifest.settings.schema_

    def test_valid_values_pass(self, svc, schema):
        out = svc.validate_settings_values(schema, {"mode": "observe", "interval": 60, "enabled": True})
        assert out == {"mode": "observe", "interval": 60, "enabled": True}

    @pytest.mark.parametrize(
        "values, needle",
        [
            ({"nope": 1}, "nope"),
            ({"mode": "chaos"}, "mode"),
            ({"interval": 1}, "interval"),
            ({"interval": 99999}, "interval"),
            ({"interval": "60"}, "interval"),
            ({"interval": True}, "interval"),
            ({"interval": 1.5}, "interval"),
            ({"enabled": "yes"}, "enabled"),
            ({"label": "x" * 11}, "label"),
            ({"host": "other"}, "read-only"),
            ({"mode": None}, "mode"),
        ],
    )
    def test_bad_values_are_refused_naming_the_field(self, svc, schema, values, needle):
        with pytest.raises(svc.AddonError) as exc:
            svc.validate_settings_values(schema, values)
        assert exc.value.status_code == 422
        assert needle in exc.value.detail


# ---------------------------------------------------------------------------
# The proxy
# ---------------------------------------------------------------------------


class FakeAddon:
    """Stands in for the add-on container behind httpx.MockTransport."""

    def __init__(self):
        self.requests = []
        self.routes = {}

    def on(self, method, path, status=200, body=None, headers=None, raw=None):
        self.routes[(method, path)] = (status, body, headers or {}, raw)

    def handler(self, request: httpx.Request):
        self.requests.append(request)
        key = (request.method, request.url.path)
        if key not in self.routes:
            return httpx.Response(404, json={"error": "no such path"})
        status, body, headers, raw = self.routes[key]
        if raw is not None:
            return httpx.Response(status, content=raw, headers=headers)
        return httpx.Response(status, json=body, headers=headers)


@pytest.fixture
def addon(addons_dir, svc, monkeypatch):
    (addons_dir / "example.token").write_text("tok-123\n")
    _put(addons_dir, "example.json", _manifest(token_file="example.token"))
    fake = FakeAddon()
    monkeypatch.setattr(svc, "_transport", lambda: httpx.MockTransport(fake.handler))

    async def resolve(host):
        assert host == "example-panel"
        return ["172.30.9.5"]

    monkeypatch.setattr(svc, "_resolve", resolve)
    fake.loaded = svc.load_registry().addons["example"]
    return fake


PANEL = {
    "blocks": [
        {"id": "k", "kind": "kpi", "title": "Status", "payload": {"tiles": [{"label": "Attest", "value": "PASS"}]}},
        {"id": "t", "kind": "table", "payload": {"columns": ["a"], "rows": [["1"]]}},
    ],
    "updated_at": "2026-12-05T10:00:00Z",
}


@pytest.mark.asyncio
class TestProxy:
    async def test_a_panel_is_fetched_from_the_declared_path_at_the_resolved_address(self, svc, addon):
        addon.on("GET", "/panels/overview", body=PANEL)
        out = await svc.fetch_panel(addon.loaded, "overview", actor="admin")
        assert [b.kind for b in out.blocks] == ["kpi", "table"]
        req = addon.requests[0]
        assert req.url.host == "172.30.9.5" and req.url.port == 8790
        assert req.headers["host"] == "example-panel:8790"
        assert req.headers["authorization"] == "Bearer tok-123"
        assert req.headers["x-trinity-actor"] == "admin"

    async def test_an_undeclared_panel_is_404_and_nothing_is_called(self, svc, addon):
        with pytest.raises(svc.AddonError) as exc:
            await svc.fetch_panel(addon.loaded, "../settings", actor="admin")
        assert exc.value.status_code == 404
        assert addon.requests == []

    @pytest.mark.parametrize("addr", ["127.0.0.1", "169.254.169.254", "8.8.8.8", "::1", "0.0.0.0"])
    async def test_a_host_resolving_outside_private_ranges_is_refused(self, svc, addon, monkeypatch, addr):
        async def resolve(host):
            return [addr]
        monkeypatch.setattr(svc, "_resolve", resolve)
        with pytest.raises(svc.AddonError) as exc:
            await svc.fetch_panel(addon.loaded, "overview", actor="admin")
        assert exc.value.status_code == 502 and "private" in exc.value.detail
        assert addon.requests == []

    async def test_a_host_with_any_public_answer_is_refused(self, svc, addon, monkeypatch):
        async def resolve(host):
            return ["172.30.9.5", "8.8.8.8"]
        monkeypatch.setattr(svc, "_resolve", resolve)
        with pytest.raises(svc.AddonError):
            await svc.fetch_panel(addon.loaded, "overview", actor="admin")

    async def test_a_redirect_is_not_followed(self, svc, addon):
        addon.on("GET", "/panels/overview", status=302, headers={"location": "http://169.254.169.254/"}, raw=b"")
        with pytest.raises(svc.AddonError) as exc:
            await svc.fetch_panel(addon.loaded, "overview", actor="admin")
        assert "redirect" in exc.value.detail
        assert len(addon.requests) == 1

    async def test_a_non_json_answer_is_refused(self, svc, addon):
        addon.on("GET", "/panels/overview", raw=b"<html>", headers={"content-type": "text/html"})
        with pytest.raises(svc.AddonError) as exc:
            await svc.fetch_panel(addon.loaded, "overview", actor="admin")
        assert "JSON" in exc.value.detail

    async def test_an_oversized_answer_is_refused(self, svc, addon):
        big = b'{"blocks": [], "summary": "' + b"x" * (svc.MAX_RESPONSE_BYTES + 10) + b'"}'
        addon.on("GET", "/panels/overview", raw=big, headers={"content-type": "application/json"})
        with pytest.raises(svc.AddonError) as exc:
            await svc.fetch_panel(addon.loaded, "overview", actor="admin")
        assert "large" in exc.value.detail

    @pytest.mark.parametrize("kind, payload", [("html", {"html": "<script>x</script>"}), ("image", {"src": "https://t.example/p.gif"})])
    async def test_markup_and_image_blocks_are_refused(self, svc, addon, kind, payload):
        addon.on("GET", "/panels/overview", body={"blocks": [{"kind": kind, "payload": payload}]})
        with pytest.raises(svc.AddonError) as exc:
            await svc.fetch_panel(addon.loaded, "overview", actor="admin")
        assert exc.value.status_code == 502 and kind in exc.value.detail

    async def test_an_unreachable_addon_is_a_named_502(self, svc, addon, monkeypatch):
        def boom(request):
            raise httpx.ConnectError("refused")
        monkeypatch.setattr(svc, "_transport", lambda: httpx.MockTransport(boom))
        with pytest.raises(svc.AddonError) as exc:
            await svc.fetch_panel(addon.loaded, "overview", actor="admin")
        assert exc.value.status_code == 502 and "reach" in exc.value.detail

    async def test_settings_read_keeps_declared_keys_only(self, svc, addon):
        addon.on("GET", "/settings", body={"values": {"mode": "enforce", "secret_internal": "x"}, "note": "applied"})
        out = await svc.fetch_settings(addon.loaded, actor="admin")
        assert out.values == {"mode": "enforce"} and out.note == "applied"

    async def test_settings_write_forwards_validated_values(self, svc, addon):
        addon.on("PUT", "/settings", body={"values": {"mode": "observe"}})
        out = await svc.write_settings(addon.loaded, {"mode": "observe"}, actor="admin")
        assert json.loads(addon.requests[0].content) == {"values": {"mode": "observe"}}
        assert out.values == {"mode": "observe"}

    async def test_settings_write_with_a_bad_value_never_reaches_the_addon(self, svc, addon):
        with pytest.raises(svc.AddonError):
            await svc.write_settings(addon.loaded, {"mode": "chaos"}, actor="admin")
        assert addon.requests == []

    async def test_an_addon_refusal_is_relayed_as_422(self, svc, addon):
        addon.on("PUT", "/settings", status=422, body={"error": "interval clashes with the timer"})
        with pytest.raises(svc.AddonError) as exc:
            await svc.write_settings(addon.loaded, {"mode": "observe"}, actor="admin")
        assert exc.value.status_code == 422 and "clashes" in exc.value.detail

    async def test_a_danger_action_needs_the_exact_confirm_text(self, svc, addon):
        addon.on("POST", "/actions/panic", body={"ok": True, "message": "requested"})
        for wrong in (None, "", "PANIC", "panic "):
            with pytest.raises(svc.AddonError) as exc:
                await svc.run_action(addon.loaded, "panic", confirm=wrong, actor="admin")
            assert exc.value.status_code == 422
        assert addon.requests == []
        out = await svc.run_action(addon.loaded, "panic", confirm="panic", actor="admin")
        assert out.ok is True and out.message == "requested"

    async def test_an_undeclared_action_is_404(self, svc, addon):
        with pytest.raises(svc.AddonError) as exc:
            await svc.run_action(addon.loaded, "rm-rf", confirm=None, actor="admin")
        assert exc.value.status_code == 404 and addon.requests == []

    async def test_a_token_file_outside_the_directory_is_never_read(self, svc, addons_dir, tmp_path, monkeypatch):
        (tmp_path / "outside.token").write_text("stolen")
        (addons_dir / "link.token").symlink_to(tmp_path / "outside.token")
        _put(addons_dir, "example.json", _manifest(token_file="link.token"))
        loaded = svc.load_registry().addons["example"]
        with pytest.raises(svc.AddonError) as exc:
            svc.read_token(loaded)
        assert "token" in exc.value.detail


# ---------------------------------------------------------------------------
# The router: admin gate, error mapping, audit
# ---------------------------------------------------------------------------


@pytest.fixture
def api(addon, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    import routers.addons as route_mod

    get_current_user = route_mod.require_admin.__globals__["get_current_user"]
    audit = AsyncMock()
    monkeypatch.setattr(route_mod.platform_audit_service, "log", audit)
    app = FastAPI()
    app.include_router(route_mod.router)
    principal = {"user": None}
    app.dependency_overrides[get_current_user] = lambda: principal["user"]
    client = TestClient(app)

    def call(user, method, path, body=None):
        principal["user"] = user
        return client.request(method, path, json=body)

    call.audit = audit
    call.addon = addon
    return call


def _user(role="admin", **kw):
    from models import User
    return User(id=1, username="alice", role=role, **kw)


class TestRouter:
    def test_admin_lists_addons(self, api):
        r = api(_user(), "GET", "/api/addons")
        assert r.status_code == 200, r.text
        body = r.json()
        assert [a["id"] for a in body["addons"]] == ["example"]
        assert "base_url" not in json.dumps(body)

    @pytest.mark.parametrize(
        "user",
        [
            _user(role="creator"),
            _user(role="user"),
            _user(agent_name="some-agent", mcp_scope="agent"),
        ],
        ids=["creator", "user", "agent-key-of-admin"],
    )
    @pytest.mark.parametrize(
        "method, path",
        [
            ("GET", "/api/addons"),
            ("GET", "/api/addons/example/panels/overview"),
            ("GET", "/api/addons/example/settings"),
            ("PUT", "/api/addons/example/settings"),
            ("POST", "/api/addons/example/actions/refresh"),
        ],
    )
    def test_everything_is_admin_only(self, api, user, method, path):
        r = api(user, method, path, {"values": {"mode": "observe"}} if method == "PUT" else {})
        assert r.status_code == 403, r.text
        assert api.addon.requests == []

    def test_unknown_addon_is_404(self, api):
        assert api(_user(), "GET", "/api/addons/nope/panels/overview").status_code == 404

    def test_panel_read(self, api):
        api.addon.on("GET", "/panels/overview", body=PANEL)
        r = api(_user(), "GET", "/api/addons/example/panels/overview")
        assert r.status_code == 200, r.text
        assert r.json()["blocks"][0]["kind"] == "kpi"

    def test_settings_read_returns_the_schema(self, api):
        api.addon.on("GET", "/settings", body={"values": {"mode": "enforce"}})
        r = api(_user(), "GET", "/api/addons/example/settings")
        assert r.status_code == 200, r.text
        assert r.json()["schema"]["properties"]["mode"]["enum"] == ["enforce", "observe"]

    def test_settings_write_is_audited_with_keys_not_values(self, api):
        api.addon.on("PUT", "/settings", body={"values": {"mode": "observe", "label": "secret-ish"}})
        r = api(_user(), "PUT", "/api/addons/example/settings", {"values": {"mode": "observe", "label": "secret-ish"}})
        assert r.status_code == 200, r.text
        api.audit.assert_awaited_once()
        kw = api.audit.await_args.kwargs
        assert kw["event_action"] == "addon_settings_change"
        assert kw["target_id"] == "example"
        assert kw["details"]["keys"] == ["label", "mode"]
        assert "secret-ish" not in json.dumps(kw["details"])

    def test_a_refused_write_is_audited_too(self, api):
        r = api(_user(), "PUT", "/api/addons/example/settings", {"values": {"mode": "chaos"}})
        assert r.status_code == 422
        assert api.audit.await_args.kwargs["details"]["status"] == 422

    @pytest.mark.parametrize("method, path, body, target", [
        ("PUT", "/api/addons/example/settings", {"values": {"mode": "observe"}}, "write_settings"),
        ("POST", "/api/addons/example/actions/panic", {"confirm": "panic"}, "run_action"),
    ])
    def test_an_unexpected_failure_is_audited_as_500_not_success(self, api, monkeypatch, method, path, body, target):
        import routers.addons as route_mod

        async def boom(*a, **kw):
            raise RuntimeError("unexpected")
        monkeypatch.setattr(route_mod.addon_service, target, boom)
        with pytest.raises(RuntimeError):
            api(_user(), method, path, body)
        assert api.audit.await_args.kwargs["details"]["status"] == 500

    def test_action_is_audited(self, api):
        api.addon.on("POST", "/actions/panic", body={"ok": True})
        r = api(_user(), "POST", "/api/addons/example/actions/panic", {"confirm": "panic"})
        assert r.status_code == 200, r.text
        kw = api.audit.await_args.kwargs
        assert kw["event_action"] == "addon_action" and kw["details"]["action"] == "panic"

    def test_unconfirmed_danger_action_is_422(self, api):
        r = api(_user(), "POST", "/api/addons/example/actions/panic", {})
        assert r.status_code == 422
        assert api.addon.requests == []
