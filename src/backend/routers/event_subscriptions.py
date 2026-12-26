# mcp: events.ts (emit_event, subscribe_to_event, list_event_subscriptions, delete_event_subscription)
"""
Agent Event Subscriptions Router (EVT-001).

Lightweight pub/sub for inter-agent pipelines.
Agents emit named events, other agents subscribe and receive
templated messages as async tasks when matching events fire.
"""

import asyncio
import json
import logging
import re
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from models import EmitEventRequest

from database import db
from db.event_subscriptions import DuplicateEventSubscription
from dependencies import get_current_user, AuthorizedAgent, OwnedAgent, agent_principal_name, assert_agent_owner, assert_agent_access, assert_own_agent, is_person_principal, principal_reach, _SCOPE_ABSENT
from db_models import (
    User,
    EventSubscriptionCreate,
    EventSubscriptionUpdate,
    EventSubscription,
    EventSubscriptionList,
    AgentEvent,
    AgentEventList,
)
from services import dispatch_admission_service, event_dispatch_service
from services.event_dispatch_service import (
    ANY_SOURCE_AGENT,
    RESERVED_EVENT_PREFIXES,
    SYSTEM_EVENT_TYPES,
    is_reserved_event_type,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["event-subscriptions"])

# WebSocket managers for broadcasting events
_websocket_manager = None
_filtered_websocket_manager = None


def set_websocket_manager(manager):
    """Set the WebSocket manager for broadcasting events."""
    global _websocket_manager
    _websocket_manager = manager


def set_filtered_websocket_manager(manager):
    """Set the filtered WebSocket manager for Trinity Connect."""
    global _filtered_websocket_manager
    _filtered_websocket_manager = manager


# ============================================================================
# Helpers
# ============================================================================
#
# EVT-001 dispatch primitives (`trigger_subscription`, `_interpolate_template`,
# `_get_internal_token`) moved to `services/event_dispatch_service.py` so a
# service (`task_execution_service`) can reuse them without importing a router
# (Invariant #1). `_broadcast_event` stays here — it closes over this module's
# WebSocket manager globals.


async def _broadcast_event(event: AgentEvent, subscriptions_triggered: int):
    """Broadcast an agent event via WebSocket."""
    ws_event = {
        "type": "agent_event",
        "event_id": event.id,
        "source_agent": event.source_agent,
        "event_type": event.event_type,
        "subscriptions_triggered": subscriptions_triggered,
        "timestamp": event.created_at,
    }
    event_json = json.dumps(ws_event)

    if _websocket_manager:
        await _websocket_manager.broadcast(event_json)
    if _filtered_websocket_manager:
        await _filtered_websocket_manager.broadcast_filtered(ws_event)


_RESERVED_NAMES = ", ".join(f"'{p}*'" for p in RESERVED_EVENT_PREFIXES)


def _reject_reserved_self_subscription(source_agent: str, subscriber_agent: str, event_type: str):
    """#1578 loop-safety: block a self-subscription to a reserved namespace
    (``agent.task.*`` and, since #4962, ``agent.ask.*`` / ``agent.alert.*`` /
    ``agent.notification.*``; ``source == subscriber``) — the trivial self-wake
    loop. Enforced on BOTH create and update so a benign ``foo.bar`` self-sub can't
    be PUT into a reserved namespace to dodge the create-time guard. Cross-agent
    subscriptions to them are fully allowed (that IS the report-back use case)."""
    if is_reserved_event_type(event_type) and source_agent == subscriber_agent:
        raise HTTPException(
            status_code=400,
            detail=(
                f"An agent cannot subscribe to its own system-emitted events "
                f"({_RESERVED_NAMES}: self-wake loop). Subscribe another agent to them instead."
            ),
        )


_WILDCARD_TYPES = ", ".join(sorted(SYSTEM_EVENT_TYPES))


def _reject_wildcard_on_agent_emitted(source_agent: str, event_type: str):
    """#4962: the wildcard source names a system-emitted type only. Its source is
    then always a real agent the backend derived, and delivery checks the
    subscriber's edge to it per event. On an agent-emitted type it would be a
    fleet-wide listen on whatever any agent chose to emit — refused."""
    if source_agent == ANY_SOURCE_AGENT and event_type not in SYSTEM_EVENT_TYPES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"source_agent '{ANY_SOURCE_AGENT}' is accepted only for system-emitted "
                f"event types: {_WILDCARD_TYPES}"
            ),
        )


