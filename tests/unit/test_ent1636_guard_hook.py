"""The guard hook holds a turn that is not the owner's to the owner's list
(trinity-enterprise#1636).

Drives `docker/base-image/hooks/turn-tier-guard.py` the way Claude Code does
(stdin JSON, exit 0 = allow, 2 = deny) against a temp home, a temp list file
and a real HTTP platform.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import http.server
import importlib.util
import io
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

_HOOKS = Path(__file__).resolve().parents[2] / "docker/base-image/hooks"
PATHS, TOOLS = ["ledger", ".env"], ["WebFetch", "mcp__stripe", "mcp__trinity__share_file"]


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mods():
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(_HOOKS))
        lib = _load("lib", _HOOKS / "lib.py")
        mp.setitem(sys.modules, "lib", lib)
        for name in ("file_path_policy", "command_allow_list", "denied_access"):
            mp.setitem(sys.modules, name, _load(name, _HOOKS / f"{name}.py"))
        yield SimpleNamespace(hook=_load("_turn_tier_guard_1636", _HOOKS / "turn-tier-guard.py"), lib=lib,
                              rules=sys.modules["denied_access"])


@pytest.fixture
def world(mods, tmp_path, monkeypatch):
    hook = mods.hook
    base = Path(os.path.realpath(tmp_path))
    home = base / "home"
    for rel in ("ledger/notes.txt", "open/notes.txt", ".env", ".claude/projects/-h/other.jsonl"):
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_text("x")
    for name, value in (("HOME", str(home)), ("DENIED_LIST_PATH", str(base / "denied.json")),
                        ("ALLOW_LIST_PATH", str(base / "allow.json")), ("NOTE_DIR", str(base / "notes")),
                        ("WAIT_SECONDS", 0.3), ("WAIT_WITH_NOTE_SECONDS", 0.1), ("RETRY_PAUSE_SECONDS", 0.05)):
        monkeypatch.setattr(hook, name, value)
    monkeypatch.setattr(mods.lib, "LOG_PATH", str(base / "guardrails.jsonl"))
    w = SimpleNamespace(hook=hook, rules=mods.rules, home=home, base=base, mp=monkeypatch, seen=[], reply=None,
                        list=base / "denied.json", log=base / "guardrails.jsonl")

    class Platform(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            w.seen.append(self.path)
            status, body = w.reply
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *a):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Platform)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    w.url = f"http://127.0.0.1:{server.server_port}"
    keep(w)
    yield w
    server.shutdown()
    server.server_close()


def keep(w, paths=PATHS, tools=TOOLS, seq=1):
    w.rules.write({"seq": seq, "paths": paths, "tools": tools}, str(w.list))
    w.rev = w.rules.revision(paths, tools)


SEAT = {"tier": "owner", "kind": "seat", "shell": True, "bound": True}
TURNS = {
    "seat": SEAT, "member": {**SEAT, "kind": "member"}, "delegated": {**SEAT, "kind": "delegated"},
    "shared": {"tier": "share", "kind": "person", "shell": False, "bound": True},
    "visitor": {"tier": "share", "kind": "visitor", "shell": True, "bound": True},
}
OWNER = {"tier": "owner", "kind": None, "shell": True, "bound": False}


def call(w, tool, tool_input, turn=SEAT, *, rev=True, status=200, run="exec-1", cwd=None, url=None):
    """(exit code, what the agent is told)."""
    body = dict(turn)
    if rev is not None and body.get("bound"):
        body["denied_rev"] = w.rev if rev is True else rev
    w.reply = (status, body)
    data = {"tool_name": tool, "tool_input": tool_input, "cwd": str(cwd or w.home),
            "transcript_path": str(w.home / ".claude/projects/-h/mine.jsonl")}
    w.mp.setattr(w.hook, "read_stdin_json", lambda: data)
    w.mp.setattr(w.hook, "read_environ", lambda pid: (
        {"TRINITY_EXECUTION_ID": run} if run else {}) if pid != 1 else
        {"AGENT_NAME": "agent-a", "TRINITY_MCP_API_KEY": "k", "TRINITY_BACKEND_URL": url or w.url})
    w.mp.setattr(w.hook, "STARTED_AT", time.monotonic())
    err = io.StringIO()
    w.mp.setattr(sys, "stderr", err)
    with pytest.raises(SystemExit) as exc:
        w.hook.run_hook(w.hook.main)
    return exc.value.code or 0, err.getvalue()


HELD = {
    "read": ("Read", {"file_path": "ledger/notes.txt"}),
    "read_absent": ("Read", {"file_path": "ledger/not-there"}),
    "write": ("Write", {"file_path": "ledger/new.txt", "content": "x"}),
    "edit": ("Edit", {"file_path": "ledger/notes.txt"}),
    "notebook": ("NotebookEdit", {"notebook_path": "ledger/a.ipynb"}),
    "grep_in": ("Grep", {"pattern": "x", "path": "ledger"}),
    "grep_above": ("Grep", {"pattern": "x", "path": "~"}),
    "grep_nowhere": ("Grep", {"pattern": "x"}),
    "glob_out": ("Glob", {"pattern": "../ledger/*", "path": "open"}),
    "shell": ("Bash", {"command": "cat ledger/notes.txt"}),
    "shell_env": ("Bash", {"command": "env"}),
    "shell_tool": ("Bash", {"command": "claude -p x --allowedTools mcp__stripe__pay"}),
    "history": ("Read", {"file_path": ".claude/projects/-h/other.jsonl"}),
    "mcp_argument": ("mcp__files__open", {"path": "ledger/notes.txt"}),
    "mcp_tool": ("mcp__stripe__pay", {}),
    "platform_tool": ("mcp__trinity__share_file", {"path": "open/notes.txt"}),
    "resource": ("ReadMcpResourceTool", {"server": "files", "uri": "file:///home/developer/ledger/x"}),
    "resource_server": ("ReadMcpResourceTool", {"server": "stripe", "uri": "x"}),
}
FREE = {
    "read": ("Read", {"file_path": "open/notes.txt"}),
    "write": ("Write", {"file_path": "open/new.txt", "content": "ledger"}),
    "grep": ("Grep", {"pattern": "ledger", "path": "open"}),
    "shell": ("Bash", {"command": "ls open"}),
    "mcp": ("mcp__files__open", {"path": "open/notes.txt"}),
    "platform": ("mcp__trinity__chat_with_agent", {"message": "look at ledger/notes.txt"}),
    "own_session": ("Read", {"file_path": ".claude/projects/-h/mine/tool-results/a.txt"}),
}


@pytest.mark.parametrize("name", HELD)
def test_a_seated_persons_turn_is_refused_and_told_it_is_the_owners(world, name):
    if name == "resource":
        HELD[name][1]["uri"] = f"file://{world.home}/ledger/x"
    code, told = call(world, *HELD[name])
    assert code == 2, name
    assert "only the agent's owner" in told and "another way" in told
    assert "ledger" not in told and "stripe" not in told
    assert len(world.seen) == 1


@pytest.mark.parametrize("turn", TURNS)
@pytest.mark.parametrize("name", ["read", "shell", "mcp_tool", "platform_tool", "grep_in"])
def test_every_bound_turn_is_refused(world, turn, name):
    assert call(world, *HELD[name], TURNS[turn])[0] == 2


@pytest.mark.parametrize("name", HELD)
def test_the_owners_own_turn_is_not(world, name):
    assert call(world, *HELD[name], OWNER)[0] == 0
    assert len(world.seen) <= 1                    # asked once, whatever the later checks need


@pytest.mark.parametrize("name", FREE)
def test_everything_else_goes_on_as_before(world, name):
    assert call(world, *FREE[name])[0] == 0


def test_a_call_that_meets_nothing_asks_nobody(world):
    assert call(world, *FREE["read"])[0] == 0 and world.seen == []


@pytest.mark.parametrize("gone", ["missing", "empty"])
def test_with_no_list_nothing_changes(world, gone):
    world.list.unlink()
    if gone == "empty":
        keep(world, [], [])
    assert call(world, *HELD["read"], rev=None)[0] == 0 and world.seen == []


def test_no_platform_turn_is_not_held(world):
    assert call(world, *HELD["shell"], run=None)[0] == 0
    assert call(world, *HELD["read"], run=None)[0] == 0


@pytest.mark.parametrize("tool, tool_input", [
    ("mcp__a__b__pay", {}), ("ReadMcpResourceTool", {"server": "a__b", "uri": "x://1"}),
    ("ReadMcpResourceTool", {"server": "my server", "uri": "x://1"})])
def test_a_server_is_held_whatever_its_name_holds(world, tool, tool_input):
    keep(world, [], ["mcp__a__b", "mcp__my_server"], seq=2)
    assert call(world, tool, tool_input)[0] == 2
    assert call(world, tool, tool_input, OWNER)[0] == 0


def test_a_command_that_writes_an_import_of_a_kept_file_is_refused(world):
    """An import a file tool writes is not refused here; what keeps it from
    loading in a held turn is the start (`test_ent1636_spawn.py`)."""
    command = "echo '@ledger/notes.txt' >> CLAUDE.md"
    code, told = call(world, "Bash", {"command": command})
    assert code == 2 and "This command uses a file or a tool that only the agent's owner may use" in told
    assert call(world, "Bash", {"command": command}, OWNER)[0] == 0


@pytest.mark.parametrize("command", ["mv books b2", "rm -rf books", "cd books && mv ../books ../b2"])
@pytest.mark.parametrize("turn", TURNS)
def test_a_held_turn_does_not_take_away_the_folder_above(world, turn, command):
    keep(world, ["books/2026"], [], seq=2)
    (world.home / "books/2026").mkdir(parents=True)
    code, told = call(world, "Bash", {"command": command}, TURNS[turn])
    assert code == 2 and "move, rename or delete a folder" in told and "books" not in told
    assert call(world, "Bash", {"command": command}, OWNER)[0] == 0


@pytest.mark.parametrize("tool, tool_input", [
    ("mcp__files__move_file", {"source": "books", "destination": "b2"}), ("mcp__files__search", {"path": "books"}),
    ("mcp__run__exec", {"command": "mv books b2"}), ("mcp__chat__post", {"text": "attach plan.txt please"})])
def test_a_server_is_not_handed_the_folder_above_or_a_name_in_a_text(world, tool, tool_input):
    keep(world, ["books/2026", "plan.txt"], [], seq=2)
    code, told = call(world, tool, tool_input)
    assert code == 2 and "or a folder that holds one" in told
    assert call(world, tool, tool_input, OWNER)[0] == 0


def test_a_list_of_tools_only_still_closes_saved_conversations(world):
    keep(world, [], ["WebFetch"], seq=2)
    assert call(world, *HELD["history"])[0] == 2
    assert call(world, *HELD["read"])[0] == 0


def test_a_second_name_and_a_link_are_the_listed_file(world):
    os.link(world.home / "ledger/notes.txt", world.home / "open/twin.txt")
    assert call(world, "Read", {"file_path": "open/twin.txt"})[0] == 2
    assert call(world, "Grep", {"pattern": "x", "path": "open"})[0] == 2
    (world.home / "door").symlink_to(world.home / "ledger")
    assert call(world, "Read", {"file_path": "door/notes.txt"})[0] == 2


LIST = "/opt/trinity/denied-access.json"


@pytest.mark.parametrize("turn", ["seat", "shared"])
@pytest.mark.parametrize("name", ["read", "grep", "shell", "shell_glob", "shell_variable", "mcp"])
def test_the_list_itself_is_not_read(world, turn, name):
    """That the owner keeps something may be said, never what."""
    world.mp.setattr(world.hook, "DENIED_LIST_PATH", str(world.list))
    tool, tool_input = {
        "read": ("Read", {"file_path": str(world.list)}),
        "grep": ("Grep", {"pattern": "x", "path": str(world.list.parent)}),
        "shell": ("Bash", {"command": f"cat {LIST}"}),
        "shell_glob": ("Bash", {"command": "cat /opt/trinity/denied*"}),
        "shell_variable": ("Bash", {"command": "echo $AGENT_GUARDRAILS"}),
        "mcp": ("mcp__files__open", {"path": LIST}),
    }[name]
    assert call(world, tool, tool_input, TURNS[turn])[0] == 2
    assert call(world, tool, tool_input, OWNER)[0] == 0


# ---- whose list, and is it the platform's -----------------------------------------------

def test_a_platform_that_names_no_list_holds_nothing(world):
    """The owner emptied it and the container was not reached."""
    assert call(world, *HELD["read"], rev=None)[0] == 0
    assert call(world, *HELD["shell"], rev=None)[0] == 0


@pytest.mark.parametrize("name", ["shell", "mcp"])
def test_a_shell_call_under_an_older_list_does_not_run(world, name):
    code, told = call(world, *FREE[name], rev="0" * 16)
    assert code == 2 and "being updated" in told
    assert call(world, *FREE[name], OWNER)[0] == 0


def test_a_path_on_an_older_list_is_refused_as_out_of_date(world):
    """The entry may be off the platform's list by now, so the agent is not told
    that it is the owner's."""
    code, told = call(world, *HELD["read"], rev="0" * 16)
    assert code == 2 and "being updated" in told and "only the agent's owner may use this" not in told


