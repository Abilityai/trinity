"""Reports become deliverables with an audience (ent#365).

Two rules, and the second is the one that mattered on a live install:

1. **A report can be addressed**, and the address is checked against the
   publishing agent's OWN roster. The column decides whose Workspace the
   deliverable appears in, so an unchecked value would let a prompt-injected
   agent post its output into a stranger's surface. Same rule as ent#364's
   `addressed_to_email` on asks: a validated column, never a key inside the
   agent-authored payload.

2. **The Workspace read is scoped to who is asking.** `agent_page.reports` used
   to call `db.get_reports_for_agent` — the OPERATOR question ("everything this
   agent published") — so every rostered client of an agent saw every report it
   had ever produced, including ones produced for a different client, rendered
   from free-form agent JSON on a client-facing surface. ent#428 fixed exactly
   this shape on the sibling surface (asks); this is the same defect over a
   bigger blob.

Unaddressed reports stay operator-only, which is AC #1 and is a deliberate
behaviour change: an install whose agents have not adopted `audience_email`
shows an empty Workspace Reports tab rather than another client's deliverables.
"""
from __future__ import annotations

import pytest

from client_portal import service as cps

pytestmark = pytest.mark.unit

AGENT = "scribe"
OTHER = "recon"
CLIENT = "client@example.com"
STRANGER = "stranger@nowhere.test"


def _row(agent=AGENT, rid="r1"):
    return {
        "id": rid,
        "agent_name": agent,
        "report_type": "recon.leads",
        "title": "Leads",
        "display_hint": "table",
        "payload": {"columns": ["a"], "rows": [[1]]},
        "period_start": None,
        "period_end": None,
        "created_at": "2026-08-24T00:00:00Z",
    }


# ---------------------------------------------------------------------------
# The Workspace list asks the client-scoped question
# ---------------------------------------------------------------------------

def test_the_list_reads_the_client_scoped_accessor_and_passes_the_reader(monkeypatch):
    """Not `get_reports_for_agent` with a filter bolted on: the operator
    accessor answers a different question, and reaching for it here is how the
    fleet's output ended up on one client's page."""
    from client_portal import agent_page
    seen = {}

    def fake(agent_name, client_email, portal_session_id=None, limit=20, offset=0):
        seen.update(agent=agent_name, email=client_email, session=portal_session_id)
        return [_row()]

    monkeypatch.setattr(agent_page.db, "get_reports_for_client", fake)
    # A canary: if the operator accessor is ever called from this path again the
    # test fails loudly rather than passing on a wider result set.
    monkeypatch.setattr(agent_page.db, "get_reports_for_agent",
                        lambda *a, **k: pytest.fail("the operator accessor must not serve the Workspace"))

    got = agent_page.reports(AGENT, CLIENT)

    assert seen == {"agent": AGENT, "email": CLIENT, "session": None}
    assert [r["id"] for r in got] == ["r1"]


def test_a_chat_scoped_list_narrows_within_the_readers_own_rows(monkeypatch):
    """`session_id` is a narrowing, never a widening — the audience condition is
    applied regardless, so another client's session id returns nothing rather
    than their deliverables."""
    from client_portal import agent_page
    seen = {}
    monkeypatch.setattr(agent_page.db, "get_reports_for_client",
                        lambda a, e, portal_session_id=None, limit=20, offset=0:
                        (seen.update(email=e, session=portal_session_id) or []))

    agent_page.reports(AGENT, CLIENT, portal_session_id="sess-1")

    assert seen == {"email": CLIENT, "session": "sess-1"}


def test_a_read_failure_degrades_to_empty_not_to_someone_elses_reports(monkeypatch):
    from client_portal import agent_page
    monkeypatch.setattr(agent_page.db, "get_reports_for_client",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))

    assert agent_page.reports(AGENT, CLIENT) == []


# ---------------------------------------------------------------------------
# The detail read carries the same gate, and keeps the ent#360 one
# ---------------------------------------------------------------------------

