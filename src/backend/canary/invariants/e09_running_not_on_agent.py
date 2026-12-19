"""
E-09 — No "running" row its agent has forgotten (CANARY-001 / Issue #129 class).

A push row `status='running'` that its (running, reachable) agent does not
report — not running, not pending, not recently completed — and that no live
backend dispatcher owns, is an orphan. The cleanup watchdog
(`_reconcile_orphaned_executions`) fails such a row on its next 5-minute cycle.
This check verifies the watchdog did: it fires only once the same row has been
observed orphaned for `DWELL_SECONDS` (two watchdog cycles).

Same inputs as the watchdog, so the two cannot disagree on what an orphan is:
the agent's `/api/executions/running` parsed by `_extract_agent_known_ids`, and
`agent_call_limiter.inflight_verdicts` for the dispatcher half. Leased pull rows
are excluded (the lease reaper owns them; E-01 covers an overdue lease), as are
rows younger than the watchdog's own 60 s dispatch window.

Dwell is tracked in one Redis HASH, `canary:e09_absent_since`
`{eid: "<first_seen>:<last_seen>"}`. A gap longer than `MAX_GAP_SECONDS` since
`last_seen` (canary paused, agent unreadable) restarts the dwell, so a stale
marker can never fire on its first new sighting. Redis down ⇒ skip.

G-01 (the restart case) rides the same predicate: a row that started before
this backend booted and is still orphaned `G01_DEADLINE_SECONDS` after the
boot fires without waiting for the dwell. By then the startup sweep
(`recover_orphaned_executions`) and the first regular watchdog cycle have both
had their chance. The report carries `predates_backend_boot`.

Tier B (≤ two watchdog cycles), severity critical.
"""

import logging
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

from ..snapshot import Snapshot, ViolationReport

logger = logging.getLogger(__name__)

INVARIANT_ID = "E-09"
TIER = "B"
SEVERITY = "critical"

MARKER_KEY = "canary:e09_absent_since"
MIN_AGE_SECONDS = 60  # cleanup_service.WATCHDOG_MIN_AGE_SECONDS
DWELL_SECONDS = 600  # two cleanup cycles (CLEANUP_INTERVAL_SECONDS = 300)
MAX_GAP_SECONDS = 900  # three canary cycles without a sighting ⇒ restart dwell
G01_DEADLINE_SECONDS = 360  # startup sweep + one 300 s watchdog cycle + slack


def _redis():
    from services.slot_service import get_slot_service

    return get_slot_service().redis


def _age_seconds(started_at: Optional[str], now: float) -> Optional[float]:
    if not started_at:
        return None
    try:
        dt = datetime.fromisoformat(started_at.rstrip("Z"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return now - dt.timestamp()


def _candidates(snapshot: Snapshot, now: float) -> Dict[str, Tuple[str, float]]:
    """`{eid: (agent_name, age_seconds)}` for rows orphaned THIS cycle.
    `age_seconds` is measured from `started_at`."""
    out: Dict[str, Tuple[str, float]] = {}
    for agent in snapshot.agents:
        known = agent.agent_known_ids
        if known is None:
            continue
        for eid in agent.running_exec_ids:
            if eid in known or agent.running_lease_expires_at.get(eid) is not None:
                continue
            if snapshot.dispatcher_verdicts.get(eid, "unknown") != "absent":
                continue
            age = _age_seconds(agent.running_started_at.get(eid), now)
            if age is None or age < MIN_AGE_SECONDS:
                continue
            out[eid] = (agent.name, age)
    return out


def check(snapshot: Snapshot, now: Optional[float] = None) -> List[ViolationReport]:
    now = time.time() if now is None else now
    candidates = _candidates(snapshot, now)
    # Rows whose state was observed this cycle: an evaluated agent's running set.
    observed = {
        eid
        for a in snapshot.agents
        if a.agent_known_ids is not None
        for eid in a.running_exec_ids
    }
    all_running = {eid for a in snapshot.agents for eid in a.running_exec_ids}

    try:
        r = _redis()
        stored: Dict[str, str] = r.hgetall(MARKER_KEY) or {}
    except Exception:
        logger.exception("E-09: redis unavailable; cannot judge dwell")
        return []

    updates: Dict[str, str] = {}
    first_seen: Dict[str, float] = {}
    for eid in candidates:
        first = now
        try:
            f, last = (float(x) for x in stored.get(eid, "").split(":"))
            if now - last <= MAX_GAP_SECONDS:
                first = f
        except ValueError:
            pass
        first_seen[eid] = first
        updates[eid] = f"{first}:{now}"
    # Drop markers for rows seen healthy this cycle or no longer running at all;
    # keep the rest (agent unreadable this cycle) for the gap rule to judge.
    stale = [
        eid for eid in stored
        if eid not in candidates and (eid in observed or eid not in all_running)
    ]
    try:
        pipe = r.pipeline()
        if stale:
            pipe.hdel(MARKER_KEY, *stale)
        if updates:
            pipe.hset(MARKER_KEY, mapping=updates)
        pipe.execute()
    except Exception:
        logger.exception("E-09: marker write failed; skipping this cycle")
        return []

    boot = snapshot.backend_started_at
    boot_deadline_passed = bool(boot) and now - boot >= G01_DEADLINE_SECONDS
    violations: List[ViolationReport] = []
    for eid, (agent_name, age) in sorted(candidates.items()):
        dwell = now - first_seen[eid]
        predates_boot = bool(boot) and now - age < boot
        if dwell < DWELL_SECONDS and not (predates_boot and boot_deadline_passed):
            continue
        violations.append(
            ViolationReport(
                invariant_id=INVARIANT_ID,
                tier=TIER,
                severity=SEVERITY,
                observed_state={
                    "agent_name": agent_name,
                    "execution_id": eid,
                    "age_seconds": int(age),
                    "orphaned_for_seconds": int(dwell),
                    "predates_backend_boot": predates_boot,
                    "snapshot_time": snapshot.snapshot_time,
                },
                signal_query=(
                    f"schedule_executions {eid} running, lease NULL; absent from "
                    f"agent-{agent_name}/api/executions/running (running ∪ pending ∪ "
                    f"recently_completed) and no live dispatcher for {int(dwell)}s"
                ),
            )
        )
    return violations
