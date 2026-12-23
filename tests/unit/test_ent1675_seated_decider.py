"""abilityai/trinity-enterprise#1675 — a seated decider's yes runs what it approves.

An approval the agent raises with a plain Proposed action is often addressed to
the person seated as primary or approver, and that person may be the only one
allowed to answer it. Their first option ran nothing that needed a command:
only the owner's or an admin's yes ran the action as a new turn
(trinity-enterprise#1437), and the answer wake of anybody else's turn has no
commands.

Now the yes of the person who fills the deciding role the ask names (primary,
approver, or a canon role `role:<id>`), who holds seat reach on the agent
(ent#1318: their own turn has the agent in full), runs the action once as their
own turn: `approved_action`, `source_user_id` = them, rated `(owner, seat, them)`
live, with commands and with the owner-only routes closed. Three things must
hold, read at dispatch: the card was put to them (`resolved_to`), they fill the
role now (the seat provider's answer), and they can still open the agent.
The bounds stay ent#1437's: the first option, a plain proposal, once, within a
day, recorded by account. Their answer to their OWN ask continues their own
turn instead, at either door.

Real database, real ask sink, the real wake and lift (the ent#1437 harness);
the private module's two answers (who holds a seat that gives reach, and who
fills each role) are stood in.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from db_harness import db_backend  # noqa: F401 — the harness's database
from unit.test_ent1437_approver_run import (  # noqa: F401 — fixtures and helpers
    ADMIN, EMAIL, FIRST, MATE, OTHER, OWNER, PROPOSAL, QUESTION, REPLY, SECOND, TITLE, TRIGGER,
    _answer, _finish, _hrun, _operations_card, _person, _redispatch, _thread, _turn, wired, world,
)

from database import db  # noqa: E402
from db.write_params import ExecutionResult, TaskExecutionFields  # noqa: E402
from models import TaskExecutionStatus  # noqa: E402
from services import turn_tier_service as T  # noqa: E402
from services.operator_queue_choices import SOMETHING_ELSE  # noqa: E402

pytestmark = pytest.mark.unit

DECIDER = OTHER                      # shared with the agent; seated by each test
ROLE_ID = "finance-lead"
ROLES = {"approver": "approver", "primary": "primary", "role_id": f"role:{ROLE_ID}"}


# ---------------------------------------------------------------------------
# the private module's answers, stood in
# ---------------------------------------------------------------------------


class _Seats:
    """Who holds a seat that gives reach (`seat_reach`), and who fills each
    deciding role (`people_for`, `people_for_role_id`)."""

    def __init__(self, world):
        self.world = world
        self.reach, self.roles, self.role_ids, self.fail = set(), {}, {}, set()

    # turn_tier_service's seat-reach provider
    def seat_reach(self, _db, user_id, agent_name, *_):
        if "seat" in self.fail:
            raise RuntimeError("seat read failed")
        return (int(user_id), agent_name) in self.reach

    # assignment_provider
    def assignment_for(self, *a, **k):
        return None

    def people_for(self, agent, role):
        if "role" in self.fail:
            raise RuntimeError("role read failed")
        return {"emails": list(self.roles.get(role, []))}

    def people_for_role_id(self, agent, role_id):
        if "role" in self.fail:
            raise RuntimeError("role read failed")
        return {"emails": list(self.role_ids.get(role_id, []))}

    def seat(self, who, role="approver", *, reach=True):
        if reach:
            self.reach.add((self.world.ids[who], self.world.agent))
        if role.startswith("role:"):
            self.role_ids.setdefault(role[len("role:"):], []).append(EMAIL[who])
        else:
            self.roles.setdefault(role, []).append(EMAIL[who])

    def unseat(self, who):
        self.reach.discard((self.world.ids[who], self.world.agent))
        for people in (*self.roles.values(), *self.role_ids.values()):
            if EMAIL[who] in people:
                people.remove(EMAIL[who])


@pytest.fixture
def seats(world, monkeypatch):
    from services import assignment_provider as AP

    s = _Seats(world)
    monkeypatch.setattr(T, "_seat_reach_provider", s.seat_reach)
    monkeypatch.setattr(T, "_person_tier_provider", None)
    monkeypatch.setattr(AP, "_provider", s)
    # Visitors without the shell unless a test says otherwise, whatever the default.
    db.set_guardrails_config(world.agent, {T.VISITOR_SHELL_KEY: False})
    return s


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _raise_to(wired, world, turn, to=None, *, kind="approval", options=(FIRST, SECOND),
              proposal=PROPOSAL):
    """An agent's ask addressed by role, through the real sink (`to` resolved
    by the provider at raise time, as the agent's MCP call does)."""
    body = {"request_id": f"a1675-{uuid.uuid4().hex[:10]}", "type": kind, "priority": "high",
            "title": TITLE, "question": QUESTION}
    if to is not None:
        body["to"] = to
    if options is not None:
        body["options"] = list(options)
    if proposal is not None:
        body["proposal"] = dict(proposal)
    receipt = wired.svc.raise_ask(world.agent, body, raised_by="agent", channel="mcp",
                                  platform_execution_id=turn)
    return receipt, db.get_operator_queue_item(receipt["id"])


def _put_to(item, to_role, *people):
    """Rewrite who the stored card was put to (cases the sink would not write)."""
    emails = [EMAIL.get(p, p) for p in people]
    _hrun("UPDATE operator_queue SET to_role = :t, resolved_to = :r, addressed_to_email = :e "
          "WHERE id = :i", t=to_role, r=json.dumps(emails), e=(emails[0] if emails else None),
          i=item["id"])
    return db.get_operator_queue_item(item["id"])


