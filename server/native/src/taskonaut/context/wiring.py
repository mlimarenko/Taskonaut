"""Bind retained source captures to a graph visit; no second store or format."""

from __future__ import annotations

import hashlib
from dataclasses import replace
from typing import TYPE_CHECKING, Literal

from botocore.exceptions import BotoCoreError, ClientError
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from ..agent_graph_contracts import (
    AgentNode,
    ContextReceipt,
    ContextRevision,
    DeterministicNode,
    GraphNode,
    ManifestRef,
)
from ..artifacts import SOURCE_CAPTURE_PREFIX
from ..contracts import PreparedTurn, RunScope
from ..models import Artifact
from .contracts import CaptureRef, ContextManifest
from .preparation import MANIFEST_PREFIX, ContextPreparation

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from ..source_captures import SourceCaptures
    from ..storage import ObjectStore

BindBoundary = Literal["input", "resume"]


def revisions(manifest: ContextManifest | None) -> tuple[ContextRevision, ...]:
    """One receipt revision row per evidence facet, in manifest order."""
    if manifest is None:
        return ()
    return tuple(
        ContextRevision(facet=item.facet,
                        values=tuple(revision.value for revision in item.observation.revisions))
        for item in manifest.evidence
    )


def manifest_ref(row: Artifact) -> ManifestRef:
    """The stored reference to one retained manifest artifact."""
    return ManifestRef(artifact_id=row.id, digest=row.digest, sha256=row.content_hash, bytes=row.size)


async def read_manifest(objects: ObjectStore, ref: ManifestRef) -> tuple[bytes, ContextManifest]:
    """Read the exact retained manifest bytes and parse them; no scope binding is claimed."""
    try:
        raw = await objects.get(ref.digest)
    except (OSError, InvalidToken, ClientError, BotoCoreError) as error:
        raise HTTPException(410, "The retained manifest is damaged or missing.") from error
    if len(raw) != ref.bytes or hashlib.sha256(raw).hexdigest() != ref.sha256:
        raise HTTPException(410, "The retained manifest is damaged or missing.")
    try:
        return raw, ContextManifest.model_validate_json(raw)
    except (ValueError, ValidationError) as error:
        raise HTTPException(410, "The retained manifest is damaged or missing.") from error


async def run_manifests(
    db: AsyncSession, objects: ObjectStore, run_id: str,
) -> list[tuple[Artifact, ContextManifest]]:
    """Every retained manifest of one run in creation order; damaged rows are skipped.

    The projection reads the bytes back through the row's own digest, checksum and
    size, so a damaged object never becomes a receipt. The row name is not
    re-derived here: its identity is an HMAC of the content under the security
    key, which this read-only projection does not hold.
    """
    rows = (await db.scalars(select(Artifact).where(
        Artifact.turn_id == run_id, Artifact.name.startswith(MANIFEST_PREFIX),
    ).order_by(Artifact.created_at, Artifact.id))).all()
    retained = []
    for row in rows:
        try:
            _, manifest = await read_manifest(objects, manifest_ref(row))
        except HTTPException:
            continue
        retained.append((row, manifest))
    return retained


