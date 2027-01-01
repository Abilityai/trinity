# mcp: none — Operating Room fleet ops (fleet restart, #1860) — an admin / ops-key surface, not an agent capability
"""
Fleet Operations routes for the Trinity backend.

Provides endpoints for platform-wide operations:
- Fleet status and health
- Fleet-wide start/stop/restart
- Schedule control (pause/resume)
- Emergency stop

These endpoints are admin-only and intended for platform operations.
"""
import asyncio
import os
import logging
import concurrent.futures
from datetime import datetime, timedelta
from typing import Optional, List
from fastapi import APIRouter, Depends, HTTPException, Request, Query
import httpx

from models import User
from database import db
from dependencies import get_current_user, assert_admin, reject_agent_principal
from services.docker_service import get_agent_container, docker_client, list_all_agents_fast
from services.docker_utils import container_stop
from services.agent_client import get_agent_client
from services.agent_service.lifecycle import restart_agent_internal
from services.agent_service.stats import invalidate_context_stats_cache
from db.agents import SYSTEM_AGENT_NAME
from redis_breaker_util import get_breaker_redis, SingleFlightLock, LeaseState
from utils.helpers import utc_now_iso
from services.platform_audit_service import platform_audit_service, AuditEventType

router = APIRouter(prefix="/api/ops", tags=["operations"])
from services import fleet_ops_service, ops_costs_service, schedule_tier_alerts, turn_tier_service

logger = logging.getLogger(__name__)

# #1860: one fleet restart at a time. A client timeout (nginx 60s / Cloudflare
# ~100s) invites a retry while the first loop is still running server-side, and
# two loops interleaving stop/start on the same agent is the #799/#1817
# stop-racing-start wedge class. TTL bounds a crashed holder; the live loop
# refreshes its own lease each iteration, ownership-checked (#1919).
# #1919: the TTL must outlive the slowest SINGLE agent, or a mid-agent lapse is
# arithmetically guaranteed on the slow path — the refresh is per-iteration, and
# start_agent_internal runs skill injection, itself sized at
# skill_service._INJECT_LOCK_TTL_SECONDS (1800s worst case) + container-stop
# margin. Keep the two constants linked when either side changes.


# ============================================================================
# Fleet Status & Health
# ============================================================================

# #4672: `/fleet/status` asks every running agent for its session. Each ask is
# bounded and they run side by side, so the response takes about as long as the
# slowest answer that arrives in time — never the sum, and never longer than
# the bound because of one wedged agent.
FLEET_STATUS_AGENT_TIMEOUT_S = 3.0
FLEET_STATUS_CONCURRENCY = 10


