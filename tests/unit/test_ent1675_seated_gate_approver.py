"""abilityai/trinity-enterprise#1675 — the gate half: a seated decider's Approve
runs a held request from someone without commands as their own turn.

A gated skill names who approves it (primary, approver, or a canon role). When
the person who fills that role, with seat reach on the agent, approves a
request that would replay without commands (a share-only person's, a
visitor's), the run is their own turn: `approved_action`, `source_user_id` =
them, rated `(owner, seat, them)`, carrying only the request text the card
showed. A seated colleague's request already replays with commands, so it
stays the colleague's run. An approval the platform did not act on within a
day ends as not run, for every approver, and both people are told (G1).

Real database, real ask sink, real `resolve` → `_approve` → `_dispatch_approved`
(the ent#1437 gate harness); the private module's answers are stood in.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest

from db_harness import db_backend, run as _hrun  # noqa: F401
from unit.test_ent1437_gate_lift import (  # noqa: F401 — fixtures and helpers
    EMAIL, MATE, OWNER, TEXT, _approve, _workspace_request, world,
)

import services.ask_service as _ASK  # noqa: E402
import services.skill_gate_service as _GATE  # noqa: E402
from database import db  # noqa: E402
from db_models import UserCreate  # noqa: E402
from models import User  # noqa: E402
from services import turn_tier_service as T  # noqa: E402

pytestmark = pytest.mark.unit

DECIDER = "zq1675g-decider"
EMAIL[DECIDER] = f"{DECIDER}@example.com"
VISITOR = "zq1675g-visitor@example.com"
ROLE_ID = "finance-lead"
SEATED_REPLY_LINE = (
    "This run carries out a request that a person who decides for this agent approved. It "
    "runs as their turn, with commands, which the one who made the request does not have. "
    "Your final reply, or an excerpt of it, goes back to whoever made the request. Write it "
    "for them, keep it short, and include only what they may see.")


class _Seats:
    def __init__(self, world):
        self.world, self.reach, self.roles, self.role_ids = world, set(), {}, {}

    def seat_reach(self, _db, user_id, agent_name, *_):
        return (int(user_id), agent_name) in self.reach

    def assignment_for(self, *a, **k):
        return None

    def people_for(self, agent, role):
        return {"emails": list(self.roles.get(role, []))}

    def people_for_role_id(self, agent, role_id):
        return {"emails": list(self.role_ids.get(role_id, []))}

    def seat(self, who, role, *, reach=True):
        if reach:
            self.reach.add((self.world.ids[who], self.world.agent))
        if role.startswith("role:"):
            self.role_ids.setdefault(role[len("role:"):], []).append(EMAIL[who])
        else:
            self.roles.setdefault(role, []).append(EMAIL[who])


@pytest.fixture
def gated(world, monkeypatch):
    """`gated(role)`: the skill's approver is `role`, filled by DECIDER."""
    from services import assignment_provider as AP

    db.create_user(UserCreate(username=DECIDER, role="user", email=EMAIL[DECIDER]))
    db.share_agent(world.agent, OWNER, EMAIL[DECIDER])
    world.ids[DECIDER] = db.get_user_by_username(DECIDER)["id"]
    seats = _Seats(world)
    monkeypatch.setattr(T, "_seat_reach_provider", seats.seat_reach)
    monkeypatch.setattr(T, "_person_tier_provider", None)
    monkeypatch.setattr(AP, "_provider", seats)
    db.set_guardrails_config(world.agent, {T.VISITOR_SHELL_KEY: False})
    notes = []
    monkeypatch.setattr(_GATE, "_note_to_person",
                        lambda record, email, kind, text: notes.append((email, kind)))

    def gate(role="approver", *, reach=True):
        seats.seat(DECIDER, role, reach=reach)
        monkeypatch.setattr(_GATE, "list_skill_gates", lambda a: (
            {"pay-invoice": _GATE.SkillGate(approver=role)} if a == world.agent else {}))
        return seats

    gate.notes = notes
    return gate


