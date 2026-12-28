"""A manifest member's `gates:` — its approval map (trinity-enterprise#1030 CP3).

`gates: {<skill>: {approver, deadline_hours}}` says which of the member's
skills need a person's approval before they run and who approves. Additive,
like every other group: a declared gate the member does not carry as an
explicit row is written, one stored differently is rewritten, and a stored
gate the manifest does not name is reported and NEVER cleared — no call in
this module clears, drops or tombstones a row.

* `read_member` — the snapshot's read (`db.list_agent_skill_gates`, every row,
  tombstones included: a declared gate on a `cleared` tombstone is a write).
* `plan` — pure over what was read. A declared gate equal to the stored
  explicit row is in sync before any verdict (#4132); every other one is
  validated through the gate map's own
  public `validate_gate_changes`, so the dry run reports exactly the refusal
  the write would give (`invalid_skill_name`, `invalid_approver`,
  `approver_unavailable`, `unknown_role`, `invalid_deadline`) as blockers.
  ent#881's reachability answer (`approver_unassigned`, `approver_not_shared`)
  rides as the change's `note`, a warning on the write surface too — never a
  silent pass, never a refusal.
* `run` — the executor's writes, each through `skill_gate_map_service.set_gate`
  with `trigger="apply"`, so gate admission (ent#753, ent#848, ent#881), the
  marker ordering contract (#752) and the audit row are the route's own.
  Runs BEFORE the skill phases (ent#753: gated before delivered). A write
  that fails on a skill the member ALREADY holds (trinity-enterprise#1043)
  holds nothing back — there is no skill op to hold. With no gate in force
  and `apply_unassign_on_failed_gate` on (the default, trinity-enterprise#1068)
  the run unassigns the skill, as a person's unassign
  (`skill_assignment_service.unassign_and_remove`), and says so
  (`skill_unassigned_gate_failed`): no gate, no skill. That is the one named
  exception to "apply never revokes"; it clears no gate — there is none.
  Otherwise the run says what is left running: the skill with no approval
  gate (`skill_runs_ungated`, plus one top-level warning line — the switch is
  off, or the skill is held through a set, `skill_held_via_set`) or under the
  gate stored before (`previous_gate_stands`, always report-only).
* `deploy` / `deploy_hold_back_warning` — create mode's phase, before skills.
  `deploy_system` is agent-callable through `agents.manage`, so an agent key
  writes gates only if it holds `skills.manage` — the gate routes' own
  capability (T8) — and is told what was held back; a key the capability
  refuses is held back the same way, never a blocker.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Set, Tuple

from database import db
from db.skill_gates import ORIGIN_CLEARED, ORIGIN_SET
from services import skill_gate_map_service, skill_gate_service
from services.skill_gate_map_service import SkillGateMapRefused

STEP = "gates"
OP_KIND = "gate_set"
GATE_FIELDS = ("approver", "deadline_hours")
APPLY_TRIGGER = "apply"
DEPLOY_TRIGGER = "deploy"
UNDECLARED_NOTE = ("apply never clears a gate; clear it by hand in the agent's Skills tab "
                   "if it is unwanted")
_REACH_NOTES = {
    "unfilled": ("approver_unassigned: nobody fills this approver on the agent right now, so "
                 "a gated run would be refused until someone does"),
    "not_shared": ("approver_not_shared: the people this approver names can't open the "
                   "agent, so they would never see an approval; share the agent with them"),
}
#: #4130: `set_gate` stored the row but could not write the running agent's marker.
MARKER_NOTE = ("the gate is stored; the running agent's marker could not be written, so the "
               "hook fails open until the next check heals it")
#: trinity-enterprise#1043: the gate write failed on a skill the member already
#: holds. "Held" is decided at plan time from the snapshot's read under the
#: lock; "runs ungated" means no live gate row, the one thing admission reads.
UNGATED_CODE = "skill_runs_ungated"
PREVIOUS_GATE_CODE = "previous_gate_stands"
UNGATED_NOTE = ("the skill keeps running with no approval gate until one exists. Fix the "
                "gate and re-apply, set it by hand in the agent's Skills tab (or "
                "set_skill_gate), or unassign the skill by hand")
PREVIOUS_GATE_NOTE = ("apply does not unassign a skill a stored gate still covers: the gate "
                      "stored before still applies until the rewrite lands. Fix the gate and "
                      "re-apply, or set it by hand in the agent's Skills tab (or set_skill_gate)")
#: trinity-enterprise#1068: the switch, and what a failed gate on a held skill leads to.
SWITCH = "apply_unassign_on_failed_gate"
SKILLS_STEP = "skills"
UNASSIGNED_CODE = "skill_unassigned_gate_failed"
VIA_SET_CODE = "skill_held_via_set"
UNASSIGNED_NOTE = ("its declared gate was not written, so apply unassigned it (no gate, no "
                   "skill); a run that loaded it before the removal finishes with it. Fix the "
                   "gate, re-declare the skill under `skills:` if it is not there, and re-apply: "
                   "the next apply holds the assignment back until the gate lands")
VIA_SET_NOTE = ("not unassigned: an assigned skill set brings it, and an unassign would take "
                "the set's other skills too. Fix the gate and re-apply, set it by hand in the "
                "agent's Skills tab (or set_skill_gate), or unassign the set by hand")


def declared(cfg) -> Dict[str, Dict[str, Any]]:
    """The member's declared gates, as the parser stored them."""
    return dict(cfg.gates or {})


