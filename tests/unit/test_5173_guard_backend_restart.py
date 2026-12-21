"""trinity#5173: a backend restart does not take the shell from a turn already running.

Drives `docker/base-image/hooks/turn-tier-guard.py` the way Claude Code does
(stdin JSON, exit 0 = allow, 2 = deny) against a real HTTP backend that this
file stops, starts, slows and cuts off. The claude process's launch environment
is stubbed and the note folder is a temp dir, so nothing here needs
`/home/developer` or `/proc`; it runs on any machine.

What it holds:
  * a turn the platform confirmed as the owner's in the last 15 minutes goes on
    while nothing answers (after asking again for a short while), on the shell,
    the owner's MCP servers, an owner-only path and a search;
  * any later answer that is not the owner's ends that, so a seat or share
    removed before the outage stays removed;
  * a turn with no such note waits for the backend once per outage, then is
    refused with the words for what it tried;
  * only a note this hook wrote, for this run, recent, in the folder itself
    (no link), counts; a reuse never extends it;
  * no attempt outlives its limit, a blocked name lookup included, and the
    registered hook timeout outlasts the longest wait.
Related flow: docs/memory/feature-flows/agent-guardrails.md
"""
from __future__ import annotations

import hashlib
import http.server
import importlib.util
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[2]
_HOOKS = _REPO / "docker/base-image/hooks"
_DROP_IN = _HOOKS / "managed-settings.d/60-turn-tier-guard.json"

OWNER = {"tier": "owner", "kind": None, "shell": True}
SHARE = {"tier": "share", "kind": "person", "shell": False}
VISITOR_SHELL = {"tier": "share", "kind": "visitor", "shell": True}

# The approved words (trinity#5173 plan gate). The opening clause is the agent
# server's own refusal (`turn_scope.COULD_NOT_CHECK`), the sentence the backend's
# failure classifier recognises: one sentence for one cause.
MARKER = "trinity could not be reached to check whose turn this is"
_TAIL = (" Do not do it another way. Trinity may be restarting: go on with what you can, then "
         "try this once more. If it still cannot be checked, say so in your answer.")
COMMAND_TEXT = "Trinity could not be reached to check whose turn this is, so this command was not run." + _TAIL
TOOL_TEXT = "Trinity could not be reached to check whose turn this is, so this tool was not used." + _TAIL
PATH_TEXT = "Trinity could not be reached to check whose turn this is, so this path was not touched." + _TAIL

# One call per surface the guard asks about. The path and the search are ones the
# policy refuses on any host.
SURFACES = {
    "shell": ("Bash", {"command": "ls"}),
    "mcp": ("mcp__filesystem__read_file", {"path": "x"}),
    "path": ("Write", {"file_path": "/app/startup.sh"}),
    "search": ("Grep", {"pattern": "x"}),
}
TEXTS = {"shell": COMMAND_TEXT, "mcp": TOOL_TEXT, "path": PATH_TEXT, "search": PATH_TEXT}

# The test's own clock: the full wait is far longer than the short one plus an attempt,
# so "waited the full time" and "asked again briefly" cannot be confused.
WAIT = 2.0
SHORT = 0.3
ATTEMPT = 0.3
PAUSE = 0.05
SHORT_BOUND = SHORT + ATTEMPT + 0.6
# The hook stops asking when its next pause would end past the deadline, so it may
# leave up to one pause (at most 1.5 x PAUSE) early, and never sooner.
SHORT_LOW = SHORT - 1.5 * PAUSE - 0.01
FULL_LOW = WAIT * 0.8
FULL_BOUND = WAIT + ATTEMPT + 0.8


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mods():
    """The hook as the image runs it, its imports served from the repo copies."""
    with pytest.MonkeyPatch.context() as mp:
        mp.syspath_prepend(str(_HOOKS))
        lib = _load("lib", _HOOKS / "lib.py")
        mp.setitem(sys.modules, "lib", lib)
        policy = _load("file_path_policy", _HOOKS / "file_path_policy.py")
        mp.setitem(sys.modules, "file_path_policy", policy)
        mp.setitem(sys.modules, "command_allow_list", _load("command_allow_list", _HOOKS / "command_allow_list.py"))
        yield SimpleNamespace(hook=_load("_turn_tier_guard_5173", _HOOKS / "turn-tier-guard.py"),
                              lib=lib, policy=policy)


