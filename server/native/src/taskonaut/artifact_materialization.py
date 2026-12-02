"""Authorized materialization of retained native artifacts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import HTTPException

from .acceptance_evidence import project_report_file
from .models import Artifact, User
from .source_captures import capture_artifact

if TYPE_CHECKING:
    from .runtime import Runtime


@dataclass(frozen=True)
class MaterializedArtifact:
    artifact: Artifact
    content: bytes


class ArtifactMaterialization:
    def __init__(self, runtime: Runtime):
        self.runtime = runtime

    async def _require_current_actor(self, actor: User) -> None:
        if not isinstance(actor, User) or not actor.id or actor.auth_version is None:
            raise HTTPException(401, "Sign in to continue.")
        current = await self.runtime.database.user(actor.id)
        if current.auth_version != actor.auth_version:
            raise HTTPException(401, "Your session expired.")

    async def materialize(
        self, actor: User, artifact_id: str, *, maximum_bytes: int | None = None,
    ) -> MaterializedArtifact:
        if maximum_bytes is not None and (type(maximum_bytes) is not int or maximum_bytes < 0):
            raise ValueError("maximum_bytes must be a nonnegative integer.")
        await self._require_current_actor(actor)
        database = self.runtime.database
        async with database.sessions() as db:
            row = await db.get(Artifact, artifact_id)
            if row is None or capture_artifact(row):
                raise HTTPException(404, "File not found.")
            await database.allowed_session(db, row.session_id, actor)
        if maximum_bytes is not None and (row.size < 0 or row.size > maximum_bytes):
            raise HTTPException(413, "File exceeds the materialization size limit.")
        content = await self.runtime.objects.get(row.digest)
        if maximum_bytes is not None and len(content) > maximum_bytes:
            raise HTTPException(413, "File exceeds the materialization size limit.")
        content = await project_report_file(self.runtime, row, content)
        if maximum_bytes is not None and len(content) > maximum_bytes:
            raise HTTPException(413, "File exceeds the materialization size limit.")
        await self._require_current_actor(actor)
        await database.session(actor, row.session_id)
        return MaterializedArtifact(row, content)
