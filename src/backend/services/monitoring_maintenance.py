"""Monitoring maintenance windows (MON-002).

A maintenance window silences one agent's health notifications for a bounded
time, so a planned restart or redeploy does not page anyone. The state is
transient and lives in Redis with a TTL equal to the window, so every worker
sees the same window and it ends on its own; there is no table.

Failure direction: OPEN. Every read that cannot reach Redis answers "no
window", so alerts fire exactly as they did before this feature. A window is
never assumed because state is unreadable. Writes from the HTTP routes raise
``MaintenanceStoreUnavailable`` (the router answers 503) rather than pretend a
silence was set.

Exit semantics live here too: ``note_suppressed`` records that something was
silenced, and ``pop_suppressed`` hands that marker to the first evaluation
after the window ends (see ``MonitoringAlertService.evaluate_and_alert``).
"""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from redis_breaker_util import get_breaker_redis

logger = logging.getLogger(__name__)

KEY_PREFIX = "trinity:monitoring:maintenance:"
SUPPRESSED_PREFIX = "trinity:monitoring:maintenance-suppressed:"
# The marker outlives the longest window by far: it must still be there at the
# first evaluation after the window, even with monitoring paused for a while.
SUPPRESSED_TTL_SECONDS = 7 * 24 * 3600

MIN_MINUTES = 1
MAX_MINUTES = 240
MAX_REASON_CHARS = 200

PLANNED_RESTART_ENV = "PLANNED_RESTART_WINDOW_SECONDS"
DEFAULT_PLANNED_RESTART_SECONDS = 600
PLANNED_RESTART_SET_BY = "platform"


class MaintenanceStoreUnavailable(RuntimeError):
    """The window store (Redis) could not be reached for a write or a list."""


def _client():
    """The shared fail-open Redis client, or None."""
    try:
        return get_breaker_redis()
    except Exception:  # noqa: BLE001 - fail open
        return None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(value: str) -> Optional[datetime]:
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _decode(raw) -> Optional[dict]:
    """A stored window, or None when it is unreadable or already over."""
    if not raw:
        return None
    try:
        record = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    until = _parse(record.get("until"))
    if until is None or until <= _now():
        return None
    return {
        "agent_name": str(record.get("agent_name", "")),
        "until": _iso(until),
        "reason": str(record.get("reason", "")),
        "set_by": str(record.get("set_by", "")),
    }


def set_window(agent_name: str, seconds: int, reason: str, set_by: str) -> dict:
    """Open (or replace) the window for ``agent_name``, ending ``seconds`` from now.

    Replacing is the contract: a second call extends OR shortens the window.
    Raises ``MaintenanceStoreUnavailable`` when Redis cannot take the write.
    """
    seconds = int(seconds)
    if seconds <= 0:
        raise ValueError("a maintenance window must last at least one second")
    record = {
        "agent_name": agent_name,
        "until": _iso(_now() + timedelta(seconds=seconds)),
        "reason": reason,
        "set_by": set_by,
    }
    r = _client()
    if r is None:
        raise MaintenanceStoreUnavailable("redis unavailable")
    try:
        r.set(KEY_PREFIX + agent_name, json.dumps(record), ex=seconds)
    except Exception as e:  # noqa: BLE001
        raise MaintenanceStoreUnavailable(str(e)) from e
    logger.info("monitoring: maintenance window for %s until %s set by %s (%s)",
                agent_name, record["until"], set_by, reason)
    return record


def end_window(agent_name: str) -> bool:
    """End the window. True when one was open; idempotent."""
    r = _client()
    if r is None:
        raise MaintenanceStoreUnavailable("redis unavailable")
    try:
        ended = bool(r.delete(KEY_PREFIX + agent_name))
    except Exception as e:  # noqa: BLE001
        raise MaintenanceStoreUnavailable(str(e)) from e
    if ended:
        logger.info("monitoring: maintenance window for %s ended early", agent_name)
    return ended


def get_window(agent_name: str) -> Optional[dict]:
    """The active window, or None. Fail-open: an unreadable store is None."""
    r = _client()
    if r is None:
        return None
    try:
        return _decode(r.get(KEY_PREFIX + agent_name))
    except Exception:  # noqa: BLE001 - fail open
        logger.debug("monitoring: maintenance window read failed for %s", agent_name, exc_info=True)
        return None


def in_maintenance(agent_name: str) -> bool:
    """Whether alerts for ``agent_name`` are silenced right now (fail-open False)."""
    return get_window(agent_name) is not None


def list_windows() -> List[dict]:
    """Every active window. Raises ``MaintenanceStoreUnavailable``: a list that
    silently came back empty would read as "nothing is silenced"."""
    r = _client()
    if r is None:
        raise MaintenanceStoreUnavailable("redis unavailable")
    try:
        keys = sorted(r.scan_iter(match=KEY_PREFIX + "*", count=200))
        values = r.mget(keys) if keys else []
    except Exception as e:  # noqa: BLE001
        raise MaintenanceStoreUnavailable(str(e)) from e
    windows = []
    for key, raw in zip(keys, values):
        record = _decode(raw)
        if record is None:
            continue
        key = key.decode() if isinstance(key, bytes) else key
        record["agent_name"] = key[len(KEY_PREFIX):]
        windows.append(record)
    return windows


def note_suppressed(agent_name: str) -> int:
    """Record one suppressed notification; returns the running count (0 if unknown)."""
    r = _client()
    if r is None:
        return 0
    try:
        key = SUPPRESSED_PREFIX + agent_name
        count = int(r.incr(key))
        r.expire(key, SUPPRESSED_TTL_SECONDS)
        return count
    except Exception:  # noqa: BLE001
        logger.debug("monitoring: suppression marker write failed for %s", agent_name, exc_info=True)
        return 0


def pop_suppressed(agent_name: str) -> bool:
    """Take the suppression marker: True once, when something was silenced."""
    r = _client()
    if r is None:
        return False
    try:
        return bool(r.delete(SUPPRESSED_PREFIX + agent_name))
    except Exception:  # noqa: BLE001
        logger.debug("monitoring: suppression marker read failed for %s", agent_name, exc_info=True)
        return False


def planned_restart_seconds() -> int:
    """``PLANNED_RESTART_WINDOW_SECONDS`` (default 600; 0 or less disables)."""
    raw = os.getenv(PLANNED_RESTART_ENV, "").strip()
    if not raw:
        return DEFAULT_PLANNED_RESTART_SECONDS
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning("%s=%r is not an integer; using %d",
                       PLANNED_RESTART_ENV, raw, DEFAULT_PLANNED_RESTART_SECONDS)
        return DEFAULT_PLANNED_RESTART_SECONDS


def open_planned_restart_window(agent_name: str, reason: str = "planned restart") -> Optional[dict]:
    """Silence ``agent_name`` before the platform stops its container on purpose.

    The one seam the restart / recreate / redeploy paths call. A longer window
    that is already open is kept (never shortened). Never raises: a restart must
    not fail because its silence could not be set; it is logged and skipped.
    Returns the window in force, or None (disabled or not set).
    """
    seconds = planned_restart_seconds()
    if seconds <= 0:
        return None
    try:
        existing = get_window(agent_name)
        if existing is not None:
            until = _parse(existing["until"])
            if until is not None and until >= _now() + timedelta(seconds=seconds):
                return existing
        return set_window(agent_name, seconds, reason, PLANNED_RESTART_SET_BY)
    except Exception as e:  # noqa: BLE001
        logger.warning("monitoring: could not open a planned-restart window for %s: %s",
                       agent_name, e)
        return None
