"""An approval addressed to the agent's primary is answered only by the
primary (abilityai/trinity-enterprise#1629).

`to: primary` is the default address of every approval. When a seat provider
decided who that is — a person seated as primary, or the agent's owner
standing in because the provider says nobody is (the owner must be a person
with an email, `role_addressing.resolve_addressee`) — the platform stamps the
row at raise time with that seat (`_WORKSPACE_DECIDER_SEAT_KEY`, `primary` or
`owner`). The one ending rule, `ask_service.may_end`, then fences the ANSWER to
the raise-time snapshot (`resolved_to`), as it does for `to: approver`: every
other person with access to the agent, an admin and the owner included, is
refused 403 `not_addressee`, and the refusal names the role, never a person.

What stays open, pinned here so a later narrowing is a deliberate change: a
question or an alert to primary; an approval no seat provider addressed (no
provider, a provider that does not answer, an owner with no email); a row with
no stamp (raised before the stamp existed); every cancel. A primary who
cannot open the agent still holds the fence: the approval waits on them, and
meanwhile anyone with access can cancel it, the agent can withdraw it and an
admin can re-address it.

Harness: the unit island's per-process SQLite, the real sink, the REAL
operator-queue router and the real Workspace answer service; rows are raised
through the sink with a fake assignments provider registered through
`assignment_provider.register_provider`, so `to_role` / `resolved_to` and the
stamp are what production writes. Agent names and emails are unique per test.
"""
from __future__ import annotations

import json
import os
import sys
import uuid
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "backend"))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

pytestmark = pytest.mark.unit

# Bound at collection time — see test_ent747_748_ask_discuss_dismiss.py.
import services.ask_service  # noqa: E402,F401
import services.operator_queue_service  # noqa: E402,F401
import services.operator_resume_service  # noqa: E402,F401
import services.role_addressing  # noqa: E402,F401
import client_portal.asks.service  # noqa: E402,F401

REMEDY = ("This approval was addressed to the agent's primary; only the person it waits "
          "on — the primary, or the agent's owner while no primary is assigned — can "
          "decide it. Ask them to answer it from their Inbox, or have it cancelled so the "
          "agent can ask again.")
SEAT_KEY = "workspace_decider_seat"


def _uniq(prefix):
    return f"{prefix}-{uuid.uuid4().hex[:8]}@example.com"


@pytest.fixture
def real_db():
    from database import db as real
    return real


@pytest.fixture
def agent():
    return f"agent-1629-{uuid.uuid4().hex[:6]}"


@pytest.fixture
def people():
    """alice is the seated primary, bob a second (or the next) primary, carol
    shared with the agent and seated nowhere, dave the seated approver, eve a
    seated collaborator (the `viewer` kind), owner the agent's owner, admin an
    instance admin seated nowhere."""
    return {k: _uniq(k) for k in ("alice", "bob", "carol", "dave", "eve", "owner", "admin")}


@pytest.fixture
def reach():
    """Who can open the agent (the ent#881 reach read at raise); everyone by
    default. A value that is an exception is raised: "could not check"."""
    return {}


@pytest.fixture(autouse=True)
def roster(monkeypatch, reach):
    import client_portal.service as portal_service

    def on_roster(agent_name, email, include_owned=True):
        value = reach.get(email, True)
        if isinstance(value, Exception):
            raise value
        return value

    monkeypatch.setattr(portal_service, "agent_on_roster", on_roster)


@pytest.fixture
def owner():
    """The owner email `ask_service._owner_email` reads, per agent (None: the
    owner has no email)."""
    return {}


