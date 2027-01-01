"""The commit the backend makes when Git sync is set up on an agent holds none of
Codex's login files, whatever the ignore rules say
(abilityai/trinity-enterprise#1901).

The real `initialize_git_in_container`: its commands run in a real shell on a
local folder, against a local bare remote (the stand-in container of
`test_ent1770_backend_git_no_hooks.py`).
"""
import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))  # the sibling below

from test_ent1770_backend_git_no_hooks import (  # noqa: E402,F401 - `world` is a fixture
    _agent_server, _git, _helper_ok, _home_dir, gs, world,
)

LOGINS = gs.personal_files._CODEX_LOGIN_FILES
AUTHORED = {".codex/config.toml", ".codex/prompts/p.md", "work.md"}
BRANCH = "trinity/a1/abc123"
LIVE = "live copy\n"


def _write(root, rel, text):
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text)


def _agent_files(world, folder_rules):  # noqa: F811
    for rel in LOGINS:
        _write(world.home, rel, LIVE)
    for rel in AUTHORED:
        _write(world.home, rel, "authored\n")
    if folder_rules:
        _write(world.home, ".codex/.gitignore", folder_rules)


def _remote_has(world, tmp_path, files):  # noqa: F811
    """A repository with history on `main`."""
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(["init", "-q", "-b", "main"], seed, world.env)
    for rel, text in files.items():
        _write(seed, rel, text)
    _git(["add", "-f", "."], seed, world.env)
    _git(["commit", "-q", "-m", "theirs"], seed, world.env)
    _git(["push", "-q", str(world.remotes / "acme/agent.git"), "main"], seed, world.env)


def _set_up(world, run=None):  # noqa: F811
    run = run or world.exec
    patches = [patch.object(mod, "execute_command_in_container", run)
               for mod in (gs.gitignore, gs.token_scrub, gs.remotes, gs.provisioning, gs.sync)]
    patches += [
        patch.object(gs.provisioning, "agent_httpx_client", _agent_server()),
        patch.object(gs.token_scrub, "scrub_git_remote_tokens", _helper_ok),
        patch.object(gs.gitignore, "_detect_git_dir", _home_dir),
    ]
    for p in patches:
        p.start()
    try:
        return asyncio.run(gs.initialize_git_in_container(
            "a1", "acme/agent", "tok", create_working_branch=False, working_branch=BRANCH))
    finally:
        for p in patches:
            p.stop()


def _takes_logins_out(command):
    return isinstance(command, str) and gs.personal_files._KEEP_LOGIN_FILES_OUT in command


def _pushed(world, branch):  # noqa: F811
    return set(_git(["ls-tree", "-r", "--name-only", branch],
                    world.remotes / "acme/agent.git", world.env).splitlines())


@pytest.mark.parametrize("history", [None, {"README.md": "x\n"}, dict.fromkeys(LOGINS, "theirs\n")],
                         ids=["empty", "with history", "holds a login"])
@pytest.mark.parametrize("folder_rules", [None, "!auth.json\n!.credentials.json\n"],
                         ids=["managed rules", "allowed in the folder"])
def test_the_first_commit_holds_no_login_file(world, tmp_path, folder_rules, history):  # noqa: F811
    world.bare("acme/agent")
    if history:
        _remote_has(world, tmp_path, history)
    _agent_files(world, folder_rules)

    result = _set_up(world)

    assert result.success, result
    for branch in ("main", BRANCH):
        assert not _pushed(world, branch) & set(LOGINS), branch
        assert AUTHORED <= _pushed(world, branch)
    for rel in LOGINS:
        assert (world.home / rel).read_text() == LIVE


def test_a_file_marked_skip_worktree(world):  # noqa: F811
    """The home is a repository that tracks them. `git rm` passes over a marked
    file unless told otherwise."""
    world.repo({"README.md": "x\n", **dict.fromkeys(LOGINS, LIVE)})
    _git(["-c", "core.hooksPath=/dev/null", "update-index", "--skip-worktree", *LOGINS], world.home, world.env)
    world.bare("acme/agent")
    _agent_files(world, None)

    result = _set_up(world)

    assert result.success, result
    assert not _pushed(world, "main") & set(LOGINS)
    assert all((world.home / rel).read_text() == LIVE for rel in LOGINS)


def test_a_folder_of_that_name_does_not_stop_the_set_up(world):  # noqa: F811
    world.bare("acme/agent")
    _write(world.home, "work.md", "x\n")
    _write(world.home, f"{LOGINS[0]}/notes.md", "x\n")
    _write(world.home, ".codex/.gitignore", "!auth.json\n")

    result = _set_up(world)

    assert result.success, result
    pushed = _pushed(world, "main")
    assert "work.md" in pushed and not [p for p in pushed if p.startswith(LOGINS[0])]


def test_taking_them_out_runs_no_repository_hook(world):  # noqa: F811
    """The command turns hooks off itself: here it runs without the environment
    the set-up passes to each step, in a repository whose hooks are live."""
    world.repo({"README.md": "x\n"})
    world.bare("acme/agent")
    _agent_files(world, "!auth.json\n!.credentials.json\n")
    ran = []

    async def without_the_environment(container_name, command, timeout=60, **kwargs):
        if _takes_logins_out(command):
            ran.append(command)
            kwargs.pop("environment", None)
        return await world.exec(container_name, command, timeout, **kwargs)

    result = _set_up(world, without_the_environment)
    assert result.success, result
    assert len(ran) == 1 and world.ran() == []
    assert not _pushed(world, "main") & set(LOGINS)


def test_a_login_written_while_git_sync_is_set_up(world):  # noqa: F811
    """Each step is a call of its own, so the file can change after it was
    staged. `git rm` refuses such a file unless forced."""
    world.bare("acme/agent")
    _agent_files(world, "!auth.json\n!.credentials.json\n")

    async def changed_after_staging(container_name, command, timeout=60, **kwargs):
        if _takes_logins_out(command):
            for rel in LOGINS:
                _write(world.home, rel, "a newer login\n")
        return await world.exec(container_name, command, timeout, **kwargs)

    result = _set_up(world, changed_after_staging)
    assert result.success, result
    assert not _pushed(world, "main") & set(LOGINS)
    for rel in LOGINS:
        assert (world.home / rel).read_text() == "a newer login\n"


@pytest.mark.parametrize("history", [None, {"README.md": "x\n"}], ids=["empty", "with history"])
def test_a_file_that_cannot_be_taken_out_stops_the_set_up(world, tmp_path, history):  # noqa: F811
    world.bare("acme/agent")
    if history:
        _remote_has(world, tmp_path, history)
    _agent_files(world, "!auth.json\n!.credentials.json\n")

    async def git_is_locked(container_name, command, timeout=60, **kwargs):
        lock = world.home / ".git/index.lock"
        taking_out = _takes_logins_out(command)
        if taking_out:
            lock.touch()
        done = await world.exec(container_name, command, timeout, **kwargs)
        if taking_out:
            lock.unlink()
        return done
    result = _set_up(world, git_is_locked)

    assert not result.success
    branches = _git(["branch", "--list"], world.remotes / "acme/agent.git", world.env).split()
    assert BRANCH not in branches
    if history:
        assert _pushed(world, "main") == {"README.md"}
    else:
        assert "main" not in branches
