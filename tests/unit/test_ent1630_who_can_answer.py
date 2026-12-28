"""An approval is filed only for somebody who can answer it
(abilityai/trinity-enterprise#1630).

Before this, an approval to `primary` on an agent with nobody seated and an
owner without an email went to the operators, where anybody with access could
answer it, and one to a primary who could not open the agent waited on a person
who never saw it. Now one reader, `role_addressing.resolve_decider`, says who
decides, in this order: the seated primary who can open the agent (seated and
unable to: refused, never routed around); else the owner, with an email, who can
open it; else the seated approvers who can; else refused, with the remedy.

Pinned here, on the real sink and the real routes: that order; that every
refusal files nothing and none sends an approval to the operators; that an
outage is "try again" and never "nobody" or "the owner"; that an install with no
seats keeps its behaviour; that an ask already waiting keeps its fence when its
seat empties; and that an approver who stands in is fenced, and their yes runs
the action, as on an ask to `approver`.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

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
    _answered, _people_of, _provide, _raise, _refused, _seat, _stamp, _uniq,
    agent, owner, people, reach, real_db, roster, routes, sink,
)


def _refusal(agent, status=422, **kw):
    """The refused raise; asserts its status and that it left no row."""
    from database import db
    from services import ask_service
    before = len(db.list_operator_queue_items(agent_name=agent, limit=50))
    with pytest.raises(ask_service.AskRejected) as exc:
        _raise(agent, **kw)
    assert len(db.list_operator_queue_items(agent_name=agent, limit=50)) == before
    assert exc.value.status_code == status
    return exc.value


def _move(agent):
    from services import ask_service
    return ask_service.readdress_role(agent, "primary", reason="assignment_changed")


class _Broken:
    """A seat provider whose read fails, for the kinds named."""

    def __init__(self, broken, **kinds):
        self.broken, self.kinds = broken, kinds

    def assignment_for(self, *_):
        return None

    def people_for(self, _agent, role):
        if role in self.broken:
            raise RuntimeError("seats unreadable")
        value = self.kinds.get(role)
        return None if value is None else {"emails": list(value)}


# ---------------------------------------------------------------------------
# T1, T2: who a new approval is filed for
# ---------------------------------------------------------------------------

class TestANewApproval:
    @pytest.mark.parametrize("approver", ["none", "cannot open"])
    def test_nobody_can_answer_it_so_nothing_is_filed(self, agent, people, owner, reach, approver):
        owner[agent] = None
        reach[people["dave"]] = False
        _provide(primary=[], approver=[] if approver == "none" else [people["dave"]])
        e = _refusal(agent)
        assert (e.code, e.extra["role"]) == ("role_unassigned", "primary")
        assert "no primary person" in e.message
        assert "a primary person or an approver" in e.message and "Access tab" in e.message
        assert not [p for p in people.values() if p in e.message]

    @pytest.mark.parametrize("kind", ["question", "alert"])
    def test_a_question_and_an_alert_are_still_filed(self, agent, people, owner, kind):
        owner[agent] = None
        _provide(primary=[], approver=[])
        row = _raise(agent, kind=kind)
        assert row["status"] == "pending" and _people_of(row) == []

    def test_an_owner_who_cannot_open_the_agent_does_not_stand_in(self, agent, people, owner, reach):
        owner[agent] = people["owner"]
        reach[people["owner"]] = False
        _provide(primary=[], approver=[])
        e = _refusal(agent)
        assert e.code == "role_unassigned" and "the owner cannot open" in e.message

    def test_a_seated_primary_who_cannot_open_it_is_not_routed_around(self, agent, people, owner,
                                                                      reach):
        """A seated person who cannot open it is a refusal,
        although the owner and an approver could both answer."""
        owner[agent] = people["owner"]
        reach[people["alice"]] = False
        _seat(people)
        e = _refusal(agent)
        assert (e.code, e.extra["role"]) == ("role_cannot_open_agent", "primary")
        assert "shared with them" in e.message

    def test_of_two_seated_only_the_one_who_can_open_it(self, routes, agent, people, reach):
        reach[people["alice"]] = False
        _seat(people, primary=[people["alice"], people["bob"]])
        row = _raise(agent)
        assert _people_of(row) == [people["bob"]] and _stamp(row) == "primary"
        routes.as_("bob")
        _answered(routes, routes.respond(row["id"]), row["id"])

    def test_a_refused_replacement_leaves_the_old_ask_waiting(self, agent, people, owner, real_db):
        from services import ask_service
        owner[agent] = None
        provider = _seat(people)
        old = _raise(agent)
        provider.kinds.update(primary=[], approver=[])
        with pytest.raises(ask_service.AskRejected):
            ask_service.raise_ask(agent, {
                "request_id": f"r-{agent}", "type": "approval", "title": "Pay", "question": "Pay?",
                "options": ["approve", "reject"], "to": "primary", "replaces": old["request_id"],
                "proposal": {"pay": 501}}, raised_by="agent", channel="mcp")
        assert real_db.get_operator_queue_item(old["id"])["status"] == "pending"


# ---------------------------------------------------------------------------
# Point 8: the seated approvers, when nobody is primary and the owner cannot
# ---------------------------------------------------------------------------

class TestTheApproverStandsIn:
    @pytest.mark.parametrize("why", ["no email", "cannot open"])
    def test_only_the_approver_answers(self, routes, agent, people, owner, reach, why):
        owner[agent] = None if why == "no email" else people["owner"]
        reach[people["owner"]] = False
        _seat(people, primary=[])
        row = _raise(agent)
        assert row["to_role"] == "primary"
        assert _people_of(row) == [people["dave"]] and _stamp(row) == "approver"
        for who in ("alice", "carol", "owner", "admin", "eve"):
            routes.as_(who)
            res = routes.respond(row["id"])
            assert res.status_code == 403, res.text
            detail = res.json()["detail"]
            assert (detail["code"], detail["seat"]) == ("not_addressee", "approver")
            assert "the agent's approver" in detail["message"]
            # The refusal's own body names nobody. Who the approval waits on is no
            # secret from this caller: the item view shows it.
            assert people["dave"] not in res.text
            if who == "admin":
                assert people["dave"] in routes.client.get(f"/api/operator-queue/{row['id']}").text
        routes.as_("dave")
        view = routes.client.get(f"/api/operator-queue/{row['id']}").json()["addressed"]
        assert view["can_decide"] is True and view["waiting_on_seat"] == "approver"
        _answered(routes, routes.respond(row["id"]), row["id"])

    def test_the_owner_comes_first(self, agent, people, owner):
        owner[agent] = people["owner"]
        _seat(people, primary=[])
        row = _raise(agent)
        assert _people_of(row) == [people["owner"]] and _stamp(row) == "owner"

    def test_a_primary_seated_later_takes_it(self, routes, agent, people, owner):
        owner[agent] = None
        provider = _seat(people, primary=[])
        uid = _raise(agent)["id"]
        provider.kinds["primary"] = [people["alice"]]
        assert _move(agent)["readdressed"] == 1
        row = routes.db.get_operator_queue_item(uid)
        assert _people_of(row) == [people["alice"]] and _stamp(row) == "primary"
        routes.as_("dave")
        _refused(routes.respond(uid))
        routes.as_("alice")
        _answered(routes, routes.respond(uid), uid)

    def test_their_yes_runs_as_on_an_ask_to_the_approver(self, agent, people, owner, monkeypatch):
        """`approver_for` asks whether they fill the role that DECIDES the card."""
        from services import approver_run_service as ars
        owner[agent] = None
        _seat(people, primary=[])
        row = _raise(agent)
        db = type("Db", (), {"get_user_by_id": staticmethod(
            lambda uid: {"id": uid, "email": people["dave"] if uid == 4 else people["carol"]})})
        monkeypatch.setattr(ars.T, "owner_tier_person", lambda *a: None)
        monkeypatch.setattr(ars.T, "seated_tier_person", lambda _db, _agent, uid: uid)
        monkeypatch.setattr(ars.T, "seat_reach_off", lambda *a: True)
        assert ars.approver_for(db, row, 4) == ars.Approver(4, fenced=True)
        assert ars.approver_for(db, row, 5) is None
        assert ars.decider_without_reach(db, row, 4) is True
        assert ars.decider_without_reach(db, row, 5) is False

    def test_the_cards_viewer_check_reads_the_same_role(self, agent, people, owner, monkeypatch):
        from services import approver_run_service as ars
        owner[agent] = None
        _seat(people, primary=[])
        row = _raise(agent)
        monkeypatch.setattr(ars.T, "_holds_seat", lambda *a: True)
        monkeypatch.setattr(ars.T, "seated_tier_person", lambda _db, _agent, uid: uid)
        monkeypatch.setattr(ars, "_email_of", lambda _db, _uid: people["dave"])
        assert ars.seated_viewer_approver(row, 4) == ars.Approver(4, fenced=True)

    def test_an_agent_cannot_write_the_marker(self, routes, agent, people, owner):
        owner[agent] = people["owner"]
        row = _raise(agent, context={"workspace_decider_seat": "approver"})
        assert _stamp(row) is None
        routes.as_("carol")
        _answered(routes, routes.respond(row["id"]), row["id"])


# ---------------------------------------------------------------------------
# T3, T4: an outage is not "nobody", and no seats module is not an outage
# ---------------------------------------------------------------------------

class TestCouldNotCheck:
    @pytest.mark.parametrize("to", ["primary", "approver"])
    def test_seats_that_cannot_be_read(self, agent, people, owner, to):
        from services import assignment_provider
        owner[agent] = people["owner"]
        assignment_provider.register_provider(_Broken({"primary", "approver"}))
        e = _refusal(agent, 503, to=to)      # as a gate answers it; 422 is "address somebody else"
        assert (e.code, e.cause) == ("role_unavailable", "unchecked")
        assert "Try again in a few minutes" in e.message

    def test_a_malformed_answer_is_an_outage_too(self, agent, people, owner):
        from services import assignment_provider
        owner[agent] = people["owner"]
        provider = _provide(primary=[])
        provider.people_for = lambda *_: {"emails": "not a list"}
        assert assignment_provider.read_role_people(agent, "primary") == ("unreadable", None)
        assert _refusal(agent, 503).cause == "unchecked"

    def test_an_access_check_that_fails(self, agent, people, reach):
        reach[people["alice"]] = RuntimeError("roster unreadable")
        _seat(people)
        assert _refusal(agent).cause == "unchecked"

    def test_an_owner_who_could_not_be_checked_is_not_passed_over(self, agent, people, owner, reach):
        owner[agent] = people["owner"]
        reach[people["owner"]] = RuntimeError("roster unreadable")
        _seat(people, primary=[])
        assert _refusal(agent).cause == "unchecked"

    def test_an_approver_seat_that_cannot_be_read(self, agent, owner):
        from services import assignment_provider
        owner[agent] = None
        assignment_provider.register_provider(_Broken({"approver"}, primary=[]))
        assert _refusal(agent, 503).cause == "unchecked"

    def test_an_ownership_that_cannot_be_read(self, agent, people, owner, monkeypatch):
        from services import role_addressing
        owner[agent] = None
        monkeypatch.setattr(role_addressing, "operators_reason", lambda a: None)
        _provide(primary=[], approver=[people["dave"]])
        assert _refusal(agent, 503).cause == "unchecked"


class TestNoSeatsModule:
    @pytest.mark.parametrize("module", ["none", "answers None"])
    @pytest.mark.parametrize("has_email", [True, False])
    def test_filed_as_before(self, routes, agent, people, owner, module, has_email):
        owner[agent] = people["owner"] if has_email else None
        if module == "answers None":
            _provide()
        row = _raise(agent)
        assert _people_of(row) == ([people["owner"]] if has_email else [])
        assert _stamp(row) is None
        routes.as_("carol")
        _answered(routes, routes.respond(row["id"]), row["id"])


# ---------------------------------------------------------------------------
# T5: an approval that already waits
# ---------------------------------------------------------------------------

class TestAnApprovalAlreadyWaiting:
    @pytest.mark.parametrize("owner_is", ["without an email", "unable to open it"])
    def test_the_last_primary_removed_it_waits_for_the_next(self, routes, agent, people, owner,
                                                            reach, owner_is):
        owner[agent] = None if owner_is == "without an email" else people["owner"]
        reach[people["owner"]] = False
        provider = _seat(people)
        uid = _raise(agent)["id"]
        provider.kinds["primary"] = []
        assert _move(agent)["readdressed"] == 1
        row = routes.db.get_operator_queue_item(uid)
        # Not to the seated approver either: that order is for new asks only.
        assert _people_of(row) == [] and _stamp(row) == "primary"
        for who in ("alice", "carol", "dave", "owner", "admin"):
            routes.as_(who)
            _refused(routes.respond(uid))
        assert _move(agent) == {"readdressed": 0, "unchanged": 1}
        provider.kinds["primary"] = [people["bob"]]
        assert _move(agent)["readdressed"] == 1
        routes.as_("bob")
        _answered(routes, routes.respond(uid), uid)

    def test_anybody_with_access_still_cancels_it(self, routes, agent, people, owner):
        owner[agent] = None
        provider = _seat(people)
        uid = _raise(agent)["id"]
        provider.kinds["primary"] = []
        _move(agent)
        routes.as_("carol")
        assert routes.client.post(f"/api/operator-queue/{uid}/cancel").status_code == 200

    def test_the_seat_moved_to_somebody_who_cannot_open_it(self, routes, agent, people, reach):
        """The person who lost the seat must not go on deciding."""
        provider = _seat(people)
        uid = _raise(agent)["id"]
        reach[people["bob"]] = False
        provider.kinds["primary"] = [people["bob"]]
        assert _move(agent)["readdressed"] == 1
        routes.as_("alice")
        _refused(routes.respond(uid))

    def test_one_the_operators_could_answer_stays_theirs(self, routes, agent, people, owner):
        owner[agent] = None
        uid = _raise(agent)["id"]          # no seats module yet
        provider = _seat(people, primary=[])
        assert _move(agent) == {"readdressed": 0, "unchanged": 1}
        assert _stamp(routes.db.get_operator_queue_item(uid)) is None
        provider.kinds["primary"] = [people["alice"]]
        assert _move(agent)["readdressed"] == 1
        routes.as_("carol")
        _refused(routes.respond(uid))

    @pytest.mark.parametrize("first", ["question", "approval"])
    def test_a_question_and_an_approval_follow_their_own_rules(self, routes, agent, people, owner,
                                                              first):
        owner[agent] = None
        provider = _seat(people)
        kinds = ["question", "approval"] if first == "question" else ["approval", "question"]
        ids = {kind: _raise(agent, kind=kind)["id"] for kind in kinds}
        provider.kinds["primary"] = []
        assert _move(agent)["readdressed"] == 2
        get = routes.db.get_operator_queue_item
        assert _stamp(get(ids["approval"])) == "primary" and _stamp(get(ids["question"])) is None
        routes.as_("carol")
        _refused(routes.respond(ids["approval"]))
        assert routes.respond(ids["question"], "yes").status_code == 200

    def test_an_outage_leaves_it_where_it_was(self, routes, agent, people, owner):
        from services import assignment_provider
        owner[agent] = people["owner"]
        _seat(people)
        uid = _raise(agent)["id"]
        assignment_provider.register_provider(_Broken({"primary"}))
        assert _move(agent) == {"readdressed": 0, "unchanged": 1}
        assert _people_of(routes.db.get_operator_queue_item(uid)) == [people["alice"]]

    def test_an_approver_ask_goes_back_to_the_owner_or_stays_with_the_approver(
            self, agent, people, owner, real_db):
        owner[agent] = None
        _seat(people, primary=[])
        uid = _raise(agent)["id"]
        assert _move(agent) == {"readdressed": 0, "unchanged": 1}
        assert _stamp(real_db.get_operator_queue_item(uid)) == "approver"
        owner[agent] = people["owner"]
        assert _move(agent)["readdressed"] == 1
        assert _stamp(real_db.get_operator_queue_item(uid)) == "owner"

    def test_a_removed_approver_stops_deciding_what_they_stood_in_for(self, routes, agent, people,
                                                                      owner):
        owner[agent] = None
        provider = _seat(people, primary=[])
        uid = _raise(agent)["id"]
        provider.kinds["approver"] = []
        assert _move(agent)["readdressed"] == 1
        routes.as_("dave")
        assert routes.respond(uid).status_code == 403
        assert _people_of(routes.db.get_operator_queue_item(uid)) == []
        provider.kinds["approver"] = [people["eve"]]
        assert _move(agent)["readdressed"] == 1
        routes.as_("eve")
        _answered(routes, routes.respond(uid), uid)

    def test_an_admin_re_addressing_it_is_told_what_it_waits_for(self, routes, agent, people, owner):
        owner[agent] = None
        provider = _seat(people)
        uid = _raise(agent)["id"]
        provider.kinds["primary"] = []
        _move(agent)
        routes.as_("admin")
        res = routes.client.post(f"/api/operator-queue/{uid}/readdress",
                                 json={"to": "rule", "reason": "nobody answers"})
        assert res.status_code == 409, res.text
        detail = res.json()["detail"]
        assert detail["code"] == "audience_unchanged"
        assert "waits for nobody until a primary person is assigned" in detail["message"]
        assert "instance admin" not in detail["message"]


class TestAnOwnerWhoCouldNotBeRead:
    """A failed read of the owner's account is "try again", not "no email"."""

    @pytest.mark.parametrize("second", ["fails too", "answers"])
    def test_it_never_hands_the_decision_to_the_approver(self, monkeypatch, second):
        from services import assignment_provider, role_addressing as ra
        reads = []

        def user(_username):
            reads.append(1)
            if len(reads) == 1 or second == "fails too":
                raise RuntimeError("database down")
            return {"email": "owner@example.com"}
        monkeypatch.setattr(ra.db, "get_agent_owner", lambda _a: {"owner_username": "o"})
        monkeypatch.setattr(ra.db, "get_user_by_username", user)
        monkeypatch.setattr(assignment_provider, "read_role_people",
                            lambda *_: (assignment_provider.SEATS_ANSWERED, ["dave@example.com"]))
        with pytest.raises(ra.RoleRefused) as exc:
            ra.stand_in("a", reach=lambda _a, who: {p: True for p in who})
        assert exc.value.cause == ra.CAUSE_UNCHECKED

    def test_an_owner_with_no_email_is_passed_over(self, monkeypatch):
        from services import assignment_provider, role_addressing as ra
        monkeypatch.setattr(ra.db, "get_agent_owner", lambda _a: {"owner_username": "o"})
        monkeypatch.setattr(ra.db, "get_user_by_username", lambda _u: {"email": None})
        monkeypatch.setattr(assignment_provider, "read_role_people",
                            lambda *_: (assignment_provider.SEATS_ANSWERED, ["dave@example.com"]))
        found, _ = ra.stand_in("a", reach=lambda _a, who: {p: True for p in who})
        assert found.people == ["dave@example.com"] and found.approver_stood_in


