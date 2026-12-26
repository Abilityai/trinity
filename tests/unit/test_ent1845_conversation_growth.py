"""trinity-enterprise#1845, second part: stored Gemini CLI and Codex conversations go
when nobody can continue them, and only then.

The sweep tests run the real `_sweep_agent`. Its container exec is replaced by one
that runs the REAL image script on a temporary home, so a kept id travels the whole
way: database source or marker -> backend -> argv -> script -> file. The Gemini
files are what the pinned CLI wrote (`fixtures/gemini_cli_0_62_0/`).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
IMAGE = REPO / "docker/base-image"
SCRIPT = IMAGE / "agent_server/services/conversation_prune.py"
FIXTURES = Path(__file__).parent / "fixtures/gemini_cli_0_62_0"
SAMPLE_ID = "e9e60afd-2f6c-4ab7-b29b-8491be602b1c"
HOUR = 3600
SECRET = "WORDS-OF-A-PERSON-1845"


def _id() -> str:
    return str(uuid.uuid4())


class Home:
    """An agent's home with stored conversations."""

    def __init__(self, path: Path):
        self.path = path
        self.project = self.new_project("developer")

    def new_project(self, name, root=None) -> Path:
        project = self.path / ".gemini/tmp" / name
        (project / "chats").mkdir(parents=True)
        (project / ".project_root").write_text(str(root or self.path))
        return project

    def put(self, path: Path, text: str, age_h: float) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        self.age(path, age_h)
        return path

    def age(self, path: Path, age_h: float) -> None:
        then = time.time() - age_h * HOUR
        os.utime(path, (then, then))
        # A folder counts too, so it must be as old as what is in it.
        for parent in path.parents:
            if parent == self.path:
                break
            os.utime(parent, (then, then))

    def gemini(self, one: str, age_h=48.0, sample="conversation", day="2026-12-01", project=None) -> Path:
        text = (FIXTURES / f"{sample}.jsonl").read_text().replace(SAMPLE_ID, one)
        name = f"session-{day}T10-20-{one[:8]}.jsonl"
        return self.put((project or self.project) / "chats" / name, text, age_h)

    def tool_output(self, one: str, age_h=48.0) -> Path:
        return self.put(self.project / f"tool-outputs/session-{one}/shell_1.txt", SECRET, age_h)

    def codex(self, one: str, age_h=48.0, **meta) -> Path:
        payload = {"session_id": one, "id": one, "cwd": str(self.path), "source": "exec",
                   "cli_version": "0.147.0", "base_instructions": {"text": "You are"}, **meta}
        line = json.dumps({"timestamp": "2026-12-01T10:20:30.000Z", "type": "session_meta", "payload": payload})
        name = f"rollout-2026-12-01T10-20-30-{one}.jsonl"
        return self.put(self.path / ".tmp/codex/sessions/2026/12/01" / name, line + "\n{}\n", age_h)


@pytest.fixture
def home(tmp_path):
    root = tmp_path / "home"
    root.mkdir()
    return Home(root)


SOURCES = ("session tab", "workspace", "rooms", "chat")


@pytest.fixture
def sweep(home, monkeypatch):
    from client_portal import db as portal_db
    from db.chat import ChatOperations
    from services import docker_service, runtime_conversation_sweep, session_cleanup_service as cleanup
    from shared_sessions import db as rooms_db

    state = {s: [] for s in SOURCES}
    state |= {"executions": [], "marker": {"session_id": None, "model": None}, "script": SCRIPT, "execs": [],
              "runtime": "gemini-cli"}

    def source(key):
        def read(*args):
            if isinstance(state[key], Exception):
                raise state[key]
            return state[key]
        return read

    monkeypatch.setattr(cleanup.db, "list_active_claude_session_ids", source("session tab"))
    monkeypatch.setattr(portal_db, "list_active_claude_session_ids", source("workspace"))
    monkeypatch.setattr(rooms_db, "list_active_claude_session_ids", source("rooms"))
    monkeypatch.setattr(ChatOperations, "list_active_claude_session_ids", source("chat"))
    monkeypatch.setattr(runtime_conversation_sweep.db, "list_execution_session_ids", source("executions"))

    monkeypatch.setattr(docker_service, "read_agent_runtime", lambda name: state["runtime"])

    async def run(container, command, timeout=60, *, environment=None, user="developer"):
        state["execs"].append((command, user))
        if isinstance(command, str):
            if "chat-session.json" not in command:
                return {"exit_code": 0, "output": "", "timed_out": False}
            marker = state["marker"]
            text = "__NO_CHAT_SESSION__" if marker is None else json.dumps(marker)
            return {"exit_code": 0, "output": text, "timed_out": False}
        argv = [str(state["script"]) if a.startswith("/app/") else a for a in command]
        env = {"PATH": f"{Path(sys.executable).parent}:/usr/bin:/bin"}
        done = subprocess.run([*argv, f"--home={home.path}"], capture_output=True, text=True, env=env)
        return {"exit_code": done.returncode, "output": done.stdout + done.stderr, "timed_out": False}

    monkeypatch.setattr(cleanup, "execute_command_in_container", run)
    def run_as(runtime=None):
        state["runtime"] = runtime or state["runtime"]
        return asyncio.run(cleanup.SessionCleanupService()._sweep_agent("agent-a"))

    state["run"] = run_as
    return state


