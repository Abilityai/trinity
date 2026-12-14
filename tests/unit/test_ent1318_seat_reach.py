"""A person seated on an agent has it work in full for them, and the agent's
key stays theirs (abilityai/trinity-enterprise#1318).

A turn's reach was owner/admin or "shared with". An optional module can seat a
person on an agent, and the seat was never read: the person the agent serves
got no shell, none of the owner's MCP servers and no Gemini/Codex turn, on that
agent and at every agent-to-agent hop.

The rule lives in `services/turn_tier_service._person_tier`: after the owner or
admin and the member rule, a registered seat provider may rate the person
`(owner, seat, P)`, while the owner's switch (`primary_reach`, default on) is
on and the person can open the agent. That answer opens what the container
asks about (the shell, the owner's MCP servers, the non-Claude runtimes).

What the agent's KEY reaches on the platform during that turn stays the
person's (merge-train ruling 2026-11-21): no owner-tier route, no standing
work, reads narrowed to that person. One predicate holds it
(`held_to_person`, and `restricts_standing_work`), so no call site carries a
flag it could forget.

Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import asyncio
import json
import re
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

import dependencies as dep
from services import turn_tier_service as tts
from services.agent_service import helpers

pytestmark = pytest.mark.unit

A, B, C = "agent-a", "agent-b", "agent-c"
OWNER, MATE, ADMIN, OTHER = 1, 9, 3, 7
USERS = {
    OWNER: {"id": OWNER, "username": "owner", "role": "user", "email": "owner@example.com"},
    MATE: {"id": MATE, "username": "mate", "role": "user", "email": "mate@example.com"},
    ADMIN: {"id": ADMIN, "username": "admin", "role": "admin", "email": "admin@example.com"},
    OTHER: {"id": OTHER, "username": "other", "role": "user", "email": "other@example.com"},
}
BY_EMAIL = {u["email"]: u for u in USERS.values()}
BY_NAME = {u["username"]: u for u in USERS.values()}

_TABLE = json.loads(
    (Path(dep.__file__).resolve().parent / "services" / "agent_route_tiers.json").read_text())


class _Db:
    """The database as far as the rating reads it, from one table of users,
    one ownership map and one set of shares. Every call is counted."""

    def __init__(self, *, owners=None, shares=None, guardrails=None, suspended=(), system=()):
        self.owners = owners if owners is not None else {A: OWNER, B: OWNER, C: OWNER}
        self.system = set(system)
        self.shares = shares if shares is not None else {("mate", A), ("mate", B), ("mate", C)}
        self.guardrails = guardrails if guardrails is not None else {}
        self.suspended = set(suspended)
        self.executions = {}
        self.schedules = {}
        self.running = []
        self.calls = Counter()

    def get_user_by_id(self, uid):
        self.calls["get_user_by_id"] += 1
        try:
            user = USERS.get(int(uid))
        except (TypeError, ValueError):
            return None
        if user is None:
            return None
        return dict(user, suspended_at="2026-12-01T00:00:00Z" if user["id"] in self.suspended else None)

    def get_user_by_username(self, username):
        return BY_NAME.get(username)

    def get_user_by_email(self, email):
        return BY_EMAIL.get(email)

    def get_execution(self, run):
        return self.executions.get(run)

    def get_turn_attribution(self, run):
        return self.executions.get(run)

    def get_schedule(self, sid):
        return self.schedules.get(sid)

    def get_guardrails_config(self, agent, strict=False):
        self.calls["get_guardrails_config"] += 1
        value = self.guardrails.get(agent, {})
        if isinstance(value, Exception):
            raise value
        return value

    def get_running_turn_attribution(self, agent):
        return [r for r in self.running if r["agent_name"] == agent]

    def get_agent_owner(self, agent):
        oid = self.owners.get(agent)
        return None if oid is None else {"owner_id": oid, "owner_username": USERS[oid]["username"]}

    def is_system_agent(self, agent):
        self.calls["is_system_agent"] += 1
        return agent in self.system

    def can_user_share_agent(self, username, agent):
        user = BY_NAME.get(username)
        return bool(user) and (user["role"] == "admin" or self.owners.get(agent) == user["id"])

    def can_user_access_agent(self, username, agent):
        self.calls["can_user_access_agent"] += 1
        return self.can_user_share_agent(username, agent) or (username, agent) in self.shares


def _row(agent, *, uid=MATE, caller=None, trigger="user", rid="e1", channel=None, email=None,
         schedule_id="__manual__", continues=None):
    return {"id": rid, "agent_name": agent, "source_user_id": uid, "triggered_by": trigger,
            "schedule_id": schedule_id, "source_channel": channel, "source_user_email": email,
            "source_agent_name": caller, "continues_execution_id": continues,
            "source_mcp_key_id": None, "status": "running"}


class _Seats:
    """The optional module's answer: who is seated where. Records every call."""

    def __init__(self, seated):
        self.seated = set(seated)
        self.calls = []

    def __call__(self, db, user_id, agent_name, *extra):
        self.calls.append((user_id, agent_name) + tuple(extra))
        return (user_id, agent_name) in self.seated


@pytest.fixture(autouse=True)
def _no_providers():
    tts.clear_person_tier_providers()
    yield
    tts.clear_person_tier_providers()


def _seat(*pairs):
    seats = _Seats(pairs)
    tts.register_seat_reach_provider(seats)
    return seats


SEATED = (tts.OWNER, "seat", MATE)
SHARED = (tts.SHARE, tts.PERSON, MATE)


# ---- a seated person's own turn runs in full -------------------------------------------