@pytest.fixture(autouse=True)
def sink(monkeypatch, real_db, owner):
    """The real sink over the real SQLite; audit rows, broadcasts and ending
    events recorded so a refusal can be shown to have written nothing."""
    from services import ask_service as svc
    from services import assignment_provider
    from services import operator_queue_service as oqs
    from services import operator_resume_service as ors
    from services.rate_limiter import RateLimitResult

    audit, sent, events = [], [], []

    class _Audit:
        async def log(self, **kw):
            audit.append(kw)
            return "evt"

    class _WS:
        async def broadcast(self, message):
            sent.append(json.loads(message))

    monkeypatch.setattr(ors, "spawn_on_loop", lambda factory: None)
    monkeypatch.setattr(ors, "spawn_ending_dispatch", lambda rows, **kw: None)
    monkeypatch.setattr(ors, "spawn_resume_dispatch", lambda item, **kw: None)
    monkeypatch.setattr(svc, "_opted_in", lambda agent_name: True)
    monkeypatch.setattr(svc, "_observers", [events.append])
    monkeypatch.setattr(svc, "platform_audit_service", _Audit())
    monkeypatch.setattr(svc, "_websocket_manager", _WS())
    monkeypatch.setattr(svc, "_owner_email", lambda agent_name: owner.get(agent_name))
    monkeypatch.setattr(oqs, "_workspace_attachment",
                        lambda agent, email, **_: (f"thread-{email}", False))
    monkeypatch.setattr(oqs.rate_limiter, "check",
                        lambda *a, **k: RateLimitResult(True, 10, 0, 60))
    assignment_provider.clear_provider()
    yield SimpleNamespace(audit=audit, sent=sent, events=events)
    assignment_provider.clear_provider()


class _Provider:
    """A fake assignments provider: `kinds` maps a kind to the seated emails.
    A kind missing from it is "no answer" (None) — what a provider that is not
    entitled returns; an empty list is "nobody fills it"."""

    def __init__(self, kinds=None):
        self.kinds = dict(kinds or {})

    def assignment_for(self, agent_name, triggered_by):
        return None

    def people_for(self, agent_name, role):
        value = self.kinds.get(role)
        return None if value is None else {"emails": list(value)}

    def people_for_role_id(self, agent_name, role_id):
        return None


def _provide(**kinds):
    from services import assignment_provider
    provider = _Provider(kinds)
    assignment_provider.register_provider(provider)
    return provider


def _seat(people, primary=None):
    """The seats every fenced test starts from: alice primary, dave approver,
    eve collaborator."""
    return _provide(primary=[people["alice"]] if primary is None else primary,
                    approver=[people["dave"]], viewer=[people["eve"]])


def _raise(agent, *, to="primary", kind="approval", context=None):
    """One ask through the REAL sink; returns the stored row. `to=None` omits
    the address (the default for an approval is `primary`)."""
    from database import db
    from services import ask_service
    rid = f"r-{uuid.uuid4().hex[:10]}"
    body = {"request_id": rid, "type": kind, "title": "Pay invoice",
            "question": "Release the payment?"}
    if to is not None:
        body["to"] = to
    if kind == "approval":
        body["options"] = ["approve", "reject"]
        body["proposal"] = {"pay": 500, "to": f"vendor-{rid}"}
    if context is not None:
        body["context"] = context
    ask_service.raise_ask(agent, body, raised_by="agent", channel="mcp")
    rows = [r for r in db.list_operator_queue_items(agent_name=agent, limit=50)
            if r["request_id"] == rid]
    assert len(rows) == 1, rows
    return rows[0]


def _people_of(row):
    value = row.get("resolved_to") or []
    return sorted(json.loads(value) if isinstance(value, str) else value)


def _stamp(row):
    ctx = row.get("context") or {}
    if isinstance(ctx, str):
        ctx = json.loads(ctx)
    return ctx.get(SEAT_KEY)


# ---------------------------------------------------------------------------
# The real Operations route (the MCP tool proxies to the same route)
# ---------------------------------------------------------------------------

_ROUTES_APP = None
_PRINCIPAL = {"user": None}


def _routes_client():
    """ONE app over the real operator-queue routers for this file; the
    principal is switched per test (the ent#611 dependant-walk pattern)."""
    global _ROUTES_APP
    from fastapi.testclient import TestClient
    if _ROUTES_APP is None:
        from fastapi import FastAPI
        from routers import operator_queue as r
        app = FastAPI()
        app.include_router(r.router)
        app.include_router(r.agent_router)
        found = set()

        def walk(dependant):
            for sub in dependant.dependencies:
                if getattr(sub.call, "__name__", "") == "get_current_user":
                    found.add(sub.call)
                walk(sub)

        for route in list(r.router.routes) + list(r.agent_router.routes):
            if getattr(route, "dependant", None) is not None:
                walk(route.dependant)
        assert found, "no get_current_user dependency on the operator-queue routes"
        for call in found:
            app.dependency_overrides[call] = lambda: _PRINCIPAL["user"]
        _ROUTES_APP = app
    return TestClient(_ROUTES_APP, raise_server_exceptions=True)


