"""Shared leaf helpers for the schedule operations package.

`_norm_ts`, the success-rate rule (`finished_success_rate`, `FAILED_STATUSES`,
`FAILED_STATUS_SQL`) and `cost_unreported_sql` are the cross-slice module-globals
(imported by the executions / analytics / stats slices). `_generate_id` is an
MRO-shared static on `ScheduleCommonMixin`, inherited by every schedule slice."""

import secrets
from typing import Optional


from utils.helpers import to_utc_iso, parse_iso_timestamp

def _norm_ts(value: Optional[str]) -> Optional[str]:
    """Normalize a stored ISO timestamp to UTC with an explicit 'Z' suffix (#1474).

    Summary/list readers return raw ``dict(row)`` values straight from the DB.
    A scheduler-written naive string (no offset) then serializes naive out of
    Pydantic, and JS ``new Date(naive)`` parses it as *local* time — shifting
    the row by the viewer's UTC offset. ``parse_iso_timestamp`` assumes UTC for
    naive strings (matching every Python read path), and ``to_utc_iso`` re-emits
    the 'Z' form the already-correct sibling readers produce. None passes through.
    """
    return to_utc_iso(parse_iso_timestamp(value)) if value else None

# #5127: a run that finished without succeeding. `error` is the older spelling
# of `failed` and is still on stored rows.
FAILED_STATUSES = ("failed", "error")
# The same set as a SQL literal list, for the raw-text aggregates.
FAILED_STATUS_SQL = "('failed', 'error')"


def finished_success_rate(success, failed, *, percent: bool = False) -> Optional[float]:
    """The one definition of success rate (#5127): ``success / (success +
    failed)`` over FINISHED runs, or None when none has finished.

    A running, queued, skipped, cancelled or retry-pending run is in neither
    part: it has not failed, so it must not lower the rate. A window with no
    finished run has no rate, which every surface shows as unavailable, never
    as 0%. ``failed`` counts `FAILED_STATUSES`.

    A fraction rounded to 4 places by default (the analytics routes), or with
    ``percent`` a percentage rounded to 1 (the dashboard tile and agents list).
    """
    success = int(success or 0)
    finished = success + int(failed or 0)
    if finished <= 0:
        return None
    return round(success / finished * 100, 1) if percent else round(success / finished, 4)


def on_opencode_sql(prefix: str = "") -> str:
    """SQL condition: the run's agent is on record as an OpenCode agent. A
    soft-deleted agent still counts; it keeps its row. Not correlated, so the
    agents are read once per query."""
    return (f"{prefix}agent_name IN "
            "(SELECT agent_name FROM agent_ownership WHERE runtime = 'opencode')")


def cost_unreported_sql(prefix: str = "", *, in_flight: bool = False) -> str:
    """SQL condition: a finished OpenCode run whose provider reported no cost
    (#5389). It must not be read as a run that cost nothing.

    A skipped run has no cost to report, and a script run (`script_run`, #1512)
    used no model. The one definition for the totals (stats, analytics) and for
    a single run (`get_opencode_run_gaps`). Only the single run counts one
    still `in_flight`: a total would flip each time a run starts and ends."""
    statuses = "'success', 'failed', 'error', 'cancelled'"
    if in_flight:
        statuses += ", 'running', 'queued', 'pending_retry'"
    return (f"{prefix}cost IS NULL AND {prefix}script_run IS NULL "
            f"AND {prefix}status IN ({statuses}) AND {on_opencode_sql(prefix)}")


class ScheduleCommonMixin:
    """Base mixin: MRO-shared static helpers used across schedule slices."""

    @staticmethod
    def _generate_id() -> str:
        """Generate a unique ID."""
        return secrets.token_urlsafe(16)
