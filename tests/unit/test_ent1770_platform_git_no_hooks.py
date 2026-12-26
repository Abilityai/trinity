"""
The platform's own git runs no hook (abilityai/trinity-enterprise#1770).

The agent server runs git on the agent's behalf: the auto-sync cycle, the
scheduled pull, the Sync and Pull buttons, reset-to-main. A repository can
point `core.hooksPath` into its work tree (husky's `.husky/_`, a hooks folder
kept in the repository, or a git config file that names one). None of those
git calls runs a hook, whatever the configuration names.

Real repositories throughout (a bare "remote" and the agent's clone). Every
hook git knows is installed in a work-tree folder and writes a marker when it
runs; the assertion is that no marker appears. The environment the calls inherit names the hooks folder too
(`GIT_CONFIG_PARAMETERS`), and the options must win over it. The first test
proves the fixture is live: the same commit without the platform's options
runs them.

Related flow: docs/memory/feature-flows/github-sync.md
"""
from __future__ import annotations

import asyncio
import contextlib
import re
import subprocess
from pathlib import Path

import pytest

# `agent_server` is the real base-image package, installed by
# tests/unit/conftest.py::_preload_real_agent_server.
from agent_server.routers import git as git_router
from agent_server.utils.registered_run import GIT_NO_HOOKS, run_registered

# Every client-side hook git runs (githooks(5)).
_HOOKS = (
    "applypatch-msg", "pre-applypatch", "post-applypatch", "pre-commit",
    "pre-merge-commit", "prepare-commit-msg", "commit-msg", "post-commit",
    "pre-rebase", "post-checkout", "post-merge", "pre-push", "pre-auto-gc",
    "post-rewrite", "reference-transaction", "post-index-change",
)


def _run(cmd, cwd, **kw):
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True,
                          timeout=30, check=True, **kw)


def _out(cmd, cwd) -> str:
    return _run(cmd, cwd).stdout.strip()


def _identity(repo: Path) -> None:
    _run(["git", "config", "user.email", "test@example.com"], repo)
    _run(["git", "config", "user.name", "Test"], repo)


