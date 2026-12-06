"""Which git host the platform talks to, read from the backend env.

A leaf: it reads `os.environ` at CALL time and imports nothing from the
backend, so `services/github_service.py`, the git provider package and
`models.py` can all import it without a cycle, and a test that sets an env
var sees the change on the next call.

Settings (requirements/github.md §11.22):

* ``TRINITY_GIT_PROVIDER`` — ``github`` | ``gitlab``. Unset: inferred from the
  host of ``TRINITY_GIT_BASE_URL``.
* ``TRINITY_GIT_BASE_URL`` — the platform git host. Unset or empty:
  ``https://github.com``. (``os.getenv(name, default)`` returns ``""`` for a
  variable compose sets to empty, which is why every read goes through here.)
* ``TRINITY_GIT_API_BASE`` — the provider API. Unset or empty:
  ``https://api.github.com``, or ``<base>/api/v4`` for GitLab.
* ``TRINITY_GIT_ALLOW_REPO_CREATE`` — default true.
* ``TRINITY_GIT_NEVER_PUSH_DEFAULT_BRANCH`` — default false for GitHub, true
  for GitLab.

Which token goes with a host is decided in ``services/settings_service.py``
(``get_platform_git_token``); this module only says which host is which.
"""
import logging
import os
import re
from typing import Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

GITHUB_BASE_URL = "https://github.com"
GITHUB_API_BASE = "https://api.github.com"

PROVIDER_GITHUB = "github"
PROVIDER_GITLAB = "gitlab"
PROVIDERS = (PROVIDER_GITHUB, PROVIDER_GITLAB)

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off"}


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


GITLAB_BASE_URL = "https://gitlab.com"


def platform_base_url() -> str:
    """The platform git host — where Initialize and Bind put repositories.
    Unset: github.com, or gitlab.com when the provider is explicitly GitLab."""
    explicit = normalize_base_url(_env("TRINITY_GIT_BASE_URL"))
    if explicit:
        return explicit
    if _env("TRINITY_GIT_PROVIDER").lower() == PROVIDER_GITLAB:
        return GITLAB_BASE_URL
    return GITHUB_BASE_URL


def _looks_like_gitlab(base_url: str) -> bool:
    host = host_of(base_url).split(":", 1)[0]
    return host == "gitlab.com" or host.startswith("gitlab.")


def provider() -> str:
    """The platform provider: the explicit setting, else inferred from the base
    host. An unknown explicit value is logged and read as GitHub, the
    behaviour every install had before this setting existed."""
    explicit = _env("TRINITY_GIT_PROVIDER").lower()
    if explicit in PROVIDERS:
        return explicit
    if explicit:
        logger.warning(
            "TRINITY_GIT_PROVIDER=%r is not one of %s; using github", explicit, PROVIDERS
        )
        return PROVIDER_GITHUB
    return PROVIDER_GITLAB if _looks_like_gitlab(platform_base_url()) else PROVIDER_GITHUB


def is_gitlab() -> bool:
    return provider() == PROVIDER_GITLAB


def platform_api_base() -> str:
    """The provider API base. GitHub keeps its historical default
    (``https://api.github.com``, a GHES/gitea install sets it explicitly);
    GitLab defaults to ``<base>/api/v4``."""
    explicit = normalize_base_url(_env("TRINITY_GIT_API_BASE"))
    if explicit:
        return explicit
    if is_gitlab():
        return f"{platform_base_url()}/api/v4"
    return GITHUB_API_BASE


def github_api_base() -> str:
    """The API ``GitHubService`` talks to. On a GitLab platform that is still
    GitHub: templates (``github:owner/repo``), fork-to-own and issue reads are
    GitHub features and must not be sent to the GitLab API."""
    return platform_api_base() if not is_gitlab() else GITHUB_API_BASE


def template_base_url() -> str:
    """Where a ``github:`` template repository lives. The platform base on a
    GitHub install (so a gitea/GHES harness is unchanged), github.com on a
    GitLab install."""
    return platform_base_url() if not is_gitlab() else GITHUB_BASE_URL


def agent_git_base_url(stored: Optional[str]) -> str:
    """The host an agent's repository lives on. ``stored`` is
    ``agent_git_config.git_base_url``; NULL means "the template host", which
    is what every row written before the column existed was bound to."""
    return normalize_base_url(stored) or template_base_url()


def provider_for_base(base_url: Optional[str]) -> str:
    """The provider a repository on ``base_url`` is served by: GitLab only when
    that is the GitLab platform's own host (blank means the platform host);
    anything else (github.com on a GitLab platform, every host on a GitHub
    one) is GitHub. ``git_providers.get_provider_for_base`` and the UI's
    host mark both read this one rule."""
    base = normalize_base_url(base_url)
    if is_gitlab() and (not base or base == platform_base_url()):
        return PROVIDER_GITLAB
    return PROVIDER_GITHUB


def agent_provider(stored: Optional[str]) -> str:
    """The provider of an agent's repository, from its stored
    ``agent_git_config.git_base_url`` (NULL = the template host)."""
    return provider_for_base(agent_git_base_url(stored))


