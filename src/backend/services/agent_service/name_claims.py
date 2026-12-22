"""Who holds an agent name, and taking back a deleted agent's name (#4889).

One classifier answers "can this caller create an agent called X?" for every
path that creates one — `create_agent`, `deploy_system` (and its dry run) and
`apply_system`'s plan — so a preview can never say `valid` where the real run
refuses (ruling 3), and every refusal says why in one sentence and what to do
(ruling 2).

A soft-deleted agent (#834) keeps its name: its row, every agent-keyed child
row and its Docker volumes `agent-<name>-{workspace,public,shared}` stay for
the retention window so it can be recovered. A person who may manage it (its
owner, or an admin) can take the name back (ruling 1): `free_deleted_name`
moves the deleted agent to an archive name first — volumes copied, record and
history re-keyed in one transaction, original volumes removed — so the new
agent inherits none of it and the old one stays recoverable under the archive
name. Every intermediate state keeps the data in at least one owned place.

A renamed agent's FORMER name stays reserved (ruling 4): its home volume still
carries that name and is mounted by a live agent, which cannot be moved safely
inside someone else's create. The refusal says so and names the remedies.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

import docker
from fastapi import HTTPException

from dependencies import agent_may_reach, is_fleet_admin, is_person_principal
from models import User

logger = logging.getLogger(__name__)

# The archive name is `<name>-deleted-<yyyymmdd>-<hex4>`, kept inside the
# length the rest of the platform accepts for an agent name.
_ARCHIVE_INFIX = "-deleted-"
_MAX_NAME = 63
_VOLUME_SUFFIXES = ("workspace", "public", "shared")


@dataclass
class NameClaim:
    """What holds `name`, from this caller's point of view.

    `kind`: free | live | container_only | deleted | renamed.
    `reusable`: True only for a deleted agent this caller may move out of the
    way (`free_deleted_name`). `reason` + `remedy` are the refusal (or, when
    reusable, the notice) — one sentence each.
    """

    name: str
    kind: str
    code: str = ""
    reason: str = ""
    remedy: str = ""
    reusable: bool = False

    @property
    def taken(self) -> bool:
        return self.kind != "free"

    @property
    def refused(self) -> bool:
        return self.taken and not self.reusable

    @property
    def message(self) -> str:
        return f"{self.reason} {self.remedy}".strip()

    def http_error(self) -> HTTPException:
        # A string detail, as the create path's 409s have always been: every
        # reader (the deploy report's `_failure_reason`, the MCP tools, the UI)
        # shows it as is.
        return HTTPException(status_code=409, detail=self.message)


# The one sentence for a name held by something the caller may not manage
# (ent#695's uniform refusal): it never says whose it is, whether it is live,
# deleted or a former name — that would turn the refusal into an enumeration
# oracle over other people's agents.
UNAVAILABLE_REASON = "The agent name '{name}' is in use or reserved by an agent you cannot manage."
UNAVAILABLE_REMEDY = "Pick a different name, or have the agent's owner or an admin use it."


def _unavailable(name: str) -> "NameClaim":
    return NameClaim(name, "unavailable", code="name_unavailable",
                     reason=UNAVAILABLE_REASON.format(name=name),
                     remedy=UNAVAILABLE_REMEDY)


def _may_manage_deleted(user: User, holder: dict) -> bool:
    """A PERSON (never an agent key, a connector or a portal delegate — moving
    another agent's record is a person's decision) who owns the deleted agent
    or is a fleet admin."""
    if not is_person_principal(user):
        return False
    if is_fleet_admin(user):
        return True
    return holder.get("owner_id") is not None and holder.get("owner_id") == getattr(user, "id", None)


def _date(ts: Optional[str]) -> str:
    return (ts or "")[:10] or "an unknown date"


def _deleted_by(name: str) -> Optional[str]:
    """Who ran the delete, from the audit log (best effort)."""
    try:
        for entry in db.get_audit_entries(
            event_type="agent_lifecycle", target_type="agent", target_id=name, limit=20
        ) or []:
            if entry.get("event_action") == "delete":
                return entry.get("actor_email") or entry.get("actor_id")
    except Exception as e:  # noqa: BLE001 — the sentence degrades, the answer does not
        logger.debug("[#4889] could not read delete audit for %s: %s", name, e)
    return None


class _CrudDb:
    """`db`, read through the create module's binding at each use — the same
    object in production, and the one a test that stubs `crud.db` stubs, so the
    classifier and the create path it gates can never read different stores."""

    def __getattr__(self, attr):
        from services.agent_service import crud

        return getattr(crud.db, attr)


db = _CrudDb()


def _container_exists(name: str) -> bool:
    # Through the create module's own binding, so the classifier and the create
    # path ask the one lookup (and a test that stubs it stubs both).
    from services.agent_service import crud

    return bool(crud.get_agent_by_name(name))


async def _attached_volumes(name: str) -> Optional[set]:
    """The `agent-<name>-*` volumes some container still mounts. None when
    Docker cannot answer (the caller refuses: unknown is never "free")."""
    from services.docker_utils import list_attached_volume_names

    attached = await list_attached_volume_names()
    if attached is None:
        return None
    return {f"agent-{name}-{s}" for s in _VOLUME_SUFFIXES} & set(attached)


def _deleted_claim(name: str, holder: dict, user: User) -> NameClaim:
    when = _date(holder.get("deleted_at"))
    if not _may_manage_deleted(user, holder):
        return _unavailable(name)
    who = _deleted_by(name) or holder.get("owner_username")
    by = f" by {who}" if who else ""
    if holder.get("is_system") or holder.get("is_ephemeral"):
        kind = "a system agent" if holder.get("is_system") else "an ephemeral agent"
        return NameClaim(
            name, "deleted", code="name_held_by_deleted_agent",
            reason=f"The name '{name}' belongs to {kind} deleted on {when}{by}, which is never moved.",
            remedy="Pick a different name.",
        )
    return NameClaim(
        name, "deleted", code="name_reused_from_deleted_agent", reusable=True,
        reason=f"The name '{name}' belonged to an agent you deleted on {when}{by}.",
        remedy=("That agent is kept, with its history and data, under an archive name "
                "and the name is reused for the new agent."),
    )


def classify_name(name: str, user: User, *, ephemeral: bool = False) -> NameClaim:
    """What holds `name` for this caller — THE predicate every create path
    shares (#4889). Pure DB/container reads; `probe_reuse` adds the volume
    probe a reusable answer still needs. `ephemeral`: a ghost name is
    server-suffixed and volume-less — no volume-base read, never a reuse."""
    # The cheap keyed predicates the create path has always asked (#834,
    # #1664, #1790's `agent_name_is_taken`): when none matches, the name is
    # free and nothing below runs.
    container = _container_exists(name)
    live_owner = db.get_agent_owner(name)
    reserved = db.is_agent_name_reserved(name)
    if ephemeral:
        if container or live_owner or reserved:
            return NameClaim(name, "live", code="name_in_use",
                             reason=f"An agent named '{name}' already exists.",
                             remedy="Pick a different name.")
        return NameClaim(name, "free")
    if not (container or live_owner or reserved or db.is_volume_base_reserved(name)):
        return NameClaim(name, "free")

    holder = db.get_name_holder(name) if (reserved or live_owner) else None
    if live_owner and (holder is None or holder.get("deleted_at") is not None):
        holder = {"deleted_at": None}
    if holder is not None and holder.get("deleted_at") is None:
        try:
            # ent#629: an agent key carries its owner's role; it may only
            # hear about an agent inside its own reach.
            manage = agent_may_reach(user, name, manage=True) and bool(
                db.can_user_share_agent(user.username, name))
        except Exception:  # noqa: BLE001
            manage = False
        if not manage:
            return _unavailable(name)
        return NameClaim(
            name, "live", code="name_in_use",
            reason=f"An agent named '{name}' already exists.",
            remedy=f"Pick a different name, or delete '{name}' first.",
        )
    if holder is not None:
        claim = _deleted_claim(name, holder, user)
        if claim.reusable and container:
            return NameClaim(
                name, "container_only", code="name_held_by_container",
                reason=f"A container named '{name}' still exists beside the deleted agent's record.",
                remedy="Pick a different name, or have an admin remove the container first.",
            )
        return claim

    if container:
        # ent#872: only a PERSON who is a fleet admin hears about a bare
        # container; an agent key carrying an admin owner's role does not.
        if not (is_person_principal(user) and is_fleet_admin(user)):
            return _unavailable(name)
        return NameClaim(
            name, "container_only", code="name_held_by_container",
            reason=f"A container named '{name}' already exists with no agent record.",
            remedy="Pick a different name, or remove the container first.",
        )
    renamed = db.get_volume_base_holder(name)
    if renamed is None and not container and not reserved:
        # The base is claimed (the keyed predicate said so) but the holder row
        # could not be named: refuse, without naming anyone.
        renamed = {"agent_name": None, "deleted_at": None}
    if renamed is not None:
        current = renamed["agent_name"]
        if renamed.get("deleted_at") is not None:
            visible = bool(current) and _may_manage_deleted(user, renamed)
            who = f"agent '{current}' (deleted on {_date(renamed.get('deleted_at'))})" if visible else "another agent"
            owner_of = f"'{current}'" if visible else "another agent"
            remedy = (f"Pick a different name; '{name}' is freed when '{current}' is purged."
                      if visible else "Pick a different name.")
        else:
            try:
                visible = bool(current) and agent_may_reach(user, current) and bool(
                    db.can_user_access_agent(user.username, current))
            except Exception:  # noqa: BLE001
                visible = False
            who = f"agent '{current}'" if visible else "another agent"
            owner_of = f"'{current}'" if visible else "another agent"
            remedy = (f"Pick a different name, or rename '{current}' back to '{name}'."
                      if visible else "Pick a different name.")
        if not visible:
            return _unavailable(name)
        return NameClaim(
            name, "renamed", code="name_held_by_renamed_agent",
            reason=(f"The name '{name}' is the former name of {who}, which was renamed: "
                    f"its data volumes still carry the name and belong to {owner_of}."),
            remedy=remedy,
        )

    return NameClaim(name, "free")


async def probe_reuse(claim: NameClaim) -> NameClaim:
    """A reusable claim, checked against Docker: refused when one of the
    deleted agent's volumes is still mounted (a shared-folder consumer), or
    when Docker cannot say — unknown is never "free". The deploy/apply
    previews and `free_deleted_name` all ask this, so a plan never promises a
    move the run would refuse (#4889 ruling 3). A non-reusable claim is
    returned unchanged."""
    if not claim.reusable:
        return claim
    name = claim.name
    try:
        mounted = await _attached_volumes(name)
    except Exception:  # noqa: BLE001
        mounted = None
    if mounted is None:
        return NameClaim(
            name, "deleted", code="name_check_unavailable",
            reason=(f"The name '{name}' belongs to an agent you deleted, and "
                    "Docker could not say whether its volumes are still in use."),
            remedy="Retry in a moment.",
        )
    if mounted:
        return NameClaim(
            name, "deleted", code="name_held_by_mounted_volume",
            reason=(f"The name '{name}' belongs to an agent you deleted, and its "
                    f"volume(s) {', '.join(sorted(mounted))} are still mounted by "
                    "another container (a shared-folder consumer)."),
            remedy=("Restart the agents that consume its shared folder so they no "
                    "longer mount it, then retry, or pick a different name."),
        )
    return claim


def _archive_name_held(archive: str) -> bool:
    return bool(db.get_name_holder(archive) or db.is_volume_base_reserved(archive))


def _archive_name(name: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d")
    tail = f"{_ARCHIVE_INFIX}{stamp}-{secrets.token_hex(2)}"
    return f"{name[: _MAX_NAME - len(tail)].rstrip('-_.')}{tail}"


async def _volume_exists(vol_name: str) -> bool:
    """Raises on anything but found / not found (unknown is never "absent")."""
    from services.docker_utils import volume_get

    try:
        await volume_get(vol_name)
    except docker.errors.NotFound:
        return False
    return True


async def _archive_volumes_exist(archive: str) -> bool:
    try:
        for suffix in _VOLUME_SUFFIXES:
            if await _volume_exists(f"agent-{archive}-{suffix}"):
                logger.warning("[#4889] archive name %s skipped: volume agent-%s-%s exists",
                               archive, archive, suffix)
                return True
    except Exception as e:  # noqa: BLE001
        logger.warning("[#4889] probing archive volumes of %s failed: %s", archive, e)
        raise HTTPException(status_code=503, detail=(
            "Could not check the archive name's volumes; nothing was changed. Retry."))
    return False


async def _copy_volume(src, dst_name: str, archive: str, made: list) -> None:
    """Copy one volume's contents into a NEW volume `dst_name`, labelled as the
    archive's, and record it in `made` once created. A volume already under
    that name is a collision, never a target: Docker's create would return it
    and the copy would merge into it. Raises on any failure (the caller removes
    what is in `made`, and only that)."""
    from services.docker_utils import agent_volume_labels, containers_run, volume_create

    labels = getattr(src, "attrs", None) and (src.attrs.get("Labels") or {}) or {}
    platform = labels.get("trinity.platform") or "agent-workspace"
    if await _volume_exists(dst_name):
        raise RuntimeError(f"archive volume {dst_name} already exists")
    await volume_create(name=dst_name, labels=agent_volume_labels(archive, platform))
    made.append(dst_name)
    # The helper image deploy-local already pulls and pins (#950), so an
    # instance that can deploy can also free a name — never a floating tag.
    from .deploy import _PREPOP_IMAGE

    await containers_run(
        _PREPOP_IMAGE,
        command=["sh", "-c", "cp -a /from/. /to/"],
        volumes={src.name: {"bind": "/from", "mode": "ro"},
                 dst_name: {"bind": "/to", "mode": "rw"}},
        remove=True,
    )


async def _remove_volume_named(vol_name: str) -> None:
    from services.docker_utils import volume_get, volume_remove

    try:
        vol = await volume_get(vol_name)
    except docker.errors.NotFound:
        return
    await volume_remove(vol, force=True)


# One lock per name across the whole copy / move / remove (trinity-pm ruling
# on #4889): two creates of one deleted name never interleave,
# so one request's copy container never mounts originals the other is
# removing (Docker would recreate them empty and unlabelled). It fails CLOSED:
# moving another agent's data without exclusion is the one thing this path
# must never do, and Redis is mandatory on every install.
# The lease is short and renewed in the background for as long as the holder
# runs (#4919): one `cp -a` can outlast any fixed TTL, and a crashed holder's
# lease must clear in minutes, not an hour.
_NAME_LOCK_TTL_S = 120
_NAME_LOCK_RENEW_S = _NAME_LOCK_TTL_S / 3


def _name_lock_client():
    """The Redis client for the per-name lock (a module seam tests patch)."""
    try:
        from routers.auth import get_redis_client
        return get_redis_client()
    except Exception:  # noqa: BLE001
        return None


def _acquire_name_lock(name: str):
    from redis_breaker_util import SingleFlightLock

    lock = SingleFlightLock(f"agent:name_free:{name}", _NAME_LOCK_TTL_S,
                            client=_name_lock_client())
    if not lock.acquire():
        raise HTTPException(status_code=409, detail=(
            f"The name '{name}' is being freed by another request. Retry in a moment."))
    if not lock.held:
        raise HTTPException(status_code=503, detail=(
            f"The name '{name}' cannot be freed right now (the lock service is "
            "unavailable); nothing was changed. Retry in a moment."))
    return lock


async def free_deleted_name(claim: NameClaim, user: User) -> Optional[str]:
    """`_free_deleted_name_locked` under the per-name lock. Returns the
    archive name, or None when the name was already free by the time the lock
    was held (another request moved the deleted agent first)."""
    if not claim.reusable:
        raise claim.http_error()
    from services.system_service import ApplyLeaseKeeper

    issued_at = time.monotonic()
    lock = _acquire_name_lock(claim.name)
    lease = ApplyLeaseKeeper(lock, _NAME_LOCK_RENEW_S, ttl=_NAME_LOCK_TTL_S,
                             issued_at=issued_at)
    lease.start()
    try:
        return await _free_deleted_name_locked(claim, user, lease)
    finally:
        await lease.stop()
        lock.release_if_owned()


async def _free_deleted_name_locked(claim: NameClaim, user: User, lease) -> Optional[str]:
    """Move the deleted agent holding `claim.name` to an archive name, so the
    name can be used again (#4889 ruling 1). Returns the archive name.

    Order (each step leaves the data in at least one owned place):
      1. copy every `agent-<name>-*` volume to `agent-<archive>-*`
         (on failure: remove the copies, 503, nothing changed);
      2. one transaction: the deleted row and every agent-keyed table move to
         the archive name (`move_deleted_agent_to`);
      3. remove the original volumes through the name+label+instance guard.

    `lease` renews the per-name lock; it is confirmed right before the move,
    so a holder that lost the lock during the copy removes its copies and
    stops: it never moves the row nor removes the originals (#4919).
    """
    if not claim.reusable:
        raise claim.http_error()
    name = claim.name
    # Re-classify, with the volume probe: the plan's answer may be stale.
    fresh = await probe_reuse(await asyncio.to_thread(classify_name, name, user))
    if fresh.kind == "free":
        return None
    if not fresh.reusable:
        raise fresh.http_error()
    if await asyncio.to_thread(db.get_volume_base_holder, name) is not None:
        # Legacy state: another row ALSO pins this base. Its volumes may be
        # that agent's live home — never move or remove them here.
        raise HTTPException(status_code=409, detail=(
            f"The name '{name}' is also the former name of another agent that keeps "
            "its data volumes under it. Pick a different name."))

    from redis_breaker_util import LeaseState

    from services.docker_utils import volume_get

    # An archive name is free only when no row holds it AND no Docker volume
    # carries it: Docker's volume create returns an existing volume instead of
    # failing, so a copy would merge into it and a cleanup would delete it.
    archive = None
    for _ in range(4):
        candidate = _archive_name(name)
        if await asyncio.to_thread(_archive_name_held, candidate):
            continue
        if await _archive_volumes_exist(candidate):
            continue
        archive = candidate
        break
    if archive is None:
        raise HTTPException(status_code=503, detail="Could not allocate an archive name; retry.")

    originals = []
    for suffix in _VOLUME_SUFFIXES:
        try:
            originals.append((suffix, await volume_get(f"agent-{name}-{suffix}")))
        except docker.errors.NotFound:
            continue
        except Exception as e:  # noqa: BLE001
            logger.warning("[#4889] reading %s's volume %s failed: %s", name, suffix, e)
            raise HTTPException(status_code=503, detail=(
                "Could not read the deleted agent's volumes; nothing was changed. Retry."))

    made = []  # only volumes THIS call created; cleanup never touches another
    try:
        for suffix, vol in originals:
            dst = f"agent-{archive}-{suffix}"
            await _copy_volume(vol, dst, archive, made)
    except Exception as e:  # noqa: BLE001
        for dst in made:
            try:
                await _remove_volume_named(dst)
            except Exception as rm_e:  # noqa: BLE001 — unclaimed; the orphan sweep reclaims it
                logger.warning("[#4889] could not remove partial copy %s: %s", dst, rm_e)
        logger.warning("[#4889] copying %s's volumes to %s failed: %s", name, archive, e)
        raise HTTPException(status_code=503, detail=(
            "Could not copy the deleted agent's data volumes; nothing was "
            "changed. Retry, or pick a different name."))

    if lease.confirm() is not LeaseState.OWNED:
        for dst in made:
            try:
                await _remove_volume_named(dst)
            except Exception as rm_e:  # noqa: BLE001
                logger.warning("[#4919] could not remove copy %s: %s", dst, rm_e)
        logger.warning("[#4919] lost the name lock on %s during the copy", name)
        raise HTTPException(status_code=503, detail=(
            f"The lock on the name '{name}' was lost while its data was being "
            "copied; nothing was changed. Retry in a moment."))

    if not await asyncio.to_thread(db.move_deleted_agent_to, name, archive):
        for dst in made:
            try:
                await _remove_volume_named(dst)
            except Exception as rm_e:  # noqa: BLE001
                logger.warning("[#4889] could not remove copy %s: %s", dst, rm_e)
        raise HTTPException(status_code=409, detail=(
            f"The deleted agent '{name}' changed while its name was being freed; "
            "nothing was changed. Retry."))

    # The originals are exactly the volumes copied above: this row held base
    # `name` until the move committed (no other row pins it — checked), and
    # none is mounted (probed). Removed by name, so a pre-label volume is not
    # left behind for the new agent to adopt.
    removed, left = 0, []
    # Lost the lock after the move: another request may be copying these
    # originals right now. Leave them; the refusal below says to retry.
    keep = lease.confirm() is not LeaseState.OWNED
    if keep:
        logger.warning("[#4919] lost the name lock on %s before removing its volumes", name)
    for suffix, _vol in originals:
        vol_name = f"agent-{name}-{suffix}"
        if keep:
            left.append(vol_name)
            continue
        try:
            await _remove_volume_named(vol_name)
            removed += 1
        except Exception as e:  # noqa: BLE001
            logger.warning("[#4889] could not remove %s (copied to the archive): %s", vol_name, e)
            left.append(vol_name)

    try:
        from services.platform_audit_service import AuditEventType, platform_audit_service

        await platform_audit_service.log(
            event_type=AuditEventType.AGENT_LIFECYCLE,
            event_action="archive_deleted_name",
            source="api",
            actor_user=user,
            target_type="agent",
            target_id=archive,
            details={"former_name": name, "volumes_copied": len(made),
                     "volumes_removed": removed, "volumes_left": left},
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("[#4889] audit of archiving %s failed: %s", name, e)

    if left:
        # The record moved and the data is safe under the archive, but a
        # leftover would be adopted by the new agent — refuse the create.
        raise HTTPException(status_code=503, detail=(
            f"The deleted agent was kept as '{archive}', but its old volume(s) "
            f"{', '.join(left)} could not be removed yet. Retry in a minute; if it "
            "persists, an admin can remove them (the data is kept under the archive)."))
    logger.info("[#4889] deleted agent %s kept as %s; name freed", name, archive)
    return archive
