"""
Redis Streams event bus for WebSocket delivery (RELIABILITY-003 / #306).

Replaces the in-process ``ConnectionManager.broadcast()`` + ``except: pass`` pattern
with a durable event log. Provides reconnect replay via per-client ``last-event-id``
and graceful degradation when Redis is unavailable.

Design
------
* Producers call ``event_bus.publish(event, scope=...)`` which XADDs to
  ``trinity:events`` with an approximate MAXLEN trim.
* A single ``StreamDispatcher`` coroutine per backend process reads the stream
  with ``XREAD BLOCK`` and fans out in-memory to registered WebSocket clients.
* Each client has a bounded ``asyncio.Queue(256)``. If the queue is full the
  dispatcher drops and schedules a ``resync_required`` message — slow clients
  never block others.
* After 3 consecutive send failures a client is evicted and its socket is closed.
* Reconnect flow: client supplies ``?last-event-id=<id>``; the dispatcher runs
  a one-shot ``XRANGE`` catchup, then joins the live fan-out. If the requested
  id is older than the stream's earliest entry (trimmed) the client receives
  ``{"type": "resync_required"}`` and must fetch current state via REST.

Scope discipline (#306)
-----------------------
This module is the WebSocket delivery layer. Agent-push completion, heartbeat
push, and capacity consolidation (#307 / #428 / #429) will reuse the same
stream primitive in later sprints — see
``docs/archive/plans/ORCHESTRATION_RELIABILITY_2026-04.md``.
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

try:
    import redis.asyncio as aioredis
except Exception:  # pragma: no cover — redis is a hard dependency
    aioredis = None

from config import REDIS_URL

logger = logging.getLogger(__name__)

STREAM_KEY = "trinity:events"
STREAM_MAXLEN = int(os.getenv("REDIS_STREAM_MAXLEN", "10000"))
CLIENT_QUEUE_MAXSIZE = 256
EVICT_AFTER_FAILURES = 3
REPLAY_GAP_LIMIT = 5000  # reject replays larger than this; force resync
EID_PATTERN = re.compile(r"^\d+-\d+$")

SCOPE_ALL = "all"
SCOPE_SCOPED = "scoped"
# trinity-enterprise#863: a control event between workers, never a client
# event. ``_fanout`` hands it to the injected control handler and delivers it to
# no one; ``_event_is_visible`` has no branch for it, so no slot and no replay
# can ever see it.
SCOPE_CONTROL = "control"

# trinity-enterprise#863: how often each worker re-reads every non-admin roster
# it holds, on top of the reads an access-changing event triggers. A code
# constant, not an env setting: it bounds how far a live roster can lag the
# database, and nothing about a deployment makes a different bound right.
ROSTER_REREAD_INTERVAL_S = 60.0

# In-memory fallback used when Redis is unavailable at publish time.
# Capped to avoid unbounded growth in degraded mode.
_FALLBACK_BUFFER_MAX = 1024


def _deserialize(fields: Dict[str, str]) -> Dict[str, Any]:
    raw = fields.get("data") if isinstance(fields, dict) else None
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {"raw": raw}
    # `publish` stores a JSON object. Any other JSON value is not an event and
    # nothing of it is delivered, so the cut and the filters always read a dict.
    return value if isinstance(value, dict) else {}


@dataclass
class _ClientSlot:
    """Per-WebSocket state held by the dispatcher."""

    ws: Any
    scope: str                       # SCOPE_ALL or SCOPE_SCOPED
    send_func: Callable              # async fn(dict) that serializes appropriately
    is_admin: bool = False
    accessible_agents: Set[str] = field(default_factory=set)
    # ent#467: the identity a SCOPE_ALL slot is filtered as. Empty for the
    # legacy direct-construction path in tests and for admins (never filtered).
    email: str = ""
    # trinity-enterprise#837: the event kinds a SCOPE_ALL slot may receive.
    # None = every kind (operators, admins, direct construction); a set = only
    # those, for a Workspace-only account (`ws_identity_service`).
    allowed_types: Optional[FrozenSet[str]] = None
    # ...and the fields each delivered event is cut to (None = the whole payload).
    allowed_fields: Optional[FrozenSet[str]] = None
    refreshing: bool = False
    # trinity-enterprise#863: a roster read was asked for while one was already
    # in flight. That read may have started before the change, so another one
    # follows it.
    refresh_again: bool = False
    # trinity-enterprise#872/#863: a non-admin /ws/events slot re-reads its
    # roster through this zero-arg callable (injected by main.py, like the
    # email resolver): its key's owner, re-read on every call. None = the slot
    # is refreshed by email (a /ws slot) or not at all (admins).
    roster_resolver: Optional[Callable[[], Iterable[str]]] = None
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=CLIENT_QUEUE_MAXSIZE))
    last_delivered_id: str = "0-0"
    failure_count: int = 0
    consumer_task: Optional[asyncio.Task] = None
    resync_pending: bool = False


# ---------------------------------------------------------------------------
# Agent identity carried by a payload (ent#467)
# ---------------------------------------------------------------------------
#
# ``/ws`` was SCOPE_ALL and unfiltered: every ``agent_activity``,
# ``agent_created``, ``operator_queue_*`` and ``agent_shared`` event reached
# EVERY authenticated client, carrying agent names, execution ids and — for
# the sharing events — another user's email. A ``role=user`` with one shared
# agent could mint a ``/ws`` ticket and read the whole instance's fleet
# activity. ``/ws/events`` already scoped by ``accessible_agents``; ``/ws``
# did not.
#
# The filter needs to know which agents an event is ABOUT, and the 36 live
# ``manager.broadcast`` call sites do not agree on where that name lives:
# ``agent_activity`` puts it at the top level, ``agent_created`` under
# ``data.name``, ``operator_queue_new`` under ``data.agent_name``,
# ``agent_collaboration`` under two keys at once. So identity is *derived*
# here, once, from a named vocabulary — never re-guessed per call site.
#
# Two deliberate properties:
#
#   * The vocabulary is deliberately NARROW per container. ``details`` reads
#     only the two collaboration keys, because activity ``details`` is
#     free-form and a ``details["name"]`` holding a TOOL name would match no
#     accessible agent and silently hide the event from the agent's own owner
#     — over-filtering is this change's way of breaking a working UI.
#   * A payload naming NO agent (``notifications_cleared`` for a fleet-wide
#     clear, ``resync_required``, the room triggers) stays fleet-visible. That
#     is fail-OPEN, and it is the reason `tests/unit/test_ent467_ws_agent_scope.py`
#     enumerates every live `/ws` broadcast payload: the guard, not the
#     extractor, is what stops a new event shape from leaking silently.
#
# The residual is the mirror case — a future payload whose top-level ``name``
# means something other than an agent would be read as one and OVER-filter,
# hiding the event. That is deliberately the direction left uncovered: an
# event that stops arriving is noticed, an event that reaches a stranger is
# not. Add such a key to the payload under a name outside this vocabulary.
_PAYLOAD_AGENT_KEYS = ("agent_name", "agent", "name", "source_agent", "target_agent")
_DATA_AGENT_KEYS = ("agent_name", "name", "source_agent", "target_agent", "old_name", "new_name")
_DETAILS_AGENT_KEYS = ("source_agent", "target_agent")

# Events that CHANGE who can see what. Observed on the wire by the dispatcher
# rather than pushed from the routers: every worker reads the same Redis
# stream, so one publish invalidates the cached roster on all of them with no
# call-site edits and no cross-worker plumbing (ent#467).
_ACCESS_CHANGING_EVENTS = frozenset({
    "agent_created", "agent_deleted", "agent_shared", "agent_unshared", "agent_renamed",
})


def agent_names_in_payload(payload: Any) -> frozenset:
    """Every agent name a ``/ws`` payload names, as a set.

    A set rather than the single name ``publish()`` infers, because
    ``agent_collaboration`` names two agents and ``agent_renamed`` names the
    old and the new one. The visibility rule below requires the WHOLE set to
    be accessible, so a collaboration between an agent you own and one you
    cannot see is withheld — the conservative direction, since the value being
    protected is the other agent's existence."""
    if not isinstance(payload, dict):
        return frozenset()
    names = set()
    for container, keys in (
        (payload, _PAYLOAD_AGENT_KEYS),
        (payload.get("data"), _DATA_AGENT_KEYS),
        (payload.get("details"), _DETAILS_AGENT_KEYS),
    ):
        if not isinstance(container, dict):
            continue
        for key in keys:
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                names.add(value.strip())
    return frozenset(names)


