"""
Agent Service Update-Local - update a deployed agent in place from a local archive.

`deploy-local` versions every redeploy: an agent named `scout` that already
exists makes `scout-2`. Everything the platform keys by agent name stays with
the old version: permission edges, schedules, event subscriptions, autonomy,
credentials, shared folders, channel bindings. Renaming back is refused by the
volume pin and deleting reserves the name.

`update_local_agent_logic` (POST /api/agents/{agent_name}/update-local) is the
in-place path for an agent the caller manages that was deployed from a local
archive:

* the archive goes through the same verification as deploy-local (safe
  extraction, size caps, the #2060 manifest, Trinity compatibility), before
  any side effect;
* the template-managed files are replaced in the agent's own workspace volume:
  every file the archive carries is written, and every file the PREVIOUS
  deploy carried that the archive no longer does is removed. Files that were
  never part of the template (the agent's memory, logs, state, git history)
  are left alone;
* credential and platform files are never written or removed from an
  archive (`PROTECTED_TOP_LEVEL`); credentials stay what they were;
* the deploy-store copy (`local:<name>`) is replaced too, so the template id
  the agent records stays truthful;
* the agent keeps its name, volumes and every platform record, and is
  recreated through the platform's own recreate path and started through
  the full start path (credential import, skills, read-only hooks). A stopped
  agent is updated and left stopped.
"""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import tarfile
import tempfile
import uuid
from io import BytesIO
from pathlib import Path
from typing import Iterable, List, Set

import docker
from fastapi import HTTPException

from database import db
from models import UpdateLocalRequest, UpdateLocalResponse, User
from services.docker_service import get_agent_container
from services.docker_utils import container_reload, container_start, container_stop
from utils.helpers import sanitize_agent_name
from utils.log_masking import masked_traceback

from . import deploy as deploy_mod
from .lifecycle import (
    _workspace_volume_name,
    recreate_container_with_updated_config,
    start_agent_internal,
)

logger = logging.getLogger(__name__)

#: Top-level workspace entries an update never writes or removes. Credentials
#: live in .env / .mcp.json / .credentials.enc (CRED-002) and are managed through
#: the credentials API; the rest is platform or runtime state.
PROTECTED_TOP_LEVEL = frozenset({
    ".env",
    ".mcp.json",
    ".credentials.enc",
    ".git",
    ".trinity",
    ".claude.json",
    ".trinity-initialized",
})

_UPDATE_IMAGE = deploy_mod._PREPOP_IMAGE
_REMOVE_SCRIPT = 'cd /dest || exit 1; for p in "$@"; do rm -rf -- "./$p"; done'


def _err(status: int, code: str, message: str, **extra) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": message, "code": code, **extra})


def _is_protected(rel: str) -> bool:
    return rel.split("/", 1)[0] in PROTECTED_TOP_LEVEL


def _template_files(root: Path) -> Set[str]:
    """Relative POSIX paths of every regular file and symlink under `root`
    (symlinked directories count as entries and are not followed)."""
    out: Set[str] = set()
    if not root.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for name in list(dirnames):
            if (base / name).is_symlink():
                out.add((base / name).relative_to(root).as_posix())
        for name in filenames:
            out.add((base / name).relative_to(root).as_posix())
    return out


def _check_relative(paths: Iterable[str]) -> List[str]:
    clean = []
    for p in paths:
        parts = p.split("/")
        if p.startswith("/") or any(x in ("", ".", "..") for x in parts):
            raise _err(400, "INVALID_PATH", f"refusing to touch path {p!r} in the workspace")
        clean.append(p)
    return clean


