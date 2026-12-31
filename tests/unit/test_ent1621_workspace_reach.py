"""A seated person sees, in the Workspace, what their seat gives them on an
agent (abilityai/trinity-enterprise#1621).

An optional module may seat a person on an agent; while the owner's switch is
on, their turn is rated `(owner, seat, them)` and the agent works in full for
them. Nothing told the person so. The agent page now carries `works_in_full`:

- `True`  while their own turn here would be rated seated;
- `False` while they are seated and held at share tier only because the
  owner's switch is off;
- `None`  for everyone else, and whenever it cannot be read. `None` renders
  nothing, so a fault shows no claim rather than a wrong one.

The answer comes from the turn-tier rating itself
(`turn_tier_service.seat_reach_view`), so the page cannot say one thing while
the turn does another. A Workspace session is rated by its email, as its turn is.

Beside `works_in_full: False` the page carries `turn_runs`: does this agent take
the person's messages at all? A turn without the shell is refused before the CLI
starts on Gemini CLI, Codex and OpenCode, and on Claude Code while it skips the
hooks. `None` when that cannot be read, and whenever the switch is not what
holds the person back.
"""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from services import turn_tier_service as tts

pytestmark = pytest.mark.unit

A, SYSTEM_AGENT = "agent-a", "trinity-system"
OWNER, MATE, ADMIN, MEMBER, NO_REACH, SHARED, GONE = 1, 9, 3, 4, 5, 6, 8
USERS = {
    OWNER: {"id": OWNER, "username": "owner", "role": "user", "email": "owner@example.com"},
    MATE: {"id": MATE, "username": "mate", "role": "user", "email": "mate@example.com"},
    ADMIN: {"id": ADMIN, "username": "admin", "role": "admin", "email": "admin@example.com"},
    MEMBER: {"id": MEMBER, "username": "member", "role": "user", "email": "member@example.com"},
    NO_REACH: {"id": NO_REACH, "username": "noreach", "role": "user", "email": "noreach@example.com"},
    SHARED: {"id": SHARED, "username": "shared", "role": "user", "email": "shared@example.com"},
    GONE: {"id": GONE, "username": "gone", "role": "user", "email": "gone@example.com"},
}
BY_EMAIL = {u["email"]: u for u in USERS.values()}
BY_NAME = {u["username"]: u for u in USERS.values()}


class _Db:
    """What the rating reads: users, one owner per agent, shares, the guardrails."""

    def __init__(self, *, guardrails=None, suspended=(), shares=None):
        self.owners = {A: OWNER, SYSTEM_AGENT: OWNER}
        self.shares = shares if shares is not None else {
            (name, agent) for name in ("mate", "member", "noreach", "shared", "gone")
            for agent in (A, SYSTEM_AGENT)}
        self.guardrails = guardrails if guardrails is not None else {}
        self.suspended = set(suspended)

    def get_user_by_id(self, uid):
        user = USERS.get(int(uid))
        if user is None:
            return None
        return dict(user, suspended_at="2026-12-01T00:00:00Z" if user["id"] in self.suspended else None)

    def get_user_by_email(self, email):
        return BY_EMAIL.get(email)

    def get_guardrails_config(self, agent, strict=False):
        value = self.guardrails.get(agent, {})
        if isinstance(value, Exception):
            raise value
        return value

    def is_system_agent(self, agent):
        return agent == SYSTEM_AGENT

    def can_user_share_agent(self, username, agent):
        user = BY_NAME.get(username)
        return bool(user) and (user["role"] == "admin" or self.owners.get(agent) == user["id"])

    def can_user_access_agent(self, username, agent):
        return self.can_user_share_agent(username, agent) or (username, agent) in self.shares


# Who the optional module seats with reach: the owner and the admin too, so the
# test proves that their own standing wins over a seat they also hold.
SEATED_WITH_REACH = {(uid, agent) for uid in (OWNER, ADMIN, MATE, MEMBER, GONE) for agent in (A, SYSTEM_AGENT)}
OFF = {A: {tts.SEAT_REACH_KEY: False}}


