"""A file taken out of Git stays on the agent's disk
(abilityai/trinity-enterprise#1845).

Taking a file out of the index is safe by itself. It stops being safe when the
remote has moved: the rebase checks the remote's old tracked copy out over the
live, now ignored file and then replays the removal, which deletes it. Git
exits 0. A `git stash pop` does the opposite: the file is tracked again and the
next `git add -A` commits it.

Real repositories (a bare remote, the agent, a second clone that pushes) and the
real cycle and route functions.
"""
from __future__ import annotations

import ast
import asyncio
import errno
import os
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse

# `agent_server` is the real base-image package, installed by
# tests/unit/conftest.py::_preload_real_agent_server.
from agent_server.routers import git as git_router

CHAT = ".gemini/tmp/developer/chats/session-2026-12-01T10-20-a88a6ce7.jsonl"
DOC = "inbox/ada-1a2b3c4d/board minutes.pdf"
SETTINGS = ".gemini/settings.json"
RULES = ".trinity/\n"
NEW_RULES = RULES + ".gemini/tmp/\n/inbox/*/**\n.gemini/settings.json\n"
OLD = "the first turn\n"
LIVE = OLD + "a turn written after the last commit\n"


def _git(repo, *args, check=True):
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                          text=True, timeout=20, check=check)


def _out(repo, *args):
    return _git(repo, *args).stdout.strip()


def _tracked(repo):
    return set(_git(repo, "-c", "core.quotePath=false", "ls-files").stdout.splitlines())


def _identity(repo):
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "commit.gpgsign", "false")


def _write(repo, rel, text):
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """(agent, origin, other). `CHAT`, `DOC` and `SETTINGS` were committed and
    pushed before anything ignored them; nothing runs on the agent."""
    for key in ("GIT_SOURCE_MODE", "GIT_UPSTREAM_REPO"):
        monkeypatch.delenv(key, raising=False)
    origin, agent, other = tmp_path / "origin.git", tmp_path / "agent", tmp_path / "other"
    origin.mkdir()
    agent.mkdir()
    _git(origin, "init", "-q", "--bare", "-b", "main")
    _git(agent, "init", "-q", "-b", "main")
    _identity(agent)
    _git(agent, "remote", "add", "origin", str(origin))
    _write(agent, ".gitignore", RULES)
    _write(agent, "README.md", "one\n")
    for rel in (CHAT, DOC, SETTINGS):
        _write(agent, rel, OLD)
    _git(agent, "add", "-A")
    _git(agent, "commit", "-q", "-m", "init")
    _git(agent, "push", "-q", "-u", "origin", "main")
    (agent / ".trinity").mkdir()
    _git(tmp_path, "clone", "-q", str(origin), str(other))
    _identity(other)
    monkeypatch.setattr(git_router, "_executions_in_flight", lambda: 0)
    real_path = Path
    monkeypatch.setattr(
        git_router, "Path",
        lambda *a: real_path(agent) if a == ("/home/developer",) else real_path(*a))
    return agent, origin, other


def _remote_moves(other, name="theirs.txt", branch="main"):
    _git(other, "pull", "-q", "--rebase", "origin", branch)
    _write(other, name, f"{name}\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", f"other: {name}")
    _git(other, "push", "-q", "origin", f"HEAD:{branch}")


def _remote_moves_with_edits(other):
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "other: edits")
    _git(other, "push", "-q", "origin", "main")


def _untrack(agent, *paths):
    """What the platform does at a Push or a start: new ignore rules, and the
    files out of the index. The live files have turns no commit holds."""
    _write(agent, ".gitignore", NEW_RULES)
    for rel in paths:
        _write(agent, rel, LIVE)
    _git(agent, "rm", "-q", "--cached", "--", *paths)


def _hold_dir(agent):
    return agent / ".git" / "trinity-held-files"


def _set_aside(agent, rel):
    """The one copy of `rel` in the owner-only backup folder."""
    copies = [p for p in (agent / ".trinity/backup/kept-files").glob(f"*/{rel}")]
    assert len(copies) == 1, copies
    assert str(copies[0].relative_to(agent)) not in _tracked(agent)
    return copies[0].read_text()


