# mcp: operator_queue.ts (list_operator_queue, get_operator_queue_item, respond_to_operator_queue — a person-scoped key only; ask_operator → agent_router's raise; get_my_ask → agent_router's self-readback; withdraw_ask → agent_router's self-withdraw, trinity-enterprise#901); readdress → none, a human-only admin verb (ent#1096)
"""
Operator Queue API Router (OPS-001).

REST API for the Operating Room — lists queue items, submits responses,
and provides statistics. Items are synced from agent JSON files by the
operator_queue_service background poller.

Every way an ask ENDS — answer, cancel, bulk cancel — goes through
`services/ask_service.py` (trinity-enterprise#611); the routes here validate,
gate and map errors. Only a person ends an ask (`reject_non_person_principal`).
"""

import json
import asyncio
import logging
from typing import Any, Dict, List, NamedTuple, Optional, Set
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from models import (
    BulkCancelRequest,
    ClearResolvedRequest,
    OperatorAskCreate,
    OperatorAskWithdraw,
    OperatorCancel,
    OperatorReaddress,
    OperatorResponse,
)

from database import db
from dependencies import (
    VIEWER_SHARE,
    agent_viewer_tier,
    get_current_user,
    get_self_acting_agent,
    is_person_principal,
    principal_reach,
    reject_non_person_principal,
    require_admin,
    require_person,
)
from db_models import User
from services.platform_audit_service import platform_audit_service, AuditEventType
from services.operator_queue_choices import ReservedAnswerError, ResponseNotOfferedError
from services import (
    approver_run_service, ask_service, operator_queue_service, skill_gate_service, turn_tier_service,
)
from utils import request_memo
from utils.person_label import recorded_email
from services import credential_ask_policy, credential_destination, credential_sink

logger = logging.getLogger(__name__)


router = APIRouter(prefix="/api/operator-queue", tags=["operator-queue"])

# trinity-enterprise#611: the agent's own readback lives under the agent it
# belongs to (Invariant #15; the `routers/loops.py` two-router precedent).
agent_router = APIRouter(prefix="/api/agents", tags=["operator-queue"])

# WebSocket manager injected from main.py
_websocket_manager = None


def set_websocket_manager(manager):
    """Set the WebSocket manager for broadcasting events."""
    global _websocket_manager
    _websocket_manager = manager


# ============================================================================
# Access control helper
# ============================================================================

def _accessible_set(current_user: User) -> Optional[Set[str]]:
    """Return the set of agent names the user may access in the operator queue.

    Returns None for admins (no filter — sees everything).
    Returns a set (possibly empty) for regular users.

    trinity-enterprise#629: an agent key carries its OWNER's role, so on an
    admin-owned install it got None — every agent's queue. It always gets a set,
    narrowed to its reach (itself, its edges, the agents it spawned) — the one
    reach source every fleet route reads (`dependencies.principal_reach`,
    trinity-enterprise#872).
    """
    reach = principal_reach(current_user)
    if reach is not None:
        return reach
    if current_user.role == "admin":
        return None
    return set(db.get_accessible_agent_names(current_user.email or "", is_admin=False))


class _Fence(NamedTuple):
    """Who this caller is, for the rows readable by only some of the people who
    can use the agent: `owned`, the agents they OWN (a client's complaint,
    trinity-enterprise#866), and `email`, for the rows addressed to them alone
    (a steward's proposal, trinity-enterprise#980)."""
    owned: Set[str]
    email: str


def _fence(current_user: User) -> Optional[_Fence]:
    """This caller's `_Fence`, or None when neither rule applies: an admin sees
    every row. A machine key never reaches such a row at all — both are about a
    person (#715) — so it gets None too."""
    if current_user.role == "admin" or not is_person_principal(current_user):
        return None
    return _Fence(set(db.get_agents_by_owner(current_user.username)),
                  (current_user.email or "").strip().lower())


def _fenced(item: Dict[str, Any]) -> bool:
    return (operator_queue_service.is_owner_only(item)
            or operator_queue_service.is_addressee_only(item))


def _hidden_from(item: Dict[str, Any], fence: Optional[_Fence]) -> bool:
    """An owner-only row (a client's complaint) on an agent this caller does not
    own (trinity-enterprise#866), or an addressee-only row (a steward's proposal)
    not addressed to them (trinity-enterprise#980). To them it reads like a row
    that is not there."""
    if fence is None:
        return False
    if operator_queue_service.is_owner_only(item) and item.get("agent_name") not in fence.owned:
        return True
    return (operator_queue_service.is_addressee_only(item)
            and not operator_queue_service.is_addressed_to(item, fence.email))


def _drop_hidden(items: List[Dict[str, Any]], fence: Optional[_Fence]) -> List[Dict[str, Any]]:
    return [item for item in items if not _hidden_from(item, fence)]


