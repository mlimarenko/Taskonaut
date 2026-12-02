"""Prepare immutable manifests and bounded packages from authorized captures."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

from app.context_contracts import (
    ContextCollection,
    ContextLimits,
    ContextRequirements,
    ContextUsage,
    FacetReceipt,
)
from botocore.exceptions import BotoCoreError, ClientError
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import TypeAdapter, ValidationError
from sqlalchemy import func, select, update

from ..agent_graph_contracts import DeterministicNode
from ..agent_graph_models import AgentGraphAdmission, AgentGraphReservation, AgentGraphVisit
from ..artifacts import SOURCE_CAPTURE_PREFIX, retained_artifact
from ..contracts import RunScope
from ..models import Artifact, Turn, User
from ..presentation import redact
from ..source_captures import encoded
from .contracts import (
    CaptureRef,
    ContextEvidence,
    ContextGap,
    ContextManifest,
    ContextPackage,
    ContextReuseDecision,
    ManifestRef,
)

if TYPE_CHECKING:
    from ..source_captures import SourceCaptures

Boundary = Literal["input", "resume", "package"]
MANIFEST_PREFIX = SOURCE_CAPTURE_PREFIX + "context-manifests/"


class ContextPreparation:
    def __init__(self, captures: SourceCaptures):
        self.captures = captures
        self.database = captures.database
        self.objects = captures.objects

    @staticmethod
    def _check_evidence_freshness(manifest: ContextManifest) -> None:
        facets = {facet.name: facet for facet in manifest.requirements.facets}
        now = datetime.now(UTC)
        for item in manifest.evidence:
            age = (now - datetime.fromisoformat(item.started_at)).total_seconds()
            if age < 0 or age > facets[item.facet].max_age_seconds:
                raise ValueError("Source evidence is no longer fresh; refresh the context.")

    async def _authorize_in(self, db, scope: RunScope, input_id: str):
        grants = await self.database.authorize_scope(scope, input_id=input_id, db=db)
        if input_id != await self.database.goals.acceptance_input_frontier(db, scope.turn_id):
            raise PermissionError("The authenticated input frontier changed.")
        if [(g.id, g.kind, g.revision, g.policy) for g in grants] != [
            (g.id, g.kind, g.revision, g.policy) for g in scope.grants
        ]:
            raise PermissionError("The admitted source grants changed.")
        return await self.database.graphs.authorize(db, scope)

    async def _authorize(self, scope: RunScope, input_id: str) -> None:
        async with self.database.sessions() as db:
            await self._authorize_in(db, scope, input_id)

    def _scope_fingerprint(self, scope: RunScope) -> str:
        value = TypeAdapter(RunScope).dump_python(scope, mode="json")
        for grant in value["grants"]:
            grant.pop("credential", None)
        # The receipt a visit carries is an outcome of the manifest, not its input.
        value.pop("context", None)
        return self.database.security.object_id(encoded(value))

    async def _secrets(self, scope: RunScope, input_id: str) -> list[str]:
        await self._authorize(scope, input_id)
        secrets = await self.captures.redaction_secrets(scope, input_id)
        await self._authorize(scope, input_id)
        return secrets

    async def _capture(self, scope: RunScope, input_id: str, ref: CaptureRef) -> tuple[dict, Artifact]:
        if ref.turn_id != scope.turn_id:
            raise PermissionError("The capture belongs to another turn.")
        root = await self.captures.budget_turn(scope.turn_id)
        async with self.database.sessions() as db:
            source = await db.get(Turn, ref.turn_id)
            row = await db.get(Artifact, ref.capture_id)
            if source is None or row is None or row.turn_id != root.id or row.digest != ref.digest:
                raise HTTPException(410, "The exact retained capture is unavailable.")
        reader = await self.database.user(scope.actor_id)
        envelope = await self.captures.read(source, ref.run_id, ref.call_id, reader, ref.capture_id)
        if envelope is None or envelope.get("input_id") != input_id or envelope.get("revision") != ref.digest:
            raise PermissionError("The capture does not belong to this input.")
        authority = envelope.get("authority", {})
        if not any((grant.id, grant.revision, grant.policy) == (
            authority.get("grant_id"), authority.get("grant_revision"), authority.get("policy")
        ) for grant in scope.grants):
            raise PermissionError("The captured grant is outside the admitted scope.")
        await self._authorize(scope, input_id)
        return envelope, row

    @staticmethod
    def _within_limits(usage: ContextUsage, limits: ContextLimits) -> bool:
        return (usage.requests <= limits.requests and usage.pages <= limits.pages
                and usage.items <= limits.items and usage.wire_bytes <= limits.bytes
                and usage.seconds <= limits.seconds)

    @staticmethod
    def _observation(facet, envelope: dict):
        provider = facet.operation.partition("_")[0]
        if envelope["operation"] != f"{provider}_context_read":
            raise ValueError("This capture has no measured context observation.")
        request = ContextRequirements.model_validate_json(envelope["input"])
        original = next((item for item in request.facets if item.name == facet.name), None)
        if (original is None or original.operation != facet.operation
                or original.arguments.model_dump(mode="json") != facet.arguments.model_dump(mode="json")):
            raise ValueError("The requested context facet changed.")
        collection = ContextCollection.model_validate_json(envelope["output"])
        if {item.facet for item in collection.observations} != {item.name for item in request.facets}:
            raise ValueError("The collector did not report every requested facet.")
        observation = next(item for item in collection.observations if item.facet == facet.name)
        if observation.operation != facet.operation or observation.selected.provider != provider:
            raise ValueError("The observed operation does not match the requested facet.")
        return request, collection, observation

    def _evaluate(self, facet, ref: CaptureRef, envelope: dict, row: Artifact, boundary: Boundary):
        receipt = None

        def gap(reason):
            return ContextGap(facet=facet.name, required=facet.required, reason=reason,
                              capture=ref, observation=receipt)

        if envelope.get("retention") != "complete":
            return gap("retention")
        if boundary != "input" or facet.refresh != "input":
            # No trusted resume/package boundary time is available at this seam.
            return gap("boundary")
        try:
            invocation_start = datetime.fromisoformat(envelope["invocation_started_at"])
            invocation_finish = datetime.fromisoformat(envelope["invocation_finished_at"])
            if invocation_start.tzinfo is None or invocation_finish.tzinfo is None:
                return gap("freshness")
            request, collection, observation = self._observation(facet, envelope)
            receipt = FacetReceipt.model_validate(observation.model_dump(mode="json", exclude={"body"}))
            start, finish = observation.started_at, observation.finished_at
            now = datetime.now(UTC)
            if (not invocation_start <= start <= finish <= invocation_finish <= now
                    or (now - start).total_seconds() > facet.max_age_seconds):
                return gap("freshness")
            if (observation.coverage.state != "complete" or observation.gaps
                    or observation.coverage.continuation is not None
                    or envelope.get("staleness") == "observed_revision_changed"):
                return gap("coverage")
            if (not self._within_limits(observation.usage, facet.limits)
                    or not self._within_limits(collection.usage, request.limits)
                    or (finish - start).total_seconds() > facet.limits.seconds):
                return gap("limits")
            return ContextEvidence(capture=ref, bytes=row.size, observation=receipt, authority=envelope["authority"])
        except (KeyError, TypeError, ValueError):
            return gap("coverage")

    async def prepare(self, scope: RunScope, input_id: str, requirements: ContextRequirements,
                      facet_capture_refs: dict[str, CaptureRef], *, boundary: Boundary) -> ManifestRef:
        if boundary not in ("input", "resume", "package"):
            raise ValueError("Invalid refresh boundary.")
        requirements = ContextRequirements.model_validate(
            requirements.model_dump(mode="json") if isinstance(requirements, ContextRequirements) else requirements
        )
        refs = {name: CaptureRef.model_validate(ref.model_dump(mode="json") if isinstance(ref, CaptureRef) else ref)
                for name, ref in facet_capture_refs.items()}
        if set(refs) - {facet.name for facet in requirements.facets}:
            raise ValueError("Unexpected facet capture.")
        secrets = await self._secrets(scope, input_id)
        actor = await self.database.user(scope.actor_id)
        if redact(requirements.model_dump(mode="json"), secrets) != requirements.model_dump(mode="json"):
            raise ValueError("Requirements must not contain credentials.")
        evidence, gaps, usages = [], [], {}
        for facet in requirements.facets:
            ref = refs.get(facet.name)
            if ref is None:
                gaps.append(ContextGap(facet=facet.name, required=facet.required, reason="missing"))
                continue
            envelope, row = await self._capture(scope, input_id, ref)
            result = self._evaluate(facet, ref, envelope, row, boundary)
            (gaps if isinstance(result, ContextGap) else evidence).append(result)
            try:
                _, collection, _ = self._observation(facet, envelope)
                usages[(ref.capture_id, ref.digest)] = collection.usage
            except (KeyError, TypeError, ValueError):
                # An older or clipped capture has unknown usage and no usable body.
                pass
        measured = [usages[key] for key in sorted(usages)]
        usage = ContextUsage(**{key: sum(getattr(item, key) for item in measured)
                                for key in ("requests", "pages", "items", "wire_bytes", "seconds")})
        if not self._within_limits(usage, requirements.limits):
            by_name = {facet.name: facet for facet in requirements.facets}
            gaps.extend(ContextGap(facet=item.facet, required=by_name[item.facet].required, reason="limits",
                                   capture=item.capture, observation=item.observation) for item in evidence)
            evidence = []
        status = "blocked" if any(g.required for g in gaps) else "partial" if gaps else "complete"
        manifest = ContextManifest(turn_id=scope.turn_id, session_id=scope.session_id, actor_id=scope.actor_id,
                                   actor_auth_version=actor.auth_version,
                                   scope_fingerprint=self._scope_fingerprint(scope), input_id=input_id,
                                   boundary=boundary, requirements=requirements,
                                    evidence=tuple(evidence), gaps=tuple(gaps), usage=usage, status=status)
        if redact(manifest.model_dump(mode="json"), secrets) != manifest.model_dump(mode="json"):
            raise ValueError("Manifest metadata must not contain credentials.")
        content = encoded(manifest.model_dump(mode="json"))
        root = await self.captures.budget_turn(scope.turn_id)
        name = MANIFEST_PREFIX + self.database.security.object_id(content)
        artifact_id = self.captures.artifact_id(name, self.database.security.object_id(content))
        await self._authorize(scope, input_id)
        digest = await self.objects.put(content)
        facets = {facet.name: facet for facet in requirements.facets}
        for item in (*manifest.evidence, *manifest.gaps):
            ref = item.capture
            if ref is None:
                continue
            envelope, row = await self._capture(scope, input_id, ref)
            observed = self._evaluate(facets[item.facet], ref, envelope, row, boundary)
            if (isinstance(item, ContextGap) and item.reason == "limits"
                    and not self._within_limits(usage, requirements.limits) and isinstance(observed, ContextEvidence)):
                observed = ContextGap(facet=item.facet, required=item.required, reason="limits",
                                      capture=observed.capture, observation=observed.observation)
            if observed != item:
                raise ValueError("The source observation changed before manifest admission.")
        if (await self.captures.budget_turn(scope.turn_id)).id != root.id:
            raise PermissionError("The source's generated assignment changed.")
        async with self.database.sessions.begin() as db:
            await db.execute(update(Turn).where(Turn.id == root.id).values(status=Turn.status))
            await self._authorize_in(db, scope, input_id)
            current_actor = await db.get(User, scope.actor_id)
            if current_actor is None or current_actor.auth_version != manifest.actor_auth_version:
                raise PermissionError("The requester changed before manifest admission.")
            existing = await db.get(Artifact, artifact_id)
            if existing is None:
                count, used = (await db.execute(select(func.count(), func.coalesce(func.sum(Artifact.size), 0)).where(
                    Artifact.turn_id == root.id, Artifact.name.startswith(SOURCE_CAPTURE_PREFIX),
                ))).one()
                if count >= self.database.settings.source_turn_captures or used + len(content) > self.database.settings.source_turn_bytes:
                    raise ValueError("The root source capture budget is exhausted.")
                db.add(retained_artifact(artifact_id=artifact_id, session_id=root.session_id, turn_id=root.id,
                                         name=name, digest=digest, content=content))
            elif (existing.digest, existing.size, existing.content_hash) != (
                digest, len(content), hashlib.sha256(content).hexdigest()
            ):
                raise ValueError("The manifest index is inconsistent.")
            await self._authorize_in(db, scope, input_id)
            # Run after the last awaited admission query while the root fence is held.
            self._check_evidence_freshness(manifest)
        await self._authorize(scope, input_id)
        self._check_evidence_freshness(manifest)
        return ManifestRef(artifact_id=artifact_id, digest=digest, sha256=hashlib.sha256(content).hexdigest(),
                           bytes=len(content))

    async def _load_manifest(self, scope: RunScope, input_id: str, manifest_ref: ManifestRef, *,
                             boundary: Boundary) -> tuple[ManifestRef, ContextManifest]:
        ref = ManifestRef.model_validate(
            manifest_ref.model_dump(mode="json") if isinstance(manifest_ref, ManifestRef) else manifest_ref
        )
        await self._authorize(scope, input_id)
        root = await self.captures.budget_turn(scope.turn_id)
        async with self.database.sessions() as db:
            row = await db.get(Artifact, ref.artifact_id)
            if (row is None or row.turn_id != root.id or row.session_id != root.session_id
                    or not row.name.startswith(MANIFEST_PREFIX)
                    or (row.digest, row.content_hash, row.size) != (ref.digest, ref.sha256, ref.bytes)):
                raise HTTPException(410, "The exact manifest is unavailable.")
        try:
            raw = await self.objects.get(ref.digest)
            if len(raw) != ref.bytes or hashlib.sha256(raw).hexdigest() != ref.sha256:
                raise ValueError("Manifest integrity check failed.")
            manifest = ContextManifest.model_validate_json(raw)
            identity = self.database.security.object_id(raw)
            if (row.name != MANIFEST_PREFIX + identity
                    or row.id != self.captures.artifact_id(row.name, identity)):
                raise ValueError("Manifest identity mismatch.")
        except (OSError, ValueError, ValidationError, InvalidToken, ClientError, BotoCoreError) as error:
            raise HTTPException(410, "The retained manifest is damaged or missing.") from error
        if (manifest.turn_id, manifest.session_id, manifest.actor_id, manifest.input_id, manifest.boundary) != (
            scope.turn_id, scope.session_id, scope.actor_id, input_id, boundary
        ):
            raise PermissionError("The manifest binding changed.")
        if manifest.scope_fingerprint != self._scope_fingerprint(scope):
            raise PermissionError("The manifest execution scope changed.")
        if (await self.database.user(scope.actor_id)).auth_version != manifest.actor_auth_version:
            raise PermissionError("The manifest requester's authentication changed.")
        await self._authorize(scope, input_id)
        return ref, manifest

    async def inspect(self, scope: RunScope, input_id: str, requirements: ContextRequirements,
                      manifest_ref: ManifestRef, *, boundary: Boundary) -> ContextReuseDecision:
        requirements = ContextRequirements.model_validate(
            requirements.model_dump(mode="json") if isinstance(requirements, ContextRequirements) else requirements
        )
        await self._authorize(scope, input_id)
        if boundary != "input" or any(facet.refresh != "input" for facet in requirements.facets):
            return ContextReuseDecision(status="unsupported_boundary", reasons=("unobserved_refresh_boundary",))
        ref, manifest = await self._load_manifest(scope, input_id, manifest_ref, boundary=boundary)
        if requirements != manifest.requirements:
            await self._authorize(scope, input_id)
            return ContextReuseDecision(status="replan_required", reasons=("requirements_changed",))
        facets = {facet.name: facet for facet in requirements.facets}
        reasons = []
        if not self._within_limits(manifest.usage, requirements.limits):
            reasons.append("combined_acquisition_budget_exceeded")
        for item in (*manifest.evidence, *manifest.gaps):
            if item.capture is None:
                if item.required:
                    reasons.append("required_facet_missing")
                continue
            envelope, row = await self._capture(scope, input_id, item.capture)
            observed = self._evaluate(facets[item.facet], item.capture, envelope, row, boundary)
            if observed != item:
                reasons.append("evidence_changed_or_stale")
            if isinstance(item, ContextGap) and item.required:
                reasons.append("required_facet_unavailable")
        if (await self.database.user(scope.actor_id)).auth_version != manifest.actor_auth_version:
            raise PermissionError("The manifest requester's authentication changed.")
        await self._authorize(scope, input_id)
        try:
            self._check_evidence_freshness(manifest)
        except ValueError:
            reasons.append("evidence_expired")
        return ContextReuseDecision(status="refresh_required" if reasons else "reusable", manifest=ref,
                                    evidence=manifest.evidence, gaps=manifest.gaps, reasons=tuple(reasons))

    async def _refresh_visit(self, scope: RunScope, input_id: str, requirements: ContextRequirements):
        async with self.database.sessions() as db:
            node = await self._authorize_in(db, scope, input_id)
            providers = {facet.operation.partition("_")[0] for facet in requirements.facets}
            if (scope.graph is None or len(providers) != 1 or not isinstance(node, DeterministicNode)
                    or node.operation != f"{next(iter(providers))}_context_read"):
                raise PermissionError("The active visit does not admit this context collection.")
            if not any(grant.id == node.grant_id and grant.kind in providers for grant in scope.grants):
                raise PermissionError("The collection grant is not in the active scope.")
            admission = await db.get(AgentGraphAdmission, scope.turn_id)
            turn = await db.get(Turn, scope.turn_id)
            if admission is None or turn is None:
                raise PermissionError("The admitted collection inputs are unavailable.")
            from ..agent_graph_service import _persisted_manifest

            definition = _persisted_manifest(admission.manifest)
            prior = await self.database.graphs.previous_outputs(db, scope.graph, definition)
            prompt = self.database.security.unseal(turn.prompt).decode() if turn.prompt else ""
            inputs = self.database.graphs.resolve_inputs(node, prior, prompt, definition)
            try:
                admitted = ContextRequirements.model_validate(inputs)
            except (TypeError, ValueError):
                raise PermissionError("The admitted collection inputs are invalid.") from None
            if admitted != requirements:
                raise PermissionError("The requested context does not match the admitted visit inputs.")
            visit = await db.get(AgentGraphVisit, (scope.graph.run_id, scope.graph.visit))
            identity = hashlib.sha256(f"{scope.graph.run_id}:visit:{scope.graph.visit}".encode()).hexdigest()
            reservation = await db.scalar(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == scope.graph.run_id,
                AgentGraphReservation.visit == scope.graph.visit,
                AgentGraphReservation.kind == "tool", AgentGraphReservation.identity == identity,
            ))
            if visit is None or reservation is None:
                raise PermissionError("The collection visit has not been dispatched.")
            started = datetime.fromisoformat(visit.started_at)
            if started.tzinfo is None:
                raise PermissionError("The collection visit start is unavailable.")
            return node, started

    async def refresh(self, scope: RunScope, input_id: str, requirements: ContextRequirements,
                      facet_capture_refs: dict[str, CaptureRef], *, boundary: Boundary) -> ManifestRef:
        requirements = ContextRequirements.model_validate(
            requirements.model_dump(mode="json") if isinstance(requirements, ContextRequirements) else requirements
        )
        if boundary != "input" or any(facet.refresh != "input" for facet in requirements.facets):
            raise ValueError("This refresh boundary is not observed by the active visit.")
        refs = {name: CaptureRef.model_validate(ref.model_dump(mode="json") if isinstance(ref, CaptureRef) else ref)
                for name, ref in facet_capture_refs.items()}
        node, started = await self._refresh_visit(scope, input_id, requirements)
        if scope.graph is None:
            raise PermissionError("The refresh requires an active graph visit.")
        if len({(ref.capture_id, ref.digest) for ref in refs.values()}) > 1:
            raise PermissionError("One graph visit can admit only its own collection capture.")
        for ref in refs.values():
            if (ref.turn_id, ref.run_id, ref.call_id) != (scope.turn_id, scope.root_run_id, f"visit_{scope.graph.visit}"):
                raise PermissionError("The capture does not match this collection visit.")
            envelope, _ = await self._capture(scope, input_id, ref)
            try:
                invocation_start = datetime.fromisoformat(envelope.get("invocation_started_at") or "")
                invocation_finish = datetime.fromisoformat(envelope.get("invocation_finished_at") or "")
                original_request = ContextRequirements.model_validate_json(envelope["input"])
            except (KeyError, TypeError, ValueError):
                raise PermissionError("The retained collection provenance is unavailable.") from None
            if (invocation_start.tzinfo is None or invocation_finish.tzinfo is None
                    or not started <= invocation_start <= invocation_finish
                    or envelope.get("operation") != node.operation
                    or envelope.get("authority", {}).get("grant_id") != node.grant_id
                    or original_request != requirements):
                raise PermissionError("The retained collection does not match this visit and request.")
        await self._refresh_visit(scope, input_id, requirements)
        manifest = await self.prepare(scope, input_id, requirements, refs, boundary=boundary)
        await self._refresh_visit(scope, input_id, requirements)
        manifest_ref, retained = await self._load_manifest(scope, input_id, manifest, boundary=boundary)
        self._check_evidence_freshness(retained)
        return manifest_ref

    async def package(self, scope: RunScope, input_id: str, manifest_ref: ManifestRef, *,
                      boundary: Boundary, max_input_bytes: int) -> ContextPackage:
        if isinstance(max_input_bytes, bool) or not isinstance(max_input_bytes, int) or max_input_bytes <= 0:
            raise ValueError("Invalid native input budget.")
        ref, manifest = await self._load_manifest(scope, input_id, manifest_ref, boundary=boundary)
        if manifest.status == "blocked" or any(g.required for g in manifest.gaps):
            raise ValueError("Required context is unavailable.")
        if not self._within_limits(manifest.usage, manifest.requirements.limits):
            raise ValueError("The combined acquisition budget is exhausted.")
        facets = {facet.name: facet for facet in manifest.requirements.facets}
        payload = []
        document = {"manifest": manifest.model_dump(mode="json"), "manifest_ref": ref.model_dump(mode="json"),
                    "evidence": payload}
        size = len(encoded(document))
        maximum = min(max_input_bytes, manifest.requirements.native_input_bytes)
        if size > maximum:
            raise ValueError("The native input budget is exhausted.")
        for gap in manifest.gaps:
            if gap.capture is not None:
                envelope, capture_row = await self._capture(scope, input_id, gap.capture)
                observed = self._evaluate(facets[gap.facet], gap.capture, envelope, capture_row, boundary)
                if observed != gap:
                    raise ValueError("The retained gap evidence is inconsistent.")
        for evidence in manifest.evidence:
            envelope, capture_row = await self._capture(scope, input_id, evidence.capture)
            observed = self._evaluate(facets[evidence.facet], evidence.capture, envelope, capture_row, boundary)
            if observed != evidence:
                raise ValueError("The retained evidence is stale or inconsistent.")
            _, _, observation = self._observation(facets[evidence.facet], envelope)
            entry = {"facet": evidence.facet, "content": observation.body}
            size += len(encoded(entry)) + bool(payload)
            if size > maximum:
                raise ValueError("The native input budget is exhausted.")
            payload.append(entry)
        if (await self.database.user(scope.actor_id)).auth_version != manifest.actor_auth_version:
            raise PermissionError("The manifest requester's authentication changed.")
        await self._authorize(scope, input_id)
        content = encoded(document)
        if len(content) != size or len(content) > maximum:
            raise ValueError("The native input budget is exhausted.")
        package = ContextPackage(manifest=ref, content=content.decode(), bytes=len(content),
                                 sha256=hashlib.sha256(content).hexdigest())
        # This is the final synchronous release fence after all awaited checks.
        self._check_evidence_freshness(manifest)
        return package