class Backend:
    """The turn-tier route on one port, which a test stops, starts, slows and cuts off.
    `replies` are used first, one per request; then `reply` for every request."""

    def __init__(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        self.port = probe.getsockname()[1]
        probe.close()
        self.url = f"http://127.0.0.1:{self.port}"
        self.reply = (200, OWNER)
        self.replies = []
        self.seen = []
        self.release = threading.Event()
        self.server = None

    def start(self):
        backend = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                backend.seen.append(self.path)
                status, body = backend.replies.pop(0) if backend.replies else backend.reply
                if body == "hang":                      # accepts, never answers
                    backend.release.wait(30)
                    return
                raw = json.dumps(body).encode() if isinstance(body, dict) else body
                if status == "cut":                     # killed half way through an answer
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(raw) + 50))
                    self.end_headers()
                    self.wfile.write(raw[:5])
                    return
                self.send_response(status)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", self.port), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def stop(self):
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server = None


@pytest.fixture
def world(mods, tmp_path, monkeypatch):
    """A backend that answers the owner, a temp note folder and log, and short waits."""
    hook, lib = mods.hook, mods.lib
    base = Path(os.path.realpath(tmp_path))
    notes = base / "logs" / "turn-tier"
    log = base / "guardrails.jsonl"
    for name, value in (("NOTE_DIR", str(notes)), ("WAIT_SECONDS", WAIT), ("WAIT_WITH_NOTE_SECONDS", SHORT),
                        ("ATTEMPT_LIMIT_SECONDS", ATTEMPT), ("RETRY_PAUSE_SECONDS", PAUSE)):
        monkeypatch.setattr(hook, name, value, raising=False)
    monkeypatch.setattr(lib, "LOG_PATH", str(log))
    backend = Backend()
    backend.start()
    yield SimpleNamespace(hook=hook, lib=lib, policy=mods.policy, base=base, notes=notes, log=log,
                          backend=backend, monkeypatch=monkeypatch)
    backend.release.set()
    backend.stop()


def call(w, tool, tool_input, *, run="exec-1", agent="agent-a", url=None, key="k"):
    """One tool call through the whole hook: (exit code, what the agent is told,
    seconds taken, the log records it wrote)."""
    hook = w.hook
    container = {"AGENT_NAME": agent, "TRINITY_BACKEND_URL": url or w.backend.url}
    if key:
        container["TRINITY_MCP_API_KEY"] = key
    w.monkeypatch.setattr(hook, "read_stdin_json", lambda: {"tool_name": tool, "tool_input": tool_input})
    w.monkeypatch.setattr(hook, "read_environ", lambda pid: (
        {"TRINITY_EXECUTION_ID": run} if pid != 1 else container))
    # The hook counts its time from its own start: one process per tool call.
    w.monkeypatch.setattr(hook, "STARTED_AT", time.monotonic(), raising=False)
    err = io.StringIO()
    w.monkeypatch.setattr(sys, "stderr", err)
    if w.log.exists():
        w.log.unlink()
    started = time.monotonic()
    with pytest.raises(SystemExit) as exc:
        hook.run_hook(hook.main)
    took = time.monotonic() - started
    records = [json.loads(line) for line in w.log.read_text().splitlines()] if w.log.exists() else []
    return exc.value.code, err.getvalue(), took, records


def bash(w, **kw):
    return call(w, *SURFACES["shell"], **kw)


def the_note(w) -> Path:
    notes = list(w.notes.glob("*.json"))
    assert len(notes) == 1, f"the owner's answer left {len(notes)} notes for this run, not one"
    return notes[0]


def rewrite(note: Path, **fields):
    body = json.loads(note.read_text())
    body.update(fields)
    note.write_text(json.dumps(body))


# ---- the owner's running work goes on --------------------------------------------------------