def _hidden_for(item: Dict[str, Any], current_user: User) -> bool:
    """`_hidden_from` for one row, resolving the caller's agents only when the
    row is fenced — every other row costs no lookup."""
    return _fenced(item) and _hidden_from(item, _fence(current_user))


def _fence_filters(fence: Optional[_Fence]) -> Dict[str, Any]:
    """The SQL twin of `_hidden_from`, for `list_operator_queue_items` — before
    the limit, so a fenced row never empties a page and `total` stays exact."""
    if fence is None:
        return {}
    return dict(owner_only_request_id_prefixes=operator_queue_service.OWNER_ONLY_ID_PREFIXES,
                owner_agent_names=fence.owned,
                addressee_only_request_id_prefixes=operator_queue_service.ADDRESSEE_ONLY_ID_PREFIXES,
                addressee_email=fence.email)


def _assert_agent_accessible(agent_name: str, accessible: Optional[Set[str]]) -> None:
    """Raise 403 if the user cannot access the given agent."""
    if accessible is not None and agent_name not in accessible:
        raise HTTPException(status_code=403, detail="Access denied")


# What a MACHINE principal (an agent-, system-, ops-, connector- or
# portal_delegate key, and whatever scope ships next) reads of a queue row
# (trinity-enterprise#611, #715). It reads the queue for its own work, never to
# learn which person answered or ended an ask, or whom it was for. An ALLOWLIST,
# like `_READBACK_FIELDS` below, so a column added later stays out until someone
# decides a machine should read it. Withheld: `responded_by_id`,
# `responded_by_email`, `addressed_to_email` (a file entry's too — a sibling's
# rows are readable by the same key), `disposed_by_email`, `resolved_to`.
# A person — a JWT session or the person's own user-scoped key
# (`is_person_principal`) — reads the whole row.
_MACHINE_ROW_FIELDS = (
    "id", "agent_name", "request_id", "type", "status", "priority",
    "title", "question", "options", "context", "execution_id",
    "created_at", "expires_at", "response", "response_text", "responded_at",
    "acknowledged_at", "cleared_at",
    "sync_state", "sync_detail", "sync_updated_at", "last_confirmed_at",
    "delivery_state", "delivery_detail", "delivery_updated_at",
    "divergence_acknowledged_at",
    "disposition", "disposed_at", "disposed_by", "disposition_reason", "batch_id",
    "raised_by", "channel", "to_role", "proposal", "supersedes_expired",
    "replaces", "replaced_by",  # #3247 — uuids; the readback maps them to request_ids
    "aging", "aged_since",
    "subject", "last_seen_at",  # #3246: a platform alert's condition key + latest reading
    "wake_state",  # ent#1108 AC #4, ent#1135: pending (not woken) | owed (being delivered) | woken
    # abilityai/trinity-enterprise#1367: a re-raised alert's first raise and count
    "first_raised_at", "raise_count",
)


# The two keys of an ask's `context` that `_without_run_ids` leaves out: the turn
# that raised it, and the turn that one continues.
_CONTEXT_RUN_IDS = ("execution_id", "continues_execution_id")


def _without_run_ids(rows: List[Dict[str, Any]], current_user: User) -> List[Dict[str, Any]]:
    """`rows` with their `execution_id`, and the `_CONTEXT_RUN_IDS` keys of their
    `context`, only where the caller reads the agent above the share tier
    (trinity-enterprise#1863), by the rule the execution routes use
    (`agent_viewer_tier`). The column stays in the row and reads None. The tier
    is looked up once per agent (#4672), and not at all for a row with none of
    the three. Runs last: the notices built from a row read the stored values."""
    tiers: Dict[str, str] = {}
    shown = []
    for row in rows:
        context = row.get("context")
        in_context = isinstance(context, dict) and any(key in context for key in _CONTEXT_RUN_IDS)
        if row.get("execution_id") is not None or in_context:
            agent = row["agent_name"]
            if agent not in tiers:
                tiers[agent] = agent_viewer_tier(current_user, agent)
            if tiers[agent] == VIEWER_SHARE:
                row = {**row, "execution_id": None}
                if in_context:
                    row["context"] = {k: v for k, v in context.items() if k not in _CONTEXT_RUN_IDS}
        shown.append(row)
    return shown


def _for_principal(items: List[Dict[str, Any]], current_user: User) -> List[Dict[str, Any]]:
    if is_person_principal(current_user):
        # #4672: this list is polled every 15 s and a gate approval used to cost
        # 2-12 queries of its own (its record, each approver's name, the
        # viewer's access to two agents). One scope, one read per kind.
        with request_memo.scope():
            skill_gate_service.prefetch_cards(
                items, run_viewer=current_user.username, name_approvers=True)
            return _without_run_ids(_person_rows(items, current_user), current_user)
    # #715: the platform's heads-ups ABOUT a person (a client's complaint, the
    # client addresses behind a shared inbox) are the operator's, not a machine's.
    return _without_run_ids([
        {key: item[key] for key in _MACHINE_ROW_FIELDS if key in item}
        for item in items
        if not operator_queue_service.is_about_a_person(item)
    ], current_user)


