"""
Git the backend runs inside an agent runs no hook (abilityai/trinity-enterprise#1770).

The backend runs git in the agent container on the agent's behalf: enabling
GitHub sync (init, first commit, push, working branch), binding the agent to a
repository of the owner's (a push), untracking or freezing ignored files on Push
and at start, untracking injected skills, and reading a script playbook's commit. A
repository can point `core.hooksPath` into its work tree; none of these runs a
hook now.

Each command runs for real: the stand-in for `execute_command_in_container`
splits it the way the Docker client does and runs it on a local repository
whose `core.hooksPath` names a work-tree folder holding every hook git knows.
The container's own environment names that folder too (`GIT_CONFIG_PARAMETERS`,
which outranks git's config files and `GIT_CONFIG_COUNT`), so the setting each
call carries has to win over what the call inherits. Each hook writes a marker;
no marker may appear. The first test shows the fixture's hooks are live.

Related flow: docs/memory/feature-flows/github-sync.md
"""
import asyncio
import os
import shlex
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "src/backend"))

import services.git_service as gs  # noqa: E402
from services import script_playbook_service as sps  # noqa: E402

_HOOKS = (
    "applypatch-msg", "pre-applypatch", "post-applypatch", "pre-commit",
    "pre-merge-commit", "prepare-commit-msg", "commit-msg", "post-commit",
    "pre-rebase", "post-checkout", "post-merge", "pre-push", "pre-auto-gc",
    "post-rewrite", "reference-transaction", "post-index-change",
)
_AGENT_HOME = "/home/developer"


def _git(args, cwd, env=None):
    return subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, text=True,
                          timeout=30, check=True, env=env).stdout


class _World:
    """A local stand-in for one agent container: `home` is its /home/developer
    (a git repository whose hooks live in the work tree) and `remotes` the
    git host its remote URLs resolve to."""

    def __init__(self, tmp: Path):
        self.home = tmp / "home"
        self.remotes = tmp / "remotes"
        self.markers = tmp / "markers"
        for d in (self.home, self.remotes, self.markers):
            d.mkdir()
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        # The container's environment, under each exec's own (Docker merges
        # the two the same way): it names the hooks folder.
        self.container_env = {"GIT_CONFIG_PARAMETERS": "'core.hooksPath'='.hooks'"}
        self.calls: list = []

    def bare(self, repo: str) -> Path:
        path = self.remotes / f"{repo}.git"
        path.parent.mkdir(parents=True, exist_ok=True)
        _git(["init", "-q", "--bare", "-b", "main", str(path)], self.remotes, self.env)
        return path

    def repo(self, files: dict, *, origin: str | None = None) -> None:
        """A repository at `home` with `files` committed, then the hooks."""
        _git(["init", "-q", "-b", "main"], self.home, self.env)
        for rel, text in files.items():
            (self.home / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.home / rel).write_text(text)
        _git(["add", "-f", *files], self.home, self.env)
        _git(["commit", "-q", "-m", "initial"], self.home, self.env)
        if origin:
            _git(["remote", "add", "origin", str(self.remotes / f"{origin}.git")], self.home, self.env)
        self.hooks()

    def hooks(self) -> None:
        folder = self.home / ".hooks"
        folder.mkdir(exist_ok=True)
        for name in _HOOKS:
            (folder / name).write_text(f'#!/bin/sh\necho ran >> "{self.markers}/{name}"\nexit 0\n')
            (folder / name).chmod(0o755)
        _git(["config", "core.hooksPath", ".hooks"], self.home, self.env)

    def ran(self) -> list:
        return sorted(p.name for p in self.markers.iterdir())

    async def exec(self, container_name, command, timeout=60, *, environment=None, user="developer"):
        """`execute_command_in_container`, run here: split as the Docker
        client splits a string command, the agent home mapped to `home`."""
        argv = shlex.split(command) if isinstance(command, str) else list(command)
        argv = [a.replace(_AGENT_HOME, str(self.home)) for a in argv]
        self.calls.append((argv, environment))
        done = await asyncio.to_thread(
            subprocess.run, argv, cwd=str(self.home), capture_output=True, text=True,
            timeout=timeout, env={**self.env, **self.container_env, **(environment or {})}, check=False)
        return {"exit_code": done.returncode, "output": done.stdout + done.stderr, "timed_out": False}


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = _World(tmp_path)
    monkeypatch.setenv("TRINITY_GIT_BASE_URL", f"file://{w.remotes}")
    return w


def test_the_fixture_hooks_run_for_a_plain_commit(world):
    """Control: without the platform's options the work-tree hooks run."""
    world.repo({"README.md": "x\n"})
    (world.home / "a.txt").write_text("a\n")
    _git(["add", "a.txt"], world.home, world.env)
    _git(["commit", "-q", "-m", "c"], world.home, world.env)
    assert {"pre-commit", "commit-msg", "post-commit", "post-index-change"} <= set(world.ran())


def _agent_server():
    class _Response:
        status_code = 200

        @staticmethod
        def json():
            return {"git_enabled": True}

    class _Client:
        async def get(self, url):
            return _Response()

    @asynccontextmanager
    async def _ctx(agent_name, timeout=None):
        yield _Client()

    return _ctx


async def _helper_ok(*args, **kwargs):
    return {"helper_ok": True}


