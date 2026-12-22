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
   (`left_behind` names the volumes, for the log and for the owner's page).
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
_MAX_RENAMES = 20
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


def _earlier_names(agent_name: str, db_ops: Any) -> List[str]:
    """The names this agent had between its first and its current one, newest
    first, read from the rename audit trail. The walk only goes back in time:
    a later rename of another agent into one of those names is not this
    agent's. A name another agent holds now or keeps its volumes under, live or
    deleted, is left out: that agent's volume is not this one's. Best effort:
    the trail can have been pruned."""
    row = db_ops.get_name_holder(agent_name)
    since = row.get("created_at") if isinstance(row, dict) else None
    if not since:
        return []
    names: List[str] = []
    name = agent_name
    before = None
    for _ in range(_MAX_RENAMES):
        rows = db_ops.get_audit_entries(event_type="agent_lifecycle", target_type="agent",
                                        target_id=name, start_time=since, end_time=before, limit=50)
        rename = next((row for row in (rows if isinstance(rows, list) else [])
                       if row.get("event_action") == "rename" and isinstance(row.get("details"), dict)), None)
        old = rename["details"].get("old_name") if rename else None
        if not isinstance(old, str) or not old or old == agent_name or old in names:
            break
        names.append(old)
        name, before = old, rename.get("timestamp") or before
    return [n for n in names if not db_ops.is_volume_base_reserved(n, exclude_agent=agent_name)]


async def folder_volume_of_another(agent_name: str, new_name: str, *, db_ops: Any) -> Optional[str]:
    """A shared or public volume that exists under ``new_name`` and is not this
    agent's, else None. A name can be free while such a volume is in use: an
    agent renamed before #1669 wrote to a volume under the name it had then, and
    keeps it through later renames. An agent renamed into that name would mount
    it (step 2 above). The agent's own are the volumes under the name its
    volumes are pinned to and the ones its container mounts, so renaming it
    back is not refused. Raises when Docker cannot say."""
    base = await asyncio.to_thread(_pinned_base, agent_name, db_ops)
    if new_name == base:
        return None
    mounts = await run_blocking(_container_mounts, agent_name)
    for kind in (SHARED, PUBLIC):
        volume = _named(new_name, kind)
        if volume != _mounted(mounts, kind) and await _exists(volume):
            return volume
    return None


async def left_behind(agent_name: str, kind: str, *, db_ops: Any,
                      in_use: Optional[str] = None) -> List[str]:
    """The volumes that still hold files of this agent's ``kind`` folder from
    before a rename, other than the one it uses (``in_use``, resolved here when
    not given). Empty for an agent that was never renamed, with no Docker call.
    Nothing reads their contents: the names are for a person to recover from."""
    base = await asyncio.to_thread(_pinned_base, agent_name, db_ops)
    if base is None:
        return []
    if in_use is None:
        in_use = await folder_volume(agent_name, kind, db_ops=db_ops)
    try:
        earlier = await asyncio.to_thread(_earlier_names, agent_name, db_ops)
    except Exception as e:  # noqa: BLE001 — the trail is a hint; the pinned name still answers
        logger.debug("[#1669] earlier names of %s not read: %s", agent_name, type(e).__name__)
        earlier = []
    found: List[str] = []
    for name in dict.fromkeys([base, *reversed(earlier), agent_name]):
        volume = _named(name, kind)
        if volume != in_use and await _exists(volume):
            found.append(volume)
    return found


async def left_behind_for(user: Any, agent_name: str, kind: str, *, db_ops: Any) -> List[str]:
    """`left_behind` for a page, and only for a caller who manages the agent:
    the names are former names of it. An agent's key carries its owner's name,
    so it is asked for its own reach first (ent#629). An unreadable Docker
    shows no notice and never fails the read."""
    from dependencies import agent_may_reach
    try:
        if not agent_may_reach(user, agent_name, manage=True):
            return []
        if not await asyncio.to_thread(db_ops.can_user_share_agent, user.username, agent_name):
            return []
        return await left_behind(agent_name, kind, db_ops=db_ops)
    except Exception as e:  # noqa: BLE001
        logger.warning("[#1669] older %s volumes of %s not resolved: %s", kind, agent_name, type(e).__name__)
        return []


async def note_left_behind(agent_name: str, kind: str, volume_name: str, *, db_ops: Any) -> None:
    """Name the volumes an earlier rename left behind, so a person can recover
    their files. Never raises."""
    try:
        for older in await left_behind(agent_name, kind, db_ops=db_ops, in_use=volume_name):
            logger.warning(
                "[#1669] %s keeps its %s folder in %s; files from before it was renamed "
                "are still in %s", agent_name, kind, volume_name, older)
    except Exception as e:  # noqa: BLE001 — a hint, never a reason to fail a start
        logger.debug("[#1669] could not look for an older %s volume of %s: %s",
                     kind, agent_name, type(e).__name__)
