# mcp: files.ts (share_file → /shared-files) + permissions.ts (get_agent_permissions → /permissions?strict=true, ent#991; the permission writes are deliberately unexposed — granting an edge is human-only) + pipelines.ts (list_agent_pipelines, get_agent_pipeline_state → /files) + metrics.ts (refresh_metric_definitions → /metrics/definitions/refresh, ent#478; get_metrics → /metrics — ent#479, and another agent's with `agent` through a permission grant, ent#727; get_objectives → /objectives, ent#666; the metric declaration routes (/metrics/declarations, ent#1006) are deliberately unexposed — an agent edits its own template.yaml in-container and calls refresh_metric_definitions; the definitions READ is deliberately unexposed — get_metrics carries each definition — not forgotten; the peer-skill grant routes, ent#662, are deliberately unexposed — granting is admin + interactive, human-only; the peer-skill enforcement read, ent#925, is deliberately unexposed — it is the Permissions panel's line, answered only for a person who may manage the agent's skills)
"""Agent file management, info, and folder endpoints."""
import logging
import os
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.exc import DBAPIError, OperationalError

from models import User
from database import db
from dependencies import get_current_user, AuthorizedAgentByName, OwnedAgentByName, require_person_or_capability, reject_agent_principal, assert_agent_owner, assert_own_agent, is_interactive_principal, require_admin, reject_non_interactive_principal, require_person, is_person_principal, can_manage_agent_skills
from services.tool_access_guard import assert_tool_allowed
from services.agent_auth import agent_httpx_client
from services import (
    agent_skills_listing,
    canon_roles_service,
    metric_access_service,
    metric_read_service,
    objective_join_service,
    objectives_read_budget,
    peer_skill_policy,
    rate_limiter,
    skill_gate_map_service,
    wake_policy,
)
from services.docker_service import get_agent_container, kind_from_labels
from services.docker_utils import container_reload
from services.agent_service import (
    agent_reach_logic,
    get_agent_permissions_logic,
    set_agent_permissions_logic,
    add_agent_permission_logic,
    remove_agent_permission_logic,
    get_agent_folders_logic,
    update_agent_folders_logic,
    get_available_shared_folders_logic,
    get_folder_consumers_logic,
    list_agent_files_logic,
    download_agent_file_logic,
    delete_agent_file_logic,
    preview_agent_file_logic,
    update_agent_file_logic,
    create_agent_folder_logic,
    get_file_sharing_status_logic,
    set_file_sharing_status_logic,
)
from models import (
    CanonRolesRead,
    CreateFolderRequest,
    FileUpdateRequest,
    MetricDeclarationRequest,
    ObjectiveJoinRead,
    PeerSkillEnforcementResponse,
    ShareFileMcpRequest,
    ShareFileResponse,
    SharedFileInfo,
    SharedFilesList,
)
from services.agent_shared_files_service import (
    create_share,
    build_download_url,
    MAX_AGENT_QUOTA_BYTES,
)
from services.idempotency_service import EffectInProgressError, EffectUnguardedError
from services.platform_audit_service import platform_audit_service, AuditEventType

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/agents", tags=["agents"])

# Per-agent READ rate. Four times the write limit: every consumer polls (the
# tiles, the dashboard bind, N open tabs at a 30 s cadence), so the ceiling has
# to clear normal traffic by a wide margin and still stop a runaway
# `get_metrics` loop from pinning the store with 50-metric reads (TD-6).
METRICS_READ_RATE_LIMIT = int(os.getenv("METRICS_READ_RATE_LIMIT", "240"))
METRICS_READ_RATE_WINDOW = 60  # seconds

# The objective join gets its OWN, much lower ceiling (ent#666): the key, the
# limit and the window live in `services/objectives_read_budget.py`, because
# the Workspace role card draws on the same bucket (ent#676).


# ============================================================================
# Info Endpoints
# ============================================================================

@router.get("/{agent_name}/playbooks")
async def get_agent_playbooks_endpoint(
    agent_name: AuthorizedAgentByName,
    request: Request,
    last_known: bool = Query(
        False,
        description="trinity-enterprise#754: when the agent is stopped or "
                    "unreachable, answer with its last successful listing, "
                    "labelled `last_known: {captured_at, reason}`",
    ),
):
    """
    Get available skills (playbooks) from an agent's .claude/skills/ directory.

    Returns skill metadata parsed from SKILL.md YAML frontmatter. Every live
    answer is also kept as the agent's last-known listing; `last_known=true`
    opts into it for a stopped agent (`services/agent_skills_listing.py`).
    """
    try:
        return await agent_skills_listing.list_skills(agent_name, last_known=last_known)
    except agent_skills_listing.SkillsListUnavailable as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)
    except Exception as e:
        logger.error(f"Failed to fetch playbooks for agent {agent_name}: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to fetch playbooks ({e.__class__.__name__} — details in backend logs)",
        )


@router.get("/{agent_name}/info")
async def get_agent_info_endpoint(
    agent_name: AuthorizedAgentByName,
    request: Request
):
    """Get template info and metadata for an agent, plus its wake policy.

    ent#1102: the `wake_on_ending` block is stamped on EVERY answer, including
    the stopped-agent and degraded-template branches below. The policy is a
    platform fact that does not depend on the container being up — and a
    stopped agent is exactly the state an owner is in when they are wondering
    why nothing woke up.
    """
    info = await _agent_template_info(agent_name, request)
    verdict = wake_policy.resolve(agent_name)
    info["wake_on_ending"] = {"effective": verdict.enabled, "source": verdict.source}
    return info