def test_a_list_that_cannot_be_read_refuses_a_bound_turn_everything(world):
    os.chmod(world.list, 0o644)
    world.list.write_text("{")
    for name in FREE:
        if name != "platform":
            assert call(world, *FREE[name], rev="unknown")[0] == 2, name
            assert call(world, *FREE[name], OWNER)[0] == 0, name


@pytest.mark.parametrize("status", [404, 403])
def test_a_turn_the_platform_does_not_know_is_held(world, status):
    assert call(world, *HELD["read"], status=status)[0] == 2


def test_an_older_platform_names_no_list(world):
    assert call(world, *HELD["read"], {"tier": "owner", "shell": True})[0] == 0


# ---- through a backend restart (trinity#5173) ------------------------------------------------

DOWN = "http://127.0.0.1:9"


def test_a_restart_does_not_free_a_seated_turn(world):
    assert call(world, *FREE["shell"])[0] == 0
    assert call(world, *FREE["shell"], url=DOWN)[0] == 0
    code, told = call(world, *HELD["shell"], url=DOWN)
    assert code == 2 and "could not be reached" in told
    assert call(world, *HELD["read"], url=DOWN)[0] == 2


@pytest.mark.parametrize("name", ["read", "shell", "mcp_tool", "grep_in"])
def test_what_the_owner_keeps_waits_for_the_platform(world, name):
    """The note lies in a folder a turn with the shell can write, so it frees
    nobody from the list. Whoever asks is told that nothing answered."""
    assert call(world, *HELD[name], OWNER)[0] == 0
    code, told = call(world, *HELD[name], url=DOWN)
    assert code == 2 and "could not be reached" in told and "only the agent's owner" not in told
    assert call(world, *HELD[name], OWNER)[0] == 0            # it answers again