# ---------------------------------------------------------------------------
# T18: every refusal keeps its own sentence, and none offers the operators
# ---------------------------------------------------------------------------

class TestTheRefusalText:
    @pytest.fixture
    def role_ids(self, people):
        def provide(emails):
            provider = _provide(primary=[people["alice"]], approver=[])
            provider.people_for_role_id = lambda _agent, _role: (
                None if emails is None else {"emails": emails})
        return provide

    @pytest.mark.parametrize("to,emails,code", [
        ("role:auditor", None, "role_unavailable"),
        ("role:auditor", [], "role_unassigned"),
        ("role:auditor", ["x@example.com"], "role_cannot_open_agent"),
        ("approver", [], "role_unassigned"),
    ])
    def test_an_approval_is_never_sent_to_the_operators(self, agent, role_ids, reach, to, emails,
                                                        code):
        reach["x@example.com"] = False
        role_ids(emails)
        e = _refusal(agent, to=to)
        assert e.code == code and "operator" not in e.message

    @pytest.mark.parametrize("to", ["role:auditor", "approver"])
    def test_a_question_still_may_be(self, agent, role_ids, to):
        role_ids([])
        assert "primary or operator" in _refusal(agent, to=to, kind="question").message

    def test_an_approval_to_the_operators_on_purpose_is_filed(self, routes, agent, people):
        _seat(people)
        row = _raise(agent, to="operator")
        assert _stamp(row) is None
        routes.as_("carol")
        _answered(routes, routes.respond(row["id"]), row["id"])


def test_a_workflow_step_never_falls_to_the_approver(people, agent, owner):
    """One option on the one reader: two approval steps must stay two people."""
    from services import role_addressing as ra
    owner[agent] = None
    _seat(people, primary=[])
    look = lambda a: None  # noqa: E731
    assert ra.resolve_decider(agent, "primary", owner_lookup=look).people == [people["dave"]]
    with pytest.raises(ra.RoleRefused) as exc:
        ra.resolve_decider(agent, "primary", owner_lookup=look, approver_may_stand_in=False)
    assert (exc.value.code, exc.value.cause) == ("role_unassigned", ra.CAUSE_NO_PRIMARY)
