"""A deleted agent's name can be used again by whoever may manage it (#4889).

Rulings by trinity-pm, pinned here:
1. an owner or admin who deleted an agent can create / deploy / apply over its
   name; the old agent's record and history stay under their own (archive)
   identity, never merged into the new agent, and none of its volumes is
   reused; a name deleted by someone the caller cannot manage stays refused;
2. every refusal on a taken name says why and what to do;
3. a dry run never says valid when the real run would refuse;
4. a renamed agent's former name stays reserved (its volumes are a live
   agent's), and the refusal names the agent and the remedy.

The REAL `db` over a full schema (`db_harness`), the apply world of
trinity-enterprise#695, and a fake Docker volume store at the `docker_utils`
seams `name_claims` calls.
Related flow: docs/memory/feature-flows/agent-lifecycle.md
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

from db_harness import db_backend, run as _hrun  # noqa: E402,F401

docker = pytest.importorskip("docker", reason="backend venv required (system_service chain)")

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `_ent695_world`

import _ent695_world as W  # noqa: E402
from database import db  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from models import AgentConfig  # noqa: E402
from services import docker_utils, system_service  # noqa: E402
from services.agent_service import crud, name_claims  # noqa: E402

pytestmark = pytest.mark.unit

# The real public/shared probe, which the apply world replaces with its own
# fake; this file's FakeVolumes stands behind the real one instead.
_REAL_SIDE_VOLUMES_PRESENT = crud.side_volumes_present

SYSTEM = W.SYSTEM
NAME = f"{SYSTEM}-api"


class FakeVolumes:
    """Docker volumes at the `docker_utils` seams: name -> (labels, files)."""

    def __init__(self) -> None:
        self.vols: dict = {}
        self.attached: set = set()
        self.attached_unknown = False
        self.copy_error: Exception | None = None
        self.remove_error: Exception | None = None
        self.images: list = []

    def add(self, name: str, files=("CLAUDE.md",), platform="agent-workspace", base=None):
        base = base or name.split("-", 1)[1].rsplit("-", 1)[0]
        self.vols[name] = ({"trinity.platform": platform, "trinity.agent-name": base},
                           set(files))

    def _vol(self, name):
        from types import SimpleNamespace

        labels, _files = self.vols[name]
        return SimpleNamespace(name=name, attrs={"Labels": dict(labels)})

    async def volume_get(self, name):
        if name not in self.vols:
            raise docker.errors.NotFound(f"no volume {name}")
        return self._vol(name)

    async def volume_create(self, name, labels=None):
        # As the real Docker does: creating a name that exists returns the
        # existing volume, labels and contents unchanged, and never fails.
        if name not in self.vols:
            self.vols[name] = (dict(labels or {}), set())
        return self._vol(name)

    async def volume_remove(self, volume, force=False):
        if self.remove_error is not None:
            raise self.remove_error
        self.vols.pop(volume.name, None)

    async def containers_run(self, image, command=None, volumes=None, remove=False, **_k):
        self.images.append(image)
        if self.copy_error is not None:
            raise self.copy_error
        src = next(v for v, m in volumes.items() if m["bind"] == "/from")
        dst = next(v for v, m in volumes.items() if m["bind"] == "/to")
        self.vols[dst][1].update(self.vols[src][1])

    async def list_attached_volume_names(self):
        return None if self.attached_unknown else set(self.attached)

    def install(self, monkeypatch):
        for fn in ("volume_get", "volume_create", "volume_remove", "containers_run",
                   "list_attached_volume_names"):
            monkeypatch.setattr(docker_utils, fn, getattr(self, fn))


@pytest.fixture
def world(db_backend, monkeypatch, tmp_path):
    w = W.make_world(monkeypatch, tmp_path)
    w.volumes = FakeVolumes()
    w.volumes.install(monkeypatch)
    monkeypatch.setattr(crud, "side_volumes_present", _REAL_SIDE_VOLUMES_PRESENT)
    import fakeredis

    w.redis = fakeredis.FakeRedis()
    monkeypatch.setattr(name_claims, "_name_lock_client", lambda: w.redis, raising=False)
    import redis_breaker_util

    def _refresh(lock, *, retake_lapsed=False):  # the compare-and-expire script (no Lua here)
        if lock.held and w.redis.get(lock._key) == lock.token.encode():
            w.redis.expire(lock._key, lock._ttl)
            return redis_breaker_util.LeaseState.OWNED
        return redis_breaker_util.LeaseState.LOST

    monkeypatch.setattr(redis_breaker_util.SingleFlightLock, "refresh_if_owned", _refresh)
    return w


def _manifest(*shorts: str) -> str:
    agents = "\n".join(f"  {s}:\n    template: local:plain" for s in shorts)
    return f"name: {SYSTEM}\nagents:\n{agents}\n"


def _deleted(world, name=NAME, owner=W.ALICE, volumes=("workspace",)):
    """An agent `owner` created and then deleted: the row soft-deleted, the
    container gone, its volumes kept for recovery (#834)."""
    world.seed_agent(name, owner=owner, container=False)
    db.set_agent_tags(name, [SYSTEM, "keep-me"])
    for suffix in volumes:
        world.volumes.add(f"agent-{name}-{suffix}", platform=f"agent-{suffix}", base=name)
    assert db.delete_agent_ownership(name)


def _claim(world, username, name=NAME):
    return name_claims.classify_name(name, world.user(username))


def _blockers(snapshot):
    return [(b.code, b.member, b.detail, b.remedy) for b in snapshot.blockers]


# ===========================================================================
# The classifier (rulings 1 + 2)
# ===========================================================================

class TestClassifier:
    def test_the_owner_may_take_back_a_name_they_deleted(self, world):
        _deleted(world)
        claim = _claim(world, W.ALICE)
        assert claim.reusable and not claim.refused
        assert "you deleted on" in claim.reason

    def test_an_admin_may_take_back_anyones_deleted_name(self, world):
        _deleted(world, owner=W.BOB)
        assert _claim(world, W.ADMIN).reusable

    def test_someone_who_cannot_manage_it_gets_the_uniform_refusal(self, world):
        _deleted(world, owner=W.BOB)
        claim = _claim(world, W.ALICE)
        assert claim.refused
        assert claim.message.startswith(
            f"The agent name '{NAME}' is in use or reserved by an agent you cannot manage.")
        assert W.BOB not in claim.message  # never says whose

    def test_an_agent_key_never_moves_a_deleted_agent(self, world):
        _deleted(world)
        key = world.user(W.ALICE).model_copy(update={"agent_name": "some-agent", "mcp_scope": "agent"})
        assert name_claims.classify_name(NAME, key).refused

    def test_an_agent_key_hears_nothing_about_a_sibling_outside_its_reach(self, world):
        """ent#629: the key carries its owner's role, but a sibling it cannot
        reach is never named: the uniform sentence, not 'already exists'."""
        world.seed_agent(NAME, owner=W.ALICE)
        key = world.user(W.ALICE).model_copy(update={"agent_name": "some-agent", "mcp_scope": "agent"})
        claim = name_claims.classify_name(NAME, key)
        assert claim.refused and claim.code == "name_unavailable"
        assert "already exists" not in claim.message

    def test_an_agent_key_of_an_admin_never_hears_about_a_bare_container(self, world, monkeypatch):
        """ent#872: a container with no record is described to a PERSON who is
        an admin only; an admin owner's agent key gets the uniform sentence."""
        monkeypatch.setattr(crud, "get_agent_by_name", lambda n: object() if n == NAME else None)
        assert _claim(world, W.ADMIN).code == "name_held_by_container"
        key = world.user(W.ADMIN).model_copy(update={"agent_name": "some-agent", "mcp_scope": "agent"})
        claim = name_claims.classify_name(NAME, key)
        assert claim.code == "name_unavailable" and "container" not in claim.message

    def test_a_live_agent_the_caller_manages_says_so_and_names_the_remedy(self, world):
        world.seed_agent(NAME, owner=W.ALICE)
        claim = _claim(world, W.ALICE)
        assert claim.refused and claim.kind == "live"
        assert claim.message == (f"An agent named '{NAME}' already exists. "
                                 f"Pick a different name, or delete '{NAME}' first.")

    def test_a_renamed_agents_former_name_stays_reserved_and_says_where_it_went(self, world):
        world.seed_agent(f"{SYSTEM}-renamed", owner=W.ALICE)
        _hrun(f"UPDATE agent_ownership SET volume_base_name = '{NAME}' "
              f"WHERE agent_name = '{SYSTEM}-renamed'")
        claim = _claim(world, W.ALICE)
        assert claim.refused and claim.kind == "renamed"
        assert f"former name of agent '{SYSTEM}-renamed'" in claim.reason
        assert claim.remedy == (f"Pick a different name, or rename '{SYSTEM}-renamed' "
                                f"back to '{NAME}'.")

    def test_a_renamed_agent_the_caller_cannot_see_is_not_named(self, world):
        world.seed_agent(f"{SYSTEM}-renamed", owner=W.BOB)
        _hrun(f"UPDATE agent_ownership SET volume_base_name = '{NAME}' "
              f"WHERE agent_name = '{SYSTEM}-renamed'")
        claim = _claim(world, W.ALICE)
        assert claim.refused and "renamed" not in claim.message

    def test_a_mounted_volume_downgrades_the_reuse_to_a_refusal(self, world):
        _deleted(world, volumes=("workspace", "shared"))
        world.volumes.attached.add(f"agent-{NAME}-shared")
        claim = asyncio.run(name_claims.probe_reuse(_claim(world, W.ALICE)))
        assert claim.refused and f"agent-{NAME}-shared" in claim.reason
        assert "shared folder" in claim.remedy

    def test_docker_unreadable_is_never_free(self, world):
        _deleted(world)
        world.volumes.attached_unknown = True
        claim = asyncio.run(name_claims.probe_reuse(_claim(world, W.ALICE)))
        assert claim.refused and claim.remedy == "Retry in a moment."


# ===========================================================================
# Freeing the name (ruling 1): record kept apart, volumes not reused
# ===========================================================================

class TestFreeDeletedName:
    def test_the_deleted_agent_moves_to_an_archive_name_with_its_history_and_data(self, world):
        _deleted(world, volumes=("workspace", "public"))
        archive = asyncio.run(name_claims.free_deleted_name(
            _claim(world, W.ALICE), world.user(W.ALICE)))

        assert archive.startswith(f"{NAME}-deleted-")
        # The name is free again — every predicate create asks.
        assert not db.is_agent_name_reserved(NAME)
        assert not db.is_volume_base_reserved(NAME)
        assert _claim(world, W.ALICE).kind == "free"
        # The old agent is still a soft-deleted agent, under its own identity.
        holder = db.get_name_holder(archive)
        assert holder["deleted_at"] is not None and holder["volume_base_name"] is None
        assert set(db.get_agent_tags(archive)) == {SYSTEM, "keep-me"}
        assert not db.get_agent_tags(NAME)  # nothing left for a new agent to inherit
        # Its data now lives under the archive name; the originals are gone.
        assert world.volumes.vols[f"agent-{archive}-workspace"][1] == {"CLAUDE.md"}
        assert world.volumes.vols[f"agent-{archive}-workspace"][0]["trinity.agent-name"] == archive
        assert f"agent-{archive}-public" in world.volumes.vols
        assert not {f"agent-{NAME}-{s}" for s in ("workspace", "public", "shared")} & set(
            world.volumes.vols)
        # ...and it can still be recovered.
        assert db.recover_agent_ownership(archive)

    def test_the_copy_uses_the_helper_image_deploy_local_pins(self, world):
        from services.agent_service import deploy as deploy_mod

        _deleted(world, volumes=("workspace", "public"))
        asyncio.run(name_claims.free_deleted_name(_claim(world, W.ALICE), world.user(W.ALICE)))
        assert world.volumes.images == [deploy_mod._PREPOP_IMAGE] * 2
        assert ":" in deploy_mod._PREPOP_IMAGE and not deploy_mod._PREPOP_IMAGE.endswith(":latest")

    def test_a_second_request_for_the_same_name_waits_out_the_first(self, world):
        """One lock per name: while another request holds it, nothing is
        copied, moved or removed, and the refusal says retry."""
        _deleted(world)
        world.redis.set(f"agent:name_free:{NAME}", "other-request")
        before = dict(world.volumes.vols)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(name_claims.free_deleted_name(_claim(world, W.ALICE), world.user(W.ALICE)))
        assert exc.value.status_code == 409 and "being freed by another request" in exc.value.detail
        assert world.volumes.vols == before and world.volumes.images == []
        assert db.get_name_holder(NAME)["deleted_at"] is not None

    def test_no_lock_service_means_nothing_moves(self, world, monkeypatch):
        _deleted(world)
        monkeypatch.setattr(name_claims, "_name_lock_client", lambda: None)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(name_claims.free_deleted_name(_claim(world, W.ALICE), world.user(W.ALICE)))
        assert exc.value.status_code == 503 and "nothing was changed" in exc.value.detail
        assert world.volumes.images == [] and db.get_name_holder(NAME)["deleted_at"] is not None

    def test_the_later_of_two_requests_finds_the_name_already_free(self, world, monkeypatch):
        """Serialized, the second request re-reads under the lock: the first
        already moved the deleted agent, so there is nothing left to move and
        exactly one archive exists. The lock is released after each."""
        import redis_breaker_util

        def _release(lock):  # the compare-and-delete script (fakeredis has no Lua here)
            if lock.held and world.redis.get(lock._key) == lock.token.encode():
                world.redis.delete(lock._key)

        monkeypatch.setattr(redis_breaker_util.SingleFlightLock, "release_if_owned", _release)
        _deleted(world)
        stale = _claim(world, W.ALICE)
        first = asyncio.run(name_claims.free_deleted_name(stale, world.user(W.ALICE)))
        assert first and world.redis.get(f"agent:name_free:{NAME}") is None
        copies = list(world.volumes.images)
        assert asyncio.run(name_claims.free_deleted_name(stale, world.user(W.ALICE))) is None
        assert world.volumes.images == copies
        assert [r["agent_name"] for r in db.list_soft_deleted_agents()
                if r["agent_name"].startswith(f"{NAME}-deleted-")] == [first]

    def test_a_failed_copy_changes_nothing(self, world):
        _deleted(world, volumes=("workspace", "public"))
        before = dict(world.volumes.vols)
        world.volumes.copy_error = RuntimeError("disk full")
        with pytest.raises(HTTPException) as exc:
            asyncio.run(name_claims.free_deleted_name(
                _claim(world, W.ALICE), world.user(W.ALICE)))
        assert exc.value.status_code == 503 and "nothing was changed" in exc.value.detail
        assert world.volumes.vols.keys() == before.keys()  # partial copies removed
        assert db.get_name_holder(NAME)["deleted_at"] is not None  # row unmoved

    def test_an_original_that_cannot_be_removed_refuses_the_create(self, world):
        _deleted(world)
        world.volumes.remove_error = RuntimeError("in use")
        with pytest.raises(HTTPException) as exc:
            asyncio.run(name_claims.free_deleted_name(
                _claim(world, W.ALICE), world.user(W.ALICE)))
        assert exc.value.status_code == 503
        assert "data is kept under the archive" in exc.value.detail

    def test_an_existing_volume_under_the_archive_name_is_a_collision(self, world, monkeypatch):
        """Docker returns an existing volume on create, so a volume under the
        drawn archive name would be merged into, then deleted on cleanup. It
        is skipped instead: another name is drawn and the volume is untouched."""
        _deleted(world)
        taken, fresh = f"{NAME}-deleted-20261204-aaaa", f"{NAME}-deleted-20261204-bbbb"
        world.volumes.add(f"agent-{taken}-public", files=("someone-elses.md",), base=taken)
        before = world.volumes.vols[f"agent-{taken}-public"]
        draws = iter([taken, fresh])
        monkeypatch.setattr(name_claims, "_archive_name", lambda n: next(draws))
        archive = asyncio.run(name_claims.free_deleted_name(
            _claim(world, W.ALICE), world.user(W.ALICE)))
        assert archive == fresh
        assert world.volumes.vols[f"agent-{taken}-public"] == before
        assert f"agent-{taken}-workspace" not in world.volumes.vols

    def test_when_every_drawn_archive_name_collides_nothing_is_touched(self, world, monkeypatch):
        _deleted(world)
        taken = f"{NAME}-deleted-20261204-aaaa"
        world.volumes.add(f"agent-{taken}-workspace", files=("someone-elses.md",), base=taken)
        before = {k: (dict(v[0]), set(v[1])) for k, v in world.volumes.vols.items()}
        monkeypatch.setattr(name_claims, "_archive_name", lambda n: taken)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(name_claims.free_deleted_name(
                _claim(world, W.ALICE), world.user(W.ALICE)))
        assert exc.value.status_code == 503
        assert {k: (dict(v[0]), set(v[1])) for k, v in world.volumes.vols.items()} == before
        assert db.get_name_holder(NAME)["deleted_at"] is not None

    def test_a_copy_that_fails_never_removes_a_volume_it_did_not_create(self, world, monkeypatch):
        """A volume that appears under the archive name after the draw (a
        racing caller) is a collision at create time: the copy refuses, and
        the cleanup leaves it alone."""
        _deleted(world, volumes=("workspace", "public"))
        archive = f"{NAME}-deleted-20261204-cccc"
        monkeypatch.setattr(name_claims, "_archive_name", lambda n: archive)
        real_get = world.volumes.volume_get
        planted = {"done": False}

        async def racing_get(vol_name):
            if vol_name == f"agent-{archive}-public" and f"agent-{archive}-workspace" in world.volumes.vols \
                    and not planted["done"]:
                planted["done"] = True
                world.volumes.add(vol_name, files=("racer.md",), base=archive)
            return await real_get(vol_name)

        monkeypatch.setattr(docker_utils, "volume_get", racing_get)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(name_claims.free_deleted_name(
                _claim(world, W.ALICE), world.user(W.ALICE)))
        assert exc.value.status_code == 503 and "nothing was changed" in exc.value.detail
        assert world.volumes.vols[f"agent-{archive}-public"][1] == {"racer.md"}  # untouched
        assert f"agent-{archive}-workspace" not in world.volumes.vols  # ours, removed
        assert db.get_name_holder(NAME)["deleted_at"] is not None

    def test_a_live_agent_is_never_moved(self, world):
        world.seed_agent(NAME, owner=W.ALICE)
        assert db.move_deleted_agent_to(NAME, f"{NAME}-deleted-x") is False
        assert db.get_name_holder(NAME)["deleted_at"] is None

    def test_a_restore_that_commits_after_the_read_is_never_moved(self, world, monkeypatch):
        """The move reads the row, then writes it. A restore committing in
        between is replayed here: the read sees the row as it was (deleted),
        the table holds it as it now is (restored, live). The write must not
        move it."""
        import db.agents as agents_mod
        from types import SimpleNamespace

        world.seed_agent(NAME, owner=W.ALICE)  # restored: live, no pin
        real_engine = agents_mod.get_engine

        class _Begin:
            def __enter__(self):
                self._cm = real_engine().begin()
                conn = self._cm.__enter__()
                real_execute, first = conn.execute, [True]

                def execute(stmt, *a, **k):
                    if first[0]:  # the move's read, served from before the restore
                        first[0] = False
                        stale = SimpleNamespace(deleted_at="2026-12-01T00:00:00Z",
                                                volume_base_name=None)
                        return SimpleNamespace(first=lambda: stale)
                    return real_execute(stmt, *a, **k)

                conn.execute = execute
                return conn

            def __exit__(self, *exc):
                return self._cm.__exit__(*exc)

        monkeypatch.setattr(agents_mod, "get_engine", lambda: SimpleNamespace(begin=_Begin))
        assert db.move_deleted_agent_to(NAME, f"{NAME}-deleted-x") is False
        monkeypatch.setattr(agents_mod, "get_engine", real_engine)
        holder = db.get_name_holder(NAME)
        assert holder is not None and holder["deleted_at"] is None
        assert db.get_name_holder(f"{NAME}-deleted-x") is None

    def test_reports_to_tags_follow_the_deleted_agent(self, world):
        _deleted(world)
        world.seed_agent(f"{SYSTEM}-report", owner=W.ALICE, tags=(f"reports-to-{NAME}",))
        archive = asyncio.run(name_claims.free_deleted_name(
            _claim(world, W.ALICE), world.user(W.ALICE)))
        assert db.get_agent_tags(f"{SYSTEM}-report") == [f"reports-to-{archive}"]


class TestNameLockLease:
    """#4919: the per-name lock is a short lease renewed while the holder runs;
    a holder that lost it neither moves nor removes, and a dead holder's lease
    clears in a bounded time."""

    def _slow_copy(self, world, monkeypatch, seconds, during=None):
        real_run = world.volumes.containers_run

        async def slow_run(*a, **k):
            await asyncio.sleep(seconds)
            if during is not None:
                during()
            return await real_run(*a, **k)

        monkeypatch.setattr(docker_utils, "containers_run", slow_run)

    def test_a_copy_longer_than_the_ttl_keeps_the_name_locked(self, world, monkeypatch):
        monkeypatch.setattr(name_claims, "_NAME_LOCK_TTL_S", 1)
        monkeypatch.setattr(name_claims, "_NAME_LOCK_RENEW_S", 0.3, raising=False)
        self._slow_copy(world, monkeypatch, 2.5)
        _deleted(world)
        refused = []

        async def scenario():
            first = asyncio.create_task(name_claims.free_deleted_name(
                _claim(world, W.ALICE), world.user(W.ALICE)))
            for _ in range(4):  # 0.5 s .. 2.0 s into a 2.5 s copy, TTL 1 s
                await asyncio.sleep(0.5)
                try:
                    name_claims._acquire_name_lock(NAME)
                except HTTPException as e:
                    refused.append(e.status_code)
            return await first

        archive = asyncio.run(scenario())
        assert refused == [409, 409, 409, 409]
        assert archive and db.get_name_holder(NAME) is None

    def test_a_holder_that_lost_the_lock_neither_moves_nor_removes(self, world, monkeypatch):
        _deleted(world, volumes=("workspace", "public"))
        key = f"agent:name_free:{NAME}"
        self._slow_copy(world, monkeypatch, 0,
                        during=lambda: world.redis.set(key, "another-request"))
        before = dict(world.volumes.vols)
        moved = []
        real_move = db.move_deleted_agent_to
        monkeypatch.setattr(db, "move_deleted_agent_to",
                            lambda *a: moved.append(a) or real_move(*a))
        with pytest.raises(HTTPException) as exc:
            asyncio.run(name_claims.free_deleted_name(_claim(world, W.ALICE), world.user(W.ALICE)))
        assert exc.value.status_code == 503 and "nothing was changed" in exc.value.detail
        assert moved == []
        assert world.volumes.vols.keys() == before.keys()  # originals kept, copies removed
        assert db.get_name_holder(NAME)["deleted_at"] is not None
        assert world.redis.get(key) == b"another-request"  # never released another's lease

    def test_a_dead_holders_lock_expires_within_two_minutes(self, world):
        assert name_claims._NAME_LOCK_TTL_S <= 120
        assert name_claims._NAME_LOCK_RENEW_S <= name_claims._NAME_LOCK_TTL_S / 3
        name_claims._acquire_name_lock(NAME)  # a worker that dies without releasing
        assert 0 < world.redis.ttl(f"agent:name_free:{NAME}") <= 120


# ===========================================================================
# create_agent: the production wiring
# ===========================================================================

class _Stop(Exception):
    pass


def _create(world, monkeypatch, username, name=NAME):
    """Drive the real `create_agent_internal` until template resolution, which
    comes after the name gate and the move; stop there (no Docker build)."""
    async def _enforce(*_a, **_k):
        return None

    async def _resolve(*_a, **_k):
        raise _Stop()

    monkeypatch.setattr(crud.template_source_policy, "enforce", _enforce)
    monkeypatch.setattr(crud, "_resolve_template", _resolve)
    return asyncio.run(crud.create_agent_internal(
        AgentConfig(name=name, template="local:plain"), world.user(username), None))


class TestCreateWiring:
    def test_create_over_the_owners_deleted_name_moves_the_old_agent_first(self, world, monkeypatch):
        _deleted(world)
        with pytest.raises(_Stop):
            _create(world, monkeypatch, W.ALICE)
        assert not db.is_agent_name_reserved(NAME)
        assert any(h.startswith(f"{NAME}-deleted-") for h in
                   [r["agent_name"] for r in db.list_soft_deleted_agents()])

    def test_leftovers_of_a_failed_removal_block_the_name_for_everyone(self, world, monkeypatch):
        """The record moved, but the originals could not be removed: until
        they are gone, nobody — not the owner, not another user — creates an
        agent that would mount them, even though no row holds the name."""
        _deleted(world, volumes=("workspace", "public", "shared"))
        world.volumes.remove_error = RuntimeError("in use")
        with pytest.raises(HTTPException) as exc:
            asyncio.run(name_claims.free_deleted_name(_claim(world, W.ALICE), world.user(W.ALICE)))
        assert exc.value.status_code == 503
        world.volumes.remove_error = None
        assert _claim(world, W.BOB).kind == "free"  # no row holds it any more...
        monkeypatch.setattr(crud.docker_service, "get_docker_client", lambda: object())
        monkeypatch.setattr(crud, "volume_get", world.volumes.volume_get)
        for who in (W.BOB, W.ALICE):
            with pytest.raises(HTTPException) as exc:
                _create(world, monkeypatch, who)
            assert exc.value.status_code == 409, who
            assert f"agent-{NAME}-public" in exc.value.detail and f"agent-{NAME}-shared" in exc.value.detail
        # ...and once the leftovers are gone (the sweep), the name is usable.
        for s in ("workspace", "public", "shared"):
            world.volumes.vols.pop(f"agent-{NAME}-{s}")
        with pytest.raises(_Stop):
            _create(world, monkeypatch, W.BOB)

    def test_a_side_volume_probe_that_cannot_answer_refuses(self, world, monkeypatch):
        async def broken(_name):
            raise RuntimeError("daemon hiccup")

        monkeypatch.setattr(crud.docker_service, "get_docker_client", lambda: object())
        monkeypatch.setattr(crud, "volume_get", broken)
        with pytest.raises(HTTPException) as exc:
            _create(world, monkeypatch, W.ALICE)
        assert exc.value.status_code == 503 and "daemon hiccup" not in exc.value.detail

    def test_create_over_someone_elses_deleted_name_is_refused_unchanged(self, world, monkeypatch):
        _deleted(world, owner=W.BOB)
        with pytest.raises(HTTPException) as exc:
            _create(world, monkeypatch, W.ALICE)
        assert exc.value.status_code == 409
        assert "reserved by an agent you cannot manage" in exc.value.detail
        assert db.get_name_holder(NAME)["deleted_at"] is not None
        assert f"agent-{NAME}-workspace" in world.volumes.vols


# ===========================================================================
# Dry runs tell the truth (ruling 3)
# ===========================================================================

def _deploy_preview(world, username=W.ALICE):
    return asyncio.run(system_service.deploy_manifest(
        _manifest("api"), world.user(username), dry_run=True))


class TestDryRuns:
    def test_deploy_preview_of_a_torn_down_system_says_it_reuses_the_name(self, world):
        _deleted(world)
        res = _deploy_preview(world)
        assert res.status == "valid", res.failed
        assert any(NAME in w and "you deleted on" in w for w in res.warnings)

    def test_deploy_preview_never_says_valid_for_a_name_the_run_refuses(self, world):
        _deleted(world, owner=W.BOB)
        res = _deploy_preview(world)
        assert res.status == "invalid"
        assert [f.name for f in res.failed] == [NAME]
        assert res.failed[0].status_code == 409

    def test_deploy_preview_refuses_a_renamed_agents_former_name(self, world):
        world.seed_agent(f"{SYSTEM}-renamed", owner=W.ALICE)
        _hrun(f"UPDATE agent_ownership SET volume_base_name = '{NAME}' "
              f"WHERE agent_name = '{SYSTEM}-renamed'")
        res = _deploy_preview(world)
        assert res.status == "invalid"
        assert "former name of agent" in res.failed[0].reason

    def test_4918_deploy_preview_refuses_a_leftover_workspace_volume(self, world):
        """#4918: a free name with a leftover `agent-<name>-workspace` (#1667):
        create answers 409, so the preview is `invalid` with the same text."""
        world.docker.volumes.add(f"agent-{NAME}-workspace")
        res = _deploy_preview(world)
        assert res.status == "invalid"
        (failed,) = res.failed
        assert (failed.name, failed.status_code) == (NAME, 409)
        assert failed.reason == crud.leftover_workspace_volume_detail(NAME)

    def test_4918_deploy_preview_refuses_a_leftover_shared_volume_as_create_does(
            self, world, monkeypatch):
        world.volumes.add(f"agent-{NAME}-shared", platform="agent-shared", base=NAME)
        monkeypatch.setattr(crud.docker_service, "get_docker_client", lambda: object())
        monkeypatch.setattr(crud, "volume_get", world.volumes.volume_get)
        res = _deploy_preview(world)
        assert res.status == "invalid"
        (failed,) = res.failed
        assert (failed.name, failed.status_code) == (NAME, 409)
        with pytest.raises(HTTPException) as exc:
            _create(world, monkeypatch, W.ALICE)
        assert (exc.value.status_code, exc.value.detail) == (409, failed.reason)

    def test_4918_deploy_preview_never_reads_an_unanswered_probe_as_free(self, world, monkeypatch):
        async def broken(_name):
            raise RuntimeError("daemon hiccup")

        monkeypatch.setattr(crud.docker_service, "get_docker_client", lambda: object())
        monkeypatch.setattr(crud, "volume_get", broken)
        res = _deploy_preview(world)
        assert res.status == "invalid"
        assert [(f.name, f.status_code) for f in res.failed] == [(NAME, 503)]

    def test_4918_deploy_preview_does_not_probe_a_reused_deleted_name(self, world):
        """A reused deleted name's volumes are the deleted agent's, moved to
        its archive name before create probes — never a leftover."""
        _deleted(world)
        res = _deploy_preview(world)
        assert res.status == "valid", res.failed
        assert NAME not in world.docker.volume_probes

    def test_apply_plans_a_create_over_the_owners_deleted_name(self, world):
        _deleted(world)
        snap = world.snapshot(_manifest("api"))
        assert _blockers(snap) == []
        assert snap.members["api"].status == "absent"
        assert snap.members["api"].name_notice and "you deleted on" in snap.members["api"].name_notice
        # The deleted agent's own volume is not mistaken for a leftover (#1667).
        assert NAME not in world.docker.volume_probes

    def test_apply_dry_run_carries_the_notice_and_says_valid(self, world):
        _deleted(world)
        res = asyncio.run(system_service.apply_manifest(
            _manifest("api"), world.user(W.ALICE), dry_run=True))
        assert res.status == "valid", res.blockers
        assert any("you deleted on" in w for w in res.warnings)

    def test_apply_refuses_a_mounted_deleted_volume_with_the_reason(self, world):
        _deleted(world, volumes=("workspace", "shared"))
        world.volumes.attached.add(f"agent-{NAME}-shared")
        snap = world.snapshot(_manifest("api"))
        ((code, member, detail, remedy),) = _blockers(snap)
        assert (code, member) == ("member_name_unavailable", NAME)
        assert "still mounted" in detail and "shared folder" in remedy

    def test_apply_refuses_a_leftover_shared_volume_as_create_does(self, world, monkeypatch):
        """A free name whose `agent-<name>-shared` is left over (a failed
        removal after the move): create answers 409, so the plan is blocked
        with the same text, never `create`."""
        world.volumes.add(f"agent-{NAME}-shared", platform="agent-shared", base=NAME)
        monkeypatch.setattr(crud.docker_service, "get_docker_client", lambda: object())
        monkeypatch.setattr(crud, "volume_get", world.volumes.volume_get)
        snap = world.snapshot(_manifest("api"))
        ((code, member, detail, remedy),) = _blockers(snap)
        assert (code, member) == ("member_data_volume_leftover", NAME)
        assert f"docker volume rm agent-{NAME}-shared" in remedy
        with pytest.raises(HTTPException) as exc:
            _create(world, monkeypatch, W.BOB)
        assert (exc.value.status_code, exc.value.detail) == (409, detail)

    def test_apply_never_reads_an_unanswered_side_probe_as_free(self, world, monkeypatch):
        async def broken(_name):
            raise RuntimeError("daemon hiccup")

        monkeypatch.setattr(crud.docker_service, "get_docker_client", lambda: object())
        monkeypatch.setattr(crud, "volume_get", broken)
        snap = world.snapshot(_manifest("api"))
        assert [b[0] for b in _blockers(snap)] == ["member_reads_unavailable"]

    def test_apply_names_a_renamed_agent_the_caller_can_see(self, world):
        world.seed_agent(f"{SYSTEM}-renamed", owner=W.ALICE)
        _hrun(f"UPDATE agent_ownership SET volume_base_name = '{NAME}' "
              f"WHERE agent_name = '{SYSTEM}-renamed'")
        snap = world.snapshot(_manifest("api"))
        ((code, _m, detail, remedy),) = _blockers(snap)
        assert code == "member_name_unavailable"
        assert f"'{SYSTEM}-renamed'" in detail and "rename" in remedy


# ===========================================================================
# deploy-local over a deleted name: settled before the workspace is touched
# ===========================================================================

def _deploy_local(world, monkeypatch, tmp_path, username=W.ALICE, name=NAME):
    """Drive the real `deploy_local_agent_logic` with the deleted name as the
    next version. The workspace step does what the real one does to a volume
    store (#2060: an unattached volume under the name is removed, then the
    template is written); `create_agent_fn` reports what it found."""
    import base64
    import io
    import tarfile
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from models import AgentStatus
    from services.agent_service import deploy as deploy_mod

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for arc, text in ((f"{name}/template.yaml", f"name: {name}\ntype: business-assistant\n"
                           "resources:\n  cpu: '2'\n  memory: 4g\n"),
                          (f"{name}/CLAUDE.md", "# agent\n")):
            data = text.encode()
            info = tarfile.TarInfo(arc)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    body = SimpleNamespace(archive=base64.b64encode(buf.getvalue()).decode(), name=name,
                           credentials=None, require_manifest=False)

    vols = world.volumes

    def _prepopulate(version, _dir):
        ws = f"agent-{version}-workspace"
        if ws in vols.vols:
            assert ws not in vols.attached
            del vols.vols[ws]
        vols.add(ws, files=("TEMPLATE.md",), base=version)

    monkeypatch.setattr(deploy_mod, "DEPLOYED_TEMPLATES_DIR_IN_BACKEND", str(tmp_path / "dt"))
    monkeypatch.setattr(deploy_mod, "get_agents_by_prefix", lambda *a: [])
    monkeypatch.setattr(deploy_mod, "get_latest_version", lambda *a: None)
    monkeypatch.setattr(deploy_mod, "get_next_version_name", lambda n: n)  # no container
    monkeypatch.setattr(deploy_mod, "get_agent_quota_for_role", lambda r: 0)
    monkeypatch.setattr(deploy_mod, "collect_mcp_credential_warnings", lambda p: [])
    monkeypatch.setattr(deploy_mod, "_prepopulate_workspace_from_template", _prepopulate)
    # The per-name deploy lock goes to this test's own Redis. The process-wide
    # client is shared across the suite, so a lock left there by another test
    # answers 409 DEPLOY_IN_PROGRESS here depending on run order.
    monkeypatch.setattr(deploy_mod, "_deploy_lock_client", lambda: world.redis)

    seen = {}

    async def create_fn(config, user, *_a, **_k):
        # The real create's own name gate, at the moment create runs.
        seen["claim"] = name_claims.classify_name(config.name, user).kind
        return AgentStatus(name=config.name, type="business-assistant", status="running",
                           port=2222, created=datetime(2026, 12, 4, tzinfo=timezone.utc),
                           resources={"cpu": "2", "memory": "4g"})

    res = asyncio.run(deploy_mod.deploy_local_agent_logic(
        body, world.user(username), SimpleNamespace(), create_fn))
    return res, seen


class TestDeployLocal:
    def test_deploy_over_the_owners_deleted_name_keeps_the_old_workspace(
            self, world, monkeypatch, tmp_path):
        _deleted(world)
        world.volumes.vols[f"agent-{NAME}-workspace"][1].add("old-work.md")
        res, seen = _deploy_local(world, monkeypatch, tmp_path)

        assert res.status == "success" and seen["claim"] == "free"
        (archive,) = [r["agent_name"] for r in db.list_soft_deleted_agents()
                      if r["agent_name"].startswith(f"{NAME}-deleted-")]
        # The deleted agent's REAL data went to the archive, not the template...
        assert world.volumes.vols[f"agent-{archive}-workspace"][1] == {"CLAUDE.md", "old-work.md"}
        # ...and the new agent got the template, not an emptied volume.
        assert world.volumes.vols[f"agent-{NAME}-workspace"][1] == {"TEMPLATE.md"}

    def test_deploy_over_someone_elses_deleted_name_refuses_before_touching_the_volume(
            self, world, monkeypatch, tmp_path):
        _deleted(world, owner=W.BOB)
        world.volumes.vols[f"agent-{NAME}-workspace"][1].add("bobs-work.md")
        with pytest.raises(HTTPException) as exc:
            _deploy_local(world, monkeypatch, tmp_path)
        assert exc.value.status_code == 409
        assert "reserved by an agent you cannot manage" in exc.value.detail
        assert world.volumes.vols[f"agent-{NAME}-workspace"][1] == {"CLAUDE.md", "bobs-work.md"}
        assert db.get_name_holder(NAME)["deleted_at"] is not None


# ===========================================================================
# Purge acts on the agent's identity, never on whoever holds its name now
# ===========================================================================

class TestPurgeIdentity:
    def _race(self, world, monkeypatch):
        """Purge NAME; right after it captures the agent's identity (at its
        audit write), the deleted agent is moved to an archive name and a NEW
        agent takes NAME — the window a reused name opens."""
        from services import docker_service, platform_audit_service as pas
        from services.agent_service import purge as purge_mod

        removed = []

        async def _log(**_k):
            assert db.move_deleted_agent_to(NAME, f"{NAME}-deleted-x")
            world.seed_agent(NAME, owner=W.BOB)
            return "audit-1"

        async def _remove(container, force=False):
            removed.append(container)

        async def _noop(*_a, **_k):
            return None

        monkeypatch.setattr(pas.platform_audit_service, "log", _log)
        monkeypatch.setattr(docker_service, "get_agent_container",
                            lambda n: f"container:{n}")
        monkeypatch.setattr(docker_utils, "container_remove", _remove)
        monkeypatch.setattr(docker_utils, "container_stop", _noop)
        monkeypatch.setattr(docker_utils, "remove_agent_volumes", _noop)
        return asyncio.run(purge_mod.purge_agent_now(NAME, actor=None)), removed

    def test_a_purge_never_removes_a_new_agent_that_took_the_name(self, world, monkeypatch):
        _deleted(world)
        res, removed = self._race(world, monkeypatch)
        assert res.purged is False
        holder = db.get_name_holder(NAME)
        assert holder is not None and holder["deleted_at"] is None  # the new agent lives
        assert holder["owner_username"] == W.BOB
        assert removed == []  # its container was not touched
        assert db.get_name_holder(f"{NAME}-deleted-x") is not None  # the archive is kept too

    def test_a_purge_with_no_race_still_purges_the_agent(self, world, monkeypatch):
        from services import platform_audit_service as pas
        from services.agent_service import purge as purge_mod

        async def _log(**_k):
            return "audit-2"

        async def _noop(*_a, **_k):
            return 0

        _deleted(world)
        monkeypatch.setattr(pas.platform_audit_service, "log", _log)
        monkeypatch.setattr(docker_utils, "remove_agent_volumes", _noop)
        res = asyncio.run(purge_mod.purge_agent_now(NAME, actor=None))
        assert res.purged is True and db.get_name_holder(NAME) is None
