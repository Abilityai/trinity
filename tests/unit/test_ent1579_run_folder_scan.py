"""Which folders an agent runs scripts from (trinity-enterprise#1579).

A share covers an agent's files except the ones it runs. Which those are is
worked out from files only the owner changes: the scripts the agent's own
skills, commands and instructions name, and the paths its `template.yaml`
declares under `runs:`. `command_allow_list.run_dirs` reads both and hands the
folders to `file_path_policy` as `run_dirs`.

What it holds:
  * the ways a text names a script, and what each one keeps at owner tier;
  * text that names no script holds nothing;
  * a declaration is read in both list forms, and a script file holds its folder;
  * when the text cannot be read in full, or the declaration is not a plain
    list of paths, the whole home is held (nothing is guessed open);
  * with no run folders every verdict of the policy is what it was.
Related flow: docs/memory/feature-flows/file-browser.md
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from services import command_allow_list as acl
from services import file_path_policy as policy

pytestmark = pytest.mark.unit

# What every named script adds beside its own folder: what Node reads above it,
# and the home's `bin` (the stock shell profile puts it on PATH).
ALWAYS = {"bin", "node_modules", "package.json"}
# The answer when the folders could not be worked out: the home and the two
# folders that are open in a home that is a run folder.
EVERY_FILE = {".", "uploads", ".tmp"}
# What a script named without a folder adds: its name wherever it lies, with
# what `lock_dirs` holds around a script whose folder is not known.
ANYWHERE = {"**/node_modules/*", "**/package.json"}


@pytest.fixture
def home(tmp_path):
    base = Path(os.path.realpath(tmp_path)) / "home"
    (base / ".claude/skills/report").mkdir(parents=True)
    return base


def skill(home, text, rel=".claude/skills/report/SKILL.md"):
    (home / rel).parent.mkdir(parents=True, exist_ok=True)
    (home / rel).write_text(text)


def held(home, **kw):
    """The run folders, relative to the home (`.` is the home itself)."""
    return {os.path.relpath(path, home) for path in acl.run_dirs(str(home), **kw)}


# ---- the ways a text names a script ----------------------------------------------------------

@pytest.mark.parametrize("text, folders", [
    ("Run `python3 scripts/report.py list`.", {"scripts"}),
    ('Then: python3 -u "scripts/report.py" --all', {"scripts"}),
    ("node tools/build/index.mjs", {"tools/build", "tools/node_modules", "tools/package.json"}),
    ("bash ./jobs/nightly.sh", {"jobs"}),
    ("1. `./jobs/nightly.sh --dry`", {"jobs"}),
    ("~/jobs/nightly.sh", {"jobs"}),
    ("$HOME/jobs/nightly.sh and ${HOME}/more/run.py", {"jobs", "more"}),
    ("python3 ~/jobs/run.py", {"jobs"}),
    ("python3.12 jobs/run", {"jobs"}),
    ("/usr/bin/env python3 jobs/run.py", {"jobs"}),
    ("venv/bin/python jobs/run.py", {"venv", "jobs"}),
    ("cd jobs && python3 run.py", {"jobs", "run.py", "**/run.py"} | ANYWHERE),
    ("**python3 jobs/run.py**, then stop.", {"jobs"}),
    ("python3 jobs/a.py; node other/b.js | tee out.txt", {"jobs", "other"}),
])
def test_a_named_script_holds_its_folder(home, text, folders):
    skill(home, text)
    assert held(home) == folders | ALWAYS


def test_an_absolute_path_inside_the_home_is_read_as_one(home):
    skill(home, f"python3 {home}/jobs/run.py")
    assert held(home) == {"jobs"} | ALWAYS


@pytest.mark.parametrize("rel", [".claude/skills/a/SKILL.md", ".claude/skills/a/docs/more.md",
                                 ".claude/commands/go.md", ".claude/agents/helper.md",
                                 "CLAUDE.md", "AGENTS.md", "GEMINI.md", ".gemini/GEMINI.md", ".claude/CLAUDE.md",
                                 ".claude/rules/style.md", "CLAUDE.local.md", "AGENTS.override.md"])
def test_every_place_the_agents_own_text_lives_is_read(home, rel):
    skill(home, "python3 jobs/run.py", rel)
    assert "jobs" in held(home)


def test_a_cd_holds_its_folder_for_the_rest_of_the_text(home):
    skill(home, "Steps:\n```bash\ncd jobs\npython3 run.py\n```\nLater: python3 other.py\n")
    assert held(home) == {"jobs", "run.py", "other.py", "**/run.py", "**/other.py"} | ANYWHERE | ALWAYS


@pytest.mark.parametrize("text, folders", [
    ("python3 tools/<name>.py", {"tools"}),
    ("python3 reports/$KIND/run.py", {"reports"}),
    ("node build/{target}/index.js", {"build"}),
    ("bash jobs/run_*.sh", {"jobs"}),
])
def test_a_placeholder_holds_the_fixed_folder_before_it(home, text, folders):
    skill(home, text)
    assert held(home) == folders | ALWAYS


# ---- text that names no script ----------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "",
    "Use Python scripts with care. Each Node in the graph has data.",
    "Read notes/a.md and write the summary to reports/summary.md.",
    "| Backend source | `src/backend/` | yes |",        # `source` is a word of prose
    "See ./docs/guide.md for more.",                   # a file, not a program
    "python3 -c 'print(1)'",
    "python3 .claude/skills/report/run.py",            # under .claude: its own classes hold it
    "python3 /usr/lib/tool/run.py",                    # outside the home
    "python3 ../elsewhere/run.py",
    "npm run build",
    "Each node in the graph has data.",   # a plain word after an interpreter's name, in a sentence
])
def test_text_that_names_no_script_holds_nothing(home, text):
    skill(home, text)
    assert acl.run_hold(str(home)) == ((), None)


@pytest.mark.parametrize("text, names", [
    ("python3 -m http.server", {"http", "http.py"}),
])
def test_a_plain_word_after_an_interpreter_holds_that_name_and_nothing_that_exists(home, text, names):
    skill(home, text)
    (home / "notes").mkdir()
    assert acl.run_hold(str(home)) == (tuple(sorted(f"{home}/{name}" for name in names)), None)


def test_no_text_at_all_holds_nothing(tmp_path):
    assert acl.run_dirs(str(tmp_path / "nowhere")) == ()


def test_nothing_under_dot_claude_is_ever_a_run_folder(home):
    """`.claude` has its own classes, and an agent's key its own grants there."""
    (home / "tools").symlink_to(home / ".claude/skills/report")
    skill(home, "python3 tools/run.py and python3 jobs/x.py")
    real = held(home, resolve=True)
    assert not any(path == ".claude" or path.startswith(".claude/") for path in real)
    assert {"jobs", "tools"} <= real