def read_member(name: str) -> Dict[str, dict]:
    """Every stored gate row of a live member by skill key — tombstones
    included, so the plan can tell a cleared row from an absent one. Raises
    on a failed read."""
    return {r["skill_name"]: dict(r) for r in db.list_agent_skill_gates(name)}


def read_held_skills(name: str) -> Set[str]:
    """Every skill the member holds, casefolded — individually assigned and
    set-derived alike, the gate map's own population (trinity-enterprise#1043).
    Raises on a failed read; the snapshot turns that into a blocker (P-B)."""
    return {str(s).casefold() for s in db.get_agent_skill_names(name)}


def read_held_via_sets(name: str) -> Set[str]:
    """The held skills an assigned set names, casefolded
    (trinity-enterprise#1068). Raises on a failed read."""
    from services import skill_set_service
    return {str(s).casefold() for s in skill_set_service.via_sets_map(name)}


def _consequence_note(skill: str, *, live, unassign: bool, via_set: bool) -> str:
    """What a dry run says a failed write on a held skill would lead to."""
    if live is not None:
        return f"if this rewrite fails, the gate stored before still applies to '{skill}'"
    if via_set:
        return (f"if this gate's write fails, '{skill}' stays assigned (a skill set brings it) "
                "and runs with no approval gate")
    if unassign:
        return f"if this gate's write fails, '{skill}' is unassigned ({SWITCH})"
    return (f"if this gate's write fails, '{skill}' stays assigned and runs with no approval "
            f"gate ({SWITCH} is off)")


def export_member(name: str) -> Dict[str, Dict[str, Any]]:
    """The member's explicit gates as the manifest declares them: `approver`
    always, `deadline_hours` when set. Library defaults and tombstones are
    not target state. Raises on a failed read."""
    out: Dict[str, Dict[str, Any]] = {}
    for key, row in sorted(read_member(name).items()):
        if row["origin"] != ORIGIN_SET:
            continue
        spec: Dict[str, Any] = {"approver": row["approver"]}
        if row["deadline_hours"] is not None:
            spec["deadline_hours"] = row["deadline_hours"]
        out[key] = spec
    return out


def _public(row: dict) -> Dict[str, Any]:
    return {"skill": row["skill_name"], "approver": row["approver"],
            "deadline_hours": row["deadline_hours"]}