def _assert_kept(agent, *paths):
    for rel in paths:
        assert (agent / rel).exists(), f"{rel} was deleted from the agent"
        assert (agent / rel).read_text() == LIVE, f"{rel} lost its last turn"
        assert rel not in _tracked(agent), f"{rel} is tracked again"
    assert not _hold_dir(agent).exists(), "the hold was not emptied"


def _sync(strategy="normal"):
    return asyncio.run(git_router.sync_to_github(git_router.GitSyncRequest(strategy=strategy)))


def _pull(strategy="clean"):
    return asyncio.run(git_router.pull_from_github(git_router.GitPullRequest(strategy=strategy)))


# --- the remote moved --------------------------------------------------------

@pytest.mark.parametrize("rel", [CHAT, DOC, SETTINGS])
def test_auto_sync_keeps_the_live_file(world, rel):
    """By state, not by name: a conversation, an uploaded document and a
    settings file with a dummy value."""
    agent, origin, other = world
    _untrack(agent, rel)
    _remote_moves(other)

    assert git_router._run_auto_sync_once(agent)["status"] == "success"

    _assert_kept(agent, rel)
    assert rel not in _out(origin, "-c", "core.quotePath=false", "ls-tree", "-r",
                           "--name-only", "main").splitlines()
    assert (agent / "theirs.txt").exists()


def test_auto_sync_after_a_push_that_failed(world, monkeypatch):
    """The removal is committed, the push fails, the remote moves, the next
    cycle rebases."""
    agent, origin, other = world
    _untrack(agent, CHAT)
    _git(agent, "remote", "set-url", "--push", "origin", str(origin) + ".gone")
    assert git_router._run_auto_sync_once(agent)["status"] == "failed"
    _git(agent, "remote", "set-url", "--push", "origin", str(origin))
    _remote_moves(other)

    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    _assert_kept(agent, CHAT)


def test_auto_sync_replays_a_commit_that_added_the_file(world):
    """An unpushed commit adds the file, a later one removes it. Replaying the
    first would refuse to overwrite the live file, on every cycle."""
    agent, _origin, other = world
    fresh = ".gemini/tmp/developer/chats/session-2026-12-02T10-20-d8168462.jsonl"
    _write(agent, fresh, OLD)
    _git(agent, "add", "-A")
    _git(agent, "commit", "-q", "-m", "auto-sync while the push was failing")
    _untrack(agent, fresh)
    _remote_moves(other)

    result = git_router._run_auto_sync_once(agent)

    assert result["status"] == "success", result
    _assert_kept(agent, fresh)


@pytest.mark.parametrize("committed", [True, False])
def test_pull_cycle_keeps_the_live_file(world, committed):
    agent, _origin, other = world
    _untrack(agent, CHAT, DOC)
    if committed:
        _git(agent, "add", "-A")
        _git(agent, "commit", "-q", "-m", "untrack")
    _remote_moves(other)

    assert git_router._run_pull_once(agent)["status"] == "success"
    _assert_kept(agent, CHAT, DOC)


def test_pull_cycle_merging_the_source_branch(world):
    agent, _origin, other = world
    _git(agent, "checkout", "-q", "-b", "trinity/a1")
    _git(agent, "push", "-q", "-u", "origin", "trinity/a1")
    _untrack(agent, CHAT)
    _remote_moves(other)

    assert git_router._run_pull_once(agent)["status"] == "success"
    _assert_kept(agent, CHAT)


def test_push_with_pull_first(world):
    """`git stash pop` brings the file back as tracked; the commit of this same
    Push must not carry it."""
    agent, origin, other = world
    _untrack(agent, CHAT)
    _remote_moves(other)

    result = _sync("pull_first")

    assert not isinstance(result, JSONResponse) and result["success"], result
    _assert_kept(agent, CHAT)
    assert CHAT not in _out(origin, "ls-tree", "-r", "--name-only", "main")