class TestSeatedTurn:
    def test_a_direct_turn_is_owner_tier_with_the_person_on_record(self):
        db = _Db()
        _seat((MATE, A))
        tier, kind, person = tts.turn_actor(db, A, execution=_row(A))
        assert (tier, kind, person) == SEATED and kind == tts.SEAT
        assert tts.shell_allowed(db, A, tier, kind) is True      # shell, owner MCP, Gemini/Codex

    def test_a_workspace_turn_and_a_run_of_their_own_schedule_alike(self):
        db = _Db()
        _seat((MATE, A))
        ws = _row(A, uid=None, channel=tts.PORTAL_SOURCE_CHANNEL, email="mate@example.com")
        assert tts.turn_actor(db, A, execution=ws) == SEATED
        db.schedules["s1"] = {"agent_name": A, "owner_id": MATE}
        cron = _row(A, uid=None, trigger="schedule", schedule_id="s1")
        assert tts.turn_actor(db, A, execution=cron) == SEATED

    def test_a_seat_elsewhere_gives_nothing_here(self):
        db = _Db()
        _seat((MATE, B))
        assert tts.turn_actor(db, A, execution=_row(A)) == SHARED

    def test_the_owner_and_an_admin_are_rated_as_before_and_never_asked_about(self):
        db = _Db()
        seats = _seat((MATE, A))
        assert tts.turn_actor(db, A, execution=_row(A, uid=OWNER)) == (tts.OWNER, None, None)
        assert tts.turn_actor(db, A, execution=_row(A, uid=ADMIN)) == (tts.OWNER, None, None)
        assert seats.calls == []

    def test_the_member_rule_answers_first(self):
        db = _Db()
        tts.register_person_tier_provider(lambda db, uid, agent: (uid, agent) == (MATE, A))
        _seat((MATE, A))
        assert tts.turn_actor(db, A, execution=_row(A)) == (tts.OWNER, tts.MEMBER, MATE)

    def test_a_person_with_no_seat_costs_one_question_and_no_other_lookup(self):
        """The provider is asked first, so the switch and the access rule are
        read only for a person it names."""
        db = _Db()
        seats = _seat((OTHER, A))
        assert tts.turn_actor(db, A, execution=_row(A)) == SHARED
        assert seats.calls == [(MATE, A)]
        assert db.calls["get_guardrails_config"] == 0 and db.calls["can_user_access_agent"] == 0


# ---- every agent-to-agent hop ----------------------------------------------------------

class TestHops:
    @staticmethod
    def _principal(agent, run):
        return SimpleNamespace(id=OWNER, mcp_scope="agent", agent_name=agent, _acting_execution_id=run)

    def test_a_seated_turn_dispatches_as_the_person_and_the_callee_rates_them_again(self):
        db = _Db()
        _seat((MATE, A), (MATE, B), (MATE, C))
        db.executions["e-a"] = _row(A, rid="e-a")
        assert tts.turn_origin_user_id(db, self._principal(A, "e-a")) == MATE   # not the owner
        db.executions["e-b"] = _row(B, rid="e-b", caller=A)
        assert tts.turn_actor(db, B, "e-b") == SEATED
        assert tts.turn_origin_user_id(db, self._principal(B, "e-b")) == MATE
        db.executions["e-c"] = _row(C, rid="e-c", caller=B)
        assert tts.turn_actor(db, C, "e-c") == SEATED

    def test_a_hop_to_an_agent_where_the_person_is_only_shared_stays_share(self):
        db = _Db()
        _seat((MATE, A))
        db.executions["e-b"] = _row(B, rid="e-b", caller=A)
        assert tts.turn_actor(db, B, "e-b") == SHARED

    def test_a_seat_kind_carries_its_person_forward(self):
        assert tts._is_the_owners_own((tts.OWNER, tts.SEAT, MATE)) is False
        assert tts._is_the_owners_own((tts.OWNER, None, None)) is True


# ---- the permission between two agents never decides reach -----------------------------

class TestEdgeNeverDecides:
    def test_owning_the_calling_agent_lifts_nothing_on_a_shared_callee(self):
        db = _Db(owners={A: MATE, B: OWNER, C: OWNER}, shares={("mate", B)})
        seats = _seat((MATE, A))
        assert tts.turn_actor(db, B, execution=_row(B, caller=A)) == SHARED
        assert all(call == (MATE, B) for call in seats.calls)

    def test_the_provider_is_asked_only_about_the_person_and_this_agent(self):
        db = _Db()
        seats = _seat((MATE, B))
        with_caller = tts.turn_actor(db, B, execution=_row(B, caller=A))
        without = tts.turn_actor(db, B, execution=_row(B, caller=None))
        assert with_caller == without == SEATED
        assert set(seats.calls) == {(MATE, B)}


# ---- the owner's switch ----------------------------------------------------------------

class TestSwitch:
    def test_absent_means_on(self):
        assert tts.seat_reach_setting(_Db(), A) is True

    def test_off_rates_the_person_shared_and_says_why(self):
        db = _Db(guardrails={A: {tts.SEAT_REACH_KEY: False}})
        _seat((MATE, A))
        tier, kind, person = tts.turn_actor(db, A, execution=_row(A))
        assert (tier, kind, person) == SHARED
        assert tts.shell_allowed(db, A, tier, kind) is False
        assert tts.seat_reach_off(db, A, person) is True

    def test_a_value_stored_under_the_old_name_still_decides(self):
        """The label and the wire names are seat-neutral; the stored key is not
        renamed, so no migration is owed."""
        _seat((MATE, A))
        off = _Db(guardrails={A: {"primary_reach": False}})
        assert tts.turn_actor(off, A, execution=_row(A)) == SHARED

    def test_off_says_nothing_about_a_shared_person_with_no_seat(self):
        db = _Db(guardrails={A: {tts.SEAT_REACH_KEY: False}})
        _seat((OTHER, A))
        assert tts.seat_reach_off(db, A, MATE) is False

    @pytest.mark.parametrize("stored", [
        RuntimeError("down"), "not an object", {tts.SEAT_REACH_KEY: "false"},
        {tts.SEAT_REACH_KEY: 0}, {tts.SEAT_REACH_KEY: None},
    ])
    def test_a_setting_that_cannot_be_read_gives_no_reach_and_claims_nothing(self, stored, caplog):
        """Fails closed like the visitor switch (ruling 2026-11-25), and the
        refusal must not say the owner turned it off: nobody did."""
        db = _Db(guardrails={A: stored})
        _seat((MATE, A))
        assert tts.seat_reach_setting(db, A) is None
        with caplog.at_level("WARNING", logger=tts.logger.name):
            assert tts.turn_actor(db, A, execution=_row(A)) == SHARED
        assert "seat_reach_unreadable" in caplog.text
        assert tts.seat_reach_off(db, A, MATE) is False


