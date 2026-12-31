# mcp: monitoring.ts (get_fleet_health, get_agent_health, trigger_health_check)
"""
Monitoring API Router (MON-001).

Provides endpoints for agent health monitoring:
- Fleet-wide health status
- Individual agent health details
- Health history and trends
- Configuration management
- Manual health check triggers
"""

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, Optional, List, Tuple
from fastapi import APIRouter, Depends, HTTPException, Query, BackgroundTasks, Request

from database import db
from dependencies import get_current_user, require_admin, AuthorizedAgentByName
from db_models import (
    User,
    MonitoringConfig,
    FleetHealthStatus,
    FleetHealthSummary,
    AgentHealthDetail,
    AgentHealthSummary,
    AgentSyncHealth,
    FleetSyncSummary,
)
from models import AgentHealthBuckets
from services import monitoring_service
from services.monitoring_service import (
    perform_health_check,
    perform_fleet_health_check,
    get_monitoring_service,
    DEFAULT_CONFIG,
)
from services.agent_service import get_accessible_agents
from services.platform_audit_service import AuditEventType, platform_audit_service
from utils.helpers import parse_iso_timestamp


router = APIRouter(prefix="/api/monitoring", tags=["monitoring"])

logger = logging.getLogger(__name__)

# Sort key: lower number = higher severity, surfaces first.
_STATUS_SORT_ORDER = {"critical": 0, "unhealthy": 1, "degraded": 2, "unknown": 3, "healthy": 4}

# WebSocket manager for broadcasting health events
_websocket_manager = None
_filtered_websocket_manager = None

# #4893: what a health read says while monitoring is off — the state, the
# default, and where an admin turns it on (the admin-only Health tab of the
# Operations page, which carries the Enable monitoring button).
MONITORING_OFF_NOTICE = (
    "Monitoring is off (new installs start with it off), so agents are not checked"
    " on a schedule. An admin can turn it on in Operations › Health."
)


def _persist_monitoring_enabled(enabled: bool) -> bool:
    """Save the `enabled` flag onto the saved config so the choice survives
    backend restarts (#1121). Preserves all other fields. Returns whether the
    saved setting already said so (#4893: "already on/off" is the saved
    setting, not whether this worker's loop runs). The reader lives in the
    service (`monitoring_service.read_saved_config`), shared with every
    supervisor cycle."""
    saved = monitoring_service.read_saved_config()
    config = saved.model_copy(update={"enabled": enabled})
    db.set_setting(monitoring_service.MONITORING_CONFIG_KEY, json.dumps(config.model_dump()))
    return saved.enabled == enabled


# ============================================================================
# Builders (extracted for unit-test coverage — see #669)
# ============================================================================

def _coerce_status(raw: Any) -> str:
    """Map any persisted status value (incl. NULL / non-str) to a known label.

    The DB column is nullable, and partial health-check rows can land with
    `status = NULL`. Without coercion, building `AgentHealthSummary(status=...)`
    fails Pydantic validation (status is a required str) and the whole
    fleet-status endpoint returns 500. See #669.
    """
    if isinstance(raw, str) and raw:
        return raw
    return "unknown"


def _build_agent_summary(name: str, check: Optional[Dict[str, Any]]) -> AgentHealthSummary:
    """Build an `AgentHealthSummary` from a (possibly absent / partial) row.

    Tolerates `check is None` (no row at all), missing keys, NULL `status`,
    and NULL `error_message`. All defects in stored data degrade to
    `status="unknown"` instead of bubbling as a 500.
    """
    if not check:
        return AgentHealthSummary(name=name, status="unknown", issues=["No health check data"])

    error_message = check.get("error_message") or ""
    issues = error_message.split("; ") if error_message else []

    return AgentHealthSummary(
        name=name,
        status=_coerce_status(check.get("status")),
        docker_status=check.get("container_status"),
        network_reachable=check.get("reachable"),
        runtime_available=check.get("runtime_available"),
        last_check_at=check.get("checked_at"),
        issues=issues,
    )


