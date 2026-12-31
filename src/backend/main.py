"""
Trinity Agent Platform - Backend API

A universal infrastructure platform for deploying Claude Code agent configurations.
Each agent runs as an isolated Docker container with standardized interfaces.

Refactored for better concern separation:
- config.py: Configuration constants
- models.py: Pydantic models
- dependencies.py: FastAPI dependencies (auth)
- services/: Business logic (docker, template)
- routers/: API endpoints organized by domain
- utils/: Helper functions
"""
import asyncio
import json
import os
import random
from datetime import datetime
from typing import Callable, Dict, List, Optional
from contextlib import asynccontextmanager

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Depends, Request, Query
from starlette.websockets import WebSocketState
from fastapi.middleware.cors import CORSMiddleware
import httpx

from config import ASK_TRINITY_ENABLED, BUG_REPORTING_ENABLED, CORS_ORIGINS, VOICE_ENABLED
from models import User
from dependencies import get_current_user, is_workspace_only_role, owner_is_suspended, owner_is_workspace_only, scope_may_open_event_stream, terms_route, workspace_route
from services.docker_service import docker_client, list_all_agents_fast
from utils.helpers import utc_now_iso

# OpenTelemetry imports for distributed tracing (RELIABILITY-002)
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import TraceIdRatioBased
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.redis import RedisInstrumentor

# Import routers
from routers.auth import router as auth_router
from routers.terms import router as terms_router  # trinity-enterprise#1107 terms of use
from routers.agents import router as agents_router, set_websocket_manager as set_agents_ws_manager, set_filtered_websocket_manager as set_agents_filtered_ws_manager
from routers.agent_config import router as agent_config_router
from routers.agent_opencode_provider import router as agent_opencode_provider_router
from routers.agent_data import router as agent_data_router
from routers.agent_files import router as agent_files_router
from routers.metric_points import router as metric_points_router
from routers.guardrail_events import router as guardrail_events_router  # trinity-enterprise#165 GUARD-005
from routers.guardrail_events import ops_router as guardrail_stats_router  # trinity-enterprise#165 S4 fleet counts
from routers.agent_brain_orb import router as agent_brain_orb_router  # #58 Brain Orb proxy
from routers.agent_rename import router as agent_rename_router, set_websocket_manager as set_agent_rename_ws_manager, set_filtered_websocket_manager as set_agent_rename_filtered_ws_manager
from routers.agent_ssh import router as agent_ssh_router
from routers.credentials import router as credentials_router
from routers.templates import router as templates_router
from routers.sharing import router as sharing_router, set_websocket_manager as set_sharing_ws_manager
from routers.mcp_keys import router as mcp_keys_router
from routers.mcp_connect import router as mcp_connect_router  # ent#1912
from routers.chat import router as chat_router
from services.chat_persistence_service import set_websocket_manager as set_chat_persistence_ws_manager
from services.chat_execution_service import set_websocket_manager as set_chat_execution_ws_manager
from routers.sessions import router as sessions_router  # SESSION_TAB_2026-04 Phase 2
from routers.fan_out import router as fan_out_router
from routers.schedules import router as schedules_router
from routers.git import router as git_router
from routers.fleet import router as fleet_router
from routers.executions import router as executions_router  # EXEC-022 / Issue #18
from routers.analytics import router as analytics_router  # #1107 — Agent Overview analytics
from routers.activities import router as activities_router
from routers.settings import router as settings_router
from routers.systems import router as systems_router
from routers.system_agent import router as system_agent_router
from routers.ops import router as ops_router
from routers.public_links import router as public_links_router, set_websocket_manager as set_public_links_ws_manager
from routers.public import router as public_router
from routers.files import router as files_router  # FILES-001 — outbound file downloads
from routers.setup import router as setup_router
from routers.telemetry import router as telemetry_router
from routers.logs import router as logs_router
from routers.agent_dashboard import router as agent_dashboard_router
from routers.audit_log import router as audit_log_router  # SEC-001 / Issue #20
from routers.canary import router as canary_router  # CANARY-001 / Issue #411
from routers.compatibility import router as compatibility_router  # #668 agent compatibility
from routers.skills import router as skills_router
from routers.skill_gate import router as skill_gate_router  # trinity-enterprise#752 in-container hook check
from routers.skill_gate import agent_router as skill_gate_agent_router  # trinity-enterprise#753 gate map
from routers.internal import router as internal_router, pull_router as internal_pull_router
from routers.tags import router as tags_router, set_websocket_manager as set_tags_ws_manager
from services.skill_service import set_websocket_manager as set_skills_ws_manager
from routers.system_views import router as system_views_router
from routers.notifications import router as notifications_router, set_websocket_manager as set_notifications_ws_manager, set_filtered_websocket_manager as set_notifications_filtered_ws_manager
from routers.reports import router as reports_router
from routers.canvas import router as canvas_router  # Agent canvas (ent#438)
from routers.product_events import router as product_events_router
from routers.onboarding import router as onboarding_router
from routers.evaluations import router as evaluations_router  # ent#206 behavioral-eval referee surface
from routers.reminders import router as reminders_router
from services.report_service import set_websocket_manager as set_reports_ws_manager, set_filtered_websocket_manager as set_reports_filtered_ws_manager
from routers.connector import router as connector_router  # per-agent MCP connector (ent#46, OSS-core #118)
from routers.mcp_auth import router as mcp_auth_router  # MCP inline email auth (#848)
from routers.agent_mcp_key import router as agent_mcp_key_router  # per-agent Trinity MCP key (#1854)
from routers.subscriptions import router as subscriptions_router
from routers.monitoring import router as monitoring_router, set_websocket_manager as set_monitoring_ws_manager, set_filtered_websocket_manager as set_monitoring_filtered_ws_manager
from routers.slack import public_router as slack_public_router, auth_router as slack_auth_router
from routers.telegram import public_router as telegram_public_router, auth_router as telegram_auth_router
from routers.whatsapp import public_router as whatsapp_public_router, auth_router as whatsapp_auth_router
from routers.paid import router as paid_router
from routers.nevermined import router as nevermined_router
from routers.nevermined_delegation import router as nevermined_delegation_router
from routers.image_generation import router as image_generation_router
from routers.avatar import router as avatar_router
from routers.operator_queue import router as operator_queue_router, agent_router as operator_queue_agent_router, set_websocket_manager as set_operator_queue_ws_manager
from services.ask_service import set_websocket_manager as set_ask_service_ws_manager  # trinity-enterprise#611
from routers.voice import router as voice_router
from routers.voip import public_router as voip_public_router, auth_router as voip_auth_router
from routers.event_subscriptions import router as event_subscriptions_router, set_websocket_manager as set_event_subs_ws_manager, set_filtered_websocket_manager as set_event_subs_filtered_ws_manager
from routers.users import router as users_router
from routers.debug import router as debug_router  # #306 soak instrumentation
from routers.a2a import router as a2a_router  # #737 A2A Agent Cards
from routers.a2a import a2a_server_router  # ent#157 A2A inbound server (well-known + JSON-RPC)
from routers.aauth import router as aauth_router  # ent#623 AAuth discovery documents (prototype, flag OFF)
from routers.aauth_person import router as aauth_person_router  # ent#878 AAuth person token (own-key only, 404 unless live)
from routers.aauth_resource import router as aauth_resource_router  # ent#879 AAuth resource call (own-key only, 404 unless live)
from routers.admin_recovery import router as admin_recovery_router  # #834 Phase 1c
from routers.messages import router as messages_router  # Proactive Messaging (#321)
from routers.public_memory import router as public_memory_router  # MEM-001 write path (#888)
from routers.agent_memory import router as agent_memory_router  # MEM-002 retrieval memory (trinity-enterprise#1022)
from routers.person_memory import router as person_memory_router  # MEM-001 owner view of a person's memory (trinity-enterprise#962)
from routers.seat_decisions import router as seat_decisions_router  # ent#638 seat decision record
from routers.loops import (
    agent_router as loops_agent_router,
    loop_router as loops_loop_router,
)  # Sequential agent loops (#740)
from services.loop_service import set_websocket_manager as set_loop_ws_manager
from routers.webhooks import router as webhooks_router  # Webhook triggers (WEBHOOK-001, #291)
from routers.ws_tickets import router as ws_tickets_router  # /ws ticket auth (#550)
from services.ws_identity_service import accessible_agents_for, event_stream_identity, event_stream_roster_reader, resolve_ws_identity  # ent#467, ent#872, ent#863
from services import live_connections  # ent#863
# Workspace / client portal — OSS core since ent#356 (was an entitled
# enterprise module). Its own package rather than routers/: it moved
# wholesale from the submodule, and keeping the vertical slice intact
# keeps the move reviewable as a move.
from client_portal.asks.router import router as portal_asks_router
from client_portal.mentions.router import router as portal_mentions_router
from client_portal.work.router import router as portal_work_router
from client_portal.suggestions.router import router as portal_suggestions_router
from client_portal.router import router as client_portal_router
from shared_sessions.router import budget_router as room_budget_router
from shared_sessions.router import router as rooms_router

# Import activity service
from services.activity_service import activity_service

# Import system agent service
from services.system_agent_service import system_agent_service
from services.system_seed_service import ensure_first_run_seeded

# Strong reference to the lifespan first-run seed task — a bare create_task is
# GC-collectable mid-flight (the #1083 asyncio footgun), and the seed pass is
# long-lived (Cornelius + a multi-agent deploy + starts).
_first_run_seed_task: Optional[asyncio.Task] = None

# Import log archive service
from services.log_archive_service import log_archive_service

# Import audit retention service (#552)
from services.audit_retention_service import audit_retention_service
from services.db_vacuum_service import db_vacuum_service
from services.db_backup_service import db_backup_service  # #2216

# Import operator queue sync service
from services.operator_queue_service import operator_queue_service, set_websocket_manager as set_opqueue_sync_ws_manager
from services.sync_health_service import sync_health_service

# Import cleanup service
from services.cleanup_service import cleanup_service, set_cleanup_ws_manager
from services.canary_service import canary_service  # CANARY-001 / Issue #411


from services.platform_audit_service import platform_audit_service, AuditEventType


# Import logging configuration
import logging
from logging_config import setup_logging

logger = logging.getLogger(__name__)


# Redis Streams event bus replaces the old in-process broadcast. Legacy manager
# classes are kept as thin shims so the 33 existing broadcast call sites don't
# change. See docs/memory/feature-flows/websocket-event-bus.md and
# services/event_bus.py (RELIABILITY-003 / #306).
from services.event_bus import (
    event_bus,
    stream_dispatcher,
    SCOPE_ALL,
    SCOPE_CONTROL,
    SCOPE_SCOPED,
)


class ConnectionManager:
    """Thin shim over ``event_bus``: preserves the legacy broadcast-a-JSON-string API.

    Connections themselves are tracked by ``StreamDispatcher``; ``connect()``
    here returns a client id so callers can ``disconnect()`` without juggling
    the dispatcher directly."""

    def __init__(self) -> None:
        self._client_ids: Dict[WebSocket, str] = {}

    async def connect(
        self,
        websocket: WebSocket,
        last_event_id: Optional[str] = None,
        *,
        email: str = "",
        is_admin: bool = False,
        accessible_agents: Optional[List[str]] = None,
        allowed_types: Optional[frozenset] = frozenset(),
        allowed_fields: Optional[frozenset] = frozenset(),
    ) -> None:
        """Accept a ``/ws`` client and register it with its agent scope.

        ent#467: the identity arguments are what make ``/ws`` filtered. They
        are keyword-only and default to "nobody, no agents", so a caller that
        forgets them registers a slot that sees only agent-less events rather
        than the whole fleet — the fail-closed direction for a delivery
        surface. ``/ws`` itself resolves them before calling and refuses the
        connection when it cannot.

        trinity-enterprise#837: ``allowed_types`` is the event-kind allowlist and
        ``allowed_fields`` the fields each event is cut to (``None`` = all).
        Both default to the empty set, so a caller that forgets them registers
        a socket that receives nothing usable — noticed at once — rather than
        everything for a Workspace-only account."""
        await websocket.accept()
        async def _send(payload: dict) -> None:
            await websocket.send_text(json.dumps(payload))
        client_id = await stream_dispatcher.register(
            websocket,
            scope=SCOPE_ALL,
            send_func=_send,
            is_admin=is_admin,
            accessible_agents=accessible_agents or [],
            email=email,
            allowed_types=allowed_types,
            allowed_fields=allowed_fields,
            last_event_id=last_event_id,
        )
        self._client_ids[websocket] = client_id

    def disconnect(self, websocket: WebSocket) -> None:
        client_id = self._client_ids.pop(websocket, None)
        if client_id:
            stream_dispatcher.unregister(client_id)

    async def broadcast(self, message) -> None:
        """Publish an event for all /ws consumers.

        Accepts either a JSON-encoded string (legacy signature) or a dict
        (preferred going forward)."""
        await event_bus.publish(message, scope=SCOPE_ALL)