async def _agent_template_info(agent_name: str, request: Request) -> dict:
    """The template metadata itself, from the agent server or from the labels."""
    import httpx

    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    await container_reload(container)

    if container.status != "running":
        labels = container.labels
        return {
            "has_template": bool(labels.get("trinity.template")),
            "agent_name": agent_name,
            "template_name": labels.get("trinity.template", ""),
            "resources": {
                "cpu": labels.get("trinity.cpu", ""),
                "memory": labels.get("trinity.memory", "")
            },
            "kind": kind_from_labels(labels),
            "status": "stopped",
            "message": "Agent is stopped. Start the agent to see full template info."
        }

    try:
        agent_url = f"http://agent-{agent_name}:8000/api/template/info"
        async with agent_httpx_client(agent_name, timeout=10.0) as client:
            response = await client.get(agent_url)
            if response.status_code == 200:
                data = response.json()
                data["status"] = "running"
                # #2104: the agent-server on older base images still returns a
                # `type` read from template.yaml — strip it here so the retired
                # field never reaches the UI/MCP without forcing image rebuilds.
                data.pop("type", None)
                # trinity-enterprise#1007: the label is the record, not the template.
                data["kind"] = kind_from_labels(container.labels)
                return data
            else:
                labels = container.labels
                return {
                    "has_template": bool(labels.get("trinity.template")),
                    "agent_name": agent_name,
                    "template_name": labels.get("trinity.template", ""),
                    "resources": {
                        "cpu": labels.get("trinity.cpu", ""),
                        "memory": labels.get("trinity.memory", "")
                    },
                    "kind": kind_from_labels(labels),
                    "status": "running",
                    "message": "Template info endpoint not available in this agent version"
                }
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail="Agent is starting up, please try again")
    except Exception as e:
        logger.warning(f"Could not fetch template info for agent {agent_name}: {e}", exc_info=True)
        labels = container.labels
        return {
            "has_template": bool(labels.get("trinity.template")),
            "agent_name": agent_name,
            "template_name": labels.get("trinity.template", ""),
            "resources": {
                "cpu": labels.get("trinity.cpu", ""),
                "memory": labels.get("trinity.memory", "")
            },
            "kind": kind_from_labels(labels),
            "status": "running",
            # py/stack-trace-exposure (ent#1117, the #1917 pattern).
            "message": (
                f"Could not fetch template info "
                f"({e.__class__.__name__} — details in backend logs)"
            ),
        }


# ============================================================================
# Files Endpoints
# ============================================================================

@router.get("/{agent_name}/files")
async def list_agent_files_endpoint(
    agent_name: str,
    request: Request,
    path: str = "/home/developer",
    show_hidden: bool = False,
    current_user: User = Depends(get_current_user)
):
    """List files in the agent's workspace directory.

    Args:
        path: Directory path to list (default: /home/developer)
        show_hidden: If True, include hidden files (starting with .)
    """
    return await list_agent_files_logic(agent_name, path, current_user, request, show_hidden)


@router.get("/{agent_name}/files/download")
async def download_agent_file_endpoint(
    agent_name: str,
    request: Request,
    path: str,
    current_user: User = Depends(get_current_user)
):
    """Download a file from the agent's workspace."""
    return await download_agent_file_logic(agent_name, path, current_user, request)


@router.get("/{agent_name}/files/preview")
async def preview_agent_file_endpoint(
    agent_name: str,
    request: Request,
    path: str,
    current_user: User = Depends(get_current_user)
):
    """Get file with proper MIME type for preview (images, video, audio, etc.)."""
    return await preview_agent_file_logic(agent_name, path, current_user, request)


@router.delete("/{agent_name}/files")
async def delete_agent_file_endpoint(
    agent_name: str,
    request: Request,
    path: str,
    current_user: User = Depends(get_current_user)
):
    """Delete a file or directory from the agent's workspace."""
    return await delete_agent_file_logic(agent_name, path, current_user, request)


@router.put("/{agent_name}/files")
async def update_agent_file_endpoint(
    agent_name: str,
    request: Request,
    path: str,
    body: FileUpdateRequest,
    current_user: User = Depends(get_current_user)
):
    """Update a file's content in the agent's workspace.

    Args:
        path: File path to update
        body: Request body with content
    """
    return await update_agent_file_logic(agent_name, path, body.content, current_user, request)


@router.post("/{agent_name}/files/mkdir")
async def create_agent_folder_endpoint(
    agent_name: str,
    request: Request,
    body: CreateFolderRequest,
    current_user: User = Depends(get_current_user)
):
    """Create a new directory in the agent's workspace (#37).

    Args:
        body: Request body with the directory path to create
    """
    return await create_agent_folder_logic(agent_name, body.path, current_user, request)


# ============================================================================
# Agent Permissions Endpoints
# ============================================================================