@pytest.fixture(autouse=True)
def _clean_git_env(monkeypatch):
    for key in ("GIT_SOURCE_MODE", "GIT_UPSTREAM_REPO"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(git_router, "_executions_in_flight", lambda: 0)


def _install_hooks(folder: Path, markers: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    for name in _HOOKS:
        hook = folder / name
        hook.write_text(f'#!/bin/sh\necho ran >> "{markers}/{name}"\nexit 0\n')
        hook.chmod(0o755)


@pytest.fixture
def world(tmp_path, monkeypatch):
    """(agent clone, bare remote, foreign clone, markers dir). The agent's
    `core.hooksPath` names `.hooks` in its work tree, which holds every hook.
    The environment the calls inherit names it too."""
    remote = tmp_path / "remote.git"
    agent = tmp_path / "agent"
    foreign = tmp_path / "foreign"
    markers = tmp_path / "markers"
    for d in (remote, agent, markers):
        d.mkdir()
    _run(["git", "init", "--bare", "-b", "main"], remote)
    _run(["git", "init", "-b", "main"], agent)
    _identity(agent)
    _run(["git", "remote", "add", "origin", str(remote)], agent)
    (agent / "README.md").write_text("line one\n")
    (agent / ".gitignore").write_text(".trinity/\n")
    _run(["git", "add", "."], agent)
    _run(["git", "commit", "-m", "initial"], agent)
    _run(["git", "push", "-u", "origin", "main"], agent)
    (agent / ".trinity").mkdir()
    _run(["git", "clone", "-q", str(remote), str(foreign)], tmp_path)
    _identity(foreign)
    # Installed after the setup commits, so only what the test drives runs them.
    _run(["git", "config", "core.hooksPath", ".hooks"], agent)
    _install_hooks(agent / ".hooks", markers)
    monkeypatch.setenv("GIT_CONFIG_PARAMETERS", "'core.hooksPath'='.hooks'")
    return agent, remote, foreign, markers


def _ran(markers: Path) -> list:
    return sorted(p.name for p in markers.iterdir())


def _foreign_commit(foreign: Path, name: str, content: str) -> str:
    _run(["git", "pull", "-q", "--rebase", "origin", "main"], foreign)
    (foreign / name).write_text(content)
    _run(["git", "add", name], foreign)
    _run(["git", "commit", "-q", "-m", f"foreign: {name}"], foreign)
    _run(["git", "push", "-q", "origin", "HEAD:main"], foreign)
    return _out(["git", "rev-parse", "HEAD"], foreign)


def test_the_fixture_hooks_run_for_a_plain_commit(world):
    """Control: without the platform's options the work-tree hooks run."""
    agent, _remote, _foreign, markers = world
    (agent / "a.txt").write_text("x\n")
    _run(["git", "add", "a.txt"], agent)
    _run(["git", "commit", "-q", "-m", "c"], agent)
    assert {"pre-commit", "commit-msg", "post-commit"} <= set(_ran(markers))


def test_a_registered_git_child_runs_no_hook(world):
    agent, _remote, _foreign, markers = world
    (agent / "a.txt").write_text("x\n")
    assert run_registered(["git", "add", "a.txt"], cwd=str(agent)).returncode == 0
    done = run_registered(["git", "commit", "-q", "-m", "c"], cwd=str(agent))
    assert done.returncode == 0, done.stderr
    assert _ran(markers) == []
    # The caller's argv is what results and exceptions report.
    assert done.args == ["git", "commit", "-q", "-m", "c"]


def test_the_auto_sync_cycle_runs_no_hook(world):
    """Stage, commit, fetch, rebase over a foreign push, lease push."""
    agent, remote, foreign, markers = world
    _foreign_commit(foreign, "theirs.txt", "from a person\n")
    (agent / "mine.txt").write_text("from the agent\n")

    result = git_router._run_auto_sync_once(agent)

    assert result["status"] == "success", result
    assert _out(["git", "rev-parse", "main"], remote) == _out(["git", "rev-parse", "HEAD"], agent)
    assert _ran(markers) == []


def test_the_scheduled_pull_runs_no_hook(world):
    agent, _remote, foreign, markers = world
    sha = _foreign_commit(foreign, "theirs.txt", "from a person\n")

    result = git_router._run_pull_once(agent)

    assert result["status"] == "success", result
    assert _out(["git", "rev-parse", "HEAD"], agent) == sha
    assert _ran(markers) == []


def test_reset_to_main_runs_no_hook(world):
    agent, remote, _foreign, markers = world
    (agent / "mine.txt").write_text("x\n")

    result = git_router.reset_to_main_preserve_state_impl(agent, read_allowlist=list)

    assert "error" not in result, result
    assert _out(["git", "rev-parse", "main"], remote) == result["commit_sha"]
    assert _ran(markers) == []


@pytest.fixture
def at_home(world, tmp_path, monkeypatch):
    """The operator endpoints read the fixed agent home; point it at the clone."""
    agent = world[0]
    real_path = Path
    monkeypatch.setattr(git_router, "Path",
                        lambda *a: agent if a == ("/home/developer",) else real_path(*a))
    monkeypatch.setattr(git_router, "LAST_REMOTE_SHA_DIR", tmp_path / "last-remote-sha")
    return world


@pytest.mark.parametrize("strategy", ["normal", "pull_first", "force_push"])
def test_the_sync_button_runs_no_hook(at_home, strategy):
    agent, remote, foreign, markers = at_home
    if strategy == "pull_first":
        _foreign_commit(foreign, "theirs.txt", "from a person\n")
    (agent / "notes.md").write_text("written in a session\n")

    result = asyncio.run(git_router.sync_to_github.__wrapped__(
        git_router.GitSyncRequest(strategy=strategy, message="sync")))

    assert result["success"] is True, result
    assert _out(["git", "rev-parse", "main"], remote) == _out(["git", "rev-parse", "HEAD"], agent)
    assert _ran(markers) == []


@pytest.mark.parametrize("strategy", ["clean", "stash_reapply", "force_reset"])
def test_the_pull_button_runs_no_hook(at_home, strategy):
    agent, _remote, foreign, markers = at_home
    sha = _foreign_commit(foreign, "theirs.txt", "from a person\n")
    # A tracked edit, so the stash paths set it aside and put it back.
    (agent / "README.md").write_text("line one\nedited here\n")

    result = asyncio.run(git_router.pull_from_github.__wrapped__(
        git_router.GitPullRequest(strategy=strategy)))

    assert result["success"] is True, result
    assert _out(["git", "rev-parse", "HEAD"], agent) == sha
    assert _ran(markers) == []


_STARTUP = Path(__file__).resolve().parents[2] / "docker" / "base-image" / "startup.sh"
_GIT_FUNCTION = re.compile(r"^git\(\) \{.*\}$")


def _git_wrapper_in_force_at(marker: str) -> list:
    """The top-level `git` shell function in force where `marker` first
    appears in startup.sh: [] when none is defined there, or it was unset."""
    in_force: list = []
    for line in _STARTUP.read_text().splitlines():
        if marker in line:
            return in_force
        if _GIT_FUNCTION.match(line):
            in_force = [line]
        elif line.strip() == "unset -f git":
            in_force = []
    raise AssertionError(f"{marker!r} not in startup.sh")


def test_the_boot_git_runs_no_hook(world):
    """The clone, fetch, checkout and push startup.sh runs at container start."""
    agent, _remote, _foreign, markers = world
    wrapper = _git_wrapper_in_force_at('if [ -n "${GITHUB_REPO}" ]; then')
    (agent / "a.txt").write_text("x\n")
    script = "\n".join(wrapper + [
        "git add a.txt", "git commit -q -m boot", "git fetch -q origin",
        "git checkout -q -b trinity/a/b", "git push -q -u origin trinity/a/b",
    ])
    _run(["bash", "-ec", script], agent)
    assert _ran(markers) == []


def test_the_agent_starts_with_its_own_git():
    """What the agent runs in a turn keeps the repository's hooks."""
    assert _git_wrapper_in_force_at("python3 /app/agent-server.py &") == []


class _Recorder:
    """Stands in for `subprocess.run` inside the operator endpoints and records
    every git argv. Every `pull` conflicts, so the abort and stash-restore
    branches run too."""

    def __init__(self):
        self.calls = []

    def __call__(self, argv, *args, **kwargs):
        argv = list(argv)
        self.calls.append(argv)
        out = ""
        if "--abbrev-ref" in argv or "symbolic-ref" in argv:
            out = "trinity/agent\n"
        elif "status" in argv:
            out = "M  file.txt\n"
        elif "rev-parse" in argv:
            out = "0" * 40 + "\n"
        elif "rev-list" in argv:
            out = "1\n"
        if "pull" in argv:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="CONFLICT (content): file.txt")
        return subprocess.CompletedProcess(argv, 0, stdout=out, stderr="")


def _hooks_off(argv) -> bool:
    given = {argv[i + 1] for i in range(len(argv) - 1) if argv[i] == "-c"}
    return "core.hooksPath=/dev/null" in given


def test_every_git_call_of_the_operator_endpoints_turns_hooks_off(tmp_path, monkeypatch):
    """Every branch, the conflict and stash-restore ones included."""
    home = tmp_path / "home"
    (home / ".git").mkdir(parents=True)
    real_path = Path
    monkeypatch.setattr(git_router, "Path",
                        lambda *a: home if a == ("/home/developer",) else real_path(*a))
    monkeypatch.setattr(git_router, "LAST_REMOTE_SHA_DIR", tmp_path / "last-remote-sha")
    rec = _Recorder()
    monkeypatch.setattr(git_router.subprocess, "run", rec)
    # What goes through `run_registered` is covered at that seam (tested above).
    monkeypatch.setattr(git_router, "run_registered",
                        lambda argv, **kw: rec(["git", *GIT_NO_HOOKS, *argv[1:]]))
    # So does all the git of the untracked-file hold (trinity-enterprise#1845),
    # which refuses this stand-in repository before the calls it wraps.
    monkeypatch.setattr(git_router, "recover_held_files", lambda home_dir: None)
    monkeypatch.setattr(git_router, "keep_untracked_files",
                        lambda *a, **kw: contextlib.nullcontext(lambda: []))

    def drive(coro):
        # Only the argv the endpoint built matters, not how the stand-in ends it.
        with contextlib.suppress(Exception):
            asyncio.run(coro)

    for strategy in ("clean", "stash_reapply", "force_reset"):
        drive(git_router.pull_from_github.__wrapped__(git_router.GitPullRequest(strategy=strategy)))
    for strategy in ("normal", "pull_first", "force_push"):
        drive(git_router.sync_to_github.__wrapped__(git_router.GitSyncRequest(strategy=strategy, message="m")))
    git_router.reset_to_main_preserve_state_impl(home, read_allowlist=list)

    git_calls = [argv for argv in rec.calls if argv and argv[0] == "git"]
    verbs = {next(a for a in argv[1:] if not a.startswith("-") and "=" not in a) for argv in git_calls}
    assert {"fetch", "pull", "stash", "add", "commit", "push", "reset", "rebase"} <= verbs, verbs
    assert [argv for argv in git_calls if not _hooks_off(argv)] == []
