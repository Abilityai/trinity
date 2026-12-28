"""Regression tests for #5225: visitor create/deploy must not materialize schedules."""
from __future__ import annotations

import io
import json
import os
import sys
import tarfile
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_UNIT = Path(__file__).resolve().parent
_BACKEND = _UNIT.parents[1] / "src" / "backend"
for _p in (str(_BACKEND), str(_UNIT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import dependencies as dep
from database import db
from db.write_params import TaskExecutionFields
from db_models import UserCreate
from routers import agents as agents_router
from routers import systems as systems_router
from services import agent_skills_listing, guardrail_event_service, route_tier_service, system_service
from services.agent_service import crud
from services.agent_service import deploy as deploy_svc

pytestmark = pytest.mark.unit


def _make_archive(template_yaml: str) -> str:
    import base64

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for rel, data in (
            ("template.yaml", template_yaml.encode("utf-8")),
            ("CLAUDE.md", b"# Test Agent\n"),
        ):
            info = tarfile.TarInfo(rel)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _write_local_template(root: Path, slug: str, *, with_schedules: bool) -> None:
    tdir = root / slug
    tdir.mkdir(parents=True, exist_ok=True)
    sched_block = (
        "schedules:\n"
        "  - name: daily-brief\n"
        "    cron: '0 9 * * *'\n"
        "    message: 'Run daily brief'\n"
        "    enabled: true\n"
        if with_schedules
        else ""
    )
    (tdir / "template.yaml").write_text(
        f"name: {slug}\ndescription: test template\n{sched_block}",
        encoding="utf-8",
    )
    (tdir / "CLAUDE.md").write_text("# Test template\n", encoding="utf-8")


@pytest.fixture
def world(tmp_path, monkeypatch):
    owner_name = f"u5225-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(UserCreate(username=owner_name, email=owner_name, role="creator", password="x"))
    owner_user = db.get_user_by_username(owner_name)
    agent = f"a5225-{uuid.uuid4().hex[:8]}"
    assert db.register_agent_owner(agent, owner_name)
    assert db.set_guardrails_config(agent, {"visitor_shell": True})
    db.grant_agent_capability(agent, "agents.manage", owner_name)
    key = db.create_agent_mcp_api_key(agent, owner_name).api_key
    visitor_id = db.create_task_execution(agent, "hi", "slack", TaskExecutionFields()).id
    owner_jwt = dep.create_access_token({"sub": owner_name})

    templates_root = tmp_path / "templates"
    deployed_root = tmp_path / "deployed"
    templates_root.mkdir()
    deployed_root.mkdir()
    _write_local_template(templates_root, "with-sched", with_schedules=True)
    _write_local_template(templates_root, "no-sched", with_schedules=False)
    monkeypatch.setattr(crud, "_LOCAL_TEMPLATE_ROOTS", (templates_root, deployed_root))
    staging_root = tmp_path / "staging"
    staging_root.mkdir()
    monkeypatch.setattr(crud, "_STAGING_ROOT", str(staging_root))
    monkeypatch.setattr(crud, "clear_agent_breakers", lambda *a, **kw: None)
    monkeypatch.setattr(agent_skills_listing, "forget", lambda *a, **kw: None)
    monkeypatch.setattr(guardrail_event_service, "clear_reporter", lambda *a, **kw: None)

    async def _sentinel_create(config, current_user, request=None, **kw):
        raise RuntimeError(f"sentinel_reached_create:{config.name}")

    monkeypatch.setattr(agents_router, "create_agent_internal", _sentinel_create)
    monkeypatch.setattr(crud, "docker_client", None)
    if os.name == "nt":
        monkeypatch.setattr(
            deploy_svc,
            "_is_path_within",
            lambda base, target: target.resolve().is_relative_to(base.resolve()),
        )

    app = FastAPI()
    app.include_router(agents_router.router)
    app.include_router(systems_router.router)

    return SimpleNamespace(
        client=TestClient(app, raise_server_exceptions=False),
        agent=agent,
        owner_name=owner_name,
        owner_id=owner_user["id"],
        owner_jwt=owner_jwt,
        key=key,
        visitor_id=visitor_id,
        archive_with_sched=_make_archive(
            "name: dep-sched\n"
            "description: x\n"
            "resources:\n"
            "  cpu: '1'\n"
            "  memory: 1g\n"
            "schedules:\n"
            "  - name: s1\n"
            "    cron: '0 9 * * *'\n"
            "    message: hi\n"
        ),
        archive_no_sched=_make_archive(
            "name: dep-plain\n"
            "description: x\n"
            "resources:\n"
            "  cpu: '1'\n"
            "  memory: 1g\n"
        ),
    )


def _headers(world, *, who="key", turn=None):
    token = world.key if who == "key" else world.owner_jwt
    h = {"Authorization": f"Bearer {token}"}
    if turn:
        h["X-Trinity-Execution-Id"] = turn
    return h


def test_census_owner_tier_unnamed_covers_conditional_create_and_deploy_routes():
    """Invariant (#5225 AC3): the three conditional schedule-materializing routes live in
    `OWNER_TIER_UNNAMED` (kept open for no-schedule visitor-shell turns, gated on schedules)."""
    expected = {
        ("POST", "/api/agents"),
        ("POST", "/api/agents/deploy-local"),
        ("POST", "/api/systems/deploy"),
    }
    assert expected <= set(route_tier_service.OWNER_TIER_UNNAMED)


@pytest.mark.parametrize("turn_mode", ["visitor", "no-header"])
def test_visitor_create_agent_with_template_schedules_refused_standing_work(world, monkeypatch, turn_mode):
    """Invariant (#5225 AC1): durable `POST /api/agents` with schedule-declaring template is
    refused standing work in a visitor turn (and headerless concurrent turn while visitor runs)."""
    monkeypatch.setattr(agents_router, "create_agent_internal", crud.create_agent_internal)
    turn = world.visitor_id if turn_mode == "visitor" else None
    resp = world.client.post(
        "/api/agents",
        headers=_headers(world, turn=turn),
        json={"name": f"c5225-{uuid.uuid4().hex[:6]}", "template": "local:with-sched"},
    )
    assert resp.status_code == 403, resp.text
    detail = resp.json()["detail"]
    expected_code = (
        dep.STANDING_WORK_REFUSED_CODE if turn_mode == "visitor" else dep.STANDING_WORK_TURN_RUNNING_CODE
    )
    assert detail["code"] == expected_code


def test_visitor_create_agent_github_template_with_schedules_refused_before_fork(world, monkeypatch):
    """Invariant: `github:` template declaring `schedules:` is refused BEFORE `_apply_fork_to_own`."""
    monkeypatch.setattr(agents_router, "create_agent_internal", crud.create_agent_internal)
    fork_called = []

    async def _fail_fork(*a, **kw):
        fork_called.append(True)
        raise AssertionError("must not fork github template when standing work is refused")

    class _ReadResult:
        metadata = {
            "schedules": [
                {"name": "gh-s", "cron": "0 9 * * *", "message": "run", "enabled": True}
            ]
        }
        reason = "ok"
        read_tier = "global"
        read_pat = "pat"
        preferred_reason = None
        attempts = []

    monkeypatch.setattr(
        crud,
        "_read_source_template",
        lambda *a, **kw: _async_val(_ReadResult()),
    )
    monkeypatch.setattr(crud, "_apply_fork_to_own", _fail_fork)

    resp = world.client.post(
        "/api/agents",
        headers=_headers(world, turn=world.visitor_id),
        json={
            "name": f"gh5225-{uuid.uuid4().hex[:6]}",
            "template": "github:org/repo",
            "fork_to_own": {"destination_repo": "me/fork"},
        },
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["code"] == dep.STANDING_WORK_REFUSED_CODE
    assert fork_called == []


async def _async_val(val):
    return val


@pytest.mark.parametrize("turn_mode", ["visitor", "no-header"])
def test_visitor_deploy_local_with_schedules_refused_before_side_effects(world, turn_mode):
    """Invariant (#5225 AC1): `POST /api/agents/deploy-local` with `schedules:` returns 403
    standing_work without touching containers or reaching create_agent_internal."""
    turn = world.visitor_id if turn_mode == "visitor" else None
    resp = world.client.post(
        "/api/agents/deploy-local",
        headers=_headers(world, turn=turn),
        json={"archive": world.archive_with_sched},
    )
    assert resp.status_code == 403, resp.text
    expected_code = (
        dep.STANDING_WORK_REFUSED_CODE if turn_mode == "visitor" else dep.STANDING_WORK_TURN_RUNNING_CODE
    )
    assert resp.json()["detail"]["code"] == expected_code


@pytest.mark.parametrize("strict", [False, True], ids=["best-effort", "strict"])
@pytest.mark.parametrize("source", ["manifest-schedules", "local-template-schedules"])
def test_visitor_system_deploy_with_schedules_refused_standing_work(world, monkeypatch, strict, source):
    """Invariant (#5225 AC1): `POST /api/systems/deploy` declaring schedules directly in YAML
    or via a `local:` member template is refused with 403 `standing_work_refused` BEFORE creating any agent."""
    created_calls = []

    async def _track_create(config, *a, **kw):
        created_calls.append(config.name)
        raise AssertionError("must not create any agent when system deploy is refused standing work")

    monkeypatch.setattr(system_service, "_default_create_agent_fn", lambda: _track_create)

    if source == "manifest-schedules":
        manifest = (
            "name: sys5225\n"
            "agents:\n"
            "  alpha:\n"
            "    template: local:no-sched\n"
            "  beta:\n"
            "    template: local:no-sched\n"
            "    schedules:\n"
            "      - name: nightly\n"
            "        cron: '0 2 * * *'\n"
            "        message: check\n"
        )
    else:
        manifest = (
            "name: sys5225\n"
            "agents:\n"
            "  alpha:\n"
            "    template: local:no-sched\n"
            "  beta:\n"
            "    template: local:with-sched\n"
        )

    resp = world.client.post(
        "/api/systems/deploy",
        headers=_headers(world, turn=world.visitor_id),
        json={"manifest": manifest, "strict": strict},
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["code"] == dep.STANDING_WORK_REFUSED_CODE
    assert created_calls == []


def test_visitor_system_deploy_github_template_with_schedules_returns_403_not_500(world, monkeypatch):
    """Invariant: a `github:` member template declaring schedules still surfaces 403 `standing_work_refused`
    even under default `strict=False` instead of collapsing into HTTP 500 `status='failed'`."""
    monkeypatch.setattr(system_service, "_default_create_agent_fn", lambda: crud.create_agent_internal)

    class _ReadResult:
        metadata = {
            "schedules": [{"name": "gh-s", "cron": "0 9 * * *", "message": "hi", "enabled": True}]
        }
        reason = "ok"
        read_tier = "global"
        read_pat = "pat"
        preferred_reason = None
        attempts = []

    monkeypatch.setattr(
        crud,
        "_read_source_template",
        lambda *a, **kw: _async_val(_ReadResult()),
    )

    manifest = (
        "name: sysgh5225\n"
        "agents:\n"
        "  worker:\n"
        "    template: github:org/repo\n"
    )
    resp = world.client.post(
        "/api/systems/deploy",
        headers=_headers(world, turn=world.visitor_id),
        json={"manifest": manifest, "strict": False},
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"]["code"] == dep.STANDING_WORK_REFUSED_CODE


def test_visitor_create_and_deploy_without_schedules_not_refused_standing_work(world, monkeypatch):
    """Invariant (#5225 AC2): when no schedules are declared (and `visitor_shell=True`), none of
    the three routes raise standing_work_refused."""
    # Ephemeral create even from a schedule-declaring template never materializes schedules.
    monkeypatch.setattr(agents_router, "create_agent_internal", crud.create_agent_internal)
    for body in (
        {"name": f"plain-{uuid.uuid4().hex[:6]}", "template": "local:no-sched"},
        {
            "name": f"ghost-{uuid.uuid4().hex[:6]}",
            "template": "local:with-sched",
            "ephemeral": {"ttl_seconds": 300, "max_executions": 2},
        },
    ):
        resp = world.client.post("/api/agents", headers=_headers(world, turn=world.visitor_id), json=body)
        if resp.status_code == 403:
            detail = resp.json().get("detail") or {}
            assert detail.get("code") not in (
                dep.STANDING_WORK_REFUSED_CODE,
                dep.STANDING_WORK_TURN_RUNNING_CODE,
            ), resp.text

    # Sentinel create fails with 500 (not 403) confirming deploy-local and systems/deploy pass standing work.
    async def _sentinel(config, *a, **kw):
        return SimpleNamespace(name=config.name, status="stopped")

    monkeypatch.setattr(agents_router, "create_agent_internal", _sentinel)
    resp_dl = world.client.post(
        "/api/agents/deploy-local",
        headers=_headers(world, turn=world.visitor_id),
        json={"archive": world.archive_no_sched},
    )
    assert resp_dl.status_code not in (400, 403), resp_dl.text

    monkeypatch.setattr(system_service, "_default_create_agent_fn", lambda: _sentinel)
    manifest = "name: plain-sys\nagents:\n  alpha:\n    template: local:no-sched\n"
    resp_sys = world.client.post(
        "/api/systems/deploy",
        headers=_headers(world, turn=world.visitor_id),
        json={"manifest": manifest},
    )
    assert resp_sys.status_code == 200, resp_sys.text


def test_enforce_standing_work_for_declared_schedules_allows_ephemeral(world, monkeypatch):
    """Invariant (#5225 AC2): ephemeral creates bypass the standing-work schedule gate even
    when the underlying template declares `schedules:`."""
    monkeypatch.setattr(agents_router, "create_agent_internal", crud.create_agent_internal)
    monkeypatch.setattr(crud, "_apply_ephemeral_pregates", lambda *a, **kw: None)
    resp_eph = world.client.post(
        "/api/agents",
        headers=_headers(world, turn=world.visitor_id),
        json={
            "name": f"eph-{uuid.uuid4().hex[:6]}",
            "template": "local:with-sched",
            "ephemeral": {"ttl_seconds": 300, "max_executions": 2},
        },
    )
    # Passes standing-work gate and reaches docker_client unavailable (503), never 403.
    assert resp_eph.status_code == 503, resp_eph.text

    # Without ephemeral, same template in the same visitor turn is refused (403 standing_work_refused).
    resp_dur = world.client.post(
        "/api/agents",
        headers=_headers(world, turn=world.visitor_id),
        json={"name": f"dur-{uuid.uuid4().hex[:6]}", "template": "local:with-sched"},
    )
    assert resp_dur.status_code == 403, resp_dur.text
    assert resp_dur.json()["detail"]["code"] == dep.STANDING_WORK_REFUSED_CODE


def test_owner_turn_with_schedules_passes_standing_work_gate(world, monkeypatch):
    """Invariant (#5225 AC1): owner session with `schedules:` passes standing-work gate on all 3 routes."""
    created_agents = []

    async def _ok_create(config, *a, **kw):
        created_agents.append(config.name)
        return SimpleNamespace(name=config.name, status="stopped")

    monkeypatch.setattr(agents_router, "create_agent_internal", crud.create_agent_internal)
    # 1) POST /api/agents hits docker-unavailable 503 (past the standing-work 403 gate).
    r1 = world.client.post(
        "/api/agents",
        headers=_headers(world, who="owner"),
        json={"name": f"own-{uuid.uuid4().hex[:6]}", "template": "local:with-sched"},
    )
    assert r1.status_code == 503, r1.text

    # 2) POST /api/agents/deploy-local and POST /api/systems/deploy pass cleanly for owner.
    monkeypatch.setattr(agents_router, "create_agent_internal", _ok_create)
    r2 = world.client.post(
        "/api/agents/deploy-local",
        headers=_headers(world, who="owner"),
        json={"archive": world.archive_with_sched},
    )
    assert r2.status_code != 403, r2.text

    monkeypatch.setattr(system_service, "_default_create_agent_fn", lambda: _ok_create)
    manifest = (
        "name: ownsys\n"
        "agents:\n"
        "  alpha:\n"
        "    template: local:with-sched\n"
        "    schedules:\n"
        "      - name: daily\n"
        "        cron: '0 9 * * *'\n"
        "        message: hi\n"
    )
    r3 = world.client.post(
        "/api/systems/deploy",
        headers=_headers(world, who="owner"),
        json={"manifest": manifest},
    )
    assert r3.status_code == 200, r3.text
    assert json.loads(r3.text)["status"] == "deployed"
