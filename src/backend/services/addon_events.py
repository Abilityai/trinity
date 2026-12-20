"""ADDON-002 §d — event subscriptions: signed, bounded, retried, never blocking.

`publish(type, data)` is called on platform hot paths (every audit row, every
agent start, every execution terminal). It is synchronous, does no I/O, and
never raises: it finds the enabled add-ons subscribed to the type, appends the
envelope to each one's bounded in-process queue (oldest dropped when full) and
makes sure that add-on's delivery worker is running.

One worker per add-on per backend process sends in order through the ADDON-001
proxy (`addon_service._call`: manifest URL, private pinned address, no
redirects), signing each body with the add-on's derived event key. A network
error, timeout, 5xx or 429 is retried after 1 s, 4 s and 15 s, then the event
is dropped and counted; any other 4xx is not retried. The worker exits when its
queue is empty and is restarted by the next publish.

Best-effort and not durable: a restart loses queued events, and each backend
worker publishes only what happens in it (no cross-worker duplicates, no leader
lease). The audit log is the record; the stream is the low-latency path.
Deliveries are not audited (that would recurse through `audit.recorded`).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from typing import Any, Deque, Dict, List, Optional

from services import addon_catalogue, addon_identity, addon_registry_state, addon_service
from services.addon_service import AddonError, LoadedAddon

logger = logging.getLogger(__name__)

QUEUE_MAX = 500
RETRY_DELAYS = (1.0, 4.0, 15.0)
ATTEMPT_TIMEOUT_SECONDS = 5.0
ENVELOPE_VERSION = 1

_queues: Dict[str, Deque[Dict[str, Any]]] = {}
_workers: Dict[str, "asyncio.Task"] = {}
_stats: Dict[str, Dict[str, Any]] = {}


async def _sleep(seconds: float) -> None:
    """Seam for tests."""
    await asyncio.sleep(seconds)


def reset() -> None:
    """Forget queues, workers and counters (tests)."""
    for task in list(_workers.values()):
        task.cancel()
    _queues.clear()
    _workers.clear()
    _stats.clear()


def stats(addon_id: str) -> Dict[str, Any]:
    s = _stats.get(addon_id) or {}
    return {
        "delivered": s.get("delivered", 0),
        "failed": s.get("failed", 0),
        "dropped": s.get("dropped", 0),
        "last_error": s.get("last_error"),
    }


def _bump(addon_id: str, key: str, error: Optional[str] = None) -> None:
    s = _stats.setdefault(addon_id, {})
    s[key] = s.get(key, 0) + 1
    if error is not None:
        s["last_error"] = error[:300]


def subscribers(event_type: str) -> List[LoadedAddon]:
    if event_type not in addon_catalogue.EVENT_TYPES:
        return []
    return [a for a in addon_registry_state.enabled_addons()
            if a.manifest.events is not None and event_type in a.manifest.events.types]


def has_subscribers(event_type: str) -> bool:
    try:
        return bool(subscribers(event_type))
    except Exception:  # noqa: BLE001
        return False


def publish(event_type: str, data: Dict[str, Any]) -> int:
    """Queue an event for every enabled subscriber. Returns how many. Never raises."""
    try:
        subs = subscribers(event_type)
        if not subs:
            return 0
        envelope = {
            "version": ENVELOPE_VERSION,
            "id": str(uuid.uuid4()),
            "type": event_type,
            "occurred_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            "data": data,
        }
        for loaded in subs:
            addon_id = loaded.manifest.id
            q = _queues.setdefault(addon_id, deque())
            while len(q) >= QUEUE_MAX:
                q.popleft()
                _bump(addon_id, "dropped")
            q.append(envelope)
            _ensure_worker(addon_id)
        return len(subs)
    except Exception as exc:  # noqa: BLE001 — a publisher must never fail its caller
        logger.warning("add-on event %s not queued: %s", event_type, exc)
        return 0


def _ensure_worker(addon_id: str) -> None:
    task = _workers.get(addon_id)
    if task is not None and not task.done():
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop (a sync caller in a script): the queue waits for the next publish in a loop
    _workers[addon_id] = loop.create_task(_worker(addon_id), name=f"addon-events-{addon_id}")


async def _worker(addon_id: str) -> None:
    q = _queues.get(addon_id)
    while q:
        envelope = q.popleft()
        loaded = addon_service.load_registry().addons.get(addon_id)
        if loaded is None or not addon_registry_state.is_enabled(loaded):
            _bump(addon_id, "dropped")
            continue
        await _deliver(loaded, envelope)


def _retryable(exc: AddonError) -> bool:
    upstream = getattr(exc, "upstream_status", None)
    return upstream is None or upstream >= 500 or upstream == 429


async def _deliver(loaded: LoadedAddon, envelope: Dict[str, Any]) -> bool:
    addon_id = loaded.manifest.id
    decl = loaded.manifest.events
    key = addon_identity.event_key(loaded)
    if decl is None or not key:
        _bump(addon_id, "failed", "events need a readable token_file to be signed")
        return False
    body = json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
    attempts = 1 + len(RETRY_DELAYS)
    for attempt in range(attempts):
        ts = int(time.time())
        headers = {
            "X-Trinity-Event": envelope["type"],
            "X-Trinity-Delivery": envelope["id"],
            "X-Trinity-Timestamp": str(ts),
            "X-Trinity-Signature": addon_identity.sign_event(key, ts, body),
        }
        try:
            await addon_service._call(loaded, "POST", decl.path, actor="trinity:events",
                                      timeout=ATTEMPT_TIMEOUT_SECONDS, extra_headers=headers, content=body)
            _bump(addon_id, "delivered")
            return True
        except AddonError as exc:
            if not _retryable(exc) or attempt == attempts - 1:
                _bump(addon_id, "failed", exc.detail)
                return False
            await _sleep(RETRY_DELAYS[attempt])
        except Exception as exc:  # noqa: BLE001
            _bump(addon_id, "failed", f"{type(exc).__name__}")
            return False
    return False


async def drain(timeout: float = 5.0) -> None:
    """Wait until every worker has emptied its queue (tests, shutdown)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pending = [t for t in _workers.values() if not t.done()]
        if not pending:
            return
        await asyncio.wait(pending, timeout=max(0.0, deadline - time.monotonic()))


