"""Agent notification threads: a dedup key supersedes, and an agent resolves its own.

An agent that raises a notification each time it sees one problem used to leave
one pending row per run, and nothing let it close them when the problem cleared:
a person dismissed each by hand. Two seams fix that, pinned here:

* `thread_key` on `POST /api/notifications` (MCP `send_notification`): a new
  notification from the SAME agent with the same key supersedes that agent's
  earlier PENDING ones with that key — they become `dismissed` with a
  resolution record (kind `superseded`, the new id), so they leave Pending but
  stay in the history.
* `POST /api/notifications/resolve` (MCP `resolve_notification`): an agent key
  resolves its OWN open notifications by id or by key, with a reason, audited.
  The agent comes from the key, never from the request, so it can never touch
  another agent's rows; a person keeps the existing dismiss/acknowledge routes.

No schema change: the key and the resolution ride the existing `metadata` JSON
column under reserved names, and the existing `dismissed` status is reused.

Real SQLite (and PostgreSQL when TEST_POSTGRES_URL is set) via db_harness.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import pytest

os.environ.setdefault("REDIS_URL", "redis://u:p@localhost:6379")
os.environ.setdefault("SECRET_KEY", "test-secret")

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from db_harness import db_backend  # noqa: E402,F401

import dependencies  # noqa: E402
from database import db  # noqa: E402
from db_models import NotificationCreate, UserCreate  # noqa: E402
import routers.notifications as notifications  # noqa: E402

pytestmark = pytest.mark.unit

OWNER = "nthread-owner"
AGENT = "nthread-agent"
OTHER = "nthread-other"
KEY = "disk_almost_full:host-1"


@dataclass
class _Principal:
    """Every field `models.User` carries, stated — never a MagicMock."""

    id: int
    username: str
    email: Optional[str]
    role: str
    agent_name: Optional[str] = None
    connector_agent: Optional[str] = None
    portal_delegate: bool = False
    mcp_scope: Optional[str] = None
    mcp_key_id: Optional[str] = None
    mcp_key_name: Optional[str] = None
    vouched_source_agent: Optional[str] = None


def _new(agent: str, title: str = "t", thread_key: Optional[str] = None, **kw):
    return db.create_notification(
        agent, NotificationCreate(notification_type="alert", title=title, thread_key=thread_key, **kw)
    )


@pytest.fixture
def world(db_backend, monkeypatch):
    monkeypatch.setattr(dependencies, "get_breaker_redis", lambda: None)
    db.create_user(UserCreate(username=OWNER, role="operator", email="nthread-owner@example.com"))
    db.register_agent_owner(AGENT, OWNER)
    db.register_agent_owner(OTHER, OWNER)
    return db.get_user_by_username(OWNER)["id"]


# ---------------------------------------------------------------------------
# DB layer
# ---------------------------------------------------------------------------

class TestSupersede:
    def test_key_is_stored_and_returned(self, world):
        n = _new(AGENT, thread_key=KEY)
        assert n.thread_key == KEY
        assert db.get_notification(n.id).thread_key == KEY

    def test_same_agent_same_key_supersedes_earlier_pending(self, world):
        first = _new(AGENT, "first", KEY)
        second = _new(AGENT, "second", KEY)
        assert second.superseded_ids == [first.id]
        old = db.get_notification(first.id)
        assert old.status == "dismissed"
        assert old.resolution["kind"] == "superseded"
        assert old.resolution["superseded_by"] == second.id
        assert old.resolution["by"] == f"agent:{AGENT}"
        assert db.get_notification(second.id).status == "pending"

    def test_superseded_row_stays_in_history(self, world):
        first = _new(AGENT, "first", KEY)
        _new(AGENT, "second", KEY)
        dismissed = db.list_notifications(agent_name=AGENT, status="dismissed")
        assert [n.id for n in dismissed] == [first.id]

    def test_other_agent_with_same_key_is_untouched(self, world):
        theirs = _new(OTHER, "theirs", KEY)
        _new(AGENT, "mine", KEY)
        assert db.get_notification(theirs.id).status == "pending"

    def test_other_key_and_unkeyed_rows_are_untouched(self, world):
        other_key = _new(AGENT, "other", "something-else")
        unkeyed = _new(AGENT, "plain")
        _new(AGENT, "new", KEY)
        assert db.get_notification(other_key.id).status == "pending"
        assert db.get_notification(unkeyed.id).status == "pending"

    def test_no_key_supersedes_nothing(self, world):
        first = _new(AGENT, "first", KEY)
        second = _new(AGENT, "second")
        assert not second.superseded_ids
        assert db.get_notification(first.id).status == "pending"

    def test_agent_metadata_is_kept_and_cannot_forge_the_reserved_fields(self, world):
        n = _new(AGENT, thread_key=KEY, metadata={"request_id": "r1", "_thread_key": "forged"})
        got = db.get_notification(n.id)
        assert got.thread_key == KEY
        assert got.metadata["request_id"] == "r1"
        assert "_thread_key" not in (got.metadata or {})


class TestResolveOps:
    def test_resolve_by_key_closes_own_pending_and_acknowledged(self, world):
        a = _new(AGENT, "a", KEY)
        db.acknowledge_notification(a.id, acknowledged_by="1")
        # a second key so both rows survive supersede (it only touches pending)
        b = _new(AGENT, "b", KEY)
        theirs = _new(OTHER, "theirs", KEY)
        ids = db.resolve_agent_notifications(AGENT, thread_key=KEY, reason="alert cleared")
        assert sorted(ids) == sorted([a.id, b.id])
        for nid in (a.id, b.id):
            row = db.get_notification(nid)
            assert row.status == "dismissed"
            assert row.resolution["kind"] == "resolved"
            assert row.resolution["reason"] == "alert cleared"
        assert db.get_notification(theirs.id).status == "pending"

    def test_resolve_by_id_never_reaches_another_agent(self, world):
        theirs = _new(OTHER, "theirs")
        assert db.resolve_agent_notifications(AGENT, notification_id=theirs.id, reason="x") == []
        assert db.get_notification(theirs.id).status == "pending"

    def test_resolve_by_id(self, world):
        mine = _new(AGENT, "mine")
        assert db.resolve_agent_notifications(AGENT, notification_id=mine.id, reason="done") == [mine.id]
        assert db.get_notification(mine.id).status == "dismissed"

    def test_resolve_is_idempotent(self, world):
        mine = _new(AGENT, "mine", KEY)
        db.resolve_agent_notifications(AGENT, thread_key=KEY, reason="done")
        assert db.resolve_agent_notifications(AGENT, thread_key=KEY, reason="again") == []
        assert db.get_notification(mine.id).resolution["reason"] == "done"


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

def _agent(owner_id: int, name: str = AGENT) -> _Principal:
    return _Principal(id=owner_id, username=OWNER, email="nthread-owner@example.com",
                      role="operator", agent_name=name, mcp_scope="agent")


def _person(owner_id: int) -> _Principal:
    return _Principal(id=owner_id, username=OWNER, email="nthread-owner@example.com", role="operator")


@pytest.fixture
def audits(monkeypatch):
    seen = []

    async def _log(event_type, event_action, source, **kw):
        seen.append({"event_type": event_type, "event_action": event_action, "source": source, **kw})

    monkeypatch.setattr(notifications.platform_audit_service, "log", _log)
    return seen


def _client(principal) -> TestClient:
    app = FastAPI()
    app.include_router(notifications.router)
    app.dependency_overrides[dependencies.get_current_user] = lambda: principal
    return TestClient(app, raise_server_exceptions=False)


class TestRoutes:
    def test_create_with_thread_key_supersedes(self, world, audits):
        c = _client(_agent(world))
        r1 = c.post("/api/notifications", json={"notification_type": "alert", "title": "one", "thread_key": KEY})
        r2 = c.post("/api/notifications", json={"notification_type": "alert", "title": "two", "thread_key": KEY})
        assert r1.status_code == 201 and r2.status_code == 201, (r1.text, r2.text)
        assert r2.json()["superseded_ids"] == [r1.json()["id"]]
        assert r2.json()["thread_key"] == KEY
        assert db.get_notification(r1.json()["id"]).status == "dismissed"

    def test_overlong_thread_key_is_refused(self, world, audits):
        c = _client(_agent(world))
        r = c.post("/api/notifications", json={"notification_type": "alert", "title": "t", "thread_key": "k" * 201})
        assert r.status_code == 400, r.text

    def test_agent_resolves_own_by_key_and_is_audited(self, world, audits):
        n = _new(AGENT, "x", KEY)
        r = _client(_agent(world)).post("/api/notifications/resolve",
                                        json={"thread_key": KEY, "reason": "alert cleared"})
        assert r.status_code == 200, r.text
        assert r.json() == {"resolved": 1, "notification_ids": [n.id]}
        assert db.get_notification(n.id).status == "dismissed"
        (audit,) = [a for a in audits if a["event_action"] == "resolve"]
        assert audit["actor_user"].agent_name == AGENT
        assert audit["details"]["reason"] == "alert cleared"
        assert audit["details"]["notification_ids"] == [n.id]

    def test_nothing_to_resolve_is_zero_and_not_audited(self, world, audits):
        r = _client(_agent(world)).post("/api/notifications/resolve",
                                        json={"thread_key": KEY, "reason": "cleared"})
        assert r.status_code == 200
        assert r.json() == {"resolved": 0, "notification_ids": []}
        assert not [a for a in audits if a["event_action"] == "resolve"]

    def test_another_agents_notification_is_a_uniform_404(self, world, audits):
        theirs = _new(OTHER, "theirs")
        r = _client(_agent(world)).post("/api/notifications/resolve",
                                        json={"notification_id": theirs.id, "reason": "x"})
        assert r.status_code == 404, r.text
        assert db.get_notification(theirs.id).status == "pending"

    def test_a_person_key_is_refused(self, world, audits):
        n = _new(AGENT, "x", KEY)
        r = _client(_person(world)).post("/api/notifications/resolve",
                                         json={"thread_key": KEY, "reason": "x"})
        assert r.status_code == 403, r.text
        assert db.get_notification(n.id).status == "pending"

    @pytest.mark.parametrize("body", [
        {"reason": "x"},
        {"notification_id": "notif_a", "thread_key": KEY, "reason": "x"},
        {"thread_key": KEY, "reason": "   "},
        {"thread_key": KEY, "reason": "r" * 501},
    ])
    def test_bad_bodies_are_400(self, world, audits, body):
        r = _client(_agent(world)).post("/api/notifications/resolve", json=body)
        assert r.status_code == 400, (body, r.status_code, r.text)
