"""Every place a skill runs something is read as a run (trinity-enterprise#1579).

`command_allow_list` reads the agent's own text for the files it runs. A run
has a place in a command line: the word after an interpreter (past its options
and their values), the code after `-c` or `eval`, the word after `exec` or
`source`, a command's name inside a shell code block or a program's
configuration, and what a `$(...)` runs. The word in that place is held by
what in it is plain file-name text. Whatever the shell fills in (a variable,
a default, a trim, a command's output, a glob, quoting) is not, and a word with
nothing plain left holds every file. A `${NAME:-value}` default is read as its
value, as a variable the text assigns is.

Text that is not a command line (prose, a table, a JSON example) is not read
as one, and the platform's own settings name no folder.
Related flow: docs/memory/feature-flows/file-browser.md
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from services import command_allow_list as acl
from services import file_path_policy as policy

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
ALL = {".", "uploads", ".tmp"}
P = "print('ok')\n"


@pytest.fixture
def home(tmp_path):
    base = Path(os.path.realpath(tmp_path)) / "home"
    (base / ".claude/skills/report").mkdir(parents=True)
    return base


def put(home, rel, text=P):
    (home / rel).parent.mkdir(parents=True, exist_ok=True)
    (home / rel).write_text(text)


def skill(home, text):
    put(home, ".claude/skills/report/SKILL.md", text)


def cause(home):
    return acl.run_hold(str(home))[1]


def share_may(home, rel, verb=policy.WRITE, tier=policy.SHARE):
    path = policy.normalize(rel, str(home))
    folders = acl.run_hold(str(home), resolve=True)[0]
    return policy.decide(tier, verb, path, str(home), run_dirs=acl.run_dirs_at(path, folders)).allowed


def shell(text):
    return "```bash\n" + text + "\n```\n"


# ---- the class: whatever stands where a run's script goes --------------------------------------------
# `{w}` is the word in the run's place. Each place is checked with words the
# shell fills in entirely (every file held) and with words that fix part of a
# path (that path held, the rest open).

PLACES = [
    "python3 {w}",
    "python3 -X utf8 {w}",
    "python3 -W ignore {w}",
    "python3 -u {w}",
    "node --max-old-space-size 4096 {w}",
    "node -r ./setup.js {w}",
    "bash {w}",
    "bash -x {w}",
    "uv run {w}",
    "npx tsx {w}",
    "deno run -A {w}",
    "cd tools && python3 {w}",
    "env A=1 python3 {w}",
    "nohup python3 {w} &",
    "timeout 30 python3 {w}",
    "exec python3 {w}",
    "if python3 {w}; then echo ok; fi",
    "python3 {w} | tee out.txt",
    "X=$(python3 {w})",
    "Run `python3 {w}` every hour.",
    shell("{w} --once"),
    shell("source {w}"),
    shell("exec {w}"),
    shell("nohup {w} &"),
    shell("uv run {w}"),
]
FILLED_IN = [
    '"$S"',
    '"${S}"',
    "$1",
    '"$@"',
    '"${S#./}"',
    "${FILE%.txt}",
    '"${S/old/new}"',
    '"${!NAME}"',
    '"${ITEMS[0]}"',
    '"$(cat .current)"',
    '"$(ls -t | head -1)"',
    "\"$(find . -name 'run*.py' | head -1)\"",
]


@pytest.mark.parametrize("word", FILLED_IN)
@pytest.mark.parametrize("place", PLACES)
def test_a_run_whose_word_the_shell_fills_in_holds_every_file(home, place, word):
    skill(home, place.format(w=word) + "\n")
    folders, why = acl.run_hold(str(home))
    assert why == acl.RUN_UNKNOWN_FOLDER, (place, word, folders)
    assert {os.path.relpath(path, home) for path in folders} == ALL


PARTLY_FIXED = [
    ('"$W/tools/check.py"', "work/tools/check.py", "work/tools/helper.py"),
    ('"${D:-tools}/check.py"', "tools/check.py", "tools/helper.py"),
    ('"${CHECK:-tools/check.py}"', "tools/check.py", "tools/helper.py"),
    ('"$(git rev-parse --show-toplevel)/tools/check.py"', "tools/check.py", "tools/helper.py"),
    ("*/check.py", "app/check.py", "app/helper.py"),
]


@pytest.mark.parametrize("word, script, beside", PARTLY_FIXED)
@pytest.mark.parametrize("place", PLACES)
def test_a_run_whose_word_fixes_part_of_the_path_holds_that_path(home, place, word, script, beside):
    if any(form in place for form in ("{w} --once", "source {w}", "exec {w}\n", "nohup {w} &\n")):
        script, beside = script.replace(".py", ".sh"), beside.replace(".py", ".sh")
        word = word.replace(".py", ".sh")
    skill(home, place.format(w=word) + "\n")
    put(home, script)
    put(home, "notes/a.md")
    assert cause(home) not in acl.RUN_NOT_KNOWN, (place, word)
    assert not share_may(home, script), (place, word)
    assert not share_may(home, beside), (place, word)
    assert share_may(home, "notes/a.md"), (place, word)


# ---- defaults are read as their value ----------------------------------------------------------------

@pytest.mark.parametrize("text, script", [
    ('python3 "${REPORT:-scripts/report.py}"', "scripts/report.py"),
    ('SCRIPT="${1:-scripts/report.py}"\npython3 "$SCRIPT"', "scripts/report.py"),
    ('bash "${S:=ops/run.sh}"', "ops/run.sh"),
    ('node "${ENTRY:-dist/index.js}"', "dist/index.js"),
    ('python3 ${S-./jobs/run.py}', "jobs/run.py"),
    ('SCRIPT=${SCRIPT:-check.py}\npython3 "$SCRIPT"', "tools/check.py"),
])
def test_a_default_the_text_gives_is_read_as_the_script(home, text, script):
    skill(home, text + "\n")
    put(home, script)
    put(home, "notes/a.md")
    assert cause(home) not in acl.RUN_NOT_KNOWN
    folder = os.path.dirname(script)
    for rel in (script, folder + "/helper.py"):
        assert not share_may(home, rel), rel
    assert share_may(home, "notes/a.md")


# ---- globs -------------------------------------------------------------------------------------------

@pytest.mark.parametrize("text, script", [
    ("python3 */main.py", "app/main.py"),
    ("python3 **/run.py", "a/b/run.py"),
    ("bash */run.sh", "a/run.sh"),
])
def test_a_glob_at_the_start_of_a_script_word_is_a_glob(home, text, script):
    skill(home, text + "\n")
    put(home, script)
    put(home, "notes/a.md")
    assert not share_may(home, script)
    assert not share_may(home, os.path.dirname(script) + "/helper.py")
    assert share_may(home, "notes/a.md")


def test_a_glob_of_scripts_at_the_top_holds_the_home_when_one_lies_there(home):
    skill(home, "bash *.sh\n")
    put(home, "go.sh", "echo ok\n")
    assert cause(home) == acl.RUN_HOME_SCRIPT
    assert not share_may(home, "notes/a.md")


def test_a_glob_named_in_prose_is_not_a_run(home):
    skill(home, "Search the `*.py` files and **bold** words for TODO markers.\n")
    put(home, "setup.py")
    assert cause(home) is None
    assert share_may(home, "notes/a.md")


# ---- options and their values ------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    'python3 -X utf8 tools/check.py "$ARG"',
    'python3 -u tools/check.py "$ARG"',
    'node --require ./setup.js tools/check.js "$ARG"',
    'python3 -W ignore tools/check.py --out "$OUT"',
])
def test_the_arguments_after_the_script_are_not_the_script(home, text):
    skill(home, text + "\n")
    put(home, "tools/check.py")
    assert cause(home) not in acl.RUN_NOT_KNOWN
    assert not share_may(home, "tools/helper.py")
    assert share_may(home, "notes/a.md")


# ---- code handed on to run ---------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    'bash -c "$CMD"',
    'sh -c "$CMD"',
    'eval "$CMD"',
    'python3 -c "$CODE"',
    'node -e "$(cat entry.txt)"',
    'Then `exec "$RUNNER" --once`.',
    'Then `eval "$CMD"`.',
    shell('"$SCRIPT" --once'),
    shell("$RUNNER"),
    shell('X=$("$SCRIPT")'),
    shell('eval "$(cat notes/commands)"'),
])
def test_code_the_text_does_not_fix_holds_every_file(home, text):
    skill(home, text + "\n")
    assert cause(home) == acl.RUN_UNKNOWN_FOLDER, text


@pytest.mark.parametrize("text, held", [
    ("bash -c 'cd tools && ./build.sh'", "tools/build.sh"),
    ('sh -c "python3 tools/check.py"', "tools/check.py"),
    ('eval "python3 tools/check.py"', "tools/check.py"),
    (shell('"$VENV/bin/python" tools/check.py'), "tools/check.py"),
])
def test_code_the_text_fixes_holds_what_it_runs(home, text, held):
    skill(home, text + "\n")
    put(home, held)
    assert cause(home) not in acl.RUN_NOT_KNOWN
    assert not share_may(home, held)
    assert share_may(home, "notes/a.md")


@pytest.mark.parametrize("text", [
    'eval "$(ssh-agent -s)"',
    shell('set -a; eval "$(tool settings --shell)"; set +a'),
    'bash -c "echo $GREETING"',
    shell("source <(tool completion bash)"),
])
def test_code_a_named_program_prints_is_that_programs(home, text):
    skill(home, text + "\n")
    assert cause(home) is None, text
    assert share_may(home, "notes/a.md")


# ---- what is not a command line ----------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "The `$HOME` folder holds the agent's files.\n",
    "| Name | Meaning |\n|---|---|\n| `$API_URL` | where it calls |\n",
    '```json\n{\n  "$startDate": "2024-01-01",\n  "$owner": "[Your Name]"\n}\n```\n',
    "```\n$ python3 tools/check.py\n```\n",
    "```bash\n# \"$SCRIPT\" is set by the caller; see below\npython3 tools/check.py\n```\n",
    "Costs: $5 per run; `${VAR:-default}` references are expanded.\n",
])
def test_text_that_is_not_a_command_line_does_not_hold_every_file(home, text):
    skill(home, text)
    put(home, "tools/check.py")
    assert cause(home) is None, text
    assert share_may(home, "notes/a.md")


def test_cd_in_a_sentence_moves_nowhere(home):
    skill(home, "You can cd into the folder, or cd back, and run things as is.\n\n`python3 tools/check.py`\n")
    folders = acl.run_hold(str(home))[0]
    rels = {os.path.relpath(path, home) for path in folders}
    assert not any(rel.split("/")[0] in ("into", "back", "as") for rel in rels), rels
    assert "tools" in rels


def test_a_quoted_command_in_an_example_is_read_as_a_command_not_a_file_name(home):
    skill(home, '```json\n{"hooks": [{"command": "bash check-path.sh"}]}\n```\n')
    folders = acl.run_hold(str(home))[0]
    assert not any(" " in os.path.basename(path) for path in folders), folders
    put(home, "hooks/check-path.sh", "echo\n")
    assert not share_may(home, "hooks/helper.sh")


def test_a_quoted_path_with_a_space_is_still_a_path(home):
    skill(home, 'python3 "my tools/check.py"\n')
    put(home, "my tools/check.py")
    assert not share_may(home, "my tools/helper.py")


# ---- a script named without a folder ----------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "```\npython3 report.py --weekly\n```\n",
    "Change into its folder, then run `python3 report.py`.\n",
])
def test_a_script_named_without_a_folder_is_held_wherever_it_lies(home, text):
    skill(home, text)
    put(home, "tools/report.py")
    put(home, "notes/a.md")
    assert not share_may(home, "tools/report.py")
    assert not share_may(home, "tools/helper.py")
    assert not share_may(home, "other/report.py")
    assert share_may(home, "notes/a.md")


def test_a_file_name_mentioned_in_prose_is_not_held_elsewhere(home):
    skill(home, "Edit `config.py` when the defaults change.\n")
    put(home, "lib/config.py")
    assert share_may(home, "lib/helper.py")


# ---- sourcing, environment paths, modules ------------------------------------------------------------

def test_sourcing_a_hidden_settings_file_holds_only_that_file(home):
    skill(home, shell("source .env\nsource ~/.bashrc"))
    put(home, ".env", "A=1\n")
    assert cause(home) is None
    assert share_may(home, "notes/a.md")


def test_sourcing_a_script_holds_its_folder(home):
    skill(home, shell("source venv/bin/activate\n. ./env"))
    put(home, "venv/bin/activate", "x\n")
    put(home, "env", "x\n")
    assert not share_may(home, "venv/bin/python3")
    assert cause(home) == acl.RUN_HOME_SCRIPT


def test_a_folder_a_program_loads_code_from_is_held(home):
    skill(home, "PYTHONPATH=src python3 -m app.main\n")
    put(home, "src/app/main.py")
    assert not share_may(home, "src/app/helper.py")
    assert share_may(home, "notes/a.md")


def test_a_module_a_runner_starts_is_held(home):
    skill(home, "uv run -m tools.report\n")
    put(home, "tools/report.py")
    assert not share_may(home, "tools/report.py")


# ---- the platform's own settings ---------------------------------------------------------------------

SEEDED = {"extraKnownMarketplaces": {"abilityai": {"source": {"source": "github", "repo": "abilityai/abilities"}}},
          "enabledPlugins": {"trinity@abilityai": True}}


def test_the_settings_the_platform_puts_in_every_home_hold_nothing(home):
    put(home, ".claude/settings.json", json.dumps(SEEDED))
    (home / ".claude/skills/report").rmdir()
    assert acl.run_hold(str(home)) == ((), None)
    assert share_may(home, "abilityai/x.md") and share_may(home, "package.json") and share_may(home, "bin/x")


def test_a_marketplace_in_a_folder_of_the_home_is_held(home):
    data = {"extraKnownMarketplaces": {"local": {"source": {"source": "directory", "path": "./market"}}}}
    put(home, ".claude/settings.json", json.dumps(data))
    put(home, "market/plugin/hooks/run.sh", "echo\n")
    assert not share_may(home, "market/plugin/hooks/run.sh")


def test_a_permission_names_a_run_only_for_a_command(home):
    data = {"permissions": {"allow": ["Bash(./tools/check.sh:*)", "Edit(docs/**)", "Read(notes/**)"]}}
    put(home, ".claude/settings.json", json.dumps(data))
    put(home, "tools/check.sh", "echo\n")
    assert not share_may(home, "tools/helper.sh")
    assert share_may(home, "docs/a.md") and share_may(home, "notes/a.md")


# ---- folders held by name ----------------------------------------------------------------------------

@pytest.mark.parametrize("rel", [
    "scripts/report.py",
    "scripts/new/helper.py",
    ".npm/_npx/0123abcd/node_modules/pkg/index.js",
    ".cache/uv/archive-v0/abc/pkg/main.py",
    ".local/share/uv/tools/pkg/bin/run",
])
@pytest.mark.parametrize("tier", [policy.SHARE, policy.KEY])
def test_these_folders_are_owner_tier_whatever_the_text_says(home, rel, tier):
    assert not share_may(home, rel, tier=tier)
    assert share_may(home, rel, tier=policy.OWNER)


def test_a_scripts_link_holds_the_folder_it_leads_to(home):
    """The `scripts` folder's own rule (`file_path_policy.run_folder_targets`
    and `in_run_folder`, which both consumers apply), not the scan's."""
    put(home, "real/report.py")
    os.symlink("real", home / "scripts")
    linked = policy.run_folder_targets(str(home), os.path.realpath)
    assert policy.in_run_folder(str(home / "real/helper.py"), str(home), linked=linked)
    assert not policy.in_run_folder(str(home / "notes/a.md"), str(home), linked=linked)
    assert share_may(home, "notes/a.md")