async def _home_dir(container_name):
    return _AGENT_HOME


def test_enabling_github_sync_runs_no_hook(world):
    """Init, the first commit, the push and the working branch."""
    world.repo({"README.md": "x\n"})
    world.bare("acme/agent")
    patches = [patch.object(mod, "execute_command_in_container", world.exec)
               for mod in (gs.gitignore, gs.token_scrub, gs.remotes, gs.provisioning, gs.sync)]
    patches += [
        patch.object(gs.provisioning, "agent_httpx_client", _agent_server()),
        patch.object(gs.token_scrub, "scrub_git_remote_tokens", _helper_ok),
        patch.object(gs.gitignore, "_detect_git_dir", _home_dir),
    ]
    for p in patches:
        p.start()
    try:
        result = asyncio.run(gs.initialize_git_in_container(
            "a1", "acme/agent", "tok", create_working_branch=False, working_branch="trinity/a1/abc123"))
    finally:
        for p in patches:
            p.stop()

    assert result.success, result
    pushed = _git(["branch", "--list"], world.remotes / "acme/agent.git", world.env)
    assert "main" in pushed and "trinity/a1/abc123" in pushed
    assert world.ran() == []


def test_binding_to_the_owners_repository_pushes_without_a_hook(world):
    """The bind push runs as root in the container."""
    world.repo({"README.md": "x\n"}, origin="acme/template")
    world.bare("acme/template")
    world.bare("me/mine")
    with patch.object(gs.remotes, "execute_command_in_container", world.exec), \
            patch.object(gs.gitignore, "_detect_git_dir", _home_dir):
        result = asyncio.run(gs.rebind_origin_and_push("a1", "me/mine", "tok", "acme/template", "main"))

    assert _git(["rev-parse", "main"], world.remotes / "me/mine.git", world.env).strip() == \
        _git(["rev-parse", "HEAD"], world.home, world.env).strip(), result
    assert world.ran() == []


def test_the_push_sweep_untracks_ignored_files_without_a_hook(world):
    world.repo({"README.md": "x\n", "notes.log": "y\n", ".gitignore": "*.log\n"})

    done = asyncio.run(world.exec("agent-a1", gs.gitignore._build_rm_cached_ignored_command(_AGENT_HOME)))

    assert done["exit_code"] == 0, done
    assert "notes.log" not in _git(["ls-files"], world.home, world.env).split()
    assert world.ran() == []


def _sweep(entry):
    return {"push": gs.gitignore._build_rm_cached_ignored_command,
            "start": gs.gitignore_clone._build_untrack_personal_files_command}[entry](_AGENT_HOME)


@pytest.mark.parametrize("entry", ["push", "start"])
def test_uploaded_documents_are_frozen_then_untracked_without_a_hook(world, monkeypatch, entry):
    """trinity-enterprise#1845: on an image without the untracked-file guard the
    sweeps set Git's skip-worktree flag on such a file; on one with it they clear
    the flag and untrack the file. Each step writes the index."""
    doc = "inbox/a/doc.txt"
    world.repo({"README.md": "x\n", doc: "y\n", ".gitignore": "/inbox/*/**\n"})

    monkeypatch.setattr(gs.gitignore, "_SETTINGS_GUARD_PROBE_PATH", str(world.home / "no-such-image"))
    done = asyncio.run(world.exec("agent-a1", _sweep(entry)))
    assert done["exit_code"] == 0, done
    assert f"S {doc}" in _git(["ls-files", "-t"], world.home, world.env).splitlines()
    assert world.ran() == []

    monkeypatch.setattr(gs.gitignore, "_SETTINGS_GUARD_PROBE_PATH",
                        str(_ROOT / "docker/base-image/agent_server/routers/git.py"))
    done = asyncio.run(world.exec("agent-a1", _sweep(entry)))
    assert done["exit_code"] == 0, done
    assert doc not in _git(["ls-files"], world.home, world.env).split()
    assert world.ran() == []


def test_injected_skills_are_untracked_without_a_hook(world):
    from services.skill_service import SkillService

    world.repo({"README.md": "x\n", ".claude/skills/demo/SKILL.md": "# demo\n"})
    with patch("services.docker_service.execute_command_in_container", world.exec):
        out = asyncio.run(SkillService()._finalize_injected_dirs("a1", ["demo"], []))

    assert out and out["untracked"] is True, out
    assert ".claude/skills/demo/SKILL.md" not in _git(["ls-files"], world.home, world.env).split()
    assert world.ran() == []


def test_a_script_playbook_reads_its_commit_without_a_hook(world):
    world.repo({"README.md": "x\n", ".claude/skills/demo/run.sh": "echo\n"})
    # A tracked file whose stat changed: `git status` refreshes and writes the index.
    stamp = (world.home / "README.md").stat().st_mtime + 5
    os.utime(world.home / "README.md", (stamp, stamp))
    call = sps.ScriptCall(name="demo", script="run.sh", path=f"{_AGENT_HOME}/.claude/skills/demo/run.sh",
                          argv=("run.sh",))
    with patch.object(sps.docker_service, "execute_command_in_container", world.exec):
        out = asyncio.run(sps._record_commit("agent-a1", call))

    assert out["commit"] and out["dirty"] is False, out
    assert world.ran() == []
