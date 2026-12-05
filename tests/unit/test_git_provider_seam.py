"""The git provider seam, GitHub only (requirements/github.md §11.22).

The refactor must change nothing on a GitHub install: the settings leaf
answers what the scattered `os.getenv` reads answered, the factory returns
the GitHub adapter, and the adapter makes exactly the `GitHubService` calls
the router used to make itself (looked up on its module, so every existing
`patch("services.github_service.GitHubService")` still reaches it). The
#2107 write probe moved module but keeps its package-level names.
"""
from __future__ import annotations

import asyncio

import pytest

from utils import git_host_settings as ghs
from services import git_providers

_ENV = ("TRINITY_GIT_BASE_URL", "TRINITY_GIT_API_BASE")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


class TestSettingsLeaf:
    def test_unset_is_github(self):
        assert ghs.provider() == "github"
        assert ghs.platform_base_url() == "https://github.com"
        assert ghs.platform_api_base() == "https://api.github.com"
        assert ghs.template_base_url() == "https://github.com"
        assert ghs.repo_url("o/r") == "https://github.com/o/r.git"

    def test_self_hosted_base_and_api_are_honoured(self, monkeypatch):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "http://gitea:3000/")
        monkeypatch.setenv("TRINITY_GIT_API_BASE", "http://gitea:3000/api/v1")
        assert ghs.platform_base_url() == "http://gitea:3000"
        assert ghs.platform_api_base() == "http://gitea:3000/api/v1"
        assert ghs.repo_url("o/r") == "http://gitea:3000/o/r.git"

    def test_empty_value_reads_as_unset(self, monkeypatch):
        """compose's `${X:-}` sets the variable to "", which a bare
        `os.getenv(name, default)` returns as-is."""
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "")
        assert ghs.platform_base_url() == "https://github.com"

    def test_host_of_keeps_the_port(self):
        assert ghs.host_of("http://gitea:3000") == "gitea:3000"


class TestFactory:
    def test_every_entry_point_is_the_github_adapter(self):
        for p in (git_providers.get_provider("t"),
                  git_providers.get_provider_for_base("t", "https://github.com"),
                  git_providers.get_provider_for_agent("t", "a")):
            assert isinstance(p, git_providers.GitHubProvider)

    def test_provider_error_is_a_github_error_for_existing_handlers(self):
        from services.github_service import GitHubError
        assert issubclass(git_providers.GitProviderError, GitHubError)

    def test_github_adapter_makes_the_same_github_calls(self, monkeypatch):
        from services import github_service

        calls = []

        class FakeGH:
            def __init__(self, pat):
                calls.append(("init", pat))

            async def check_repo_exists(self, owner, name):
                calls.append(("check", owner, name))
                return github_service.GitHubRepoInfo(
                    exists=True, full_name=f"{owner}/{name}", owner=owner, name=name,
                    private=True, default_branch="main",
                )

            async def create_repository(self, owner, name, private=True, description=None):
                calls.append(("create", owner, name, private, description))
                return github_service.GitHubCreateResult(success=True, repo_url="u")

            async def validate_token(self):
                return True, "octocat"

        monkeypatch.setattr(github_service, "GitHubService", FakeGH)
        p = git_providers.get_provider("pat")
        info = asyncio.run(p.check_repo("acme/repo"))
        created = asyncio.run(p.create_repo("acme/repo", private=False, description="x"))
        assert info.exists and info.default_branch == "main" and info.can_push is None
        assert info.web_url is None  # the router keeps its github.com repo_url
        assert created.success and asyncio.run(p.validate_token()) == (True, "octocat")
        assert calls == [
            ("init", "pat"),
            ("check", "acme", "repo"),
            ("create", "acme", "repo", False, "x"),
        ]


def test_write_probe_keeps_its_package_names():
    import services.git_service as gs
    from services.git_service import push_probe

    assert gs.probe_push_access is push_probe.probe_push_access
    assert gs.is_push_denied is push_probe.is_push_denied
    assert not hasattr(gs.provisioning, "probe_push_access")
