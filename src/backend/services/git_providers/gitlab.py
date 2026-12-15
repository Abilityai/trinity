"""GitLab provider — REST v4 (requirements/github.md §11.22).

A project is addressed by its full path, URL-encoded as one segment
(``group/sub/team/project`` → ``group%2Fsub%2Fteam%2Fproject``), so nested
groups work without a lookup. The token rides ``PRIVATE-TOKEN``, which every
GitLab token type accepts (personal, project and group access tokens).

Push permission is read from ``permissions.project_access`` /
``permissions.group_access`` (``access_level`` ≥ 30, Developer). A project or
group access token is a bot user, so those fields describe the token itself.
They do not cover branch protection: a Developer cannot push a protected
default branch, which is why a GitLab platform defaults to never pushing it.
"""
import logging
from typing import Optional, Tuple
from urllib.parse import quote

import httpx

from services.git_providers.base import (
    GitProviderError,
    ProviderCreateResult,
    ProviderRepoInfo,
)

logger = logging.getLogger(__name__)

GITLAB_DEVELOPER_ACCESS = 30


def encode_path(path: str) -> str:
    """A namespace/project path as one URL path segment."""
    return quote(path.strip("/"), safe="")


def _access_level(block) -> int:
    if isinstance(block, dict):
        level = block.get("access_level")
        if isinstance(level, int) and not isinstance(level, bool):
            return level
    return 0