# ---- a seat counts only with access (Gate item 4) ---------------------------------------

class TestSeatNeedsAccess:
    def test_a_leftover_seat_of_a_person_the_agent_is_no_longer_shared_with_gives_nothing(self):
        db = _Db(shares=set())
        _seat((MATE, A))
        assert tts.turn_actor(db, A, execution=_row(A)) == SHARED

    def test_through_a_hop_the_seat_changes_nothing_either_way(self):
        """The delegation rule (trinity-enterprise#1148) is the one that
        answers for a person who cannot open the callee, with and without a
        leftover seat: its clamp, never the seat."""
        for owners, expected in (
            ({A: OWNER, B: OWNER}, (tts.OWNER, tts.DELEGATED, MATE)),   # caller's owner owns B
            ({A: OTHER, B: OWNER}, SHARED),                             # the clamp fails
        ):
            db = _Db(owners=owners, shares={("mate", A)})
            unseated = tts.turn_actor(db, B, execution=_row(B, caller=A))
            _seat((MATE, B))
            assert tts.turn_actor(db, B, execution=_row(B, caller=A)) == unseated == expected
            tts.clear_person_tier_providers()

    def test_a_suspended_person_gets_no_reach(self):
        db = _Db(suspended={MATE})
        _seat((MATE, A))
        assert tts.turn_actor(db, A, execution=_row(A)) == SHARED

    def test_an_access_answer_that_cannot_be_read_gives_nothing(self):
        db = _Db()
        db.can_user_access_agent = lambda u, a: (_ for _ in ()).throw(RuntimeError("down"))
        _seat((MATE, A))
        assert tts.turn_actor(db, A, execution=_row(A)) == SHARED


# ---- without the module, or with an unclear answer, nothing changes ---------------------

class TestSystemAgent:
    """The built-in system agent's key is `system` scope: it passes admin
    gates and no turn fences it, so the shell there would hand over an
    admin-equivalent key. A seat on it gives nothing."""

    def test_a_seat_on_the_system_agent_gives_no_reach(self):
        db = _Db(system={A})
        _seat((MATE, A), (MATE, B))
        tier, kind, person = tts.turn_actor(db, A, execution=_row(A))
        assert (tier, kind, person) == SHARED
        assert tts.shell_allowed(db, A, tier, kind) is False
        assert tts.turn_actor(db, B, execution=_row(B)) == (tts.OWNER, tts.SEAT, MATE)

    def test_the_owner_and_an_admin_keep_their_tier_there(self):
        db = _Db(system={A})
        _seat((MATE, A))
        assert tts.turn_actor(db, A, execution=_row(A, uid=OWNER)) == (tts.OWNER, None, None)
        assert tts.turn_actor(db, A, execution=_row(A, uid=ADMIN)) == (tts.OWNER, None, None)

    def test_the_refusal_does_not_blame_the_switch(self):
        """Turning the switch back on would change nothing there."""
        db = _Db(system={A}, guardrails={A: {tts.SEAT_REACH_KEY: False}})
        _seat((MATE, A))
        db.executions["e1"] = _row(A)
        assert tts.seat_reach_off(db, A, MATE) is False
        assert "reason" not in tts.turn_tier_answer(db, A, "e1")

    @pytest.mark.parametrize("answer", [None, "no", 0, RuntimeError("down")])
    def test_an_answer_that_cannot_be_read_gives_no_reach(self, answer):
        db = _Db()

        def unreadable(agent):
            if isinstance(answer, Exception):
                raise answer
            return answer
        db.is_system_agent = unreadable
        _seat((MATE, A))
        assert tts.turn_actor(db, A, execution=_row(A)) == SHARED

    def test_a_person_with_no_seat_is_never_asked_about(self):
        db = _Db()
        _seat()
        assert tts.turn_actor(db, A, execution=_row(A)) == SHARED
        assert db.calls["is_system_agent"] == 0

    def test_the_memoised_lookups_agree_and_ask_once_per_agent(self):
        db = _Db(system={A})
        _seat((MATE, A), (MATE, B))
        lookups = tts.RunTierLookups(db)
        for sid in ("s1", "s2"):
            assert tts.schedule_run_tier(
                lookups, A, SimpleNamespace(id=sid, agent_name=A, owner_id=MATE)).tier == tts.SHARE
            assert tts.schedule_run_tier(
                lookups, B, SimpleNamespace(id=sid, agent_name=B, owner_id=MATE)).kind == tts.SEAT
        assert db.calls["is_system_agent"] == 2


class TestUnchanged:
    @pytest.mark.parametrize("provider", [
        None,
        lambda db, uid, agent: (_ for _ in ()).throw(RuntimeError("boom")),
        lambda db, uid, agent: "yes",
        lambda db, uid, agent: 1,
    ])
    def test_no_provider_or_an_unclear_answer_rates_as_today(self, provider):
        db = _Db()
        if provider is not None:
            tts.register_seat_reach_provider(provider)
        assert tts.turn_actor(db, A, execution=_row(A)) == SHARED
        assert tts.seat_reach_off(db, A, MATE) is False

    def test_without_a_provider_no_lookup_is_added(self):
        db = _Db()
        tts.turn_actor(db, A, execution=_row(A))
        assert db.calls["get_guardrails_config"] == 0 and db.calls["can_user_access_agent"] == 0