@pytest.fixture
def routes(real_db, sink, agent, monkeypatch, people):
    """The real routers and sink. A non-admin principal is SHARED the agent, so
    a refusal is the seat fence and never the access check (both are 403)."""
    from models import User
    from routers import operator_queue as r
    monkeypatch.setattr(r, "_websocket_manager", None)
    real_accessible = r._accessible_set
    monkeypatch.setattr(r, "_accessible_set",
                        lambda u: real_accessible(u) if u.role == "admin" else {agent})

    def as_(who, **kw):
        email = people.get(who, who)
        role = "admin" if who == "admin" else kw.pop("role", "creator")
        _PRINCIPAL["user"] = User(id=31, username=email.split("@")[0], email=email,
                                  role=role, **kw)

    def respond(uid, response="approve"):
        return client.post(f"/api/operator-queue/{uid}/respond", json={"response": response})

    client = _routes_client()
    yield SimpleNamespace(client=client, as_=as_, respond=respond, db=real_db, sink=sink)
    _PRINCIPAL["user"] = None


PERSON = [pytest.param({}, id="jwt"), pytest.param({"mcp_scope": "user"}, id="user-key")]
OTHERS = ["carol", "dave", "eve", "admin", "owner"]


def _refused(res, seat="primary"):
    assert res.status_code == 403, res.text
    detail = res.json()["detail"]
    assert detail["code"] == "not_addressee", detail
    assert detail["seat"] == seat, detail
    assert "waiting_on" not in detail and "@" not in json.dumps(detail), detail
    assert detail["message"].startswith(REMEDY), detail
    return detail


def _untouched(routes, uid):
    row = routes.db.get_operator_queue_item(uid)
    assert row["status"] == "pending"
    assert row["response"] is None and row["disposition"] is None
    assert routes.sink.audit == [] and routes.sink.events == []
    assert routes.sink.sent == []


def _answered(routes, res, uid):
    assert res.status_code == 200, res.text
    row = routes.db.get_operator_queue_item(uid)
    assert (row["status"], row["disposition"]) == ("responded", "answered")


class TestTheSeatedPrimaryDecides:
    @pytest.mark.parametrize("principal", PERSON)
    def test_the_seated_primary_answers(self, routes, agent, people, owner, principal):
        owner[agent] = people["owner"]
        _seat(people)
        row = _raise(agent)
        assert _people_of(row) == [people["alice"]] and _stamp(row) == "primary"
        routes.as_(people["alice"].upper(), **principal)
        _answered(routes, routes.respond(row["id"]), row["id"])

    @pytest.mark.parametrize("principal", PERSON)
    @pytest.mark.parametrize("who", OTHERS)
    def test_every_other_shared_operator_is_refused(self, routes, agent, people, owner,
                                                    who, principal):
        owner[agent] = people["owner"]
        _seat(people)
        uid = _raise(agent)["id"]
        routes.as_(who, **principal)
        _refused(routes.respond(uid))
        _untouched(routes, uid)

    def test_an_approval_with_no_to_is_addressed_and_fenced_the_same(self, routes, agent,
                                                                     people, owner):
        owner[agent] = people["owner"]
        _seat(people)
        row = _raise(agent, to=None)
        assert row["to_role"] == "primary" and _stamp(row) == "primary"
        routes.as_("carol")
        _refused(routes.respond(row["id"]))
        routes.as_("alice")
        _answered(routes, routes.respond(row["id"]), row["id"])

    def test_two_primaries_either_answers_once(self, routes, agent, people):
        _seat(people, primary=[people["alice"], people["bob"]])
        uid = _raise(agent)["id"]
        routes.as_("carol")
        _refused(routes.respond(uid))
        routes.as_("bob")
        _answered(routes, routes.respond(uid), uid)
        routes.as_("alice")
        res = routes.respond(uid)
        assert res.status_code == 400, res.text   # the route's own "already ended"
        assert routes.db.get_operator_queue_item(uid)["responded_by_email"] == people["bob"]

    def test_an_admin_cannot_answer_but_cancels_without_a_reason(self, routes, agent, people):
        _seat(people)
        uid = _raise(agent)["id"]
        routes.as_("admin")
        _refused(routes.respond(uid))
        _untouched(routes, uid)
        res = routes.client.post(f"/api/operator-queue/{uid}/cancel")
        assert res.status_code == 200, res.text
        assert routes.db.get_operator_queue_item(uid)["disposition"] == "cancelled"

    def test_a_non_primary_may_still_cancel_and_bulk_cancel(self, routes, agent, people):
        _seat(people)
        one, two = _raise(agent)["id"], _raise(agent)["id"]
        routes.as_("carol")
        assert routes.client.post(f"/api/operator-queue/{one}/cancel").status_code == 200
        res = routes.client.post("/api/operator-queue/bulk-cancel", json={"ids": [two]})
        assert res.status_code == 200, res.text
        assert routes.db.get_operator_queue_item(two)["disposition"] == "cancelled"


