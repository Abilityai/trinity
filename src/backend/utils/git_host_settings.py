"""Which git host the platform talks to, read from the backend env.

A leaf: it reads `os.environ` at CALL time and imports nothing from the
backend, so `services/github_service.py`, the git provider package and
`models.py` can all import it without a cycle, and a test that sets an env
var sees the change on the next call.

Settings (requirements/github.md §11.22):

* ``TRINITY_GIT_BASE_URL`` — the platform git host. Unset or empty:
  ``https://github.com``. (``os.getenv(name, default)`` returns ``""`` for a
  variable compose sets to empty, which is why every read goes through here.)
* ``TRINITY_GIT_API_BASE`` — the provider API. Unset or empty:
  ``https://api.github.com``.
"""
import os
from typing import Optional
from urllib.parse import urlsplit

GITHUB_BASE_URL = "https://github.com"
GITHUB_API_BASE = "https://api.github.com"

PROVIDER_GITHUB = "github"


def _env(name: str) -> str:
    return (os.getenv(name) or "").strip()


def normalize_base_url(url: Optional[str]) -> str:
    """``url`` without trailing slashes; empty for None/blank."""
    return (url or "").strip().rstrip("/")


def host_of(base_url: str) -> str:
    """The ``host[:port]`` of a base URL, lower-cased (what git sends the
    credential helper as ``host=``)."""
    try:
        return (urlsplit(base_url).netloc or "").lower()
    except ValueError:
        return ""


def platform_base_url() -> str:
    """The platform git host — where Initialize and Bind put repositories."""
    return normalize_base_url(_env("TRINITY_GIT_BASE_URL")) or GITHUB_BASE_URL


def provider() -> str:
    """The platform provider. GitHub is the only one so far."""
    return PROVIDER_GITHUB


def platform_api_base() -> str:
    """The provider API base (a GHES/gitea install sets it explicitly)."""
    return normalize_base_url(_env("TRINITY_GIT_API_BASE")) or GITHUB_API_BASE


def github_api_base() -> str:
    """The API ``GitHubService`` talks to."""
    return platform_api_base()


def template_base_url() -> str:
    """Where a ``github:`` template repository lives: the platform base."""
    return platform_base_url()


def repo_url(repo_path: str, base_url: Optional[str] = None) -> str:
    """A credential-less clone URL for ``repo_path`` on ``base_url``
    (default: the platform base)."""
    base = normalize_base_url(base_url) or platform_base_url()
    return f"{base}/{repo_path}.git"


def template_repo_url(repo_path: str, base_url: Optional[str] = None) -> str:
    """``repo_url`` on ``base_url``, defaulting to the template host."""
    return repo_url(repo_path, base_url or template_base_url())
