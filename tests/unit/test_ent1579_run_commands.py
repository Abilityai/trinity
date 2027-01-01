"""A command a skill names, in the places below, holds its folder (trinity-enterprise#1579).

`command_allow_list` reads the agent's own text for the files it runs, and
`file_path_policy` keeps those at owner tier. This file covers the places a
command's name stands besides the word after an interpreter:

- a path written as a command's name in a shell code block: alone, after
  assignments, after the programs that start another listed below, after
  `|`, `&&`, `||`, `;`, `!`, `then` and `do`, quoted, after a prompt, on a
  continued line, in a function, and in what `$(...)` or a backquote runs;
- the last command of a subshell (`(cd tools && ./deploy)`), while a `case`
  pattern before `)` stays a pattern;
- a command a skill, an agent or a command file names in its frontmatter
  (a hook's `command`, an MCP server's `command` and `args`);
- a command a skill runs before its prompt (`` !`...` ``);
- a runtime's own state folder under the temp folder (`.tmp/opencode`), where
  package runners started by that runtime keep what they start.

One scan also lists the top of the home a bounded number of entries.
Related flow: docs/memory/feature-flows/file-browser.md
"""
from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from services import command_allow_list as acl
from services import file_path_policy as policy

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
S = "#!/bin/sh\necho ok\n"


@pytest.fixture
def home(tmp_path):
    base = Path(os.path.realpath(tmp_path)) / "home"
    (base / ".claude/skills/report").mkdir(parents=True)
    return base


def put(home, rel, text=S):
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


def fence(text, lang="bash"):
    return "# Release\n\n```" + lang + "\n" + text + "\n```\n"


# ---- a path where a command's name stands, in a shell code block -------------------------------------

COMMAND_PLACES = [
    "tools/deploy --prod",
    "FOO=1 tools/deploy --prod",
    "~/tools/deploy --prod",
    "{home}/tools/deploy --prod",
    'tools/deploy --out "$OUT"',
    "time tools/deploy",
    "command tools/deploy",
    "exec tools/deploy",
    "watch -n 5 tools/deploy",
    "nohup tools/deploy &",
    "sudo -u developer tools/deploy",
    "env A=1 tools/deploy",
    "timeout 30 tools/deploy",
    "nice -n 5 tools/deploy",
    "! tools/deploy",
    "echo go | tools/deploy",
    "make && tools/deploy",
    "false || tools/deploy",
    "true; tools/deploy",
    "sleep 1 & tools/deploy",
    "if [ -x tools/deploy ]; then tools/deploy; fi",
    "while true; do tools/deploy; done",
    "{ tools/deploy; }",
    '"tools/deploy" --prod',
    "'tools/deploy' --prod",
    "\\\ntools/deploy --prod",
    "deploy() { tools/deploy --prod; }\ndeploy",
    "X=$(tools/deploy)",
    "X=`tools/deploy`",
    "bash <<EOF\ntools/deploy\nEOF",
    "bash -c 'tools/deploy --prod'",
]


@pytest.mark.parametrize("text", COMMAND_PLACES)
def test_a_path_where_a_commands_name_stands_holds_its_folder(home, text):
    put(home, "tools/deploy")
    skill(home, fence(text.replace("{home}", str(home))))
    assert not share_may(home, "tools/deploy"), text
    assert not share_may(home, "tools/helper"), text
    assert share_may(home, "notes/a.md"), text


@pytest.mark.parametrize("lang", ["sh", "zsh", "fish", "shell"])
def test_every_shell_label_reads_a_commands_name(home, lang):
    put(home, "tools/deploy")
    skill(home, fence("tools/deploy --prod", lang))
    assert not share_may(home, "tools/deploy")


def test_a_command_after_a_prompt_in_a_console_block_is_read(home):
    put(home, "tools/deploy")
    skill(home, fence("$ tools/deploy --prod\nDeployed.", "console"))
    assert not share_may(home, "tools/deploy")


def test_a_path_after_cd_and_a_step_up_is_read(home):
    put(home, "tools/deploy")
    put(home, "bin2/post")
    skill(home, fence("cd tools && ./deploy && ../bin2/post"))
    assert not share_may(home, "bin2/post")


def test_a_program_in_a_virtual_environment_holds_its_environment(home):
    put(home, ".venv/bin/mycli", "#!/home/developer/.venv/bin/python\nimport mycli\n")
    put(home, ".venv/lib/python3.13/site-packages/mycli/__init__.py", "print(1)\n")
    skill(home, fence(".venv/bin/mycli sync"))
    assert not share_may(home, ".venv/bin/mycli")
    assert not share_may(home, ".venv/lib/python3.13/site-packages/mycli/__init__.py")
    assert share_may(home, "notes/a.md")


def test_a_program_in_the_homes_own_bin_does_not_hold_the_home(home):
    put(home, "bin/run")
    skill(home, fence("bin/run --once"))
    assert not share_may(home, "bin/run")
    assert cause(home) is None
    assert share_may(home, "notes/a.md")


def test_an_instruction_file_block_is_read_as_a_skill_is(home):
    put(home, "tools/deploy")
    put(home, "CLAUDE.md", fence("tools/deploy --prod"))
    assert not share_may(home, "tools/deploy")