# --- what goes, what stays ----------------------------------------------------

def test_a_conversation_nobody_can_continue_goes_with_everything_stored_beside_it(home, sweep):
    task, helper = _id(), _id()
    gone = [
        home.gemini(task), home.tool_output(task), home.tool_output(helper),
        home.put(home.project / f"logs/session-{task}.jsonl", SECRET, 48),
        home.put(home.project / f"logs/session-{helper}.jsonl", SECRET, 48),
        home.put(home.project / f"{task}/plans/plan.md", SECRET, 48),
        home.put(home.project / f"chats/{task}/{helper}.jsonl", SECRET, 48),
    ]
    memory = home.put(home.project / "memory/notes.md", "the agent's own memory", 48)

    per = sweep["run"]()

    assert [p for p in gone if p.exists()] == []
    assert not (home.project / f"tool-outputs/session-{task}").exists()
    assert memory.exists()
    assert (per["runtime_deleted"], per["errors"]) == (1, 0)


def _stored(home, runtime, one, age_h=48.0):
    return (home.codex if runtime == "codex" else home.gemini)(one, age_h)


BOTH = pytest.mark.parametrize("runtime", ["gemini-cli", "codex"])


@BOTH
@pytest.mark.parametrize("source", [*SOURCES, "own"])
def test_a_conversation_someone_can_continue_stays_from_every_source(home, sweep, runtime, source):
    kept, other = _id(), _id()
    if source == "own":
        sweep["marker"] = {"session_id": kept, "model": None}
    else:
        sweep[source] = [kept]
    helper = _id()
    stays = [
        home.gemini(kept, 5000), home.tool_output(kept, 5000), home.tool_output(helper, 5000),
        home.put(home.project / f"chats/{kept}/{helper}.jsonl", SECRET, 5000), home.codex(kept, 5000),
    ]
    goes = _stored(home, runtime, other)

    sweep["run"](runtime)

    assert all(p.exists() for p in stays)
    assert not goes.exists()


@pytest.mark.parametrize("runtime,source", [
    *((r, s) for r in ("gemini-cli", "codex") for s in SOURCES), ("codex", "executions"),
])
def test_a_source_that_cannot_be_read_removes_nothing(home, sweep, runtime, source):
    file = _stored(home, runtime, _id())
    sweep[source] = RuntimeError(SECRET)

    per = sweep["run"](runtime)

    assert file.exists()
    assert per["errors"] == 1


@BOTH
def test_an_agent_that_does_not_say_which_conversation_is_its_own_is_left_alone(home, sweep, runtime):
    """An image from before this never wrote the marker on these runtimes."""
    file = _stored(home, runtime, _id())
    sweep["marker"] = None

    per = sweep["run"](runtime)

    assert file.exists()
    assert per["errors"] == 0
    assert not any(isinstance(c, list) for c, _ in sweep["execs"])


@pytest.mark.parametrize("runtime,errors", [
    ("claude-code", 0), ("opencode", 0), ("something-new", 0), (None, 1),
])
def test_only_the_store_of_the_agents_own_runtime_is_swept(home, sweep, runtime, errors):
    """A Claude Code agent whose skill runs `gemini` keeps those conversations,
    and an agent whose runtime cannot be read keeps everything."""
    files = [home.gemini(_id()), home.codex(_id())]
    sweep["marker"] = {"session_id": _id(), "model": None}
    sweep["runtime"] = runtime

    per = sweep["run"]()

    assert all(p.exists() for p in files)
    assert (per["runtime_deleted"], per["errors"]) == (0, errors)
    assert not any(isinstance(c, list) for c, _ in sweep["execs"])


