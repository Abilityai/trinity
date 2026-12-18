"""abilityai/trinity-enterprise#1749 (validation must-fix) — an answer ONE viewer
may not give on a pending platform request, and the sentence they read
instead, is worked out per viewer at read time and never written on the row.

Before: the platform family wrote who may not approve and that person's
sentence into the request's shared `proposal`, so every addressee received the
sentence and the person's address, and the operator surfaces drew both as raw
rows beside an Approve button. Now a family registers a provider
(`ask_service.register_withheld_answer_provider`), and the two person
projections — the operator queue's person rows (card, item detail, `/m`) and
the Workspace Inbox card — carry `not_approvable` for that viewer only. The
machine view never carries it.

The production projections are called here (`routers.operator_queue._person_rows`
via `_for_principal`, `client_portal.asks.service._project`), so deleting either
hand-off turns a case red.
"""
from __future__ import annotations

import os
import sys

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "backend"))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

pytestmark = pytest.mark.unit

from services import ask_service  # noqa: E402

PREFIX = "gate-test1749-"
TEXT = "You started this run, so you cannot approve it."
STARTER, OTHER = "dana@example.com", "bob@example.com"


def _row(**over):
    row = {
        "id": f"{PREFIX}r1", "request_id": f"{PREFIX}r1", "agent_name": "scout", "type": "approval",
        "priority": "medium", "status": "pending", "raised_by": "gate", "title": "Approve?",
        "question": "Run 1 is waiting.", "options": ["approve", "reject"], "context": {},
        "proposal": {"kind": "test", "run_id": "r1"}, "created_at": "2026-12-17T10:00:00Z",
    }
    row.update(over)
    return row


@pytest.fixture()
def provider(monkeypatch):
    calls = []

    def fn(row, email):
        calls.append(email)
        return {"text": TEXT, "options": ["approve"]} if email == STARTER else None
    monkeypatch.setattr(ask_service, "_withheld_answer_providers", {})
    ask_service.register_withheld_answer_provider(PREFIX, fn)
    return calls


def test_the_viewer_it_names_reads_it_and_nobody_else(provider):
    assert ask_service.withheld_answer(_row(), "Dana@Example.com ") == {"text": TEXT, "options": ["approve"]}
    assert ask_service.withheld_answer(_row(), OTHER) is None
    assert provider == [STARTER, OTHER]          # lower-cased and trimmed before the family sees it


@pytest.mark.parametrize("over", [
    {"status": "responded"},                      # an ended request withholds nothing
    {"raised_by": "agent"},                       # the id prefix alone is never the key
    {"request_id": "gate-other-r1", "id": "gate-other-r1"},   # no provider for the family
    {"options": ["reject"]},                      # only options the row offers
])
def test_nothing_outside_a_pending_platform_row_it_offers(provider, over):
    assert ask_service.withheld_answer(_row(**over), STARTER) is None


def test_no_viewer_and_a_failing_provider_say_nothing(monkeypatch):
    monkeypatch.setattr(ask_service, "_withheld_answer_providers", {})
    ask_service.register_withheld_answer_provider(PREFIX, lambda row, email: 1 / 0)
    assert ask_service.withheld_answer(_row(), STARTER) is None
    assert ask_service.withheld_answer(_row(), None) is None


@pytest.mark.parametrize("prefix", ["", "gate-", "workflow-", "gate-0a1b"])
def test_only_a_platform_family_registers(monkeypatch, prefix):
    monkeypatch.setattr(ask_service, "_withheld_answer_providers", {})
    with pytest.raises(ValueError):
        ask_service.register_withheld_answer_provider(prefix, lambda row, email: None)


def _person(email, **kw):
    from models import User
    return User(id=7, username=email, email=email, role="creator", mcp_scope=None, **kw)


def test_the_operator_rows_carry_it_per_person_and_never_to_a_machine(provider, monkeypatch):
    from routers import operator_queue as oq
    monkeypatch.setattr(oq.skill_gate_service, "prefetch_cards", lambda *a, **k: None)
    monkeypatch.setattr(oq.skill_gate_service, "card_view", lambda *a, **k: None)
    monkeypatch.setattr(oq.approver_run_service, "card_notice", lambda *a, **k: None)
    monkeypatch.setattr(oq.ask_service, "addressed_view", lambda *a, **k: None)
    (mine,) = oq._for_principal([_row()], _person(STARTER))
    assert mine["not_approvable"] == {"text": TEXT, "options": ["approve"]}
    (theirs,) = oq._for_principal([_row()], _person(OTHER))
    assert theirs["not_approvable"] is None
    assert TEXT not in repr(theirs) and STARTER not in repr(theirs)
    # A machine reads its allowlist only; the field is never on it.
    assert "not_approvable" not in oq._MACHINE_ROW_FIELDS
    assert all("not_approvable" not in r for r in oq._for_principal([_row()], _machine(STARTER)))


def _machine(email):
    from models import User
    return User(id=7, username=email, email=email, role="creator", mcp_scope="agent", agent_name="scout")


def test_the_workspace_card_carries_it_for_that_viewer_only(provider, monkeypatch):
    from client_portal.asks import service as inbox
    monkeypatch.setattr(inbox.skill_gate_service, "card_view", lambda *a, **k: None)
    monkeypatch.setattr(inbox, "_approval_run", lambda *a, **k: None)
    monkeypatch.setattr(inbox, "_linked_request_id", lambda *a, **k: None)
    mine = inbox._project(_row(), viewer_email=STARTER, is_platform=True)
    assert mine.not_approvable == {"text": TEXT, "options": ["approve"]}
    theirs = inbox._project(_row(), viewer_email=OTHER, is_platform=True).model_dump()
    assert theirs["not_approvable"] is None
    assert TEXT not in repr(theirs) and STARTER not in repr(theirs)


def test_an_account_with_no_email_is_named_by_its_username(monkeypatch):
    """Validation warning: the family's answer path names a person by email,
    else username (an account with no email, such as the admin, starts and
    answers a run under its username). The operator row names the viewer the
    same way, so such a starter is told before pressing, not refused after."""
    from models import User
    from routers import operator_queue as oq
    seen = []

    def fn(row, who):
        seen.append(who)
        return {"text": TEXT, "options": ["approve"]} if who == "admin" else None
    monkeypatch.setattr(ask_service, "_withheld_answer_providers", {})
    ask_service.register_withheld_answer_provider(PREFIX, fn)
    monkeypatch.setattr(oq.skill_gate_service, "prefetch_cards", lambda *a, **k: None)
    monkeypatch.setattr(oq.skill_gate_service, "card_view", lambda *a, **k: None)
    monkeypatch.setattr(oq.approver_run_service, "card_notice", lambda *a, **k: None)
    monkeypatch.setattr(oq.ask_service, "addressed_view", lambda *a, **k: None)
    admin = User(id=1, username="Admin", email=None, role="admin", mcp_scope=None)
    (row,) = oq._for_principal([_row()], admin)
    assert row["not_approvable"] == {"text": TEXT, "options": ["approve"]}
    # An account WITH an email is still named by it, never by its username.
    (row,) = oq._for_principal([_row()], User(id=2, username="admin", email=OTHER, role="admin", mcp_scope=None))
    assert row["not_approvable"] is None
    assert seen == ["admin", OTHER]
