"""An agent's run limits: turns for a task, turns for a chat, time limit
(trinity-enterprise#1512).

The one set of bounds. `PUT /api/agents/{name}/guardrails` (GUARD-001) has
always enforced these. A manifest member's `run_limits:` and a template's
`run_limits:` are validated here too, so the three can never disagree. The agent
image clamps to the same numbers with its own literal copy
(`docker/base-image/hooks/write-runtime-config.py`), pinned by
`tests/unit/test_ent1512_run_limits.py`.

Policy only: no I/O, no HTTP. A caller turns `RunLimitsError` into its own
refusal (a manifest's parse error, a route's 400).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

BOUNDS: Dict[str, tuple] = {
    "max_turns_task": (1, 500),
    "max_turns_chat": (1, 500),
    "execution_timeout_sec": (60, 7200),
}
FIELDS = tuple(BOUNDS)


class RunLimitsError(ValueError):
    """A declared `run_limits:` block the platform cannot apply. `code` is
    one of `run_limits_invalid`, `run_limits_unknown_field`,
    `run_limits_out_of_range`. A turn limit below the default is not an
    error: it is raised (`floored`)."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def parse(value: Any, where: str) -> Optional[Dict[str, int]]:
    """Validate a declared `run_limits:` block. `None` (absent) stays `None`,
    meaning the platform default. `where` names the declaring place in the
    refusal (e.g. "Agent 'engineer'").
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        raise RunLimitsError(
            "run_limits_invalid",
            f"{where} run_limits must be a map of {', '.join(FIELDS)}")
    unknown = sorted(str(k) for k in value if k not in BOUNDS)
    if unknown:
        raise RunLimitsError(
            "run_limits_unknown_field",
            f"{where} run_limits: '{', '.join(unknown)}' is not a run limit. "
            f"Use {', '.join(FIELDS)}")
    out: Dict[str, int] = {}
    for field in FIELDS:
        if field not in value:
            continue
        v = value[field]
        lo, hi = BOUNDS[field]
        if not isinstance(v, int) or isinstance(v, bool):
            raise RunLimitsError(
                "run_limits_invalid",
                f"{where} run_limits.{field} must be a whole number between {lo} and {hi}")
        if not lo <= v <= hi:
            raise RunLimitsError(
                "run_limits_out_of_range",
                f"{where} run_limits.{field} is {v}; it must be between {lo} and {hi}")
        out[field] = v
    return out


# The record of what a template or manifest wrote, kept beside the limits in
# `guardrails_config`. `apply_system` rewrites a limit only while it still
# holds this value (or is unset). A person's Settings save or `PUT /guardrails`
# drops the record for each limit it changes or clears and keeps it for the
# rest (`carry_declared`), so a limit set by hand is never silently overwritten
# and one the person never touched still follows the manifest.
DECLARED_KEY = "run_limits_declared"


def merge_declared(template: Optional[Dict[str, int]],
                   caller: Optional[Dict[str, int]]) -> Dict[str, int]:
    """The caller's (manifest member's) limits over the template's, field by field."""
    return {**(template or {}), **(caller or {})}


def stored_with_declared(stored: Optional[dict], limits: Dict[str, int]) -> dict:
    """`guardrails_config` after writing declared `limits` over `stored`:
    the limits themselves plus the record of what was declared."""
    out = dict(stored) if isinstance(stored, dict) else {}
    out.update(limits)
    record = dict(out.get(DECLARED_KEY) or {}) if isinstance(out.get(DECLARED_KEY), dict) else {}
    record.update(limits)
    out[DECLARED_KEY] = record
    return out



def carry_declared(stored: Optional[dict], written: dict) -> dict:
    """`written` (a whole-config `PUT /guardrails` body) with the declared
    record carried over for each limit it left unchanged. Settings › Guardrails
    sends every stored key back, so a save must not turn limits the person
    never touched into hand-set ones; a changed or cleared limit loses its
    entry and reads `set_by_hand` (or `default`)."""
    out = dict(written)
    record = stored.get(DECLARED_KEY) if isinstance(stored, dict) else None
    if not isinstance(record, dict):
        return out
    kept = {f: v for f, v in record.items()
            if f in FIELDS and v == stored.get(f) and out.get(f) == v}
    if kept:
        out[DECLARED_KEY] = kept
    return out