class FilteredWebSocketManager:
    """Thin shim over ``event_bus`` for /ws/events (Trinity Connect)."""

    def __init__(self) -> None:
        self._client_ids: Dict[WebSocket, str] = {}

    async def connect(
        self,
        websocket: WebSocket,
        email: str,
        is_admin: bool,
        accessible_agents: List[str],
        last_event_id: Optional[str] = None,
        roster_resolver: Optional[Callable[[], List[str]]] = None,
    ) -> None:
        async def _send(payload: dict) -> None:
            await websocket.send_json(payload)
        client_id = await stream_dispatcher.register(
            websocket,
            scope=SCOPE_SCOPED,
            send_func=_send,
            is_admin=is_admin,
            accessible_agents=accessible_agents,
            last_event_id=last_event_id,
            roster_resolver=roster_resolver,
        )
        self._client_ids[websocket] = client_id

    def disconnect(self, websocket: WebSocket) -> None:
        client_id = self._client_ids.pop(websocket, None)
        if client_id:
            stream_dispatcher.unregister(client_id)

    def update_accessible_agents(self, websocket: WebSocket, accessible_agents: List[str]) -> None:
        client_id = self._client_ids.get(websocket)
        if client_id:
            stream_dispatcher.update_accessible_agents(client_id, accessible_agents)

    async def broadcast_filtered(self, event: dict) -> None:
        await event_bus.publish(event, scope=SCOPE_SCOPED)


manager = ConnectionManager()
filtered_manager = FilteredWebSocketManager()


# ent#467 — `/ws` is agent-scoped now, so the dispatcher needs a way to
# re-resolve a live client's roster after a share/create/delete. Injected
# rather than imported inside `event_bus`: that module's only import is
# `config`, and reaching into `database` from the delivery layer would invert
# the router → service → db direction (Invariant #1).
stream_dispatcher.set_accessible_resolver(accessible_agents_for)


# trinity-enterprise#863 — an account or key change re-checks the live
# connections on every worker. The writer's worker publishes one control event
# through the bus; each worker's dispatcher hands it to its own registry, which
# re-checks locally and publishes nothing. Injected both ways, so neither
# module imports the other.
async def _publish_live_connection_control(control: dict) -> None:
    await event_bus.publish(control, scope=SCOPE_CONTROL)


stream_dispatcher.set_control_handler(live_connections.handle_control)
live_connections.set_control_publisher(_publish_live_connection_control)

# Inject WebSocket manager into routers that need it
set_agents_ws_manager(manager)
set_agents_filtered_ws_manager(filtered_manager)
set_agent_rename_ws_manager(manager)
set_agent_rename_filtered_ws_manager(filtered_manager)
set_sharing_ws_manager(manager)
set_tags_ws_manager(manager)  # agent_tags_changed (org overlay, ent#305)
set_skills_ws_manager(manager)  # agent_skills_changed (#2703)
set_chat_persistence_ws_manager(manager)  # #1483: chat_response_ready broadcast
set_chat_execution_ws_manager(manager)    # #1483: agent_collaboration + self_task broadcasts
set_public_links_ws_manager(manager)
set_notifications_ws_manager(manager)
set_notifications_filtered_ws_manager(filtered_manager)
set_reports_ws_manager(manager)
set_reports_filtered_ws_manager(filtered_manager)
set_monitoring_ws_manager(manager)
set_monitoring_filtered_ws_manager(filtered_manager)
set_operator_queue_ws_manager(manager)
set_ask_service_ws_manager(manager)  # trinity-enterprise#611: the ask sink's thin triggers
set_opqueue_sync_ws_manager(manager)
set_event_subs_ws_manager(manager)
set_event_subs_filtered_ws_manager(filtered_manager)
set_loop_ws_manager(manager)  # #740

# NOTE: Trinity platform instructions are now injected at runtime via
# --append-system-prompt on every chat/task request (Issue #136).
# No startup injection callback needed.

# NOTE: Scheduler broadcast callbacks removed - dedicated scheduler (trinity-scheduler)
# publishes events to Redis which backend subscribes to, or via internal API calls

# Set up activity service WebSocket manager
activity_service.set_websocket_manager(manager)
activity_service.set_filtered_websocket_manager(filtered_manager)

# Set up cleanup service WebSocket manager for watchdog events (Issue #129)
set_cleanup_ws_manager(manager)


def setup_opentelemetry(app: FastAPI) -> bool:
    """
    Initialize OpenTelemetry distributed tracing (RELIABILITY-002).

    Auto-instruments FastAPI, httpx, and Redis for trace propagation.
    Traces are exported to the OTel Collector via OTLP/gRPC.

    Returns True if initialization succeeded, False otherwise.
    """
    if os.getenv("OTEL_ENABLED", "0") != "1":
        return False

    try:
        # Configure sampling: 10% in production, 100% in development
        sample_rate = float(os.getenv("OTEL_SAMPLE_RATE", "0.1"))
        sampler = TraceIdRatioBased(sample_rate)

        # Create resource with service metadata
        resource = Resource.create({
            "service.name": "trinity-backend",
            "service.version": "1.0.0",
            "deployment.environment": os.getenv("ENVIRONMENT", "development"),
        })

        # Set up tracer provider with sampling and resource
        provider = TracerProvider(resource=resource, sampler=sampler)
        trace.set_tracer_provider(provider)

        # Configure OTLP exporter to collector
        endpoint = os.getenv("OTEL_COLLECTOR_ENDPOINT", "http://trinity-otel-collector:4317")
        exporter = OTLPSpanExporter(endpoint=endpoint, insecure=True)
        provider.add_span_processor(BatchSpanProcessor(exporter))

        # Auto-instrument frameworks (injects traceparent headers automatically)
        FastAPIInstrumentor.instrument_app(app)
        HTTPXClientInstrumentor().instrument()
        RedisInstrumentor().instrument()

        return True
    except Exception as e:
        # Log but don't fail startup — tracing is optional
        # print (not logger): setup_opentelemetry() runs at module-import time,
        # before lifespan calls setup_logging(); flush=True guarantees delivery.
        # Same rationale as the register_enterprise prints. (#858)
        print(f"OpenTelemetry initialization failed: {e}", flush=True)
        return False


# ---------------------------------------------------------------------------
# Lifespan phases (#1028)
# ---------------------------------------------------------------------------
# `lifespan` was 580 lines at cyclomatic complexity 109 — the longest function
# in the backend and the one the refactor audit named first. It is split here
# into ordered phase helpers whose bodies are moved VERBATIM: the point is to
# make the startup sequence readable, not to change it.
#
# THE ORDER IS THE CONTRACT. Several pairs are load-bearing and none of them
# is obvious from the call site alone, which is why the sequence is pinned by
# a test rather than left to a reader's care:
#   * logging before everything, so a later hang cannot swallow the boot log;
#   * the event bus before any WebSocket client can register with a dispatcher;
#   * Docker/system-agent before the services that sweep the fleet;
#   * startup recovery before the channel transports, so a recovered execution
#     is not raced by inbound channel traffic.
#
# Each phase keeps its own try/except: a phase that fails must not take the
# boot down, which is the behaviour the original had and this preserves.

async def _init_logging_and_first_run_notice() -> None:
    """Structured logging, then the first-run notice — before anything that can hang.

    Startup phase 1 of 12 (#1028). Extracted VERBATIM from the
    former 580-line `lifespan`; the body below is unchanged. Ordering between
    phases is load-bearing and pinned by tests/unit/test_1028_lifespan_phases.py.
    """
    # Set up structured JSON logging (captured by Vector)
    setup_logging()

    # Signal first-time setup as early as possible — before any other startup step
    # that could hang and suppress it. The setup-token guard was removed in
    # trinity-enterprise#49 (no token to print); the operator just opens the UI to
    # create the admin account. Use logger.warning (not print): the logging
    # StreamHandler flushes after every record, whereas print() is block-buffered
    # to the Docker pipe without PYTHONUNBUFFERED=1 and is silently lost from
    # `docker logs` (#858).
    from database import db as _db
    if _db.get_setting_value('setup_completed', 'false') != 'true':
        logger.warning(
            "TRINITY FIRST-TIME SETUP REQUIRED — open the Trinity UI to create the "
            "admin account. On an internet-reachable instance, keep it behind a "
            "tunnel/VPN until setup completes (docs/DEPLOYMENT.md → Security)."
        )
    else:
        # #4693: installs set up before the admin's email was allow-listed at
        # setup. Once per install, never raises, logs no address.
        from services.admin_email_allowlist import backfill_admin_email_once
        backfill_admin_email_once()


async def _start_event_bus() -> None:
    """Redis Streams bus + dispatcher. MUST precede the WebSocket endpoints accepting clients.

    Startup phase 2 of 12 (#1028). Extracted VERBATIM from the
    former 580-line `lifespan`; trinity-enterprise#863 adds the live-connection
    re-check loop after it. Ordering between
    phases is load-bearing and pinned by tests/unit/test_1028_lifespan_phases.py.
    """
    # Start Redis Streams event bus + dispatcher (RELIABILITY-003 / #306).
    # Must start before the WebSocket endpoints begin accepting clients so the
    # first connection has a live dispatcher to register with.
    try:
        await event_bus.start()
        await stream_dispatcher.start()
        logger.info("Redis Streams event bus started (maxlen=%d)",
                    int(os.getenv("REDIS_STREAM_MAXLEN", "10000")))
    except Exception as e:
        logger.error(f"Event bus startup failed (broadcasts will degrade): {e}")
    # trinity-enterprise#863: the live-connection re-check does not use the bus,
    # so it starts whatever the bus's own startup did.
    await live_connections.start()


async def _log_startup_environment() -> None:
    """The startup audit row and the two boot-time environment warnings.

    Startup phase 3 of 12 (#1028). Extracted VERBATIM from the
    former 580-line `lifespan`; the body below is unchanged. Ordering between
    phases is load-bearing and pinned by tests/unit/test_1028_lifespan_phases.py.
    """
    await platform_audit_service.log(
        event_type=AuditEventType.SYSTEM,
        event_action="startup",
        source="system",
        details={"otel_enabled": bool(_otel_enabled)},
    )

    # Report OpenTelemetry status (RELIABILITY-002)
    if _otel_enabled:
        sample_rate = float(os.getenv("OTEL_SAMPLE_RATE", "0.1"))
        logger.info(f"OpenTelemetry tracing enabled (sample rate: {sample_rate * 100:.0f}%)")
    else:
        logger.info("OpenTelemetry tracing disabled (set OTEL_ENABLED=1 to enable)")

    # #1159: surface a missing agent-auth master at boot, not per-request. The
    # backend is fail-closed — derive_agent_token() raises on an empty secret, so
    # without this warning the first symptom is a 500 on every backend→agent call
    # (and the WARNING gives the operator a clear, immediate fix). start.sh
    # auto-generates it; a deploy that bypasses start.sh must set it in .env and
    # forward it to the backend service (it is, in both compose files).
    if not os.getenv("AGENT_AUTH_SECRET"):
        logger.warning(
            "AGENT_AUTH_SECRET is not set — every backend→agent HTTP call will "
            "fail with a 500 (#1159, fail-closed). Set it in .env and forward it "
            "to the backend service (start.sh auto-generates it on first boot)."
        )