def _unstamped(item):
    """The stored approval as one raised before a seat's stamp existed: a
    primary approval without it stays open to anyone with access to the agent
    (abilityai/trinity-enterprise#1629)."""
    from services.operator_queue_service import _WORKSPACE_DECIDER_SEAT_KEY

    context = item.get("context")
    context = dict(json.loads(context) if isinstance(context, str) else (context or {}))
    assert context.pop(_WORKSPACE_DECIDER_SEAT_KEY, None) is not None
    _hrun("UPDATE operator_queue SET context = :c WHERE id = :i", c=json.dumps(context),
          i=item["id"])
    return db.get_operator_queue_item(item["id"])


def _discussed(world, item, who):
    """The card was discussed in `who`'s Workspace discussion chat first."""
    from client_portal import db as pdb
    from services.operator_queue_service import _WORKSPACE_DISCUSSION_KEY
    from utils.helpers import utc_now_iso

    chat = f"c-{uuid.uuid4().hex[:12]}"
    pdb.create_portal_session(chat, world.agent, EMAIL[who], utc_now_iso())
    db.set_operator_queue_discussion_link(item["id"], _WORKSPACE_DISCUSSION_KEY, chat)
    return db.get_operator_queue_item(item["id"]), chat


def _workspace_answer(wired, world, item, who, response=FIRST, *, account=True):
    """An answer at the Workspace door: a platform account, or a portal token."""
    from client_portal.asks import router as asks_router
    from client_portal.asks.models import WorkspaceAskAnswer
    from client_portal.portal_auth import PortalPrincipal

    if account:
        principal = PortalPrincipal(EMAIL[who], True, True, False, credential="platform_session",
                                    username=who, user_id=world.ids[who])
    else:
        principal = PortalPrincipal(EMAIL[who], False, True, False, credential="portal_session")
    asks_router.answer_ask(item["id"], WorkspaceAskAnswer(response=response), principal=principal)
    wired.drain()
    return wired.rows[-1] if wired.rows else None


def _answered(wired, world, item, who, door, response=FIRST, note=None):
    if door == "workspace":
        return _workspace_answer(wired, world, item, who, response)
    if door == "discussion":
        item, _ = _discussed(world, item, who)
    return _answer(wired, item, _person(world, who), response=response, note=note)


def _asking_turn(world, seats, asker):
    if asker == "shared":
        return _turn(world)                                     # a share-only person, Workspace
    if asker == "seated_colleague":
        seats.reach.add((world.ids[MATE], world.agent))
        return _turn(world)
    if asker == "visitor":
        return _turn(world, "visitor")
    if asker == "visitor_with_shell":
        db.set_guardrails_config(world.agent, {T.VISITOR_SHELL_KEY: True})
        return _turn(world, "visitor")
    if asker == "owner":
        return _turn(world, OWNER)
    if asker == "schedule":
        return _turn(world, OWNER, trigger="schedule", source_user_id=None)
    raise AssertionError(asker)


def _people(item):
    resolved = item.get("resolved_to") or []
    return json.loads(resolved) if isinstance(resolved, str) else list(resolved)


def _no_run(item):
    return db.get_execution(f"ar-{item['id']}") is None


def _assert_ran_as_their_own_turn(world, item, woken, who=DECIDER):
    """The approval's run: its id, its trigger, its record, its live rating."""
    assert woken == f"ar-{item['id']}"
    row = db.get_execution(woken)
    assert row.triggered_by == TRIGGER
    assert int(row.source_user_id) == world.ids[who]
    # The account, nothing else: no email, no link to the asking turn, no channel.
    assert (row.source_user_email, row.continues_execution_id, row.source_channel) == (None, None, None)
    rating = T.turn_actor(db, world.agent, woken)
    assert rating == (T.OWNER, T.SEAT, world.ids[who])
    assert T.shell_allowed(db, world.agent, rating[0], rating[1]) is True
    # Held to the person: the owner-only routes stay closed to it.
    assert T.restricts_standing_work(db, world.agent, rating[0], rating[1]) is True


def _not_their_run(world, item, woken, who=DECIDER):
    assert _no_run(item)
    if woken is not None:
        assert not woken.startswith("ar-")
        assert T.turn_actor(db, world.agent, woken) != (T.OWNER, T.SEAT, world.ids[who])


# ---------------------------------------------------------------------------
# a seated decider's yes runs it, whoever asked, from every door
# ---------------------------------------------------------------------------

ASKERS = ["shared", "seated_colleague", "visitor", "visitor_with_shell", "owner", "schedule"]
DOORS = ["operations", "workspace", "discussion"]


@pytest.mark.parametrize("door", DOORS)
@pytest.mark.parametrize("asker", ASKERS)
def test_the_approvers_yes_runs_the_action_as_their_own_turn(world, wired, seats, asker, door):
    seats.seat(DECIDER, "approver")
    _, item = _raise_to(wired, world, _asking_turn(world, seats, asker), "approver")
    assert _people(item) == [EMAIL[DECIDER]]
    woken = _answered(wired, world, item, DECIDER, door)
    _assert_ran_as_their_own_turn(world, item, woken)


@pytest.mark.parametrize("door", DOORS)
@pytest.mark.parametrize("role", ["primary", "role_id"])
def test_the_primarys_and_a_canon_roles_yes_run_it_too(world, wired, seats, role, door):
    seats.seat(DECIDER, ROLES[role])
    _, item = _raise_to(wired, world, _turn(world), ROLES[role])
    woken = _answered(wired, world, item, DECIDER, door)
    _assert_ran_as_their_own_turn(world, item, woken)


