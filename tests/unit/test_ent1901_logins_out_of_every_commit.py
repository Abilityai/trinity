"""The agent server takes Codex's login files out of the index after it stages,
whatever the ignore rules say (abilityai/trinity-enterprise#1901).

Real repositories (a bare remote, the agent, a second clone that pushes) and the
real functions of the three places that stage everything: the auto-sync cycle, a
Push, and the reset that keeps the agent's state.
"""
from __future__ import annotations

import ast
import asyncio
import contextlib
import logging
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse

# `agent_server` is the real base-image package, installed by
# tests/unit/conftest.py::_preload_real_agent_server.
from agent_server.routers import git as git_router

_ROOT = Path(__file__).resolve().parents[2]

LOGIN, TOKENS = LOGINS = (".codex/auth.json", ".codex/.credentials.json")
AUTHORED = (".codex/config.toml", ".codex/prompts/p.md", ".codex/auth.json.example", "docs/auth.json")
OLD, LIVE = "old copy\n", "live copy\n"

TOP = "/.trinity/\n"
TOP_WITH_RULE = TOP + "".join(f"{p}\n" for p in LOGINS)
# (the repository's `.gitignore`, one in the folder itself)
RULES = {
    "ignored": (TOP_WITH_RULE, None),
    "allowed in the folder": (TOP_WITH_RULE, "!auth.json\n!.credentials.json\n"),
    "no rule": (TOP, None),
}


def _git(repo, *args, check=True):
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                          text=True, timeout=20, check=check)


def _out(repo, *args):
    return _git(repo, *args).stdout.strip()


def _tracked(repo):
    return set(_git(repo, "ls-files").stdout.splitlines())


def _pushed(origin, branch="main"):
    return set(_git(origin, "ls-tree", "-r", "--name-only", branch).stdout.splitlines())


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
    """(agent, origin, other), with one pushed commit. No login file yet."""
    for key in ("GIT_SOURCE_MODE", "GIT_UPSTREAM_REPO"):
        monkeypatch.delenv(key, raising=False)
    origin, agent, other = tmp_path / "origin.git", tmp_path / "agent", tmp_path / "other"
    origin.mkdir()
    agent.mkdir()
    _git(origin, "init", "-q", "--bare", "-b", "main")
    _git(agent, "init", "-q", "-b", "main")
    _identity(agent)
    _git(agent, "remote", "add", "origin", str(origin))
    _write(agent, ".gitignore", TOP)
    _write(agent, "README.md", "one\n")
    _git(agent, "add", "-A")
    _git(agent, "commit", "-q", "-m", "init")
    _git(agent, "push", "-q", "-u", "origin", "main")
    (agent / ".trinity").mkdir()
    _git(tmp_path, "clone", "-q", str(origin), str(other))
    _identity(other)
    monkeypatch.setattr(git_router, "_executions_in_flight", lambda: 0)
    monkeypatch.setattr(git_router, "LAST_REMOTE_SHA_DIR", tmp_path / "last-remote-sha")
    monkeypatch.setattr(git_router, "OPERATOR_QUEUE_FILE", tmp_path / "queue.json")
    real_path = Path
    monkeypatch.setattr(
        git_router, "Path",
        lambda *a: real_path(agent) if a == ("/home/developer",) else real_path(*a))
    return agent, origin, other


@pytest.fixture(params=list(RULES))
def rules(request):
    return RULES[request.param]


def _have(agent, rules, *, committed, logins=LOGINS):
    """The agent has these login files, under these ignore rules. `committed`:
    an earlier copy is in the repository, and pushed."""
    top, nested = rules
    if committed:
        for rel in logins:
            _write(agent, rel, OLD)
        _git(agent, "add", "-f", "--", *logins)
        _git(agent, "commit", "-q", "-m", "an earlier copy")
        _git(agent, "push", "-q", "origin", "HEAD")
    _write(agent, ".gitignore", top)
    if nested is not None:
        _write(agent, ".codex/.gitignore", nested)
    for rel in logins:
        _write(agent, rel, LIVE)
    for rel in AUTHORED:
        _write(agent, rel, "authored\n")


def _auto_sync(agent):
    result = git_router._run_auto_sync_once(agent)
    assert result["status"] == "success", result


def _push(**kwargs):
    result = asyncio.run(git_router.sync_to_github(git_router.GitSyncRequest(**kwargs)))
    assert not isinstance(result, JSONResponse), result.body
    assert result["success"], result


