"""
Agent Service Folders - Shared folder management.

Handles agent shared folder configuration and operations.
"""
import logging

from fastapi import HTTPException, Request

from models import User
from database import db
from db.permissions import OwnerBoundUnreadable
from dependencies import agent_may_reach
from services.docker_service import get_agent_container
from services.docker_utils import container_reload
from services.agent_service import folder_volumes  # #1669
from .helpers import consumed_shared_folders, shared_folder_mount_mode

logger = logging.getLogger(__name__)

# trinity#5380: the folder routes report what is mounted and what would be. An
# owner bound that could not be read is neither, so they answer 503 instead of
# an empty list (or a "no restart needed") built on a guess.
_BOUND_UNREADABLE = "Shared-folder access could not be read right now. Try again in a moment."


def _consumed_or_503(agent_name: str):
    try:
        return consumed_shared_folders(agent_name)
    except OwnerBoundUnreadable as e:
        logger.warning("[#5380] shared-folder owner bound for %s could not be read (%s: %s)",
                       agent_name, type(e.__cause__).__name__, e.__cause__)
        raise HTTPException(status_code=503, detail=_BOUND_UNREADABLE)


async def _shared_volume(agent_name: str) -> str:
    """The volume to show for an agent's shared folder. Display only, so an
    unreadable Docker shows the plain name and never fails the read."""
    try:
        return await folder_volumes.folder_volume(agent_name, folder_volumes.SHARED, db_ops=db)
    except Exception as e:  # noqa: BLE001
        logger.warning("[#1669] shared volume of %s not resolved: %s", agent_name, type(e).__name__)
        return db.get_shared_volume_name(agent_name)


async def get_agent_folders_logic(
    agent_name: str,
    current_user: User
) -> dict:
    """
    Get shared folder configuration for an agent.

    Returns:
    - expose_enabled: Whether this agent exposes a shared folder
    - consume_enabled: Whether this agent mounts other agents' shared folders
    - exposed_volume: Volume name if exposing
    - consumed_folders: List of mounted folders from other agents
    - restart_required: Whether config changed and restart is needed
    """
    if not (db.can_user_access_agent(current_user.username, agent_name) and agent_may_reach(current_user, agent_name)):
        raise HTTPException(status_code=403, detail="You don't have permission to access this agent")

    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Get config from database (or defaults if none)
    config = db.get_shared_folder_config(agent_name)
    expose_enabled = config.expose_enabled if config else False
    consume_enabled = config.consume_enabled if config else False

    # Get actual mounted volumes from container
    await container_reload(container)
    mounts = container.attrs.get("Mounts", [])

    # Check if agent is exposing (has /home/developer/shared-out mount)
    shared_out_mounted = any(
        m.get("Destination") == "/home/developer/shared-out"
        for m in mounts
    )

    # Build list of consumed folders. `access_mode` is the mode the rule gives
    # (core-agent.md §9.3 FR-1); `currently_mounted` keeps its meaning (the
    # folder is mounted, in any mode) and `mode_differs` says it is mounted with
    # the other mode. Either difference counts toward restart_required below.
    consumed_folders = []
    if consume_enabled:
        for source_agent, mode in _consumed_or_503(agent_name):
            mount_path = db.get_shared_mount_path(source_agent)

            # Check if this volume is actually mounted, and with which mode
            mount = next((m for m in mounts if m.get("Destination") == mount_path), None)
            is_mounted = mount is not None
            mode_differs = is_mounted and bool(mount.get("RW", True)) != (mode == "rw")

            consumed_folders.append({
                "source_agent": source_agent,
                "mount_path": mount_path,
                "access_mode": mode,
                "currently_mounted": is_mounted,
                "mode_differs": mode_differs,
            })

    # Determine if restart is required
    # Restart needed if config says expose but not mounted (or vice versa)
    restart_required = (expose_enabled != shared_out_mounted)

    # Also check consume status
    if consume_enabled and consumed_folders:
        # Check if any expected mounts are missing or mounted with the other mode
        for folder in consumed_folders:
            if not folder["currently_mounted"] or folder["mode_differs"]:
                restart_required = True
                break

    # A shared-in mount the rule no longer gives (the edge or the owner's
    # authority went, or consuming was turned off) stays until the next start
    # (§9.3 FR-4), so it counts too.
    expected_paths = {folder["mount_path"] for folder in consumed_folders}
    if any(
        (m.get("Destination") or "").startswith("/home/developer/shared-in/")
        and m.get("Destination") not in expected_paths
        for m in mounts
    ):
        restart_required = True

    return {
        "agent_name": agent_name,
        "expose_enabled": expose_enabled,
        "consume_enabled": consume_enabled,
        "exposed_volume": await _shared_volume(agent_name) if expose_enabled else None,
        "exposed_path": "/home/developer/shared-out",
        # #1669: volumes a rename left behind, for whoever manages the agent.
        "older_volumes": (await folder_volumes.left_behind_for(
            current_user, agent_name, folder_volumes.SHARED, db_ops=db) if expose_enabled else []),
        "consumed_folders": consumed_folders,
        "restart_required": restart_required,
        "status": container.status
    }


