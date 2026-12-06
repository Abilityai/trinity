# mcp: agents.ts (list_agents, get_agent, get_agent_info, create_agent, delete_agent, start_agent, stop_agent, restart_agent, deploy_local_agent); monitoring.ts and chat.ts cover the health/log/queue reads; the per-agent switches (label, mcp-exposed, circuit-breaker, operator-resume, voice-replies PUTs) are person-only grants, deliberately unexposed (Invariant #8); heartbeat and execution result are the agent runtime surface, not tools
"""
Agent management routes for the Trinity backend.

This module provides a thin router layer over the agent service.
All business logic has been moved to services/agent_service/.

Related routers (same /api/agents prefix):
- agent_config.py  — per-agent settings (autonomy, read-only, resources, capabilities, capacity, timeout, api-key)
- agent_files.py   — file management, info, playbooks, permissions, metrics, folders
- agent_rename.py  — rename endpoint
- agent_ssh.py     — SSH access
"""
import asyncio
import json
import logging
import random
from typing import Optional
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Query, WebSocket
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

from models import (
    AgentConfig,
    AgentStatus,
    AgentSubscriptionPressure,
    SubscriptionPressureResponse,
    CircuitBreakerConfigUpdate,
    DeployLocalRequest,
    ExecutionResultEnvelope,
    HeartbeatPayload,
    AgentLabelUpdate,
    McpExposedUpdate,
    OperatorResumeUpdate,
    VoiceRepliesUpdate,
    VoiceReplyRequest,
    TaskExecutionStatus,
    User,
)
from database import db
from dependencies import get_current_user, decode_token, require_role, AuthorizedAgentByName, OwnedAgentByName, CurrentUser, enforce_agent_spawn_scope, reject_agent_principal, agent_may_reach, agent_edge_reach, agent_principal_name, assert_own_agent, capability_fence, ops_write_route, require_admin_allowing, assert_not_share_viewer, OPS_WRITE_SCOPE, require_admin, require_person
from services.tool_access_guard import assert_tool_allowed
from services.docker_service import (
    get_agent_container,
    get_agent_by_name,
)
from services.docker_utils import (
    container_stop, container_remove,
)
from services import heartbeat_service
from services import wake_policy
from services import idempotency_service
from services import template_source_policy
from services.platform_audit_service import (
    platform_audit_service,
    AuditEventType,
    principal_actor,
)
from services.agent_service import restart as restart_service

# Import service layer functions
from services.agent_service import (
    # Helpers - re-exported for external modules
    get_accessible_agents,
    # Lifecycle
    start_agent_internal,
    public_skills_result,
    # CRUD
    create_agent_internal as _create_agent_internal,
    # Deploy
    deploy_local_agent_logic,
    # Terminal
    TerminalSessionManager,
    # Queue
    get_agent_queue_status_logic,
    clear_agent_queue_logic,
    force_release_agent_logic,
    # Stats
    get_agents_context_stats_logic,
    get_agent_stats_logic,
    invalidate_context_stats_cache,
    # Autonomy (global view)
    get_all_autonomy_status_logic,
)
from utils.helpers import sanitize_agent_name, utc_now_iso

router = APIRouter(prefix="/api/agents", tags=["agents"])

# WebSocket manager will be injected from main.py
manager = None
filtered_manager = None  # For Trinity Connect /ws/events

# Logger for terminal sessions
logger = logging.getLogger(__name__)

# Terminal session manager
_terminal_manager = TerminalSessionManager()


def set_websocket_manager(ws_manager):
    """Set the WebSocket manager for broadcasting events."""
    global manager
    manager = ws_manager


def set_filtered_websocket_manager(ws_manager):
    """Set the filtered WebSocket manager for /ws/events (Trinity Connect)."""
    global filtered_manager
    filtered_manager = ws_manager


# ============================================================================
# Facade function for create_agent_internal
# Passes module-level dependencies to service layer
# ============================================================================

async def create_agent_internal(
    config: AgentConfig,
    current_user: User,
    request: Request,
    skip_name_sanitization: bool = False,
    adopt_existing_workspace: bool = False,
    allow_unforked_pull_only: bool = False,
    memory_ceiling: Optional[str] = None,
) -> AgentStatus:
    """
    Internal function to create an agent.

    Facade that delegates to service layer with module-level dependencies.
    """
    return await _create_agent_internal(
        config=config,
        current_user=current_user,
        request=request,
        skip_name_sanitization=skip_name_sanitization,
        ws_manager=manager,
        adopt_existing_workspace=adopt_existing_workspace,
        allow_unforked_pull_only=allow_unforked_pull_only,
        memory_ceiling=memory_ceiling,
    )


# ============================================================================
# CRUD Endpoints
# ============================================================================

@router.get("")
async def list_agents_endpoint(
    request: Request,
    tags: str = None,
    current_user: User = Depends(get_current_user)
):
    """
    List all agents accessible to the current user.

    Args:
        tags: Optional comma-separated list of tags to filter by (OR logic).
              Example: ?tags=due-diligence,content-ops

    Returns:
        List of agents with their metadata including tags.
    """
    from database import db

    agents = get_accessible_agents(current_user)

    # If tags filter specified, filter agents
    if tags:
        tag_list = [t.strip().lower() for t in tags.split(",") if t.strip()]
        if tag_list:
            # Get agents that have any of the specified tags
            matching_agents = set(db.get_agents_by_tags(tag_list))
            agents = [a for a in agents if a.get("name") in matching_agents]

    # Add tags to each agent in response
    agent_names = [a.get("name") for a in agents]
    all_tags = db.get_tags_for_agents(agent_names)
    # ent#181: the human-facing label, batched like tags — a per-agent read here
    # would be an N+1 on the fleet's hottest endpoint. Agents without a label
    # are absent from the map and render under their slug, as they do today.
    all_labels = db.get_display_labels_for_agents(agent_names)
    # ent#527 rider (ruling 2026-09-24): the owner's readiness stamp on the list
    # and the fleet grid — batched for the same reason. Only stamped agents carry
    # one; `None` means "no stamp", never a guessed `calibrating`. The stamp is
    # decoration: a failed read degrades to "no stamp" rather than failing the
    # whole list.
    try:
        all_readiness = db.get_role_readiness_for_agents(agent_names)
    except Exception:
        logger.warning("[ent#527] readiness read failed; listing without stamps", exc_info=True)
        all_readiness = {}
    # Whether a calibrating stamp is actually holding a scheduled brief — the
    # role card's own predicate, one batched schedule read, so the list's
    # tooltip never claims a pause the card does not (PR #3038 review).
    from services.role_readiness_gate import briefs_held_for_list
    held = briefs_held_for_list(agents, all_readiness)

    for agent in agents:
        agent["tags"] = all_tags.get(agent.get("name"), [])
        agent["display_label"] = all_labels.get(agent.get("name"))
        agent["readiness"] = all_readiness.get(agent.get("name"))
        agent["brief_held"] = agent.get("name") in held

    return agents


@router.get("/context-stats")
async def get_agents_context_stats(current_user: User = Depends(get_current_user)):
    """Get context window stats and activity state for all accessible agents."""
    return await get_agents_context_stats_logic(current_user)


@router.get("/execution-stats")
async def get_agents_execution_stats(
    hours: int = 24,
    include_7d: bool = False,
    current_user: User = Depends(get_current_user)
):
    """Get execution statistics for all accessible agents.

    Returns task counts, success rates, costs, last execution times,
    and schedule counts for all agents the user can access.

    Args:
        hours: Time window in hours (default: 24)
        include_7d: If true, include 7-day stats alongside 24h stats
    """
    # Get all stats from database
    if include_7d:
        all_stats = db.get_all_agents_execution_stats_dual()
    else:
        all_stats = db.get_all_agents_execution_stats(hours=hours)

    # Get schedule counts for all agents
    schedule_counts = db.get_all_agents_schedule_counts()

    # Filter to only agents the user can access
    accessible_agents = {a['name'] for a in get_accessible_agents(current_user)}

    filtered_stats = []
    for stat in all_stats:
        if stat["name"] in accessible_agents:
            # Add schedule counts to each stat
            agent_schedules = schedule_counts.get(stat["name"], {"total": 0, "enabled": 0})
            stat["schedules_total"] = agent_schedules["total"]
            stat["schedules_enabled"] = agent_schedules["enabled"]
            filtered_stats.append(stat)

    # Also include agents with schedules but no executions in the time window
    stats_agents = {s["name"] for s in filtered_stats}
    for agent_name in accessible_agents:
        if agent_name not in stats_agents:
            agent_schedules = schedule_counts.get(agent_name, {"total": 0, "enabled": 0})
            if agent_schedules["total"] > 0:
                empty_stat = {
                    "name": agent_name,
                    "task_count_24h": 0,
                    "success_count": 0,
                    "failed_count": 0,
                    "running_count": 0,
                    "success_rate": 0,
                    "total_cost": 0,
                    "last_execution_at": None,
                    "schedules_total": agent_schedules["total"],
                    "schedules_enabled": agent_schedules["enabled"]
                }
                if include_7d:
                    empty_stat.update({
                        "task_count_7d": 0,
                        "success_count_7d": 0,
                        "failed_count_7d": 0,
                        "running_count_7d": 0,
                        "success_rate_7d": 0,
                        "total_cost_7d": 0,
                        "last_execution_at_7d": None
                    })
                filtered_stats.append(empty_stat)

    return {"agents": filtered_stats}


@router.get("/autonomy-status")
async def get_all_autonomy_status(
    current_user: User = Depends(get_current_user)
):
    """Get autonomy status for all accessible agents (for dashboard display)."""
    return await get_all_autonomy_status_logic(current_user)


