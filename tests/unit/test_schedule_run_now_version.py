"""Run now with the version the person reviewed.

A person at the agent's owner tier may run a schedule whose runs have another
person's access once with their own access (#4281). That run carries their
access only for the version they reviewed:

* the backend forwards the reviewed `updated_at` (`expected_updated_at`) and
  stamps the person on the run only when the run names one; a Run now that
  names none still runs, with the schedule's own access, and says so;
* the scheduler compares it, as an instant, with the schedule it builds the
  row from (409 `schedule_changed_since_review`, no row), and again with the
  schedule it dispatches (the row fails with that reason, nothing is sent);
* a schedule read tells the viewer whether their Run now would carry more
  access than the schedule's own runs (`run_now_lifts`), which decides whether
  the page asks for a review. That decision compares the whole rating, not
  the tier alone (a provider member's or a seated person's schedule runs at
  the owner tier, but as theirs), only a person's version lifts, and a rating
  that cannot be computed counts as lifting.

The scheduler half drives the real aiohttp handler and the real service on a
SQLite file. The backend half drives the real routes, the real
`get_current_user` and real JWTs and keys on the unit conftest's database; only
the scheduler hop and the audit sink are replaced.
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[2]
# `src.scheduler` resolves only with the repo root on sys.path; appended, never
# inserted, so it cannot shadow the conftest-managed backend entries.
if str(_REPO) not in sys.path:
    sys.path.append(str(_REPO))

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")

pytestmark = pytest.mark.unit

REVIEWED = "Summarise the open tickets."
LATER = "A different prompt saved after the review."
VERSION = "2026-01-01T00:00:00.000000Z"
NEXT_VERSION = "2026-01-01T00:05:00.000000Z"


# ---- the scheduler -------------------------------------------------------------------------


class _Request:
    def __init__(self, body=None, sid="sch-1"):
        self.match_info = {"schedule_id": sid}
        self._body = body
        self.content_type = "application/json" if body is not None else "text/plain"
        self.content_length = len(json.dumps(body)) if body is not None else 0

    async def json(self):
        return self._body


class _Lock:
    def __init__(self):
        self.released = 0

    def release(self):
        self.released += 1


class _Locks:
    def __init__(self):
        self.lock = _Lock()
        self.acquired = 0

    def try_acquire_schedule_lock(self, schedule_id):
        self.acquired += 1
        return self.lock


def _seed(db_path: Path, *, sid="sch-1", agent="a1", owner_id=7, message=REVIEWED,
          version=VERSION) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE agent_schedules (id TEXT PRIMARY KEY, agent_name TEXT, name TEXT, "
        "cron_expression TEXT, message TEXT, enabled INTEGER, timezone TEXT, description TEXT, "
        "owner_id INTEGER, created_at TEXT, updated_at TEXT, last_run_at TEXT, next_run_at TEXT, "
        "model TEXT, deleted_at TEXT)"
    )
    conn.execute(
        "CREATE TABLE schedule_executions (id TEXT PRIMARY KEY, schedule_id TEXT, agent_name TEXT, "
        "status TEXT, started_at TEXT, completed_at TEXT, duration_ms INTEGER, message TEXT, "
        "response TEXT, error TEXT, triggered_by TEXT, model_used TEXT, attempt_number INTEGER DEFAULT 1, "
        "retry_of_execution_id TEXT, source_user_id INTEGER, source_user_email TEXT, "
        "source_agent_name TEXT, source_mcp_key_id TEXT, source_mcp_key_name TEXT, chain_depth INTEGER, run_context TEXT, "
        "subscription_id TEXT, context_used INTEGER, context_max INTEGER, cost REAL, tool_calls TEXT, "
        "execution_log TEXT, claude_session_id TEXT)"
    )
    conn.execute("CREATE TABLE agent_ownership (agent_name TEXT PRIMARY KEY, subscription_id TEXT, "
                 "deleted_at TEXT)")
    conn.execute(
        "INSERT INTO agent_schedules VALUES (?,?,'brief','0 3 * * *',?,1,'UTC',NULL,?,?,?,"
        "NULL,NULL,NULL,NULL)", (sid, agent, message, owner_id, version, version))
    conn.commit()
    conn.close()


def _edit(db_path: Path, sid="sch-1") -> None:
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE agent_schedules SET message = ?, updated_at = ? WHERE id = ?",
                 (LATER, NEXT_VERSION, sid))
    conn.commit()
    conn.close()


def _rows(db_path: Path) -> list:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM schedule_executions")]
    conn.close()
    return rows


def _scheduler_app(db_path: Path, dispatched: list):
    """The real handler and the real service; only the dispatch to the backend
    is recorded instead of sent."""
    import src.scheduler.database as sdb
    import src.scheduler.main as smain
    import src.scheduler.service as ssvc

    app = smain.SchedulerApp()
    service = ssvc.SchedulerService(database=sdb.SchedulerDatabase(str(db_path)),
                                    lock_manager=_Locks(), redis_url="redis://test:test@redis:6379")

    async def _dispatch(schedule, execution, message, triggered_by):
        dispatched.append({"execution_id": execution.id, "message": message,
                           "row_message": execution.message})

    service._dispatch_and_record_outcome = _dispatch
    app.scheduler_service = service
    return app


async def _settle():
    for _ in range(5):
        await asyncio.sleep(0)


def _trigger(db_path, body, *, edit_after_answer=False, sid="sch-1"):
    dispatched: list = []
    app = _scheduler_app(db_path, dispatched)

    async def _go():
        response = await app._trigger_handler(_Request(body, sid))
        if edit_after_answer:
            # The run's own task has not started yet: the handler answers
            # before it yields to the loop.
            _edit(db_path, sid)
        await _settle()
        return response

    response = asyncio.run(_go())
    return response, json.loads(response.body.decode()), dispatched, app


def test_a_reviewed_version_that_no_longer_matches_starts_nothing(tmp_path):
    db_path = tmp_path / "s.db"
    _seed(db_path)
    _edit(db_path)
    response, body, dispatched, app = _trigger(
        db_path, {"source_user_id": 1, "expected_updated_at": VERSION})
    assert response.status == 409
    assert body["code"] == "schedule_changed_since_review"
    assert isinstance(body.get("message"), str) and body["message"]
    assert _rows(db_path) == []
    assert dispatched == []
    lock = app.scheduler_service.lock_manager
    assert lock.acquired == 0 or lock.lock.released == 1


@pytest.mark.parametrize("same", [VERSION, "2026-01-01T00:00:00+00:00", "2026-01-01T02:00:00+02:00",
                                  "2026-01-01T00:00:00"])
def test_the_same_instant_in_any_form_runs_the_reviewed_text(tmp_path, same):
    db_path = tmp_path / "s.db"
    _seed(db_path)
    response, body, dispatched, _ = _trigger(db_path, {"source_user_id": 1, "expected_updated_at": same})
    assert response.status == 200, body
    rows = _rows(db_path)
    assert len(rows) == 1 and rows[0]["message"] == REVIEWED
    assert dispatched == [{"execution_id": body["execution_id"], "message": REVIEWED,
                           "row_message": REVIEWED}]


def test_one_microsecond_off_is_another_version(tmp_path):
    db_path = tmp_path / "s.db"
    _seed(db_path)
    response, body, dispatched, _ = _trigger(
        db_path, {"source_user_id": 1, "expected_updated_at": "2026-01-01T00:00:00.000001Z"})
    assert response.status == 409 and body["code"] == "schedule_changed_since_review"
    assert _rows(db_path) == [] and dispatched == []


@pytest.mark.parametrize("bad", ["yesterday", 12345, "", ["2026-01-01T00:00:00Z"]])
def test_a_version_that_cannot_be_read_is_refused_not_ignored(tmp_path, bad):
    db_path = tmp_path / "s.db"
    _seed(db_path)
    response, body, dispatched, _ = _trigger(db_path, {"source_user_id": 1, "expected_updated_at": bad})
    assert response.status == 400
    assert body["code"] == "invalid_expected_updated_at"
    assert _rows(db_path) == [] and dispatched == []


def test_an_edit_between_the_start_and_the_dispatch_fails_the_run_and_sends_nothing(tmp_path):
    db_path = tmp_path / "s.db"
    _seed(db_path)
    response, body, dispatched, app = _trigger(
        db_path, {"source_user_id": 1, "expected_updated_at": VERSION}, edit_after_answer=True)
    assert response.status == 200
    assert dispatched == []
    (row,) = _rows(db_path)
    assert row["id"] == body["execution_id"]
    assert row["message"] == REVIEWED
    assert row["status"] == "failed"
    assert "changed" in (row["error"] or "")
    assert app.scheduler_service.lock_manager.lock.released == 1


@pytest.mark.parametrize("version, person, confirmed", [
    (VERSION, 5, True),
    (None, None, False),
], ids=["version-matches", "no-version"])
def test_the_reviewer_is_the_runs_person_only_once_the_version_is_confirmed(
        tmp_path, version, person, confirmed):
    db_path = tmp_path / "s.db"
    _seed(db_path)
    body = {"reviewed_by_user_id": 5, "source_user_email": "o@example.com"}
    if version is not None:
        body["expected_updated_at"] = version
    response, answer, dispatched, _ = _trigger(db_path, body)
    assert response.status == 200, answer
    (row,) = _rows(db_path)
    assert row["source_user_id"] == person
    assert row["source_user_email"] == "o@example.com"
    assert (answer.get("reviewed_version") is True) is confirmed
    assert [d["message"] for d in dispatched] == [REVIEWED]


def test_a_reviewer_on_a_version_that_no_longer_matches_records_nothing(tmp_path):
    db_path = tmp_path / "s.db"
    _seed(db_path)
    _edit(db_path)
    response, answer, dispatched, _ = _trigger(
        db_path, {"reviewed_by_user_id": 5, "expected_updated_at": VERSION})
    assert response.status == 409 and answer["code"] == "schedule_changed_since_review"
    assert _rows(db_path) == [] and dispatched == []


def test_without_a_version_the_run_goes_through_as_before(tmp_path):
    db_path = tmp_path / "s.db"
    _seed(db_path)
    response, body, dispatched, _ = _trigger(db_path, {"source_user_email": "o@example.com"})
    assert response.status == 200
    assert len(_rows(db_path)) == 1
    assert [d["message"] for d in dispatched] == [REVIEWED]


# ---- the backend -----------------------------------------------------------------------------

BODY = {"name": "brief", "cron_expression": "0 9 * * 1", "message": REVIEWED, "timezone": "UTC"}


class _SchedulerHop:
    """The scheduler behind Run now: records what it was sent, and answers as
    one that compares a version it is sent (`compares_versions`), or as one
    that predates the comparison. What the real scheduler records from a
    payload is `_scheduler_records`."""

    sent: list = []
    answer = None
    compares_versions = True

    def __init__(self, *a, **k): ...

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, **k):
        _SchedulerHop.sent.append(k.get("json"))
        if _SchedulerHop.answer is not None:
            status, body = _SchedulerHop.answer
            return SimpleNamespace(status_code=status, json=lambda: body, text=json.dumps(body))
        answer = {"execution_id": "e-run-now"}
        if _SchedulerHop.compares_versions and (k.get("json") or {}).get("expected_updated_at"):
            answer["reviewed_version"] = True
        return SimpleNamespace(status_code=200, json=lambda: answer, text=json.dumps(answer))


@pytest.fixture
def client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import schedules as schedules_router

    async def _audit(*a, **k):
        return None

    _SchedulerHop.sent = []
    _SchedulerHop.answer = None
    _SchedulerHop.compares_versions = True
    monkeypatch.setattr(schedules_router.httpx, "AsyncClient", _SchedulerHop)
    monkeypatch.setattr(schedules_router.platform_audit_service, "log", _audit)
    app = FastAPI()
    app.include_router(schedules_router.router)
    return TestClient(app)


def _person(role):
    from database import db
    from db_models import UserCreate
    from dependencies import create_access_token
    username = f"rn-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(UserCreate(username=username, email=username, role=role, password="x"))
    user = db.get_user_by_username(username)
    return SimpleNamespace(username=username, email=username, id=user["id"],
                           jwt=create_access_token({"sub": username}))


@pytest.fixture
def world():
    from database import db
    from db_models import McpApiKeyCreate
    owner, mate, admin = _person("creator"), _person("operator"), _person("admin")
    agent = f"rn-{uuid.uuid4().hex[:8]}"
    db.register_agent_owner(agent, owner.username)
    db.share_agent(agent, owner.username, mate.username)
    return SimpleNamespace(
        agent=agent, owner=owner, mate=mate, admin=admin,
        key=db.create_agent_mcp_api_key(agent, owner.username).api_key,
        user_key=db.create_mcp_api_key(owner.username, McpApiKeyCreate(name="own key")).api_key,
    )


def _token(world, who):
    return {"key": world.key, "user_key": world.user_key}.get(who) or getattr(world, who).jwt


def call(client, world, who, method, path="", **kw):
    return client.request(method, f"/api/agents/{world.agent}/schedules{path}",
                          headers={"Authorization": f"Bearer {_token(world, who)}"}, **kw)


def created(client, world, who="mate"):
    resp = call(client, world, who, "POST", json={**BODY, "name": f"brief {who}"})
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


def read(client, world, sid, who="owner"):
    resp = call(client, world, who, "GET", f"/{sid}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _rating_of_the_run(world, sid, payload):
    """What a run that records `payload`'s `source_user_id` as its person is
    rated (the person a scheduler that does not compare versions records)."""
    from database import db
    from services import turn_tier_service
    row = {"id": "e-run-now", "agent_name": world.agent, "schedule_id": sid, "triggered_by": "manual",
           "source_user_id": payload.get("source_user_id"),
           "source_user_email": payload.get("source_user_email")}
    return turn_tier_service.turn_actor(db, world.agent, execution=row)


def _scheduler_records(tmp_path, world, sid, payload, *, edit_before=False, edit_after_answer=False):
    """What the real scheduler handler does with the payload the route sent,
    on a copy of the schedule as the backend stores it (its `updated_at`
    column verbatim): `(status, answer, rows, dispatched, rating of the row)`."""
    from database import db
    from services import turn_tier_service
    from sqlalchemy import text
    # Through the engine the schedule reads themselves use, so this is the same
    # database whatever else the process has imported.
    get_engine = type(db._schedule_ops).get_schedule.__globals__["get_engine"]
    with get_engine().connect() as conn:
        stored = conn.execute(text("SELECT updated_at FROM agent_schedules WHERE id = :sid"),
                              {"sid": sid}).scalar_one()
    schedule = db.get_schedule(sid)
    path = tmp_path / f"{uuid.uuid4().hex[:8]}.db"
    _seed(path, sid=sid, agent=world.agent, owner_id=schedule.owner_id, message=schedule.message,
          version=stored)
    if edit_before:
        _edit(path, sid)
    response, answer, dispatched, _ = _trigger(path, payload, sid=sid, edit_after_answer=edit_after_answer)
    rows = _rows(path)
    rating = None
    if len(rows) == 1:
        rating = turn_tier_service.turn_actor(db, world.agent, execution={
            **{k: rows[0][k] for k in ("id", "agent_name", "schedule_id", "triggered_by",
                                       "source_user_id", "source_user_email")}})
    return response.status, answer, rows, dispatched, rating


@pytest.mark.parametrize("who", ["owner", "admin", "user_key"])
def test_no_reviewed_version_runs_with_the_schedules_own_access(client, world, who):
    sid = created(client, world)
    resp = call(client, world, who, "POST", f"/{sid}/trigger")
    assert resp.status_code == 200, resp.text
    (payload,) = _SchedulerHop.sent
    assert _rating_of_the_run(world, sid, payload) == ("share", "person", world.mate.id)
    assert payload["source_user_id"] is None
    # Still attributed: who started it is on the row and the audit.
    caller = world.admin if who == "admin" else world.owner
    assert payload["source_user_email"] == caller.email
    assert "expected_updated_at" not in payload
    assert resp.json()["run_access"] == "schedule"


def _instant(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@pytest.mark.parametrize("who", ["owner", "admin"])
def test_a_reviewed_version_runs_with_the_callers_access(client, world, who, tmp_path):
    sid = created(client, world)
    seen = read(client, world, sid, who)
    resp = call(client, world, who, "POST", f"/{sid}/trigger",
                json={"expected_updated_at": seen["updated_at"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["run_access"] == "caller"
    (payload,) = _SchedulerHop.sent
    caller = getattr(world, who)
    assert payload["source_user_id"] is None
    assert payload["reviewed_by_user_id"] == caller.id
    assert _instant(payload["expected_updated_at"]) == _instant(seen["updated_at"])
    # The real scheduler records the caller as the run's person.
    status, answer, rows, dispatched, rating = _scheduler_records(tmp_path, world, sid, payload)
    assert status == 200 and answer["reviewed_version"] is True
    assert rows[0]["source_user_id"] == caller.id
    assert [d["message"] for d in dispatched] == [REVIEWED]
    assert rating == ("owner", None, None)


def test_a_scheduler_that_does_not_compare_versions_runs_a_reviewed_run_as_the_schedules_own(
        client, world):
    """The caller rides a field only a scheduler that compares the version
    turns into the run's person. One that predates the comparison records the
    run with no person, so it is the schedule's own run, and the answer says so."""
    from src.scheduler.models import ExecutionOrigin
    _SchedulerHop.compares_versions = False
    sid = created(client, world)
    seen = read(client, world, sid)
    resp = call(client, world, "owner", "POST", f"/{sid}/trigger",
                json={"expected_updated_at": seen["updated_at"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["run_access"] == "schedule"
    (payload,) = _SchedulerHop.sent
    # The only person such a scheduler records: `source_user_id`, through the
    # same boundary parse every scheduler has.
    assert ExecutionOrigin.from_payload(payload).user_id is None
    assert _rating_of_the_run(world, sid, payload) == ("share", "person", world.mate.id)


def test_a_run_now_that_carries_the_caller_on_another_persons_schedule_runs_the_version_it_was_decided_on(
        client, world, tmp_path):
    """The owner's Run now of an admin's schedule has the owner's access with no
    review: the two rate the same when it is started. The creator's access is
    read live, so the run is held to the version that decision was made on."""
    from database import db
    from services import turn_tier_service
    db.share_agent(world.agent, world.owner.username, world.admin.username)
    sid = created(client, world, who="admin")
    seen = read(client, world, sid)
    assert seen["run_now_lifts"] is False
    resp = call(client, world, "owner", "POST", f"/{sid}/trigger")
    assert resp.status_code == 200, resp.text
    assert resp.json()["run_access"] == "caller"
    (payload,) = _SchedulerHop.sent
    assert payload["source_user_id"] == world.owner.id
    assert "reviewed_by_user_id" not in payload
    assert _instant(payload["expected_updated_at"]) == _instant(seen["updated_at"])

    # Unchanged, it runs as before.
    status, _, rows, dispatched, rating = _scheduler_records(tmp_path, world, sid, payload)
    assert status == 200 and rows[0]["source_user_id"] == world.owner.id
    assert [d["message"] for d in dispatched] == [REVIEWED] and rating == ("owner", None, None)

    # The creator stops being an admin, so the schedule's own runs now have a
    # shared person's access; a version saved after the decision never runs
    # with the caller's.
    db.update_user_role(world.admin.username, "operator")
    assert turn_tier_service.schedule_run_tier(db, world.agent, db.get_schedule(sid)).tier == "share"
    status, answer, rows, dispatched, _ = _scheduler_records(tmp_path, world, sid, payload, edit_before=True)
    assert status == 409 and answer["code"] == "schedule_changed_since_review"
    assert rows == [] and dispatched == []
    status, _, rows, dispatched, _ = _scheduler_records(tmp_path, world, sid, payload, edit_after_answer=True)
    assert status == 200 and dispatched == []
    assert rows[0]["status"] == "failed"


def test_a_version_from_a_key_lifts_nothing(client, world):
    """A key reviews nothing. On a schedule the key may run at all (owner tier),
    its run is stamped as before."""
    sid = created(client, world, who="owner")
    seen = read(client, world, sid)
    resp = call(client, world, "key", "POST", f"/{sid}/trigger",
                json={"expected_updated_at": seen["updated_at"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["run_access"] == "caller"
    assert _SchedulerHop.sent[0]["source_user_id"] == world.owner.id


@pytest.mark.parametrize("who", ["owner", "user_key", "key"])
def test_the_owners_own_schedule_runs_as_before(client, world, who):
    sid = created(client, world, who="owner")
    resp = call(client, world, who, "POST", f"/{sid}/trigger")
    assert resp.status_code == 200, resp.text
    assert resp.json()["run_access"] == "caller"
    (payload,) = _SchedulerHop.sent
    assert payload["source_user_id"] == world.owner.id
    assert "expected_updated_at" not in payload


def test_the_scheduler_refusal_reaches_the_caller_as_its_code(client, world):
    sid = created(client, world)
    seen = read(client, world, sid)
    _SchedulerHop.answer = (409, {"code": "schedule_changed_since_review", "message": "changed"})
    resp = call(client, world, "owner", "POST", f"/{sid}/trigger",
                json={"expected_updated_at": seen["updated_at"]})
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "schedule_changed_since_review"


@pytest.mark.parametrize("bad", ["yesterday", "", ["2026-01-01T00:00:00Z"]])
def test_a_version_that_cannot_be_read_is_refused(client, world, bad):
    sid = created(client, world)
    resp = call(client, world, "owner", "POST", f"/{sid}/trigger", json={"expected_updated_at": bad})
    assert resp.status_code == 422
    assert _SchedulerHop.sent == []


def test_the_read_says_whose_run_now_would_carry_more_access(client, world):
    mates = created(client, world)
    owners = created(client, world, who="owner")
    assert read(client, world, mates)["run_now_lifts"] is True
    assert read(client, world, mates, "admin")["run_now_lifts"] is True
    assert read(client, world, owners)["run_now_lifts"] is False
    assert read(client, world, owners, "admin")["run_now_lifts"] is False
    # A person the agent is shared with cannot Run now at all.
    assert read(client, world, mates, "mate")["run_now_lifts"] is False
    listed = {s["id"]: s["run_now_lifts"]
              for s in call(client, world, "owner", "GET").json()}
    assert listed == {mates: True, owners: False}


# ---- whose access a Run now carries, for every kind of creator -----------------------------------

def _rate_mate_as(monkeypatch, world, kind):
    """Rate the schedule's creator (`world.mate`) as a provider's member or a
    seated person: their schedule's own runs then have the owner tier, as theirs."""
    from services import turn_tier_service
    slot = "_person_tier_provider" if kind == "member" else "_seat_reach_provider"
    monkeypatch.setattr(turn_tier_service, slot, lambda _db, uid, _agent: uid == world.mate.id)


@pytest.mark.parametrize("kind", ["member", "seat"])
def test_the_owners_run_now_of_a_member_or_seated_persons_schedule_needs_a_review(
        client, world, monkeypatch, kind):
    sid = created(client, world)
    _rate_mate_as(monkeypatch, world, kind)
    seen = read(client, world, sid)
    assert seen["run_now_lifts"] is True

    resp = call(client, world, "owner", "POST", f"/{sid}/trigger")
    assert resp.status_code == 200, resp.text
    assert resp.json()["run_access"] == "schedule"
    unreviewed = _SchedulerHop.sent[-1]
    assert unreviewed["source_user_id"] is None
    assert _rating_of_the_run(world, sid, unreviewed) == ("owner", kind, world.mate.id)

    resp = call(client, world, "owner", "POST", f"/{sid}/trigger",
                json={"expected_updated_at": seen["updated_at"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["run_access"] == "caller"
    assert _SchedulerHop.sent[-1]["source_user_id"] is None
    assert _SchedulerHop.sent[-1]["reviewed_by_user_id"] == world.owner.id


def test_a_key_that_sends_the_version_still_runs_the_schedules_own_run(client, world, monkeypatch):
    """A key may start a run of a provider member's schedule (its runs have the
    owner tier), and a key reviews nothing: the run is the schedule's own."""
    sid = created(client, world)
    _rate_mate_as(monkeypatch, world, "member")
    seen = read(client, world, sid)
    resp = call(client, world, "key", "POST", f"/{sid}/trigger",
                json={"expected_updated_at": seen["updated_at"]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["run_access"] == "schedule"
    (payload,) = _SchedulerHop.sent
    assert payload["source_user_id"] is None
    assert _rating_of_the_run(world, sid, payload) == ("owner", "member", world.mate.id)


def test_a_rating_that_cannot_be_computed_counts_as_more_access(client, world, monkeypatch):
    """Comparing the caller's access with the schedule's fails closed: the read
    asks for a review, and a Run now with no reviewed version does not carry
    the caller."""
    from services import turn_tier_service
    sid = created(client, world)
    real = turn_tier_service._person_tier

    def caller_unreadable(db_, uid, agent):
        if uid == world.owner.id:
            raise RuntimeError("lookup failed")
        return real(db_, uid, agent)

    monkeypatch.setattr(turn_tier_service, "_person_tier", caller_unreadable)
    assert read(client, world, sid)["run_now_lifts"] is True
    resp = call(client, world, "owner", "POST", f"/{sid}/trigger")
    assert resp.status_code == 200, resp.text
    assert resp.json()["run_access"] == "schedule"
    assert _SchedulerHop.sent[-1]["source_user_id"] is None


# ---- who started a run, in the schedule's history ---------------------------------------------

ATTRIBUTION = ("source_user_email", "source_agent_name", "source_mcp_key_id", "source_mcp_key_name")


def _record(world, sid, payload, triggered_by="manual"):
    """The execution row the scheduler records from what the route sent it."""
    from database import db
    from db.write_params import ExecutionSource
    source = ExecutionSource(**{k: payload.get(k) for k in ("source_user_id", *ATTRIBUTION)})
    return db.create_schedule_execution(sid, world.agent, REVIEWED, triggered_by=triggered_by,
                                        source=source).id


def _history(client, world, sid, who):
    resp = call(client, world, who, "GET", f"/{sid}/executions")
    assert resp.status_code == 200, resp.text
    return {row["id"]: row for row in resp.json()}


@pytest.mark.parametrize("who", ["owner", "admin", "user_key"])
def test_the_creators_history_lists_a_run_with_the_schedules_access_without_who_started_it(
        client, world, who):
    """A Run now that sent no reviewed version is the schedule's own run, so it
    is listed for the schedule's creator, as its cron runs are. Who started it,
    and with which key, is for the owner and admins."""
    sid = created(client, world)
    resp = call(client, world, who, "POST", f"/{sid}/trigger")
    assert resp.json()["run_access"] == "schedule"
    payload = _SchedulerHop.sent[-1]
    run = _record(world, sid, payload)
    retry = _record(world, sid, payload, triggered_by="retry")

    creator = _history(client, world, sid, "mate")
    for eid in (run, retry):
        assert eid in creator
        assert {f: creator[eid][f] for f in ATTRIBUTION} == dict.fromkeys(ATTRIBUTION)
        assert creator[eid]["source_user_id"] is None

    caller = world.admin if who == "admin" else world.owner
    for viewer in ("owner", "admin"):
        seen = _history(client, world, sid, viewer)[run]
        assert seen["source_user_email"] == caller.email
        if who == "user_key":
            assert seen["source_mcp_key_name"] == "own key"
            assert seen["source_mcp_key_id"]


def test_the_creators_history_does_not_name_the_agent_that_started_a_run(client, world, monkeypatch):
    sid = created(client, world)
    _rate_mate_as(monkeypatch, world, "member")
    resp = call(client, world, "key", "POST", f"/{sid}/trigger")
    assert resp.json()["run_access"] == "schedule"
    run = _record(world, sid, {**_SchedulerHop.sent[-1], "source_agent_name": world.agent})

    assert {f: _history(client, world, sid, "mate")[run][f] for f in ATTRIBUTION} == dict.fromkeys(ATTRIBUTION)
    owner_view = _history(client, world, sid, "owner")[run]
    assert owner_view["source_agent_name"] == world.agent
    assert owner_view["source_mcp_key_id"]


def test_the_creators_own_runs_still_name_them(client, world):
    sid = created(client, world)
    run = _record(world, sid, {"source_user_id": world.mate.id, "source_user_email": world.mate.email})
    cron = _record(world, sid, {}, triggered_by="schedule")
    creator = _history(client, world, sid, "mate")
    assert creator[run]["source_user_email"] == world.mate.email
    assert creator[run]["source_user_id"] == world.mate.id
    assert cron in creator