async def _init_docker_and_system_agent() -> None:
    """Roster listing and the system-agent auto-deploy (Phase 11.1).

    Startup phase 4 of 12 (#1028). Extracted from the former 580-line
    `lifespan` verbatim EXCEPT the re-materialised `_db` import below — see the
    comment on it. Ordering between phases is load-bearing and pinned by
    tests/unit/test_1028_lifespan_phases.py.
    """
    # #1028: re-materialised here. In the former 580-line `lifespan` this name
    # was a function-local import bound once near the top and shared with every
    # later block through the enclosing scope. Splitting the function ends that
    # sharing, and every use below sits inside a `try/except Exception`, so the
    # NameError would have been caught and logged rather than raised — a silently
    # dead transport, not a failed boot.
    from database import db as _db

    if docker_client:
        try:
            agents = list_all_agents_fast()  # Fast startup - no slow Docker API calls
            logger.info(f"Found {len(agents)} existing Trinity agent containers")
            for agent in agents:
                logger.info(f"  - Agent: {agent.name} (status: {agent.status}, ssh_port: {agent.port})")
        except Exception as e:
            logger.error(f"Error checking agents: {e}")

        # trinity-enterprise#1168: one pass over existing agent containers —
        # log the resolved SSH bind address, name containers still publishing
        # SSH on every interface, stop idle listeners where SSH access is off.
        # Fail-open inside; inside THIS phase (not a new one) because
        # test_1028 pins the phase list by name.
        try:
            from services.ssh_service import sweep_agent_ssh_posture
            await sweep_agent_ssh_posture()
        except Exception as e:
            logger.warning(f"Agent SSH posture sweep skipped: {e}")

        # Auto-deploy system agent (Phase 11.1)
        try:
            result = await system_agent_service.ensure_deployed()
            logger.info(f"System agent: {result['action']} - {result['message']}")
            if result.get('status') == 'error':
                logger.warning(f"  Warning: System agent deployment issue - {result.get('message')}")
        except Exception as e:
            logger.error(f"Error deploying system agent: {e}")
            # Don't fail startup - system agent is important but not critical for platform operation

        # First-run seeding on a fresh install: Cornelius (ent#107) + the default
        # system manifest (trinity-enterprise#124), sequenced under ONE persisted
        # freshness verdict by system_seed_service.ensure_first_run_seeded. This is
        # the UPGRADE / safety-net path: a fresh install's FIRST seed happens from
        # the setup-completion hook (routers/setup.py, right after the admin is
        # created), but an already-set-up empty install upgraded to this version has
        # no such hook to fire — so seed here on the first post-upgrade boot. Gated
        # on setup_completed (the admin owner must exist) and fire-and-forget so a
        # container create never blocks readiness; the task handle is held in a
        # module global (asyncio GC footgun). Both seeders are idempotent,
        # first-run-only, fresh-install-scoped, and Redis-locked across workers, so
        # scheduling this in every worker is safe.
        try:
            if _db.get_setting_value('setup_completed', 'false') == 'true':
                global _first_run_seed_task
                _first_run_seed_task = asyncio.create_task(ensure_first_run_seeded())
        except Exception as e:
            logger.error(f"Error scheduling first-run seed: {e}")
    else:
        logger.info("Docker not available - running in demo mode")


async def _start_maintenance_services() -> None:
    """Log archive, audit retention, DB vacuum, DB backup, operator-queue sync.

    Startup phase 5 of 12 (#1028). Extracted VERBATIM from the
    former 580-line `lifespan`; the body below is unchanged. Ordering between
    phases is load-bearing and pinned by tests/unit/test_1028_lifespan_phases.py.
    """
    # NOTE: Embedded scheduler REMOVED (2026-02-11)
    # All schedule execution is handled by the dedicated scheduler service (trinity-scheduler container)
    # which uses Redis distributed locking and syncs schedules from database periodically.
    # Manual triggers are also delegated to the dedicated scheduler.
    # See: src/scheduler/, docs/memory/feature-flows/scheduler-service.md
    logger.info("Using dedicated scheduler service (trinity-scheduler)")

    # Initialize log archive service
    try:
        log_archive_service.start()
        logger.info("Log archive service started")
    except Exception as e:
        logger.error(f"Error starting log archive service: {e}")

    # trinity-enterprise#1022: warm the retrieval-memory embedding model on a
    # daemon thread when the platform switch is on, so the first turn never
    # pays the load. A no-op (and no import of the model) while it is off.
    try:
        from services import memory_service
        memory_service.on_startup()
    except Exception as e:
        logger.debug(f"Retrieval memory warm skipped: {e}")

    # Initialize audit retention service (#552)
    try:
        audit_retention_service.start()
        logger.info("Audit retention service started")
    except Exception as e:
        logger.error(f"Error starting audit retention service: {e}")

    # Initialize DB VACUUM service (#772)
    try:
        db_vacuum_service.start()
        logger.info("DB vacuum service started")
    except Exception as e:
        logger.error(f"Error starting DB vacuum service: {e}")

    # Initialize DB backup service (#2216) — daily 03:30 UTC, both backends
    try:
        db_backup_service.start()
        logger.info("DB backup service started")
    except Exception as e:
        logger.error(f"Error starting DB backup service: {e}")

    # PERF-269: Stagger background services to reduce SQLite write contention
    # Start operator queue sync service (OPS-001) — polls every 5s
    try:
        operator_queue_service.start()
        logger.info("Operator queue sync service started")
    except Exception as e:
        logger.error(f"Error starting operator queue sync service: {e}")

    # trinity-enterprise#751: an approval can be answered on any worker, so every
    # worker observes ask endings; the poll cycle's sweep catches what it misses.
    try:
        from services import skill_gate_service
        skill_gate_service.register_ending_observer()
    except Exception as e:
        logger.error(f"Error registering the skill gate ending observer: {e}")

    # abilityai/trinity-enterprise#1135: an ask raised in a room shows in that
    # room how it ended — every worker, for the same reason as the gate's.
    try:
        from shared_sessions import service as rooms_service
        rooms_service.register_ask_observers()
    except Exception as e:
        logger.error(f"Error registering the rooms ask ending observer: {e}")

    # trinity-enterprise#1363: ONE-SHOT removal of links in the
    # deployed-templates store that leave their own template directory. A
    # deploy refuses them now; this covers what was stored before it did.
    # Idempotent, so every worker may run it; rationale in the service.
    from services.agent_service import deploy as _deploy_boot
    _deploy_boot.schedule_store_link_scan()

    # abilityai/trinity-enterprise#1624: one alert per agent that kept
    # `visitor_shell` on when its default changed, from the record the
    # migration wrote. Every worker runs it; it files each alert once and
    # never raises (rationale in the module).
    from services import visitor_shell_alerts
    visitor_shell_alerts.file_pending()


async def _skills_library_boot_catch_up() -> None:
    """Bring the skills library to its pin before the auto-sync loop starts.

    ent#529: follow the bundled pin first, so the sync below fetches the new
    ref. #5017: then sync every source that owes one — that move, a retarget
    left unsynced, a fresh install's never-cloned seed — even with the
    scheduled auto-sync off; a failure is retried on its own task. Neither
    call raises. Called once, from `_schedule_staggered_services`.
    """
    from services import skill_service as _skill_service_boot
    from services.skills_sync_service import skills_sync_service
    await _skill_service_boot.follow_bundled_pin()
    await skills_sync_service.sync_sources_behind()


async def _schedule_staggered_services() -> None:
    """PERF-269 staggered starts. Each spawns a delayed task; none blocks boot.

    Startup phase 6 of 12 (#1028). Extracted VERBATIM from the
    former 580-line `lifespan`; the body below is unchanged. Ordering between
    phases is load-bearing and pinned by tests/unit/test_1028_lifespan_phases.py.
    """
    # Stagger cleanup service start by 2.5s to offset from operator queue writes
    async def _start_cleanup_delayed():
        await asyncio.sleep(2.5)
        try:
            cleanup_service.start()
            logger.info("Cleanup service started (staggered +2.5s)")
        except Exception as e:
            logger.error(f"Error starting cleanup service: {e}")
    asyncio.create_task(_start_cleanup_delayed())

    # SESSION_TAB_2026-04 Phase 4.2: periodic JSONL reaper for the Session
    # tab. Stagger +7.5s to offset from cleanup_service so they don't both
    # hit Docker at the same instant. Default poll = 6h, race-guard = 1h.
    async def _start_session_cleanup_delayed():
        await asyncio.sleep(7.5)
        try:
            from services.session_cleanup_service import get_session_cleanup_service
            get_session_cleanup_service().start()
            logger.info("Session cleanup service started (staggered +7.5s)")
        except Exception as e:
            logger.error(f"Error starting session cleanup service: {e}")
    asyncio.create_task(_start_session_cleanup_delayed())

    # ent#12: Tier-2 opt-in telemetry-sharing heartbeat. Sleeps-first (no boot
    # burst) and is inert unless the operator opted in AND the config switch is
    # on — a cheap consent read otherwise. Staggered +9s.
    async def _start_telemetry_sharing_delayed():
        await asyncio.sleep(9)
        try:
            from services.telemetry_sharing_service import telemetry_sharing_service
            telemetry_sharing_service.start()
            logger.info("Telemetry-sharing heartbeat started (staggered +9s)")
        except Exception as e:
            logger.error(f"Error starting telemetry-sharing service: {e}")
    asyncio.create_task(_start_telemetry_sharing_delayed())

    # Issue #389: Sync health service — 60s poll cadence, staggered +5s.
    async def _start_sync_health_delayed():
        await asyncio.sleep(5)
        try:
            sync_health_service.start()
            logger.info("Sync health service started (staggered +5s)")
        except Exception as e:
            logger.error(f"Error starting sync health service: {e}")
    asyncio.create_task(_start_sync_health_delayed())

    # trinity-enterprise#236: skills-library auto-sync + fleet re-inject.
    # The loop always runs; it self-gates on the (default-OFF) setting each
    # cycle and only the Redis leader performs a cycle, so starting it in every
    # worker is safe. Staggered +11s to stay clear of the other boot loops.
    async def _start_skills_sync_delayed():
        await asyncio.sleep(11)
        try:
            from services.skills_sync_service import skills_sync_service
            await _skills_library_boot_catch_up()  # before the first cycle
            skills_sync_service.start()
            logger.info("Skills library sync service started (staggered +11s)")
        except Exception as e:
            logger.error(f"Error starting skills library sync service: {e}")
    asyncio.create_task(_start_skills_sync_delayed())

    # ent#615: ONE-SHOT fleet remediation of remotes still carrying an embedded
    # credential — deliberately not a loop, and the only reacher that covers a
    # `restart: unless-stopped` container the daemon brought back after a host
    # reboot. Scheduling lives in the service (strong task ref, stagger, the
    # never-raises fence); rationale in `sweep_fleet_git_remote_tokens`.
    from services import git_service as _git_service_boot
    _git_service_boot.schedule_fleet_git_remote_token_sweep()

    # #4442: ONE-SHOT fill of each agent's NULL `default_model` (fill-blank and
    # conditional, so every worker may run it; stagger and rationale in the service).
    from services import agent_model_seed as _agent_model_seed_boot
    _agent_model_seed_boot.schedule_boot_fill()

    # #447: subscription recovery probe — re-asks the provider whether a
    # subscription believed rate-limited is back. Nothing else can clear the
    # badge (no success path clears a failure row), and the ambient refresh is
    # demand-driven, so an unwatched instance never re-checks. Self-gates on the
    # `subscription_headroom_auto_refresh` setting and is leader-locked, so
    # starting it in every worker is safe. Staggered +13s past the other loops.
    async def _start_subscription_recovery_delayed():
        await asyncio.sleep(13)
        try:
            from services.subscription_recovery_service import (
                subscription_recovery_service,
            )
            subscription_recovery_service.start()
            logger.info("Subscription recovery probe service started (staggered +13s)")
        except Exception as e:
            logger.error(f"Error starting subscription recovery service: {e}")
    asyncio.create_task(_start_subscription_recovery_delayed())