def test_resolved_folders_are_where_the_files_really_lie(home):
    (home / "real/jobs").mkdir(parents=True)
    (home / "real/jobs/run.py").write_text("print('ok')\n")
    (home / "jobs").symlink_to(home / "real/jobs")
    skill(home, "python3 jobs/run.py")
    assert held(home) == {"jobs"} | ALWAYS
    assert {"jobs", "real/jobs"} <= held(home, resolve=True)      # the link and where it leads


# ---- the declaration ------------------------------------------------------------------------------

@pytest.mark.parametrize("yaml", [
    "name: a\nruns: [sites/, tools/gen]\n",
    "name: a\nruns:\n  - sites/\n  - \"tools/gen\"   # generated\nresources: {}\n",
    "runs:\n- 'sites'\n- ./tools/gen\n",
    "runs: [ ~/sites , tools/gen ]  # two\n",
    "\ufeffruns: [sites, tools/gen]\n",
])
def test_a_template_declares_run_folders_in_both_list_forms(home, yaml):
    (home / "template.yaml").write_text(yaml)
    (home / "sites").mkdir()
    (home / "tools/gen").mkdir(parents=True)
    assert held(home) == {"sites", "tools/gen", "template.yaml"}


@pytest.mark.parametrize("yaml", ["name: a\n", "runs: []\n", "name: a\nruns: [ ]  # none\n", "# runs: [x]\nname: a\n",
                                  "metrics:\n  runs: [x]\n"])
def test_a_template_that_declares_nothing_holds_nothing(home, yaml):
    (home / "template.yaml").write_text(yaml)
    assert held(home) == set()
    assert acl.run_scan(str(home))["error"] is None


def test_a_declared_script_file_holds_its_folder(home):
    (home / "jobs").mkdir()
    (home / "jobs/run.py").write_text("print('ok')\n")
    (home / "template.yaml").write_text("runs: [jobs/run.py]\n")
    assert held(home) == {"jobs", "template.yaml"} | ALWAYS


