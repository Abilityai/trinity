"""Quiet hours for Google Chat webhook bindings (GCHAT-QUIET).

A binding may carry `quiet_hours` = `{timezone, days, start, end, bypass_min_priority}`:
posts go out on `days` between `start` (inclusive) and `end` (exclusive), local
time in `timezone`. Outside that window a post below `bypass_min_priority` is
refused with the time the window next opens; the caller holds it and sends it
then (batched, if it likes). A post at or above the bypass goes out at any time.

Pure policy: no I/O. The clock is `_now()` so tests can move it.

Why refuse instead of queue: a platform-side queue would need a new table on
both migration tracks, a delivery loop with a leader lease, and rules for
expiry, edits and ordering of posts that wait up to three days. The caller
already knows how to hold and batch its own posts (a digest of what waited
reads better than a burst of cards at 07:00), so the platform's job is to make
the rule impossible to miss and to say exactly when to come back.
"""

from __future__ import annotations

import re
from datetime import datetime, time, timedelta, timezone
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
PRIORITIES = ("low", "medium", "high", "critical")
PRIORITY_RANK = {p: i for i, p in enumerate(PRIORITIES)}
DEFAULT_BYPASS = "critical"
FIELDS = ("timezone", "days", "start", "end", "bypass_min_priority")
_HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class QuietHoursError(ValueError):
    """A quiet_hours setting that cannot be used; the message names the field."""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _hhmm(field: str, value: Any) -> str:
    m = _HHMM.match(value.strip()) if isinstance(value, str) else None
    if not m:
        raise QuietHoursError(f"quiet_hours.{field} must be a 24-hour time HH:MM, for example 07:00.")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def _zone(name: str) -> ZoneInfo:
    return ZoneInfo(name)


def normalize(raw: Optional[Mapping[str, Any]]) -> Optional[dict]:
    """A validated, canonical setting, or None for "no quiet hours" (None or {})."""
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise QuietHoursError("quiet_hours must be an object with timezone, days, start, end "
                              "and bypass_min_priority, or {} to clear it.")
    if not raw:
        return None
    unknown = sorted(set(raw) - set(FIELDS))
    if unknown:
        raise QuietHoursError(f"quiet_hours has unknown fields: {', '.join(unknown)}.")
    tz = raw.get("timezone")
    try:
        if not isinstance(tz, str) or not tz.strip():
            raise KeyError(tz)
        tz = tz.strip()
        _zone(tz)
    except (KeyError, ValueError, OSError, ZoneInfoNotFoundError):
        raise QuietHoursError("quiet_hours.timezone must be an IANA time zone, for example America/Los_Angeles.") from None
    days = raw.get("days")
    if not isinstance(days, (list, tuple)) or not days             or not all(isinstance(d, str) and d.strip().lower() in DAYS for d in days):
        raise QuietHoursError(f"quiet_hours.days must be a non-empty list of {', '.join(DAYS)}.")
    wanted = {d.strip().lower() for d in days}
    start = _hhmm("start", raw.get("start"))
    end = _hhmm("end", raw.get("end"))
    if start >= end:
        raise QuietHoursError("quiet_hours.start must be before quiet_hours.end (a window within one day).")
    bypass = raw.get("bypass_min_priority")
    bypass = DEFAULT_BYPASS if bypass is None else str(bypass).strip().lower()
    if bypass not in PRIORITY_RANK:
        raise QuietHoursError(f"quiet_hours.bypass_min_priority must be one of {', '.join(PRIORITIES)}.")
    return {"timezone": tz, "days": [d for d in DAYS if d in wanted], "start": start, "end": end,
            "bypass_min_priority": bypass}


def _t(hhmm: str) -> time:
    h, m = hhmm.split(":")
    return time(int(h), int(m))


def is_open(cfg: Mapping[str, Any], now: Optional[datetime] = None) -> bool:
    """True when `now` is inside the posting window."""
    now = now or _now()
    local = now.astimezone(_zone(cfg["timezone"]))
    return DAYS[local.weekday()] in cfg["days"] and _t(cfg["start"]) <= local.time() < _t(cfg["end"])


def next_open(cfg: Mapping[str, Any], now: Optional[datetime] = None) -> datetime:
    """When the window next opens, in UTC (`now` itself when it is open).

    The start is a local wall-clock time on each date, so a DST change between
    now and then moves the UTC instant, never the local 07:00."""
    now = now or _now()
    if is_open(cfg, now):
        return now
    tz = _zone(cfg["timezone"])
    today = now.astimezone(tz).date()
    start = _t(cfg["start"])
    for offset in range(0, 8):
        day = today + timedelta(days=offset)
        if DAYS[day.weekday()] not in cfg["days"]:
            continue
        candidate = datetime.combine(day, start, tzinfo=tz)
        if candidate > now:
            return candidate.astimezone(timezone.utc)
    raise QuietHoursError("quiet_hours has no posting day.")  # unreachable after normalize()


def bypasses(cfg: Mapping[str, Any], priority: Optional[str]) -> bool:
    """True when a post of `priority` goes out at any time. Unknown or none: no."""
    rank = PRIORITY_RANK.get(str(priority or "").strip().lower())
    return rank is not None and rank >= PRIORITY_RANK[cfg.get("bypass_min_priority") or DEFAULT_BYPASS]


def hold_until(cfg: Optional[Mapping[str, Any]], priority: Optional[str],
               now: Optional[datetime] = None) -> Optional[datetime]:
    """None when the post may go now; otherwise when the window opens (UTC)."""
    if not cfg:
        return None
    now = now or _now()
    if bypasses(cfg, priority) or is_open(cfg, now):
        return None
    return next_open(cfg, now)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def describe(cfg: Mapping[str, Any]) -> str:
    """'mon-fri 07:00-15:00 America/Los_Angeles' style, for messages."""
    days = cfg["days"]
    idx = [DAYS.index(d) for d in days]
    span = f"{days[0]}-{days[-1]}" if len(days) > 2 and idx == list(range(idx[0], idx[-1] + 1)) else ",".join(days)
    return f"{span} {cfg['start']}-{cfg['end']} {cfg['timezone']}"