async def _start_capacity_and_canary() -> None:
    """Canary watcher (self-gating) and the CapacityManager maintenance loop (#428).

    Startup phase 7 of 12 (#1028). Extracted VERBATIM from the
    former 580-line `lifespan`; the body below is unchanged. Ordering between
    phases is load-bearing and pinned by tests/unit/test_1028_lifespan_phases.py.
    """
    # CANARY-001 / Issue #411: Canary watcher — 5-min cycle. Disabled by
    # default (CANARY_ENABLED=1 to enable on staging/dev). Service self-
    # gates internally; the start() call is a no-op when not enabled.
    try:
        canary_service.start()
    except Exception as e:
        logger.error(f"Error starting canary service: {e}")

    # BACKLOG-001 / CAPACITY-CONSOLIDATE (#428): instantiate the unified
    # CapacityManager (this also wires the slot-release → backlog-drain
    # callback internally) and spawn the 60s maintenance loop. The
    # maintenance loop handles two things:
    #   1. Expire queued rows older than 24h (-> FAILED)
    #   2. Drain orphans — queued work that missed its release callback
    #      (e.g. backend restarted between enqueue and drain).
    try:
        from services.capacity_manager import get_capacity_manager
        capacity = get_capacity_manager()

        async def _capacity_maintenance_loop():
            # First tick after a short delay so startup stays snappy. #1085: a
            # small startup jitter so replicas don't realign their maintenance
            # ticks after a coordinated restart.
            await asyncio.sleep(15 + random.uniform(0, 2))
            from services import loop_health
            while True:
                try:
                    with loop_health.tick("capacity_maintenance"):
                        await capacity.run_maintenance(max_age_hours=24)
                except Exception as exc:
                    logger.warning(f"[Capacity] maintenance tick failed: {exc}")
                # #1085: jitter the loop period so concurrent replicas' drain
                # sweeps spread out instead of firing in lockstep every 60s.
                await asyncio.sleep(60 + random.uniform(0, 15))

        asyncio.create_task(_capacity_maintenance_loop())
        logger.info("CapacityManager initialised; maintenance loop running (60s)")
    except Exception as e:
        logger.error(f"Error wiring CapacityManager: {e}")

    # #2523: due-loop sweep. A loop's inter-run pause used to be an
    # `asyncio.sleep` inside the runner coroutine; the runner is gone, so the
    # pause is `agent_loops.next_run_at` and this brings the loop back when it
    # comes due. Short period because `delay_seconds` is a user-visible pacing
    # knob — a 60s tick would round every small delay up to a minute. The claim
    # is a CAS, so every worker can run this safely; the read is an index scan
    # of `idx_loops_next_run` and returns nothing at all when no loop is parked.
    try:
        from services.loop_service import get_loop_service

        async def _loop_due_sweep():
            await asyncio.sleep(8 + random.uniform(0, 2))
            service = get_loop_service()
            from services import loop_health
            while True:
                try:
                    with loop_health.tick("loop_due_sweep"):
                        await service.dispatch_due_loops()
                except Exception as exc:
                    logger.warning(f"[Loop] due sweep tick failed: {exc}")
                await asyncio.sleep(5 + random.uniform(0, 1))

        asyncio.create_task(_loop_due_sweep())
        logger.info("Loop due-run sweep running (5s)")
    except Exception as e:
        logger.error(f"Error wiring the loop due-run sweep: {e}")


async def _schedule_watch_loops() -> None:
    """Heartbeat watch (#307) and the monitoring supervisor (#1121, #4893).

    Startup phase 8 of 12 (#1028). Extracted VERBATIM from the
    former 580-line `lifespan`; the body below is unchanged. Ordering between
    phases is load-bearing and pinned by tests/unit/test_1028_lifespan_phases.py.
    """
    # #4671 / #4674: this worker's event-loop probe — names what blocked the
    # loop, with the pid. No lease by design: a worker measures its own loop.
    try:
        from services import loop_health
        loop_health.start()
    except Exception as e:
        logger.error(f"Error starting the event-loop probe: {e}")

    # RELIABILITY-004 / #307: agent heartbeat watch loop — 5s cadence,
    # staggered +10s. Actively downgrades an agent to a soft `degraded` health
    # state after 3 consecutive missed heartbeats (additive to the 30s
    # monitoring loop, which stays authoritative). Self-survives Redis/Docker
    # blips; old-image agents that never heartbeat resolve to `unsupported`
    # and are ignored.
    async def _start_heartbeat_watch_delayed():
        await asyncio.sleep(10)
        try:
            from services.heartbeat_service import schedule_heartbeat_watch
            schedule_heartbeat_watch()
            logger.info("Heartbeat watch loop started (staggered +10s, 5s cadence)")
        except Exception as e:
            logger.error(f"Error starting heartbeat watch loop: {e}")
    asyncio.create_task(_start_heartbeat_watch_delayed())

    # MON-001 / #1121 / #4893: start this worker's fleet-monitoring supervisor
    # whatever the saved setting says. It reads `monitoring_config` (single
    # source of truth, default OFF) every cycle and probes only while it is on
    # (and only the #1464 lease holder does). So an enable, disable or interval
    # change saved by any worker, or by the generic settings route, reaches
    # every worker within one cycle; a failed first read is retried on the next
    # cycle instead of leaving monitoring off until the next restart; and the
    # supervisor logs the saved state it found. Staggered +12s to keep boot
    # snappy and offset from the other delayed loops.
    async def _start_monitoring_delayed():
        await asyncio.sleep(12)
        try:
            from services import monitoring_service
            await monitoring_service.start_monitoring_service()
            logger.info("Monitoring supervisor started (follows the saved setting each cycle)")
        except Exception as e:
            logger.error(f"Error starting monitoring supervisor: {e}")
    asyncio.create_task(_start_monitoring_delayed())

    # #4483: fleet base-image check — one alert naming the running agents still
    # on an old agent image. Read-only, leader-locked; stagger, rationale and
    # the never-raises fence live in the service.
    from services import fleet_image_service as _fleet_image_boot
    _fleet_image_boot.fleet_image_check_service.start()

    # core-agent.md §9.3 FR-4: running consumers whose shared-folder mount gives
    # more than their owner's authority are rebuilt once idle. Leader-locked
    # (fails closed); cadence and rationale live in the service.
    from services import shared_folder_mount_sweep as _sf_sweep_boot
    _sf_sweep_boot.mount_sweep.start()


async def _run_startup_recovery() -> None:
    """Orphaned-execution recovery (#128). Opens the #748 warming-up gate in `finally`.

    Startup phase 9 of 12 (#1028). Extracted VERBATIM from the
    former 580-line `lifespan`; the body below is unchanged. Ordering between
    phases is load-bearing and pinned by tests/unit/test_1028_lifespan_phases.py.
    """
    # Recover orphaned regular task executions (Issue #128).
    # #748: flip the warming-up gate open in a finally block so the
    # /internal/execute-task route doesn't 503 forever if recovery raises.
    from services.cleanup_service import (
        mark_startup_recovery_complete,
        recover_orphaned_executions,
    )
    try:
        task_recovery = await recover_orphaned_executions()
        if task_recovery["recovered"] > 0:
            logger.info(
                f"Task execution recovery: "
                f"recovered={task_recovery['recovered']}, "
                f"still_running={task_recovery['still_running']}, "
                f"skipped_grace={task_recovery.get('skipped_grace', 0)}"
            )
        else:
            logger.info("Task execution recovery: no orphaned executions found")
    except Exception as e:
        logger.error(f"Error recovering task executions: {e}")
        # Don't fail startup - recovery is important but not critical
    finally:
        mark_startup_recovery_complete()

    # #5118: ONE-SHOT fill of each agent's blank recorded runtime, from its
    # container (fill-blank and conditional, so every worker may run it).
    from services import agent_runtime_record as _agent_runtime_record_boot
    _agent_runtime_record_boot.schedule_boot_fill()


async def _start_slack_transport(app: FastAPI) -> None:
    """Slack transport (Socket Mode or webhook). Optional; never fails boot.

    Extracted VERBATIM (#1028); the body below is unchanged.
    """
    # Start Slack channel transport (Socket Mode or webhook)
    try:
        from adapters.slack_adapter import SlackAdapter
        from adapters.message_router import message_router
        from services.settings_service import get_slack_transport_mode, get_slack_app_token, get_slack_signing_secret

        _slack_adapter = SlackAdapter()
        _slack_transport = None
        slack_mode = get_slack_transport_mode()

        if slack_mode == "socket":
            app_token = get_slack_app_token()
            if app_token:
                from adapters.transports.slack_socket import SlackSocketTransport
                _slack_transport = SlackSocketTransport(app_token, _slack_adapter, message_router)
                await _slack_transport.start()
                if _slack_transport.is_connected:
                    logger.info("Slack transport started (Socket Mode)")
                else:
                    # #708: keep the transport reference — its startup recovery
                    # supervisor (slack_socket.py:_startup_supervisor) is now
                    # retrying in the background and will populate contexts
                    # when the network recovers. Setting _slack_transport=None
                    # here would orphan the supervisor and leave Slack offline
                    # until the next manual restart.
                    logger.warning("Slack Socket Mode: initial connection failed; recovery supervisor retrying in background.")
            else:
                logger.info("Slack Socket Mode: no app token configured (set slack_app_token in Settings)")
        else:
            signing_secret = get_slack_signing_secret()
            if signing_secret:
                from adapters.transports.slack_webhook import SlackWebhookTransport
                from routers.slack import set_webhook_transport
                _slack_transport = SlackWebhookTransport(signing_secret, _slack_adapter, message_router)
                await _slack_transport.start()
                set_webhook_transport(_slack_transport)
                logger.info("Slack transport started (webhook mode)")
            else:
                logger.info("Slack webhook mode: no signing secret configured")

        # Store transport for shutdown
        app.state.slack_transport = _slack_transport
    except Exception as e:
        logger.error(f"Error starting Slack transport: {e}")
        # Don't fail startup — Slack is optional


async def _start_telegram_transport(app: FastAPI) -> None:
    """Telegram webhook transport. Optional; never fails boot.

    Extracted from the former `lifespan` (#1028) verbatim EXCEPT the
    re-materialised import(s) below — see the comment on them.
    """
    # Start Telegram webhook transport
    # #1028: re-materialised here. In the former 580-line `lifespan` this name
    # was a function-local import bound once near the top and shared with every
    # later block through the enclosing scope. Splitting the function ends that
    # sharing, and every use below sits inside a `try/except Exception`, so the
    # NameError would have been caught and logged rather than raised — a silently
    # dead transport, not a failed boot.
    from database import db as _db
    from adapters.message_router import message_router
    try:
        from adapters.telegram_adapter import TelegramAdapter
        from adapters.transports.telegram_webhook import TelegramWebhookTransport, register_webhook
        from routers.telegram import set_webhook_transport as set_telegram_webhook_transport

        _telegram_adapter = TelegramAdapter()
        _telegram_transport = TelegramWebhookTransport(_telegram_adapter, message_router)
        await _telegram_transport.start()
        set_telegram_webhook_transport(_telegram_transport)
        app.state.telegram_transport = _telegram_transport

        # Reconcile webhooks for all existing bindings on startup
        from services.settings_service import settings_service
        public_url = settings_service.get_public_chat_url_setting()
        if public_url:
            bindings = _db.get_all_telegram_bindings()
            for binding in bindings:
                try:
                    await register_webhook(binding["agent_name"], public_url)
                except Exception as we:
                    logger.warning(f"Telegram webhook reconciliation failed for {binding['agent_name']}: {we}")
            if bindings:
                logger.info(f"Telegram transport ready ({len(bindings)} bot(s) registered)")
            else:
                logger.info("Telegram transport ready (no bots configured)")
        else:
            logger.info("Telegram transport ready (no public URL — webhooks not registered)")
    except Exception as e:
        logger.error(f"Error starting Telegram transport: {e}")
        # Don't fail startup — Telegram is optional


async def _start_whatsapp_transport(app: FastAPI) -> None:
    """WhatsApp (Twilio) webhook transport (WHATSAPP-001). Optional; never fails boot.

    Extracted from the former `lifespan` (#1028) verbatim EXCEPT the
    re-materialised import(s) below — see the comment on them.
    """
    # Start WhatsApp (Twilio) webhook transport (WHATSAPP-001)
    # #1028: re-materialised here. In the former 580-line `lifespan` this name
    # was a function-local import bound once near the top and shared with every
    # later block through the enclosing scope. Splitting the function ends that
    # sharing, and every use below sits inside a `try/except Exception`, so the
    # NameError would have been caught and logged rather than raised — a silently
    # dead transport, not a failed boot.
    from database import db as _db

    try:
        from adapters.whatsapp_adapter import WhatsAppAdapter
        from adapters.transports.twilio_webhook import (
            TwilioWebhookTransport,
            backfill_webhook_urls as backfill_whatsapp_webhook_urls,
        )
        from adapters.message_router import message_router
        from routers.whatsapp import set_webhook_transport as set_whatsapp_webhook_transport

        _whatsapp_adapter = WhatsAppAdapter()
        _whatsapp_transport = TwilioWebhookTransport(_whatsapp_adapter, message_router)
        await _whatsapp_transport.start()
        set_whatsapp_webhook_transport(_whatsapp_transport)
        app.state.whatsapp_transport = _whatsapp_transport

        # Backfill webhook_url for existing bindings so UI displays the current URL
        from services.settings_service import settings_service as _settings_svc
        public_url = _settings_svc.get_public_chat_url_setting()
        if public_url:
            backfill_whatsapp_webhook_urls(public_url)
            bindings = _db.get_all_whatsapp_bindings()
            logger.info(f"WhatsApp transport ready ({len(bindings)} binding(s); webhook URLs refreshed)")
        else:
            logger.info("WhatsApp transport ready (no public URL — webhook URLs not computed)")
    except Exception as e:
        logger.error(f"Error starting WhatsApp transport: {e}")
        # Don't fail startup — WhatsApp is optional


