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

from typing import Any, Dict, Optional

BOUNDS: Dict[str, tuple] = {
    "max_turns_task": (1, 500),
    "max_turns_chat": (1, 500),
    "execution_timeout_sec": (60, 7200),
}
FIELDS = tuple(BOUNDS)


class RunLimitsError(ValueError):
    """A declared `run_limits:` block the platform cannot apply. `code` is
    one of `run_limits_invalid`, `run_limits_unknown_field`,
    `run_limits_out_of_range`."""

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
# holds this value (or is unset): a person's Settings save or `PUT /guardrails`
# drops the record, so a limit set by hand is never silently overwritten.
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


# The agent image's baseline (`docker/base-image/hooks/guardrails-baseline.json`),
# what an agent runs with when nothing is stored; pinned by
# `tests/unit/test_ent1512_run_limits_read.py`.
DEFAULTS: Dict[str, int] = {
    "max_turns_task": 200,
    "max_turns_chat": 200,
    "execution_timeout_sec": 1800,
}
# Runtimes that stop a run at its turn limit. Gemini CLI and Codex exec have
# no turn cap, so their turn limits are stored but never enforced; the time
# limit is enforced on every runtime.
TURN_LIMIT_RUNTIMES = frozenset({"claude-code", "claude", "opencode"})
_RUNTIME_NAMES = {"gemini": "Gemini", "codex": "Codex"}


def source_of(stored: Optional[dict], field: str) -> str:
    """`default` (unset), `declared` (still the value a template or manifest
    wrote) or `set_by_hand` (anything else: a Settings save or PUT /guardrails)."""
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