async def _emit_chain_depth(current_user, matching_subs, endpoint: str):
    """#2973: the chain depth an agent's emit hands its subscribers, or None.

    An agent principal's emit that dispatches to at least one subscriber is a
    hop (#2806): refused past the max (main.py maps the raise to the named
    403) BEFORE the event is persisted, else the depth rides each loopback. An
    emit nobody listens to dispatches nothing, so it is never refused.
    """
    if not matching_subs:
        return None
    return await dispatch_admission_service.enforce_inter_agent_depth(
        current_user=current_user,
        # The refusal is recorded as a collaboration edge, so name a real agent
        # the event would have reached.
        target=matching_subs[0].subscriber_agent,
        endpoint=endpoint,
        x_via_mcp=None,
    )


def _reject_reserved_emit(event_type: str):
    """#1578 loop-safety: the reserved namespaces belong to the backend's
    deterministic emitters (task terminals, and since #4962 asks, platform alerts
    and notifications) — an agent emitting into one would spoof the platform.
    Rejected on both emit routes (400)."""
    if is_reserved_event_type(event_type):
        raise HTTPException(
            status_code=400,
            detail=(
                f"The {_RESERVED_NAMES} namespaces are reserved for backend-emitted "
                f"events and cannot be emitted by an agent."
            ),
        )


# ============================================================================
# Subscription CRUD Endpoints
# ============================================================================

@router.post(
    "/agents/{name}/event-subscriptions",
    response_model=EventSubscription,
    status_code=201,
)
async def create_event_subscription(
    name: OwnedAgent,
    data: EventSubscriptionCreate,
    current_user: User = Depends(get_current_user),
):
    """
    Create an event subscription for an agent.

    The agent identified by {name} will receive tasks when the source_agent
    emits events matching event_type. The target_message template supports
    {{payload.field}} placeholders.

    Requires owner access to the subscribing agent.
    Permission check: the subscribing agent must have permission to call
    the source agent (via agent_permissions).
    """
    # Validate the source agent and the subscriber's permission to call it.
    # For a cross-agent subscription, collapse "source not found" (was a 400)
    # and "not permitted" (403) into a single uniform 403 so the body's
    # source_agent can't be used as an existence oracle (#186). Self-subscription
    # is always allowed — the subscribing agent {name} is owner-validated by the
    # OwnedAgent dependency, so it necessarily exists.
    # #4962: a wildcard source has no single agent to check an edge to; each
    # delivery checks the edge to that event's source instead.
    if name != data.source_agent and data.source_agent != ANY_SOURCE_AGENT:
        source_exists = db.get_agent_owner(data.source_agent) is not None
        is_permitted = db.is_agent_permitted(name, data.source_agent)
        if not (source_exists and is_permitted):
            raise HTTPException(
                status_code=403,
                detail=(
                    f"Agent '{name}' does not have permission to communicate with "
                    f"'{data.source_agent}'. Grant permission in the Permissions tab first."
                ),
            )

    # Validate event_type format (namespaced: word.word or just word)
    if not re.match(r"^[a-zA-Z0-9_]+(\.[a-zA-Z0-9_]+)*$", data.event_type):
        raise HTTPException(
            status_code=400,
            detail="event_type must be a dot-separated identifier (e.g., 'prediction.resolved')",
        )

    # #1578: block a reserved-namespace self-subscription (self-wake loop).
    _reject_reserved_self_subscription(data.source_agent, name, data.event_type)
    # #4962: a wildcard source only for a system-emitted type.
    _reject_wildcard_on_agent_emitted(data.source_agent, data.event_type)

    try:
        subscription = db.create_event_subscription(
            subscriber_agent=name,
            data=data,
            created_by=current_user.username,
        )
    except DuplicateEventSubscription:
        raise HTTPException(
            status_code=409,
            detail=f"Subscription already exists for {name} -> {data.source_agent}:{data.event_type}",
        )

    logger.info(
        f"[EVT-001] Created subscription {subscription.id}: "
        f"{name} subscribes to {data.source_agent}.{data.event_type}"
    )
    return subscription