# #3950: the statuses a reading can assert. Anything else counts as unknown —
# the same rule `_coerce_status` and `get_health_summary` apply.
_BUCKETS = ("healthy", "degraded", "unhealthy", "critical", "stopped")  # #4891
_DEFAULT_CHECK_INTERVAL_S = 30


def _monitoring_state() -> Tuple[bool, int]:
    """#4893: one read of the saved setting per request — whether monitoring is
    on, and the check interval the staleness bound uses.

    The saved setting, never whether this worker's loop runs or holds the
    lease: with two uvicorn workers, or in the boot window, that says nothing
    about whether monitoring is on. If the read raises, answer from the last
    setting this worker's supervisor read (every worker adopts it each cycle,
    leader or not); a worker that has read nothing yet holds the default,
    off. A health read never fails on this.
    """
    try:
        saved = monitoring_service.read_saved_config()
    except Exception:
        logger.warning("Could not read the saved monitoring setting; answering from the "
                       "last setting this worker read", exc_info=True)
        try:
            saved = get_monitoring_service().config
        except Exception:
            saved = None
        if not isinstance(saved, MonitoringConfig):
            return False, _DEFAULT_CHECK_INTERVAL_S
    interval = saved.docker_check_interval
    if not isinstance(interval, int) or isinstance(interval, bool):
        interval = _DEFAULT_CHECK_INTERVAL_S
    return saved.enabled is True, interval


def _stale_after_seconds(interval: int) -> int:
    """#3950: how old a reading may be and still describe the present.

    Three check cycles — the rule the monitoring loop's leader lease already
    uses (`MonitoringService._leader_ttl`): one or two missed refreshes are
    tolerated, a third means nobody is measuring. #4893: the interval is the
    saved one, the same on every worker.
    """
    return max(1, interval) * 3


def _mark_monitoring_state(detail: AgentHealthDetail, monitoring_on: bool) -> AgentHealthDetail:
    """#4893: every agent-health build path says whether monitoring is on and,
    while it is off, where it is turned on."""
    detail.monitoring_enabled = monitoring_on
    detail.monitoring_notice = None if monitoring_on else MONITORING_OFF_NOTICE
    return detail


def _format_age(seconds: float) -> str:
    seconds = int(seconds)
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 7200:
        return f"{seconds // 60}m"
    if seconds < 172800:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def _judge_reading(status: str, checked_at: Optional[str], *, stale_after: int,
                   monitoring_enabled: bool,
                   now: datetime) -> Tuple[str, Optional[str], Optional[str]]:
    """The status to show for a stored reading, the issue to lead with, and a
    note (information, never an issue).

    #3950, monitoring on: a row's status is a verdict about the moment it was
    taken; past `stale_after` it says nothing about now, so it reads `unknown`
    and says how old it is and what it last reported, instead of serving a
    days-old `healthy` in the present tense. A fresh reading is untouched.

    #4893, monitoring off: nothing refreshes a reading, so expiring it would
    throw away the check a person just ran. It keeps its status, and its age
    goes in the note, until retention deletes the row. The note is not an
    issue: a healthy agent is not shown as having one.

    An unreadable timestamp fails closed either way.
    """
    try:
        age = (now - parse_iso_timestamp(checked_at)).total_seconds()
    except Exception:
        return "unknown", "Last health check time unreadable — not a current reading", None
    if not monitoring_enabled:
        return status, None, (f"Last checked {_format_age(age)} ago (reported {status})."
                              " Monitoring is off, so this reading is not refreshed.")
    if age <= stale_after:
        return status, None, None
    return "unknown", (f"Last health check {_format_age(age)} ago (reported {status})"
                       " — not a current reading"), None


def _expire_stale_summaries(agents: List[AgentHealthSummary], *, stale_after: int,
                            monitoring_enabled: bool) -> None:
    now = datetime.now(timezone.utc)
    for agent in agents:
        if agent.last_check_at is None:
            continue  # no row at all: already `unknown`, "No health check data"
        status, issue, note = _judge_reading(agent.status, agent.last_check_at,
                                             stale_after=stale_after,
                                             monitoring_enabled=monitoring_enabled, now=now)
        agent.status = status
        agent.reading_note = note
        if issue:
            agent.issues = [issue, *agent.issues]


