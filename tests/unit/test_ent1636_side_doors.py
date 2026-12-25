"""The other ways out for what an owner keeps for themselves
(trinity-enterprise#1636): a published file, the git status, a script playbook,
a schedule on a runtime that cannot hold one path.

Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from routers import git as git_router
from routers import schedules as schedules_router
from services import agent_shared_files_service as shares
from services import command_allow_list_service, denied_access_service, docker_utils
from services import denied_access as rules
from services import script_playbook_service as playbooks
from services import turn_tier_service as T
from services.agent_service import files

pytestmark = pytest.mark.unit

A = "agent-a"
HELD = {"denied_access": {"seq": 1, "paths": ["ledger"], "tools": []}}


@pytest.fixture
def world(monkeypatch):
    w = SimpleNamespace(cfg=HELD, running=[("r1", (T.OWNER, T.SEAT, 5))], answer={"supported": True, "holds": False},
                        asked=[], extracted=[])
    db = SimpleNamespace(get_guardrails_config=lambda a, strict=False: w.cfg,
                         get_running_turn_attribution=lambda a: w.running,
                         get_file_sharing_enabled=lambda a: True)
    for module in (shares, git_router, schedules_router):
        monkeypatch.setattr(module, "db", db)
    monkeypatch.setattr(T, "_rated_rows", lambda _db, _agent, rows: rows)

    async def container(agent, command, *args):
        w.asked.append((command, args))
        return w.answer
    monkeypatch.setattr(command_allow_list_service, "run_in_container", container)

    class Reached(Exception):
        """The call got past the check, to the read of the file."""

    async def extract(agent, path):
        raise Reached
    monkeypatch.setattr(shares, "extract_from_agent", extract)
    monkeypatch.setattr(shares.turn_audience, "resolve_turn_audience", lambda *a, **k: None)
    w.reached = Reached
    return w


# ---- a published file ----------------------------------------------------------------------

def _share(**kw):
    asyncio.run(shares.create_share(A, "out.txt", **{"actor_is_agent": True, **kw}))


@pytest.mark.parametrize("answer", [{"supported": True, "holds": True}, {"failed": True}, {"supported": False}])
def test_a_file_that_leads_to_a_kept_one_is_not_published_in_a_bound_turn(world, answer):
    world.answer = answer
    with pytest.raises(HTTPException) as exc:
        _share()
    assert exc.value.status_code == 403 and "ledger" not in exc.value.detail
    (command, args), = world.asked
    assert command == denied_access_service.CONTAINER_COMMAND and args[0] == "holds"
    assert rules.from_header(args[1]) == ("ledger",) and args[2] == "/home/developer/public/out.txt"


def test_any_other_file_is(world):
    with pytest.raises(world.reached):
        _share()


@pytest.mark.parametrize("case", ["no_list", "owner_turn", "person"])
def test_who_is_not_asked(world, case):
    world.answer = {"supported": True, "holds": True}
    if case == "no_list":
        world.cfg = {}
    elif case == "owner_turn":
        world.running = [("r1", (T.OWNER, None, 1))]
    with pytest.raises(world.reached):
        _share(actor_is_agent=case != "person")
    assert world.asked == []


def test_a_ledger_that_cannot_be_read_counts_as_bound(world, monkeypatch):
    world.running = None
    monkeypatch.setattr(T, "_rated_rows", lambda *a: [])
    monkeypatch.setattr(shares.db, "get_running_turn_attribution", lambda a: 1 / 0)
    world.answer = {"supported": True, "holds": True}
    with pytest.raises(HTTPException):
        _share()


def test_the_container_says_where_a_name_leads(tmp_path):
    home = tmp_path.resolve()
    (home / "ledger").mkdir()
    (home / "public").mkdir()
    (home / "ledger/a.txt").write_text("x")
    (home / "public/own.txt").write_text("x")
    (home / "public/door").symlink_to(home / "ledger")
    os.link(home / "ledger/a.txt", home / "public/twin.txt")

    def holds(name, paths=rules.to_header(["ledger"])):
        return rules.command(["holds", paths, str(home / "public" / name)], home=str(home))["holds"]
    assert holds("door/a.txt") and holds("twin.txt") and not holds("own.txt")
    assert holds("own.txt", "%%%")


# ---- the git status -------------------------------------------------------------------------

def _status(world, monkeypatch, owner):
    async def live(_name):
        return {"git_enabled": True, "changes_count": 3, "sync_status": "pending_sync", "changes": [
            {"status": "M", "path": "ledger/a.txt"}, {"status": "R", "path": "b.txt", "orig_path": "ledger/b.txt"},
            {"status": "??", "path": "open/c.txt"}],
            "incoming_files": ["ledger/a.txt", "open/c.txt"], "incoming_overlap": ["ledger/a.txt"],
            "sync_state": {"last_error_summary": "unmerged: ledger/a.txt", "last_pull_error": None, "behind_main": 2}}
    monkeypatch.setattr(git_router, "git_service",
                        SimpleNamespace(get_agent_git_config=lambda n: None, get_git_status=live))
    monkeypatch.setattr(files, "_passes_owner_tier", lambda user, agent: owner)
    return asyncio.run(git_router.get_git_status(A, None, SimpleNamespace(username="mate")))


def test_the_git_status_leaves_kept_files_out_below_the_owner(world, monkeypatch):
    status = _status(world, monkeypatch, owner=False)
    assert [c["path"] for c in status["changes"]] == ["open/c.txt"] and status["changes_count"] == 1
    assert status["incoming_files"] == ["open/c.txt"] and status["incoming_overlap"] == []
    assert "ledger" not in str(status)
    assert status["sync_state"]["last_error_summary"] and status["sync_state"]["last_pull_error"] is None
    assert status["sync_state"]["behind_main"] == 2


def test_the_owners_git_status_is_whole(world, monkeypatch):
    assert _status(world, monkeypatch, owner=True)["changes_count"] == 3
    world.cfg = {}
    assert _status(world, monkeypatch, owner=False)["changes_count"] == 3


def _git_text(monkeypatch, owner):
    """What the other git answers say about a conflict in a kept file."""
    from routers import agents as agents_router
    from services import docker_service
    row = {"last_error_summary": "conflict: ledger/a.txt", "last_pull_error": "ledger/a.txt", "behind_main": 2}
    pulled = {"success": True, "message": "Kept ledger/a.txt", "output": " ledger/a.txt | 2 +-", "commits_behind": 1,
              "kept_local_files": ["ledger/a.txt", "open/c.txt"]}
    failed = {"success": False, "conflict_type": "merge", "message": "conflict (ledger/a.txt)"}
    monkeypatch.setattr(files, "_passes_owner_tier", lambda user, agent: owner)
    monkeypatch.setattr(git_router.db, "get_sync_state", lambda a: dict(row), raising=False)
    monkeypatch.setattr(git_router.db, "get_git_config", lambda a: None, raising=False)
    monkeypatch.setattr(agents_router, "db", SimpleNamespace(
        list_sync_health_rows=lambda names: {A: {"state": dict(row), "config": None}},
        get_guardrails_config=git_router.db.get_guardrails_config))
    monkeypatch.setattr(agents_router, "get_accessible_agents", lambda user: [{"name": A}])
    monkeypatch.setattr(docker_service, "get_agent_container", lambda a: object())

    async def quiet(*a, **k):
        return {}
    monkeypatch.setattr(git_router, "_audit_git", quiet)
    monkeypatch.setattr(git_router, "_refresh_metric_registry", quiet)
    user, answers = SimpleNamespace(username="mate"), {}
    for name, result in (("pull", pulled), ("conflict", failed)):
        async def pull(agent, strategy=None, result=result):
            return dict(result)
        monkeypatch.setattr(git_router, "git_service", SimpleNamespace(pull_from_github=pull))
        try:
            answers[name] = asyncio.run(git_router.pull_from_github(A, None, git_router.GitPullRequest(), user))
        except HTTPException as refused:
            answers[name] = (refused.status_code, refused.detail)
    answers["sync_state"] = asyncio.run(git_router.get_agent_sync_state(A, user))
    answers["sync_health"] = asyncio.run(agents_router.get_all_sync_health(user))
    return answers


def test_no_other_git_answer_names_a_kept_file_below_the_owner(world, monkeypatch):
    said = _git_text(monkeypatch, owner=False)
    assert [name for name, answer in said.items() if "ledger" in str(answer)] == []
    assert said["conflict"][0] == 409 and said["conflict"][1]
    assert said["pull"]["success"] and said["pull"]["kept_local_files"] == ["open/c.txt"]
    assert said["sync_state"]["last_error_summary"] and said["sync_state"]["behind_main"] == 2


def test_the_owner_reads_them_whole(world, monkeypatch):
    assert all("ledger" in str(answer) for answer in _git_text(monkeypatch, owner=True).values())


@pytest.mark.parametrize("tier,kept", [((T.OWNER, None, None), ()), ((T.OWNER, T.SEAT, 5), ("ledger",)),
                                       ((T.SHARE, T.PERSON, 5), ("ledger",)), (None, ("ledger",))])
def test_the_paths_kept_from_a_person(world, monkeypatch, tier, kept):
    """For a door that reads the agent's files for a person. A rating nobody can
    read keeps them."""
    monkeypatch.setattr(T, "_person_tier", lambda *a: tier if tier else 1 / 0)
    assert T.paths_kept_from(git_router.db, A, 5) == kept
    world.cfg = {}
    assert T.paths_kept_from(git_router.db, A, 5) == ()


# ---- a script playbook ------------------------------------------------------------------------

def test_a_bound_turn_runs_no_script_playbook_while_there_is_a_list(monkeypatch):
    answer = {"tier": "owner", "kind": "seat", "shell": True, "bound": True, "denied_rev": "abc"}
    monkeypatch.setattr(playbooks.turn_tier_service, "turn_tier_answer", lambda *a: answer)
    with pytest.raises(playbooks.ScriptPlaybookRefusal) as exc:
        playbooks.check_shell(A, execution_id="r1")
    assert exc.value.reason == "script_refused_tool_profile" and "owner keeps" in exc.value.detail
    del answer["denied_rev"]
    playbooks.check_shell(A, execution_id="r1")


# ---- a schedule ---------------------------------------------------------------------------------

def _enable(monkeypatch, runtime, tier=T.OWNER, kind=T.SEAT):
    async def reads(_name):
        return runtime
    monkeypatch.setattr(docker_utils, "agent_runtime_async", reads)
    monkeypatch.setattr(T, "schedule_run_tier", lambda *a: T.RunTier(tier, kind, T.CREATOR_SEATED, 5))
    asyncio.run(schedules_router._refuse_if_it_could_never_run(A, SimpleNamespace(), SimpleNamespace(lookups=None)))


def test_a_seated_persons_schedule_is_not_switched_on_where_it_could_never_run(world, monkeypatch):
    with pytest.raises(HTTPException) as exc:
        _enable(monkeypatch, "codex")
    assert exc.value.status_code == 409 and "keeps some of its files" in exc.value.detail["message"]
    _enable(monkeypatch, "claude-code")
    _enable(monkeypatch, "codex", kind=None)               # the owner's own
    world.cfg = {}
    _enable(monkeypatch, "codex")
