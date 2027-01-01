"""The folders an allowed command runs from are the owner's (trinity-enterprise#1637).

`file_path_policy` takes the agent's own locks: `owner_dirs` (each allowed
script's folder, each program's environment, `node_modules` above them, the
home's `bin`) and `lock_hidden` (hidden names at the top of the home). A path
they cover is RUNS_CODE: a share holder and a key may read it and may not
write, create or delete it. With no locks every answer is what it was.

Also pinned here: Claude Code's shell snapshot and session-env folders are code
the agent runs, for every tier below the owner, whether or not a list exists.
"""
import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]


def _load(path, name):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


policy = _load(_REPO / "src/backend/services/file_path_policy.py", "_test1637_policy")
acl = _load(_REPO / "src/backend/services/command_allow_list.py", "_test1637_acl_locks")

HOME = policy.HOME
ENTRIES = [{"program": "resources/search/run.sh", "script": None, "options": []},
           {"program": "venv/bin/python", "script": "tools/search.py", "options": []}]
LOCKS = {"owner_dirs": acl.lock_dirs(ENTRIES), "lock_hidden": True}
OWNER, SHARE, KEY = policy.OWNER, policy.SHARE, policy.KEY

LOCKED = [
    "resources/search/run.sh",              # the script
    "resources/search/helper.py",           # a module beside it
    "resources/search/data/index.json",     # its data
    "resources/search/new-file.txt",        # a file that does not exist yet
    "tools/search.py",
    "venv/lib/python3.13/site-packages/zz.pth",   # the interpreter's environment
    "venv/pyvenv.cfg",
    "resources/node_modules/bufferutil/index.js",  # Node looks in every folder above
    "node_modules/x/index.js",
    "resources/package.json",               # Node reads the nearest one above the script
    "package.json",
    "bin/jq",                               # the stock profile puts ~/bin on PATH
    ".curlrc", ".wgetrc", ".cache/uv/archive-v0/x/mod.py", ".config/wget/wgetrc",
    ".local/share/uv/python/cpython-3.12/lib/site.py", ".npm/_cacache/x",
]
OPEN = [
    "notes/answer.md", "resources/other/readme.md", "resources/searching/x.py",   # a longer name is another folder
    "venv2/x.py", "notes/package.json", ".tmp/scratch.txt", ".tmp/claude-1000/scratchpad/draft.md",
    "project/.github/workflows/ci.yml",     # hidden deeper down is not the top of the home
]


@pytest.mark.parametrize("path", LOCKED)
def test_a_share_holder_and_a_key_may_not_change_a_locked_path(path):
    for verb in (policy.WRITE, policy.DELETE):
        assert policy.decide(SHARE, verb, path, **LOCKS) == policy.Verdict(False, policy.OWNER_TIER), (verb, path)
        assert policy.decide(KEY, verb, path, **LOCKS) == policy.Verdict(False, policy.PROTECTED), (verb, path)
        assert policy.decide(OWNER, verb, path, **LOCKS).allowed, (verb, path)


@pytest.mark.parametrize("path", ["resources/search/run.sh", "tools/search.py", "venv/pyvenv.cfg", "bin/jq"])
def test_reading_a_locked_path_does_not_change(path):
    for tier in (OWNER, SHARE, KEY):
        assert policy.decide(tier, policy.READ, path, **LOCKS) == policy.decide(tier, policy.READ, path)
        assert policy.decide(tier, policy.LIST, path, **LOCKS) == policy.decide(tier, policy.LIST, path)


@pytest.mark.parametrize("path", OPEN)
def test_everything_else_stays_as_it_was(path):
    for tier in (OWNER, SHARE, KEY):
        for verb in policy.VERBS:
            assert policy.decide(tier, verb, path, **LOCKS) == policy.decide(tier, verb, path), (tier, verb, path)


@pytest.mark.parametrize("folder", ["resources/search", "resources", "venv", "tools"])
def test_a_folder_that_holds_a_locked_path_cannot_be_deleted_from_below_the_owner(folder):
    assert not policy.decide(SHARE, policy.DELETE, folder, **LOCKS).allowed
    assert not policy.decide(KEY, policy.DELETE, folder, **LOCKS).allowed
    assert policy.decide(OWNER, policy.DELETE, folder, **LOCKS).allowed


def test_a_folder_above_a_lock_is_still_written_into():
    assert policy.decide(SHARE, policy.WRITE, "resources/readme.md", **LOCKS).allowed


def test_with_no_locks_nothing_is_added():
    for path in LOCKED + OPEN:
        assert policy.classes(path) == policy.classes(path, owner_dirs=(), lock_hidden=False)
    assert policy.RUNS_CODE not in policy.classes("resources/search/run.sh")
    assert policy.RUNS_CODE in policy.classes("resources/search/run.sh", **LOCKS)