class TestTheOwnerStandsIn:
    """The owner stands in for an unfilled primary only if the owner is a person
    with an email; otherwise the approval goes to the operators, unfenced."""

    def test_the_owner_with_an_email_decides_an_unfilled_primary(self, routes, agent, people,
                                                                 owner):
        owner[agent] = people["owner"]
        _seat(people, primary=[])
        row = _raise(agent)
        assert _people_of(row) == [people["owner"]] and _stamp(row) == "owner"
        for who in ("alice", "carol", "dave", "admin"):
            routes.as_(who)
            _refused(routes.respond(row["id"]), seat="owner")
        _untouched(routes, row["id"])
        routes.as_("owner")
        _answered(routes, routes.respond(row["id"]), row["id"])

    def test_an_owner_with_no_email_leaves_it_to_the_operators_unfenced(self, routes, agent,
                                                                        people, owner):
        owner[agent] = None
        _seat(people, primary=[])
        row = _raise(agent)
        assert _people_of(row) == [] and _stamp(row) is None
        routes.as_("carol")
        _answered(routes, routes.respond(row["id"]), row["id"])


class TestWhatStaysOpen:
    @pytest.mark.parametrize("kind", ["question", "alert"])
    @pytest.mark.parametrize("who", ["carol", "admin", "owner"])
    def test_questions_and_alerts_to_the_primary(self, routes, agent, people, owner, kind, who):
        owner[agent] = people["owner"]
        _seat(people)
        row = _raise(agent, kind=kind)
        assert row["to_role"] == "primary" and _people_of(row) == [people["alice"]]
        assert _stamp(row) is None
        routes.as_(who)
        assert routes.client.get(f"/api/operator-queue/{row['id']}").json()["addressed"] is None
        res = routes.respond(row["id"], "ok" if kind == "alert" else "yes")
        assert res.status_code == 200, res.text

    @pytest.mark.parametrize("who", ["carol", "admin"])
    def test_with_no_seat_provider_the_owner_default_stays_open(self, routes, agent, people,
                                                                owner, who):
        owner[agent] = people["owner"]
        row = _raise(agent)
        assert _people_of(row) == [people["owner"]] and _stamp(row) is None
        routes.as_(who)
        assert routes.client.get(f"/api/operator-queue/{row['id']}").json()["addressed"] is None
        _answered(routes, routes.respond(row["id"]), row["id"])

    def test_a_provider_that_does_not_answer_leaves_it_open(self, routes, agent, people, owner):
        """An install that is not entitled: the provider answers None."""
        owner[agent] = people["owner"]
        _provide()
        row = _raise(agent)
        assert _people_of(row) == [people["owner"]] and _stamp(row) is None
        routes.as_("carol")
        _answered(routes, routes.respond(row["id"]), row["id"])

    @pytest.mark.parametrize("forged", ["primary", "owner", "admin"])
    def test_an_agent_cannot_write_the_stamp_itself(self, routes, agent, people, owner, forged):
        owner[agent] = people["owner"]
        row = _raise(agent, context={SEAT_KEY: forged, "note": "kept"})
        assert _stamp(row) is None
        routes.as_("carol")
        _answered(routes, routes.respond(row["id"]), row["id"])

    def test_a_forged_stamp_never_replaces_the_platforms(self, agent, people):
        _seat(people)
        row = _raise(agent, context={SEAT_KEY: "admin"})
        assert _stamp(row) == "primary"