def test_a_report_addressed_to_someone_else_is_not_readable(monkeypatch):
    """The accessor answers None for a foreign audience, and the route turns
    that into the same 404 a missing report gets (invariant #8)."""
    from client_portal import agent_page
    monkeypatch.setattr(agent_page.db, "get_report_for_client",
                        lambda rid, email: None if email != CLIENT else _row())

    assert agent_page.report_detail(AGENT, "r1", client_email=STRANGER) is None
    assert agent_page.report_detail(AGENT, "r1", client_email=CLIENT) is not None


def test_the_agent_check_still_applies_on_top_of_the_audience(monkeypatch):
    """Both gates, not either: a report addressed to this reader but belonging
    to a different agent must not be readable from this agent's page."""
    from client_portal import agent_page
    monkeypatch.setattr(agent_page.db, "get_report_for_client",
                        lambda rid, email: _row(agent=OTHER))

    assert agent_page.report_detail(AGENT, "r1", client_email=CLIENT) is None


def test_the_reader_identity_is_required_not_defaulted():
    """A caller that forgets the identity must fail loudly. A default would make
    the gate fail OPEN — the whole defect this issue fixes."""
    from client_portal import agent_page
    with pytest.raises(TypeError):
        agent_page.report_detail(AGENT, "r1")


# ---------------------------------------------------------------------------
# Publishing: the address is checked against the agent's own roster
# ---------------------------------------------------------------------------

@pytest.fixture
def publish(monkeypatch):
    """Call the create route directly with its dependencies supplied."""
    from routers import reports as mod
    from models import ReportCreate, User

    async def _call(**overrides):
        body = ReportCreate(**{
            "report_type": "recon.leads",
            "title": "Leads",
            "payload": {"rows": []},
            **overrides,
        })
        user = User(id=1, username="admin", role="admin", email="admin@example.com")
        return await mod.create_report(body, AGENT, request=None, current_user=user)

    return mod, _call


@pytest.mark.asyncio
async def test_an_address_the_agent_does_not_already_talk_to_is_refused(publish, monkeypatch):
    from fastapi import HTTPException
    mod, call = publish
    monkeypatch.setattr(cps, "agent_on_roster", lambda agent, email, include_owned=False: False)
    monkeypatch.setattr(mod.rate_limiter, "enforce", lambda *a, **k: None)

    with pytest.raises(HTTPException) as exc:
        await call(audience_email=STRANGER)

    assert exc.value.status_code == 400
    # Named, with the fix in it — a client-facing capability that fails with a
    # bare 400 teaches the agent nothing.
    assert "share the agent" in str(exc.value.detail)


@pytest.mark.asyncio
async def test_an_unreadable_roster_refuses_rather_than_publishing(publish, monkeypatch):
    """Fail-closed: if we cannot say whether the address is reachable, we do not
    file the report addressed to it."""
    from fastapi import HTTPException
    mod, call = publish
    monkeypatch.setattr(cps, "agent_on_roster",
                        lambda agent, email, include_owned=False: (_ for _ in ()).throw(RuntimeError("db down")))
    monkeypatch.setattr(mod.rate_limiter, "enforce", lambda *a, **k: None)

    with pytest.raises(HTTPException) as exc:
        await call(audience_email=CLIENT)

    assert exc.value.status_code == 503


@pytest.mark.asyncio
async def test_a_reachable_address_is_stored_with_the_report(publish, monkeypatch):
    mod, call = publish
    stored = {}

    async def fake_create(**kwargs):
        stored.update(kwargs)
        return {**_row(), "user_id": 1}

    monkeypatch.setattr(cps, "agent_on_roster", lambda agent, email, include_owned=False: True)
    monkeypatch.setattr(mod.rate_limiter, "enforce", lambda *a, **k: None)
    monkeypatch.setattr(mod.report_service, "create_report", fake_create)
    # ent#610: the resolution moved to the service (Invariant #1) and takes the
    # audience, because the turn's chat is kept only if the addressee owns it.
    monkeypatch.setattr(mod.report_service, "resolve_report_session",
                        lambda eid, agent, audience, *, agent_publish: "sess-1")

    await call(audience_email=CLIENT, execution_id="exec-1")

    assert stored["addressed_to_email"] == CLIENT
    assert stored["portal_session_id"] == "sess-1"