@pytest.fixture(autouse=True)
def providers():
    """The seat provider (NO_REACH holds a seat that gives no reach, so it is not
    here) and a member provider that rates MEMBER the owner of agent A."""
    tts.clear_person_tier_providers()
    tts.register_seat_reach_provider(lambda _db, uid, agent: (uid, agent) in SEATED_WITH_REACH)
    tts.register_person_tier_provider(lambda _db, uid, agent: (uid, agent) == (MEMBER, A))
    yield
    tts.clear_person_tier_providers()


# ---- the rule ------------------------------------------------------------------------------

class TestSeatReachView:
    def test_a_seated_person_with_the_switch_on_sees_it_works_in_full(self):
        assert tts.seat_reach_view(_Db(), A, MATE) is True

    def test_it_is_the_turns_own_rating(self):
        """The same person, the same agent: the view says what `_person_tier` rates."""
        db = _Db()
        assert tts._person_tier(db, MATE, A) == (tts.OWNER, tts.SEAT, MATE)
        assert tts.seat_reach_view(db, A, MATE) is True

    def test_with_the_switch_off_they_see_it_is_off(self):
        assert tts.seat_reach_view(_Db(guardrails=OFF), A, MATE) is False

    @pytest.mark.parametrize("stored", [{tts.SEAT_REACH_KEY: "yes"}, ["not", "an", "object"],
                                        RuntimeError("unreadable")])
    def test_a_switch_that_cannot_be_read_shows_nothing(self, stored):
        """No reach for the turn, and nobody turned anything off: no claim either way."""
        assert tts.seat_reach_view(_Db(guardrails={A: stored}), A, MATE) is None

    @pytest.mark.parametrize("who", [OWNER, ADMIN])
    @pytest.mark.parametrize("guardrails", [None, OFF])
    def test_the_owner_and_an_admin_see_nothing_even_when_also_seated(self, who, guardrails):
        assert tts.seat_reach_view(_Db(guardrails=guardrails), A, who) is None

    @pytest.mark.parametrize("guardrails", [None, OFF])
    def test_a_member_the_provider_rates_owner_sees_nothing(self, guardrails):
        """Their own agent is theirs in full whatever the seat switch says; telling
        them it is off would be false."""
        assert tts.seat_reach_view(_Db(guardrails=guardrails), A, MEMBER) is None

    @pytest.mark.parametrize("guardrails", [None, OFF])
    def test_a_seat_that_gives_no_reach_and_a_share_without_a_seat_see_nothing(self, guardrails):
        db = _Db(guardrails=guardrails)
        assert tts.seat_reach_view(db, A, NO_REACH) is None
        assert tts.seat_reach_view(db, A, SHARED) is None

    @pytest.mark.parametrize("guardrails", [None, OFF])
    def test_a_seat_without_access_or_on_a_suspended_account_shows_nothing(self, guardrails):
        unshared = _Db(guardrails=guardrails, shares=set())
        assert tts.seat_reach_view(unshared, A, MATE) is None
        assert tts.seat_reach_view(_Db(guardrails=guardrails, suspended={GONE}), A, GONE) is None

    def test_a_seat_on_the_system_agent_shows_nothing(self):
        assert tts.seat_reach_view(_Db(), SYSTEM_AGENT, MATE) is None
        assert tts.seat_reach_view(_Db(guardrails={SYSTEM_AGENT: {tts.SEAT_REACH_KEY: False}}),
                                   SYSTEM_AGENT, MATE) is None

    def test_without_a_seat_provider_nothing_is_shown(self):
        tts.clear_person_tier_providers()
        assert tts.seat_reach_view(_Db(), A, MATE) is None
        assert tts.seat_reach_view(_Db(guardrails=OFF), A, MATE) is None

    def test_a_provider_that_raises_shows_nothing(self):
        def boom(*_a):
            raise RuntimeError("down")
        tts.register_seat_reach_provider(boom)
        assert tts.seat_reach_view(_Db(), A, MATE) is None

    @pytest.mark.parametrize("person", [None, "", "x", 404])
    def test_no_person_or_an_unknown_one_shows_nothing(self, person):
        assert tts.seat_reach_view(_Db(), A, person) is None

    def test_a_database_that_raises_shows_nothing_and_never_raises(self):
        class _Broken(_Db):
            def get_user_by_id(self, uid):
                raise RuntimeError("db down")
        assert tts.seat_reach_view(_Broken(), A, MATE) is None


# ---- does the turn run at all? -------------------------------------------------------------