def test_a_command_a_skill_runs_before_its_prompt_is_read(home):
    put(home, "tools/status")
    skill(home, "## Context\n\n- Status: !`tools/status --short`\n")
    assert not share_may(home, "tools/status")
    assert share_may(home, "notes/a.md")


# ---- the last command of a subshell; a case pattern ---------------------------------------------------

@pytest.mark.parametrize("text, rel", [
    ("(cd tools && ./deploy.sh)", "tools/deploy.sh"),
    ("(cd tools && ./deploy)", "tools/deploy"),
    ("(tools/deploy)", "tools/deploy"),
    ("(cd tools; ./deploy --once)", "tools/deploy"),
    ("( cd tools && ./deploy )", "tools/deploy"),
    ("X=$(cd tools && ./deploy)", "tools/deploy"),
    ("(cd tools && bash deploy)", "tools/deploy"),
    ("(\n  cd tools &&\n  ./deploy)", "tools/deploy"),
])
def test_the_last_command_of_a_subshell_is_read(home, text, rel):
    put(home, rel)
    skill(home, fence(text))
    assert not share_may(home, rel), text


def test_a_filled_in_last_command_of_a_subshell_holds_every_file(home):
    skill(home, fence('(cd tools && "$RUNNER")'))
    assert cause(home) == acl.RUN_UNKNOWN_FOLDER


@pytest.mark.parametrize("text", [
    'case "$1" in\n  start|stop) tools/deploy "$1" ;;\n  *) echo usage ;;\nesac',
    'case "$f" in\n  *.py) echo python ;;\n  *.sh) echo shell ;;\nesac',
    'case "$f" in *.py) tools/deploy ;; esac',
])
def test_a_case_pattern_is_not_a_command(home, text):
    put(home, "tools/deploy")
    put(home, "top.py", "print(1)\n")
    put(home, "top.sh", "echo\n")
    skill(home, fence(text))
    assert cause(home) is None, text
    assert share_may(home, "notes/a.md")


# ---- commands named in frontmatter ---------------------------------------------------------------------

FRONTMATTER = [
    (".claude/skills/report/SKILL.md",
     ("---\nname: report\nhooks:\n  PreToolUse:\n    - matcher: Bash\n      hooks:\n        - type: command\n"
      "          command: '\"$CLAUDE_PROJECT_DIR\"/hooks/guard'\n---\nBody.\n"), "hooks/guard"),
    (".claude/skills/report/SKILL.md",
     "---\nname: report\nhooks:\n  Stop:\n    - hooks:\n        - type: command\n          command: ~/hooks/stop\n---\n",
     "hooks/stop"),
    (".claude/skills/report/SKILL.md",
     "---\nname: report\nhooks:\n  Stop:\n    - hooks:\n        - {type: command, command: hooks/stop --quiet}\n---\n",
     "hooks/stop"),
    (".claude/agents/helper.md",
     "---\nname: helper\nhooks:\n  Stop:\n    - hooks:\n        - type: command\n          command: \"hooks/stop\"\n---\n",
     "hooks/stop"),
    (".claude/commands/ship.md",
     "---\ndescription: ship\nhooks:\n  Stop:\n    - hooks:\n        - type: command\n          command: hooks/stop\n---\n",
     "hooks/stop"),
    (".claude/skills/report/SKILL.md",
     ("---\nname: report\nhooks:\n  Stop:\n    - hooks:\n        - type: command\n          command: |\n            hooks/stop --quiet\n"
      "        - type: command\n          command: echo done\n---\n"), "hooks/stop"),
    (".claude/agents/helper.md", "---\nname: helper\nmcpServers:\n  srv:\n    command: ./mcp/server\n    args: []\n---\n",
     "mcp/server"),
    (".claude/agents/helper.md", "---\nname: helper\nmcpServers:\n  srv:\n    command: tools/server\n---\n",
     "tools/server"),
    (".claude/agents/helper.md", "---\nname: helper\nmcpServers:\n  srv:\n    command: node\n    args: [mcp/index]\n---\n",
     "mcp/index"),
    (".claude/agents/helper.md",
     "---\nname: helper\nmcpServers:\n  srv:\n    command: python3\n    args:\n      - mcp/serve\n      - --stdio\n---\n",
     "mcp/serve"),
    (".claude/agents/helper.md", "---\nname: helper\nmcpServers:\n  - command: node\n    args: [mcp/srv]\n---\n",
     "mcp/srv"),
]


@pytest.mark.parametrize("where, text, rel", FRONTMATTER)
def test_a_command_named_in_frontmatter_holds_its_folder(home, where, text, rel):
    put(home, rel)
    put(home, where, text)
    assert not share_may(home, rel), text
    assert share_may(home, "notes/a.md")


