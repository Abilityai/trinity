"""Manifest `permissions.external`: edges from a member to agents outside the manifest.

A system member often has to call an agent that belongs to another system (an
ops agent watching several teams, say). `explicit:` and the presets can only
name members of the same manifest, so those edges were granted by hand and a
re-apply could not reproduce them. `permissions.external` declares them:
`{<member>: [<agent name outside the manifest>, ...]}`.

Pinned here:

* parse / validate: the shape, the source must be a deployed member, a target
  must be a valid agent name that is NOT a member of this manifest;
* authority: the caller needs what `POST /api/agents/{a}/permissions/{t}`
  needs — a person (never an agent key), who may manage the source and may
  access the target. A target that does not exist and one the caller cannot
  access get ONE uniform refusal (no existence oracle);
* apply: missing edges added (`external_permission_missing`), never removed,
  idempotent, an undeclared edge to a non-member is neither reported nor
  touched, a failed target read is retryable, a refusal writes nothing;
* deploy: the dry run shows the edges, a refusal is `invalid` / a 403 before
  any agent is created, a real run writes them after the intra-system matrix
  (which is a full replacement) and audits each one.
"""
from __future__ import annotations

import asyncio
import importlib
import sys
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
from fastapi import HTTPException  # noqa: E402
from database import db  # noqa: E402
from services import system_service  # noqa: E402

pytestmark = pytest.mark.unit

SYSTEM = W.SYSTEM
A, B = f"{SYSTEM}-a", f"{SYSTEM}-b"


def _manifest(*shorts, permissions: str = "", agent_extra: str = "") -> str:
    agents = "".join(f"  {s}:\n    template: local:plain\n{agent_extra}" for s in shorts)
    return f"name: {SYSTEM}\nagents:\n{agents}" + (f"permissions:\n{permissions}" if permissions else "")


EXT_A = "  external:\n    a: [outsider]\n"


# ===========================================================================
# Parse and validate (pure)
# ===========================================================================

class TestParseAndValidate:
    def _parsed(self, text):
        manifest = system_service.parse_manifest(text)
        system_service.validate_manifest(manifest)
        return manifest

    def test_external_is_parsed_beside_a_preset(self):
        m = self._parsed(_manifest("a", "b", permissions="  preset: full-mesh\n" + EXT_A))
        assert m.permissions.preset == "full-mesh"
        assert m.permissions.external == {"a": ["outsider"]}

    def test_external_is_parsed_beside_explicit_and_alone(self):
        m = self._parsed(_manifest("a", "b", permissions="  explicit:\n    a: [b]\n" + EXT_A))
        assert m.permissions.explicit == {"a": ["b"]} and m.permissions.external == {"a": ["outsider"]}
        alone = self._parsed(_manifest("a", permissions=EXT_A))
        assert alone.permissions.preset is None and alone.permissions.explicit is None
        assert alone.permissions.external == {"a": ["outsider"]}

    def test_duplicate_targets_collapse_first_occurrence_wins(self):
        m = self._parsed(_manifest("a", permissions="  external:\n    a: [z-ops, outsider, z-ops]\n"))
        assert m.permissions.external == {"a": ["z-ops", "outsider"]}

    @pytest.mark.parametrize("body", [
        "  external: [outsider]\n",
        "  external:\n    a: outsider\n",
        "  external:\n    a: [1]\n",
        "  external:\n    a: [[outsider]]\n",
    ])
    def test_a_wrong_shape_is_refused_by_name(self, body):
        with pytest.raises(ValueError, match="permissions.external must be a map"):
            system_service.parse_manifest(_manifest("a", permissions=body))

    def test_an_unknown_source_is_refused(self):
        with pytest.raises(ValueError, match="Unknown agent in permissions.external: ghost"):
            self._parsed(_manifest("a", permissions="  external:\n    ghost: [outsider]\n"))

    def test_a_declared_only_source_is_refused(self):
        text = (f"name: {SYSTEM}\nagents:\n  a:\n    template: local:plain\n"
                "  b:\n    template: local:plain\n    deploy: false\n"
                "permissions:\n  external:\n    b: [outsider]\n")
        with pytest.raises(ValueError, match="declared-only member 'b'"):
            self._parsed(text)

    @pytest.mark.parametrize("target", [A, B])
    def test_a_member_of_this_manifest_is_refused_as_a_target(self, target):
        with pytest.raises(ValueError, match="is a member of this manifest"):
            self._parsed(_manifest("a", "b", permissions=f"  external:\n    a: [{target}]\n"))

    def test_under_bare_naming_the_member_key_is_the_member_name(self):
        text = ("name: plat\nnaming: bare\nagents:\n  steward:\n    template: local:plain\n"
                "  helper:\n    template: local:plain\n"
                "permissions:\n  external:\n    steward: [helper]\n")
        with pytest.raises(ValueError, match="'helper' is a member of this manifest"):
            self._parsed(text)

    @pytest.mark.parametrize("target", ["Bad Name", "-lead", "a/b"])
    def test_an_invalid_agent_name_is_refused(self, target):
        with pytest.raises(ValueError, match="Invalid agent name in permissions.external"):
            self._parsed(_manifest("a", permissions=f"  external:\n    a: ['{target}']\n"))

    def test_resolve_external_edges_maps_sources_to_final_names(self):
        m = self._parsed(_manifest("a", "b", permissions="  external:\n    a: [x-one, x-two]\n    b: []\n"))
        edges = system_service.resolve_external_edges({"a": A, "b": B}, m.permissions)
        assert edges == [(A, "x-one"), (A, "x-two")]
        # A source missing from the map (a partial deploy) writes nothing.
        assert system_service.resolve_external_edges({"b": B}, m.permissions) == []
        assert system_service.resolve_external_edges({"a": A}, None) == []

    def test_the_apply_field_census_describes_external(self):
        _cls, why = system_service.APPLY_FIELD_CLASSIFICATION["SystemManifest.permissions"]
        assert "external" in why