def test_a_folder_named_scripts_below_the_top_is_not_held_by_name(home):
    assert share_may(home, "docs/scripts/talk.md")


# ---- one scan reads a bounded amount -----------------------------------------------------------------

def test_more_words_that_may_run_something_than_one_scan_reads_holds_everything(home):
    skill(home, " ".join(f"python3 d{i}/x.py" for i in range(acl.RUN_WORDS_MAX)) + "\n")
    assert cause(home) == acl.RUN_OVER_LIMIT


@pytest.mark.parametrize("body", [
    lambda n: " ".join(f"python3 d{i}/x.py" for i in range(n)),
    lambda n: " ".join(f'"$W/t{i}/x.py"' for i in range(n)),
    lambda n: " ".join(f"x{i}.py" for i in range(n)),
    lambda n: 'cd "$W" && ' + " ".join(f"python3 n{i}.py" for i in range(n)),
    lambda n: " ".join(f'"$(python3 d{i}/x.py)"' for i in range(n)),
])
def test_one_long_line_is_read_in_bounded_time(home, body):
    """The guard runs on every file-tool write; its timeout is far above this."""
    text = body(600_000)[: acl.RUN_SCAN_MAX_BYTES - 64]
    skill(home, text)
    started = time.perf_counter()
    acl.run_hold(str(home), resolve=True)
    assert time.perf_counter() - started < 5.0


