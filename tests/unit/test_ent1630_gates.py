"""A gated skill asks the same reader who decides as an approval does
(abilityai/trinity-enterprise#1630), with one rule of its own: whoever stands in
for an empty primary seat, the owner or an approver, never approves their own
request. A person who HOLDS the seat approves their own as before.

Pinned here: who a gated request waits on; that a stand-in's own request goes to
the next person or is refused, at the raise, at a re-address and at the run;
that an outage is a 503 and never "the owner"; and that a person saving a gate
nobody could approve is told then, while a deploy keeps the gate.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
for _path in (str(Path(__file__).resolve().parent), str(_BACKEND)):
    if _path not in sys.path:
        sys.path.insert(0, _path)

pytestmark = pytest.mark.unit

from test_ent1629_primary_answer_fence import (  # noqa: E402,F401 — fixtures + harness
    _people_of, _provide, _seat, _stamp,
    agent, owner, people, reach, real_db, roster, routes, sink,
)
from test_ent1630_who_can_answer import _Broken, _move  # noqa: E402


@pytest.fixture
def gate(monkeypatch, sink, agent, owner, real_db):
    """`/pay` gated on `agent`, approved by its primary, over the real sink."""
    import asyncio

    from services import role_addressing, skill_gate_service as sgs
    from services.rate_limiter import RateLimitResult

    async def fingerprints(_agent, names):
        return {n: {"fingerprint": f"fp-{n}", "kind": "own"} for n in names}

    state = SimpleNamespace(approver="primary")
    monkeypatch.setattr(role_addressing, "owner_email", lambda a: owner.get(a))
    monkeypatch.setattr(sgs, "list_skill_gates",
                        lambda a: {"pay": sgs.SkillGate(approver=state.approver)})
    monkeypatch.setattr(sgs, "read_skill_fingerprints", fingerprints)
    monkeypatch.setattr(sgs.rate_limiter, "check", lambda *a, **k: RateLimitResult(True, 10, 0, 60))
    monkeypatch.setattr(real_db, "get_operator_resume_enabled", lambda a: False, raising=False)
    count = iter(range(1000))

    def ask(requester, text="/pay 100"):
        """The waiting card, or the decision when the requester may just run it."""
        try:
            return asyncio.run(sgs.enforce(agent, request_text=text, requester=requester,
                                           triggered_by="chat", occurrence_key=f"o-{agent}-{next(count)}"))
        except sgs.SkillApprovalRequired:
            rows = [r for r in real_db.list_operator_queue_items(agent_name=agent, limit=50)
                    if r["status"] == "pending"]
            return rows[0]
    state.sgs, state.ask = sgs, ask
    state.person = lambda email, **kw: sgs.Requester(kind="person", key=f"person:{email}", email=email,
                                                     is_person=True, **kw)
    state.schedule = sgs.Requester(kind="schedule", key="schedule:s1", email=None)
    state.app = lambda email: sgs.Requester(kind="other", key="oauth:g1", label=email, asked_for=email)
    return state


def _refused(res, seat="primary"):
    """A gate card's refusal names who it waits for (trinity-enterprise#980)."""
    assert res.status_code == 403, res.text
    detail = res.json()["detail"]
    assert (detail["code"], detail["seat"]) == ("not_addressee", seat), detail


def _answered(routes, res, uid):
    assert res.status_code == 200, res.text
    assert routes.db.get_operator_queue_item(uid)["disposition"] == "answered"


def _refusal(gate, requester):
    with pytest.raises(gate.sgs.SkillGateRefused) as exc:
        gate.ask(requester)
    return exc.value