def test_the_run_is_told_whose_turn_it_is_and_what_stays_with_the_owner(world, wired, seats):
    seats.seat(DECIDER, "approver")
    _, item = _raise_to(wired, world, _turn(world), "approver")
    _answer(wired, item, _person(world, DECIDER), note="Only the shared drive, nothing else.")
    message = wired.sent[-1]["message"]
    assert message.startswith(
        "The person who decides for this agent answered an approval request of yours by "
        "choosing the option below. This turn is theirs: you can run commands, as when they "
        "chat with you. Changing this agent (settings, credentials, keys, sharing) and setting "
        "up schedules, loops, reminders or events stay with its owner. Carry out only what the "
        "chosen option means for the proposed action below, once, and nothing more. If it "
        "means not doing it, do nothing and say so.")
    assert "owner-level access" not in message
    assert f'Chosen option: "{FIRST}"' in message
    assert "Only the shared drive, nothing else." in message


def test_the_owners_run_keeps_its_own_words(world, wired, seats):
    seats.seat(DECIDER, "approver")
    _, item = _raise_to(wired, world, _turn(world))
    _answer(wired, item, _person(world, OWNER))
    assert wired.sent[-1]["message"].startswith(
        "The agent's owner or an admin answered an approval request of yours")


def test_the_run_and_the_answer_record_who_approved(world, wired, seats):
    seats.seat(DECIDER, "approver")
    _, item = _raise_to(wired, world, _turn(world), "approver")
    woken = _answer(wired, item, _person(world, DECIDER))
    (dispatch,) = [a for a in wired.audits if a.get("event_action") == "operator_resume_dispatch"]
    assert dispatch["details"]["execution_id"] == woken
    assert dispatch["details"].get("run_as") == "approver"
    assert dispatch["details"]["approved_by"] == f"user:{world.ids[DECIDER]}"


def test_the_run_meets_the_owner_only_fence_through_a_real_request(world, wired, seats):
    """With the agent's own key acting in the run: a schedule set up in the
    seated run is recorded as the seated person, never as the owner, even with
    the owner's own run beside it (trinity-enterprise#1623). Once the seated run
    ends, the owner's run sets one up as the owner."""
    import dependencies as dep

    class _Req:
        def __init__(self, method, path):
            self.method, self.scope = method, {"path": path}
            self.path_params = {"name": world.agent}    # what routing fills in

    def key(run):
        return SimpleNamespace(id=world.ids[OWNER], username=OWNER, role="operator",
                               mcp_scope="agent", agent_name=world.agent, connector_agent=None,
                               portal_delegate=False, is_event_loopback=False,
                               vouched_source_agent=None, _acting_execution_id=run)

    request = _Req("POST", f"/api/agents/{world.agent}/schedules")
    seats.seat(DECIDER, "approver")
    asking = _turn(world)
    _, seated = _raise_to(wired, world, asking, "approver")
    seated_run = _answer(wired, seated, _person(world, DECIDER))
    assert seated_run == f"ar-{seated['id']}"
    _, owners = _raise_to(wired, world, asking)
    owners_run = _answer(wired, owners, _person(world, OWNER))
    assert owners_run == f"ar-{owners['id']}"
    db.update_execution_status(asking, TaskExecutionStatus.SUCCESS, ExecutionResult(response="ok"))
    seated_key = key(seated_run)
    dep._enforce_standing_work_fence(request, seated_key)
    assert seated_key._seat_turn_person == world.ids[DECIDER]
    # While a seated run runs, the owner's runs on the agent are fenced
    # (the running-turn rule); once it ends, the owner's run may.
    with pytest.raises(dep.HTTPException) as refused:
        dep._enforce_standing_work_fence(request, key(owners_run))
    assert refused.value.status_code == 403
    db.update_execution_status(seated_run, TaskExecutionStatus.SUCCESS, ExecutionResult(response="ok"))
    owners_key = key(owners_run)
    dep._enforce_standing_work_fence(request, owners_key)
    assert getattr(owners_key, "_seat_turn_person", None) is None


# ---------------------------------------------------------------------------
# the person's own ask: their own turn goes on, at either door
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("door", ["operations", "discussion"])
def test_the_deciders_own_ask_continues_their_own_turn(world, wired, seats, door):
    seats.seat(DECIDER, "approver")
    turn = _turn(world, OWNER, trigger="chat", source_user_id=world.ids[DECIDER])
    _, item = _raise_to(wired, world, turn, "approver")
    woken = _answered(wired, world, item, DECIDER, door)
    assert _no_run(item)
    assert db.get_execution(woken).continues_execution_id == turn
    assert T.turn_actor(db, world.agent, woken) == (T.OWNER, T.SEAT, world.ids[DECIDER])


def test_the_deciders_own_question_discussed_first_continues_their_turn(world, wired, seats):
    """A typed answer to their own question: no approval, their own turn goes
    on, and the reply goes to the chat where they discussed it."""
    seats.seat(DECIDER, "approver")
    turn = _turn(world, OWNER, trigger="chat", source_user_id=world.ids[DECIDER])
    _, item = _raise_to(wired, world, turn, "approver", kind="question", options=None, proposal=None)
    item, chat = _discussed(world, item, DECIDER)
    woken = _answer(wired, item, _person(world, DECIDER), response="Yes, the usual folder.")
    row = db.get_execution(woken)
    assert row.continues_execution_id == turn
    assert row.source_channel_chat_id == chat
    assert T.turn_actor(db, world.agent, woken) == (T.OWNER, T.SEAT, world.ids[DECIDER])