def test_declaring_the_home_holds_all_of_it_but_uploads_and_temp(home):
    (home / "template.yaml").write_text("runs: ['.']\n")
    assert acl.run_hold(str(home)) == ((str(home), str(home / "template.yaml")), acl.RUN_HOME_DECLARED)
    dirs = acl.run_dirs(str(home))
    for tier in (policy.SHARE, policy.KEY):
        assert not policy.decide(tier, policy.WRITE, f"{home}/app/page.tsx", str(home), run_dirs=dirs).allowed
        assert not policy.decide(tier, policy.DELETE, f"{home}/app", str(home), run_dirs=dirs).allowed
        assert policy.decide(tier, policy.WRITE, f"{home}/uploads/brief.pdf", str(home), run_dirs=dirs).allowed
        assert policy.decide(tier, policy.WRITE, f"{home}/.tmp/scratch.txt", str(home), run_dirs=dirs).allowed
    # `.claude` keeps its own rules: a key's skill grant is not taken away.
    assert policy.decide(policy.KEY, policy.WRITE, f"{home}/.claude/skills/a/SKILL.md", str(home), run_dirs=dirs).allowed


# ---- nothing is guessed open ---------------------------------------------------------------------

@pytest.mark.parametrize("yaml", [
    "runs: scripts/\n",                      # not a list
    "runs: [scripts/\n",                     # does not close
    "runs:\n  scripts: yes\n",               # a mapping
    "runs:\n  - [a, b]\n",                   # a list in the list
    "runs: [../outside]\n",
    "runs: [/etc]\n",
    "runs: ['scripts/*']\n",
    "runs: [scripts]\nruns: [tools]\n",      # two keys: which one wins is the reader's guess
    "runs: &a [scripts]\n",
    "name: a\nruns:\n",                      # a key with no value: no list
    "runs:\nname: a\n",
    "runs:\n# - scripts/\nname: a\n",
    "runs: ~\n",
    "runs: null\n",
    "runs: NULL  # none\n",
])
def test_a_declaration_that_is_not_a_plain_list_of_paths_holds_the_whole_home(home, yaml):
    (home / "template.yaml").write_text(yaml)
    assert acl.run_scan(str(home))["error"] == "declaration"
    assert held(home) == EVERY_FILE
    assert held(home, resolve=True) == EVERY_FILE


def test_more_text_than_the_limit_holds_the_whole_home(home):
    for i in range(4):
        skill(home, "python3 jobs/run.py", f".claude/skills/s{i}/SKILL.md")
    assert held(home, scan=acl.run_scan(str(home), max_files=5)) == {"jobs"} | ALWAYS
    over = acl.run_scan(str(home), max_files=3)
    assert over["error"] == "over_limit" and held(home, scan=over) == EVERY_FILE
    big = acl.run_scan(str(home), max_bytes=40)
    assert big["error"] == "over_limit" and held(home, scan=big) == EVERY_FILE


def test_the_default_limits_are_the_documented_ones():
    assert (acl.RUN_SCAN_MAX_FILES, acl.RUN_SCAN_MAX_BYTES) == (2000, 8 * 1024 * 1024)


def test_the_two_modules_name_the_same_open_folders():
    """What stays open in a home that is a run folder is said in both vendored
    modules, which cannot import each other; `.claude` keeps its own classes."""
    assert policy.RUN_HOME_EXEMPT == acl.RUN_HOME_OPEN + (".claude",)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every file")
@pytest.mark.parametrize("rel", [".claude/skills/report/SKILL.md", ".claude/commands", "template.yaml", "CLAUDE.md"])
def test_text_that_cannot_be_read_holds_the_whole_home(home, rel):
    target = home / rel
    if "." in target.name:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("runs: [jobs]\n" if target.name == "template.yaml" else "python3 jobs/run.py")
    else:
        target.mkdir(parents=True)
        (target / "go.md").write_text("python3 jobs/run.py")
    target.chmod(0)
    try:
        assert acl.run_scan(str(home))["error"] == "unreadable"
        assert held(home) == EVERY_FILE
    finally:
        target.chmod(0o755)