@request_memo.memoized
def _turn_name(kind: str, ref: str) -> Optional[str]:
    """The schedule's or the account's name, read once per page (#4672)."""
    if kind == turn_tier_service.AUTHOR_SCHEDULE:
        schedule = db.get_schedule(ref)
        return schedule.name if schedule else None
    return recorded_email(db.get_user_by_id(int(ref)))


def _ended_turn(item: Dict[str, Any], current_user: User) -> Optional[Dict[str, Any]]:
    """Whose turn the agent ended its own ask in, for a person's view
    (abilityai/trinity-enterprise#1632): `{kind: person | schedule | nobody,
    name}`, or None when it is not known. Who else talks to the agent is its
    owner's to see: anybody else reads a person's name only when it is their
    own. A name that cannot be read is None and never fails the list."""
    kind, _, ref = (item.get("ended_for") or "").partition(":")
    if kind == turn_tier_service.AUTHOR_NOBODY:
        return {"kind": "nobody", "name": None}
    if kind not in (turn_tier_service.AUTHOR_USER, turn_tier_service.AUTHOR_SCHEDULE):
        return None
    name = None
    try:
        if (kind == turn_tier_service.AUTHOR_SCHEDULE or ref == str(current_user.id)
                or approver_run_service.owner_tier_viewer(item["agent_name"], current_user.username)):
            name = _turn_name(kind, ref)
    except Exception:  # noqa: BLE001 - a missing name, not a missing list
        logger.warning("could not name whose turn ended an ask", exc_info=True)
    return {"kind": "person" if kind == turn_tier_service.AUTHOR_USER else "schedule", "name": name}


def _person_rows(items: List[Dict[str, Any]], current_user: User) -> List[Dict[str, Any]]:
    # #3242: whether the reserved "(something else)" answer applies — the
    # sink's own predicate, so no operator surface offers a chip that 422s.
    # A bare boolean; the machine view never needs it (it cannot answer).
    # trinity-enterprise#755: `gate` is the gated-skill approval card's
    # platform view (None for every other row) — who asked, who it waits
    # on, whether THIS person may decide, how it ended.
    # abilityai/trinity-enterprise#1632: the stored reference stays here; the
    # view says it in words (`ended_turn`).
    return [{**{k: v for k, v in item.items() if k != "ended_for"},
             "ended_turn": _ended_turn(item, current_user),
             "decided_by_options": ask_service.decided_by_options(item),
             "gate": skill_gate_service.card_view(
                 item, viewer_email=current_user.email,
                 run_viewer=current_user.username, name_approvers=True),
             # trinity-enterprise#901: which ending the agent authored
             # (replaced | withdrawn | None), derived once server-side.
             "agent_ending": ask_service.agent_ending_kind(item),
             # trinity-enterprise#980: a gate approval addressed to someone
             # else reads as theirs, with no controls — not as a refusal.
             "addressed": ask_service.addressed_view(
                 item, ask_service.Actor(email=current_user.email or "", user=current_user)),
             # trinity-enterprise#1437: what this owner's or admin's answer
             # will do — run the proposal with owner-level access, or not.
             # Person rows only: never in `_MACHINE_ROW_FIELDS`.
             "approval_run": approver_run_service.card_notice(
                 item, viewer_id=getattr(current_user, "id", None),
                 viewer_email=getattr(current_user, "email", None)),
             # trinity-enterprise#1749: what THIS person may not answer and
             # why (a run's starter on an irreversible release), worked out
             # per viewer, never written on the row. Person rows only. The
             # viewer is named as the family's answer path names a person:
             # the email, else a label no address can equal (an account with no
             # email, such as the admin, starts and answers under its username).
             "not_approvable": ask_service.withheld_answer(
                 item, recorded_email(current_user))}
            for item in items]


# The agent's own readback (trinity-enterprise#611). An ALLOWLIST, so a column
# added later stays out until someone decides an agent should read it. No person's
# email, no person refs, no platform sync internals; `to_role` is the role the ask
# was addressed to, never the person it resolved to.
_READBACK_FIELDS = (
    "id", "request_id", "agent_name", "type", "priority", "status",
    "title", "question", "options", "created_at", "expires_at",
    "response", "response_text", "responded_at",
    "disposition", "disposed_at", "disposed_by", "disposition_reason",
    "raised_by", "channel", "to_role", "proposal", "supersedes_expired",
    "replaces", "replaced_by",  # #3247 — mapped to request_ids below
    "wake_state",  # abilityai/trinity-enterprise#1108 AC #4
)