def event_kind_of(payload: Any) -> Optional[str]:
    """The name a ``/ws`` client dispatches on: ``type``, else the lifecycle
    ``event`` key (``agent_created``, ``agent_shared``, …). ``None`` when the
    payload carries neither as a non-empty string (trinity-enterprise#837)."""
    if not isinstance(payload, dict):
        return None
    for key in ("type", "event"):
        value = payload.get(key)
        if isinstance(value, str) and value:
            return value
    return None


# ---------------------------------------------------------------------------
# Events are triggers (trinity-enterprise#1856)
# ---------------------------------------------------------------------------
#
# Both streams deliver an ``agent_activity`` event to every connection that may
# see the agent: not narrowed by who started the turn. The event used to carry
# the turn itself: the first characters of the prompt (``details.message_preview``,
# and again inside ``action``), of a task's answer (``details.response_preview``),
# the run's error text, its cost and its context size. A person the agent is only
# shared with, their own key, and an agent whose owner is only shared on the
# target read there what the HTTP routes refuse them (the viewer tier, ``#875``).
#
# So the event says THAT something happened and to which execution, and a
# listener reads the rest through the HTTP routes, which apply the tier. This is
# the rule the report broadcast follows (#918), stated once as an allowlist: a
# field a producer adds later is cut until it is named here.
#
# Two more events sent what a route refuses, with no reader for it:
# ``watchdog_recovery`` carried the run's error text (``reason``), and
# ``agent_shared`` / ``agent_unshared`` carried the other person's email, which
# the share list gives the owner only. They are cut here the same way.
#
# ``thin_event`` runs where any event enters the stream (``publish``) and on both
# ways out (``_fanout``, ``_catchup``). The way in keeps the text out of Redis.
# The ways out cover what the way in never saw: an entry stored before this
# change, and one written by a worker that is not upgraded yet.
_ACTIVITY_EVENT_KEYS = (
    "type", "agent_name", "activity_id", "activity_type", "activity_state", "timestamp",
)
# The identifiers a listener needs to refetch, to draw the caller's arrow, and to
# tell a scheduled run from a chat. ``source_agent`` / ``target_agent`` are also
# what ``agent_names_in_payload`` reads to decide who may receive the event.
ACTIVITY_DETAIL_KEYS = (
    "execution_id", "related_execution_id", "source_agent", "target_agent", "triggered_by",
)
# Events kept to these keys, plus ``action`` when it is a word (below).
_WORD_ACTION_EVENT_KEYS = {
    "agent_collaboration": ("type", "source_agent", "target_agent", "timestamp"),
    "watchdog_recovery": ("type", "agent_name", "timestamp"),
}
# ``action`` on those two is a word the code chose (``chat``, ``parallel_task``,
# ``orphan_recovered``): lower-case letters and underscores. A sentence does not
# match, so text cannot ride in that field.
_ACTION_WORD = re.compile(r"[a-z_]{1,40}")