@pytest.mark.parametrize("strategy", ["clean", "stash_reapply"])
def test_manual_pull(world, strategy):
    agent, _origin, other = world
    _untrack(agent, CHAT)
    _remote_moves(other)
    result = _pull(strategy)
    assert not isinstance(result, JSONResponse), result.body
    _assert_kept(agent, CHAT)


def test_force_reset_keeps_the_live_file(world):
    """The reset brings the repository's old ignore list back, so nothing
    ignores the file any more. It still stays, and the next sync must not
    commit its new turns."""
    agent, origin, other = world
    _untrack(agent, CHAT, DOC)
    _remote_moves(other)
    assert _pull("force_reset")["success"]
    _assert_kept(agent, CHAT, DOC)
    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    _assert_kept(agent, CHAT, DOC)
    assert CHAT not in _out(origin, "ls-tree", "-r", "--name-only", "main")


def test_reset_to_main_keeps_the_live_file_and_does_not_push_it(world):
    """It runs `git add -A`, commits and force-pushes right after the reset."""
    agent, origin, other = world
    _git(agent, "checkout", "-q", "-b", "trinity/a1")
    _git(agent, "push", "-q", "-u", "origin", "trinity/a1")
    _untrack(agent, CHAT, DOC)
    _remote_moves(other)
    result = git_router.reset_to_main_preserve_state_impl(agent, read_allowlist=lambda: [])
    assert "error" not in result, result
    _assert_kept(agent, CHAT, DOC)
    pushed = _git(origin, "-c", "core.quotePath=false", "ls-tree", "-r", "--name-only",
                  "trinity/a1").stdout.splitlines()
    assert not {CHAT, DOC} & set(pushed)


