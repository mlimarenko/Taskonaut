"""Save user-facing outputs from the native workspace into private object storage."""

from __future__ import annotations

import base64
import hashlib
import mimetypes
from pathlib import PurePosixPath
from typing import Literal

from pydantic_ai import RunContext
from pydantic_ai.capabilities import Capability
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .contracts import RunScope
from .database import Database
from .links import LinkInput, save_link
from .models import Artifact, new_id
from .storage import ObjectStore
from .telemetry import artifact_committed

MAX_ARTIFACT_BYTES = 20 * 1024 * 1024
SOURCE_CAPTURE_PREFIX = ".taskonaut-source/"

_IMAGE_SIGNATURES = {
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/gif": (b"GIF87a", b"GIF89a"),
}


def image_content_matches(media_type: str, content: bytes) -> bool:
    """Reject a text file relabelled as an image; the declared format must be real.

    PNG is checked by its signature plus the IHDR chunk type, WebP by the RIFF
    container tag, and JPEG/GIF by their bounded format signature. A deeper
    structural parse would not add a security boundary: the bytes are stored and
    served under the declared type, and executable image formats such as SVG are
    refused outright (no signature is accepted for them).
    """
    if not media_type.startswith("image/"):
        return True
    if media_type == "image/png":
        # Signature plus the first IHDR chunk header, not an 8-byte prefix.
        return len(content) >= 33 and content.startswith(b"\x89PNG\r\n\x1a\n") and content[12:16] == b"IHDR"
    if media_type == "image/webp":
        return len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    signatures = _IMAGE_SIGNATURES.get(media_type)
    if signatures is None:
        return False
    return any(content.startswith(signature) for signature in signatures)


def retained_artifact(*, artifact_id: str, session_id: str, turn_id: str,
                      name: str, digest: str, content: bytes) -> Artifact:
    """Describe already-retained bytes without copying or publishing them."""
    return Artifact(id=artifact_id, session_id=session_id, turn_id=turn_id, name=name,
                    media_type=mimetypes.guess_type(name)[0] or "application/octet-stream",
                    digest=digest, content_hash=hashlib.sha256(content).hexdigest(), size=len(content))


def artifact_capability(database: Database, objects: ObjectStore) -> Capability[RunScope]:
    async def graph_write_file(ctx: RunContext[RunScope], output_id: str, content: str) -> dict[str, str | int]:
        """Create a declared graph file from bounded UTF-8 text, without workspace access."""
        from .agent_graph_artifacts import write_declared_file

        artifact = await write_declared_file(database, objects, ctx.deps, output_id, content)
        return {"id": artifact.id, "name": artifact.name, "bytes": artifact.size}

    async def graph_read_file(ctx: RunContext[RunScope], artifact_id: str) -> dict[str, str | int]:
        """Read a file explicitly needed by the current graph visit as base64."""
        from .agent_graph_artifacts import read_scoped_file

        content, artifact = await read_scoped_file(database, objects, ctx.deps, artifact_id)
        return {
            "id": artifact.id, "name": artifact.name, "media_type": artifact.media_type,
            "bytes": len(content), "base64": base64.b64encode(content).decode("ascii"),
        }

    async def save_artifact(ctx: RunContext[RunScope], path: str, name: str = "") -> dict[str, str | int]:
        """Save a workspace file for the user to download after this computer expires.

        Call this for finished reports, images, archives and other requested deliverables.
        The returned URL requires the user's authenticated Taskonaut session.
        An optional ``name`` stores the artifact under that exact workspace-relative
        label instead of the source path, so an authored acceptance can require it.
        """
        await database.authorize_scope(ctx.deps)
        root = PurePosixPath(await ctx.workspace.realpath(await ctx.workspace.working_dir()))
        resolved = PurePosixPath(await ctx.workspace.realpath(path))
        if not resolved.is_relative_to(root) or resolved == root:
            raise ToolFailed("Only files inside this conversation's workspace can be delivered.")
        if name:
            labelled = PurePosixPath(name)
            if (labelled.is_absolute() or ".." in labelled.parts or "\\" in name
                    or not name.strip() or len(name) > 128):
                raise ToolFailed("The artifact name must be a bounded relative workspace label.")
        entry = await ctx.workspace.stat(str(resolved))
        if entry.size is not None and entry.size > MAX_ARTIFACT_BYTES:
            raise ToolFailed("The file exceeds the 20 MB delivery limit.")
        content = await ctx.workspace.read_bytes(str(resolved))
        if len(content) > MAX_ARTIFACT_BYTES:
            raise ToolFailed("The file exceeds the 20 MB delivery limit.")
        name = name or str(resolved.relative_to(root))
        if name.startswith(SOURCE_CAPTURE_PREFIX):
            raise ToolFailed("That path is reserved for host-observed source captures.")
        media_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if not image_content_matches(media_type, content):
            raise ToolFailed("The image artifact does not carry its declared image format.")
        digest = await objects.put(content)
        content_hash = hashlib.sha256(content).hexdigest()
        created = False
        try:
            async with database.sessions.begin() as db:
                artifact = await db.scalar(select(Artifact).where(
                    Artifact.turn_id == ctx.deps.turn_id, Artifact.name == name, Artifact.digest == digest
                ))
                if artifact is None:
                    artifact = retained_artifact(artifact_id=new_id(), session_id=ctx.deps.session_id,
                                                 turn_id=ctx.deps.turn_id, name=name, digest=digest, content=content)
                    db.add(artifact)
                    from .agent_graph_artifacts import record_artifact_creation

                    record_artifact_creation(db, database, ctx.deps, artifact)
                    created = True
        except IntegrityError:
            created = False
            async with database.sessions() as db:
                artifact = await db.scalar(select(Artifact).where(
                    Artifact.turn_id == ctx.deps.turn_id, Artifact.name == name, Artifact.digest == digest
                ))
                if artifact is None:
                    raise
        if created:
            artifact_committed(ctx.deps, artifact, call_id=ctx.tool_call_id, owned_tracer=database.tracer)
        return {
            "id": artifact.id, "name": name, "bytes": len(content),
            "sha256": content_hash, "download_url": f"/api/files/{artifact.id}",
        }

    async def attach_link(
        ctx: RunContext[RunScope], url: str,
        kind: Literal["pull_request", "output", "source"], title: str = "",
    ) -> dict[str, str]:
        """Attach a PR, published output/preview, or source to this session's Workspace panel.

        Use this for a PR you created or are working on, and for actual delivered output URLs.
        It records a link only; it does not fetch, create, merge, or publish anything externally.
        It never prepares a browser origin for page input: only the person's own attachment does.
        """
        await database.authorize_scope(ctx.deps)
        actor = await database.user(ctx.deps.actor_id)
        try:
            body = LinkInput(kind=kind, url=url, title=title)
        except ValueError as error:
            raise ToolFailed("Use a valid HTTP(S) link without credentials; PR links must be GitHub pull request URLs.") from error
        row = await save_link(database, actor, ctx.deps.session_id, body, origin_trusted=False)
        return {"id": row.id, "url": row.url, "title": row.title}

    return Capability(id="taskonaut_artifacts", tools=[save_artifact, attach_link, graph_write_file, graph_read_file])