def agent_repo_web_url(repo_path: str, stored: Optional[str]) -> str:
    """The browser URL of an agent's repository (no ``.git``, no credentials)."""
    return f"{agent_git_base_url(stored)}/{repo_path}"


def stored_git_base_url(base_url: Optional[str]) -> Optional[str]:
    """What to persist for an agent bound to ``base_url``: NULL when it is
    the default NULL already resolves to, so a GitHub install writes nothing."""
    base = normalize_base_url(base_url)
    if not base or base == template_base_url():
        return None
    return base


def repo_url(repo_path: str, base_url: Optional[str] = None) -> str:
    """A credential-less clone URL for ``repo_path`` on ``base_url``
    (default: the platform base)."""
    base = normalize_base_url(base_url) or platform_base_url()
    return f"{base}/{repo_path}.git"


def template_repo_url(repo_path: str, base_url: Optional[str] = None) -> str:
    """``repo_url`` on ``base_url``, defaulting to the template host."""
    return repo_url(repo_path, base_url or template_base_url())


# The basic-auth user name that goes with a token on the git plane. GitHub
# accepts any name with a token and Trinity has always sent `x-access-token`;
# GitLab documents `oauth2` for every token type, and the in-container
# credential helper already answers with it.
GIT_USERNAME_GITHUB = "x-access-token"
GIT_USERNAME_GITLAB = "oauth2"


def is_platform_gitlab_host(base_url: Optional[str]) -> bool:
    """True when ``base_url`` is the GitLab platform's own host: the one host
    whose repositories use the GitLab provider, the GitLab token
    (``gitlab_pat``) and the ``oauth2`` user. Always False on a GitHub
    install, so nothing there reads differently."""
    base = normalize_base_url(base_url)
    return bool(base) and is_gitlab() and base == platform_base_url()


def git_username_for(base_url: Optional[str]) -> str:
    """The basic-auth user for a token sent to ``base_url``."""
    return GIT_USERNAME_GITLAB if is_platform_gitlab_host(base_url) else GIT_USERNAME_GITHUB


# A GitLab project path: 2..20 segments (nested groups), each GitLab path
# characters, never starting with "-" or ".", no "..". Anchored, so the value
# is safe in an API path (it is URL-encoded anyway) and a git URL. Here, not in
# the provider package, because `models.py` validates with it and must not
# import `services` (the contract module stays a leaf).
_SEGMENT = r"[A-Za-z0-9_][A-Za-z0-9_.-]*"
_REPO_PATH_RE = re.compile(rf"^{_SEGMENT}(?:/{_SEGMENT}){{1,19}}$")

# A GitHub repository: "owner/name". Owner per GitHub rules (alphanumeric +
# inner hyphens); repo name word chars, dots, hyphens (trinity-enterprise#93).
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?/[A-Za-z0-9._-]+$")


def is_valid_repo_path(path: str) -> bool:
    """True for ``group[/sub...]/project``."""
    return bool(path) and ".." not in path and bool(_REPO_PATH_RE.match(path))


def is_github_repo(path: str) -> bool:
    """True for a GitHub ``owner/name``."""
    return bool(path) and ".." not in path and bool(GITHUB_REPO_RE.match(path))


# The repo-binding destination each provider accepts (§11.22). ``pattern`` is
# the regex above itself, sent to the bind form so its pre-validation cannot
# drift from the rule the API enforces; ``message`` is the refusal
# ``models.BindAgentRepoRequest`` raises, so the form and the API name the rule
# in the same words. Both patterns use only syntax JavaScript's RegExp reads the
# same way (tests/unit/test_bind_destination_shape.py).
_DESTINATION_SHAPES = {
    PROVIDER_GITLAB: {
        "provider": PROVIDER_GITLAB,
        "label": "GitLab",
        "pattern": _REPO_PATH_RE.pattern,
        "format": "group[/subgroup...]/project",
        "example": "your-group/my-agent-brain",
        "message": "destination_repo must be a GitLab project path 'group[/subgroup...]/project'",
    },
    PROVIDER_GITHUB: {
        "provider": PROVIDER_GITHUB,
        "label": "GitHub",
        "pattern": GITHUB_REPO_RE.pattern,
        "format": "owner/name",
        "example": "your-github-username/my-agent-brain",
        "message": "destination_repo must be 'owner/name' (GitHub owner and repo name characters only)",
    },
}


def destination_shape() -> dict:
    """The repo-binding destination shape this platform accepts."""
    return dict(_DESTINATION_SHAPES[PROVIDER_GITLAB if is_gitlab() else PROVIDER_GITHUB])


def _flag(name: str, default: bool) -> bool:
    raw = _env(name).lower()
    if raw in _TRUE:
        return True
    if raw in _FALSE:
        return False
    if raw:
        logger.warning("%s=%r is not a boolean; using %s", name, raw, default)
    return default


def allow_repo_create() -> bool:
    return _flag("TRINITY_GIT_ALLOW_REPO_CREATE", True)


def never_push_default_branch() -> bool:
    return _flag("TRINITY_GIT_NEVER_PUSH_DEFAULT_BRANCH", is_gitlab())
