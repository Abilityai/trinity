"""Objective ↔ metric join — target vs actual, with freshness (ent#666).

The ONE place the platform answers "what is this agent supposed to move, where
is it now, and is that number still true?". An objective (Tandem framework
§3.4) names a metric **by name**; the declared-metric registry (ent#477) says
what that name means; the point store (ent#478) says what it currently reads;
`metric_read_service.freshness` says whether to believe it. This module is the
join of those four, and it is the only one — the role card (ent#527 / #2927),
the project view (ent#661 v3) and proactivity (ent#605) all consume it rather than
each growing their own.

**Files are truth; this is a projection** (framework E7/E13). Objectives are
read out of the agent's own container on every request, through the same agent
door the Files tab uses. Nothing is copied platform-side, so a stopped agent
answers `unavailable: agent_stopped` rather than a number that was true once.

## The grammar it reads (framework §3.4)

```yaml
schema_version: 1
id: q4-close-rate
statement: Lift close rate to 35% by the end of Q4.
horizon: day | week | month | quarter | year
owner: role:revenue-lead
supporting_agents: [sales-companion]
metrics:
  - name: close_rate          # the registry's metrics[].name — by NAME
    direction: up | down | hold
    target: 35
    by: 2026-12-31
status: active | achieved | dropped
review_by: 2026-10-15
```

Unknown keys are tolerated and never fatal (the ent#477 reader rule). Only
`status: active` objectives are joined; a file with no `status` is read as
active, and anything outside the enum is read as not-active and excluded.

## Never a blank

Every failure is a NAMED finding carrying a sentence a person can act on — an
objective that names a metric nobody declared, a file that will not parse, two
declared directions that disagree. The one thing this module will not do is
render an empty cell where a number was expected: that is how "we are measuring
it" survives having stopped measuring it.

## What `gap.status` means

**Position relative to target given direction — never pace** (TD-3). `behind`
says the number is on the wrong side of the target right now; it does NOT say
the agent is late against `by`. `by` and `horizon` ride every row so a consumer
that wants a pace judgment can compute one; nothing here does.

`hold` is its own arm: a metric the objective wants held AT a value is
`on_target` within `tolerance` (default: exact equality) and `off_target`
otherwise, with the signed delta. `behind` / `ahead` are never emitted for a
`hold`, because there is no good side to be on.

The objective file's `hold` reaches the wire as the registry's own
`direction: "neutral"` — `direction` ranges over the registry's three values
and nothing else, so a direction-aware formatter written against the registry
keeps working — with `direction_source: "objective"` telling a declared hold
apart from a registry that simply never said.

## Stale is orthogonal to gap

A stale metric still gets its gap computed, with `stale: true` beside it. The
card renders "7 / 12 · stale"; ent#605 refuses to act on it. The join reports,
the consumer decides — collapsing a stale metric to `not_computable` would hide
the number the card exists to show.

HTTP-free (Invariant #1): the router owns status codes; nothing here raises for
transport. Store failures propagate (the route maps them to 503); agent-door
failures are named fields on a successful read.
"""
from __future__ import annotations

import asyncio
import logging
import math
import re
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

from services.metric_read_service import STALE_RULE, latest_by_metric
from utils.helpers import to_utc_iso

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Bounds on what crosses from author-controlled files into a response.
# `template.yaml` and `objectives/*.yaml` are agent-writable, so a
# prompt-injected agent is an author here.
# ---------------------------------------------------------------------------

#: Objectives returned. The cap is on the OUTPUT, after the concern filter —
#: capping the listing first (the #2927 shape) hides an agent's own objective
#: behind twenty foreign ones in a shared fleet canon.
MAX_OBJECTIVES = 20
#: File names read before the filter runs. The bound on the fan-out.
MAX_OBJECTIVE_FILES_SCANNED = 100
MAX_METRICS_PER_OBJECTIVE = 12
MAX_SUPPORTING_AGENTS = 50
MAX_TEXT = 400
#: Concurrent objective reads in flight. Deliberately small: the agent-server
#: is single-process and `AgentClient`'s circuit trips at three failures, so a
#: wide fan-out against a sick agent would open the circuit that chat rides on.
READ_CONCURRENCY = 2
#: Wall clock for the whole objective fan-out. The abort only fires on typed
#: transport death, so an agent-server that answers SLOWLY rather than not at
#: all would otherwise hold a backend task for up to
#: `MAX_OBJECTIVE_FILES_SCANNED / READ_CONCURRENCY` reads while the limiter
#: keeps admitting new fan-outs behind it. A part answer with `objectives_dir:
#: "timeout"` is the honest one.
OBJECTIVES_READ_BUDGET_SEC = 30.0
#: Per objective-file read. An objective file is a few hundred bytes, so a read
#: that has not answered in five seconds is not going to.
OBJECTIVE_READ_TIMEOUT_SEC = 5.0

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PATH_SEG_RE = re.compile(r"^[A-Za-z0-9._-]+$")

#: The registry's "no opinion" value, and the wire value a declared `hold`
#: resolves to. The comparison it selects is the hold arm of `gap()`.
NEUTRAL_DIRECTION = "neutral"
#: The objective file's direction vocabulary, mapped onto the REGISTRY's
#: vocabulary — the only one that reaches the wire. `hold` is the registry's
#: `neutral` **declared on purpose**, which is exactly what an absent registry
#: `direction` cannot be told apart from — hence `direction_source`. Emitting a
#: fourth value here would break every formatter written against the three.
_OBJECTIVE_DIRECTIONS = {"up": "up_good", "down": "down_good",
                         "hold": NEUTRAL_DIRECTION}
#: Registry directions that carry an opinion. `neutral` is the column default,
#: so it is read as "no opinion", never as "hold".
_REGISTRY_DIRECTIONS = {"up_good", "down_good"}

ACTIVE_STATUS = "active"


# ---------------------------------------------------------------------------
# Pure helpers — module top, no db / docker import at call time
# ---------------------------------------------------------------------------

def _text(value: Any, cap: int = MAX_TEXT) -> Optional[str]:
    if value is None:
        return None
    s = str(value).strip()
    return s[:cap] if s else None


def _safe_id(value: Any) -> Optional[str]:
    s = _text(value, 64)
    return s if s and _ID_RE.match(s) else None