def _visitor_request(world) -> str:
    requester = _GATE.Requester(kind=_GATE.KIND_PUBLIC, key=f"public:{VISITOR}", email=VISITOR)
    dispatch = _GATE.frozen_dispatch(triggered_by="public", source_user_email=VISITOR)

    async def _go():
        try:
            await _GATE.enforce(world.agent, request_text=TEXT, requester=requester,
                                triggered_by="public", dispatch=dispatch)
        except _GATE.SkillApprovalRequired as e:
            return e.request_id
        raise AssertionError("expected an approval")
    return asyncio.run(_go())


def _card(world, rid, who):
    item = db.get_operator_queue_item_for_agent_by_request_id(world.agent, rid)
    return _GATE.card_view(item, viewer_email=EMAIL[who], run_viewer=who)


def _assert_ran_as_their_own_turn(world, record, who=DECIDER):
    run_id = record["dispatched_execution_id"]
    row = db.get_execution(run_id)
    assert row.triggered_by == "approved_action"
    assert int(row.source_user_id) == world.ids[who]
    assert (row.source_user_email, row.source_channel) == (None, None)
    rating = T.turn_actor(db, world.agent, run_id)
    assert rating == (T.OWNER, T.SEAT, world.ids[who])
    assert T.shell_allowed(db, world.agent, rating[0], rating[1]) is True
    assert T.restricts_standing_work(db, world.agent, rating[0], rating[1]) is True
    (spawned,) = world.spawned[-1:]
    assert spawned["request"].message == TEXT
    assert (spawned["request"].model, spawned["request"].allowed_tools) == (None, None)


@pytest.mark.parametrize("role", ["approver", "primary", f"role:{ROLE_ID}"])
@pytest.mark.parametrize("requester", ["shared", "visitor"])
def test_the_seated_approvers_approval_runs_the_request_as_their_own_turn(
        world, gated, requester, role):
    gated(role)
    rid = _workspace_request(world) if requester == "shared" else _visitor_request(world)
    record = _approve(world, rid, by=DECIDER)
    _assert_ran_as_their_own_turn(world, record)
    assert SEATED_REPLY_LINE in (world.spawned[-1]["request"].system_prompt or "")


def test_the_audit_says_whose_run_it_is(world, gated):
    gated()
    record = _approve(world, _workspace_request(world), by=DECIDER)
    (approved,) = [a for a in world.audits if a.get("event_action") == "skill_gate_outcome"
                   and a["details"]["outcome"] == "approved"]
    assert approved["details"]["run_as"] == "approver"
    assert approved["details"]["approved_by"] == f"user:{world.ids[DECIDER]}"
    assert approved["details"]["execution_id"] == record["dispatched_execution_id"]


def test_a_seated_colleagues_request_stays_the_colleagues_run(world, gated):
    """Decision 4: it already has commands; nothing to lift."""
    seats = gated()
    seats.reach.add((world.ids[MATE], world.agent))
    record = _approve(world, _workspace_request(world), by=DECIDER)
    row = db.get_execution(record["dispatched_execution_id"])
    assert row.triggered_by == "public"
    assert row.source_user_email == EMAIL[MATE]
    assert T.turn_actor(db, world.agent, row.id) == (T.OWNER, T.SEAT, world.ids[MATE])


def test_with_the_switch_off_the_approval_replays_the_request_as_frozen(world, gated):
    gated()
    db.set_guardrails_config(world.agent, {T.SEAT_REACH_KEY: False, T.VISITOR_SHELL_KEY: False})
    rid = _workspace_request(world)
    card = _card(world, rid, DECIDER)
    assert card["can_decide"] is True and card["runs_as_approver"] is False
    record = _approve(world, rid, by=DECIDER)
    row = db.get_execution(record["dispatched_execution_id"])
    assert row.triggered_by == "public" and row.source_user_email == EMAIL[MATE]


def test_the_card_tells_each_viewer_whose_run_an_approval_starts(world, gated):
    gated()
    rid = _workspace_request(world)
    seated = _card(world, rid, DECIDER)
    assert seated["can_decide"] is True
    assert seated["runs_as_approver"] is True
    assert seated["runs_as_reach"] == "seat"
    assert seated["request"] is None                 # the whole input, never a lead
    owner = _card(world, rid, OWNER)                 # not addressed: cannot decide it
    assert (owner["can_decide"], owner["runs_as_approver"], owner.get("runs_as_reach")) == (
        False, False, None)


