"""The UI's git host mark reads a `provider` field (requirements/github.md §11.22).

The agent header, the Git tab and the dashboard tile show the GitLab mark for
an agent whose repository is on the GitLab platform host, and the GitHub mark
otherwise. The backend decides with the one rule the provider seam uses
(`git_host_settings.provider_for_base`), so the mark never disagrees with the
API the agent's git traffic actually goes to.
"""
from __future__ import annotations

import asyncio
import types
from datetime import datetime, timezone

import pytest

import routers.git as git_router
from db_models import AgentGitConfig
from services import git_providers
from utils import git_host_settings

pytestmark = pytest.mark.unit

_ENV = ("TRINITY_GIT_PROVIDER", "TRINITY_GIT_BASE_URL", "TRINITY_GIT_API_BASE")
_GL = "https://gitlab.example.com"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


def _gitlab_platform(monkeypatch):
    monkeypatch.setenv("TRINITY_GIT_PROVIDER", "gitlab")
    monkeypatch.setenv("TRINITY_GIT_BASE_URL", _GL)


def _config(git_base_url=None) -> AgentGitConfig:
    return AgentGitConfig(
        id="c1", agent_name="a1", github_repo="group/sub/tool",
        working_branch="trinity/a1/x", instance_id="x", source_mode=False,
        git_base_url=git_base_url, created_at=datetime.now(timezone.utc),
    )


def _status(monkeypatch, config, live=True):
    async def live_status(_name):
        return {"git_enabled": True, "branch": "main"} if live else None

    monkeypatch.setattr(
        git_router, "git_service",
        types.SimpleNamespace(get_agent_git_config=lambda _n: config, get_git_status=live_status),
    )
    return asyncio.run(git_router.get_git_status("a1", request=None))


# --- the rule ----------------------------------------------------------------

def test_github_platform_is_github_for_every_host():
    assert git_host_settings.agent_provider(None) == "github"
    assert git_host_settings.agent_provider(_GL) == "github"


def test_gitlab_platform_host_is_gitlab(monkeypatch):
    _gitlab_platform(monkeypatch)
    assert git_host_settings.agent_provider(_GL) == "gitlab"
    assert git_host_settings.agent_provider(_GL + "/") == "gitlab"
    assert git_host_settings.provider_for_base(None) == "gitlab"


def test_github_template_agent_on_gitlab_platform_stays_github(monkeypatch):
    """NULL git_base_url is the template host — github.com on a GitLab platform."""
    _gitlab_platform(monkeypatch)
    assert git_host_settings.agent_provider(None) == "github"
    assert git_host_settings.agent_provider("https://github.com") == "github"


def test_provider_seam_uses_the_same_rule(monkeypatch):
    _gitlab_platform(monkeypatch)
    assert git_providers.get_provider_for_base("t", _GL).name == "gitlab"
    assert git_providers.get_provider_for_base("t", "https://github.com").name == "github"


def test_repo_web_url_is_on_the_agent_host(monkeypatch):
    _gitlab_platform(monkeypatch)
    assert git_host_settings.agent_repo_web_url("g/p", _GL) == f"{_GL}/g/p"
    assert git_host_settings.agent_repo_web_url("o/r", None) == "https://github.com/o/r"


# --- GET /git/status ---------------------------------------------------------

def test_status_reports_gitlab_for_a_gitlab_bound_agent(monkeypatch):
    _gitlab_platform(monkeypatch)
    assert _status(monkeypatch, _config(_GL))["provider"] == "gitlab"


def test_status_reports_github_on_a_github_install(monkeypatch):
    assert _status(monkeypatch, _config())["provider"] == "github"


def test_stopped_agent_status_carries_provider(monkeypatch):
    _gitlab_platform(monkeypatch)
    status = _status(monkeypatch, _config(_GL), live=False)
    assert status["agent_running"] is False
    assert status["provider"] == "gitlab"


def test_unbound_agent_reports_the_platform_provider(monkeypatch):
    """Initialize puts the repository on the platform host."""
    _gitlab_platform(monkeypatch)
    status = _status(monkeypatch, None, live=False)
    assert status["git_enabled"] is False
    assert status["provider"] == "gitlab"