def test_the_owners_own_ask_discussed_first_continues_their_own_turn(world, wired, seats):
    """The other half of decision 3: nothing to lift, the owner's turn goes on."""
    turn = _turn(world, OWNER)
    _, item = _raise_to(wired, world, turn)
    woken = _answered(wired, world, item, OWNER, "discussion")
    assert _no_run(item)
    assert db.get_execution(woken).continues_execution_id == turn
    assert T.turn_actor(db, world.agent, woken) == (T.OWNER, None, None)


def test_a_shared_persons_own_ask_discussed_first_continues_without_commands(world, wired, seats):
    turn = _turn(world)
    _, item = _raise_to(wired, world, turn, kind="question", options=None, proposal=None)
    item = _put_to(item, "primary", MATE)
    woken = _answered(wired, world, item, MATE, "discussion", response="Go ahead.")
    assert _no_run(item)
    assert db.get_execution(woken).continues_execution_id == turn
    rating = T.turn_actor(db, world.agent, woken)
    assert rating == (T.SHARE, T.PERSON, world.ids[MATE])
    assert T.shell_allowed(db, world.agent, rating[0], rating[1]) is False


# ---------------------------------------------------------------------------
# every other answer from the discussion chat stays as it was
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("asker", ["seated_colleague", "visitor_with_shell"])
@pytest.mark.parametrize("answer", ["free_text", "decline"])
def test_another_persons_ask_answered_from_the_discussion_chat_wakes_as_before(
        world, wired, seats, asker, answer):
    """Nobody's turn and no commands: not the asker's (an owner's "Decline"
    would otherwise run with the colleague's commands), not the answerer's."""
    turn = _asking_turn(world, seats, asker)
    if answer == "free_text":
        _, item = _raise_to(wired, world, turn, kind="question", options=None, proposal=None)
        response = "Ask the finance lead first."
    else:
        _, item = _raise_to(wired, world, turn)
        response = SECOND
    woken = _answered(wired, world, item, OWNER, "discussion", response=response)
    assert db.get_execution(woken).continues_execution_id in (None, "")
    rating = T.turn_actor(db, world.agent, woken)
    assert rating[0] == T.SHARE and rating[2] is None
    assert T.shell_allowed(db, world.agent, rating[0], rating[1]) is False


def test_an_admin_answering_the_owners_ask_from_their_discussion_chat_runs_it_as_before(
        world, wired, seats):
    """"Your own ask" is by account, not by tier: an admin's turn and the owner's
    rate alike, and the admin's yes still runs as the admin's own turn."""
    turn = _turn(world, OWNER)
    _, item = _raise_to(wired, world, turn)
    item = _put_to(item, "primary", ADMIN)
    woken = _answered(wired, world, item, ADMIN, "discussion")
    assert woken == f"ar-{item['id']}"
    assert int(db.get_execution(woken).source_user_id) == world.ids[ADMIN]
    assert T.turn_actor(db, world.agent, woken) == (T.OWNER, None, None)


def test_the_deciders_decline_from_the_discussion_chat_runs_nothing(world, wired, seats):
    seats.seat(DECIDER, "approver")
    _, item = _raise_to(wired, world, _turn(world), "approver")
    woken = _answered(wired, world, item, DECIDER, "discussion", response=SECOND)
    _not_their_run(world, item, woken)
    rating = T.turn_actor(db, world.agent, woken)
    assert T.shell_allowed(db, world.agent, rating[0], rating[1]) is False


# ---------------------------------------------------------------------------
# who does not lift it, and what does not
# ---------------------------------------------------------------------------

CLOSED = [
    "share_only", "collaborator", "approver_on_a_primary_ask", "operators", "viewer",
    "second_option", "something_else", "question", "no_proposal", "diverged",
    "switch_off", "not_shared", "suspended", "system_agent", "no_provider",
]


@pytest.mark.parametrize("case", CLOSED)
def test_an_answer_outside_the_rule_runs_nothing_as_theirs(world, wired, seats, monkeypatch, case):
    role, raise_kw, response, note, ack = "approver", {}, FIRST, None, False
    if case == "share_only":
        seats.seat(MATE, "approver", reach=False)              # somebody else fills it
    elif case == "collaborator":
        seats.reach.add((world.ids[DECIDER], world.agent))          # seated, not as approver
        seats.seat(MATE, "approver", reach=False)
    elif case == "approver_on_a_primary_ask":
        seats.seat(DECIDER, "approver")
        seats.seat(MATE, "primary")
        role = "primary"
    elif case == "operators":
        seats.seat(DECIDER, "approver")
        role = "operator"
    elif case == "viewer":
        seats.reach.add((world.ids[DECIDER], world.agent))
        seats.seat(DECIDER, "viewer", reach=False)
        role = "viewer"
    else:
        seats.seat(DECIDER, "approver")
    if case == "second_option":
        response = SECOND
    elif case == "something_else":
        response, note = SOMETHING_ELSE, "Do it, and also invite their manager."
    elif case == "question":
        raise_kw = dict(kind="question", options=None, proposal=None)
        response = "Yes, invite them."
    elif case == "no_proposal":
        raise_kw = dict(proposal=None)
    elif case == "diverged":
        ack = True
    _, item = _raise_to(wired, world, _turn(world), role, **raise_kw)
    if case in ("share_only", "collaborator", "approver_on_a_primary_ask", "operators", "viewer"):
        item = _put_to(item, role, DECIDER)        # the card was put to them all the same
    wired.state.container = "stopped"
    from routers import operator_queue as oq_router

    request = SimpleNamespace(client=None, scope={"path": f"/api/operator-queue/{item['id']}/respond"})
    wired.svc.answer(item, response=response, response_text=note,
                     actor=oq_router._actor(_person(world, DECIDER), request),
                     responded_by_id=str(world.ids[DECIDER]), divergence_acknowledged=ack)
    wired.drain()
    if case == "switch_off":
        db.set_guardrails_config(world.agent, {T.SEAT_REACH_KEY: False, T.VISITOR_SHELL_KEY: False})
    elif case == "not_shared":
        db.unshare_agent(world.agent, OWNER, EMAIL[DECIDER])
    elif case == "suspended":
        _hrun("UPDATE users SET suspended_at = '2026-01-01T00:00:00Z' WHERE username = :u", u=DECIDER)
    elif case == "system_agent":
        monkeypatch.setattr(db, "is_system_agent", lambda agent: True)
    elif case == "no_provider":
        from services import assignment_provider as AP
        monkeypatch.setattr(AP, "_provider", None)
    wired.state.container = "running"
    _redispatch(wired, world)
    _not_their_run(world, item, wired.rows[-1] if wired.rows else None)


