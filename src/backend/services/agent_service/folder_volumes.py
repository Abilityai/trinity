"""Which Docker volume holds an agent's shared-out or public folder (#1669).

Docker can rename neither a volume nor its labels, so a rename leaves an agent's
volumes under the old name. The workspace is found through the ownership row
(`lifecycle._workspace_volume_name`). These two folders were named after the
agent's CURRENT name instead, and the first start after a rename rebuilds the
container (#3813), so the agent came back with both folders empty and its files
in a volume nothing mounted.

For an agent that was never renamed the answer is its own name, with no extra
Docker call. For a renamed one, in this order:

1. The volume its container mounts now. That is the one it has been writing to,
   whatever it is called.
2. The volume under the current name, when there is one. An agent renamed before
   this fix has been writing to it since; the older files stay where they are
   (`note_left_behind` says where).
3. The volume under the name the agent's volumes are pinned to, existing or not.
   A folder enabled after a rename is created there too, so a second rename
   cannot lose it, and no other agent can take that name (#1671).

Nothing here moves or copies data.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, List, Optional

import docker

from services.docker_utils import run_blocking, volume_get

logger = logging.getLogger(__name__)

SHARED = "shared"
PUBLIC = "public"
_MOUNTED_AT = {SHARED: "/home/developer/shared-out", PUBLIC: "/home/developer/public"}


def _named(volume_base: str, kind: str) -> str:
    return f"agent-{volume_base}-{kind}"


def volume_base_of(volume_name: str, kind: str) -> str:
    """The base a folder volume is named after. Its `trinity.agent-name` label
    must say the same, or the purge refuses to reclaim it (#1581)."""
    return volume_name[len("agent-"):-len(f"-{kind}")]


def _mounted(mounts: Optional[List[dict]], kind: str) -> Optional[str]:
    for mount in mounts or []:
        name = mount.get("Name")
        if (mount.get("Destination") == _MOUNTED_AT[kind] and mount.get("Type") == "volume"
                and isinstance(name, str) and name.startswith("agent-") and name.endswith(f"-{kind}")):
            return name
    return None


def _pinned_base(agent_name: str, db_ops: Any) -> Optional[str]:
    """The name a renamed agent's volumes were created under, else None. It can
    be the current name: an agent renamed and renamed back."""
    base = db_ops.get_volume_base_pin(agent_name)
    return base if isinstance(base, str) and base else None


def _container_mounts(agent_name: str) -> List[dict]:
    from services.docker_service import get_agent_container

    container = get_agent_container(agent_name)
    return (container.attrs or {}).get("Mounts") or [] if container is not None else []


async def _exists(volume_name: str) -> bool:
    try:
        await volume_get(volume_name)
        return True
    except docker.errors.NotFound:
        return False


async def folder_volume(agent_name: str, kind: str, *, db_ops: Any,
                        mounts: Optional[List[dict]] = None) -> str:
    """The name of the volume that holds this agent's ``kind`` folder; it may
    not exist yet. ``mounts`` are the mounts of a container that has just been
    removed; without them the agent's present container is read."""
    base = await asyncio.to_thread(_pinned_base, agent_name, db_ops)
    if base is None:
        return _named(agent_name, kind)
    if mounts is None:
        mounts = await run_blocking(_container_mounts, agent_name)
    mounted = _mounted(mounts, kind)
    if mounted:
        return mounted
    current = _named(agent_name, kind)
    return current if await _exists(current) else _named(base, kind)


async def note_left_behind(agent_name: str, kind: str, volume_name: str, *, db_ops: Any) -> None:
    """Name the volume an earlier rename left behind, so a person can recover
    its files. Never raises."""
    try:
        base = await asyncio.to_thread(_pinned_base, agent_name, db_ops)
        older = _named(base, kind) if base else volume_name
        if older != volume_name and await _exists(older):
            logger.warning(
                "[#1669] %s keeps its %s folder in %s; files from before it was renamed "
                "are still in %s", agent_name, kind, volume_name, older)
    except Exception as e:  # noqa: BLE001 — a hint, never a reason to fail a start
        logger.debug("[#1669] could not look for an older %s volume of %s: %s",
                     kind, agent_name, type(e).__name__)