def _reset(agent):
    """It brings `origin/main` back and lays the kept files over it."""
    result = git_router.reset_to_main_preserve_state_impl(agent, read_allowlist=lambda: [".codex/**"])
    assert "error" not in result, result


DOORS = {
    "auto-sync": _auto_sync,
    "push": lambda agent: _push(),
    "push, pull first": lambda agent: _push(strategy="pull_first"),
    "push, force": lambda agent: _push(strategy="force_push"),
    "push of named paths": lambda agent: _push(paths=[".gitignore", ".codex", "docs"]),
    "reset": _reset,
}


@pytest.fixture(params=list(DOORS))
def door(request):
    return DOORS[request.param]


def _assert_out(agent, origin, logins=LOGINS):
    assert not _tracked(agent) & set(LOGINS)
    assert not _pushed(origin) & set(LOGINS)
    for rel in logins:
        assert (agent / rel).read_text() == LIVE, f"{rel} changed on the agent"


# --- the rule ----------------------------------------------------------------

@pytest.mark.parametrize("committed", [False, True], ids=["new", "committed earlier"])
def test_no_commit_holds_a_login_file(world, rules, door, committed):
    agent, origin, _other = world
    _have(agent, rules, committed=committed)

    door(agent)

    _assert_out(agent, origin)
    assert set(AUTHORED) <= _pushed(origin), "what people write there stopped syncing"


@pytest.mark.parametrize("committed", [False, True], ids=["new", "committed earlier"])
@pytest.mark.parametrize("rel", LOGINS)
def test_either_file_alone(world, rel, committed):
    agent, origin, _other = world
    _have(agent, RULES["allowed in the folder"], committed=committed, logins=(rel,))
    _auto_sync(agent)
    _assert_out(agent, origin, (rel,))


def test_a_file_marked_skip_worktree(world):
    """`git rm` passes over a marked file unless told otherwise."""
    agent, origin, _other = world
    _have(agent, RULES["no rule"], committed=True)
    _git(agent, "update-index", "--skip-worktree", *LOGINS)
    _auto_sync(agent)
    _assert_out(agent, origin)


def test_a_push_of_named_paths_after_the_file_was_staged_and_changed(world):
    """Such a Push stages the named paths only, so the index still has the older
    content. `git rm` refuses that unless forced."""
    agent, origin, _other = world
    _have(agent, RULES["no rule"], committed=True)
    for rel in LOGINS:
        _write(agent, rel, "staged copy\n")
    _git(agent, "add", "--", *LOGINS)
    for rel in LOGINS:
        _write(agent, rel, LIVE)
    _push(paths=["docs"])
    _assert_out(agent, origin)


def test_a_folder_of_that_name_does_not_stop_the_sync(world):
    agent, origin, _other = world
    _write(agent, f"{LOGIN}/notes.md", "x\n")
    _write(agent, "work.md", "x\n")
    _auto_sync(agent)
    assert "work.md" in _pushed(origin)
    assert not [p for p in _pushed(origin) if p.startswith(LOGIN)]


@pytest.mark.parametrize("name", list(DOORS))
def test_an_agent_without_a_login_file(world, name):
    """Nothing to take out: the sync does what it did."""
    agent, origin, _other = world
    _have(agent, RULES["no rule"], committed=False, logins=())
    DOORS[name](agent)
    assert set(AUTHORED) <= _pushed(origin)


def test_a_login_file_that_is_gone_from_the_disk(world):
    """Committed earlier, deleted on the agent: the deletion syncs as any other."""
    agent, origin, _other = world
    _have(agent, RULES["no rule"], committed=True)
    for rel in LOGINS:
        (agent / rel).unlink()
    _auto_sync(agent)
    _assert_out(agent, origin, ())


def test_the_next_cycles_have_nothing_to_commit(world, rules):
    """A file left out stays untracked on disk; it must not turn into a commit,
    or a failed one, every cycle."""
    agent, origin, _other = world
    _have(agent, rules, committed=True)
    _auto_sync(agent)
    head = _out(agent, "rev-parse", "HEAD")
    for _ in range(2):
        _auto_sync(agent)
    assert _out(agent, "rev-parse", "HEAD") == head
    _assert_out(agent, origin)


# How a Git child can end. Only `check=True` turns the first two into an error,
# and a killed `ls-files` prints nothing, as one with nothing to list does.
ENDINGS = {"failed": 128, "killed": -9, "timed out": None}