@pytest.mark.asyncio
async def test_an_unaddressed_report_stays_operator_only(publish, monkeypatch):
    """The default is unchanged: no audience, no session, and no roster lookup
    at all — every report published before this feature meant exactly this."""
    mod, call = publish
    stored = {}
    called = []

    async def fake_create(**kwargs):
        stored.update(kwargs)
        return {**_row(), "user_id": 1}

    monkeypatch.setattr(cps, "agent_on_roster",
                        lambda agent, email, include_owned=False: called.append(1) or True)
    monkeypatch.setattr(mod.rate_limiter, "enforce", lambda *a, **k: None)
    monkeypatch.setattr(mod.report_service, "create_report", fake_create)

    await call()

    assert stored["addressed_to_email"] is None
    assert stored["portal_session_id"] is None
    assert called == []


# ---------------------------------------------------------------------------
# The session is resolved server-side, never taken from the agent
# ---------------------------------------------------------------------------

def test_the_session_is_only_resolved_for_an_execution_this_agent_owns(monkeypatch):
    """The agent supplies an execution id, never a conversation. An id it does
    not own resolves to nothing, so it cannot post a card into a chat it was
    never part of. (ent#610 moved the helper to `services/report_service.py`;
    what an unresolved turn falls back to is pinned in test_ent610_inbox.py.)"""
    from services import report_service as mod
    import services.idempotency_service as idem
    from client_portal import service as portal_service

    monkeypatch.setattr(idem, "resolve_and_validate_execution", lambda eid, agent: None)
    monkeypatch.setattr(portal_service, "get_inflight_session_for_execution",
                        lambda eid: pytest.fail("must not be asked for a foreign execution"))

    assert mod._resolve_portal_session("exec-1", AGENT) is None


def test_a_non_portal_turn_resolves_to_no_chat(monkeypatch):
    """A scheduled run has no in-flight Workspace session. Since ent#610 an
    ADDRESSED report then lands in the addressee's Main (test_ent610_inbox.py);
    this helper still answers only "which turn's chat", and that is None."""
    from services import report_service as mod
    import services.idempotency_service as idem
    from client_portal import service as portal_service

    monkeypatch.setattr(idem, "resolve_and_validate_execution", lambda eid, agent: object())
    monkeypatch.setattr(portal_service, "get_inflight_session_for_execution", lambda eid: None)

    assert mod._resolve_portal_session("exec-1", AGENT) is None


@pytest.mark.asyncio
async def test_an_admin_who_is_not_on_the_roster_cannot_be_addressed(publish, monkeypatch):
    """Review finding: the publish gate and the read gate were different
    predicates, and the gap was a report nobody could read.

    `db.email_has_agent_access` returns True for ANY user whose role is `admin`,
    regardless of sharing; the Workspace read gate is `agent_on_roster`, i.e.
    `agent_sharing` ∪ owned. So a report addressed to a platform admin who
    neither owns nor is shared the agent stored happily and then 404'd in that
    admin's Workspace — falsifying the stated invariant that "can be addressed"
    cannot drift from "can reach".
    """
    from fastapi import HTTPException
    mod, call = publish
    # The old predicate would have said yes; the roster says no.
    monkeypatch.setattr(mod.db, "email_has_agent_access", lambda agent, email: True)
    monkeypatch.setattr(cps, "agent_on_roster", lambda agent, email, include_owned=False: False)
    monkeypatch.setattr(mod.rate_limiter, "enforce", lambda *a, **k: None)

    with pytest.raises(HTTPException) as exc:
        await call(audience_email="admin@example.com")

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_the_publish_gate_is_the_read_gate(publish, monkeypatch):
    """Pinned structurally: the two must be the same function, not two
    predicates that happen to agree today."""
    import inspect
    mod, _ = publish
    src = inspect.getsource(mod.create_report)
    assert "agent_on_roster(" in src
    # The old predicate is named in the comment that explains the change, so
    # this asserts it is not CALLED rather than not mentioned — a substring ban
    # would forbid documenting the fix.
    assert "db.email_has_agent_access(" not in src