def test_an_answer_with_no_account_at_the_workspace_door_runs_nothing(world, wired, seats):
    seats.seat(DECIDER, "approver")
    _, item = _raise_to(wired, world, _turn(world), "approver")
    woken = _workspace_answer(wired, world, item, DECIDER, account=False)
    _not_their_run(world, item, woken)


@pytest.mark.parametrize("stamped", [True, False], ids=["seat_addressed", "raised_before_the_stamp"])
def test_a_person_seated_only_after_answering_a_card_not_put_to_them_runs_nothing(
        world, wired, seats, stamped):
    """The card went to the primary; another operator answered it, and was made
    the primary before the run started. A primary approval a seat addressed is
    answered only by the person it waits on (abilityai/trinity-enterprise#1629),
    so that answer is refused; one raised before the seat's stamp takes it and
    runs nothing."""
    from services.ask_service import AskNotAddressee

    seats.seat(MATE, "primary")
    _, item = _raise_to(wired, world, _turn(world, OWNER, trigger="schedule", source_user_id=None),
                        "primary")
    assert _people(item) == [EMAIL[MATE]]
    if not stamped:
        item = _unstamped(item)
    wired.state.container = "stopped"
    if stamped:
        with pytest.raises(AskNotAddressee):
            _answer(wired, item, _person(world, DECIDER))
        assert db.get_operator_queue_item(item["id"])["status"] == "pending"
    else:
        _answer(wired, item, _person(world, DECIDER))
    seats.unseat(MATE)
    seats.seat(DECIDER, "primary")
    wired.state.container = "running"
    _redispatch(wired, world)
    _not_their_run(world, item, wired.rows[-1] if wired.rows else None)


@pytest.mark.parametrize("change", ["seat_removed", "switch_off", "blocked", "not_shared", "role_moved"])
def test_a_change_between_the_answer_and_the_run_is_read_at_the_run(world, wired, seats, change):
    from client_portal import db as pdb
    from utils.helpers import utc_now_iso

    seats.seat(DECIDER, "approver")
    _, item = _raise_to(wired, world, _turn(world), "approver")
    wired.state.container = "stopped"
    _answer(wired, item, _person(world, DECIDER))
    assert not wired.rows
    if change == "seat_removed":
        seats.unseat(DECIDER)
    elif change == "switch_off":
        db.set_guardrails_config(world.agent, {T.SEAT_REACH_KEY: False, T.VISITOR_SHELL_KEY: False})
    elif change == "blocked":
        pdb.block_client(EMAIL[DECIDER], utc_now_iso(), None, "admin@example.com", "left")
    elif change == "not_shared":
        db.unshare_agent(world.agent, OWNER, EMAIL[DECIDER])
    elif change == "role_moved":
        seats.roles["approver"] = [EMAIL[MATE]]          # still seated, as something else
    wired.state.container = "running"
    _redispatch(wired, world)
    _not_their_run(world, item, wired.rows[-1])