def _actor(current_user: User, request: Request) -> ask_service.Actor:
    scope = getattr(current_user, "mcp_scope", None)
    return ask_service.Actor(
        # The email or none (abilityai/trinity-enterprise#1670): a username is free
        # text and may read as the address of the person an ask waits for.
        email=current_user.email or None,
        user=current_user,
        ip=request.client.host if request.client else None,
        endpoint=request.scope["path"],
        # trinity-enterprise#1437: a session or a key — an answer through a key
        # is given with no card, and the audit row says so.
        via="platform_session" if scope is None else f"mcp_key:{scope}",
    )


# ============================================================================
# Endpoints
# ============================================================================

@router.get("")
async def list_queue_items(
    status: Optional[str] = Query(None, description="Filter by status"),
    type: Optional[str] = Query(None, description="Filter by type"),
    priority: Optional[str] = Query(None, description="Filter by priority"),
    agent_name: Optional[str] = Query(None, description="Filter by agent"),
    since: Optional[str] = Query(None, description="Items created after this ISO timestamp"),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    agent_names: Optional[List[str]] = Query(
        None,
        description=(
            "Narrow to these agents (repeat the parameter per name, at most 500). "
            "Only ever narrows what the caller may see (trinity-enterprise#815)."
        ),
    ),
    cursor: Optional[str] = Query(
        None,
        description=(
            "Keyset walk: 'start' to begin, then each page's next_cursor. Within one "
            "walk no item is returned twice or skipped while the queue changes "
            "(trinity-enterprise#815). Omit for offset paging."
        ),
    ),
    current_user: User = Depends(get_current_user),
):
    """List operator queue items with optional filters.

    trinity-enterprise#815: complete within `limit` — every visibility filter
    runs in SQL before the cut — and says so: `total`, `has_more`,
    `next_offset` (see `operator_queue_service.list_for_principal`). An
    agent-scoped key is narrowed to `{self} ∪ permitted` before the cut;
    `agent_names` narrows any caller further.
    """
    fence = _fence(current_user)
    try:
        return operator_queue_service.list_for_principal(
            current_user,
            accessible=_accessible_set(current_user),
            exclude_about_a_person=not is_person_principal(current_user),
            # trinity-enterprise#866: a client's complaint is the agent owner's.
            owned_agents=None if fence is None else fence.owned,
            # trinity-enterprise#980: a steward's proposal is its addressee's.
            addressee_email=None if fence is None else fence.email,
            # #2915: aging is computed once, here, from the operator's bound —
            # the frontend renders `aging`/`aged_since`, it never recomputes
            # them. The two flag counts are the visible escalation (undelivered
            # answers, items the agent closed on its side) the Operations header
            # shows instead of minting queue items about queue items.
            project=lambda rows: _for_principal(
                operator_queue_service.annotate_aging(_drop_hidden(rows, fence)), current_user),
            filters=dict(status=status, type=type, priority=priority,
                         agent_name=agent_name, since=since),
            limit=limit,
            offset=offset,
            agent_names=agent_names,
            cursor=cursor,
        )
    except operator_queue_service.QueueListError as e:
        raise HTTPException(status_code=e.status_code, detail=e.message)


@router.get("/stats")
async def get_queue_stats(
    current_user: User = Depends(get_current_user),
):
    """Get queue statistics (counts by status, type, priority, agent)."""
    accessible = _accessible_set(current_user)
    return db.get_operator_queue_stats(accessible_agent_names=accessible)