@pytest.mark.parametrize("surface", sorted(SURFACES))
def test_an_owner_turn_goes_on_through_a_backend_restart(world, surface):
    """The issue: a restart took the shell (and the rest) from the owner's running turn."""
    assert call(world, *SURFACES[surface])[0] == 0 and world.backend.seen
    world.backend.stop()
    code, said, took, records = call(world, *SURFACES[surface])
    assert code == 0, said
    # It asked again for a short while first, not the full wait.
    assert SHORT_LOW <= took <= SHORT_BOUND
    (reused,) = [r for r in records if r["event"] == "turn_tier_reused"]
    assert 0 <= reused["age_seconds"] <= 5


def test_a_reuse_is_logged_in_the_agent_only(world):
    """Nothing was blocked, so nothing reaches the owner: the record has no event kind,
    and the forwarder sends only records that have one."""
    assert world.lib._event_kind("turn_tier_reused", {}) is None


@pytest.mark.parametrize("answer", [
    OWNER,
    {"tier": "owner", "kind": "seat", "shell": True},       # a seated person's turn
    {"tier": "owner", "kind": "delegated", "shell": True},  # work another agent handed over
    {"tier": "owner", "kind": "member", "shell": True},
])
def test_every_owner_tier_answer_with_the_shell_carries_over(world, answer):
    world.backend.reply = (200, answer)
    assert bash(world)[0] == 0
    world.backend.stop()
    assert bash(world)[0] == 0


@pytest.mark.parametrize("answer", [SHARE, VISITOR_SHELL, {"tier": "owner"},
                                    {"tier": "share", "kind": "person", "shell": False,
                                     "commands_rev": "0123456789abcdef"}])
def test_no_other_answer_leaves_a_note(world, answer):
    world.backend.reply = (200, answer)
    bash(world)
    assert not list(world.notes.glob("*.json"))


def test_a_reuse_does_not_extend_the_note(world):
    assert bash(world)[0] == 0
    asked_at = time.time() - 800
    rewrite(the_note(world), owner_at=asked_at)
    world.backend.stop()
    assert bash(world)[0] == 0
    assert json.loads(the_note(world).read_text())["owner_at"] == asked_at


# ---- a later answer that is not the owner's ends it -------------------------------------------

@pytest.mark.parametrize("later", [
    (200, SHARE),                              # the seat or the share was removed
    (200, VISITOR_SHELL),                      # a visitor whose shell the owner allows
    (200, {"tier": "owner"}),                  # owner, but no shell
    (404, {"detail": "x"}),                    # not this agent's run
    (403, {}),                                 # the key was refused
    (200, b"not json"),                        # a whole answer that does not parse
])
def test_a_later_answer_that_is_not_the_owners_ends_the_carry_over(world, later):
    assert bash(world)[0] == 0
    world.backend.reply = later
    bash(world)
    world.backend.stop()
    code, said, _, _ = bash(world)
    assert code == 2 and COMMAND_TEXT in said


def test_a_busy_backend_is_asked_again_before_a_note_is_used(world):
    """A backend that fails once and then answers `share` is not overruled by the note."""
    assert bash(world)[0] == 0
    world.backend.replies = [(503, {}), (503, {})]
    world.backend.reply = (200, SHARE)
    code, said, _, _ = bash(world)
    assert code == 2 and "running commands is owner-only" in said


def test_a_backend_that_keeps_failing_is_waited_out_with_a_note(world):
    assert bash(world)[0] == 0
    world.backend.reply = (503, {})
    code, said, took, _ = bash(world)
    assert code == 0, said
    assert took <= SHORT_BOUND


# ---- what counts as a note ---------------------------------------------------------------------

def _forge(w, folder: Path) -> Path:
    """A note for this run in `folder`, written by the hook itself first."""
    bash(w)
    note = the_note(w)
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / note.name
    target.write_text(note.read_text())
    return target