class TestSeatChanges:
    def test_an_unstamped_pending_row_is_fenced_at_the_next_seat_change(self, routes, agent,
                                                                        people, owner):
        """A row raised before the stamp existed (or with no provider) is open;
        a primary seat write re-addresses it like a fresh raise, stamp and all."""
        from services import ask_service
        owner[agent] = people["alice"]
        row = _raise(agent)
        assert _people_of(row) == [people["alice"]] and _stamp(row) is None
        _seat(people)
        out = ask_service.readdress_role(agent, "primary", reason="assignment_changed")
        assert out["readdressed"] == 1
        assert _stamp(routes.db.get_operator_queue_item(row["id"])) == "primary"
        routes.as_("carol")
        _refused(routes.respond(row["id"]))
        routes.as_("alice")
        _answered(routes, routes.respond(row["id"]), row["id"])

    def test_the_new_primary_decides_and_the_old_one_is_refused(self, routes, agent, people):
        from services import ask_service
        provider = _seat(people)
        uid = _raise(agent)["id"]
        provider.kinds["primary"] = [people["bob"]]
        assert ask_service.readdress_role(agent, "primary", reason="assignment_changed")[
            "readdressed"] == 1
        row = routes.db.get_operator_queue_item(uid)
        assert _people_of(row) == [people["bob"]] and _stamp(row) == "primary"
        routes.as_("alice")
        _refused(routes.respond(uid))
        routes.as_("bob")
        _answered(routes, routes.respond(uid), uid)

    def test_a_card_read_before_the_seat_flipped_to_the_owner_is_readdressed(
            self, agent, people, owner, real_db):
        """Same person, different seat (alice is the owner and was the primary):
        an answer from the card read before the move loses with `readdressed`."""
        from services import ask_service
        owner[agent] = people["alice"]
        provider = _seat(people)
        stale = _raise(agent)
        assert _stamp(stale) == "primary"
        provider.kinds["primary"] = []
        ask_service.readdress_role(agent, "primary", reason="assignment_changed")
        moved = real_db.get_operator_queue_item(stale["id"])
        assert _people_of(moved) == [people["alice"]] and _stamp(moved) == "owner"
        actor = ask_service.Actor(email=people["alice"])
        with pytest.raises(ask_service.AskConflict) as exc:
            ask_service.answer(stale, response="approve", response_text=None, actor=actor)
        assert exc.value.code == "readdressed"
        assert real_db.get_operator_queue_item(stale["id"])["status"] == "pending"

    def test_a_vacated_seat_moves_it_to_the_owner(self, routes, agent, people, owner):
        from services import ask_service
        owner[agent] = people["owner"]
        provider = _seat(people)
        uid = _raise(agent)["id"]
        provider.kinds["primary"] = []
        ask_service.readdress_role(agent, "primary", reason="assignment_changed")
        row = routes.db.get_operator_queue_item(uid)
        assert _people_of(row) == [people["owner"]] and _stamp(row) == "owner"
        routes.as_("alice")
        _refused(routes.respond(uid), seat="owner")
        routes.as_("owner")
        _answered(routes, routes.respond(uid), uid)

    def test_a_vacated_seat_with_no_owner_email_falls_to_the_operators(self, routes, agent,
                                                                       people, owner):
        """As a fresh raise would: no audience, no stamp, open."""
        from services import ask_service
        owner[agent] = None
        provider = _seat(people)
        uid = _raise(agent)["id"]
        provider.kinds["primary"] = []
        ask_service.readdress_role(agent, "primary", reason="assignment_changed")
        row = routes.db.get_operator_queue_item(uid)
        assert _people_of(row) == [] and _stamp(row) is None
        routes.as_("carol")
        _answered(routes, routes.respond(uid), uid)

    def test_an_emptied_snapshot_on_a_stamped_row_strands_it_closed(self, routes, agent,
                                                                    people):
        """A stray writer that empties the audience leaves nobody able to
        decide — never everybody. Cancel still ends it."""
        _seat(people)
        row = _raise(agent)
        assert routes.db.readdress_operator_queue_item(
            row["id"], [], None, expect_single=row.get("addressed_to_email"),
            expect_resolved_raw=json.dumps([people["alice"]]))
        for who in ("alice", "carol", "admin"):
            routes.as_(who)
            res = routes.respond(row["id"])
            assert res.status_code == 403, res.text
            assert res.json()["detail"]["code"] == "not_addressee"
        routes.as_("carol")
        assert routes.client.post(f"/api/operator-queue/{row['id']}/cancel").status_code == 200