def _reach_note(name: str, approver: str) -> Optional[str]:
    why = skill_gate_service.approver_reason(name, approver)
    return _REACH_NOTES.get(why) if why else None


class _Refused(Exception):
    """A service refusal, as `failed[].reason` names it: `<code>: <message>`."""


def plan(mp, *, stored: Optional[Dict[str, dict]], blockers: List,
         apply_change, apply_blocker, make_op,
         skill_names: Optional[Set[str]] = None, via_sets: Optional[Set[str]] = None,
         unassign_on_failure: bool = True) -> None:
    """Changes, ops and blockers for one member. `stored` is None for a member
    apply will create (it carries nothing yet). `skill_names` is what the
    member holds (trinity-enterprise#1043): a `gate_set` op on a held skill
    carries `held=True` and the gate in force (`live`), so a failed write can
    say what it leaves running. trinity-enterprise#1068: it also carries
    `held_via_sets` (a set names it, from `via_sets`) and `unassign` (the
    snapshot's switch), so the run's consequence is decided here, and the
    change's note says it ahead of time."""
    cfg = mp.config
    if cfg.gates is None:
        return
    name, short = mp.name, mp.short_name
    rows = stored or {}
    held_skills = skill_names if stored is not None and skill_names else set()
    declared_keys = set()
    for skill, spec in declared(cfg).items():
        # #4132: a declared gate equal to the stored explicit row (approver
        # equal; deadline omitted or equal) is never written, so the validator
        # does not judge it — an approver this install can no longer resolve
        # is still the member's gate, in sync.
        held = rows.get(skill)
        if (held is not None and held["origin"] == ORIGIN_SET
                and spec.get("approver") == held["approver"]
                and spec.get("deadline_hours", held["deadline_hours"]) == held["deadline_hours"]):
            declared_keys.add(skill)
            continue
        changes = {k: spec[k] for k in GATE_FIELDS if k in spec}
        try:
            key, fields = skill_gate_map_service.validate_gate_changes(name, skill, changes)
        except SkillGateMapRefused as e:
            blockers.append(apply_blocker(
                e.code, name, e.message,
                f"Fix the gate on '{skill}' in the manifest: the gate map accepts 'primary', "
                f"'approver' where the install resolves it, or a canon role the roster names, "
                f"and a whole number of hours."))
            continue
        declared_keys.add(key)
        row = rows.get(key)
        live = row if row and row["origin"] != ORIGIN_CLEARED else None
        # What `set_gate` stores: an omitted field keeps the explicit row's value.
        approver = fields.get("approver", live["approver"] if live else "primary")
        deadline = fields["deadline_hours"] if "deadline_hours" in fields else (
            live["deadline_hours"] if live else None)
        desired = {"skill": key, "approver": approver, "deadline_hours": deadline}
        if live and live["origin"] == ORIGIN_SET and (
                live["approver"], live["deadline_hours"]) == (approver, deadline):
            continue
        current = ({"approver": live["approver"], "deadline_hours": live["deadline_hours"],
                    "origin": live["origin"]} if live else None)
        note = _reach_note(name, approver) if stored is not None else None
        held_now = key.casefold() in held_skills
        via_set = held_now and key.casefold() in (via_sets or set())
        if held_now:
            consequence = _consequence_note(key, live=live, unassign=unassign_on_failure,
                                            via_set=via_set)
            note = f"{note}; {consequence}" if note else consequence
        mp.changes.append(apply_change(
            STEP, "write", "gate_differs" if live else "gate_missing",
            current=current, desired=desired, note=note))
        mp.ops.append(make_op(OP_KIND, name, short, {
            "skill": key, "changes": fields,
            "held": held_now, "held_via_sets": via_set,
            "unassign": bool(unassign_on_failure),
            "live": _public(live) if live else None}))
    undeclared = [_public(r) for k, r in sorted(rows.items())
                  if k not in declared_keys and r["origin"] != ORIGIN_CLEARED]
    if stored is not None and undeclared:
        mp.changes.append(apply_change(STEP, "report", "gate_undeclared",
                                       current=undeclared, note=UNDECLARED_NOTE))


