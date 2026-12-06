"""GitHub provider: an adapter over ``GitHubService``, behaviour unchanged.

``GitHubService`` is looked up on its module at construction time
(``github_service.GitHubService``), never from-imported, so a test that
patches ``services.github_service.GitHubService`` reaches this path too.
"""
from typing import Optional, Tuple

from services import github_service
from services.git_providers.base import ProviderCreateResult, ProviderRepoInfo


class GitHubProvider:
    name = "github"

    def __init__(self, token: str):
        self.token = token
        self._gh = github_service.GitHubService(token)

    @staticmethod
    def _split(repo_path: str) -> Tuple[str, str]:
        owner, _, name = repo_path.partition("/")
        return owner, name

    async def check_repo(self, repo_path: str) -> ProviderRepoInfo:
        owner, name = self._split(repo_path)
        info = await self._gh.check_repo_exists(owner, name)
        return ProviderRepoInfo(
            exists=bool(info.exists),
            full_name=repo_path,
            private=getattr(info, "private", None),
            default_branch=getattr(info, "default_branch", None),
        )

    async def create_repo(
        self, repo_path: str, *, private: bool = True, description: Optional[str] = None
    ) -> ProviderCreateResult:
        owner, name = self._split(repo_path)
        result = await self._gh.create_repository(
            owner=owner, name=name, private=private, description=description
        )
        return ProviderCreateResult(
            success=bool(result.success),
            repo_url=getattr(result, "repo_url", None),
            error=getattr(result, "error", None),
        )

    async def list_branches(self, repo_path: str, limit: int = 10) -> list:
        return await self._gh.list_branches(repo_path, limit=limit)

    async def validate_token(self) -> Tuple[bool, Optional[str]]:
        return await self._gh.validate_token()

    async def validate_token_detailed(self) -> Tuple[str, Optional[str]]:
        return await self._gh.validate_token_detailed()
