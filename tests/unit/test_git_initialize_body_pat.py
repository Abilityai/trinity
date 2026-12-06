"""`POST /{agent}/git/initialize` accepts the agent's own token in the body.

A per-agent token (`PUT /{agent}/github-pat`) can only be stored once the
agent has a git config row, and `git/initialize` - the call that creates that
row - needed a token that was already configured: the per-agent one (which
cannot exist yet) or the platform-wide one. Binding an agent to a repository
only its own token can reach therefore meant setting a platform-wide token for
the duration of the call, which every other tokenless agent could then use.

`GitInitializeRequest.github_pat` closes that loop: the token in the body is
validated exactly as `PUT .../github-pat` validates it, is the token the
repository check and the container's git initialisation use, and is stored as
the agent's per-agent token on the row the call reserves - so it is rolled back
with that row when the initialisation fails.
"""
from __future__ import annotations

import asyncio
import importlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

PAT = "planted-agent-pat-0123456789"


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _request():
    req = MagicMock()
    req.client.host = "127.0.0.1"
    req.scope = {"path": "/test"}
    req.state.request_id = None
    return req


def _user():
    return SimpleNamespace(id=1, username="owner", email="owner@example.com",
                           role="creator", agent_name=None, connector_agent=None,
                           mcp_scope=None)


@pytest.fixture
def init(monkeypatch):
    """The real handler with docker, GitHub, git_service and db stubbed.
    Returns (mod, calls, github)."""
    import routers.git as mod
    docker_mod = importlib.import_module("services.docker_service")
    gh_mod = importlib.import_module("services.github_service")
    models = importlib.import_module("models")

    container = MagicMock()
    container.status = "running"
    monkeypatch.setattr(docker_mod, "get_agent_container", lambda name: container)
    # Nothing configured anywhere: no per-agent token, no platform token.
    monkeypatch.setattr(mod, "get_github_pat_for_agent", lambda name: "")

    calls = SimpleNamespace(order=[], stored=None, init_pat=None, deleted=0)
    github = SimpleNamespace(valid=True, seen=[])

    class FakeGitHub:
        def __init__(self, pat):
            github.seen.append(pat)

        async def validate_token(self):
            return github.valid, "agent-bot"

        async def check_repo_exists(self, owner, name):
            return SimpleNamespace(exists=True)

    monkeypatch.setattr(gh_mod, "GitHubService", FakeGitHub)

    gs = mod.git_service
    monkeypatch.setattr(gs, "get_agent_git_config", lambda name: None)

    async def reserve(agent_name, github_repo):
        calls.order.append("reserve")
        return "abc123", "trinity/agent-a/abc123"

    async def initialize(agent_name, github_repo, github_pat, create_working_branch, working_branch):
        calls.order.append("init")
        calls.init_pat = github_pat
        return SimpleNamespace(success=True, error=None, working_branch=working_branch)

    monkeypatch.setattr(gs, "reserve_and_generate_instance_id", reserve)
    monkeypatch.setattr(gs, "initialize_git_in_container", initialize)

    def store(agent_name, pat):
        calls.order.append("store")
        calls.stored = (agent_name, pat)
        return True

    def delete(agent_name):
        calls.deleted += 1

    monkeypatch.setattr(mod.db, "set_agent_github_pat", store)
    monkeypatch.setattr(mod.db, "delete_git_config", delete)
    monkeypatch.setattr(mod.platform_audit_service, "log", AsyncMock())
    return mod, models, calls, github


def _body(models, **kw):
    return models.GitInitializeRequest(repo_owner="acme", repo_name="repo",
                                       create_repo=False, **kw)


def test_body_token_initialises_without_any_configured_token(init):
    mod, models, calls, github = init

    result = _run(mod.initialize_github_sync(
        "agent-a", _body(models, github_pat=PAT), _request(), current_user=_user()))

    assert result["success"] is True
    assert calls.init_pat == PAT, "the container is initialised with the body token"
    assert calls.stored == ("agent-a", PAT), "and it becomes the per-agent token"
    assert calls.order == ["reserve", "store", "init"], \
        "stored on the reserved row, before the container is touched"
    assert github.seen and set(github.seen) == {PAT}
    assert PAT not in repr(result)


def test_without_a_body_token_the_old_400_stands(init):
    mod, models, calls, _ = init

    with pytest.raises(HTTPException) as exc:
        _run(mod.initialize_github_sync(
            "agent-a", _body(models), _request(), current_user=_user()))

    assert exc.value.status_code == 400
    assert "github_pat" in exc.value.detail, "the error names the new way to supply one"
    assert calls.order == []


def test_a_rejected_body_token_is_400_and_reserves_nothing(init):
    mod, models, calls, github = init
    github.valid = False

    with pytest.raises(HTTPException) as exc:
        _run(mod.initialize_github_sync(
            "agent-a", _body(models, github_pat=PAT), _request(), current_user=_user()))

    assert exc.value.status_code == 400
    assert PAT not in str(exc.value.detail)
    assert calls.order == [] and calls.stored is None


def test_a_failed_initialisation_rolls_the_stored_token_back(init, monkeypatch):
    mod, models, calls, _ = init

    async def failing(agent_name, github_repo, github_pat, create_working_branch, working_branch):
        calls.order.append("init")
        return SimpleNamespace(success=False, error="push rejected", working_branch=None)

    monkeypatch.setattr(mod.git_service, "initialize_git_in_container", failing)

    with pytest.raises(HTTPException):
        _run(mod.initialize_github_sync(
            "agent-a", _body(models, github_pat=PAT), _request(), current_user=_user()))

    assert calls.order == ["reserve", "store", "init"]
    assert calls.deleted == 1, "the row - and the token stored on it - is removed"


def test_the_body_token_is_a_secret_and_header_safe():
    models = importlib.import_module("models")

    body = _body(models, github_pat=f"  {PAT}  ")
    assert body.github_pat.get_secret_value() == PAT
    assert PAT not in repr(body)
    with pytest.raises(ValidationError) as exc:
        _body(models, github_pat="two words")
    assert "not valid in a GitHub token" in str(exc.value)
