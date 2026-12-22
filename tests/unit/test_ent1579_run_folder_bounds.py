"""Run folders the agent's text does not fix (trinity-enterprise#1579).

A skill often runs a script from a folder it names only in part: a variable or
a placeholder first (`python3 "$WORK/tools/check.py"`), or a `cd` to one
before it (`cd "$WORK" && python3 tools/check.py`). `command_allow_list` holds
such a script by what the text does fix, and only a script with nothing fixed
at all holds every file:

  * a fixed folder end: every folder in the home whose path ends that way, and
    everything under it (`<home>/**/tools/*`);
  * no folder fixed, a fixed name: that name anywhere in the home, and the
    folder of every file of that name (`run_dirs_at`, which the agent server
    and the hook apply to the path they decide about);
  * a `cd` to a folder named up to a placeholder: that folder, all of it;
  * a glob alone: at the top of the home.

Each case below checks both sides: what a share holder can no longer write,
and what stays open to them.
Related flow: docs/memory/feature-flows/file-browser.md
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

from services import command_allow_list as acl
from services import file_path_policy as policy

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
ALL = {".", "uploads", ".tmp"}


@pytest.fixture
def home(tmp_path):
    base = Path(os.path.realpath(tmp_path)) / "home"
    (base / ".claude/skills/report").mkdir(parents=True)
    return base


def put(home, rel, text="print('ok')\n"):
    (home / rel).parent.mkdir(parents=True, exist_ok=True)
    (home / rel).write_text(text)


def skill(home, text):
    put(home, ".claude/skills/report/SKILL.md", text)


def cause(home):
    return acl.run_hold(str(home))[1]


def share_may(home, rel, verb=policy.WRITE):
    """What a share holder may do to `rel`, decided as the agent server and the
    hook decide: with the folders of the files whose name is held."""
    path = policy.normalize(rel, str(home))
    folders = acl.run_hold(str(home), resolve=True)[0]
    return policy.decide(policy.SHARE, verb, path, str(home), run_dirs=acl.run_dirs_at(path, folders)).allowed


# ---- a folder end the text fixes ------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    'python3 "$WORK/tools/check.py"',
    "bash <workdir>/tools/check.sh",
    "node {root}/tools/check.js",
    'cd "$WORK" && python3 tools/check.py',
    'cd "$WORK"\nThen, in a later step:\n\n    python3 tools/check.py --all\n',
    'pushd "$(git rev-parse --show-toplevel)" && python3 tools/check.py',
])
def test_a_script_under_a_folder_the_text_does_not_fix_holds_every_folder_ending_the_same_way(home, text):
    skill(home, text)
    put(home, "work/a/tools/check.py")
    assert cause(home) is None
    for rel in ("tools/check.py", "tools/helper.py", "work/a/tools/helper.py", "x/y/tools/sub/helper.py",
                "x/tools"):
        assert not share_may(home, rel), rel
    for rel in ("notes/a.md", "work/a/readme.md", "x/toolsx/helper.py", "x/tool/helper.py"):
        assert share_may(home, rel), rel


def test_a_held_folder_end_is_refused_for_a_new_folder_and_a_delete_too(home):
    skill(home, 'python3 "$WORK/tools/check.py"')
    put(home, "work/a/tools/check.py")
    assert not share_may(home, "x/tools", policy.WRITE)
    assert not share_may(home, "work/a/tools/check.py", policy.DELETE)


# ---- no folder fixed, a fixed name ------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    'cd "$WORK" && python3 check.py',
    'python3 "$WORK/check.py"',
    "pushd <project> && python3 check.py",
    "cd - ; python3 check.py",
    'python3 "$OUT/<step>/check.py"',
])
def test_a_script_whose_folder_is_not_fixed_holds_its_name_and_its_folder(home, text):
    skill(home, text)
    put(home, "work/a/check.py")
    assert cause(home) is None
    for rel in ("work/a/check.py", "work/a/helper.py", "work/a/lib/helper.py", "other/check.py"):
        assert not share_may(home, rel), rel
    for rel in ("work/b/helper.py", "work/readme.md", "notes/a.md"):
        assert share_may(home, rel), rel


def test_each_of_several_such_names_holds_the_folder_it_lies_in(home):
    skill(home, 'cd "$WORK" && python3 check.py\ncd "$OUT" && node build.js\nbash "$JOBS/sync.sh"\n')
    put(home, "work/a/check.py")
    put(home, "site/b/build.js")
    put(home, "jobs/c/sync.sh")
    assert cause(home) is None
    for rel in ("work/a/helper.py", "site/b/lib/helper.js", "jobs/c/helper.sh"):
        assert not share_may(home, rel), rel
    for rel in ("work/readme.md", "site/readme.md", "notes/a.md"):
        assert share_may(home, rel), rel


@pytest.mark.parametrize("text", ['cd "$WORK" && python3 check.py', 'python3 "$WORK/check.py"'])
def test_a_held_name_directly_in_the_home_makes_the_home_a_run_folder(home, text):
    skill(home, text)
    put(home, "check.py")
    assert cause(home) == acl.RUN_HOME_SCRIPT
    assert not share_may(home, "helper.py") and share_may(home, "uploads/brief.txt")


def test_only_the_end_of_a_name_after_a_placeholder_counts_as_its_name(home):
    """A placeholder may stand for text with a slash in it, so what comes before
    it may be a folder: `report_<kind>.py` may run `report_a/b.py`."""
    skill(home, 'python3 "$OUT/report_<kind>.py"')
    put(home, "report_a/b.py")
    assert cause(home) is None
    assert not share_may(home, "report_a/helper.py")
    assert not share_may(home, "elsewhere/new.py")
    assert share_may(home, "elsewhere/new.md")


def test_every_link_on_the_way_to_a_declared_folder_is_held(home):
    """`tools` leads to `real` through `step`: whoever replaces `step` chooses
    what `tools` is, so `step` is held as well as both ends."""
    put(home, "template.yaml", "runs: [tools]\n")
    put(home, "real/run.py")
    (home / "step").symlink_to(home / "real")
    (home / "tools").symlink_to(home / "step")
    assert cause(home) is None
    for rel in ("step", "tools", "real/helper.py"):
        assert not share_may(home, rel, policy.DELETE), rel
    assert share_may(home, "notes/a.md")


# ---- a cd to a folder named up to a placeholder -----------------------------------------------------

def test_a_cd_to_a_folder_named_up_to_a_placeholder_holds_that_folder(home):
    skill(home, "cd ~/work/<run> && python3 check.py")
    assert cause(home) is None
    for rel in ("work/r1/check.py", "work/r1/helper.py", "work/r2/deep/helper.py", "work/readme.md"):
        assert not share_may(home, rel), rel
    assert share_may(home, "notes/a.md")


# ---- a glob alone ------------------------------------------------------------------------------------

def test_a_glob_alone_is_read_at_the_top_of_the_home(home):
    skill(home, "Each step: `bash run_*.sh`.")
    assert cause(home) is None
    assert not share_may(home, "run_next.sh")
    assert share_may(home, "docs/run_next.sh") and share_may(home, "notes/a.md")
    put(home, "run_all.sh")
    assert cause(home) == acl.RUN_HOME_SCRIPT


# ---- variables the text assigns ----------------------------------------------------------------------

@pytest.mark.parametrize("text, held, open_", [
    ("for f in tools/*.sh; do\n  bash \"$f\"\ndone\n", "tools/new.sh", "notes/a.md"),
    ('B="$ROOT/build.mjs"; [ -f "$B" ] || B="$ROOT/build-lite.mjs"\nnode "$B" out/\n',
     "x/build-lite.mjs", "x/build.md"),
])
def test_a_variable_the_text_assigns_is_read_as_each_value(home, text, held, open_):
    skill(home, text)
    assert cause(home) is None
    assert not share_may(home, held)
    assert share_may(home, open_)


# ---- nothing fixed: every file is held --------------------------------------------------------------

@pytest.mark.parametrize("text", [
    'bash "$1"',
    'python3 "$SCRIPT"',
    "node <file>",
    'python3 "$DIR/<name>"',
    "python3 -m $MODULE",
    'python3 "$OUT/pre$KIND"',                          # nothing fixed after the last placeholder
])
def test_a_script_word_with_nothing_fixed_holds_everything(home, text):
    skill(home, text)
    folders, why = acl.run_hold(str(home))
    assert why == acl.RUN_UNKNOWN_FOLDER
    assert {os.path.relpath(path, home) for path in folders} == ALL
    assert not share_may(home, "notes/a.md")


# ---- the reading of cd --------------------------------------------------------------------------------

def test_more_folders_than_the_limit_hold_scripts_by_name_from_there_on(home):
    skill(home, "\n".join(f"cd d{i}" for i in range(acl.RUN_MOVES_MAX + 5)) + "\npython3 check.py\n")
    put(home, "d40/check.py")
    assert cause(home) is None
    for rel in ("d40/helper.py", "d3/check.py", "zz/check.py"):
        assert not share_may(home, rel), rel
    assert share_may(home, "q/helper.py")


def test_a_word_that_starts_like_a_cd_option_in_prose_is_prose(home):
    skill(home, "Open a worktree instead of `cd`-ing to the shared checkout.\n\npython3 tools/check.py\n")
    folders, why = acl.run_hold(str(home))
    assert why is None
    assert not any(acl.RUN_ANYWHERE in folder for folder in folders)
    assert not share_may(home, "tools/helper.py") and share_may(home, "other/tools/helper.py")


def test_an_option_of_cd_is_skipped_and_the_folder_after_it_is_read(home):
    skill(home, "cd -P jobs && python3 check.py")
    assert not share_may(home, "jobs/helper.py") and share_may(home, "notes/a.md")


def test_a_line_that_goes_on_is_read_with_the_next(home):
    skill(home, "```bash\npython3 \\\n  tools/check.py --all\n```\n")
    assert cause(home) is None
    assert not share_may(home, "tools/helper.py")


def test_a_quoted_sentence_too_long_to_be_a_file_name_is_not_a_link(home):
    sentence = "step " * 70
    skill(home, f'note: "uv run {sentence} tools/check.py"\n')
    assert cause(home) != acl.RUN_LINKED
    assert acl.run_hold(str(home), resolve=True)[1] != acl.RUN_LINKED


# ---- what one scan reads at most ----------------------------------------------------------------------

LINES = getattr(acl, "RUN_LINES_MAX", 10_000)


def test_more_lines_that_may_run_something_than_one_scan_reads_holds_everything(home):
    skill(home, "Run `python3 tools/check.py --all`.\n" * (LINES + 1))
    assert cause(home) == acl.RUN_OVER_LIMIT


def test_up_to_that_many_such_lines_are_read(home):
    skill(home, "Run `python3 tools/check.py --all`.\n" * LINES)
    assert cause(home) is None
    assert not share_may(home, "tools/helper.py") and share_may(home, "notes/a.md")


def test_lines_of_prose_do_not_count_towards_it(home):
    skill(home, "The agent reads the notes and writes a summary.\n" * (LINES + 1) + "python3 tools/check.py\n")
    assert cause(home) is None


# ---- an ordinary skill library keeps writable places -------------------------------------------------

LIBRARY = """---
name: report
---
Work in your own worktree: `WT=$(scripts/open-worktree.sh "$TASK") && cd "$WT"`, then prefix
every command with `cd <path> &&`.