def _count_statuses(agents: List[AgentHealthSummary]) -> FleetHealthSummary:
    """#3950: the buckets come from the list they summarise, so they always
    total `total_agents` — an agent with no row, or an expired one, is counted
    `unknown` here exactly as it is listed."""
    summary = FleetHealthSummary(total_agents=len(agents))
    for agent in agents:
        bucket = agent.status if agent.status in _BUCKETS else "unknown"
        setattr(summary, bucket, getattr(summary, bucket) + 1)
    return summary


def _merge_sync_health(
    agents: List[AgentHealthSummary], agent_names: List[str]
) -> Optional[FleetSyncSummary]:
    """Annotate each summary with its git sync block (trinity-enterprise#707).

    The heartbeat precedent: an annotation, never a `status` change, so the
    sort and the health counts are untouched. A red agent gains one
    `sync: <reason> — <recommendation>` issue. Everything is computed before
    anything is applied, and a fault leaves every `sync` None and returns None
    — the sync read degrades on its own, never into "aggregation failed".
    """
    from services.sync_health_view import fleet_sync, sync_issue

    try:
        blocks, totals = fleet_sync(agent_names)
        models = {name: AgentSyncHealth(**block) for name, block in blocks.items()}
        issues = {name: sync_issue(block) for name, block in blocks.items()}
        summary = FleetSyncSummary(**totals)
    except Exception:
        logger.exception("Fleet sync-health read failed for %d agents", len(agent_names))
        return None
    for agent in agents:
        agent.sync = models.get(agent.name)
        issue = issues.get(agent.name)
        if issue:
            agent.issues = [*agent.issues, issue]
    return summary


def _status_sort_key(summary: AgentHealthSummary) -> int:
    """Sort key for fleet status — most severe first, unknowns in the middle."""
    return _STATUS_SORT_ORDER.get(summary.status, 3)


def set_websocket_manager(manager):
    """Set the WebSocket manager for broadcasting health events."""
    global _websocket_manager
    _websocket_manager = manager


def set_filtered_websocket_manager(manager):
    """Set the filtered WebSocket manager for Trinity Connect."""
    global _filtered_websocket_manager
    _filtered_websocket_manager = manager


async def _broadcast_health_change(
    agent_name: str,
    previous_status: str,
    current_status: str,
    issues: List[str]
):
    """Broadcast a health status change event via WebSocket."""
    from utils.helpers import utc_now_iso

    event = {
        "type": "agent_health_changed",
        "agent_name": agent_name,
        "previous_status": previous_status,
        "current_status": current_status,
        "issues": issues,
        "timestamp": utc_now_iso()
    }
    event_json = json.dumps(event)

    if _websocket_manager:
        await _websocket_manager.broadcast(event_json)

    if _filtered_websocket_manager:
        await _filtered_websocket_manager.broadcast_filtered(event)


# ============================================================================
# Fleet Status Endpoints
# ============================================================================