def _context(actor, trigger: str, request) -> skill_gate_map_service.GateContext:
    return skill_gate_map_service.gate_context(
        actor, trigger=trigger,
        ip=request.client.host if request is not None and request.client else None,
        endpoint=request.scope.get("path") if request is not None else None,
        request_id=getattr(request.state, "request_id", None) if request is not None else None)


async def run(op, actor, out, attempt, *, request, apply_change) -> None:
    """One `gate_set` op, through the gate map's own write."""
    name, short, skill = op.member, op.short_name, op.args["skill"]
    result: Dict = {}

    async def write():
        try:
            result.update(await skill_gate_map_service.set_gate(
                name, skill, changes=dict(op.args["changes"]),
                ctx=_context(actor, APPLY_TRIGGER, request), keep_unreachable=True))
        except SkillGateMapRefused as e:
            raise _Refused(f"{e.code}: {e.message}") from e
        return True

    if not await attempt(name, short, STEP, write, key=skill):
        if op.args.get("held"):
            # The gate failure is the last row; read it before a second write
            # can append one.
            failure = out.failed[-1]
            if not await _unassign_held_skill(op, actor, out, attempt, failure,
                                              request=request, apply_change=apply_change):
                _held_skill_not_gated(op, out, apply_change, failure)
        return
    out.gates_unlanded.discard((name, skill))
    # ent#881: the write surface's warning is a report here — a gate whose
    # approver reaches nobody was saved, and the run says so.
    for warning in result.get("warnings") or []:
        if warning in ("approver_unassigned", "approver_not_shared"):
            out.extra_changes.setdefault(name, []).append(apply_change(
                STEP, "report", warning, current=result["gate"]["approver"], desired=[skill],
                note=_REACH_NOTES["not_shared" if warning == "approver_not_shared" else "unfilled"]))
        elif warning == "marker_not_written":
            out.extra_changes.setdefault(name, []).append(apply_change(
                STEP, "report", "gate_marker_not_written", desired=[skill], note=MARKER_NOTE))


def _gate_row_stored(name: str, skill: str) -> Optional[bool]:
    """Is a live gate row stored for `skill` now? None when it cannot be read."""
    try:
        row = read_member(name).get(skill)
    except Exception:  # noqa: BLE001 — unknown: the caller unassigns nothing
        return None
    return row is not None and row["origin"] != ORIGIN_CLEARED