class TestWhoAGatedRequestWaitsOn:
    def test_the_owner_stands_in_for_another_persons_request(self, routes, gate, agent, people, owner):
        owner[agent] = people["owner"]
        _seat(people, primary=[])
        row = gate.ask(gate.person(people["carol"]))
        assert _people_of(row) == [people["owner"]] and _stamp(row) == "owner"
        assert gate.sgs._approved_by_addressee(row, people["owner"]) is True
        routes.as_("dave")
        _refused(routes.respond(row["id"], "Approve"), seat="owner")
        routes.as_("owner")
        _answered(routes, routes.respond(row["id"], "Approve"), row["id"])

    def test_a_schedule_of_the_owner_still_asks_the_owner(self, gate, agent, people, owner):
        owner[agent] = people["owner"]
        _seat(people, primary=[])
        assert _people_of(gate.ask(gate.schedule)) == [people["owner"]]

    @pytest.mark.parametrize("why", ["no email", "cannot open"])
    def test_the_approver_when_the_owner_cannot(self, routes, gate, agent, people, owner, reach, why):
        owner[agent] = None if why == "no email" else people["owner"]
        reach[people["owner"]] = False
        _seat(people, primary=[])
        row = gate.ask(gate.person(people["carol"]))
        assert _people_of(row) == [people["dave"]] and _stamp(row) == "approver"
        for who in ("carol", "eve", "admin", "owner"):
            routes.as_(who)
            _refused(routes.respond(row["id"], "Approve"), seat="approver")
        routes.as_("dave")
        _answered(routes, routes.respond(row["id"], "Approve"), row["id"])

    def test_a_seated_primary_who_cannot_open_it_is_not_routed_around(self, gate, agent, people, owner,
                                                                      reach):
        owner[agent] = people["owner"]
        reach[people["alice"]] = False
        _seat(people)
        assert _refusal(gate, gate.person(people["carol"])).code == "approver_cannot_open_agent"

    def test_nobody_at_all_names_both_remedies(self, gate, agent, owner):
        owner[agent] = None
        _provide(primary=[], approver=[])
        e = _refusal(gate, gate.schedule)
        assert (e.status_code, e.code) == (422, "role_unassigned")
        assert "assign a primary person or an approver" in str(e)

    def test_a_gate_on_the_approver_never_falls_to_the_owner(self, gate, agent, people, owner):
        owner[agent] = people["owner"]
        gate.approver = "approver"
        _provide(primary=[], approver=[])
        assert _refusal(gate, gate.schedule).code == "role_unassigned"


class TestNobodyApprovesTheirOwn:
    def test_a_seated_primary_still_runs_their_own(self, gate, people):
        _seat(people)
        assert gate.ask(gate.person(people["alice"])).self_approved_by == people["alice"]

    @pytest.mark.parametrize("through", ["person", "app"])
    def test_the_owners_own_request_goes_to_the_approver(self, gate, agent, people, owner, through):
        owner[agent] = people["owner"]
        _seat(people, primary=[])
        row = gate.ask(getattr(gate, through)(people["owner"].upper()))
        assert _people_of(row) == [people["dave"]] and _stamp(row) == "approver"

    @pytest.mark.parametrize("through", ["person", "app"])
    def test_the_owners_own_request_with_no_approver_is_refused(self, gate, agent, people, owner,
                                                                through):
        owner[agent] = people["owner"]
        _provide(primary=[], approver=[])
        assert _refusal(gate, getattr(gate, through)(people["owner"])).code == "role_unassigned"

    def test_an_approver_reached_this_way_is_left_out_of_their_own(self, gate, agent, people, owner):
        owner[agent] = None
        _provide(primary=[], approver=[people["dave"], people["eve"]])
        row = gate.ask(gate.person(people["dave"]))
        assert _people_of(row) == [people["eve"]]
        _provide(primary=[], approver=[people["dave"]])
        assert _refusal(gate, gate.person(people["dave"])).code == "role_unassigned"

    def test_a_card_never_moves_to_its_own_requester(self, gate, agent, people, owner, real_db):
        """The primary's seat empties while the owner's own request waits."""
        owner[agent] = people["owner"]
        provider = _seat(people)
        uid = gate.ask(gate.person(people["owner"]))["id"]
        provider.kinds["primary"] = []
        assert _move(agent)["readdressed"] == 1
        row = real_db.get_operator_queue_item(uid)
        assert _people_of(row) == [people["dave"]]   # the approver, as a fresh request
        provider.kinds["primary"] = [people["bob"]]
        _move(agent)
        row = real_db.get_operator_queue_item(uid)
        assert _people_of(row) == [people["bob"]] and _stamp(row) in (None, "primary")

    def test_the_last_door_before_it_runs(self, gate, agent, people, owner, real_db):
        """A stored card that names its own requester as the stand-in runs nothing."""
        owner[agent] = people["owner"]
        _seat(people, primary=[])
        row = gate.ask(gate.person(people["carol"]))
        mine = {"requester_kind": "person", "requester_email": people["owner"].upper()}
        theirs = {"requester_kind": "person", "requester_email": people["carol"]}
        assert gate.sgs._approved_by_addressee(row, people["owner"], mine) is False
        assert gate.sgs._approved_by_addressee(row, people["owner"], theirs) is True
        assert gate.sgs.asker_of(row) == people["carol"].casefold()