# ---- the doors ----------------------------------------------------------------------------------------

DOOR_CASES = {
    "default": ({".claude/skills/r/SKILL.md": 'python3 "${REPORT:-tools/report.py}"\n', "tools/report.py": P},
                ["tools/report.py", "tools/helper.py"]),
    "glob": ({".claude/skills/r/SKILL.md": "python3 */main.py\n", "app/main.py": P}, ["app/main.py", "app/helper.py"]),
    "glob_top": ({".claude/skills/r/SKILL.md": "bash *.sh\n", "go.sh": "echo\n"}, ["go.sh", "notes/a.md"]),
    "option": ({".claude/skills/r/SKILL.md": 'python3 -X utf8 "$SCRIPT"\n'}, ["notes/a.md"]),
    "bare_name": ({".claude/skills/r/SKILL.md": "```\npython3 report.py --weekly\n```\n", "tools/report.py": P},
                  ["tools/report.py", "tools/helper.py"]),
    "command": ({".claude/skills/r/SKILL.md": shell('"$RUNNER" --once')}, ["notes/a.md"]),
    "cache": ({".mcp.json": json.dumps({"mcpServers": {"a": {"command": "npx", "args": ["-y", "@scope/pkg"]}}})},
              [".npm/_npx/abc/node_modules/@scope/pkg/index.js"]),
}