# ===========================================================================
# Apply
# ===========================================================================

@pytest.fixture
def world(db_backend, monkeypatch, tmp_path):
    w = W.make_world(monkeypatch, tmp_path)
    w.audit = []

    async def log(**kw):
        w.audit.append(kw)

    audit_mod = importlib.import_module("services.platform_audit_service")
    monkeypatch.setattr(audit_mod.platform_audit_service, "log", log)
    W.install_executor_seams(w, monkeypatch)
    return w


def _apply(world, text, user=None, *, dry_run):
    return asyncio.run(system_service.apply_manifest(
        text, user or world.user(W.ALICE), None, dry_run=dry_run,
        create_agent_fn=world.create, start_agent_fn=world.docker.start))


def _member(res, name=A):
    return next(m for m in res.members if m.name == name)


def _codes(member):
    return [(c.field, c.action, c.code) for c in member.changes]


def _blockers(res):
    return [(b.code, b.member, b.retryable) for b in res.blockers]


def _agent_key(world, username=W.ALICE):
    return world.user(username).model_copy(update={"mcp_scope": "agent", "agent_name": A})


UNAVAILABLE = "Target agent '{t}' does not exist or is not accessible"


class TestApply:
    def test_dry_run_shows_the_edge_and_writes_nothing(self, world, tmp_path):
        world.seed_agent(A)
        world.seed_agent("outsider", tags=("other",))
        with W.Witness(world, tmp_path) as witness:
            res = _apply(world, _manifest("a", permissions=EXT_A), dry_run=True)
        witness.assert_no_fleet_write()
        assert res.status == "valid", _blockers(res)
        a = _member(res)
        assert ("permissions", "write", "external_permission_missing") in _codes(a)
        change = next(c for c in a.changes if c.code == "external_permission_missing")
        assert change.desired == ["outsider"] and change.current == []
        assert a.verdict == "update"

    def test_a_real_run_writes_the_edge_audits_it_and_a_rerun_is_unchanged(self, world):
        world.seed_agent(A)
        world.seed_agent("outsider", tags=("other",))
        res = _apply(world, _manifest("a", permissions=EXT_A), dry_run=False)
        assert res.status == "applied", res.failed
        assert db.get_permitted_agents(A) == ["outsider"]
        grants = [a for a in world.audit if a["event_action"] == "permission_grant"]
        assert [(g["target_id"], g["details"]["target_agent"]) for g in grants] == [(A, "outsider")]
        assert grants[0]["details"]["system"] == SYSTEM
        assert grants[0]["details"]["via"] == "system_manifest"

        again = _apply(world, _manifest("a", permissions=EXT_A), dry_run=True)
        assert again.status == "valid"
        assert _member(again).verdict == "unchanged"
        assert "external_permission_missing" not in [c.code for c in _member(again).changes]

    def test_a_created_member_gets_its_external_edge(self, world):
        """The executor drops an edge whose target was not created in the run;
        an external target is never created by the run, and must still land."""
        world.seed_agent("outsider", tags=("other",))
        res = _apply(world, _manifest("a", permissions=EXT_A), dry_run=False)
        assert res.status == "applied", res.failed
        assert db.get_permitted_agents(A) == ["outsider"]

    def test_never_removes_and_never_reports_an_undeclared_edge_to_a_non_member(self, world):
        world.seed_agent(A)
        world.seed_agent(B)
        world.seed_agent("outsider", tags=("other",))
        world.seed_agent("hand-granted", tags=("other",))
        db.add_agent_permission(A, "hand-granted", W.ALICE)
        text = _manifest("a", "b", permissions="  preset: none\n" + EXT_A)
        res = _apply(world, text, dry_run=False)
        assert res.status == "applied", res.failed
        assert db.get_permitted_agents(A) == ["hand-granted", "outsider"]
        assert not any("hand-granted" in str(c.current) + str(c.desired)
                       for c in _member(res).changes)

    def test_an_absent_target_and_an_inaccessible_one_get_one_uniform_refusal(self, world):
        world.seed_agent(A)
        world.seed_agent("bobs-agent", owner=W.BOB, tags=("other",))
        text = _manifest("a", permissions="  external:\n    a: [bobs-agent, no-such-agent]\n")
        res = _apply(world, text, dry_run=False)
        assert res.status == "refused"
        assert db.get_permitted_agents(A) == []
        found = [b for b in res.blockers if b.code == "external_permission_target_unavailable"]
        assert [(b.member, b.retryable) for b in found] == [(A, False), (A, False)]
        details = sorted(b.detail for b in found)
        assert details == sorted([UNAVAILABLE.format(t="bobs-agent"),
                                  UNAVAILABLE.format(t="no-such-agent")])

    def test_a_target_shared_with_the_caller_may_be_granted(self, world):
        world.seed_agent(A)
        world.seed_agent("bobs-agent", owner=W.BOB, tags=("other",))
        db.share_agent("bobs-agent", W.BOB, f"{W.ALICE}@example.com")
        res = _apply(world, _manifest("a", permissions="  external:\n    a: [bobs-agent]\n"),
                     dry_run=False)
        assert res.status == "applied", (_blockers(res), res.failed)
        assert db.get_permitted_agents(A) == ["bobs-agent"]

    def test_an_admin_may_grant_to_any_existing_agent_but_not_a_missing_one(self, world):
        world.seed_agent(A, owner=W.ADMIN)
        world.seed_agent("bobs-agent", owner=W.BOB, tags=("other",))
        ok = _apply(world, _manifest("a", permissions="  external:\n    a: [bobs-agent]\n"),
                    world.user(W.ADMIN), dry_run=True)
        assert ok.status == "valid", _blockers(ok)
        missing = _apply(world, _manifest("a", permissions="  external:\n    a: [no-such-agent]\n"),
                         world.user(W.ADMIN), dry_run=True)
        assert ("external_permission_target_unavailable", A, False) in _blockers(missing)

    def test_a_failed_target_read_is_retryable_never_absent(self, world, monkeypatch):
        world.seed_agent(A)
        world.seed_agent("outsider", tags=("other",))
        real = db.get_agent_owner

        def flaky(name):
            if name == "outsider":
                raise RuntimeError("db down")
            return real(name)

        monkeypatch.setattr(db, "get_agent_owner", flaky)
        res = _apply(world, _manifest("a", permissions=EXT_A), dry_run=True)
        assert ("member_reads_unavailable", A, True) in _blockers(res)

    def test_an_agent_key_is_refused_before_any_write(self, world):
        world.seed_agent(A)
        world.seed_agent("outsider", tags=("other",))
        snapshot = asyncio.run(system_service.read_apply_snapshot(
            system_service.parse_manifest(_manifest("a", permissions=EXT_A)), _agent_key(world)))
        codes = [b.code for b in snapshot.blockers]
        assert "external_permission_requires_person" in codes
        assert db.get_permitted_agents(A) == []