@router.get("/status", response_model=FleetHealthStatus)
async def get_fleet_status(
    current_user: User = Depends(get_current_user)
):
    """
    Get fleet-wide health summary.

    Returns health status for all agents the user can access.
    Admins see all agents; regular users see owned and shared agents.
    """
    # Get accessible agents
    from services.docker_service import list_all_agents_fast

    all_agents = list_all_agents_fast()
    all_agent_names = [a.name for a in all_agents]

    # Filter to accessible agents (unless admin)
    if current_user.role != "admin":
        agent = getattr(current_user, "agent_name", None)
        if isinstance(agent, str) and agent:
            # trinity-enterprise#706 D12: an agent key's fleet sweep sees its
            # owner's set (get_accessible_agents would narrow it to its reach).
            accessible_names = set(db.get_accessible_agent_names(
                current_user.email or "", is_admin=False) or [])
        else:
            accessible_names = {a["name"] for a in get_accessible_agents(current_user)}
        agent_names = [n for n in all_agent_names if n in accessible_names]
    else:
        agent_names = all_agent_names

    # #4893: one read of the saved setting answers every return below.
    monitoring_on, interval = _monitoring_state()
    notice = None if monitoring_on else MONITORING_OFF_NOTICE

    if not agent_names:
        return FleetHealthStatus(
            enabled=monitoring_on,
            monitoring_notice=notice,
            last_check_at=None,
            summary=FleetHealthSummary(total_agents=0),
            agents=[]
        )

    # #669: aggregator-side defects (NULL status, schema drift, partial rows)
    # must not propagate as 500. Degrade to an "unknown" payload so MCP clients
    # and the UI can render *something*.
    try:
        latest_checks = db.get_all_latest_health_checks(agent_names, "aggregate")
        agents = [_build_agent_summary(name, latest_checks.get(name)) for name in agent_names]
        stale_after = _stale_after_seconds(interval)
        _expire_stale_summaries(agents, stale_after=stale_after,
                                monitoring_enabled=monitoring_on)

        # RELIABILITY-004 / #307: merge the heartbeat liveness layer in a single
        # batched Redis round-trip (D4). This is the PASSIVE (pull) annotation —
        # it does not change `status`; it just annotates each summary so the
        # UI/MCP can show fast-path liveness. Heartbeat loss is surfaced ACTIVELY
        # (push) by the watch loop via the monitoring_alerts notification path,
        # not through this aggregation. Inside the try/except so a Redis blip
        # degrades, never 500s.
        from services.heartbeat_service import heartbeat_status_bulk
        hb_map = heartbeat_status_bulk(agent_names)
        for agent in agents:
            hb = hb_map.get(agent.name)
            if hb:
                agent.heartbeat_alive = hb["heartbeat_alive"]
                agent.last_heartbeat_age_s = hb["last_heartbeat_age_s"]
                agent.heartbeat_active_executions = hb["heartbeat_active_executions"]
                agent.heartbeat_memory_mb = hb["heartbeat_memory_mb"]
                agent.heartbeat_state = hb["heartbeat_state"]

        sync_summary = _merge_sync_health(agents, agent_names)

        agents.sort(key=_status_sort_key)
        summary = _count_statuses(agents)
    except Exception:
        logger.exception("Fleet health aggregation failed for %d agents", len(agent_names))
        return FleetHealthStatus(
            enabled=monitoring_on,
            monitoring_notice=notice,
            last_check_at=None,
            summary=FleetHealthSummary(total_agents=len(agent_names), unknown=len(agent_names)),
            agents=[
                AgentHealthSummary(name=n, status="unknown", issues=["Health aggregation failed"])
                for n in agent_names
            ],
        )

    # Include circuit breaker states for admin users
    cb_data = None
    if current_user.role == "admin":
        from services.agent_client import get_all_circuit_states
        all_states = get_all_circuit_states()
        cb_data = {
            name: state for name, state in all_states.items()
            if name in agent_names
        } or None

    return FleetHealthStatus(
        enabled=monitoring_on,
        monitoring_notice=notice,
        last_check_at=agents[0].last_check_at if agents else None,
        summary=summary,
        # #4893: no bound while monitoring is off — a reading keeps its status.
        stale_after_seconds=stale_after if monitoring_on else None,
        agents=agents,
        circuit_breakers=cb_data,
        sync_summary=sync_summary,
    )


# ============================================================================
# Agent Health Endpoints
# ============================================================================

def _declared_metrics_block(agent_name: str):
    """The informational declared-metric freshness block (ent#479 C5).

    Attached in the ROUTER, after both build paths, rather than inside
    `perform_health_check` — the scheduled fleet loop runs that function on
    every agent every cycle, and a business-metric read has no business
    costing the health loop a store query per agent per cycle.

    Wrapped: a store failure yields `None`, never a failed health check. The
    health of the platform does not depend on whether an agent's revenue
    number is current.
    """
    try:
        from services import metric_read_service
        return metric_read_service.freshness_summary(agent_name)
    except Exception as e:  # noqa: BLE001 — informational, never fatal
        logger.debug("[Health] Metrics block unavailable for %s: %s",
                     agent_name, e)
        return None


