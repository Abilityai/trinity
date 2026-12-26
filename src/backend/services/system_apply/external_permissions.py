"""A manifest's `permissions.external`: edges from a member to agents outside it.

`explicit:` and the presets name members of the same manifest only, so an edge
from a member to an agent of ANOTHER system could only be granted by hand
(`POST /api/agents/{agent}/permissions/{target}`) and no apply reproduced it.
`permissions.external` declares those edges::

    permissions:
      external:
        steward: [ops-agent, knowledge-base]   # member -> agents outside this manifest

Authority is the grant route's, edge by edge, never broader:

* the caller is a PERSON (`dependencies.is_person_principal`, the route's
  `require_person`; an agent key never grants an edge, trinity-enterprise#69);
* the caller may manage the SOURCE (`can_user_share_agent` +
  `agent_may_reach(manage=True)`). Apply's member gates already hold a member
  to that predicate, and a member deploy or apply creates is the caller's own;
* the TARGET exists (an owner row) and the caller may access it
  (`can_user_access_agent` + `agent_may_reach`). A target that does not exist
  and one the caller cannot access get ONE text, the route's own, so the
  refusal is no existence oracle (Invariant #8).

Writes are additive (`add_agent_permission`) and audited with the route's
verb (`permission_grant`), the system named in the row's details. Nothing here
removes an edge: an undeclared edge to a non-member is never read as drift,
reported or revoked, as apply already treats every edge leaving the system.

* `parse` — the shape, refused by name at parse time.
* `validate` — sources are deployed members, targets valid names outside the
  manifest.
* `edges` — `[(source agent name, target)]` over a name map.
* `principal_refusal` / `target_refusal` — the authority checks above.
* `deploy_refusals` / `deploy` — create mode's preflight and phase.
* `audit_grant` — the per-edge audit row.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Dict, List, Optional, Tuple

from database import db

logger = logging.getLogger(__name__)

FIELD = "permissions"
MISSING_CODE = "external_permission_missing"
UNAVAILABLE_CODE = "external_permission_target_unavailable"
PERSON_CODE = "external_permission_requires_person"
DEPLOY_REFUSED_CODE = "external_permission_refused"

SHAPE_ERROR = ("permissions.external must be a map of member name to a list of agent "
               "names outside this manifest")
PERSON_REFUSAL = ("Granting a permission edge is human-only; an agent key or another "
                  "non-person credential cannot declare permissions.external")
UNAVAILABLE_REMEDY = ("Check the agent name, have its owner share it with you, or remove it "
                      "from permissions.external.")
MISSING_NOTE = "an edge to an agent outside this system (permissions.external)"


def unavailable_detail(target: str) -> str:
    """The grant route's own text, byte for byte, for a target that does not
    exist AND for one the caller may not access."""
    return f"Target agent '{target}' does not exist or is not accessible"


def parse(value) -> Optional[Dict[str, List[str]]]:
    """`{member: [agent, ...]}`; a null list is no edges. Duplicate targets
    collapse, first occurrence wins. Anything else is refused by name."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError(SHAPE_ERROR)
    out: Dict[str, List[str]] = {}
    for source, targets in value.items():
        if targets is None:
            targets = []
        if not isinstance(targets, list) or not all(isinstance(t, str) for t in targets):
            raise ValueError(SHAPE_ERROR)
        out[str(source)] = list(dict.fromkeys(targets))
    return out


def validate(manifest, member_names: Dict[str, str], name_re) -> None:
    """Static checks: a source is a deployed member; a target is a valid agent
    name and not a member of this manifest (an edge between members belongs in
    `explicit:` or a preset, where its name follows `naming:`)."""
    external = manifest.permissions.external if manifest.permissions else None
    if not external:
        return
    members = set(member_names.values())
    for source, targets in external.items():
        if source not in manifest.agents:
            raise ValueError(f"Unknown agent in permissions.external: {source}")
        if not manifest.agents[source].deploy:
            raise ValueError(
                f"permissions.external names declared-only member '{source}' (deploy: false): "
                f"a member that is not deployed can neither call nor be called")
        for target in targets:
            if not name_re.match(target):
                raise ValueError(f"Invalid agent name in permissions.external: '{target}'")
            if target in members:
                raise ValueError(
                    f"permissions.external target '{target}' is a member of this manifest: "
                    f"declare an edge between members under permissions.explicit or a preset")