@router.post("/bulk-cancel")
async def bulk_cancel_queue_items(
    body: BulkCancelRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Cancel a list of pending queue items in one call (#1017).

    Only the listed ids are touched; non-pending or inaccessible ids are
    skipped (reported in `skipped`). Affects all operators of the agents.

    trinity-enterprise#611: a person only; the sweep's rows share one
    `batch_id` (returned), carry the optional `reason`, and are audited and
    woken as ONE event — the ids it actually cancelled, never the ids asked for.
    """
    reject_non_person_principal(current_user)
    accessible = _accessible_set(current_user)
    ids = list(dict.fromkeys(body.ids))  # dedupe, keep order — honest skipped count
    # trinity-enterprise#866: an owner-only row a caller cannot read is not
    # theirs to end either; it counts as skipped, like an inaccessible id.
    cancellable = [i for i in ids
                   if not _hidden_for(db.get_operator_queue_item(i) or {}, current_user)]
    ending = ask_service.bulk_cancel(
        cancellable, accessible, actor=_actor(current_user, request), reason=body.reason,
    )
    cancelled = len(ending.rows)
    # trinity-enterprise#1096 (R6): of the skipped, the fenced cards the actor
    # is not on — ended one at a time, with a reason.
    return {"cancelled": cancelled, "skipped": len(ids) - cancelled, "batch_id": ending.batch_id,
            "skipped_fenced": ending.skipped_fenced}


@router.post("/clear-resolved")
async def clear_resolved_queue_items(
    body: ClearResolvedRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Hide terminal (acknowledged/cancelled/expired) queue items (#1017).

    Sets cleared_at so the rows drop out of listings; actual deletion is
    deferred to the retention sweep (#1142) because a DELETE could be
    resurrected by the sync loop (see db layer docstring). 'responded'
    items awaiting agent acknowledgement are kept visible — their response
    still has to be delivered to the agent. Affects all operators of the
    agents. Idempotent: an empty match returns {"cleared": 0}.
    """
    accessible = _accessible_set(current_user)
    if body.agent_name:
        _assert_agent_accessible(body.agent_name, accessible)

    cleared = db.clear_resolved_operator_queue_items(
        agent_name=body.agent_name,
        accessible_agent_names=accessible,
    )

    if cleared > 0:
        await platform_audit_service.log(
            event_type=AuditEventType.OPERATOR_QUEUE,
            event_action="clear_resolved",
            source="api",
            actor_user=current_user,
            actor_ip=request.client.host if request.client else None,
            target_type="operator_queue",
            target_id=body.agent_name,
            endpoint=request.scope["path"],
            details={"cleared": cleared, "agent_name": body.agent_name},
        )
        if _websocket_manager:
            # #715: the count only. A fleet-level trigger reaches every `/ws`
            # connection, and any key can mint a ticket; listeners refetch.
            await _websocket_manager.broadcast(json.dumps({
                "type": "operator_queue_cleared",
                "data": {
                    "scope": "resolved",
                    "count": cleared,
                }
            }))

    return {"cleared": cleared}


@router.get("/{item_id}")
async def get_queue_item(
    item_id: str,
    current_user: User = Depends(get_current_user),
):
    """Get a single queue item by ID."""
    item = db.get_operator_queue_item(item_id)
    # trinity-enterprise#631: a person's tag is read through its addressee's own
    # door only — to the operator's door it is a row that is not there.
    if not item or operator_queue_service.is_person_tag(item):
        raise HTTPException(status_code=404, detail="Queue item not found")
    accessible = _accessible_set(current_user)
    _assert_agent_accessible(item["agent_name"], accessible)
    if _hidden_for(item, current_user):
        raise HTTPException(status_code=404, detail="Queue item not found")  # ent#866
    visible = await asyncio.to_thread(
        lambda: _for_principal(operator_queue_service.annotate_aging([item]), current_user))
    if not visible:
        # #715: a row about a person reads, to a machine, like one that is not there.
        raise HTTPException(status_code=404, detail="Queue item not found")
    return visible[0]


@router.post("/{item_id}/respond")
async def respond_to_queue_item(
    item_id: str,
    body: OperatorResponse,
    request: Request,
    current_user: User = Depends(get_current_user),
):
    """Submit an operator response to a pending queue item.

    trinity-enterprise#611: a person only — refused before the row is read, so an
    agent key learns nothing about which ids exist. The answer, its ledger, its
    audit row, its broadcast and the ent#329 resume all happen in the ask sink.
    """
    reject_non_person_principal(current_user)
    existing = db.get_operator_queue_item(item_id)
    # trinity-enterprise#631: the same "not there" GET gives a person's tag.
    if not existing or operator_queue_service.is_person_tag(existing):
        raise HTTPException(status_code=404, detail="Queue item not found")

    accessible = _accessible_set(current_user)
    _assert_agent_accessible(existing["agent_name"], accessible)
    if _hidden_for(existing, current_user):
        raise HTTPException(status_code=404, detail="Queue item not found")  # ent#866

    if existing["status"] != "pending":
        raise HTTPException(
            status_code=400,
            detail=f"Cannot respond to item with status '{existing['status']}'"
        )

    # #2915: the agent rewrote or closed its own copy of this item after the
    # platform ingested it. The card the human read is the platform's frozen
    # snapshot; delivering an answer to it would hand the agent a decision
    # about a different question. Refused, named, until the human has SEEN the
    # divergence and answers anyway (`acknowledge_divergence`, set by the UI on
    # the second click). The portal answer path carries the same rule.
    if (
        existing.get("sync_state") in operator_queue_service.REFUSE_RESPONSE_STATES
        and not body.acknowledge_divergence
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "item_diverged",
                "message": "The agent changed this item after you opened it. Review it and send again.",
                "sync_state": existing.get("sync_state"),
                "sync_detail": existing.get("sync_detail"),
            },
        )

    try:
        # #2376: the decision has to be one the AGENT offered — checked by the
        # ask sink, the one writer of an answer (trinity-enterprise#611), before
        # anything is written.
        ending = ask_service.answer(
            existing,
            response=body.response,
            response_text=body.response_text,
            actor=_actor(current_user, request),
            responded_by_id=str(current_user.id),
            # #2989 review: the acknowledgement is recorded on the row so the
            # write-back delivers into the entry as it is now ("send again to
            # answer anyway").
            divergence_acknowledged=bool(
                body.acknowledge_divergence
                and existing.get("sync_state") in operator_queue_service.REFUSE_RESPONSE_STATES
            ),
        )
    except ResponseNotOfferedError as e:
        # Nothing checked this at any layer before #2376, so #2370 recorded
        # `"approved"` against `["Approve", "Deny"]` for five months with no 4xx.
        # Named 422 rather than a bare one: the options are agent-authored, so a
        # refusal that does not list them leaves the operator guessing.
        raise HTTPException(
            status_code=422,
            detail={
                "code": e.code,
                "message": str(e),
                "offered_options": e.options,
            },
        )
    except ReservedAnswerError as e:
        # #3242: the reserved "(something else)" decision — named so the caller
        # can act: `instruction_required`, `reserved_value` or `not_off_menu`.
        raise HTTPException(status_code=422, detail={"code": e.code, "message": str(e)})
    except ask_service.CredentialAnswerRefused as e:
        # trinity-enterprise#1066: a credential ask is answered only through
        # the secret field in the person's Workspace; the respond box would put
        # the value into the row and the agent's wake. Nothing was written.
        raise HTTPException(status_code=422, detail={
            "code": e.code,
            "message": "This ask is answered in the person's Workspace through the secret "
                       "field it opened; a typed response cannot answer it.",
        })
    except ask_service.AskNotFound:
        raise HTTPException(status_code=404, detail="Queue item not found")
    except ask_service.AskNotAddressee as e:
        # trinity-enterprise#751: a gated-skill approval is decided only by a
        # person it was addressed to; #1042: an ask to a canon role only by a
        # person seated in it — named by the role's label, never a person.
        # trinity-enterprise#1096: `waiting_on` + `seat` on every refusal; a
        # gate approval's message names the person, and an admin is told the
        # two verbs (re-address, or end with a reason).
        raise HTTPException(status_code=403, detail=e.detail(
            admin_verbs=ask_service._gate_admin(current_user)))
    except ask_service.AskConflict as conflict:
        # The response was NOT recorded — surfaced instead of a silent 200
        # (#1017). `expired`: still pending but past its deadline (#611) — the
        # poller has not swept it yet, and an approval must not land after it.
        if conflict.code == "readdressed":
            # trinity-enterprise#1096 (R5): moved after this caller read it.
            raise HTTPException(status_code=409,
                                detail=ask_service.readdressed_detail(conflict.item))
        if conflict.code == "expired":
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "expired",
                    "message": "This ask expired before it was answered — the response was not recorded.",
                },
            )
        raise HTTPException(
            status_code=409,
            detail=f"Item is no longer pending (now '{conflict.item['status']}') — response was not recorded"
        )
    return _without_run_ids([ending.rows[0]], current_user)[0]