@router.get("/agents/{agent_name}", response_model=AgentHealthDetail)
async def get_agent_health(
    agent_name: AuthorizedAgentByName
):
    """
    Get detailed health information for a specific agent.

    Returns all layer health checks and historical metrics.
    """

    # Get latest checks for each layer
    docker_check = db.get_latest_health_check(agent_name, "docker")
    network_check = db.get_latest_health_check(agent_name, "network")
    business_check = db.get_latest_health_check(agent_name, "business")
    aggregate_check = db.get_latest_health_check(agent_name, "aggregate")

    # #4893: one read of the saved setting for both build paths.
    monitoring_on, interval = _monitoring_state()
    stale_after = _stale_after_seconds(interval)

    if not aggregate_check:
        # No health data - trigger a check
        fresh = await perform_health_check(
            agent_name, await asyncio.to_thread(monitoring_service.read_saved_config),
            store_results=True)
        # Both build paths get the block, or a caller whose agent has never
        # been checked would be told it has no metrics rather than that it has
        # not been checked.
        fresh.metrics = _declared_metrics_block(agent_name)
        fresh.stale_after_seconds = stale_after if monitoring_on else None  # #3950, #4893
        return _mark_monitoring_state(fresh, monitoring_on)

    # Build detailed response
    from db_models import DockerHealthCheck, NetworkHealthCheck, BusinessHealthCheck
    from utils.helpers import utc_now_iso

    docker = None
    if docker_check:
        docker = DockerHealthCheck(
            agent_name=agent_name,
            container_status=docker_check.get("container_status"),
            restart_count=docker_check.get("restart_count", 0),
            oom_killed=docker_check.get("oom_killed", False),
            cpu_percent=docker_check.get("cpu_percent"),
            memory_percent=docker_check.get("memory_percent"),
            memory_mb=docker_check.get("memory_mb"),
            checked_at=docker_check.get("checked_at", utc_now_iso())
        )

    network = None
    if network_check:
        network = NetworkHealthCheck(
            agent_name=agent_name,
            reachable=network_check.get("reachable", False),
            latency_ms=network_check.get("latency_ms"),
            error=network_check.get("error_message"),
            checked_at=network_check.get("checked_at", utc_now_iso())
        )

    business = None
    if business_check:
        business = BusinessHealthCheck(
            agent_name=agent_name,
            status=business_check.get("status", "unknown"),
            runtime_available=business_check.get("runtime_available"),
            claude_available=business_check.get("claude_available"),
            context_percent=business_check.get("context_percent"),
            active_execution_count=business_check.get("active_executions", 0),
            stuck_execution_count=0,  # Not stored directly
            recent_error_rate=business_check.get("error_rate", 0.0),
            checked_at=business_check.get("checked_at", utc_now_iso())
        )

    # Get historical metrics
    window = db.get_health_window_figures(agent_name, hours=24)
    uptime, avg_latency = window["uptime_percent"], window["avg_latency_ms"]

    # Parse issues from error_message
    issues = []
    if aggregate_check.get("error_message"):
        issues = aggregate_check["error_message"].split("; ")

    # #526: unified circuit-breaker block (same shape as
    # GET /api/agents/{name}/circuit-breaker).
    from services.circuit_breaker_view import build_circuit_breaker_block
    circuit_breaker = build_circuit_breaker_block(agent_name)

    # #3950: a stored verdict expires like the fleet view's does; #4893: while
    # monitoring is off it keeps its status and its age is a note.
    aggregate_status, lead, note = _judge_reading(
        _coerce_status(aggregate_check.get("status")), aggregate_check.get("checked_at"),
        stale_after=stale_after, monitoring_enabled=monitoring_on,
        now=datetime.now(timezone.utc))
    if lead:
        issues = [lead, *issues]

    detail = AgentHealthDetail(
        agent_name=agent_name,
        aggregate_status=aggregate_status,
        stale_after_seconds=stale_after if monitoring_on else None,
        reading_note=note,
        last_check_at=aggregate_check.get("checked_at"),
        docker=docker,
        network=network,
        business=business,
        issues=issues,
        recent_alerts=[],  # TODO: Fetch from notifications
        uptime_percent_24h=round(uptime, 2) if uptime is not None else None,
        avg_latency_24h_ms=round(avg_latency, 2) if avg_latency is not None else None,
        checks_24h=window["checks"],
        latency_samples_24h=window["latency_samples"],
        circuit_breaker=circuit_breaker,
    )
    detail.metrics = _declared_metrics_block(agent_name)
    return _mark_monitoring_state(detail, monitoring_on)