@router.get("/fleet/status")
async def get_fleet_status(
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """
    Get status of all agents in the fleet.

    Admin-only. Returns a comprehensive list of all agents with their
    container status, context usage, last activity time, and system agent flag.
    """
    # #2323 — per-route opt-in for the bounded read-only `ops` key.
    # `ADMIN_GATE_SCOPES` keeps ops keys out of admin gates by default, so a
    # NEW ops route is inaccessible until someone adds this — the failure
    # direction we want. Only GET routes carry it; every write below stays bare.
    assert_admin(current_user, allow_scopes={"ops"})

    agents = list_all_agents_fast()

    fleet_status = []
    context_stats = {}

    # Context stats for the running agents. #4672: read CONCURRENTLY, each
    # under its own bound — awaited one after another, one slow agent held the
    # whole response (and the mobile admin polls this every 15 s). An agent
    # that does not answer in time simply has no context in this response,
    # exactly as one that errors.
    running_agents = [a for a in agents if a.status == "running"]
    gate = asyncio.Semaphore(FLEET_STATUS_CONCURRENCY)

    async def _context(agent_name: str):
        try:
            async with gate:
                session_info = await asyncio.wait_for(
                    get_agent_client(agent_name).get_session(), FLEET_STATUS_AGENT_TIMEOUT_S)
        except Exception:  # noqa: BLE001 — not responding / too slow: skip its context
            return
        if session_info:
            context_stats[agent_name] = {
                "context_tokens": session_info.context_tokens,
                "context_window": session_info.context_window,
                "context_percent": session_info.context_percent
            }

    await asyncio.gather(*(_context(a.name) for a in running_agents))

    # #4672: every agent's owner row in one query, not one per agent.
    owners = db.get_agent_owners([a.name for a in agents])

    # Get last activity for each agent
    for agent in agents:
        agent_name = agent.name

        # Get owner info
        owner = owners.get(agent_name)
        is_system = owner.get("is_system", False) if owner else False

        # Get last activity from database
        last_activity = db.get_agent_last_activity(agent_name) if hasattr(db, 'get_agent_last_activity') else None

        agent_status = {
            "name": agent_name,
            "status": agent.status,
            "is_system": is_system,
            "created_at": agent.created.isoformat() if agent.created else None,
            "context": context_stats.get(agent_name),
            "last_activity": last_activity
        }

        fleet_status.append(agent_status)

    # Calculate summary
    total = len(agents)
    running = sum(1 for a in agents if a.status == "running")
    stopped = sum(1 for a in agents if a.status != "running")
    high_context = sum(
        1 for name, stats in context_stats.items()
        if stats.get("context_percent", 0) > 75
    )

    return {
        "timestamp": utc_now_iso(),
        "summary": {
            "total": total,
            "running": running,
            "stopped": stopped,
            "high_context": high_context
        },
        "agents": fleet_status
    }


@router.get("/fleet/health")
async def get_fleet_health(
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Thin since #1028 — gate here, orchestration in fleet_ops_service."""
    assert_admin(current_user, allow_scopes={"ops"})
    return await fleet_ops_service.get_fleet_health_impl(request, current_user)


# ============================================================================
# Fleet Operations
# ============================================================================

@router.post("/fleet/restart")
async def restart_fleet(
    request: Request,
    current_user: User = Depends(get_current_user),
    filter_status: Optional[str] = Query(None, description="Only restart agents with this status"),
    system_prefix: Optional[str] = Query(None, description="Only restart agents matching this system prefix")
):
    """Thin since #1028 — gate here, orchestration in fleet_ops_service."""
    assert_admin(current_user)
    return await fleet_ops_service.restart_fleet_impl(request, current_user, filter_status, system_prefix)


@router.post("/fleet/stop")
async def stop_fleet(
    request: Request,
    current_user: User = Depends(get_current_user),
    system_prefix: Optional[str] = Query(None, description="Only stop agents matching this system prefix")
):
    """Thin since #1028 — gate here, orchestration in fleet_ops_service."""
    assert_admin(current_user)
    return await fleet_ops_service.stop_fleet_impl(request, current_user, system_prefix)


# ============================================================================
# Schedule Control
# ============================================================================

@router.get("/schedules")
async def list_all_schedules(
    request: Request,
    current_user: User = Depends(get_current_user),
    agent_name: Optional[str] = Query(None, description="Filter by agent name"),
    enabled_only: bool = Query(False, description="Only return enabled schedules")
):
    """
    List all schedules across all agents.

    Admin-only. Returns schedule information including next run times
    and recent execution status, and what tier each schedule's runs get and
    who created it (#4281).
    """
    # #2323 — per-route opt-in for the bounded read-only `ops` key.
    # `ADMIN_GATE_SCOPES` keeps ops keys out of admin gates by default, so a
    # NEW ops route is inaccessible until someone adds this — the failure
    # direction we want. Only GET routes carry it; every write below stays bare.
    assert_admin(current_user, allow_scopes={"ops"})

    schedules = db.list_all_schedules()

    # Apply filters
    if agent_name:
        schedules = [s for s in schedules if s.agent_name == agent_name]
    if enabled_only:
        schedules = [s for s in schedules if s.enabled]

    # #1265: one bulk query for the latest execution of every schedule, instead
    # of a get_schedule_executions() call per schedule (N+1 that grew with the
    # total schedule count across the fleet).
    latest_by_schedule = db.get_latest_execution_per_schedule([s.id for s in schedules])
    # #4281: rating every schedule reads its creator and its agent's owner. Two
    # bulk queries up front keep this route's cost flat in the fleet size.
    # The preload is an optimisation: when it fails, each row is rated by the
    # per-row lookups, and shows `runs_as: null` if those fail too.
    tier_lookups = turn_tier_service.RunTierLookups(db)
    try:
        tier_lookups.preload([s.agent_name for s in schedules], [s.owner_id for s in schedules])
    except Exception as exc:  # noqa: BLE001 - degrade to per-row lookups, never fail the read
        logger.warning("[#4281] run-tier preload failed on the fleet schedule read: %s", exc)

    # Build response with schedule details
    schedule_list = []
    for schedule in schedules:
        last_execution = latest_by_schedule.get(schedule.id)

        schedule_data = {
            "id": schedule.id,
            "agent_name": schedule.agent_name,
            "name": schedule.name,
            "cron_expression": schedule.cron_expression,
            "message": schedule.message,
            "enabled": schedule.enabled,
            "timezone": schedule.timezone,
            "description": schedule.description,
            "created_at": schedule.created_at.isoformat() if schedule.created_at else None,
            "last_run_at": schedule.last_run_at.isoformat() if schedule.last_run_at else None,
            "next_run_at": schedule.next_run_at.isoformat() if schedule.next_run_at else None,
            # last_execution is the slim dict from get_latest_execution_per_schedule
            # (#1265): only dashboard fields, timestamps already ISO-normalised.
            "last_execution": last_execution,
            **turn_tier_service.schedule_read_fields(
                tier_lookups, schedule.agent_name, schedule, show_creator=True,
                viewer_id=getattr(current_user, "id", None)),
        }
        schedule_list.append(schedule_data)

    # Calculate summary
    total = len(schedules)
    enabled = sum(1 for s in schedules if s.enabled)
    disabled = total - enabled

    # Group by agent
    agents_with_schedules = len(set(s.agent_name for s in schedules))

    return {
        "timestamp": utc_now_iso(),
        "summary": {
            "total": total,
            "enabled": enabled,
            "disabled": disabled,
            "agents_with_schedules": agents_with_schedules
        },
        "schedules": schedule_list
    }


@router.post("/schedules/pause")
async def pause_all_schedules(
    request: Request,
    current_user: User = Depends(get_current_user),
    agent_name: Optional[str] = Query(None, description="Only pause schedules for this agent")
):
    """
    Pause all schedules (or schedules for a specific agent).

    Admin-only. Use for maintenance windows or incident response.
    """
    assert_admin(current_user)

    # Get all enabled schedules
    schedules = db.list_all_enabled_schedules()

    # Filter by agent if specified
    if agent_name:
        schedules = [s for s in schedules if s.agent_name == agent_name]

    paused = 0
    for schedule in schedules:
        try:
            db.set_schedule_enabled(schedule.id, False)
            # Dedicated scheduler syncs from database automatically
            paused += 1
        except Exception as e:
            logger.error(f"Failed to pause schedule {schedule.id}: {e}")
    # #4281: this writes `enabled` without the schedule routes, so it decides
    # the restricted-schedule alerts itself (one read per agent x creator).
    schedule_tier_alerts.sync_schedules(schedules)

    return {
        "success": True,
        "message": f"Paused {paused} schedule(s)",
        "paused_count": paused,
        "agent_filter": agent_name
    }


@router.post("/schedules/resume")
async def resume_all_schedules(
    request: Request,
    current_user: User = Depends(get_current_user),
    agent_name: Optional[str] = Query(None, description="Only resume schedules for this agent")
):
    """
    Resume all paused schedules (or schedules for a specific agent).

    Admin-only.
    """
    assert_admin(current_user)

    # Get all disabled schedules
    schedules = db.list_all_disabled_schedules() if hasattr(db, 'list_all_disabled_schedules') else []

    # If no specific method, get all schedules
    if not schedules:
        all_schedules = []
        agents = list_all_agents_fast()
        for agent in agents:
            agent_schedules = db.list_agent_schedules(agent.name)
            all_schedules.extend([s for s in agent_schedules if not s.enabled])
        schedules = all_schedules

    # Filter by agent if specified
    if agent_name:
        schedules = [s for s in schedules if s.agent_name == agent_name]

    resumed = 0
    for schedule in schedules:
        try:
            db.set_schedule_enabled(schedule.id, True)
            # Dedicated scheduler syncs from database automatically
            resumed += 1
        except Exception as e:
            logger.error(f"Failed to resume schedule {schedule.id}: {e}")
    schedule_tier_alerts.sync_schedules(schedules)  # #4281, as pause above

    return {
        "success": True,
        "message": f"Resumed {resumed} schedule(s)",
        "resumed_count": resumed,
        "agent_filter": agent_name
    }




@router.post("/emergency-stop")
async def emergency_stop(
    request: Request,
    current_user: User = Depends(get_current_user),
    system_prefix: Optional[str] = Query(
        None,
        description="Optional: Only stop agents whose names start with this prefix"
    )
):
    """Thin since #1028 — gate here, orchestration in fleet_ops_service."""
    assert_admin(current_user)
    return await fleet_ops_service.emergency_stop_impl(request, current_user, system_prefix)


# ============================================================================
# Alerts
# ============================================================================

@router.get("/alerts")
async def list_alerts(
    request: Request,
    current_user: User = Depends(get_current_user),
    limit: int = Query(50, ge=1, le=200),
    severity: Optional[str] = Query(None, description="Filter by severity: critical, warning, info")
):
    """
    List recent operational alerts.

    Admin-only. Alerts are derived from platform events.
    """
    # #2323 — per-route opt-in for the bounded read-only `ops` key.
    # `ADMIN_GATE_SCOPES` keeps ops keys out of admin gates by default, so a
    # NEW ops route is inaccessible until someone adds this — the failure
    # direction we want. Only GET routes carry it; every write below stays bare.
    assert_admin(current_user, allow_scopes={"ops"})

    # TODO: Implement dedicated alerts table
    # For now, return placeholder - check fleet health for issues

    return {
        "timestamp": utc_now_iso(),
        "alerts": [],
        "message": "Alerts feature coming soon. Check fleet health for current issues."
    }


@router.post("/alerts/{alert_id}/acknowledge")
async def acknowledge_alert(
    alert_id: str,
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """
    Acknowledge an alert.

    Admin-only.
    """
    assert_admin(current_user)

    # TODO: Implement when alerts table is added
    return {
        "success": True,
        "message": "Alert acknowledgment feature coming soon"
    }


# ============================================================================
# Cost & Observability (powered by OTel)
# ============================================================================

# Import OTel configuration from observability module (enabled by default)
# OTEL_* consts moved to services/fleet_ops_service.py with their only consumer (#1028)


@router.get("/costs")
async def get_ops_costs(
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """Thin since #1028 — gate here, orchestration in fleet_ops_service."""
    assert_admin(current_user, allow_scopes={"ops"})
    return await ops_costs_service.get_ops_costs_impl(request, current_user)






# ============================================================================
# Fleet Auth Report (SUB-001)
# ============================================================================

@router.get("/auth-report")
async def get_auth_report(
    request: Request,
    current_user: User = Depends(get_current_user)
):
    """
    Get authentication status report for all agents.

    Admin-only. Shows subscription/API key usage across the fleet.
    """
    # #2323 — per-route opt-in for the bounded read-only `ops` key.
    # `ADMIN_GATE_SCOPES` keeps ops keys out of admin gates by default, so a
    # NEW ops route is inaccessible until someone adds this — the failure
    # direction we want. Only GET routes carry it; every write below stays bare.
    assert_admin(current_user, allow_scopes={"ops"})

    agents = list_all_agents_fast()

    # Track auth modes
    subscription_agents = []
    api_key_agents = []
    not_configured_agents = []
    # trinity-enterprise#1597: a fourth bucket only when a managed model source
    # provider is registered; without one the report is today's, key for key.
    from services import model_source_provider
    managed_agents = [] if model_source_provider.is_registered() else None

    # Get subscription info for all agents
    for agent in agents:
        agent_name = agent.name

        # Skip system agent
        owner = db.get_agent_owner(agent_name)
        is_system = owner.get("is_system", False) if owner else False
        if is_system:
            continue

        # Check for subscription assignment
        subscription = db.get_agent_subscription(agent_name)
        has_api_key = db.get_use_platform_api_key(agent_name) or False

        agent_info = {
            "name": agent_name,
            "status": agent.status,
        }

        if subscription:
            agent_info["subscription_name"] = subscription.name
            subscription_agents.append(agent_info)
        elif managed_agents is not None and model_source_provider.is_managed(
            agent_name, getattr(agent, "runtime", None)
        ):
            managed_agents.append(agent_info)
        elif has_api_key:
            api_key_agents.append(agent_info)
        else:
            not_configured_agents.append(agent_info)

    # Get subscription summary
    subscriptions = db.list_subscriptions_with_agents()
    subscription_summary = [
        {
            "name": s.name,
            "subscription_type": s.subscription_type,
            "agent_count": s.agent_count,
            "agents": s.agents,
        }
        for s in subscriptions
    ]

    report = {
        "timestamp": utc_now_iso(),
        "summary": {
            "total_agents": len(agents) - len([a for a in agents if db.get_agent_owner(a.name) and db.get_agent_owner(a.name).get("is_system")]),
            "using_subscription": len(subscription_agents),
            "using_api_key": len(api_key_agents),
            "not_configured": len(not_configured_agents),
            "subscription_count": len(subscriptions),
        },
        "by_auth_mode": {
            "subscription": subscription_agents,
            "api_key": api_key_agents,
            "not_configured": not_configured_agents,
        },
        "subscriptions": subscription_summary,
    }
    if managed_agents is not None:
        report["summary"]["using_managed"] = len(managed_agents)
        report["by_auth_mode"]["managed"] = managed_agents
    return report