def test_the_create_response_reports_the_audience_it_stored():
    """Review finding: `Report` extends `ReportSummary`, so `addressed_to` IS in
    `model_fields` — the filter was dropping it because the row carries the DB
    name `addressed_to_email`. The same model therefore meant two different
    things depending on the route: populated on the detail read, always null on
    create. The MCP tool papered over it by echoing the caller's own argument.
    """
    from models import User
    from routers import reports as mod
    row = {"id": "r1", "agent_name": "a", "report_type": "x.y", "title": "t", "payload": {},
           "created_at": "2026-12-25T00:00:00Z", "addressed_to_email": "user@example.com"}
    person = User(id=1, username="owner", role="operator")
    assert mod._created(row, person).addressed_to == "user@example.com"
    # ... and an agent's key does not read it back.
    agent = User(id=1, username="owner", role="operator", agent_name="a", mcp_scope="agent")
    assert mod._created(row, agent).addressed_to is None


# ---------------------------------------------------------------------------
# The strip is at the REST read too, not only in the MCP tool (review finding)
# ---------------------------------------------------------------------------

class TestAudienceIsWithheldFromMachinePrincipals:
    """An agent-scoped MCP key is a valid bearer token against this API
    directly — that is how the heartbeat, the #1083 result callback and the
    reports WRITE path all authenticate. So stripping `addressed_to` only in
    `stripAudienceFromReports` left an agent able to `curl` the same routes and
    read the audience for every agent its owner can access: strictly wider than
    the `{self} u permitted` scope the MCP layer enforces.

    The PR's own rationale was "a tool result is LLM context wherever it lands",
    which applies at least as strongly to a shell result — the threat model is a
    prompt-injected agent, and such an agent has Bash.
    """

    @staticmethod
    def _row():
        return {"id": "r1", "agent_name": "scribe", "addressed_to": "client@example.com"}

    def test_a_jwt_human_still_sees_the_audience(self):
        """The UI reads over a JWT; withholding it there would break the
        surface the field exists for."""
        from models import User
        from routers.reports import _hide_audience
        human = User(id=1, username="op", role="admin", mcp_scope=None)
        assert _hide_audience(self._row(), human)["addressed_to"] == "client@example.com"

    @pytest.mark.parametrize("scope", ["agent", "user", "system", "connector",
                                       "portal_delegate", "ops", "a_scope_from_2027"])
    def test_every_key_authenticated_caller_is_stripped(self, scope):
        """An ALLOWLIST, not a denylist. `mcp_api_keys.scope` is free text with
        no CHECK constraint, so naming `agent` and `connector` would silently
        admit the next scope that ships (#2323)."""
        from models import User
        from routers.reports import _hide_audience
        machine = User(id=1, username="op", role="admin", mcp_scope=scope)
        assert "addressed_to" not in _hide_audience(self._row(), machine)

    def test_a_principal_with_no_scope_attribute_fails_closed(self):
        """`getattr(..., None)` would make an absent attribute the PRIVILEGED
        value — the #2323 getattr-discriminator trap."""
        from routers.reports import _hide_audience

        class _Odd:
            pass

        assert "addressed_to" not in _hide_audience(self._row(), _Odd())

    def test_the_row_is_not_mutated(self):
        """The caller's dict is reused elsewhere; redaction must copy."""
        from models import User
        from routers.reports import _hide_audience
        row = self._row()
        _hide_audience(row, User(id=1, username="op", role="admin", mcp_scope="agent"))
        assert row["addressed_to"] == "client@example.com"

    def test_all_three_read_routes_go_through_it(self):
        """A strip two of three routes apply is the same hole one hop over —
        which is exactly how it shipped in the MCP tool the first time."""
        import inspect
        from routers import reports as mod
        for fn in (mod.list_agent_reports, mod.list_fleet_reports, mod.get_report):
            assert "_hide_audience" in inspect.getsource(fn), fn.__name__

    def test_the_predicate_is_shared_with_its_raising_twin(self):
        """One definition, so the redact and the refuse cannot drift."""
        import inspect
        from dependencies import is_interactive_principal, reject_non_interactive_principal
        assert "is_interactive_principal" in inspect.getsource(reject_non_interactive_principal)
        assert is_interactive_principal.__module__ == "dependencies"