def _apply_to_workspace_volume(volume: str, staged: Path, remove: List[str], skip) -> None:
    """Remove `remove` from `volume`, then write the staged template into it.

    Runs in a throwaway helper container (no network) with the volume mounted
    at /dest, while the agent's container is stopped. Entries are written as
    uid/gid 1000 like deploy-local's pre-population; top-level names in `skip`
    are not written.
    """
    remove = _check_relative(remove)

    def _filter(info: tarfile.TarInfo):
        rel = info.name[2:] if info.name.startswith("./") else info.name
        if rel and rel != "." and rel.split("/", 1)[0] in skip:
            return None
        info.uid = info.gid = 1000
        info.uname = info.gname = "developer"
        return info

    client = docker.from_env()
    spool = tempfile.TemporaryFile(dir=str(staged.parent))
    helper = None
    try:
        with tarfile.open(fileobj=spool, mode="w") as tar:
            for child in sorted(staged.iterdir()):
                tar.add(str(child), arcname=f"./{child.name}", filter=_filter)
        spool.seek(0)
        try:
            client.images.get(_UPDATE_IMAGE)
        except docker.errors.ImageNotFound:
            client.images.pull(_UPDATE_IMAGE)
        helper = client.containers.create(
            _UPDATE_IMAGE,
            command=["sh", "-c", _REMOVE_SCRIPT, "sh", *remove],
            volumes={volume: {"bind": "/dest", "mode": "rw"}},
            network_disabled=True,
        )
        helper.start()
        result = helper.wait(timeout=120)
        if result.get("StatusCode", 1) != 0:
            raise RuntimeError(f"removing old template files failed (exit {result.get('StatusCode')})")
        if not helper.put_archive("/dest", spool):
            raise RuntimeError("put_archive returned False")
    finally:
        spool.close()
        if helper is not None:
            try:
                helper.remove(force=True)
            except Exception:  # noqa: BLE001
                pass


def _container_template_id(container) -> str:
    labels = ((getattr(container, "attrs", None) or {}).get("Config") or {}).get("Labels") \
        or getattr(container, "labels", None) or {}
    return labels.get("trinity.template") or ""


def _store_path(slug: str) -> Path:
    templates_dir = Path(deploy_mod.DEPLOYED_TEMPLATES_DIR_IN_BACKEND)
    base = os.path.normpath(str(templates_dir))
    target = os.path.normpath(str(templates_dir / slug))
    if not target.startswith(base + os.sep) or target == base:
        raise _err(400, "TEMPLATE_PATH_ESCAPE", f"resolved template path escapes the deploy store: {slug}")
    return Path(target)