@pytest.mark.parametrize("ending", list(ENDINGS))
@pytest.mark.parametrize("verb", ["ls-files", "rm"])
@pytest.mark.parametrize("name", ["auto-sync", "push", "reset"])
def test_a_file_that_cannot_be_taken_out_stops_the_commit(world, monkeypatch, name, verb, ending):
    agent, origin, _other = world
    _have(agent, RULES["allowed in the folder"], committed=False)
    before, real, hit = _out(origin, "rev-parse", "main"), git_router.run_registered, []

    def ends_badly(argv, *, check=False, timeout=60, **kwargs):
        if argv[1] != verb or LOGIN not in argv:
            return real(argv, check=check, timeout=timeout, **kwargs)
        hit.append(verb)
        if ENDINGS[ending] is None:
            raise subprocess.TimeoutExpired(argv, timeout)
        done = subprocess.CompletedProcess(argv, ENDINGS[ending], "", "fatal: made up")
        if check:
            done.check_returncode()
        return done
    monkeypatch.setattr(git_router, "run_registered", ends_badly)

    if name == "auto-sync":
        assert git_router._run_auto_sync_once(agent)["status"] == "failed"
    elif name == "push":
        with pytest.raises(HTTPException) as refused:
            _push()
        assert refused.value.status_code == (504 if ending == "timed out" else 500)
    else:
        with pytest.raises(subprocess.SubprocessError):
            _reset(agent)
    assert hit == [verb]
    assert _out(agent, "rev-parse", "HEAD") == _out(origin, "rev-parse", "main") == before
    for rel in LOGINS:
        assert (agent / rel).read_text() == LIVE


def test_the_log_names_a_committed_file_and_nothing_it_holds(world, caplog):
    agent, _origin, _other = world
    _have(agent, RULES["no rule"], committed=True)
    with caplog.at_level(logging.WARNING):
        _auto_sync(agent)
        _auto_sync(agent)
    lines = [r.getMessage() for r in caplog.records if LOGIN in r.getMessage()]
    assert len(lines) == 1 and TOKENS in lines[0] and "history" in lines[0], lines
    assert not [r for r in caplog.records if LIVE.strip() in r.getMessage() or OLD.strip() in r.getMessage()]


def test_a_file_no_commit_held_is_not_logged(world, caplog):
    """It is staged and taken out again every cycle: no line every 15 minutes."""
    agent, _origin, _other = world
    _have(agent, RULES["no rule"], committed=False)
    with caplog.at_level(logging.INFO):
        _auto_sync(agent)
    assert not [r for r in caplog.records if LOGIN in r.getMessage() or "next commit" in r.getMessage()]


# --- the live file, once it is out -------------------------------------------

def _remote_moves(other):
    """The remote still tracks what it had, and gets a commit of someone else."""
    _git(other, "pull", "-q", "origin", "main")
    _write(other, "theirs.txt", "theirs\n")
    _git(other, "add", "-A")
    _git(other, "commit", "-q", "-m", "other")
    _git(other, "push", "-q", "origin", "HEAD:main")


@pytest.mark.parametrize("name", ["auto-sync", "push, pull first"])
def test_a_sync_that_brings_in_new_commits_keeps_the_live_file(world, rules, name):
    """It must neither stop at the live file nor replace or delete it."""
    agent, origin, other = world
    _have(agent, rules, committed=True)
    _remote_moves(other)

    DOORS[name](agent)

    _assert_out(agent, origin)
    assert (agent / "theirs.txt").exists()


@pytest.mark.parametrize("strategy", ["clean", "stash_reapply", "force_reset"])
@pytest.mark.parametrize("committed", [False, True], ids=["new", "committed earlier"])
def test_a_manual_pull_keeps_the_live_file(world, rules, strategy, committed):
    """`force_reset` ends in a `git clean`, which deletes untracked files."""
    agent, origin, other = world
    _have(agent, rules, committed=committed)
    _auto_sync(agent)
    _remote_moves(other)

    result = asyncio.run(git_router.pull_from_github(git_router.GitPullRequest(strategy=strategy)))

    assert not isinstance(result, JSONResponse) and result["success"], result
    _assert_out(agent, origin)
    assert (agent / "theirs.txt").exists()


THEIRS = "someone else's login\n"