@pytest.mark.parametrize("change, allowed", [
    (None, True),
    (lambda w, n: rewrite(n, owner_at=time.time() - (900 - 60)), True),
    (lambda w, n: rewrite(n, owner_at=time.time() - 905), False),          # older than 15 minutes
    (lambda w, n: rewrite(n, owner_at=time.time() + 60), False),           # from the future
    (lambda w, n: rewrite(n, owner_at="soon"), False),
    (lambda w, n: rewrite(n, owner_at=True), False),
    (lambda w, n: rewrite(n, run="exec-2"), False),                        # another run's
    (lambda w, n: rewrite(n, agent="agent-b"), False),                     # another agent's
    (lambda w, n: n.write_text("{"), False),
    (lambda w, n: n.write_text(json.dumps(json.loads(n.read_text())) + " " * 10000), False),
    (lambda w, n: os.link(n, w.base / "second-name"), False),              # a file with two names
])
def test_only_a_recent_note_for_this_run_counts(world, change, allowed):
    assert bash(world)[0] == 0
    if change:
        change(world, the_note(world))
    world.backend.stop()
    code, said, _, _ = bash(world)
    assert code == (0 if allowed else 2), said


def test_a_note_that_is_a_link_does_not_count(world):
    """A shared person's file tools write in the home: a link from the note folder
    to a file there must not make that file a note."""
    forged = _forge(world, world.base / "home" / "notes")
    note = the_note(world)
    note.unlink()
    note.symlink_to(forged)
    world.backend.stop()
    assert bash(world)[0] == 2


def _link_the_note_folder(w, linked) -> Path:
    """Make the note folder reachable only through a link into the home; return the
    real folder the link leads to. `folder`: the note folder itself is a link.
    `parent`: a folder above it is, and the note folder there is a real one."""
    if w.notes.parent.exists():
        shutil.rmtree(w.notes.parent)
    if linked == "folder":
        w.notes.parent.mkdir()
        target = w.base / "home" / "notes"
        target.mkdir(parents=True)
        w.notes.symlink_to(target)
    else:
        target = w.base / "home" / "logs" / "turn-tier"
        target.mkdir(parents=True)
        w.notes.parent.symlink_to(target.parent)
    return target


@pytest.mark.parametrize("linked", ["folder", "parent"])
def test_a_note_folder_reached_through_a_link_does_not_count(world, linked):
    """The twin is test_only_a_recent_note_for_this_run_counts[None-True]: the same
    note in the real folder lets the turn go on."""
    assert bash(world)[0] == 0
    note = the_note(world)
    body = note.read_text()
    target = _link_the_note_folder(world, linked)
    (target / note.name).write_text(body)
    world.backend.stop()
    assert bash(world)[0] == 2


@pytest.mark.parametrize("linked", ["folder", "parent"])
def test_nothing_is_written_through_a_linked_note_folder(world, linked):
    target = _link_the_note_folder(world, linked)
    assert bash(world)[0] == 0
    assert not list(target.iterdir())


def test_a_note_folder_that_cannot_be_made_changes_nothing(world):
    blocker = world.base / "a-file"
    blocker.write_text("x")
    world.monkeypatch.setattr(world.hook, "NOTE_DIR", str(blocker / "turn-tier"), raising=False)
    assert bash(world)[0] == 0
    world.backend.stop()
    code, said, _, _ = bash(world)
    assert code == 2 and COMMAND_TEXT in said


def test_old_notes_are_cleared_when_a_note_is_written(world):
    world.notes.mkdir(parents=True)
    old, recent = world.notes / ("a" * 64 + ".json"), world.notes / ("b" * 64 + ".json")
    for path in (old, recent):
        path.write_text("{}")
    stale = time.time() - 16 * 60
    os.utime(old, (stale, stale))
    assert bash(world)[0] == 0
    assert not old.exists() and recent.exists() and len(list(world.notes.glob("*.json"))) == 2


# ---- no note: wait for the backend, once per outage ---------------------------------------------

@pytest.mark.parametrize("answer, code, words", [
    (OWNER, 0, ""),
    (SHARE, 2, "running commands is owner-only"),
])
def test_the_first_check_in_an_outage_waits_for_the_backend(world, answer, code, words):
    world.backend.reply = (200, answer)
    world.backend.stop()
    threading.Timer(0.5, world.backend.start).start()
    got, said, _, _ = bash(world)
    assert got == code and words in said