def test_the_owners_gate_card_says_owner_reach(world, gated):
    seats = gated("primary", reach=False)
    seats.roles["primary"] = [EMAIL[OWNER]]
    owner = _card(world, _workspace_request(world), OWNER)
    assert (owner["runs_as_approver"], owner.get("runs_as_reach")) == (True, "owner")


@pytest.mark.parametrize("who", ["collaborator", "viewer"])
def test_a_collaborator_or_a_viewer_cannot_decide_the_gate(world, gated, who):
    seats = gated("primary", reach=False)
    seats.roles["primary"] = [EMAIL[MATE]]
    seats.reach.add((world.ids[DECIDER], world.agent))
    if who == "viewer":
        seats.roles["viewer"] = [EMAIL[DECIDER]]
    rid = _workspace_request(world)
    card = _card(world, rid, DECIDER)
    assert (card["can_decide"], card["runs_as_approver"]) == (False, False)
    row = db.get_operator_queue_item_for_agent_by_request_id(world.agent, rid)
    user = User(id=world.ids[DECIDER], username=DECIDER, email=EMAIL[DECIDER], role="user")
    with pytest.raises(_ASK.AskNotAddressee):
        _ASK.answer(row, response=_GATE.APPROVE, response_text=None,
                    actor=_ASK.Actor(email=EMAIL[DECIDER], user=user),
                    responded_by_id=str(world.ids[DECIDER]))


def test_the_approver_cannot_decide_a_gate_that_names_the_primary(world, gated):
    seats = gated("primary", reach=False)
    seats.roles["primary"] = [EMAIL[MATE]]
    seats.seat(DECIDER, "approver")
    assert _card(world, _workspace_request(world), DECIDER)["can_decide"] is False


@pytest.mark.parametrize("by", [OWNER, DECIDER])
def test_an_approval_older_than_a_day_ends_as_not_run_and_both_people_are_told(world, gated, by):
    """G1: the ask half's 24 hours, on the gate half too, for the owner's yes as
    well. Nothing runs, as the requester or as the approver."""
    if by == OWNER:
        gated("primary", reach=False).roles["primary"] = [EMAIL[OWNER]]
    else:
        gated()
    rid = _workspace_request(world)
    row = db.get_operator_queue_item_for_agent_by_request_id(world.agent, rid)
    user = User(id=world.ids[by], username=by, email=EMAIL[by], role="operator")
    _ASK.answer(row, response=_GATE.APPROVE, response_text=None,
                actor=_ASK.Actor(email=EMAIL[by], user=user), responded_by_id=str(world.ids[by]))
    old = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _hrun("UPDATE operator_queue SET responded_at = :t WHERE id = :i", t=old, i=row["id"])
    assert asyncio.run(_GATE.resolve(rid)) == "not_run"
    assert not world.spawned
    assert db.get_gate_request(rid)["state"] == "not_run"
    told = {email for email, _ in gated.notes}
    assert {EMAIL[MATE], EMAIL[by]} <= told


def test_an_approval_within_the_day_runs(world, gated):
    gated()
    rid = _workspace_request(world)
    record = _approve(world, rid, by=DECIDER)
    assert record["state"] in ("dispatched", "running", "succeeded")


def test_a_page_of_gate_cards_costs_a_seated_decider_no_more_per_card_than_the_owner(world, gated):
    """Memoised per (agent, viewer, role), as the list's other reads are (#4672):
    the seated viewer's page grows by no more per card than the owner's."""
    from sqlalchemy import event
    from db.engine import get_engine
    from utils import request_memo

    seats = gated("primary")
    seats.roles["primary"] = [EMAIL[OWNER], EMAIL[DECIDER]]
    items = [db.get_operator_queue_item_for_agent_by_request_id(world.agent, _workspace_request(
        world, text=f"{TEXT} #{i}")) for i in range(6)]
    records = {item["request_id"]: db.get_gate_request(item["request_id"]) for item in items}

    def page(who, n):
        count = [0]

        def on(*_a, **_k):
            count[0] += 1

        engine = get_engine()
        event.listen(engine, "before_cursor_execute", on)
        try:
            with request_memo.scope():
                for item in items[:n]:
                    assert _GATE._runs_as_viewer(item, records[item["request_id"]], True, who)[0]
        finally:
            event.remove(engine, "before_cursor_execute", on)
        return count[0]

    assert page(DECIDER, 6) - page(DECIDER, 1) <= page(OWNER, 6) - page(OWNER, 1)


