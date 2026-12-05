"""The platform git provider seam (requirements/github.md §11.22).

``get_provider(token)`` returns the provider for the configured platform
(``utils.git_host_settings.provider()``). Today that is always
``GitHubProvider``, a thin adapter over ``services.github_service.GitHubService``,
so a GitHub install makes exactly the calls it made before.

Every provider answers the same four questions: does this repository exist and
can the token push to it (``check_repo``), create it (``create_repo``), which
branches does it hold (``list_branches``), and whose token is this
(``validate_token`` / ``validate_token_detailed``).
"""
from typing import Optional

from utils import git_host_settings
from services.git_providers.base import (  # noqa: F401 — public surface
    GitProviderError,
    ProviderCreateResult,
    ProviderRepoInfo,
)
from services.git_providers.github import GitHubProvider


def get_provider(token: str, *, provider: Optional[str] = None):
    """The provider for ``provider`` (default: the platform setting)."""
    return GitHubProvider(token)


def get_provider_for_base(token: str, base_url: Optional[str]):
    """The provider for a repository on ``base_url``."""
    return GitHubProvider(token)


def get_provider_for_agent(token: str, agent_name: str):
    """The provider for the host ``agent_name``'s repository is on."""
    return get_provider_for_base(token, git_host_settings.platform_base_url())


__all__ = [
    "GitHubProvider",
    "GitProviderError",
    "ProviderCreateResult",
    "ProviderRepoInfo",
    "get_provider",
    "get_provider_for_agent",
    "get_provider_for_base",
]
