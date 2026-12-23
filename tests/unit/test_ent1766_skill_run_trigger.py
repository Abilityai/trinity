"""abilityai/trinity-enterprise#1766 — a skill run is a visitor's door, and nothing more.

The Skill Runner (an entitled module) runs a permitted library skill for a
calling agent on one shared runner agent. Each run is an `execute_task` row
with no person on it: the caller's name, the skill's message, nothing else.
It used to be written `triggered_by="agent"`, and before
abilityai/trinity-enterprise#1735 a row that names nobody was a visitor, so a
skill run had the shell exactly when the runner's `visitor_shell` switch was
on. Since #1735 a row that names nobody is a visitor only when it came in
through a door visitors arrive by; `agent` is not one, so every skill run is a
shared person with nobody behind it and has no shell whatever the switch says,
and a skill that runs its bundled scripts cannot.

A direct task to the runner from an agent allowed to call it writes exactly the
`agent` row and was never checked against the per-skill permissions, so the
fix cannot be "an `agent` row on the runner". The module now writes
`triggered_by="skill_run"`, a label only its dispatch writes, and the label is
a visitor's door:

* a skill run is `(share, visitor, None)`: the shell exactly when the runner's
  switch is on, never standing work, owner-tier routes only while the switch
  is on, as for every other visitor's door;
* every row that names a person, on this label too, is rated as that person,
  so a shared person's turn stays a shared person's, without the shell;
* the label matches no account (it is not a door that records one), so a
  matched-account column on it rates nobody;
* the direct `agent` row stays a shared person with nobody behind it;
* the label is classified in each dispatch set the `agent` row sits in, one by
  one: autonomous and pull-reachable (a runner on a pull pilot queues it), a
  valid executions filter, the agent-to-agent analytics bucket, and never the
  agent's memory (it carries a caller's words the row does not identify).

The #4105 census does not scan the private submodule, so this file is what
notices a set that forgot the label.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_UNIT = Path(__file__).resolve().parent
_BACKEND = _UNIT.parents[1] / "src" / "backend"
for _p in (str(_BACKEND), str(_UNIT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from _turn_tier_world import ADMIN_ID, AGENT, MATE_ID, OWNER_ID, World  # noqa: E402
from db_harness import db_backend  # noqa: E402,F401

from config import PORTAL_SOURCE_CHANNEL  # noqa: E402
from database import db  # noqa: E402
from db.write_params import TaskExecutionFields  # noqa: E402
from db_models import UserCreate  # noqa: E402
from services import turn_tier_service as T  # noqa: E402

pytestmark = pytest.mark.unit

TRIGGER = "skill_run"
CALLER = "caller-agent"

VISITOR_ROW = ("share", "visitor", None)
NOBODYS_ROW = ("share", "person", None)
SWITCH = pytest.mark.parametrize("visitor_shell", [True, False],
                                 ids=["visitor_shell-on", "visitor_shell-off"])


def _row(trigger=TRIGGER, **fields):
    """The row a skill run writes: the caller's name and nobody else."""
    base = dict(id="e1", agent_name=AGENT, source_user_id=None, schedule_id=None,
                triggered_by=trigger, source_channel=None, source_user_email=None,
                source_agent_name=CALLER, continues_execution_id=None,
                source_mcp_key_id=None, source_matched_user_id=None)
    base.update(fields)
    return SimpleNamespace(**base)


def _rated(row, visitor_shell):
    world = World(executions={"e1": row}, visitor_shell=visitor_shell)
    return T.turn_actor(world, AGENT, "e1"), world


# ---------------------------------------------------------------------------
# the rating
# ---------------------------------------------------------------------------

@SWITCH
def test_a_skill_run_is_a_visitor_and_follows_the_runners_switch(visitor_shell):
    triple, world = _rated(_row(), visitor_shell)
    assert triple == VISITOR_ROW
    assert T.shell_allowed(world, AGENT, *triple[:2]) is visitor_shell
    assert T.restricts_owner_tier(world, AGENT, *triple[:2]) is (not visitor_shell)
    # Never standing work on the runner, whatever the switch says (#1624).
    assert T.restricts_standing_work(world, AGENT, *triple[:2]) is True


@SWITCH
def test_the_label_in_capitals_is_the_same_door(visitor_shell):
    triple, _ = _rated(_row("SKILL_RUN"), visitor_shell)
    assert triple == VISITOR_ROW


@SWITCH
def test_a_direct_task_to_the_runner_stays_a_shared_person_with_nobody_behind_it(visitor_shell):
    """The row a permitted agent's own `/task` writes on the runner: no per-skill
    check ever saw its text, so it must not share the skill run's door."""
    triple, world = _rated(_row("agent"), visitor_shell)
    assert triple == NOBODYS_ROW
    assert T.shell_allowed(world, AGENT, *triple[:2]) is False
    assert T.restricts_owner_tier(world, AGENT, *triple[:2]) is True


@SWITCH
@pytest.mark.parametrize("fields", [
    {"source_user_id": MATE_ID},
    {"source_channel": PORTAL_SOURCE_CHANNEL, "source_user_email": "mate@example.com"},
], ids=["platform-user", "workspace-person"])
def test_a_skill_run_that_names_a_shared_person_stays_that_persons_turn(fields, visitor_shell):
    """The label opens the door for a row that names nobody, and only that. A
    row that names a person the agent is shared with is that person's turn:
    no shell with the switch on, owner-tier routes and standing work refused."""
    triple, world = _rated(_row(**fields), visitor_shell)
    assert triple == ("share", "person", MATE_ID)
    assert T.shell_allowed(world, AGENT, *triple[:2]) is False
    assert T.restricts_owner_tier(world, AGENT, *triple[:2]) is True
    assert T.restricts_standing_work(world, AGENT, *triple[:2]) is True