# ---- what the container is told ---------------------------------------------------------

class TestTierAnswer:
    def test_a_seated_turn_may_run_commands_and_carries_no_reason(self):
        db = _Db()
        _seat((MATE, A))
        db.executions["e1"] = _row(A)
        answer = tts.turn_tier_answer(db, A, "e1")
        assert (answer["tier"], answer["kind"], answer["shell"]) == ("owner", "seat", True)
        assert "reason" not in answer

    def test_with_the_switch_off_the_answer_names_it(self):
        db = _Db(guardrails={A: {tts.SEAT_REACH_KEY: False}})
        _seat((MATE, A))
        db.executions["e1"] = _row(A)
        answer = tts.turn_tier_answer(db, A, "e1")
        assert (answer["tier"], answer["kind"], answer["shell"]) == ("share", "person", False)
        assert answer["reason"] == "seat_reach_off" == tts.SEAT_REACH_OFF

    def test_a_shared_person_with_no_seat_gets_no_reason(self):
        db = _Db(guardrails={A: {tts.SEAT_REACH_KEY: False}})
        db.executions["e1"] = _row(A)
        assert "reason" not in tts.turn_tier_answer(db, A, "e1")

    def test_the_route_returns_it(self, monkeypatch):
        """Through the handler the hook and the runtime gate call."""
        import routers.agents as agents_router
        from services import heartbeat_service
        db = _Db(guardrails={A: {tts.SEAT_REACH_KEY: False}})
        _seat((MATE, A))
        db.executions["e1"] = _row(A)
        db.validate_mcp_api_key = lambda key, track_usage=False: {"scope": "agent", "agent_name": A}
        monkeypatch.setattr(agents_router, "db", db, raising=False)
        monkeypatch.setattr(heartbeat_service, "authorize_heartbeat", lambda res, agent: True)
        request = SimpleNamespace(headers={"Authorization": "Bearer k"})
        answer = asyncio.run(agents_router.agent_execution_turn_tier(A, "e1", request))
        assert answer["shell"] is False and answer["reason"] == "seat_reach_off"


# ---- a seat removed or the switch turned off during a running turn (G3) ------------------

class TestChangeDuringATurn:
    def test_the_next_answer_for_the_same_turn_refuses(self):
        """Nothing is cached: the hook asks before every command, and the
        answer follows the seat and the switch as they are then."""
        db = _Db()
        seats = _seat((MATE, A))
        db.executions["e1"] = _row(A)
        principal = SimpleNamespace(id=OWNER, mcp_scope="agent", agent_name=A, _acting_execution_id="e1")
        assert tts.turn_tier_answer(db, A, "e1")["shell"] is True

        seats.seated.clear()                                    # the seat is removed
        gone = tts.turn_tier_answer(db, A, "e1")
        assert gone["shell"] is False and "reason" not in gone

        seats.seated.add((MATE, A))
        db.guardrails[A] = {tts.SEAT_REACH_KEY: False}          # the owner turns it off
        off = tts.turn_tier_answer(db, A, "e1")
        assert off["shell"] is False and off["reason"] == "seat_reach_off"
        # A run it dispatches next still carries the person, never the owner.
        assert tts.turn_origin_user_id(db, principal) == MATE


# ---- the agent's key during a seated turn: fenced, by header and by ledger ---------------

def _key(run, agent=A, scope="agent"):
    """An agent-scoped key: it resolves to the owner carrying the owner's role."""
    return SimpleNamespace(
        id=OWNER, username="owner", role="user", mcp_scope=scope, agent_name=agent,
        connector_agent=None, portal_delegate=False, is_event_loopback=False,
        vouched_source_agent=None, _acting_execution_id=run,
    )


def _concrete(template):
    path = re.sub(r"\{(agent_name|name)\}", A, template)
    return re.sub(r"\{[^}]+\}", "x", path)


class _Req:
    def __init__(self, method, template):
        self.method = method
        self.scope = {"path": _concrete(template), "route": SimpleNamespace(path=template)}


@pytest.fixture
def world(monkeypatch):
    """`dep.db` answers from one `_Db`: MATE is seated on agent A, which is
    shared with them. `e-seat` is their turn, `e-owner` the owner's,
    `e-other` another shared person's."""
    db = _Db(shares={("mate", A), ("other", A)})
    for name in ("get_execution", "get_turn_attribution", "get_user_by_id", "get_user_by_email",
                 "get_user_by_username", "get_schedule", "get_guardrails_config",
                 "get_running_turn_attribution", "can_user_share_agent", "can_user_access_agent",
                 "get_agent_owner"):
        monkeypatch.setattr(dep.db, name, getattr(db, name))
    monkeypatch.setattr(dep, "agent_may_reach", lambda *a, **k: True)
    db.executions["e-seat"] = _row(A, rid="e-seat", trigger="chat")
    db.executions["e-owner"] = _row(A, rid="e-owner", uid=OWNER, trigger="chat")
    db.executions["e-other"] = _row(A, rid="e-other", uid=OTHER, trigger="chat")
    db.seats = _seat((MATE, A))
    return db


def _running(db, *ids):
    rows = [db.executions[i] for i in ids]
    db.running = [dict(vars(r) if isinstance(r, SimpleNamespace) else r) for r in rows]


_FENCED_TIERS = ("owner", "resource")
OWNER_ROWS = sorted(k for k, r in _TABLE.items()
                    if r["tier"] in _FENCED_TIERS and r["method"] != "WEBSOCKET" and not r.get("restricted_turn"))
STANDING_ROWS = sorted(k for k, r in _TABLE.items() if r.get("standing_work"))
OPEN_ROWS = sorted(k for k, r in _TABLE.items()
                   if (r["tier"] not in _FENCED_TIERS or r.get("restricted_turn")) and not r.get("standing_work")
                   and r["method"] != "WEBSOCKET")