@router.post("/{item_id}/cancel")
async def cancel_queue_item(
    item_id: str,
    request: Request,
    body: Optional[OperatorCancel] = None,
    current_user: User = Depends(get_current_user),
):
    """Cancel a pending queue item.

    trinity-enterprise#611: a person only; an optional `reason` (≤ 500 chars) is
    recorded on the row and framed as data in the agent's wake. Audited,
    broadcast and woken through the ask sink; a cancel that lost the race to an
    answer or an expiry is a 409, never a 200 over an ending that did not happen.
    """
    reject_non_person_principal(current_user)
    existing = db.get_operator_queue_item(item_id)
    # trinity-enterprise#631: the same "not there" GET gives a person's tag.
    if not existing or operator_queue_service.is_person_tag(existing):
        raise HTTPException(status_code=404, detail="Queue item not found")

    accessible = _accessible_set(current_user)
    _assert_agent_accessible(existing["agent_name"], accessible)
    if _hidden_for(existing, current_user):
        raise HTTPException(status_code=404, detail="Queue item not found")  # ent#866

    if existing["status"] != "pending":
        raise HTTPException(
            status_code=400,
            detail=f"Cannot cancel item with status '{existing['status']}'"
        )

    try:
        ending = ask_service.cancel(
            item_id, actor=_actor(current_user, request), reason=body.reason if body else None,
        )
    except ask_service.AskNotFound:
        raise HTTPException(status_code=404, detail="Queue item not found")
    except ask_service.AskNotAddressee as e:
        # trinity-enterprise#751: only its addressee or an admin cancels a
        # gated-skill approval (#1042: named by its role when it has one;
        # trinity-enterprise#1096: who it waits for, structured).
        raise HTTPException(status_code=403, detail=e.detail(cancelling=True))
    except ask_service.AskReasonRequired:
        # trinity-enterprise#1096: an admin ending someone else's decision.
        raise HTTPException(status_code=422, detail={
            "code": "reason_required",
            "message": "This card waits for someone else's decision; give a reason to end it.",
        })
    except ask_service.AskConflict as conflict:
        if conflict.code == "readdressed":
            raise HTTPException(status_code=409,
                                detail=ask_service.readdressed_detail(conflict.item))
        raise HTTPException(
            status_code=409,
            detail=f"Item is no longer pending (now '{conflict.item['status']}') — it was not cancelled"
        )
    return _without_run_ids([ending.rows[0]], current_user)[0]