def test_a_template_larger_than_its_limit_holds_the_whole_home(home):
    (home / "template.yaml").write_text("runs: [sites]\n" + "# pad\n" * (acl.RUN_TEMPLATE_MAX_BYTES // 6 + 1))
    assert acl.run_scan(str(home))["error"] == "over_limit" and held(home) == EVERY_FILE


def test_a_pipe_where_text_would_be_is_not_opened(home):
    """Opening one would wait for a writer for ever. It is not text and not
    nothing, so the answer is not known."""
    os.mkfifo(home / ".claude/skills/report/SKILL.md")
    skill(home, "python3 jobs/run.py", ".claude/commands/go.md")
    assert acl.run_hold(str(home))[1] == acl.RUN_UNREADABLE and held(home) == EVERY_FILE


def test_a_loop_of_links_in_the_text_folders_ends(home):
    (home / ".claude/skills/report/again").symlink_to(home / ".claude/skills")
    skill(home, "python3 jobs/run.py")
    assert held(home) == {"jobs"} | ALWAYS


# ---- the policy takes them as `run_dirs` ---------------------------------------------------------

def test_a_run_folder_is_owner_tier_to_change_and_open_to_read(home):
    skill(home, "python3 jobs/run.py")
    dirs, h = acl.run_dirs(str(home)), str(home)
    for verb, path in [(policy.WRITE, "jobs/run.py"), (policy.WRITE, "jobs/helper.py"), (policy.WRITE, "jobs/lib/x.py"),
                       (policy.DELETE, "jobs/run.py"), (policy.DELETE, "jobs"), (policy.WRITE, "package.json"),
                       (policy.WRITE, "bin/tool")]:
        assert policy.decide(policy.SHARE, verb, f"{h}/{path}", h, run_dirs=dirs) == policy.Verdict(False, policy.OWNER_TIER)
        assert policy.decide(policy.KEY, verb, f"{h}/{path}", h, run_dirs=dirs) == policy.Verdict(False, policy.PROTECTED)
        assert policy.decide(policy.OWNER, verb, f"{h}/{path}", h, run_dirs=dirs).allowed
    for tier in policy.TIERS:
        assert policy.decide(tier, policy.READ, f"{h}/jobs/run.py", h, run_dirs=dirs).allowed
        assert policy.decide(tier, policy.LIST, f"{h}/jobs", h, run_dirs=dirs).allowed
        assert policy.decide(tier, policy.WRITE, f"{h}/notes/a.md", h, run_dirs=dirs).allowed
    assert policy.restricted_verbs(policy.SHARE, f"{h}/jobs", h, is_dir=True, run_dirs=dirs) == ["write", "delete"]
    assert policy.restricted_verbs(policy.SHARE, f"{h}/jobs/run.py", h, run_dirs=dirs) == ["write", "delete"]
    assert policy.restricted_verbs(policy.SHARE, f"{h}/notes", h, is_dir=True, run_dirs=dirs) == []


def test_deleting_a_folder_above_a_run_folder_takes_the_owner_tier(home):
    h = str(home)
    dirs = (f"{h}/work/jobs",)
    assert not policy.decide(policy.SHARE, policy.DELETE, f"{h}/work", h, run_dirs=dirs).allowed
    assert policy.decide(policy.SHARE, policy.WRITE, f"{h}/work/notes.md", h, run_dirs=dirs).allowed
    assert policy.restricted_verbs(policy.SHARE, f"{h}/work", h, is_dir=True, run_dirs=dirs) == ["delete"]


def test_a_run_folder_is_never_worded_as_an_allowed_command(home):
    """`lock_rule` names the allowed commands' locks; a run folder has no such rule."""
    h = str(home)
    assert policy.lock_rule(policy.WRITE, f"{h}/jobs/run.py", h) is None
    assert policy.lock_rule(policy.WRITE, f"{h}/jobs/run.py", h, owner_dirs=(f"{h}/other",), lock_hidden=True) is None


_CORPUS = ["", "notes/a.md", "scripts/report.py", "scripts", "package.json", "bin/x", ".bashrc", "CLAUDE.md",
           ".claude/skills/a/SKILL.md", ".env", ".tmp/x", "uploads/a.pdf", ".curlrc", "/etc/passwd", "/", "docs/CLAUDE.md"]


@pytest.mark.parametrize("path", _CORPUS)
def test_with_no_run_folders_every_verdict_is_what_it_was(path):
    for locks in ({}, {"owner_dirs": (f"{policy.HOME}/scripts",), "lock_hidden": True}):
        assert policy.classes(path, run_dirs=(), **locks) == policy.classes(path, **locks)
        for is_dir in (False, True):
            for tier in policy.TIERS:
                assert (policy.restricted_verbs(tier, path, is_dir=is_dir, run_dirs=(), **locks)
                        == policy.restricted_verbs(tier, path, is_dir=is_dir, **locks))
        for tier in policy.TIERS:
            for verb in policy.VERBS:
                assert policy.decide(tier, verb, path, run_dirs=(), **locks) == policy.decide(tier, verb, path, **locks)
