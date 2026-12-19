"""A shared person's turn does not change the files the agent runs
(trinity-enterprise#1579).

Drives `docker/base-image/hooks/turn-tier-guard.py` the way Claude Code does
(stdin JSON, exit 0 = allow, 2 = deny) against a temp home, with the platform's
answer stubbed. The agent holds no allowed commands here: the folders come from
its own text and its template's `runs:` list alone.

What it holds:
  * a file tool that would change a run folder asks the platform whose turn it
    is: the owner's goes on, a shared person's is refused with the owner-only
    text, and reading stays open;
  * a path outside every run folder costs no lookup, as before;
  * when the folders cannot be worked out, a shared turn writes only to
    `uploads/` and the temp folder.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_HOOKS = _REPO / "docker/base-image/hooks"
SKILL = "---\nname: report\n---\n1. Run `python3 ops/report.py list` and read the table.\n"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mods():
    """The hook as the image runs it, with its three imports served from the repo copies."""
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(_HOOKS))
        lib = _load("lib", _HOOKS / "lib.py")
        acl = _load("command_allow_list", _HOOKS / "command_allow_list.py")
        mp.setitem(sys.modules, "lib", lib)
        mp.setitem(sys.modules, "file_path_policy", _load("file_path_policy", _HOOKS / "file_path_policy.py"))
        mp.setitem(sys.modules, "command_allow_list", acl)
        yield _load("_turn_tier_guard_1579", _HOOKS / "turn-tier-guard.py"), lib, acl


@pytest.fixture
def world(mods, tmp_path, monkeypatch):
    """A temp home whose one skill runs `ops/report.py`, and no list of allowed commands."""
    hook, lib, acl = mods
    home = Path(os.path.realpath(tmp_path)) / "home"
    for rel, text in ((".claude/skills/report/SKILL.md", SKILL), ("ops/report.py", "print('ok')\n"),
                      ("notes/a.md", "a\n"), ("sites/a/package.json", "{}\n")):
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_text(text)
    (home / "notes/l").symlink_to(home / "ops")
    monkeypatch.setattr(hook, "HOME", str(home))
    monkeypatch.setattr(hook, "ALLOW_LIST_PATH", str(tmp_path / "no-list.json"))
    events = []
    monkeypatch.setattr(lib, "log_event", lambda event, **fields: events.append((event, fields)))
    monkeypatch.setattr(hook, "log_event", lambda event, **fields: events.append((event, fields)))

    class World:
        pass
    w = World()
    w.hook, w.acl, w.home, w.events = hook, acl, home, events
    return w


def call(w, monkeypatch, capsys, tool, tool_input, *, tier="share", kind="person", run_id="exec-1", cwd=None):
    """(exit code, what the agent is told, whether the platform was asked)."""
    hook = w.hook
    asked = []
    data = {"tool_name": tool, "tool_input": tool_input, "cwd": cwd or str(w.home)}
    monkeypatch.setattr(hook, "read_stdin_json", lambda: data)
    monkeypatch.setattr(hook, "read_environ", lambda pid: (
        {"TRINITY_EXECUTION_ID": run_id} if run_id else {}) if pid != 1 else
        {"AGENT_NAME": "agent-a", "TRINITY_MCP_API_KEY": "k"})

    def fake_turn(container, agent, run_):
        asked.append(run_)
        return hook.Turn((tier, False, kind, None))
    monkeypatch.setattr(hook, "ask_turn", fake_turn)
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        hook.run_hook(hook.main)
    return exc.value.code, capsys.readouterr().err, bool(asked)


def write(w, monkeypatch, capsys, rel, tool="Write", **kw):
    key = "notebook_path" if tool == "NotebookEdit" else "file_path"
    path = rel if kw.pop("as_typed", False) else f"{w.home}/{rel}"
    return call(w, monkeypatch, capsys, tool, {key: path, "content": "x"}, **kw)


def last_deny(w):
    return [fields for event, fields in w.events if event == "deny"][-1]


@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit", "NotebookEdit"])
@pytest.mark.parametrize("rel", ["ops/report.py", "ops/helper.py", "ops/lib/util.py",
                                 "notes/l/report.py",              # a link into the folder
                                 "package.json", "bin/tool"])
def test_a_shared_turn_does_not_change_a_run_folder(world, monkeypatch, capsys, tool, rel):
    code, said, asked = write(world, monkeypatch, capsys, rel, tool=tool)
    assert code == 2 and asked
    assert world.hook.OWNER_ONLY in said
    assert last_deny(world)["code"] == "owner_only_run_folder"


@pytest.mark.parametrize("kind", ["person", "visitor", None])
def test_every_turn_rated_below_the_owner_is_held(world, monkeypatch, capsys, kind):
    assert write(world, monkeypatch, capsys, "ops/report.py", kind=kind)[0] == 2


def test_a_relative_path_is_read_in_the_home_and_in_the_working_folder(world, monkeypatch, capsys):
    assert write(world, monkeypatch, capsys, "ops/report.py", as_typed=True)[0] == 2
    assert write(world, monkeypatch, capsys, "report.py", as_typed=True, cwd=f"{world.home}/ops")[0] == 2
    assert write(world, monkeypatch, capsys, " ops/report.py ", as_typed=True)[0] == 2


def test_the_owners_turn_changes_it(world, monkeypatch, capsys):
    code, _, asked = write(world, monkeypatch, capsys, "ops/report.py", tier="owner")
    assert code == 0 and asked


def test_with_no_platform_turn_nothing_is_held(world, monkeypatch, capsys):
    """A terminal or a manual shell: owner-only surfaces."""
    assert write(world, monkeypatch, capsys, "ops/report.py", run_id="")[0] == 0


def test_an_unanswered_check_refuses(world, monkeypatch, capsys):
    code, said, _ = write(world, monkeypatch, capsys, "ops/report.py", tier="unreachable")
    assert code == 2 and world.hook.COULD_NOT_CHECK in said


@pytest.mark.parametrize("rel", ["notes/a.md", "notes/new.md", "sites/a/package.json", "uploads/brief.txt"])
def test_a_path_outside_every_run_folder_costs_no_lookup(world, monkeypatch, capsys, rel):
    code, _, asked = write(world, monkeypatch, capsys, rel)
    assert code == 0 and not asked


def test_reading_a_run_folder_stays_open(world, monkeypatch, capsys):
    code, _, asked = call(world, monkeypatch, capsys, "Read", {"file_path": f"{world.home}/ops/report.py"})
    assert code == 0 and not asked


def test_with_no_script_named_the_same_folder_is_ordinary(world, monkeypatch, capsys):
    (world.home / ".claude/skills/report/SKILL.md").write_text("Read the notes and answer.\n")
    code, _, asked = write(world, monkeypatch, capsys, "ops/report.py")
    assert code == 0 and not asked


def test_a_folder_the_template_declares_is_held(world, monkeypatch, capsys):
    assert write(world, monkeypatch, capsys, "sites/a/package.json")[0] == 0
    (world.home / "template.yaml").write_text("name: a\nruns: [sites/]\n")
    code, said, asked = write(world, monkeypatch, capsys, "sites/a/package.json")
    assert code == 2 and asked and world.hook.OWNER_ONLY in said
    assert write(world, monkeypatch, capsys, "sites/b/app/page.tsx")[0] == 2
    assert write(world, monkeypatch, capsys, "notes/a.md")[0] == 0


def test_a_file_with_a_second_name_is_not_written(world, monkeypatch, capsys):
    os.link(world.home / "ops/report.py", world.home / "notes/copy.py")
    code, _, asked = write(world, monkeypatch, capsys, "notes/copy.py")
    assert code == 2 and asked
    assert last_deny(world)["rule"] == "hard_linked_file"
    assert write(world, monkeypatch, capsys, "notes/copy.py", tier="owner")[0] == 0


def test_a_declaration_that_cannot_be_read_holds_every_file_and_says_why(world, monkeypatch, capsys):
    (world.home / "template.yaml").write_text("runs: ops/ and more\n")
    code, said, asked = write(world, monkeypatch, capsys, "notes/a.md")
    assert code == 2 and asked and world.hook.OWNER_ONLY in said
    assert world.acl.run_cause_text("declaration") in said
    assert last_deny(world)["rule"] == "run_folder" and last_deny(world)["cause"] == "declaration"
    assert ("run_folders_unknown", {"error": "declaration"}) in world.events
    for rel in ("uploads/brief.txt", ".tmp/scratch.txt"):
        assert write(world, monkeypatch, capsys, rel)[0] == 2, rel
    assert write(world, monkeypatch, capsys, "notes/a.md", tier="owner")[0] == 0


def test_a_scan_that_fails_holds_every_file(world, monkeypatch, capsys):
    def broken(*a, **k):
        raise RuntimeError("boom")
    monkeypatch.setattr(world.acl, "run_scan", broken)
    code, said, _ = write(world, monkeypatch, capsys, "notes/a.md")
    assert code == 2 and world.acl.run_cause_text("unreadable") in said
    assert ("run_folders_unknown", {"error": "RuntimeError"}) in world.events
    assert write(world, monkeypatch, capsys, "uploads/brief.txt")[0] == 2
    assert write(world, monkeypatch, capsys, "notes/a.md", tier="owner")[0] == 0


def test_a_script_in_the_home_leaves_a_shared_turn_uploads_and_the_temp_folder(world, monkeypatch, capsys):
    (world.home / ".claude/skills/report/SKILL.md").write_text("Run `python3 main.py`.\n")
    (world.home / "main.py").write_text("print('ok')\n")
    for rel in ("main.py", "helper.py", "notes/a.md", "venv/bin/activate"):
        code, said, asked = write(world, monkeypatch, capsys, rel)
        assert code == 2 and asked, rel
    assert world.acl.run_cause_text("home_script") in said and last_deny(world)["cause"] == "home_script"
    for rel in ("uploads/brief.txt", ".tmp/scratch.txt"):
        code, _, asked = write(world, monkeypatch, capsys, rel)
        assert code == 0 and not asked, rel


def test_a_refusal_in_a_named_run_folder_says_the_agent_runs_what_is_there(world, monkeypatch, capsys):
    code, said, _ = write(world, monkeypatch, capsys, "ops/report.py")
    assert code == 2 and said.strip().endswith(world.hook.RUN_FILES_OWNER_ONLY.strip())
    assert last_deny(world)["rule"] == "run_folder" and "cause" not in last_deny(world)


def test_a_run_of_a_shared_persons_schedule_is_told_so(world, monkeypatch, capsys):
    hook = world.hook
    schedule = {"cause": "creator_not_owner_tier", "schedule": "daily", "creator": "pat", "remedy": "take_over"}
    monkeypatch.setattr(hook, "read_stdin_json", lambda: {
        "tool_name": "Write", "tool_input": {"file_path": f"{world.home}/ops/report.py"}, "cwd": str(world.home)})
    monkeypatch.setattr(hook, "read_environ", lambda pid: {"TRINITY_EXECUTION_ID": "e"} if pid != 1 else
                        {"AGENT_NAME": "agent-a", "TRINITY_MCP_API_KEY": "k"})
    monkeypatch.setattr(hook, "ask_turn", lambda *a: hook.Turn(("share", False, "person", schedule)))
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        hook.run_hook(hook.main)
    assert exc.value.code == 2 and "scheduled task 'daily'" in capsys.readouterr().err
