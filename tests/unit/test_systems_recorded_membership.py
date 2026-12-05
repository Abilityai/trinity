"""`GET /api/systems` lists a tag as a system only on recorded evidence.

#4129 listed a tag when some carrier was named `<tag>-*`. That reads a naming
convention as evidence, and the convention is everyone's: tag the agent
`warehouse-ops` with the role tag `warehouse` and the list showed a system
`warehouse` whose one member is that agent. No rule over names can tell that
phantom from a real prefixed system `warehouse` with the one member
`warehouse-ops`: the two look identical in the tag table. Only the deploy or
apply that created the real one knows.

So deploy and apply now record the system they wrote (`system_registry`, one row
per system name), and the list reads that record. The auto-created system view
and a `system_apply` audit row stay as evidence for systems recorded before
the registry existed; the carrier-name rule survives only as a narrowed legacy
fallback that needs at least two `<tag>-*` carriers. Recording also closes the
#4129 known gap: a bare system deployed with no system view and never applied
is listed, and it stays listed after audit retention prunes its apply row.

Every case runs the REAL route over the REAL `db` facade on a full schema
(`db_backend`, both backends). The only seam is the Docker-backed roster.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
_BACKEND_STR = str(_BACKEND)
while _BACKEND_STR in sys.path:
    sys.path.remove(_BACKEND_STR)
sys.path.insert(0, _BACKEND_STR)

from db_harness import db_backend  # noqa: E402,F401

pytest.importorskip("docker", reason="backend venv required (system_service chain)")

sys.path.insert(0, str(Path(__file__).resolve().parent))

import _ent695_world as W  # noqa: E402
from database import db  # noqa: E402
from models import AgentStatus  # noqa: E402
from services import system_service  # noqa: E402

SYSTEM = W.SYSTEM
T0 = datetime(2026, 10, 1, 9, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def world(db_backend, monkeypatch, tmp_path):
    return W.make_world(monkeypatch, tmp_path)


@pytest.fixture
def ew(world, monkeypatch):
    W.install_executor_seams(world, monkeypatch)
    return world


def _row(name: str) -> dict:
    return AgentStatus(name=name, status="running", port=2222, created=T0,
                       resources={}, template="local:plain").dict()


def _client(world, monkeypatch, names):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from routers import agents as agents_router
    from routers import systems

    rows = [_row(n) for n in names]
    monkeypatch.setattr(agents_router, "get_accessible_agents", lambda user: list(rows))
    app = FastAPI()
    app.include_router(systems.router)
    app.dependency_overrides[systems.get_current_user] = lambda: world.user(W.ALICE)
    return TestClient(app, raise_server_exceptions=False)


def _listed(client) -> dict:
    r = client.get("/api/systems")
    assert r.status_code == 200, r.text
    return {s["name"]: sorted(a["name"] for a in s["agents"]) for s in r.json()["systems"]}


def _deploy(ew, monkeypatch, manifest_yaml: str):
    async def _no_start(names):
        return {n: "started" for n in names}
    monkeypatch.setattr(system_service, "start_all_agents", _no_start)
    return asyncio.run(system_service.deploy_manifest(
        manifest_yaml, ew.user(W.ALICE), create_agent_fn=ew.create))


class TestTheReportedPhantom:

    def test_a_role_tag_equal_to_an_agent_name_prefix_is_not_a_system(self, world, monkeypatch):
        """The report: `warehouse-ops` tagged `warehouse` listed a system `warehouse`."""
        world.seed_agent("warehouse-ops", tags=("warehouse",))
        assert _listed(_client(world, monkeypatch, ["warehouse-ops"])) == {}

    def test_the_role_tag_does_not_hide_the_agents_real_system(self, ew, monkeypatch):
        W.apply(ew, f"name: {SYSTEM}\nagents:\n  ops:\n    template: local:plain\n", dry_run=False)
        db.add_agent_tag(f"{SYSTEM}-ops", "warehouse")
        ew.seed_agent("warehouse-ops", tags=("warehouse",))
        listed = _listed(_client(ew, monkeypatch, [f"{SYSTEM}-ops", "warehouse-ops"]))
        assert listed == {SYSTEM: [f"{SYSTEM}-ops"]}

    def test_a_deployed_system_of_the_same_shape_is_listed(self, ew, monkeypatch):
        """The real system the phantom imitates: deploy recorded it."""
        res = _deploy(ew, monkeypatch, "name: warehouse\nagents:\n  ops:\n    template: local:plain\n")
        assert res.agents_created == ["warehouse-ops"]
        listed = _listed(_client(ew, monkeypatch, ["warehouse-ops"]))
        assert listed == {"warehouse": ["warehouse-ops"]}


class TestDeployAndApplyRecord:

    def test_deploy_records_the_system(self, ew, monkeypatch):
        _deploy(ew, monkeypatch, f"name: {SYSTEM}\nagents:\n  api:\n    template: local:plain\n")
        assert db.get_recorded_systems([SYSTEM, "other"]) == {SYSTEM}

    def test_a_dry_run_records_nothing(self, ew):
        asyncio.run(system_service.deploy_manifest(
            f"name: {SYSTEM}\nagents:\n  api:\n    template: local:plain\n",
            ew.user(W.ALICE), dry_run=True))
        W.apply(ew, f"name: {SYSTEM}\nagents:\n  api:\n    template: local:plain\n", dry_run=True)
        assert db.get_recorded_systems([SYSTEM]) == set()

    def test_apply_records_the_system(self, ew):
        res = W.apply(ew, f"name: {SYSTEM}\nagents:\n  api:\n    template: local:plain\n", dry_run=False)
        assert res.status == "applied"
        assert db.get_recorded_systems([SYSTEM]) == {SYSTEM}

    def test_the_known_gap_a_bare_deploy_without_a_view_is_listed(self, ew, monkeypatch):
        """#4129's stated gap: no view, never applied, members named without the system."""
        _deploy(ew, monkeypatch, f"name: {SYSTEM}\nnaming: bare\nagents:\n"
                                 "  writer:\n    template: local:plain\n")
        assert db.get_audit_entries(target_type="system", target_id=SYSTEM) == []
        assert _listed(_client(ew, monkeypatch, ["writer"])) == {SYSTEM: ["writer"]}

    def test_the_record_outlives_audit_retention(self, ew, monkeypatch):
        """The other half of the gap: a bare system whose only evidence was its apply row."""
        W.apply(ew, f"name: {SYSTEM}\nnaming: bare\nagents:\n  writer:\n    template: local:plain\n",
                dry_run=False)
        monkeypatch.setattr(db, "get_audit_entries", lambda *a, **k: [])  # pruned
        assert _listed(_client(ew, monkeypatch, ["writer"])) == {SYSTEM: ["writer"]}

    def test_recording_twice_keeps_the_first_record(self, world):
        db.record_system(SYSTEM, naming="prefixed", recorded_by="alice", recorded_at="2026-10-01T09:00:00Z")
        db.record_system(SYSTEM, naming="bare", recorded_by="bob", recorded_at="2026-11-01T09:00:00Z")
        assert db.get_system_record(SYSTEM) == {
            "name": SYSTEM, "naming": "prefixed", "recorded_by": "alice",
            "recorded_at": "2026-10-01T09:00:00Z"}

    def test_a_failed_record_is_a_warning_never_a_failed_deploy(self, ew, monkeypatch):
        def boom(*_a, **_k):
            raise RuntimeError("database is locked")
        monkeypatch.setattr(db, "record_system", boom)
        res = _deploy(ew, monkeypatch, f"name: {SYSTEM}\nagents:\n  api:\n    template: local:plain\n")
        assert res.status == "deployed"
        assert any("could not be recorded" in w for w in res.warnings)

    def test_a_failed_record_is_a_warning_never_a_failed_apply(self, ew, monkeypatch):
        def boom(*_a, **_k):
            raise RuntimeError("database is locked")
        monkeypatch.setattr(db, "record_system", boom)
        res = W.apply(ew, f"name: {SYSTEM}\nagents:\n  api:\n    template: local:plain\n", dry_run=False)
        assert res.status == "applied"
        assert any("could not be recorded" in w for w in res.warnings)


