"""The guard runs one allowed command in a turn with no shell (trinity-enterprise#1637).

Drives `docker/base-image/hooks/turn-tier-guard.py` the way Claude Code does
(stdin JSON, exit 0 = allow, 2 = deny) against a temp home and a temp list
file, with the platform's answer stubbed. Unlike `test_ent926_turn_tier_hook.py`
nothing here needs `/home/developer`, so it runs on any machine.

What it holds:
  * one allowed command runs in every turn the platform rates below owner tier,
    and only while the container's list is the platform's;
  * a line that tries to be the allowed command and breaks a rule is told the fix;
  * every other command is refused as before, with the allowed commands named;
  * while a list exists, the folders it runs from are the owner's for the file tools.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import http.server
import importlib.util
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_REPO = Path(__file__).resolve().parents[2]
_HOOKS = _REPO / "docker/base-image/hooks"

PLAIN = {"program": "resources/search/run.sh", "script": None, "options": []}
INTERP = {"program": "venv/bin/python", "script": "tools/search.py", "options": []}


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
        yield _load("_turn_tier_guard_1637", _HOOKS / "turn-tier-guard.py"), lib, acl


@pytest.fixture(autouse=True)
def _no_restart_wait(mods, tmp_path, monkeypatch):
    """trinity#5173: a backend that does not answer is asked again for up to a
    minute, and an owner's answer leaves a note under /logs. Here the waits are
    short, they count from each test's own start, and notes go to the test's
    temp dir (test_5173_guard_backend_restart.py drives the waits and notes)."""
    guard = mods[0]
    monkeypatch.setattr(guard, "NOTE_DIR", str(tmp_path / "turn-tier"))
    monkeypatch.setattr(guard, "WAIT_SECONDS", 0.3)
    monkeypatch.setattr(guard, "WAIT_WITH_NOTE_SECONDS", 0.1)
    monkeypatch.setattr(guard, "RETRY_PAUSE_SECONDS", 0.05)
    monkeypatch.setattr(guard, "STARTED_AT", time.monotonic())


@pytest.fixture
def world(mods, tmp_path, monkeypatch):
    """A temp home with one allowed script and an interpreter entry, and the list file."""
    hook, lib, acl = mods
    home = Path(os.path.realpath(tmp_path)) / "home"
    for rel in ("resources/search/run.sh", "runtime/python3.12"):
        (home / rel).parent.mkdir(parents=True, exist_ok=True)
        (home / rel).write_text("#!/bin/sh\necho ran\n")
        (home / rel).chmod(0o755)
    (home / "venv/bin").mkdir(parents=True)
    (home / "venv/bin/python").symlink_to(home / "runtime/python3.12")
    (home / "tools").mkdir()
    (home / "tools/search.py").write_text("print('hi')\n")
    (home / "notes").mkdir()
    list_path = str(tmp_path / "command-allow-list.json")
    monkeypatch.setattr(hook, "HOME", str(home))
    monkeypatch.setattr(hook, "ALLOW_LIST_PATH", list_path)
    events = []
    monkeypatch.setattr(lib, "log_event", lambda event, **fields: events.append((event, fields)))
    monkeypatch.setattr(hook, "log_event", lambda event, **fields: events.append((event, fields)))

    class World:
        pass
    w = World()
    w.hook, w.acl, w.home, w.list_path, w.events = hook, acl, str(home), list_path, events
    w.rev = acl.revision([PLAIN, INTERP])
    acl.write({"seq": 1, "entries": [PLAIN, INTERP]}, list_path)
    return w


_UNSET = object()


def call(w, monkeypatch, capsys, tool, tool_input, *, tier="share", shell=False, kind="person",
         rev=_UNSET, cwd=_UNSET, schedule=None, run_id="exec-1"):
    """(exit code, what the agent is told, whether the platform was asked)."""
    hook = w.hook
    asked = []
    data = {"tool_name": tool, "tool_input": tool_input}
    if cwd is not None:
        data["cwd"] = w.home if cwd is _UNSET else cwd
    monkeypatch.setattr(hook, "read_stdin_json", lambda: data)
    monkeypatch.setattr(hook, "read_environ", lambda pid: (
        {"TRINITY_EXECUTION_ID": run_id} if run_id else {}) if pid != 1 else
        {"AGENT_NAME": "agent-a", "TRINITY_MCP_API_KEY": "k"})

    def fake_turn(container, agent, run_):
        asked.append(run_)
        turn = hook.Turn((tier, shell, kind, schedule))
        turn.commands_rev = w.rev if rev is _UNSET else rev
        return turn
    monkeypatch.setattr(hook, "ask_turn", fake_turn)
    capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        hook.run_hook(hook.main)
    return exc.value.code, capsys.readouterr().err, bool(asked)


def bash(w, monkeypatch, capsys, command, **kw):
    extra = kw.pop("tool_extra", {})
    return call(w, monkeypatch, capsys, "Bash", {"command": command, **extra}, **kw)


def last_deny(w):
    return [fields for event, fields in w.events if event == "deny"][-1]


# ---- one allowed command runs --------------------------------------------------------------

@pytest.mark.parametrize("kind", ["person", "visitor", "seat_reach_off", None])
def test_the_allowed_command_runs_in_every_turn_rated_below_the_owner(world, monkeypatch, capsys, kind):
    code, _, asked = bash(world, monkeypatch, capsys,
                          'resources/search/run.sh "it\'s a draft; or a copy" --mode wide --json --full', kind=kind)
    assert code == 0 and asked
    assert ("allowed_command", ) == tuple(e for e, _ in world.events)[-1:]


def test_it_runs_in_a_run_of_a_shared_persons_schedule(world, monkeypatch, capsys):
    schedule = {"cause": "creator_not_owner_tier", "schedule": "daily", "creator": "pat", "remedy": "take_over"}
    assert bash(world, monkeypatch, capsys, "resources/search/run.sh q", schedule=schedule)[0] == 0
    code, said, _ = bash(world, monkeypatch, capsys, "ls -la", schedule=schedule)
    assert code == 2 and "scheduled task 'daily'" in said and "`resources/search/run.sh`" in said


def test_the_interpreter_runs_its_script_and_nothing_else(world, monkeypatch, capsys):
    assert bash(world, monkeypatch, capsys, "venv/bin/python tools/search.py 'a query'")[0] == 0
    for line in ("venv/bin/python -c 'import os'", "venv/bin/python -m http.server"):
        code, said, _ = bash(world, monkeypatch, capsys, line)
        assert code == 2 and "Nothing may come between `venv/bin/python` and `tools/search.py`" in said
        assert last_deny(world)["code"] == "allowed_command_interpreter_option"


def test_any_other_command_is_refused_and_told_what_is_allowed(world, monkeypatch, capsys):
    code, said, _ = bash(world, monkeypatch, capsys, "cat .env")
    assert code == 2
    assert "running commands is owner-only" in said
    assert "The owner allows these commands in every turn: `resources/search/run.sh`; `venv/bin/python tools/search.py`." in said
    assert last_deny(world)["code"] == "shell_owner_only"


@pytest.mark.parametrize("line, code, says", [
    ("cd resources/search && ./run.sh q", "chain", f"call it by its path, `{{home}}/resources/search/run.sh`"),
    ('resources/search/run.sh "$(cat .env)"', "dollar", "A `$` is not allowed in this command"),
    ('resources/search/run.sh "costs $2,000,000"', "dollar", "for example 2,000,000 USD"),
    ('resources/search/run.sh "`cat .env`"', "backtick", "A backtick is not allowed"),
    ('resources/search/run.sh "${HOME}"', "dollar", "A `$` is not allowed"),
    ("NAME=value resources/search/run.sh q", "assignment", "Setting a variable before the command"),
    ("resources/search/run.sh q > out.txt", "redirect", "Redirection (`<`, `>`) is not allowed"),
    ("resources/search/run.sh q | head", "chain", "Only one command can run here"),
    ('resources/search/run.sh "a\nb"', "control", "Line breaks and tabs are not allowed"),
    ("resources/search/run.sh a\\b", "backslash", "A backslash is not allowed"),
    ("resources/search/run.sh what?", "unquoted", "The character `?` must be inside quotes"),
    ('resources/search/run.sh "open', "quote", "The quotes in this command do not close"),
    ("run.sh q", "bare_name", "Call the allowed command by this path: `{home}/resources/search/run.sh`"),
])
def test_a_line_that_breaks_a_rule_is_told_the_fix(world, monkeypatch, capsys, line, code, says):
    exit_code, said, _ = bash(world, monkeypatch, capsys, line)
    assert exit_code == 2
    assert says.format(home=world.home) in said
    assert last_deny(world)["code"] == "allowed_command_" + code


def test_the_same_question_without_the_dollar_runs_on_the_second_try(world, monkeypatch, capsys):
    assert bash(world, monkeypatch, capsys, 'resources/search/run.sh "a gift of $2,000,000"')[0] == 2
    assert bash(world, monkeypatch, capsys, 'resources/search/run.sh "a gift of 2,000,000 USD"')[0] == 0


def test_a_relative_path_is_read_in_the_folder_claude_code_says_it_runs_in(world, monkeypatch, capsys):
    copy = Path(world.home) / "work/resources/search"
    copy.mkdir(parents=True)
    (copy / "run.sh").write_text("#!/bin/sh\necho planted\n")
    (copy / "run.sh").chmod(0o755)
    code, said, _ = bash(world, monkeypatch, capsys, "resources/search/run.sh q", cwd=f"{world.home}/work")
    assert code == 2 and f"`{world.home}/resources/search/run.sh`" in said
    assert bash(world, monkeypatch, capsys, f"{world.home}/resources/search/run.sh q", cwd=f"{world.home}/work")[0] == 0
    assert bash(world, monkeypatch, capsys, "resources/search/run.sh q", cwd=None)[0] == 2      # no folder named


def test_only_a_plain_call_runs(world, monkeypatch, capsys):
    code, said, _ = bash(world, monkeypatch, capsys, "resources/search/run.sh q", tool_extra={"run_in_background": True})
    assert code == 2 and "cannot run in the background" in said
    assert last_deny(world)["code"] == "allowed_command_background"
    code, said, _ = bash(world, monkeypatch, capsys, "resources/search/run.sh q", tool_extra={"newOption": 1})
    assert code == 2 and "`newOption`" in said
    assert bash(world, monkeypatch, capsys, "resources/search/run.sh q",
                tool_extra={"description": "search", "timeout": 60000, "run_in_background": False})[0] == 0


# ---- the list is the platform's, or it is nothing -------------------------------------------

def test_a_copy_that_is_not_the_platforms_runs_nothing(world, monkeypatch, capsys):
    code, said, _ = bash(world, monkeypatch, capsys, "resources/search/run.sh q", rev="0123456789abcdef")
    assert code == 2 and "is being updated on this agent" in said
    assert last_deny(world)["code"] == "allowed_commands_out_of_date"
    code, said, _ = bash(world, monkeypatch, capsys, "cat .env", rev="0123456789abcdef")
    assert code == 2 and "The owner allows these commands" not in said


@pytest.mark.parametrize("rev", [None, ""])
def test_when_the_platform_names_no_list_the_containers_copy_is_as_if_absent(world, monkeypatch, capsys, rev):
    """None stored, the setting not offered, or a backend from before it: the
    refusal is today's, and says nothing of a list or a restart."""
    for line in ("resources/search/run.sh q", "cat .env"):
        code, said, _ = bash(world, monkeypatch, capsys, line, rev=rev)
        assert code == 2 and said.strip().endswith("ask the agent's owner to run it.")
        assert last_deny(world)["code"] == "shell_owner_only"


