"""#1408 — an unknown settle files one operator row per agent, against the unit island's real DB.

A facilitator outage can make every paid turn's settle `unknown`. Each one
refreshes the agent's single pending `settle_unknown` row, so the queue shows
one item per agent, and the admin failures view lists every `settle_unknown`
payment-log row for the reconcile.
"""
import os
import sys
import uuid
from types import SimpleNamespace

import pytest

_BACKEND = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src", "backend"))
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

pytestmark = pytest.mark.unit


@pytest.fixture
def db(monkeypatch):
    from database import db
    from services import operator_resume_service
    monkeypatch.setattr(operator_resume_service, "spawn_on_loop", lambda factory: None)
    return db


def _config(agent):
    return SimpleNamespace(agent_name=agent, nvm_plan_id="plan-1")


def test_repeated_unknown_settles_leave_one_pending_row_per_agent(db):
    from services import nevermined_payment_service as nps
    agent = f"agent-1408-{uuid.uuid4().hex[:6]}"
    for n in range(5):
        nps._report_settle_unknown(_config(agent), f"exec-{n}")

    pending = [r for r in db.list_operator_queue_items(agent_name=agent, status="pending")
               if str(r.get("request_id", "")).startswith("settle-unknown-")]
    assert len(pending) == 1
    assert pending[0]["priority"] == "high"


def test_each_agent_gets_its_own_row(db):
    from services import nevermined_payment_service as nps
    a, b = (f"agent-1408-{uuid.uuid4().hex[:6]}" for _ in range(2))
    nps._report_settle_unknown(_config(a), "exec-a")
    nps._report_settle_unknown(_config(b), "exec-b")
    for agent in (a, b):
        rows = [r for r in db.list_operator_queue_items(agent_name=agent, status="pending")
                if str(r.get("request_id", "")).startswith("settle-unknown-")]
        assert len(rows) == 1


def test_the_admin_failures_view_lists_settle_unknown_rows(db):
    agent = f"agent-1408-{uuid.uuid4().hex[:6]}"
    db.log_nevermined_payment(agent_name=agent, action="settle_unknown", success=False,
                              execution_id="exec-u", error="timed out")
    db.log_nevermined_payment(agent_name=agent, action="settle_failed", success=False,
                              execution_id="exec-f", error="refused")
    db.log_nevermined_payment(agent_name=agent, action="settle", success=True,
                              execution_id="exec-s")
    mine = {e.action for e in db.get_nevermined_settlement_failures(limit=500)
            if e.agent_name == agent}
    assert mine == {"settle_unknown", "settle_failed"}
