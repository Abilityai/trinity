"""trinity#4985: system apply writes a permission its source's owner cannot use.

An edge S -> T has an effect only while S's owner can open T (trinity#4577).
The Permissions tab and its API refuse a NEW such edge and keep a stored one,
flagged. Apply wrote edges through the db layer directly, so an admin applying
a manifest over members of two owners stored an edge with no effect and said
nothing. Apply now follows the same rule: a new edge whose owner bound fails is
a blocker naming both agents (the whole run is refused before any write, dry
run and real run alike), and a stored one the manifest declares is reported
with a warning.

The bound for a member apply will CREATE is predicted: the created agent is
owned by the caller, so an existing member's owner can open it only when that
owner is the caller or an admin.

Every case runs over the REAL `db` on a full schema (`db_backend`); Docker is
faked at its read seams only (`_ent695_world.py`).
"""
from __future__ import annotations

import asyncio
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

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `_ent695_world`

import _ent695_world as W  # noqa: E402
from database import db  # noqa: E402
from db_models import UserCreate  # noqa: E402
from models import User  # noqa: E402
from services import system_service  # noqa: E402

pytestmark = pytest.mark.unit

SYSTEM = W.SYSTEM
A, B = f"{SYSTEM}-a", f"{SYSTEM}-b"
EXPLICIT = (f"name: {SYSTEM}\nagents:\n  a:\n    template: local:plain\n"
            f"  b:\n    template: local:plain\npermissions:\n  explicit:\n    a: [b]\n")
MESH = (f"name: {SYSTEM}\nagents:\n  a:\n    template: local:plain\n"
        f"  b:\n    template: local:plain\npermissions:\n  preset: full-mesh\n")
DETAIL = (f"'{A}' -> '{B}': the owner of '{A}' has no access to '{B}', "
          f"so this permission would have no effect.")
REMEDY = f"Share '{B}' with the owner of '{A}', or remove this edge from the manifest."


@pytest.fixture
def world(db_backend, monkeypatch, tmp_path):  # noqa: F811
    w = W.make_world(monkeypatch, tmp_path)
    W.install_executor_seams(w, monkeypatch)
    W.install_seat_reader(monkeypatch)
    return w


def _plan(world, manifest_yaml, username=W.ADMIN):
    manifest = system_service.parse_manifest(manifest_yaml)
    system_service.validate_manifest(manifest)
    return system_service.resolve_apply_plan(manifest, world.snapshot(manifest_yaml, username))


def _owner_blockers(blockers):
    return [(b.code, b.member, b.detail, b.remedy, b.retryable)
            for b in blockers if b.code == "permission_owner_cannot_use"]


def _member(result, short):
    return next(m for m in result.members if m.short_name == short)


def test_b1_an_admin_dry_run_over_two_owners_is_refused_naming_both(world):
    world.seed_agent(A, owner=W.ALICE)
    world.seed_agent(B, owner=W.BOB)  # not shared with alice
    with W.Witness(world, world.templates_root) as w:
        dry = W.apply(world, EXPLICIT, username=W.ADMIN, dry_run=True)
    assert dry.status == "invalid"
    assert _owner_blockers(dry.blockers) == [
        ("permission_owner_cannot_use", A, DETAIL, REMEDY, False)]
    assert _member(dry, "a").verdict == "blocked"
    # A new edge is refused, never also reported as a stored one with no effect.
    assert [c.code for c in _member(dry, "a").changes if c.code == "permission_no_effect"] == []
    w.assert_no_fleet_write()
    assert db.get_permitted_agents(A) == []


def test_b2_a_member_to_create_is_owned_by_the_applier(world):
    """alice's `a` exists; the admin creates `b`, which alice cannot open."""
    world.seed_agent(A, owner=W.ALICE)
    plan = _plan(world, EXPLICIT)
    assert _owner_blockers(plan.blockers) == [
        ("permission_owner_cannot_use", A, DETAIL, REMEDY, False)]
    assert plan.members["b"].verdict == "create"


def test_b3_access_granted_the_edge_is_planned(world):
    world.seed_agent(A, owner=W.ALICE)
    world.seed_agent(B, owner=W.BOB)
    db.share_agent(B, W.BOB, f"{W.ALICE}@example.com")
    plan = _plan(world, EXPLICIT)
    assert _owner_blockers(plan.blockers) == []
    assert [(op.kind, op.args) for op in plan.members["a"].ops] == [("edge", {"target": B})]
    result = W.apply(world, EXPLICIT, username=W.ADMIN, dry_run=False)
    assert result.status == "applied", result.failed
    assert db.owner_can_use_edge(A, B) is True


