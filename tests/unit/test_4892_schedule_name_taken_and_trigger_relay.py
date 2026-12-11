"""#4892 — the backend half.

* A second schedule with a name the agent already uses is refused with a
  sentence naming the existing one (409 `schedule_name_taken`), on create and on
  a rename. Before, both creates succeeded and only the ids told them apart.
* "Run now" relays the in-flight run's execution id the scheduler now puts on
  its `already_running` 409, as the `X-Execution-Id` header, so the MCP tool can
  hand it to the caller. The 409's `detail` stays the exact string the MCP tool
  matches (#4281).

Real routes and the real `get_current_user` on the unit conftest's SQLite; only
the scheduler hop is replaced.
"""

from __future__ import annotations

import secrets
import uuid
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from database import db
from db_models import UserCreate
from dependencies import create_access_token
from routers import schedules as schedules_router

pytestmark = pytest.mark.unit

BODY = {
    "name": "Weekly digest",
    "cron_expression": "0 9 * * 1",
    "message": "Summarise my week",
    "timezone": "UTC",
}


class _Scheduler:
    response = None

    def __init__(self, *a, **k): ...

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, **k):
        return _Scheduler.response


@pytest.fixture(autouse=True)
def encryption_key(monkeypatch):
    monkeypatch.setenv("CREDENTIAL_ENCRYPTION_KEY", secrets.token_hex(32))
    yield


@pytest.fixture
def client(monkeypatch):
    async def _no_audit(**kw):
        return None

    monkeypatch.setattr(
        schedules_router.platform_audit_service, "log",
        lambda event_type, event_action, source, **kw: _no_audit(),
    )
    monkeypatch.setattr(schedules_router.httpx, "AsyncClient", _Scheduler)
    app = FastAPI()
    app.include_router(schedules_router.router)
    return TestClient(app)


def _person(role):
    username = f"t4892-{uuid.uuid4().hex[:8]}@example.com"
    db.create_user(UserCreate(username=username, email=username, role=role, password="x"))
    return SimpleNamespace(username=username, jwt=create_access_token({"sub": username}))


@pytest.fixture
def world():
    owner = _person("creator")
    mate = _person("operator")
    agent = f"t4892-{uuid.uuid4().hex[:8]}"
    db.register_agent_owner(agent, owner.username)
    db.share_agent(agent, owner.username, mate.username)
    return SimpleNamespace(agent=agent, owner=owner, mate=mate)


def call(client, world, who, method, path="", agent=None, **kw):
    return client.request(
        method,
        f"/api/agents/{agent or world.agent}/schedules{path}",
        headers={"Authorization": f"Bearer {getattr(world, who).jwt}"},
        **kw,
    )


def _names(world):
    return [s.name for s in db.list_agent_schedules(world.agent)]


# ---- duplicate names ---------------------------------------------------------------


def test_a_second_schedule_with_the_same_name_is_refused_naming_the_first(client, world):
    first = call(client, world, "owner", "POST", json=BODY)
    assert first.status_code == 201, first.text

    second = call(client, world, "owner", "POST", json=BODY)

    assert second.status_code == 409, second.text
    detail = second.json()["detail"]
    assert detail["code"] == "schedule_name_taken"
    assert '"Weekly digest"' in detail["message"]
    assert _names(world) == ["Weekly digest"], "the duplicate was written"


@pytest.mark.parametrize("variant", ["weekly digest", "  Weekly digest  ", "WEEKLY DIGEST"])
def test_the_name_match_ignores_case_and_surrounding_spaces(client, world, variant):
    assert call(client, world, "owner", "POST", json=BODY).status_code == 201
    resp = call(client, world, "owner", "POST", json={**BODY, "name": variant})
    assert resp.status_code == 409, resp.text
    # The sentence names the existing schedule as it is stored.
    assert '"Weekly digest"' in resp.json()["detail"]["message"]


def test_a_share_holder_is_refused_on_the_owners_name_too(client, world):
    """Same agent, whoever created the first one."""
    assert call(client, world, "owner", "POST", json=BODY).status_code == 201
    resp = call(client, world, "mate", "POST", json=BODY)
    assert resp.status_code == 409
    assert resp.json()["detail"]["code"] == "schedule_name_taken"


def test_a_different_name_and_another_agents_name_are_fine(client, world):
    assert call(client, world, "owner", "POST", json=BODY).status_code == 201
    assert call(client, world, "owner", "POST", json={**BODY, "name": "Daily"}).status_code == 201

    other = f"t4892-{uuid.uuid4().hex[:8]}"
    db.register_agent_owner(other, world.owner.username)
    assert call(client, world, "owner", "POST", agent=other, json=BODY).status_code == 201