@pytest.mark.parametrize("runtime", ["gemini-cli", "gemini", "Codex"])
def test_a_runtime_never_loses_the_files_of_the_other(home, sweep, runtime):
    chat, thread = home.gemini(_id()), home.codex(_id())

    sweep["run"](runtime)

    assert (chat.exists(), thread.exists()) == ((True, False) if runtime == "Codex" else (False, True))


@BOTH
def test_a_conversation_used_within_a_day_stays(home, sweep, runtime):
    young, old = _stored(home, runtime, _id(), 23), _stored(home, runtime, _id(), 25)

    sweep["run"](runtime)

    assert young.exists()
    assert not old.exists()


def test_a_fresh_tool_output_keeps_its_old_conversation(home, sweep):
    one = _id()
    files = [home.gemini(one, 48), home.tool_output(one, 1)]

    sweep["run"]()

    assert all(p.exists() for p in files)


# --- the leftover of a continued turn -----------------------------------------

def test_the_leftover_of_a_continued_turn_goes_and_its_conversation_stays(home, sweep):
    kept = _id()
    sweep["chat"] = [kept]
    conversation = home.gemini(kept)
    leftover = home.gemini(kept, sample="leftover", day="2026-12-02")
    fresh = home.gemini(kept, 2, sample="leftover", day="2026-12-03")

    sweep["run"]()

    assert conversation.exists() and fresh.exists()
    assert not leftover.exists()


def _change_text(text):
    def change(lines):
        record = json.loads(lines[1])
        record["$set"]["messages"][0]["content"][0]["text"] = text
        lines[1] = json.dumps(record)
    return change


def _add_message(lines):
    record = json.loads(lines[1])
    record["$set"]["messages"].append({"id": "1", "timestamp": "t", "type": "user", "content": [{"text": SECRET}]})
    lines[1] = json.dumps(record)


@pytest.mark.parametrize("change", [
    pytest.param(lambda lines: lines.append('{"$set":{"lastUpdated":"x"}}'), id="one-more-line"),
    pytest.param(lambda lines: lines.__setitem__(1, lines[1][:-1]), id="cut-short"),
    pytest.param(_add_message, id="a-second-message"),
    pytest.param(_change_text(SECRET), id="a-persons-text"),
    pytest.param(_change_text(f"<session_context>x</session_context>{SECRET}"), id="text-after-the-context"),
    pytest.param(_change_text(f"{SECRET}<session_context>x</session_context>"), id="text-before-the-context"),
    pytest.param(_change_text(f"<session_context>x</session_context>{SECRET}</session_context>"), id="text-between"),
    pytest.param(lambda lines: lines.pop(), id="metadata-only"),
])
def test_a_file_that_is_almost_a_leftover_stays(home, sweep, change):
    kept = _id()
    sweep["chat"] = [kept]
    home.gemini(kept)
    path = home.gemini(kept, sample="leftover", day="2026-12-02")
    lines = path.read_text().splitlines()
    change(lines)
    home.put(path, "\n".join(lines) + "\n", 48)

    sweep["run"]()

    assert path.exists()


def test_the_only_file_of_a_kept_conversation_stays_even_in_the_leftover_shape(home, sweep):
    kept = _id()
    sweep["chat"] = [kept]
    only = home.gemini(kept, sample="leftover")

    sweep["run"]()

    assert only.exists()


# --- what it cannot be sure about ---------------------------------------------

def test_a_conversation_that_shares_the_short_id_of_a_kept_one_stays(home, sweep):
    kept = _id()
    sweep["chat"] = [kept]
    twin = kept[:8] + _id()[8:]
    files = [home.gemini(twin), home.gemini(twin, sample="leftover", day="2026-12-02")]

    sweep["run"]()

    assert all(p.exists() for p in files)


def test_files_it_does_not_recognise_stay_and_are_reported(home, sweep, caplog):
    chats = home.project / "chats"
    one = _id()
    stays = [
        home.put(chats / f"session-2026-12-01T10-20-{one[:8]}.jsonl", f'{{"id": "{SECRET}"}}\n', 48),
        home.put(chats / "chat-v2.db", SECRET, 48),
        home.put(chats / "session-2026-12-01T10-20-aaaaaaaa.jsonl",
                 (FIXTURES / "conversation.jsonl").read_text(), 48),
        home.tool_output(_id()),
    ]
    caplog.set_level(logging.WARNING)

    per = sweep["run"]()

    assert all(p.exists() for p in stays)
    assert per["errors"] == 0
    assert "left in place: 3 (gemini)" in caplog.text
    assert SECRET not in caplog.text