class TestAdminReaddress:
    def _readdress(self, routes, uid, to="rule"):
        return routes.client.post(f"/api/operator-queue/{uid}/readdress",
                                  json={"to": to, "reason": "the seat moved"})

    def test_by_rule_it_restamps_the_new_primary(self, routes, agent, people):
        provider = _seat(people)
        uid = _raise(agent)["id"]
        provider.kinds["primary"] = [people["bob"]]
        routes.as_("admin")
        res = self._readdress(routes, uid)
        assert res.status_code == 200, res.text
        assert res.json()["seat"] == "primary"
        row = routes.db.get_operator_queue_item(uid)
        assert _people_of(row) == [people["bob"]] and _stamp(row) == "primary"
        _refused(routes.respond(uid))
        routes.as_("bob")
        _answered(routes, routes.respond(uid), uid)

    def test_by_rule_it_moves_an_unfilled_primary_to_the_owner(self, routes, agent, people,
                                                               owner):
        owner[agent] = people["owner"]
        provider = _seat(people)
        uid = _raise(agent)["id"]
        provider.kinds["primary"] = []
        routes.as_("admin")
        res = self._readdress(routes, uid)
        assert res.status_code == 200, res.text
        assert res.json()["seat"] == "owner"
        row = routes.db.get_operator_queue_item(uid)
        assert _people_of(row) == [people["owner"]] and _stamp(row) == "owner"

    def test_by_rule_with_no_provider_answer_it_opens_and_names_no_seat(self, routes, agent,
                                                                        people, owner):
        """The provider stops answering (not entitled any more): the rule re-run
        is the owner default, unstamped and open, so the body names no seat."""
        owner[agent] = people["owner"]
        provider = _seat(people)
        uid = _raise(agent)["id"]
        del provider.kinds["primary"]
        routes.as_("admin")
        res = self._readdress(routes, uid)
        assert res.status_code == 200, res.text
        assert res.json()["waiting_on"] == [people["owner"]] and res.json()["seat"] is None
        row = routes.db.get_operator_queue_item(uid)
        assert _people_of(row) == [people["owner"]] and _stamp(row) is None
        routes.as_("carol")
        _answered(routes, routes.respond(uid), uid)

    def test_unchanged_names_the_seat_and_the_admin_seat_is_refused(self, routes, agent, people):
        _seat(people)
        uid = _raise(agent)["id"]
        routes.as_("admin")
        res = self._readdress(routes, uid)
        assert res.status_code == 409, res.text
        detail = res.json()["detail"]
        assert detail["code"] == "audience_unchanged" and detail["seat"] == "primary"
        assert "the agent's primary" in detail["message"]
        res = self._readdress(routes, uid, to="admin")
        assert res.status_code == 422, res.text
        assert res.json()["detail"]["code"] == "admin_seat_unsupported"


class TestTheCard:
    def test_the_list_says_whose_it_is(self, routes, agent, people):
        _seat(people)
        uid = _raise(agent)["id"]
        routes.as_("carol")
        res = routes.client.get("/api/operator-queue", params={"agent_name": agent})
        assert res.status_code == 200, res.text
        item = {i["id"]: i for i in res.json()["items"]}[uid]
        assert item["addressed"] == {"waiting_on": [people["alice"]], "can_decide": False,
                                     "waiting_on_seat": "primary"}
        routes.as_("alice")
        view = routes.client.get(f"/api/operator-queue/{uid}").json()["addressed"]
        assert view["can_decide"] is True


class TestTheWorkspaceDoor:
    def test_the_primary_answers_and_others_read_not_found(self, agent, people, real_db):
        from client_portal.asks import service
        _seat(people)
        uid = _raise(agent)["id"]
        with pytest.raises(service.AskError) as exc:
            service.answer_ask(uid, people["carol"], False, "approve", None)
        assert exc.value.status_code == 404
        service.answer_ask(uid, people["alice"], False, "approve", None)
        assert real_db.get_operator_queue_item(uid)["disposition"] == "answered"

    def test_the_sink_layer_refuses_behind_a_holed_door(self, agent, people, real_db,
                                                        monkeypatch):
        """The Workspace's own addressee fence answers 404 first; this is the
        sink's second layer, reached by holing that outer fence."""
        from client_portal.asks import service
        _seat(people)
        row = _raise(agent)
        monkeypatch.setattr(service, "_owned_ask", lambda item_id, *a, **k: dict(row))
        with pytest.raises(service.AskError) as exc:
            service.answer_ask(row["id"], people["carol"], False, "approve", None)
        assert (exc.value.status_code, exc.value.code, exc.value.detail) == (
            403, "not_addressee", REMEDY)
        assert real_db.get_operator_queue_item(row["id"])["status"] == "pending"