@router.get("/sync-health")
async def get_all_sync_health(
    current_user: User = Depends(get_current_user)
):
    """Dashboard batch endpoint for sync-health dots (#389).

    Returns one entry per accessible agent. trinity-enterprise#706: each entry
    carries the backend's verdict — `state` / `reason` / `recommendation` /
    `binding` / `freeze` from `services/sync_health_view.py` — and the new
    columns, so the dot renders a state the backend owns. The pre-#706 keys are
    unchanged. One shared query (`db.list_sync_health_rows`) replaces the
    per-table reads (still no N+1, #73).
    """
    from services.sync_health_view import sync_view

    accessible = {a["name"] for a in get_accessible_agents(current_user)}
    rows = db.list_sync_health_rows(accessible)

    entries = []
    for name in sorted(accessible):
        bound = rows.get(name)
        row = (bound or {}).get("state")
        config = (bound or {}).get("config")
        view = sync_view(row, config)
        row = row or {}
        entries.append({
            "agent_name": name,
            "auto_sync_enabled": bool((config or {}).get("auto_sync_enabled")),
            "last_sync_at": row.get("last_sync_at"),
            "last_sync_status": row.get("last_sync_status") or "never",
            "consecutive_failures": row.get("consecutive_failures") or 0,
            "last_error_summary": row.get("last_error_summary"),
            "behind_working": row.get("behind_working") or 0,
            "behind_main": row.get("behind_main") or 0,
            "ahead_working": row.get("ahead_working") or 0,
            "ahead_main": row.get("ahead_main") or 0,
            "git_dir_bytes": row.get("git_dir_bytes"),  # #1596 bloat curve
            # trinity-enterprise#706
            "dirty_files": row.get("dirty_files"),
            "last_successful_push_at": row.get("last_successful_push_at"),
            "state": view["state"],
            "reason": view["reason"],
            "recommendation": view["recommendation"],
            "binding": view["binding"] if config else None,
            "divergence_age_s": view["divergence_age_s"],
            "freeze": view["freeze"],
        })
    return {"agents": entries}


@router.get("/subscription-pressure", response_model=SubscriptionPressureResponse)
async def get_subscription_pressure(
    current_user: User = Depends(get_current_user)
):
    """Dashboard batch endpoint for subscription-pressure badges (#471).

    One row per accessible agent: auth mode (the `AgentAuthStatus` vocabulary),
    the funding subscription's name, its 24h failure-event count (plus the
    auth-kind slice of it, #2352), the one-gate `rate_limited_now`, the
    provider probe's own `token_status`, and — when a fresh provider snapshot
    exists — the 5h utilization %. Access is the pure-DB visible set (`visible_agent_names`,
    ent#384 — never the Docker-faulting path), mirroring `/sync-health`'s
    accessible-only scope; subscription-name disclosure to shared accessors
    matches the existing per-agent `AgentAuthStatus` gate. Registered BEFORE
    `/{agent_name}` (Invariant #4).
    """
    from services.agent_service.helpers import visible_agent_names
    from services.subscription_service import derive_auth_mode
    from services.subscription_headroom_service import pressure_states

    names = visible_agent_names(current_user)  # None = admin (no filter)
    sub_map = db.get_agent_subscription_map(
        list(names) if names is not None else None
    )
    sub_ids = sorted({
        m["subscription_id"] for m in sub_map.values() if m["subscription_id"]
    })
    states = await pressure_states(sub_ids)

    rows = []
    for agent_name in sorted(sub_map):
        m = sub_map[agent_name]
        sid = m["subscription_id"]
        state = states.get(sid, {}) if sid else {}
        headroom = state.get("headroom")
        util_5h = None
        source = "observed"
        if headroom is not None and headroom.status == "ok" and headroom.five_hour:
            util_5h = headroom.five_hour.utilization_pct
            source = "anthropic"
        rows.append(AgentSubscriptionPressure(
            agent_name=agent_name,
            auth_mode=derive_auth_mode(bool(sid), m["use_platform_api_key"]),
            subscription_name=m["subscription_name"],
            failure_events_24h=int(state.get("failure_events_24h", 0)),
            auth_failures_24h=int(state.get("auth_failures_24h", 0)),
            rate_limited_now=bool(state.get("rate_limited_now", False)),
            # #2352: pass the probe's verdict through so the chip can say
            # "auth" instead of claiming a limit it has no evidence for.
            token_status=(headroom.status if headroom is not None else None),
            utilization_5h_pct=util_5h,
            headroom_source=source,
        ))
    return SubscriptionPressureResponse(agents=rows)


@router.get("/slots")
async def get_all_agent_slots(
    current_user: User = Depends(get_current_user)
):
    """
    Get slot state for all agents (bulk endpoint for Dashboard polling).

    Returns:
    - agents: Dict mapping agent_name to {"max": N, "active": M}
    - timestamp: ISO timestamp of response

    Scoped to the agents the caller may see (trinity-enterprise#872): an admin
    person every agent, anyone else their visible set, an agent key its reach.
    """
    from db_models import BulkSlotState
    from services.capacity_manager import get_capacity_manager
    from services.agent_service.helpers import visible_agent_names
    from datetime import datetime

    # Get all agents with their capacities
    agent_capacities = db.get_all_agents_parallel_capacity()
    visible = visible_agent_names(current_user)  # None = sees every agent
    if visible is not None:
        agent_capacities = {n: c for n, c in agent_capacities.items() if n in visible}

    # CAPACITY-CONSOLIDATE (#428): bulk capacity meter via CapacityManager.
    capacity = get_capacity_manager()
    slot_states = await capacity.get_all_states(agent_capacities)

    # #526: surface non-closed dispatch breakers for the dashboard badge. Gated
    # on the global master switch (zero cost when off); pipelined HGETALL over
    # the known agent list (no keyspace SCAN); only OPEN breakers are returned.
    circuit_breakers: dict = {}
    from config import DISPATCH_BREAKER_ENABLED
    if DISPATCH_BREAKER_ENABLED:
        from services.dispatch_breaker import get_dispatch_states_for
        all_states = get_dispatch_states_for(list(agent_capacities.keys()))
        circuit_breakers = {
            n: s for n, s in all_states.items() if s.get("state") != "closed"
        }

    return BulkSlotState(
        agents=slot_states,
        timestamp=utc_now_iso(),
        circuit_breakers=circuit_breakers,
    )


@router.get("/permissions-edges")
async def get_all_permission_edges(
    current_user: User = Depends(get_current_user)
):
    """
    Get all permission edges for dashboard graph visualization (bulk endpoint).

    Returns all agent-to-agent permission edges in a single query,
    filtered to only include edges where the user can access both agents.

    This replaces N per-agent permission calls with 1 bulk call.
    """
    # Get accessible agents once (not N times)
    accessible = {a['name'] for a in get_accessible_agents(current_user)}
    # Single DB query filtered at SQL level
    edges = db.get_all_permission_edges(accessible)

    return {"edges": edges}


@router.get("/{agent_name}")
async def get_agent_endpoint(agent_name: AuthorizedAgentByName, request: Request, current_user: CurrentUser):
    """Get details of a specific agent."""
    agent = get_agent_by_name(agent_name)
    if not agent:
        # #834 Phase 1c: a just-recovered agent has a live
        # agent_ownership row (deleted_at cleared, so the auth
        # dependency above passed) but NO container — soft-delete
        # removed it and recovery is metadata-only. Without this
        # fallback the operator can't even see the recovered agent
        # to start it: recovery would be a dead-end. Synthesize a
        # DB-backed "stopped, no container" representation so the UI
        # can list it and offer a Start button. (Container recreate
        # on recover is deferred Phase 2.)
        owner_row = db.get_agent_owner(agent_name)
        if not owner_row:
            raise HTTPException(status_code=404, detail="Agent not found")
        agent_dict = {
            "name": agent_name,
            "status": "stopped",
            "port": 0,
            "created": owner_row.get("created_at"),
            "resources": db.get_resource_limits(agent_name) or {},
            "container_id": None,
            "template": None,
            "runtime": "claude-code",
            "base_image_version": None,
            # trinity-enterprise#1007: no container, no `trinity.kind` label.
            "kind": None,
            # Signal to the UI that this agent has no container yet —
            # recovered (or otherwise container-less). Drives a
            # "Start to bring online" affordance instead of the normal
            # stopped-container controls.
            "needs_start": True,
        }
    else:
        agent_dict = agent.dict() if hasattr(agent, 'dict') else dict(agent)
    user_data = db.get_user_by_username(current_user.username)
    is_admin = user_data and user_data["role"] == "admin"

    owner = db.get_agent_owner(agent_name)
    agent_dict["owner"] = owner["owner_username"] if owner else None
    agent_dict["is_owner"] = owner and owner["owner_username"] == current_user.username
    agent_dict["is_shared"] = not agent_dict["is_owner"] and not is_admin and \
                               db.is_agent_shared_with_user(agent_name, current_user.username)
    agent_dict["is_system"] = owner.get("is_system", False) if owner else False
    agent_dict["can_share"] = (db.can_user_share_agent(current_user.username, agent_name) and agent_may_reach(current_user, agent_name, manage=True))
    # ent#181: the detail endpoint is what AgentHeader loads on page open — it
    # must carry the label too, or the header shows the slug until the first
    # edit and the surfaces disagree (§1.3.1 FR-3). One extra read; not the list
    # path, so a per-agent call is fine here.
    agent_dict["display_label"] = db.get_display_label(agent_name)
    # #3872: whether a repository is bound, known at first paint. The header
    # reserves its GitHub row on this so the live git status (an exec into the
    # running container, seconds later) cannot push the tab strip down when it
    # lands. The template string cannot be the signal — an agent deployed
    # locally and bound afterwards carries a `local:` label (or none, #1811) —
    # but the persisted git config is exactly what `_reconstruct_template_id`
    # already treats as "GitHub-backed". One read, like the label above.
    agent_dict["git_configured"] = db.get_git_config(agent_name) is not None
    agent_dict["can_delete"] = db.can_user_delete_agent(current_user.username, agent_name)
    agent_dict["autonomy_enabled"] = db.get_autonomy_enabled(agent_name)
    read_only_data = db.get_read_only_mode(agent_name)
    agent_dict["read_only_enabled"] = read_only_data["enabled"]
    # trinity-enterprise#341: the header's Read-only toggle is ON for Strict only.
    from services.agent_service.tool_access import tool_access_profile_for
    agent_dict["tool_access_profile"] = tool_access_profile_for(agent_name)

    # Avatar URL (AVATAR-001)
    identity = db.get_avatar_identity(agent_name)
    if identity and identity.get("updated_at"):
        agent_dict["avatar_url"] = f"/api/agents/{agent_name}/avatar?v={identity['updated_at']}"
    else:
        agent_dict["avatar_url"] = None

    if agent_dict["can_share"]:
        shares = db.get_agent_shares(agent_name)
        agent_dict["shares"] = [s.dict() for s in shares]
    else:
        agent_dict["shares"] = []

    # #526: embed the unified circuit-breaker block so the agent-detail header
    # badge needs no second round-trip. Gated on the global master switch — the
    # block costs two Redis reads, so when dispatch breaking is off fleet-wide
    # we skip it entirely (there's no dispatch badge to show anyway).
    from config import DISPATCH_BREAKER_ENABLED
    if DISPATCH_BREAKER_ENABLED:
        from services.circuit_breaker_view import build_circuit_breaker_block
        agent_dict["circuit_breaker"] = build_circuit_breaker_block(agent_name)
    else:
        agent_dict["circuit_breaker"] = None

    return agent_dict