1. Run `python3 scripts/check.py --all` and read the table.
2. Search with `grep -rn "TODO" --include="*.py" --include="*.ts" .`
3. Tests are named `test_<issue>_<slug>.py`; run them with `cd tests && python3 -m pytest unit/`.
4. Render with `python3 "$SKILL_DIR/scripts/render.py" {output-dir}/visuals/NN_{slug}.html`.
5. Edit `site-config.ts` and `src/app/page.tsx` when the copy changes.
"""


def test_an_ordinary_skill_library_keeps_writable_places_below_the_owner(home):
    skill(home, LIBRARY)
    for rel in ("scripts/check.py", "scripts/open-worktree.sh", "tests/unit/test_a.py", "notes/a.md"):
        put(home, rel)
    assert cause(home) is None
    for rel in ("scripts/helper.py", "tests/unit/helper.py", "x/scripts/helper.py"):
        assert not share_may(home, rel), rel
    for rel in ("notes/a.md", "notes/new.md", "reports/q3.md", "data/clients.yaml"):
        assert share_may(home, rel), rel


# ---- the policy's reading of a pattern ----------------------------------------------------------------

H = "/home/developer"


@pytest.mark.parametrize("path, held", [
    ("a/b", True), ("a/b/c.py", True), ("x/a/b", True), ("x/a/b/c/d.md", True),
    ("x/a/bc/d.py", False), ("x/a", False), ("b", False), ("a/x/b/c.py", False),
])
def test_a_pattern_holds_a_path_that_ends_in_it_and_everything_under_it(path, held):
    runs = (H + acl.RUN_ANYWHERE + "a/b/*",)
    assert (policy.RUNS_CODE in policy.classes(path, H, run_dirs=runs)) is held


@pytest.mark.parametrize("path, held", [("run_a.sh", True), ("d/run_a.sh", False), ("run_a.py", False)])
def test_a_pattern_at_the_top_holds_only_there_and_its_parts_do_not_cross_a_slash(path, held):
    runs = (H + acl.RUN_AT_TOP + "run_*.sh",)
    assert (policy.RUNS_CODE in policy.classes(path, H, run_dirs=runs)) is held


def test_a_pattern_leaves_the_agents_own_text_to_its_own_classes():
    runs = (H + acl.RUN_ANYWHERE + "scripts/*",)
    assert policy.RUNS_CODE not in policy.classes(".claude/skills/a/scripts/x.py", H, run_dirs=runs)
    assert policy.RUNS_CODE in policy.classes("x/.claude/skills/a/scripts/x.py", H, run_dirs=runs)


def test_a_folder_whose_name_holds_glob_characters_is_held_as_written():
    runs = (H + "/a[1]",)
    assert policy.RUNS_CODE in policy.classes("a[1]/x.py", H, run_dirs=runs)


def test_the_two_modules_spell_the_patterns_alike():
    assert (policy.RUN_ANYWHERE, policy.RUN_AT_TOP) == (acl.RUN_ANYWHERE, acl.RUN_AT_TOP)


# ---- the agent server --------------------------------------------------------------------------------

def _router():
    spec = importlib.util.spec_from_file_location("_test1579b_agent_files",
                                                  str(_REPO / "docker/base-image/agent_server/routers/files.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def agent(tmp_path, monkeypatch):
    """A home whose skill runs `check.py` after a `cd` to a folder it does not
    fix, with one such script in `work/a`, and no allowed commands."""
    mod = _router()
    base = (tmp_path / "home").resolve()
    for rel, text in ((".claude/skills/report/SKILL.md", 'cd "$WORK" && python3 check.py --all\n'),
                      ("work/a/check.py", "print('ok')\n"), ("work/b/notes.md", "old"), ("notes/a.md", "old")):
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text(text)
    monkeypatch.setattr(mod, "_HOME", base)
    monkeypatch.setattr(mod, "_ALLOW_LIST_PATH", str(tmp_path / "no-list.json"))
    app = FastAPI()
    app.include_router(mod.router)
    return SimpleNamespace(mod=mod, base=base, client=TestClient(app))


def _refused(r):
    return r.status_code == 403 and r.json()["detail"]["code"] == "run_folder"


@pytest.mark.parametrize("path", ["work/a/helper.py", "work/a/check.py", "elsewhere/check.py"])
def test_the_agent_server_refuses_a_share_write_into_such_a_folder(agent, path):
    r = agent.client.put("/api/files", params={"path": path, "tier": "share"}, json={"content": "new"})
    assert _refused(r), r.text
    assert (agent.base / "work/a/check.py").read_text() == "print('ok')\n"


def test_the_agent_server_lets_a_share_write_elsewhere(agent):
    r = agent.client.put("/api/files", params={"path": "work/b/notes.md", "tier": "share"}, json={"content": "new"})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("path", ["work", "work/a"])
def test_the_agent_server_refuses_a_share_delete_of_a_folder_holding_one(agent, path):
    r = agent.client.delete("/api/files", params={"path": path, "tier": "share"})
    assert _refused(r), r.text
    assert (agent.base / "work/a/check.py").exists()


def test_the_agent_server_lets_a_share_delete_a_folder_holding_none(agent):
    r = agent.client.delete("/api/files", params={"path": "work/b", "tier": "share"})
    assert r.status_code == 200, r.text


def test_the_agent_servers_list_names_the_folder_of_a_held_name(agent):
    r = agent.client.get("/api/files", params={"path": str(agent.base)})
    folders = r.json()["run_folders"]
    assert str(agent.base / "work/a") in folders


def test_the_agent_servers_list_stays_within_what_the_backend_takes(agent, monkeypatch):
    """The folders of held names are added to the list answer for the marks,
    never past the size the backend accepts (it would then mark every file)."""
    for i in range(12):
        (agent.base / f"many/d{i}").mkdir(parents=True)
        (agent.base / f"many/d{i}/check.py").write_text("print('ok')\n")
    monkeypatch.setattr(agent.mod, "_RUN_LIST_FOLDERS_MAX", 8, raising=False)
    folders = agent.client.get("/api/files", params={"path": str(agent.base)}).json()["run_folders"]
    assert 0 < len(folders) <= 8
    assert any("/**/" in folder for folder in folders)   # the patterns themselves are never dropped


def test_the_owner_still_writes_there(agent):
    r = agent.client.put("/api/files", params={"path": "work/a/helper.py", "tier": "owner"}, json={"content": "x"})
    assert r.status_code == 200, r.text


# ---- the hook ----------------------------------------------------------------------------------------

_HOOKS = _REPO / "docker/base-image/hooks"


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def hook():
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(_HOOKS))
        lib = _load("lib", _HOOKS / "lib.py")
        mp.setitem(sys.modules, "lib", lib)
        mp.setitem(sys.modules, "file_path_policy", _load("file_path_policy", _HOOKS / "file_path_policy.py"))
        mp.setitem(sys.modules, "command_allow_list", _load("command_allow_list", _HOOKS / "command_allow_list.py"))
        yield _load("_turn_tier_guard_1579b", _HOOKS / "turn-tier-guard.py"), lib


def _write(hook, home, monkeypatch, capsys, rel, tmp_path):
    guard, lib = hook
    monkeypatch.setattr(guard, "HOME", str(home))
    monkeypatch.setattr(guard, "ALLOW_LIST_PATH", str(tmp_path / "no-list.json"))
    monkeypatch.setattr(lib, "log_event", lambda *a, **k: None)
    monkeypatch.setattr(guard, "log_event", lambda *a, **k: None)
    data = {"tool_name": "Write", "tool_input": {"file_path": f"{home}/{rel}", "content": "x"}, "cwd": str(home)}
    monkeypatch.setattr(guard, "read_stdin_json", lambda: data)
    monkeypatch.setattr(guard, "read_environ", lambda pid: (
        {"TRINITY_EXECUTION_ID": "exec-1"} if pid != 1 else {"AGENT_NAME": "agent-a", "TRINITY_MCP_API_KEY": "k"}))
    asked = []

    def fake_turn(container, agent, run_):
        asked.append(run_)
        return guard.Turn(("share", False, "person", None))
    monkeypatch.setattr(guard, "ask_turn", fake_turn)
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        guard.run_hook(guard.main)
    return exc.value.code, bool(asked)


def test_the_hook_refuses_a_shared_write_beside_a_held_name(hook, home, monkeypatch, capsys, tmp_path):
    skill(home, 'cd "$WORK" && python3 check.py\n')
    put(home, "work/a/check.py")
    code, asked = _write(hook, home, monkeypatch, capsys, "work/a/helper.py", tmp_path)
    assert (code, asked) == (2, True)


def test_the_hook_lets_a_shared_write_elsewhere_without_asking(hook, home, monkeypatch, capsys, tmp_path):
    skill(home, 'cd "$WORK" && python3 check.py\n')
    put(home, "work/a/check.py")
    code, asked = _write(hook, home, monkeypatch, capsys, "work/b/helper.py", tmp_path)
    assert (code, asked) == (0, False)