UNNAMED = [("POST", "/api/agents"), ("POST", "/api/agents/deploy-local"), ("POST", "/api/systems/deploy"),
           ("POST", "/api/events"), ("PUT", "/api/event-subscriptions/{subscription_id}")]


class TestFence:
    def test_the_turn_under_test_is_a_seated_one(self, world):
        """The premise of every case below: this is not a share turn."""
        tier, kind, person = tts.turn_actor(dep.db, A, "e-seat")
        assert (tier, kind, person) == SEATED and tts.shell_allowed(dep.db, A, tier, kind) is True

    @pytest.mark.parametrize("key", STANDING_ROWS)
    def test_no_standing_work(self, world, key):
        """Gate item 1: a schedule the key creates is recorded as the owner's,
        so its runs would be the owner's own, outliving the seat."""
        row = _TABLE[key]
        _running(world, "e-seat")
        for run in ("e-seat", None, "manual", "e-owner"):       # by header, then by ledger
            with pytest.raises(dep.HTTPException) as exc:
                dep._enforce_standing_work_fence(_Req(row["method"], row["path"]), _key(run))
            assert exc.value.status_code == 403, (key, run)

    @pytest.mark.parametrize("key", OWNER_ROWS)
    def test_no_owner_tier_route(self, world, key):
        row = _TABLE[key]
        _running(world, "e-seat")
        for run in ("e-seat", None, "e-owner"):
            with pytest.raises(dep.HTTPException) as exc:
                dep._enforce_standing_work_fence(_Req(row["method"], row["path"]), _key(run))
            assert exc.value.status_code == 403, (key, run)

    @pytest.mark.parametrize("method,template", UNNAMED)
    def test_no_route_that_creates_agents_or_events(self, world, method, template):
        _running(world, "e-seat")
        with pytest.raises(dep.HTTPException):
            dep._enforce_standing_work_fence(_Req(method, template), _key("e-seat"))

    @pytest.mark.parametrize("key", OPEN_ROWS)
    def test_what_a_shared_person_may_use_stays_open(self, world, key):
        row = _TABLE[key]
        _running(world, "e-seat")
        dep._enforce_standing_work_fence(_Req(row["method"], row["path"]), _key("e-seat"))

    def test_with_only_the_owners_turn_running_nothing_is_fenced(self, world):
        _running(world, "e-owner")
        for key in (STANDING_ROWS[0], OWNER_ROWS[0]):
            row = _TABLE[key]
            dep._enforce_standing_work_fence(_Req(row["method"], row["path"]), _key("e-owner"))

    def test_an_owner_check_inside_a_handler_refuses_it(self, world):
        """Gate item 3: `assert_agent_owner` (a force-reset pull)."""
        _running(world, "e-seat")
        for run in ("e-seat", None, "e-owner"):
            with pytest.raises(dep.HTTPException) as exc:
                dep.assert_agent_owner(_key(run), A)
            assert exc.value.status_code == 403
        _running(world, "e-owner")
        dep.assert_agent_owner(_key("e-owner"), A)

    def test_the_files_surface_rates_the_key_as_the_person(self, world):
        """Gate item 3: an `instructions.manage` grant must not rewrite the
        agent's instructions on a seated person's behalf."""
        from services import file_path_policy as policy
        from services.agent_service import files
        _running(world, "e-seat")
        for run in ("e-seat", None, "e-owner"):
            assert files._caller_tier(_key(run), A) == policy.SHARE
        _running(world, "e-owner")
        assert files._caller_tier(_key("e-owner"), A) == policy.KEY

    def test_the_refusal_says_whose_turn_it_is(self, world):
        """True for a seated person too: they are a person the agent is shared with."""
        _running(world, "e-seat")
        # A standing-work refusal is coded (abilityai/trinity-enterprise#1624).
        assert dep._turn_refusal_detail(_key("e-seat"), "standing_work") == {
            "code": dep.STANDING_WORK_REFUSED_CODE, "message": dep.STANDING_WORK_REFUSED}
        assert dep._turn_refusal_detail(_key("e-seat"), "owner_tier") == dep.OWNER_TIER_TURN_REFUSED
        for run in (None, "e-owner"):
            assert dep._turn_refusal_detail(_key(run), "standing_work") == {
                "code": dep.STANDING_WORK_TURN_RUNNING_CODE,
                "message": dep.STANDING_WORK_REFUSED_RUNNING_TURN}
            assert (dep._turn_refusal_detail(_key(run), "owner_tier")
                    == dep.OWNER_TIER_TURN_REFUSED_RUNNING_TURN)

    def test_through_the_auth_entry_point(self, world, monkeypatch):
        """The real `get_current_user` for the agent's own key."""
        monkeypatch.setattr(dep.db, "validate_mcp_api_key", lambda token: {
            "key_id": "k-agent", "key_name": "agent key", "user_id": "owner",
            "user_email": "owner@example.com", "agent_name": A, "scope": "agent"})
        _running(world, "e-seat")
        template = "/api/agents/{name}/schedules"
        for headers in ({}, {"X-Trinity-Execution-Id": "e-seat"}, {"X-Trinity-Execution-Id": "e-owner"}):
            request = SimpleNamespace(method="POST", headers=headers,
                                      scope={"path": _concrete(template), "route": SimpleNamespace(path=template)})
            with pytest.raises(dep.HTTPException) as exc:
                asyncio.run(dep.get_current_user(request=request, token="trinity_mcp_x"))
            assert exc.value.status_code == 403


# ---- the agent's key during a seated turn: reads narrowed to the person (Gate item 2) -----

