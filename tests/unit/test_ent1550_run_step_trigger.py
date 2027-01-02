"""trinity-enterprise#1550 — the `run_step` trigger and its tier slot.

An edition module that runs a declared sequence of dispatched steps writes each
step's execution row with `triggered_by="run_step"` and no `source_user_id`. A
step runs at its agent's own tier (owner), but only when the registered
run-step provider confirms the row is a live step it dispatched. With no
provider (an OSS build), a provider answering anything but True, or one that
raises, the row names nobody and came through no visitor's door, so it is a
shared person with nobody behind it (trinity-enterprise#1735): owner tier is
never granted by the label.

The trigger is also classified in every set the #4105 census and the
ent#1236 pattern name, asserted through the consumer where one is cheap.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

pytestmark = pytest.mark.unit

TRIGGER = "run_step"
AGENT = "station-agent"


def _row(**over):
    row = {"id": "ex-1", "agent_name": AGENT, "source_user_id": None, "source_user_email": "starter@example.com",
           "triggered_by": TRIGGER, "schedule_id": None, "source_channel": None}
    row.update(over)
    return row


@pytest.fixture(autouse=True)
def _no_provider():
    from services import turn_tier_service as t
    t.clear_run_step_provider()
    yield
    t.clear_run_step_provider()


def test_the_constant_is_the_value_rows_carry():
    from services import turn_tier_service as t
    assert t.RUN_STEP_TRIGGER == TRIGGER
    assert TRIGGER not in t.OWNER_CONFIGURED_TRIGGERS     # owner tier is never the label's


def test_without_a_provider_a_run_step_is_a_person_nobody_can_name():
    from services import turn_tier_service as t
    assert t.turn_actor(SimpleNamespace(), AGENT, execution=_row()) == (t.SHARE, t.PERSON, None)


def test_a_confirmed_run_step_runs_at_the_agents_own_tier():
    from services import turn_tier_service as t
    seen = []
    t.register_run_step_provider(lambda db, agent, ex: seen.append((agent, ex["id"])) or True)
    assert t.turn_actor(SimpleNamespace(), AGENT, execution=_row()) == (t.OWNER, None, None)
    assert seen == [(AGENT, "ex-1")]


@pytest.mark.parametrize("answer", [False, None, 1, "yes"])
def test_anything_but_true_is_a_person_nobody_can_name(answer):
    from services import turn_tier_service as t
    t.register_run_step_provider(lambda db, agent, ex: answer)
    assert t.turn_actor(SimpleNamespace(), AGENT, execution=_row()) == (t.SHARE, t.PERSON, None)


def test_a_provider_that_raises_fails_closed():
    from services import turn_tier_service as t

    def boom(db, agent, ex):
        raise RuntimeError("down")
    t.register_run_step_provider(boom)
    assert t.turn_actor(SimpleNamespace(), AGENT, execution=_row()) == (t.SHARE, t.PERSON, None)


def test_the_provider_is_asked_only_for_the_run_step_trigger():
    from services import turn_tier_service as t

    def never(db, agent, ex):
        raise AssertionError("asked for another trigger")
    t.register_run_step_provider(never)
    assert t.turn_actor(SimpleNamespace(), AGENT, execution=_row(triggered_by="slack")) == (
        t.SHARE, t.VISITOR, None)


def test_a_person_on_the_row_is_rated_as_that_person_not_by_the_provider():
    """A row that names a user is that user's turn; the slot is only for personless steps."""
    from services import turn_tier_service as t
    t.register_run_step_provider(lambda db, agent, ex: True)
    db = SimpleNamespace(get_user_by_id=lambda uid: None, get_agent_owner=lambda a: None,
                         can_user_share_agent=lambda u, a: False)
    tier, _kind, _person = t.turn_actor(db, AGENT, execution=_row(source_user_id=7))
    assert tier != t.OWNER or _kind is not None


def test_it_is_autonomous_and_a_pilot_pulls_it(monkeypatch):
    monkeypatch.setenv("PULL_MODE_PILOT_AGENTS", "pilot-a")
    from services import pull_pilot
    from services.task_execution_service import _AUTONOMOUS_TRIGGERS

    assert TRIGGER in _AUTONOMOUS_TRIGGERS
    assert TRIGGER in pull_pilot.PULL_REACHABLE_TRIGGERS
    assert pull_pilot.pull_owns_dispatch("pilot-a", TRIGGER) is True


def test_it_is_a_valid_executions_filter():
    from routers.executions import _VALID_TRIGGERS
    assert TRIGGER in _VALID_TRIGGERS


def test_analytics_counts_it_with_schedules():
    from db.schedules.analytics import _bucket_for_trigger
    assert _bucket_for_trigger(TRIGGER) == "Scheduled"


def test_the_canvas_it_writes_is_on_the_operator_side():
    from services.canvas_service import canvas_visibility
    visible, _note = canvas_visibility(audience="owner", triggered_by=TRIGGER)
    assert visible is not None


def test_it_is_a_personless_skill_gate_replay():
    from services.skill_gate_service import _PERSONLESS_REPLAY_TRIGGERS
    assert TRIGGER in _PERSONLESS_REPLAY_TRIGGERS


def test_its_end_never_wakes_a_caller(monkeypatch):
    """A step is dispatched with nobody to wake: the runner reads its end."""
    from services import caller_wake_service as w

    assert TRIGGER in w.RESERVED_TRIGGERS
    row = SimpleNamespace(source_agent_name="other-agent", agent_name=AGENT, fan_out_id=None,
                          triggered_by=TRIGGER, status="success")
    monkeypatch.setattr(w, "_read_row", lambda eid: row)

    def _policy(name):
        raise AssertionError("the policy must not be read for a reserved trigger")
    monkeypatch.setattr(w, "_resolve_policy", _policy)
    assert asyncio.run(w.maybe_wake_caller("ex-1")) is None