def test_the_files_tab_marks_what_the_caller_cannot_do():
    assert policy.restricted_verbs(SHARE, "resources/search/run.sh", **LOCKS) == [policy.WRITE, policy.DELETE]
    assert policy.restricted_verbs(SHARE, "resources/search", is_dir=True, **LOCKS) == [policy.WRITE, policy.DELETE]
    assert policy.restricted_verbs(SHARE, "resources", is_dir=True, **LOCKS) == [policy.DELETE]
    assert policy.restricted_verbs(OWNER, "resources/search/run.sh", **LOCKS) == []
    assert policy.restricted_verbs(SHARE, "notes/answer.md", **LOCKS) == []


def test_a_link_is_not_this_modules_question():
    """`same_class` compares the classes every agent has. Where a link leads
    into a locked folder is the agent server's own check on the resolved
    target (`routers/files.py::_refuse_command_folder`), so a link an owner
    made into a locked folder keeps working for the owner."""
    named, landed = f"{HOME}/work/l/run.sh", f"{HOME}/resources/search/run.sh"
    assert policy.same_class(named, landed, verb=policy.WRITE)
    assert not policy.decide(SHARE, policy.WRITE, landed, **LOCKS).allowed
    assert policy.decide(SHARE, policy.WRITE, named, **LOCKS).allowed          # the name alone says nothing


# ---- the shell snapshot (sourced before every Bash command) -----------------------------------

SNAPSHOTS = [".claude/shell-snapshots/snapshot-bash-1765800000000-abc123.sh", ".claude/shell-snapshots/new.sh",
             ".claude/session-env/abc123/sessionstart-hook-0.sh"]


@pytest.mark.parametrize("path", SNAPSHOTS)
@pytest.mark.parametrize("locks", [{}, LOCKS], ids=["no-list", "with-a-list"])
def test_the_shell_snapshot_folder_is_code_the_agent_runs(path, locks):
    """A write is an edit, a create or the landing half of a move; a delete is the other half."""
    assert policy.RUNS_CODE in policy.classes(path, **locks)
    for verb in (policy.WRITE, policy.DELETE):
        assert policy.decide(SHARE, verb, path, **locks) == policy.Verdict(False, policy.OWNER_TIER)
        assert policy.decide(KEY, verb, path, **locks) == policy.Verdict(False, policy.PROTECTED)
    for folder in (".claude/shell-snapshots", ".claude/session-env", ".claude"):
        assert not policy.decide(SHARE, policy.DELETE, folder, **locks).allowed
        assert not policy.decide(KEY, policy.DELETE, folder, **locks).allowed


def test_the_lock_leaves_the_claude_folders_own_grants_alone():
    """An agent's key holding the skills grant still writes its skills while a list exists."""
    for path in (".claude/skills/report/SKILL.md", ".claude/agents/retriever.md"):
        for tier in (OWNER, SHARE, KEY):
            assert policy.decide(tier, policy.WRITE, path, **LOCKS) == policy.decide(tier, policy.WRITE, path)


# ---- which lock (only the words of a refusal depend on it) -------------------------------------

@pytest.mark.parametrize("verb, rel, rule", [
    (policy.WRITE, "resources/search/run.sh", "allowed_command_folder"),
    (policy.WRITE, "resources/search", "allowed_command_folder"),
    (policy.DELETE, "resources", "allowed_command_folder"),          # a folder above one, for a delete
    (policy.WRITE, "resources", None),                               # and only for a delete
    (policy.WRITE, "bin/jq", "allowed_command_folder"),
    (policy.WRITE, ".curlrc", "allowed_command_hidden_path"),
    (policy.DELETE, ".cache/uv", "allowed_command_hidden_path"),
    (policy.WRITE, ".tmp/x", None), (policy.WRITE, ".claude/settings.json", None),
    (policy.WRITE, "notes/a.md", None), (policy.WRITE, "notes/.hidden", None),
])
def test_the_lock_that_covers_a_path_is_named(verb, rel, rule):
    assert policy.lock_rule(verb, f"{HOME}/{rel}", **LOCKS) == rule
    assert policy.lock_rule(verb, rel, **LOCKS) == rule              # as the Files routes name it


def test_with_no_locks_no_lock_is_named():
    assert policy.lock_rule(policy.WRITE, f"{HOME}/.curlrc") is None
    assert policy.lock_rule(policy.WRITE, f"{HOME}/.curlrc", owner_dirs=LOCKS["owner_dirs"]) is None
    assert policy.lock_rule(policy.WRITE, f"{HOME}/resources/search/x", lock_hidden=True) is None


def test_a_listed_folder_that_is_hidden_is_a_listed_folder():
    """A command the owner put under a hidden name: the folder sentence is the truer one."""
    locks = {"owner_dirs": (f"{HOME}/.tools/search",), "lock_hidden": True}
    assert policy.lock_rule(policy.WRITE, f"{HOME}/.tools/search/run.sh", **locks) == "allowed_command_folder"
    assert policy.lock_rule(policy.WRITE, f"{HOME}/.tools/other", **locks) == "allowed_command_hidden_path"