class TestReads:
    @pytest.mark.parametrize("run", ["e-seat", None, "", "manual", "e-owner"])
    def test_whatever_header_it_sends_the_key_reads_as_the_person(self, world, run):
        """Its own header, no header, `manual`, the owner turn's header."""
        _running(world, "e-seat", "e-owner")
        principal = _key(run)
        assert dep.acting_turn_user_id(principal) == MATE
        assert dep.viewer_row_scope(principal, A) == MATE
        assert dep.agent_viewer_tier(principal, A) == dep.VIEWER_SHARE
        assert helpers.viewer_own_rows(principal) == (MATE, [])

    def test_its_own_header_is_marked_as_the_persons_turn(self, world):
        """Decided from the turn the header names, not only from the ledger:
        the marker says `turn_person`, as for a shared person's turn."""
        from models import TaskExecutionStatus
        world.executions["e-seat"] = SimpleNamespace(
            **dict(world.executions["e-seat"], status=TaskExecutionStatus.RUNNING))
        _running(world, "e-seat")
        assert dep._acting_turn_narrowing(_key("e-seat")) == (MATE, tts.READ_NARROWED_TURN_PERSON)
        assert dep._acting_turn_narrowing(_key(None)) == (MATE, tts.READ_NARROWED_RUNNING_TURN)

    def test_a_wake_of_the_seated_turn_reads_as_the_person(self, world):
        world.executions["e-wake"] = _row(A, rid="e-wake", uid=None, trigger="caller_wake",
                                          continues="e-seat")
        _running(world, "e-wake")
        assert tts.turn_actor(dep.db, A, "e-wake") == SEATED
        assert dep.acting_turn_user_id(_key("e-wake")) == MATE

    @pytest.mark.parametrize("run", ["e-seat", None, "e-owner", "e-other"])
    def test_two_peoples_turns_at_once_read_nothing(self, world, run):
        _running(world, "e-seat", "e-other")
        assert dep.viewer_row_scope(_key(run), A) == dep.NO_ROWS_USER_ID

    def test_with_only_the_owners_turn_running_the_view_is_full(self, world):
        _running(world, "e-owner")
        assert dep.acting_turn_user_id(_key("e-owner")) is None
        assert dep.agent_viewer_tier(_key("e-owner"), A) == dep.VIEWER_KEY

    def test_the_turn_reads_by_id_its_own_row_and_the_runs_it_started(self, world):
        """#4173, for a seated turn: the reach names the turn and its link."""
        _running(world, "e-seat")
        principal = _key("e-seat")
        reach = dep.acting_turn_reach(principal, dep.viewer_row_scope(principal, A))
        assert reach is not None and (reach.agent, reach.turn, reach.link) == (A, "e-seat", "e-seat")
        own = SimpleNamespace(id="e-seat", agent_name=A, continues_execution_id=None,
                              source_agent_name=None, execution_log=None)
        started = SimpleNamespace(id="e-child", agent_name=B, continues_execution_id="e-seat",
                                  source_agent_name=A, execution_log=None)
        someone_elses = SimpleNamespace(id="e-other", agent_name=A, continues_execution_id=None,
                                        source_agent_name=None, execution_log=None)
        assert dep.row_is_acting_turns(reach, own) and dep.row_is_acting_turns(reach, started)
        assert not dep.row_is_acting_turns(reach, someone_elses)

    def test_a_wake_of_the_seated_turn_reads_by_id_what_that_turn_started(self, world):
        """The wake's link is the turn it continues. That turn is rated where
        the reach is built, and a seated one is held to its person there."""
        world.executions["e-wake"] = _row(A, rid="e-wake", uid=None, trigger="caller_wake",
                                          continues="e-seat")
        _running(world, "e-wake")
        principal = _key("e-wake")
        reach = dep.acting_turn_reach(principal, dep.viewer_row_scope(principal, A))
        assert reach is not None
        assert (reach.turn, reach.link, reach.person) == ("e-wake", "e-seat", MATE)

    def test_a_later_turn_reads_the_result_of_a_run_dispatched_for_the_person(self, world):
        """#4818, for a seated person's own conversation."""
        _running(world, "e-seat")
        principal = _key("e-seat")
        reach = dep.acting_turn_reach(principal, dep.viewer_row_scope(principal, A))
        assert reach.person == MATE
        earlier = SimpleNamespace(id="e-old", agent_name=B, source_agent_name=A, source_user_id=MATE)
        for_another = SimpleNamespace(id="e-x", agent_name=B, source_agent_name=A, source_user_id=OTHER)
        assert dep.row_is_persons_earlier_run(reach, earlier)
        assert not dep.row_is_persons_earlier_run(reach, for_another)

    def test_the_owners_turn_id_opens_nothing_while_a_seated_turn_runs(self, world):
        _running(world, "e-seat", "e-owner")
        principal = _key("e-owner")
        assert dep.acting_turn_reach(principal, dep.viewer_row_scope(principal, A)) is None


# ---- schedule reads rate a seated creator as the run does --------------------------------