def test_a_quoted_frontmatter_command_is_read_as_the_string_it_holds(home):
    """The hook spelling the runtime documents: a YAML string holding the
    shell's own quotes. Read as that string, it names `hooks/guard` in the home."""
    put(home, "hooks/guard")
    skill(home, '---\nname: report\nhooks:\n  Stop:\n    - hooks:\n        - type: command\n'
                '          command: "\\"$CLAUDE_PROJECT_DIR\\"/hooks/guard"\n---\n')
    assert not share_may(home, "hooks/guard")
    assert not share_may(home, "hooks/other")
    assert share_may(home, "notes/guard")


def test_frontmatter_that_names_no_command_holds_nothing(home):
    skill(home, "---\nname: report\ndescription: Writes tools/report output to notes/ for the team\n"
                "allowed-tools: Read, Write\n---\nBody.\n")
    put(home, "tools/report")
    assert cause(home) is None
    assert share_may(home, "tools/report")
    assert share_may(home, "notes/a.md")


# ---- a runtime's own state folder ----------------------------------------------------------------------

@pytest.mark.parametrize("rel", [
    ".tmp/opencode/cache/uv/archive-v0/abc/pkg/__init__.py",
    ".tmp/opencode/data/uv/tools/pkg/bin/run",
    ".tmp/opencode/bin/run",
    ".tmp/opencode/data/opencode/bin/rg",
    ".tmp/opencode/turns/exec-1/opencode/plugin/p.js",
])
@pytest.mark.parametrize("tier", [policy.SHARE, policy.KEY])
def test_a_runtimes_state_folder_is_owner_tier(home, rel, tier):
    assert not share_may(home, rel, tier=tier)
    assert share_may(home, rel, tier=policy.OWNER)


@pytest.mark.parametrize("rel", [".tmp/scratch.txt", ".tmp/opencode-notes.md", ".tmp/work/opencode/a.txt"])
def test_the_rest_of_the_temp_folder_stays_open(home, rel):
    assert share_may(home, rel)


# ---- one scan lists the top of the home a bounded number of entries ------------------------------------

def test_a_home_with_more_top_entries_than_a_scan_lists_holds_everything(home, monkeypatch):
    monkeypatch.setattr(acl, "RUN_TOP_MAX", 5)
    skill(home, "bash run_*.sh\n")
    for i in range(6):
        put(home, f"note{i}.md", "x\n")
    assert cause(home) == acl.RUN_OVER_LIMIT
    assert acl.run_scan(str(home))["error"] == acl.RUN_OVER_LIMIT


def test_a_bare_name_in_a_home_with_more_top_entries_than_a_scan_lists_holds_everything(home, monkeypatch):
    monkeypatch.setattr(acl, "RUN_TOP_MAX", 5)
    skill(home, "python3 report.py\n")
    for i in range(6):
        put(home, f"note{i}.md", "x\n")
    assert cause(home) == acl.RUN_OVER_LIMIT


def test_a_home_within_the_listing_bound_is_read(home, monkeypatch):
    monkeypatch.setattr(acl, "RUN_TOP_MAX", 50)
    skill(home, "bash run_*.sh\n")
    for i in range(6):
        put(home, f"note{i}.md", "x\n")
    assert cause(home) is None
    assert share_may(home, "note0.md")


# ---- the doors -----------------------------------------------------------------------------------------

DOOR_CASES = {
    "command_name": ({".claude/skills/r/SKILL.md": fence("tools/deploy --prod"), "tools/deploy": S},
                     ["tools/deploy", "tools/helper"]),
    "after_time": ({".claude/skills/r/SKILL.md": fence("time tools/deploy"), "tools/deploy": S}, ["tools/deploy"]),
    "subshell": ({".claude/skills/r/SKILL.md": fence("(cd tools && ./deploy.sh)"), "tools/deploy.sh": S},
                 ["tools/deploy.sh"]),
    "skill_hook": ({".claude/skills/r/SKILL.md": FRONTMATTER[1][1], "hooks/stop": S}, ["hooks/stop"]),
    "agent_server": ({".claude/agents/a.md": FRONTMATTER[6][1], "mcp/server": S}, ["mcp/server"]),
}


def _home(tmp_path, files):
    base = (tmp_path / "home").resolve()
    for rel, text in files.items():
        (base / rel).parent.mkdir(parents=True, exist_ok=True)
        (base / rel).write_text(text)
    return base


def _router():
    spec = importlib.util.spec_from_file_location("_test1579c_agent_files",
                                                  str(_REPO / "docker/base-image/agent_server/routers/files.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("case", list(DOOR_CASES))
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
        yield _load("_turn_tier_guard_1579c", _HOOKS / "turn-tier-guard.py"), lib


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


HOOK_CASES = dict(DOOR_CASES, runtime_state=({}, [".tmp/opencode/cache/uv/archive-v0/abc/pkg/__init__.py"]))


@pytest.mark.parametrize("case", list(HOOK_CASES))
def test_a_shared_turn_cannot_write_there(case, hook, tmp_path, monkeypatch, capsys):
    files, paths = HOOK_CASES[case]
    base = _home(tmp_path, dict(files, **{"notes/a.md": "a\n"}))
    code, _ = _write(hook, base, monkeypatch, capsys, paths[0], tmp_path)
    assert code == 2
    code, _ = _write(hook, base, monkeypatch, capsys, "notes/b.md", tmp_path)
    assert code == 0