@pytest.mark.parametrize("surface", sorted(SURFACES))
def test_an_outage_longer_than_the_wait_is_refused_in_its_own_words(world, surface):
    world.backend.stop()
    code, said, took, records = call(world, *SURFACES[surface])
    assert code == 2 and TEXTS[surface] in said
    assert FULL_LOW <= took <= FULL_BOUND
    (deny,) = [r for r in records if r["event"] == "deny"]
    assert deny["code"] == "tier_unreachable"


def test_a_turn_waits_the_full_time_once_per_outage(world):
    world.backend.reply = (200, SHARE)
    assert bash(world)[0] == 2
    world.backend.stop()
    assert bash(world)[2] >= FULL_LOW
    assert bash(world)[2] <= SHORT_BOUND
    # The backend answers again: the next outage gets the full wait again.
    world.backend.start()
    assert bash(world)[0] == 2
    world.backend.stop()
    assert bash(world)[2] >= FULL_LOW


# ---- every kind of no answer, bounded ----------------------------------------------------------

def _gone(host):
    def fake(name, *args, **kwargs):
        if name == host:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return _REAL_GETADDRINFO(name, *args, **kwargs)
    return fake


_REAL_GETADDRINFO = socket.getaddrinfo


def _fault(w, fault):
    """Break the backend one way; returns the URL the next call uses."""
    if fault == "stopped":
        w.backend.stop()
    elif fault == "503":
        w.backend.reply = (503, {})
    elif fault == "hung":
        w.backend.reply = (200, "hang")
    elif fault == "cut off":
        w.backend.reply = ("cut", OWNER)
    elif fault == "name gone":
        w.monkeypatch.setattr(socket, "getaddrinfo", _gone("backend-gone.invalid"))
        return f"http://backend-gone.invalid:{w.backend.port}"
    elif fault == "name lookup hangs":
        def slow(name, *args, **kwargs):
            if name == "backend-slow.invalid":
                w.backend.release.wait(10)
                raise socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
            return _REAL_GETADDRINFO(name, *args, **kwargs)
        w.monkeypatch.setattr(socket, "getaddrinfo", slow)
        return f"http://backend-slow.invalid:{w.backend.port}"
    return None


FAULTS = ["stopped", "503", "hung", "cut off", "name gone", "name lookup hangs"]


@pytest.mark.parametrize("fault", FAULTS)
def test_with_a_note_each_kind_of_no_answer_is_waited_out_briefly(world, fault):
    assert bash(world)[0] == 0
    url = _fault(world, fault)
    code, said, took, _ = bash(world, url=url)
    assert code == 0, said
    assert took <= SHORT_BOUND


@pytest.mark.parametrize("fault", FAULTS)
def test_without_a_note_each_kind_of_no_answer_is_refused_in_time(world, fault):
    url = _fault(world, fault)
    code, said, took, _ = bash(world, url=url)
    assert code == 2 and COMMAND_TEXT in said
    assert took <= FULL_BOUND


@pytest.mark.parametrize("setup", [
    {"key": None},
    {"agent": ""},
    {"url": "ftp://backend:8000"},
    {"url": "http://127.0.0.1:99999"},
    {"url": "http://:8000"},
])
def test_a_container_that_cannot_ask_is_refused_at_once_note_or_not(world, setup):
    """trinity#5354: prove no attempt or wait starts, without a wall-clock limit."""
    assert bash(world)[0] == 0                 # a fresh note for this run
    world.backend.seen.clear()
    attempts, sleeps = [], []

    def record_attempt(*args, **kwargs):
        attempts.append(args)
        return world.hook.REFUSED, world.hook.UNREACHABLE

    world.monkeypatch.setattr(world.hook, "_attempt", record_attempt)
    world.monkeypatch.setattr(world.hook.time, "sleep", sleeps.append)
    code, said, _, _ = bash(world, **setup)
    assert code == 2 and COMMAND_TEXT in said
    assert not attempts and not sleeps and not world.backend.seen


# ---- the shipped values ------------------------------------------------------------------------