def _agent(monkeypatch, *, runtime="claude-code", container=True, health=None):
    """The agent's container label and its `/health`, the two things read outside
    the database. `health` is the body, or an exception; default: hooks run."""
    from services import docker_service, managed_hooks_check_service as hooks
    labels = {} if runtime is None else {"trinity.agent-runtime": runtime}
    monkeypatch.setattr(docker_service, "get_agent_container",
                        lambda name: SimpleNamespace(labels=labels) if container else None)
    asked = []

    async def get_health(name):
        asked.append(name)
        if isinstance(health, Exception):
            raise health
        body = {"guardrails_registration": "ok"} if health is None else health
        return SimpleNamespace(status_code=200, json=lambda: body)
    monkeypatch.setattr(hooks, "_get_health", get_health)
    return asked


class TestTurnRuns:
    def _runs(self, monkeypatch, *, works_in_full=False, db=None, **agent):
        from client_portal import agent_page
        monkeypatch.setattr(agent_page, "db", db or _Db(guardrails=OFF))
        self.asked = _agent(monkeypatch, **agent)
        return asyncio.run(agent_page.turn_runs(A, works_in_full))

    @pytest.mark.parametrize("runtime", ["claude-code", "claude", "Claude-Code", "", None])
    def test_claude_code_with_its_hooks_runs_it(self, monkeypatch, runtime):
        assert self._runs(monkeypatch, runtime=runtime) is True

    @pytest.mark.parametrize("runtime", ["gemini-cli", "gemini", "codex", "Codex", "opencode"])
    def test_a_runtime_without_the_hooks_refuses_it(self, monkeypatch, runtime):
        assert self._runs(monkeypatch, runtime=runtime) is False
        assert self.asked == []

    @pytest.mark.parametrize("runtime,runs", [("claude-code", True), ("gemini-cli", False)])
    def test_commands_for_everyone_and_the_visitor_switch_change_nothing(self, monkeypatch, runtime, runs):
        stored = {tts.SEAT_REACH_KEY: False, tts.VISITOR_SHELL_KEY: True,
                  "allowed_commands": [{"program": "tools/search.sh"}]}
        assert self._runs(monkeypatch, runtime=runtime, db=_Db(guardrails={A: stored})) is runs

    def test_claude_code_that_skips_the_hooks_refuses_it(self, monkeypatch):
        assert self._runs(monkeypatch, health={"guardrails_registration": "skipped"}) is False

    def test_an_image_from_before_the_hooks_check_runs_it(self, monkeypatch):
        assert self._runs(monkeypatch, health={"status": "healthy"}) is True

    @pytest.mark.parametrize("agent", [
        {"container": False}, {"runtime": "something-new"}, {"health": RuntimeError("stopped")},
        {"health": {"guardrails_registration": "missing"}}, {"health": {"guardrails_registration": 1}},
    ])
    def test_what_cannot_be_read_is_none(self, monkeypatch, agent):
        assert self._runs(monkeypatch, **agent) is None

    @pytest.mark.parametrize("works_in_full", [True, None])
    def test_it_is_said_only_beside_a_switch_that_is_off(self, monkeypatch, works_in_full):
        assert self._runs(monkeypatch, runtime="codex", works_in_full=works_in_full) is None

    def test_it_asks_the_rule_the_turn_is_held_to(self, monkeypatch):
        """`shell_allowed` is what the turn-tier answer tells the runtime."""
        monkeypatch.setattr(tts, "shell_allowed", lambda *_a: True)
        assert self._runs(monkeypatch, runtime="codex") is True

    def test_a_reader_that_raises_is_none(self, monkeypatch):
        def boom(*_a):
            raise RuntimeError("down")
        monkeypatch.setattr(tts, "shell_allowed", boom)
        assert self._runs(monkeypatch) is None


# ---- the page ------------------------------------------------------------------------------