async def _shutdown_background_services(app: FastAPI) -> None:
    """Log archive, audit retention, DB vacuum, DB backup, cleanup, session cleanup.

    Extracted VERBATIM (#1028); the body below is unchanged.
    """
    # NOTE: Embedded scheduler shutdown removed - scheduler runs in dedicated container
    # See: src/scheduler/, docs/memory/feature-flows/scheduler-service.md

    # Shutdown log archive service
    try:
        log_archive_service.stop()
        logger.info("Log archive service stopped")
    except Exception as e:
        logger.error(f"Error stopping log archive service: {e}")

    # Shutdown audit retention service (#552)
    try:
        audit_retention_service.stop()
        logger.info("Audit retention service stopped")
    except Exception as e:
        logger.error(f"Error stopping audit retention service: {e}")

    # Shutdown DB vacuum service (#772)
    try:
        db_vacuum_service.stop()
        logger.info("DB vacuum service stopped")
    except Exception as e:
        logger.error(f"Error stopping DB vacuum service: {e}")

    # Shutdown DB backup service (#2216)
    try:
        db_backup_service.stop()
        logger.info("DB backup service stopped")
    except Exception as e:
        logger.error(f"Error stopping DB backup service: {e}")

    # Shutdown cleanup service
    try:
        cleanup_service.stop()
        logger.info("Cleanup service stopped")
    except Exception as e:
        logger.error(f"Error stopping cleanup service: {e}")

    # Shutdown session cleanup service (Phase 4.2)
    try:
        from services.session_cleanup_service import get_session_cleanup_service
        get_session_cleanup_service().stop()
        logger.info("Session cleanup service stopped")
    except Exception as e:
        logger.error(f"Error stopping session cleanup service: {e}")


async def _shutdown_loops_and_transports(app: FastAPI) -> None:
    """Fleet monitoring, the three channel transports, sync health, skills sync.

    Extracted VERBATIM (#1028); the body below is unchanged.
    """
    # Shutdown fleet monitoring loop (MON-001 / #1121) — parity with the
    # other lifespan-managed loops; no-op when it was never started.
    try:
        from services.monitoring_service import get_monitoring_service, stop_monitoring_service
        if get_monitoring_service().is_running:
            await stop_monitoring_service()
            logger.info("Monitoring service stopped")
    except Exception as e:
        logger.error(f"Error stopping monitoring service: {e}")

    # Shutdown Slack transport
    try:
        slack_transport = getattr(app.state, 'slack_transport', None)
        if slack_transport:
            await slack_transport.stop()
            logger.info("Slack transport stopped")
    except Exception as e:
        logger.error(f"Error stopping Slack transport: {e}")

    # Shutdown Telegram transport
    try:
        telegram_transport = getattr(app.state, 'telegram_transport', None)
        if telegram_transport:
            await telegram_transport.stop()
            logger.info("Telegram transport stopped")
    except Exception as e:
        logger.error(f"Error stopping Telegram transport: {e}")

    # Shutdown WhatsApp transport
    try:
        whatsapp_transport = getattr(app.state, 'whatsapp_transport', None)
        if whatsapp_transport:
            await whatsapp_transport.stop()
            logger.info("WhatsApp transport stopped")
    except Exception as e:
        logger.error(f"Error stopping WhatsApp transport: {e}")


    # Shutdown sync health service (#389)
    try:
        sync_health_service.stop()
        logger.info("Sync health service stopped")
    except Exception as e:
        logger.error(f"Error stopping sync health service: {e}")

    # Shutdown the telemetry-sharing heartbeat (ent#12; #2618). Cancelling the
    # task mid-send takes the tick's release path, so a graceful shutdown never
    # leaves this process's tick marker blocking the next boot's first wake.
    try:
        from services.telemetry_sharing_service import telemetry_sharing_service
        await telemetry_sharing_service.stop()
        logger.info("Telemetry-sharing heartbeat stopped")
    except Exception as e:
        logger.error(f"Error stopping telemetry-sharing heartbeat: {e}")

    # Shutdown skills library sync service (trinity-enterprise#236)
    try:
        from services.skills_sync_service import skills_sync_service
        skills_sync_service.stop()
        logger.info("Skills library sync service stopped")
    except Exception as e:
        logger.error(f"Error stopping skills library sync service: {e}")

    # #4483: fleet base-image check — releases its leader lease. Never raises.
    from services import fleet_image_service as _fleet_image_stop
    _fleet_image_stop.fleet_image_check_service.stop()

    # core-agent.md §9.3 FR-4: the shared-folder mount sweep's leader lease.
    from services import shared_folder_mount_sweep as _sf_sweep_stop
    _sf_sweep_stop.mount_sweep.stop()

    # #4635: the queue-stall monitor's leader lease, so a restarted worker need
    # not wait out its TTL before the monitor runs again. Never raises.
    from services import queue_stall_service as _queue_stall_stop
    _queue_stall_stop.release_lease()


async def _shutdown_probes_and_clients(app: FastAPI) -> None:
    """Subscription-recovery probe, canary, operator-queue sync, pooled HTTP clients.

    Extracted VERBATIM (#1028); the body below is unchanged.
    """
    try:
        from services import loop_health
        await loop_health.stop()
    except Exception as e:
        logger.error(f"Error stopping the event-loop probe: {e}")

    # Shutdown subscription recovery probe service (#447) — releases the
    # leader lease so a sibling worker takes over immediately instead of
    # waiting out the TTL.
    try:
        from services.subscription_recovery_service import (
            subscription_recovery_service,
        )
        subscription_recovery_service.stop()
    except Exception as e:
        logger.error(f"Error stopping subscription recovery service: {e}")

    # Shutdown canary service (CANARY-001 / Issue #411)
    try:
        await canary_service.stop()
        logger.info("Canary service stopped")
    except Exception as e:
        logger.error(f"Error stopping canary service: {e}")

    # Shutdown operator queue sync service
    try:
        operator_queue_service.stop()
        logger.info("Operator queue sync service stopped")
    except Exception as e:
        logger.error(f"Error stopping operator queue sync service: {e}")

    # Close pooled HTTP clients (RELIABILITY-001)
    try:
        from services.agent_client import close_all_clients
        await close_all_clients()
        logger.info("Agent HTTP client pool closed")
    except Exception as e:
        logger.error(f"Error closing agent HTTP client pool: {e}")