def test_the_note_folder_is_out_of_reach_of_a_shared_persons_file_tools(mods):
    """The note folder is under `/logs`, which the shared policy keeps at owner tier,
    so a turn with no shell cannot write a note through the file tools."""
    shipped = getattr(mods.hook, "NOTE_DIR", None)
    assert shipped == "/logs/turn-tier"
    note = shipped + "/" + "a" * 64 + ".json"
    for verb in ("write", "delete"):
        assert not mods.policy.decide(mods.policy.SHARE, verb, note).allowed, verb


def test_a_shared_persons_turn_cannot_write_a_note_while_the_backend_is_down(world):
    world.backend.reply = (200, SHARE)
    target = "/logs/turn-tier/" + hashlib.sha256(b"agent-a\0exec-1").hexdigest() + ".json"
    assert call(world, "Write", {"file_path": target})[0] == 2
    world.backend.stop()
    assert call(world, "Write", {"file_path": target})[0] == 2


def test_the_registered_timeout_outlasts_the_longest_wait(mods):
    """Claude Code lets the tool run when a hook outlives its timeout."""
    hook = mods.hook
    (entry,) = json.loads(_DROP_IN.read_text())["hooks"]["PreToolUse"]
    (registered,) = entry["hooks"]
    assert (getattr(hook, "WAIT_SECONDS", None), getattr(hook, "WAIT_WITH_NOTE_SECONDS", None),
            getattr(hook, "ATTEMPT_LIMIT_SECONDS", None), getattr(hook, "NOTE_MAX_AGE_SECONDS", None)) == (
        60, 10, 5, 15 * 60)
    assert registered["timeout"] == 90
    assert registered["timeout"] >= hook.WAIT_SECONDS + hook.ATTEMPT_LIMIT_SECONDS + 15


def test_the_words_open_with_the_agent_servers_own_sentence(mods):
    """One sentence for one cause: the hook's words open as the agent server's
    refusal does, and the backend's classifier reads each of them as that cause."""
    from agent_server.services import turn_scope
    from services import failure_classifier

    hook = mods.hook
    texts = (getattr(hook, "COULD_NOT_CHECK_COMMAND", None), getattr(hook, "COULD_NOT_CHECK_TOOL", None),
             hook.COULD_NOT_CHECK)
    assert texts == (COMMAND_TEXT, TOOL_TEXT, PATH_TEXT)
    clause = turn_scope.COULD_NOT_CHECK.split(", so")[0]
    assert clause.lower() == MARKER
    for text in texts:
        assert text.startswith(clause + ", so this ")
        assert failure_classifier.is_turn_check_unavailable(text)


# ---- the exit ------------------------------------------------------------------------------

class _Left(BaseException):
    pass


@pytest.mark.parametrize("raised, code", [
    (None, 0),
    (SystemExit(0), 0),
    (SystemExit(None), 0),
    (SystemExit(2), 2),
    (SystemExit(1), 2),
    (SystemExit("text"), 2),
    (ValueError("a bug in the hook"), 2),
    (KeyboardInterrupt(), 2),
])
def test_the_hook_always_leaves_with_0_or_2(world, raised, code):
    """Claude Code lets the tool run on any exit but 2. `entry` maps every ending to
    0 or 2 and leaves through os._exit, so a lookup thread still blocked at exit
    cannot hold the process or turn a refusal into an abort."""
    hook = world.hook
    left = []

    def main():
        if raised is not None:
            raise raised

    def leave(c):
        left.append(c)
        raise _Left

    world.monkeypatch.setattr(hook, "main", main)
    world.monkeypatch.setattr(hook.os, "_exit", leave)
    world.monkeypatch.setattr(sys, "stderr", io.StringIO())
    with pytest.raises(_Left):
        hook.entry()
    assert left == [code]


# ---- the real exit, with a name lookup that never returns --------------------------------------