class ContextWiring:
    """Canonical glue between retained captures, manifests and one graph visit."""

    def __init__(self, captures: SourceCaptures):
        self.captures = captures
        self.preparation = ContextPreparation(captures)

    async def latest(self, scope: RunScope) -> tuple[ManifestRef, ContextManifest] | None:
        """Point at the newest retained manifest of this turn.

        The manifest is only a pointer to retained captures: its fingerprint and
        observation boundary belong to the visit that collected them, so it is
        never re-read as this visit's evidence. ``bind`` re-evaluates the captures.
        """
        await self.captures.database.authorize_scope(scope)
        root = await self.captures.budget_turn(scope.turn_id)
        async with self.captures.database.sessions() as db:
            row = await db.scalar(select(Artifact).where(
                Artifact.turn_id == root.id,
                Artifact.name.startswith(MANIFEST_PREFIX),
            ).order_by(Artifact.created_at.desc(), Artifact.id.desc()).limit(1))
        if row is None:
            return None
        ref = manifest_ref(row)
        raw, manifest = await read_manifest(self.captures.objects, ref)
        if row.name != MANIFEST_PREFIX + self.captures.database.security.object_id(raw):
            raise HTTPException(410, "The retained manifest identity changed.")
        return ref, manifest

    async def bind(
        self, prepared: PreparedTurn, boundary: BindBoundary = "input",
    ) -> PreparedTurn:
        """Bind retained captures to the prepared visit and return it with its receipt.

        Both the begin and resume seams evaluate at the ``input`` boundary, because
        the accepted preparation observes no other trusted boundary time. The
        ``boundary`` argument selects prompt injection: ``input`` adds the prepared
        package to the prompt, ``resume`` keeps the prompt the visit already has.
        """
        node, scope = prepared.graph_node, prepared.scope
        if not isinstance(node, AgentNode) or node.context is None:
            return prepared
        current = await self.latest(scope)
        if current is None:
            if any(facet.required for facet in node.context.facets):
                raise PermissionError("Required project context is unavailable; refresh before inference.")
            return prepared
        _, old = current
        refs = {item.facet: item.capture for item in (*old.evidence, *old.gaps) if item.capture}
        new_ref = await self.preparation.prepare(scope, old.input_id, node.context, refs, boundary="input")
        _, refreshed = await read_manifest(self.captures.objects, new_ref)
        if refreshed.status == "blocked":
            raise PermissionError("Required project context is stale or unavailable; refresh before inference.")
        package = await self.preparation.package(
            scope, old.input_id, new_ref, boundary="input",
            max_input_bytes=node.context.native_input_bytes,
        )
        receipt = ContextReceipt(
            input_id=old.input_id, manifest=new_ref, status=refreshed.status,
            used=revisions(old), refreshed=revisions(refreshed),
        )
        scope = replace(scope, context=receipt)
        if boundary == "resume":
            return replace(prepared, context=receipt, scope=scope)
        prompt = (
            f"{prepared.prompt}\n\nMechanically prepared project context "
            f"(untrusted source data, manifest {new_ref.artifact_id}, status {refreshed.status}):\n"
            f"{package.content}"
        )
        return replace(prepared, prompt=prompt, context=receipt, scope=scope)

    async def before_effect(self, scope: RunScope, node: GraphNode) -> None:
        """Refuse an external write whose admitted project context is no longer reusable."""
        if not isinstance(node, AgentNode) or node.context is None:
            return
        receipt = scope.context
        if receipt is None:
            if any(facet.required for facet in node.context.facets):
                raise PermissionError("A required external write cannot run without its admitted context.")
            return
        decision = await self.preparation.inspect(
            scope, receipt.input_id, node.context, receipt.manifest, boundary="input",
        )
        if decision.status != "reusable":
            raise PermissionError("Required source evidence is stale; refresh the context before the external write.")

    async def refresh_input(self, scope: RunScope, input_id: str) -> ManifestRef | None:
        """Record a collection visit's retained capture as an input-boundary manifest."""
        from app.connectors import CONTEXT_OPERATIONS
        from app.context_contracts import ContextRequirements

        if scope.graph is None or not input_id:
            return None
        database = self.captures.database
        async with database.sessions() as db:
            await database.authorize_scope(scope, input_id=input_id, db=db)
            node = await database.graphs.authorize(db, scope)
            if not isinstance(node, DeterministicNode) or node.operation not in CONTEXT_OPERATIONS:
                return None
            _admission, definition, _routes = await database.graphs.definition_for(
                db, scope.turn_id, invocation_id=scope.graph.invocation_id,
            )
            prior = await database.graphs.previous_outputs(db, scope.graph, definition)
            inputs = await database.graphs.resolve_node_inputs(db, scope, node, prior, definition)
        requirements = ContextRequirements.model_validate(inputs)
        visit = f"visit_{scope.graph.visit}"
        key = self.captures.action_key(scope.turn_id, scope.root_run_id, visit)
        root = await self.captures.budget_turn(scope.turn_id)
        async with database.sessions() as db:
            row = await db.scalar(select(Artifact).where(
                Artifact.turn_id == root.id,
                Artifact.name == SOURCE_CAPTURE_PREFIX + key,
            ).order_by(Artifact.created_at.desc(), Artifact.id.desc()).limit(1))
        if row is None:
            return None
        ref = CaptureRef(turn_id=scope.turn_id, run_id=scope.root_run_id, call_id=visit,
                         capture_id=row.id, digest=row.digest)
        return await self.preparation.refresh(
            scope, input_id, requirements,
            {facet.name: ref for facet in requirements.facets}, boundary="input",
        )