@router.get("/{agent_name}/permissions")
async def get_agent_permissions(
    agent_name: str,
    request: Request,
    strict: bool = Query(
        False,
        description=(
            "503 when Docker cannot be read, instead of an answer with no peers "
            "(trinity-enterprise#815)."
        ),
    ),
    current_user: User = Depends(get_current_user)
):
    """Get permissions for an agent."""
    return await get_agent_permissions_logic(agent_name, current_user, strict=strict)


@router.get("/{agent_name}/reach/{target}")
async def get_agent_reach(
    agent_name: str,
    target: str,
    current_user: User = Depends(get_current_user),
):
    """May `agent_name` call `target` — the edge or the spawn record, decided
    from the database, never from the container list (trinity-enterprise#629).
    The MCP layer's agent-to-agent gate reads this."""
    return agent_reach_logic(agent_name, target, current_user)


@router.put("/{agent_name}/permissions", dependencies=[Depends(require_person)])
async def set_agent_permissions(
    agent_name: str,
    request: Request,
    body: dict,
    current_user: User = Depends(get_current_user)
):
    """Set permissions for an agent (full replacement)."""
    # trinity-enterprise#69 Part 2: permission grants are human-only — a
    # parent agent must never delegate/re-grant its control to other agents.
    reject_agent_principal(current_user)
    result = await set_agent_permissions_logic(agent_name, body, current_user, request)
    await platform_audit_service.log(
        event_type=AuditEventType.AUTHORIZATION,
        event_action="permissions_set",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request.client else None,
        target_type="agent",
        target_id=agent_name,
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
        details={"targets": body.get("permitted_agents", [])},
    )
    return result