@router.post("/{item_id}/readdress")
async def readdress_queue_item(
    item_id: str,
    body: OperatorReaddress,
    request: Request,
    current_user: User = Depends(require_admin),
    _person: User = Depends(require_person),
):
    """An instance admin moves one pending card (trinity-enterprise#1096):
    `to: rule` re-runs the rule that raised it, `to: admin` takes a
    registered family's card to the admin seat. No person picker; the reason
    is required and only its presence is audited.

    Human-only and admin-only (`require_admin` + `require_person`): changing
    who decides is a grant, never an agent's call — the `# mcp:` header says
    so. The row's visibility is the same as the read's: a row the admin cannot
    see is the uniform 404.
    """
    existing = db.get_operator_queue_item(item_id)
    if not existing or operator_queue_service.is_person_tag(existing):
        raise HTTPException(status_code=404, detail="Queue item not found")
    _assert_agent_accessible(existing["agent_name"], _accessible_set(current_user))
    if _hidden_for(existing, current_user):
        raise HTTPException(status_code=404, detail="Queue item not found")
    try:
        return ask_service.admin_readdress(
            item_id, to=body.to, reason=body.reason, actor=_actor(current_user, request))
    except ask_service.AskNotFound:
        raise HTTPException(status_code=404, detail="Queue item not found")
    except ask_service.ReaddressRefused as e:
        raise HTTPException(status_code=e.status,
                            detail={"code": e.code, "message": e.message, **e.data})


@router.get("/agents/{agent_name}")
async def get_agent_queue_items(
    agent_name: str,
    status: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=500),
    current_user: User = Depends(get_current_user),
):
    """Get queue items for a specific agent."""
    accessible = _accessible_set(current_user)
    _assert_agent_accessible(agent_name, accessible)
    fence = _fence(current_user)
    items = db.list_operator_queue_items(
        agent_name=agent_name,
        status=status,
        limit=limit,
        # trinity-enterprise#815: a machine's about-a-person exclusion runs in
        # SQL, before the limit, so those rows can no longer empty the page.
        exclude_request_id_prefixes=(
            None if is_person_principal(current_user)
            else operator_queue_service.ABOUT_A_PERSON_ID_PREFIXES),
        # trinity-enterprise#866/#980: before the limit, like the line above
        **_fence_filters(fence),
    )
    shown = _drop_hidden(items, fence)
    items = await asyncio.to_thread(
        lambda: _for_principal(operator_queue_service.annotate_aging(shown), current_user))
    return {"agent_name": agent_name, "items": items, "count": len(items)}


# ============================================================================
# The agent raises an ask, and reads it back (trinity-enterprise#611)
# ============================================================================

@agent_router.post("/{name}/operator-queue")
async def raise_my_ask(
    body: OperatorAskCreate,
    response: Response,
    name: str = Depends(get_self_acting_agent),
    current_user: User = Depends(get_current_user),
    x_trinity_execution_id: Optional[str] = Header(None, max_length=128),
):
    """An agent asks a person for a decision — one call, validated here, stored,
    broadcast, and answered with a receipt. No file is written.

    The calling agent only, as itself (`get_self_acting_agent`): the record
    says an agent raised it. 201 with the receipt on a create; 200 with the
    FIRST ask's receipt (`status: "replayed"`) when this `request_id` was
    already raised, so a retry is a no-op. Refusals carry named codes — 422
    for a malformed ask, 429 for the caps.

    A credential ask whose destination names `key_env` has that variable read
    from this agent's own `.env` first (trinity-enterprise#1158 §2), so a
    missing or unusable key is refused before a person types anything. The
    sink decides whether the result applies; an unreadable file decides nothing.
    A credential ask whose value lands in this agent, or whose destination
    names a `key_env` in this agent's environment, has the agent's runtime
    read from its container the same way, so the runtime's own model key is
    refused (as the name, or as the key's variable) before a person types
    anything; a runtime that cannot be read decides nothing, and the answer
    re-checks.
    """
    ask = body.model_dump(exclude_none=True)
    key_env = _destination_key_env(ask)
    key_state = (await credential_sink.key_env_state(name, key_env)
                 if key_env is not None else None)
    runtime = (await credential_sink.read_runtime_off_loop(name)
               if _lands_in_this_agent(ask) or key_env is not None else None)
    try:
        receipt = ask_service.raise_ask(
            name,
            ask,
            raised_by="agent",
            channel="mcp",
            actor_user=current_user,
            # ent#661 v3: the raising turn as the platform saw it (#2392).
            platform_execution_id=x_trinity_execution_id,
            destination_key_state=key_state,
            credential_runtime=runtime,
        )
    except ask_service.AskRejected as e:
        raise HTTPException(
            status_code=e.status_code,
            detail={"code": e.code, "message": e.message, **e.extra},
        )
    response.status_code = 201 if receipt["status"] == "created" else 200
    return receipt