# The id of a run a public link started is not an identifier like the others.
# An open link has no visitor identity, so its own routes (status, live
# transcript, stop) answer for "the link plus the id of a public turn" with no
# sign-in: there the id is the visitor's key to the answer. Such a run's events
# say that it started and ended and do not carry the id; the owner reads the run
# from the agent's executions.
_ID_IS_A_KEY_FOR = frozenset({"public"})
_EXECUTION_ID_KEYS = ("execution_id", "related_execution_id")
# That rule reads the event's trigger, so the two ids go only on the activity
# types whose event names the trigger of the run it is about: the run's own
# activity (``chat_start``), the caller's arrow to it (``agent_collaboration``)
# and the agent's background task (``self_task``). An activity that records
# something done TO a run names the trigger of the one who did it: a stop
# (``execution_cancelled``) is recorded as ``user`` with the id of the stopped
# run, which may be a public link's. Every type not listed here sends neither
# id, whatever its trigger, and a type added later starts without them. On a
# listed type an event that names no trigger sends neither id: it may be about a
# public link's run and have lost the word that says so. Add a
# type only after reading each of its producers (the census in
# ``tests/unit/test_ent1856_event_stream_no_turn_text.py``).
_ID_ACTIVITY_TYPES = frozenset({"chat_start", "agent_collaboration", "self_task"})
# Kept to the agent's name: who an agent was shared with is the owner's to read.
_SHARE_EVENTS = frozenset({"agent_shared", "agent_unshared"})
_SHARE_DATA_KEYS = ("name", "agent_name")

_STARTED_ACTION_LABELS = {
    "chat_start": "Processing chat",
    "chat_end": "Chat completed",
    "tool_call": "Executing tool",
    "schedule_start": "Running scheduled task",
    "schedule_end": "Schedule completed",
    "agent_collaboration": "Agent collaboration",
    "self_task": "Background task",
}


def activity_action_label(activity_type: Any, activity_state: Any) -> str:
    """The ``action`` line of an ``agent_activity`` event: made from the type and
    the state, never from the turn."""
    kind = getattr(activity_type, "value", activity_type)  # an enum member, or its value
    if not isinstance(kind, str):
        kind = "activity"
    if getattr(activity_state, "value", activity_state) == "started":
        return _STARTED_ACTION_LABELS.get(kind, f"Activity: {kind}")
    return f"Completed: {kind}"


def thin_event(payload: Any) -> Any:
    """``payload`` as a client may receive it. The events named above are cut to
    their identifiers; every other payload is returned as it is. Returns a new
    dict, and cutting twice changes nothing."""
    kind = event_kind_of(payload)
    if kind == "agent_activity":
        thin = {key: payload[key] for key in _ACTIVITY_EVENT_KEYS if key in payload}
        thin["action"] = activity_action_label(
            payload.get("activity_type"), payload.get("activity_state"))
        details = payload.get("details")
        thin["details"] = (
            {key: details[key] for key in ACTIVITY_DETAIL_KEYS if key in details}
            if isinstance(details, dict) else {}
        )
        activity_type = payload.get("activity_type")  # a string, or the str-enum member
        trigger = thin["details"].get("triggered_by")
        ids_may_go = (
            isinstance(activity_type, str) and activity_type in _ID_ACTIVITY_TYPES
            and isinstance(trigger, str) and trigger != ""
            and trigger not in _ID_IS_A_KEY_FOR
        )
        if not ids_may_go:
            for key in _EXECUTION_ID_KEYS:
                thin["details"].pop(key, None)
    elif kind in _WORD_ACTION_EVENT_KEYS:
        thin = {key: payload[key] for key in _WORD_ACTION_EVENT_KEYS[kind] if key in payload}
        action = payload.get("action")
        if isinstance(action, str) and _ACTION_WORD.fullmatch(action):
            thin["action"] = action
    elif kind in _SHARE_EVENTS:
        thin = {key: payload[key] for key in ("event", "type") if key in payload}
        data = payload.get("data")
        thin["data"] = (
            {key: data[key] for key in _SHARE_DATA_KEYS if key in data}
            if isinstance(data, dict) else {}
        )
    else:
        return payload
    if "_eid" in payload:  # the replay cursor, set by the dispatcher
        thin["_eid"] = payload["_eid"]
    return thin


def _payload_for(slot: _ClientSlot, payload: dict) -> dict:
    """The payload as this slot receives it: whole, or cut to its
    ``allowed_fields`` plus ``_eid``, the replay cursor (trinity-enterprise#837)."""
    if slot.allowed_fields is None:
        return payload
    projected = {key: payload[key] for key in slot.allowed_fields if key in payload}
    if "_eid" in payload:
        projected["_eid"] = payload["_eid"]
    return projected


