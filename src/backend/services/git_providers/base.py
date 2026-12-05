"""Value types shared by the git providers."""
from dataclasses import dataclass
from typing import Optional

from services.github_service import GitHubError


class GitProviderError(GitHubError):
    """A provider API failure. Subclasses ``GitHubError`` so every existing
    ``except GitHubError`` (the routers map it to a 400) keeps catching it.
    ``status`` is the HTTP status when the API answered one."""


@dataclass
class ProviderRepoInfo:
    """What a provider knows about one repository."""

    exists: bool
    full_name: str
    private: Optional[bool] = None
    default_branch: Optional[str] = None
    # None when the provider does not report it (GitHub's REST role field is
    # not what a fine-grained token was granted, #2107, so it is not used).
    can_push: Optional[bool] = None
    # True when the repository has no commits (GitLab ``empty_repo``).
    empty: Optional[bool] = None
    web_url: Optional[str] = None


@dataclass
class ProviderCreateResult:
    success: bool
    repo_url: Optional[str] = None
    error: Optional[str] = None
