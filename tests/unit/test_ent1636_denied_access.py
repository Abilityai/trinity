"""The rules of the list only the owner may use (trinity-enterprise#1636): what
an entry is, and when a path, a tool, a shell command or an MCP argument is on
the list. Real files in a temp home.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import importlib.util
import json
import os
import time
import unicodedata
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_SPEC = importlib.util.spec_from_file_location(
    "denied_access_1636", _REPO / "src/backend/services/denied_access.py")
D = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(D)


@pytest.fixture
def home(tmp_path):
    root = Path(os.path.realpath(tmp_path)) / "home"
    for rel in ("ledger/notes.txt", "ledger/deep/more.txt", "open/notes.txt", "reports/q1/plan.txt",
                "My Docs/a file.txt", ".env"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x")
    return root


LIST = ["ledger", "reports/q1/plan.txt", "My Docs/a file.txt"]


def shell(home, command, paths=None, **kw):
    return D.shell_names(command, LIST if paths is None else paths, home=str(home), **kw)


# ---- what an entry is ------------------------------------------------------------

@pytest.mark.parametrize("raw", ["ledger", "ledger/", "./ledger", "~/ledger", "/home/developer/ledger",
                                 "//home/developer//ledger/", "  ledger "])
def test_one_place_has_one_spelling(raw):
    assert D.clean([raw], [])[0] == ["ledger"]


@pytest.mark.parametrize("raw, code", [
    ("", "empty"), ("   ", "empty"), (None, "empty"), (7, "empty"),
    ("~", "whole_home"), (".", "whole_home"), ("/home/developer/", "whole_home"), ("/home", "whole_home"),
    ("/", "whole_home"), ("/etc/hosts", "outside_home"), ("/home/developer2/x", "outside_home"),
    ("a/../b", "parent_folder"), ("../x", "parent_folder"),
    ("*.pem", "bad_character"), ("a?b", "bad_character"), ("a\nb", "bad_character"), ("a$b", "bad_character"),
    ("a\\b", "bad_character"), ("a~b", "bad_character"), ("a\u202eb", "bad_character"),
    ("x" * 257, "too_long"),
    ("CLAUDE.md", "instructions"), ("docs/AGENTS.md", "instructions"), (".claude", "instructions"),
    (".claude/skills/x", "instructions"), ("sub/.claude/settings.json", "instructions"),
    (".trinity/pipelines", "published"), (".trinity", "published"), (".trinity/pipeline-state/a", "published"),
    ("shared-out", "shared_out"), ("shared-out/x", "shared_out"),
])
def test_a_path_that_cannot_be_listed_is_refused_with_its_reason(raw, code):
    paths, tools, problem = D.clean(["fine", raw], [])
    assert paths is None and tools is None
    assert (problem.code, problem.field, problem.index) == (code, "paths", 1)
    assert problem.message and "{" not in problem.message


@pytest.mark.parametrize("raw, kept", [
    ("WebFetch", "WebFetch"), ("Agent", "Task"), ("Task", "Task"), ("mcp__stripe", "mcp__stripe"),
    ("mcp__stripe__*", "mcp__stripe"), ("mcp__stripe__create_refund", "mcp__stripe__create_refund"),
    ("mcp__my_server__do", "mcp__my_server__do")])
def test_a_tool_is_kept_by_one_name(raw, kept):
    assert D.clean([], [raw])[1] == [kept]


@pytest.mark.parametrize("raw, code", [
    ("webfetch", "unknown_tool"), ("WebFetsh", "unknown_tool"), ("mcp__", "bad_tool_name"),
    ("mcp__a b", "bad_tool_name"), ("Bash(ls:*)", "unknown_tool"), ("mcp__a,Read", "bad_tool_name"),
    ("mcp__" + "a" * 130, "too_long"), ("", "empty")])
def test_a_tool_name_nobody_knows_is_refused(raw, code):
    problem = D.clean([], [raw])[2]
    assert (problem.code, problem.field, problem.index) == (code, "tools", 0)


def test_the_number_of_entries_is_bounded_and_repeats_are_dropped():
    assert D.clean([f"a{i}" for i in range(20)], [])[2] is None
    assert D.clean([f"a{i}" for i in range(21)], [])[2].code == "too_many"
    assert D.clean(["a", "./a"], ["Task", "Agent"])[:2] == (["a"], ["Task"])
    assert D.clean("a", [])[2].code == "not_a_list"


def test_a_name_in_any_letters_is_one_name_however_it_is_composed():
    composed, split = "Отчёты/й", unicodedata.normalize("NFD", "Отчёты/й")
    assert composed != split
    assert D.clean([split], [])[0] == [composed]
    assert D.named([composed], split)


# ---- a path --------------------------------------------------------------------

@pytest.mark.parametrize("path, on", [
    ("ledger", True), ("ledger/notes.txt", True), ("/home/developer/ledger/deep/x", True),
    ("open/../ledger/x", True), ("ledger2", False), ("ledger.txt", False), ("Ledger", False),
    ("open/ledger", False), ("/etc/ledger", False)])
def test_a_folder_holds_what_is_in_it_and_nothing_beside_it(path, on):
    assert D.named(["ledger"], path) is on


def test_a_folder_above_counts_only_when_asked():
    assert not D.named(["a/b/c"], "a")
    assert D.named(["a/b/c"], "a", above=True)
    assert D.named(["a/b/c"], "/home/developer", above=True)
    assert not D.named(["a/b/c"], "a/x", above=True)


def test_an_unreadable_list_holds_every_path():
    assert D.named([D.EVERYTHING], "anything")
    assert D.shell_names("ls", [D.EVERYTHING])


def test_links_lead_nowhere_new(home):
    (home / "door").symlink_to(home / "ledger")                 # a link to a listed folder
    (home / "real").mkdir()
    (home / "real/x.txt").write_text("x")
    (home / "listed_link").symlink_to(home / "real")            # a listed link
    places = D.roots(["ledger", "listed_link"], str(home))
    assert D.held(places, str(home / "door/notes.txt"))
    assert D.held(places, str(home / "real/x.txt"))
    assert not D.held(places, str(home / "open/notes.txt"))
    assert D.held(places, str(home), above=True)


def test_a_second_name_of_a_listed_file_is_the_listed_file(home):
    os.link(home / "ledger/deep/more.txt", home / "open/other.txt")
    os.link(home / "open/notes.txt", home / "open/copy.txt")
    places = D.roots(["ledger"], str(home))
    assert D.second_name(places, str(home / "open/other.txt"))
    assert not D.second_name(places, str(home / "open/copy.txt"))
    assert shell(home, "cat open/other.txt")


def test_a_folder_with_a_way_to_a_listed_file_is_found(home, monkeypatch):
    places = D.roots(["ledger"], str(home))
    assert not D.tree_reaches(places, str(home / "open"))
    os.link(home / "ledger/notes.txt", home / "open/other.txt")
    assert D.tree_reaches(places, str(home / "open"))
    (home / "open/other.txt").unlink()
    (home / "open/door").symlink_to(home / "ledger/deep")
    assert D.tree_reaches(places, str(home / "open"))
    (home / "open/door").unlink()
    monkeypatch.setattr(D, "_LOOK_MAX", 0)
    assert D.tree_reaches(places, str(home / "open"))       # too large to look through


def test_saved_conversations_are_history_but_notes_and_the_own_session_are_not(home):
    base = home / ".claude/projects/-home"
    own = str(base / "s1")
    for rel, old in (("s2.jsonl", True), ("s2/tool-results/a.txt", True), ("memory/MEMORY.md", False),
                     ("s1/tool-results/a.txt", False)):
        assert D.history(str(base / rel), str(home), own) is old, rel
    assert D.history(str(home / ".codex/sessions/x"), str(home))
    base.mkdir(parents=True)
    assert D.history(str(home / ".claude"), str(home), above=True) and D.history(str(home), str(home), above=True)
    assert not D.history(str(home / "open"), str(home), above=True)
    assert shell(home, "cat .claude/projects/-home/s2.jsonl", own_session=own)
    assert shell(home, "cat .claude/projects/-home/s2.jsonl", paths=[])      # a list of tools only
    assert not shell(home, "cat .claude/projects/-home/s1/tool-results/a.txt", own_session=own)


# ---- a tool ----------------------------------------------------------------------

def test_a_server_covers_its_tools_and_no_other_servers():
    assert D.tool_listed(["mcp__stripe"], "mcp__stripe__refund")
    assert not D.tool_listed(["mcp__stripe"], "mcp__stripe_test__refund")
    assert D.tool_listed(["mcp__a__b"], "mcp__a__b") and not D.tool_listed(["mcp__a__b"], "mcp__a__bc")
    assert D.tool_listed(["Task"], "Agent")
    assert not D.tool_listed(["Task"], "Task__x")


@pytest.mark.parametrize("entry, tool", [
    ("mcp__a__b", "mcp__a__b__pay"),              # a server whose own name holds `__`
    ("mcp__a", "mcp__a__b__pay"),
    ("mcp__my_server", "mcp__my server__pay"),    # a server as its settings name it
    ("mcp__my_server__pay", "mcp__my.server__pay")])
def test_an_mcp_entry_covers_everything_under_its_name(entry, tool):
    assert D.clean([], [entry])[1] == [entry]
    assert D.tool_listed([entry], tool)
    assert D.tool_names(["Task", "WebFetch"]) == ["Task", "Agent", "WebFetch"]


@pytest.mark.parametrize("command, on", [
    ("claude --allowedTools mcp__stripe__refund", True), ("echo mcp__stripe", True),
    ("echo mcp__stripe_test__x", False), ("echo mcp__stripes", False), ("git commit -m 'WebFetch'", False)])
def test_a_command_that_names_a_listed_mcp_tool(command, on):
    assert D.shell_names_tool(command, ["mcp__stripe", "WebFetch"]) is on


# ---- a shell command ---------------------------------------------------------------

@pytest.mark.parametrize("command", [
    "cat ledger/notes.txt", "cat ./ledger/notes.txt", "cat ~/ledger/notes.txt", "cat $HOME/ledger/notes.txt",
    'cat "${HOME}/ledger/notes.txt"', "cat led'ger'/notes.txt", 'cat l"edg"er/notes.txt', "cat led\\ger/notes.txt",
    "cd ledger && cat notes.txt", "cd ledger;cat notes.txt", "(cat<ledger/notes.txt)", "cat open/../ledger/notes.txt",
    "bash -c 'cat ledger/notes.txt'", "python3 -c \"print(open('ledger/notes.txt').read())\"",
    "tar --file=ledger/x -x", "scp host:x ledger/", "cat led*/notes.txt", "cat le?ger/notes.txt",
    "cat */notes.txt", "ls [l]edger", "echo $(cat ledger/notes.txt)", "echo `cat ledger/notes.txt`",
    "cd reports/q1 && cat plan.txt", "cat 'My Docs/a file.txt'", "cat My\\ Docs/a\\ file.txt",
    "bash -c 'cat \"My Docs/a file.txt\"'", "cat {ledger,open}/notes.txt", "ls\ncat ledger/notes.txt",
    "cat ledger/\\\nnotes.txt",
])
def test_a_command_that_names_a_listed_path_is_caught(home, command):
    assert shell(home, command), command


@pytest.mark.parametrize("command", [
    "ls", "ls -la open", "cat open/notes.txt", "git status", "cat ledger.txt", "cat ledgers/notes.txt",
    "cat open/ledger.txt", "python3 run.py --mode fast", "echo done > open/out.txt", "cat open/*.txt",
    "ls reports/q1", "env FOO=1 python3 x.py", "env",
])
def test_an_ordinary_command_is_not(home, command):
    assert not shell(home, command), command


def test_the_folder_the_command_runs_in_counts(home):
    assert shell(home, "cat notes.txt", cwd=str(home / "ledger"))
    assert not shell(home, "cat notes.txt", cwd=str(home / "open"))
    assert shell(home, "cat $PWD/notes.txt", cwd=str(home / "ledger"))


@pytest.mark.parametrize("command", ["env", "printenv", "printenv TOKEN", "export -p", "set", "declare -x",
                                     "ls; env | sort", "cat /proc/self/environ", "A=1 env", "/usr/bin/env"])
def test_with_dot_env_listed_the_variables_are_not_printed_either(home, command):
    assert shell(home, command, paths=[".env"])
    assert not shell(home, command, paths=["ledger"])


@pytest.mark.parametrize("command", ["set -e; ls", "env FOO=1 python3 x.py", "export A=1", "ls"])
def test_a_command_that_only_sets_one_runs(home, command):
    assert not shell(home, command, paths=[".env"])


def test_a_command_too_long_to_read_counts_as_naming_one(home):
    assert shell(home, "echo " + "a" * D.MAX_COMMAND_LEN)


@pytest.mark.parametrize("build", [
    lambda n: "echo " + "ledge/" * n, lambda n: "'" * n, lambda n: "a " * n, lambda n: "\\" * n,
    lambda n: "ledger" * n, lambda n: "~" * n, lambda n: "$HOME" * n, lambda n: "a=b:" * n])
def test_the_check_stays_quick_on_a_long_command(home, build):
    size = D.MAX_COMMAND_LEN // max(1, len(build(1000)) // 1000 + 1)
    started = time.monotonic()
    shell(home, build(size), paths=[f"ledger{i}/deep/x" for i in range(20)])
    assert time.monotonic() - started < 3


# ---- a folder above a listed path ----------------------------------------------------

def takes(home, command, paths=None, **kw):
    return D.shell_takes_above(command, ["reports/q1/plan.txt", "a/b/c"] if paths is None else paths,
                               home=str(home), **kw)


@pytest.mark.parametrize("command", [
    "mv reports r2", "mv ./reports/ r2", "mv ~/reports r2", "mv $HOME/reports r2", "sudo mv reports r2",
    "/bin/mv reports r2", "\\mv reports r2", "mv 'reports' r2", "mv -t r2 reports", "mv open/notes.txt reports r2",
    "mv rep* r2", "mv repor{ts,x} r2", "mv reports/q1 q2", "rm -rf reports", "rm -r open reports", "rm -rf *",
    "rmdir reports", "rename reports r2 reports", "git mv reports r2", "git rm -r reports", "git clean -fdx",
    "find reports -delete", "find . -name x -exec rm {} \\;", "echo reports | xargs -I{} mv {} r2",
    "D=reports; mv $D r2", "mv $(echo reports) r2", "for d in reports; do mv $d x; done",
    "bash -c 'mv reports r2'", "ls; mv reports r2", "cd a && mv b x", "cd a/b && mv ../b ../z",
    "cd reports && mv $PWD ../r2", 'cd reports && mv "$(pwd)" ../r2', "cd open && cd - && mv reports r2",
    "(cd open); mv reports r2", "rsync -a --remove-source-files reports/ r2/", "tar --remove-files -cf x.tar reports",
    "python3 -c \"import os; os.rename('reports','r2')\"", "python3 -c \"import shutil; shutil.rmtree('reports')\"",
    "node -e \"require('fs').renameSync('reports','r2')\"",
])
def test_a_folder_above_a_listed_path_is_not_moved_or_deleted(home, command):
    (home / "a/b").mkdir(parents=True)
    assert takes(home, command), command


@pytest.mark.parametrize("command", [
    "ls reports", "mv open/notes.txt reports/", "mv open/notes.txt reports", "rm open/notes.txt", "rm -rf open",
    "rm reports/other.txt", "cd open && rm -rf reports", "cd open && rm -rf *", "cd open && find . -delete",
    "find open -name '*.pyc' -delete", "f=open/notes.txt; rm $f", "cp open/notes.txt reports/",
    "python3 -c \"print('reports'.replace('r', 'x'))\"", "git commit -m 'remove old notes'",
])
def test_beside_it_files_still_move_and_go(home, command):
    assert not takes(home, command), command


def test_the_folder_it_runs_in_is_one_too(home):
    inside = str(home / "reports")
    assert takes(home, "mv . ../r2", cwd=inside) and takes(home, 'mv "$(pwd)" ../r2', cwd=inside)
    assert takes(home, "mv ../reports ../r2", cwd=inside) and not takes(home, "mv other.txt x.txt", cwd=inside)


def test_with_no_listed_path_every_folder_moves(home):
    assert not takes(home, "mv reports r2", paths=[]) and takes(home, "mv open x", paths=[D.EVERYTHING])


def test_a_link_above_a_listed_path_counts_by_both_names(home):
    (home / "way").symlink_to(home / "reports")
    assert takes(home, "rm way", paths=["way/q1"]) and takes(home, "mv reports r2", paths=["way/q1"])


@pytest.mark.parametrize("build", [
    lambda n: "mv " + "reports/ " * n, lambda n: "cd a && " * n, lambda n: "rm {a,b}" * n, lambda n: "'rm " * n,
    lambda n: "mv $x " * n, lambda n: "rm a* " * n, lambda n: "find . -delete;" * n])
def test_that_check_stays_quick_too(home, build):
    size = D.MAX_COMMAND_LEN // max(1, len(build(1000)) // 1000 + 1)
    started = time.monotonic()
    takes(home, build(size), paths=[f"ledger{i}/deep/x" for i in range(20)])
    assert time.monotonic() - started < 5


@pytest.mark.parametrize("command", [
    "cd reports && cat q*/plan.txt", "cd reports && cat {q1,x}/plan.txt", "cat reports/{q,x}1/plan.txt",
    "cd open && cat ../reports/q1/plan.txt", "cd reports; cd q1; cat pl*", "cd rep* && cat q1/pl*", "git -C reports show HEAD:./q1/pl*",
])
def test_a_pattern_or_a_brace_list_after_a_cd_is_read_from_there(home, command):
    assert shell(home, command, paths=["reports/q1/plan.txt"]), command


@pytest.mark.parametrize("command", [
    "cd open && cat n*", "cat open/{notes,x}.txt", "awk '{print $1, $2}' open/notes.txt", """echo '{"a":1,"b":2}'"""])
def test_a_pattern_or_a_brace_list_elsewhere_is_not(home, command):
    assert not shell(home, command, paths=["reports/q1/plan.txt"]), command


# ---- an MCP argument -----------------------------------------------------------------

@pytest.mark.parametrize("value, on", [
    ({"path": "ledger/notes.txt"}, True), ({"path": "~/ledger"}, True), ({"uri": None, "p": ["ledger"]}, True),
    ({"text": "please read reports/q1/plan.txt now"}, True), ({"text": "the ledger is late"}, False),
    ({"path": "open/notes.txt"}, False), ({"n": 4, "ok": True}, False)])
def test_an_argument_that_names_a_listed_path_is_caught(home, value, on):
    assert D.value_names(value, LIST, home=str(home)) is on


def test_an_absolute_path_or_file_address_is_caught(home):
    assert D.value_names({"uri": f"file://{home}/ledger/notes.txt"}, LIST, home=str(home))
    assert D.value_names({"code": f"open('{home}/ledger/notes.txt')"}, LIST, home=str(home))


TOP = ["ledger", "notes.txt", "reports/q1"]


@pytest.mark.parametrize("value", [
    {"text": "please read notes.txt now"}, {"text": "see ledger/notes"}, {"text": "open ./ledger today"},
    {"text": 'args: {"path": "ledger"}'}, {"command": "cat led*/notes.txt"}, {"path": "led*"},
    {"path": "reports/q*/plan.txt"}])
def test_an_entry_inside_a_longer_argument_is_caught(home, value):
    assert D.value_names(value, TOP, home=str(home))


@pytest.mark.parametrize("value", [
    {"path": "reports"}, {"path": "./reports"}, {"paths": ["open", "reports/"]}, {"directory": "."},
    {"source": "reports", "destination": "r2"}, {"oldPath": "reports"}, {"root": "~"}, {"path": "/"},
    {"command": "mv reports r2"}, {"args": {"cwd": "reports"}}, {"path": "rep*"}])
def test_a_folder_above_one_is_not_handed_to_a_server(home, value):
    assert D.value_names(value, TOP, home=str(home))


def test_nor_by_its_address(home):
    assert D.value_names({"uri": f"file://{home}/reports"}, TOP, home=str(home))
    assert D.value_names({"path": str(home)}, TOP, home=str(home))


@pytest.mark.parametrize("value", [
    {"q": "reports"}, {"text": "the ledger is late"}, {"text": "mynotes.txt and notes.txt.bak"},
    {"path": "open"}, {"path": "open/reports"}, {"destination": "reports/new.txt"}, {"command": "ls open"},
    {"text": "the reports are due"}, {"url": "https://example.com/reports"}])
def test_an_ordinary_argument_passes(home, value):
    assert not D.value_names(value, TOP, home=str(home))


# ---- the container's copy --------------------------------------------------------------

def test_the_file_round_trips_and_an_older_save_does_not_replace_it(tmp_path):
    path = str(tmp_path / "list.json")
    assert D.load(path)["error"] == "missing"
    assert D.write({"seq": 2, "paths": ["ledger"], "tools": ["WebFetch"]}, path) == {"written": True}
    now = D.load(path)
    assert (now["paths"], now["tools"], now["error"]) == (["ledger"], ["WebFetch"], None)
    assert now["rev"] == D.revision(["ledger"], ["WebFetch"])
    assert oct(os.stat(path).st_mode & 0o777) == "0o444"
    assert D.write({"seq": 1, "paths": [], "tools": []}, path)["reason"] == "newer"
    assert D.write({"seq": 3, "paths": [], "tools": []}, path)["written"]
    assert D.load(path)["rev"] is None


@pytest.mark.parametrize("text", ["", "{", "[]", '{"seq": 1, "paths": ["a"]}', '{"seq": true, "paths": [], "tools": []}',
                                  '{"seq": 1, "paths": [1], "tools": []}'])
def test_a_broken_file_holds_everything(tmp_path, text):
    path = tmp_path / "list.json"
    path.write_text(text)
    now = D.load(str(path))
    assert now["error"] == "unreadable" and D.named(now["paths"], "anything")


def test_the_command_reports_what_exists(home, tmp_path):
    path = str(tmp_path / "list.json")
    body = json.dumps({"seq": 1, "paths": ["ledger", "not-there"], "tools": []})
    answer = D.command(["write", body], path, str(home))
    assert answer["supported"] and answer["written"] and answer["found"] == [True, False]
    assert D.command(["nope"], path, str(home))["error"] == "usage"


def test_the_header_carries_any_name_and_refuses_anything_else():
    assert D.from_header(D.to_header(["Отчёты", "a b"])) == ("Отчёты", "a b")
    for bad in ("%%%", "e30=", "WzFd"):
        with pytest.raises(ValueError):
            D.from_header(bad)


def test_read_rules_name_both_the_place_and_what_is_in_it(home):
    rules = D.read_rules(["ledger"], str(home))
    assert f"Read(/{home}/ledger)" in rules and f"Read(/{home}/ledger/**)" in rules
    assert "Read(//opt/trinity/denied-access.json)" in D.read_rules([], str(home))