def test_an_approval_older_than_a_day_lapses_and_the_requester_is_told(world, wired, seats):
    seats.seat(DECIDER, "approver")
    _, item = _raise_to(wired, world, _turn(world), "approver")
    wired.state.container = "stopped"
    _answer(wired, item, _person(world, DECIDER))
    old = (datetime.now(timezone.utc) - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%SZ")
    _hrun("UPDATE operator_queue SET responded_at = :t WHERE id = :i", t=old, i=item["id"])
    wired.state.container = "running"
    _redispatch(wired, world)
    assert _no_run(item)
    assert any("lapsed" in (m.get("content") or "") for m in _thread(world, MATE))


def test_a_hub_members_yes_on_their_own_agent_runs_nothing_new(world, wired, seats, monkeypatch):
    """Stated limit: a member is rated by their own rule (no switch, no fence),
    so the seated lift does not reach them."""
    seats.seat(DECIDER, "primary", reach=False)
    monkeypatch.setattr(T, "_person_tier_provider",
                        lambda _d, u, a, *_: (int(u), a) == (world.ids[DECIDER], world.agent))
    for switch in (True, False):
        db.set_guardrails_config(world.agent, {T.SEAT_REACH_KEY: switch, T.VISITOR_SHELL_KEY: False})
        _, item = _raise_to(wired, world, _turn(world, OWNER, trigger="schedule", source_user_id=None),
                            "primary")
        woken = _answer(wired, item, _person(world, DECIDER))
        assert _no_run(item) and not woken.startswith("ar-")


@pytest.mark.parametrize("case,reason", [
    ("switch_off", "decider_without_reach"),
    ("collaborator", "not_a_decider"),
])
def test_the_wake_records_why_an_approval_did_not_run_as_theirs(world, wired, seats, case, reason):
    """G8: the audit row of the wake says why; ids and enums only."""
    if case == "switch_off":
        seats.seat(DECIDER, "approver")
        db.set_guardrails_config(world.agent, {T.SEAT_REACH_KEY: False, T.VISITOR_SHELL_KEY: False})
        _, item = _raise_to(wired, world, _turn(world), "approver")
    else:
        seats.reach.add((world.ids[DECIDER], world.agent))
        seats.seat(MATE, "approver", reach=False)
        _, item = _raise_to(wired, world, _turn(world), "approver")
        item = _put_to(item, "approver", DECIDER)
    woken = _answer(wired, item, _person(world, DECIDER))
    _not_their_run(world, item, woken)
    (dispatch,) = [a for a in wired.audits if a.get("event_action") == "operator_resume_dispatch"]
    assert dispatch["details"]["execution_id"] == woken
    assert dispatch["details"].get("lift_refused") == reason


# ---------------------------------------------------------------------------
# once, and never on a failed read
# ---------------------------------------------------------------------------


def test_the_same_card_answered_twice_runs_once(world, wired, seats):
    seats.seat(DECIDER, "approver")
    seats.seat(MATE, "approver")
    seats.reach.add((world.ids[MATE], world.agent))
    _, item = _raise_to(wired, world, _turn(world, OWNER), "approver")
    assert sorted(_people(item)) == sorted([EMAIL[DECIDER], EMAIL[MATE]])
    woken = _answer(wired, item, _person(world, DECIDER))
    _assert_ran_as_their_own_turn(world, item, woken)
    dispatched = len(wired.sent)
    from services.ask_service import AskConflict
    with pytest.raises(AskConflict):
        _answer(wired, db.get_operator_queue_item(item["id"]), _person(world, MATE))
    with pytest.raises(AskConflict):
        _answer(wired, db.get_operator_queue_item(item["id"]), _person(world, DECIDER))
    _hrun("DELETE FROM idempotency_keys")
    db.set_operator_queue_wake_state(item["id"], "pending")
    _redispatch(wired, world)
    assert len(wired.sent) == dispatched


@pytest.mark.parametrize("failing", ["seat", "role"])
def test_a_failed_seat_or_role_read_runs_nothing_as_theirs(world, wired, seats, failing):
    seats.seat(DECIDER, "approver")
    _, item = _raise_to(wired, world, _turn(world), "approver")
    seats.fail.add(failing)
    woken = _answer(wired, item, _person(world, DECIDER))
    _not_their_run(world, item, woken)


def test_a_failed_read_of_the_asking_turn_never_opens_the_lift(world, wired, seats, monkeypatch):
    """On the decider's own ask the run would be a second one: when the asking
    turn cannot be rated, "not theirs" must not be the answer."""
    seats.seat(DECIDER, "approver")
    turn = _turn(world, OWNER, trigger="chat", source_user_id=world.ids[DECIDER])
    _, item = _raise_to(wired, world, turn, "approver")
    real = T.turn_actor

    def flaky(d, agent, execution_id=None, *, execution=None):
        if execution_id == turn or getattr(execution, "id", None) == turn:
            raise RuntimeError("db blip")
        return real(d, agent, execution_id, execution=execution)

    monkeypatch.setattr(T, "turn_actor", flaky)
    _answer(wired, item, _person(world, DECIDER))
    monkeypatch.setattr(T, "turn_actor", real)
    assert _no_run(item)


@pytest.mark.parametrize("answerer", [DECIDER, OWNER])
def test_an_asking_turn_whose_own_turn_is_gone_runs_nothing_new(world, wired, seats, answerer):
    """The ask came from a continuation whose turn can no longer be read (pruned):
    whose turn it is cannot be told, so neither the seated decider's yes nor the
    owner's starts a new turn (`is_own_turn` raises; "cannot read" read as "not
    theirs" would lift). The answer wakes as before."""
    seats.seat(DECIDER, "approver")
    continuation = _turn(world, "visitor", trigger="operator_response",
                         continues_execution_id="zq1675-pruned-turn")
    raising = _turn(world, "visitor", trigger="operator_response",
                    continues_execution_id=continuation)
    _, item = _raise_to(wired, world, raising, "approver" if answerer == DECIDER else None)
    from services.operator_queue_service import _CONTINUES_TURN_KEY
    context = item.get("context")
    context = json.loads(context) if isinstance(context, str) else (context or {})
    assert context.get(_CONTINUES_TURN_KEY) == continuation     # recorded, readable
    assert T.rated_turn(db, world.agent, db.get_execution(continuation)) is None
    woken = _answer(wired, item, _person(world, answerer))
    _not_their_run(world, item, woken, who=answerer)
    (dispatch,) = [a for a in wired.audits if a.get("event_action") == "operator_resume_dispatch"]
    assert dispatch["details"].get("lift_refused") == "unreadable"


# ---------------------------------------------------------------------------
# what the decider is told before answering (the card)
# ---------------------------------------------------------------------------


def test_the_card_tells_the_seated_decider_their_yes_runs_it(world, wired, seats):
    seats.seat(DECIDER, "approver")
    _, item = _raise_to(wired, world, _turn(world), "approver")
    notice = _operations_card(item, _person(world, DECIDER))["approval_run"]
    assert notice is not None
    assert notice["code"] == "approver"
    assert notice["reach"] == "seat"
    assert notice["option"] == FIRST
    assert MATE in notice["source"]
    assert notice["reply"] is True
    from client_portal.asks import service as asks
    workspace = asks._project(item, viewer_email=EMAIL[DECIDER], is_platform=True).approval_run
    assert (workspace["code"], workspace["reach"]) == ("approver", "seat")
    assert asks._project(item, viewer_email=EMAIL[DECIDER], is_platform=False).approval_run is None


def test_the_owners_card_says_owner_reach(world, wired, seats):
    _, item = _raise_to(wired, world, _turn(world))
    notice = _operations_card(item, _person(world, OWNER))["approval_run"]
    assert (notice["code"], notice.get("reach")) == ("approver", "owner")


def test_the_card_tells_a_decider_without_reach_their_yes_will_not_run_it(world, wired, seats):
    """G8: the switch is off, so only the owner's or an admin's yes runs it."""
    seats.seat(DECIDER, "approver")
    db.set_guardrails_config(world.agent, {T.SEAT_REACH_KEY: False, T.VISITOR_SHELL_KEY: False})
    _, item = _raise_to(wired, world, _turn(world), "approver")
    notice = _operations_card(item, _person(world, DECIDER))["approval_run"]
    assert notice == {"code": "limited", "reason": "answerer_without_access", "reach": "none"}


def test_the_card_tells_the_seated_decider_when_an_answer_cannot_run_it(world, wired, seats):
    seats.seat(DECIDER, "approver")
    _, item = _raise_to(wired, world, _turn(world), "approver", kind="question", options=None,
                        proposal=None)
    notice = _operations_card(item, _person(world, DECIDER))["approval_run"]
    assert notice is not None
    assert (notice["code"], notice["reach"]) == ("limited", "seat")


@pytest.mark.parametrize("viewer", ["collaborator", "viewer", "own_ask"])
def test_the_card_tells_nobody_else_anything(world, wired, seats, viewer):
    if viewer == "own_ask":
        seats.seat(DECIDER, "approver")
        turn = _turn(world, OWNER, trigger="chat", source_user_id=world.ids[DECIDER])
        _, item = _raise_to(wired, world, turn, "approver")
    else:
        seats.reach.add((world.ids[DECIDER], world.agent))
        seats.seat(MATE, "approver", reach=False)
        _, item = _raise_to(wired, world, _turn(world), "approver")
        item = _put_to(item, "viewer" if viewer == "viewer" else "approver", DECIDER)
    assert _operations_card(item, _person(world, DECIDER))["approval_run"] is None


@pytest.mark.parametrize("trigger,label", [
    ("reminder", "a reminder"), ("loop", "a loop"), ("event", "an event"),
    ("webhook", "a webhook"), ("system", "the platform"),
    ("validation", "the agent's own run"), ("project_steward", "the agent's own run"),
    ("public", "a public-link visitor"), ("telegram", "a Telegram chat"),
])
def test_the_card_names_where_an_ask_came_from(world, trigger, label):
    """G3: the owner's own reminder, loop or event is not "a visitor"."""
    from services import approver_run_service as ars

    origin = db.get_execution(db.create_task_execution(
        agent_name=world.agent, message="m", triggered_by=trigger, fields=TaskExecutionFields()).id)
    assert ars.source_label(db, origin) == label


# ---------------------------------------------------------------------------
# what the agent is told when it raises (the receipt, G2)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("case,expected", [
    # the approver has reach: their yes runs it, whoever asked
    ("approver_from_shared", ("approver", None)),
    ("approver_from_owner", ("approver", None)),
    # the approver has none (the switch is off): nobody who may answer runs it
    ("approver_without_reach_from_shared", ("limited", "answerer_without_access")),
    ("approver_without_reach_from_owner", ("limited", "answerer_without_access")),
    # not fenced: the owner may answer too
    ("primary_from_shared", ("approver", None)),
    ("primary_from_owner", ("approver", None)),
    ("owner_from_owner", (None, None)),
    ("owner_from_shared", ("approver", None)),
])
def test_the_receipt_says_whether_a_yes_can_run_it(world, wired, seats, case, expected):
    from services import approver_run_service as ars

    to, asker = case.rsplit("_from_", 1)
    reach = "without_reach" not in to
    to = to.replace("_without_reach", "")
    if to == "owner":
        to = None
    else:
        seats.seat(DECIDER, to)
    if not reach:
        db.set_guardrails_config(world.agent, {T.SEAT_REACH_KEY: False, T.VISITOR_SHELL_KEY: False})
    receipt, item = _raise_to(wired, world, _asking_turn(world, seats, asker), to)
    assert (receipt["approval_run"], receipt["approval_run_reason"]) == expected
    fields = ars.receipt_fields(item)
    assert (fields["approval_run"], fields["approval_run_reason"]) == expected