def test_only_the_homes_own_folder_is_swept_whatever_its_name(home, sweep):
    second = home.new_project("developer-1")
    foreign = home.new_project("work", root=home.path / "work")
    unnamed = home.new_project("unnamed")
    (unnamed / ".project_root").unlink()
    ours, theirs = home.gemini(_id(), project=second), home.gemini(_id(), project=foreign)
    unknown = home.gemini(_id(), project=unnamed)

    sweep["run"]()

    assert not ours.exists()
    assert theirs.exists() and unknown.exists()


@pytest.mark.parametrize("where", [
    ".gemini", ".gemini/tmp", ".gemini/tmp/developer", ".gemini/tmp/developer/chats", ".tmp/codex", ".tmp/codex/sessions",
])
def test_nothing_is_removed_through_a_linked_folder(home, sweep, tmp_path, where):
    runtime = "codex" if "codex" in where else "gemini-cli"
    file = _stored(home, runtime, _id())
    real = home.path / where
    outside = tmp_path / "outside"
    real.rename(outside)
    real.symlink_to(outside)

    sweep["run"](runtime)

    assert file.exists()


def test_a_link_beside_a_conversation_is_removed_and_its_target_is_not(home, sweep, tmp_path):
    one = _id()
    home.gemini(one)
    target = tmp_path / "outside/keep.txt"
    target.parent.mkdir()
    target.write_text("x")
    link = home.project / f"tool-outputs/session-{one}"
    link.parent.mkdir()
    link.symlink_to(target.parent)
    os.utime(link, (0, 0), follow_symlinks=False)

    sweep["run"]()

    assert target.exists()
    assert not link.is_symlink()


def test_an_id_that_is_a_path_is_never_used_as_one(home, sweep):
    victim = home.put(home.path / ".gemini/tmp/GEMINI/notes.md", "x", 48)
    home.put(home.project / "aaaaaaaa/x", "x", 48)
    text = (FIXTURES / "conversation.jsonl").read_text().replace(SAMPLE_ID, "aaaaaaaa/../../GEMINI")
    path = home.put(home.project / "chats/session-2026-12-01T10-20-aaaaaaaa.jsonl", text, 48)

    sweep["run"]()

    assert victim.exists() and path.exists()


# --- Codex --------------------------------------------------------------------

def test_a_codex_thread_an_execution_names_stays(home, sweep):
    """"Continue as Chat" and a paid client continue an execution's thread."""
    named, unnamed = _id(), _id()
    sweep["executions"] = [named, "dispatched", "dispatched_async"]
    stays, goes = home.codex(named), home.codex(unnamed)

    per = sweep["run"]("codex")

    assert stays.exists() and not goes.exists()
    assert per["errors"] == 0


def test_a_gemini_task_file_goes_although_its_execution_row_names_it(home, sweep):
    """On the Gemini CLI a task never resumes."""
    task = _id()
    sweep["executions"] = [task]
    file = home.gemini(task)

    sweep["run"]()

    assert not file.exists()


def _unread(home, name):
    return home.put(home.path / ".tmp/codex/sessions/2026/12/02" / name, "x", 48)


@pytest.mark.parametrize("who,stays", [("kept", True), ("nameless", True), ("nobody", False)])
def test_a_codex_file_that_cannot_be_read_holds_what_it_may_refer_to(home, sweep, caplog, who, stays):
    """A kept thread names the one it was forked from in its own file."""
    kept, orphan = _id(), home.codex(_id())
    sweep["executions"] = [kept]
    one = {"kept": kept, "nobody": _id(), "nameless": "x"}[who]
    unread = _unread(home, f"rollout-2026-12-02T10-20-30-{one}.jsonl.zst")
    caplog.set_level(logging.WARNING)

    sweep["run"]("codex")

    assert unread.exists()
    assert orphan.exists() == stays
    assert "left in place: 1 (codex)" in caplog.text


def test_a_middle_thread_that_cannot_be_read_holds_too(home, sweep):
    kept, middle, orphan = _id(), _id(), home.codex(_id())
    sweep["executions"] = [kept]
    home.codex(kept, forked_from_id=middle)
    _unread(home, f"rollout-2026-12-02T10-20-30-{middle}.jsonl.zst")

    sweep["run"]("codex")

    assert orphan.exists()


