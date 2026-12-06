"""The DatabaseManager facade must forward git_base_url (§11.22) to the db layer.

The GitLab service tests mock `db`, so a facade that drops the keyword passes
them and fails only against the real class (TypeError at the bind CAS).
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture
def facade():
    import database
    mgr = database.DatabaseManager.__new__(database.DatabaseManager)
    mgr._schedule_ops = MagicMock()
    return mgr


def test_create_git_config_forwards_git_base_url(facade):
    facade.create_git_config("a", "g/p", "trinity/a/1", "1", None,
                             source_branch="main", source_mode=False,
                             git_base_url="https://gitlab.com")
    kwargs = facade._schedule_ops.create_git_config.call_args.kwargs
    assert kwargs["git_base_url"] == "https://gitlab.com"


def test_create_git_config_github_call_unchanged(facade):
    facade.create_git_config("a", "o/r", "trinity/a/1", "1")
    assert "git_base_url" not in facade._schedule_ops.create_git_config.call_args.kwargs


def test_rebind_git_config_forwards_git_base_url(facade):
    facade.rebind_git_config("a", new_github_repo="g/p", expected_github_repo="o/r",
                             source_branch="main", git_base_url="https://gitlab.com")
    kwargs = facade._schedule_ops.rebind_git_config.call_args.kwargs
    assert kwargs["git_base_url"] == "https://gitlab.com"


def test_restore_git_config_binding_forwards_git_base_url(facade):
    facade.restore_git_config_binding("a", github_repo="o/r", source_branch="main",
                                      auto_sync_enabled=True, git_base_url=None)
    kwargs = facade._schedule_ops.restore_git_config_binding.call_args.kwargs
    assert "git_base_url" in kwargs and kwargs["git_base_url"] is None


def test_restore_git_config_binding_github_call_unchanged(facade):
    facade.restore_git_config_binding("a", github_repo="o/r", source_branch="main",
                                      auto_sync_enabled=False)
    assert "git_base_url" not in facade._schedule_ops.restore_git_config_binding.call_args.kwargs


def test_real_db_layer_accepts_the_keyword():
    import inspect
    from db.schedules.git_config import ScheduleGitConfigMixin
    for name in ("create_git_config", "rebind_git_config", "restore_git_config_binding"):
        assert "git_base_url" in inspect.signature(getattr(ScheduleGitConfigMixin, name)).parameters


def test_unbound_agent_gets_platform_provider(monkeypatch):
    """A per-agent token saved before Initialize is checked against the
    platform host (GitLab), not github.com."""
    import database
    from services import git_providers
    monkeypatch.setenv("TRINITY_GIT_PROVIDER", "gitlab")
    monkeypatch.setenv("TRINITY_GIT_BASE_URL", "https://gitlab.com")
    monkeypatch.setattr(database.db, "get_git_config", lambda _n: None)
    assert git_providers.get_provider_for_agent("glpat-x", "a").name == "gitlab"
