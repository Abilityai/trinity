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