async def _shutdown_audit_and_event_bus(app: FastAPI) -> None:
    """The shutdown audit row, then the event bus LAST so late broadcasts still land.

    Extracted VERBATIM (#1028); the body below is unchanged.
    """
    try:
        await platform_audit_service.log(
            event_type=AuditEventType.SYSTEM,
            event_action="shutdown",
            source="system",
        )
    except Exception as e:
        logger.error(f"Error writing shutdown audit entry: {e}")

    # Drain event bus + stop dispatcher last so late-lifecycle broadcasts
    # (e.g. "agent_stopped" emitted during service shutdown) still land on
    # the stream. 2s drain window per #306.
    try:
        await live_connections.stop()  # trinity-enterprise#863
        await stream_dispatcher.stop()
        await event_bus.stop(drain_timeout=2.0)
        logger.info("Event bus and stream dispatcher stopped")
    except Exception as e:
        logger.error(f"Error stopping event bus/dispatcher: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler.

    A thin orchestrator over the phase helpers above (#1028). Read the phase
    list as the boot sequence; each name links to the block it used to inline.
    """
    # #3246: background work spawned from a thread anyio does not own
    # (`asyncio.to_thread` — the headroom sweep, the skills reconcile) hops back
    # to THIS loop; capture it before any phase can spawn from a thread.
    from services import operator_resume_service as _ors
    _ors.remember_host_loop()
    await _init_logging_and_first_run_notice()
    await _start_event_bus()
    await _log_startup_environment()
    await _init_docker_and_system_agent()
    await _start_maintenance_services()
    await _schedule_staggered_services()
    await _start_capacity_and_canary()
    await _schedule_watch_loops()
    await _run_startup_recovery()
    await _start_slack_transport(app)
    await _start_telegram_transport(app)
    await _start_whatsapp_transport(app)

    yield

    await _shutdown_background_services(app)
    await _shutdown_loops_and_transports(app)
    await _shutdown_probes_and_clients(app)
    await _shutdown_audit_and_event_bus(app)


# Create FastAPI app
app = FastAPI(
    title="Trinity Agent Platform",
    description="Universal infrastructure for deploying Claude Code agent configurations",
    version="2.0.0",
    lifespan=lifespan
)

# Initialize OpenTelemetry distributed tracing (RELIABILITY-002)
# Must be called after app creation but before middleware/routers
_otel_enabled = setup_opentelemetry(app)


# 422 bodies must not echo the value that failed validation (ent#109 /cso):
# Pydantic v2 puts the rejected value in `input` and FastAPI's default handler
# returns `exc.errors()` verbatim, so a failed `SecretStr` validation returns the
# SECRET. Load-bearing for the ent#109 PAT charset guard — see the handler's own
# docstring in `error_handlers.py`, which is where it lives so it is testable
# without standing the whole app up.
from fastapi.exceptions import RequestValidationError as _RequestValidationError
from error_handlers import validation_error_without_input as _validation_error_without_input

app.add_exception_handler(_RequestValidationError, _validation_error_without_input)

# #2973: routes that let a chain-depth refusal propagate get the #2806 named 403.
from services.chat_signals import InterAgentDepthExceeded as _InterAgentDepthExceeded
from error_handlers import inter_agent_depth_exceeded as _inter_agent_depth_exceeded

app.add_exception_handler(_InterAgentDepthExceeded, _inter_agent_depth_exceeded)

# An agent-to-agent call refused by the run-context admission slot gets the same
# named 403 shape (the slot is inert unless an edition module registers it).
from services.chat_signals import DelegationRefused as _DelegationRefused

app.add_exception_handler(_DelegationRefused, _inter_agent_depth_exceeded)

# trinity-enterprise#751: a request naming a gated skill is not dispatched — 202
# pending_approval, or a named refusal — wherever in the stack the gate fired.
from services.skill_gate_errors import SkillGateError as _SkillGateError
from error_handlers import skill_gate_error as _skill_gate_error

app.add_exception_handler(_SkillGateError, _skill_gate_error)

# #3325: a credential setting whose VALUE cannot be stored is a named 422, not a
# 500 telling a configured install to add CREDENTIAL_ENCRYPTION_KEY.
from services.secret_settings import SecretSettingValueError as _SecretSettingValueError
from error_handlers import secret_setting_value_error as _secret_setting_value_error

app.add_exception_handler(_SecretSettingValueError, _secret_setting_value_error)

# trinity-enterprise#719: a refused human-only attempt is recorded once, bounded,
# then answered by the handler the app registers for HTTPException (FastAPI's
# own, unless one replaces it), so the 403 is unchanged.
from dependencies import HumanOnlyRefused as _HumanOnlyRefused
from error_handlers import human_only_refused as _human_only_refused

app.add_exception_handler(_HumanOnlyRefused, _human_only_refused)

# trinity-enterprise#1597: a container start the model source refuses is a 409
# with the provider's code and sentence on every route that builds a container.
from services.model_source_provider import ModelSourceUnavailable as _ModelSourceUnavailable
from error_handlers import model_source_unavailable as _model_source_unavailable

app.add_exception_handler(_ModelSourceUnavailable, _model_source_unavailable)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-Source-Agent", "Accept"],
)

# Request-ID middleware — generates a correlation ID for every request.
# Stored on request.state.request_id for use by audit logging (SEC-001 Phase 2b).
# Respects an incoming X-Request-ID header if present (e.g. from nginx or upstream proxy).
import uuid as _uuid

@app.middleware("http")
async def add_request_id(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or str(_uuid.uuid4())
    request.state.request_id = request_id
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response


# Security headers middleware — covers API responses when accessed directly (dev mode)
# or through nginx proxy.
#
# Issue #549 (UnderDefense pentest 3.4.2): FastAPI responses lacked
# X-Frame-Options, Cross-Origin-Opener-Policy, and HSTS. The frontend
# proxy adds those for HTML/asset responses, but API responses shown to
# tools like Swagger UI / direct curl were unprotected. Add them here so
# API responses match the frontend baseline. CSP is intentionally NOT
# set on API responses — they're JSON, not rendered, and a strict CSP
# can spuriously block legitimate Swagger / docs interactions.
#
# HSTS is gated on the connection actually being HTTPS (request scheme
# or X-Forwarded-Proto from a trusted reverse proxy) so local HTTP dev
# still works without forcing browsers to upgrade and pin a stale
# header.
@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    # A default, as the resource policy below: the pages of the MCP sign-in send
    # no referrer and leave the window that opened them alone.
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=()"
    # ent#461: the DEFAULT, never a clobber. This middleware runs after every
    # route, so a plain assignment silently overwrote a header a route had
    # deliberately set — which made the signed file-download route's
    # `cross-origin` policy completely inert. That route exists to be opened
    # from Telegram/Slack/WhatsApp, and `same-origin` is exactly what stops
    # those clients embedding or previewing it. Every other route keeps the
    # strict default, because absence still resolves to it.
    response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    response.headers.setdefault("Cross-Origin-Opener-Policy", "same-origin")

    # HSTS only when we know the wire is HTTPS — checking both the
    # direct scheme and the X-Forwarded-Proto header set by upstream
    # reverse proxies. uvicorn runs with --no-proxy-headers (ent#873), so
    # the scheme is always the raw hop's and the header is what carries it.
    is_https = (
        request.url.scheme == "https"
        or request.headers.get("x-forwarded-proto", "").lower() == "https"
    )
    if is_https:
        # 1 year, includeSubDomains. preload intentionally omitted —
        # opting in is a one-way commitment that ops should make
        # explicitly via the load balancer rather than at the app.
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

    return response


# trinity-enterprise#978 — a response computed under a narrowed view of an
# agent's executions carries `X-Trinity-Read-Narrowed`. Pure ASGI: it installs
# the per-request holder the auth seam notes into, so it must wrap the routers.
from utils.read_narrowing import ReadNarrowedMiddleware

app.add_middleware(ReadNarrowedMiddleware)

# #5546 — the router's trailing-slash redirect says https when the visitor's
# request did. It changes that one response header and never the scope.
from utils.public_url import SlashRedirectScheme

app.add_middleware(SlashRedirectScheme)

# trinity-enterprise#873 — one canonical client address per request, before any
# route, limiter or audit writer reads `request.client`. Registered just before
# the Host guard so it runs immediately INSIDE it and outside everything else;
# it rewrites `scope["client"]` in place and leaves every header untouched.
# The proxy-trust configuration is validated here, at import: an invalid
# TRUSTED_PROXIES stops the backend with the offending entry named rather than
# serving with a partial list. uvicorn's own forwarded-header processing is
# switched OFF in every launcher (`--no-proxy-headers`), so this is the only
# place a forwarded address is ever believed.
from utils.client_ip import ClientAddressMiddleware, get_config as _client_ip_config

_client_ip_config()
app.add_middleware(ClientAddressMiddleware)

# #3102 — reject a Host header that would shift the Host-built request URL.
# Registered LAST so it runs FIRST (add_middleware prepends); keep every other
# middleware above this line. Pure ASGI, so WebSocket handshakes are covered too.
from utils.host_header import HostHeaderGuard

app.add_middleware(HostHeaderGuard)


# Include all routers
app.include_router(auth_router)
app.include_router(terms_router)  # trinity-enterprise#1107: /api/terms/*
app.include_router(agents_router)
app.include_router(agent_config_router)
app.include_router(agent_opencode_provider_router)  # trinity-enterprise#1385: the owner's own OpenCode provider
app.include_router(agent_data_router)  # #1169: data export/import
app.include_router(agent_files_router)
# trinity-enterprise#478. Registered beside agent_files_router and ahead of the
# agents router's single-segment `/{name}` routes (Invariant #4) — a static
# path under /api/agents must be declared before anything that could shadow it.
app.include_router(metric_points_router)
app.include_router(guardrail_events_router)  # guardrail events: own-key ingest + owner read (trinity-enterprise#165)
app.include_router(agent_brain_orb_router)  # #58: Brain Orb read-only data proxy
app.include_router(agent_rename_router)
app.include_router(agent_ssh_router)
app.include_router(activities_router)
app.include_router(credentials_router)
app.include_router(templates_router)
app.include_router(sharing_router)
app.include_router(mcp_keys_router)
app.include_router(mcp_connect_router)  # ent#1912: one-time connect codes
app.include_router(chat_router)
app.include_router(sessions_router)  # SESSION_TAB_2026-04 Phase 2 — gated on is_session_tab_enabled()
app.include_router(fan_out_router)
app.include_router(schedules_router)
app.include_router(git_router)
app.include_router(fleet_router)  # #390 S6 fleet sync-audit
app.include_router(executions_router)  # EXEC-022 / Issue #18 — Unified Executions Dashboard
app.include_router(analytics_router)  # #1107 — Agent Detail Overview analytics
app.include_router(settings_router)
app.include_router(systems_router)
app.include_router(system_agent_router)
app.include_router(ops_router)
app.include_router(guardrail_stats_router)  # GET /api/ops/guardrail-stats (trinity-enterprise#165 S4)
app.include_router(public_links_router)
app.include_router(public_router)
app.include_router(files_router)  # FILES-001: /api/files/{id} — token-gated downloads
app.include_router(setup_router)
app.include_router(telemetry_router)
app.include_router(logs_router)
app.include_router(agent_dashboard_router)
app.include_router(audit_log_router)  # SEC-001 / #20: Platform audit log (Phase 1)
app.include_router(canary_router)  # CANARY-001 / #411: Invariant violations
app.include_router(compatibility_router)  # #668: Agent compatibility validation
app.include_router(skills_router) # Skills Management System
app.include_router(internal_router)  # Internal agent-to-backend endpoints (verify_internal_secret: X-Internal-Secret, not a user principal)
app.include_router(internal_pull_router)  # #1081 pull seams — dual auth: internal secret OR agent's own scoped MCP key
app.include_router(tags_router)  # Agent Tags (ORG-001)
app.include_router(system_views_router)  # System Views (ORG-001 Phase 2)
app.include_router(notifications_router)  # Agent Notifications (NOTIF-001)
app.include_router(reports_router)  # Agent Reports (#918)
# ent#438 — the agent canvas. Mounted on the same /api/agents prefix as
# agent_config et al.; its routes are all `/{name}/canvas...`, which is
# below the static collection routes registered earlier (Invariant #4).
app.include_router(canvas_router)  # Agent canvas (ent#438)
app.include_router(product_events_router)  # Local product-event capture (ent#184)
app.include_router(onboarding_router)  # First-run front desk state (ent#319)
app.include_router(evaluations_router)  # Behavioral evaluations (ent#206)
app.include_router(reminders_router)  # Agent Self-Reminders (#1296)
app.include_router(connector_router)  # Per-agent MCP connector (ent#46, OSS-core #118)
app.include_router(mcp_auth_router)  # MCP inline email auth (#848) — internal-secret gated
app.include_router(agent_mcp_key_router)  # Per-agent Trinity MCP key: read/verify/rotate (#1854)
app.include_router(messages_router)  # Proactive Messaging (#321)
app.include_router(public_memory_router)  # MEM-001 write path (#888)
app.include_router(agent_memory_router)  # MEM-002 retrieval memory (trinity-enterprise#1022)
app.include_router(person_memory_router)  # MEM-001 owner view of a person's memory (trinity-enterprise#962)
app.include_router(seat_decisions_router)  # ent#638 seat decision record
app.include_router(subscriptions_router)  # Subscription Management (SUB-001)
app.include_router(monitoring_router)  # Agent Monitoring (MON-001)
app.include_router(slack_public_router)  # Slack Integration Public (SLACK-001)
app.include_router(slack_auth_router)  # Slack Integration Auth (SLACK-001)
app.include_router(telegram_public_router)  # Telegram Integration Public (TELEGRAM-001)
app.include_router(telegram_auth_router)  # Telegram Integration Auth (TELEGRAM-001)
app.include_router(whatsapp_public_router)  # WhatsApp via Twilio Public (WHATSAPP-001)
app.include_router(whatsapp_auth_router)  # WhatsApp via Twilio Auth (WHATSAPP-001)
app.include_router(paid_router)  # Nevermined Paid Chat (NVM-001)
app.include_router(nevermined_router)  # Nevermined Admin Config (NVM-001)
app.include_router(nevermined_delegation_router)  # Nevermined card delegation (ent#966)
app.include_router(image_generation_router)  # Image Generation (IMG-001)
app.include_router(avatar_router)  # Agent Avatars (AVATAR-001)
app.include_router(operator_queue_router)  # Operator Queue (OPS-001)
app.include_router(operator_queue_agent_router)  # an agent's own ask readback (trinity-enterprise#611)
app.include_router(skill_gate_router)  # the in-container skill-gate hook's check (trinity-enterprise#752)
app.include_router(skill_gate_agent_router)  # the per-agent skill gate map (trinity-enterprise#753)
app.include_router(voice_router)  # Voice Chat (VOICE-001)
app.include_router(voip_public_router)  # VoIP Telephony Media Streams WS (VOIP-001)
app.include_router(voip_auth_router)  # VoIP Telephony binding + trigger (VOIP-001)
app.include_router(event_subscriptions_router)  # Agent Event Subscriptions (EVT-001)
app.include_router(users_router)  # User Management (ROLE-001)
app.include_router(debug_router)  # #306 soak dashboard
app.include_router(a2a_router)  # A2A Agent Cards (#737)
app.include_router(a2a_server_router)  # A2A inbound server: /a2a/{name}/.well-known + JSON-RPC (ent#157)
app.include_router(aauth_router)  # AAuth /.well-known/aauth-* (ent#623, 404 unless the prototype flag is on)
app.include_router(aauth_person_router)  # AAuth person token: POST /api/agents/{name}/aauth/person-token (ent#878)
app.include_router(aauth_resource_router)  # AAuth resource call: POST /api/agents/{name}/aauth/resource-call (ent#879)
app.include_router(admin_recovery_router)  # Soft-delete admin recovery (#834 Phase 1c)
app.include_router(loops_agent_router)  # Sequential agent loops (#740)
app.include_router(loops_loop_router)  # Sequential agent loops (#740)
app.include_router(webhooks_router)  # Webhook Triggers (WEBHOOK-001, #291)
app.include_router(ws_tickets_router)  # WebSocket auth tickets (#550)
app.include_router(client_portal_router)  # Workspace / client portal (ent#356, epic #78)
# Multi-agent rooms — OSS core since ent#443 (engine ent#169). Two routers: the
# membership-scoped room surface, and the admin-only operator budget defaults
# (ent#387), which is deliberately NOT under /api/rooms — a `/budget-defaults`
# path there would sit beside `/{room_id}` (Invariant #4).
app.include_router(rooms_router)
app.include_router(room_budget_router)
# Workspace asks — OSS core since ent#428 (engine ent#364). A separate router
# on the same prefix, mounted BEFORE `register_enterprise(app)` below so that
# on an install whose submodule still registers the old gated module, the
# ungated OSS routes win the match order (the ent#443 transition rule).
app.include_router(portal_asks_router)
# trinity-enterprise#631 — person tags: the tagged person's Inbox door. Same
# prefix and transition rule as the asks router above.
app.include_router(portal_mentions_router)
# Workspace work — the live execution card + the rail's Work tab
# (trinity-enterprise#525, the visual half of ent#457). Same prefix, same
# transition rule as the asks router above; platform-door only inside.
app.include_router(portal_work_router)
# trinity-enterprise#465 — Workspace suggestions: per-viewer, per-agent, platform door only.
app.include_router(portal_suggestions_router)


# #847 Phase 0 — Enterprise modules (closed-source companion submodule
# at `src/backend/enterprise/`, repo `Abilityai/trinity-enterprise`).
# The submodule is OPTIONAL: customers running the public repo without
# enterprise access clone without it, and the ImportError below silently
# no-ops. When mounted, `register_enterprise(app)` installs the private
# enterprise routers under `/api/enterprise/*`. The function is
# idempotent (guards on `app.state.enterprise_registered`). Entitlement
# gating happens per-endpoint via `requires_entitlement(feature_id)`
# from `dependencies.py` — endpoints are mounted unconditionally and
# the gate decides whether to serve them. This keeps the wiring
# deterministic regardless of license state.
#
# The specific paid modules the submodule installs are intentionally NOT
# enumerated here — this is a PUBLIC repo, and the paid-feature catalog
# lives only in the private enterprise repo (trinity-enterprise#45). This
# comment (and entitlement_service.py) are grepped by the enterprise-docs
# guard, so keep it to the generic seam. See `docs/ENTERPRISE.md`.
#
# Import path is `enterprise.backend.register_enterprise`: the private
# repo is restructured into `backend/` and `frontend/` subdirs so the
# same repo can be dual-mounted (`src/backend/enterprise/` for Python,
# `src/frontend/src/enterprise/` for Vite).
def _report_enterprise_failure(exc: BaseException) -> None:
    """Surface a real enterprise-registration failure loudly.

    A BUG in registration (schema init, migration, router mount, a bad import)
    must NOT take down the core platform — degrade and report instead of
    crashing boot. Modules that registered before the failure stay active.
    """
    import traceback
    print(
        f"Trinity Enterprise registration FAILED — continuing OSS-only: {exc!r}",
        flush=True,
    )
    traceback.print_exc()


try:
    from enterprise.backend import register_enterprise  # type: ignore[import-not-found]
except ModuleNotFoundError as e:
    # SCOPE: this arm covers ONLY the top-level import. It used to wrap
    # `register_enterprise(app)` too, so a ModuleNotFoundError raised deep inside
    # a module's `register()` — enterprise modules lazily import OSS seams there
    # — was reported as the calm line below. On a MOUNTED install that message is
    # actively false, the diagnostic traceback never printed, and the failing
    # module's routes could stay mounted-but-unentitled, 403-ing forever with
    # nothing in the logs connecting the two (#1653, spotted by @vybe).
    #
    # Even here "not present" is only true when the missing module IS the
    # enterprise package. If `enterprise.backend` imports some third-party
    # package that isn't installed, that is a real failure wearing the same
    # exception type — so check which module went missing.
    if (e.name or "").split(".")[0] == "enterprise":
        print(
            "Trinity Enterprise submodule not present — OSS-only build "
            "(this is normal; enterprise modules are an optional private submodule)",
            flush=True,
        )
    else:
        _report_enterprise_failure(e)
except ImportError as e:
    # A non-ModuleNotFoundError ImportError from the top-level import (e.g. the
    # package exists but imports a name that doesn't) is a real bug, not an
    # absent submodule.
    _report_enterprise_failure(e)
else:
    try:
        register_enterprise(app)
        # `print(..., flush=True)`: this block runs at module init, BEFORE
        # `lifespan` calls `setup_logging()`. The default Python logger drops
        # INFO records, so `logger.info` here would be silently swallowed. Print
        # to stdout — docker logs captures it and CI greps for this exact string.
        print("Trinity Enterprise modules registered", flush=True)
    except Exception as e:
        # ANY failure inside registration is a bug and gets the diagnostic —
        # including ModuleNotFoundError, which is why this is a separate try.
        _report_enterprise_failure(e)


async def _close_live_socket(websocket: WebSocket, code: int, reason: str) -> None:
    """Close an accepted socket from the server side (trinity-enterprise#863).

    One the client or the server already closed is left alone. The handler's
    own task is never cancelled: its pending `receive` ends with the client's
    close and the handler returns through its `finally`."""
    if (websocket.application_state != WebSocketState.CONNECTED
            or websocket.client_state != WebSocketState.CONNECTED):
        return
    await websocket.close(code=code, reason=reason)


def _scope_matches_snapshot(identity: dict, access: "live_connections.AccessSnapshot") -> bool:
    """Is the `/ws` scope resolved from one account read the one the snapshot
    recorded from the read before it describes (trinity-enterprise#863)?
    Compared on what sets the scope: admin or not, Workspace-only or not, and
    the email the roster is read by."""
    return (identity["is_admin"] == (access.role == "admin")
            and (identity["allowed_types"] is not None) == is_workspace_only_role(access.role)
            and identity["email"] == access.email)


# WebSocket endpoint
@app.websocket("/ws")
async def websocket_endpoint(
    websocket: WebSocket,
    ticket: str = Query(default=None),
    last_event_id: Optional[str] = Query(default=None, alias="last-event-id"),
):
    """
    WebSocket endpoint for real-time updates.

    Security (#178/C-002 + #550): authentication is REQUIRED before
    ``websocket.accept()``. Clients first call ``POST /api/ws/ticket``
    to mint a single-use 30-second opaque ticket, then connect to:

        /ws?ticket=<opaque_ticket>

    Switching from a long-lived JWT in the URL to an opaque single-use
    ticket closes the JWT-leak surface (nginx logs, browser history,
    upstream proxies) flagged by the April 2026 remediation pentest
    (finding 3.2.1) and mitigates CSWSH — a malicious page can't mint
    a ticket on the victim's behalf because the ticket endpoint requires
    the JWT in an ``Authorization`` header.

    Reconnect replay (#306): clients may pass ``last-event-id=<stream_id>``
    to receive events missed during a disconnect. Malformed or too-old ids
    produce a ``{"type": "resync_required"}`` message — the client must
    then fetch current state via REST.
    """
    from services.event_bus import validate_last_event_id
    from services.ws_ticket_service import consume_ticket

    if not ticket:
        await websocket.close(code=4001, reason="Authentication required: provide ?ticket=<opaque>")
        return

    # trinity-enterprise#595: `/ws` accepts only a `user` ticket. A voice or
    # VoIP ticket is consumed and refused here by its scope, never by an
    # accident of its subject's shape.
    payload = consume_ticket(ticket, scope="user")
    if not payload or not payload.get("sub"):
        await websocket.close(code=4001, reason="Invalid or expired WebSocket ticket")
        return

    username = str(payload.get("sub"))

    async def close_for_access_change(reason: live_connections.CloseReason) -> None:
        # Unregister first, so the slot's consumer never sends after the close
        # frame; the handler's `except` may never run for a server-side close.
        manager.disconnect(websocket)
        if reason is live_connections.CloseReason.ENDED:
            await _close_live_socket(websocket, 4001, "Account access ended")
        else:
            await _close_live_socket(websocket, 4000, "scope changed")

    # trinity-enterprise#863 — registered BEFORE the account is read, so a
    # change that commits while this door opens either is seen by the reads
    # below or reaches this entry. The snapshot is read before the identity, so
    # it is never newer than the scope the socket is given.
    live = live_connections.admit(live_connections.DOOR_WS, username, close_for_access_change)
    try:
        # ent#467 — resolve WHO this is before accepting, because `/ws` events are
        # now scoped to the agents this user may see. Fails CLOSED: a ticket whose
        # subject is not a resolvable Trinity user is refused rather than
        # registered with an empty roster, so an identity we cannot establish
        # never becomes a silently-degraded connection nobody notices. (A ticket
        # minted for another surface never reaches this point: the scope check in
        # `consume_ticket` above refuses it.)
        try:
            access = live_connections.read_access(username)
            identity = resolve_ws_identity(username)
        except Exception:
            logger.warning("[/ws] identity resolution failed", exc_info=True)
            identity = None
        if identity is None:
            await websocket.close(code=4001, reason="WebSocket ticket subject is not a known user")
            return
        if access.exists and not _scope_matches_snapshot(identity, access):
            # The account read differently for the scope than for the snapshot.
            await websocket.close(code=4000, reason="scope changed")
            return
        if not live.activate(access):
            # The account changed while this door was reading it.
            await websocket.close(code=4000, reason="scope changed")
            return

        # Ticket validated — now accept the connection
        await manager.connect(
            websocket,
            last_event_id=validate_last_event_id(last_event_id),
            email=identity["email"],
            is_admin=identity["is_admin"],
            accessible_agents=identity["accessible_agents"],
            allowed_types=identity["allowed_types"],  # trinity-enterprise#837
            allowed_fields=identity["allowed_fields"],
        )
        if not live.go_live():
            # The account changed while the socket was being connected.
            await close_for_access_change(live.revoked)
            return

        while True:
            data = await websocket.receive_text()
            if live.revoked is not None:
                break  # closed for an access change; nothing more is sent

            # Handle ping/pong for keepalive (prevents idle timeout)
            try:
                msg = json.loads(data)
                if msg.get("type") == "ping":
                    await websocket.send_text(json.dumps({"type": "pong"}))
                    continue
            except (json.JSONDecodeError, TypeError):
                pass
    except WebSocketDisconnect:
        pass
    finally:
        manager.disconnect(websocket)
        live.release()


# WebSocket endpoint for external listeners (Trinity Connect)
@app.websocket("/ws/events")
async def websocket_events_endpoint(
    websocket: WebSocket,
    token: str = Query(None, description="MCP API key for authentication"),
    last_event_id: Optional[str] = Query(None, alias="last-event-id"),
):
    """
    WebSocket endpoint for external event listeners (Trinity Connect).

    Authentication: MCP API key via ?token= query parameter
    Events: Filtered to only agents the authenticated user can access

    Usage:
        websocat "ws://localhost:8000/ws/events?token=trinity_mcp_xxx"
        wscat -c "ws://localhost:8000/ws/events?token=trinity_mcp_xxx"

    Events received:
        - agent_activity (a run's chat_start activity, at its start and at
          its end; a scheduled run's details.triggered_by is "schedule")
        - agent_started / agent_stopped
        - agent_collaboration

    Commands (send as text):
        - "ping" -> receives "pong"
        - "refresh" -> refreshes accessible agents list
    """
    from database import db
    from services.event_bus import validate_last_event_id

    # Validate MCP API key
    if not token or not token.startswith("trinity_mcp_"):
        await websocket.close(code=4001, reason="MCP API key required (use ?token=trinity_mcp_xxx)")
        return

    key_info = db.validate_mcp_api_key(token)
    if not key_info:
        await websocket.close(code=4001, reason="Invalid or inactive MCP API key")
        return

    # #2323 — bounded key scopes may not open the fleet event stream. This
    # handler authenticates the key itself and never runs `get_current_user`,
    # so none of that function's fences apply here; without this the ops fence's
    # own docstring claim would be false, and a bounded credential could read
    # fleet-wide activity through a surface outside its allowlist.
    #
    # #2389 — `agent_name` is passed because the SAME absence of
    # `get_current_user` also skips `_enforce_ephemeral_key_fence`: an ephemeral
    # ghost's own key is `agent`-scoped, and without the name the gate cannot tell
    # it from an ordinary agent's.
    if not scope_may_open_event_stream(
        key_info.get("scope"), key_info.get("agent_name")
    ):
        await websocket.close(
            code=4003, reason="This key scope may not open the event stream"
        )
        return

    user_email = key_info.get("user_email")

    async def close_for_access_change(reason: live_connections.CloseReason) -> None:
        # Unregister first, so the slot's consumer never sends after the close.
        filtered_manager.disconnect(websocket)
        if reason is live_connections.CloseReason.ENDED:
            await _close_live_socket(websocket, 4001, "Invalid or inactive MCP API key")
        else:
            await _close_live_socket(websocket, 4000, "scope changed")

    # trinity-enterprise#863 — registered BEFORE the owner is read, with the key
    # it authenticated with: the socket closes when the owner's account changes
    # or the key stops being active.
    live = live_connections.admit(
        live_connections.DOOR_EVENT_STREAM, key_info.get("user_id"), close_for_access_change,
        key_id=key_info.get("key_id"),
    )
    try:
        # Determine if admin by checking user role
        user_data = db.get_user_by_username(key_info.get("user_id"))  # user_id is actually username
        # #995 — a suspended owner's key is refused here as on every other door
        # (`get_current_user`, `/ws`). Same close as an inactive key: the holder
        # learns nothing more than "this key does not work".
        if owner_is_suspended(user_data):
            await websocket.close(code=4001, reason="Invalid or inactive MCP API key")
            return
        # ent#837 — the event stream is an operator surface, and this handler never
        # runs `get_current_user`, so the operator floor is applied here: a key whose
        # owner is Workspace-only (including one minted before the upgrade) does not
        # open it. An owner that cannot be resolved is refused the same way.
        if owner_is_workspace_only(user_data):
            await websocket.close(code=4003, reason="This account works in the Workspace")
            return
        # trinity-enterprise#863 — the scope below is resolved with the email the
        # key read returned, the snapshot with this owner read: both must
        # describe the same account state.
        if (user_data.get("email") or "") != (user_email or ""):
            await websocket.close(code=4000, reason="scope changed")
            return
        if not live.activate(live_connections.access_snapshot(user_data)):
            # The owner's account changed while this door was reading it.
            await websocket.close(code=4000, reason="scope changed")
            return
        # Get list of accessible agents for this key: its owner's, or — for an
        # agent key — its reach (trinity-enterprise#872).
        is_admin, accessible_agents = event_stream_identity(key_info, user_data)

        await websocket.accept()
        await websocket.send_json({
            "type": "connected",
            "user": user_email,
            "accessible_agents": accessible_agents,
            "message": "Listening for events. Events filtered to your accessible agents."
        })

        # Every non-admin key's roster is re-read from its owner's current row on an
        # access change and periodically, so it follows a share, an unshare or a
        # spawned child without a reconnect (trinity-enterprise#872, #863). Admin
        # slots are never filtered, so they get no re-read.
        read_roster = event_stream_roster_reader(key_info)
        roster_resolver = None if is_admin else read_roster

        # Add to filtered connections manager — enables reconnect replay via #306.
        await filtered_manager.connect(
            websocket, user_email, is_admin, accessible_agents,
            last_event_id=validate_last_event_id(last_event_id),
            roster_resolver=roster_resolver,
        )
        if not live.go_live():
            # The account or key changed while the socket was being connected.
            await close_for_access_change(live.revoked)
            return

        while True:
            # Keep connection alive, handle commands
            data = await websocket.receive_text()
            if live.revoked is not None:
                break  # closed for an access change; nothing more is sent
            if data == "ping":
                await websocket.send_text("pong")
            elif data == "refresh":
                # Re-read from the owner's current row, never the connect-time
                # one (trinity-enterprise#863).
                accessible_agents = read_roster()
                filtered_manager.update_accessible_agents(websocket, accessible_agents)
                await websocket.send_json({
                    "type": "refreshed",
                    "accessible_agents": accessible_agents
                })
    except WebSocketDisconnect:
        pass
    finally:
        filtered_manager.disconnect(websocket)
        live.release()


# Health check endpoint
@app.get("/health")
async def health_check():
    """Health check endpoint. Reports unhealthy if schema migrations are incomplete."""
    from db.migrations import MIGRATIONS
    from db.connection import get_db_connection
    from db.engine import is_sqlite
    from fastapi.responses import JSONResponse

    # PostgreSQL has no schema_migrations table to count; its gate is Alembic
    # (#4407): unhealthy when the database is not at the head this image ships.
    # A database that could not be asked is not a failed gate, so a connection
    # blip leaves liveness healthy and says the schema was not verified.
    if not is_sqlite():
        from services import health_service

        schema = await asyncio.to_thread(health_service.postgres_schema_state)
        if schema["state"] == health_service.BEHIND:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "unhealthy",
                    "timestamp": utc_now_iso(),
                    "migrations": {
                        "current": schema.get("current", []),
                        "head": schema.get("head", []),
                    },
                },
            )
        body = {"status": "healthy", "timestamp": utc_now_iso()}
        if schema["state"] == health_service.UNKNOWN:
            body["schema"] = "unverified"
        return body

    from db.migrations import migration_health

    expected = len(MIGRATIONS)
    try:
        with get_db_connection() as conn:
            applied, expected, first_pending = migration_health(conn.cursor())
    except Exception as e:
        logger.warning("health_check: could not query schema_migrations: %s", e)
        # Can't read the tracking table — treat as incomplete and name the first
        # registered migration as the suspect.
        applied = 0
        first_pending = MIGRATIONS[0][0] if MIGRATIONS else None

    if applied < expected:
        # first_pending names the stuck/pending migration so a 503 is actionable,
        # not just a count (#1160).
        return JSONResponse(
            status_code=503,
            content={
                "status": "unhealthy",
                "timestamp": utc_now_iso(),
                "migrations": {
                    "applied": applied,
                    "expected": expected,
                    "first_pending": first_pending,
                },
            },
        )
    return {"status": "healthy", "timestamp": datetime.now()}


@app.get("/health/ready")
async def readiness_check():
    """Readiness (#4407): can this worker do its work right now?

    Probes the database, Redis and Docker and reports each, with the schema
    state and when each background loop last completed a cycle. 503 when a
    dependency is down or the schema is behind. `/health` stays the cheap
    liveness check and is what the compose healthcheck reads.
    """
    from fastapi.responses import JSONResponse
    from services import health_service

    result = await health_service.readiness()
    return JSONResponse(
        status_code=200 if result["ready"] else 503,
        content={
            "status": "ready" if result["ready"] else "not_ready",
            "timestamp": utc_now_iso(),
            "checks": result["checks"],
            "loops": result["loops"],
        },
    )


def _build_version_payload(
    voice_enabled: bool,
    edition: str,
    enterprise_features: list,
    install_source: str = "unknown",
) -> dict:
    """Pure dict-builder for the `/api/version` payload (#926-testable).

    Extracted from the FastAPI handler so the env-var → response mapping
    can be tested without pulling main.py's full router graph through
    importlib (opentelemetry, slack_sdk, twilio, …). Keep it stdlib-only:
    the unit tests exec-slice this function out of the source, so any
    dependency on module state (e.g. entitlement_service) would break
    them — `edition`/`enterprise_features` are computed by the handler
    and threaded in as parameters (#1443), and `install_source` (#2380) is
    threaded in for exactly the same reason: it is a `system_settings` read,
    and a DB call inside this function would break the exec-slice.
    """
    import os
    from pathlib import Path

    # Version resolution (#993, corrected by #1810 + #1814).
    #
    #   env VERSION  — build-stamped from git ("0.9.0+g4c640b6e"), wired through
    #                  docker-compose backend.build.args + start.sh. Describes
    #                  the IMAGE.
    #   VERSION file — curated semver. Bind-mounted live in dev
    #                  (docker-compose.yml `./VERSION:/app/VERSION:ro`), COPY'd
    #                  into the image in prod. In dev it describes the CODE.
    #
    # #1810: `ARG VERSION=unknown` + an unconditional `ENV` means the env var is
    # always set — to the literal string "unknown" when no build arg was passed.
    # That sentinel is truthy, so the old `or None` never fired and the file tier
    # was unreachable for exactly the operator it was written for. Treat the
    # sentinel as absence.
    #
    # #1814: `start.sh` never rebuilds platform images, so after an in-place
    # upgrade the baked env still names the PREVIOUS build while the
    # bind-mounted source runs the new code. The two then disagree, and the
    # file — being live in dev — is the one describing what is actually
    # executing. Prefer it, and keep the baked value as `image_version` so the
    # drift is visible rather than silently smoothed over. In prod both are
    # baked from the same build, so they agree and this branch never fires.
    _SENTINEL = "unknown"

    env_version = (os.getenv("VERSION") or "").strip()
    if env_version == _SENTINEL:
        env_version = ""

    file_version = ""
    version_paths = [
        Path("/app/VERSION"),  # In container (mounted in dev, COPY'd in prod)
        Path(__file__).parent.parent.parent / "VERSION",  # Development
    ]
    for version_file in version_paths:
        try:
            if version_file.exists():
                file_version = version_file.read_text().strip()
                break
        except OSError:
            # An unreadable VERSION file must never 500 this endpoint — it is
            # the endpoint operators reach for when something is already wrong.
            continue

    # Compare on the semver base: the env value carries a `+g<sha>` suffix the
    # curated file does not.
    image_version = env_version or None
    if env_version and file_version and file_version != env_version.split("+")[0]:
        version = file_version
    else:
        version = env_version or file_version or _SENTINEL

    git_commit = os.getenv("GIT_COMMIT", "unknown")
    git_commit_short = git_commit[:8] if git_commit != "unknown" else "unknown"

    return {
        "version": version,
        "platform": "trinity",
        # Effective edition (#1443): mirrors `enterprise_features`
        # non-emptiness — "enterprise" iff ≥1 enterprise module is
        # registered AND entitled at runtime. TRINITY_OSS_ONLY=1 or a
        # fully-failed registration reports "oss"; consult the boot log
        # for mounted-but-degraded states.
        "edition": edition,
        "enterprise_features": enterprise_features,
        "components": {
            "backend": version,
            "agent_server": version,
            "base_image": f"trinity-agent-base:{version}"
        },
        "runtimes": ["claude-code", "gemini-cli", "codex", "opencode"],
        # #1814: the version baked into the running image. Equal to `version`
        # on a normally-built stack; DIFFERENT means the image is stale
        # relative to the code being executed (an in-place upgrade without
        # `docker compose build`), and the git_* fields below describe that
        # older image, not `version`. None when the image carries no stamp.
        "image_version": image_version,
        "build_date": os.getenv("BUILD_DATE", "unknown"),
        "git_commit": git_commit,
        "git_commit_short": git_commit_short,
        "git_commit_subject": os.getenv("GIT_COMMIT_SUBJECT", "unknown"),
        "git_commit_timestamp": os.getenv("GIT_COMMIT_TIMESTAMP", "unknown"),
        "git_branch": os.getenv("GIT_BRANCH", "unknown"),
        "voice_enabled": voice_enabled,
        # #2380: how this instance was installed, for operator support. The
        # same recorded value the feature-flag surface serves, so the two
        # cannot diverge (the `edition` precedent one field up).
        "install_source": install_source,
    }


# Version endpoint
@app.get("/api/version")
async def get_version(current_user: User = Depends(get_current_user)):
    """Get Trinity platform version information. Requires authentication (SEC-180).

    Build-time provenance fields (#926) — `git_commit`, `git_commit_short`,
    `git_commit_subject`, `git_commit_timestamp`, `git_branch`, `build_date` —
    come from Dockerfile ARG/ENV wired through docker-compose
    `backend.build.args` and `scripts/deploy/start.sh`. Default to "unknown"
    when the build args are absent (local dev / volume-mount workflows).

    `edition` (#1443) is the effective open-core edition: "enterprise" iff
    `entitlement_service.list_entitled_features()` is non-empty (same source
    as `enterprise_features` in GET /api/settings/feature-flags, so the two
    surfaces can never diverge). It reflects runtime entitlement state, not
    submodule presence on disk — a mounted-but-failed registration reports
    "oss"; a partial registration reports "enterprise" with the surviving
    modules listed in `enterprise_features`. See docs/ENTERPRISE.md.

    `install_source` (#2380) is how this instance was installed —
    `do-marketplace` / `vultr-marketplace` / `aws-marketplace` / `do-script` /
    `aws-script` / `script` / `unknown` — recorded
    once at first boot and surfaced here so an operator can answer "what kind
    of install is this?" from a support surface they already read.
    """
    # Function-local import (matches routers/settings.py): the module
    # global is rebound by `_set_for_testing`, so a top-level
    # `from … import entitlement_service` would freeze the boot-time
    # instance and bypass test stubs.
    from services.entitlement_service import entitlement_service

    from services import settings_service as _settings_service

    features = entitlement_service.list_entitled_features()
    edition = "enterprise" if features else "oss"
    # #2380: resolved here, not inside the builder — that function is
    # exec-sliced by its own tests and must stay stdlib-only.
    install_source = _settings_service.get_install_source()
    payload = _build_version_payload(
        VOICE_ENABLED and bool(_settings_service.get_gemini_api_key()),
        edition, features, install_source,
    )
    # #4499: the help widget's two vendor-hosted channels, decided at RUN time
    # (`BUG_REPORTING_ENABLED` / `ASK_TRINITY_ENABLED` / `DO_NOT_TRACK`). Added
    # here, not in the builder: that function is exec-sliced by its tests and
    # reads no module state. The widget shows a tab only for a literal `true`.
    payload["help"] = {"docs_qa": ASK_TRINITY_ENABLED, "bug_reporting": BUG_REPORTING_ENABLED}
    return payload


# User info endpoint
@app.get("/api/users/me")
@workspace_route("the SPA reads the role to decide where a signed-in person lands")
@terms_route("the SPA reads the role before it can land a person on the terms screen")
async def get_current_user_info(current_user: User = Depends(get_current_user)):
    """Get current user information."""
    from database import db
    from utils.admin_identity import is_usable_password_hash
    from services import password_service
    user_data = db.get_user_by_username(current_user.username)
    if user_data:
        return {
            "username": user_data["username"],
            "email": user_data.get("email"),
            "name": user_data.get("name"),
            "picture": user_data.get("picture"),
            "role": user_data["role"],
            # #3825: whether this account can change a password in Settings —
            # a boolean only, never the hash. Email-only accounts have none.
            "has_password": is_usable_password_hash(user_data.get("password")),
            # #1930: only the admin account set up without a password may set
            # a first one; other email-only accounts get no panel.
            "can_set_first_password": password_service.first_password_offered(user_data),
        }
    return {"username": current_user.username, "role": current_user.role,
            "has_password": False, "can_set_first_password": False}


if __name__ == "__main__":
    import uvicorn
    # proxy_headers=False: client addresses are resolved by ClientAddressMiddleware
    # from explicitly trusted proxies only (trinity-enterprise#873).
    uvicorn.run(app, host="0.0.0.0", port=8000, proxy_headers=False)