@router.get("/agents/{agent_name}/history")
async def get_agent_health_history(
    agent_name: AuthorizedAgentByName,
    hours: int = Query(24, ge=1, le=168),  # Max 7 days
    check_type: str = Query("aggregate", regex="^(docker|network|business|aggregate)$"),
    limit: int = Query(100, ge=1, le=1000)
):
    """
    Get health check history for an agent.

    Returns the newest `limit` checks in the window, newest first. #4686:
    `has_more` is true when older checks in the window were cut, and
    `covered_since` is the oldest returned check's time — a capped read cannot
    pass for the whole window. When `has_more` is false the read covers the
    whole window and `covered_since` is only the oldest check in it. For a
    whole window use `/history/buckets`.
    """
    history, has_more = db.get_agent_health_history_page(agent_name, check_type, hours, limit)

    return {
        "agent_name": agent_name,
        "check_type": check_type,
        "hours": hours,
        "count": len(history),
        "has_more": has_more,
        "covered_since": history[-1]["checked_at"] if history else None,
        "checks": history
    }


@router.get("/agents/{agent_name}/history/buckets", response_model=AgentHealthBuckets)
async def get_agent_health_buckets(
    agent_name: AuthorizedAgentByName,
    hours: int = Query(24, ge=1, le=168),  # Max 7 days
):
    """
    Hourly reachability and latency for an agent over the last `hours` (#4686).

    The row read above is capped at its newest 1000 checks, about 8 hours at
    the default cadence, so a week can only be read as an aggregate. Dense:
    every clock-hour of `[now - hours, now]`, the first and last partial. An
    hour with `checks: 0` recorded nothing (monitoring off, or older than the
    install keeps health checks) and must not be drawn as down.

    The aggregate scans up to a week of rows, so it runs off the event loop.
    """
    body = await asyncio.to_thread(db.get_agent_reachability_buckets, agent_name, hours)
    return AgentHealthBuckets(agent_name=agent_name, check_type="network", hours=hours, **body)


@router.post("/agents/{agent_name}/check", response_model=AgentHealthDetail)
async def trigger_health_check(
    agent_name: AuthorizedAgentByName,
    current_user: User = Depends(get_current_user)
):
    """
    Trigger an immediate health check for an agent.

    Forces a fresh health check regardless of schedule.

    ent#293 review: the `require_admin` here was redundant — `AuthorizedAgentByName`
    already restricts this to callers who own or are shared the agent — and once
    admin gates stopped accepting agent-scoped keys it made the surface
    incoherent: an ops agent could READ health (`GET /status`,
    `GET /agents/{name}`, both non-admin) but not REFRESH it. Triggering a probe
    on an agent you can already see is a USE of a capability, not a grant of one,
    so it takes the same gate as its siblings.

    #631 — this endpoint is the documented manual recovery path out of the
    dormant circuit state. Reset the circuit before running the check so the
    probe actually executes (rather than being short-circuited by the
    dormant guard in perform_health_check).
    """
    try:
        from services.agent_client import reset_circuit
        reset_circuit(agent_name)
    except Exception as exc:
        # Best-effort. If Redis is down the dormant guard fail-opens anyway.
        import logging
        logging.getLogger(__name__).warning(
            "Manual /check could not reset circuit for %s: %s", agent_name, exc
        )

    # Perform health check
    config = await asyncio.to_thread(monitoring_service.read_saved_config)
    result = await perform_health_check(agent_name, config, store_results=True)

    # Broadcast status if changed
    previous_check = db.get_agent_health_history(agent_name, "aggregate", hours=1, limit=2)
    if len(previous_check) > 1:
        previous_status = previous_check[1].get("status", "unknown")
        if previous_status != result.aggregate_status:
            await _broadcast_health_change(
                agent_name,
                previous_status,
                result.aggregate_status,
                result.issues
            )

    # #4893: the caller learns whether monitoring will keep this reading fresh.
    monitoring_on, _ = _monitoring_state()
    return _mark_monitoring_state(result, monitoring_on)


