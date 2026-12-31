"""
Agent Service Permissions - Agent-to-agent permission management.

Handles permission operations for agent collaboration.
"""
import asyncio
import logging

from fastapi import HTTPException, Request

from models import User
from database import db
from db.permissions import OwnerBoundUnreadable
from dependencies import agent_may_reach, agent_principal_name, principal_reach
from services.docker_service import agent_container_states, get_agent_container
from .helpers import get_accessible_agents

logger = logging.getLogger(__name__)

#: trinity#4577 — a NEW grant the source's owner could not use. Reached only
#: after the caller's own access check passed, so it names nothing the caller
#: cannot already open.
_OWNER_CANNOT_USE = (
    "Agent '{target}' can't be permitted: the owner of '{source}' has no access to it, "
    "so the permission would have no effect. Share '{target}' with them first."
)


def _may_manage(current_user: User, agent_name: str) -> bool:
    """The permissions write gate: the agent's owner or an admin, and for an
    agent key only itself or an agent it spawned (trinity-enterprise#629)."""
    return bool(db.can_user_share_agent(current_user.username, agent_name)
                and agent_may_reach(current_user, agent_name, manage=True))


def _managed_and_owners(current_user: User, names):
    """`(the names the caller may manage, {name: owner row} or None)`.

    `_may_manage` for many agents (trinity#4984). For a person it is one user
    read plus one batch owner read, the same rule `can_user_share_agent`
    applies per agent (an admin manages every name; anyone else the agents
    they own); the owner rows come back so a caller can reuse them. An agent
    key asks `_may_manage` per agent: its reach is small and the gate also
    applies `agent_may_reach(manage=True)`.
    """
    names = [n for n in dict.fromkeys(names or []) if isinstance(n, str) and n]
    if not names:
        return set(), {}
    if agent_principal_name(current_user) is not None:
        return {n for n in names if _may_manage(current_user, n)}, None
    user = db.get_user_by_username(current_user.username)
    if not user:
        return set(), {}
    if user.get("role") == "admin":
        return set(names), None
    owners = db.get_agent_owners(names)
    return {n for n in names
            if (owners.get(n) or {}).get("owner_username") == current_user.username}, owners


def agents_caller_may_manage(current_user: User, names) -> set:
    """Which of `names` the caller passes `_may_manage` for, in a fixed number
    of queries for a person (trinity#4984). Fails closed: a read error is the
    empty set, so nobody is told anything a manager alone may see."""
    try:
        return _managed_and_owners(current_user, names)[0]
    except Exception:  # noqa: BLE001 — fail closed on the audience
        logger.warning("[#4984] could not read who manages %d agents; showing no manager-only fields",
                       len(list(names or [])))
        return set()


#: The source name the bulk read asks the owner bound about (trinity#4984).
#: The bound for a non-self target depends only on (owner, target), so one
#: read per owner covers every source of that owner. Asking about a REAL
#: source would let the bound's "itself: yes" answer for that source leak
#: into an edge from a sibling source pointing at it, including when the
#: read fails and every other answer is "no". No agent can be named this
#: (agent names are `[a-zA-Z0-9][a-zA-Z0-9_.-]*`), so nothing is "itself".
_OWNER_PROBE_SOURCE = "#owner-bound-probe"


def mark_owner_access_on_edges(edges: list, current_user: User) -> list:
    """Add `owner_has_access` to each edge whose SOURCE the caller may manage
    (trinity#4984) — the Permissions tab's field, meaning and audience
    (trinity#4577): an edge has an effect only while its source's owner can
    open its target. Any other edge is left exactly as it was (no key), so a
    shared viewer's answer does not change.

    The number of queries does not grow with the edges: the helper's answer
    for a non-self target depends only on (owner, target), so it is asked once
    per distinct source OWNER. Fails closed like the helper: an owner that
    cannot be read, or a bound read that fails, marks that owner's edges
    false.
    """
    try:
        managed, owners = _managed_and_owners(current_user, [e["source"] for e in edges])
    except Exception:  # noqa: BLE001 — fail closed on the audience: mark nothing
        logger.warning("[#4984] could not read who manages the edges' sources; edges left unmarked")
        return edges
    if not managed:
        return edges
    try:
        if owners is None:
            owners = db.get_agent_owners(sorted(managed))
    except Exception:  # noqa: BLE001 — fail closed: an unknown owner opens nothing
        logger.warning("[#4984] could not read the edges' owners; marking them unusable")
        owners = {}

    def owner_of(source):
        return (owners.get(source) or {}).get("owner_username")

    targets_by_owner: dict = {}
    for edge in edges:
        source, owner = edge["source"], owner_of(edge["source"])
        if source in managed and owner and edge["target"] != source:
            targets_by_owner.setdefault(owner, []).append(edge["target"])
    usable = {
        owner: db.owner_usable_targets(_OWNER_PROBE_SOURCE, targets, owner_username=owner)
        for owner, targets in targets_by_owner.items()
    }
    for edge in edges:
        source = edge["source"]
        if source not in managed:
            continue
        if edge["target"] == source:
            edge["owner_has_access"] = True
            continue
        owner = owner_of(source)
        edge["owner_has_access"] = bool(owner) and edge["target"] in usable.get(owner, set())
    return edges