@router.post("/{agent_name}/permissions/{target_agent}", dependencies=[Depends(require_person)])
async def add_agent_permission(
    agent_name: str,
    target_agent: str,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Add permission for an agent to communicate with another agent."""
    # trinity-enterprise#69 Part 2: permission grants are human-only.
    reject_agent_principal(current_user)
    result = await add_agent_permission_logic(agent_name, target_agent, current_user, request)
    await platform_audit_service.log(
        event_type=AuditEventType.AUTHORIZATION,
        event_action="permission_grant",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request.client else None,
        target_type="agent",
        target_id=agent_name,
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
        details={"target_agent": target_agent},
    )
    return result


@router.delete("/{agent_name}/permissions/{target_agent}", dependencies=[Depends(require_person)])
async def remove_agent_permission(
    agent_name: str,
    target_agent: str,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Remove permission for an agent to communicate with another agent."""
    # trinity-enterprise#69 Part 2: permission revokes are human-only.
    reject_agent_principal(current_user)
    result = await remove_agent_permission_logic(agent_name, target_agent, current_user, request)
    await platform_audit_service.log(
        event_type=AuditEventType.AUTHORIZATION,
        event_action="permission_revoke",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request.client else None,
        target_type="agent",
        target_id=agent_name,
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
        details={"target_agent": target_agent},
    )
    return result


# ============================================================================
# Per-skill grants over an edge (abilityai/trinity-enterprise#662)
# ============================================================================

@router.get("/{agent_name}/peer-skills")
async def get_agent_peer_skills(
    agent_name: AuthorizedAgentByName,
    current_user: User = Depends(get_current_user),
):
    """Per permitted target the viewer may open: the library-assigned skills on
    it and whether this agent may run each. A peer may run what an agent
    declares; what an admin assigned needs a grant — `not_granted` counts what
    the edge does not reach."""
    return peer_skill_policy.peer_skills_view(agent_name, viewer=current_user)


@router.get("/{agent_name}/peer-skills/enforcement", response_model=PeerSkillEnforcementResponse)
async def get_agent_peer_skill_enforcement(
    agent_name: AuthorizedAgentByName,
    current_user: User = Depends(get_current_user),
):
    """Does this agent hold peer skill grants inside itself
    (abilityai/trinity-enterprise#925)? For the Permissions panel's one line:
    `reachable` when a peer could reach one of its library skills without a
    grant, and the in-agent hook's state (ent#754) then. Answered only for a
    person who may manage the agent's skills — one `/health` read per panel
    load, and only when reachable; everyone else gets nulls."""
    if not (is_person_principal(current_user) and can_manage_agent_skills(current_user, agent_name)):
        return {"reachable": None, "hook": None}
    reachable = peer_skill_policy.could_reach(agent_name)
    hook = await skill_gate_map_service.hook_status(agent_name) if reachable else None
    return {"reachable": reachable, "hook": hook}


async def _set_peer_skill_grant(agent_name: str, target: str, skill: str, granted: bool,
                                request: Request, admin_user: User) -> dict:
    # The GRANT half of grant-vs-use: an admin, signed in as a person. An MCP
    # key — any scope — is refused (require_admin already refuses agent keys).
    reject_non_interactive_principal(admin_user)
    try:
        result = peer_skill_policy.set_grant(agent_name, target, skill, granted, admin_user.username)
    except peer_skill_policy.PeerSkillGrantRefused as e:
        raise HTTPException(status_code=e.status_code, detail=e.as_detail())
    if result["changed"]:
        try:  # best-effort: the grant has already committed
            await platform_audit_service.log(
                event_type=AuditEventType.AUTHORIZATION,
                event_action="peer_skill_grant" if granted else "peer_skill_revoke",
                source="api",
                actor_user=admin_user,
                actor_ip=request.client.host if request.client else None,
                endpoint=request.scope["path"],
                request_id=getattr(request.state, "request_id", None),
                target_type="agent",
                target_id=target,
                details={"caller": agent_name, "skill": skill, "granted": granted},
            )
        except Exception:  # noqa: BLE001
            logger.warning("peer-skill audit failed for %s -> %s", agent_name, target)
    return result


@router.put("/{agent_name}/peer-skills/{target}/{skill}")
async def grant_agent_peer_skill(
    agent_name: str,
    target: str,
    skill: str,
    request: Request,
    admin_user: User = Depends(require_admin),
):
    """Let `agent_name` run the library skill `skill` on `target` over their
    edge. Idempotent; the answer carries the consent line."""
    return await _set_peer_skill_grant(agent_name, target, skill, True, request, admin_user)


@router.delete("/{agent_name}/peer-skills/{target}/{skill}")
async def revoke_agent_peer_skill(
    agent_name: str,
    target: str,
    skill: str,
    request: Request,
    admin_user: User = Depends(require_admin),
):
    """Take the grant back. Idempotent."""
    return await _set_peer_skill_grant(agent_name, target, skill, False, request, admin_user)


# ============================================================================
# Custom Metrics Endpoints
# ============================================================================

@router.get("/{agent_name}/metrics")
async def get_agent_metrics(
    agent_name: AuthorizedAgentByName,
    request: Request,
    window: str = "auto",
    since: Optional[str] = None,
    until: Optional[str] = None,
    metric: Optional[str] = None,
    include_retired: bool = False,
    series_limit: int = Query(
        metric_read_service.DEFAULT_SERIES_LIMIT,
        ge=1,
        le=metric_read_service.MAX_SERIES_LIMIT,
    ),
    current_user: User = Depends(get_current_user),
):
    """The agent's recorded business metrics, with freshness (ent#479).

    Same URL as the `metrics.json` proxy it replaces, re-backed by the ent#478
    point store: declared definitions (ent#477) joined to the points recorded
    under their names, with ONE stale rule —
    `now - last_point_at > 2 x cadence`, and never stale without a declared
    cadence. `metrics.json` is superseded; an agent still writing one gets the
    D-010 compatibility finding echoed in `findings[]` rather than having that
    file served as a current number.

    **Store-only.** No container is contacted, so a STOPPED agent answers
    exactly like a running one — the legacy proxy returned "Agent must be
    running to read metrics", which made every number disappear at the moment
    an operator most wanted to know what it had been.

    Gate order (Invariant #8): the uniform-404 dependency decides access
    first, then the metric-read gate — an agent-scoped key reads its own
    numbers, and another agent's only while it holds an `agent_permissions`
    grant on it (ent#727, the edge `chat_with_agent` uses). A cross-agent read
    is charged to the CALLER's rate budget and audited with the reader.
    """
    reader = _metric_read_gate(current_user, agent_name)

    rate_limiter.enforce(
        f"agent_metrics_read_by:{reader}" if reader
        else f"agent_metrics_read:{agent_name}",
        METRICS_READ_RATE_LIMIT,
        METRICS_READ_RATE_WINDOW,
        detail="Metric read rate limit exceeded for this agent.",
    )
    if reader:
        await _audit_cross_read(reader, agent_name, "metrics",
                                current_user, request)

    policy = _metric_policy()
    findings, evaluated_at = _metric_findings(agent_name)

    try:
        return metric_read_service.read_agent_metrics(
            agent_name,
            window=window,
            since=since,
            until=until,
            metric=metric,
            include_retired=include_retired,
            series_limit=series_limit,
            findings=findings,
            findings_evaluated_at=evaluated_at,
            policy=policy,
            retention_days=policy.get("retention_days"),
        )
    except metric_read_service.MetricReadError as e:
        # Named 422s, never a generic 500 (Bar 6). Deliberately NOT a 404:
        # the MCP error classifier reads 404 as "not authorized" (the #186
        # uniform-404 convention), so an undeclared metric would tell the
        # agent it lacks access to its own agent.
        raise HTTPException(
            status_code=422,
            detail={"reason": e.reason, "message": e.message, **e.extra},
        )
    except (OperationalError, DBAPIError) as e:
        logger.error("[Metrics] Read failed for %s: %s", agent_name, e)
        raise HTTPException(
            status_code=503,
            detail="metric_store_unavailable",
            headers={"Retry-After": "30"},
        )


@router.get("/{agent_name}/canon/roles", response_model=CanonRolesRead)
async def get_agent_canon_roles(
    agent_name: AuthorizedAgentByName,
    current_user: User = Depends(get_current_user),
):
    """The seats this agent's canon defines — `<canon>/roles/*.yaml` with each
    file's id, `title` and `updated` stamp (trinity-enterprise#817).

    Read from the agent's own container through the same door as its objectives,
    and drawing on the same per-agent budget (`objectives_read_budget`), because
    it is the same kind of fan-out against the same container. An agent key reads
    only its own canon. OSS-core (operator ruling 2026-10-06).
    """
    assert_own_agent(current_user, agent_name, detail="Agent-scoped key may only read its own canon")
    objectives_read_budget.enforce(
        agent_name,
        detail="Canon read rate limit exceeded for this agent.",
    )
    return await canon_roles_service.read_canon_roles(agent_name)


@router.get("/{agent_name}/objectives", response_model=ObjectiveJoinRead)
async def get_agent_objectives(
    agent_name: AuthorizedAgentByName,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """What this agent is supposed to move, and where it is (ent#666).

    One read of target vs actual with freshness: the objective files in the
    agent's own canon (framework §3.4) joined to the declared-metric registry
    (ent#477) and the point store (ent#478), judged by the ONE stale rule
    (ent#479). The role card, the project view (ent#661 v3) and proactivity all consume this
    — a second join anywhere is the defect ent#476 exists to remove.

    **Not store-only.** Unlike `/metrics`, this reads the objective FILES
    through the agent door, because files are truth and they live in the
    container (framework E7/E13). A stopped agent therefore answers
    `unavailable: agent_stopped` with copy naming the fix, rather than a number
    that was true once. That container cost is why this route has its own,
    much lower rate limit.

    Gate order (Invariant #8): the uniform-404 dependency decides access first,
    then the agent self-gate — an agent-scoped key reads only its own
    objectives — then the limiter, keyed on the name the gate has already
    validated.

    Every failure below transport is a NAMED field on a 200: `unavailable`,
    `source.*`, and `findings[]` sentences an operator can act on. An objective
    naming an undeclared metric comes back with that finding, never a blank.
    """
    # --- self-gate (after access, before any read) --------------------------
    # For an agent key this is the `/metrics` spelling, so the two reads agree
    # on who "itself" is. The system key is held to `trinity-system` here
    # (trinity-enterprise#719); `/metrics` reads it as it reads any principal
    # that is not an agent key, through the access dependency alone.
    assert_own_agent(current_user, agent_name, detail="Agent-scoped key may only read its own objectives")

    objectives_read_budget.enforce(
        agent_name,
        detail="Objective read rate limit exceeded for this agent.",
    )

    # ent#727: a metric served by an agent THIS agent holds a grant on may
    # resolve — but only where the principal asking may see that agent too.
    def _can_view(target: str) -> bool:
        return bool(db.can_user_access_agent(current_user.username, target))

    try:
        result = await objective_join_service.read_objective_join(
            agent_name, can_view=_can_view)
    except (OperationalError, DBAPIError) as e:
        logger.error("[Objectives] Read failed for %s: %s", agent_name, e)
        raise HTTPException(
            status_code=503,
            detail="metric_store_unavailable",
            headers={"Retry-After": "30"},
        )

    served_by = {m.get("served_by")
                 for o in result.get("objectives") or []
                 for m in o.get("metrics") or []} - {None}
    for target in sorted(served_by):
        await _audit_cross_read(agent_name, target, "objectives",
                                current_user, request)
    return result


def _metric_read_gate(current_user: User, agent_name: str) -> Optional[str]:
    """The metric-read gate (ent#479 self-gate, widened by ent#727).

    Returns the READER's agent name for a cross-agent read, None for a self
    read or a principal that is not an agent key (JWT human, user key, the
    system key — all already decided by the access dependency). Raises the
    existing 403, message unchanged, when an agent key holds no grant.

    This check is the enforcement, not MCP's `checkAgentEdge` in front of it:
    an agent key resolves to its owner carrying the owner's access, so on an
    admin-owned install the dependency admits every agent. Do not remove it as
    redundant with the MCP layer.
    """
    reader = current_user.agent_name
    if not reader or reader == agent_name:
        return None
    if not metric_access_service.can_read_agent_metrics(reader, agent_name):
        logger.info("[Metrics] cross-agent read refused: %s -> %s (no grant)",
                    reader, agent_name)
        raise HTTPException(
            status_code=403,
            detail="Agent-scoped key may only read its own metrics",
        )
    return reader


async def _audit_cross_read(reader: str, agent_name: str, route: str,
                            current_user: User, request: Request) -> None:
    await metric_access_service.audit_cross_agent_read(
        reader, agent_name, route,
        actor_user=current_user,
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
    )


def _metric_findings(agent_name: str):
    """The persisted D-010 finding, echoed onto the read (TD-1).

    Read from the compatibility row rather than probed per request: a polled
    route may not `docker exec`, and a stopped agent has nothing to exec into.
    `findings_evaluated_at` is returned alongside so that "no finding" can be
    told from "not evaluated yet" — an empty list with no timestamp means the
    compat collector has not run since the upgrade, not that the agent is
    clean.
    """
    try:
        result = db.get_compatibility_result(agent_name)
    except Exception as e:  # noqa: BLE001 — a missing report is not a failure
        logger.debug("[Metrics] No compatibility result for %s: %s",
                     agent_name, e)
        return [], None
    if not result:
        return [], None
    findings = []
    for check in result.get("checks") or []:
        if check.get("id") == "D-010" and check.get("status") == "fail":
            findings.append({
                "code": "metrics_json_superseded",
                "message": check.get("message"),
                "detail": check.get("detail"),
            })
    return findings, result.get("checked_at")


@router.get("/{agent_name}/metrics/definitions")
async def get_agent_metric_definitions(
    agent_name: AuthorizedAgentByName,
    request: Request,
    include_retired: bool = False,
    current_user: User = Depends(get_current_user),
):
    """The agent's DECLARED metric registry (ent#477).

    What `template.yaml metrics:` declares, as the backend reconciled it — not
    what the agent has measured (that is ent#478's `record_metrics` write path
    and ent#479's read). Retired definitions are the ones the template no
    longer declares; they are kept (points recorded under their name still need
    something to interpret them) and served only on request.

    Registered BEFORE nothing it could shadow: `/{agent_name}/metrics` is a
    sibling literal, not a catch-all, so ordering is not load-bearing here
    (Invariant #4 applies to `/{name}`-style parameterized prefixes).

    Gated like `/metrics` (ent#727): reading what another agent DECLARES is
    the same trust question as reading what it recorded, so an agent key
    reads its own definitions or those of an agent it holds a grant on.
    """
    from services import metric_registry

    reader = _metric_read_gate(current_user, agent_name)
    if reader:
        await _audit_cross_read(reader, agent_name, "definitions",
                                current_user, request)

    definitions = metric_registry.list_metric_definitions(
        agent_name, include_retired=include_retired
    )
    active = [d for d in definitions if d.get("status") == "active"]
    return {
        "agent_name": agent_name,
        # The empty state TEACHES the next action rather than returning a bare
        # list (Product Quality Bar 3): "no rows" and "no block" are different
        # situations and an operator cannot tell them apart from `[]`.
        "declared": bool(active),
        "definitions": definitions,
        "message": (
            None if active
            else "no metrics: block in template.yaml — declare one and pull, "
                 "restart the agent, or POST .../metrics/definitions/refresh"
        ),
        # The LIVE contract, read from settings rather than restated here:
        # a consumer that hard-codes these numbers is wrong the first time an
        # operator changes one. `enforced` is True as of ent#478 — the write
        # path validates against these very values — and `source` says which
        # tier supplied each, because "365 because nobody configured it" and
        # "365 because someone chose it" are different promises.
        "policy": _metric_policy(),
    }


def _metric_policy() -> dict:
    """The live metric-point policy, resolved through the settings chain.

    One reader for the two knobs ent#478 mints, so this block, the write path
    and `GET /api/settings/retention` cannot disagree about what is in force.
    """
    from services.settings_service import settings_service
    from routers import metric_points as _metric_points

    _, retention_source = settings_service.resolve_ops_setting("metrics_retention_days")
    _, cap_source = settings_service.resolve_ops_setting("metrics_daily_point_cap")

    # #3089: values come from the enforcing reader, so an unusable row reports
    # what the record route applies: the default cap, never "unlimited", and a
    # disabled window (0) for garbage, matching the sweep.
    return {
        "retention_days": _metric_points._ops_int("metrics_retention_days", 0),
        "retention_days_source": retention_source,
        "daily_point_cap": _metric_points._ops_int("metrics_daily_point_cap", 100000),
        "daily_point_cap_source": cap_source,
        "enforced": True,
        "enforced_by": "abilityai/trinity-enterprise#478",
    }


@router.post("/{agent_name}/metrics/definitions/refresh")
async def refresh_agent_metric_definitions(
    agent_name: AuthorizedAgentByName,
    request: Request,
):
    """Re-read the agent's `template.yaml` and reconcile its registry (ent#477).

    The third trigger, beside creation and the git hooks: an agent that edits
    its own `metrics:` block in-container and pushes is invisible to every
    backend git path, so this is how an author (or the agent itself, with its
    own scoped key) makes the registry agree with the file without a restart.

    A **use**, not a grant (Invariant #8): it re-reads the caller's own
    accessible agent's file and can reach no other agent, so `AuthorizedAgent
    ByName` is the right gate — the same principal can already `pull`.

    Running agents only (409). The stopped-agent read path spawns a throwaway
    container, and no request-triggered route may create a container as a side
    effect of a read.
    """
    from services import metric_registry

    try:
        summary = await metric_registry.refresh_from_running_agent(
            agent_name, source="refresh"
        )
    except metric_registry.RefreshUnavailable as e:
        # Named reasons, not a generic 500 (Bar 6). `agent_not_running` is a
        # 409 — the same code `pull` uses for "the agent is not in a state to
        # do this" — and an unreadable template is a 503: the registry is
        # untouched and a retry after fixing the YAML is the remedy.
        status_code = 409 if e.reason == "agent_not_running" else 503
        raise HTTPException(
            status_code=status_code,
            detail=e.message,
            headers={"X-Refresh-Unavailable": e.reason},
        )

    # `message` names a refused type change in words (#4585); it is added here,
    # not to `to_dict()`, whose key set is the documented summary.
    return {"success": True, **summary.to_dict(),
            "message": metric_registry.type_refusal_message(summary.type_change_refused)}


# ============================================================================
# Declaring metrics from the UI (trinity-enterprise#1006)
# ============================================================================
# The form edits the agent's `template.yaml` `metrics:` block — the template
# stays the single source of truth — and the registry is refreshed from the
# file it wrote. Owner tier: a person who owns the agent (or an admin), or an
# agent key holding `instructions.manage` bounded to its owner's agents. The
# write itself goes through the Files write, which applies the same tier to
# `template.yaml` (an instruction file, ent#820) and writes the audit row.

def _declaration_error(e) -> HTTPException:
    return HTTPException(
        status_code=e.status,
        detail={"code": e.code, "message": e.message, **e.extra},
    )


@router.get("/{agent_name}/metrics/declarations",
            dependencies=[Depends(require_person_or_capability("instructions.manage"))])
async def get_metric_declarations(agent_name: OwnedAgentByName):
    """What `template.yaml` declares, as written, for the declaration form.

    Unlike `/metrics/definitions` (the reconciled registry), this reads the
    live file, because the form edits the file. Carries `template_hash`, the
    compare-and-swap token every write must send back, and `editable` — a
    `metrics:` block in a layout the form cannot change safely says so here,
    before anyone fills in a form that could never be saved.
    """
    from services import metric_declaration_service as svc
    try:
        return await svc.read_editor(agent_name)
    except svc.DeclarationRefused as e:
        raise _declaration_error(e)


@router.post("/{agent_name}/metrics/declarations",
             dependencies=[Depends(require_person_or_capability("instructions.manage"))])
async def declare_metric(
    agent_name: OwnedAgentByName,
    body: MetricDeclarationRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Declare a metric: append one entry to `template.yaml metrics:`."""
    from services import metric_declaration_service as svc
    fields = body.model_dump(exclude={"base_hash"})
    try:
        return await svc.declare(agent_name, fields, body.base_hash,
                                 current_user=current_user, request=request)
    except svc.DeclarationRefused as e:
        raise _declaration_error(e)


@router.put("/{agent_name}/metrics/declarations/{metric_name}",
            dependencies=[Depends(require_person_or_capability("instructions.manage"))])
async def update_metric_declaration(
    agent_name: OwnedAgentByName,
    metric_name: str,
    body: MetricDeclarationRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Edit one declared metric. Name and type cannot change."""
    from services import metric_declaration_service as svc
    fields = body.model_dump(exclude={"base_hash"})
    try:
        return await svc.update(agent_name, metric_name, fields, body.base_hash,
                                current_user=current_user, request=request)
    except svc.DeclarationRefused as e:
        raise _declaration_error(e)


@router.get("/{agent_name}/metrics/declarations/{metric_name}/references",
            dependencies=[Depends(require_person_or_capability("instructions.manage"))])
async def get_metric_references(agent_name: OwnedAgentByName, metric_name: str):
    """What still uses this metric: recorded points, objectives, dashboard
    widgets and anything a registered provider reports. `unchecked` names
    the sources that could not be read — not evidence of no use."""
    from services import metric_declaration_service as svc
    return await svc.references(agent_name, metric_name)


@router.delete("/{agent_name}/metrics/declarations/{metric_name}",
               dependencies=[Depends(require_person_or_capability("instructions.manage"))])
async def retire_metric_declaration(
    agent_name: OwnedAgentByName,
    metric_name: str,
    request: Request,
    base_hash: str = Query(..., min_length=64, max_length=64),
    acknowledge_references: bool = Query(False),
    current_user: User = Depends(get_current_user),
):
    """Retire a metric: remove its entry from `template.yaml metrics:`.

    Recorded points are kept. A metric still in use (or whose use could not be
    checked) is refused as `metric_in_use` with the list, unless
    `acknowledge_references=true`.
    """
    from services import metric_declaration_service as svc
    try:
        return await svc.retire(agent_name, metric_name, base_hash,
                                acknowledge_references=acknowledge_references,
                                current_user=current_user, request=request)
    except svc.DeclarationRefused as e:
        raise _declaration_error(e)


# ============================================================================
# Shared Folders Endpoints
# ============================================================================

@router.get("/{agent_name}/folders")
async def get_agent_folders(
    agent_name: str,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Get shared folder configuration for an agent."""
    return await get_agent_folders_logic(agent_name, current_user)


@router.put("/{agent_name}/folders", dependencies=[Depends(require_person)])
async def update_agent_folders(
    agent_name: str,
    request: Request,
    body: dict,
    current_user: User = Depends(get_current_user)
):
    """Update shared folder configuration for an agent."""
    return await update_agent_folders_logic(agent_name, body, current_user, request)


@router.get("/{agent_name}/folders/available")
async def get_available_shared_folders(
    agent_name: str,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Get list of shared folders available for this agent to mount."""
    return await get_available_shared_folders_logic(agent_name, current_user)


@router.get("/{agent_name}/folders/consumers")
async def get_folder_consumers(
    agent_name: str,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Get list of agents that can consume this agent's shared folder."""
    return await get_folder_consumers_logic(agent_name, current_user)


# ============================================================================
# File Sharing (outbound) Endpoints — FILES-001 Step 2
# ============================================================================


@router.get("/{agent_name}/file-sharing")
async def get_agent_file_sharing(
    agent_name: str,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """
    Get the outbound file-sharing status for an agent.

    Returns:
    - enabled: bool — whether the toggle is on
    - volume_attached: bool — whether /home/developer/public is currently mounted
    - restart_required: bool — true when enabled != volume_attached
    - file_count / total_bytes / quota_bytes — placeholder zeros in Step 2;
      wired to agent_shared_files in Step 3
    """
    return await get_file_sharing_status_logic(agent_name, current_user)


@router.put("/{agent_name}/file-sharing", dependencies=[Depends(require_person)])
async def set_agent_file_sharing(
    agent_name: str,
    body: dict,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """
    Enable or disable outbound file sharing for an agent (owner-only).

    Body:
    - enabled: True/False

    Flipping the flag does NOT mount/unmount immediately — it sets
    restart_required. The next stop/start cycle triggers container
    recreation with the correct volume configuration.
    """
    return await set_file_sharing_status_logic(agent_name, body, current_user)


@router.post(
    "/{agent_name}/shared-files",
    response_model=ShareFileResponse,
    status_code=201,
)
async def share_agent_file(
    agent_name: str,
    body: ShareFileMcpRequest,
    current_user: User = Depends(get_current_user),
):
    """
    Mint a public download URL for a file the agent has written to its
    publish dir (/home/developer/public/). Called by the `share_file`
    MCP tool.

    Auth: owner/admin of the agent, OR agent-scoped MCP key whose
    agent_name matches the path. User-scoped MCP keys of non-owners
    are rejected.
    """
    # An agent-scoped key may share only from its OWN volume. Checked first so
    # the refusal names the rule; the owner gate below (narrowed to the agent's
    # reach since ent#629) would refuse a sibling too, less specifically.
    assert_own_agent(current_user, agent_name,
                     detail="Agent-scoped MCP key cannot share files for a different agent.")
    # trinity-enterprise#341: refused when this agent's tool access removes share_file.
    assert_tool_allowed(current_user, "share_file")
    actor_agent = getattr(current_user, "agent_name", None)

    # Owner gate (the agent's owner always passes)
    assert_agent_owner(current_user, agent_name, detail="Only the owner or admin can share files from this agent.",
                       asks_the_list=True)  # `create_share` asks it about the file

    try:
        result = await create_share(
            agent_name=agent_name,
            filename=body.filename,
            display_name=body.display_name,
            expires_in=body.expires_in,
            created_by=actor_agent or current_user.username,
            execution_id=body.execution_id,
            dedup_label=body.dedup_label,
            audience_email=body.audience_email,
            # ent#549: only the agent's OWN key can be a call from inside a turn.
            # An owner or a user-scoped key passes the gate above too, and
            # whatever execution id they cite, they are not an agent in a turn.
            actor_is_agent=bool(actor_agent),
        )
    except EffectUnguardedError as e:
        # #2392: pull-mode agent, no usable execution id — refused, not retryable.
        raise HTTPException(status_code=422, detail={"reason": "effect_unguarded", "message": str(e)})
    except EffectInProgressError as e:
        # Concurrent duplicate share for the same (execution, file) is mid-flight
        # (#1084). Retryable — never a silent skip-and-succeed.
        raise HTTPException(status_code=409, detail=str(e))
    return ShareFileResponse(**result)


@router.get(
    "/{agent_name}/shared-files",
    response_model=SharedFilesList,
)
async def list_agent_shared_files(
    agent_name: str,
    current_user: User = Depends(get_current_user),
):
    """
    List active (non-revoked, non-expired) shared files for an agent.
    Restricted to owner + admin (C7) — the list includes full download
    URLs with tokens, so anyone who can see the list can effectively
    reuse the shares. That's a capability that belongs with `share_file`
    and `revoke` (both owner-only), not with shared-user read access.
    """
    assert_agent_owner(current_user, agent_name, detail="Only the owner or admin can view shared files")

    rows = db.list_active_shared_files_for_agent(agent_name)
    # ent#549 — who each file is for is the owner's to read, in the UI. An
    # agent-scoped key resolves to its OWNER and passes the gate above, so
    # without this any agent could read who every file of every sibling was for
    # — an email and, for a channel share, a phone number. Same predicate and
    # same allow-list as `routers/reports.py::_hide_audience`. `audience_source`
    # goes with them (#2955): it carries no identity, but it is a property of
    # the addressing — whether the share was for someone at all — and only the
    # UI renders it.
    show_audience = is_interactive_principal(current_user)
    files = [
        SharedFileInfo(
            file_id=row["id"],
            filename=row["filename"],
            size_bytes=row["size_bytes"],
            mime_type=row["mime_type"],
            url=build_download_url(row["id"], row["download_token"]),
            created_at=row["created_at"],
            expires_at=row["expires_at"],
            download_count=row["download_count"] or 0,
            last_downloaded_at=row["last_downloaded_at"],
            addressed_to=row.get("addressed_to_email") if show_audience else None,
            addressed_to_channel=row.get("addressed_to_channel") if show_audience else None,
            audience_source=row.get("audience_source") if show_audience else None,
        )
        for row in rows
    ]
    total_bytes = db.total_shared_file_bytes_for_agent(agent_name)
    return SharedFilesList(
        agent_name=agent_name,
        files=files,
        total_bytes=total_bytes,
        quota_bytes=MAX_AGENT_QUOTA_BYTES,
    )


@router.delete(
    "/{agent_name}/shared-files/{file_id}",
    status_code=204,
)
async def revoke_agent_shared_file(
    agent_name: str,
    file_id: str,
    current_user: User = Depends(get_current_user),
):
    """
    Revoke a shared file. Owner/admin only. Idempotent — revoking a
    revoked or missing file returns 204 either way.
    """
    assert_agent_owner(current_user, agent_name, detail="Only the owner can revoke shares")

    row = db.get_agent_shared_file(file_id)
    if row and row["agent_name"] != agent_name:
        # Preventing cross-agent revoke via URL manipulation
        raise HTTPException(status_code=404, detail="File not found for this agent")

    db.revoke_agent_shared_file(file_id)
    return None