def test_an_ask_raised_in_the_deciders_own_schedule_run_continues_it(world, wired, seats):
    """A run of a schedule they created is their own turn, rated as theirs:
    nothing new runs."""
    from db_models import ScheduleCreate

    seats.seat(DECIDER, "primary")
    schedule = db.create_schedule(world.agent, DECIDER, ScheduleCreate(
        name=f"brief-{uuid.uuid4().hex[:8]}", cron_expression="0 9 * * 1", message="m",
        timezone="UTC"))
    run = db.create_schedule_execution(schedule.id, world.agent, "m", triggered_by="schedule").id
    assert T.turn_actor(db, world.agent, run) == (T.OWNER, T.SEAT, world.ids[DECIDER])
    _, item = _raise_to(wired, world, run, "primary")
    woken = _answer(wired, item, _person(world, DECIDER))
    assert _no_run(item)
    assert db.get_execution(woken).continues_execution_id == run
    assert T.turn_actor(db, world.agent, woken) == (T.OWNER, T.SEAT, world.ids[DECIDER])


def test_a_hub_members_own_ask_carries_no_switch_notice(world, wired, seats, monkeypatch):
    """The "ask the agent's owner" notice is for the owner's switch, not for a
    member's own rule, under which their own turn has commands."""
    seats.seat(DECIDER, "primary", reach=False)
    monkeypatch.setattr(T, "_person_tier_provider",
                        lambda _d, u, a, *_: (int(u), a) == (world.ids[DECIDER], world.agent))
    turn = _turn(world, OWNER, trigger="chat", source_user_id=world.ids[DECIDER])
    _, item = _raise_to(wired, world, turn, "primary")
    assert _operations_card(item, _person(world, DECIDER))["approval_run"] is None