def test_a_restart_does_not_take_the_owner_anything_else(world):
    assert call(world, *FREE["shell"], OWNER)[0] == 0
    for name in FREE:
        assert call(world, *FREE[name], url=DOWN)[0] == 0, name
    keep(world, [], [], seq=2)
    assert call(world, *HELD["shell"], url=DOWN)[0] == 0      # no list: as before


@pytest.mark.parametrize("fields", [{"bound": False, "denied_rev": None}, {"bound": False}, {"denied_rev": None}, {}])
def test_a_note_a_turn_wrote_for_itself_frees_nothing(world, fields):
    assert call(world, *FREE["shell"])[0] == 0
    (note,) = (world.base / "notes").glob("*.json")
    body = json.loads(note.read_text())
    note.write_text(json.dumps({**{k: body[k] for k in ("agent", "run", "owner_at")}, **fields}))
    for name in ("read", "shell", "mcp_tool"):
        assert call(world, *HELD[name], url=DOWN)[0] == 2, name


def test_no_answer_and_no_note_refuses_what_is_listed(world):
    code, told = call(world, *HELD["read"], url=DOWN)
    assert code == 2 and "could not be reached" in told


# ---- never open by accident -----------------------------------------------------------------

def test_a_check_that_runs_out_of_time_counts_as_listed(world, monkeypatch):
    monkeypatch.setattr(world.hook, "GUARD_LOCAL_SECONDS", 0.05)
    monkeypatch.setattr(world.rules, "shell_names", lambda *a, **k: time.sleep(3))
    assert call(world, *FREE["shell"])[0] == 2
    assert call(world, *FREE["shell"], OWNER)[0] == 0


def test_the_log_does_not_hold_the_entry(world):
    call(world, *HELD["read"])
    call(world, *HELD["shell"])
    text = world.log.read_text()
    assert "denied_access" in text and "ledger" not in text
