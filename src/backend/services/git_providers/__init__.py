"""The platform git provider seam (requirements/github.md §11.22).

``get_provider(token)`` returns the provider for the configured platform
(``utils.git_host_settings.provider()``):

* ``GitHubProvider`` — a thin adapter over ``services.github_service.GitHubService``,
  so a GitHub install makes exactly the calls it made before;
* ``GitLabProvider`` — GitLab REST v4 (nested group paths, access levels).

Every provider answers the same four questions: does this repository exist and
can the token push to it (``check_repo``), create it (``create_repo``), which
branches does it hold (``list_branches``), and whose token is this
(``validate_token`` / ``validate_token_detailed``).
"""
import logging
from typing import Optional

from utils import git_host_settings
from services.git_providers.base import (  # noqa: F401 — public surface
    GitProviderError,
    ProviderCreateResult,
    ProviderRepoInfo,
)
from services.git_providers.github import GitHubProvider
from services.git_providers.gitlab import GitLabProvider, GITLAB_DEVELOPER_ACCESS  # noqa: F401

logger = logging.getLogger(__name__)


def get_provider(
    token: str,
    *,
    provider: Optional[str] = None,
    api_base: Optional[str] = None,
    transport=None,
):
    """The provider for ``provider`` (default: the platform setting)."""
    name = provider or git_host_settings.provider()
    if name == git_host_settings.PROVIDER_GITLAB:
        return GitLabProvider(
            token,
            api_base=api_base or git_host_settings.platform_api_base(),
            transport=transport,
        )
    return GitHubProvider(token)


def get_provider_for_base(token: str, base_url: Optional[str]):
    """The provider for a repository on ``base_url``: GitLab only when that is
    the GitLab platform's own host; anything else (github.com on a GitLab
    platform, every host on a GitHub one) is GitHub, as before."""
    base = git_host_settings.normalize_base_url(base_url)
    if git_host_settings.is_gitlab() and (
        not base or base == git_host_settings.platform_base_url()
    ):
        return get_provider(token, provider=git_host_settings.PROVIDER_GITLAB)
    return GitHubProvider(token)


def get_provider_for_agent(token: str, agent_name: str):
    """The provider for the host ``agent_name``'s repository is on (its
    ``agent_git_config.git_base_url``; NULL = the template host). An unreadable
    row reads as NULL."""
    stored = None
    try:
        from database import db

        config = db.get_git_config(agent_name)
        if config is None:
            # Not bound yet: a per-agent token saved before Initialize is for the
            # platform's own host, not the template host.
            return get_provider_for_base(token, git_host_settings.platform_base_url())
        value = getattr(config, "git_base_url", None)
        stored = value if isinstance(value, str) else None
    except Exception as e:  # noqa: BLE001
        logger.warning("could not read git_base_url for %s: %s", agent_name, type(e).__name__)
    return get_provider_for_base(token, git_host_settings.agent_git_base_url(stored))


__all__ = [
    "GitHubProvider",
    "GitLabProvider",
    "GitProviderError",
    "ProviderCreateResult",
    "ProviderRepoInfo",
    "get_provider",
    "get_provider_for_agent",
    "get_provider_for_base",
]