# ===========================================================================
# Deploy (create mode)
# ===========================================================================

def _deploy(world, text, user=None, *, dry_run=False):
    return asyncio.run(system_service.deploy_manifest(
        text, user or world.user(W.ALICE), None, dry_run=dry_run, create_agent_fn=world.create))


class TestDeploy:
    @pytest.fixture(autouse=True)
    def _started(self, monkeypatch):
        async def started(names):
            return {n: "started" for n in names}
        monkeypatch.setattr(system_service, "start_all_agents", started)

    def test_the_dry_run_shows_external_edges_in_the_topology(self, world):
        world.seed_agent("outsider", tags=("other",))
        res = _deploy(world, _manifest("a", "b", permissions="  explicit:\n    a: [b]\n" + EXT_A),
                      dry_run=True)
        assert res.status == "valid", res.failed
        assert res.permission_edges[A] == [B, "outsider"]

    def test_a_refused_target_makes_the_dry_run_invalid(self, world):
        world.seed_agent("bobs-agent", owner=W.BOB, tags=("other",))
        res = _deploy(world, _manifest("a", permissions="  external:\n    a: [bobs-agent]\n"),
                      dry_run=True)
        assert res.status == "invalid"
        (failure,) = res.failed
        assert (failure.name, failure.short_name, failure.status_code) == (A, "a", 403)
        assert UNAVAILABLE.format(t="bobs-agent") in failure.reason

    def test_a_refused_target_refuses_the_deploy_before_any_create(self, world):
        with pytest.raises(HTTPException) as exc:
            _deploy(world, _manifest("a", permissions="  external:\n    a: [no-such-agent]\n"))
        assert exc.value.status_code == 403
        assert exc.value.detail["code"] == "external_permission_refused"
        assert world.create_calls == []

    def test_an_agent_key_cannot_deploy_external_edges(self, world):
        world.seed_agent("outsider", tags=("other",))
        with pytest.raises(HTTPException) as exc:
            _deploy(world, _manifest("a", permissions=EXT_A), _agent_key(world))
        assert exc.value.status_code == 403
        assert world.create_calls == []

    def test_a_real_deploy_writes_external_edges_after_the_matrix(self, world):
        """`preset: none` clears every member (a full replacement); the
        external edge is written after it, so it survives."""
        world.seed_agent("outsider", tags=("other",))
        res = _deploy(world, _manifest("a", "b", permissions="  preset: none\n" + EXT_A))
        assert res.status == "deployed", (res.failed, res.warnings)
        assert db.get_permitted_agents(A) == ["outsider"]
        assert db.get_permitted_agents(B) == []
        assert res.permissions_configured == 1
        grants = [a for a in world.audit if a["event_action"] == "permission_grant"]
        assert [(g["target_id"], g["details"]["target_agent"]) for g in grants] == [(A, "outsider")]

    def test_a_manifest_without_external_deploys_as_before(self, world):
        res = _deploy(world, _manifest("a", "b", permissions="  preset: full-mesh\n"))
        assert res.status == "deployed"
        assert db.get_permitted_agents(A) == [B]
        assert not [a for a in world.audit if a["event_action"] == "permission_grant"]
