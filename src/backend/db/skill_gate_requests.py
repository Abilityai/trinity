"""Gated-skill requests — the gate's durable record (trinity-enterprise#751).

A request to run a gated skill is frozen here while its approval ask is open.
The ask (``operator_queue``) records the DECISION; this row records the EFFECT.
``ask_service`` observers are in-process and at most once, so this row is also
what the reconcile sweep reads: an ask that ended while its record is still
``pending`` was never consumed.

Exactly once is two database facts, never an in-process flag:

* ``pending → dispatching`` is a compare-and-set on ``state`` (the claim), and
* ``dispatched_execution_id`` is UNIQUE, so two records can never point at one
  run and a racing claim that reuses an id fails instead of double-dispatching.

The lattice (``_ENTERED_FROM``) is written as "may be entered from", never as
"is not X", so a reflexive edge — ``dispatched → dispatched``, the double run —
is refused by construction:

    pending ──claim──▶ dispatching ──▶ dispatched | stale | not_run | unknown
       │                    │               │
       │                    └───────────────┴──▶ succeeded | failed
       └──▶ denied | expired | cancelled | refused

``succeeded`` / ``failed`` record how the approved run ENDED (trinity#3520),
entered from ``dispatched`` — or from ``dispatching`` when the run ends before
the dispatch was recorded. The compare-and-set that lands is the one that
tells the requester, so the completion notice is sent once per run.

A ``failed`` record may still become ``succeeded`` (trinity#4977), but never
through the lattice above: a lease reaper's failure can be overwritten by the
run's own late success, and ``correct_gate_request_failure`` is the one
compare-and-set for that edge. ``_ENTERED_FROM[SUCCEEDED]`` stays without
``failed``, so a reporter holding an older ``dispatched`` snapshot can never
take a corrected failure for an ordinary success.

A ``self_approved`` row (trinity-enterprise#752) is outside the lattice: an
approver's own request ran at once, and the row records which run it cleared
(``dispatched_execution_id``) for which skills — the clearance the in-container
hook honours. It is inserted in that state and never moves.
"""

import json
import logging
from typing import Dict, List, Optional, Tuple

from sqlalchemy import and_, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from .engine import get_engine, make_insert
from .tables import operator_queue, schedule_executions, skill_gate_requests
from utils import request_memo
from utils.helpers import utc_now_iso

logger = logging.getLogger(__name__)

PENDING = "pending"
DISPATCHING = "dispatching"
DISPATCHED = "dispatched"
STALE = "stale"
NOT_RUN = "not_run"
UNKNOWN = "unknown"
DENIED = "denied"
EXPIRED = "expired"
CANCELLED = "cancelled"
REFUSED = "refused"
SUCCEEDED = "succeeded"
FAILED = "failed"
SELF_APPROVED = "self_approved"
SELF_APPROVED_READ_CHUNK = 500   # ids per statement in `get_self_approved_runs`

# to_state → the states it may be entered from. `dispatching` is entered only
# through `claim_gate_request_for_dispatch`, which also writes the run's id.
_ENTERED_FROM = {
    DENIED: (PENDING,),
    EXPIRED: (PENDING,),
    CANCELLED: (PENDING,),
    REFUSED: (PENDING,),
    DISPATCHED: (DISPATCHING,),
    STALE: (DISPATCHING,),
    NOT_RUN: (DISPATCHING,),
    UNKNOWN: (DISPATCHING,),
    SUCCEEDED: (DISPATCHING, DISPATCHED),
    FAILED: (DISPATCHING, DISPATCHED),
}
# The states of a record whose request was APPROVED and handed to a run — the
# ONE definition every reader outside the gate service uses (#3630 review):
# `RAN_STATES` once the run started (whatever became of it), plus
# `dispatching` (claimed, the run is being started). A reader that spelled
# out `("dispatching", "dispatched")` stopped matching the moment a finished
# run moved the record to `succeeded` / `failed`.
RAN_STATES = (DISPATCHED, SUCCEEDED, FAILED)
APPROVED_RUN_STATES = (DISPATCHING,) + RAN_STATES
# The execution statuses that end an approved run (trinity#3520).
RUN_TERMINAL_STATUSES = ("success", "failed", "cancelled", "skipped")
TERMINAL_STATES = tuple(_ENTERED_FROM)
# `self_approved` is never a transition target and never a source.
STATES = (PENDING, DISPATCHING) + TERMINAL_STATES + (SELF_APPROVED,)