async def _require_create_capability(request: Request, current_user, config) -> None:
    """trinity-enterprise#164: an agent creating a DURABLE agent needs
    `agents.manage`. Spawning an ephemeral ("ghost") helper does not — ent#69
    already bounds it (TTL, quota, the ephemeral key fence) and agents rely on
    it (decided 2026-10-05). Humans pass by scope, as everywhere.

    #4890: a durable create that carries `custom_instructions` writes the new
    agent's CLAUDE.md, so it also needs `instructions.manage`, the grant the
    Files API asks for the same write. An agent key acting for a shared person
    is refused, as the Files API drops it to the share tier. The route fence
    in `get_current_user` already refuses that turn for every create
    (`OWNER_TIER_UNNAMED`); this check keeps the instructions rule in one place
    with the grant it pairs with."""
    if getattr(config, "ephemeral", None):
        return
    from dependencies import enforce_agent_capability
    # The slug `create_agent_internal` will use, not the raw body: the audit row
    # names an agent that can exist, and a raw name can carry what a row must not.
    target = sanitize_agent_name(getattr(config, "name", None) or "") or None
    await enforce_agent_capability(request, current_user, "agents.manage", target=target)
    instructions = getattr(config, "custom_instructions", None)
    if isinstance(instructions, str) and instructions.strip():
        from dependencies import restricted_agent_turn, _turn_refusal_detail
        if restricted_agent_turn(current_user):
            raise HTTPException(status_code=403,
                                detail=_turn_refusal_detail(current_user, "owner_tier"))
        await enforce_agent_capability(request, current_user, "instructions.manage", target=target)


@router.post("")
async def create_agent_endpoint(
    config: AgentConfig,
    request: Request,
    current_user: User = Depends(require_role("creator")),
    idempotency_key: Optional[str] = Header(None),
):
    """Create a new agent. Requires creator role or above.

    Invariant #18 (trinity-enterprise#15): accepts an optional
    ``Idempotency-Key`` so a retried import (long fork/copy creates can outlive
    client timeouts) replays the original response instead of 409ing on the
    name. Header-only — no auto-derived key: name uniqueness already prevents a
    double-create, the header adds transparent REPLAY. The scope folds the
    caller (2026-07-20 learning: another user's identical key must never replay
    a foreign create response).
    """
    # Before the idempotency claim: a refused create must not hold a key.
    await _require_create_capability(request, current_user, config)
    # trinity-enterprise#591: the template-source bound, ghosts included. Again
    # inside `create_agent_internal` (the choke point); here so a refused create
    # holds no claim.
    await template_source_policy.enforce(request, current_user, config)
    idem = None
    if idempotency_key:
        scope = f"agent_create:{current_user.id}"
        idem = idempotency_service.begin(scope, idempotency_key)
        if idem.replay:
            if idem.in_flight:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": (
                            "An agent create with this Idempotency-Key is "
                            "still being processed."
                        ),
                        # Named distinctly from the name-taken 409 so clients
                        # can tell "wait" from "pick another name".
                        "code": "CREATE_IN_FLIGHT",
                    },
                )
            # A completed replay is only truthful while the agent it reports
            # still exists (#2040 review F3): MCP derives a deterministic key
            # over name+config, so delete-then-identical-recreate within 24h
            # would otherwise replay a 200 naming an agent that is gone —
            # and no agent gets created. Discard the stale row and fall
            # through to a genuinely fresh create (which then answers
            # honestly: name-reserved 409 for a soft-deleted agent, a real
            # create for a hard-purged one).
            recorded_name = (idem.snapshot or {}).get("name") or config.name
            if db.is_agent_live(recorded_name):
                return JSONResponse(
                    content=idem.snapshot, headers={"X-Idempotent-Replay": "true"}
                )
            idempotency_service.discard_stale_replay(idem.scope, idem.key)
            idem = idempotency_service.begin(scope, idempotency_key)
            if idem.replay:
                # Lost the re-claim race to a concurrent identical retry —
                # let that attempt own the create.
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": (
                            "An agent create with this Idempotency-Key is "
                            "being retried concurrently."
                        ),
                        "code": "CREATE_IN_FLIGHT",
                    },
                )

    try:
        result = await create_agent_internal(config, current_user, request, skip_name_sanitization=False)
    except Exception:
        # Release the fresh claim so a corrected retry can proceed (fail-open;
        # never converts the underlying error).
        if idem is not None:
            idempotency_service.fail(idem)
        raise

    if idem is not None:
        idempotency_service.complete(idem, config.name, jsonable_encoder(result))
    # SEC-001: audit after successful creation. Failures here swallowed by the service.
    await platform_audit_service.log(
        event_type=AuditEventType.AGENT_LIFECYCLE,
        event_action="create",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request.client else None,
        target_type="agent",
        target_id=config.name,
        endpoint=request.scope["path"],
        details={
            "template": getattr(config, "template", None),
            "base_image": getattr(config, "base_image", None),
            # #2104: the always-null `agent_type` field (a typo for the retired
            # `type`) is dropped rather than fixed — the taxonomy is gone.
            # trinity-enterprise#15: import provenance — intent always; for a
            # copy the snapshot's source repo + exact SHA (the only durable
            # record of what a volume-lost snapshot agent was cloned from).
            "import_intent": getattr(config, "import_intent", None),
            "import_snapshot": getattr(result, "import_snapshot", None),
        },
    )
    return result


@router.post("/deploy-local", dependencies=[Depends(capability_fence("agents.manage"))])
async def deploy_local_agent(
    body: DeployLocalRequest,
    request: Request,
    current_user: User = Depends(require_role("creator")),
    idempotency_key: Optional[str] = Header(None),
):
    """Deploy a Trinity-compatible local agent. Requires creator role or above.

    Invariant #18 (#2060): accepts an optional ``Idempotency-Key`` so a
    transport retry of a slow deploy (versioning mints a NEW name per call, so
    a retried deploy previously forked twice: my-agent-2 AND my-agent-3)
    replays the original response instead of dispatching a second deploy.
    Mirrors the create endpoint above, including the #2040-F3 staleness
    branch. The scope folds the caller (another user's identical key must
    never replay a foreign deploy response).
    """
    # trinity-enterprise#591: an upload is never on the allowlist, so a bounded
    # caller is refused before the claim and before the archive is extracted.
    await template_source_policy.enforce(request, current_user, upload=True)
    idem = None
    if idempotency_key:
        scope = f"agent_deploy:{current_user.id}"
        idem = idempotency_service.begin(scope, idempotency_key)
        if idem.replay:
            if idem.in_flight:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": (
                            "A deploy with this Idempotency-Key is still "
                            "being processed."
                        ),
                        "code": "DEPLOY_IN_FLIGHT",
                    },
                )
            # #2040-F3: a completed replay is only truthful while the version
            # it reports still exists — delete-then-identical-redeploy within
            # 24h must run a genuinely fresh deploy, not replay a 200 naming
            # an agent that is gone.
            recorded_name = ((idem.snapshot or {}).get("versioning") or {}).get(
                "new_version"
            )
            if recorded_name and db.is_agent_live(recorded_name):
                return JSONResponse(
                    content=idem.snapshot, headers={"X-Idempotent-Replay": "true"}
                )
            idempotency_service.discard_stale_replay(idem.scope, idem.key)
            idem = idempotency_service.begin(scope, idempotency_key)
            if idem.replay:
                # Lost the re-claim race to a concurrent identical retry.
                raise HTTPException(
                    status_code=409,
                    detail={
                        "error": (
                            "A deploy with this Idempotency-Key is being "
                            "retried concurrently."
                        ),
                        "code": "DEPLOY_IN_FLIGHT",
                    },
                )

    try:
        result = await deploy_local_agent_logic(
            body=body,
            current_user=current_user,
            request=request,
            create_agent_fn=create_agent_internal
        )
    except Exception:
        # Release the fresh claim so a corrected retry can proceed (fail-open;
        # never converts the underlying error).
        if idem is not None:
            idempotency_service.fail(idem)
        raise

    if idem is not None:
        new_version = result.versioning.new_version if result.versioning else None
        idempotency_service.complete(idem, new_version, jsonable_encoder(result))
    return result