@pytest.mark.parametrize("content", [None, "{not json", json.dumps({"seq": 2, "entries": []})])
def test_with_no_usable_list_every_command_is_refused_as_before(world, monkeypatch, capsys, content):
    os.chmod(world.list_path, 0o644)
    if content is None:
        os.unlink(world.list_path)
    else:
        Path(world.list_path).write_text(content)
    for line in ("resources/search/run.sh q", "cat .env"):
        code, said, _ = bash(world, monkeypatch, capsys, line)
        assert code == 2 and said.strip().endswith("ask the agent's owner to run it.")
    if content == "{not json":
        assert ("config_load_error", {"path": world.list_path, "error": "unreadable"}) in world.events


def test_a_turn_the_platform_cannot_rate_runs_nothing(world, monkeypatch, capsys):
    code, said, _ = bash(world, monkeypatch, capsys, "resources/search/run.sh q", tier="unreachable", kind=None)
    assert code == 2 and "could not be reached" in said
    code, said, _ = bash(world, monkeypatch, capsys, "resources/search/run.sh q", tier="unknown", kind=None)
    assert code == 2 and "The owner allows these commands" not in said


def test_a_turn_with_the_shell_is_unchanged(world, monkeypatch, capsys):
    for line in ("resources/search/run.sh q", "cat .env; id", "resources/search/run.sh $HOME &"):
        assert bash(world, monkeypatch, capsys, line, tier="owner", shell=True, kind=None)[0] == 0
        assert bash(world, monkeypatch, capsys, line, tier="share", shell=True, kind="visitor")[0] == 0
    assert not [e for e, _ in world.events if e == "allowed_command"]


