"""A workspace whose remote was re-pointed keeps pulling (stale `origin/main`).

An agent cloned from one remote and later re-pointed at another (`git remote
set-url origin <new>`) keeps the remote-tracking refs the first remote gave it:
`refs/remotes/origin/main` (and `origin/HEAD` pointing at it) survive a plain
`git fetch origin`, because nothing prunes them. When the new remote has no
`main` - it carries only the agent's working branch `trinity/<agent>/<id>` -
the pull paths still read the stale ref as "main exists":

  - the pull cycle (`_run_pull_once`) fetched `origin <branch> main`, the
    remote answered `couldn't find remote ref main`, and every cycle recorded
    a failure;
  - the manual Pull (`pull_from_github`) compared HEAD against the stale
    `origin/main`, reported "up to date" and never brought in the commits on
    the agent's own branch;
  - `git status` reported `pull_branch: main`.

A source-mode agent tracks its source branch directly (`GIT_SOURCE_MODE` /
`GIT_SOURCE_BRANCH`), so for it the checked-out branch is the pull target even
when it is named `trinity/*` and some `origin/main` exists.

Real repos: an "old" bare origin with `main`, a "new" bare origin holding only
the working branch, the agent re-pointed from old to new, and a "human" clone
of the new origin that pushes to the working branch underneath the agent.
"""
from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest
from fastapi import HTTPException

# `agent_server` is the real base-image package, installed by
# tests/unit/conftest.py::_preload_real_agent_server.
from agent_server.routers import git as git_router

BRANCH = "trinity/agent/abc123"


def _git(repo, *args, check=True):
    return subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                          text=True, timeout=20, check=check)


def _out(repo, *args):
    return _git(repo, *args).stdout.strip()


def _identity(repo):
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "commit.gpgsign", "false")


def _has_ref(repo, ref):
    return _git(repo, "rev-parse", "--verify", "-q", ref, check=False).returncode == 0


@pytest.fixture
def repointed(tmp_path, monkeypatch):
    """(agent, human). The agent sits on BRANCH, its origin re-pointed to a
    remote that has no `main`, with the old remote's `origin/main` and
    `origin/HEAD` still in its refs."""
    old, new = tmp_path / "old.git", tmp_path / "new.git"
    agent, human = tmp_path / "agent", tmp_path / "human"
    for bare in (old, new):
        bare.mkdir()
        _git(bare, "init", "-q", "--bare", "-b", "main")

    seed = tmp_path / "seed"
    _git(tmp_path, "clone", "-q", str(old), str(seed))
    _identity(seed)
    (seed / "role.md").write_text("role v1\n")
    (seed / ".gitignore").write_text(".trinity/\n")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "init")
    _git(seed, "push", "-q", "origin", "HEAD:main")

    # Cloned from the old remote: origin/main and origin/HEAD -> origin/main.
    _git(tmp_path, "clone", "-q", str(old), str(agent))
    _identity(agent)
    (agent / ".trinity").mkdir()
    _git(agent, "checkout", "-q", "-b", BRANCH)

    # Re-pointed: the new remote only ever receives the working branch.
    _git(agent, "remote", "set-url", "origin", str(new))
    _git(agent, "push", "-q", "-u", "origin", BRANCH)
    _git(agent, "fetch", "-q", "origin")  # a plain fetch prunes nothing
    assert _has_ref(agent, "refs/remotes/origin/main"), \
        "precondition: the old remote's origin/main survived the re-point"
    assert _git(new, "rev-parse", "--verify", "-q", "refs/heads/main",
                check=False).returncode != 0, "precondition: the new remote has no main"

    _git(tmp_path, "clone", "-q", "-b", BRANCH, str(new), str(human))
    _identity(human)

    monkeypatch.setattr(git_router, "_executions_in_flight", lambda: 0)
    monkeypatch.setattr(git_router, "LAST_REMOTE_SHA_DIR", tmp_path / "last-remote-sha")
    monkeypatch.delenv("GIT_SOURCE_MODE", raising=False)
    monkeypatch.delenv("GIT_SOURCE_BRANCH", raising=False)
    real_path = Path
    monkeypatch.setattr(
        git_router, "Path",
        lambda *a: real_path(agent) if a == ("/home/developer",) else real_path(*a))
    return agent, human