class TestReach:
    """The fence never depends on whether the primary can open the agent: an
    approval a seat addressed waits on that person until they can, and
    meanwhile anyone with access cancels it, the agent withdraws it, or an
    admin re-addresses it. Nothing is left that nobody can end."""

    def test_a_primary_who_cannot_open_the_agent_still_holds_the_fence(self, routes, agent,
                                                                       people, owner, reach):
        owner[agent] = people["owner"]
        reach[people["alice"]] = False
        _seat(people)
        row = _raise(agent)
        assert _people_of(row) == [people["alice"]] and _stamp(row) == "primary"
        for who in OTHERS:
            routes.as_(who)
            _refused(routes.respond(row["id"]))
        _untouched(routes, row["id"])

    def test_nobody_can_open_it_and_a_shared_operator_still_cancels(self, routes, agent,
                                                                    people, reach):
        reach[people["alice"]] = False
        _seat(people)
        uid = _raise(agent)["id"]
        routes.as_("carol")
        res = routes.client.post(f"/api/operator-queue/{uid}/cancel")
        assert res.status_code == 200, res.text
        assert routes.db.get_operator_queue_item(uid)["disposition"] == "cancelled"

    def test_nobody_can_open_it_and_the_agent_withdraws_it(self, agent, people, reach,
                                                           real_db):
        from services import ask_service
        reach[people["alice"]] = False
        _seat(people)
        row = _raise(agent)
        assert _stamp(row) == "primary"
        out = ask_service.withdraw(agent, row["request_id"], "no longer needed")
        assert out["status"] == "withdrawn", out
        assert real_db.get_operator_queue_item(row["id"])["status"] != "pending"

    def test_one_reachable_primary_of_two_is_fenced_too(self, routes, agent, people, reach):
        reach[people["alice"]] = False
        _seat(people, primary=[people["alice"], people["bob"]])
        row = _raise(agent)
        assert _stamp(row) == "primary"
        routes.as_("carol")
        _refused(routes.respond(row["id"]))

    def test_a_reach_read_that_fails_still_fences(self, routes, agent, people, reach):
        reach[people["alice"]] = RuntimeError("roster unreadable")
        _seat(people)
        row = _raise(agent)
        assert _stamp(row) == "primary"
        routes.as_("carol")
        _refused(routes.respond(row["id"]))

    def test_an_admin_readdress_after_the_primary_lost_reach_keeps_the_fence(
            self, routes, agent, people, reach):
        """The admin is refused, the primary then loses access, and the admin
        re-addresses by rule: the rule still names the primary, so nothing
        moves and the admin is still refused."""
        _seat(people)
        row = _raise(agent)
        assert _stamp(row) == "primary"
        routes.as_("admin")
        _refused(routes.respond(row["id"]))
        reach[people["alice"]] = False
        res = routes.client.post(f"/api/operator-queue/{row['id']}/readdress",
                                 json={"to": "rule", "reason": "the primary lost access"})
        assert res.status_code == 409, res.text
        assert res.json()["detail"]["code"] == "audience_unchanged"
        assert res.json()["detail"]["seat"] == "primary"
        after = routes.db.get_operator_queue_item(row["id"])
        assert _people_of(after) == [people["alice"]] and _stamp(after) == "primary"
        _refused(routes.respond(row["id"]))
        assert routes.db.get_operator_queue_item(row["id"])["status"] == "pending"

    def test_a_seat_moved_to_a_primary_who_cannot_open_the_agent_is_fenced_to_them(
            self, routes, agent, people, reach):
        from services import ask_service
        provider = _seat(people)
        uid = _raise(agent)["id"]
        reach[people["bob"]] = False
        provider.kinds["primary"] = [people["bob"]]
        assert ask_service.readdress_role(agent, "primary", reason="assignment_changed")[
            "readdressed"] == 1
        row = routes.db.get_operator_queue_item(uid)
        assert _people_of(row) == [people["bob"]] and _stamp(row) == "primary"
        for who in ("alice", "carol", "admin"):
            routes.as_(who)
            _refused(routes.respond(uid))
        assert routes.db.get_operator_queue_item(uid)["status"] == "pending"