def _event_is_visible(
    slot: _ClientSlot,
    event_scope: str,
    agent_name: Optional[str],
    agent_names: Optional[frozenset] = None,
    event_kind: Optional[str] = None,
) -> bool:
    """Apply the scope/filter contract that replaces FilteredWebSocketManager.

    ``scope=SCOPE_SCOPED`` events reach admin /ws/events listeners and
    non-admins with access to the named agent — unchanged, and deliberately
    still keyed on the single envelope ``agent_name`` that ``publish()``
    infers, because ent#467 is a ``/ws`` fix and widening ``/ws/events``'
    inference in the same change would alter which events that surface
    delivers.

    ``scope=SCOPE_ALL`` events reach every ``/ws`` client that may see every
    agent the event names (ent#467). ``agent_names`` is derived from the
    payload by the caller — passing ``None`` means "no identity was derived",
    which is the pre-ent#467 fleet-visible behaviour and is what keeps a
    non-agent event (and every existing direct-construction test) working.
    Admins short-circuit BEFORE the set is consulted: their roster is a
    connect-time snapshot, so filtering them would blind an admin to any agent
    created after they opened the page.

    A slot with ``allowed_types`` (a Workspace-only account, #837) also needs
    ``event_kind`` in that set. It is checked before the admin and agent
    rules on the SCOPE_ALL branch, so it only ever narrows: a kind it allows
    still has to pass the agent rule below, and a payload with no kind is
    withheld."""
    if slot.scope == SCOPE_ALL:
        if event_scope != SCOPE_ALL:
            return False
        if slot.allowed_types is not None and event_kind not in slot.allowed_types:
            return False
        if slot.is_admin:
            return True
        if not agent_names:
            return True
        return agent_names <= slot.accessible_agents
    # slot.scope == SCOPE_SCOPED
    if event_scope != SCOPE_SCOPED:
        return False
    if slot.is_admin:
        return True
    if not agent_name:
        return False
    return agent_name in slot.accessible_agents


class EventBus:
    """Publisher side of the stream.

    One instance per backend process. ``publish`` is fire-and-forget: it enqueues
    to an internal ``asyncio.Queue`` and a background writer drains to Redis, so
    callers never block on Redis latency and a Redis flap doesn't stall broadcast
    sites like chat/activity."""

    def __init__(self) -> None:
        self._outbound: asyncio.Queue = asyncio.Queue(maxsize=10_000)
        self._fallback: List[Dict[str, Any]] = []
        self._writer_task: Optional[asyncio.Task] = None
        self._redis: Optional["aioredis.Redis"] = None
        self._ready = False
        # Soak-period counters (#306). Monotonic, reset on process restart.
        self._started_at: float = time.time()
        self.events_published: int = 0
        self.publish_failures: int = 0
        self.outbound_overflow: int = 0

    async def start(self) -> None:
        if self._writer_task is not None:
            return
        self._writer_task = asyncio.create_task(self._writer_loop(), name="event_bus_writer")

    async def stop(self, drain_timeout: float = 2.0) -> None:
        """Drain pending publishes, then close Redis. Called from lifespan shutdown."""
        if self._writer_task:
            try:
                await asyncio.wait_for(self._outbound.join(), timeout=drain_timeout)
            except asyncio.TimeoutError:
                logger.warning("event_bus: drain timeout after %.1fs; %d events may be lost",
                               drain_timeout, self._outbound.qsize())
            self._writer_task.cancel()
            try:
                await self._writer_task
            except (asyncio.CancelledError, Exception):
                pass
            self._writer_task = None
        if self._redis is not None:
            try:
                await self._redis.aclose()
            except Exception:
                pass
            self._redis = None

    async def publish(
        self,
        event: Any,
        scope: str = SCOPE_ALL,
        agent_name: Optional[str] = None,
    ) -> None:
        """Publish an event. Non-blocking; drops oldest on overflow.

        ``event`` may be a dict or a JSON-encoded string (for the legacy
        ``ConnectionManager.broadcast(str)`` call sites). ``scope`` and
        ``agent_name`` are stored alongside the event payload so consumers can
        filter without inspecting the payload."""
        if isinstance(event, str):
            try:
                payload = json.loads(event)
            except (json.JSONDecodeError, TypeError):
                payload = {"raw": event}
        else:
            payload = event

        if not isinstance(payload, dict):
            payload = {"value": payload}

        # trinity-enterprise#1856: a turn event enters the stream as a trigger.
        # A control event is for the workers, never for a client: it passes whole.
        if scope != SCOPE_CONTROL:
            payload = thin_event(payload)

        # Infer agent_name from payload if not provided — matches the legacy
        # FilteredWebSocketManager heuristic.
        if scope == SCOPE_SCOPED and agent_name is None:
            details = payload.get("details") if isinstance(payload.get("details"), dict) else {}
            agent_name = (
                payload.get("agent_name")
                or payload.get("agent")
                or payload.get("name")
                or payload.get("source_agent")
                or details.get("source_agent")
                or details.get("target_agent")
            )

        envelope = {"payload": payload, "scope": scope, "agent_name": agent_name or ""}

        try:
            self._outbound.put_nowait(envelope)
        except asyncio.QueueFull:
            # Evict oldest to make room (favour liveness over completeness under storm).
            try:
                _ = self._outbound.get_nowait()
                self._outbound.task_done()
            except asyncio.QueueEmpty:
                pass
            try:
                self._outbound.put_nowait(envelope)
            except asyncio.QueueFull:
                self.outbound_overflow += 1
                logger.warning("event_bus: outbound queue full, dropping event")

    async def _writer_loop(self) -> None:
        backoff = 1.0
        while True:
            try:
                envelope = await self._outbound.get()
                try:
                    await self._xadd(envelope)
                    backoff = 1.0  # reset on success
                finally:
                    self._outbound.task_done()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("event_bus: writer error: %s; backoff=%.1fs", e, backoff)
                await asyncio.sleep(min(backoff, 30.0))
                backoff = min(backoff * 2.0, 30.0)

    async def _get_redis(self) -> Optional["aioredis.Redis"]:
        if self._redis is not None:
            return self._redis
        if aioredis is None:
            return None
        try:
            self._redis = aioredis.from_url(REDIS_URL, decode_responses=True)
            await self._redis.ping()
            self._ready = True
            return self._redis
        except Exception as e:
            logger.warning("event_bus: Redis unavailable (%s); publish will degrade", e)
            self._redis = None
            return None

    def stats(self) -> Dict[str, Any]:
        """Snapshot of publisher-side counters for the #306 soak dashboard."""
        return {
            "uptime_seconds": int(time.time() - self._started_at),
            "events_published": self.events_published,
            "publish_failures": self.publish_failures,
            "outbound_overflow": self.outbound_overflow,
            "outbound_queue_depth": self._outbound.qsize(),
            "fallback_buffer_depth": len(self._fallback),
            "redis_ready": self._ready,
        }

    async def _xadd(self, envelope: Dict[str, Any]) -> None:
        redis = await self._get_redis()
        if redis is None:
            # Keep a small rolling buffer so very early events survive a brief
            # Redis outage; drop silently when saturated.
            if len(self._fallback) < _FALLBACK_BUFFER_MAX:
                self._fallback.append(envelope)
            return

        fields = {
            "payload": json.dumps(envelope["payload"]),
            "scope": envelope["scope"],
            "agent_name": envelope["agent_name"] or "",
        }
        try:
            await redis.xadd(STREAM_KEY, fields, maxlen=STREAM_MAXLEN, approximate=True)
            self.events_published += 1
        except Exception as e:
            # Force reconnect on next call.
            self.publish_failures += 1
            logger.warning("event_bus: XADD failed: %s", e)
            try:
                await redis.aclose()
            except Exception:
                pass
            self._redis = None
            raise