def _human_push(human, name, content):
    (human / name).write_text(content)
    _git(human, "add", name)
    _git(human, "commit", "-q", "-m", f"human: {name}")
    _git(human, "push", "-q", "origin", f"HEAD:{BRANCH}")
    return _out(human, "rev-parse", "HEAD")


class TestPullCycleAfterRepoint:
    def test_cycle_succeeds_and_brings_in_the_working_branch(self, repointed):
        agent, human = repointed
        sha = _human_push(human, "notes.md", "pushed to the working branch\n")

        result = git_router._run_pull_once(agent)

        assert result["status"] == "success", result
        assert _out(agent, "rev-parse", "HEAD") == sha
        assert (agent / "notes.md").read_text() == "pushed to the working branch\n"
        assert git_router._read_sync_state_file(agent)["last_pull_status"] == "success"

    def test_the_stale_source_ref_is_dropped(self, repointed):
        agent, _ = repointed

        git_router._run_pull_once(agent)

        assert not _has_ref(agent, "refs/remotes/origin/main")
        # The next cycle no longer asks the remote for main at all.
        assert git_router._get_pull_branch(BRANCH, agent) == BRANCH
        assert git_router._run_pull_once(agent)["status"] == "success"

    def test_source_mode_agent_on_a_trinity_branch_pulls_its_own_branch(
            self, repointed, monkeypatch):
        agent, human = repointed
        monkeypatch.setenv("GIT_SOURCE_MODE", "true")
        monkeypatch.setenv("GIT_SOURCE_BRANCH", BRANCH)
        sha = _human_push(human, "notes.md", "source-mode update\n")

        result = git_router._run_pull_once(agent)

        assert result["status"] == "success", result
        assert _out(agent, "rev-parse", "HEAD") == sha


class TestPullTarget:
    def test_source_mode_targets_the_checked_out_branch_even_with_origin_main(
            self, repointed, monkeypatch):
        agent, _ = repointed
        monkeypatch.setenv("GIT_SOURCE_MODE", "true")
        monkeypatch.setenv("GIT_SOURCE_BRANCH", BRANCH)
        assert _has_ref(agent, "refs/remotes/origin/main")

        assert git_router._get_pull_branch(BRANCH, agent) == BRANCH

    def test_working_mode_with_a_real_main_still_targets_main(self, tmp_path):
        """Unchanged behaviour: a working branch merges in origin's main."""
        origin, agent = tmp_path / "o.git", tmp_path / "a"
        origin.mkdir()
        _git(origin, "init", "-q", "--bare", "-b", "main")
        _git(tmp_path, "clone", "-q", str(origin), str(agent))
        _identity(agent)
        (agent / "f").write_text("x\n")
        _git(agent, "add", "-A")
        _git(agent, "commit", "-q", "-m", "init")
        _git(agent, "push", "-q", "origin", "HEAD:main")
        _git(agent, "checkout", "-q", "-b", BRANCH)

        assert git_router._get_pull_branch(BRANCH, agent) == "main"

    def test_status_prunes_and_reports_the_working_branch(self, repointed):
        agent, _ = repointed

        status = git_router._compute_git_status(agent)

        assert status["pull_branch"] == BRANCH
        assert not _has_ref(agent, "refs/remotes/origin/main")


