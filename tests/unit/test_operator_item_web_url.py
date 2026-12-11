"""OPS-001-LINK — every operator-queue projection carries `web_url`.

The link opens ONE item on a page of its own (`/operations?tab=needs-response&item=<id>`,
or the Workspace inbox item for an ask addressed to people). It is built from
`FRONTEND_URL` only and is None without a usable one: never a guessed host.
An agent gets it back on the receipt and the readback, so the message it sends a
person links the ask itself rather than a list.

Router functions are invoked directly (the test_report_web_url.py pattern).
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("sqlalchemy")
os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = str(Path(__file__).resolve().parent.parent.parent / "src" / "backend")
while _BACKEND in sys.path:
    sys.path.remove(_BACKEND)
sys.path.insert(0, _BACKEND)

pytestmark = pytest.mark.unit

BASE = "https://trinity.example.com"
ITEM_ID = "1b940b8f1a8340c2bbc4814d15152f12"


def _row(item_id=ITEM_ID, agent="a1", **over):
    row = {
        "id": item_id, "agent_name": agent, "request_id": f"req-{item_id}", "type": "approval",
        "status": "pending", "priority": "medium", "title": "Disable reflection",
        "question": "Disable it?", "options": ["Approve", "Reject"], "context": {},
        "created_at": "2026-12-08T11:07:31Z", "expires_at": None, "to_role": "primary",
        "resolved_to": None, "raised_by": "agent", "channel": "mcp",
    }
    row.update(over)
    return row


def _person():
    return SimpleNamespace(id=1, username="admin", email="", role="admin", agent_name=None,
                           mcp_scope=None, connector_agent=None)


def _agent_key(agent="a1"):
    return SimpleNamespace(id=1, username="admin", email="", role="admin", agent_name=agent,
                           mcp_scope="agent", connector_agent=None)


@pytest.fixture
def oq(monkeypatch):
    from routers import operator_queue
    monkeypatch.setenv("FRONTEND_URL", BASE)
    monkeypatch.setattr(operator_queue, "_accessible_set", lambda user: None)
    return operator_queue


OPS_LINK = f"{BASE}/operations?tab=needs-response&item={ITEM_ID}"


def test_the_single_item_read_carries_the_operations_link(oq, monkeypatch):
    monkeypatch.setattr(oq.db, "get_operator_queue_item", lambda item_id: _row(item_id))
    item = asyncio.run(oq.get_queue_item(ITEM_ID, current_user=_person()))
    assert item["web_url"] == OPS_LINK


def test_a_machine_principal_reads_the_link_too(oq, monkeypatch):
    monkeypatch.setattr(oq.db, "get_operator_queue_item", lambda item_id: _row(item_id))
    item = asyncio.run(oq.get_queue_item(ITEM_ID, current_user=_agent_key()))
    assert item["web_url"] == OPS_LINK
    assert "resolved_to" not in item  # the allowlist still holds


def test_an_ask_addressed_to_people_links_their_workspace_inbox_item(oq, monkeypatch):
    monkeypatch.setattr(oq.db, "get_operator_queue_item",
                        lambda item_id: _row(item_id, resolved_to=["owner@example.com"]))
    item = asyncio.run(oq.get_queue_item(ITEM_ID, current_user=_agent_key()))
    assert item["web_url"] == f"{BASE}/workspace/inbox?item=ask%3A{ITEM_ID}"


def test_the_agent_list_rows_carry_the_link(oq, monkeypatch):
    monkeypatch.setattr(oq.db, "list_operator_queue_items",
                        lambda **kw: [_row("aaa"), _row("bbb")])
    out = asyncio.run(oq.get_agent_queue_items("a1", status=None, limit=50, current_user=_person()))
    assert [i["web_url"] for i in out["items"]] == [
        f"{BASE}/operations?tab=needs-response&item=aaa",
        f"{BASE}/operations?tab=needs-response&item=bbb",
    ]


def test_the_projection_adds_the_link_to_every_row(oq):
    rows = oq._for_principal([_row("aaa"), _row("bbb")], _agent_key())
    assert [r["web_url"] for r in rows] == [
        f"{BASE}/operations?tab=needs-response&item=aaa",
        f"{BASE}/operations?tab=needs-response&item=bbb",
    ]


def test_the_agent_readback_carries_the_link(oq, monkeypatch):
    monkeypatch.setattr(oq.db, "get_operator_queue_item_for_agent_by_request_id",
                        lambda name, rid: _row(agent=name, request_id=rid))
    out = asyncio.run(oq.get_my_ask(f"req-{ITEM_ID}", name="a1"))
    assert out["web_url"] == OPS_LINK


def test_the_receipt_carries_the_link(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", BASE)
    from services import ask_service
    monkeypatch.setattr(ask_service, "_opted_in", lambda agent: False)
    receipt = ask_service._receipt(_row(), status="created")
    assert receipt["web_url"] == OPS_LINK


@pytest.mark.parametrize("base", ["", "trinity.example.com", "ftp://trinity.example.com"])
def test_no_usable_frontend_url_means_no_link(oq, monkeypatch, base):
    monkeypatch.setenv("FRONTEND_URL", base)
    monkeypatch.setattr(oq.db, "get_operator_queue_item", lambda item_id: _row(item_id))
    assert asyncio.run(oq.get_queue_item(ITEM_ID, current_user=_person()))["web_url"] is None
    from services import ask_service
    monkeypatch.setattr(ask_service, "_opted_in", lambda agent: False)
    assert ask_service._receipt(_row(), status="created")["web_url"] is None
