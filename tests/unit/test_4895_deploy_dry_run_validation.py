"""Regression tests for #4895: deploy_system dry-run and manifest validation.

Covers all three acceptance criteria of abilityai/trinity#4895:

1. An impossible cron expression (or invalid timezone) that `create_agent_schedule`
   would refuse makes `deploy_system` dry run report `status: "invalid"`, naming
   the offending schedule (and `create_schedules` / `_assess_manifest` agree).
2. A manifest whose `agents` or any other top-level section has the wrong type
   answers HTTP 400 naming the field and the expected shape — never HTTP 500
   (`AttributeError`) and never silently dropped.
3. The `orchestrator-workers` permission preset with no member keyed
   `orchestrator` is refused instead of answering `status: "valid"`.
"""
from __future__ import annotations

import types

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import routers.systems as systems
import services.agent_service.crud as crud
import services.system_service as system_service
from dependencies import get_current_user
from models import SystemAgentConfig

pytestmark = pytest.mark.unit


def _user(role: str = "admin"):
    return types.SimpleNamespace(
        id=1,
        username=role,
        role=role,
        email=f"{role}@example.com",
        agent_name=None,
        connector_agent=None,
        mcp_scope=None,
    )


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(crud, "_resolve_local_template", lambda config: ({}, None))
    monkeypatch.setattr(
        system_service,
        "resolve_agent_names",
        lambda system_name, agents, naming="prefixed": (
            {s: f"{system_name}-{s}" for s in agents},
            [],
        ),
    )
    app = FastAPI()
    app.include_router(systems.router)
    app.dependency_overrides[get_current_user] = lambda: _user("admin")
    return TestClient(app, raise_server_exceptions=False)