# --- producers that need a lookup --------------------------------------------------

def _get_execution(execution_id: str):
    from database import db
    return db.get_execution(execution_id)


async def publish_execution_finished(execution_id: Optional[str]) -> None:
    """`execution.finished` — the row is read only when an add-on listens."""
    if not execution_id or not has_subscribers("execution.finished"):
        return
    try:
        row = await asyncio.to_thread(_get_execution, execution_id)
    except Exception as exc:  # noqa: BLE001
        logger.debug("execution %s not readable for add-on event: %s", execution_id, exc)
        return
    if row is None:
        return
    publish("execution.finished", {
        "execution_id": execution_id,
        "agent_name": getattr(row, "agent_name", None),
        "status": getattr(row, "status", None),
        "triggered_by": getattr(row, "triggered_by", None),
        "duration_ms": getattr(row, "duration_ms", None),
    })


def audit_event_data(entry: Dict[str, Any], details: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """An audit row as an add-on sees it: no actor email, no IP."""
    return {
        "event_id": entry.get("event_id"),
        "event_type": entry.get("event_type"),
        "event_action": entry.get("event_action"),
        "actor_type": entry.get("actor_type"),
        "actor_id": entry.get("actor_id"),
        "target_type": entry.get("target_type"),
        "target_id": entry.get("target_id"),
        "source": entry.get("source"),
        "timestamp": entry.get("timestamp"),
        "details": details or None,
    }