# ============================================================================
# Alerts Endpoint
# ============================================================================

@router.get("/alerts")
async def get_active_alerts(
    current_user: User = Depends(require_admin),
    status: str = Query("pending", regex="^(pending|acknowledged|all)$"),
    limit: int = Query(50, ge=1, le=200)
):
    """
    Get active monitoring alerts.

    Admin only. Returns notifications with category='health'.
    """
    # Query notifications with health category
    notifications = db.list_notifications(
        status=None if status == "all" else status,
        category="health",
        limit=limit
    )

    return {
        "count": len(notifications),
        "alerts": notifications
    }


# ============================================================================
# Configuration Endpoints
# ============================================================================

@router.get("/config", response_model=MonitoringConfig)
async def get_monitoring_config(
    current_user: User = Depends(require_admin)
):
    """
    Get current monitoring configuration.

    Admin only.
    """
    return monitoring_service.read_saved_config()


@router.put("/config", response_model=MonitoringConfig)
async def update_monitoring_config(
    config: MonitoringConfig,
    current_user: User = Depends(require_admin)
):
    """
    Update monitoring configuration.

    Admin only. #4893: the change is saved, this worker acts on it at once,
    and every other worker within one check cycle — each one's supervisor
    reads the saved setting every cycle.
    """
    # #1121: `enabled` is the loop's on/off switch, but every MonitoringConfig
    # field has a default — so a body that omits `enabled` would deserialize to
    # `enabled=False` and silently tear down a running loop on a routine
    # interval tweak. Only treat `enabled` as authoritative when the client
    # explicitly sent it; otherwise preserve the persisted run-state.
    if "enabled" not in config.model_fields_set:
        config = config.model_copy(
            update={"enabled": monitoring_service.read_saved_config().enabled})

    # Save to settings
    db.set_setting(monitoring_service.MONITORING_CONFIG_KEY, json.dumps(config.model_dump()))

    # #4893: the saved setting is the single source of truth (#1121), and every
    # worker's supervisor follows it each cycle. This one acts now.
    await monitoring_service.nudge_monitoring_service()

    return config


@router.post("/enable")
async def enable_monitoring(
    current_user: User = Depends(require_admin)
):
    """
    Enable the monitoring service.

    Admin only. Turns on the periodic health check on every worker.
    """
    # #1121: save enabled=True so the choice survives restarts. #4893: every
    # worker's supervisor reads it within one cycle; this one acts now. The
    # status keys are kept for existing clients and now describe the saved
    # setting, not this worker's loop.
    already = _persist_monitoring_enabled(True)
    await monitoring_service.nudge_monitoring_service()

    if already:
        return {"status": "already_running", "message": "Monitoring is already on"}
    return {"status": "starting",
            "message": "Monitoring is on; every backend worker starts checking within one check interval"}


@router.post("/disable")
async def disable_monitoring(
    current_user: User = Depends(require_admin)
):
    """
    Disable the monitoring service.

    Admin only. Turns off the periodic health check on every worker.
    """
    # #1121: save enabled=False so a disabled fleet stays disabled across
    # restarts. #4893: every worker's supervisor — including one that is not
    # the worker answering this request — stops probing within one cycle.
    already = _persist_monitoring_enabled(False)
    await monitoring_service.nudge_monitoring_service()

    if already:
        return {"status": "already_stopped", "message": "Monitoring is already off"}
    return {"status": "stopping",
            "message": "Monitoring is off; every backend worker stops checking within one check interval"}