def test_b4_a_stored_edge_with_no_effect_is_reported_not_refused(world):
    world.seed_agent(A, owner=W.ALICE)
    world.seed_agent(B, owner=W.BOB)
    db.add_agent_permission(A, B, W.ADMIN)
    result = W.apply(world, EXPLICIT, username=W.ADMIN, dry_run=False)
    assert result.status == "applied", result.failed
    assert _owner_blockers(result.blockers) == []
    a = _member(result, "a")
    assert a.verdict == "unchanged"
    (change,) = [c for c in a.changes if c.code == "permission_no_effect"]
    assert (change.field, change.action, change.current) == ("permissions", "report", [B])
    # A shared folder already mounted from B is not taken off A until A
    # restarts, so the report says so rather than claiming no effect at all.
    assert change.note == (
        f"stored, but the owner of '{A}' has no access to {B}, so it has no effect; "
        f"share them with the owner, or remove the permission; a shared folder already "
        f"mounted from {B} stays until '{A}' restarts")
    assert [x for x in result.warnings if A in x and B in x] == [
        f"'{A}' -> '{B}' is stored but has no effect: the owner of '{A}' has no access "
        f"to '{B}'. Share '{B}' with them, or remove the permission. A shared folder "
        f"already mounted from '{B}' stays until '{A}' restarts."]
    assert db.get_permitted_agents(A) == [B]  # kept, like the Permissions tab keeps it


def test_b5_a_non_admin_creating_a_fresh_mesh_is_unchanged(world):
    """Fresh install: every member is created by, and owned by, the caller."""
    result = W.apply(world, MESH, username=W.ALICE, dry_run=False)
    assert result.status == "applied", result.failed
    assert _owner_blockers(result.blockers) == []
    assert not [x for x in result.warnings if "no effect" in x]
    assert db.get_permitted_agents(A) == [B] and db.get_permitted_agents(B) == [A]
    assert db.owner_can_use_edge(A, B) and db.owner_can_use_edge(B, A)


def test_b5_a_non_admin_adding_a_member_to_her_own_is_unchanged(world):
    world.seed_agent(A, owner=W.ALICE)
    result = W.apply(world, MESH, username=W.ALICE, dry_run=False)
    assert result.status == "applied", result.failed
    assert _owner_blockers(result.blockers) == []
    assert db.get_permitted_agents(A) == [B] and db.get_permitted_agents(B) == [A]


def test_b6_an_admin_owned_source_can_open_anything(world):
    world.seed_agent(A, owner=W.ADMIN)
    world.seed_agent(B, owner=W.BOB)
    plan = _plan(world, EXPLICIT)
    assert _owner_blockers(plan.blockers) == []
    assert [op.kind for op in plan.members["a"].ops] == ["edge"]


def test_b7_the_real_run_is_refused_before_any_write(world):
    world.seed_agent(A, owner=W.ALICE)
    world.seed_agent(B, owner=W.BOB)
    with W.Witness(world, world.templates_root) as w:
        result = W.apply(world, EXPLICIT, username=W.ADMIN, dry_run=False)
    assert result.status == "refused"
    assert [b.code for b in result.blockers] == ["permission_owner_cannot_use"]
    w.assert_no_fleet_write()
    assert db.is_agent_permitted(A, B) is False


def test_b7_with_a_member_to_create_nothing_is_created(world):
    world.seed_agent(A, owner=W.ALICE)
    with W.Witness(world, world.templates_root) as w:
        result = W.apply(world, EXPLICIT, username=W.ADMIN, dry_run=False)
    assert result.status == "refused"
    w.assert_no_fleet_write()
    assert db.get_agent_owner(B) is None


