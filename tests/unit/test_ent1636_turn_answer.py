"""Whom the owner's list of files and tools binds (trinity-enterprise#1636).

Every turn except the owner's own (and an admin's). The turn-tier answer says so
(`bound`), names the list a bound turn must hold (`denied_rev`), turns file
mentions off for it, and refuses the whole turn on a runtime that cannot hold a
single path. `shell_allowed` does not change: other rules read it.

Real rows on a real database.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

_BACKEND = Path(__file__).resolve().parents[2] / "src" / "backend"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from db.write_params import ExecutionSource, TaskExecutionFields  # noqa: E402
from db_harness import db_backend  # noqa: E402,F401

from database import db  # noqa: E402
from db_models import ScheduleCreate, UserCreate  # noqa: E402
from services import denied_access as rules  # noqa: E402
from services import docker_service, file_mentions  # noqa: E402
from services import turn_tier_service as T  # noqa: E402

pytestmark = pytest.mark.unit

TEXT = "Summarise my week"
LIST = {"seq": 3, "paths": ["ledger"], "tools": ["WebFetch"]}
REV = rules.revision(["ledger"], ["WebFetch"])


@pytest.fixture
def world(db_backend, monkeypatch):  # noqa: F811
    s = uuid.uuid4().hex[:8]
    people = {who: f"{who}-{s}@example.com" for who in ("owner", "mate", "admin", "seated", "member", "far")}
    for who, email in people.items():
        db.create_user(UserCreate(username=email, email=email, role="admin" if who == "admin" else "creator"))
    agent, hub = f"kept-{s}", f"hub-{s}"
    for name in (agent, hub):
        db.register_agent_owner(name, people["owner"])
    for who in ("mate", "seated", "member"):
        db.share_agent(agent, people["owner"], people[who])
    ids = {who: db.get_user_by_username(email)["id"] for who, email in people.items()}
    monkeypatch.setattr(T, "_seat_reach_provider",
                        lambda _db, uid, name: uid == ids["seated"] and name == agent)
    monkeypatch.setattr(T, "_person_tier_provider",
                        lambda _db, uid, name: uid == ids["member"] and name == agent)
    runtime = {"is": "claude-code"}
    monkeypatch.setattr(docker_service, "read_agent_runtime", lambda name: runtime["is"])
    return SimpleNamespace(agent=agent, hub=hub, email=people, ids=ids, runtime=runtime)


def _keep(w, held=LIST, **other):
    db.set_guardrails_config(w.agent, {rules.CONFIG_KEY: held, **other})


def _turn(w, trigger, who=None, **fields):
    if who:
        fields["source_user_id"] = w.ids[who]
    return db.create_task_execution(agent_name=w.agent, message=TEXT, triggered_by=trigger,
                                    fields=TaskExecutionFields(**fields)).id


def _answer(w, eid):
    return T.turn_tier_answer(db, w.agent, eid)


def _schedule_run(w, who):
    schedule = db.create_schedule(w.agent, w.email[who], ScheduleCreate(
        name="weekly", cron_expression="0 9 * * 1", message=TEXT))
    return db.create_schedule_execution(schedule.id, w.agent, TEXT, triggered_by="schedule").id


TURNS = {
    "owner": (lambda w: _turn(w, "chat", "owner"), "owner", None, False),
    "admin": (lambda w: _turn(w, "chat", "admin"), "owner", None, False),
    "owner_schedule": (lambda w: _schedule_run(w, "owner"), "owner", None, False),
    "reminder": (lambda w: _turn(w, "reminder"), "owner", None, False),
    "seat": (lambda w: _turn(w, "chat", "seated"), "owner", "seat", True),
    "seat_schedule": (lambda w: _schedule_run(w, "seated"), "owner", "seat", True),
    "member": (lambda w: _turn(w, "chat", "member"), "owner", "member", True),
    "delegated": (lambda w: _turn(w, "agent", "far", source_agent_name=w.hub), "owner", "delegated", True),
    "shared": (lambda w: _turn(w, "chat", "mate"), "share", "person", True),
    "shared_schedule": (lambda w: _schedule_run(w, "mate"), "share", "person", True),
    "visitor": (lambda w: _turn(w, "telegram"), "share", "visitor", True),
}


LOSES_IT = ("seat", "seat_schedule", "member", "delegated")


@pytest.mark.parametrize("name", TURNS)
def test_every_turn_but_the_owners_own_is_bound(world, name):
    make, tier, kind, bound = TURNS[name]
    _keep(world)
    answer = _answer(world, make(world))
    assert (answer["tier"], answer["kind"]) == (tier, kind)
    assert answer["bound"] is bound
    assert answer.get("denied_rev") == (REV if bound else None)


def test_a_turn_an_admins_agent_hands_over_is_bound(world):
    """The role is the admin's own: their agent's key does not carry it here."""
    _keep(world)
    crew = f"crew-{uuid.uuid4().hex[:8]}"
    db.register_agent_owner(crew, world.email["admin"])
    key = db.create_agent_mcp_api_key(crew, world.email["admin"])
    eid = _turn(world, "agent", "admin", source_agent_name=crew, source_mcp_key_id=key.id)
    answer = _answer(world, eid)
    assert answer["bound"] is True and answer["denied_rev"] == REV and answer["mentions"] is False
    db.update_execution_status(eid, "running")
    assert T.running_turn_is_bound(db, world.agent) is True


def test_a_continuation_stands_as_the_turn_it_continues(world):
    _keep(world)
    for who, bound in (("owner", False), ("seated", True)):
        root = _turn(world, "chat", who)
        assert _answer(world, _turn(world, "caller_wake", continues_execution_id=root))["bound"] is bound


@pytest.mark.parametrize("tier, kind, bound", [
    (T.OWNER, None, False), (T.OWNER, T.SEAT, True), (T.OWNER, "a_kind_added_later", True),
    (T.SHARE, T.PERSON, True), (T.UNKNOWN, None, True), (None, None, True)])
def test_what_is_not_the_owners_own_is_bound(tier, kind, bound):
    assert T.deny_list_binds(tier, kind) is bound


def test_the_visitor_shell_does_not_free_a_visitor(world):
    _keep(world, **{T.VISITOR_SHELL_KEY: True})
    answer = _answer(world, _turn(world, "telegram"))
    assert answer["shell"] is True and answer["denied_rev"] == REV


@pytest.mark.parametrize("held", [None, {"seq": 4, "paths": [], "tools": []}])
def test_without_entries_only_the_rating_is_said(world, held):
    if held is not None:
        _keep(world, held)
    world.runtime["is"] = "codex"
    answer = _answer(world, _turn(world, "chat", "seated"))
    assert answer["bound"] is True and "denied_rev" not in answer
    assert answer["shell"] is True and answer["mentions"] is True


@pytest.mark.parametrize("held", ["text", {"paths": ["a"]}, {"seq": 1, "paths": [1], "tools": []}])
def test_a_list_nobody_can_read_binds_as_one_no_copy_matches(world, held):
    _keep(world, held)
    answer = _answer(world, _turn(world, "chat", "seated"))
    assert answer["denied_rev"] == "unknown" and answer["mentions"] is False
    assert "denied_rev" not in _answer(world, _turn(world, "chat", "owner"))


# ---- a runtime that cannot hold a path ---------------------------------------------------

@pytest.mark.parametrize("runtime", ["codex", "gemini-cli", "gemini", "opencode", "one_added_later", None])
def test_a_bound_turn_does_not_run_where_nothing_can_hold_a_path(world, runtime):
    _keep(world)
    world.runtime["is"] = runtime
    for name, (make, _, _, bound) in TURNS.items():
        answer = _answer(world, make(world))
        assert answer["shell"] is (not bound), name
        # A shared person has no shell anyway: removing the list would not help.
        assert answer.get("reason") == ("denied_access" if name in LOSES_IT else None), name


def test_on_claude_code_a_seat_keeps_the_shell(world):
    _keep(world)
    for runtime in ("claude-code", "claude"):
        world.runtime["is"] = runtime
        answer = _answer(world, _turn(world, "chat", "seated"))
        assert answer["shell"] is True and "reason" not in answer


def test_the_shell_rule_itself_does_not_change(world):
    """Memory and standing work read it: a False there would open shared notes."""
    _keep(world)
    world.runtime["is"] = "codex"
    assert T.shell_allowed(db, world.agent, T.OWNER, T.SEAT) is True


# ---- files a message mentions ---------------------------------------------------------------

@pytest.mark.parametrize("make", [lambda w: _turn(w, "chat", "seated"), lambda w: _schedule_run(w, "seated")])
def test_a_seated_persons_mentions_open_nothing_while_a_list_exists(world, make):
    eid = make(world)
    assert _answer(world, eid)["mentions"] is True
    _keep(world)
    assert _answer(world, eid)["mentions"] is False
    sent = file_mentions.payload_for_agent(db, world.agent, eid, {"message": "read @notes.txt"})
    assert sent["message"] == "read \\@notes.txt"


@pytest.mark.parametrize("who", ["owner", "admin"])
def test_the_owners_own_mentions_keep_working(world, who):
    _keep(world)
    eid = _turn(world, "chat", who)
    assert _answer(world, eid)["mentions"] is True
    payload = {"message": "read @notes.txt"}
    assert file_mentions.payload_for_agent(db, world.agent, eid, payload) is payload


# ---- work that later runs as the owner ----------------------------------------------------------

@pytest.mark.parametrize("name", TURNS)
def test_a_bound_turn_leaves_no_work_that_runs_as_the_owner(world, name):
    make, tier, kind, bound = TURNS[name]
    _keep(world)
    assert T.may_not_leave_standing_work(db, world.agent, tier, kind) is bound


def test_without_a_list_a_member_still_may(world):
    assert T.may_not_leave_standing_work(db, world.agent, T.OWNER, "member") is False
    assert T.may_not_leave_standing_work(db, world.agent, T.OWNER, T.SEAT) is True


def test_a_running_members_turn_holds_the_agents_key(world):
    import dependencies as dep
    key = SimpleNamespace(mcp_scope="agent", agent_name=world.agent, id=world.ids["owner"],
                          username=world.email["owner"], role="creator")
    eid = _turn(world, "chat", "member")
    db.update_execution_status(eid, "running")
    assert dep.restricted_agent_turn(key, standing_work=True) is False
    _keep(world)
    assert dep.restricted_agent_turn(key, standing_work=True) is True
    assert T.restricts_standing_work(db, world.agent, T.OWNER, "member") is False   # memory reads this one
