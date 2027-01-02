"""What an OpenCode run's record says the run used (#5389).

OpenCode's numbers do not mean what the other runtimes' numbers mean, so a
record written by the shared rules names the wrong model and the wrong context:

* ``cache_read_tokens`` / ``cache_creation_tokens`` are summed over the steps of
  the turn. ``input_tokens`` is the last step's whole input, cached part
  included, which is what the context window held.
* The window the agent reports for a model it does not know is an assumption.
  A turn that used more than it disproves it.
* A saved model (a schedule's, a loop's) may not be the one the turn runs on.
* A run whose provider reported no cost has no cost, which is not a cost of 0.

Any other runtime, and an agent whose runtime is not on record, keeps the
shared rules.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

from services.execution_classification import _compute_context_used
from services.model_context import DEFAULT_CONTEXT_WINDOW

logger = logging.getLogger(__name__)

RUNTIME = "opencode"

# Which model a schedule's runs use: the one saved on it, or the agent's own.
FROM_SCHEDULE = "schedule"
FROM_AGENT = "agent"


def _recorded(db_ops: Any, agent_name: str) -> Optional[Tuple[str, str]]:
    """``(runtime, model)`` on the ownership row of an OpenCode agent, else
    None. A failed read is None: a record is never refused over this."""
    try:
        runtime, model = db_ops.get_recorded_runtime(agent_name) or ("", "")
    except Exception as e:  # noqa: BLE001
        logger.warning("[#5389] runtime of %s not read: %s", agent_name, type(e).__name__)
        return None
    return (runtime, model) if runtime == RUNTIME else None


def runs_on_opencode(db_ops: Any, agent_name: str) -> bool:
    return _recorded(db_ops, agent_name) is not None


class TurnRecord(NamedTuple):
    """What the terminal write stores. ``None`` is "not known"."""

    context_used: Optional[int]
    context_max: Optional[int]
    model_used: Optional[str]


def _count(value: Any) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


NOTHING = TurnRecord(None, None, None)


def record_for(db_ops: Any, agent_name: str, metadata: Dict[str, Any]) -> TurnRecord:
    """What a finished turn of this agent records, whatever its runtime. On any
    runtime but OpenCode that is the shared rule, and the model stays as stamped."""
    if runs_on_opencode(db_ops, agent_name):
        return turn_record(metadata)
    return TurnRecord(_compute_context_used(metadata),
                      metadata.get("context_window") or DEFAULT_CONTEXT_WINDOW, None)


def turn_record(metadata: Optional[Dict[str, Any]]) -> TurnRecord:
    """An OpenCode turn's context use, window and model, from its metadata."""
    metadata = metadata or {}
    used = _count(metadata.get("input_tokens"))
    model = metadata.get("model_name")
    return TurnRecord(
        used or None,
        known_window(used, metadata.get("context_window")),
        model if isinstance(model, str) and model else None,
    )


def known_window(used: Optional[int], window: Any) -> Optional[int]:
    """The reported window (or the assumed one), or None when the turn used
    more than it holds: then the real window is larger and not known."""
    window = _count(window) or DEFAULT_CONTEXT_WINDOW
    return None if _count(used) > window else window


def annotate(db_ops: Any, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Mark the listed runs that reported no cost (``cost_unreported``), and
    answer as unknown a context use larger than its window.

    The second is for runs recorded before #5389, whose use is a sum over the
    turn's steps: no window held it, and the real figure was not kept. Changes
    the given rows in place and returns them. Only rows that could be either
    are looked up, so a list where every run has a cost reads nothing."""
    suspects = [r["id"] for r in rows if r.get("id") and (
        r.get("cost") is None
        or _count(r.get("context_used")) > (_count(r.get("context_max")) or float("inf")))]
    gaps = db_ops.get_opencode_run_gaps(suspects) if suspects else {}
    for row in rows:
        gap = gaps.get(row.get("id"))
        row["cost_unreported"] = bool(gap and gap.cost_unreported)
        if gap and gap.impossible_context:
            row["context_used"] = row["context_max"] = None
    return rows


def schedule_run_model(db_ops: Any, agent_name: str, saved: Optional[str], *,
                       settings: Any = None) -> Tuple[Optional[str], Optional[str]]:
    """``(model, source)`` for the runs of a schedule saved with ``saved``.

    ``source`` is ``FROM_SCHEDULE`` when they run on the saved model and
    ``FROM_AGENT`` when they run on the agent's own, which may not be known
    (model None). ``(None, None)`` on any other runtime. The same resolvers the
    dispatch asks; reads the database, so call it off the event loop."""
    recorded = _recorded(db_ops, agent_name)
    if recorded is None:
        return None, None
    from services import model_source_provider
    from services.agent_model_service import resolve_default_model
    from services.model_catalog import InvalidModelError

    saved = (saved or "").strip() or None
    try:
        if saved:
            model = model_source_provider.stored_pin_model(agent_name, RUNTIME, saved)
            return (saved, FROM_SCHEDULE) if model == saved else (model, FROM_AGENT)
        model = resolve_default_model(agent_name, runtime=RUNTIME, settings=settings).model
        return model or recorded[1] or None, FROM_AGENT
    except InvalidModelError:
        # The runs are refused; the schedule still names what it was saved with.
        return (saved, FROM_SCHEDULE) if saved else (None, FROM_AGENT)