def test_a_file_the_repository_now_ships_is_not_taken_out(world):
    """The other direction: never tracked here, ignored here, and the
    repository adds it and stops ignoring it. That is its owner's decision, so
    the repository's file wins, as Git has always done."""
    agent, _origin, other = world
    _write(agent, ".gitignore", RULES + "shared.json\n")
    _write(other, ".gitignore", RULES + "shared.json\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "ignore it")
    _git(other, "push", "-q", "origin", "main")
    _git(agent, "checkout", "-q", "--", ".gitignore")
    _git(agent, "pull", "-q", "--rebase", "origin", "main")
    _write(agent, "shared.json", "local\n")
    _write(other, ".gitignore", RULES)
    _write(other, "shared.json", "shipped\n")
    _remote_moves_with_edits(other)

    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    assert "shared.json" in _tracked(agent)
    assert (agent / "shared.json").read_text() == "shipped\n"
    assert _out(agent, "status", "--porcelain") == ""


# --- fail closed -------------------------------------------------------------

def _no_link(monkeypatch):
    def refuse(*_a, **_kw):
        raise PermissionError(1, "Operation not permitted")
    monkeypatch.setattr(os, "link", refuse)


def test_a_file_that_cannot_be_held_stops_the_auto_sync(world, monkeypatch):
    agent, origin, other = world
    _untrack(agent, CHAT)
    _remote_moves(other)
    head, remote = _out(agent, "rev-parse", "HEAD"), _out(origin, "rev-parse", "main")
    _no_link(monkeypatch)

    result = git_router._run_auto_sync_once(agent)

    assert result["status"] == "failed"
    assert "could not be protected" in result["error"], result
    assert CHAT in result["error"], "the owner must learn which file"
    assert git_router._read_sync_state_file(agent)["last_sync_status"] == "failed"
    assert (agent / CHAT).read_text() == LIVE
    assert _out(agent, "rev-parse", "HEAD") == head, "the removal was committed anyway"
    assert _out(origin, "rev-parse", "main") == remote
    assert not _hold_dir(agent).exists()

    # The cause is gone: the next cycle finishes the job.
    monkeypatch.undo()
    monkeypatch.setattr(git_router, "_executions_in_flight", lambda: 0)
    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    _assert_kept(agent, CHAT)


def test_a_file_that_cannot_be_held_stops_a_pull(world, monkeypatch):
    agent, _origin, other = world
    _untrack(agent, CHAT)
    _remote_moves(other)
    head = _out(agent, "rev-parse", "HEAD")
    _no_link(monkeypatch)

    assert "could not be protected" in git_router._run_pull_once(agent)["error"]
    for call in (lambda: _sync("pull_first"), lambda: _pull("stash_reapply"),
                 lambda: _pull("force_reset")):
        with pytest.raises(HTTPException) as exc:
            call()
        assert exc.value.status_code == 423  # a refusal, not a server error
        assert "could not be protected" in exc.value.detail
    answer = _pull("clean")
    assert isinstance(answer, JSONResponse) and b"could not be protected" in answer.body
    result = git_router.reset_to_main_preserve_state_impl(
        agent, read_allowlist=lambda: [], skip_push=True)
    assert "could not be protected" in result["stderr"]

    assert _out(agent, "rev-parse", "HEAD") == head
    assert (agent / CHAT).read_text() == LIVE
    assert _out(agent, "stash", "list") == ""


# --- the hold itself ---------------------------------------------------------

def test_a_file_deleted_later_is_not_brought_back(world):
    agent, _origin, other = world
    _untrack(agent, CHAT)
    _remote_moves(other)
    assert git_router._run_auto_sync_once(agent)["status"] == "success"

    (agent / CHAT).unlink()
    _remote_moves(other, "more.txt")
    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    assert not (agent / CHAT).exists()


def test_the_hold_is_never_committed(world, monkeypatch):
    """While it is full, `git add -A` does not see it."""
    from agent_server.utils import untracked_guard
    agent, _origin, _other = world
    _untrack(agent, CHAT)
    with untracked_guard.keep_untracked_files(agent, "HEAD"):
        assert any(_hold_dir(agent).rglob("*.jsonl"))
        assert "trinity-held-files" not in _git(
            agent, "status", "--porcelain", "--ignored").stdout
    assert not _hold_dir(agent).exists()


def test_a_crash_is_repaired_by_the_next_cycle(world):
    """Killed between the hold and the restore: the file is gone from its
    place, the hold still has it."""
    from agent_server.utils import untracked_guard
    agent, _origin, _other = world
    _untrack(agent, CHAT)
    guard = untracked_guard.keep_untracked_files(agent, "HEAD")
    guard.__enter__()
    (agent / CHAT).unlink()
    untracked_guard._ACTIVE.clear()  # a new process; `guard` never finishes

    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    _assert_kept(agent, CHAT)


def test_a_newer_file_a_program_wrote_meanwhile_is_kept(world):
    from agent_server.utils import untracked_guard
    agent, _origin, _other = world
    _untrack(agent, SETTINGS)
    with untracked_guard.keep_untracked_files(agent, "HEAD"):
        (agent / SETTINGS).unlink()
        (agent / SETTINGS).write_text("{}\n")
    assert (agent / SETTINGS).read_text() == "{}\n"


def test_a_log_a_program_started_again_does_not_replace_the_held_one(world):
    from agent_server.utils import untracked_guard
    agent, _origin, _other = world
    _untrack(agent, CHAT)
    with untracked_guard.keep_untracked_files(agent, "HEAD"):
        (agent / CHAT).unlink()
        (agent / CHAT).write_text("one line\n")
    _assert_kept(agent, CHAT)


def test_a_failing_operation_still_puts_the_file_back(world):
    from agent_server.utils import untracked_guard
    agent, _origin, _other = world
    _untrack(agent, CHAT)
    with pytest.raises(subprocess.TimeoutExpired):
        with untracked_guard.keep_untracked_files(agent, "HEAD"):
            (agent / CHAT).unlink()
            raise subprocess.TimeoutExpired(["git", "pull"], 1)
    _assert_kept(agent, CHAT)


def test_an_awkward_name_is_ignored_literally(world):
    from agent_server.utils import untracked_guard
    agent, _origin, _other = world
    name = "a [b]*? c\\d\nend "
    _write(agent, name, "x")
    _write(agent, "a b c", "x")
    _git(agent, "add", "-A")
    untracked_guard._keep_out(agent, [name])
    _git(agent, "add", "-A")
    tracked = _git(agent, "ls-files", "-z").stdout.split("\0")
    assert name not in tracked and "a b c" in tracked


# --- states an agent can be in for a long time --------------------------------

@pytest.mark.parametrize("then", ["auto-sync", "push"])
def test_an_index_that_was_locked_is_finished_by_the_next_operation(world, then):
    """The file is back, but the index could not be written (the agent's own git
    held the lock). Nothing may commit before it is out again."""
    from agent_server.utils import untracked_guard
    agent, origin, _other = world
    _untrack(agent, CHAT)
    lock = agent / ".git" / "index.lock"
    with pytest.raises(untracked_guard.HoldError, match="tracked again"):
        with untracked_guard.keep_untracked_files(agent, "HEAD", reset=True):
            _git(agent, "reset", "-q", "--hard", "HEAD")
            lock.touch()
    assert (agent / CHAT).read_text() == LIVE
    lock.unlink()

    if then == "push":
        assert _sync()["success"]
    else:
        assert git_router._run_auto_sync_once(agent)["status"] == "success"

    _assert_kept(agent, CHAT)
    assert CHAT not in _out(origin, "ls-tree", "-r", "--name-only", "main")


NEW_CHAT = ".gemini/tmp/developer/chats/session-2026-12-03T10-20-0cf1a2b3.jsonl"
NEW_DOC = "inbox/bob-2b3c4d5e/new.pdf"


def test_force_reset_spares_an_ignored_file_no_commit_ever_held(world):
    """The reset brings the old ignore list back; `git clean -fd` follows."""
    agent, _origin, other = world
    _untrack(agent, CHAT)
    _write(agent, "scratch.txt", "not ignored: discarded, as asked\n")
    for rel in (NEW_CHAT, NEW_DOC):
        _write(agent, rel, LIVE)
    _remote_moves(other)
    assert _pull("force_reset")["success"]
    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    _assert_kept(agent, CHAT, NEW_CHAT, NEW_DOC)
    assert not (agent / "scratch.txt").exists()


def test_reset_to_main_does_not_push_an_ignored_file_no_commit_ever_held(world):
    agent, origin, other = world
    for rel in (NEW_CHAT, NEW_DOC):
        _write(agent, rel, LIVE)
    _write(agent, ".gitignore", NEW_RULES)
    _remote_moves(other)
    result = git_router.reset_to_main_preserve_state_impl(agent, read_allowlist=lambda: [])
    assert "error" not in result, result
    _assert_kept(agent, NEW_CHAT, NEW_DOC)
    pushed = _out(origin, "ls-tree", "-r", "--name-only", "main")
    assert NEW_CHAT not in pushed and NEW_DOC not in pushed


def test_a_file_on_a_mounted_folder_is_held_as_a_copy(world, monkeypatch):
    """A shared folder is its own file system. No link can cross it, now or
    later, so refusing would end this agent's sync for good."""
    agent, _origin, other = world
    _untrack(agent, SETTINGS)
    _remote_moves(other)
    replace = os.replace

    def link(*_a, **_kw):
        raise OSError(errno.EXDEV, "Cross-device link")

    def across(source, target, **kw):
        inside = [HOLD in str(path) for path in (source, target)]
        if inside[0] != inside[1]:
            raise OSError(errno.EXDEV, "Cross-device link")
        return replace(source, target, **kw)

    HOLD = "trinity-held-files"
    monkeypatch.setattr(os, "link", link)
    monkeypatch.setattr(os, "replace", across)
    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    _assert_kept(agent, SETTINGS)


@pytest.mark.parametrize("to_folder", [True, False])
def test_the_repository_put_something_else_in_its_place(world, to_folder):
    """A file became a folder, or the folder above it a file. The agent's copy
    goes beside it, and the sync goes on."""
    agent, _origin, other = world
    _untrack(agent, SETTINGS)
    if to_folder:
        (other / SETTINGS).unlink()
        _write(other, SETTINGS + "/x", "theirs\n")
    else:
        _git(other, "rm", "-rq", ".gemini")
        _write(other, ".gemini", "theirs\n")
        # Nothing else of the agent's may block the checkout itself.
        _git(agent, "rm", "-q", "--cached", CHAT)
        (agent / CHAT).unlink()
    _git(other, "add", "-A", "-f")
    _git(other, "commit", "-q", "-m", "other shape")
    _git(other, "push", "-q", "origin", "main")

    assert _pull("force_reset")["success"]

    assert _set_aside(agent, SETTINGS) == LIVE
    assert not _hold_dir(agent).exists()
    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    assert _set_aside(agent, SETTINGS) == LIVE
    if to_folder:
        assert SETTINGS + "/x" in _tracked(agent), "only the exact path is taken out"


def _ship(agent, other, rel):
    """The agent ignores its own `rel`; the repository adds one with `-f`."""
    _write(other, ".gitignore", RULES + rel + "\n")
    _remote_moves_with_edits(other)
    _git(agent, "pull", "-q", "--rebase", "origin", "main")
    _write(agent, rel, "local\n")
    _write(other, rel, "shipped\n")
    _git(other, "add", "-f", rel)
    _remote_moves_with_edits(other)


def test_a_file_the_repository_ships_despite_the_rule_stays_shipped(world):
    """`git add -f` on a file a rule still covers. It must not be removed from
    the repository, and the agent's own copy is not lost."""
    agent, origin, other = world
    _ship(agent, other, "setup.sh")
    for _ in range(2):
        assert git_router._run_auto_sync_once(agent)["status"] == "success"
    assert (agent / "setup.sh").read_text() == "shipped\n"
    assert _set_aside(agent, "setup.sh") == "local\n"
    assert _out(origin, "show", "main:setup.sh") == "shipped"


def test_a_shipped_file_stays_shipped_after_a_crash(world):
    from agent_server.utils import untracked_guard
    agent, origin, other = world
    _ship(agent, other, "setup.sh")
    _git(agent, "fetch", "-q", "origin")
    guard = untracked_guard.keep_untracked_files(agent, "origin/main")
    guard.__enter__()
    _git(agent, "rebase", "-q", "origin/main")
    untracked_guard._ACTIVE.clear()
    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    assert _out(origin, "show", "main:setup.sh") == "shipped"
    assert _set_aside(agent, "setup.sh") == "local\n"


def test_a_reverted_removal_does_not_lose_the_last_turns(world):
    """Someone brings the file back in the repository. That is their decision;
    what the agent had written since is set aside, not lost."""
    agent, _origin, other = world
    _untrack(agent, CHAT)
    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    _git(other, "pull", "-q", "--rebase", "origin", "main")
    _git(other, "revert", "--no-edit", "HEAD")
    _git(other, "push", "-q", "origin", "main")
    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    assert _set_aside(agent, CHAT) == LIVE


def test_a_carriage_return_in_a_name(world):
    agent, _origin, other = world
    name = ".gemini/tmp/Icon\r"
    _write(agent, name, OLD)
    _git(agent, "add", "-A")
    _git(agent, "commit", "-q", "-m", "icon")
    _git(agent, "push", "-q", "origin", "main")
    _untrack(agent, name)
    _remote_moves(other)
    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    assert (agent / name).read_text() == LIVE


def test_a_folder_that_became_a_link_is_not_written_through(world):
    """Whoever writes to the repository could point it at a synced folder."""
    agent, origin, other = world
    _untrack(agent, DOC)
    _git(other, "rm", "-rq", str(Path(DOC).parent))
    _write(other, "pub/x", "x\n")
    (other / "inbox").mkdir(exist_ok=True)
    os.symlink("../pub", other / Path(DOC).parent)
    _git(other, "add", "-A", "-f")
    _git(other, "commit", "-q", "-m", "link")
    _git(other, "push", "-q", "origin", "main")
    assert _pull("force_reset")["success"]
    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    assert not (agent / "pub" / Path(DOC).name).exists()
    assert Path(DOC).name not in _out(origin, "ls-tree", "-r", "--name-only", "main")
    assert _set_aside(agent, DOC) == LIVE


def test_a_link_to_a_folder_is_only_a_file(world):
    from agent_server.utils import untracked_guard
    agent, _origin, _other = world
    (agent / "real").mkdir()
    os.symlink("real", agent / "lnk")
    _git(agent, "add", "lnk")
    _git(agent, "commit", "-q", "-m", "link")
    _git(agent, "rm", "-q", "--cached", "lnk")
    _write(agent, ".gitignore", RULES + "lnk\n")
    for _ in range(3):
        with untracked_guard.keep_untracked_files(agent, "HEAD"):
            pass
    assert (agent / "lnk").is_symlink()
    assert not (agent / ".trinity/backup").exists()


def test_line_ends_changed_by_a_checkout_do_not_hide_gits_own_copy(world):
    agent, _origin, other = world
    data = "data.csv"
    (agent / data).write_bytes(b"a\r\n")
    _git(agent, "add", "-A")
    _git(agent, "commit", "-q", "-m", "crlf")
    _write(agent, ".gitattributes", "*.csv text\n")
    _git(agent, "add", ".gitattributes")
    _git(agent, "commit", "-q", "-m", "attributes")
    _git(agent, "push", "-q", "origin", "main")
    _write(agent, ".gitignore", NEW_RULES + "*.csv\n")
    _git(agent, "rm", "-q", "--cached", data)
    (agent / data).write_bytes(b"a\r\nb\r\n")
    # Not `add -A`: it would store the file again with the new line ends.
    _git(other, "pull", "-q", "--rebase", "origin", "main")
    _write(other, "theirs.txt", "theirs\n")
    _git(other, "add", "theirs.txt")
    _git(other, "commit", "-q", "-m", "other")
    _git(other, "push", "-q", "origin", "HEAD:main")
    assert _pull("force_reset")["success"]
    assert (agent / data).read_bytes() == b"a\r\nb\r\n"


def test_an_unignored_file_in_a_folder_that_was_ignored_can_sync(world):
    """The agent's old list ignored all of `.trinity/`; the repository's allows
    one file in it. The reset must not hide that file for good."""
    agent, _origin, other = world
    _write(agent, ".trinity/setup.sh", "authored\n")
    _write(agent, ".trinity/state.json", "platform\n")
    _write(other, ".gitignore", "!.trinity/setup.sh\n")
    _remote_moves_with_edits(other)
    assert _pull("force_reset")["success"]
    status = _out(agent, "status", "--porcelain", "--untracked-files=all")
    assert status == "?? .trinity/setup.sh"
    assert _pull("force_reset")["success"]
    lines = (agent / ".git/info/exclude").read_text().splitlines()
    assert lines.count("/.trinity/*") == 1


def test_a_copy_is_not_written_through_a_link_left_beside_it(tmp_path):
    from agent_server.utils import untracked_guard

    (tmp_path / "home").mkdir()
    outside = tmp_path / "outside"
    outside.write_text("theirs")
    source = tmp_path / "source"
    source.write_text(LIVE)
    (tmp_path / "home/.trinity-part").symlink_to(outside)
    untracked_guard._copy(source, tmp_path / "home/live")
    assert outside.read_text() == "theirs"
    assert (tmp_path / "home/live").read_text() == LIVE
    assert sorted(p.name for p in (tmp_path / "home").iterdir()) == [".trinity-part", "live"]


@pytest.mark.parametrize("committed", [True, False])
def test_an_ignored_repository_inside_the_home_stays_out(world, committed):
    agent, origin, other = world
    _write(agent, "proj/a.txt", "x\n")
    _git(agent / "proj", "init", "-q", "-b", "main")
    _identity(agent / "proj")
    if committed:
        _git(agent / "proj", "add", "-A")
        _git(agent / "proj", "commit", "-q", "-m", "own")
    _write(agent, ".gitignore", RULES + "proj/\n")
    _remote_moves(other)
    assert _pull("force_reset")["success"]
    _write(agent, "work.txt", "x\n")
    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    pushed = _out(origin, "ls-tree", "-r", "--name-only", "main").splitlines()
    assert "proj" not in pushed and "work.txt" in pushed
    assert (agent / "proj/a.txt").exists()


def test_a_backup_folder_the_repository_took_does_not_block(world):
    agent, _origin, other = world
    _untrack(agent, SETTINGS)
    (other / SETTINGS).unlink()
    _write(other, SETTINGS + "/x", "theirs\n")
    _write(other, ".trinity/backup", "a file\n")
    _git(other, "add", "-A", "-f")
    _git(other, "commit", "-q", "-m", "took both")
    _git(other, "push", "-q", "origin", "main")
    assert _pull("force_reset")["success"]
    copies = list((agent / ".git/trinity-kept-files").glob(f"*/{SETTINGS}"))
    assert [copy.read_text() for copy in copies] == [LIVE]
    assert not _hold_dir(agent).exists()


@pytest.mark.parametrize("text", ["", "null", "[]", '{"paths": 1}'])
def test_a_damaged_work_list_does_not_block(world, text):
    from agent_server.utils import untracked_guard
    agent, _origin, _other = world
    _untrack(agent, CHAT)
    guard = untracked_guard.keep_untracked_files(agent, "HEAD")
    guard.__enter__()
    (agent / CHAT).unlink()
    (_hold_dir(agent) / "list.json").write_text(text)
    untracked_guard._ACTIVE.clear()
    assert git_router._run_auto_sync_once(agent)["status"] == "success"
    _assert_kept(agent, CHAT)


def test_an_unknown_target_is_refused(world):
    from agent_server.utils import untracked_guard
    agent, _origin, _other = world
    with pytest.raises(untracked_guard.HoldError, match="origin/nowhere is not known here"):
        with untracked_guard.keep_untracked_files(agent, "origin/nowhere"):
            pytest.fail("the operation ran")


# --- every call site ---------------------------------------------------------

_REWRITES_THE_TREE = {"rebase", "pull", "merge", "stash", "checkout"}
# Run only inside a guarded caller, or only undo inside one.
# `step` is the closure handed to `_with_stash`, which runs it inside the guard.
_GUARDED_BY_CALLER = {"_rebase_onto_remote", "_integrate_remote", "_integrate_source",
                      "_keep_stashed_version", "_stash_around", "step"}


def test_every_operation_that_rewrites_the_tree_is_guarded():
    """A new `git pull` outside the guard is the bug again."""
    tree = ast.parse(Path(git_router.__file__).read_text())
    parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
    unguarded, seen = [], 0
    for node in ast.walk(tree):
        if isinstance(node, ast.List):
            words = [e.value for e in node.elts if isinstance(e, ast.Constant)]
            words = words[1:] if words[:1] == ["git"] else words if "reset" in words else []
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "git":
            words = [e.value for e in node.args if isinstance(e, ast.Constant)]
        else:
            continue
        if not words or not (words[0] in _REWRITES_THE_TREE or "--hard" in words
                             or words[0] == "clean"):
            continue
        seen += 1
        up, ok = node, False
        while up in parents:
            up = parents[up]
            if isinstance(up, ast.With) and any(
                    "keep_untracked_files" in ast.dump(i.context_expr) for i in up.items):
                ok = True
            if isinstance(up, ast.FunctionDef) and up.name in _GUARDED_BY_CALLER:
                ok = True
        if not ok:
            unguarded.append((node.lineno, words))
    assert seen >= 15, "the scan no longer finds the operations"
    assert not unguarded, unguarded


def test_the_callers_of_the_unguarded_helpers_hold_first():
    """`_rebase_onto_remote` is guarded by who calls it."""
    tree = ast.parse(Path(git_router.__file__).read_text())
    parents = {c: p for p in ast.walk(tree) for c in ast.iter_child_nodes(p)}
    calls = 0
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id in {"_rebase_onto_remote", "_with_stash", "_stash_around"}):
            continue
        calls += 1
        if node.func.id == "_with_stash":
            assert any(k.arg == "target" for k in node.keywords), node.lineno
            continue
        up, ok = node, False
        while up in parents:
            up = parents[up]
            ok = ok or (isinstance(up, ast.With) and "keep_untracked_files" in ast.dump(up.items[0]))
            ok = ok or (isinstance(up, ast.FunctionDef) and up.name == "_integrate_remote")
        assert ok, node.lineno
    assert calls >= 5