async def update_local_agent_logic(
    agent_name: str, body: UpdateLocalRequest, current_user: User
) -> UpdateLocalResponse:
    """Replace the template-managed files of `agent_name` from an uploaded
    archive and restart it. The caller's right to manage the agent is checked
    by the route (OwnedAgentByName); everything else is checked here, before
    any side effect."""
    if body.credentials:
        raise _err(400, "CREDENTIALS_NOT_ACCEPTED",
                   "An update keeps the agent's credentials; set them through the credentials API.")
    if await asyncio.to_thread(db.is_system_agent, agent_name):
        raise _err(403, "SYSTEM_AGENT", "System agents are not updated from an archive.")
    eph = await asyncio.to_thread(db.get_agent_ephemeral_info, agent_name)
    if isinstance(eph, dict) and eph.get("is_ephemeral"):
        raise _err(409, "EPHEMERAL_AGENT", "Ephemeral agents have no workspace to update.")
    container = await asyncio.to_thread(get_agent_container, agent_name)
    if container is None:
        raise _err(409, "AGENT_CONTAINER_MISSING",
                   f"Agent '{agent_name}' has no container; start it once, then retry the update.")
    template_id = _container_template_id(container)
    slug = template_id.split(":", 1)[1] if template_id.startswith("local:") else ""
    if not slug or sanitize_agent_name(slug) != slug:
        raise _err(409, "NOT_A_LOCAL_AGENT",
                   f"Agent '{agent_name}' was not deployed from a local archive (template {template_id or 'unknown'!r}).")
    store = _store_path(slug)

    temp_dir = Path(tempfile.mkdtemp(prefix="trinity-update-"))
    staged = None
    lock = None
    stopped_container = None
    files_applied = False
    try:
        unpacked = deploy_mod._unpack_verified_archive(body, temp_dir)
        warnings = list(unpacked.warnings)

        lock = deploy_mod._acquire_deploy_lock(slug)

        # Stage the new template beside the store (same filesystem, so the
        # swap below is two renames) and verify the copy.
        store.parent.mkdir(parents=True, exist_ok=True)
        staged = store.parent / f".{slug}.update-{uuid.uuid4().hex[:12]}"
        shutil.copytree(unpacked.extract_root, staged, symlinks=True)
        if unpacked.manifest_entries is not None:
            drift = deploy_mod._verify_manifest(staged, unpacked.manifest_entries, check_extras=False)
            if drift.any():
                deploy_mod._raise_manifest_drift(drift, "post-copy")

        new_all = _template_files(staged)
        new_files = {p for p in new_all if not _is_protected(p)}
        old_files = {p for p in _template_files(store) if not _is_protected(p)}
        removed = sorted(old_files - new_files)
        ignored = sorted({p.split("/", 1)[0] for p in new_all if _is_protected(p)})
        if ignored:
            warnings.append(
                "Not applied from the archive (credentials and platform files are kept as they are): "
                + ", ".join(ignored)
            )
        remove_paths = removed

        volume = _workspace_volume_name(agent_name)
        was_running = getattr(container, "status", None) == "running"
        if was_running:
            await container_stop(container)
            stopped_container = container
        try:
            # Off the event loop: it spools a tar, may pull the helper image and waits on the helper.
            await asyncio.to_thread(_apply_to_workspace_volume, volume, staged, remove_paths, PROTECTED_TOP_LEVEL)
        except HTTPException:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error("update-local: writing %s for %s failed: %s", volume, agent_name, masked_traceback(e))
            raise _err(500, "WORKSPACE_UPDATE_FAILED",
                       f"Failed to update the workspace of {agent_name} ({e.__class__.__name__} - details in backend logs)")
        files_applied = True
        stopped_container = None

        # The deploy store follows the agent, so local:<slug> stays truthful.
        backup = store.parent / f".{slug}.previous-{uuid.uuid4().hex[:12]}"
        if store.exists():
            os.rename(store, backup)
        os.rename(staged, store)
        staged = None
        shutil.rmtree(backup, ignore_errors=True)

        # Recreate through the platform's own path (labels, mounts, env, ports
        # and resources carried forward).
        # The replacement is left stopped, then a running agent goes through the
        # full start path so credentials, skills and read-only hooks are applied.
        await container_reload(container)
        owner = (await asyncio.to_thread(db.get_agent_owner, agent_name) or {}).get("owner_username") or "system"
        await recreate_container_with_updated_config(
            agent_name, container, owner,
            require_running=False,
            preserve_run_state=True,
        )
        restarted = False
        if was_running:
            await start_agent_internal(agent_name)
            restarted = True

        logger.info(
            "update-local: %s updated in place by %s (%d files, %d removed, restarted=%s)",
            agent_name, getattr(current_user, "username", "?"), len(new_files), len(removed), restarted,
        )
        return UpdateLocalResponse(
            status="success",
            agent_name=agent_name,
            template=template_id,
            restarted=restarted,
            files_written=len(new_files),
            files_removed=removed,
            files_ignored=ignored,
            verified=unpacked.manifest_entries is not None,
            files_expected=(sum(1 for e in unpacked.manifest_entries if e.sha256)
                            if unpacked.manifest_entries is not None else None),
            warnings=warnings,
        )
    except HTTPException as e:
        await _put_back(stopped_container, agent_name)
        if files_applied:
            e.detail = dict(e.detail if isinstance(e.detail, dict) else {"error": str(e.detail)},
                            files_applied=True)
        raise
    except Exception as e:  # noqa: BLE001
        await _put_back(stopped_container, agent_name)
        logger.error("update-local for %s failed: %s", agent_name, masked_traceback(e))
        raise _err(500, "UPDATE_FAILED",
                   f"Failed to update {agent_name} ({e.__class__.__name__} - details in backend logs)"
                   + ("; the files were updated, start the agent to finish" if files_applied else ""),
                   files_applied=files_applied)
    finally:
        if staged is not None:
            shutil.rmtree(staged, ignore_errors=True)
        deploy_mod._release_deploy_lock(lock)
        shutil.rmtree(temp_dir, ignore_errors=True)


async def _put_back(container, agent_name: str) -> None:
    """Start the agent's original container again after a failure that left
    its files untouched."""
    if container is None:
        return
    try:
        await container_start(container)
    except Exception as e:  # noqa: BLE001
        logger.error("update-local: could not restart %s after a failed update: %s", agent_name, e)