# The agent image's baseline (`docker/base-image/hooks/guardrails-baseline.json`),
# what an agent runs with when nothing is stored; pinned by
# `tests/unit/test_ent1512_run_limits_read.py`.
DEFAULTS: Dict[str, int] = {
    "max_turns_task": 200,
    "max_turns_chat": 200,
    "execution_timeout_sec": 1800,
}
# The floor (operator ruling 2026-12-05): nothing #1512 adds — a template's
# or manifest's `run_limits:`, `apply_system`, `PUT /run-limits` (the MCP tool
# and the assistant) — ever sets a turn limit below the platform default. A
# declared value below it is RAISED to it, never refused: a refused build
# blocks the client, the pain the ruling names. Each path reports the raise.
# `PUT /guardrails`, a person's own hand-set route, keeps `BOUNDS` (1–500).
TURN_FIELDS = ("max_turns_task", "max_turns_chat")
FLOOR: Dict[str, int] = {f: DEFAULTS[f] for f in TURN_FIELDS}
RAISED_CODE = "run_limit_raised_to_default"


def raised(limits: Optional[Dict[str, int]]) -> List[Dict[str, Any]]:
    """Each turn limit in `limits` below the floor: field, declared, applied."""
    return [{"field": f, "declared": limits[f], "applied": FLOOR[f]}
            for f in TURN_FIELDS
            if limits and limits.get(f) is not None and limits[f] < FLOOR[f]]


def floored(limits: Optional[Dict[str, int]]) -> Optional[Dict[str, int]]:
    """`limits` with every turn limit raised to at least the floor."""
    if limits is None:
        return None
    return {k: (max(v, FLOOR[k]) if k in FLOOR else v) for k, v in limits.items()}


def raised_listing(items: List[Dict[str, Any]]) -> str:
    """`max_turns_task 120 → 200, …` for a warning or a reply."""
    return ", ".join(f"{r['field']} {r['declared']} → {r['applied']}" for r in items)


# Runtimes that stop a run at its turn limit. Gemini CLI and Codex exec have
# no turn cap, so their turn limits are stored but never enforced; the time
# limit is enforced on every runtime.
TURN_LIMIT_RUNTIMES = frozenset({"claude-code", "claude", "opencode"})
_RUNTIME_NAMES = {"gemini": "Gemini", "codex": "Codex"}


def source_of(stored: Optional[dict], field: str) -> str:
    """`default` (unset), `declared` (still the value a template or manifest
    wrote) or `set_by_hand` (anything else: a Settings save or PUT /guardrails
    that changed it, or PUT /run-limits)."""
    stored = stored if isinstance(stored, dict) else {}
    have = stored.get(field)
    if have is None:
        return "default"
    record = stored.get(DECLARED_KEY)
    if isinstance(record, dict) and field in record and record[field] == have:
        return "declared"
    return "set_by_hand"


def view(stored: Optional[dict], runtime: Optional[str]) -> dict:
    """An agent's run limits as a person reads them: each value and where it
    came from, and whether this runtime enforces the turn limits."""
    stored = stored if isinstance(stored, dict) else {}
    runtime = runtime or "claude-code"
    enforced = runtime in TURN_LIMIT_RUNTIMES
    note = None
    if not enforced:
        name = _RUNTIME_NAMES.get(runtime, runtime)
        note = (f"This agent runs on {name}, which has no turn limit: turns for a task and "
                f"turns for a chat are stored but not enforced. The time limit applies.")
    return {
        "limits": {f: {"value": stored.get(f) if stored.get(f) is not None else DEFAULTS[f],
                       "source": source_of(stored, f)} for f in FIELDS},
        "runtime": runtime,
        "turn_limit_enforced": enforced,
        "note": note,
    }


# ---------------------------------------------------------------------------
# Setting the limits alone (`PUT /api/agents/{name}/run-limits`, the MCP
# `set_agent_run_limits` tool). `PUT /guardrails` replaces the whole override
# set; this path writes the three limit fields and nothing else.
# ---------------------------------------------------------------------------

def parse_set(body: Any, where: str) -> Dict[str, int]:
    """A set request: at least one limit, each in `BOUNDS`. The caller then
    applies `floored` (a turn limit below the default is raised, and said);
    the time limit may be shortened."""
    limits = parse(body, where)
    if not limits:
        raise RunLimitsError(
            "run_limits_invalid",
            f"{where}: name at least one of {', '.join(FIELDS)}")
    return limits


def stored_with_set(stored: Optional[dict], limits: Dict[str, int]) -> dict:
    """`guardrails_config` after a person (or a granted agent) sets `limits`:
    every other key kept, and the declared record dropped for the fields
    written, so they read `set_by_hand` and `apply_system` leaves them alone."""
    out = dict(stored) if isinstance(stored, dict) else {}
    out.update(limits)
    record = out.get(DECLARED_KEY)
    if isinstance(record, dict):
        record = {k: v for k, v in record.items() if k not in limits}
        if record:
            out[DECLARED_KEY] = record
        else:
            out.pop(DECLARED_KEY)
    return out