def edges(agent_names: Dict[str, str], permissions) -> List[Tuple[str, str]]:
    """`[(source agent name, target)]` in declaration order, for the sources
    present in `agent_names` (a partial deploy's created map writes only
    what exists)."""
    external = getattr(permissions, "external", None) if permissions else None
    out: List[Tuple[str, str]] = []
    for source_short, targets in (external or {}).items():
        source = agent_names.get(source_short)
        if not source:
            continue
        out.extend((source, t) for t in targets if t != source)
    return out


def targets_by_short(permissions) -> Dict[str, List[str]]:
    external = getattr(permissions, "external", None) if permissions else None
    return dict(external or {})


def principal_refusal(current_user) -> Optional[str]:
    """None when the caller is a person (the grant route's `require_person`)."""
    from dependencies import is_person_principal
    if is_person_principal(current_user) and not getattr(current_user, "vouched_source_agent", None):
        return None
    return PERSON_REFUSAL


def target_refusal(current_user, target: str) -> Optional[str]:
    """None when the caller may grant an edge INTO `target`; else the route's
    uniform text. Raises on a failed read (the caller decides: apply blocks
    retryably, deploy refuses)."""
    from dependencies import agent_may_reach
    exists = db.get_agent_owner(target) is not None
    if (exists and db.can_user_access_agent(current_user.username, target)
            and agent_may_reach(current_user, target)):
        return None
    return unavailable_detail(target)


def deploy_refusals(agent_names: Dict[str, str], permissions,
                    current_user) -> List[Tuple[str, str, str]]:
    """Create mode's preflight: `[(source, target, reason)]` for every edge the
    caller may not grant. A failed read refuses (fail closed)."""
    wanted = edges(agent_names, permissions)
    if not wanted:
        return []
    refused_principal = principal_refusal(current_user)
    if refused_principal:
        return [(s, t, refused_principal) for s, t in wanted]
    out: List[Tuple[str, str, str]] = []
    for source, target in wanted:
        try:
            reason = target_refusal(current_user, target)
        except Exception as e:  # noqa: BLE001 — never "may grant" on a failed read
            logger.warning("permissions.external: could not check %s -> %s (%s)",
                           source, target, type(e).__name__)
            reason = f"Could not check whether '{target}' may be granted ({type(e).__name__}); retry"
        if reason:
            out.append((source, target, reason))
    return out


async def audit_grant(source: str, target: str, system_name: str, actor_user: Any, *,
                      request: Any = None) -> None:
    """The route's `permission_grant` row, naming the manifest as the door.
    Best-effort: the edge has committed; a failed audit is logged."""
    from services.platform_audit_service import AuditEventType, platform_audit_service
    client = getattr(request, "client", None)
    try:
        await platform_audit_service.log(
            event_type=AuditEventType.AUTHORIZATION,
            event_action="permission_grant",
            source="api",
            actor_user=actor_user,
            actor_ip=getattr(client, "host", None) if client else None,
            endpoint=(getattr(request, "scope", None) or {}).get("path") if request else None,
            request_id=getattr(getattr(request, "state", None), "request_id", None),
            target_type="agent",
            target_id=source,
            details={"target_agent": target, "via": "system_manifest", "system": system_name},
        )
    except Exception:  # noqa: BLE001
        logger.warning("permission grant audit failed for %s -> %s", source, target)


def grant(source: str, target: str, actor_username: str) -> Tuple[bool, bool]:
    """`(stored, added)`: the edge is stored after this call, and whether this
    call added it (an existing edge is idempotent, never re-written)."""
    added = db.add_agent_permission(source, target, actor_username) is not None
    return added or bool(db.is_agent_permitted(source, target)), added


async def deploy(agent_names: Dict[str, str], permissions, system_name: str, current_user,
                 request) -> Tuple[int, List[str]]:
    """Create mode's phase, AFTER the intra-system matrix (a full replacement
    per source) so nothing it writes is cleared. Returns the edges stored and
    one warning per failed write."""
    count, warnings = 0, []
    for source, target in edges(agent_names, permissions):
        try:
            stored, added = await asyncio.to_thread(grant, source, target, current_user.username)
        except Exception as e:  # noqa: BLE001 — best-effort once agents exist (ent#125)
            warnings.append(f"Failed to grant '{source}' -> '{target}' (permissions.external): "
                            f"{type(e).__name__}")
            continue
        if stored:
            count += 1
        if added:
            logger.info("Granted %s permission to call %s (permissions.external)", source, target)
            await audit_grant(source, target, system_name, current_user, request=request)
    return count, warnings