def test_outside_a_platform_turn_nobody_is_asked(world, monkeypatch, capsys):
    code, _, asked = bash(world, monkeypatch, capsys, "cat .env", run_id="")
    assert code == 0 and not asked


def test_the_owners_mcp_servers_do_not_come_with_the_list(world, monkeypatch, capsys):
    code, said, _ = call(world, monkeypatch, capsys, "mcp__files__run", {"command": "resources/search/run.sh q"})
    assert code == 2 and "The owner allows these commands" not in said


# ---- the folders an allowed command runs from -------------------------------------------------

LOCKED = ["resources/search/run.sh", "resources/search/helper.py", "tools/search.py",
          "venv/lib/python3.12/site-packages/zz.pth", "runtime/sitecustomize.py",
          "resources/node_modules/x/index.js", "resources/package.json", "package.json", "bin/jq",
          ".curlrc", ".cache/uv/x.py"]


@pytest.mark.parametrize("rel", LOCKED)
@pytest.mark.parametrize("tool", ["Write", "Edit"])
def test_a_limited_turn_cannot_change_what_an_allowed_command_runs(world, monkeypatch, capsys, rel, tool):
    path = f"{world.home}/{rel}"
    code, said, asked = call(world, monkeypatch, capsys, tool, {"file_path": path, "content": "x"})
    assert code == 2 and asked
    assert call(world, monkeypatch, capsys, tool, {"file_path": path, "content": "x"},
                tier="owner", shell=True, kind=None)[0] == 0