@router.delete("/{agent_name}", dependencies=[Depends(capability_fence("agents.manage", ephemeral_target_exempt=True))])
async def delete_agent_endpoint(agent_name: str, request: Request, current_user: User = Depends(get_current_user)):
    """Delete an agent."""
    # Check for system agent first - no one can delete these
    if db.is_system_agent(agent_name):
        raise HTTPException(
            status_code=403,
            detail="System agents cannot be deleted. Use re-initialization to reset to clean state."
        )

    if not db.can_user_delete_agent(current_user.username, agent_name):
        raise HTTPException(status_code=403, detail="You don't have permission to delete this agent")

    # trinity-enterprise#69 Part 2: agent-scoped callers may delete/discard
    # ONLY agents they spawned (interim until #948 capability tokens).
    enforce_agent_spawn_scope(current_user, agent_name)

    # trinity-enterprise#69: ephemeral agents route to HARD discard — no
    # soft-delete, no 180d name reservation. This branch runs BEFORE the
    # container lookup: a half-discarded ghost (crash residue: live row, no
    # container) must be force-discardable, never 404.
    eph_info = db.get_agent_ephemeral_info(agent_name)
    if isinstance(eph_info, dict) and eph_info.get("is_ephemeral"):
        from services.agent_service.ephemeral import discard_ephemeral_agent
        discarded = await discard_ephemeral_agent(agent_name, reason="deleted_by_request")
        if manager:
            await manager.broadcast(json.dumps({
                "event": "agent_deleted",
                "type": "agent_deleted",  # #3109: the dashboard keys on `type`
                "data": {"name": agent_name}
            }))
        # Honest status (review LOW): False = another discard already in
        # flight (lock contention) or already gone — both converge via GC.
        return {
            "message": (
                f"Ephemeral agent {agent_name} discarded"
                if discarded
                else f"Ephemeral agent {agent_name} discard already in progress"
            )
        }

    # #1747: an agent's identity lives in `agent_ownership`, not in Docker.
    # This used to 404 whenever the container was missing, which left an agent
    # with a live row simultaneously invisible (the listing is Docker-as-truth),
    # undeletable, and still holding its own name — escapable only by calling
    # `/start` on an agent you cannot see. Agents reach that state routinely:
    # the #834 Phase 1c recovery flow leaves them there BY DESIGN (metadata-only,
    # "operator runs POST /start"), as does any docker prune / daemon reset or a
    # crash between the row write and container creation.
    #
    # Decide existence from the ROW and treat the container as best-effort
    # cleanup — exactly what the ephemeral branch above already does for the same
    # "live row, no container" residue. An already-soft-deleted agent still 404s:
    # it is deleted, and `is_agent_live` is False for it.
    container = get_agent_container(agent_name)
    if not container and not db.is_agent_live(agent_name):
        raise HTTPException(status_code=404, detail="Agent not found")

    # Issue #834 Phase 1a: agent delete is now a SOFT-delete. We stop +
    # remove the container (Docker containers are ephemeral by design
    # per the issue), and mark `agent_ownership.deleted_at`. Everything
    # else — workspace/shared/public volumes, schedules, chat history,
    # sharing, permissions, MCP key, credentials, avatars — is
    # preserved until the retention sweep in cleanup_service.py runs
    # `purge_agent_ownership()` after `agent_soft_delete_retention_days`
    # (default 180). At that point the #816 cascade_delete primitive
    # tears down all the child rows and on-disk artifacts in one shot.

    if container:
        try:
            await container_stop(container)
            await container_remove(container)
        except Exception as e:
            logger.warning(f"Error stopping/removing container: {e}")
    else:
        # Nothing to tear down. Everything below — soft-delete, queue cancel,
        # Redis keyspace clearing, name reservation — keys off the agent NAME,
        # so the delete completes normally without a container (#1747).
        logger.info(
            f"Deleting {agent_name} with no container present (#1747) — "
            "proceeding with the ownership-row delete"
        )

    # BACKLOG-001: in-flight queued tasks can't be recovered (the
    # container is gone), so cancel them now rather than waiting for
    # the purge sweep — keeps the operator queue + Redis primitives
    # consistent immediately.
    try:
        from services.capacity_manager import get_capacity_manager
        await get_capacity_manager().cancel_all_overflow(
            agent_name, reason="agent_deleted"
        )
    except Exception as e:
        logger.warning(f"Failed to cancel backlog for agent {agent_name}: {e}")

    # #1560 / RELIABILITY-004 (#307): clear every per-agent Redis keyspace in one
    # sweep — heartbeat markers (the `seen` key has no TTL), both circuit
    # breakers, and the execution slots. The breakers are keyed by name, so
    # leaving them behind hands a dead agent's verdict to whatever agent next
    # takes this name. The container was removed above, so clearing slots cannot
    # race a live execution. Best-effort: never blocks the delete.
    try:
        from services.agent_runtime_state import clear_agent_runtime_state
        await clear_agent_runtime_state(agent_name)
    except Exception as e:
        logger.warning(f"Failed to clear Redis runtime state for agent {agent_name}: {e}")

    # Mark the row as soft-deleted. Children stay until the retention
    # sweep; the unique constraint on agent_name naturally blocks reuse
    # during the retention window.
    db.delete_agent_ownership(agent_name)

    # trinity-enterprise#751: a gated request still waiting on this agent can no
    # longer run against it — cancel it and tell the requester. Best effort.
    try:
        from services import skill_gate_service
        await skill_gate_service.cancel_pending_for_agent(
            agent_name, actor_email=current_user.email, actor_user=current_user,
            reason="agent_deleted")
    except Exception as e:
        logger.warning(f"Failed to cancel gated requests for deleted agent {agent_name}: {e}")

    # SEC-001: audit delete after all cleanup and ownership removal committed.
    await platform_audit_service.log(
        event_type=AuditEventType.AGENT_LIFECYCLE,
        event_action="delete",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request.client else None,
        target_type="agent",
        target_id=agent_name,
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
    )

    if manager:
        await manager.broadcast(json.dumps({
            "event": "agent_deleted",
            "type": "agent_deleted",  # #3109: the dashboard keys on `type`
            "data": {"name": agent_name}
        }))

    return {"message": f"Agent {agent_name} deleted"}


# ============================================================================
# Lifecycle Endpoints
# ============================================================================

@router.post("/{agent_name}/start")
@ops_write_route(
    "#3180: starts one agent; the target policy refuses the system agent and "
    "ephemeral agents, and a start that would mint the agent a key is refused"
)
async def start_agent_endpoint(agent_name: AuthorizedAgentByName, request: Request, current_user: CurrentUser):
    """Start an agent."""
    # trinity-enterprise#69 Part 2: agent-scoped callers manage only agents
    # they spawned (interim until #948 capability tokens).
    enforce_agent_spawn_scope(current_user, agent_name)
    try:
        # #3180: an ops_write key may not undo a person's containment, so its
        # start never mints the agent a key (409 ops_write_would_mint_key).
        # `getattr(..., None)` as in `enforce_agent_spawn_scope`: the default can
        # only mean "not an ops_write key", and the resolver always sets it.
        result = await start_agent_internal(
            agent_name,
            allow_key_mint=getattr(current_user, "mcp_scope", None) != OPS_WRITE_SCOPE,
        )
        invalidate_context_stats_cache()  # PERF-269
        credentials_status = result.get("credentials_injection", "unknown")
        credentials_result = result.get("credentials_result", {})

        # SEC-001: audit after container reports running and credentials are injected.
        await platform_audit_service.log(
            event_type=AuditEventType.AGENT_LIFECYCLE,
            event_action="start",
            source="api",
            actor_user=current_user,
            actor_ip=request.client.host if request.client else None,
            target_type="agent",
            target_id=agent_name,
            endpoint=request.scope["path"],
            details={
                "credentials_injection": credentials_status,
                # #1809: record container replacement + cause (config_drift |
                # image_drift) so a changed container id is traceable.
                **(
                    {"recreated": True, "recreate_reason": result.get("recreate_reason")}
                    if result.get("recreated")
                    else {}
                ),
                # #1816: a recreate the AC2 gate suppressed (running
                # trinity-system). Audited so "I clicked Start and my config
                # change did not apply" is answerable from the trail.
                **(
                    {"recreate_deferred": result.get("recreate_deferred")}
                    if result.get("recreate_deferred")
                    else {}
                ),
            },
        )

        event = {
            "event": "agent_started",
            "type": "agent_started",  # Normalized type field for filtering
            "name": agent_name,
            "data": {"name": agent_name, "credentials_injection": credentials_status}
        }
        if manager:
            await manager.broadcast(json.dumps(event))
        # Also broadcast to filtered manager (Trinity Connect /ws/events)
        if filtered_manager:
            await filtered_manager.broadcast_filtered(event)

        return {
            "message": f"Agent {agent_name} started",
            "credentials_injection": credentials_status,
            "credentials_result": credentials_result,
            # #2991: skill delivery, mirroring the credentials pair. Dropping it
            # here made a `conflict` or a failed package invisible to every REST
            # and MCP caller. `skills_result` is a PROJECTION (names, statuses,
            # codes — never the raw per-skill error text); a no-op start still
            # answers `skipped` with a reason, never an absent field.
            "skills_injection": result.get("skills_injection", "unknown"),
            "skills_result": public_skills_result(result.get("skills_result")),
            # #1809: whether (and why) this start replaced the container —
            # answers "why did my container id change / uptime reset".
            "recreated": bool(result.get("recreated")),
            "recreate_reason": result.get("recreate_reason"),
            # #1816: set when the AC2 gate suppressed a recreate the predicates
            # asked for — a running trinity-system is never replaced
            # mid-operation. None on every normal start. This dict is a fresh
            # whitelist, NOT start_agent_internal's return value, so a field
            # added there does not reach the API unless it is also added here.
            "recreate_deferred": result.get("recreate_deferred"),
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            # py/stack-trace-exposure (#1917, the PR #1912 pattern).
            detail=(
                f"Failed to start agent "
                f"({e.__class__.__name__} — details in backend logs)"
            ),
        )


@router.post("/{agent_name}/stop")
@ops_write_route(
    "#3180: stops one agent; the target policy refuses the system agent and "
    "ephemeral agents"
)
async def stop_agent_endpoint(agent_name: AuthorizedAgentByName, request: Request, current_user: CurrentUser):
    """Stop an agent."""
    # trinity-enterprise#69 Part 2: agent-scoped callers manage only agents
    # they spawned (interim until #948 capability tokens).
    enforce_agent_spawn_scope(current_user, agent_name)
    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    try:
        await container_stop(container)
        invalidate_context_stats_cache()  # PERF-269

        # SEC-001: audit after container_stop returns cleanly.
        await platform_audit_service.log(
            event_type=AuditEventType.AGENT_LIFECYCLE,
            event_action="stop",
            source="api",
            actor_user=current_user,
            actor_ip=request.client.host if request.client else None,
            target_type="agent",
            target_id=agent_name,
            endpoint=request.scope["path"],
        )

        event = {
            "event": "agent_stopped",
            "type": "agent_stopped",  # Normalized type field for filtering
            "name": agent_name,
            "data": {"name": agent_name}
        }
        if manager:
            await manager.broadcast(json.dumps(event))
        # Also broadcast to filtered manager (Trinity Connect /ws/events)
        if filtered_manager:
            await filtered_manager.broadcast_filtered(event)

        return {"message": f"Agent {agent_name} stopped"}
    except Exception as e:
        raise HTTPException(
            status_code=500,
            # py/stack-trace-exposure (#1917, the PR #1912 pattern).
            detail=(
                f"Failed to stop agent "
                f"({e.__class__.__name__} — details in backend logs)"
            ),
        )