_REAL_NOTE = _GATE._note_to_person


@pytest.fixture
def told(world, gated, monkeypatch):
    """The Inbox notices as sent — through the real `_note_to_person` into
    the real ask sink: `(addressee, title, text)` for each."""
    monkeypatch.setattr(_GATE, "_note_to_person", _REAL_NOTE)
    real, sent = _ASK.raise_ask, []

    def _recording(agent_name, ask, **kw):
        if ask.get("type") == "alert":
            sent.append((kw.get("addressee"), ask["title"], ask["question"]))
        return real(agent_name, ask, **kw)
    monkeypatch.setattr(_ASK, "raise_ask", _recording)
    return sent


def _answered_by_decider(world, gated) -> tuple:
    """A shared person's request, approved by the seated approver; returns the
    request id and who the card says asked ("Requested by …")."""
    gated()
    rid = _workspace_request(world)
    requester = _card(world, rid, DECIDER)["requester"]["label"]
    row = db.get_operator_queue_item_for_agent_by_request_id(world.agent, rid)
    user = User(id=world.ids[DECIDER], username=DECIDER, email=EMAIL[DECIDER], role="user")
    _ASK.answer(row, response=_GATE.APPROVE, response_text=None,
                actor=_ASK.Actor(email=EMAIL[DECIDER], user=user),
                responded_by_id=str(world.ids[DECIDER]))
    return rid, requester


def test_the_decider_of_a_day_old_approval_is_told_it_as_the_one_who_approved(
        world, gated, told):
    """The decider's notice names the request as someone else's, approved by
    them; the requester's own notice is as before."""
    rid, requester = _answered_by_decider(world, gated)
    _hrun("UPDATE operator_queue SET responded_at = :t WHERE request_id = :r",
          t=(datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ"),
          r=rid)
    assert asyncio.run(_GATE.resolve(rid)) == "not_run"
    assert sorted(told) == sorted([
        (EMAIL[DECIDER], f"A request you approved on {world.agent}: Not run",
         f"Not run — the request {rid} from {requester} to run the skill pay-invoice on "
         f"{world.agent}, which you approved, could not run: the approval is more than a "
         f"day old."),
        (EMAIL[MATE], f"Your gated request on {world.agent}: not_run",
         f"Not run — your request {rid} to run the skill pay-invoice on {world.agent} was "
         f"approved by the agent's approver, but it could not run: the approval is more "
         f"than a day old."),
    ])


def test_the_decider_of_a_run_that_never_started_is_told_it_as_the_one_who_approved(
        world, gated, told):
    """`unknown` (a run claimed but never started) reaches the decider through
    the same branch, worded the same way."""
    rid, requester = _answered_by_decider(world, gated)
    assert db.claim_gate_request_for_dispatch(rid, "zq1675g-lost-run")
    _hrun("UPDATE skill_gate_requests SET decided_at = :t WHERE request_id = :r",
          t=(datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
          r=rid)
    asyncio.run(_GATE.sweep())
    assert db.get_gate_request(rid)["state"] == "unknown"
    assert sorted(told) == sorted([
        (EMAIL[DECIDER], f"A request you approved on {world.agent}: Not confirmed",
         f"Not confirmed — the request {rid} from {requester} to run the skill pay-invoice "
         f"on {world.agent}, which you approved, could not be confirmed to have started. It "
         f"was not retried — check {world.agent}'s executions before asking again."),
        (EMAIL[MATE], f"Your gated request on {world.agent}: unknown",
         f"Not confirmed — your request {rid} to run the skill pay-invoice on {world.agent} "
         f"was approved by the agent's approver, but the run could not be confirmed to have "
         f"started. It was not retried — check {world.agent}'s executions before asking "
         f"again."),
    ])