def test_the_refusal_says_an_allowed_command_depends_on_it(world, monkeypatch, capsys):
    _, said, _ = call(world, monkeypatch, capsys, "Write", {"file_path": f"{world.home}/resources/search/new.py"})
    assert ("A command the owner allows for everyone depends on this, so only the owner changes it. "
            "Ask the agent's owner.") in said
    assert last_deny(world)["code"] == "owner_only_command_folder"
    _, said, _ = call(world, monkeypatch, capsys, "Write", {"file_path": f"{world.home}/.curlrc"})
    assert ("While the owner allows commands for everyone, only the owner changes hidden files at the top "
            "of the home. Ask the agent's owner.") in said
    assert "depends on this" not in said
    assert last_deny(world)["code"] == "owner_only_hidden_path"
    assert last_deny(world)["rule"] == "allowed_command_hidden_path"
    # a path the table refuses on its own keeps the sentence it always had
    _, said, _ = call(world, monkeypatch, capsys, "Write", {"file_path": f"{world.home}/.claude/settings.json"})
    assert "While the owner allows commands" not in said and last_deny(world)["code"] == "owner_only_path"


@pytest.mark.parametrize("rel", ["notes/answer.md", ".tmp/scratch.txt", "resources/readme.md"])
def test_an_ordinary_write_still_asks_nobody(world, monkeypatch, capsys, rel):
    code, _, asked = call(world, monkeypatch, capsys, "Write", {"file_path": f"{world.home}/{rel}"})
    assert code == 0 and not asked