# ============================================================================
# Batch Operations
# ============================================================================

@router.post("/check-all")
async def trigger_fleet_health_check(
    background_tasks: BackgroundTasks,
    current_user: User = Depends(require_admin)
):
    """
    Trigger health checks for all running agents.

    Admin only. Runs checks in background.
    """
    from services.docker_service import list_all_agents_fast

    agents = list_all_agents_fast()
    # trinity-enterprise#69: ghosts excluded from fleet health (see monitoring_service).
    running_agents = [
        a.name for a in agents
        if a.status == "running" and getattr(a, "ephemeral", False) is not True
    ]

    if not running_agents:
        return {"status": "no_agents", "message": "No running agents to check"}

    # Run in background
    async def run_checks():
        config = await asyncio.to_thread(monitoring_service.read_saved_config)
        await perform_fleet_health_check(running_agents, config, store_results=True)

    background_tasks.add_task(run_checks)

    return {
        "status": "started",
        "message": f"Health checks started for {len(running_agents)} agents",
        "agents": running_agents
    }


@router.get("/cleanup-status")
async def get_cleanup_status(
    current_user: User = Depends(require_admin)
):
    """
    Get cleanup service status and last run report.

    Admin only. Returns the latest cleanup report with counts of
    stale resources found and cleaned.
    """
    from services.cleanup_service import cleanup_service

    report = cleanup_service.last_report
    return {
        "running": cleanup_service._running,
        "interval_seconds": cleanup_service.poll_interval,
        "last_run_at": cleanup_service.last_run_at,
        "last_report": report.to_dict() if report else None,
    }


@router.post("/cleanup-trigger")
async def trigger_cleanup(
    current_user: User = Depends(require_admin)
):
    """
    Trigger an immediate cleanup cycle.

    Admin only. Runs cleanup synchronously and returns the report.
    """
    from services.cleanup_service import cleanup_service

    report = await cleanup_service.run_cleanup()
    return {
        "status": "completed",
        "report": report.to_dict(),
    }


@router.delete("/history")
def cleanup_health_history(
    request: Request,
    days: int = Query(7, ge=1, le=90),
    current_user: User = Depends(require_admin)
):
    """
    Delete old health check records.

    Admin only. Deletes records older than specified days. Behind the same
    mass-deletion guard as the retention sweep (#5430): a delete it refuses is a
    409 and removes nothing.

    A plain `def`, so FastAPI runs it in its threadpool: the count and the delete
    can touch a whole threshold's worth of rows (#4674).
    """
    from services.cleanup_service import (
        HealthHistoryDeleteRefused,
        delete_health_history,
    )

    try:
        deleted = delete_health_history(days)
    except HealthHistoryDeleteRefused as refused:
        verdict = refused.verdict
        if verdict.reason == "over_threshold":
            detail = (
                f"Nothing was deleted: more than {verdict.threshold} health checks "
                f"are older than {days} days, which needs an approval. Set "
                f"health_check_retention_days to {days}, then approve the deletion "
                "in Settings → Retention."
            )
        else:
            detail = (
                "Nothing was deleted: the number of health checks to delete could "
                f"not be confirmed ({verdict.reason})."
            )
        raise HTTPException(status_code=409, detail=detail) from refused

    # This thread has no event loop of its own, so `asyncio.run` drives the async
    # audit call here; the insert stays off the server's loop too.
    asyncio.run(platform_audit_service.log(
        event_type=AuditEventType.CONFIGURATION,
        event_action="health_history_delete",
        source="api",
        actor_user=current_user,
        actor_ip=request.client.host if request.client else None,
        target_type="health_checks",
        endpoint=request.scope["path"],
        request_id=getattr(request.state, "request_id", None),
        details={"days": days, "deleted_records": deleted},
    ))
    return {
        "status": "success",
        "deleted_records": deleted,
        "retention_days": days
    }
