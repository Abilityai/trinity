"""abilityai/trinity-enterprise#1916: whose turn may use file mentions.

Only text an owner-tier person wrote themselves: their own chat, session or
Workspace conversation, and a run of their schedule that sends the schedule's
own text. The answer is an allowlist, so owner tier alone is not enough: a room,
a webhook or a wake carries other people's words at owner tier.

Real rows on a real database; the route answer is `turn_tier_answer`.
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from db.write_params import TaskExecutionFields  # noqa: E402
from db_harness import db_backend  # noqa: E402,F401

from database import db  # noqa: E402
from db_models import ScheduleCreate, UserCreate  # noqa: E402
from services import turn_tier_service as T  # noqa: E402

pytestmark = pytest.mark.unit

TEXT = "Summarise my week"


@pytest.fixture
def world(db_backend, monkeypatch):  # noqa: F811
    s = uuid.uuid4().hex[:8]
    people = {who: f"{who}-{s}@example.com" for who in ("owner", "mate", "admin", "seated")}
    for who, email in people.items():
        db.create_user(UserCreate(username=email, email=email,
                                  role="admin" if who == "admin" else "creator"))
    agent = f"mention-{s}"
    db.register_agent_owner(agent, people["owner"])
    for who in ("mate", "seated"):
        db.share_agent(agent, people["owner"], people[who])
    ids = {who: db.get_user_by_username(email)["id"] for who, email in people.items()}
    monkeypatch.setattr(T, "_seat_reach_provider",
                        lambda _db, uid, name: uid == ids["seated"] and name == agent)
    return SimpleNamespace(agent=agent, email=people, ids=ids)


def _turn(w, trigger, who=None, **fields):
    if who:
        fields["source_user_id"] = w.ids[who]
    return db.create_task_execution(agent_name=w.agent, message=TEXT, triggered_by=trigger,
                                    fields=TaskExecutionFields(**fields)).id


def _answer(w, eid):
    return T.turn_tier_answer(db, w.agent, eid)


def _schedule(w, who):
    return db.create_schedule(w.agent, w.email[who], ScheduleCreate(
        name="weekly", cron_expression="0 9 * * 1", message=TEXT))


def _run(w, schedule, trigger, message=TEXT, who=None):
    from db.write_params import ExecutionSource
    source = ExecutionSource(source_user_id=w.ids[who]) if who else None
    return db.create_schedule_execution(schedule.id, w.agent, message, triggered_by=trigger, source=source).id


# ---- a person's own conversation -----------------------------------------------------

@pytest.mark.parametrize("who, may", [("owner", True), ("admin", True), ("seated", True), ("mate", False)])
@pytest.mark.parametrize("trigger", ["chat", "manual", "session"])
def test_a_direct_turn_follows_the_persons_tier(world, trigger, who, may):
    answer = _answer(world, _turn(world, trigger, who))
    assert answer["tier"] == ("owner" if may else "share")
    assert answer["mentions"] is may


@pytest.mark.parametrize("who, may", [("owner", True), ("admin", True), ("mate", False)])
def test_a_workspace_turn_follows_the_persons_tier(world, who, may):
    eid = _turn(world, "public", source_user_email=world.email[who], source_channel="portal")
    assert _answer(world, eid)["mentions"] is may


def test_a_seat_the_owner_switched_off_has_no_mentions(world):
    db.set_guardrails_config(world.agent, {T.SEAT_REACH_KEY: False})
    assert _answer(world, _turn(world, "chat", "seated"))["mentions"] is False


# ---- owner tier, but not the person's own words ------------------------------------------

@pytest.mark.parametrize("trigger, fields", [
    ("room", {}), ("loop", {}), ("reminder", {}), ("event", {}), ("webhook", {}),
    ("validation", {}), ("self_task", {}), ("agent", {}), ("fan_out", {}), ("mcp", {}),
    ("voice", {}), ("voip", {}), ("approved_action", {}), ("system", {}),
    ("project_steward", {}), ("run_step", {}),
    ("a_trigger_added_later", {}),
    # The agent's own key writes the same trigger with the acting turn's person.
    ("chat", {"source_mcp_key_id": "k1"}), ("manual", {"source_mcp_key_id": "k1"}),
    ("session", {"source_mcp_key_id": "k1"}),
])
def test_an_owner_tier_turn_that_is_not_their_own_words_has_none(world, trigger, fields):
    answer = _answer(world, _turn(world, trigger, "owner", **fields))
    assert answer["tier"] == "owner"            # the tier alone would allow it
    assert answer["mentions"] is False


@pytest.mark.parametrize("trigger", sorted(T.OWNER_CONFIGURED_TRIGGERS))
def test_an_owner_tier_turn_that_names_nobody_has_none(world, trigger):
    answer = _answer(world, _turn(world, trigger))
    assert answer["tier"] == "owner"
    assert answer["mentions"] is False


def test_a_room_the_owner_wrote_in_has_none(world):
    eid = _turn(world, "room", source_user_email=world.email["owner"], source_channel="room")
    assert _answer(world, eid)["tier"] == "owner"
    assert _answer(world, eid)["mentions"] is False


@pytest.mark.parametrize("trigger", sorted(T.CONTINUATION_TRIGGERS))
def test_a_continuation_of_the_owners_turn_has_none(world, trigger):
    root = _turn(world, "chat", "owner")
    answer = _answer(world, _turn(world, trigger, continues_execution_id=root))
    assert answer["tier"] == "owner"
    assert answer["mentions"] is False


@pytest.mark.parametrize("trigger", sorted(T.VISITOR_TRIGGERS))
def test_a_door_has_none_even_when_it_matched_the_owner(world, trigger):
    assert _answer(world, _turn(world, trigger))["mentions"] is False
    matched = _answer(world, _turn(world, trigger, source_matched_user_id=world.ids["owner"]))
    assert matched["mentions"] is False


# ---- schedules -------------------------------------------------------------------------

@pytest.mark.parametrize("trigger", ["schedule", "retry", "manual"])
def test_an_owners_schedule_run_sends_their_own_text(world, trigger):
    assert _answer(world, _run(world, _schedule(world, "owner"), trigger))["mentions"] is True


@pytest.mark.parametrize("trigger", ["schedule", "retry", "manual"])
def test_a_shared_persons_schedule_has_none(world, trigger):
    assert _answer(world, _run(world, _schedule(world, "mate"), trigger))["mentions"] is False


def test_the_owner_starting_a_shared_persons_schedule_does_not_lend_it_theirs(world):
    answer = _answer(world, _run(world, _schedule(world, "mate"), "manual", who="owner"))
    assert answer["tier"] == "owner"
    assert answer["mentions"] is False


def test_a_webhook_started_run_has_none_even_with_the_schedules_text(world):
    assert _answer(world, _run(world, _schedule(world, "owner"), "webhook"))["mentions"] is False


@pytest.mark.parametrize("trigger", ["schedule", "retry"])
def test_a_run_whose_text_is_not_the_schedules_has_none(world, trigger):
    """A webhook run's retry carries the caller's data; a pre-check may replace the text."""
    run = _run(world, _schedule(world, "owner"), trigger, message=TEXT + "\n\ncaller data")
    assert _answer(world, run)["mentions"] is False


# ---- nothing to judge ---------------------------------------------------------------------

def test_a_missing_run_and_another_agents_run_have_none(world):
    eid = _turn(world, "chat", "owner")
    assert T.file_mentions_allowed(db, world.agent, None) is False
    assert T.file_mentions_allowed(db, "another-agent", db.get_execution(eid)) is False
    assert T.file_mentions_allowed(db, world.agent, db.get_execution(eid)) is True


def test_a_rating_that_raises_has_none(world):
    broken = MagicMock()
    broken.get_user_by_id.side_effect = RuntimeError("db down")
    row = db.get_execution(_turn(world, "chat", "owner"))
    assert T.file_mentions_allowed(broken, world.agent, row) is False