_DRIVER = r'''
import importlib.util, json, os, socket, sys, threading, time
hooks, notes, proc, log = sys.argv[1:5]
sys.path.insert(0, hooks)

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

lib = load("lib", hooks + "/lib.py")
sys.modules["lib"] = lib
lib.LOG_PATH = log
lib.PROC_ROOT = proc
sys.modules["file_path_policy"] = load("file_path_policy", hooks + "/file_path_policy.py")
sys.modules["command_allow_list"] = load("command_allow_list", hooks + "/command_allow_list.py")
hook = load("_turn_tier_guard_driver", hooks + "/turn-tier-guard.py")
hook.PROC_ROOT = proc
for name, value in (("NOTE_DIR", notes), ("WAIT_SECONDS", 1.0), ("WAIT_WITH_NOTE_SECONDS", 0.3),
                    ("ATTEMPT_LIMIT_SECONDS", 0.3), ("RETRY_PAUSE_SECONDS", 0.05)):
    setattr(hook, name, value)
hook.STARTED_AT = time.monotonic()
never = threading.Event()
socket.getaddrinfo = lambda *args, **kwargs: never.wait()   # a resolver that never answers
if hasattr(hook, "entry"):
    hook.entry()
else:                                   # the image's __main__ before trinity#5173
    hook.run_hook(hook.main)
'''


@pytest.mark.parametrize("with_note, code, bound", [(True, 0, 4.0), (False, 2, 5.0)])
def test_a_name_lookup_that_never_returns_cannot_outlive_the_hook(world, tmp_path, with_note, code, bound):
    if with_note:
        assert bash(world)[0] == 0
    else:
        world.notes.mkdir(parents=True)
    proc = Path(os.path.realpath(tmp_path)) / "proc"
    (proc / str(os.getpid())).mkdir(parents=True)
    (proc / str(os.getpid()) / "environ").write_bytes(b"TRINITY_EXECUTION_ID=exec-1\0")
    (proc / "1").mkdir()
    (proc / "1" / "environ").write_bytes(
        b"AGENT_NAME=agent-a\0TRINITY_MCP_API_KEY=k\0TRINITY_BACKEND_URL=http://backend-blocked.invalid:8000\0")
    driver = Path(os.path.realpath(tmp_path)) / "driver.py"
    driver.write_text(_DRIVER)
    started = time.monotonic()
    try:
        done = subprocess.run([sys.executable, "-I", str(driver), str(_HOOKS), str(world.notes), str(proc),
                               str(world.log)], input=json.dumps({"tool_name": "Bash",
                                                                  "tool_input": {"command": "ls"}}),
                              capture_output=True, text=True, timeout=bound + 5)
    except subprocess.TimeoutExpired:
        pytest.fail("the hook outlived its limit: a blocked name lookup held it")
    took = time.monotonic() - started
    assert done.returncode == code, done.stderr
    assert took <= bound


# ---- the real script start goes through entry() (trinity#5354) ---------------------------------

_SCRIPT_CRASH_DRIVER = r'''
import importlib.util, os, runpy, sys
hooks, hook_path, proc, log = sys.argv[1:5]
sys.path.insert(0, hooks)

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod

lib = load("lib", os.path.join(hooks, "lib.py"))
lib.LOG_PATH = log
lib.PROC_ROOT = proc
read_stdin = lib.read_stdin_json

class _NotSystemExit(BaseException):
    pass

def crash():
    read_stdin()
    raise _NotSystemExit("a crash that run_hook does not catch")

lib.read_stdin_json = crash
sys.modules["lib"] = lib
sys.argv = [hook_path]
runpy.run_path(hook_path, run_name="__main__")
'''


def test_5354_running_the_hook_script_goes_through_entry(tmp_path):
    """Run the hook file as `__main__` with a non-`SystemExit` `BaseException`.

    `run_hook` catches only `Exception`, so bypassing `entry()` (calling
    `run_hook(main)` or `main()` directly) leaves with exit code 1 instead of 2,
    which lets Claude Code run the tool.
    """
    base = Path(os.path.realpath(tmp_path))
    hook_path = _HOOKS / "turn-tier-guard.py"
    done = subprocess.run(
        [sys.executable, "-I", "-c", _SCRIPT_CRASH_DRIVER, str(_HOOKS), str(hook_path),
         str(base / "proc"), str(base / "guardrails.jsonl")],
        input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "ls"}}),
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert done.returncode == 2, done.stderr