_JSON_COLUMNS = ("skills", "fingerprints", "dispatch")


def _decode(value):
    if value is None:
        return None
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return None


def _row(r) -> Dict:
    row = dict(r._mapping)
    for col in _JSON_COLUMNS:
        row[col] = _decode(row.get(col))
    return row


class SkillGateRequestOperations:
    """The gate's record of each frozen request (trinity-enterprise#751)."""

    def create_gate_request(self, **fields) -> Tuple[Dict, bool]:
        """Insert a `pending` record; `(row, created)`.

        A second insert with the same `request_id` changes nothing and returns
        the FIRST row — the request id is one occurrence, so a retry of that
        occurrence must not overwrite what was frozen.
        """
        values = {c.name: fields.get(c.name) for c in skill_gate_requests.columns}
        for col in _JSON_COLUMNS:
            if values[col] is not None:
                values[col] = json.dumps(values[col], sort_keys=True)
        values["state"] = PENDING
        values["state_detail"] = None
        values["dispatched_execution_id"] = None
        values["created_at"] = fields.get("created_at") or utc_now_iso()
        values["decided_at"] = values["dispatched_at"] = values["notified_at"] = None
        stmt = make_insert(skill_gate_requests).values(**values).on_conflict_do_nothing(
            index_elements=["request_id"])
        with get_engine().begin() as conn:
            created = conn.execute(stmt).rowcount == 1
        return self.get_gate_request(values["request_id"]), created

    def record_self_approved_run(self, *, request_id: str, agent_name: str, skills: List[str],
                                 request_text: str, requester_email: str,
                                 triggered_by: Optional[str],
                                 dispatched_execution_id: str) -> bool:
        """Record that an approver's own request ran as `dispatched_execution_id`
        (trinity-enterprise#752). True only for the insert that landed.

        Idempotent: a second insert for the same `request_id` changes nothing,
        and one for the same run under another id is refused by the unique run
        column rather than raised — a run is cleared once.
        """
        now = utc_now_iso()
        values = {c.name: None for c in skill_gate_requests.columns}
        values.update(
            request_id=request_id,
            agent_name=agent_name,
            skills=json.dumps(list(skills), sort_keys=True),
            request_text=request_text or "",
            requester_kind="person",
            requester_key=f"person:{requester_email.strip().casefold()}",
            requester_email=requester_email,
            triggered_by=triggered_by,
            dispatch=json.dumps({}),
            state=SELF_APPROVED,
            dispatched_execution_id=dispatched_execution_id,
            created_at=now,
            decided_at=now,
            dispatched_at=now,
        )
        stmt = make_insert(skill_gate_requests).values(**values).on_conflict_do_nothing(
            index_elements=["request_id"])
        try:
            with get_engine().begin() as conn:
                return conn.execute(stmt).rowcount == 1
        except IntegrityError:
            logger.info("[SkillGate] run %s is already cleared under another record",
                        dispatched_execution_id)
            return False

    @request_memo.memoized_method
    def get_gate_request(self, request_id: str) -> Optional[Dict]:
        stmt = select(skill_gate_requests).where(skill_gate_requests.c.request_id == request_id)
        with get_engine().connect() as conn:
            r = conn.execute(stmt).first()
        return _row(r) if r else None

    def get_gate_requests(self, request_ids) -> Dict[str, Optional[Dict]]:
        """`{request id: record or None}` in ONE query (#4671) — the batch
        form of `get_gate_request`. Inside a `request_memo.scope()` it also
        answers the per-id read for the rest of the scope, so a list of gate
        approvals reads their records once instead of per card."""
        ids = [i for i in dict.fromkeys(request_ids or []) if isinstance(i, str) and i]
        found: Dict[str, Dict] = {}
        if ids:
            stmt = select(skill_gate_requests).where(skill_gate_requests.c.request_id.in_(ids))
            with get_engine().connect() as conn:
                for r in conn.execute(stmt):
                    record = _row(r)
                    found[record["request_id"]] = record
        out = {i: found.get(i) for i in ids}
        for request_id, record in out.items():
            self.get_gate_request.prime(request_id, value=record)
        return out

    def get_gate_request_by_dispatched_execution(self, execution_id: str) -> Optional[Dict]:
        """The record whose approved run is `execution_id`, if any."""
        if not execution_id:
            return None
        stmt = select(skill_gate_requests).where(
            skill_gate_requests.c.dispatched_execution_id == execution_id)
        with get_engine().connect() as conn:
            r = conn.execute(stmt).first()
        return _row(r) if r else None

    def get_self_approved_runs(self, agent_name: str, execution_ids: List[str]) -> Dict[str, str]:
        """`{execution id: requester_key}` for the runs among `execution_ids`
        that went through self-approved on `agent_name` (trinity-enterprise#754:
        the "ran without approval" marker). One read per page of executions,
        served by the UNIQUE `dispatched_execution_id` index."""
        ids = [e for e in (execution_ids or []) if e]
        out: Dict[str, str] = {}
        # The page is the caller's `limit` (unbounded); SQLite and PostgreSQL
        # both cap bound parameters, so the IN is read in bounded chunks.
        with get_engine().connect() as conn:
            for at in range(0, len(ids), SELF_APPROVED_READ_CHUNK):
                stmt = (select(skill_gate_requests.c.dispatched_execution_id,
                               skill_gate_requests.c.requester_key)
                        .where(and_(skill_gate_requests.c.agent_name == agent_name,
                                    skill_gate_requests.c.state == SELF_APPROVED,
                                    skill_gate_requests.c.dispatched_execution_id.in_(
                                        ids[at:at + SELF_APPROVED_READ_CHUNK]))))
                out.update({r.dispatched_execution_id: r.requester_key for r in conn.execute(stmt)})
        return out

    def get_gate_requests_by_origin_executions(self, execution_ids: List[str]) -> Dict[str, Dict]:
        """`{origin execution id: record}` — which SKIPPED rows the gate closed
        (a gated scheduled / loop / fan-out run), read structurally rather than
        parsed out of the row's error text."""
        ids = [e for e in (execution_ids or []) if e]
        if not ids:
            return {}
        stmt = select(skill_gate_requests).where(
            skill_gate_requests.c.origin_execution_id.in_(ids))
        with get_engine().connect() as conn:
            return {r.origin_execution_id: _row(r) for r in conn.execute(stmt)}

    def attach_gate_ask(self, request_id: str, ask_item_id: str) -> bool:
        """Link the record to its ask row. Written once."""
        stmt = (update(skill_gate_requests)
                .where(and_(skill_gate_requests.c.request_id == request_id,
                            skill_gate_requests.c.ask_item_id.is_(None)))
                .values(ask_item_id=ask_item_id))
        with get_engine().begin() as conn:
            return conn.execute(stmt).rowcount == 1

    def count_pending_gate_requests(self, agent_name: str,
                                    requester_key: Optional[str] = None) -> int:
        """Pending records on `agent_name`, optionally from one requester."""
        stmt = select(func.count()).select_from(skill_gate_requests).where(and_(
            skill_gate_requests.c.agent_name == agent_name,
            skill_gate_requests.c.state == PENDING))
        if requester_key is not None:
            stmt = stmt.where(skill_gate_requests.c.requester_key == requester_key)
        with get_engine().connect() as conn:
            return int(conn.execute(stmt).scalar() or 0)

    def claim_gate_request_for_dispatch(self, request_id: str, execution_id: str) -> bool:
        """`pending → dispatching`, writing the approved run's id in the same
        statement. True only for the one caller that won.

        The id is written here, before the run exists, so a crash between the
        claim and the run's row leaves a `dispatching` record whose run is
        missing — which the sweep turns into `unknown` and never re-runs.
        """
        stmt = (update(skill_gate_requests)
                .where(and_(skill_gate_requests.c.request_id == request_id,
                            skill_gate_requests.c.state == PENDING))
                .values(state=DISPATCHING, dispatched_execution_id=execution_id,
                        decided_at=utc_now_iso()))
        try:
            with get_engine().begin() as conn:
                return conn.execute(stmt).rowcount == 1
        except IntegrityError:
            logger.warning("[SkillGate] claim of %s refused: run id already taken", request_id)
            return False

    def transition_gate_request(self, request_id: str, to_state: str, *,
                                detail: Optional[str] = None) -> bool:
        """Move a record to a terminal state, only from the states that may
        enter it. True only for the caller whose write landed."""
        if to_state not in _ENTERED_FROM:
            raise ValueError(f"transition_gate_request: not a terminal state: {to_state!r}")
        now = utc_now_iso()
        values = {"state": to_state, "state_detail": detail}
        if to_state == DISPATCHED:
            values["dispatched_at"] = now
        elif _ENTERED_FROM[to_state] == (PENDING,):
            values["decided_at"] = now
        stmt = (update(skill_gate_requests)
                .where(and_(skill_gate_requests.c.request_id == request_id,
                            skill_gate_requests.c.state.in_(_ENTERED_FROM[to_state])))
                .values(**values))
        with get_engine().begin() as conn:
            return conn.execute(stmt).rowcount == 1

    def correct_gate_request_failure(self, request_id: str) -> bool:
        """`failed → succeeded` for a run whose row now reads `success`
        (trinity#4977: a reaper failure the run's own late result overturned).
        Its own edge, outside `_ENTERED_FROM`; the caller checks the row. True
        only for the caller whose write landed, so the correction is told once."""
        stmt = (update(skill_gate_requests)
                .where(and_(skill_gate_requests.c.request_id == request_id,
                            skill_gate_requests.c.state == FAILED))
                .values(state=SUCCEEDED, state_detail="success"))
        with get_engine().begin() as conn:
            return conn.execute(stmt).rowcount == 1

    def mark_gate_request_notified(self, request_id: str) -> bool:
        """Stamp that the requester was told. True only the first time."""
        stmt = (update(skill_gate_requests)
                .where(and_(skill_gate_requests.c.request_id == request_id,
                            skill_gate_requests.c.notified_at.is_(None)))
                .values(notified_at=utc_now_iso()))
        with get_engine().begin() as conn:
            return conn.execute(stmt).rowcount == 1

    def list_pending_gate_requests(self, agent_name: str) -> List[Dict]:
        stmt = (select(skill_gate_requests)
                .where(and_(skill_gate_requests.c.agent_name == agent_name,
                            skill_gate_requests.c.state == PENDING))
                .order_by(skill_gate_requests.c.created_at))
        with get_engine().connect() as conn:
            return [_row(r) for r in conn.execute(stmt)]

    def list_gate_requests_with_ended_asks(self, limit: int = 200) -> List[Dict]:
        """`pending` records whose ask is no longer pending — endings no
        observer consumed (a worker died, an observer raised)."""
        ended = exists().where(and_(
            operator_queue.c.id == skill_gate_requests.c.ask_item_id,
            operator_queue.c.status != "pending"))
        stmt = (select(skill_gate_requests)
                .where(and_(skill_gate_requests.c.state == PENDING,
                            skill_gate_requests.c.ask_item_id.isnot(None),
                            ended))
                .order_by(skill_gate_requests.c.created_at)
                .limit(limit))
        with get_engine().connect() as conn:
            return [_row(r) for r in conn.execute(stmt)]

    def list_gate_requests_lost_in_dispatch(self, claimed_before: str,
                                            limit: int = 200) -> List[Dict]:
        """`dispatching` records claimed before `claimed_before` whose run row
        never appeared — the process died between the claim and the run."""
        has_run = exists().where(
            schedule_executions.c.id == skill_gate_requests.c.dispatched_execution_id)
        stmt = (select(skill_gate_requests)
                .where(and_(skill_gate_requests.c.state == DISPATCHING,
                            skill_gate_requests.c.decided_at < claimed_before,
                            ~has_run))
                .order_by(skill_gate_requests.c.decided_at)
                .limit(limit))
        with get_engine().connect() as conn:
            return [_row(r) for r in conn.execute(stmt)]

    def list_gate_requests_dispatched_unrecorded(self, claimed_before: str,
                                                 limit: int = 200) -> List[Dict]:
        """`dispatching` records claimed before `claimed_before` whose run row
        DOES exist — the process died after starting the run and before
        recording it. The run is real; only the record and the notice lag."""
        has_run = exists().where(
            schedule_executions.c.id == skill_gate_requests.c.dispatched_execution_id)
        stmt = (select(skill_gate_requests)
                .where(and_(skill_gate_requests.c.state == DISPATCHING,
                            skill_gate_requests.c.decided_at < claimed_before,
                            has_run))
                .order_by(skill_gate_requests.c.decided_at)
                .limit(limit))
        with get_engine().connect() as conn:
            return [_row(r) for r in conn.execute(stmt)]

    def list_gate_requests_ended_unreported(self, limit: int = 200) -> List[Dict]:
        """`dispatching` / `dispatched` records whose approved run already
        ENDED (trinity#3520) — the terminal hook never ran for them (the worker
        died, or the backend restarted mid-run). The sweep reports them now."""
        run_ended = exists().where(and_(
            schedule_executions.c.id == skill_gate_requests.c.dispatched_execution_id,
            schedule_executions.c.status.in_(RUN_TERMINAL_STATUSES)))
        stmt = (select(skill_gate_requests)
                .where(and_(skill_gate_requests.c.state.in_((DISPATCHING, DISPATCHED)),
                            run_ended))
                .order_by(skill_gate_requests.c.decided_at)
                .limit(limit))
        with get_engine().connect() as conn:
            return [_row(r) for r in conn.execute(stmt)]

    def list_gate_requests_failed_now_succeeded(self, *, succeeded_after: Optional[str] = None,
                                                succeeded_before: Optional[str] = None,
                                                limit: int = 200) -> List[Dict]:
        """`failed` records whose approved run now reads `success` (trinity#4977)
        — a late result overturned the failure and its terminal fan-out never
        reached the gate (the worker died). The sweep corrects them.
        `succeeded_after`: only a success written at or after it (the sweep
        announces those). `succeeded_before`: only one written before it, or
        with no end time (the sweep corrects those silently). Neither: all."""
        ended = schedule_executions.c.completed_at
        when = []
        if succeeded_after is not None:
            when.append(ended >= succeeded_after)
        if succeeded_before is not None:
            when.append(or_(ended < succeeded_before, ended.is_(None)))
        succeeded = exists().where(and_(
            schedule_executions.c.id == skill_gate_requests.c.dispatched_execution_id,
            schedule_executions.c.status == "success", *when))
        stmt = (select(skill_gate_requests)
                .where(and_(skill_gate_requests.c.state == FAILED, succeeded))
                .order_by(skill_gate_requests.c.decided_at)
                .limit(limit))
        with get_engine().connect() as conn:
            return [_row(r) for r in conn.execute(stmt)]

    def list_gate_requests_without_live_ask(self, created_before: str,
                                            limit: int = 200) -> List[Dict]:
        """`pending` records older than `created_before` with no ask behind
        them — never attached (the process died between raising and
        attaching), or the ask row is gone (cleared, retention). No ending will
        ever consume them, and they count against the caps."""
        live_ask = exists().where(operator_queue.c.id == skill_gate_requests.c.ask_item_id)
        stmt = (select(skill_gate_requests)
                .where(and_(skill_gate_requests.c.state == PENDING,
                            skill_gate_requests.c.created_at < created_before,
                            or_(skill_gate_requests.c.ask_item_id.is_(None), ~live_ask)))
                .order_by(skill_gate_requests.c.created_at)
                .limit(limit))
        with get_engine().connect() as conn:
            return [_row(r) for r in conn.execute(stmt)]
