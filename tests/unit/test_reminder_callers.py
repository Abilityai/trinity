"""Whose reminders a caller lists, cancels and sets on an agent.

A reminder follows the person who set it. The agent's owner and an admin work
with every reminder of the agent; anybody else with an account works with the
reminders they set. The agent works with every reminder in a turn that may set
one, and with the reminders of the turn's person in any other turn.

Real rows on a real database, the real `get_current_user`, real session tokens
and MCP keys and the real routes.
Related flow: docs/memory/feature-flows/agent-self-reminders.md
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

_UNIT = Path(__file__).resolve().parent
if str(_UNIT) not in sys.path:
    sys.path.insert(0, str(_UNIT))

from db_harness import db_backend, run as _hrun  # noqa: E402,F401 - `db_backend` backs `rooms`
from test_agent_key_conversations import OTHERS, OWNERS, _each_turn, rooms  # noqa: E402,F401 - `rooms` is a fixture

import dependencies  # noqa: E402
from database import db  # noqa: E402
from db_models import McpApiKeyCreate  # noqa: E402
from routers import reminders  # noqa: E402
from services import turn_tier_service  # noqa: E402
from utils.read_narrowing import HEADER as NARROWED, ReadNarrowedMiddleware  # noqa: E402

pytestmark = pytest.mark.unit

SETTERS = ("owner", "admin", "seated", "member", "shared")
EVERYBODYS = {*SETTERS, "nobody"}
# Whose turn it is, for the turns that work with one person's reminders.
ONE_PERSONS = {"shared": "shared", "shared_schedule": "shared", "seated": "seated", "seated_schedule": "seated"}
# The turns that may set a reminder: they work with every one.
MAY_SET = {**OWNERS, **{turn: OTHERS[turn] for turn in ("member", "delegated", "owner_beside")}}
NO_ONE_PERSONS = {turn: start for turn, start in OTHERS.items() if turn not in ONE_PERSONS and turn not in MAY_SET}
SOON, LATER = "2030-01-01T09:00:00.000000Z", "2030-02-01T09:00:00.000000Z"


@pytest.fixture
def r(rooms):  # noqa: F811
    """The agent of `rooms`, with one pending reminder set by each person, and one with no setter."""
    app = FastAPI()
    app.add_middleware(ReadNarrowedMiddleware)
    app.include_router(reminders.router)
    rooms.client = TestClient(app, raise_server_exceptions=False)
    rooms.set = {who: _reminder(rooms, who) for who in (*SETTERS, "nobody")}
    return rooms


def _reminder(r, who, *, fire_at=LATER, status="pending"):
    row = db.insert_reminder(r.agent, f"note-{who}", fire_at, owner_id=r.ids.get(who))
    if status != "pending":
        _hrun("UPDATE agent_reminders SET status = :s WHERE id = :i", s=status, i=row["id"])
    return row["id"]


def _signed_in(r, who):
    return {"Authorization": f"Bearer {dependencies.create_access_token({'sub': r.mail[who]})}"}


def _own_key(r, who):
    return {"Authorization": f"Bearer {db.create_mcp_api_key(r.mail[who], McpApiKeyCreate(name='mine')).api_key}"}


CREDENTIALS = pytest.mark.parametrize("credential", (_signed_in, _own_key), ids=("signed in", "own key"))


def _list(r, headers, status="all"):
    return r.client.get(f"/api/agents/{r.agent}/reminders", headers=headers, params={"status": status})


def _listed(answer):
    """Whose reminders an answer holds."""
    assert answer.status_code == 200, answer.text
    return {row["message"].removeprefix("note-") for row in answer.json()}


def _cancel(r, headers, reminder_id):
    return r.client.post(f"/api/agents/{r.agent}/reminders/{reminder_id}/cancel", headers=headers)


def _create(r, headers, message="look again"):
    return r.client.post(f"/api/agents/{r.agent}/reminders", headers=headers,
                         json={"message": message, "delay_seconds": 3600})


def _status(r, reminder_id):
    return db.get_reminder(r.agent, reminder_id)["status"]


def _answer(response):
    return response.status_code, response.json(), response.headers.get(NARROWED)


# ---------------------------------------------------------------------------
# 1. A person works with the reminders they set
# ---------------------------------------------------------------------------

@CREDENTIALS
@pytest.mark.parametrize("who", ("shared", "seated", "member"))
def test_a_person_lists_the_reminders_they_set(r, who, credential):
    headers = credential(r, who)
    assert _listed(_list(r, headers)) == {who}
    assert _listed(_list(r, headers, "pending")) == {who}


@CREDENTIALS
@pytest.mark.parametrize("who", ("shared", "seated", "member"))
def test_a_person_cancels_only_the_reminders_they_set(r, who, credential):
    headers = credential(r, who)
    for setter in EVERYBODYS - {who}:
        answer = _cancel(r, headers, r.set[setter])
        assert (answer.status_code, _status(r, r.set[setter])) == (404, "pending"), setter


@CREDENTIALS
@pytest.mark.parametrize("who", ("shared", "seated", "member"))
def test_a_person_cancels_their_own_reminder(r, who, credential):
    answer = _cancel(r, credential(r, who), r.set[who])
    assert (answer.status_code, answer.json()["status"]) == (200, "cancelled")
    assert _status(r, r.set[who]) == "cancelled"


@pytest.mark.parametrize("status", ("pending", "firing", "fired", "cancelled", "failed"))
def test_another_setters_reminder_and_an_unknown_one_answer_alike(r, status):
    headers = _signed_in(r, "shared")
    unknown = _answer(_cancel(r, headers, "rem_unknown"))
    assert unknown == (404, {"detail": "Reminder not found"}, None)
    assert _answer(_cancel(r, headers, _reminder(r, "owner", status=status))) == unknown


def test_the_page_limit_counts_the_callers_own_reminders(r):
    for _ in range(100):
        _reminder(r, "owner", fire_at=SOON)
    assert _listed(_list(r, _signed_in(r, "shared"))) == {"shared"}


def test_the_setter_is_checked_again_when_the_reminder_is_changed(r, monkeypatch):
    """The setter is part of the write, not only of the read before it."""
    ops, read = db._reminder_ops, db._reminder_ops.get_reminder

    def _then_another_setter(*args, **kwargs):
        row = read(*args, **kwargs)
        _hrun("UPDATE agent_reminders SET owner_id = :o WHERE id = :i", o=r.ids["owner"], i=r.set["shared"])
        return row

    with monkeypatch.context() as patched:
        patched.setattr(ops, "get_reminder", _then_another_setter)
        outcome = db.cancel_reminder(r.agent, r.set["shared"], owner_id=r.ids["shared"])
    assert (outcome, _status(r, r.set["shared"])) == ("not_found", "pending")


# ---------------------------------------------------------------------------
# 2. The agent works with the reminders of the turn it runs
# ---------------------------------------------------------------------------

def test_in_one_persons_turn_the_agent_lists_that_persons_reminders(r):
    wrong = {}
    for turn, headers in _each_turn(r, {turn: OTHERS[turn] for turn in ONE_PERSONS}):
        answer = _list(r, headers)
        if _listed(answer) != {ONE_PERSONS[turn.split("/")[0]]} or not answer.headers.get(NARROWED):
            wrong[turn] = _listed(answer)
    assert wrong == {}


def test_in_one_persons_turn_the_agent_cancels_that_persons_reminders(r):
    for turn, headers in _each_turn(r, {turn: OTHERS[turn] for turn in ONE_PERSONS}):
        who = ONE_PERSONS[turn.split("/")[0]]
        mine = _reminder(r, who)
        assert _cancel(r, headers, mine).status_code == 200, turn
        assert _status(r, mine) == "cancelled", turn


def test_in_no_one_persons_turn_the_agent_lists_no_reminders(r):
    assert len(NO_ONE_PERSONS) == 4
    wrong = {}
    for turn, headers in _each_turn(r, NO_ONE_PERSONS):
        answer = _list(r, headers)
        if _listed(answer) or not answer.headers.get(NARROWED):
            wrong[turn] = _listed(answer)
    assert wrong == {}


def test_a_reminder_outside_the_turn_and_an_unknown_one_answer_alike(r):
    wrong = {}
    for turn, headers in _each_turn(r, {turn: OTHERS[turn] for turn in OTHERS if turn not in MAY_SET}):
        unknown = _answer(_cancel(r, headers, "rem_unknown"))
        assert unknown[:2] == (404, {"detail": "Reminder not found"})
        for setter in EVERYBODYS - {ONE_PERSONS.get(turn.split("/")[0])}:
            target = _reminder(r, setter)
            answer = _answer(_cancel(r, headers, target))
            if answer != unknown or not answer[2] or _status(r, target) != "pending":
                wrong[turn, setter] = (answer[0], answer[2], _status(r, target))
    assert wrong == {}


def test_turns_that_cannot_be_read_list_and_cancel_no_reminders(r, monkeypatch):
    def _broken(*_a, **_k):
        raise RuntimeError("no database")

    monkeypatch.setattr(db, "get_running_turn_attribution", _broken, raising=False)
    headers = {"Authorization": f"Bearer {r.key}"}
    assert _listed(_list(r, headers)) == set()
    assert _cancel(r, headers, r.set["owner"]).status_code == 404
    assert _status(r, r.set["owner"]) == "pending"


# ---------------------------------------------------------------------------
# 3. The full view
# ---------------------------------------------------------------------------

@CREDENTIALS
@pytest.mark.parametrize("who", ("owner", "admin"))
def test_the_owner_and_an_admin_work_with_every_reminder(r, who, credential):
    headers = credential(r, who)
    assert _listed(_list(r, headers)) == EVERYBODYS
    for setter, reminder_id in r.set.items():
        assert _cancel(r, headers, reminder_id).status_code == 200, setter
        assert _status(r, reminder_id) == "cancelled", setter


def test_an_admin_acting_for_the_agent_works_with_every_reminder(r):
    headers = {**_own_key(r, "admin"), dependencies.ACT_AS_HEADER: r.agent}
    assert _listed(_list(r, headers)) == EVERYBODYS
    assert _cancel(r, headers, r.set["shared"]).status_code == 200


def test_in_a_turn_that_may_set_one_the_agent_works_with_every_reminder(r):
    for turn, headers in _each_turn(r, MAY_SET):
        made = _create(r, headers, message=f"note-{turn}")
        assert made.status_code == 201, (turn, made.text)
        answer = _list(r, headers, "pending")
        assert _listed(answer) == EVERYBODYS | {turn}, turn
        assert NARROWED not in answer.headers, turn
        for reminder_id in (made.json()["id"], _reminder(r, "shared")):
            assert _cancel(r, headers, reminder_id).status_code == 200, turn


def test_while_the_owner_keeps_a_list_a_member_turn_works_with_the_members_reminders(r, monkeypatch):
    """Such a turn may not set a reminder, and neither may a delegated one: its
    person cannot open the agent, so not even one they set before is listed."""
    before = _reminder(r, "outsider")
    monkeypatch.setattr(turn_tier_service, "_denied_list", lambda _db, _agent: SimpleNamespace(active=True))
    for turn, headers in _each_turn(r, {turn: OTHERS[turn] for turn in ("member", "delegated")}):
        whose = {"member"} if turn.startswith("member") else set()
        answer = _list(r, headers)
        assert _listed(answer) == whose and answer.headers.get(NARROWED), turn
        for reminder_id in (r.set["owner"], before):
            assert _cancel(r, headers, reminder_id).status_code == 404, turn


# ---------------------------------------------------------------------------
# 4. One request sent twice is one reminder; two people's are two
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("order", (("shared", "owner"), ("owner", "shared"), ("shared", "seated")), ids="-then-".join)
def test_the_same_request_from_two_people_sets_two_reminders(r, order):
    made = {who: _create(r, _signed_in(r, who)) for who in order}
    assert [answer.status_code for answer in made.values()] == [201, 201]
    for who, answer in made.items():
        row = db.get_reminder(r.agent, answer.json()["id"])
        assert (row["owner_id"], row["created_by_email"]) == (r.ids[who], r.mail[who])


@pytest.mark.parametrize("who", ("owner", "shared", "seated", "member"))
def test_a_person_who_sends_the_same_request_again_gets_the_first_reminder(r, who):
    first = _create(r, _signed_in(r, who))
    again = _create(r, _own_key(r, who))
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.headers["X-Idempotent-Replay"] == "true"
    assert again.json()["id"] == first.json()["id"]


def test_the_owner_and_the_agent_in_the_owners_turn_share_one_reminder(r):
    first = _create(r, _signed_in(r, "owner"))
    for turn, headers in _each_turn(r, {"owner": OWNERS["owner"]}):
        again = _create(r, headers)
        assert (again.status_code, again.json()["id"]) == (200, first.json()["id"]), turn