@router.get(
    "/agents/{name}/event-subscriptions",
    response_model=EventSubscriptionList,
)
async def list_event_subscriptions(
    name: AuthorizedAgent,
    direction: Optional[str] = Query(
        "subscriber",
        description="Filter direction: 'subscriber' (subscriptions this agent has), "
        "'source' (subscriptions others have to this agent's events), or 'both'",
    ),
    limit: int = Query(100, ge=1, le=500),
):
    """
    List event subscriptions for an agent.

    Use direction='subscriber' to see what this agent subscribes to.
    Use direction='source' to see who subscribes to this agent's events.
    """
    if direction == "source":
        subs = db.list_event_subscriptions(source_agent=name, limit=limit)
    elif direction == "both":
        subs_as_subscriber = db.list_event_subscriptions(subscriber_agent=name, limit=limit)
        subs_as_source = db.list_event_subscriptions(source_agent=name, limit=limit)
        # Deduplicate by ID
        seen = set()
        subs = []
        for s in subs_as_subscriber + subs_as_source:
            if s.id not in seen:
                seen.add(s.id)
                subs.append(s)
        subs = subs[:limit]
    else:
        subs = db.list_event_subscriptions(subscriber_agent=name, limit=limit)

    return EventSubscriptionList(count=len(subs), subscriptions=subs)


@router.get(
    "/event-subscriptions/{subscription_id}",
    response_model=EventSubscription,
)
async def get_event_subscription(
    subscription_id: str,
    current_user: User = Depends(get_current_user),
):
    """Get a specific event subscription by ID."""
    sub = db.get_event_subscription(subscription_id)
    if not sub:
        raise HTTPException(status_code=404, detail="Event subscription not found")
    # CSO L1: gate the cross-tenant read at accessor tier (mirrors the list route
    # /api/agents/{name}/event-subscriptions and the owner-gated PUT/DELETE below),
    # so an authenticated caller can't read another tenant's subscription config.
    assert_agent_access(current_user, sub.subscriber_agent)
    return sub