async def _unassign_held_skill(op, actor, out, attempt, failure, *, request,
                               apply_change) -> bool:
    """trinity-enterprise#1068: the gate on a held skill with no gate in force
    was not written; with the switch on, unassign the skill (no gate, no
    skill). Returns True when the result has said everything about the skill
    — unassigned, or a gate row found stored after all — and False when the
    ent#1043 report still describes it: the switch is off, a gate is in force,
    a set holds it, the re-read failed, or the unassign was refused (its own
    `failed[]` row)."""
    from services import skill_assignment_service

    name, short, skill = op.member, op.short_name, op.args["skill"]
    if not op.args.get("unassign") or op.args.get("live") is not None:
        return False
    if op.args.get("held_via_sets"):
        out.extra_changes.setdefault(name, []).append(apply_change(
            STEP, "report", VIA_SET_CODE, desired=[skill], note=VIA_SET_NOTE))
        return False
    # A write that raised after its row landed must not unassign a gated skill.
    stored = _gate_row_stored(name, skill)
    if stored:
        failure.reason += (f"; its gate row is stored all the same, so '{skill}' stays assigned "
                           "and gated; re-apply to confirm")
        out.gates_unlanded.discard((name, skill))
        return True
    if stored is None:
        return False
    result: Dict = {}

    async def unassign():
        result.update(await skill_assignment_service.unassign_and_remove(
            name, skill, actor, request, keep_set_held=True))
        if result.get("retained_via_sets"):
            raise _Refused(f"skill_retained_via_set: '{skill}' is now brought by set "
                           f"{', '.join(result['retained_via_sets'])}, so it was not unassigned")
        if not result.get("removed"):
            raise _Refused(f"skill_not_assigned: '{skill}' was no longer assigned to '{name}'")
        return True

    if not await attempt(name, short, SKILLS_STEP, unassign, key=skill):
        return False
    reason = failure.reason
    failure.reason += f"; '{skill}' was unassigned from '{name}' because its gate was not written"
    out.extra_changes.setdefault(name, []).append(apply_change(
        SKILLS_STEP, "write", UNASSIGNED_CODE, current=None, desired=[skill],
        note=UNASSIGNED_NOTE))
    removal = result.get("removal") or {}
    if removal.get("status") == "completed":
        out.warnings.append(
            f"'{name}': '{skill}' was unassigned because the manifest's gate on it was not "
            f"written ({reason}).")
        return True
    why = removal.get("reason") or removal.get("status") or "not removed"
    failure.reason += (f"; its package removal is pending ({why}), so it can still load until "
                       "the agent's next start")
    out.extra_changes[name].append(apply_change(
        STEP, "report", UNGATED_CODE, current=None, desired=[skill], note=UNGATED_NOTE))
    out.warnings.append(
        f"'{name}': '{skill}' was unassigned, but its package stays on the agent until its "
        f"next start and can run with no approval gate meanwhile; the manifest's gate was "
        f"not written ({reason}).")
    return True


def _held_skill_not_gated(op, out, apply_change, failure) -> None:
    """trinity-enterprise#1043: `attempt` recorded the failed write as
    `out.failed[-1]`; the member already holds the skill, so nothing holds it
    back. Say what is running: the consequence is appended to that failure's
    reason (the create-not-tagged precedent, `<code>:` prefix kept), the member
    gets a report change, and an ungated skill gets one top-level warning line
    after the held-back grant and seat lines. A write that raised AFTER its
    row landed reads as not written — the safe direction; re-apply shows the
    truth. Nothing here unassigns (trinity-enterprise#1068 decides that
    before this runs)."""
    name, skill, live = op.member, op.args["skill"], op.args.get("live")
    assert (failure.name, failure.step, failure.key) == (name, STEP, skill), failure
    reason = failure.reason
    if live is None:
        failure.reason += f"; '{skill}' stays assigned and runs with NO approval gate"
        out.extra_changes.setdefault(name, []).append(apply_change(
            STEP, "report", UNGATED_CODE, current=None, desired=[skill], note=UNGATED_NOTE))
        out.warnings.append(
            f"'{name}': '{skill}' is assigned and runs with no approval gate; the manifest's "
            f"gate was not written ({reason}).")
    else:
        failure.reason += (f"; '{skill}' stays assigned and still runs under its previous "
                           f"gate (approver {live['approver']})")
        out.extra_changes.setdefault(name, []).append(apply_change(
            STEP, "report", PREVIOUS_GATE_CODE, current=live, desired=[skill],
            note=PREVIOUS_GATE_NOTE))


def _wanted(agent_names: Dict[str, str], agents_config: Dict) -> Dict[str, Dict[str, Dict]]:
    return {agent_names[short]: declared(cfg) for short, cfg in agents_config.items()
            if short in agent_names and cfg.gates}


def skill_key(member: str, skill: str) -> str:
    """The stored gate key of a skill name; the name itself when it is not one."""
    try:
        return skill_gate_map_service.validate_gate_changes(member, skill, {})[0]
    except SkillGateMapRefused:
        return skill