def finite_number(value: Any) -> Optional[float]:
    """A YAML scalar that may be compared, or None.

    `bool` is excluded (`isinstance(True, int)` is True, and `true` is not 1),
    and so are `.nan` / `.inf`, which YAML accepts, the hardened loader passes
    through, and `json.dumps` emits as bare `NaN` / `Infinity` — which is not
    JSON, so `JSON.parse` throws and the consumer renders a blank card. A
    non-number is not an error here: it is kept as `target_text`.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    return value


def canon_root(template: Any) -> Optional[str]:
    """`x-canon.clone_path` (default `canon`), validated as a plain segment chain.

    Author-controlled and it reaches a file read, so every segment must match
    `_PATH_SEG_RE` and `..` is refused outright.
    """
    xc = template.get("x-canon") if isinstance(template, dict) else None
    raw = (xc.get("clone_path") if isinstance(xc, dict) else None) or "canon"
    raw = str(raw).strip().strip("/")
    if not raw or any(not _PATH_SEG_RE.match(seg) or seg == ".."
                      for seg in raw.split("/")):
        return None
    return raw


def owned_seat_ids(role_id: Any) -> Tuple[str, ...]:
    """The seat ids an agent owns objectives through, as a tuple of valid ids.

    trinity-enterprise#812: an agent owns through the seat it HOLDS, or — a
    companion — the seats its assigned people hold (a shared companion owns the
    union). Callers pass one id, a sequence of ids, or None; invalid ids drop.
    """
    if role_id is None:
        return ()
    values = [role_id] if isinstance(role_id, str) else list(role_id)
    out: List[str] = []
    for v in values:
        sid = _safe_id(v)
        if sid and sid not in out:
            out.append(sid)
    return tuple(out)


def _owner_key(owner: Any) -> str:
    """An objective's `owner:` (or a seat's `role:<id>`) as it is compared:
    without case. A role id reaches the people seated in it whatever its case
    (an ask stores it lower-cased, the seat record keeps it as written), so
    ownership follows the same rule. Compared exactly, a seat recorded as
    `Head-Of-Sales` reached its people and owned nothing under
    `owner: role:head-of-sales`."""
    return (_text(owner, 128) or "").lower()


def objective_concerns(obj: dict, role_id: Any, agent_name: str) -> bool:
    """An objective belongs to this agent when one of its seats owns it or it
    supports it.

    Framework §3.4: `owner: role:<id>`, `supporting_agents: [<agent name>]`.
    `role_id` is one seat id or several (see `owned_seat_ids`). An agent with no
    seat has no owned objectives — it can still support.

    `supporting_agents` is read as before but FROZEN (trinity-enterprise#812):
    it puts Trinity agent names into canon, and nothing new is built on it.
    """
    owner = _owner_key(obj.get("owner"))
    if any(owner == _owner_key(f"role:{sid}") for sid in owned_seat_ids(role_id)):
        return True
    return agent_name in (obj.get("supporting_agents") or [])


def objective_is_active(obj: dict) -> bool:
    """Only `status: active` objectives are joined (orchestrator ruling).

    A missing status reads as active — the reader-tolerance rule, and the
    oldest canon files predate the field. A value outside the enum reads as
    NOT active: an unrecognised state is not a licence to keep nagging.
    """
    status = obj.get("status")
    return status is None or status == ACTIVE_STATUS


def resolve_direction(
    registry_direction: Any,
    objective_direction: Any,
    *,
    guard: bool = False,
) -> Tuple[Optional[str], str, bool]:
    """(direction, direction_source, mismatch) — which way is good (TD-2).

    The registry wins when it has an opinion, because it is the platform's own
    declaration of what the metric means. But `neutral` is the column's
    DEFAULT, indistinguishable from a template that never said — and no bundled
    template declares `direction:` — so a registry `neutral` falls through to
    the objective file's `up` / `down` / `hold` rather than making every gap
    uncomputable on day one.

    The value returned is always one the REGISTRY could have produced —
    `up_good`, `down_good` or `neutral` — never the objective file's own word:
    a declared `hold` resolves to `neutral` with `direction_source:
    "objective"`, so a consumer formatting by registry direction needs no
    fourth case and `direction_source` still tells the two neutrals apart.

    Two directions that both speak and disagree is a `direction_mismatch`
    finding; the registry still wins. Neither speaking leaves `None`, which the
    gap reports as `no_direction` with a finding naming the one-line fix.

    A guard metric (ent#731) is always a hold, whatever either side says: it is
    a number that must not move while the objective's own metrics are pursued,
    so it has no good side and its registry direction belongs to the metric's
    OTHER uses, not this one.
    """
    if guard:
        return NEUTRAL_DIRECTION, "objective", False
    registry = registry_direction if registry_direction in _REGISTRY_DIRECTIONS else None
    declared = _OBJECTIVE_DIRECTIONS.get(
        (objective_direction or "").strip().lower()
        if isinstance(objective_direction, str) else "")

    if registry:
        # A declared `hold` against a registry `up_good` is two opinions, not
        # one opinion and a silence.
        mismatch = bool(declared) and declared != registry
        return registry, "registry", mismatch
    if declared:
        return declared, "objective", False
    return None, "none", False


def gap(
    target: Any,
    actual: Any,
    direction: Optional[str],
    *,
    tolerance: Any = None,
) -> Dict[str, Any]:
    """Position of `actual` relative to `target`, given `direction`.

    Never pace (TD-3). `delta = actual − target`, signed, numeric only.

    * `up_good`   → `behind` when below the target, `ahead` when above
    * `down_good` → the mirror
    * `neutral`   → the **hold** arm: `on_target` within `tolerance` (default:
      exact), else `off_target`. Never `behind` / `ahead`: there is no good
      side. Only a declared `hold` reaches here — a registry `neutral` is read
      as silence upstream (`resolve_direction`) and arrives as `None`.
    * no direction / no target / a non-numeric either side → `not_computable`
      with the reason named.
    """
    target_n = finite_number(target)
    if target_n is None:
        return {"status": "not_computable", "delta": None,
                "reason": "non_numeric" if target is not None else "no_target"}
    if actual is None:
        return {"status": "not_computable", "delta": None,
                "reason": "no_points"}
    actual_n = finite_number(actual)
    if actual_n is None:
        return {"status": "not_computable", "delta": None,
                "reason": "non_numeric"}
    if direction is None:
        return {"status": "not_computable", "delta": None,
                "reason": "no_direction"}

    delta = actual_n - target_n

    if direction == NEUTRAL_DIRECTION:
        band = finite_number(tolerance)
        band = abs(band) if band is not None else 0.0
        status = "on_target" if abs(delta) <= band else "off_target"
        return {"status": status, "delta": delta, "reason": None}

    if delta == 0:
        return {"status": "on_target", "delta": 0.0, "reason": None}
    if direction == "up_good":
        return {"status": "behind" if delta < 0 else "ahead",
                "delta": delta, "reason": None}
    if direction == "down_good":
        return {"status": "behind" if delta > 0 else "ahead",
                "delta": delta, "reason": None}
    # An unknown direction is a silence, not an opinion.
    return {"status": "not_computable", "delta": delta,
            "reason": "no_direction"}


def _finding(code: str, message: str, *, objective_id: Optional[str] = None,
             metric: Optional[str] = None,
             path: Optional[str] = None) -> Dict[str, Any]:
    return {"code": code, "objective_id": objective_id, "metric": metric,
            "path": path, "message": message}


def _parse_metric_list(
    items: List[Any],
    role: str,
    metrics: List[Dict[str, Any]],
    seen: set,
    findings: List[Dict[str, Any]],
    *,
    obj_id: str,
    path: str,
) -> None:
    """Append one list's valid entries to `metrics`, tagged `role`.

    Each list has its own `MAX_METRICS_PER_OBJECTIVE` cap, so a full set of
    primaries cannot crowd the guards out. `seen` spans both lists, and
    primaries are parsed first, so a name in both is kept as the primary.
    """
    key = "guard_metrics" if role == "guard" else "metrics"
    taken = 0
    for item in items:
        if taken >= MAX_METRICS_PER_OBJECTIVE:
            break
        if not isinstance(item, dict):
            findings.append(_finding(
                "metric_name_invalid",
                f"objective `{obj_id}` has a {key}: entry that is not a "
                "mapping — each entry is {name, direction, target, by}.",
                objective_id=obj_id, path=path))
            continue
        name = _safe_id(item.get("name"))
        if not name:
            findings.append(_finding(
                "metric_name_invalid",
                f"objective `{obj_id}` names a metric that is not a valid "
                "metric name — use the name from the agent's template.yaml "
                "`metrics:` block.",
                objective_id=obj_id, path=path))
            continue
        if name in seen:
            primary = next((m for m in metrics if m["name"] == name), None)
            message = (
                f"objective `{obj_id}` lists metric `{name}` as both a metric "
                "and a guard — it is kept as a metric and the guard entry is "
                "ignored."
                if role == "guard" and primary and primary["role"] == "primary"
                else f"objective `{obj_id}` lists metric `{name}` more than "
                     "once — the first entry is used and the rest ignored.")
            findings.append(_finding("metric_duplicate", message,
                                     objective_id=obj_id, metric=name,
                                     path=path))
            continue
        seen.add(name)
        taken += 1
        target_raw = item.get("target")
        metrics.append({
            "name": name,
            "role": role,
            "target": finite_number(target_raw),
            "target_text": (None if finite_number(target_raw) is not None
                            else _text(target_raw, 64)),
            "tolerance": finite_number(item.get("tolerance")),
            "by": _text(item.get("by"), 32),
            "direction": _text(item.get("direction"), 16),
        })


def parse_objective(
    doc: Any,
    *,
    path: str,
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """(objective, findings) from one parsed YAML document.

    Everything author-controlled is bounded here, once, so no downstream
    consumer has to remember to. A document that is not a mapping is a
    `objective_invalid` finding with its path — never a silent `continue`,
    which is how an objective disappears from a card that claims to show them
    all.
    """
    fallback_id = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    if not isinstance(doc, dict):
        return None, [_finding(
            "objective_invalid",
            f"{path} is not a YAML mapping — an objective file is a mapping "
            "with id / statement / metrics (framework §3.4).",
            objective_id=_safe_id(fallback_id), path=path)]

    findings: List[Dict[str, Any]] = []
    raw_id = doc.get("id")
    declared_id = _safe_id(raw_id)
    obj_id = declared_id or _safe_id(fallback_id) or fallback_id[:64]
    if raw_id is not None and declared_id is None:
        # A MISSING id falling back to the filename is the deliberate,
        # documented behaviour. An id the author WROTE and that this read
        # refused is different: the ent#661 v3 project view keys objectives by id across agents, so
        # the author has to learn the canonical id is not the one they typed.
        findings.append(_finding(
            "objective_id_invalid",
            f"objective file {path} declares id `{_text(raw_id, 64)}`, which "
            f"is not a valid id — `{obj_id}` (from the file name) is used "
            "instead. An id is letters, digits, dot, dash and underscore, up "
            "to 64 characters.",
            objective_id=obj_id, path=path))

    supporting = doc.get("supporting_agents")
    supporting_agents = (
        [s for s in (_text(a, 64) for a in supporting[:MAX_SUPPORTING_AGENTS])
         if s]
        if isinstance(supporting, list) else []
    )

    metrics: List[Dict[str, Any]] = []
    seen: set = set()
    raw_metrics = doc.get("metrics")
    raw_metrics = raw_metrics if isinstance(raw_metrics, list) else []
    _parse_metric_list(raw_metrics, "primary", metrics, seen, findings,
                       obj_id=obj_id, path=path)

    # ent#731: numbers that must not move. Same entry shape, appended to the
    # SAME list — `read_objective_join` fetches, and ent#727 resolves, only
    # what `metrics` names.
    raw_guards = doc.get("guard_metrics")
    if raw_guards is not None and not isinstance(raw_guards, list):
        findings.append(_finding(
            "guard_metrics_invalid",
            f"objective `{obj_id}` has a guard_metrics: that is not a list — "
            "each entry is {name, target, tolerance}; no guard of this "
            "objective is read until it is.",
            objective_id=obj_id, path=path))
    raw_guards = raw_guards if isinstance(raw_guards, list) else []
    _parse_metric_list(raw_guards, "guard", metrics, seen, findings,
                       obj_id=obj_id, path=path)

    objective = {
        "id": obj_id,
        "path": path,
        "schema_version": _text(doc.get("schema_version"), 16),
        "statement": _text(doc.get("statement")),
        # ent#843: an optional plain-language heading for client screens. The
        # canon `statement` is written for the team; the Workspace card uses
        # this when present and falls back to the statement.
        "client_heading": _text(doc.get("client_heading"), 160),
        "horizon": _text(doc.get("horizon"), 16),
        "status": _text(doc.get("status"), 32),
        "owner": _text(doc.get("owner"), 128),
        "review_by": _text(doc.get("review_by"), 32),
        "supporting_agents": supporting_agents,
        "metrics": metrics,
        "metrics_truncated": (len(raw_metrics) > MAX_METRICS_PER_OBJECTIVE
                              or len(raw_guards) > MAX_METRICS_PER_OBJECTIVE),
    }
    return objective, findings


def select_objectives(
    objectives: List[Dict[str, Any]],
    *,
    role_id: Any,
    agent_name: str,
) -> Tuple[List[Dict[str, Any]], bool]:
    """(the ones this agent answers for, truncated) — active only, capped last.

    Scan-then-filter: the cap is applied to what SURVIVES the filter, so an
    agent whose objective sorts after twenty foreign ones in a shared fleet
    canon still sees it.

    A non-active objective is dropped silently and produces no findings — it is
    not a defect, it is finished; the same is true of another role's. This
    function drops them; `read_objective_files` is where that promise is KEPT,
    by holding each objective's parse findings beside it and publishing only
    the ones this call returns.
    """
    kept = [o for o in objectives
            if objective_is_active(o)
            and objective_concerns(o, role_id, agent_name)]
    return kept[:MAX_OBJECTIVES], len(kept) > MAX_OBJECTIVES


def _new_summary() -> Dict[str, Any]:
    """The summary shape, zeroed — one factory for the join and `_empty`."""
    return {
        "objectives": 0, "metrics": 0, "behind": 0, "ahead": 0,
        "on_target": 0, "off_target": 0, "not_computable": 0, "stale": 0,
        "undeclared": 0, "declared_elsewhere": 0, "served_elsewhere": 0,
        # ent#731: guards are counted apart, so the counts above mean what
        # they meant before an objective could carry guards.
        "guards": {"total": 0, "on_target": 0, "off_target": 0,
                   "not_computable": 0, "stale": 0},
    }


def join_objectives(
    objectives: List[Dict[str, Any]],
    definitions: List[Dict[str, Any]],
    latest_by_name: Dict[str, Dict[str, Any]],
    *,
    agent_name: str,
    role_id: Any,
    served: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """The pure join. Every unit test drives this; nothing here does I/O.

    `served` (ent#727) maps a metric name this agent does NOT declare to what
    `resolve_served_metrics` found among the agents it holds a grant on:
    `{"agent", "definition", "latest"}` for exactly one serving agent, or
    `{"candidates": [...], "candidate_count": n}` when more than one serves it
    (`candidates` names only those the viewer may see). Absent → the row is
    judged exactly as before.

    `objectives` are already parsed and filtered (`select_objectives`);
    `definitions` are the registry rows INCLUDING retired ones, because a
    retired metric must be named as retired rather than silently read as
    undeclared; `latest_by_name` is `metric_read_service.latest_by_metric` —
    which has already folded freshness against `now`, so no clock is threaded
    through here and there is no second one to disagree with it.
    """
    by_name = {d["name"]: d for d in definitions if d.get("name")}
    owned_owners = {_owner_key(f"role:{sid}") for sid in owned_seat_ids(role_id)}
    findings: List[Dict[str, Any]] = []
    rows_out: List[Dict[str, Any]] = []
    summary = _new_summary()

    seen_ids: Dict[str, str] = {}
    for obj in objectives:
        obj_id = obj["id"]
        if obj_id in seen_ids:
            findings.append(_finding(
                "objective_id_duplicate",
                f"two objective files declare id `{obj_id}` "
                f"({seen_ids[obj_id]} and {obj['path']}) — both are shown; "
                "give one of them its own id.",
                objective_id=obj_id, path=obj["path"]))
        else:
            seen_ids[obj_id] = obj["path"]

        owned = _owner_key(obj.get("owner")) in owned_owners
        supporting = agent_name in (obj.get("supporting_agents") or [])

        metrics_out = []
        for spec in obj["metrics"]:
            row, row_findings = _metric_row(
                spec, obj, by_name, latest_by_name,
                owned=owned, agent_name=agent_name,
                served=(served or {}).get(spec["name"]),
            )
            metrics_out.append(row)
            findings.extend(row_findings)
            if row["role"] == "guard":
                guards = summary["guards"]
                guards["total"] += 1
                guards[row["gap"]["status"]] += 1
                if row["stale"]:
                    guards["stale"] += 1
                continue
            summary["metrics"] += 1
            summary[row["gap"]["status"]] += 1
            if row["stale"]:
                summary["stale"] += 1
            if row["served_by"]:
                summary["served_elsewhere"] += 1
            elif row["declared_elsewhere"]:
                summary["declared_elsewhere"] += 1
            elif not row["declared"]:
                summary["undeclared"] += 1

        summary["objectives"] += 1
        rows_out.append({
            "id": obj_id,
            "path": obj["path"],
            "schema_version": obj.get("schema_version"),
            "statement": obj.get("statement"),
            "client_heading": obj.get("client_heading"),
            "horizon": obj.get("horizon"),
            "status": obj.get("status") or ACTIVE_STATUS,
            "owner": obj.get("owner"),
            "review_by": obj.get("review_by"),
            "owned": owned,
            "supporting": supporting,
            "metrics": metrics_out,
            "metrics_truncated": obj.get("metrics_truncated", False),
        })

    return {"objectives": rows_out, "findings": findings, "summary": summary}


def _metric_row(
    spec: Dict[str, Any],
    obj: Dict[str, Any],
    by_name: Dict[str, Dict[str, Any]],
    latest_by_name: Dict[str, Dict[str, Any]],
    *,
    owned: bool,
    agent_name: str,
    served: Optional[Dict[str, Any]] = None,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """One objective metric: target from the file, everything else from the join."""
    name = spec["name"]
    obj_id = obj["id"]
    definition = by_name.get(name)
    latest = latest_by_name.get(name) or {}
    findings: List[Dict[str, Any]] = []

    retired = bool(definition) and definition.get("status") != ACTIVE_STATUS
    declared = bool(definition) and not retired
    # A supporting agent does not declare the owner's metric, and never will:
    # the registry is per-agent. Telling it to "declare it and refresh" would
    # be advice it cannot take.
    declared_elsewhere = (not definition) and (not owned)

    # ent#727: the number is served by exactly one agent this one holds a
    # grant on — read it there, through the same freshness fold. `declared`
    # stays about THIS agent's registry; `served_by` says whose it is.
    served_by = None
    if not definition and served and served.get("agent"):
        served_by = served["agent"]
        definition = served["definition"]
        latest = served.get("latest") or {}
        declared_elsewhere = False
    has_number = declared or served_by is not None

    is_guard = spec.get("role") == "guard"
    direction, direction_source, mismatch = resolve_direction(
        definition.get("direction") if definition else None,
        spec.get("direction"),
        guard=is_guard,
    )

    actual = None
    if has_number:
        latest_value = latest.get("latest")
        actual = latest_value.get("value") if latest_value else None

    row = {
        "name": name,
        "role": spec.get("role", "primary"),
        "target": spec.get("target"),
        "target_text": spec.get("target_text"),
        "tolerance": spec.get("tolerance"),
        "by": spec.get("by"),
        "horizon": obj.get("horizon"),
        "objective_direction": (spec.get("direction") or "hold"
                                if is_guard else spec.get("direction")),
        "declared": declared,
        "declared_elsewhere": declared_elsewhere,
        "served_by": served_by,
        "direction": direction,
        "direction_source": direction_source,
        "unit": definition.get("unit") if definition else None,
        "type": definition.get("type") if definition else None,
        "label": (definition.get("label") or name) if definition else None,
        "actual": actual,
        "last_point_at": latest.get("last_point_at") if has_number else None,
        "stale": bool(latest.get("stale")) if has_number else False,
        "freshness": latest.get("freshness") if has_number else None,
        "stale_after": latest.get("stale_after") if has_number else None,
        "finding": None,
    }

    ambiguous = (served or {}).get("candidate_count", 0) if not definition else 0
    if ambiguous:
        candidates = served.get("candidates") or []
        hidden = ambiguous - len(candidates)
        named = [f"`{c}`" for c in candidates] + (
            [f"{hidden} you cannot access"] if hidden else [])
        row["gap"] = {"status": "not_computable", "delta": None,
                      "reason": "served_by_ambiguous"}
        row["finding"] = {
            "code": "metric_served_ambiguously",
            "message": (
                f"objective `{obj_id}` names metric `{name}`, which "
                f"{ambiguous} agents `{agent_name}` holds a grant on "
                f"declare ({', '.join(named)}) — one "
                "number has one serving agent, so no actual is shown. Retire "
                "the duplicate declaration, or remove the grant that is not "
                "the source."),
        }
        findings.append(_finding(
            "metric_served_ambiguously", row["finding"]["message"],
            objective_id=obj_id, metric=name, path=obj["path"]))
        return row, findings

    if declared_elsewhere:
        row["gap"] = {"status": "not_computable", "delta": None,
                      "reason": "declared_elsewhere"}
        row["finding"] = {
            "code": "metric_not_declared_here",
            "message": (
                f"objective `{obj_id}` names metric `{name}`, which is "
                f"declared by the owning role's agent, not by `{agent_name}` — "
                "this agent supports the objective without measuring it. "
                "To show its actual here, grant this agent permission on the "
                "agent that serves it."),
        }
        findings.append(_finding(
            "metric_not_declared_here", row["finding"]["message"],
            objective_id=obj_id, metric=name, path=obj["path"]))
        return row, findings

    if retired:
        row["gap"] = {"status": "not_computable", "delta": None,
                      "reason": "retired"}
        row["finding"] = {
            "code": "metric_retired",
            "message": (
                f"objective `{obj_id}` names metric `{name}`, which "
                f"`{agent_name}` retired at {definition.get('retired_at')} — "
                "its last value is not shown, because a retired number "
                "rendering as current is the defect this read exists to "
                "prevent. Re-declare it in template.yaml `metrics:` and call "
                "refresh_metric_definitions."),
        }
        findings.append(_finding(
            "metric_retired", row["finding"]["message"],
            objective_id=obj_id, metric=name, path=obj["path"]))
        return row, findings

    if not has_number:
        row["gap"] = {"status": "not_computable", "delta": None,
                      "reason": "undeclared"}
        row["finding"] = {
            "code": "metric_undeclared",
            "message": (
                f"objective `{obj_id}` names metric `{name}`, which "
                f"`{agent_name}` does not declare in template.yaml "
                "`metrics:` — declare it there and call "
                "refresh_metric_definitions, then record points against it."),
        }
        findings.append(_finding(
            "metric_undeclared", row["finding"]["message"],
            objective_id=obj_id, metric=name, path=obj["path"]))
        return row, findings

    row["gap"] = gap(spec.get("target"), actual, direction,
                     tolerance=spec.get("tolerance"))

    if is_guard:
        guard_findings = []
        if row["gap"]["reason"] == "no_target":
            guard_findings.append(("guard_target_unset", (
                f"objective `{obj_id}` guards metric `{name}` without a "
                "target, so there is no level to hold it at. Set `target:` on "
                "the guard entry once a baseline exists.")))
        word = (spec.get("direction") or "").strip().lower()
        if word and word != "hold":
            guard_findings.append(("guard_direction_invalid", (
                f"objective `{obj_id}` gives guard `{name}` the direction "
                f"`{spec.get('direction')}` — a guard is always judged as a "
                "hold, so the word is ignored. Remove it.")))
        for code, message in guard_findings:
            findings.append(_finding(code, message, objective_id=obj_id,
                                     metric=name, path=obj["path"]))
        if guard_findings:
            code, message = guard_findings[0]
            row["finding"] = {"code": code, "message": message}
        return row, findings

    if mismatch:
        row["finding"] = {
            "code": "direction_mismatch",
            "message": (
                f"objective `{obj_id}` says metric `{name}` should go "
                f"`{spec.get('direction')}`, but the registry declares "
                f"`{definition.get('direction')}` — the registry wins. Fix "
                "whichever one is wrong."),
        }
        findings.append(_finding(
            "direction_mismatch", row["finding"]["message"],
            objective_id=obj_id, metric=name, path=obj["path"]))
    elif direction is None and row["gap"]["reason"] == "no_direction":
        row["finding"] = {
            "code": "direction_undeclared",
            "message": (
                f"neither objective `{obj_id}` nor the registry says which way "
                f"`{name}` should move, so nothing can be behind or ahead of "
                "the target. Add `direction: up` (or `down`, or `hold`) to the "
                "metric in template.yaml and call refresh_metric_definitions, "
                "or to the objective's metric entry."),
        }
        findings.append(_finding(
            "direction_undeclared", row["finding"]["message"],
            objective_id=obj_id, metric=name, path=obj["path"]))

    return row, findings


# ---------------------------------------------------------------------------
# Agent-door reads — everything below touches the container
# ---------------------------------------------------------------------------

class _Unreachable(Exception):
    """The agent door is gone, not just this one file.

    Raised for the typed transport failures (`AgentNotReachableError`,
    `AgentCircuitOpenError`) so a fan-out aborts instead of spending its
    remaining reads driving the circuit breaker that chat rides on further open
    (`CIRCUIT_FAILURE_THRESHOLD = 3`).
    """


async def _agent_get(client, path: str, *, timeout: float = 20.0):
    """GET through the agent door. Transport death raises `_Unreachable`.

    Deliberately not `AgentClient.read_file`, which swallows every
    `AgentClientError` into `{"success": False}` — that flattens "this agent is
    unreachable" into "this file is unreadable", and the difference is whether
    the remaining nineteen reads are worth attempting.
    """
    from services.agent_client.client import (
        AgentCircuitOpenError, AgentClientError, AgentNotReachableError,
    )
    try:
        return await client.get(path, timeout=timeout)
    except (AgentNotReachableError, AgentCircuitOpenError) as e:
        raise _Unreachable(str(e)) from e
    except AgentClientError as e:
        logger.warning("objective join: GET %s failed: %s", path, e)
        return None
    except Exception as e:  # noqa: BLE001 — a bad file is never a 500
        logger.warning("objective join: GET %s failed: %s", path, e)
        return None


async def _read_yaml(client, path: str, *,
                     timeout: float = 20.0
                     ) -> Tuple[Optional[dict], Optional[str]]:
    """(parsed, error_code) — `not_found` / `unreadable` / `invalid`, or None."""
    import urllib.parse

    from utils.safe_yaml import load_template_yaml

    encoded = urllib.parse.quote(path, safe="")
    response = await _agent_get(
        client, f"/api/files/download?path={encoded}", timeout=timeout)
    if response is None:
        return None, "unreadable"
    status = getattr(response, "status_code", 0)
    if status == 404:
        return None, "not_found"
    if status == 403:
        # trinity-enterprise#819: a linked file is not opened; name it in the log.
        from services.agent_client import client as agent_client_module
        agent_client_module._warn_if_link_refusal(
            getattr(client, "agent_name", None), path, response)
    if status != 200:
        return None, "unreadable"
    try:
        data = load_template_yaml(response.text)
    except Exception as e:  # noqa: BLE001
        logger.warning("objective join: parse %s failed: %s", path, e)
        return None, "invalid"
    return (data, None) if isinstance(data, dict) else (None, "invalid")


async def _list_objective_files(
        client, root: str, subdir: str = "objectives") -> Tuple[List[str], List[str], str]:
    """(file names, refused names, source code) for `<root>/<subdir>` —
    `objectives` here, `roles` for `canon_roles_service` (trinity-enterprise#817).

    The agent-server listing is RECURSIVE with no depth cap, so only top-level
    `type: file` entries are taken; nested folders are ignored. A 404 is
    `absent` (the directory is not there — a real answer with its own copy),
    anything else unhappy is `unreadable`.

    A `*.yaml` whose NAME is not a plain path segment (`q4 close rate.yaml`, a
    non-ASCII name) is refused before it can reach a file read — and returned
    separately rather than dropped, because a silent drop leaves `source`
    unable to tell "not there" from "there under a name this read will not
    fetch".
    """
    response = await _agent_get(
        client, f"/api/files?path=/home/developer/{root}/{subdir}")
    if response is None:
        return [], [], "unreadable"
    status = getattr(response, "status_code", 0)
    if status == 404:
        return [], [], "absent"
    if status != 200:
        return [], [], "unreadable"
    try:
        body = response.json()
    except Exception:  # noqa: BLE001
        return [], [], "unreadable"
    if not isinstance(body, dict):
        return [], [], "unreadable"

    names: List[str] = []
    skipped: List[str] = []
    for item in (body.get("tree") or body.get("children") or []):
        if not isinstance(item, dict):
            continue
        if item.get("type") == "directory" or item.get("is_dir"):
            continue
        name = str(item.get("name") or "")
        if not name.endswith((".yaml", ".yml")):
            continue
        if _PATH_SEG_RE.match(name):
            names.append(name)
        else:
            skipped.append(name)
    return sorted(names), sorted(skipped), "read"


async def read_objective_files(
    client,
    root: str,
    *,
    agent_name: str,
    role_id: Optional[str],
) -> Dict[str, Any]:
    """List, read and filter `<root>/objectives/*.yaml` through the agent door.

    Exported so a cross-agent consumer (the ent#661 v3 project view) can do ONE
    file read and then compose `join_objectives` per agent over store-only
    reads, rather than putting the agent door inside its loop. Still one join.

    Returns `{objectives, findings, source, unavailable}`; `unavailable` is set
    only when the door itself died mid-fan-out.

    **Findings belong to the objectives this call RETURNS.** A parse defect in
    another role's file, or in one this agent already finished, is not this
    agent's to fix, so each objective's findings are held beside it and
    published only if the concern filter keeps it. The file- and read-level
    codes (`objective_invalid`, `objective_unreadable`,
    `objective_file_skipped`, `objectives_read_timeout`) are published
    unconditionally — whose concern a file is, is unknowable when it was never
    parsed.
    """
    source = {
        "objectives_dir": "skipped",
        "objectives_listed": 0,
        "objectives_scanned": 0,
        "objectives_unscanned": 0,
        "objectives_skipped": 0,
        "objectives_truncated": False,
    }
    findings: List[Dict[str, Any]] = []

    try:
        names, skipped, dir_state = await _list_objective_files(client, root)
    except _Unreachable:
        return {"objectives": [], "findings": findings, "source": source,
                "unavailable": "agent_unreachable"}

    source["objectives_dir"] = dir_state
    source["objectives_listed"] = len(names)
    source["objectives_skipped"] = len(skipped)
    if skipped:
        findings.append(_finding(
            "objective_file_skipped",
            f"{len(skipped)} file(s) in `{root}/objectives/` were not read "
            f"because their names are not plain file names (for example "
            f"`{_text(skipped[0], 64)}`) — rename them to letters, digits, "
            "dot, dash and underscore.",
            path=f"{root}/objectives"))
    scanned = names[:MAX_OBJECTIVE_FILES_SCANNED]
    source["objectives_scanned"] = len(scanned)
    source["objectives_unscanned"] = len(names) - len(scanned)
    if not scanned:
        return {"objectives": [], "findings": findings, "source": source,
                "unavailable": None}

    semaphore = asyncio.Semaphore(READ_CONCURRENCY)
    aborted = {"value": False}

    async def _one(name: str):
        path = f"{root}/objectives/{name}"
        if aborted["value"]:
            return path, None, "aborted"
        async with semaphore:
            if aborted["value"]:
                return path, None, "aborted"
            try:
                doc, err = await _read_yaml(
                    client, path, timeout=OBJECTIVE_READ_TIMEOUT_SEC)
            except _Unreachable:
                aborted["value"] = True
                return path, None, "aborted"
        return path, doc, err

    try:
        results = await asyncio.wait_for(
            asyncio.gather(*[_one(n) for n in scanned],
                           return_exceptions=True),
            OBJECTIVES_READ_BUDGET_SEC)
    except (asyncio.TimeoutError, TimeoutError):
        # An agent-server that answers slowly rather than not at all never
        # raises the typed error the abort watches for, so the budget is the
        # only thing that ends this. Say so instead of returning "no
        # objectives", which reads as "you have none".
        source["objectives_dir"] = "timeout"
        findings.append(_finding(
            "objectives_read_timeout",
            f"reading `{root}/objectives/` from the agent took longer than "
            f"{OBJECTIVES_READ_BUDGET_SEC:g}s, so no objective was joined — "
            "the agent is answering, but too slowly. Retry, and check what "
            "else the agent is doing.",
            path=f"{root}/objectives"))
        return {"objectives": [], "findings": findings, "source": source,
                "unavailable": None}

    parsed: List[Tuple[Dict[str, Any], List[Dict[str, Any]]]] = []
    for result in results:
        if isinstance(result, BaseException):
            logger.warning("objective join: read task failed: %s", result)
            continue
        path, doc, err = result
        if err == "aborted":
            continue
        if err or doc is None:
            code = ("objective_invalid" if err == "invalid"
                    else "objective_unreadable")
            findings.append(_finding(
                code,
                (f"{path} could not be read from the agent "
                 f"({err}) — the other objectives still joined."
                 if code == "objective_unreadable" else
                 f"{path} is not a valid objective file ({err}) — fix the "
                 "YAML; framework §3.4 names the fields."),
                path=path))
            continue
        objective, obj_findings = parse_objective(doc, path=path)
        if objective is None:
            # `objective_invalid` is file-level: there is no objective to
            # decide whose it is, so it is always published.
            findings.extend(obj_findings)
            continue
        parsed.append((objective, obj_findings))

    if aborted["value"]:
        return {"objectives": [], "findings": findings, "source": source,
                "unavailable": "agent_unreachable"}

    kept, truncated = select_objectives(
        [o for o, _ in parsed], role_id=role_id, agent_name=agent_name)
    kept_ids = {id(o) for o in kept}
    for objective, obj_findings in parsed:
        if id(objective) in kept_ids:
            findings.extend(obj_findings)
    source["objectives_truncated"] = truncated
    return {"objectives": kept, "findings": findings, "source": source,
            "unavailable": None}


def _empty(agent_name: str, now: datetime, *, unavailable=None, role=None,
           root=None, source=None, message=None,
           findings=None) -> Dict[str, Any]:
    """The answer shape, with nothing joined. Always carries `message`."""
    return {
        "agent_name": agent_name,
        "generated_at": to_utc_iso(now),
        "stale_rule": STALE_RULE,
        "role": role,
        "canon_root": root,
        "unavailable": unavailable,
        "source": source or {
            "template": "skipped", "objectives_dir": "skipped",
            "objectives_listed": 0, "objectives_scanned": 0,
            "objectives_unscanned": 0, "objectives_skipped": 0,
            "objectives_truncated": False,
        },
        "objectives": [],
        "findings": findings or [],
        "summary": _new_summary(),
        "message": message,
    }


_UNAVAILABLE_COPY = {
    "agent_stopped": ("this agent is stopped — its objectives live in its own "
                      "container (files are truth), so start it to read them"),
    "agent_missing": ("no container for this agent — recreate it, then its "
                      "objectives can be read again"),
    "agent_unreachable": ("the agent is not answering — its objectives are "
                          "read from its container on every request"),
}


def resolve_served_metrics(
    agent_name: str,
    names: List[str],
    *,
    can_view: Optional[Callable[[str], bool]],
    now: datetime,
) -> Dict[str, Dict[str, Any]]:
    """Which granted agent serves each metric `agent_name` does not declare
    (ent#727). Store-only.

    Candidates are the agents `agent_name` holds an `agent_permissions` grant
    on — the READER's grants, never the objective owner's, so this never reads
    through a grant the reader lacks. Each candidate still passes
    `metric_access_service.can_read_agent_metrics`, the one predicate the
    `/metrics` route gates on.

    Ambiguity is decided over the FULL grant set, before `can_view` filters
    anything, so every viewer gets the same answer to the same question. A
    single server the viewer cannot access reads as not served at all: a
    human who can see this agent but not the server must never see the
    server's number through this agent's objectives.

    `can_view` is required to resolve anything — `None` (a caller that did not
    say who is looking) fails closed and resolves nothing.
    """
    from database import db  # deferred: the pure half imports without a store
    from services import metric_access_service

    if can_view is None or not names:
        return {}
    wanted = set(names)
    servers: Dict[str, List[Tuple[str, Dict[str, Any]]]] = {}
    for target in db.get_permitted_agents(agent_name) or []:
        if target == agent_name:
            continue
        if not metric_access_service.can_read_agent_metrics(agent_name, target):
            continue
        for d in db.list_metric_definitions(target) or []:
            if d.get("name") in wanted and d.get("status") == ACTIVE_STATUS:
                servers.setdefault(d["name"], []).append((target, d))

    out: Dict[str, Dict[str, Any]] = {}
    per_target: Dict[str, List[Dict[str, Any]]] = {}
    for name, found in servers.items():
        if len(found) > 1:
            # Named only where the viewer may see them; the rest are counted,
            # so the answer (ambiguous) is the same for everyone but an agent
            # name the viewer cannot access is not disclosed through it.
            out[name] = {
                "candidates": sorted(t for t, _ in found if can_view(t)),
                "candidate_count": len(found),
            }
            continue
        target, definition = found[0]
        if not can_view(target):
            continue
        out[name] = {"agent": target, "definition": definition, "latest": {}}
        per_target.setdefault(target, []).append(definition)

    for target, definitions in per_target.items():
        latest = latest_by_metric(
            target, definitions=definitions,
            names=[d["name"] for d in definitions], now=now)
        for d in definitions:
            out[d["name"]]["latest"] = latest.get(d["name"]) or {}
    return out


async def read_objective_join(
    agent_name: str,
    *,
    now: Optional[datetime] = None,
    template: Optional[dict] = None,
    client=None,
    can_view: Optional[Callable[[str], bool]] = None,
) -> Dict[str, Any]:
    """The composition: container state → template → objective files → store.

    `template` and `client` are accepted so a caller that has already read the
    template through the same door (the role card) does not read it twice.

    `can_view(agent)` says whether the principal asking may see another
    agent's numbers; it is what lets a metric served by a granted agent
    resolve (ent#727, `resolve_served_metrics`). Omitted, nothing is read
    from another agent — the fail-closed default for a caller that did not
    say who is looking.

    The store is touched only for metric names an objective actually
    references, and not at all when there is nothing to join — an agent with no
    role and no canon pays one Docker state read and one template read, the
    same cost its Agent page already pays.
    """
    from services import docker_utils
    from services.agent_client import get_agent_client

    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    try:
        state = await docker_utils.agent_container_state_async(agent_name)
    except Exception as e:  # noqa: BLE001
        logger.warning("objective join: container state for %s failed: %s",
                       agent_name, e)
        state = None
    if state != "running":
        unavailable = {"stopped": "agent_stopped",
                       "missing": "agent_missing"}.get(state, "agent_unreachable")
        return _empty(agent_name, now, unavailable=unavailable,
                      message=_UNAVAILABLE_COPY[unavailable])

    client = client or get_agent_client(agent_name)

    source = {
        "template": "skipped", "objectives_dir": "skipped",
        "objectives_listed": 0, "objectives_scanned": 0,
        "objectives_unscanned": 0, "objectives_skipped": 0,
        "objectives_truncated": False,
    }
    if template is None:
        try:
            template, terr = await _read_yaml(client, "template.yaml")
        except _Unreachable:
            return _empty(agent_name, now, unavailable="agent_unreachable",
                          message=_UNAVAILABLE_COPY["agent_unreachable"])
        source["template"] = terr or "read"
        if terr:
            return _empty(
                agent_name, now, source=source,
                message=(
                    "template.yaml could not be read from this agent "
                    f"({terr}) — it is where `x-canon` says where this agent's "
                    "canon lives"))
    else:
        source["template"] = "read"

    # trinity-enterprise#812 (operator ruling 2026-10-06): the canon
    # declaration alone enables the join. `x-role` is neither required nor read;
    # the seat comes from Trinity's record — the one the agent HOLDS, or the
    # seats its assigned people hold (a companion).
    has_canon = isinstance(template, dict) and "x-canon" in template
    findings: List[Dict[str, Any]] = []

    if not has_canon:
        # Zero config: no canon, nothing to join — and NO store read.
        return _empty(
            agent_name, now, source=source,
            message=("no `x-canon` in template.yaml — nothing to join. An "
                     "objective is a canon file that names a metric; declare "
                     "where this agent's canon lives to read them here."))

    from services.assignment_provider import resolve_seat

    seat = resolve_seat(agent_name)
    if seat["case"] == "holds":
        owned = owned_seat_ids(seat["role_id"])
    else:
        owned = owned_seat_ids([seat["role_id"]] + list(seat["seats"])
                               if seat["role_id"] else seat["seats"])
    role_id = owned[0] if owned else None
    if not owned:
        findings.append(_finding(
            "no_seat",
            f"`{agent_name}` neither holds a seat nor serves a person who holds "
            "one, so it owns no objective — assign its primary (with the seat "
            "they hold) on the agent's Access tab, or record the seat the "
            "agent holds itself. Objectives that name it in "
            "`supporting_agents` still show.",
        ))

    root = canon_root(template)
    if root is None:
        findings.append(_finding(
            "canon_path_invalid",
            "`x-canon.clone_path` in template.yaml is not a plain path — no "
            "file was read with it. Use a simple relative path such as "
            "`canon`.",
        ))
        return _empty(
            agent_name, now, source=source, findings=findings,
            role={"id": role_id, "path": None, "case": seat["case"], "seats": list(owned)},
            message=("`x-canon.clone_path` is not a readable path — fix it in "
                     "template.yaml"))

    role = {
        "id": role_id,
        "path": f"{root}/roles/{role_id}.yaml" if role_id else None,
        "case": seat["case"],
        "seats": list(owned),
    }

    files = await read_objective_files(
        client, root, agent_name=agent_name, role_id=owned)
    source.update(files["source"])
    findings.extend(files["findings"])

    if files["unavailable"]:
        return _empty(agent_name, now, unavailable=files["unavailable"],
                      role=role, root=root, source=source, findings=findings,
                      message=_UNAVAILABLE_COPY[files["unavailable"]])

    objectives = files["objectives"]
    if not objectives:
        message = {
            "absent": (f"`{root}/objectives/` was not found — objectives live "
                       "there (framework §3.4)"),
            "unreadable": (f"`{root}/objectives/` could not be listed — the "
                           "agent answered, but not with a directory"),
            "timeout": (f"`{root}/objectives/` took longer than "
                        f"{OBJECTIVES_READ_BUDGET_SEC:g}s to read — the agent "
                        "is answering too slowly to join its objectives; "
                        "retry"),
        }.get(source["objectives_dir"])
        if message is None:
            message = ("no active objective in "
                       f"`{root}/objectives/` names this agent — an objective "
                       "reaches it via `owner: role:<id>` or "
                       "`supporting_agents:`")
        return _empty(agent_name, now, role=role, root=root, source=source,
                      findings=findings, message=message)

    referenced = {m["name"] for o in objectives for m in o["metrics"]}

    from database import db  # deferred: the pure half imports without a store

    definitions = db.list_metric_definitions(agent_name, include_retired=True)
    declared_names = [d["name"] for d in definitions
                      if d.get("name") in referenced]
    latest = latest_by_metric(
        agent_name, definitions=definitions, names=declared_names, now=now)

    local_names = {d.get("name") for d in definitions}
    served = resolve_served_metrics(
        agent_name, sorted(referenced - local_names),
        can_view=can_view, now=now)

    joined = join_objectives(
        objectives, definitions, latest,
        agent_name=agent_name, role_id=owned, served=served)

    return {
        "agent_name": agent_name,
        "generated_at": to_utc_iso(now),
        "stale_rule": STALE_RULE,
        "role": role,
        "canon_root": root,
        "unavailable": None,
        "source": source,
        "objectives": joined["objectives"],
        "findings": findings + joined["findings"],
        "summary": joined["summary"],
        "message": None,
    }