class TestLegacyEvidence:
    """Systems deployed before the registry carry no record."""

    def test_two_prefixed_carriers_still_list_a_legacy_system(self, world, monkeypatch):
        for n in ("legacy-api", "legacy-web"):
            world.seed_agent(n, tags=("legacy",))
        assert _listed(_client(world, monkeypatch, ["legacy-api", "legacy-web"])) == {
            "legacy": ["legacy-api", "legacy-web"]}

    def test_one_prefixed_carrier_alone_is_not_evidence(self, world, monkeypatch):
        world.seed_agent("legacy-api", tags=("legacy",))
        assert _listed(_client(world, monkeypatch, ["legacy-api"])) == {}

    def test_an_auto_created_view_is_still_evidence(self, world, monkeypatch):
        from models import SystemViewConfig
        world.seed_agent("legacy-api", tags=("legacy",))
        assert system_service.create_system_view(
            "legacy", SystemViewConfig(name="legacy view"), None,
            str(db.get_user_by_username(W.ALICE)["id"]))
        assert _listed(_client(world, monkeypatch, ["legacy-api"])) == {"legacy": ["legacy-api"]}


def test_an_unreadable_registry_is_a_named_503_never_a_guess(world, monkeypatch):
    world.seed_agent("writer")

    def boom(*_a, **_k):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(db, "get_recorded_systems", boom)
    r = _client(world, monkeypatch, ["writer"]).get("/api/systems")
    assert r.status_code == 503, r.text
    assert "system records" in r.json()["detail"].lower()