class TestScheduleReads:
    def test_the_memoised_lookups_agree_with_the_database(self):
        """Schedule reads, the enable check and the restricted-runs alert rate
        through `RunTierLookups`. It must answer what the run itself gets."""
        db = _Db()
        _seat((MATE, A))
        schedule = SimpleNamespace(id="s1", name="weekly", agent_name=A, owner_id=MATE)
        direct = tts.schedule_run_tier(db, A, schedule)
        through = tts.schedule_run_tier(tts.RunTierLookups(db), A, schedule)
        assert (direct.tier, direct.kind) == (through.tier, through.kind) == (tts.OWNER, tts.SEAT)
        assert tts.schedule_read_fields(tts.RunTierLookups(db), A, schedule,
                                        show_creator=False, viewer_id=MATE)["runs_as"] == "owner"

    def test_a_list_asks_about_each_creator_once(self):
        db = _Db()
        seats = _seat((MATE, A))
        lookups = tts.RunTierLookups(db)
        for sid in ("s1", "s2", "s3"):
            tts.schedule_run_tier(lookups, A, SimpleNamespace(id=sid, agent_name=A, owner_id=MATE))
        assert seats.calls == [(MATE, A)]
        assert db.calls["get_guardrails_config"] == 1 and db.calls["can_user_access_agent"] == 1

    def test_the_lookups_follow_the_switch_and_the_access_rule(self):
        schedule = SimpleNamespace(id="s1", agent_name=A, owner_id=MATE)
        for db in (_Db(guardrails={A: {tts.SEAT_REACH_KEY: False}}), _Db(shares=set())):
            _seat((MATE, A))
            assert tts.schedule_run_tier(tts.RunTierLookups(db), A, schedule).tier == tts.SHARE

    def test_a_seated_creators_schedule_may_be_switched_on_on_any_runtime(self, monkeypatch):
        """The enable check refuses a shared-person rating on a runtime that
        cannot hold a run to that access. A seated creator's run is not one."""
        from routers import schedules as schedules_router
        from services import docker_utils

        async def gemini(name):
            return "gemini-cli"
        monkeypatch.setattr(docker_utils, "agent_runtime_async", gemini)
        schedule = SimpleNamespace(id="s1", name="weekly", agent_name=A, owner_id=MATE)
        _seat((MATE, A))
        on = SimpleNamespace(lookups=tts.RunTierLookups(_Db()))
        asyncio.run(schedules_router._refuse_if_it_could_never_run(A, schedule, on))
        off = SimpleNamespace(
            lookups=tts.RunTierLookups(_Db(guardrails={A: {tts.SEAT_REACH_KEY: False}})))
        with pytest.raises(schedules_router.HTTPException) as exc:
            asyncio.run(schedules_router._refuse_if_it_could_never_run(A, schedule, off))
        assert exc.value.status_code == 409

    def test_no_restricted_runs_alert_for_a_seated_creator(self, monkeypatch):
        """The alert tells the owner a schedule runs without the shell. A
        seated creator's does not, until the owner turns the switch off."""
        from services import schedule_tier_alerts as alerts
        schedule = SimpleNamespace(id="s1", name="weekly", agent_name=A, owner_id=MATE, enabled=True)
        seen = []
        monkeypatch.setattr(alerts.platform_alerts, "clear", lambda *a, **k: seen.append("clear"))
        monkeypatch.setattr(alerts.platform_alerts, "observe",
                            lambda *a, **k: seen.append("observe") or "observed")
        _seat((MATE, A))
        for guardrails, expected in (({}, ["clear"]),
                                     ({A: {tts.SEAT_REACH_KEY: False}}, ["clear", "observe"])):
            db = _Db(guardrails=guardrails)
            db.list_agent_schedules = lambda agent: [schedule]
            monkeypatch.setattr(alerts, "db", db)
            alerts.sync(A, MATE)
            assert seen == expected

    def test_a_key_cannot_run_a_seated_creators_schedule_now(self, monkeypatch):
        """A manual run carries its caller, so a key's run-now would run the
        seated person's prompt as the owner's own turn."""
        from routers import schedules as schedules_router
        db = _Db()
        monkeypatch.setattr(schedules_router, "db", db)
        _seat((MATE, A))
        theirs = SimpleNamespace(id="s1", agent_name=A, owner_id=MATE)
        owners = SimpleNamespace(id="s2", agent_name=A, owner_id=OWNER)
        with pytest.raises(schedules_router.HTTPException) as exc:
            schedules_router._refuse_key_run_of_a_shared_persons_schedule(A, theirs, _key(None))
        assert exc.value.status_code == 409
        assert exc.value.detail["code"] == "schedule_runs_as_seated_person"
        assert "take" not in exc.value.detail["message"]         # take-over refuses this schedule
        schedules_router._refuse_key_run_of_a_shared_persons_schedule(A, owners, _key(None))
        person = SimpleNamespace(id=OWNER, username="owner", role="user", mcp_scope=None,
                                 agent_name=None, connector_agent=None, vouched_source_agent=None)
        schedules_router._refuse_key_run_of_a_shared_persons_schedule(A, theirs, person)


# ---- an approval raised in a seated turn keeps today's rule ------------------------------

class TestApprovals:
    def test_the_owners_yes_still_runs_as_the_approvers_own_turn(self):
        """The answer wake of a seated turn has the shell but not the owner's
        routes, so an approved "create a schedule" would meet the fence."""
        from services import approver_run_service as approver
        db = _Db()
        row = {"agent_name": A}
        assert approver._wake_has_shell(db, row, _row(A, uid=OWNER), None) is True
        assert approver._wake_has_shell(db, row, _row(A), None) is False     # shared, as today
        _seat((MATE, A))
        assert tts.turn_actor(db, A, execution=_row(A)) == SEATED
        assert approver._wake_has_shell(db, row, _row(A), None) is False     # seated: unchanged

    def test_a_gated_request_of_a_seated_person_keeps_the_lift(self, monkeypatch):
        from services import skill_gate_service as gate
        db = _Db()
        monkeypatch.setattr(gate, "db", db)
        record = {"request_id": "r1", "agent_name": A, "request_text": "run the close",
                  "dispatch": {"source_user_id": MATE, "triggered_by": "chat"}}
        assert gate._replays_without_shell(record) is True                    # shared, as today
        _seat((MATE, A))
        assert gate._replays_without_shell(record) is True                    # seated: unchanged
        owners = dict(record, dispatch={"source_user_id": OWNER, "triggered_by": "chat"})
        assert gate._replays_without_shell(owners) is False


# ---- the owner's switch is a guardrail beside `visitor_shell` ---------------------------