def test_a_busy_codex_agent_with_very_many_executions_is_still_swept(home, sweep):
    """Each argument stays under Linux's 128 KB cap."""
    named = [_id() for _ in range(5000)]
    sweep["executions"] = named
    first, last, goes = home.codex(min(named)), home.codex(max(named)), home.codex(_id())

    per = sweep["run"]("codex")

    assert first.exists() and last.exists() and not goes.exists()
    assert per["errors"] == 0
    command = next(c for c, _ in sweep["execs"] if isinstance(c, list))
    assert max(map(len, command)) < 131072


@pytest.mark.parametrize("kept_side", ["parent", "child"])
def test_a_codex_thread_tied_to_a_kept_one_stays(home, sweep, kept_side):
    parent, child, grandchild = _id(), _id(), _id()
    sweep["executions"] = [parent if kept_side == "parent" else grandchild]
    files = [
        home.codex(parent),
        home.codex(child, forked_from_id=parent),
        home.codex(grandchild, source={"subagent": {"thread_spawn": {"parent_thread_id": child}}}),
    ]

    sweep["run"]("codex")

    assert all(p.exists() for p in files)


# --- the script as the backend sees it ----------------------------------------

def test_an_image_without_the_script_is_left_alone_and_is_no_error(home, sweep, tmp_path):
    path = home.gemini(_id())
    sweep["script"] = tmp_path / "missing.py"

    per = sweep["run"]()

    assert path.exists()
    assert (per["runtime_deleted"], per["errors"]) == (0, 0)


@pytest.mark.parametrize("body", [
    pytest.param("raise SystemExit(3)", id="crash"),
    pytest.param("print('hello')", id="no-report"),
    pytest.param("print('{}')", id="empty-report"),
    pytest.param("""print('{"removed": "9", "kept": 0, "young": 0, "unknown": 0, "errors": 0}')""", id="not-numbers"),
])
def test_a_script_that_fails_is_an_error_not_an_old_image(sweep, tmp_path, caplog, body):
    sweep["script"] = tmp_path / "broken.py"
    sweep["script"].write_text(f"{body}\n# {SECRET}\n")
    caplog.set_level(logging.WARNING)

    per = sweep["run"]()

    assert (per["runtime_deleted"], per["errors"]) == (0, 1)
    assert SECRET not in caplog.text


def test_the_script_runs_as_the_agent_and_gets_strict_ids_only(sweep):
    kept = _id()
    sweep["chat"] = [kept.upper(), "--home=/etc", "; rm -rf /"]

    sweep["run"]()

    command, user = next((c, u) for c, u in sweep["execs"] if isinstance(c, list))
    assert user == "developer"
    assert command[4:] == ["--store=gemini", f"--keep={kept}"]


def test_the_script_path_is_the_one_the_image_ships():
    from services import runtime_conversation_sweep

    dockerfile = (IMAGE / "Dockerfile").read_text()
    assert re.search(r"^COPY .*\./agent_server /app/agent_server$", dockerfile, re.M)
    assert runtime_conversation_sweep.PRUNE_SCRIPT == "/app/" + str(SCRIPT.relative_to(IMAGE))


def test_the_sample_files_are_from_the_pinned_clis():
    """A CLI bump must come with new samples: run the new version, store what it
    writes, and check the script still recognises it."""
    dockerfile = (IMAGE / "Dockerfile").read_text()
    assert "@google/gemini-cli@0.62.0" in dockerfile
    assert "@openai/codex@0.147.0" in dockerfile


def test_the_execution_threads_come_from_this_agents_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("TRINITY_DB_PATH", str(tmp_path / "threads.db"))
    monkeypatch.delenv("DATABASE_URL", raising=False)
    import db.engine as engine_mod
    from db.schedules import ScheduleOperations
    from db.tables import schedule_executions
    from sqlalchemy import insert

    engine_mod._engines.clear()
    try:
        engine = engine_mod.get_engine()
        schedule_executions.create(bind=engine, checkfirst=True)
        rows = [("e1", "agent-a", "t1"), ("e2", "agent-a", "t1"), ("e3", "agent-a", None), ("e4", "agent-b", "t2")]
        with engine.begin() as conn:
            for key, agent, thread in rows:
                conn.execute(insert(schedule_executions).values(
                    id=key, schedule_id="s", agent_name=agent, status="success", message="m",
                    started_at="2026-07-17T00:00:00.000Z", triggered_by="manual", claude_session_id=thread))
        assert ScheduleOperations(None, None).list_execution_session_ids("agent-a") == ["t1"]
    finally:
        engine_mod._engines.clear()


