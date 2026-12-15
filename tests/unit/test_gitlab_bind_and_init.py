"""GitLab provider through the router and the bind service (requirements/github.md §11.22).

* `POST /{agent}/git/initialize` on a GitLab platform: nested group path,
  GitLab provider lookup, push-permission gate, creation switch, host and
  default branch handed to the reservation and the in-container init.
* The same handler on GitHub makes exactly the calls it made before.
* "Bind to an existing project you own" on GitLab: existing project with
  history is accepted, the row's host moves with the repo in the CAS, the
  rebind push targets gitlab.com and keeps github.com for `upstream`.
* Per-agent PAT save is provider-aware; the platform tier on the GitLab host
  is the GitLab token (`gitlab_pat`).
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException

os.environ.setdefault("REDIS_URL", "redis://test:test@redis:6379")
os.environ.setdefault("REDIS_PASSWORD", "test")
os.environ.setdefault("REDIS_BACKEND_PASSWORD", "test")
os.environ.setdefault("AGENT_AUTH_SECRET", "0" * 64)
os.environ.setdefault("TRINITY_DB_PATH", str(Path(tempfile.gettempdir()) / "trinity_test_gitlab_bind.db"))

_BACKEND = str(Path(__file__).resolve().parents[2] / "src" / "backend")
if _BACKEND not in sys.path:
    sys.path.insert(0, _BACKEND)

import database  # noqa: E402
import services.agent_service.repo_binding as rb  # noqa: E402
import services.git_service as git_service  # noqa: E402
from services import git_providers
from utils import git_host_settings  # noqa: E402
from services.git_providers.base import ProviderCreateResult, ProviderRepoInfo  # noqa: E402

_REAL_GET_PROVIDER = git_providers.get_provider

_ENV = (
    "TRINITY_GIT_PROVIDER", "TRINITY_GIT_BASE_URL", "TRINITY_GIT_API_BASE",
    "TRINITY_GIT_ALLOW_REPO_CREATE", "TRINITY_GIT_NEVER_PUSH_DEFAULT_BRANCH",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in _ENV:
        monkeypatch.delenv(name, raising=False)


class FakeProvider:
    name = "gitlab"

    def __init__(self, info=None, create_ok=True, token_status="valid"):
        self.info = info or ProviderRepoInfo(
            exists=True, full_name="group/sub/team/cornelius", private=True,
            default_branch="develop", can_push=True, empty=False,
            web_url="https://gitlab.com/group/sub/team/cornelius",
        )
        self.create_ok = create_ok
        self.token_status = token_status
        self.calls = []

    async def check_repo(self, path):
        self.calls.append(("check", path))
        return self.info

    async def create_repo(self, path, *, private=True, description=None):
        self.calls.append(("create", path, private))
        return ProviderCreateResult(success=self.create_ok, error=None if self.create_ok else "403 Forbidden")

    async def validate_token_detailed(self):
        return self.token_status, "project_1_bot"

    async def validate_token(self):
        return self.token_status == "valid", "project_1_bot"


# ---------------------------------------------------------------------------
# initialize_github_sync
# ---------------------------------------------------------------------------


def _request():
    req = MagicMock()
    req.client.host = "127.0.0.1"
    req.scope = {"path": "/api/agents/cornelius/git/initialize"}
    req.state.request_id = "r1"
    return req


@pytest.fixture
def init_env(monkeypatch):
    import routers.git as mod
    import services.docker_service as docker_mod

    running = SimpleNamespace(status="running")
    monkeypatch.setattr(docker_mod, "get_agent_container", lambda name: running)
    monkeypatch.setattr(mod.git_service, "get_agent_git_config", lambda name: None)
    monkeypatch.setattr(mod, "get_github_pat_for_agent", lambda name: "glpat-test")
    import services.settings_service as ss_mod
    monkeypatch.setattr(mod.db, "get_agent_github_pat", lambda name: None)
    monkeypatch.setattr(ss_mod, "get_platform_git_token", lambda base_url=None: "glpat-test")
    reserve = AsyncMock(return_value=("abc12345", "trinity/cornelius/abc12345"))
    init = AsyncMock(return_value=git_service.GitInitResult(
        success=True, git_dir="/home/developer", working_branch="trinity/cornelius/abc12345"))
    monkeypatch.setattr(mod.git_service, "reserve_and_generate_instance_id", reserve)
    monkeypatch.setattr(mod.git_service, "initialize_git_in_container", init)
    monkeypatch.setattr(mod.platform_audit_service, "log", AsyncMock())
    provider = FakeProvider()
    monkeypatch.setattr(git_providers, "get_provider", lambda token, **kw: provider)
    return SimpleNamespace(mod=mod, reserve=reserve, init=init, provider=provider)


def _body(owner="group/sub/team", name="cornelius", create_repo=False):
    return SimpleNamespace(repo_owner=owner, repo_name=name, create_repo=create_repo,
                           private=True, description=None)


def _call(env, body):
    return asyncio.run(env.mod.initialize_github_sync(
        "cornelius", body, _request(), current_user=SimpleNamespace(id=1, username="admin")))


class TestInitializeOnGitLab:
    def test_nested_project_is_initialized_with_host_and_default_branch(self, monkeypatch, init_env):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        out = _call(init_env, _body())
        assert init_env.provider.calls == [("check", "group/sub/team/cornelius")]
        assert init_env.reserve.call_args.kwargs == {
            "agent_name": "cornelius", "github_repo": "group/sub/team/cornelius",
            "git_base_url": "https://gitlab.com",
        }
        kw = init_env.init.call_args.kwargs
        assert kw["base_url"] == "https://gitlab.com" and kw["default_branch"] == "develop"
        assert out["repo_url"] == "https://gitlab.com/group/sub/team/cornelius"
        assert out["working_branch"] == "trinity/cornelius/abc12345"

    def test_token_below_developer_is_refused_before_anything_is_reserved(self, monkeypatch, init_env):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        init_env.provider.info.can_push = False
        with pytest.raises(HTTPException) as exc:
            _call(init_env, _body())
        assert exc.value.status_code == 400 and "Developer" in exc.value.detail
        init_env.reserve.assert_not_called()

    def test_creation_disabled_refuses_without_calling_the_api(self, monkeypatch, init_env):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        monkeypatch.setenv("TRINITY_GIT_ALLOW_REPO_CREATE", "false")
        init_env.provider.info = ProviderRepoInfo(exists=False, full_name="group/sub/team/cornelius")
        with pytest.raises(HTTPException) as exc:
            _call(init_env, _body(create_repo=True))
        assert exc.value.status_code == 400 and "creation is disabled" in exc.value.detail
        assert ("create", "group/sub/team/cornelius", True) not in init_env.provider.calls

    def test_creation_allowed_creates_through_the_provider(self, monkeypatch, init_env):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        init_env.provider.info = ProviderRepoInfo(exists=False, full_name="group/sub/team/cornelius")
        _call(init_env, _body(create_repo=True))
        assert ("create", "group/sub/team/cornelius", True) in init_env.provider.calls

    def test_an_invalid_path_is_a_400(self, monkeypatch, init_env):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        with pytest.raises(HTTPException) as exc:
            _call(init_env, _body(owner="group/../x"))
        assert exc.value.status_code == 400


class TestInitializeOnGitHubUnchanged:
    def test_same_calls_as_before(self, monkeypatch, init_env):
        from services import github_service

        seen = []

        class FakeGH:
            def __init__(self, pat):
                seen.append(("init", pat))

            async def check_repo_exists(self, owner, name):
                seen.append(("check", owner, name))
                return github_service.GitHubRepoInfo(exists=True, full_name=f"{owner}/{name}",
                                                     owner=owner, name=name, default_branch="main")

        monkeypatch.setattr(github_service, "GitHubService", FakeGH)
        monkeypatch.setattr(git_providers, "get_provider", _REAL_GET_PROVIDER)
        out = _call(init_env, _body(owner="acme", name="repo"))
        assert seen == [("init", "glpat-test"), ("check", "acme", "repo")]
        assert init_env.reserve.call_args.kwargs == {"agent_name": "cornelius", "github_repo": "acme/repo"}
        kw = init_env.init.call_args.kwargs
        assert "base_url" not in kw and "default_branch" not in kw
        assert out["repo_url"] == "https://github.com/acme/repo"


# ---------------------------------------------------------------------------
# bind_agent_to_own_repo on GitLab
# ---------------------------------------------------------------------------


class _BindDB:
    def __init__(self):
        self.config = SimpleNamespace(
            agent_name="cornelius", github_repo="Abilityai/cornelius", working_branch="main",
            source_branch="main", source_mode=True, auto_sync_enabled=False, git_base_url=None,
        )
        self.calls = []

    def get_git_config(self, agent_name):
        return self.config

    def get_git_config_agent_names_for_repo(self, repo):
        return []

    def rebind_git_config(self, agent_name, **kw):
        self.calls.append(("cas", kw))
        self.config.github_repo = kw["new_github_repo"]
        return True

    def restore_git_config_binding(self, agent_name, **kw):
        self.calls.append(("restore", kw))
        return True

    def set_agent_github_pat(self, agent_name, pat):
        self.calls.append(("pat",))
        return True


@pytest.fixture
def bind_env(monkeypatch):
    monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
    db = _BindDB()
    monkeypatch.setattr(rb, "db", db)
    monkeypatch.setattr(database, "db", db)
    running = SimpleNamespace(status="running", attrs={"Config": {"Env": []}})
    monkeypatch.setitem(sys.modules, "services.docker_service",
                        SimpleNamespace(get_agent_container=lambda name: running))
    world = {"origin": "Abilityai/cornelius"}

    async def fake_inspect(agent_name):
        return rb.git_service.ContainerGitState(origin_repo=world["origin"], branch="main")

    # rb's own module object: another suite may have swapped
    # sys.modules["services.git_service"] after rb was imported.
    monkeypatch.setattr(rb.git_service, "inspect_container_git", fake_inspect)
    rebind = {}

    async def fake_rebind(**kwargs):
        rebind.update(kwargs)
        world["origin"] = kwargs["destination_repo"]
        return rb.git_service.RebindResult(True, "done", branch="main")

    monkeypatch.setattr(rb.git_service, "rebind_origin_and_push", fake_rebind)

    async def fake_recreate(agent_name, container, owner):
        return None

    monkeypatch.setitem(sys.modules, "services.agent_service.lifecycle",
                        SimpleNamespace(recreate_container_with_updated_config=fake_recreate))
    monkeypatch.setitem(sys.modules, "services.agent_runtime_state",
                        SimpleNamespace(clear_agent_breakers=lambda name: None))
    provider = FakeProvider()
    monkeypatch.setattr(git_providers, "get_provider", lambda token, **kw: provider)

    def _gh_must_not_be_used(pat):
        raise AssertionError("GitHubService used on a GitLab bind")

    monkeypatch.setattr(rb, "GitHubService", _gh_must_not_be_used, raising=False)
    return SimpleNamespace(db=db, rebind=rebind, provider=provider)


def _bind():
    return asyncio.run(rb.bind_agent_to_own_repo(
        agent_name="cornelius", destination_repo="group/sub/team/cornelius",
        user_pat="glpat-user", private=True, owner_username="alice"))


class TestBindOnGitLab:
    def test_existing_project_with_history_is_bound(self, bind_env):
        out = _bind()
        assert out.github_repo == "group/sub/team/cornelius" and out.created_repo is False
        cas = next(kw for name, kw in bind_env.db.calls if name == "cas")
        assert cas["git_base_url"] == "https://gitlab.com"
        assert bind_env.rebind["destination_base_url"] == "https://gitlab.com"
        assert bind_env.rebind["previous_base_url"] == "https://github.com"
        assert bind_env.rebind["previous_repo"] == "Abilityai/cornelius"

    def test_token_without_push_access_is_named(self, bind_env):
        bind_env.provider.info.can_push = False
        with pytest.raises(rb.BindError) as exc:
            _bind()
        assert exc.value.code == "FORK_DESTINATION_FORBIDDEN"
        assert not any(name == "cas" for name, _ in bind_env.db.calls)

    def test_invalid_token_is_named(self, bind_env):
        bind_env.provider.token_status = "invalid"
        with pytest.raises(rb.BindError) as exc:
            _bind()
        assert exc.value.code == "FORK_PAT_INVALID"

    def test_missing_project_with_creation_disabled(self, bind_env, monkeypatch):
        monkeypatch.setenv("TRINITY_GIT_ALLOW_REPO_CREATE", "false")
        bind_env.provider.info = ProviderRepoInfo(exists=False, full_name="group/sub/team/cornelius")
        with pytest.raises(rb.BindError) as exc:
            _bind()
        assert exc.value.code == "BIND_DESTINATION_NOT_FOUND"
        assert not any(c[0] == "create" for c in bind_env.provider.calls)

    def test_missing_project_is_created_when_allowed(self, bind_env):
        bind_env.provider.info = ProviderRepoInfo(exists=False, full_name="group/sub/team/cornelius")
        out = _bind()
        assert out.created_repo is True
        assert ("create", "group/sub/team/cornelius", True) in bind_env.provider.calls


class TestBindRequestModel:
    def test_nested_destination_only_on_gitlab(self, monkeypatch):
        from models import BindAgentRepoRequest

        with pytest.raises(Exception):
            BindAgentRepoRequest(destination_repo="group/sub/project")
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        assert BindAgentRepoRequest(destination_repo="group/sub/project").destination_repo == "group/sub/project"
        with pytest.raises(Exception):
            BindAgentRepoRequest(destination_repo="group/../project")


# ---------------------------------------------------------------------------
# provider-aware token checks
# ---------------------------------------------------------------------------


class TestProviderForAgent:
    def test_github_bound_agent_on_gitlab_platform_validates_against_github(self, monkeypatch):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        monkeypatch.setattr(database, "db", SimpleNamespace(
            get_git_config=lambda name: SimpleNamespace(git_base_url=None)))
        assert git_providers.get_provider_for_agent("t", "cornelius").name == "github"
        monkeypatch.setattr(database, "db", SimpleNamespace(
            get_git_config=lambda name: SimpleNamespace(git_base_url="https://gitlab.com")))
        assert git_providers.get_provider_for_agent("t", "cornelius").name == "gitlab"

    def test_unreadable_row_falls_back_without_raising(self, monkeypatch):
        def boom(name):
            raise RuntimeError("db down")

        monkeypatch.setattr(database, "db", SimpleNamespace(get_git_config=boom))
        assert git_providers.get_provider_for_agent("t", "x").name == "github"



class TestPlatformTokenRouting:
    """§11.22: the GitLab platform host uses the GitLab token (`gitlab_pat`,
    shared with skills-library sources); every other host, and every host on a
    GitHub install, uses the GitHub PAT."""

    @pytest.fixture
    def ss(self, monkeypatch):
        from services import settings_service as ss

        monkeypatch.setattr(ss, "get_github_pat", lambda: "ghp_PLATFORM")
        monkeypatch.setattr(ss, "get_gitlab_pat", lambda: "glpat-PLATFORM")
        return ss

    def _db(self, monkeypatch, ss, *, agent_pat=None, base=None, row=True):
        monkeypatch.setattr(ss, "db", SimpleNamespace(
            get_agent_github_pat=lambda n: agent_pat,
            get_git_config=lambda n: SimpleNamespace(git_base_url=base) if row else None,
        ))

    def test_github_install_never_reads_the_gitlab_token(self, monkeypatch, ss):
        def no_read(_n):
            raise AssertionError("a GitHub install must not read the git row for a token")

        monkeypatch.setattr(ss, "db", SimpleNamespace(
            get_agent_github_pat=lambda n: None, get_git_config=no_read))
        assert ss.get_platform_git_token() == "ghp_PLATFORM"
        assert ss.get_github_pat_for_agent("a") == "ghp_PLATFORM"
        assert ss.agent_uses_gitlab_token("a") is False

    def test_gitlab_platform_host_uses_gitlab_pat(self, monkeypatch, ss):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.example.com")
        monkeypatch.setenv("TRINITY_GIT_PROVIDER", "gitlab")
        assert ss.get_platform_git_token() == "glpat-PLATFORM"
        assert ss.get_platform_git_token("https://github.com") == "ghp_PLATFORM"
        self._db(monkeypatch, ss, base="https://gitlab.example.com")
        assert ss.get_github_pat_for_agent("a") == "glpat-PLATFORM"

    def test_github_bound_agent_on_a_gitlab_platform_keeps_the_github_pat(self, monkeypatch, ss):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        self._db(monkeypatch, ss, base=None)  # NULL = the template host, github.com
        assert ss.get_github_pat_for_agent("a") == "ghp_PLATFORM"
        self._db(monkeypatch, ss, row=False)
        assert ss.get_github_pat_for_agent("a") == "ghp_PLATFORM"

    def test_per_agent_token_still_wins(self, monkeypatch, ss):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        self._db(monkeypatch, ss, agent_pat="glpat-AGENT", base="https://gitlab.com")
        assert ss.get_github_pat_for_agent("a") == "glpat-AGENT"

    def test_git_username_follows_the_host(self, monkeypatch):
        assert git_host_settings.git_username_for("https://github.com") == "x-access-token"
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        assert git_host_settings.git_username_for("https://gitlab.com") == "oauth2"
        assert git_host_settings.git_username_for("https://github.com") == "x-access-token"
        assert git_host_settings.git_username_for("") == "x-access-token"


class TestInitializeTokenTier:
    def test_gitlab_platform_initializes_with_the_gitlab_token(self, init_env, monkeypatch):
        monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
        monkeypatch.setattr(init_env.mod, "get_github_pat_for_agent", lambda name: "ghp_WRONG_HOST")
        _call(init_env, _body())
        assert init_env.init.call_args.kwargs["github_pat"] == "glpat-test"

    def test_github_install_keeps_the_github_ladder(self, init_env, monkeypatch):
        monkeypatch.setattr(init_env.mod, "get_github_pat_for_agent", lambda name: "ghp_LADDER")
        monkeypatch.setattr(git_providers, "get_provider", lambda token, **kw: FakeProvider(
            info=ProviderRepoInfo(exists=True, full_name="acme/repo", default_branch="main")))
        _call(init_env, _body(owner="acme", name="repo"))
        assert init_env.init.call_args.kwargs["github_pat"] == "ghp_LADDER"


class TestPropagationByHost:
    """A GitHub PAT rotation must not write the GitHub PAT into an agent whose
    repo is on the GitLab host, and a GitLab token save reaches only those."""

    def _run(self, monkeypatch, token_kind, gitlab_agents):
        import services.github_pat_propagation_service as prop
        from services import settings_service as ss

        agents = [SimpleNamespace(name=n, status="running") for n in ("gh-agent", "gl-agent")]
        monkeypatch.setattr(prop, "list_all_agents_fast", lambda: agents)
        monkeypatch.setattr(prop, "db", SimpleNamespace(has_agent_github_pat=lambda n: False))
        monkeypatch.setattr(prop, "get_agent_container",
                            lambda n: SimpleNamespace(attrs={"Config": {"Env": []}}))
        monkeypatch.setattr(ss, "agent_uses_gitlab_token", lambda n: n in gitlab_agents)
        reached = []

        async def fake_propagate(name, pat, client):
            reached.append(name)
            return prop.AgentPropagationStatus(agent_name=name, status="updated", remote_updated=True)

        monkeypatch.setattr(prop, "_propagate_to_agent", fake_propagate)
        result = asyncio.run(prop.propagate_github_pat("tok", token_kind=token_kind))
        return reached, {s.agent_name: s.status for s in result.skipped}

    def test_github_rotation_skips_gitlab_bound_agents(self, monkeypatch):
        reached, skipped = self._run(monkeypatch, "github", {"gl-agent"})
        assert reached == ["gh-agent"]
        assert skipped == {"gl-agent": "skipped_other_git_host"}

    def test_gitlab_save_reaches_only_gitlab_bound_agents(self, monkeypatch):
        reached, skipped = self._run(monkeypatch, "gitlab", {"gl-agent"})
        assert reached == ["gl-agent"]
        assert skipped == {"gh-agent": "skipped_other_git_host"}

    def test_github_install_reaches_every_agent(self, monkeypatch):
        reached, skipped = self._run(monkeypatch, "github", set())
        assert reached == ["gh-agent", "gl-agent"] and skipped == {}