class TestGuardrailSetting:
    def test_the_switch_is_accepted_as_a_boolean(self):
        from routers.agent_config import _validate_guardrails_payload
        assert _validate_guardrails_payload({"primary_reach": False})["primary_reach"] is False
        assert _validate_guardrails_payload({"primary_reach": True})["primary_reach"] is True

    @pytest.mark.parametrize("value", ["false", 0, None, [], {}])
    def test_anything_else_is_a_named_400(self, value):
        from fastapi import HTTPException
        from routers.agent_config import _validate_guardrails_payload
        with pytest.raises(HTTPException) as exc:
            _validate_guardrails_payload({"primary_reach": value})
        assert exc.value.status_code == 400 and "primary_reach" in exc.value.detail

    def test_flipping_it_does_not_recreate_the_container(self, monkeypatch):
        """Read live on every turn, like `visitor_shell`."""
        container = SimpleNamespace(attrs={"Config": {"Env": ["AGENT_GUARDRAILS="]}})
        monkeypatch.setattr(helpers.db, "get_guardrails_config",
                            lambda agent: {"primary_reach": False, "visitor_shell": False})
        assert helpers.check_guardrails_env_matches(container, A) is True

    @pytest.mark.parametrize("profile", [None, {"profile": "custom"}])
    def test_a_save_that_leaves_it_out_keeps_what_is_stored(self, profile):
        """The save replaces the object, and absent means on: an unrelated
        save must not turn reach back on."""
        from services import tool_access_profiles as tap
        stored = {"primary_reach": False, "max_turns_chat": 10}
        if profile is not None:
            stored["tool_access"] = profile
        merged = tap.merge_guardrails_put(stored, {"max_turns_chat": 20})
        assert merged["primary_reach"] is False and merged["max_turns_chat"] == 20
        assert tap.merge_guardrails_put(stored, {"primary_reach": True})["primary_reach"] is True
        # Not a boolean reads as no reach; a save that leaves it out keeps it.
        assert tap.merge_guardrails_put({"primary_reach": "no"}, {})["primary_reach"] == "no"
        assert "primary_reach" not in tap.merge_guardrails_put({"max_turns_chat": 10}, {})

    @pytest.fixture
    def put(self, monkeypatch):
        from routers import agent_config
        from services.agent_service import tool_access
        stored, writes = {}, []
        monkeypatch.setattr(agent_config, "assert_agent_owner", lambda *a, **k: None)
        monkeypatch.setattr(agent_config, "get_agent_container", lambda name: object())
        # The real save path below the route: the row it reads is the row its
        # compare-and-set write replaces.
        monkeypatch.setattr(tool_access.db, "get_tool_access_row", lambda agent: {
            "guardrails": dict(stored), "guardrails_raw": json.dumps(stored), "read_only": False})
        monkeypatch.setattr(tool_access.db, "write_tool_access_row",
                            lambda agent, **kw: writes.append(kw["guardrails"]) or True)

        def call(body, scope):
            who = SimpleNamespace(id=OWNER, username="owner", role="user", mcp_scope=scope,
                                  agent_name=None, connector_agent=None, vouched_source_agent=None)
            return asyncio.run(agent_config.set_agent_guardrails(A, body, who))
        return SimpleNamespace(call=call, stored=stored, writes=writes)

    def test_changing_it_takes_a_signed_in_session(self, put):
        """Session only, never a key: a user key can sit in the agent's
        environment, which a turn with the shell can read."""
        from fastapi import HTTPException
        put.call({"primary_reach": False}, None)                               # a session
        for scope in ("user", "agent", "system", "something-new"):
            with pytest.raises(HTTPException) as exc:
                put.call({"primary_reach": False}, scope)
            assert exc.value.status_code == 403, scope
        assert put.writes == [{"primary_reach": False}]                        # the session's save only
        put.stored["primary_reach"] = False
        with pytest.raises(HTTPException):
            put.call({"primary_reach": True}, "user")                          # back on, by a key
        assert len(put.writes) == 1

    def test_the_row_compared_is_the_row_the_save_replaces(self, put, monkeypatch):
        """No second read to race: a key that keeps sending "on" is judged
        against the row its save would replace, so it cannot slip a save in
        between an older read and the owner turning the switch off."""
        from fastapi import HTTPException
        from routers import agent_config
        monkeypatch.setattr(agent_config.db, "get_guardrails_config", lambda agent, **k: {})  # an older read: on
        put.stored["primary_reach"] = False                                                   # the row now: off
        with pytest.raises(HTTPException) as exc:
            put.call({"primary_reach": True}, "user")
        assert exc.value.status_code == 403 and put.writes == []

    def test_a_stored_value_that_is_not_a_boolean_takes_a_session_to_set(self, put):
        from fastapi import HTTPException
        put.stored["primary_reach"] = "no"
        with pytest.raises(HTTPException):
            put.call({"primary_reach": True}, "user")
        put.call({"primary_reach": True}, None)
        assert put.writes == [{"primary_reach": True}]

    def test_a_key_may_still_save_everything_else(self, put):
        put.call({"max_turns_chat": 20}, "user")                               # leaves it out
        put.call({"max_turns_chat": 20, "primary_reach": True}, "user")        # echoes the default
        put.stored["primary_reach"] = False
        put.call({"max_turns_chat": 20, "primary_reach": False}, "user")       # echoes what is stored
        put.call({"max_turns_chat": 30}, "user")                               # leaves it out: kept
        assert [w.get("primary_reach") for w in put.writes] == [None, True, False, False]


# ---- a wake with no link keeps today's rule -----------------------------------------------

def test_a_linkless_wake_carries_a_person_only_when_it_reads_at_the_full_view(monkeypatch):
    """`caller_wake_service._standing_person` carries the callee row's person so
    the wake can read the result it was woken for, which only a full view
    gives. A seated turn's reads are narrowed, so it carries nobody, as today."""
    import database
    from services import caller_wake_service
    db = _Db()
    monkeypatch.setattr(database, "db", db)
    theirs, owners = SimpleNamespace(source_user_id=MATE), SimpleNamespace(source_user_id=OWNER)
    assert caller_wake_service._standing_person(A, theirs) is None
    _seat((MATE, A))
    assert tts.turn_actor(db, A, execution=_row(A)) == SEATED
    assert caller_wake_service._standing_person(A, theirs) is None
    assert caller_wake_service._standing_person(A, owners) == OWNER