# --- the agent says which conversation is its own -----------------------------

@pytest.fixture
def marker(tmp_path, monkeypatch):
    path = tmp_path / "chat-session.json"
    monkeypatch.setenv("TRINITY_CHAT_SESSION_FILE", str(path))
    return path


@pytest.fixture
def agent(monkeypatch, marker):
    """The real chat turn of each runtime, with the CLI call replaced."""
    from agent_server.models import ExecutionMetadata
    from agent_server.services import codex_runtime, gemini_runtime, turn_scope
    from agent_server.state import agent_state

    async def owner(*args):
        return None

    monkeypatch.setattr(turn_scope, "require_owner_tier", owner)
    for name in ("chat_session_id", "chat_session_model", "session_started", "conversation_history",
                 "session_context_tokens", "session_context_window", "session_total_cost",
                 "session_total_output_tokens", "session_activity", "tool_outputs"):
        monkeypatch.setattr(agent_state, name, getattr(agent_state, name))
    agent_state.reset_session()

    def start(name):
        monkeypatch.setenv("AGENT_RUNTIME", name)
        answers = []

        async def once(*args, **kwargs):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            result = ("ok", [], ExecutionMetadata(session_id=answer), [])
            return result if name == "gemini-cli" else (*result, answer)

        if name == "gemini-cli":
            runtime = gemini_runtime.GeminiRuntime()
            monkeypatch.setattr(runtime, "_execute_chat_once", once)
        else:
            runtime = codex_runtime.CodexRuntime()
            monkeypatch.setattr(runtime, "_execute_codex", once)
        monkeypatch.setattr(runtime, "is_available", lambda: True)

        def turn(answer, **kwargs):
            answers.append(answer) if not isinstance(answer, list) else answers.extend(answer)
            return asyncio.run(runtime.execute("hi", continue_session=True, **kwargs))
        return turn

    return start


RUNTIMES = pytest.mark.parametrize("runtime", ["gemini-cli", "codex"])


def _own(marker):
    return json.loads(marker.read_text())["session_id"]


@RUNTIMES
def test_a_good_turn_names_the_agents_own_conversation(agent, marker, runtime):
    turn, own = agent(runtime), _id()
    turn(own)
    assert _own(marker) == own


@RUNTIMES
def test_another_persons_turn_does_not(agent, marker, runtime):
    turn, own = agent(runtime), _id()
    turn(own)
    turn(_id(), isolated_session=True)
    assert _own(marker) == own


@RUNTIMES
def test_a_reset_and_a_start_say_there_is_none(agent, marker, runtime):
    """Written down: a missing file means an image that never reports."""
    import agent_server.main as agent_main
    from agent_server.state import agent_state

    turn = agent(runtime)
    turn(_id())
    agent_state.reset_session()
    assert _own(marker) is None
    marker.unlink()
    agent_main._clear_chat_session_marker()
    assert _own(marker) is None


def test_a_conversation_the_cli_lost_is_no_longer_named(agent, marker):
    from agent_server.services.gemini_runtime import _ResumeMissing

    turn = agent("gemini-cli")
    turn(_id())
    with pytest.raises(RuntimeError):
        turn([_ResumeMissing(status_code=500), RuntimeError("the second try fails too")])
    assert _own(marker) is None


@RUNTIMES
@pytest.mark.parametrize("failure", ["disk", "bad id"])
def test_a_marker_that_cannot_be_written_is_removed(agent, marker, monkeypatch, runtime, failure):
    """The old id would tell the sweep that the conversation running now is nobody's."""
    from agent_server.services import chat_session_marker

    turn = agent(runtime)
    turn(_id())

    def full(*args, **kwargs):
        raise OSError("disk full")

    if failure == "disk":
        monkeypatch.setattr(chat_session_marker.tempfile, "mkstemp", full)
        turn(_id())
    else:
        chat_session_marker.write("not-an-id", None)
    assert not marker.exists()


def test_claude_code_still_removes_its_marker(marker, monkeypatch):
    from agent_server.services import chat_session_marker

    monkeypatch.setenv("AGENT_RUNTIME", "claude-code")
    chat_session_marker.write(_id(), None)
    chat_session_marker.clear()
    assert not marker.exists()
