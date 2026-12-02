from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import TYPE_CHECKING, ClassVar, Protocol

from app.connector_errors import ConnectorError

from ..contracts import Grant, RunScope
from .base import ContextSource

if TYPE_CHECKING:
    from ..product_connections import ProductConnections


class RepositoryNames(Protocol):
    async def __call__(self, scope: RunScope, grants: Sequence[Grant]) -> list[str]: ...


def make_repository_names(connections: ProductConnections) -> RepositoryNames:
    async def resolve(scope: RunScope, grants: Sequence[Grant]) -> list[str]:
        async def repository_name(grant: Grant) -> str | None:
            try:
                return await connections.github_repository_name(grant)
            except ConnectorError:
                return None

        await connections.require_scope(scope)
        names = await asyncio.gather(*(repository_name(grant) for grant in grants))
        await connections.require_scope(scope)
        return sorted({name for name in names if name is not None})

    return resolve


class GitHubRepositories(ContextSource):
    name: ClassVar[str] = "github"

    def __init__(self, repository_names: RepositoryNames):
        self.repository_names = repository_names

    async def render(self, scope: RunScope) -> str:
        grants = tuple(
            grant
            for grant in scope.grants
            if grant.kind == "github"
            for repository_id in (grant.policy.get("product", {}).get("repository_id"),)
            if type(repository_id) is int and repository_id > 0
        )
        if not grants:
            return ""
        names = await self.repository_names(scope, grants)
        if not names:
            return ""
        repositories = ", ".join(names[:30])
        return (
            "Connected GitHub repositories for this session: "
            f"{repositories}. Use them to work out what the user's team works on."
        )