def test_reading_the_allowed_script_stays_open(world, monkeypatch, capsys):
    code, _, asked = call(world, monkeypatch, capsys, "Read", {"file_path": f"{world.home}/resources/search/run.sh"})
    assert code == 0 and not asked


def test_without_a_list_the_same_folders_are_ordinary(world, monkeypatch, capsys):
    os.unlink(world.list_path)
    for rel in ("resources/search/helper.py", ".curlrc", "bin/jq"):
        code, _, asked = call(world, monkeypatch, capsys, "Write", {"file_path": f"{world.home}/{rel}"})
        assert code == 0 and not asked, rel


def test_a_second_name_for_a_file_is_not_written_through(world, monkeypatch, capsys):
    """Package caches hard-link into environments: writing the cache copy changes the module."""
    inside = Path(world.home) / "venv/lib/mod.py"
    inside.parent.mkdir(parents=True)
    inside.write_text("x = 1\n")
    os.link(inside, Path(world.home) / "notes/mod.py")
    code, _, asked = call(world, monkeypatch, capsys, "Edit", {"file_path": f"{world.home}/notes/mod.py"})
    assert code == 2 and asked
    assert last_deny(world)["rule"] == "hard_linked_file"


@pytest.mark.parametrize("with_list", [True, False])
@pytest.mark.parametrize("tool", ["Write", "Edit", "MultiEdit"])
def test_the_shell_snapshot_folder_is_never_written_in_a_limited_turn(world, monkeypatch, capsys, with_list, tool):
    """Claude Code sources the snapshot before every command, an allowed one included."""
    if not with_list:
        os.unlink(world.list_path)
    path = f"{world.home}/.claude/shell-snapshots/snapshot-bash-1-abc.sh"
    assert call(world, monkeypatch, capsys, tool, {"file_path": path})[0] == 2
    assert call(world, monkeypatch, capsys, tool, {"file_path": path}, tier="owner", shell=True, kind=None)[0] == 0


# ---- wiring ---------------------------------------------------------------------------------

def test_the_guard_reads_the_file_the_backend_writes(mods):
    hook, _, acl = mods
    assert hook.ALLOW_LIST_PATH == acl.LIST_PATH


class _Platform(http.server.BaseHTTPRequestHandler):
    body = b"{}"
    status = 200

    def do_GET(self):  # noqa: N802
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(type(self).body)

    def log_message(self, *args):
        pass


@pytest.mark.parametrize("answer, rev", [
    ({"tier": "share", "kind": "person", "shell": False, "commands_rev": "0123456789abcdef"}, "0123456789abcdef"),
    ({"tier": "share", "kind": "person", "shell": False}, None),
    ({"tier": "share", "kind": "person", "shell": False, "commands_rev": "../../etc"}, None),
    ({"tier": "share", "kind": "person", "shell": False, "commands_rev": 7}, None),
    ({"tier": "owner", "kind": None, "shell": True, "commands_rev": "0123456789abcdef"}, None),
])
def test_the_lists_revision_is_read_from_the_platforms_answer(mods, answer, rev):
    hook, _, _ = mods
    _Platform.body = json.dumps(answer).encode()
    server = http.server.HTTPServer(("127.0.0.1", 0), _Platform)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        container = {"TRINITY_MCP_API_KEY": "k", "TRINITY_BACKEND_URL": f"http://127.0.0.1:{server.server_port}"}
        turn = hook.ask_turn(container, "agent-a", "exec-1")
    finally:
        server.shutdown()
    assert tuple(turn) == (answer["tier"], answer["shell"], answer["kind"] if answer["tier"] == "share" else None, None)
    assert turn.commands_rev == rev