async def update_agent_folders_logic(
    agent_name: str,
    body: dict,
    current_user: User,
    request: Request
) -> dict:
    """
    Update shared folder configuration for an agent.

    Body:
    - expose_enabled: (optional) Whether to expose a shared folder
    - consume_enabled: (optional) Whether to mount other agents' shared folders

    Note: Changes require agent restart to take effect.
    """
    # Only owner can modify folder sharing
    if not (db.can_user_share_agent(current_user.username, agent_name) and agent_may_reach(current_user, agent_name, manage=True)):
        raise HTTPException(status_code=403, detail="Only the owner can modify folder sharing")

    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    expose_enabled = body.get("expose_enabled")
    consume_enabled = body.get("consume_enabled")

    # Update config
    config = db.upsert_shared_folder_config(
        agent_name,
        expose_enabled=expose_enabled,
        consume_enabled=consume_enabled
    )

    return {
        "status": "updated",
        "agent_name": agent_name,
        "expose_enabled": config.expose_enabled,
        "consume_enabled": config.consume_enabled,
        "restart_required": True,
        "message": "Configuration updated. Restart the agent to apply changes."
    }


async def get_available_shared_folders_logic(
    agent_name: str,
    current_user: User
) -> dict:
    """
    Get list of shared folders available for this agent to mount.

    Returns agents that:
    1. Have expose_enabled=True
    2. This agent has permission to communicate with

    Useful for showing which folders can be mounted.
    """
    if not (db.can_user_access_agent(current_user.username, agent_name) and agent_may_reach(current_user, agent_name)):
        raise HTTPException(status_code=403, detail="You don't have permission to access this agent")

    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Build detailed list with mount info (the mode per §9.3 FR-1)
    available_folders = []
    for source_agent, mode in _consumed_or_503(agent_name):
        source_container = get_agent_container(source_agent)
        available_folders.append({
            "source_agent": source_agent,
            "volume_name": await _shared_volume(source_agent),
            "mount_path": db.get_shared_mount_path(source_agent),
            "access_mode": mode,
            "source_status": source_container.status if source_container else "not_found"
        })

    return {
        "agent_name": agent_name,
        "available_folders": available_folders,
        "count": len(available_folders)
    }


async def get_folder_consumers_logic(
    agent_name: str,
    current_user: User
) -> dict:
    """
    Get list of agents that can consume this agent's shared folder.

    Returns agents that:
    1. Have consume_enabled=True
    2. Have permission to communicate with this agent

    Useful for understanding who will see exposed files.
    """
    if not (db.can_user_access_agent(current_user.username, agent_name) and agent_may_reach(current_user, agent_name)):
        raise HTTPException(status_code=403, detail="You don't have permission to access this agent")

    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Get agents that can consume from this agent
    try:
        consumers = db.get_consuming_agents(agent_name)
    except OwnerBoundUnreadable as e:
        logger.warning("[#5380] shared-folder owner bound for consumers of %s could not be read (%s: %s)",
                       agent_name, type(e.__cause__).__name__, e.__cause__)
        raise HTTPException(status_code=503, detail=_BOUND_UNREADABLE)

    consumer_list = []
    for consumer_agent in consumers:
        # §9.3 FR-1: each consumer mounts with its own owner's authority here,
        # and one whose owner cannot open this agent mounts nothing.
        owner = db.get_agent_owner(consumer_agent)
        mode = shared_folder_mount_mode(owner.get("owner_username") if owner else None, agent_name)
        if not mode:
            continue
        consumer_container = get_agent_container(consumer_agent)
        consumer_list.append({
            "agent_name": consumer_agent,
            "mount_path": db.get_shared_mount_path(agent_name),
            "access_mode": mode,
            "status": consumer_container.status if consumer_container else "not_found"
        })

    return {
        "source_agent": agent_name,
        "consumers": consumer_list,
        "count": len(consumer_list)
    }
