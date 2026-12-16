"""
Canary invariant library (CANARY-001 / Issue #411).

Each invariant is a pure function `check(snapshot) → list[ViolationReport]`.
The library is registry-driven so the run-cycle endpoint can enable/disable
invariants per request.

Phase 1 (#653) shipped:

- S-01: slot–row bijection (Redis ZSET vs SQL running rows)
- E-02: no phantom state reversal (terminal executions stay terminal)
- L-03: delete cascades (no orphan rows referencing removed agents)

Phase 2 (#882) adds four single-source SQL/Redis checks — same shape as
Phase 1, no new source types:

- S-02: no overbooking (rewritten below to count live agent processes)
- E-01: terminal-state closure (no row past timeout + buffer in `running`)
- E-05: dispatched rows have session (no >60s running row with NULL session)
- B-01: queue-status coherence (`db.get_queued_count` vs id-list count)

Phase 3 (#882, same PR) adds three moderate-complexity checks — each
brings one new piece of plumbing:

- S-03: slot TTL ≥ execution timeout (per-slot Redis TTL lookup)
- B-02: queued work is being picked up — push agents: slots full or a fresh
  `canary:drain_tick_at`; pull pilots: an idle worker claims within 120s (#2840)
- B-08: pull workers alive — a running pilot's pool is in pull mode and an
  idle worker has polled within 300s (#2840)
- R-01: no zombie claude processes (docker exec into agent containers)

Phase 4 (#1077) adds pure single-table predicates over `schedule_executions`
— no new source types. E-03/G-03 ride a shared terminal-row collector; E-04/G-04
ride the queued-row metadata `_collect_executions` captures (both queued-only, so
#1449's deferred terminal-row `backlog_metadata` NULL-out can't false-fire them):

- E-03: completed rows fully populated (terminal ⇒ `completed_at IS NOT NULL`)
- G-03: clock sanity (terminal ⇒ `started_at <= completed_at`, ~1s tolerance)
- E-04: queued rows carry valid backlog metadata (queued ⇒ `queued_at NOT NULL`
  AND `backlog_metadata` non-NULL + JSON-parseable)
- G-04: no raw credentials in `backlog_metadata` (regex secret-prefix scan; the
  check reports the matched pattern NAME only, never the secret)

Phase 5 (#1813) adds the harness's first **self**-check — the only invariant
whose violation means "the observer is blind" rather than "the observed system
is broken", hence its own `H-` id family:

- H-01: collector blindness (SQL roster empty/unreadable while Docker or Redis
  proves the fleet is alive; confirmed after a minimum elapsed interval)

#4000 adds the first two live repo-bound-deployment (`RD-`) checks, both over
a new `agent_sync_state` collector that gates them via `collectors_ran`:

- RD-04: git health is measured (running git-bound agent past its startup
  grace has git stats no older than 24 h)
- RD-05: git maintenance keeps up (loose objects / packs under 3x the agent's
  own maintenance trigger)

E-09 and the S-02 rewrite add the agent-registry collector (one
`/api/executions/running` read per running agent, the watchdog's own source):

- E-09: a push row `running` that its agent no longer reports and no live
  dispatcher owns stays that way past two watchdog cycles (#129 class)
- S-02: live processes on the agent ≤ `max_parallel_tasks` (push and pull)

Subsequent phases register additional invariants here without changes to
the snapshot collector or the run-cycle endpoint.
"""

from typing import Callable, Dict, Iterable, List

from ..snapshot import Snapshot, ViolationReport
from .s01_slot_row_bijection import check as s01_check
from .s02_no_overbooking import check as s02_check
from .s03_slot_ttl_floor import check as s03_check
from .e01_terminal_state_closure import check as e01_check
from .e02_no_phantom_reversal import check as e02_check
from .e03_completed_rows_populated import check as e03_check
from .e04_queued_rows_have_metadata import check as e04_check
from .e05_dispatched_rows_have_session import check as e05_check
from .e06_no_overdue_next_run import check as e06_check
from .e09_running_not_on_agent import check as e09_check
from .g03_clock_sanity import check as g03_check
from .g04_no_creds_in_backlog_metadata import check as g04_check
from .h01_collector_blindness import check as h01_check
from .l03_delete_cascades import check as l03_check
from .b01_queue_status_coherence import check as b01_check
from .b02_no_queued_without_slots_full import check as b02_check
from .b08_pull_workers_alive import check as b08_check
from .r01_no_zombie_claude import check as r01_check
from .rd04_git_measurement_blind import check as rd04_check
from .rd05_git_maintenance_behind import check as rd05_check


# Public registry. Keys are the invariant ids the run-cycle endpoint
# accepts in its `invariants` filter.
INVARIANTS: Dict[str, Callable[[Snapshot], List[ViolationReport]]] = {
    "S-01": s01_check,
    "S-02": s02_check,
    "S-03": s03_check,
    "E-01": e01_check,
    "E-02": e02_check,
    "E-03": e03_check,
    "E-04": e04_check,
    "E-05": e05_check,
    "E-06": e06_check,
    "E-09": e09_check,
    "G-03": g03_check,
    "G-04": g04_check,
    "H-01": h01_check,
    "L-03": l03_check,
    "B-01": b01_check,
    "B-02": b02_check,
    "B-08": b08_check,
    "R-01": r01_check,
    "RD-04": rd04_check,
    "RD-05": rd05_check,
}


def run_invariants(
    snapshot: Snapshot,
    ids: Iterable[str] | None = None,
) -> Dict[str, List[ViolationReport]]:
    """Apply the named invariants to the snapshot.

    Returns dict {invariant_id: [violations]}. Empty list = invariant held.
    A check raising is logged and surfaces as `{}` for that id (caller can
    distinguish skipped via the absence of the key, but Phase 1 treats both
    as "no violation written").
    """
    selected = list(ids) if ids is not None else list(INVARIANTS.keys())
    out: Dict[str, List[ViolationReport]] = {}
    for inv_id in selected:
        check_fn = INVARIANTS.get(inv_id)
        if check_fn is None:
            continue
        try:
            out[inv_id] = check_fn(snapshot)
        except Exception:
            import logging
            logging.getLogger(__name__).exception(
                "canary invariant %s raised; skipping cycle for this id", inv_id
            )
            # Do not write a violation for a check error — that would be
            # noise. Surface via logs and let operators investigate.
            out[inv_id] = []
    return out