class TestManualPullAfterRepoint:
    def test_clean_pull_brings_in_the_working_branch(self, repointed):
        agent, human = repointed
        sha = _human_push(human, "notes.md", "pushed to the working branch\n")

        result = asyncio.run(
            git_router.pull_from_github(git_router.GitPullRequest(strategy="clean")))

        assert result["success"] is True, result
        assert _out(agent, "rev-parse", "HEAD") == sha
        assert BRANCH in result["message"]


    @pytest.mark.parametrize("strategy", ("clean", "stash_reapply", "force_reset"))
    def test_no_remote_branch_to_pull_is_a_clear_error_and_nothing_moves(
            self, repointed, strategy):
        """The working branch was never pushed to the new remote and it has no
        main: every strategy names the missing branch instead of failing inside
        git (force_reset) or answering "up to date" (clean)."""
        agent, _ = repointed
        _git(agent, "checkout", "-q", "-b", "trinity/agent/unpushed")
        before = _out(agent, "rev-parse", "HEAD")

        with pytest.raises(HTTPException) as exc:
            asyncio.run(git_router.pull_from_github(
                git_router.GitPullRequest(strategy=strategy)))

        assert exc.value.status_code == 400
        assert "trinity/agent/unpushed" in exc.value.detail
        assert "no branch" in exc.value.detail
        assert _out(agent, "rev-parse", "HEAD") == before


class TestBackendProxyDoesNotReadItAsAConflict:
    """The backend proxy turns every agent 409 into a conflict (X-Conflict-Type
    defaults to "unknown") and the UI opens the merge-conflict modal on
    409 + conflict type. "origin has no branch" is not a conflict: drive the
    proxy and the backend route with the agent's real response."""

    @pytest.mark.parametrize("strategy", ("clean", "stash_reapply", "force_reset"))
    def test_missing_remote_branch_reaches_the_ui_as_a_plain_error(
            self, repointed, strategy, monkeypatch):
        import json
        from types import SimpleNamespace
        from contextlib import asynccontextmanager

        from services.git_service import sync as backend_sync
        import routers.git as backend_git

        agent, _ = repointed
        _git(agent, "checkout", "-q", "-b", "trinity/agent/unpushed")

        # The agent's real answer, as the HTTP layer would send it.
        with pytest.raises(HTTPException) as exc:
            asyncio.run(git_router.pull_from_github(
                git_router.GitPullRequest(strategy=strategy)))
        agent_status = exc.value.status_code
        agent_headers = exc.value.headers or {}
        agent_body = {"detail": exc.value.detail}

        class _Reply:
            status_code = agent_status
            headers = agent_headers

            def json(self):
                return json.loads(json.dumps(agent_body))

        class _Client:
            async def post(self, url, json=None):
                return _Reply()

        @asynccontextmanager
        async def _factory(_name, timeout=10.0):
            yield _Client()

        monkeypatch.setattr(backend_sync, "agent_httpx_client", _factory)
        monkeypatch.setattr(backend_sync, "get_agent_container",
                            lambda name: SimpleNamespace(status="running"))

        result = asyncio.run(backend_sync.pull_from_github("acme", strategy))
        assert result["success"] is False
        assert not result.get("conflict_type"), result
        assert "no branch" in result["message"]

        # The backend route: no conflict type => 400 without X-Conflict-Type.
        async def _noop(*a, **k):
            return None

        async def _fake_pull(name, strategy="clean"):
            return result

        monkeypatch.setattr(backend_git, "_audit_git", _noop)
        monkeypatch.setattr(backend_git, "assert_agent_owner", lambda *a, **k: None)
        monkeypatch.setattr(backend_git.git_service, "pull_from_github", _fake_pull)
        monkeypatch.setattr("services.docker_service.get_agent_container",
                            lambda name: SimpleNamespace(status="running"))

        with pytest.raises(HTTPException) as route_exc:
            asyncio.run(backend_git.pull_from_github(
                "acme", SimpleNamespace(), backend_git.GitPullRequest(strategy=strategy),
                SimpleNamespace(username="admin")))
        assert route_exc.value.status_code == 400
        assert not (route_exc.value.headers or {}).get("X-Conflict-Type")
        assert "no branch" in route_exc.value.detail