@pytest.fixture()
def page_module(monkeypatch):
    """`client_portal.agent_page` with its database replaced and its other reads
    made trivial, so the page is built for real around `works_in_full`."""
    from client_portal import agent_page
    db = _Db()
    monkeypatch.setattr(agent_page, "db", db)
    monkeypatch.setattr(agent_page, "_health", lambda *a, **k: {"status": "unknown"})
    monkeypatch.setattr(agent_page, "_stats", lambda *a, **k: {"window": "7d", "window_hours": 168,
                                                               "total_executions": 0, "timeline": []})
    monkeypatch.setattr(agent_page, "_recent_work", lambda *a, **k: [])
    monkeypatch.setattr(agent_page, "_last_active", lambda *a, **k: None)
    monkeypatch.setattr(agent_page, "_rating_tally", lambda *a, **k: {"up": 0, "down": 0, "total": 0,
                                                                      "unavailable": False})
    return SimpleNamespace(build_page=agent_page.build_page, test_db=db)


class TestThePage:
    def test_a_signed_in_seated_person_reads_true(self, page_module):
        page = page_module.build_page("mate@example.com", A, None, is_platform=True, is_person=True,
                                      user_id=MATE)
        assert page["works_in_full"] is True

    def test_with_the_switch_off_they_read_false(self, page_module):
        page_module.test_db.guardrails = dict(OFF)
        page = page_module.build_page("mate@example.com", A, None, is_platform=True, is_person=True,
                                      user_id=MATE)
        assert page["works_in_full"] is False

    @pytest.mark.parametrize("who", [OWNER, ADMIN, NO_REACH, SHARED, 404, None])
    def test_anyone_else_signed_in_reads_none(self, page_module, who):
        page = page_module.build_page("mate@example.com", A, None, is_platform=True, is_person=True,
                                      user_id=who)
        assert page["works_in_full"] is None

    def test_a_signed_in_person_is_the_account_the_route_holds(self, page_module):
        """No second lookup by email, so the page and the route cannot name two accounts."""
        def no_lookup(_email):
            raise AssertionError("looked the signed-in person up again")
        page_module.test_db.get_user_by_email = no_lookup
        page = page_module.build_page("shared@example.com", A, None, is_platform=True, is_person=True,
                                      user_id=MATE)
        assert page["works_in_full"] is True

    @pytest.mark.parametrize("email,expected", [(" Mate@Example.com ", True), ("nobody@example.com", None),
                                                ("", None), (None, None)])
    def test_a_workspace_session_address_is_matched_as_the_account_stores_it(self, page_module, email,
                                                                             expected):
        page = page_module.build_page(email, A, None, is_platform=False, is_person=True)
        assert page["works_in_full"] is expected

    def test_a_workspace_session_is_rated_by_its_email_as_its_turn_is(self, page_module):
        """A session a delegate key minted, say: its turn is rated by the email's account."""
        def read(email):
            return page_module.build_page(email, A, None, is_platform=False, is_person=True)["works_in_full"]
        def turn(email):
            row = {"source_channel": "portal", "source_user_email": email, "triggered_by": "public"}
            return tts._rate(page_module.test_db, A, row, 0)
        assert turn("mate@example.com") == (tts.OWNER, tts.SEAT, MATE)
        assert read("mate@example.com") is True
        page_module.test_db.guardrails = dict(OFF)
        assert turn("mate@example.com") == (tts.SHARE, tts.PERSON, MATE)
        assert read("mate@example.com") is False
        for email in ("client@example.com", "shared@example.com", "owner@example.com"):
            assert read(email) is None

    @pytest.mark.parametrize("is_platform,is_person", [(False, False), (True, False)])
    def test_a_principal_that_is_not_a_person_reads_none(self, page_module, is_platform, is_person):
        """A system key is no person."""
        page = page_module.build_page("mate@example.com", A, None, is_platform=is_platform,
                                      is_person=is_person, user_id=MATE)
        assert page["works_in_full"] is None

    def test_a_caller_that_does_not_say_reads_none(self, page_module):
        """The safe default: a call site that forgot the principal shows nothing."""
        assert page_module.build_page("mate@example.com", A, None)["works_in_full"] is None

    def test_the_response_model_keeps_it(self, page_module):
        from client_portal.models import PortalAgentPage
        page = page_module.build_page("mate@example.com", A, None, is_platform=True, is_person=True,
                                      user_id=MATE)
        assert PortalAgentPage(**page).model_dump()["works_in_full"] is True
        page_module.test_db.guardrails = dict(OFF)
        page = page_module.build_page("mate@example.com", A, None, is_platform=True, is_person=True,
                                      user_id=MATE)
        assert PortalAgentPage(**page).model_dump()["works_in_full"] is False
        assert PortalAgentPage(**dict(page, works_in_full=None)).model_dump()["works_in_full"] is None