# ---------------------------------------------------------------------------
# AC 1: Impossible cron / invalid timezone is `invalid` in dry run, naming it
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "cron,timezone,detail_hint",
    [
        ("99 99 * * *", "UTC", "99"),
        ("@daily", "UTC", "5 fields"),
        ("*/5 * * * * *", "UTC", "5 fields"),
        ("0 0 L * *", "UTC", "0 0 L * *"),
        ("0 9 * *", "UTC", "5 fields"),
        ("", "UTC", "5 fields"),
        ("0 9 * * *", "Mars/Olympus", "Mars/Olympus"),
    ],
)
def test_4895_bad_cron_or_timezone_makes_dry_run_invalid_naming_schedule(
    client, cron, timezone, detail_hint
):
    manifest = (
        "name: demo\n"
        "agents:\n"
        "  planner:\n"
        "    template: local:default\n"
        "    schedules:\n"
        "      - name: morning-brief\n"
        f'        cron: "{cron}"\n'
        f'        timezone: "{timezone}"\n'
        '        message: "Run morning brief"\n'
    )
    r = client.post("/api/systems/deploy", json={"manifest": manifest, "dry_run": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "invalid"
    assert body["schedules_preview"] == []
    blocker = next(f for f in body["failed"] if f["short_name"] == "(schedules)")
    assert "morning-brief" in blocker["reason"]
    assert "planner" in blocker["reason"]
    assert detail_hint in blocker["reason"]


def test_4895_valid_cron_still_previews_valid(client):
    manifest = (
        "name: demo\n"
        "agents:\n"
        "  planner:\n"
        "    template: local:default\n"
        "    schedules:\n"
        "      - name: morning-brief\n"
        '        cron: "0 9 * * 1-5"\n'
        '        timezone: "Europe/London"\n'
        '        message: "Run morning brief"\n'
    )
    r = client.post("/api/systems/deploy", json={"manifest": manifest, "dry_run": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "valid"
    assert body["failed"] == []
    assert len(body["schedules_preview"]) == 1
    assert body["schedules_preview"][0]["name"] == "morning-brief"


def test_4895_create_schedules_skips_invalid_cron_and_creates_valid_schedule(
    monkeypatch, caplog
):
    calls = []

    class _FakeDb:
        def list_agent_schedules(self, agent_name):
            return []

        def create_schedule(self, agent_name, username, schedule_data):
            calls.append((agent_name, username, schedule_data))
            return {"id": f"sched_{len(calls)}"}

    monkeypatch.setattr(system_service, "db", _FakeDb())
    with caplog.at_level("WARNING"):
        count = system_service.create_schedules(
            agent_names={"planner": "demo-planner"},
            agents_config={
                "planner": SystemAgentConfig(
                    template="local:default",
                    schedules=[
                        {
                            "name": "morning-brief",
                            "cron": "99 99 * * *",
                            "message": "Run",
                        },
                        {
                            "name": "evening-summary",
                            "cron": "0 18 * * *",
                            "message": "Summarize",
                        },
                    ],
                )
            },
            owner_username="admin",
        )
    assert count == 1
    assert [c[2].name for c in calls] == ["evening-summary"]
    assert any("morning-brief" in rec.message for rec in caplog.records)


def test_4895_assess_manifest_marks_impossible_cron_invalid(monkeypatch):
    monkeypatch.setattr(crud, "_resolve_local_template", lambda config: ({}, None))
    manifest_yaml = (
        "name: demo\n"
        "agents:\n"
        "  planner:\n"
        "    template: local:default\n"
        "    schedules:\n"
        "      - name: morning-brief\n"
        '        cron: "99 99 * * *"\n'
        '        message: "Run"\n'
    )
    _manifest, valid, reason = system_service._assess_manifest(manifest_yaml)
    assert valid is False
    assert reason is not None
    assert "morning-brief" in reason


# ---------------------------------------------------------------------------
# AC 2: Wrong top-level & per-agent types return 400 naming field & shape
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "manifest,field_name,shape_hint",
    [
        # Exact repro from #4895
        ("name: demo\nagents: [1, 2]\n", "agents", "object"),
        ("name: demo\nagents: []\n", "agents", "object"),
        ("name: demo\nagents: planner\n", "agents", "object"),
        ("name: demo\nagents: 42\n", "agents", "object"),
        ("name: demo\nagents: true\n", "agents", "object"),
        # Top-level permissions (previously 500 AttributeError on .get)
        (
            "name: demo\nagents:\n  a: {template: 'local:default'}\npermissions: full-mesh\n",
            "permissions",
            "object",
        ),
        (
            "name: demo\nagents:\n  a: {template: 'local:default'}\npermissions: [full-mesh]\n",
            "permissions",
            "object",
        ),
        (
            "name: demo\nagents:\n  a: {template: 'local:default'}\npermissions:\n  preset: [1, 2]\n",
            "permissions.preset",
            "string",
        ),
        (
            "name: demo\nagents:\n  a: {template: 'local:default'}\npermissions:\n  explicit: bad\n",
            "permissions.explicit",
            "object",
        ),
        (
            "name: demo\nagents:\n  a: {template: 'local:default'}\npermissions:\n  explicit:\n    a: b\n",
            "permissions.explicit",
            "list",
        ),
        # Top-level name / description / prompt / default_tags / system_view / naming
        ("name: [1, 2]\nagents:\n  a: {template: 'local:default'}\n", "name", "string"),
        ("name: 123\nagents:\n  a: {template: 'local:default'}\n", "name", "string"),
        ("name: null\nagents:\n  a: {template: 'local:default'}\n", "name", "string"),
        (
            "name: demo\ndescription: [1, 2]\nagents:\n  a: {template: 'local:default'}\n",
            "description",
            "string",
        ),
        (
            "name: demo\nprompt: [1, 2]\nagents:\n  a: {template: 'local:default'}\n",
            "prompt",
            "string",
        ),
        (
            "name: demo\ndefault_tags: prod\nagents:\n  a: {template: 'local:default'}\n",
            "default_tags",
            "list",
        ),
        (
            "name: demo\ndefault_tags: [1, 2]\nagents:\n  a: {template: 'local:default'}\n",
            "default_tags",
            "list",
        ),
        # system_view was previously silently ignored when non-dict
        (
            "name: demo\nsystem_view: My View\nagents:\n  a: {template: 'local:default'}\n",
            "system_view",
            "object",
        ),
        (
            "name: demo\nsystem_view: [1, 2]\nagents:\n  a: {template: 'local:default'}\n",
            "system_view",
            "object",
        ),
        (
            "name: demo\nsystem_view:\n  icon: G\nagents:\n  a: {template: 'local:default'}\n",
            "system_view.name",
            "required",
        ),
        (
            "name: demo\nsystem_view:\n  name: [1, 2]\nagents:\n  a: {template: 'local:default'}\n",
            "system_view.name",
            "string",
        ),
        (
            "name: demo\nnaming: [1, 2]\nagents:\n  a: {template: 'local:default'}\n",
            "naming",
            "prefixed",
        ),
        # Per-agent malformed fields
        (
            "name: demo\nagents:\n  1:\n    template: local:default\n",
            "agents",
            "string",
        ),
        (
            "name: demo\nagents:\n  a:\n    template: [1, 2]\n",
            "template",
            "string",
        ),
        (
            "name: demo\nagents:\n  a:\n    template: local:default\n    resources: 2g\n",
            "resources",
            "object",
        ),
        (
            "name: demo\nagents:\n  a:\n    template: local:default\n    folders: [expose]\n",
            "folders",
            "object",
        ),
        (
            "name: demo\nagents:\n  a:\n    template: local:default\n    schedules: daily\n",
            "schedules",
            "list",
        ),
        (
            "name: demo\nagents:\n  a:\n    template: local:default\n    schedules: [daily]\n",
            "schedules",
            "list",
        ),
        (
            "name: demo\nagents:\n  a:\n    template: local:default\n    tags: ops\n",
            "tags",
            "list",
        ),
    ],
)
def test_4895_malformed_sections_return_400_naming_field_and_shape(
    client, manifest, field_name, shape_hint
):
    r = client.post("/api/systems/deploy", json={"manifest": manifest, "dry_run": True})
    assert r.status_code == 400, f"expected 400, got {r.status_code}: {r.text}"
    detail = r.json()["detail"]
    assert isinstance(detail, str)
    assert field_name in detail, detail
    assert shape_hint in detail.lower(), detail


def test_4895_apply_also_returns_400_for_non_mapping_agents_and_permissions(client):
    for manifest, field in [
        ("name: demo\nagents: [1, 2]\n", "agents"),
        (
            "name: demo\nagents:\n  a: {template: 'local:default'}\npermissions: full-mesh\n",
            "permissions",
        ),
    ]:
        r = client.post("/api/systems/apply", json={"manifest": manifest, "dry_run": True})
        assert r.status_code == 400, f"expected 400, got {r.status_code}: {r.text}"
        assert field in r.json()["detail"]


def test_4895_null_optional_sections_still_parse_cleanly(client):
    manifest = (
        "name: demo\n"
        "description: null\n"
        "prompt: null\n"
        "permissions: null\n"
        "default_tags: null\n"
        "system_view: null\n"
        "agents:\n"
        "  a:\n"
        "    template: local:default\n"
    )
    r = client.post("/api/systems/deploy", json={"manifest": manifest, "dry_run": True})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "valid"


# ---------------------------------------------------------------------------
# AC 3: orchestrator-workers with no orchestrator member is refused
# ---------------------------------------------------------------------------

def test_4895_orchestrator_workers_without_orchestrator_is_refused(client):
    manifest = (
        "name: demo\n"
        "agents:\n"
        "  desk:\n"
        "    template: local:default\n"
        "  planner:\n"
        "    template: local:default\n"
        "  qa:\n"
        "    template: local:default\n"
        "permissions:\n"
        "  preset: orchestrator-workers\n"
    )
    r = client.post("/api/systems/deploy", json={"manifest": manifest, "dry_run": True})
    assert r.status_code == 400, f"expected 400, got {r.status_code}: {r.text}"
    detail = r.json()["detail"]
    assert "orchestrator-workers" in detail
    assert "orchestrator" in detail


def test_4895_orchestrator_workers_with_orchestrator_stays_valid(client):
    manifest = (
        "name: demo\n"
        "agents:\n"
        "  orchestrator:\n"
        "    template: local:default\n"
        "  planner:\n"
        "    template: local:default\n"
        "permissions:\n"
        "  preset: orchestrator-workers\n"
    )
    r = client.post("/api/systems/deploy", json={"manifest": manifest, "dry_run": True})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "valid"
    assert body["permission_edges"] == {
        "demo-orchestrator": ["demo-planner"],
        "demo-planner": [],
    }
