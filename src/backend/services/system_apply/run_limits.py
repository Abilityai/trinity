"""A manifest member's `run_limits:` — turns for a task, turns for a chat,
time limit (trinity-enterprise#1512).

A declared limit is written only while the stored one is unset or still holds
the value a template or manifest wrote — the `run_limits_declared` record kept
beside the limits (`utils/run_limits.py`). A person's Settings save or
`PUT /guardrails` drops that record for each limit it changes or clears
(`carry_declared` keeps the rest), so a limit set by hand is reported
(`run_limit_set_by_hand`) and never overwritten.

The write is the guardrails route's own (`require_person_or_capability(
"agents.manage", self_person_only=True)` + owner): a caller that route would
refuse — an agent key without `agents.manage`, or one naming itself — writes
nothing and is told, as a report, `summary.run_limits.held_back` and one
warning line. Never a blocker: the rest of the plan still applies.

* `read_member` — the snapshot's read (strict: an unreadable blob blocks).
* `may_write` — the route's gate, answered without raising.
* `plan` — pure over what was read.
* `summarize` — `summary.run_limits.held_back` and its warning line.
* `run` — the executor's write: re-read and compare-and-set, so a hand edit
  that lands after the snapshot wins.
* `deploy_hold_back_warning` — create mode's preview and post-deploy line.
* `summarize_raised` / `deploy_raised_warning` — the floor (operator ruling
  2026-12-05): a declared turn limit below the platform default is planned and
  written as the default, reported per field (`run_limit_raised_to_default`),
  in `summary.run_limits.raised` and one warning line. Never a blocker.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from database import db
from utils import run_limits as policy

STEP = "run_limits"
OP_KIND = "run_limits"
WRITE_CODE = "run_limit_differs"
BY_HAND_CODE = "run_limit_set_by_hand"
HELD_BACK_CODE = "run_limits_held_back"
BY_HAND_NOTE = ("set by hand (Settings, or PUT /guardrails); apply never overwrites it. "
                "Change it in the agent's Settings, or clear it there so the manifest's "
                "value applies")
HELD_BACK_NOTE = ("an agent's run limits are set by a person, or by an agent key holding "
                  "agents.manage on another agent (the guardrails route's own gate); "
                  "nothing was written")
WRITE_NOTE = "takes effect at the member's next restart"


def read_member(name: str) -> dict:
    """The member's stored guardrails. Raises on a failed or unreadable read:
    a malformed blob must never read as "unset" and be overwritten."""
    stored = db.get_guardrails_config(name, strict=True)
    return stored if isinstance(stored, dict) else {}


def may_write(current_user, target: str, *, creating: bool) -> bool:
    """Would the guardrails route let this caller set `target`'s limits?
    A member this run creates is owned by the caller, so only the person /
    capability half applies to it."""
    from dependencies import _is_capability_agent_key, person_or_capability_admits
    if _is_capability_agent_key(current_user):
        if target == getattr(current_user, "agent_name", None):
            return False  # self_person_only: the limited agent never lifts its own
        if creating:
            from dependencies import capability_refusal
            return capability_refusal(current_user, "agents.manage") is None
    return person_or_capability_admits(current_user, "agents.manage", target)


def _eligible(stored: dict, field: str) -> bool:
    """May apply write `field`? Unset, or still the value a declaration wrote."""
    have = stored.get(field)
    record = stored.get(policy.DECLARED_KEY)
    record = record if isinstance(record, dict) else {}
    return have is None or (field in record and record[field] == have)


def plan(mp, *, stored: Optional[dict], writer: bool, apply_change, make_op) -> None:
    """Changes and the op for one member. `stored` is None for a member apply
    will create (it holds no limits yet)."""
    raw = mp.config.run_limits
    if not raw:
        return
    declared = policy.floored(raw)
    for r in policy.raised(raw):
        mp.changes.append(apply_change(STEP, "report", policy.RAISED_CODE,
                                       desired={r["field"]: r["applied"]},
                                       note=_raised_note(r)))
    stored = stored or {}
    writes: Dict[str, int] = {}
    for field, want in declared.items():
        have = stored.get(field)
        if have == want:
            continue
        if not _eligible(stored, field):
            mp.changes.append(apply_change(STEP, "report", BY_HAND_CODE, current={field: have},
                                           desired={field: want}, note=BY_HAND_NOTE))
            continue
        writes[field] = want
    if not writes:
        return
    if not writer:
        mp.changes.append(apply_change(STEP, "report", HELD_BACK_CODE, desired=dict(writes),
                                       note=HELD_BACK_NOTE))
        return
    for field, want in writes.items():
        mp.changes.append(apply_change(STEP, "write", WRITE_CODE, current={field: stored.get(field)},
                                       desired={field: want}, note=WRITE_NOTE))
    mp.ops.append(make_op(OP_KIND, mp.name, mp.short_name, {"limits": writes}))
    mp.restart_required = True


def _raised_note(r: Dict) -> str:
    return (f"declared {r['declared']}; raised to the platform default of {r['applied']} "
            "(a declared turn limit never sets an agent below it)")


def _raised_line(entries: List[Dict]) -> Optional[str]:
    if not entries:
        return None
    by_name: Dict[str, List[Dict]] = {}
    for e in entries:
        by_name.setdefault(e["name"], []).append(e)
    listing = "; ".join(f"{n}: {policy.raised_listing(rs)}" for n, rs in by_name.items())
    return (f"Turn limits raised to the platform default ({policy.RAISED_CODE}): {listing}. "
            f"A declared turn limit never sets an agent below "
            f"{min(policy.FLOOR.values())}.")


def summarize_raised(members: Dict) -> Tuple[List[Dict], Optional[str]]:
    """`summary.run_limits.raised` and its warning line. Blocked members are
    not counted: nothing about them runs."""
    entries = [{"name": mp.name, **r} for mp in members.values()
               if mp.verdict != "blocked" for r in policy.raised(mp.config.run_limits)]
    return entries, _raised_line(entries)


def deploy_raised_warning(agent_names: Dict[str, str], agents_config: Dict) -> Optional[str]:
    """Create mode: the members whose declared turn limits are raised to the
    default (`create_agent_internal` raises them and says so per agent)."""
    return _raised_line([{"name": agent_names[short], **r}
                         for short, cfg in agents_config.items() if short in agent_names
                         for r in policy.raised(cfg.run_limits)])


def _listing(limits: Dict[str, int]) -> str:
    return ", ".join(f"{k} {v}" for k, v in limits.items())


def summarize(members: Dict) -> Tuple[List[Dict], Optional[str]]:
    """`summary.run_limits.held_back` and the one warning line. Blocked
    members are not counted: nothing about them runs."""
    held_back: List[Dict] = []
    for mp in members.values():
        if mp.verdict == "blocked":
            continue
        for c in mp.changes:
            if c.field == STEP and c.code == HELD_BACK_CODE:
                held_back.append({"name": mp.name, "run_limits": dict(c.desired or {})})
    if not held_back:
        return held_back, None
    listing = "; ".join(f"{h['name']}: {_listing(h['run_limits'])}" for h in held_back)
    return held_back, (
        f"Run limits not written ({HELD_BACK_CODE}): {HELD_BACK_NOTE}. Held back: {listing}. "
        f"Everything else in the manifest still applies.")


class _Refused(Exception):
    """A write that may no longer land, as `failed[].reason` names it."""


async def run(op, out, attempt) -> None:
    """One member's declared limits: re-read, keep only the fields still
    eligible, compare-and-set on the stored blob."""
    name, short = op.member, op.short_name
    wanted: Dict[str, int] = dict(op.args["limits"])

    def write():
        row = db.get_tool_access_row(name)
        if row is None:
            raise _Refused("agent_not_found: the member's row is gone")
        stored = row["guardrails"]
        moved = sorted(f for f in wanted if stored.get(f) != wanted[f] and not _eligible(stored, f))
        if moved:
            raise _Refused(f"{BY_HAND_CODE}: {', '.join(moved)} was set by hand after the plan "
                           "was read; it was left as it is")
        ok = db.write_tool_access_row(
            name, expected_guardrails_raw=row["guardrails_raw"],
            expected_read_only=row["read_only"],
            guardrails=policy.stored_with_declared(stored, wanted), read_only=row["read_only"])
        if not ok:
            raise _Refused("guardrails_changed: another change to this agent's guardrails "
                           "was saved at the same moment; re-apply")
        return True

    await attempt(name, short, STEP, write, key=list(wanted))


def deploy_hold_back_warning(agent_names: Dict[str, str], agents_config: Dict,
                             current_user) -> Optional[str]:
    """Create mode: the members whose declared limits this caller's create
    will not write (`create_agent_internal` holds them back and logs it)."""
    held = {agent_names[short]: cfg.run_limits for short, cfg in agents_config.items()
            if short in agent_names and cfg.run_limits
            and not may_write(current_user, agent_names[short], creating=True)}
    if not held:
        return None
    listing = "; ".join(f"{n}: {_listing(l)}" for n, l in held.items())
    return (f"Run limits not written ({HELD_BACK_CODE}): {HELD_BACK_NOTE}. Created with the "
            f"default run limits: {listing}.")