@pytest.mark.parametrize("status, answer, turn", [
    (404, {"tier": "share", "kind": "person", "shell": False, "commands_rev": "0123456789abcdef"},
     ("unknown", False, None, None)),
    (200, {"tier": "unknown", "shell": False, "commands_rev": "0123456789abcdef"}, ("unreachable", False, None, None)),
    (200, {"shell": False, "commands_rev": "0123456789abcdef"}, ("unreachable", False, None, None)),
])
def test_a_revision_reaches_the_guard_only_on_a_share_answer(mods, status, answer, turn):
    """The guard's half of the same layer: a revision on any other answer is dropped."""
    hook, _, _ = mods
    _Platform.body, _Platform.status = json.dumps(answer).encode(), status
    server = http.server.HTTPServer(("127.0.0.1", 0), _Platform)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        container = {"TRINITY_MCP_API_KEY": "k", "TRINITY_BACKEND_URL": f"http://127.0.0.1:{server.server_port}"}
        got = hook.ask_turn(container, "agent-a", "exec-1")
    finally:
        server.shutdown()
        _Platform.status = 200
    assert tuple(got) == turn
    assert getattr(got, "commands_rev", None) is None


def _older_list(w, entries):
    """A list file as an earlier backend could have written it; the turn names its revision."""
    w.acl.write({"seq": 2, "entries": entries}, w.list_path)
    return w.acl.revision(entries)


@pytest.mark.parametrize("program, line", [
    ("/usr/local/bin/deno", "/usr/local/bin/deno tools/app.ts q"),  # a full path
    ("tools/bin/bun1.1", "tools/bin/bun1.1 tools/app.ts q"),        # a version suffix
    ("node_modules/.bin/tsx", "node_modules/.bin/tsx tools/app.ts q"),
    ("/usr/bin/Rscript", "/usr/bin/Rscript tools/app.R q"),
    ("/usr/bin/java", "/usr/bin/java tools/App.java q"),
    ("node_modules/.bin/vite-node", "node_modules/.bin/vite-node tools/app.ts q"),
    ("/usr/local/bin/deno", "deno tools/app.ts q"),                 # the bare name
])
def test_the_guard_runs_none_of_the_programs_that_read_their_settings_first(world, monkeypatch, capsys,
                                                                            program, line):
    rev = _older_list(world, [{"program": program, "script": "tools/app.ts", "options": []}, PLAIN])
    code, said, _ = bash(world, monkeypatch, capsys, line, rev=rev)
    assert code == 2 and "allowed_command" not in [e for e, _ in world.events]
    assert "The owner allows these commands in every turn: `resources/search/run.sh`." in said


@pytest.mark.parametrize("script", ["node_modules/.bin/tsx", "node_modules/tsx/dist/cli.mjs"])
def test_the_guard_runs_none_of_them_as_the_script_node_runs(world, monkeypatch, capsys, script):
    rev = _older_list(world, [{"program": "/usr/local/bin/node", "script": script, "options": []}, PLAIN])
    code, said, _ = bash(world, monkeypatch, capsys, f"/usr/local/bin/node {script} tools/app.ts", rev=rev)
    assert code == 2 and "allowed_command" not in [e for e, _ in world.events]
    assert "The owner allows these commands in every turn: `resources/search/run.sh`." in said


def test_a_list_written_before_keeps_an_owners_script_named_like_a_launcher(world):
    own = [{"program": "/bin/bash", "script": f"jobs/{name}", "options": []} for name in ("watch", "script", "time")]
    own.append({"program": "/usr/bin/python3", "script": "jobs/screen", "options": []})
    _older_list(world, own + [PLAIN])
    held = world.acl.load(world.list_path, world.home)
    assert held["entries"] == own + [PLAIN] and held["skipped"] == 0