@router.put(
    "/event-subscriptions/{subscription_id}",
    response_model=EventSubscription,
)
async def update_event_subscription(
    subscription_id: str,
    data: EventSubscriptionUpdate,
    current_user: User = Depends(get_current_user),
):
    """
    Update an event subscription.

    Can update event_type, target_message, and/or enabled status.
    """
    existing = db.get_event_subscription(subscription_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Event subscription not found")

    # Only owner or admin can update
    assert_agent_owner(current_user, existing.subscriber_agent, detail="Only the owner can modify event subscriptions")

    if data.event_type and not re.match(r"^[a-zA-Z0-9_]+(\.[a-zA-Z0-9_]+)*$", data.event_type):
        raise HTTPException(
            status_code=400,
            detail="event_type must be a dot-separated identifier",
        )

    # #1578: apply the reserved-namespace self-sub guard on the PUT route too —
    # else a benign `foo.bar` self-subscription could be updated to
    # `agent.task.completed`, dodging the create-time guard. Use the persisted
    # source/subscriber; only re-check when the event_type is being changed.
    if data.event_type:
        _reject_reserved_self_subscription(
            existing.source_agent, existing.subscriber_agent, data.event_type
        )
        # #4962: the same PUT bypass for the wildcard's type rule.
        _reject_wildcard_on_agent_emitted(existing.source_agent, data.event_type)

    updated = db.update_event_subscription(
        subscription_id,
        event_type=data.event_type,
        target_message=data.target_message,
        enabled=data.enabled,
    )
    return updated


@router.delete("/event-subscriptions/{subscription_id}")
async def delete_event_subscription(
    subscription_id: str,
    current_user: User = Depends(get_current_user),
):
    """Delete an event subscription."""
    existing = db.get_event_subscription(subscription_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Event subscription not found")

    # Only owner or admin can delete
    assert_agent_owner(current_user, existing.subscriber_agent, detail="Only the owner can delete event subscriptions")

    db.delete_event_subscription(subscription_id)
    return {"status": "deleted", "subscription_id": subscription_id}


# ============================================================================
# Event Emission Endpoint
# ============================================================================


@router.post("/events", response_model=AgentEvent, status_code=201)
async def emit_event(
    data: EmitEventRequest,
    current_user: User = Depends(get_current_user),
):
    """
    Emit an event from an agent.

    This endpoint is primarily called by agents via MCP (emit_event tool).
    The source agent is determined from the MCP auth context.

    When an event is emitted:
    1. The event is persisted to the database
    2. Matching subscriptions are found
    3. For each match, an async task is sent to the subscribing agent
    4. The event is broadcast via WebSocket
    """
    # Determine source agent from auth context
    source_agent = current_user.agent_name if current_user.agent_name else current_user.username

    # Validate event_type format
    if not re.match(r"^[a-zA-Z0-9_]+(\.[a-zA-Z0-9_]+)*$", data.event_type):
        raise HTTPException(
            status_code=400,
            detail="event_type must be a dot-separated identifier (e.g., 'prediction.resolved')",
        )

    # #1578: agents may not emit into the backend-reserved completion namespace.
    _reject_reserved_emit(data.event_type)

    # Find matching subscriptions
    matching_subs = db.find_matching_event_subscriptions(source_agent, data.event_type)
    chain_depth = await _emit_chain_depth(current_user, matching_subs, "/api/events")

    # Persist the event
    event = db.create_agent_event(
        source_agent=source_agent,
        event_type=data.event_type,
        payload=data.payload,
        subscriptions_triggered=len(matching_subs),
    )

    logger.info(
        f"[EVT-001] Event emitted: {source_agent}.{data.event_type} "
        f"({len(matching_subs)} subscriptions matched)"
    )

    # Trigger matching subscriptions (fire-and-forget)
    for sub in matching_subs:
        asyncio.create_task(
            event_dispatch_service.trigger_subscription(
                sub,
                event,
                # ent#614: `source_agent` above is the agent's own name for an
                # agent-scoped key and the caller's USERNAME for a JWT human;
                # only the former may be vouched to the subscriber.
                agent_originated=bool(current_user.agent_name),
                chain_depth=chain_depth,
            )
        )

    # Broadcast event via WebSocket
    await _broadcast_event(event, len(matching_subs))

    return event


# An agent key emits only as its own agent; the census recognises the gate as the
# handler's first statement (AGENT_CALLABLE_SELF, trinity-enterprise#840).
_OWN_EMIT = "Agent-scoped key may only emit events as its own agent"
_EMITTER_REQUIRED = "Only an agent's own key or a person may emit an event for an agent"


def _assert_may_emit_for_agent(current_user: User) -> None:
    """Who may emit for an agent (trinity-enterprise#719), after the self-gate.

    An ALLOWlist over `mcp_scope` that fails closed: the scope column is free
    text with no CHECK constraint, so a check that names only the keys it
    refuses would admit the next scope that ships (Invariant #8, #2323).
    `assert_own_agent` has already held an agent key to `{name}` and the system
    key to `trinity-system`; this admits exactly those two keys and a person (a
    session or the person's own `user` key, never a loopback). Every other
    principal gets 403: a connector, ops or portal-delegate key, an unknown
    scope, and a principal with no `mcp_scope` at all, read through a sentinel
    so an absent attribute is never the session value.
    """
    scope = getattr(current_user, "mcp_scope", _SCOPE_ABSENT)
    acts_as_agent = agent_principal_name(current_user) is not None
    if scope == "agent" and acts_as_agent:
        return
    if scope == "system" and not acts_as_agent:
        return
    if is_person_principal(current_user) and not getattr(
        current_user, "vouched_source_agent", None
    ):
        return
    raise HTTPException(status_code=403, detail=_EMITTER_REQUIRED)


@router.post("/agents/{name}/emit-event", response_model=AgentEvent, status_code=201)
async def emit_event_for_agent(
    name: AuthorizedAgent,
    data: EmitEventRequest,
    current_user: User = Depends(get_current_user),
):
    """
    Emit an event on behalf of a specific agent.

    Alternative to POST /api/events for cases where the source agent
    needs to be explicitly specified (e.g., admin triggering events).

    Self-gated (trinity-enterprise#719): the event records `{name}` as its
    source, and each subscriber's delivery is authorised against that recorded
    source (trinity-enterprise#739), so an agent key emits only as its own agent
    and the system key only as `trinity-system`. A person may emit for an agent
    they own (ent#926). Every other principal is refused.
    """
    assert_own_agent(current_user, name, detail=_OWN_EMIT)
    _assert_may_emit_for_agent(current_user)
    # ent#926: owner tier for PEOPLE. Deliveries run as the platform (admin
    # JWT), so a person the agent is merely shared with must not fire them in its
    # name. An agent key in a restricted turn is refused by the standing-work fence.
    if is_person_principal(current_user):
        assert_agent_owner(current_user, name, detail="Only the agent's owner can emit events in its name")

    # Validate event_type format
    if not re.match(r"^[a-zA-Z0-9_]+(\.[a-zA-Z0-9_]+)*$", data.event_type):
        raise HTTPException(
            status_code=400,
            detail="event_type must be a dot-separated identifier",
        )

    # #1578: agents may not emit into the backend-reserved completion namespace.
    _reject_reserved_emit(data.event_type)

    matching_subs = db.find_matching_event_subscriptions(name, data.event_type)
    # #2973: the depth is the EMITTING principal's. An agent key names only its
    # own agent here and the system key only `trinity-system` (the gates above);
    # a person's emit is a root.
    chain_depth = await _emit_chain_depth(
        current_user, matching_subs, f"/api/agents/{name}/emit-event"
    )

    event = db.create_agent_event(
        source_agent=name,
        event_type=data.event_type,
        payload=data.payload,
        subscriptions_triggered=len(matching_subs),
    )

    logger.info(
        f"[EVT-001] Event emitted for {name}: {data.event_type} "
        f"({len(matching_subs)} subscriptions matched)"
    )

    for sub in matching_subs:
        asyncio.create_task(
            event_dispatch_service.trigger_subscription(
                sub,
                event,
                # ent#614: this endpoint is `AuthorizedAgent`-gated — READ access,
                # not ownership — so for a person `name` is a value a human
                # accessor CHOSE (an agent key is held to its own agent by the
                # self-gate above). The event row still records it, but the
                # loopback must not certify it: a vouched claim would hand the
                # subscriber's execution
                # `triggered_by='agent'`, an `actor_type='agent'` SEC-001 row and
                # an AGENT_COLLABORATION edge on `name` — the exact primitive
                # this issue removes, re-minted one level up and now signed by
                # the backend. Vouch only when the emitter IS the agent.
                agent_originated=current_user.agent_name == name,
                chain_depth=chain_depth,
            )
        )

    await _broadcast_event(event, len(matching_subs))

    return event


# ============================================================================
# Event History Endpoints
# ============================================================================

@router.get("/agents/{name}/events", response_model=AgentEventList)
async def list_agent_events(
    name: AuthorizedAgent,
    event_type: Optional[str] = Query(None, description="Filter by event type"),
    limit: int = Query(50, ge=1, le=500),
):
    """List events emitted by a specific agent."""
    events = db.list_agent_events(source_agent=name, event_type=event_type, limit=limit)
    return AgentEventList(count=len(events), events=events)


@router.get("/events", response_model=AgentEventList)
async def list_all_events(
    source_agent: Optional[str] = Query(None, description="Filter by source agent"),
    event_type: Optional[str] = Query(None, description="Filter by event type"),
    limit: int = Query(50, ge=1, le=500),
    current_user: User = Depends(get_current_user),
):
    """List events the caller can access, with optional filters.

    Scoped to the caller's accessible agents (trinity-enterprise#713): admins
    are unrestricted; everyone else sees only events whose ``source_agent`` is
    in their accessible roster (``db.get_accessible_agent_names``, the same
    roster the ``/ws`` and ``/ws/events`` sockets filter ``agent_event`` with).
    The roster is applied in SQL, so ``limit`` counts accessible events only.
    A ``source_agent`` outside the caller's access returns one uniform 403.
    """
    # No email -> empty roster, never a lookup keyed on "" (same as /ws).
    # An agent key carries its owner's role and email, so it reads its reach in
    # place of either branch (trinity-enterprise#872).
    reach = principal_reach(current_user)
    if reach is not None:
        roster = sorted(reach)
    elif current_user.role == "admin":
        roster = None
    elif current_user.email:
        roster = db.get_accessible_agent_names(current_user.email, is_admin=False)
    else:
        roster = []
    if source_agent:
        assert_agent_access(current_user, source_agent)
        if roster is not None and source_agent not in roster:
            raise HTTPException(status_code=403, detail="Access denied")
    events = db.list_agent_events(
        source_agent=source_agent,
        event_type=event_type,
        limit=limit,
        agent_names=roster,
    )
    return AgentEventList(count=len(events), events=events)