def declared_keys(agent_names: Dict[str, str], agents_config: Dict) -> Set[Tuple[str, str]]:
    """Every `(member, gate key)` a deploy declares. Deploy starts from this set
    and removes what lands, so anything it never reached still counts as not
    written (ent#753: gated before delivered, failing closed)."""
    return {(name, skill_key(name, skill))
            for name, gates in _wanted(agent_names, agents_config).items() for skill in gates}


def unlanded_in(member: str, skills, unlanded: Set[Tuple[str, str]]) -> List[str]:
    """The names in `skills` whose declared gate on `member` did not land."""
    return [s for s in skills if (member, skill_key(member, s)) in unlanded]


def not_written_reason(skills: List[str]) -> str:
    return (f"gate_not_written: the declared gate on {', '.join(skills)} was not written, "
            "so this would run with no approval; fix the gate and re-apply")


def preview_warnings(agent_names: Dict[str, str], agents_config: Dict) -> List[str]:
    """What the deploy dry run says about gate values, through the write's own
    validator. A warning and not a blocker because a real deploy is best-effort
    here: it creates the member and holds the skill back."""
    warnings: List[str] = []
    for name, gates in _wanted(agent_names, agents_config).items():
        for skill, spec in gates.items():
            changes = {k: spec[k] for k in GATE_FIELDS if k in spec}
            try:
                skill_gate_map_service.validate_gate_changes(name, skill, changes)
            except SkillGateMapRefused as e:
                warnings.append(f"Gate on '{skill}' would not be written for '{name}': {e.code} "
                                f"({e.message}). The skill would not be assigned.")
    return warnings


def deploy_hold_back_warning(agent_names: Dict[str, str], agents_config: Dict,
                             current_user) -> Optional[str]:
    """Create mode's gate (T8): a caller the gate routes' capability refuses
    writes no gate and is told which were held back."""
    from db.capability_grants import CAPABILITY_SKILLS_MANAGE
    from dependencies import capability_refusal
    wanted = _wanted(agent_names, agents_config)
    if not wanted:
        return None
    refusal = capability_refusal(current_user, CAPABILITY_SKILLS_MANAGE)
    if refusal is None:
        return None
    listing = "; ".join(f"{n}: {', '.join(g)}" for n, g in wanted.items())
    return (f"Gates not written: this key does not hold {CAPABILITY_SKILLS_MANAGE} "
            f"({refusal[0]}). Held back: {listing}.")


async def deploy(agent_names: Dict[str, str], agents_config: Dict, current_user,
                 request, *, unlanded: Optional[Set[Tuple[str, str]]] = None) -> List[str]:
    """Create mode's `gates:` phase, before skills: best-effort, one warning
    per refusal, never past the gate above. A gate that lands leaves `unlanded`;
    the skill phase holds back whatever is still in it."""
    warning = deploy_hold_back_warning(agent_names, agents_config, current_user)
    if warning is not None:
        return [warning]
    warnings: List[str] = []
    for name, gates in _wanted(agent_names, agents_config).items():
        for skill, spec in gates.items():
            changes = {k: spec[k] for k in GATE_FIELDS if k in spec}
            try:
                result = await skill_gate_map_service.set_gate(
                    name, skill, changes=changes,
                    ctx=_context(current_user, DEPLOY_TRIGGER, request), keep_unreachable=True)
            except SkillGateMapRefused as e:
                warnings.append(f"Gate on '{skill}' not written for '{name}': {e.code} ({e.message})")
                continue
            if unlanded is not None:
                unlanded.discard((name, skill_key(name, skill)))
            for w in result.get("warnings") or []:
                if w in ("approver_unassigned", "approver_not_shared"):
                    warnings.append(f"Gate on '{skill}' for '{name}': {w}.")
                elif w == "marker_not_written":
                    warnings.append(f"Gate on '{skill}' for '{name}': marker_not_written — {MARKER_NOTE}.")
    return warnings