@router.post("/{agent_name}/restart", dependencies=[Depends(capability_fence("agents.restart"))])
async def restart_agent_endpoint(
    agent_name: AuthorizedAgentByName,
    request: Request,
    current_user: CurrentUser,
    dry_run: bool = Query(False, description="Only read the agent (image, executions, changes outside /home/developer); restart nothing"),
    only_if_stale: bool = Query(False, description="Refuse (409 not_stale) unless the container runs an older image than its tag resolves to"),
    if_idle: bool = Query(False, description="Refuse (409 agent_busy) while the agent has running or queued executions"),
):
    """Restart one agent onto the current base image (stop, then the full start path).

    People: the same access tier as start and stop. Agent keys: the
    `agents.restart` capability, and only the caller itself or an agent it holds
    a permission edge to; the grant never widens reach past the edges. Never the
    system agent or an ephemeral agent. A self-restart is scheduled after the
    response, because the caller's own container is the one stopped.
    """
    if not agent_edge_reach(current_user, agent_name):
        raise HTTPException(status_code=404, detail="Agent not found")
    try:
        restart_service.refuse_protected_target(agent_name)
        if dry_run:
            return {"dry_run": True, **await restart_service.preflight(agent_name)}
        is_self = agent_principal_name(current_user) == agent_name
        if is_self:
            # Its own running turn is the caller: `if_idle` cannot hold for itself.
            reading = await restart_service.check_conditions(
                agent_name, only_if_stale=only_if_stale, if_idle=False)
            restart_service.schedule_restart(agent_name, only_if_stale=only_if_stale)
            result = {"agent": agent_name, "restarted": False, "scheduled": True,
                      "image_before": reading.get("image")}
        else:
            result = await restart_service.restart(
                agent_name, only_if_stale=only_if_stale, if_idle=if_idle)
    except restart_service.AgentRestartRefused as e:
        raise HTTPException(status_code=e.status_code, detail=e.as_detail())
    invalidate_context_stats_cache()  # PERF-269

    await platform_audit_service.log(
        event_type=AuditEventType.AGENT_LIFECYCLE,
        event_action="restart",
        source="api",
        **principal_actor(current_user),
        actor_ip=request.client.host if request.client else None,
        target_type="agent",
        target_id=agent_name,
        endpoint=request.scope["path"],
        details={
            "scheduled": bool(result.get("scheduled")),
            "recreated": bool(result.get("recreated")),
            "recreate_reason": result.get("recreate_reason"),
            "only_if_stale": only_if_stale,
            "if_idle": if_idle,
            "image_before": (result.get("image_before") or {}).get("running_id"),
            "image_after": (result.get("image_after") or {}).get("running_id"),
        },
    )
    if not result.get("scheduled"):
        event = {"event": "agent_started", "type": "agent_started", "name": agent_name,
                 "data": {"name": agent_name}}
        if manager:
            await manager.broadcast(json.dumps(event))
        if filtered_manager:
            await filtered_manager.broadcast_filtered(event)
    return result


# ============================================================================
# Logs and Stats Endpoints
# ============================================================================

@router.get("/{agent_name}/logs")
async def get_agent_logs_endpoint(
    agent_name: AuthorizedAgentByName,
    request: Request,
    current_user: CurrentUser,
    tail: int = 100
):
    """Get agent container logs."""
    # ent#875: the container's raw output interleaves every user's turns.
    assert_not_share_viewer(current_user, agent_name)
    container = get_agent_container(agent_name)
    if not container:
        raise HTTPException(status_code=404, detail="Agent not found")

    try:
        logs = container.logs(tail=tail).decode('utf-8')

        return {"logs": logs}
    except Exception as e:
        raise HTTPException(
            status_code=500,
            # py/stack-trace-exposure (#1917, the PR #1912 pattern).
            detail=(
                f"Failed to get logs "
                f"({e.__class__.__name__} — details in backend logs)"
            ),
        )


@router.get("/{agent_name}/stats")
async def get_agent_stats_endpoint(
    agent_name: AuthorizedAgentByName,
    request: Request,
    current_user: CurrentUser,
):
    """Get live container stats (CPU, memory, network) for an agent."""
    return await get_agent_stats_logic(agent_name, current_user)


@router.get("/{agent_name}/token-stats")
async def get_agent_token_stats(
    agent_name: AuthorizedAgentByName,
    current_user: CurrentUser,
):
    """Get token usage statistics for an agent.

    Returns lifetime totals, 24h and 7d windows, a 7-day daily breakdown,
    and a trend percentage comparing today vs the 7-day daily average.
    Sourced entirely from the database — persists across agent restarts.
    """
    return db.get_agent_token_stats(agent_name)


# ============================================================================
# Queue Endpoints
# ============================================================================

@router.get("/{agent_name}/queue")
async def get_agent_queue_status(
    agent_name: AuthorizedAgentByName,
    current_user: CurrentUser,
):
    """Get execution queue status for an agent."""
    return await get_agent_queue_status_logic(agent_name, current_user)


@router.post("/{agent_name}/queue/clear")
async def clear_agent_queue(
    agent_name: OwnedAgentByName,
    current_user: CurrentUser,
):
    """Clear all queued executions for an agent. Owner-only."""
    return await clear_agent_queue_logic(agent_name, current_user)


@router.post("/{agent_name}/queue/release")
async def force_release_agent(
    agent_name: OwnedAgentByName,
    current_user: CurrentUser,
):
    """Force release an agent from its running state. Owner-only."""
    return await force_release_agent_logic(agent_name, current_user)


@router.post("/{agent_name}/circuit-breaker/reset")
@ops_write_route(
    "#3180: re-closes one agent's breakers, which re-open on the next failure; "
    "the admin gate still runs"
)
async def reset_circuit_breaker_endpoint(
    agent_name: AuthorizedAgentByName,
    request: Request,
    # ent#293/ent#297: was `require_role("admin")` — the THIRD spelling of an
    # admin gate, and the one this PR's first pass missed. `require_role`
    # rejects connector principals but NOT agent ones, deliberately: agent
    # -spawned agent creation runs through `require_role("creator")` (ent#69
    # Part 2). So after `require_admin`/`assert_admin` were closed, an
    # admin-owned agent's own key still passed HERE — and ent#297 names
    # circuit-breaker resets in its blast radius. An agent that can re-close its
    # own dispatch breaker on demand defeats the control built to contain it.
    #
    # `require_admin` is equivalent for this case (`admin` is last in
    # ROLE_HIERARCHY, so ">= admin" is "== admin") and additionally rejects
    # agent principals. Swapping this ONE call site is the fix; adding the
    # rejection to `require_role` itself would break ghost spawning.
    #
    # #3180: `require_admin_allowing("ops_write")` is the same gate with that one
    # bounded scope opted in (census ADMIN_WIDENED); `role == "admin"` still runs.
    current_user: User = Depends(require_admin_allowing("ops_write")),
):
    """Force the agent's circuit breakers to closed (#921, #526).

    Admin only. Operator escape hatch — resets BOTH the transport breaker
    (#631/#921, ``agent:circuit:{name}``) and the dispatch breaker
    (#526, ``agent:dispatch:{name}``) so a single call fully un-trips an
    agent the operator knows is healthy, without waiting for either cooldown.
    """
    from services.agent_client import CircuitState, reset_circuit
    from services.dispatch_breaker import DispatchBreaker, reset_dispatch
    # Capture state-before for the response so postmortems can see what we
    # reset out of. Racey against the DEL but fine — best-effort observability.
    prior_transport = CircuitState(agent_name).state
    prior_dispatch = DispatchBreaker(agent_name).to_dict().get("state", "closed")
    reset_circuit(agent_name)
    reset_dispatch(agent_name)
    # #3180: the most-run operator write had no audit row. Written only once
    # both resets have returned, for every principal that reaches this route;
    # `log` derives the key fields from the principal (#2389), so a key's reset
    # names the key. Not conditional on DISPATCH_BREAKER_ENABLED or the
    # per-agent toggle: the transport breaker trips with both off. Both resets
    # are fail-open (when Redis refuses they log and return), so the row
    # records the request, not a confirmed reset.
    await platform_audit_service.log(
        event_type=AuditEventType.CONFIGURATION,
        event_action="circuit_breaker_reset",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request.client else None,
        target_type="agent",
        target_id=agent_name,
        details={
            "prior_transport_state": prior_transport,
            "prior_dispatch_state": prior_dispatch,
        },
    )
    return {
        "agent_name": agent_name,
        "prior_state": prior_transport,  # back-compat field (transport breaker)
        "prior_transport_state": prior_transport,
        "prior_dispatch_state": prior_dispatch,
        "new_state": "closed",
        "reset_at": utc_now_iso(),
    }


@router.get("/{agent_name}/circuit-breaker")
async def get_circuit_breaker_endpoint(
    agent_name: AuthorizedAgentByName,
    current_user: CurrentUser,
):
    """Unified breaker state for an agent (#526).

    Returns both breakers plus a derived ``open`` boolean (true when EITHER the
    dispatch breaker is open or the transport breaker is open/dormant) and the
    per-agent + global config flags.
    """
    from services.circuit_breaker_view import build_circuit_breaker_block

    return {"agent_name": agent_name, **build_circuit_breaker_block(agent_name)}


@router.put("/{agent_name}/circuit-breaker", dependencies=[Depends(require_person)])
async def set_circuit_breaker_endpoint(
    agent_name: OwnedAgentByName,
    body: CircuitBreakerConfigUpdate,
    current_user: CurrentUser,
):
    """Enable/disable the per-agent dispatch breaker (#526). Owner-only.

    Note: the global ``DISPATCH_BREAKER_ENABLED`` master switch must also be on
    for the breaker to actually engage (returned in ``global_enabled``).
    """
    from config import DISPATCH_BREAKER_ENABLED

    db.set_circuit_breaker_enabled(agent_name, body.enabled)
    await platform_audit_service.log(
        event_type=AuditEventType.CONFIGURATION,
        event_action="circuit_breaker_config",
        source="api",
        actor_user=current_user,
        target_type="agent",
        target_id=agent_name,
        details={"enabled": body.enabled},
    )
    result = {
        "agent_name": agent_name,
        "enabled": body.enabled,
        "global_enabled": bool(DISPATCH_BREAKER_ENABLED),
    }
    # #1491: the breaker is two-tier gated — turning the per-agent toggle on
    # while the platform-wide DISPATCH_BREAKER_ENABLED flag is off saves the
    # preference but does nothing. Surface a non-fatal advisory so the owner
    # isn't caught by the "switch is on but nothing happens" trap. The write
    # still succeeds; the stored preference applies once the global flag flips on.
    if body.enabled and not DISPATCH_BREAKER_ENABLED:
        result["warning"] = (
            "Per-agent toggle saved, but the breaker stays inactive until the "
            "platform-wide DISPATCH_BREAKER_ENABLED flag is enabled."
        )
    return result


# ============================================================================
# Display Label (ent#181)
# ============================================================================


@router.get("/{agent_name}/label")
async def get_agent_label_endpoint(
    agent_name: AuthorizedAgentByName,
    current_user: CurrentUser,
):
    """The agent's human-facing label (ent#181).

    `label` is None when none is set — deliberately not coerced to the slug, so
    the UI can show an empty field rather than pre-filling the slug and inviting
    someone to "edit" a name they never chose. `display_name` is the resolved
    value to render; `agent_name` is the immutable slug everything else keys on.
    """
    label = db.get_display_label(agent_name)
    return {
        "agent_name": agent_name,
        "label": label,
        "display_name": label or agent_name,
    }


