"""Resolve a GitLab commit from files already materialized in the session workspace.

The model edits repository files with the native file tools and names their
workspace paths in the commit. The host reads the bounded UTF-8 content here,
before connector authorization and dispatch, so the model never has to repeat
whole file bodies in one response.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from app.gitlab import CreateCommit

MAX_WORKSPACE_COMMIT_BYTES = 500_000


async def resolve_workspace_commit(
    request: CreateCommit, read_file: Callable[[str], Awaitable[bytes]],
) -> dict[str, Any]:
    """Return the exact provider request with every workspace path resolved.

    ``read_file`` is supplied by the native runner adapter. It receives a
    repository-relative path and must return the file bytes from the same
    session workspace. The resolved request is revalidated as a whole so the
    normal commit bounds still apply.
    """

    actions: list[dict[str, Any]] = []
    for action in request.actions:
        value = action.model_dump(mode="json", exclude_none=True)
        if action.workspace_path is not None:
            raw = await read_file(action.workspace_path)
            if len(raw) > MAX_WORKSPACE_COMMIT_BYTES:
                raise ValueError("A workspace commit file exceeds the bounded content size.")
            try:
                content = raw.decode("utf-8")
            except UnicodeDecodeError:
                raise ValueError("A workspace commit file is not valid UTF-8 text.") from None
            value.pop("workspace_path", None)
            value["content"] = content
        actions.append(value)
    resolved = {
        **request.model_dump(mode="json", exclude_none=True),
        "actions": actions,
    }
    return CreateCommit.model_validate(resolved).model_dump(mode="json", exclude_none=True)