def _pull(strategy):
    def run(agent):
        result = asyncio.run(git_router.pull_from_github(git_router.GitPullRequest(strategy=strategy)))
        assert not isinstance(result, JSONResponse) and result["success"], result
    return run


def _pull_cycle(agent):
    result = git_router._run_pull_once(agent)
    assert result["status"] == "success", result


def _reset_keeping_nothing(agent):
    result = git_router.reset_to_main_preserve_state_impl(agent, read_allowlist=lambda: [])
    assert "error" not in result, result


BRINGS_COMMITS_IN = {
    "auto-sync": _auto_sync,
    "push, pull first": DOORS["push, pull first"],
    "pull": _pull("clean"),
    "pull, stash": _pull("stash_reapply"),
    "pull, force reset": _pull("force_reset"),
    "pull cycle": _pull_cycle,
    "reset": _reset_keeping_nothing,
}


@pytest.mark.parametrize("synced", [False, True], ids=["first sync", "synced before"])
@pytest.mark.parametrize("name", list(BRINGS_COMMITS_IN))
def test_a_login_file_the_repository_gains_does_not_replace_the_live_one(world, rules, name, synced):
    """The remote gets another login file at the same path. `synced`: an earlier
    cycle staged the live file and took it out again, so Git's object store has
    its content; that is no copy the owner can use."""
    agent, origin, other = world
    _have(agent, rules, committed=False)
    if synced:
        _auto_sync(agent)
    _git(other, "pull", "-q", "origin", "main")
    for rel in LOGINS:
        _write(other, rel, THEIRS)
    _git(other, "add", "-f", "--", *LOGINS)
    _git(other, "commit", "-q", "-m", "other")
    _git(other, "push", "-q", "origin", "HEAD:main")

    BRINGS_COMMITS_IN[name](agent)

    for rel in LOGINS:
        assert (agent / rel).read_text() == LIVE, f"{rel} was replaced"
    assert not _tracked(agent) & set(LOGINS)
    _auto_sync(agent)  # and the next cycle takes the other one out
    _assert_out(agent, origin)


@pytest.mark.parametrize("name", ["auto-sync", "pull", "pull cycle"])
def test_a_second_change_there_stops_the_sync_and_not_the_live_file(world, name):
    """Someone changes the other copy again before the agent's removal is
    pushed: Git finds a conflict. Nothing is lost while it stands."""
    agent, _origin, other = world
    _have(agent, RULES["ignored"], committed=False)
    for text in (THEIRS, "changed again\n"):
        _git(other, "pull", "-q", "--rebase", "origin", "main")
        for rel in LOGINS:
            _write(other, rel, text)
        _git(other, "add", "-f", "--", *LOGINS)
        _git(other, "commit", "-q", "-m", "other")
        _git(other, "push", "-q", "origin", "HEAD:main")
        with contextlib.suppress(AssertionError):  # the second one is refused
            BRINGS_COMMITS_IN[name](agent)
        for rel in LOGINS:
            assert (agent / rel).read_text() == LIVE
    assert not (agent / ".git/trinity-held-files").exists()


# --- wiring ------------------------------------------------------------------

def test_every_function_that_stages_takes_the_login_files_out():
    """A fourth place that stages must do the same before it commits."""
    source = (_ROOT / "docker/base-image/agent_server/routers/git.py").read_text()

    def is_add(call):
        lists = [a for a in call.args if isinstance(a, ast.List)]
        words = [e.value for a in lists for e in a.elts if isinstance(e, ast.Constant)]
        return "add" in words and "remote" not in words

    staging = set()
    for fn in ast.parse(source).body:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
        adds = [c.lineno for c in calls if is_add(c)]
        if adds:
            staging.add(fn.name)
            guards = [c.lineno for c in calls if getattr(c.func, "id", "") == "_keep_codex_logins_out"]
            assert guards and max(adds) < min(guards), fn.name
    assert staging == {"_run_auto_sync_once", "sync_to_github", "reset_to_main_preserve_state_impl"}


def test_the_agent_server_and_the_backend_name_the_same_files():
    from agent_server.utils.untracked_guard import CODEX_LOGIN_FILES
    tree = ast.parse((_ROOT / "src/backend/services/git_service/personal_files.py").read_text())
    logins = next(n.value for n in tree.body if isinstance(n, ast.AnnAssign)
                  and n.target.id == "_CODEX_LOGINS")
    assert CODEX_LOGIN_FILES == tuple(path for path, _ in ast.literal_eval(logins)) == LOGINS