class StreamDispatcher:
    """Consumer side of the stream.

    Maintains a ``clients`` map and runs a single ``XREAD BLOCK`` loop per
    backend process. Events are put_nowait'd into each client's bounded queue;
    each client has a consumer task that dequeues and sends.
    """

    def __init__(self) -> None:
        self._clients: Dict[str, _ClientSlot] = {}
        self._reader_task: Optional[asyncio.Task] = None
        # ent#467: injected ``(email) -> List[str]``; strong refs so a roster
        # refresh cannot be garbage-collected mid-flight.
        self._accessible_resolver: Optional[Callable] = None
        # trinity-enterprise#863: injected ``(payload) -> None`` for SCOPE_CONTROL.
        self._control_handler: Optional[Callable[[Dict[str, Any]], None]] = None
        self._refresh_tasks: Set[asyncio.Task] = set()
        self._roster_task: Optional[asyncio.Task] = None
        self._redis: Optional["aioredis.Redis"] = None
        self._last_stream_id: str = "$"   # start at live tip on boot
        self._lock = asyncio.Lock()
        self._shutting_down = False
        # Soak-period counters (#306). Monotonic, reset on process restart.
        self._started_at: float = time.time()
        self.events_delivered: int = 0
        self.send_failures: int = 0
        self.drops_queue_full: int = 0
        self.clients_evicted: int = 0
        self.resyncs_sent: int = 0

    async def start(self) -> None:
        if self._reader_task is not None:
            return
        self._reader_task = asyncio.create_task(self._supervised_reader(), name="stream_dispatcher")
        self._roster_task = asyncio.create_task(
            self._reread_rosters_periodically(), name="stream_dispatcher_rosters")

    async def stop(self) -> None:
        self._shutting_down = True
        for slot in list(self._clients.values()):
            if slot.consumer_task:
                slot.consumer_task.cancel()
        if self._roster_task:
            self._roster_task.cancel()
            await asyncio.gather(self._roster_task, return_exceptions=True)
            self._roster_task = None
        if self._reader_task:
            self._reader_task.cancel()
            try:
                await self._reader_task
            except (asyncio.CancelledError, Exception):
                pass
            self._reader_task = None
        if self._redis is not None:
            try:
                await self._redis.aclose()
            except Exception:
                pass
            self._redis = None

    async def register(
        self,
        ws: Any,
        scope: str,
        send_func: Callable,
        *,
        is_admin: bool = False,
        accessible_agents: Optional[List[str]] = None,
        email: str = "",
        allowed_types: Optional[Iterable[str]] = None,
        allowed_fields: Optional[Iterable[str]] = None,
        last_event_id: Optional[str] = None,
        roster_resolver: Optional[Callable[[], Iterable[str]]] = None,
    ) -> str:
        """Register a WebSocket client. Returns the client_id used for lookups.

        If ``last_event_id`` is provided and valid, a catch-up XRANGE is queued
        before the live fan-out begins. On failure (malformed id, huge gap, or
        trim race) a ``resync_required`` event is queued and the client resumes
        from the live tip."""
        slot = _ClientSlot(
            ws=ws,
            scope=scope,
            send_func=send_func,
            is_admin=is_admin,
            accessible_agents=set(accessible_agents or []),
            email=email or "",
            allowed_types=frozenset(allowed_types) if allowed_types is not None else None,
            allowed_fields=frozenset(allowed_fields) if allowed_fields is not None else None,
            roster_resolver=roster_resolver,
        )
        client_id = str(uuid.uuid4())
        slot.consumer_task = asyncio.create_task(
            self._client_consumer(client_id, slot), name=f"ws_consumer_{client_id[:8]}"
        )

        # Snapshot the reader's position BEFORE adding the client to _clients
        # so catchup's upper bound can't overlap with live fan-out. Without this
        # snapshot, ``_catchup`` calling ``XRANGE max="+"`` concurrently with
        # ``_fanout`` could double-deliver events (see #306 review C1).
        catchup_max = self._last_stream_id if self._last_stream_id != "$" else None

        self._clients[client_id] = slot

        if last_event_id:
            asyncio.create_task(
                self._catchup(client_id, slot, last_event_id, catchup_max)
            )

        return client_id

    def unregister(self, client_id: str) -> None:
        slot = self._clients.pop(client_id, None)
        if slot and slot.consumer_task:
            slot.consumer_task.cancel()

    def update_accessible_agents(self, client_id: str, accessible_agents: List[str]) -> None:
        slot = self._clients.get(client_id)
        if slot:
            slot.accessible_agents = set(accessible_agents)
            # A read already in flight may predate this roster; it must not
            # have the last word (trinity-enterprise#863).
            if slot.refreshing:
                slot.refresh_again = True

    def set_accessible_resolver(self, resolver: Optional[Callable]) -> None:
        """Inject ``(email) -> List[str]`` used to refresh a slot's roster.

        Injected from ``main.py`` rather than imported: this module's only
        import today is ``config``, and reaching into ``database`` from the
        delivery layer would invert the router → service → db direction
        (Invariant #1). No resolver ⇒ ``/ws`` rosters are not re-read; a
        ``/ws/events`` slot reads through its own ``roster_resolver``."""
        self._accessible_resolver = resolver

    def set_control_handler(self, handler: Optional[Callable[[Dict[str, Any]], None]]) -> None:
        """Inject the synchronous handler for ``SCOPE_CONTROL`` entries
        (trinity-enterprise#863: ``live_connections.handle_control``), wired
        from ``main.py`` like the roster resolver. It runs on the reader loop,
        so it must only queue work. No handler: a control entry is dropped,
        and it still reaches no client."""
        self._control_handler = handler

    def _maybe_invalidate_rosters(self, payload: Any) -> None:
        """Re-read non-admin rosters after an accessibility change.

        Event-triggered: at steady state this costs nothing, and the events
        that change accessibility (create / delete / share / unshare / rename)
        are rare. Each read runs as its own task, so the reader loop never
        waits on the database. The same rosters are also re-read about once a
        minute by ``_reread_rosters_periodically`` (trinity-enterprise#863), so
        a live roster follows the database within about that interval while
        the database is readable."""
        if not isinstance(payload, dict):
            return
        event = payload.get("event") or payload.get("type")
        if event not in _ACCESS_CHANGING_EVENTS:
            return
        for slots, read in self._claim_roster_reads():
            self._spawn_refresh(slots, read)

    @staticmethod
    def _claim_slot(slot: _ClientSlot) -> bool:
        """Mark ``slot`` as being read. A slot whose read is already in flight is
        not claimed: it is marked to read again when that read ends, because the
        in-flight read may have started before the change that asked for this
        one (trinity-enterprise#863)."""
        if slot.refreshing:
            slot.refresh_again = True
            return False
        slot.refreshing = True
        return True

    def _claim_roster_reads(
        self, *, claim: bool = True
    ) -> List[Tuple[List[_ClientSlot], Callable[[], Iterable[str]]]]:
        """Every non-admin roster this worker holds, as ``(slots, zero-arg read)``.

        A slot with its own ``roster_resolver`` (every non-admin ``/ws/events``
        key) is read alone. ``/ws`` slots are grouped by EMAIL, not by slot:
        several browser tabs are several slots with one roster, and an
        agent-create would otherwise fire one DB read per tab. Admins are never
        filtered, so their roster is never read.

        Every returned slot is claimed (``_claim_slot``), so a slot whose read
        is already in flight is not returned. With ``claim=False`` nothing is
        marked and every such slot is returned: the caller claims each group
        just before it reads it."""
        take = self._claim_slot if claim else (lambda _slot: True)

        reads: List[Tuple[List[_ClientSlot], Callable[[], Iterable[str]]]] = []
        for slot in list(self._clients.values()):
            if slot.roster_resolver is None or slot.is_admin:
                continue
            if take(slot):
                reads.append(([slot], slot.roster_resolver))
        resolver = getattr(self, "_accessible_resolver", None)
        if resolver is None:
            return reads
        by_email: Dict[str, List[_ClientSlot]] = {}
        for slot in list(self._clients.values()):
            if slot.scope != SCOPE_ALL or slot.is_admin or not slot.email:
                continue
            if slot.roster_resolver is not None:
                continue  # read above, through its own resolver
            if take(slot):
                by_email.setdefault(slot.email, []).append(slot)
        for email, slots in by_email.items():
            reads.append((slots, functools.partial(resolver, email)))
        return reads

    def _spawn_refresh(self, slots: List[_ClientSlot], read: Callable[[], Iterable[str]]) -> None:
        # Strong refs, so a roster read cannot be garbage-collected mid-flight.
        task = asyncio.create_task(self._refresh_slots(slots, read))
        self._refresh_tasks.add(task)
        task.add_done_callback(self._refresh_tasks.discard)

    async def _refresh_slots(
        self, slots: List[_ClientSlot], read: Callable[[], Iterable[str]]
    ) -> None:
        """Re-resolve one roster off the event loop, onto every slot sharing it.

        ``read`` is a synchronous SQLAlchemy read; calling it inline would
        block the single reader loop for every connected client. A failure
        leaves the previous roster in place until the next read replaces it.
        A slot marked to read again while this read was in flight is read once
        more, unless it has disconnected or the dispatcher is stopping, and this
        read's result is not applied to it: the read may predate the change
        that asked for the next one, or the list a ``refresh`` command set."""
        try:
            names = await asyncio.to_thread(read)
            if isinstance(names, (list, tuple, set)):
                resolved = set(names)
                for slot in slots:
                    if not slot.refresh_again:
                        slot.accessible_agents = resolved
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — a refresh must never kill delivery
            logger.warning("stream_dispatcher: roster refresh failed for a client: %s", e)
        finally:
            live = {id(s) for s in self._clients.values()}
            again: List[_ClientSlot] = []
            for slot in slots:
                slot.refreshing = False
                if slot.refresh_again:
                    slot.refresh_again = False
                    if id(slot) in live and not self._shutting_down:
                        again.append(slot)
            if again:
                for slot in again:
                    slot.refreshing = True
                self._spawn_refresh(again, read)

    async def _reread_rosters_periodically(self) -> None:
        """Re-read every non-admin roster on this worker about once a minute
        (trinity-enterprise#863).

        It runs in every worker with no leader lease, by design: the slots it
        reads are this process's own. Its reads run one after another, so the
        loop itself holds at most one thread of the default executor at a time,
        and it reads nothing while no non-admin roster is held. Each group is
        claimed just before its own read, so a slot the cycle has not reached
        yet is still free for an access change's read, and a slot that has
        disconnected by then is skipped. A read that fails keeps
        the previous roster; any other error is logged and the loop carries on."""
        while not self._shutting_down:
            await asyncio.sleep(ROSTER_REREAD_INTERVAL_S)
            try:
                for slots, read in self._claim_roster_reads(claim=False):
                    live = {id(s) for s in self._clients.values()}
                    claimed = [
                        slot for slot in slots
                        if id(slot) in live and self._claim_slot(slot)
                    ]
                    if claimed:
                        await self._refresh_slots(claimed, read)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — the loop must outlive one bad cycle
                logger.exception("stream_dispatcher: periodic roster re-read failed")

    def client_count(self) -> int:
        return len(self._clients)

    # ------------------------------------------------------------------ reader

    async def _supervised_reader(self) -> None:
        """Restart the XREAD loop with exponential backoff on unexpected errors."""
        backoff = 1.0
        while not self._shutting_down:
            try:
                await self._reader_loop()
                # Normal exit shouldn't happen; treat as error.
                backoff = min(backoff * 2.0, 30.0)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("stream_dispatcher: reader crashed: %s; restart in %.1fs", e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2.0, 30.0)

    async def _reader_loop(self) -> None:
        redis = await self._get_redis()
        if redis is None:
            await asyncio.sleep(5.0)
            return

        while not self._shutting_down:
            try:
                response = await redis.xread(
                    {STREAM_KEY: self._last_stream_id}, block=5000, count=100
                )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("stream_dispatcher: xread error: %s", e)
                try:
                    await redis.aclose()
                except Exception:
                    pass
                self._redis = None
                raise  # let supervisor back off

            if not response:
                continue

            for _stream_name, entries in response:
                for entry_id, fields in entries:
                    self._last_stream_id = entry_id
                    await self._fanout(entry_id, fields)

    async def _fanout(self, entry_id: str, fields: Dict[str, str]) -> None:
        payload = _deserialize({"data": fields.get("payload", "")})
        scope = fields.get("scope", SCOPE_ALL)
        if scope == SCOPE_CONTROL:
            # trinity-enterprise#863: for this worker, never for a client.
            self._handle_control(payload)
            return
        # trinity-enterprise#1856: cut again on the way out. This worker did not
        # necessarily write the entry.
        payload = thin_event(payload)
        agent_name = fields.get("agent_name") or None
        # ent#467: derived ONCE per event, not per client — the walk is the
        # same for everyone and this loop is the hot path.
        agent_names = agent_names_in_payload(payload)
        event_kind = event_kind_of(payload)  # #837 — same: once per event

        # ent#467: an accessibility-changing event invalidates the cached
        # rosters BEFORE the filter runs on it, so a freshly-shared user's
        # very next event arrives instead of waiting for a reconnect. The
        # refresh itself is a background task — a synchronous DB read here
        # would stall the single reader loop for every connected client.
        self._maybe_invalidate_rosters(payload)

        # Inject stream id into the payload so frontend reconnect logic can
        # persist it. Additive — existing handlers ignore unknown fields.
        payload = dict(payload)
        payload["_eid"] = entry_id

        for client_id, slot in list(self._clients.items()):
            if not _event_is_visible(slot, scope, agent_name, agent_names, event_kind):
                continue
            try:
                slot.queue.put_nowait((entry_id, _payload_for(slot, payload)))
            except asyncio.QueueFull:
                # Slow client — drop and require resync.
                self.drops_queue_full += 1
                if not slot.resync_pending:
                    slot.resync_pending = True
                    logger.warning("stream_dispatcher: client %s queue full, marking resync",
                                   client_id[:8])
                    try:
                        slot.queue.put_nowait((entry_id, {"type": "resync_required",
                                                          "reason": "slow_consumer",
                                                          "_eid": entry_id}))
                        self.resyncs_sent += 1
                    except asyncio.QueueFull:
                        pass  # will be evicted by consumer on next failure

    def _handle_control(self, payload: Dict[str, Any]) -> None:
        handler = getattr(self, "_control_handler", None)
        if handler is None:
            return
        try:
            handler(payload)
        except Exception:  # noqa: BLE001 — one bad control event must not stop delivery
            logger.exception("stream_dispatcher: control handler failed")

    # ------------------------------------------------------------------ client

    async def _client_consumer(self, client_id: str, slot: _ClientSlot) -> None:
        """Drain this client's queue, handle send failures and eviction."""
        try:
            while True:
                entry_id, payload = await slot.queue.get()
                try:
                    await slot.send_func(payload)
                    slot.failure_count = 0
                    self.events_delivered += 1
                    # Monotonic guard (#306 review C1): even though catchup's
                    # range is capped to avoid overlap with live fan-out, keep
                    # this defensive check so any future ordering bug can't
                    # regress the client's cursor. Never advances backwards.
                    if payload.get("type") != "resync_required" and _id_greater_than(
                        entry_id, slot.last_delivered_id
                    ):
                        slot.last_delivered_id = entry_id
                    if payload.get("type") == "resync_required":
                        slot.resync_pending = False
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    slot.failure_count += 1
                    self.send_failures += 1
                    logger.info(
                        "stream_dispatcher: send failed for %s (%d/%d): %s",
                        client_id[:8], slot.failure_count, EVICT_AFTER_FAILURES, e,
                    )
                    if slot.failure_count >= EVICT_AFTER_FAILURES:
                        self.clients_evicted += 1
                        logger.warning("stream_dispatcher: evicting client %s after %d failures",
                                       client_id[:8], EVICT_AFTER_FAILURES)
                        try:
                            close = getattr(slot.ws, "close", None)
                            if close:
                                await close(code=1011, reason="broadcast failure eviction")
                        except Exception:
                            pass
                        self._clients.pop(client_id, None)
                        return
        except asyncio.CancelledError:
            pass

    async def _catchup(
        self,
        client_id: str,
        slot: _ClientSlot,
        last_event_id: str,
        catchup_max: Optional[str] = None,
    ) -> None:
        """One-shot replay from (last_event_id, catchup_max].

        ``catchup_max`` is the dispatcher's ``_last_stream_id`` at the moment
        the client was registered. Capping XRANGE at this point prevents
        overlap with live fan-out (see #306 review C1). Falls back to ``"+"``
        only when the reader hasn't read any events yet — in that case fan-out
        itself has delivered nothing, so no overlap is possible."""
        if not EID_PATTERN.match(last_event_id):
            await self._queue_resync(slot, "invalid_last_event_id")
            return

        redis = await self._get_redis()
        if redis is None:
            await self._queue_resync(slot, "redis_unavailable")
            return

        # Exclusive-start form ``(<id>`` avoids re-delivering last_event_id.
        # See https://redis.io/commands/xrange/
        start = f"({last_event_id}"
        end = catchup_max if catchup_max else "+"
        try:
            entries = await redis.xrange(STREAM_KEY, min=start, max=end, count=REPLAY_GAP_LIMIT + 1)
        except Exception as e:
            logger.warning("stream_dispatcher: xrange failed: %s", e)
            await self._queue_resync(slot, "replay_error")
            return

        if len(entries) > REPLAY_GAP_LIMIT:
            await self._queue_resync(slot, "gap_too_large")
            return

        # Check for trim race: if the stream's earliest id is > last_event_id the
        # cursor is stale and events were trimmed.
        if entries:
            # entries sorted ascending; the first id > last_event_id means some
            # entries between last_event_id and the first replayed one may have
            # been trimmed. Detect by comparing against the stream's oldest id.
            try:
                oldest = await redis.xrange(STREAM_KEY, min="-", max="+", count=1)
                if oldest:
                    oldest_id = oldest[0][0]
                    # last_event_id must be >= the oldest-minus-one; if the oldest
                    # id is numerically greater than last_event_id, history has
                    # been trimmed past the cursor.
                    if _id_greater_than(oldest_id, last_event_id):
                        await self._queue_resync(slot, "trimmed")
                        return
            except Exception:
                pass

        for entry_id, fields in entries:
            # trinity-enterprise#1856: replay reads history straight out of
            # Redis, and an entry stored before the cut at `publish` existed
            # still holds the turn's text.
            payload = thin_event(_deserialize({"data": fields.get("payload", "")}))
            scope = fields.get("scope", SCOPE_ALL)
            agent_name = fields.get("agent_name") or None
            # ent#467: replay applies the SAME filter as live fan-out. A
            # reconnect with `last-event-id` re-reads history straight out of
            # Redis, so a filter wired only into `_fanout` would hand the whole
            # unfiltered backlog to the client that asked for it.
            if not _event_is_visible(slot, scope, agent_name, agent_names_in_payload(payload),
                                     event_kind_of(payload)):
                continue
            payload = dict(payload)
            payload["_eid"] = entry_id
            try:
                slot.queue.put_nowait((entry_id, _payload_for(slot, payload)))
            except asyncio.QueueFull:
                await self._queue_resync(slot, "queue_overflow_during_catchup")
                return

    async def _queue_resync(self, slot: _ClientSlot, reason: str) -> None:
        slot.resync_pending = True
        try:
            slot.queue.put_nowait(("0-0", {"type": "resync_required", "reason": reason}))
            self.resyncs_sent += 1
        except asyncio.QueueFull:
            pass

    async def _get_redis(self) -> Optional["aioredis.Redis"]:
        if self._redis is not None:
            return self._redis
        if aioredis is None:
            return None
        try:
            self._redis = aioredis.from_url(REDIS_URL, decode_responses=True)
            await self._redis.ping()
            return self._redis
        except Exception as e:
            logger.warning("stream_dispatcher: Redis unavailable (%s)", e)
            self._redis = None
            return None

    def stats(self) -> Dict[str, Any]:
        """Snapshot of consumer-side counters for the #306 soak dashboard."""
        return {
            "uptime_seconds": int(time.time() - self._started_at),
            "client_count": len(self._clients),
            "events_delivered": self.events_delivered,
            "send_failures": self.send_failures,
            "drops_queue_full": self.drops_queue_full,
            "clients_evicted": self.clients_evicted,
            "resyncs_sent": self.resyncs_sent,
            "last_stream_id": self._last_stream_id,
        }


def _id_greater_than(a: str, b: str) -> bool:
    """Compare two Redis stream ids in ``<ms>-<seq>`` form."""
    try:
        a_ms, a_seq = (int(x) for x in a.split("-"))
        b_ms, b_seq = (int(x) for x in b.split("-"))
    except (ValueError, AttributeError):
        return False
    return (a_ms, a_seq) > (b_ms, b_seq)


def validate_last_event_id(raw: Optional[str]) -> Optional[str]:
    """Return ``raw`` if it is a well-formed Redis stream id, else ``None``."""
    if not raw:
        return None
    if not EID_PATTERN.match(raw):
        return None
    return raw


# Module-level singletons used by main.py and 33 legacy broadcast call sites.
event_bus = EventBus()
stream_dispatcher = StreamDispatcher()