def test_b8_an_unreadable_share_refuses_rather_than_writes(world, monkeypatch):
    world.seed_agent(A, owner=W.ALICE)
    world.seed_agent(B, owner=W.BOB)
    db.share_agent(B, W.BOB, f"{W.ALICE}@example.com")  # usable, if it could be read

    def boom(*a, **k):
        raise RuntimeError("db down")

    # A query beneath the owner-bound helper, not the helper itself.
    monkeypatch.setattr(db._agent_ops, "agents_shared_with_user", boom)
    with W.Witness(world, world.templates_root) as w:
        result = W.apply(world, EXPLICIT, username=W.ADMIN, dry_run=False)
    assert result.status == "refused"
    assert [b.code for b in result.blockers] == ["permission_owner_cannot_use"]
    w.assert_no_fleet_write()


def test_b10_a_member_whose_bound_was_not_read_is_not_judged(world, monkeypatch):
    """A member's `owner_usable` starts as None, "not read": the plan then
    judges none of its edges, rather than reading every target as unusable."""
    world.seed_agent(A, owner=W.ALICE)
    world.seed_agent(B, owner=W.BOB)  # alice cannot open B
    monkeypatch.setattr(system_service, "_read_owner_bound", lambda *a, **k: None)
    plan = _plan(world, EXPLICIT)
    assert _owner_blockers(plan.blockers) == []
    assert [(op.kind, op.args) for op in plan.members["a"].ops] == [("edge", {"target": B})]


def _codes(blockers):
    return [(b.code, b.member) for b in blockers]


def test_a_non_admin_applying_over_an_agent_she_cannot_manage_sees_only_that(world):
    """alice's `a`, bob's unshared `b`: the run is refused because alice
    cannot manage `b` — and nothing more. The owner bound is a fact about an
    agent the caller manages, so it says nothing about `b` here."""
    world.seed_agent(A, owner=W.ALICE)
    world.seed_agent(B, owner=W.BOB)
    plan = _plan(world, EXPLICIT, username=W.ALICE)
    assert _codes(plan.blockers) == [("member_name_unavailable", B)]


def test_a_target_that_is_not_an_agent_gets_no_owner_bound_claim(world):
    """`b` is a bare container with no ownership row: the run is refused as
    an unavailable name, with no sentence about who can open it."""
    world.seed_agent(A, owner=W.ALICE)
    world.docker.add(B)
    plan = _plan(world, EXPLICIT, username=W.ADMIN)
    assert _codes(plan.blockers) == [("member_name_unavailable", B)]


def test_a_managed_target_blocked_for_another_reason_is_still_judged(world):
    """bob's `b` has an ownership row but no container: the admin manages it,
    and it is refused as `member_container_missing`. It is still an agent the
    caller manages, so the edge `a -> b` is judged too — alice cannot open it."""
    world.seed_agent(A, owner=W.ALICE)
    world.seed_agent(B, owner=W.BOB, container=False)
    plan = _plan(world, EXPLICIT, username=W.ADMIN)
    assert sorted(_codes(plan.blockers)) == [
        ("member_container_missing", B), ("permission_owner_cannot_use", A)]


def _second_admin(world):
    db.create_user(UserCreate(username="admin2", role="admin", email="admin2@example.com"))
    row = db.get_user_by_username("admin2")
    world.users["admin2"] = User(id=row["id"], username="admin2", role="admin",
                                 email=row.get("email"))


@pytest.mark.parametrize("owner,caller", [
    (W.ADMIN, W.ADMIN),     # (i) the existing member is the caller's
    (W.ALICE, W.ALICE),     # (i) a non-admin caller's own member
    (W.ALICE, W.ADMIN),     # (ii) another non-admin's member
    ("admin2", W.ADMIN),    # (iii) another admin's member
])
def test_b9_the_prediction_is_what_the_bound_answers_after_the_create(world, owner, caller):
    """The snapshot predicts `owner_can_use_edge(existing, created)` for a
    member it will create; the oracle creates it through the same create seam
    apply uses, as the caller, and asks the db. The reverse edge (created ->
    existing) is never refused: its owner is the caller, who manages `a`."""
    if owner == "admin2":
        _second_admin(world)
    world.seed_agent(A, owner=owner)
    plan = _plan(world, MESH, username=caller)
    predicted_usable = not _owner_blockers(plan.blockers)
    assert [b.member for b in plan.blockers if b.code == "permission_owner_cannot_use"] in (
        [], [A])  # never the created member's edge back

    from models import AgentConfig
    asyncio.run(world.create(AgentConfig(name=B, template="local:plain"), world.user(caller)))
    assert db.owner_can_use_edge(A, B) is predicted_usable
    assert db.owner_can_use_edge(B, A) is True