def _home(tmp_path, files):
    base = (tmp_path / "home").resolve()
    for rel, text in files.items():
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text(text)
    return base


def _router():
    spec = importlib.util.spec_from_file_location("_test1579s_agent_files",
                                                  str(_REPO / "docker/base-image/agent_server/routers/files.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("case", [case for case in DOOR_CASES if case != "cache"])   # a class the backend refuses
def test_the_agent_server_refuses_a_share_write_there(case, tmp_path, monkeypatch):
    files, paths = DOOR_CASES[case]
    mod = _router()
    base = _home(tmp_path, files)
    monkeypatch.setattr(mod, "_HOME", base)
    monkeypatch.setattr(mod, "_ALLOW_LIST_PATH", str(tmp_path / "no-list.json"))
    app = FastAPI()
    app.include_router(mod.router)
    client = TestClient(app)
    got = {rel: client.put("/api/files", params={"path": rel, "tier": "share"}, json={"content": "x"}).status_code
           for rel in paths}
    assert set(got.values()) == {403}, got
    assert client.put("/api/files", params={"path": paths[0], "tier": "owner"}, json={"content": "x"}).status_code == 200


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
        yield _load("_turn_tier_guard_1579s", _HOOKS / "turn-tier-guard.py"), lib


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
    monkeypatch.setattr(guard, "ask_turn", lambda container, agent, run_: guard.Turn(("share", False, "person", None)))
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        guard.run_hook(guard.main)
    return exc.value.code, capsys.readouterr()


@pytest.mark.parametrize("case", list(DOOR_CASES))
def test_a_shared_turn_cannot_write_there(case, hook, tmp_path, monkeypatch, capsys):
    files, paths = DOOR_CASES[case]
    base = _home(tmp_path, files)
    code, _ = _write(hook, base, monkeypatch, capsys, paths[0], tmp_path)
    assert code == 2


def test_a_scan_that_runs_past_its_time_holds_everything(home, monkeypatch):
    skill(home, "python3 tools/check.py\n" * 300)
    monkeypatch.setattr(acl, "RUN_SECONDS_MAX", 0.0)
    assert cause(home) == acl.RUN_OVER_LIMIT


def test_the_scan_stops_well_inside_the_guards_own_timeout():
    """The scan's own stop stays far below the file-tool guard's registered
    timeout."""
    registration = json.loads((_REPO / "docker/base-image/hooks/managed-settings.d/60-turn-tier-guard.json").read_text())
    timeout = registration["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"]
    assert acl.RUN_SECONDS_MAX * 4 <= timeout


def test_nested_commands_on_one_long_line_are_read_in_bounded_time(home):
    text = " ".join(f'"$(a "$(b "$(c "$(python3 d{i}/x.py)")")")"' for i in range(200_000))
    skill(home, text[: acl.RUN_SCAN_MAX_BYTES - 64])
    started = time.perf_counter()
    acl.run_hold(str(home), resolve=True)
    assert time.perf_counter() - started < acl.RUN_SECONDS_MAX + 1.0


# ---- more of the class ---------------------------------------------------------------------------------

@pytest.mark.parametrize("text", [
    "Then run python3 `cat .current` to finish.\n",
    '"$SCRIPT" --once\n',
    shell('python3 < "$S"'),
    shell("bash <<EOF\n$CMD\nEOF"),
    shell('bash -c "$(cat notes/cmd)"'),
    shell('case "$1" in\n  start) "$RUNNER" --once ;;\nesac'),
])
def test_more_runs_the_shell_fills_in_hold_every_file(home, text):
    skill(home, text)
    assert cause(home) == acl.RUN_UNKNOWN_FOLDER, text


def test_a_comment_in_a_code_block_is_still_read(home):
    skill(home, shell("# afterwards: ./tools/check.sh --all\necho done"))
    put(home, "tools/check.sh", "echo\n")
    assert not share_may(home, "tools/helper.sh")


def test_a_name_filled_in_in_the_current_folder_holds_every_such_name(home):
    skill(home, shell("# Usage: ./run_[action].sh [args]"))
    put(home, "run_go.sh", "echo\n")
    assert cause(home) == acl.RUN_HOME_SCRIPT


# ---- ordinary text keeps ordinary folders open -------------------------------------------------------

@pytest.mark.parametrize("text, folder", [
    ("Easy parsing with standard bash tools.\n", "tools"),
    ("- `./agents/` holds the agent definitions\n", "agents"),
    ('```json\n{"commands": ["./commands"]}\n```\n', "commands"),
    ("Technologies: `typescript`, `python`, `docker`, `aws`\n", "docker"),
    ("Each node in the graph has data.\n", "in"),
])
def test_a_folder_a_sentence_mentions_stays_open(home, text, folder):
    skill(home, text)
    put(home, folder + "/a.md", "x\n")
    assert cause(home) is None
    assert share_may(home, folder + "/new.md")


@pytest.mark.parametrize("text", [
    "Destination (default: `./$PROJECT_NAME`).\n",
    "the bare text node after `</strong>` becomes a grid item\n",
    shell('if [[ "$line" =~ ^(start|stop)$ ]]; then echo ok; fi'),
    shell("ls tools | xargs -I{} dirname {} | sort -u"),
    shell("exec {fd}< <(tool stream --id x)"),
    shell("python3 tools/check.py > out.txt 2>&1"),
    shell("cfg() { awk '/^x/{y=1;next}\n  y && $(1)==\"a\" { print }' file; }\nV=\"$(cfg name)\""),
    shell("cat > notes/x.md <<'EOF'\n$SUMMARY\nEOF"),
    shell('UV="$(command -v uv || echo "$HOME/.local/bin/uv")"\n"$UV" run tools/check.py'),
    shell("tool --region <region> --workspace <workspace id> --out data"),
    '```json\n{"start": "node dist/index.js", "tests_run": "python -m pytest tests/ -q (41 passed)"}\n```\n',
    shell('gh issue comment 1 --body "Re-run on \\`$SHA\\` ($(date -u +%F))"'),
])
def test_shell_that_fixes_what_it_runs_does_not_hold_every_file(home, text):
    skill(home, text)
    put(home, "tools/check.py")
    assert cause(home) is None, text
    assert share_may(home, "notes/a.md")


# ---- a file with a second name -----------------------------------------------------------------------
# Below the owner, with no allowed commands and no `scripts` folder (as here),
# a file that has a second name is refused only when that
# other name lies where the file would be held: a writer that wrote through
# the name would change it there.

LINKED = {".claude/skills/r/SKILL.md": "python3 tools/check.py\n", "tools/check.py": P, "notes/a.md": "a\n",
          ".cache/uv/archive-v0/x/m.py": P}


def _linked_home(tmp_path, partner):
    base = _home(tmp_path, LINKED)
    os.link(base / partner, base / ("notes/second" + os.path.splitext(partner)[1]))
    return base, "notes/second" + os.path.splitext(partner)[1]


def _agent_put(tmp_path, monkeypatch, base, rel, look_max=None):
    mod = _router()
    monkeypatch.setattr(mod, "_HOME", base)
    monkeypatch.setattr(mod, "_ALLOW_LIST_PATH", str(tmp_path / "no-list.json"))
    if look_max is not None:
        monkeypatch.setattr(mod._allow_list, "RUN_LINK_LOOK_MAX", look_max)
    app = FastAPI()
    app.include_router(mod.router)
    return TestClient(app).put("/api/files", params={"path": rel, "tier": "share"}, json={"content": "x"})


@pytest.mark.parametrize("partner, refused", [
    ("notes/a.md", False),
    ("tools/check.py", True),
    (".cache/uv/archive-v0/x/m.py", True),
])
def test_the_agent_server_refuses_a_second_name_only_of_a_held_file(tmp_path, monkeypatch, partner, refused):
    base, rel = _linked_home(tmp_path, partner)
    r = _agent_put(tmp_path, monkeypatch, base, rel)
    assert (r.status_code == 403) == refused, r.text
    if refused:
        assert r.json()["detail"]["code"] in ("hard_linked_file", "run_folder")


def test_the_agent_server_holds_a_second_name_it_cannot_finish_looking_for(tmp_path, monkeypatch):
    base, rel = _linked_home(tmp_path, "notes/a.md")
    r = _agent_put(tmp_path, monkeypatch, base, rel, look_max=1)
    assert r.status_code == 403 and r.json()["detail"]["code"] == "hard_linked_file", r.text


@pytest.mark.parametrize("partner, refused", [
    ("notes/a.md", False),
    ("tools/check.py", True),
    (".cache/uv/archive-v0/x/m.py", True),
])
def test_a_shared_turn_refuses_a_second_name_only_of_a_held_file(hook, tmp_path, monkeypatch, capsys, partner, refused):
    base, rel = _linked_home(tmp_path, partner)
    code, _ = _write(hook, base, monkeypatch, capsys, rel, tmp_path)
    assert (code == 2) == refused


def test_a_shared_turn_holds_a_second_name_it_cannot_finish_looking_for(hook, tmp_path, monkeypatch, capsys):
    base, rel = _linked_home(tmp_path, "notes/a.md")
    monkeypatch.setattr(sys.modules["command_allow_list"], "RUN_LINK_LOOK_MAX", 1)
    code, _ = _write(hook, base, monkeypatch, capsys, rel, tmp_path)
    assert code == 2


# ---- a folder's delete looks inside it, up to a bound ---------------------------------------------------

@pytest.mark.parametrize("look_max, status", [(None, 200), (3, 403)])
def test_a_folder_delete_below_the_owner_looks_only_so_far_inside(tmp_path, monkeypatch, look_max, status):
    files = {".claude/skills/r/SKILL.md": 'python3 "$W/tools/check.py"\n'}
    files.update({f"free/n{i}.md": "x\n" for i in range(6)})
    base = _home(tmp_path, files)
    mod = _router()
    monkeypatch.setattr(mod, "_HOME", base)
    monkeypatch.setattr(mod, "_ALLOW_LIST_PATH", str(tmp_path / "no-list.json"))
    if look_max is not None:
        monkeypatch.setattr(mod, "_RUN_DELETE_LOOK_MAX", look_max)
    app = FastAPI()
    app.include_router(mod.router)
    r = TestClient(app).delete("/api/files", params={"path": "free", "tier": "share"})
    assert r.status_code == status, r.text


def test_a_folder_delete_below_the_owner_is_refused_when_a_held_name_is_inside(tmp_path, monkeypatch):
    base = _home(tmp_path, {
        ".claude/skills/r/SKILL.md": "```bash\npython3 check.py\n```\n",
        "free/deep/check.py": "x\n",
        "other/n.md": "x\n",
    })
    mod = _router()
    monkeypatch.setattr(mod, "_HOME", base)
    monkeypatch.setattr(mod, "_ALLOW_LIST_PATH", str(tmp_path / "no-list.json"))
    app = FastAPI()
    app.include_router(mod.router)
    client = TestClient(app)
    assert client.delete("/api/files", params={"path": "free", "tier": "share"}).status_code == 403
    assert client.delete("/api/files", params={"path": "other", "tier": "share"}).status_code == 200


# ---- a key in a home whose every file is held ------------------------------------------------------------

@pytest.mark.parametrize("script, rel, status", [
    ("top.py", "CLAUDE.md", 403),
    ("top.py", "AGENTS.md", 403),
    ("top.py", "template.yaml", 403),
    ("top.py", ".claude/skills/s/SKILL.md", 200),
    ("top.py", ".claude/rules/r.md", 200),
    ("tools/top.py", "CLAUDE.md", 200),
    ("tools/top.py", "template.yaml", 200),
])
def test_a_key_writes_instruction_files_only_where_the_home_is_not_held_whole(tmp_path, monkeypatch, script, rel, status):
    base = _home(tmp_path, {
        ".claude/skills/top/SKILL.md": f"Run `python3 {script}`.\n",
        "top.py": "x\n",
        "tools/top.py": "x\n",
        "CLAUDE.md": "x\n",
        "template.yaml": "name: a\n",
    })
    mod = _router()
    monkeypatch.setattr(mod, "_HOME", base)
    monkeypatch.setattr(mod, "_ALLOW_LIST_PATH", str(tmp_path / "no-list.json"))
    app = FastAPI()
    app.include_router(mod.router)
    r = TestClient(app).put("/api/files", params={"path": rel, "tier": "key"}, json={"content": "x"})
    assert r.status_code == status, r.text
    if status == 403:
        assert r.json()["detail"]["code"] == "run_folder"
        assert r.json()["detail"]["cause"] == "home_script"


# ---- code inside code, read only so deep ------------------------------------------------------------------

@pytest.mark.parametrize("depth, held", [(4, True), (5, False)])
def test_code_handed_on_deeper_than_is_read_holds_every_file(home, depth, held):
    skill(home, shell("eval " * depth + "python3 tools/x.py"))
    put(home, "tools/x.py")
    assert cause(home) == (None if held else acl.RUN_UNKNOWN_FOLDER)
    assert not share_may(home, "tools/x.py")
    assert share_may(home, "notes/a.md") is held


# ---- names that are not paths --------------------------------------------------------------------------

def test_the_plugins_a_settings_file_enables_are_names_not_paths(home):
    put(home, ".claude/settings.json", json.dumps({"enabledPlugins": {"tools/x.py@local": True}}))
    (home / ".claude/skills/report").rmdir()
    assert acl.run_hold(str(home)) == ((), None)


def test_a_capital_r_in_a_sentence_starts_nothing(home):
    skill(home, "Column R lists/costs for each row.\n")
    assert acl.run_hold(str(home)) == ((), None)


# ---- a here-doc a shell reads, written outside a code block -------------------------------------------

def test_a_here_doc_given_to_a_shell_in_plain_text_is_read_as_code(home):
    skill(home, "bash <<EOF\ncd tools\n./deploy\nEOF\n")
    put(home, "tools/deploy", "echo\n")
    assert not share_may(home, "tools/deploy")
    assert not share_may(home, "tools/x")
    assert share_may(home, "notes/a.md")


def test_a_here_doc_given_to_another_program_in_plain_text_is_its_input(home):
    skill(home, "cat <<EOF\ncd tools\n./deploy\nEOF\n")
    assert acl.run_hold(str(home)) == ((), None)


# ---- the guard's whole time ---------------------------------------------------------------------------

def test_the_guard_finishes_its_scan_and_its_question_well_inside_its_timeout(hook):
    """The scan's own stop and two platform requests at their socket timeout
    add up to at most half the guard's registered timeout. This is arithmetic
    on the configured values, not a measured time."""
    guard, _lib = hook
    registration = json.loads((_REPO / "docker/base-image/hooks/managed-settings.d/60-turn-tier-guard.json").read_text())
    timeout = registration["hooks"]["PreToolUse"][0]["hooks"][0]["timeout"]
    assert acl.RUN_SECONDS_MAX + 2 * guard.HTTP_TIMEOUT_SECONDS <= timeout / 2