class TestAWaitingCard:
    def test_a_primary_seated_later_takes_it(self, routes, gate, agent, people, owner):
        owner[agent] = None
        provider = _seat(people, primary=[])
        uid = gate.ask(gate.person(people["carol"]))["id"]
        provider.kinds["primary"] = [people["alice"]]
        assert _move(agent)["readdressed"] == 1
        routes.as_("dave")
        _refused(routes.respond(uid, "Approve"))
        routes.as_("alice")
        _answered(routes, routes.respond(uid, "Approve"), uid)

    def test_the_seat_is_read_once(self, gate, agent, people, owner, monkeypatch):
        """Emptied between two reads, the seat would put the owner's own request
        on the owner, with no mark that they only stand in."""
        owner[agent] = people["owner"]
        provider = _seat(people)
        real = gate.sgs.role_addressing.who_is_seated

        def then_emptied(*a, **k):
            seats = real(*a, **k)
            provider.kinds["primary"] = []
            return seats
        monkeypatch.setattr(gate.sgs.role_addressing, "who_is_seated", then_emptied)
        assert gate.sgs.waiting_audience(agent, "primary", people["owner"].casefold(),
                                         seats_changed=True) == ([people["alice"].casefold()], None)

    def test_two_cards_of_two_people_each_keep_their_own_rule(self, gate, agent, people, owner, real_db):
        """One re-address, one owner standing in: only the other person's card moves to them."""
        owner[agent] = people["owner"]
        provider = _seat(people)
        mine = gate.ask(gate.person(people["owner"]))["id"]
        rows = {mine}
        gate.ask(gate.person(people["carol"]), "/pay 200")
        rows = {r["id"] for r in real_db.list_operator_queue_items(agent_name=agent, limit=50)}
        (theirs,) = rows - {mine}
        provider.kinds["primary"] = []
        assert _move(agent)["readdressed"] == 2
        assert _people_of(real_db.get_operator_queue_item(theirs)) == [people["owner"]]
        assert _people_of(real_db.get_operator_queue_item(mine)) == [people["dave"]]


def _move_gates(agent):
    """Both passes a change of the seats runs."""
    from services import ask_service as svc
    svc.readdress_role(agent, "primary", reason=svc.ASSIGNMENT_CHANGED)
    svc.readdress_gate_cards(agent, reason=svc.ASSIGNMENT_CHANGED)


class _Roles:
    """A provider that seats people in a canon role too."""

    def __init__(self, provider, **by_id):
        self.kinds, self.by_id = provider.kinds, by_id
        self.assignment_for, self.people_for = provider.assignment_for, provider.people_for

    def people_for_role_id(self, agent_name, role_id):
        return {"emails": list(self.by_id.get(role_id, []))}