def test_an_unreadable_switch_is_not_said_to_be_off(world, wired, seats, monkeypatch):
    seats.seat(DECIDER, "approver")
    monkeypatch.setattr(T, "seat_reach_setting", lambda _db, _agent: None)
    _, item = _raise_to(wired, world, _turn(world), "approver")
    assert _operations_card(item, _person(world, DECIDER))["approval_run"] is None


def test_a_decider_without_reach_on_an_agent_answers_do_not_wake_is_told_that(world, wired, seats):
    seats.seat(DECIDER, "approver")
    db.set_guardrails_config(world.agent, {T.SEAT_REACH_KEY: False, T.VISITOR_SHELL_KEY: False})
    _, item = _raise_to(wired, world, _turn(world), "approver")
    wired.state.wake = False
    assert _operations_card(item, _person(world, DECIDER))["approval_run"] == {
        "code": "no_wake", "reach": "none"}


def test_the_receipt_promises_an_admins_yes_when_the_owner_cannot_answer(
        world, wired, seats, monkeypatch):
    """An ask not fenced to its addressees may be answered by an admin too: on
    an install that assigns no seats, the primary is the owner and nothing
    fences the approval."""
    from services import assignment_provider as AP

    monkeypatch.setattr(AP, "_provider", None)
    _hrun("UPDATE users SET suspended_at = '2026-01-01T00:00:00Z' WHERE username = :u", u=OWNER)
    receipt, item = _raise_to(wired, world, _turn(world))
    assert _people(item) == [EMAIL[OWNER]]
    assert (receipt["approval_run"], receipt["approval_run_reason"]) == ("approver", None)


def test_the_receipt_promises_no_admins_yes_when_the_owner_it_waits_on_cannot_answer(
        world, wired, seats):
    """Where seats are assigned and nobody fills primary, the owner stands in
    and only the owner may answer the approval (abilityai/trinity-enterprise#1629):
    an admin cannot, so an owner who cannot answer leaves no yes that runs it."""
    from services import approver_run_service as ars

    _hrun("UPDATE users SET suspended_at = '2026-01-01T00:00:00Z' WHERE username = :u", u=OWNER)
    receipt, item = _raise_to(wired, world, _turn(world))
    assert _people(item) == [EMAIL[OWNER]]
    assert (receipt["approval_run"], receipt["approval_run_reason"]) == (
        ars.LIMITED, ars.ANSWERER_WITHOUT_ACCESS)


def _statements(fn):
    from sqlalchemy import event
    from db.engine import get_engine

    count = [0]

    def on(*_a, **_k):
        count[0] += 1

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", on)
    try:
        fn()
    finally:
        event.remove(engine, "before_cursor_execute", on)
    return count[0]


def test_a_page_of_cards_costs_a_seated_decider_no_more_per_card_than_the_owner(
        world, wired, seats, monkeypatch):
    """The seated check is memoised per (agent, viewer, role): ten cards ask the
    seat provider as often as one (the #4671/#4672 class). Each viewer reads
    cards put to them: a primary approval a seat addressed is answered only by
    the person it waits on (abilityai/trinity-enterprise#1629), so the owner's
    are the cards raised while nobody filled primary and the owner stood in."""
    from services import approver_run_service as ars
    from utils import request_memo

    owner_items = [_raise_to(wired, world, _turn(world), "primary",
                             proposal={"action": f"check {i}"})[1] for i in range(10)]
    assert all(_people(item) == [EMAIL[OWNER]] for item in owner_items)
    seats.seat(DECIDER, "primary")
    calls = []
    seat_reach, people_for = seats.seat_reach, seats.people_for
    monkeypatch.setattr(T, "_seat_reach_provider",
                        lambda *a: calls.append("seat") or seat_reach(*a))
    monkeypatch.setattr(seats, "people_for", lambda *a: calls.append("people") or people_for(*a))
    items = [_raise_to(wired, world, _turn(world), "primary", proposal={"action": f"do {i}"})[1]
             for i in range(10)]

    def page(who, n):
        user = _person(world, who)
        cards = owner_items if who == OWNER else items

        def go():
            with request_memo.scope():
                for item in cards[:n]:
                    assert ars.card_notice(item, viewer_id=user.id, viewer_email=user.email)

        return _statements(go)

    owner_growth = page(OWNER, 10) - page(OWNER, 1)
    calls.clear()
    one = page(DECIDER, 1)
    calls_one = len(calls)
    calls.clear()
    ten = page(DECIDER, 10)
    assert ten - one <= owner_growth
    assert len(calls) == calls_one


# ---------------------------------------------------------------------------
# what the agent reads about it, once, in its platform instructions
# ---------------------------------------------------------------------------


def test_the_agent_is_told_whose_yes_runs_its_proposal():
    from services.platform_prompt_service import PLATFORM_INSTRUCTIONS

    for phrase in ("your owner, an admin, or the primary or approver it went to",
                   "in a new turn of theirs that can run commands",
                   "does not run on the primary's or approver's yes",
                   "requested as that skill"):
        assert phrase in PLATFORM_INSTRUCTIONS, phrase