@router.put("/{agent_name}/label", dependencies=[Depends(require_person)])
async def set_agent_label_endpoint(
    agent_name: OwnedAgentByName,
    body: AgentLabelUpdate,
    current_user: CurrentUser,
):
    """Set or clear the agent's label (ent#181). Owner-only.

    Changes ONE column. Nothing restarts, nothing is re-keyed: the slug — and
    with it every route, container, volume, MCP key, A2A card and `agent_name`
    row — is untouched. That is what separates this from `PUT /rename`
    (RENAME-001), which must stop the container, rewrite ~20 tables, and still
    leaves the agent's volumes under the old base (#1664/#1665/#1667/#1669/#1671).

    A blank label clears it (the agent renders under its slug again) rather than
    storing an empty string, which would render as a nameless agent everywhere.
    """
    if not db.set_display_label(agent_name, body.label):
        # The dependency already proved access; a miss here means the row is
        # gone or soft-deleted underneath us.
        raise HTTPException(status_code=404, detail="Agent not found")

    label = db.get_display_label(agent_name)

    # ent#1640: audit the label change (set vs clear). Best-effort — never blocks
    # the (already-committed) write. `label` is the resolved stored value.
    try:
        await platform_audit_service.log(
            event_type=AuditEventType.AGENT_LIFECYCLE,
            event_action="set_display_label" if label else "clear_display_label",
            source="api",
            actor_user=current_user,
            target_type="agent",
            target_id=agent_name,
            details={"display_label": label},
        )
    except Exception:
        logger.debug("[#1640] display-label audit log failed", exc_info=True)

    if manager:
        await manager.broadcast(json.dumps({
            # `event` is the field the frontend WS client switches on; `type`
            # is the normalized filter field. Both, matching agent_started etc.
            "event": "agent_label_changed",
            "type": "agent_label_changed",
            "data": {
                "name": agent_name,
                "display_label": label,
                "display_name": label or agent_name,
            },
        }))
    return {
        "agent_name": agent_name,
        "label": label,
        "display_name": label or agent_name,
    }


# ============================================================================
# MCP Exposure Toggle (#846)
# ============================================================================


@router.get("/{agent_name}/mcp-exposed")
async def get_mcp_exposed_endpoint(
    agent_name: AuthorizedAgentByName,
    current_user: CurrentUser,
):
    """Whether the agent is exposed as a dedicated MCP tool (#846).

    Returns the current flag plus the deterministic ``tool_name`` the MCP server
    would register, resolved over the live exposed set so the name shown matches
    the suffixed tool actually registered when another exposed agent shares the
    same base slug (#846).
    """
    from services.agent_service.mcp_tool_names import resolve_tool_name

    enabled = db.get_mcp_exposed(agent_name)
    exposed_names = [a["agent_name"] for a in db.get_mcp_exposed_agents()]
    return {
        "agent_name": agent_name,
        "enabled": enabled,
        "tool_name": resolve_tool_name(agent_name, exposed_names),
    }


@router.put("/{agent_name}/mcp-exposed", dependencies=[Depends(require_person)])
async def set_mcp_exposed_endpoint(
    agent_name: OwnedAgentByName,
    body: McpExposedUpdate,
    current_user: CurrentUser,
):
    """Enable/disable exposing the agent as a dedicated MCP tool (#846). Owner-only.

    Refuses the system agent (it already bypasses all permission checks). The MCP
    server polls the internal endpoint and adds/removes the dedicated tool within
    one poll interval — no MCP-server restart.
    """
    from services.agent_service.mcp_tool_names import resolve_tool_name

    if db.is_system_agent(agent_name):
        raise HTTPException(status_code=403, detail="Cannot expose the system agent via MCP")

    db.set_mcp_exposed(agent_name, body.enabled)
    await platform_audit_service.log(
        event_type=AuditEventType.CONFIGURATION,
        event_action="mcp_exposed_config",
        source="api",
        actor_user=current_user,
        target_type="agent",
        target_id=agent_name,
        details={"enabled": body.enabled},
    )
    # Resolve over the now-current exposed set so the returned name reflects any
    # collision suffix the MCP server will actually register (#846).
    exposed_names = [a["agent_name"] for a in db.get_mcp_exposed_agents()]
    return {
        "agent_name": agent_name,
        "enabled": body.enabled,
        "tool_name": resolve_tool_name(agent_name, exposed_names),
    }


# ============================================================================
# Respond → resume opt-in (ent#329)
# ============================================================================


@router.get("/{agent_name}/operator-resume")
async def get_operator_resume_endpoint(
    agent_name: AuthorizedAgentByName,
    current_user: CurrentUser,
):
    """Whether an operator answer re-triggers this agent (ent#329).

    Default ON since abilityai/trinity-enterprise#1108 (an untouched agent reads
    `enabled: true`). When an owner switches it off, an answer still reaches
    the agent's queue file — it is simply processed at the agent's next turn.
    """
    verdict = wake_policy.resolve(agent_name)
    override = db.get_wake_on_ending(agent_name)
    if not isinstance(override, bool):
        override = None  # NULL, or no live row — neither is an owner's voice
    return {
        "agent_name": agent_name,
        # ent#329's field, unchanged for every existing client.
        "enabled": db.get_operator_resume_enabled(agent_name),
        # ent#1102: the tri-state the control renders, plus what it resolves to.
        # `mode` is the owner's own voice ("default" when they have not spoken);
        # `effective`/`source` are the answer and the layer that produced it, so
        # a UI can say "On (instance default)" rather than inventing a reason.
        "mode": "default" if override is None else ("on" if override else "off"),
        "effective": verdict.enabled,
        "source": verdict.source,
    }


@router.put("/{agent_name}/operator-resume", dependencies=[Depends(require_person)])
async def set_operator_resume_endpoint(
    agent_name: OwnedAgentByName,
    body: OperatorResumeUpdate,
    current_user: CurrentUser,
):
    """Enable/disable respond→resume for this agent (ent#329). Owner-only, human-only.

    Owner-only rather than accessible-to-sharers because flipping it on means
    "answers to this agent may now spend money", and the bill lands on the owner.
    Human-only on top of that: an agent-scoped key resolves to its OWNER on REST,
    so `OwnedAgentByName` alone is satisfied by the agent's own injected key and
    the agent could switch on its own paid wake-ups. Same grant-vs-use line as
    the ent#223 consent toggle — the GET (a use) stays agent-reachable.
    """
    reject_agent_principal(current_user)
    # ent#1102: the tri-state column is the switch both wake paths read, so it
    # is written on every request — including a legacy `enabled`, because a
    # person who moved the switch has expressed an opinion either way and the
    # instance default must stop overriding them. The ent#329 column is written
    # in step on every body too (it is tri-state since ent#1108, so `default`
    # clears it to NULL): the resolver reads it as the owner's voice when the
    # wider column is NULL, and a `mode` that left a stale 0 or 1 behind would
    # let an older answer outvote the newer one.
    if not db.set_wake_on_ending(agent_name, body.wake_override):
        raise HTTPException(status_code=404, detail="Agent not found")
    db.set_operator_resume_enabled(agent_name, body.wake_override)

    verdict = wake_policy.resolve(agent_name)
    mode = body.mode if body.mode is not None else ("on" if body.enabled else "off")
    await platform_audit_service.log(
        event_type=AuditEventType.CONFIGURATION,
        event_action="operator_resume_config",
        source="api",
        actor_user=current_user,
        target_type="agent",
        target_id=agent_name,
        details={"mode": mode, "enabled": body.enabled, "effective": verdict.enabled},
    )
    return {
        "agent_name": agent_name,
        "enabled": verdict.enabled,
        "mode": mode,
        "effective": verdict.enabled,
        "source": verdict.source,
    }


# ============================================================================
# Outbound voice replies (TTS) — shared agent-level config (epic #24 / #25)
# ============================================================================


@router.get("/{agent_name}/voice-replies")
async def get_voice_replies_endpoint(
    agent_name: AuthorizedAgentByName,
    current_user: CurrentUser,
):
    """Per-agent outbound-voice config (epic #24 / #25; v2 ent#117).

    Returns the agent-level toggle + voice id, the per-channel voice-allowed flags,
    the ``effective_voice_id`` (agent voice id else platform default), and
    ``available`` — whether the platform has TTS configured at all — so the UI can
    show an inactive state instead of a dead toggle. ``default_voice_id`` is the
    platform default the agent falls back to when it has no voice of its own.
    """
    import services.tts_service as tts_service
    from services.settings_service import settings_service

    cfg = db.get_tts_config(agent_name)
    default_voice = settings_service.get_default_voice_id()
    return {
        "agent_name": agent_name,
        "enabled": cfg["enabled"],
        "voice_id": cfg["voice_id"],
        "channels": cfg["channels"],
        "effective_voice_id": cfg["voice_id"] or default_voice,
        "default_voice_id": default_voice,
        "available": tts_service.is_available(),
    }


@router.put("/{agent_name}/voice-replies", dependencies=[Depends(require_person)])
async def set_voice_replies_endpoint(
    agent_name: OwnedAgentByName,
    body: VoiceRepliesUpdate,
    current_user: CurrentUser,
):
    """Update per-agent voice config (owner-only; ent#117 partial update).

    Agent-level fields (``enabled`` + ``voice_id``, from the Settings surface) and
    per-channel voice-allowed flags (``channels``, from the channel panels) can be
    updated together or independently. Enabling requires an effective voice id:
    ``voice_id`` in the body, else a platform default voice. When enabled, the agent
    gains the ``send_voice_reply`` capability on channels whose flag is on; voice is
    no longer sent unconditionally — the agent chooses per message.
    """
    from services.settings_service import settings_service

    if body.enabled is None and body.channels is None:
        raise HTTPException(status_code=400, detail="provide 'enabled' and/or 'channels'")

    if body.enabled is not None:
        if body.enabled and not (body.voice_id or settings_service.get_default_voice_id()):
            raise HTTPException(
                status_code=400,
                detail="a voice_id is required to enable voice replies (or set a platform default voice)",
            )
        db.set_tts_config(agent_name, body.enabled, body.voice_id)

    if body.channels is not None:
        db.set_tts_channel_flags(agent_name, body.channels)

    await platform_audit_service.log(
        event_type=AuditEventType.CONFIGURATION,
        event_action="voice_replies_config",
        source="api",
        actor_user=current_user,
        target_type="agent",
        target_id=agent_name,
        details={
            "enabled": body.enabled,
            "has_voice_id": bool(body.voice_id),
            "channels": body.channels,
        },
    )
    cfg = db.get_tts_config(agent_name)
    default_voice = settings_service.get_default_voice_id()
    return {
        "agent_name": agent_name,
        "enabled": cfg["enabled"],
        "voice_id": cfg["voice_id"],
        "channels": cfg["channels"],
        "effective_voice_id": cfg["voice_id"] or default_voice,
    }