def _lands_in_this_agent(ask: Dict[str, Any]) -> bool:
    """A credential ask whose value is stored in the asking agent itself: no
    destination on another Trinity."""
    context = ask.get("context")
    return (ask.get("type") == "credential" and isinstance(context, dict)
            and credential_destination.CONTEXT_KEY not in context)


def _destination_key_env(ask: Dict[str, Any]) -> Optional[str]:
    """The `key_env` a credential ask's destination names, when it names a
    valid variable (trinity-enterprise#1158 §2); None for every other ask, an
    `instance` destination, or a shape `raise_ask` will refuse anyway."""
    if ask.get("type") != "credential":
        return None
    destination = (ask.get("context") or {}).get(credential_destination.CONTEXT_KEY)
    if not isinstance(destination, dict) or "instance" in destination:
        return None
    key_env = destination.get("key_env")
    if credential_ask_policy.ask_name_problem(key_env) is not None:
        return None
    return key_env


@agent_router.get("/{name}/operator-queue/{request_id}")
async def get_my_ask(
    request_id: str,
    name: str = Depends(get_self_acting_agent),
):
    """How one of this agent's asks stands, by the `request_id` the agent chose.

    The agent's delivery channel for an ending: still readable after Clear All
    (which only hides a row from the operator's list), and the only way an agent
    that was stopped when its ask ended learns how it ended. The calling agent
    only, as itself (`get_self_acting_agent`); a redacted projection
    (`_READBACK_FIELDS`) that never carries a person's email.
    """
    item = db.get_operator_queue_item_for_agent_by_request_id(name, request_id)
    # #715 / trinity-enterprise#751: a row whose text names a person (a skill-gate
    # card or notice — its id is readable in the executor's own skipped run) is
    # the operator's; the same 404 as an unknown id.
    if not item or operator_queue_service.is_about_a_person(item):
        raise HTTPException(status_code=404, detail="Ask not found")
    readback = {key: item.get(key) for key in _READBACK_FIELDS}
    # The row stores the predecessor's uuid; the agent knows its asks by the
    # request_id it chose, and the receipt names the predecessor that way too.
    readback["supersedes_expired"] = ask_service.request_id_of(item.get("supersedes_expired"))
    # #3247: the replace link, both ways, the same way.
    readback["replaces"] = ask_service.request_id_of(item.get("replaces"))
    readback["replaced_by"] = ask_service.request_id_of(item.get("replaced_by"))
    # trinity-enterprise#901: which ending the agent authored (replaced |
    # withdrawn | None), derived once server-side, never inferred from the link.
    readback["agent_ending"] = ask_service.agent_ending_kind(item)
    return readback


@agent_router.post("/{name}/operator-queue/{request_id}/withdraw")
async def withdraw_my_ask(
    request_id: str,
    body: OperatorAskWithdraw,
    name: str = Depends(get_self_acting_agent),
    current_user: User = Depends(get_current_user),
):
    """The agent ends one of its OWN pending asks with a reason and no successor
    (trinity-enterprise#901) — the question answered itself, the action is no
    longer needed. The calling agent only, as itself (`get_self_acting_agent`;
    deliberately NOT `reject_non_person_principal` — this door is agent-only).
    200 with the receipt (`status: "withdrawn"`), or `status: "replayed"` when
    this agent already withdrew it. Refusals carry named codes: 404
    `ask_not_found` (uniform — unknown, another agent's, a gate's, the
    platform's), 409 `ask_ended` (a person answered or ended it first; the
    answer stands), 422 `invalid_reason`.
    """
    try:
        return ask_service.withdraw(name, request_id, body.reason, actor_user=current_user)
    except ask_service.AskRejected as e:
        raise HTTPException(
            status_code=e.status_code,
            detail={"code": e.code, "message": e.message, **e.extra},
        )