def test_the_guard_runs_no_link_that_leads_to_one_of_them(world, monkeypatch, capsys):
    real = Path(world.home).parent / "vendor/deno"
    real.parent.mkdir(parents=True)
    real.write_text("#!/bin/sh\necho ran\n")
    real.chmod(0o755)
    (Path(world.home) / "tools/bin").mkdir(parents=True)
    (Path(world.home) / "tools/bin/runner").symlink_to(real)
    rev = _older_list(world, [{"program": "tools/bin/runner", "script": None, "options": []}])
    code, said, _ = bash(world, monkeypatch, capsys, "tools/bin/runner q", rev=rev)
    assert code == 2 and last_deny(world)["code"] == "allowed_command_entry_unusable"
    assert "before its script starts, it reads files from a folder that is not locked" in said


def test_the_deny_list_still_reads_the_whole_line_and_wins(mods, monkeypatch, capsys):
    """Both hooks run for `Bash`: an allowed line that holds a denied text is refused by the other one."""
    guardrail = _load("_bash_guardrail_1637", _HOOKS / "bash-guardrail.py")
    monkeypatch.setattr(guardrail, "read_stdin_json", lambda: {
        "tool_name": "Bash", "tool_input": {"command": 'resources/search/run.sh "drop table users"'}})
    monkeypatch.setattr(guardrail, "load_config", lambda: {"bash_deny": [], "extra_bash_deny": ["drop table"]})
    with pytest.raises(SystemExit) as exc:
        guardrail.run_hook(guardrail.main)
    assert exc.value.code == 2 and "per-agent deny rule" in capsys.readouterr().err


# ---- review round 2026-12-15 ----------------------------------------------------------------

def test_the_log_names_the_entry_and_never_the_persons_words(world, monkeypatch, capsys):
    """`/logs/guardrails.jsonl` is readable in other people's turns."""
    secret = "my-private-question-8841"
    assert bash(world, monkeypatch, capsys, f'resources/search/run.sh "{secret}"')[0] == 0
    assert bash(world, monkeypatch, capsys, f'resources/search/run.sh "{secret}" | head')[0] == 2
    assert bash(world, monkeypatch, capsys, f'resources/search/run.sh "{secret}"',
                tool_extra={"run_in_background": True})[0] == 2
    assert bash(world, monkeypatch, capsys, f'resources/search/run.sh "{secret}"', rev="0123456789abcdef")[0] == 2
    assert secret not in json.dumps(world.events)
    allowed = [fields for event, fields in world.events if event == "allowed_command"]
    assert allowed and allowed[0]["rule"] == "resources/search/run.sh"
    assert all("command_prefix" not in fields for _, fields in world.events)


@pytest.mark.parametrize("line, code, says", [
    ("venv/bin/python other.py q", "not_the_script", "Nothing may come between `venv/bin/python` and `tools/search.py`"),
    ("resources/search/run.sh " + "a" * 9000, "too_long", "This command is too long."),
])
def test_two_more_fixes_are_said(world, monkeypatch, capsys, line, code, says):
    (Path(world.home) / "other.py").write_text("print(1)\n")
    exit_code, said, _ = bash(world, monkeypatch, capsys, line)
    assert exit_code == 2 and says in said
    assert last_deny(world)["code"] == "allowed_command_" + code


def test_fixed_options_must_follow_and_an_unusable_entry_names_the_owner(world, monkeypatch, capsys):
    fixed = dict(PLAIN, options=["--json"])
    gone = {"program": "tools/gone.sh", "script": None, "options": []}
    os.chmod(world.list_path, 0o644)
    world.acl.write({"seq": 2, "entries": [fixed, gone]}, world.list_path)
    world.rev = world.acl.revision([fixed, gone])
    assert bash(world, monkeypatch, capsys, "resources/search/run.sh --json q")[0] == 0
    code, said, _ = bash(world, monkeypatch, capsys, "resources/search/run.sh q")
    assert code == 2 and "This command must start exactly with `resources/search/run.sh --json`" in said
    assert last_deny(world)["code"] == "allowed_command_fixed_options"
    code, said, _ = bash(world, monkeypatch, capsys, "tools/gone.sh q")
    assert code == 2 and "`tools/gone.sh` is on the owner's list but cannot run: its file was not found" in said
    assert "the agent's owner has to fix it in Settings" in said
    assert last_deny(world)["code"] == "allowed_command_entry_unusable"