@router.post("/{agent_name}/voice-reply")
async def send_voice_reply_endpoint(
    agent_name: AuthorizedAgentByName,
    body: VoiceReplyRequest,
    current_user: CurrentUser,
):
    """Deliver one reply of the current channel turn as a voice note (ent#117).

    Backs the ``send_voice_reply`` MCP tool. Self-gated (an agent-scoped key may
    only speak as itself). Resolves the channel destination from the execution and
    delivers via the channel's send primitive. Fail-soft: gating/synthesis/delivery
    misses return ``{delivered: false, reason}`` (HTTP 200) so the agent falls back
    to text; an in-flight duplicate for the same turn returns 409.
    """
    # Self-gate (mirrors reports / heartbeat): an agent-scoped key can only speak
    # as itself; a user-scoped key already passed AuthorizedAgentByName.
    assert_own_agent(current_user, agent_name, detail="Agent-scoped key may only speak as itself")
    import config as app_config
    from services import voice_reply_service, idempotency_service

    # trinity-enterprise#341: refused when this agent's tool access removes send_voice_reply.
    assert_tool_allowed(current_user, "send_voice_reply")
    execution = db.get_execution(body.execution_id)
    if not execution or execution.agent_name != agent_name:
        return {"delivered": False, "reason": "execution_not_found"}
    # trinity-enterprise#1062: a voice note goes to the conversation of the turn
    # the agent is IN. A run that is not running is never that turn, so nothing
    # is sent; the agent answers in text, which reaches the right conversation.
    if (getattr(execution, "status", None) or "").lower() != TaskExecutionStatus.RUNNING.value:
        return {"delivered": False, "reason": "turn_not_live",
                "guidance": "That run is not running, so no voice note was sent. Reply in text."}

    # ent#700: an explicit address is the proactive path — any trigger (a
    # schedule, a loop, a delegated child) may use it, because the service puts
    # it through the proactive-text gates (consent, rate limit, audit). It is
    # decided before the conversation-based branches below, which exist only
    # because the in-session route has no consent check of its own.
    if body.recipient_email or body.to:
        from services import role_addressing

        try:
            recipient = role_addressing.resolve_single_recipient(
                agent_name,
                to=body.to,
                recipient_email=str(body.recipient_email) if body.recipient_email else None,
                noun="voice note",
                surface="voice",
                by_agent_key=bool(current_user.agent_name),
            )
        except role_addressing.RecipientRefused as e:
            # Fail-soft like every other voice refusal; names the role, never a person.
            return {
                "delivered": False,
                "channel": body.channel,
                "reason": e.detail["code"],
                "role": e.detail.get("role"),
                "guidance": e.detail["message"] + " No voice note was sent; reply with text.",
            }
        try:
            result = await voice_reply_service.send_proactive_voice(
                agent_name,
                recipient,
                body.channel,
                body.text,
                execution_id=body.execution_id,
                dedup_label=body.dedup_label or "",
                idempotency_key=body.idempotency_key,
                idempotency_ttl=body.idempotency_ttl,
            )
        except idempotency_service.EffectInProgressError:
            raise HTTPException(status_code=409, detail="A voice note to this recipient is already being sent")
        return _voice_result(result)

    # Only user-facing channel turns have a deliverable voice destination.
    channel = execution.source_channel or execution.triggered_by
    # #3232: a delegated child carries its parent's channel context only so its
    # completion report (consent-gated, ent#224/ent#265) can find the way back.
    # It must not speak into that conversation itself — this route has no
    # proactive-consent check. `source_channel_agent` is set by inheritance and
    # by a gated request's wake-up (`turn_audience._is_delegated`), so non-NULL
    # = inherited.
    if getattr(execution, "source_channel_agent", None):
        return {"delivered": False, "channel": channel, "reason": "delegated_turn"}
    if channel == app_config.PORTAL_SOURCE_CHANNEL:
        # #2157: the Workspace has no audio destination — but it is NOT text-only;
        # it narrates the agent's text whenever the client turns the speaker on.
        # A bare `not_a_channel_turn` stated only the first half, and agents
        # generalized it into "this surface is text-only, go to Slack" — a false
        # claim, made to a client, in the most credible voice in that UI. So the
        # portal gets its own reason plus a plain-language line, which keeps the
        # answer right even for a turn that never carried the system-prompt
        # fragment (older session, prompt trimmed).
        #
        # The two portal answers split on the SAME gate the speaker control
        # renders on — because "just switch the speaker on" is itself a false
        # remedy for an agent that has no voice configured, and pointing a client
        # at a control that is not there would re-make this bug facing the other
        # way.
        import services.tts_service as tts_service

        if tts_service.resolve_voice_id(agent_name):
            return {
                "delivered": False,
                "channel": channel,
                "reason": "portal_client_narrated",
                "guidance": (
                    "You cannot send an audio file on this surface, but it is not "
                    "text-only: the client hears your reply read aloud when they switch "
                    "on the speaker control in this conversation. Reply with text and, if "
                    "they asked to be spoken to, point them at that control — do not send "
                    "them to another channel, and do not repeat this status message to them."
                ),
            }
        return {
            "delivered": False,
            "channel": channel,
            "reason": "portal_voice_not_configured",
            "guidance": (
                "Voice is not set up for you, so this reply cannot be spoken here or "
                "anywhere else. Answer in text. Do not promise a spoken reply, do not "
                "send the client to another channel for one, and do not repeat this "
                "status message to them — the operator enables voice, not the client."
            ),
        }
    if channel not in ("telegram", "slack", "whatsapp"):
        # trinity#2999 AC 3: name the constraint and the way out, not just the trigger.
        return {
            "delivered": False,
            "channel": channel,
            "reason": "not_a_channel_turn",
            "guidance": (
                "This turn has no Telegram, Slack or WhatsApp conversation to reply into, "
                "so the voice note has nowhere to go. To speak to a person, call "
                "send_voice_reply again with `to` (a role, usually `primary`, the person "
                "you serve) and channel (telegram or whatsapp), or with recipient_email in "
                "place of `to`; they must have opted in to proactive messages from you. "
                "Otherwise reply with text."
            ),
        }
    if not execution.source_channel_chat_id:
        return {"delivered": False, "channel": channel, "reason": "no_destination"}
    # The other half of the ledger rule (ent#926): while another live turn on
    # this agent would speak into a different conversation, nothing tells the
    # two apart, so no voice note is sent and the agent answers in text.
    if await asyncio.to_thread(voice_reply_service.another_live_destination, agent_name, execution):
        return {"delivered": False, "channel": channel, "reason": "turn_ambiguous",
                "guidance": ("Another conversation on this agent is live right now, so this voice note could "
                             "not be matched to yours and was not sent. Reply in text.")}

    try:
        result = await voice_reply_service.send_voice_reply(
            agent_name=agent_name,
            channel=channel,
            chat_id=execution.source_channel_chat_id,
            thread_id=execution.source_channel_thread,
            text=body.text,
            execution_id=body.execution_id,
            dedup_label=body.dedup_label or "",
        )
    except idempotency_service.EffectInProgressError:
        raise HTTPException(status_code=409, detail="A voice note for this turn is already being sent")

    return _voice_result(result)


def _voice_result(result) -> dict:
    """The voice-reply wire shape: ``{delivered, channel, reason}`` plus
    ``guidance`` / ``max_chars`` and the ent#665 fields only when the service set them."""
    out = {"delivered": result.delivered, "channel": result.channel, "reason": result.reason}
    if getattr(result, "guidance", None):
        out["guidance"] = result.guidance
    if getattr(result, "max_chars", None):
        out["max_chars"] = result.max_chars
    # ent#665: present only when the request carried an idempotency_key.
    for k in ("sent", "suppressed_by", "first_sent_at", "first_execution_id"):
        if getattr(result, k, None) is not None:
            out[k] = getattr(result, k)
    return out


# ============================================================================
# Heartbeat Endpoint (RELIABILITY-004 / #307)
# ============================================================================


@router.post("/{agent_name}/heartbeat")
async def agent_heartbeat(agent_name: str, payload: HeartbeatPayload, request: Request):
    """Receive a liveness heartbeat from an agent (RELIABILITY-004 / #307).

    Authenticated with the agent's own ``TRINITY_MCP_API_KEY`` (Option B,
    least-privilege) — *not* the user JWT and not the master internal secret.
    An agent may only heartbeat itself: the key must be agent-scoped (or the
    system agent's own system-scoped key, #3814) and its bound ``agent_name``
    must equal the path. User/null keys → 403.

    Validation runs with ``track_usage=False`` so a 5s beat doesn't amplify the
    key's ``usage_count`` or write to SQLite on every beat. The write is
    best-effort: a Redis blip returns ``stored=false`` rather than 5xx, since
    the heartbeat is an additive signal and the 30s monitor stays authoritative.
    """
    from services import heartbeat_service

    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=403, detail="Heartbeat requires the agent's own MCP key")
    token = auth_header[7:]  # strip "Bearer "

    res = db.validate_mcp_api_key(token, track_usage=False)
    if not heartbeat_service.authorize_heartbeat(res, agent_name):
        raise HTTPException(status_code=403, detail="Heartbeat requires the agent's own MCP key")

    stored = heartbeat_service.record_heartbeat(
        agent_name, payload.model_dump(exclude_none=True)
    )
    return {"ok": True, "stored": stored}


# ============================================================================
# Fire-and-Forget Result Callback (#1083)
# ============================================================================

# Field caps for the result callback — well above a legitimate large transcript
# (the synchronous /api/task path already accepts these), low enough to bound a
# buggy/compromised agent. Enforced as a clean 413 (not a Pydantic 422) so the
# agent's status-code-driven retry logic treats it as a permanent reject.
_MAX_CALLBACK_RESPONSE_CHARS = 4_000_000
_MAX_CALLBACK_LOG_BYTES = 16_000_000