class TestARemovedPersonNeverReleasesACard:
    """Whatever the seats become, a waiting gate card leaves the person taken
    out and waits for who a fresh request would reach; when nobody could answer
    one, for the person now seated, else for nobody."""

    @pytest.mark.parametrize("held_by", ["primary", "owner"])
    def test_a_new_primary_who_cannot_open_it_yet_takes_it(
            self, routes, gate, agent, people, owner, reach, held_by):
        owner[agent] = people["owner"]
        provider = _seat(people, primary=[] if held_by == "owner" else None)
        uid = gate.ask(gate.person(people["carol"]))["id"]
        old = "owner" if held_by == "owner" else "alice"
        provider.kinds["primary"] = [people["bob"]]
        reach[people["bob"]] = False
        _move_gates(agent)
        row = routes.db.get_operator_queue_item(uid)
        assert (_people_of(row), _stamp(row)) == ([people["bob"]], None)
        routes.as_(old)
        _refused(routes.respond(uid, "Approve"))
        reach[people["bob"]] = True
        routes.as_("bob")
        _answered(routes, routes.respond(uid, "Approve"), uid)

    def test_nobody_can_answer_then_the_next_change_moves_it(
            self, routes, gate, agent, people, owner):
        owner[agent] = None
        provider = _seat(people)
        uid = gate.ask(gate.person(people["carol"]))["id"]
        provider.kinds.update(primary=[], approver=[])
        _move_gates(agent)
        assert _people_of(routes.db.get_operator_queue_item(uid)) == []
        routes.as_("alice")
        _refused(routes.respond(uid, "Approve"))
        provider.kinds["approver"] = [people["dave"]]
        _move_gates(agent)
        row = routes.db.get_operator_queue_item(uid)
        assert (_people_of(row), _stamp(row)) == ([people["dave"]], "approver")
        routes.as_("dave")
        _answered(routes, routes.respond(uid, "Approve"), uid)

    def test_the_approvers_take_it_when_the_owner_cannot(self, routes, gate, agent, people, owner):
        """As a fresh request: the seat order does not stop at the owner."""
        owner[agent] = None
        provider = _seat(people)
        uid = gate.ask(gate.person(people["carol"]))["id"]
        provider.kinds["primary"] = []
        _move_gates(agent)
        row = routes.db.get_operator_queue_item(uid)
        assert (_people_of(row), _stamp(row)) == ([people["dave"]], "approver")

    @pytest.mark.parametrize("becomes", ["nobody", "bob", "bob, who cannot open it"])
    @pytest.mark.parametrize("role", ["approver", "role:finance-lead"])
    def test_a_gate_on_another_role_follows_it_too(
            self, routes, gate, agent, people, owner, reach, role, becomes):
        from services import assignment_provider
        owner[agent] = people["owner"]
        provider = _Roles(_seat(people), **{"finance-lead": [people["dave"]]})
        assignment_provider.register_provider(provider)
        gate.approver = role
        uid = gate.ask(gate.person(people["carol"]))["id"]
        assert _people_of(routes.db.get_operator_queue_item(uid)) == [people["dave"]]
        now = [] if becomes == "nobody" else [people["bob"]]
        provider.kinds["approver"] = provider.by_id["finance-lead"] = now
        reach[people["bob"]] = becomes == "bob"
        _move_gates(agent)
        assert _people_of(routes.db.get_operator_queue_item(uid)) == now
        routes.as_("dave")
        _refused(routes.respond(uid, "Approve"), role)
        provider.kinds["approver"] = provider.by_id["finance-lead"] = [people["eve"]]
        _move_gates(agent)
        assert _people_of(routes.db.get_operator_queue_item(uid)) == [people["eve"]]

    @pytest.mark.parametrize("role", ["primary", "approver"])
    def test_seats_that_cannot_be_read_leave_it_to_nobody(
            self, routes, gate, agent, people, owner, role):
        """Nobody can say the old holder still sits there, so they do not decide."""
        from services import assignment_provider
        owner[agent] = people["owner"]
        provider = _seat(people)
        gate.approver = role
        uid = gate.ask(gate.person(people["carol"]))["id"]
        assignment_provider.register_provider(_Broken({"primary", "approver"}))
        _move_gates(agent)
        assert _people_of(routes.db.get_operator_queue_item(uid)) == []
        assignment_provider.register_provider(provider)
        _move_gates(agent)
        assert _people_of(routes.db.get_operator_queue_item(uid)) == [
            people["alice" if role == "primary" else "dave"]]

    def test_the_agents_own_ask_to_an_approver_stays(self, routes, agent, people, owner):
        """A question is no release: it keeps the people it was asked of."""
        from test_ent1629_primary_answer_fence import _raise
        owner[agent] = people["owner"]
        provider = _seat(people)
        uid = _raise(agent, to="approver")["id"]
        provider.kinds["approver"] = [people["bob"]]
        _move_gates(agent)
        assert _people_of(routes.db.get_operator_queue_item(uid)) == [people["dave"]]


class TestCouldNotCheck:
    def test_unreadable_seats_never_make_the_owner_the_approver(self, gate, agent, people, owner):
        from services import assignment_provider
        owner[agent] = people["owner"]
        assignment_provider.register_provider(_Broken({"primary", "approver"}))
        e = _refusal(gate, gate.person(people["owner"]))
        assert (e.status_code, e.code) == (503, "gate_unavailable")
        gate.approver = "approver"
        assert _refusal(gate, gate.person(people["owner"])).code == "gate_unavailable"

    def test_no_seats_module_is_not_an_outage(self, gate, agent, people, owner):
        owner[agent] = people["owner"]
        assert gate.ask(gate.person(people["owner"])).self_approved_by == people["owner"]


