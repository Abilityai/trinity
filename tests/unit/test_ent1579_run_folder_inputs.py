"""Run folders: what the scan reads, and which way it leans when it cannot be
sure (trinity-enterprise#1579).

`command_allow_list.run_hold` answers with the folders and with why the home
itself is among them, when it is. Two kinds of answer hold the home:

  * the home is a run folder (a script the agent's text names lies directly in
    it, or the template declares it): everything in it is owner tier to change
    except `uploads/` and the temp folder;
  * the folders could not be worked out (text over the limit or unreadable, a
    declaration that is not a plain list, a script word with nothing fixed in
    it, a link out of the agent's own text): everything is held, `uploads/`
    and the temp folder included, so no lock inside them is lost.

A script in a folder the text does not fix is held by what it does fix
(test_ent1579_run_folder_bounds.py).

Also here: the program configuration the scan reads beside the agent's text,
the files its instructions import, and the bounds on what one scan costs.
Related flow: docs/memory/feature-flows/file-browser.md
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from services import command_allow_list as acl
from services import file_path_policy as policy

pytestmark = pytest.mark.unit

ALWAYS = {"bin", "node_modules", "package.json"}
# A template that declares any path holds itself: the list is the owner's.
TEMPLATE = {"template.yaml"}
ALL = {".", "uploads", ".tmp"}


@pytest.fixture
def home(tmp_path):
    base = Path(os.path.realpath(tmp_path)) / "home"
    (base / ".claude/skills/report").mkdir(parents=True)
    return base


def put(home, rel, text="x"):
    (home / rel).parent.mkdir(parents=True, exist_ok=True)
    (home / rel).write_text(text)


def skill(home, text):
    put(home, ".claude/skills/report/SKILL.md", text)


def hold(home, **kw):
    """(the run folders relative to the home, why the home is among them)."""
    folders, cause = acl.run_hold(str(home), **kw)
    return {os.path.relpath(path, home) for path in folders}, cause


def share_may_write(home, rel):
    return policy.decide(policy.SHARE, policy.WRITE, rel, str(home), run_dirs=acl.run_dirs(str(home))).allowed


# ---- a script directly in the home -------------------------------------------------------------

def test_a_script_in_the_home_makes_the_home_a_run_folder(home):
    skill(home, "Run `python3 main.py` and read the totals.")
    for rel in ("main.py", "helper.py", "venv/bin/activate", "uploads/brief.txt"):
        put(home, rel)
    folders, cause = hold(home)
    assert "." in folders and cause == acl.RUN_HOME_SCRIPT
    for rel in ("main.py", "helper.py", "venv/bin/activate", "venv/lib/site.py", "notes/new.md", "__pycache__/x.pyc"):
        assert not share_may_write(home, rel), rel
    # What a share still writes there: what people send the agent, and scratch files.
    assert share_may_write(home, "uploads/brief.txt") and share_may_write(home, ".tmp/scratch.txt")


@pytest.mark.parametrize("text", ["`./main.py --all`", "uv run main.py", "Totals come from main.py."])
def test_any_way_of_naming_a_script_that_lies_in_the_home_counts(home, text):
    skill(home, text)
    put(home, "main.py")
    assert hold(home)[1] == acl.RUN_HOME_SCRIPT


def test_a_named_script_that_is_not_in_the_home_holds_its_name_there(home):
    """Nobody below the owner creates it, and the rest of the home stays as it was."""
    skill(home, "Run `python3 scripts/report.py list`, then read `report.py health`.")
    folders, cause = hold(home)
    assert cause is None and folders == {"scripts", "report.py"} | ALWAYS
    assert not share_may_write(home, "report.py") and share_may_write(home, "notes/a.md")


# ---- the ways a text names a script, second list -----------------------------------------------

@pytest.mark.parametrize("text, folders", [
    ("uv run tools/x.py", {"tools"}),
    ("uv run --with requests tools/x.py", {"tools"}),
    ("deno run -A tools/x.ts", {"tools"}),
    ("bun run tools/x.ts", {"tools"}),
    ("python3 -X utf8 tools/x.py", {"tools"}),
    ("uv run tools/deploy", {"tools"}),
    ("bash -o pipefail tools/deploy", {"tools"}),
    ("some-new-runner --fast tools/x.py", {"tools"}),
    ("python3 --config=tools/x.py", {"tools"}),
    ("pushd tools && python3 x.py", {"tools", "x.py"}),
    ("First `cd tools`.\n\nThen run `python3 x.py`.", {"tools", "x.py"}),
    ("cd work && cd jobs && python3 check.py", {"work", "jobs", "work/jobs", "check.py"}),
    ("cd work\npython3 jobs/check.py", {"jobs", "work/jobs"}),
    ('python3 "my tools/x.py"', {"my tools", "tools"}),
    ("python3 'my tools/x.py' --all", {"my tools", "tools"}),
    ("python3 звіти/x.py", {"звіти"}),
    ("python3 tools/a.py,tools/b.py", {"tools", "tools/a.py,tools"}),
    ("cd tools/sub && python3 ../run.py", {"tools"}),
    ("The entry point is src/main.py.", {"src"}),
    ("source envs/activate.sh", {"envs"}),
    ("`./tools/deploy --all`", {"tools"}),
])
def test_more_ways_a_text_names_a_script(home, text, folders):
    skill(home, text)
    found, cause = hold(home)
    assert cause is None
    assert folders | ALWAYS <= found, found - ALWAYS


def test_a_module_started_by_name_holds_that_name_in_the_home(home):
    skill(home, "Start it with `python3 -m worker`.")
    assert "worker" in hold(home)[0]
    assert not share_may_write(home, "worker/__main__.py")


@pytest.mark.parametrize("text, name", [
    ('cd "$TARGET" && python3 x.py', "x.py"),
    ("cd - ; bash run.sh", "run.sh"),
    ("pushd <project> && node index.js", "index.js"),
    ("python3 $SCRIPTS/x.py", "x.py"),
    ("python3 <folder>/x.py", "x.py"),
    ("node {baseDir}/server.js", "server.js"),
])
def test_a_script_run_in_a_folder_the_text_does_not_fix_holds_its_name_wherever_it_lies(home, text, name):
    skill(home, text)
    folders, cause = hold(home)
    assert cause is None
    assert "**/" + name in folders


@pytest.mark.parametrize("text", [
    "python3 ${CLAUDE_SKILL_DIR}/scripts/x.py",          # the skill's own folder: owner tier already
    "node $CLAUDE_PLUGIN_ROOT/server.js",
    "python3 scripts/x.py <input-file> $OUT",            # a placeholder that is an argument
    "cd /opt/tools && ./run.sh",                         # outside the home
])
def test_a_placeholder_that_is_not_the_scripts_folder_is_not_one(home, text):
    skill(home, text)
    assert hold(home)[1] is None


def test_the_project_folder_variable_is_the_home(home):
    skill(home, 'python3 "$CLAUDE_PROJECT_DIR/jobs/run.py"')
    assert hold(home) == ({"jobs"} | ALWAYS, None)


def test_more_folders_a_text_moves_to_than_the_limit_hold_its_scripts_by_name(home):
    skill(home, "\n".join(f"cd d{i}" for i in range(acl.RUN_MOVES_MAX + 1)) + "\npython3 x.py\n")
    folders, cause = hold(home)
    assert cause is None and "**/x.py" in folders


# ---- the declaration ---------------------------------------------------------------------------

@pytest.mark.parametrize("yaml", [
    "{runs: [jobs]}\n",
    '{"name": "a", "runs": ["jobs"]}\n',
    "{\n  runs: [jobs]\n}\n",
    "--- {runs: [jobs]}\n",
    "? runs\n: [jobs]\n",
    "  name: a\n  runs:\n    - jobs\n",
    '"r\\u0075ns": [jobs]\n',
    "base: &base\n  runs: [jobs]\n<<: *base\n",
    "!!str runs: [jobs]\n",
    "name: a\n---\nruns: [jobs]\n",
    "runs: [jobs\n  , tools]\n",
    "runs: !!seq [jobs]\n",
    "runs: &r [jobs]\n",
])
def test_a_declaration_in_a_form_that_is_not_read_holds_everything(home, yaml):
    put(home, "template.yaml", yaml)
    assert hold(home) == (ALL, acl.RUN_DECLARATION)


@pytest.mark.parametrize("yaml", [
    "name: a\nmetrics:\n  runs: 5\n",                    # a key of that name inside another block
    "name: a  # runs: [x]\n",
    "---\nname: a\n",
])
def test_a_template_with_no_declaration_holds_nothing(home, yaml):
    put(home, "template.yaml", yaml)
    assert hold(home) == (set(), None)


@pytest.mark.parametrize("yaml, folders", [
    ('runs: ["my tools", звіти]\n', {"my tools", "звіти"}),
    ("runs:\n  - 'my tools/'\n  - звіти\n", {"my tools", "звіти"}),
])
def test_a_declared_folder_may_hold_spaces_and_other_alphabets(home, yaml, folders):
    put(home, "template.yaml", yaml)
    for folder in folders:
        (home / folder).mkdir()
    assert hold(home) == (folders | TEMPLATE, None)


def test_a_declared_script_that_is_not_there_yet_holds_its_folder(home):
    put(home, "template.yaml", "runs: [jobs/nightly.py]\n")
    (home / "jobs").mkdir()
    assert hold(home) == ({"jobs"} | ALWAYS | TEMPLATE, None)
    assert not share_may_write(home, "jobs/helper.py")


def test_a_declared_name_in_the_home_that_is_not_a_folder_makes_the_home_a_run_folder(home):
    put(home, "template.yaml", "runs: [main.py]\n")
    assert hold(home)[1] == acl.RUN_HOME_DECLARED
    put(home, "template.yaml", "runs: [jobs]\n")                      # not there yet: read as a script
    assert hold(home)[1] == acl.RUN_HOME_DECLARED
    (home / "jobs").mkdir()
    assert hold(home) == ({"jobs"} | TEMPLATE, None)


@pytest.mark.parametrize("resolve", [False, True])
def test_a_declared_path_through_links_that_never_settle_holds_everything(home, resolve):
    put(home, "template.yaml", "runs: [work/jobs]\n")
    (home / "work").symlink_to(home / "loop")
    (home / "loop").symlink_to(home / "work")
    assert hold(home, resolve=resolve) == (ALL, acl.RUN_LINKED)


def test_a_named_script_through_links_that_never_settle_holds_everything(home):
    skill(home, "python3 work/jobs/run.py")
    (home / "work").symlink_to(home / "loop")
    (home / "loop").symlink_to(home / "work")
    assert hold(home, resolve=True) == (ALL, acl.RUN_LINKED)


# ---- not being sure never opens what was held ---------------------------------------------------

def test_when_the_folders_are_unknown_uploads_and_the_temp_folder_are_held_too(home):
    put(home, "template.yaml", "runs: {}\n")
    for rel in ("notes/a.md", "uploads/brief.txt", "uploads/jobs/run.py", ".tmp/scratch.txt"):
        assert not share_may_write(home, rel), rel
    assert policy.decide(policy.OWNER, policy.WRITE, "notes/a.md", str(home),
                         run_dirs=acl.run_dirs(str(home))).allowed


def test_a_home_that_is_a_run_folder_keeps_the_locks_inside_uploads(home):
    put(home, "template.yaml", "runs: [., uploads/jobs]\n")
    (home / "uploads/jobs").mkdir(parents=True)
    folders, cause = hold(home)
    assert cause == acl.RUN_HOME_DECLARED and {".", "uploads/jobs"} <= folders
    assert not share_may_write(home, "uploads/jobs/run.py") and share_may_write(home, "uploads/brief.txt")


def test_a_script_named_inside_uploads_stays_held_when_the_home_is_a_run_folder(home):
    skill(home, "python3 main.py\npython3 uploads/tools/x.py\n")
    put(home, "main.py")
    assert not share_may_write(home, "uploads/tools/y.py") and share_may_write(home, "uploads/brief.txt")


def test_more_run_folders_than_the_limit_holds_everything(home):
    put(home, "template.yaml", "runs:\n" + "".join(f"  - d{i}\n" for i in range(acl.RUN_DIRS_MAX + 1)))
    for i in range(acl.RUN_DIRS_MAX + 1):
        (home / f"d{i}").mkdir()
    assert hold(home) == (ALL, acl.RUN_OVER_LIMIT)


@pytest.mark.parametrize("rel", ["template.yaml", "CLAUDE.md", ".mcp.json"])
def test_something_that_is_not_a_file_where_text_would_be_holds_everything(home, rel):
    os.mkfifo(home / rel)
    assert hold(home) == (ALL, acl.RUN_UNREADABLE)


# ---- only the owner chooses what the scan reads -------------------------------------------------

@pytest.mark.parametrize("link", [".claude/skills/report/SKILL.md", ".claude/skills/more", ".claude/rules",
                                  "CLAUDE.md", "template.yaml", ".mcp.json"])
def test_a_link_from_the_agents_own_text_to_a_place_others_change_holds_everything(home, link):
    put(home, "notes/shared.md", "Nothing here names a script.\n")
    (home / link).parent.mkdir(parents=True, exist_ok=True)
    (home / link).symlink_to(home / ("notes" if "." not in Path(link).name[1:] else "notes/shared.md"))
    assert hold(home) == (ALL, acl.RUN_LINKED)


def test_a_link_between_the_agents_own_instruction_files_is_read(home):
    put(home, "CLAUDE.md", "Run `python3 jobs/run.py`.\n")
    (home / "AGENTS.md").symlink_to(home / "CLAUDE.md")
    put(home, ".claude/shared/more.md", "node tools/x.js\n")
    (home / ".claude/skills/report/SKILL.md").symlink_to(home / ".claude/shared/more.md")
    folders, cause = hold(home)
    assert cause is None and {"jobs", "tools"} <= folders


# ---- the program configuration and the imports --------------------------------------------------

@pytest.mark.parametrize("rel, text, folders", [
    (".mcp.json", '{"mcpServers": {"a": {"command": "python3", "args": ["servers/a.py"]}}}', {"servers"}),
    (".mcp.json", '{"mcpServers": {"a": {"command": "node",\n  "args": [\n    "mcp/server",\n    "--port", "1"]}}}',
     {"mcp"}),
    (".mcp.json", '{"mcpServers": {"a": {"command": "venv/bin/python", "args": ["-m", "srv"]}}}', {"venv"}),
    (".claude/settings.json", '{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": '
                              '"python3 \\"$CLAUDE_PROJECT_DIR\\"/checks/stop.py"}]}]}}', {"checks"}),
    (".claude/settings.local.json", '{"statusLine": {"type": "command", "command": "~/status/line.sh"}}', {"status"}),
    (".gemini/settings.json", '{"mcpServers": {"a": {"command": "node", "args": ["gem/server.js"]}}}', {"gem"}),
    ("opencode.json", '{"mcp": {"a": {"type": "local", "command": ["node", "oc/server.js"]}}}', {"oc"}),
    (".codex/config.toml", '[mcp_servers.a]\ncommand = "node"\nargs = ["cx/server.js"]\n', {"cx"}),
])
def test_scripts_the_agents_program_configuration_names_are_held(home, rel, text, folders):
    put(home, rel, text)
    found, cause = hold(home)
    assert cause is None and folders <= found, found


def test_configuration_that_names_no_path_in_the_home_holds_nothing(home):
    put(home, ".mcp.json", '{"mcpServers": {"a": {"command": "npx", "args": ["-y", "@scope/server"], '
                           '"env": {"URL": "https://example.com/mcp", "MODE": "stdio"}},'
                           '"b": {"type": "http", "url": "http://mcp-server:8080/mcp"}}}')
    put(home, ".claude/settings.json", '{"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command",'
                                       ' "command": "env -i HOME=/home/developer /usr/local/bin/python3 -I -S '
                                       '/opt/trinity/hooks/turn-tier-guard.py"}]}]}}')
    assert hold(home) == (set(), None)


def test_a_file_the_instructions_import_is_held_and_read(home):
    put(home, "CLAUDE.md", "See @docs/guide.md and @~/rules/style.md for the rest.\n")
    put(home, "docs/guide.md", "Run `python3 jobs/run.py`. More in @deeper.md.\n")
    put(home, "docs/deeper.md", "node tools/x.js\n")
    put(home, "docs/other.md", "python3 elsewhere/y.py\n")
    folders, cause = hold(home)
    assert cause is None
    assert {"docs/guide.md", "rules/style.md", "docs/deeper.md", "jobs", "tools"} <= folders
    assert "elsewhere" not in folders and "docs" not in folders
    assert not share_may_write(home, "docs/guide.md") and share_may_write(home, "docs/other.md")


def test_an_imported_file_that_is_a_link_elsewhere_holds_everything(home):
    put(home, "CLAUDE.md", "@docs/guide.md\n")
    put(home, "notes/a.md", "x")
    (home / "docs").mkdir()
    (home / "docs/guide.md").symlink_to(home / "notes/a.md")
    assert hold(home) == (ALL, acl.RUN_LINKED)


# ---- what one scan costs -------------------------------------------------------------------------

def test_more_named_scripts_than_the_limit_holds_everything(home):
    skill(home, "".join(f"Run `python3 tools{i}/s.py`\n" for i in range(acl.RUN_ENTRIES_MAX + 1)))
    assert hold(home) == (ALL, acl.RUN_OVER_LIMIT)


def test_a_scan_stops_reading_once_it_is_over_the_limit(home, monkeypatch):
    """Past the limit the answer cannot change, so the rest of the text is not worked through."""
    skill(home, "".join(f"Run `python3 tools{i}/s.py`\n" for i in range(20 * acl.RUN_ENTRIES_MAX)))
    calls, real = [0], acl._run_path

    def counted(*a, **k):
        calls[0] += 1
        return real(*a, **k)
    monkeypatch.setattr(acl, "_run_path", counted)
    assert acl.run_scan(str(home))["error"] == acl.RUN_OVER_LIMIT
    assert calls[0] <= 10 * acl.RUN_ENTRIES_MAX


def test_the_bounds_are_the_documented_ones():
    assert (acl.RUN_ENTRIES_MAX, acl.RUN_MOVES_MAX, acl.RUN_DIRS_MAX) == (2000, 32, 500)
    assert (acl.RUN_SCAN_MAX_FILES, acl.RUN_SCAN_MAX_BYTES) == (2000, 8 * 1024 * 1024)


# ---- every cause has words -----------------------------------------------------------------------

def test_every_cause_has_a_sentence_for_the_person_refused():
    causes = (acl.RUN_HOME_SCRIPT, acl.RUN_HOME_DECLARED, acl.RUN_DECLARATION, acl.RUN_OVER_LIMIT,
              acl.RUN_UNREADABLE, acl.RUN_LINKED, acl.RUN_UNKNOWN_FOLDER)
    texts = [acl.run_cause_text(cause) for cause in causes]
    assert all(text and text.endswith(".") for text in texts) and len(set(texts)) == len(causes)
    assert acl.run_cause_text(None) == "" and acl.run_cause_text("something-new") == acl.run_cause_text(acl.RUN_UNREADABLE)