def get_permission_edges_logic(current_user: User) -> dict:
    """Every permission edge between two agents the caller can access (#359),
    each edge the caller may manage marked with `owner_has_access`
    (trinity#4984). Filtered in SQL, so an agent key reads only its reach and
    an empty roster reads no edge (trinity-enterprise#872)."""
    accessible = {a["name"] for a in get_accessible_agents(current_user)}
    edges = db.get_all_permission_edges(accessible)
    return {"edges": mark_owner_access_on_edges(edges, current_user)}


def _owner_access(agent_name: str, names, current_user: User):
    """`{name: owner_has_access}` for a caller who may manage `agent_name`,
    else None (trinity#4577). A shared viewer is not told what the owner can
    open. Recorded owner, one batch read.

    A bound that could not be read is ``None`` on every row (trinity#5380):
    not "no access", which the tab and the MCP tool would present as an edge
    with no effect, and not a failed read, since the edges themselves are
    known. Both readers treat only ``False`` as "no effect"."""
    if not _may_manage(current_user, agent_name):
        return None
    try:
        usable = db.read_owner_usable_targets(agent_name, list(names))
    except OwnerBoundUnreadable as e:
        logger.warning("[#5380] owner bound for %s could not be read (%s: %s); reporting it as unknown",
                       agent_name, type(e.__cause__).__name__, e.__cause__)
        return {name: None for name in names}
    return {name: name in usable for name in names}


def _refuse_unusable_new_targets(agent_name: str, permitted_agents: list) -> None:
    """trinity#4577: a NEW target must exist and be one the agent's owner can
    open, or the edge would do nothing. Targets already stored are kept as
    they are — PUT is a full replacement, and a Save that changes something
    else must not fail on an edge that became unusable later (the tab flags
    those). Called after the caller check, so a caller who cannot see a
    target still gets the one uniform answer there."""
    stored = set(db.get_permitted_agents(agent_name) or [])
    new = [t for t in dict.fromkeys(permitted_agents) if t not in stored and t != agent_name]
    usable = db.owner_usable_targets(agent_name, new)
    for target in new:
        if target in usable:
            continue
        if db.get_agent_owner(target) is None:
            raise HTTPException(
                status_code=400,
                detail=f"Agent '{target}' does not exist or is not accessible"
            )
        raise HTTPException(
            status_code=400,
            detail=_OWNER_CANNOT_USE.format(target=target, source=agent_name),
        )


def _refuse_unusable_target(agent_name: str, target_agent: str) -> None:
    """trinity#4577: the POST form — the target must exist and the agent's
    owner must be able to open it, whether or not the edge is already stored,
    since an explicit grant that cannot work should say so."""
    if not db.owner_can_use_edge(agent_name, target_agent):
        if db.get_agent_owner(target_agent) is None:
            raise HTTPException(status_code=400, detail=f"Target agent '{target_agent}' does not exist or is not accessible")
        raise HTTPException(status_code=400, detail=_OWNER_CANNOT_USE.format(target=target_agent, source=agent_name))