def test_a_deleted_schedules_name_is_free_again(client, world):
    sid = call(client, world, "owner", "POST", json=BODY).json()["id"]
    assert call(client, world, "owner", "DELETE", f"/{sid}").status_code == 204
    assert call(client, world, "owner", "POST", json=BODY).status_code == 201


def test_renaming_onto_a_taken_name_is_refused(client, world):
    assert call(client, world, "owner", "POST", json=BODY).status_code == 201
    sid = call(client, world, "owner", "POST", json={**BODY, "name": "Daily"}).json()["id"]

    resp = call(client, world, "owner", "PUT", f"/{sid}", json={"name": "weekly digest"})

    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "schedule_name_taken"
    assert db.get_schedule(sid).name == "Daily"


def test_an_update_that_keeps_its_own_name_is_fine(client, world):
    sid = call(client, world, "owner", "POST", json=BODY).json()["id"]
    resp = call(client, world, "owner", "PUT", f"/{sid}",
                json={"name": "Weekly digest", "message": "changed"})
    assert resp.status_code == 200, resp.text
    # A case-only rename of itself is not a clash with itself.
    resp = call(client, world, "owner", "PUT", f"/{sid}", json={"name": "weekly digest"})
    assert resp.status_code == 200, resp.text


def _preexisting_duplicates(world, n=2):
    """Same-named schedules written the way the rule cannot see: a template or
    `apply_system` materialisation, or anything created before #4892."""
    from db_models import ScheduleCreate

    ids = []
    for i in range(n):
        name = "Weekly digest" if i == 0 else "  weekly DIGEST "
        s = db.create_schedule(world.agent, world.owner.username,
                               ScheduleCreate(**{**BODY, "name": name}))
        assert s is not None
        ids.append(s.id)
    return ids


def test_existing_duplicates_are_each_still_saved_through_the_full_form(client, world):
    """Validation vo1cv9Rf: the Schedules panel PUTs the whole form, name
    included, on every save. An unchanged name must not be checked, or an
    agent that already has two same-named schedules can save neither."""
    for sid in _preexisting_duplicates(world):
        current = db.get_schedule(sid)
        form = {
            "name": current.name,
            "cron_expression": current.cron_expression,
            "message": f"changed {sid}",
            "timezone": current.timezone,
            "description": current.description,
            "enabled": current.enabled,
            "model": None,
        }
        resp = call(client, world, "owner", "PUT", f"/{sid}", json=form)
        assert resp.status_code == 200, resp.text
        assert db.get_schedule(sid).message == f"changed {sid}"


def test_a_duplicate_may_restyle_its_own_name_but_not_rename_onto_its_twin(client, world):
    a, b = _preexisting_duplicates(world)
    # Same name once trimmed and case-folded: not a change, so not checked.
    resp = call(client, world, "owner", "PUT", f"/{b}", json={"name": "Weekly Digest"})
    assert resp.status_code == 200, resp.text
    # A real rename is still checked — here onto a free name, then back onto
    # the twin's.
    assert call(client, world, "owner", "PUT", f"/{b}", json={"name": "Daily"}).status_code == 200
    resp = call(client, world, "owner", "PUT", f"/{b}", json={"name": "weekly digest"})
    assert resp.status_code == 409, resp.text
    assert resp.json()["detail"]["code"] == "schedule_name_taken"


# ---- trigger relay ----------------------------------------------------------------------


def _scheduler_answers(status_code, body):
    _Scheduler.response = SimpleNamespace(
        status_code=status_code, json=lambda: body, text=str(body)
    )


def test_the_already_running_409_carries_the_in_flight_execution_id(client, world):
    sid = call(client, world, "owner", "POST", json=BODY).json()["id"]
    _scheduler_answers(409, {
        "status": "already_running", "schedule_id": sid, "execution_id": "run-in-flight",
        "message": "Schedule is already executing",
    })

    resp = call(client, world, "owner", "POST", f"/{sid}/trigger")

    assert resp.status_code == 409, resp.text
    assert resp.headers.get("X-Execution-Id") == "run-in-flight"
    # The detail the MCP tool matches on is unchanged (#4281).
    assert resp.json()["detail"] == "Schedule is already executing"
    # ...and the answer says, in the body too, which run the trigger is held by.
    assert resp.json()["execution_id"] == "run-in-flight"
    assert "run-in-flight" in resp.json()["message"]


def test_an_already_running_409_without_an_id_sends_no_header(client, world):
    sid = call(client, world, "owner", "POST", json=BODY).json()["id"]
    _scheduler_answers(409, {"status": "already_running", "message": "Schedule is already executing"})

    resp = call(client, world, "owner", "POST", f"/{sid}/trigger")

    assert resp.status_code == 409
    assert "X-Execution-Id" not in resp.headers