@SWITCH
@pytest.mark.parametrize("uid", [OWNER_ID, ADMIN_ID], ids=["owner", "admin"])
def test_a_skill_run_that_names_the_owner_is_the_owners(uid, visitor_shell):
    triple, _ = _rated(_row(source_user_id=uid), visitor_shell)
    assert triple[0] == "owner"


@SWITCH
@pytest.mark.parametrize("matched", [OWNER_ID, MATE_ID], ids=["owner", "shared-person"])
def test_the_label_matches_no_account(matched, visitor_shell):
    """Only the doors that verify an address record the account it matched.
    The column on a skill run is ignored: it neither lifts the row to the
    owner's nor turns it into a shared person's."""
    triple, _ = _rated(_row(source_matched_user_id=matched), visitor_shell)
    assert triple == VISITOR_ROW
    assert TRIGGER not in T.DOOR_TRIGGERS


def test_the_label_is_a_visitor_door_and_nothing_else():
    assert TRIGGER in T.VISITOR_TRIGGERS
    assert TRIGGER not in T.OWNER_CONFIGURED_TRIGGERS
    assert TRIGGER not in T.CONTINUATION_TRIGGERS


def test_while_a_skill_run_runs_with_the_switch_on_the_owner_tier_routes_stay_open():
    """Read from the ledger, as the agent key's routes are: the same answer as
    a visitor's own turn at any other door."""
    on = World(visitor_shell=True)
    on.get_running_turn_attribution = lambda agent: [_row()]
    assert T.running_turn_restricts(on, AGENT) is False
    off = World(visitor_shell=False)
    off.get_running_turn_attribution = lambda agent: [_row()]
    assert T.running_turn_restricts(off, AGENT) is True


# ---------------------------------------------------------------------------
# on a real database: the row as `execute_task` writes it
# ---------------------------------------------------------------------------

OWNER, OWNER_EMAIL = "zsk-owner", "zsk-owner@example.com"
RUNNER = "zsk-runner"


@pytest.fixture
def runner(db_backend):  # noqa: F811 - the harness fixture, imported above
    db.create_user(UserCreate(username=OWNER, role="admin", email=OWNER_EMAIL))
    db.create_user(UserCreate(username="zsk-mate", role="operator", email="zsk-mate@example.com"))
    db.register_agent_owner(RUNNER, OWNER)
    db.share_agent(RUNNER, OWNER, "zsk-mate@example.com")
    return SimpleNamespace(mate=db.get_user_by_username("zsk-mate")["id"])


def _write(trigger, **fields):
    return db.create_task_execution(
        agent_name=RUNNER, message="[skill] report-builder\n\ninput", triggered_by=trigger,
        fields=TaskExecutionFields(source_agent_name=CALLER, **fields)).id


@pytest.mark.parametrize("visitor_shell", [True, False], ids=["visitor_shell-on", "visitor_shell-off"])
def test_a_stored_skill_run_follows_the_runners_switch(runner, visitor_shell):
    db.set_guardrails_config(RUNNER, {"visitor_shell": visitor_shell})
    run = _write(TRIGGER)
    assert db.get_execution(run).triggered_by == TRIGGER
    tier, kind, person = T.turn_actor(db, RUNNER, run)
    assert (tier, kind, person) == VISITOR_ROW
    assert T.shell_allowed(db, RUNNER, tier, kind) is visitor_shell
    assert T.restricts_standing_work(db, RUNNER, tier, kind) is True


def test_a_stored_direct_task_and_a_shared_persons_run_keep_no_shell(runner):
    db.set_guardrails_config(RUNNER, {"visitor_shell": True})
    direct = _write("agent")
    assert T.turn_actor(db, RUNNER, direct) == NOBODYS_ROW
    for_mate = _write(TRIGGER, source_user_id=runner.mate)
    tier, kind, person = T.turn_actor(db, RUNNER, for_mate)
    assert (tier, kind, person) == ("share", "person", runner.mate)
    assert T.shell_allowed(db, RUNNER, tier, kind) is False


# ---------------------------------------------------------------------------
# the dispatch sets the `agent` row sits in
# ---------------------------------------------------------------------------

def test_it_is_autonomous_and_a_pilot_pulls_it(monkeypatch):
    """The runner may be a pull pilot: its dispatch is queued, and the module
    waits for the row's terminal. A label in no pull set would be pushed there."""
    monkeypatch.setenv("PULL_MODE_PILOT_AGENTS", "pilot-a")
    from services import pull_pilot
    from services.task_execution_service import _AUTONOMOUS_TRIGGERS

    assert TRIGGER in _AUTONOMOUS_TRIGGERS
    assert TRIGGER in pull_pilot.PULL_REACHABLE_TRIGGERS
    assert pull_pilot.pull_owns_dispatch("pilot-a", TRIGGER) is True
    assert pull_pilot.pull_owns_dispatch("not-a-pilot", TRIGGER) is False


def test_it_is_a_valid_executions_filter():
    from routers.executions import _VALID_TRIGGERS
    assert TRIGGER in _VALID_TRIGGERS


def test_analytics_counts_it_as_agent_to_agent():
    from db.schedules.analytics import _bucket_for_trigger
    assert _bucket_for_trigger(TRIGGER) == _bucket_for_trigger("agent") == "Agent-to-agent"


def test_it_never_writes_the_agents_memory():
    from services import memory_subject
    assert TRIGGER in memory_subject.NEVER_TRIGGERS
    assert TRIGGER not in memory_subject.AGENT_SCOPE_TRIGGERS
    subject = memory_subject.resolve(_row())
    assert subject.kind == memory_subject.SKIP