async def get_agent_permissions_logic(
    agent_name: str,
    current_user: User,
    strict: bool = False,
) -> dict:
    """
    Get permissions for an agent.

    Returns:
    - source_agent: The agent name
    - permitted_agents: List of agents this agent can communicate with
    - available_agents: List of all other accessible agents with permission status

    `strict` (trinity-enterprise#815): never answer a Docker fault with a
    confident, smaller set — see `_strict_permissions`. Without it the
    behaviour is unchanged (the frontend and the lenient MCP callers).
    """
    if not (db.can_user_access_agent(current_user.username, agent_name) and agent_may_reach(current_user, agent_name)):
        raise HTTPException(status_code=403, detail="You don't have permission to access this agent")

    if strict:
        return _strict_permissions(agent_name, current_user)

    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Get permitted agents
    permitted_list = db.get_permitted_agents(agent_name)

    # Get all agents accessible to this user
    accessible_agents = get_accessible_agents(current_user)

    # Build available agents list with permission status
    available_agents = []
    permitted_agents = []
    owner_access = await asyncio.to_thread(
        _owner_access, agent_name,
        [a["name"] for a in accessible_agents if a["name"] != agent_name], current_user)

    for agent in accessible_agents:
        if agent["name"] == agent_name:
            continue  # Skip self

        agent_info = {
            "name": agent["name"],
            "status": agent["status"],
            "permitted": agent["name"] in permitted_list
        }
        if owner_access is not None:
            agent_info["owner_has_access"] = owner_access[agent["name"]]

        if agent_info["permitted"]:
            permitted_agents.append(agent_info)
        available_agents.append(agent_info)

    return {
        "source_agent": agent_name,
        "permitted_agents": permitted_agents,
        "available_agents": available_agents
    }


def agent_reach_logic(agent_name: str, target: str, current_user: User) -> dict:
    """May `agent_name` call `target`? Answered from the database alone
    (trinity-enterprise#629, #3346 review).

    The MCP layer's `enforce` gate read the lenient permissions list, which is
    built from the Docker-filtered fleet: a target with no container (a crashed
    ghost a parent must discard, a child being recreated) read as "not
    permitted", a spawned child whose edge was removed was refused although the
    backend admits it, and a Docker read fault refused every call. The answer
    is the edge OR the spawn record — the same facts `agent_may_reach` decides
    the backend's use tier with — and never depends on a container.

    The caller must be able to see `agent_name` (same rule as the permissions
    read); the target's existence is not disclosed beyond the boolean.

    trinity#4577: the answer is also bounded by the owner, like the gate it
    predicts — an edge to an agent the owner cannot open is not reach. For the
    agent's OWN key the bound is the key's user (what `get_authorized_agent`
    checks for that key); for a manager asking about it, the recorded owner.
    Only those two may ask: a shared viewer would otherwise learn through the
    boolean what the owner can open, which the permissions read withholds.
    """
    from dependencies import _spawned_by_caller, agent_principal_name
    if not (db.can_user_access_agent(current_user.username, agent_name) and agent_may_reach(current_user, agent_name)):
        raise HTTPException(status_code=403, detail="You don't have permission to access this agent")
    own_key = agent_principal_name(current_user) == agent_name
    if not (own_key or _may_manage(current_user, agent_name)):
        raise HTTPException(status_code=403, detail="You don't have permission to access this agent")
    if target == agent_name:
        return {"source_agent": agent_name, "target_agent": target, "reachable": True}
    try:
        reachable = (db.get_agent_owner(target) is not None
                     and (bool(db.is_agent_permitted(agent_name, target))
                          or _spawned_by_caller(agent_name, target)))
        if reachable and not db.owner_can_use_edge(
                agent_name, target, owner_username=current_user.username if own_key else None):
            reachable = False
    except Exception:  # noqa: BLE001 — fail closed, like the edge read elsewhere
        logger.warning("[ent#629] reach lookup %s -> %s failed; treating as unreachable",
                       agent_name, target)
        reachable = False
    return {"source_agent": agent_name, "target_agent": target, "reachable": reachable}


def _strict_permissions(agent_name: str, current_user: User) -> dict:
    """The permissions answer built from ONE tri-state Docker snapshot
    (trinity-enterprise#815).

    The lenient path reads Docker twice through helpers that swallow faults:
    `get_agent_container` turns any error into a 404, and `get_accessible_agents`
    → `list_all_agents_fast` turns one into an empty fleet, so the answer is
    "200, no peers". A caller that must not mistake that for "no peers" — the
    MCP deciding whether a broad queue read is complete — asks for this mode:
    `agent_container_states()` is read once; `None` (Docker unreadable) is a
    503; otherwise both "the agent exists" and "which permitted peers have a
    container" come from that one snapshot plus the same DB access rules
    `get_accessible_agents` applies (admin ⇒ every container, orphans included;
    else owned or shared).
    """
    states = agent_container_states()
    if states is None:
        raise HTTPException(
            status_code=503,
            detail="Docker could not be read; the permitted agents cannot be verified",
        )
    if agent_name not in states:
        raise HTTPException(status_code=404, detail="Agent not found")

    permitted_list = db.get_permitted_agents(agent_name)
    user_data = db.get_user_by_username(current_user.username)
    is_admin = bool(user_data) and user_data["role"] == "admin"
    all_metadata = db.get_all_agent_metadata(user_data.get("email")) if user_data else {}
    reach = principal_reach(current_user)  # an agent key lists its reach (trinity-enterprise#872)

    permitted_agents = []
    available_agents = []
    for name in sorted(states):
        if name == agent_name or not user_data:
            continue
        if reach is not None and name not in reach:
            continue
        metadata = all_metadata.get(name)
        if metadata:
            visible = (is_admin
                       or metadata.get("owner_username") == current_user.username
                       or bool(metadata.get("is_shared_with_user")))
        else:
            visible = is_admin  # an orphan container: admin only, as today
        if not visible:
            continue
        agent_info = {"name": name, "status": states[name], "permitted": name in permitted_list}
        available_agents.append(agent_info)

    # trinity#4577: after the row filtering above, so the batch covers only listed rows.
    owner_access = _owner_access(agent_name, [a["name"] for a in available_agents], current_user)
    for agent_info in available_agents:
        if owner_access is not None:
            agent_info["owner_has_access"] = owner_access[agent_info["name"]]
        if agent_info["permitted"]:
            permitted_agents.append(agent_info)

    return {
        "source_agent": agent_name,
        "permitted_agents": permitted_agents,
        "available_agents": available_agents,
    }