class GitLabProvider:
    name = "gitlab"

    def __init__(self, token: str, *, api_base: str, transport=None, timeout: float = 10.0):
        self.token = token
        self.api_base = api_base.rstrip("/")
        self._transport = transport
        self._timeout = timeout
        self._headers = {"Accept": "application/json"}
        if token:
            self._headers["PRIVATE-TOKEN"] = token

    async def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        url = f"{self.api_base}{path}"
        async with httpx.AsyncClient(
            timeout=kwargs.pop("timeout", self._timeout), transport=self._transport
        ) as client:
            try:
                return await client.request(method, url, headers=self._headers, **kwargs)
            except httpx.RequestError as e:
                # The type only: httpx's text can echo a header value (#4284).
                raise GitProviderError(f"Network error: {type(e).__name__}") from None

    @staticmethod
    def _json(response: httpx.Response):
        try:
            return response.json()
        except ValueError:
            raise GitProviderError(
                "GitLab API error: unexpected body", status=response.status_code
            ) from None

    async def check_repo(self, repo_path: str) -> ProviderRepoInfo:
        """``GET /projects/:path``. 404 is "absent or invisible to this token"
        (GitLab does not tell the two apart); any other non-200 raises."""
        response = await self._request("GET", f"/projects/{encode_path(repo_path)}")
        if response.status_code == 404:
            return ProviderRepoInfo(exists=False, full_name=repo_path)
        if response.status_code != 200:
            raise GitProviderError(
                f"GitLab API error: {response.status_code}", status=response.status_code
            )
        data = self._json(response)
        if not isinstance(data, dict):
            raise GitProviderError("GitLab API error: unexpected body", status=200)
        perms = data.get("permissions") or {}
        level = max(
            _access_level(perms.get("project_access")),
            _access_level(perms.get("group_access")),
        )
        visibility = data.get("visibility")
        return ProviderRepoInfo(
            exists=True,
            full_name=data.get("path_with_namespace") or repo_path,
            private=None if visibility is None else visibility != "public",
            default_branch=data.get("default_branch"),
            can_push=level >= GITLAB_DEVELOPER_ACCESS,
            empty=bool(data.get("empty_repo")) if "empty_repo" in data else None,
            web_url=data.get("web_url"),
        )

    async def _namespace_id(self, namespace_path: str) -> Optional[int]:
        response = await self._request("GET", f"/namespaces/{encode_path(namespace_path)}")
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            raise GitProviderError(
                f"GitLab API error reading namespace: {response.status_code}",
                status=response.status_code,
            )
        data = self._json(response)
        ns_id = data.get("id") if isinstance(data, dict) else None
        return ns_id if isinstance(ns_id, int) else None

    async def create_repo(
        self, repo_path: str, *, private: bool = True, description: Optional[str] = None
    ) -> ProviderCreateResult:
        """``POST /projects`` under the namespace ``repo_path`` names. The
        namespace is resolved first (``GET /namespaces/:path``), so a missing
        group is a named error instead of a project created under the token's
        own user."""
        namespace, _, name = repo_path.strip("/").rpartition("/")
        if not namespace or not name:
            return ProviderCreateResult(
                success=False,
                error=f"'{repo_path}' is not a group/project path",
            )
        try:
            ns_id = await self._namespace_id(namespace)
        except GitProviderError as e:
            return ProviderCreateResult(success=False, error=str(e))
        if ns_id is None:
            return ProviderCreateResult(
                success=False,
                error=(
                    f"GitLab namespace '{namespace}' not found or not visible to "
                    f"this token"
                ),
            )
        payload = {
            "name": name,
            "path": name,
            "namespace_id": ns_id,
            "visibility": "private" if private else "public",
            "initialize_with_readme": False,
        }
        if description:
            payload["description"] = description
        try:
            response = await self._request("POST", "/projects", json=payload, timeout=30.0)
        except GitProviderError as e:
            return ProviderCreateResult(success=False, error=str(e))
        if response.status_code == 201:
            data = self._json(response)
            return ProviderCreateResult(
                success=True, repo_url=(data or {}).get("web_url") if isinstance(data, dict) else None
            )
        try:
            body = response.json()
        except ValueError:
            body = {}
        message = body.get("message") if isinstance(body, dict) else None
        logger.error("GitLab project create failed: status=%s", response.status_code)
        return ProviderCreateResult(
            success=False,
            error=(
                f"GitLab API {response.status_code}: {message or 'unknown error'} "
                f"(the token needs the api scope and at least Developer on "
                f"'{namespace}' with project creation allowed)"
            ),
        )

    async def list_branches(self, repo_path: str, limit: int = 10) -> list:
        response = await self._request(
            "GET",
            f"/projects/{encode_path(repo_path)}/repository/branches",
            params={"per_page": min(max(limit, 1), 100)},
        )
        if response.status_code == 200:
            data = self._json(response)
            return [
                {"name": b.get("name"), "sha": (b.get("commit") or {}).get("id")}
                for b in (data if isinstance(data, list) else [])
                if isinstance(b, dict)
            ][:limit]
        if response.status_code == 404:
            raise GitProviderError(f"Repository '{repo_path}' not found", status=404)
        raise GitProviderError(
            f"GitLab API error listing branches: {response.status_code}",
            status=response.status_code,
        )

    async def validate_token_detailed(self) -> Tuple[str, Optional[str]]:
        """``GET /user`` → ``("valid", username)`` / ``("invalid", None)`` on
        401/403 / ``("unreachable", None)`` otherwise."""
        try:
            response = await self._request("GET", "/user")
        except GitProviderError:
            return "unreachable", None
        if response.status_code == 200:
            try:
                data = response.json()
            except ValueError:
                return "unreachable", None
            return "valid", (data or {}).get("username") if isinstance(data, dict) else None
        if response.status_code in (401, 403):
            return "invalid", None
        logger.warning("GitLab token validation got status %s", response.status_code)
        return "unreachable", None

    async def token_scopes(self) -> Optional[list]:
        """The token's scopes from ``GET /personal_access_tokens/self`` (answers
        for personal, project and group access tokens), or None when GitLab
        does not say."""
        try:
            response = await self._request("GET", "/personal_access_tokens/self")
        except GitProviderError:
            return None
        if response.status_code != 200:
            return None
        try:
            data = response.json()
        except ValueError:
            return None
        scopes = data.get("scopes") if isinstance(data, dict) else None
        return [s for s in scopes if isinstance(s, str)] if isinstance(scopes, list) else None

    async def validate_token(self) -> Tuple[bool, Optional[str]]:
        status, username = await self.validate_token_detailed()
        return status == "valid", username