# ---------------------------------------------------------------------------
# T8: said when the gate is saved
# ---------------------------------------------------------------------------

from db_harness import db_backend  # noqa: E402,F401
from test_ent753_gate_map_service import BARE, FIN, _run, world  # noqa: E402,F401


@pytest.fixture
def seated(world, monkeypatch):  # noqa: F811
    from services import assignment_provider, skill_gate_service

    def seat(provider):
        assignment_provider.register_provider(provider)
        monkeypatch.setattr(assignment_provider, "get_provider", lambda: provider)
    monkeypatch.setattr(skill_gate_service, "_can_open", lambda a, email: email != "out@example.com")
    yield seat
    assignment_provider.clear_provider()


def _save(world, agent, **kw):  # noqa: F811
    changes = kw.pop("changes", {})
    return _run(world.gms.set_gate(agent, "pay", changes=changes, ctx=world.ctx, **kw))


class TestSavingAGate:
    @pytest.mark.parametrize("approver,seats,code", [
        ("primary", {"primary": [], "approver": []}, "approver_unassigned"),
        ("approver", {"primary": [], "approver": []}, "approver_unassigned"),
        ("approver", {"primary": [], "approver": ["out@example.com"]}, "approver_not_shared"),
        ("primary", {"primary": ["out@example.com"], "approver": ["d@example.com"]}, "approver_not_shared"),
    ])
    def test_a_new_gate_nobody_could_approve_is_refused(self, world, seated, approver, seats, code):  # noqa: F811
        seated(_provide(**seats))
        with pytest.raises(world.gms.SkillGateMapRefused) as e:
            _save(world, BARE, changes={"approver": approver})
        assert (e.value.status_code, e.value.code) == (422, code)
        assert e.value.message.startswith("The gate was not saved")
        assert world.db.list_agent_skill_gates(BARE) == [] and world.audits == []

    def test_a_stand_in_is_enough_to_save_it(self, world, seated):  # noqa: F811
        seated(_provide(primary=[], approver=["d@example.com"]))
        assert _save(world, BARE)["warnings"] == []
        assert _save(world, FIN)["warnings"] == []

    def test_a_stored_gate_takes_any_other_edit(self, world, seated):  # noqa: F811
        provider = _provide(primary=["a@example.com"], approver=[])
        seated(provider)
        _save(world, BARE)
        provider.kinds["primary"] = []
        assert _save(world, BARE, changes={"deadline_hours": 5})["gate"]["deadline_hours"] == 5
        assert _save(world, BARE, changes={"approver": "primary"})["changed"] is False
        with pytest.raises(world.gms.SkillGateMapRefused):
            _save(world, BARE, changes={"approver": "approver"})
        assert _run(world.gms.clear_gate(BARE, "pay", ctx=world.ctx))["changed"] is True

    def test_an_outage_saves_nothing_and_says_try_again(self, world, seated):  # noqa: F811
        seated(_Broken({"primary", "approver"}))
        with pytest.raises(world.gms.SkillGateMapRefused) as e:
            _save(world, BARE)
        assert (e.value.status_code, e.value.code) == (503, "gate_unavailable")
        assert world.db.list_agent_skill_gates(BARE) == []

    def test_a_deploy_keeps_the_gate_and_reports_it(self, world, seated):  # noqa: F811
        seated(_provide(primary=[], approver=[]))
        assert _save(world, BARE, keep_unreachable=True)["warnings"] == ["approver_unassigned"]

    def test_the_map_says_who_stands_in(self, world, seated):  # noqa: F811
        from models import User
        seated(_provide(primary=[], approver=["d@example.com"]))
        me = User(id=1, username="d", email="d@example.com", role="creator")
        rows = {a["kind"]: a for a in world.gms.approver_status(BARE, me)}
        assert (rows["primary"]["stood_in"], rows["primary"]["viewer_fills"]) == ("approver", False)
        assert (rows["approver"]["stood_in"], rows["approver"]["viewer_fills"]) == (None, True)
        assert {a["kind"]: a for a in world.gms.approver_status(FIN, me)}["primary"]["stood_in"] == "owner"
