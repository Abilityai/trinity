"""The `scripts` folder and the other folders an agent runs, together
(trinity-enterprise#1579).

The top-level `scripts` folder is held by name (`file_path_policy.RUN_FOLDERS`,
and where a `scripts` link leads: `run_folder_targets`). The other folders the
agent runs scripts from are worked out from its own text and its template
(`command_allow_list.run_hold`). Both doors apply both, in one place each
(the agent server's `_refuse_run_folder`, the turn guard's file-tool check):

* in a shared turn, while a `scripts` folder or a list of allowed commands
  exists, no file with a second name is written, as before; at the Files
  routes, while a list exists, the same;
* otherwise a file with a second name is not written below the owner tier
  when that name lies in the `scripts` folder, where a `scripts` link leads
  (inside the home or not), in another held folder or outside the home, rated
  as a share holder's for a key too, and is written when it lies in none of
  them;
* a path the allowed commands hold keeps their reason when a run folder
  holds it too;
* where a `scripts` link leads is held before that folder exists;
* each refusal names its own reason, and the Files list marks where a
  `scripts` link leads.

Related flows: docs/memory/feature-flows/file-browser.md,
docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_ROUTER = _REPO / "docker/base-image/agent_server/routers/files.py"
_HOOKS = _REPO / "docker/base-image/hooks"
SKILL = "---\nname: report\n---\n1. Run `python3 ops/report.py list` and read the table.\n"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _home(root: Path, *, skill: bool) -> Path:
    """`scripts/run.py`, `notes/a.md`, `data/py/report.py`; with `skill`, a skill
    that runs `ops/report.py` too."""
    home = Path(os.path.realpath(root)) / "home"
    files = [("scripts/run.py", "old\n"), ("notes/a.md", "old\n"), ("data/py/report.py", "old\n")]
    if skill:
        files += [(".claude/skills/report/SKILL.md", SKILL), ("ops/report.py", "old\n")]
    for rel, text in files:
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_text(text)
    return home


def _scripts_to(home: Path, target: Path) -> None:
    """Make `scripts` a link to `target`."""
    for child in (home / "scripts").iterdir():
        child.unlink()
    (home / "scripts").rmdir()
    (home / "scripts").symlink_to(target)


# ---- the agent server ------------------------------------------------------------------------------

@pytest.fixture(params=[False, True], ids=["scripts-only", "with-a-run-folder"])
def agent(request, tmp_path, monkeypatch):
    mod = _load("_test1579_both_agent_files", _ROUTER)
    base = _home(tmp_path, skill=request.param)
    monkeypatch.setattr(mod, "_HOME", base)
    monkeypatch.setattr(mod, "_ALLOW_LIST_PATH", str(tmp_path / "no-list.json"))
    app = FastAPI()
    app.include_router(mod.router)
    return SimpleNamespace(mod=mod, base=base, root=Path(os.path.realpath(tmp_path)), client=TestClient(app))


def _put(agent, path, tier):
    return agent.client.put("/api/files", params={"path": path, "tier": tier}, json={"content": "new"})


@pytest.mark.parametrize("tier", ["share", "key"])
def test_the_agent_server_refuses_a_second_name_of_a_script_in_the_scripts_folder(agent, tier):
    os.link(agent.base / "scripts/run.py", agent.base / "notes/copy.py")
    r = _put(agent, "notes/copy.py", tier)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "hard_linked_file", r.text
    assert r.json()["detail"]["rule"] == "run_folder"
    assert (agent.base / "scripts/run.py").read_text() == "old\n"
    assert _put(agent, "notes/copy.py", "owner").status_code == 200


@pytest.mark.parametrize("tier", ["share", "key"])
def test_the_agent_server_refuses_a_second_name_where_a_scripts_link_leads(agent, tier):
    _scripts_to(agent.base, agent.base / "data/py")
    os.link(agent.base / "data/py/report.py", agent.base / "notes/copy.py")
    r = _put(agent, "notes/copy.py", tier)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "hard_linked_file", r.text
    assert (agent.base / "data/py/report.py").read_text() == "old\n"


def test_the_agent_server_refuses_a_second_name_outside_the_home_where_a_scripts_link_leads(agent):
    elsewhere = agent.root / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "report.py").write_text("old\n")
    _scripts_to(agent.base, elsewhere)
    os.link(elsewhere / "report.py", agent.base / "notes/copy.py")
    r = _put(agent, "notes/copy.py", "share")
    assert r.status_code == 403 and r.json()["detail"]["code"] == "hard_linked_file", r.text
    assert (elsewhere / "report.py").read_text() == "old\n"


def test_the_agent_server_writes_a_file_whose_names_are_all_open(agent):
    os.link(agent.base / "notes/a.md", agent.base / "notes/b.md")
    assert _put(agent, "notes/b.md", "share").status_code == 200
    assert (agent.base / "notes/b.md").read_text() == "new"


# Places held by name on every agent, with or without run folders: a runner's
# cache, a `.claude` folder below the top, a shell startup file.
HELD_BY_NAME = [".cache/uv/archive-v0/pkg/mod.py", "docs/.claude/rules/style.md", ".bashrc"]


def _second_name_in(home: Path, other: str) -> Path:
    """`notes/mod.py` as a second name of `other`, with no `scripts` folder."""
    (home / "scripts/run.py").unlink()
    (home / "scripts").rmdir()
    (home / other).parent.mkdir(parents=True, exist_ok=True)
    (home / other).write_text("old\n")
    os.link(home / other, home / "notes/mod.py")
    return home / "notes/mod.py"


@pytest.mark.parametrize("tier", ["share", "key"])
@pytest.mark.parametrize("other", HELD_BY_NAME)
def test_the_agent_server_refuses_a_second_name_of_a_file_held_by_name(agent, tier, other):
    _second_name_in(agent.base, other)
    r = _put(agent, "notes/mod.py", tier)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "hard_linked_file", r.text
    assert (agent.base / other).read_text() == "old\n"
    assert _put(agent, "notes/mod.py", "owner").status_code == 200


LISTED = "resources/search/run.sh"


def _allow(home: Path, acl, monkeypatch, owner, attr) -> None:
    """A list of allowed commands that runs `resources/search/run.sh`."""
    (home / LISTED).parent.mkdir(parents=True, exist_ok=True)
    (home / LISTED).write_text("echo\n")
    where = str(home.parent / "allowed.json")
    acl.write({"seq": 1, "entries": [{"program": LISTED, "script": None, "options": []}]}, where)
    monkeypatch.setattr(owner, attr, where)


def _skill_runs_the_command(home: Path) -> None:
    """A skill that runs the listed command too, so a run folder holds its folder as well."""
    (home / ".claude/skills/search/SKILL.md").parent.mkdir(parents=True, exist_ok=True)
    (home / ".claude/skills/search/SKILL.md").write_text(f"---\nname: search\n---\nRun `bash {LISTED}`.\n")


@pytest.mark.parametrize("tier", ["share", "key"])
def test_while_commands_are_allowed_the_agent_server_writes_no_file_with_a_second_name(agent, monkeypatch, tier):
    _allow(agent.base, agent.mod._allow_list, monkeypatch, agent.mod, "_ALLOW_LIST_PATH")
    os.link(agent.base / "notes/a.md", agent.base / "notes/b.md")
    r = _put(agent, "notes/b.md", tier)
    assert r.status_code == 403 and r.json()["detail"] == agent.mod._HARD_LINK_REFUSAL, r.text
    assert (agent.base / "notes/a.md").read_text() == "old\n"
    assert _put(agent, "notes/b.md", "owner").status_code == 200


@pytest.mark.parametrize("other", ["CLAUDE.md", ".claude/skills/plain/SKILL.md", "template.yaml"])
def test_a_key_is_refused_a_second_name_of_a_file_a_share_holder_may_not_write(agent, other):
    (agent.base / other).parent.mkdir(parents=True, exist_ok=True)
    (agent.base / other).write_text("old\n")
    os.link(agent.base / other, agent.base / "notes/c.md")
    r = _put(agent, "notes/c.md", "key")
    assert r.status_code == 403 and r.json()["detail"]["code"] == "hard_linked_file", r.text
    assert (agent.base / other).read_text() == "old\n"


def test_a_path_the_allowed_commands_hold_keeps_their_reason_at_the_agent_server(agent, monkeypatch):
    _allow(agent.base, agent.mod._allow_list, monkeypatch, agent.mod, "_ALLOW_LIST_PATH")
    _skill_runs_the_command(agent.base)
    r = _put(agent, "resources/search/new.py", "share")
    assert r.status_code == 403 and r.json()["detail"] == agent.mod._COMMAND_FOLDER_REFUSAL, r.text
    if (agent.base / "ops").exists():   # a folder only the skill runs keeps its own reason
        assert _put(agent, "ops/new.py", "share").json()["detail"] == agent.mod._RUN_FILES_REFUSAL


@pytest.mark.parametrize("tier", ["share", "key"])
def test_where_a_scripts_link_leads_is_held_before_it_exists(agent, tier):
    (agent.base / "scripts/run.py").unlink()
    (agent.base / "scripts").rmdir()
    (agent.base / "scripts").symlink_to(agent.base / "notes/later")
    r = _put(agent, "notes/later/x.py", tier)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "run_folder", r.text
    assert not (agent.base / "notes/later").exists()
    assert _put(agent, "notes/a.md", tier).status_code == 200


def test_each_refusal_names_its_own_reason(agent):
    scripts = _put(agent, "scripts/new.py", "share").json()["detail"]
    assert scripts == agent.mod._RUN_FOLDER_REFUSAL and "scripts folder" in scripts["message"]
    if (agent.base / "ops").exists():
        other = _put(agent, "ops/new.py", "share").json()["detail"]
        assert other == agent.mod._RUN_FILES_REFUSAL and other["code"] == "run_folder"


def test_the_list_marks_where_a_scripts_link_leads(agent):
    _scripts_to(agent.base, agent.base / "data/py")
    listed = agent.client.get("/api/files", params={"path": str(agent.base)}).json()
    assert str(agent.base / "data/py") in listed["run_folders"]
    assert str(agent.base / "notes") not in listed["run_folders"]


# ---- the turn guard --------------------------------------------------------------------------------

@pytest.fixture(scope="module")
def hook_mod():
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(_HOOKS))
        lib = _load("lib", _HOOKS / "lib.py")
        mp.setitem(sys.modules, "lib", lib)
        mp.setitem(sys.modules, "file_path_policy", _load("file_path_policy", _HOOKS / "file_path_policy.py"))
        mp.setitem(sys.modules, "command_allow_list", _load("command_allow_list", _HOOKS / "command_allow_list.py"))
        yield _load("_turn_tier_guard_1579_both", _HOOKS / "turn-tier-guard.py"), lib


@pytest.fixture(params=[False, True], ids=["scripts-only", "with-a-run-folder"])
def world(request, hook_mod, tmp_path, monkeypatch):
    hook, lib = hook_mod
    home = _home(tmp_path, skill=request.param)
    monkeypatch.setattr(hook, "HOME", str(home))
    monkeypatch.setattr(hook, "ALLOW_LIST_PATH", str(tmp_path / "no-list.json"))
    events = []
    monkeypatch.setattr(lib, "log_event", lambda event, **fields: events.append((event, fields)))
    monkeypatch.setattr(hook, "log_event", lambda event, **fields: events.append((event, fields)))
    return SimpleNamespace(hook=hook, home=home, root=Path(os.path.realpath(tmp_path)), events=events)


def write(w, monkeypatch, capsys, path, *, tier="share"):
    """(exit code, what the agent is told)."""
    hook = w.hook
    data = {"tool_name": "Write", "tool_input": {"file_path": str(path), "content": "x"}, "cwd": str(w.home)}
    monkeypatch.setattr(hook, "read_stdin_json", lambda: data)
    monkeypatch.setattr(hook, "read_environ", lambda pid: (
        {"TRINITY_EXECUTION_ID": "exec-1"} if pid != 1 else {"AGENT_NAME": "agent-a", "TRINITY_MCP_API_KEY": "k"}))
    monkeypatch.setattr(hook, "ask_turn", lambda container, agent, run_: hook.Turn((tier, False, "person", None)))
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        hook.run_hook(hook.main)
    return exc.value.code, capsys.readouterr().err


def last_deny(w):
    return [fields for event, fields in w.events if event == "deny"][-1]


def test_a_shared_turn_does_not_write_a_second_name_of_a_script_in_the_scripts_folder(world, monkeypatch, capsys):
    os.link(world.home / "scripts/run.py", world.home / "notes/copy.py")
    assert write(world, monkeypatch, capsys, world.home / "notes/copy.py")[0] == 2
    assert last_deny(world)["rule"] == "hard_linked_file"
    assert write(world, monkeypatch, capsys, world.home / "notes/copy.py", tier="owner")[0] == 0


def test_a_shared_turn_does_not_write_a_second_name_where_a_scripts_link_leads(world, monkeypatch, capsys):
    _scripts_to(world.home, world.home / "data/py")
    os.link(world.home / "data/py/report.py", world.home / "notes/copy.py")
    assert write(world, monkeypatch, capsys, world.home / "notes/copy.py")[0] == 2


def test_a_shared_turn_does_not_write_a_second_name_outside_the_home_where_a_scripts_link_leads(
        world, monkeypatch, capsys):
    elsewhere = world.root / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "report.py").write_text("old\n")
    _scripts_to(world.home, elsewhere)
    os.link(elsewhere / "report.py", world.home / "notes/copy.py")
    assert write(world, monkeypatch, capsys, world.home / "notes/copy.py")[0] == 2
    assert last_deny(world)["rule"] == "hard_linked_file"


def test_while_a_scripts_folder_exists_a_shared_turn_writes_no_file_with_a_second_name(world, monkeypatch, capsys):
    os.link(world.home / "notes/a.md", world.home / "notes/b.md")
    assert write(world, monkeypatch, capsys, world.home / "notes/b.md")[0] == 2
    assert last_deny(world)["rule"] == "hard_linked_file"
    assert (world.home / "notes/a.md").read_text() == "old\n"
    assert write(world, monkeypatch, capsys, world.home / "notes/b.md", tier="owner")[0] == 0


def _no_scripts_folder(home: Path) -> None:
    (home / "scripts/run.py").unlink()
    (home / "scripts").rmdir()


def test_while_commands_are_allowed_a_shared_turn_writes_no_file_with_a_second_name(world, monkeypatch, capsys):
    _no_scripts_folder(world.home)
    _allow(world.home, sys.modules["command_allow_list"], monkeypatch, world.hook, "ALLOW_LIST_PATH")
    os.link(world.home / "notes/a.md", world.home / "notes/b.md")
    assert write(world, monkeypatch, capsys, world.home / "notes/b.md")[0] == 2
    assert last_deny(world)["rule"] == "hard_linked_file"
    assert write(world, monkeypatch, capsys, world.home / "notes/b.md", tier="owner")[0] == 0


def test_without_a_list_or_scripts_folder_a_shared_turn_writes_a_file_whose_names_are_all_open(
        world, monkeypatch, capsys):
    _no_scripts_folder(world.home)
    os.link(world.home / "notes/a.md", world.home / "notes/b.md")
    assert write(world, monkeypatch, capsys, world.home / "notes/b.md")[0] == 0


@pytest.mark.parametrize("other", HELD_BY_NAME)
def test_a_shared_turn_does_not_write_a_second_name_of_a_file_held_by_name(world, monkeypatch, capsys, other):
    copy = _second_name_in(world.home, other)
    assert write(world, monkeypatch, capsys, copy)[0] == 2
    assert last_deny(world)["rule"] == "hard_linked_file"
    assert (world.home / other).read_text() == "old\n"
    assert write(world, monkeypatch, capsys, copy, tier="owner")[0] == 0


def test_a_path_the_allowed_commands_hold_keeps_their_sentence_in_a_shared_turn(world, monkeypatch, capsys):
    _allow(world.home, sys.modules["command_allow_list"], monkeypatch, world.hook, "ALLOW_LIST_PATH")
    _skill_runs_the_command(world.home)
    code, said = write(world, monkeypatch, capsys, world.home / "resources/search/new.py")
    assert code == 2 and world.hook.COMMAND_FOLDER_OWNER_ONLY in said
    assert last_deny(world)["code"] == "owner_only_command_folder"
    if (world.home / "ops").exists():   # a folder only the skill runs keeps its own sentence
        code, said = write(world, monkeypatch, capsys, world.home / "ops/new.py")
        assert code == 2 and world.hook.RUN_FILES_OWNER_ONLY in said


def test_a_shared_turn_does_not_write_where_a_scripts_link_leads_before_it_exists(world, monkeypatch, capsys):
    (world.home / "scripts/run.py").unlink()
    (world.home / "scripts").rmdir()
    (world.home / "scripts").symlink_to(world.home / "notes/later")
    code, said = write(world, monkeypatch, capsys, world.home / "notes/later/x.py")
    assert code == 2 and world.hook.RUN_FOLDER_OWNER_ONLY in said
    assert write(world, monkeypatch, capsys, world.home / "notes/a.md")[0] == 0


def test_a_shared_turn_is_told_which_folder_refused_it(world, monkeypatch, capsys):
    code, said = write(world, monkeypatch, capsys, world.home / "scripts/new.py")
    assert code == 2 and world.hook.RUN_FOLDER_OWNER_ONLY in said
    assert last_deny(world)["code"] == "owner_only_run_folder"
    if (world.home / "ops").exists():
        code, said = write(world, monkeypatch, capsys, world.home / "ops/new.py")
        assert code == 2 and world.hook.RUN_FILES_OWNER_ONLY in said
        assert world.hook.RUN_FOLDER_OWNER_ONLY not in said
        assert last_deny(world)["code"] == "owner_only_run_folder"