class TestTheRoute:
    """Through `GET /api/client-portal/agents/{name}/page`'s own handler."""

    def _call(self, page_module, monkeypatch, principal, runtime="claude-code"):
        from client_portal import router, service
        _agent(monkeypatch, runtime=runtime)
        monkeypatch.setattr(router, "_require_roster", lambda *a, **k: None)

        async def card(*_a, **_k):
            return None
        monkeypatch.setattr(service, "get_agent_card", card)
        return asyncio.run(router.portal_agent_page(A, "7d", principal))

    def test_a_signed_in_person_gets_their_answer(self, page_module, monkeypatch):
        from client_portal.portal_auth import PortalPrincipal
        page = self._call(page_module, monkeypatch,
                          PortalPrincipal(email="mate@example.com", is_platform=True, is_person=True,
                                          user_id=MATE))
        assert page["works_in_full"] is True

    def test_a_workspace_session_gets_the_answer_its_turn_gets(self, page_module, monkeypatch):
        from client_portal.portal_auth import PortalPrincipal
        page = self._call(page_module, monkeypatch, PortalPrincipal("mate@example.com", False, True))
        assert (page["works_in_full"], page["turn_runs"]) == (True, None)

    @pytest.mark.parametrize("runtime,runs", [("claude-code", True), ("codex", False)])
    def test_with_the_switch_off_the_page_says_whether_the_turn_runs(self, page_module, monkeypatch,
                                                                     runtime, runs):
        from client_portal.models import PortalAgentPage
        from client_portal.portal_auth import PortalPrincipal
        page_module.test_db.guardrails = dict(OFF)
        page = self._call(page_module, monkeypatch,
                          PortalPrincipal(email="mate@example.com", is_platform=True, is_person=True,
                                          user_id=MATE),
                          runtime=runtime)
        assert (page["works_in_full"], page["turn_runs"]) == (False, runs)
        assert PortalAgentPage(**page).model_dump()["turn_runs"] is runs

    # trinity-enterprise#1636: that the owner keeps files or tools from this person.
    @pytest.mark.parametrize("who,keeps", [
        (dict(email="mate@example.com", is_platform=True, is_person=True, user_id=MATE), True),
        (dict(email="mate@example.com", is_platform=False, is_person=True), True),
        (dict(email="client@example.com", is_platform=False, is_person=True), True),
        (dict(email="owner@example.com", is_platform=True, is_person=True, user_id=OWNER), False),
        (dict(email="mate@example.com", is_platform=True, is_person=False, user_id=MATE), None)])
    @pytest.mark.parametrize("runtime", ["claude-code", "codex"])
    def test_the_page_says_that_the_owner_keeps_something_and_never_what(self, page_module, monkeypatch, who,
                                                                         keeps, runtime):
        from client_portal.models import PortalAgentPage
        from client_portal.portal_auth import PortalPrincipal
        page_module.test_db.guardrails = {A: {"denied_access": {"seq": 1, "paths": ["ledger"], "tools": []}}}
        page = self._call(page_module, monkeypatch, PortalPrincipal(**who), runtime=runtime)
        assert page["owner_keeps"] is keeps
        assert page["turn_runs"] is ((runtime == "claude-code") if keeps else None)
        shown = PortalAgentPage(**page)
        assert shown.owner_keeps is keeps and "ledger" not in shown.model_dump_json()

    def test_with_no_list_nothing_is_kept(self, page_module, monkeypatch):
        from client_portal.portal_auth import PortalPrincipal
        page = self._call(page_module, monkeypatch, PortalPrincipal("mate@example.com", False, True), runtime="codex")
        assert (page["owner_keeps"], page["turn_runs"]) == (False, None)

    @pytest.mark.parametrize("is_platform,is_person", [(False, False), (True, False)])
    def test_a_principal_that_is_not_a_person_gets_none(self, page_module, monkeypatch,
                                                                    is_platform, is_person):
        from client_portal.portal_auth import PortalPrincipal
        page = self._call(page_module, monkeypatch,
                          PortalPrincipal(email="mate@example.com", is_platform=is_platform,
                                          is_person=is_person, user_id=MATE))
        assert page["turn_runs"] is None
        assert page["works_in_full"] is None
