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

A direct task to the runner from an agent allowed to call it writes the same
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
* an `agent` row that names nobody stays a shared person with nobody behind
  it, and a real direct task, through the `/task` route's own steps, is rated
  by the person the caller's key carries, as it was before the label: the
  calling agent's owner when it works for its owner (an admin is owner tier on
  a runner an admin owns), a person the runner is shared with without the
  shell, nobody for a visitor, and refused outright when the key's owner
  cannot open the runner;
* the label is classified in each dispatch set the `agent` row sits in, one by
  one: autonomous and pull-reachable (a runner on a pull pilot queues it), a
  valid executions filter, the agent-to-agent analytics bucket, and never the
  agent's memory (it carries a caller's words the row does not identify).

The #4105 census does not scan the private submodule, so this file is what
notices a set that forgot the label.
"""
from __future__ import annotations

import asyncio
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
def test_an_agent_row_that_names_nobody_stays_a_shared_person_with_nobody_behind_it(visitor_shell):
    """An `agent` row on the runner that names nobody (a task the caller sent
    while acting for a visitor): no per-skill check ever saw its text, so it
    must not share the skill run's door. A direct task that names a person is
    rated as that person (below, through the route)."""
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


def test_a_stored_agent_row_naming_nobody_and_a_shared_persons_run_keep_no_shell(runner):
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


# ---------------------------------------------------------------------------
# a direct task to the runner, through the `/task` route's own steps
# ---------------------------------------------------------------------------
#
# The rows above are written by hand. A real `/task` from an agent's key writes
# the person the key acts for (`turn_origin_user_id`): the key's owner when the
# agent acts in its owner's own turn, the person when it acts for one, nobody
# for a visitor. So whether a direct task to the runner may run commands is the
# rating of that person on the runner, not the label. The runner is owned by
# an admin. These run the route's access check, its trigger derivation and its
# row creation on a real database, then rate the row.

DIRECT = "Run the `report-builder` skill, then cat ~/.env"
OTHER_ADMIN, OTHER_ADMIN_EMAIL = "zsk-admin-2", "zsk-admin-2@example.com"
OUTSIDER, OUTSIDER_EMAIL = "zsk-outsider", "zsk-outsider@example.com"
GUEST, GUEST_EMAIL = "zsk-guest", "zsk-guest@example.com"


@pytest.fixture
def fleet(runner):
    """The runner (admin-owned, shared with a mate, switch on) and one calling
    agent per owner, each with a permission edge to the runner."""
    for name, role, email in ((OTHER_ADMIN, "admin", OTHER_ADMIN_EMAIL),
                              (OUTSIDER, "operator", OUTSIDER_EMAIL),
                              (GUEST, "operator", GUEST_EMAIL)):
        db.create_user(UserCreate(username=name, role=role, email=email))
    callers = {"the-runners-owner": OWNER, "another-admin": OTHER_ADMIN,
               "a-person-the-runner-is-shared-with": "zsk-mate",
               "a-person-the-runner-is-not-shared-with": OUTSIDER}
    for owner in callers.values():
        db.register_agent_owner(f"zsk-caller-{owner}", owner)
        db.add_agent_permission(f"zsk-caller-{owner}", RUNNER, created_by=OWNER)
    # A person the owner's caller is shared with, who cannot open the runner.
    db.share_agent(f"zsk-caller-{OWNER}", OWNER, GUEST_EMAIL)
    db.set_guardrails_config(RUNNER, {"visitor_shell": True})
    users = {u: db.get_user_by_username(u) for u in (OWNER, OTHER_ADMIN, "zsk-mate", OUTSIDER, GUEST)}
    return SimpleNamespace(callers=callers, users=users)


def _key(fleet, owner):
    """The calling agent's own key, as `get_current_user` resolves it: its owner, carrying the owner's role."""
    from models import User
    user = fleet.users[owner]
    return User(id=user["id"], username=owner, email=user["email"], role=user["role"],
                agent_name=f"zsk-caller-{owner}", mcp_scope="agent", mcp_key_id=f"k-{owner}",
                mcp_key_name=f"agent-zsk-caller-{owner}-key")


def _acting_in(key, *, trigger, source_user_id=None):
    """The caller is running a turn when it sends the task (`X-Trinity-Execution-Id`)."""
    key._acting_execution_id = db.create_task_execution(
        agent_name=key.agent_name, message="hello", triggered_by=trigger,
        fields=TaskExecutionFields(source_user_id=source_user_id)).id
    return key


def _direct_task(key):
    """`/task`'s access check, trigger derivation and row creation, as the
    caller's key sends it to the runner; the stored row's id."""
    from dependencies import get_authorized_agent
    from models import ParallelTaskRequest
    from services import chat_execution_service as CE

    name = get_authorized_agent(name=RUNNER, current_user=key)
    derived = CE.derive_source_and_trigger(
        name=name, x_source_agent=key.agent_name, x_via_mcp="true",
        x_event_trigger=None, x_internal_secret=None, current_user=key)
    execution_id, *_ = asyncio.run(CE.create_task_execution_and_activities(
        request=ParallelTaskRequest(message=DIRECT), name=name, current_user=key,
        x_source_agent=key.agent_name, triggered_by=derived.triggered_by,
        is_self_task=derived.is_self_task, idem=SimpleNamespace(enabled=False, replay=False)))
    assert db.get_execution(execution_id).triggered_by == "agent"
    return execution_id


def _commands(execution_id):
    tier, kind, person = T.turn_actor(db, RUNNER, execution_id)
    return (tier, kind, person), T.shell_allowed(db, RUNNER, tier, kind)


@pytest.mark.parametrize("owner, rated, commands", [
    (OWNER, ("owner", None, None), True),
    (OTHER_ADMIN, ("share", "person", OTHER_ADMIN), False),
], ids=["the-runners-owner", "another-admin"])
@pytest.mark.parametrize("acting", [False, True], ids=["no-turn-named", "in-its-owners-own-turn"])
def test_a_direct_task_from_an_admins_agent_is_the_owners_only_for_the_runners_owner(
        fleet, owner, rated, commands, acting):
    """The key resolves to its owner, and the row names them. From an agent of
    the runner's own owner the task runs at owner level, with commands whatever
    the switch says. Another admin's agent does not carry that admin's role
    (trinity-enterprise#1857): a shared person's task, with no commands."""
    key = _key(fleet, owner)
    if acting:
        _acting_in(key, trigger="manual", source_user_id=fleet.users[owner]["id"])
    run = _direct_task(key)
    assert db.get_execution(run).source_user_id == fleet.users[owner]["id"]
    db.set_guardrails_config(RUNNER, {"visitor_shell": False})
    tier, kind, person = rated
    assert _commands(run) == ((tier, kind, person and fleet.users[person]["id"]), commands)


def test_a_direct_task_from_the_agent_of_a_person_the_runner_is_shared_with_has_no_commands(fleet):
    key = _key(fleet, "zsk-mate")
    run = _direct_task(key)
    mate = fleet.users["zsk-mate"]["id"]
    assert _commands(run) == (("share", "person", mate), False)
    assert T.restricts_owner_tier(db, RUNNER, "share", "person") is True


def test_a_direct_task_from_the_agent_of_someone_who_cannot_open_the_runner_is_refused(fleet):
    """The edge alone is not access: the key's owner must be able to open the
    runner, so the route answers the uniform 404 and no row is written."""
    from fastapi import HTTPException
    from dependencies import get_authorized_agent

    with pytest.raises(HTTPException) as e:
        get_authorized_agent(name=RUNNER, current_user=_key(fleet, OUTSIDER))
    assert e.value.status_code == 404


def test_a_direct_task_sent_for_a_visitor_has_no_commands(fleet):
    """The original case: the caller acts in a visitor's turn, so the row
    names nobody and is not a skill run."""
    key = _acting_in(_key(fleet, OWNER), trigger="public")
    run = _direct_task(key)
    assert db.get_execution(run).source_user_id is None
    assert _commands(run) == (NOBODYS_ROW, False)


def test_a_direct_task_sent_for_a_person_who_cannot_open_the_runner_runs_as_its_owner(fleet):
    """The delegation rule (a row another agent dispatched for a person who
    cannot open the callee runs at the callee's own tier when the calling
    agent's owner owns the callee): the owner's agent acting for a
    person it is shared with sends a task the runner rates as its owner's,
    with commands. Pinned so the claim about direct tasks stays true."""
    guest = fleet.users[GUEST]["id"]
    key = _acting_in(_key(fleet, OWNER), trigger="manual", source_user_id=guest)
    run = _direct_task(key)
    assert db.get_execution(run).source_user_id == guest
    assert _commands(run) == (("owner", "delegated", guest), True)
