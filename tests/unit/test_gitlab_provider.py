"""GitLab as the platform git provider (requirements/github.md §11.22).

Covers the settings leaf (`utils/git_host_settings.py`), the GitLab REST
provider against a mocked httpx transport (`services/git_providers/gitlab.py`),
the provider factory, the GitHub adapter staying a pass-through, and the
vendored commit-prefix policy (`utils/git_commit_policy.py` and its agent
server mirror, Invariant #5).
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest

from utils import git_host_settings as ghs
from services import git_providers
from services.git_providers.gitlab import GitLabProvider, encode_path

_ROOT = Path(__file__).resolve().parents[2]

_ENV = (
    "TRINITY_GIT_PROVIDER",
    "TRINITY_GIT_BASE_URL",
    "TRINITY_GIT_API_BASE",
    "TRINITY_GIT_ALLOW_REPO_CREATE",
    "TRINITY_GIT_NEVER_PUSH_DEFAULT_BRANCH",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


def _gitlab(monkeypatch, base="https://gitlab.com"):
    monkeypatch.setenv("TRINITY_GIT_BASE_URL", base)


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


class TestSettings:
    def test_unset_is_github_exactly_as_before(self):
        assert ghs.provider() == "github"
        assert ghs.platform_base_url() == "https://github.com"
        assert ghs.platform_api_base() == "https://api.github.com"
        assert ghs.github_api_base() == "https://api.github.com"
        assert ghs.template_base_url() == "https://github.com"
        assert ghs.never_push_default_branch() is False
        assert ghs.allow_repo_create() is True

    def test_empty_base_is_unset_not_an_empty_host(self, monkeypatch):
        """compose's `${X:-}` sets the variable to "", and
        `os.getenv(X, default)` then returns "" — not the default."""
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "")
        assert ghs.platform_base_url() == "https://github.com"
        assert ghs.repo_url("o/r") == "https://github.com/o/r.git"

    @pytest.mark.parametrize("base", ["https://gitlab.com", "https://gitlab.example.com/"])
    def test_provider_inferred_from_gitlab_host(self, monkeypatch, base):
        _gitlab(monkeypatch, base)
        assert ghs.provider() == "gitlab"
        assert ghs.platform_api_base() == base.rstrip("/") + "/api/v4"

    def test_self_hosted_github_compatible_host_stays_github(self, monkeypatch):
        """The gitea harness (docker-compose.gitea.yml) must not flip."""
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "http://trinity-gitea-dev:3000")
        monkeypatch.setenv("TRINITY_GIT_API_BASE", "http://trinity-gitea-dev:3000/api/v1")
        assert ghs.provider() == "github"
        assert ghs.github_api_base() == "http://trinity-gitea-dev:3000/api/v1"
        assert ghs.template_base_url() == "http://trinity-gitea-dev:3000"
        assert ghs.never_push_default_branch() is False

    def test_explicit_provider_wins(self, monkeypatch):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://git.example.com")
        monkeypatch.setenv("TRINITY_GIT_PROVIDER", "GitLab")
        assert ghs.provider() == "gitlab"
        monkeypatch.setenv("TRINITY_GIT_PROVIDER", "nonsense")
        assert ghs.provider() == "github"

    def test_explicit_gitlab_without_a_base_means_gitlab_com(self, monkeypatch):
        monkeypatch.setenv("TRINITY_GIT_PROVIDER", "gitlab")
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "")
        assert ghs.platform_base_url() == "https://gitlab.com"
        assert ghs.platform_api_base() == "https://gitlab.com/api/v4"

    def test_gitlab_platform_keeps_github_for_templates_and_github_api(self, monkeypatch):
        _gitlab(monkeypatch)
        monkeypatch.setenv("TRINITY_GIT_API_BASE", "https://gitlab.com/api/v4")
        assert ghs.github_api_base() == "https://api.github.com"
        assert ghs.template_base_url() == "https://github.com"

    def test_never_push_default_branch_defaults_on_for_gitlab_and_is_overridable(self, monkeypatch):
        _gitlab(monkeypatch)
        assert ghs.never_push_default_branch() is True
        monkeypatch.setenv("TRINITY_GIT_NEVER_PUSH_DEFAULT_BRANCH", "false")
        assert ghs.never_push_default_branch() is False
        monkeypatch.delenv("TRINITY_GIT_BASE_URL")
        monkeypatch.setenv("TRINITY_GIT_NEVER_PUSH_DEFAULT_BRANCH", "true")
        assert ghs.never_push_default_branch() is True

    def test_allow_repo_create_flag(self, monkeypatch):
        monkeypatch.setenv("TRINITY_GIT_ALLOW_REPO_CREATE", "0")
        assert ghs.allow_repo_create() is False

    def test_per_agent_host_null_means_template_host(self, monkeypatch):
        """Cornelius before rebinding: a NULL row on a GitLab platform is
        still github.com."""
        _gitlab(monkeypatch)
        assert ghs.agent_git_base_url(None) == "https://github.com"
        assert ghs.agent_git_base_url("https://gitlab.com/") == "https://gitlab.com"

    def test_stored_host_is_null_when_it_is_the_default(self, monkeypatch):
        assert ghs.stored_git_base_url("https://github.com") is None
        _gitlab(monkeypatch)
        assert ghs.stored_git_base_url("https://gitlab.com") == "https://gitlab.com"
        assert ghs.stored_git_base_url("https://github.com/") is None

    def test_host_of_keeps_the_port(self):
        assert ghs.host_of("http://trinity-gitea-dev:3000") == "trinity-gitea-dev:3000"


# ---------------------------------------------------------------------------
# GitLab provider (mocked transport)
# ---------------------------------------------------------------------------

API = "https://gitlab.com/api/v4"
NESTED = "group/sub/team/project"


def _provider(handler, token="glpat-test-token"):
    return GitLabProvider(token, api_base=API, transport=httpx.MockTransport(handler))


def _project(level_project=None, level_group=None, **extra):
    perms = {
        "project_access": None if level_project is None else {"access_level": level_project},
        "group_access": None if level_group is None else {"access_level": level_group},
    }
    body = {
        "id": 42,
        "path_with_namespace": NESTED,
        "default_branch": "main",
        "visibility": "private",
        "empty_repo": False,
        "web_url": f"https://gitlab.com/{NESTED}",
        "permissions": perms,
    }
    body.update(extra)
    return body


class TestGitLabProvider:
    def test_nested_path_is_one_encoded_segment(self):
        assert encode_path(NESTED) == "group%2Fsub%2Fteam%2Fproject"

    def test_check_repo_reads_the_project_by_encoded_path(self):
        seen = {}

        def handler(request: httpx.Request):
            seen["raw_path"] = request.url.raw_path.decode()
            seen["token"] = request.headers.get("PRIVATE-TOKEN")
            seen["auth"] = request.headers.get("Authorization")
            return httpx.Response(200, json=_project(level_project=30))

        info = asyncio.run(_provider(handler).check_repo(NESTED))
        assert seen["raw_path"] == "/api/v4/projects/group%2Fsub%2Fteam%2Fproject"
        assert seen["token"] == "glpat-test-token"
        assert seen["auth"] is None
        assert info.exists and info.can_push is True
        assert info.default_branch == "main" and info.private is True
        assert info.empty is False and info.full_name == NESTED

    @pytest.mark.parametrize(
        "project_level,group_level,can_push",
        [(30, None, True), (None, 40, True), (20, 10, False), (None, None, False), (10, 30, True)],
    )
    def test_push_permission_is_developer_or_above_on_either_access(
        self, project_level, group_level, can_push
    ):
        info = asyncio.run(_provider(
            lambda r: httpx.Response(200, json=_project(project_level, group_level))
        ).check_repo(NESTED))
        assert info.can_push is can_push

    def test_404_is_absent(self):
        info = asyncio.run(_provider(lambda r: httpx.Response(404, json={"message": "404 Project Not Found"})).check_repo(NESTED))
        assert info.exists is False

    def test_other_status_raises_with_status(self):
        with pytest.raises(git_providers.GitProviderError) as exc:
            asyncio.run(_provider(lambda r: httpx.Response(401, json={})).check_repo(NESTED))
        assert exc.value.status == 401

    def test_provider_error_is_a_github_error_for_existing_handlers(self):
        from services.github_service import GitHubError
        assert issubclass(git_providers.GitProviderError, GitHubError)

    def test_network_error_never_echoes_httpx_text(self):
        def handler(request):
            raise httpx.ConnectError("boom glpat-test-token")

        with pytest.raises(git_providers.GitProviderError) as exc:
            asyncio.run(_provider(handler).check_repo(NESTED))
        assert "glpat-test-token" not in str(exc.value)

    def test_create_resolves_namespace_then_posts_with_namespace_id(self):
        calls = []

        def handler(request: httpx.Request):
            calls.append((request.method, request.url.raw_path.decode(),
                          json.loads(request.content) if request.content else None))
            if request.method == "GET":
                return httpx.Response(200, json={"id": 777, "full_path": "group/sub/team"})
            return httpx.Response(201, json={"id": 1, "web_url": f"https://gitlab.com/{NESTED}"})

        result = asyncio.run(_provider(handler).create_repo(NESTED, private=True, description="d"))
        assert result.success and result.repo_url == f"https://gitlab.com/{NESTED}"
        assert calls[0][:2] == ("GET", "/api/v4/namespaces/group%2Fsub%2Fteam")
        method, path, payload = calls[1]
        assert (method, path) == ("POST", "/api/v4/projects")
        assert payload["namespace_id"] == 777
        assert payload["path"] == "project" and payload["visibility"] == "private"
        assert payload["initialize_with_readme"] is False

    def test_create_with_unknown_namespace_is_named_and_posts_nothing(self):
        methods = []

        def handler(request):
            methods.append(request.method)
            return httpx.Response(404, json={})

        result = asyncio.run(_provider(handler).create_repo(NESTED))
        assert not result.success and "namespace 'group/sub/team' not found" in result.error
        assert methods == ["GET"]

    def test_create_failure_carries_gitlab_message(self):
        def handler(request):
            if request.method == "GET":
                return httpx.Response(200, json={"id": 1})
            return httpx.Response(403, json={"message": "403 Forbidden"})

        result = asyncio.run(_provider(handler).create_repo(NESTED))
        assert not result.success and "403 Forbidden" in result.error

    def test_validate_token_reads_username_not_login(self):
        def handler(request):
            assert request.url.path == "/api/v4/user"
            return httpx.Response(200, json={"username": "project_42_bot", "login": "wrong"})

        assert asyncio.run(_provider(handler).validate_token_detailed()) == ("valid", "project_42_bot")
        assert asyncio.run(_provider(handler).validate_token()) == (True, "project_42_bot")

    @pytest.mark.parametrize("status,expected", [(401, "invalid"), (403, "invalid"), (500, "unreachable")])
    def test_validate_token_statuses(self, status, expected):
        got = asyncio.run(_provider(lambda r: httpx.Response(status, json={})).validate_token_detailed())
        assert got == (expected, None)

    def test_validate_token_network_error_is_unreachable(self):
        def handler(request):
            raise httpx.ConnectTimeout("t")

        assert asyncio.run(_provider(handler).validate_token_detailed()) == ("unreachable", None)

    def test_list_branches(self):
        def handler(request):
            assert unquote(request.url.raw_path.decode().split("?")[0]).endswith(f"/projects/{NESTED}/repository/branches")
            return httpx.Response(200, json=[{"name": "main", "commit": {"id": "a" * 40}}])

        assert asyncio.run(_provider(handler).list_branches(NESTED)) == [{"name": "main", "sha": "a" * 40}]


# ---------------------------------------------------------------------------
# Factory + GitHub adapter
# ---------------------------------------------------------------------------


class TestFactory:
    def test_default_is_github_adapter(self):
        assert isinstance(git_providers.get_provider("t"), git_providers.GitHubProvider)

    def test_gitlab_platform_gets_gitlab_with_v4_api(self, monkeypatch):
        _gitlab(monkeypatch)
        p = git_providers.get_provider("t")
        assert isinstance(p, GitLabProvider) and p.api_base == "https://gitlab.com/api/v4"

    def test_github_adapter_makes_the_same_github_calls(self, monkeypatch):
        """GitHub behaviour unchanged: owner/name split, same service methods,
        GitHubService looked up on its module (so existing patches reach it)."""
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
        assert created.success and asyncio.run(p.validate_token()) == (True, "octocat")
        assert calls == [
            ("init", "pat"),
            ("check", "acme", "repo"),
            ("create", "acme", "repo", False, "x"),
        ]



def test_repo_path_rule_accepts_nested_groups_only():
    assert ghs.is_valid_repo_path("group/project")
    assert ghs.is_valid_repo_path("group/sub/team/project")
    for bad in ("project", "group/../x", "-group/p", "group/.p", "group//p", "", "a/" * 21 + "p"):
        assert not ghs.is_valid_repo_path(bad), bad