async def set_agent_permissions_logic(
    agent_name: str,
    body: dict,
    current_user: User,
    request: Request
) -> dict:
    """
    Set permissions for an agent (full replacement).

    Body:
    - permitted_agents: List of agent names to permit
    """
    # Only owner or admin can modify permissions
    if not (db.can_user_share_agent(current_user.username, agent_name) and agent_may_reach(current_user, agent_name, manage=True)):
        raise HTTPException(status_code=403, detail="Only the owner can modify agent permissions")

    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    permitted_agents = body.get("permitted_agents", [])

    # Validate all target agents exist and are accessible
    for target in permitted_agents:
        if not (db.can_user_access_agent(current_user.username, target) and agent_may_reach(current_user, target)):
            raise HTTPException(
                status_code=400,
                detail=f"Agent '{target}' does not exist or is not accessible"
            )

    # trinity#4577: new targets the agent's owner cannot use are refused.
    await asyncio.to_thread(_refuse_unusable_new_targets, agent_name, permitted_agents)

    # Set permissions
    db.set_agent_permissions(agent_name, permitted_agents, current_user.username)

    return {
        "status": "updated",
        "source_agent": agent_name,
        "permitted_count": len(permitted_agents)
    }


async def add_agent_permission_logic(
    agent_name: str,
    target_agent: str,
    current_user: User,
    request: Request
) -> dict:
    """
    Add permission for an agent to communicate with another agent.
    """
    # Only owner or admin can modify permissions
    if not (db.can_user_share_agent(current_user.username, agent_name) and agent_may_reach(current_user, agent_name, manage=True)):
        raise HTTPException(status_code=403, detail="Only the owner can modify agent permissions")

    # Verify source agent exists
    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Verify target agent exists and is accessible
    if not (db.can_user_access_agent(current_user.username, target_agent) and agent_may_reach(current_user, target_agent)):
        raise HTTPException(status_code=400, detail=f"Target agent '{target_agent}' does not exist or is not accessible")

    # Can't permit self
    if agent_name == target_agent:
        raise HTTPException(status_code=400, detail="Agent cannot be permitted to call itself")

    # trinity#4577: a target the agent's owner cannot use is refused.
    await asyncio.to_thread(_refuse_unusable_target, agent_name, target_agent)

    # Add permission
    result = db.add_agent_permission(agent_name, target_agent, current_user.username)

    if result:
        return {"status": "added", "source_agent": agent_name, "target_agent": target_agent}
    else:
        return {"status": "already_exists", "source_agent": agent_name, "target_agent": target_agent}


async def remove_agent_permission_logic(
    agent_name: str,
    target_agent: str,
    current_user: User,
    request: Request
) -> dict:
    """
    Remove permission for an agent to communicate with another agent.
    """
    # Only owner or admin can modify permissions
    if not (db.can_user_share_agent(current_user.username, agent_name) and agent_may_reach(current_user, agent_name, manage=True)):
        raise HTTPException(status_code=403, detail="Only the owner can modify agent permissions")

    # Verify source agent exists
    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Remove permission
    removed = db.remove_agent_permission(agent_name, target_agent)

    if removed:
        return {"status": "removed", "source_agent": agent_name, "target_agent": target_agent}
    else:
        return {"status": "not_found", "source_agent": agent_name, "target_agent": target_agent}