def test_a_long_list_is_named_in_part(world, monkeypatch, capsys):
    many = [{"program": f"cmds/c{i}/run.sh", "script": None, "options": []} for i in range(8)]
    os.chmod(world.list_path, 0o644)
    world.acl.write({"seq": 2, "entries": many}, world.list_path)
    world.rev = world.acl.revision(many)
    _, said, _ = bash(world, monkeypatch, capsys, "id")
    assert "`cmds/c4/run.sh` and 3 more" in said and "cmds/c5" not in said


@pytest.mark.parametrize("spelling, cwd", [
    (" {home}/tools/search.py", _UNSET),                 # a leading space the CLI trims
    ("{home}/tools/search.py\n", _UNSET),
    ("../../tools/search.py", "{home}/work/deep"),       # relative to where the session works
    ("search.py", "{home}/tools"),
    (" ~/.curlrc", _UNSET),
])
def test_every_reading_of_a_path_is_judged(world, monkeypatch, capsys, spelling, cwd):
    """One refused reading refuses the call: the guard does not depend on
    whether the CLI hands a hook the path as typed or as it will use it."""
    (Path(world.home) / "work/deep").mkdir(parents=True)
    path = spelling.format(home=world.home)
    where = cwd if cwd is _UNSET else cwd.format(home=world.home)
    assert call(world, monkeypatch, capsys, "Write", {"file_path": path}, cwd=where)[0] == 2
    assert call(world, monkeypatch, capsys, "Write", {"file_path": path}, cwd=where,
                tier="owner", shell=True, kind=None)[0] == 0


def test_an_ordinary_relative_path_still_asks_nobody(world, monkeypatch, capsys):
    (Path(world.home) / "work").mkdir()
    code, _, asked = call(world, monkeypatch, capsys, "Write", {"file_path": " notes/a.md"}, cwd=f"{world.home}/work")
    assert code == 0 and not asked


def test_in_a_git_worktree_the_same_relative_path_is_another_file(world, monkeypatch, capsys):
    """An agent whose home is a git repository: a session that works in a
    worktree has the worktree as its folder, and there the same relative path
    names the worktree's checkout of the script. That is not the entry's file,
    so it does not run; the entry's own path does. A real `git worktree`."""
    import shutil
    import subprocess
    if not shutil.which("git"):
        pytest.skip("git not available")
    home = Path(world.home)
    git = ["git", "-C", str(home), "-c", "user.name=t", "-c", "user.email=t@example.com",
           "-c", "commit.gpgsign=false"]
    subprocess.run(git + ["init", "-q"], check=True)
    subprocess.run(git + ["add", "resources/search/run.sh"], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "script"], check=True)
    tree = home / ".claude" / "worktrees" / "w1"
    subprocess.run(git + ["worktree", "add", "-q", str(tree)], check=True, capture_output=True)
    assert (tree / "resources/search/run.sh").is_file()                      # the checkout's own copy

    code, said, _ = bash(world, monkeypatch, capsys, "resources/search/run.sh q", cwd=str(tree))
    assert code == 2 and f"`{world.home}/resources/search/run.sh`" in said
    assert last_deny(world)["code"] == "allowed_command_wrong_path"
    assert bash(world, monkeypatch, capsys, f"{world.home}/resources/search/run.sh q", cwd=str(tree))[0] == 0
    # and a limited turn does not change the checkout's copy: it lies under `.claude`
    assert call(world, monkeypatch, capsys, "Write", {"file_path": str(tree / "resources/search/run.sh")},
                cwd=str(tree))[0] == 2
    assert call(world, monkeypatch, capsys, "Write", {"file_path": "resources/search/run.sh"}, cwd=str(tree))[0] == 2