# Authoritative terminals a callback must NOT overwrite — short-circuit as an
# idempotent replay. FAILED is deliberately EXCLUDED: a row FAILED by the lease
# reaper (LEASE_EXPIRED) must still let a genuinely-late SUCCESS callback through
# to `apply_result`, whose CAS lets SUCCESS overwrite a non-cancelled terminal
# (#378 / Codex #2 — "not guarded against"). A duplicate FAILED callback on an
# already-FAILED row is harmless: the non-success CAS blocks it (won=False) so no
# side-effect re-runs. SUCCESS/CANCELLED/SKIPPED are final and replay-safe to ACK.
_AUTHORITATIVE_TERMINALS = frozenset({
    TaskExecutionStatus.SUCCESS,
    TaskExecutionStatus.CANCELLED,
    TaskExecutionStatus.SKIPPED,
})

# The durable async marker set at dispatch (PR2.F) — the ONLY RUNNING rows the
# callback may finalize. Keeps the callback from terminal-writing a sync /
# interactive execution the backend is mid-await on (Codex #3 / decision 2).
_ASYNC_DISPATCH_MARKER = "dispatched_async"


def _jittered_retry_after(base_seconds: int) -> int:
    """A jittered Retry-After (seconds) for a paused/throttled callback (#1085).

    Spreads ±50% around ``base`` so throttled agents don't realign on the same
    backoff edge and re-storm in lockstep when the hint elapses. Floored at 1."""
    base = max(1, int(base_seconds))
    return max(1, int(random.uniform(base * 0.5, base * 1.5)))


@router.get("/{agent_name}/executions/{execution_id}/turn-tier")
async def agent_execution_turn_tier(agent_name: str, execution_id: str, request: Request):
    """Which tier a running turn acts for (trinity-enterprise#926).

    Asked by the guard hook inside the agent container before a file tool
    reaches a path the shared policy keeps at owner tier or a shell command
    runs, and by the Gemini/Codex runtimes before a turn starts. Same auth as the
    heartbeat: the agent's OWN agent-scoped MCP key, nothing else. A turn that
    is not found, or belongs to another agent, answers 404.

    For a schedule-backed shared turn the answer also says why (#4281):
    `cause`, the schedule's name, its creator and the `remedy` code, so the
    refusal can name them instead of describing a chat. All four are null on
    every other turn.
    """
    from services import turn_tier_service

    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=403, detail="Turn tier requires the agent's own MCP key")
    res = db.validate_mcp_api_key(auth_header[7:], track_usage=False)
    if not heartbeat_service.authorize_heartbeat(res, agent_name):
        raise HTTPException(status_code=403, detail="Turn tier requires the agent's own MCP key")
    answer = turn_tier_service.turn_tier_answer(db, agent_name, execution_id)
    if answer is None:
        raise HTTPException(status_code=404, detail="Execution not found")
    return answer


@router.post("/{agent_name}/executions/{execution_id}/result")
async def agent_execution_result(
    agent_name: str,
    execution_id: str,
    payload: ExecutionResultEnvelope,
    request: Request,
):
    """Receive a fire-and-forget turn's terminal from the agent (#1083).

    Fully hardened and fail-closed. Auth mirrors the heartbeat endpoint
    (decision 2): the agent's OWN agent-scoped MCP key (Bearer), validated with
    ``track_usage=False`` and ``authorize_heartbeat`` (an agent may only report
    its own executions). Then an execution-ownership check and a **durable
    async-marker gate**.

    Acceptance rules (fail-closed):
      * Missing/non-Bearer auth, or a user or wrong-agent key → 403.
      * Execution missing or not owned by ``agent_name`` → 404.
      * Execution already terminal → idempotent replay → 200 ``{replayed: true}``
        (the row is final; no write happens — safe to ACK so the agent stops
        retrying).
      * Execution RUNNING but NOT carrying the ``dispatched_async`` marker → 409.
        This is the cross-path guard: a synchronous/interactive execution the
        backend is mid-await on must never be finalized from here. **In PR1 no
        execution is ever marked async, so every live RUNNING callback hits this
        409 — the endpoint ships hardened but inert until PR2 sets the marker.**
      * Oversized ``response``/``execution_log`` → 413.

    On accept the terminal flows through ``apply_result`` (release_slot=True — the
    callback owns the lease), which CAS-gates every side effect, so a duplicate
    callback is a no-op (no double activity close / breaker churn / slot drain).
    """
    from services import heartbeat_service
    from services.execution_envelope import terminal_from_callback_payload
    from services.task_execution_service import (
        dispatch_breaker_active,
        get_task_execution_service,
    )

    # ---- Auth: agent's own MCP key (mirror heartbeat) -----------------------
    auth_header = request.headers.get("Authorization")
    if not auth_header or not auth_header.startswith("Bearer "):
        raise HTTPException(status_code=403, detail="Result callback requires the agent's own MCP key")
    token = auth_header[7:]
    res = db.validate_mcp_api_key(token, track_usage=False)
    if not heartbeat_service.authorize_heartbeat(res, agent_name):
        raise HTTPException(status_code=403, detail="Result callback requires the agent's own MCP key")

    # ---- Ownership: the execution must exist and belong to this agent -------
    execution = db.get_execution(execution_id)
    if not execution or execution.agent_name != agent_name:
        # 404 (not 403) — don't leak existence of another agent's execution id.
        raise HTTPException(status_code=404, detail="Execution not found")

    # ---- Idempotent replay: an authoritative terminal is a no-op ACK --------
    # (FAILED falls through — a late SUCCESS may still correct a reaper
    # LEASE_EXPIRED via the CAS; a duplicate FAILED is CAS-blocked downstream.)
    if execution.status in _AUTHORITATIVE_TERMINALS:
        return {"ok": True, "replayed": True, "status": execution.status}

    # ---- Durable async-marker gate (fail-closed cross-path guard) ----------
    # RUNNING-sync / interactive rows (marker 'dispatched' / real-uuid / NULL) and
    # any non-async FAILED row are rejected — the callback only finalizes rows it
    # owns. A reaper-FAILED async row keeps its 'dispatched_async' marker, so a
    # late SUCCESS still passes here.
    if execution.claude_session_id != _ASYNC_DISPATCH_MARKER:
        raise HTTPException(
            status_code=409,
            detail="Execution was not async-dispatched; result callback rejected",
        )

    # ---- Body-size hardening ------------------------------------------------
    if payload.response is not None and len(payload.response) > _MAX_CALLBACK_RESPONSE_CHARS:
        raise HTTPException(status_code=413, detail="response too large")
    if payload.execution_log is not None:
        try:
            log_bytes = len(json.dumps(payload.execution_log))
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="execution_log is not JSON-serializable")
        if log_bytes > _MAX_CALLBACK_LOG_BYTES:
            raise HTTPException(status_code=413, detail="execution_log too large")

    # ---- #1085 re-delivery governor: shared-cause pause + rate caps --------
    # Master-flag gated (inert when OFF). Placed AFTER the replay-ACK (an
    # already-final row still ACKs 200 while paused) and the marker-409 (a
    # non-async row is still permanently rejected) so ONLY a legit accepted async
    # terminal is ever throttled. Throttle/pause raises **503 + Retry-After**,
    # NOT 429: 503 ∉ result_callback._PERMANENT_STATUSES, so a throttled callback
    # stays persisted on disk and retries on its jittered backoff — the startup
    # sweep and lease reaper remain the never-drop backstops. Fail-open:
    # rate_limiter.check / is_paused degrade to allow on a Redis outage.
    import config
    if config.REDELIVERY_GOVERNOR_ENABLED:
        from services import rate_limiter
        from services.redelivery_governor import get_redelivery_governor

        if get_redelivery_governor().is_paused():
            retry_after = _jittered_retry_after(config.REDELIVERY_PAUSE_RETRY_AFTER_SECONDS)
            logger.warning(
                "[#1085] result callback for %s held — fleet re-delivery paused (shared cause)",
                execution_id,
            )
            raise HTTPException(
                status_code=503,
                detail="Re-delivery paused (shared cause); retry later",
                headers={"Retry-After": str(retry_after)},
            )
        fleet = rate_limiter.check(
            "redelivery:fleet",
            config.REDELIVERY_FLEET_LIMIT,
            config.REDELIVERY_FLEET_WINDOW_SECONDS,
        )
        per_agent = rate_limiter.check(
            f"redelivery:agent:{agent_name}",
            config.REDELIVERY_AGENT_LIMIT,
            config.REDELIVERY_AGENT_WINDOW_SECONDS,
        )
        if not fleet.allowed or not per_agent.allowed:
            retry_after = max(fleet.retry_after, per_agent.retry_after, 1)
            logger.warning(
                "[#1085] result callback for %s throttled (fleet_ok=%s agent_ok=%s)",
                execution_id, fleet.allowed, per_agent.allowed,
            )
            raise HTTPException(
                status_code=503,
                detail="Re-delivery rate limit exceeded; retry later",
                headers={"Retry-After": str(retry_after)},
            )

    # ---- Build the normalized terminal + apply -----------------------------
    # The 3-way status map and the auth-is-never-cancellation guard live in
    # `terminal_from_callback_payload` (services/execution_envelope.py) since
    # #2944, because the cleanup watchdog now reads the same envelope shape off
    # an agent's retained terminal — one classification, two callers.
    envelope = terminal_from_callback_payload(payload, execution_id)

    svc = get_task_execution_service()
    result = await svc.apply_result(
        agent_name,
        envelope,
        # #1804: `include_failed=True` — this endpoint IS the late-SUCCESS path.
        # A lease reaper that beat the callback already FAILED the row and closed
        # the activity FAILED; the CAS lets a genuine late SUCCESS correct the
        # row, and the activity must follow. A `started`-only lookup returns None
        # here, so the pair would settle at execution=success, activity=failed —
        # permanently. Harmless for a FAILED callback: the close CAS refuses to
        # overwrite an already-closed activity.
        activity_id=db.get_open_activity_id_for_execution(execution_id, include_failed=True),
        breaker_enabled=dispatch_breaker_active(agent_name),
        release_slot=True,
    )
    if payload.terminal_reason:
        logger.info(
            "[#1083] result callback for %s applied: status=%s terminal_reason=%s",
            execution_id, result.status, payload.terminal_reason,
        )
    return {"ok": True, "replayed": False, "status": result.status}


# ============================================================================
# Terminal WebSocket Endpoint
# ============================================================================

@router.websocket("/{agent_name}/terminal")
async def agent_terminal(
    websocket: WebSocket,
    agent_name: str,
    mode: str = Query(default="claude"),
    model: str = Query(default=None)
):
    """Interactive terminal WebSocket for any agent."""
    await _terminal_manager.handle_terminal_session(
        websocket=websocket,
        agent_name=agent_name,
        mode=mode,
        decode_token_fn=decode_token,
        model=model
    )
