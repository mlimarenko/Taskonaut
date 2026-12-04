"""Privileged operator evidence admission and host-computed target verification.

Only the native installer command admits a protected hash-pinned observation.
Models can read its content-free projection, but cannot upload observations or
mint receipts. One union of self, deployment and operation observations enters
through :func:`verify_operator`; that ingress refuses an observation whose kind
does not match the admitted candidate subject.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from botocore.exceptions import ClientError
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import TypeAdapter

from .acceptance import (
    DeploymentReceipt,
    ExecutionReceipt,
    OperationReceipt,
    ReviewerIdentity,
    RuntimeReceipt,
)
from .acceptance_contracts import DeploymentSubject, GitSubject, OperationSubject
from .acceptance_models import AcceptanceDispatch, AcceptanceRecord
from .goal_contracts import OPERATOR_VERIFICATION_PHASES
from .models import Session, Turn
from .runtime_verification_contracts import (
    DeploymentObservation,
    InstallationObservation,
    OperationObservation,
    OperatorEvidence,
    OperatorObservation,
    OperatorRuntimeObservation,
    SelfRuntimeBinding,
)

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .acceptance_models import AcceptanceSubmission
    from .acceptance_service import AcceptanceService, Submission


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def binding(service: AcceptanceService) -> SelfRuntimeBinding:
    value = service.database.settings.self_runtime_binding
    if value is None:
        raise PermissionError("The operator-owned self-installation verification binding is missing.")
    return value


def runtime(service: AcceptanceService):
    materialization = service.database.artifact_materialization
    if materialization is None:
        raise PermissionError("The native artifact materialization service is unavailable.")
    return materialization.runtime


async def installation(service: AcceptanceService, db: AsyncSession, expected, *, final: bool) -> InstallationObservation:
    from .runtime_operator import current_installation

    return InstallationObservation.model_validate(await current_installation(runtime(service), expected, db=db, final=final))


def matching_binding(value: Submission, configured: SelfRuntimeBinding) -> None:
    terms = value.scope.goal_contract.terms if value.scope.goal_contract else None
    subject = value.candidate.subject
    expected = terms.runtime_requirement if terms else None
    if value.candidate.phase not in {"runtime", "runnable"} or not isinstance(subject, GitSubject) or expected is None or (
        subject.origin, subject.project_id, subject.sha, expected.target, expected.artifact_id, expected.source_sha
    ) != (
        configured.origin, configured.project_id, configured.source_sha,
        configured.target, configured.artifact_id, configured.source_sha,
    ):
        raise PermissionError("The current candidate does not match the operator-owned release/target binding.")


def image_digest(image_id: str) -> str:
    match = re.fullmatch(r"(?:(?:docker-pullable://)?[A-Za-z0-9._:/-]+@|containerd://)?(sha256:[0-9a-f]{64})", image_id)
    if match is None:
        raise PermissionError("An actual immutable running-container imageID is required.")
    return match[1]


async def authority(
    service: AcceptanceService, db: AsyncSession, observation: OperatorObservation,
) -> tuple[AcceptanceSubmission, Submission, Any, AcceptanceDispatch, SelfRuntimeBinding]:
    """Server-derived admission, assignment and current-owner authority for any observation."""
    row, value = await service.load(db, observation.submission_id)
    goal = await service.check(db, row, value)
    configured = binding(service)
    dispatch = await db.get(AcceptanceDispatch, row.id)
    if dispatch is None or not dispatch.reviewer_turn_id or not dispatch.reviewer_session_id:
        raise PermissionError("A host-assigned independent reviewer is required before verification.")
    reviewer = ReviewerIdentity(principal_id=f"agent:{dispatch.reviewer_session_id}", session_id=dispatch.reviewer_session_id)
    owner = await service.database.goals.saved_actor(db, goal)
    if (observation.candidate, observation.input_id, observation.reviewer, observation.reviewer_turn_id) != (
        value.candidate, row.input_id, reviewer, dispatch.reviewer_turn_id,
    ) or (observation.owner_id, observation.owner_auth_version) != (owner.id, owner.auth_version):
        raise PermissionError("Runtime verification input, assignment or current owner authority changed.")
    if any(
        identity.principal_id == implementer.principal_id or identity.session_id == implementer.session_id
        for identity in (reviewer, observation.observer) for implementer in value.implementers
    ) or observation.observer.principal_id != configured.operator_principal_id:
        raise PermissionError("Runtime verification requires the configured independent operator and reviewer.")
    if not observation.fresh(datetime.now(UTC)):
        raise PermissionError("The operator observation is not fresh (maximum age 60 seconds).")
    return row, value, owner, dispatch, configured


async def context(
    service: AcceptanceService, db: AsyncSession, observation: OperatorObservation, *, final: bool = False,
) -> tuple[AcceptanceSubmission, Submission, Any, AcceptanceDispatch]:
    """Refuse an observation that does not describe exactly the admitted candidate."""
    row, value, owner, dispatch, configured = await authority(service, db, observation)
    terms = value.scope.goal_contract.terms if value.scope.goal_contract else None
    subject = value.candidate.subject
    if isinstance(observation, OperatorRuntimeObservation):
        if configured.probe_owner_id != owner.id:
            raise PermissionError("Self-installation verification requires the configured probe owner.")
        matching_binding(value, configured)
        if (observation.target, observation.scenario, observation.cluster, observation.namespace,
            observation.release_source_sha, observation.release_artifact_id) != (
            configured.target, configured.scenario, configured.cluster, configured.namespace,
            configured.source_sha, configured.artifact_id,
        ):
            raise PermissionError("The operator observation identifies a foreign release, scenario or installation.")
        current = await installation(service, db, observation.installation.roles, final=final)
        if observation.installation != current or (current.installation_id, current.revision) != (
            configured.installation_id, configured.source_sha,
        ):
            raise PermissionError("The current native installation generation, source or role owner changed.")
        roles = {role.native_owner.role: role for role in observation.roles}
        if len(roles) != 4 or set(roles) != {role.role for role in current.roles} or len({role.pod_uid for role in roles.values()}) != 4:
            raise PermissionError("Exactly one actual Pod/container per native role is required.")
        for native in current.roles:
            actual = roles[native.role]
            if actual.native_owner != native or image_digest(actual.image_id) != configured.artifact_id:
                raise PermissionError("Actual role owner/imageID does not match the current native owner and release.")
    elif isinstance(observation, DeploymentObservation):
        expected = terms.deployment if terms else None
        if value.candidate.phase not in {"runtime", "runnable"} or not isinstance(subject, DeploymentSubject):
            raise PermissionError("This observation does not describe the admitted deployment candidate.")
        if expected is None:
            raise PermissionError("The owner deployment terms are missing.")
        pinned = (expected.target, expected.source_sha, expected.manifest_digest, expected.artifact_digest)
        if (subject.target, subject.source_sha, subject.manifest_digest, subject.artifact_digest) != pinned or (
            observation.target, observation.source_sha, observation.manifest_digest, observation.artifact_digest,
        ) != pinned:
            raise PermissionError("The deployment observation names a foreign target, source, manifest or artifact.")
        if observation.generation < expected.minimum_generation:
            raise PermissionError("The observed deployment generation is older than the owner minimum.")
        if observation.recovery != expected.recovery_outcome:
            raise PermissionError("The observed recovery outcome does not match the owner deployment terms.")
    elif isinstance(observation, OperationObservation):
        expected = terms.operation if terms else None
        if value.candidate.phase != "operation" or not isinstance(subject, OperationSubject):
            raise PermissionError("This observation does not describe the admitted operation candidate.")
        if expected is None:
            raise PermissionError("The owner operation terms are missing.")
        pinned = (expected.resource, expected.intent_digest, expected.observed_state_digest)
        if (subject.resource, subject.intent_digest, subject.observed_state_digest) != pinned or (
            observation.resource, observation.intent_digest, observation.observed_state_digest,
        ) != pinned:
            raise PermissionError("The operation observation names a foreign resource, intent or observed state.")
    else:  # pragma: no cover - the discriminated union admits no other variant
        raise PermissionError("Unknown operator observation kind.")
    if not observation.fresh(datetime.now(UTC)):
        raise PermissionError("The operator observation is not fresh (maximum age 60 seconds).")
    return row, value, owner, dispatch


async def operator_record(service: AcceptanceService, db: AsyncSession, submission_id: str) -> AcceptanceRecord | None:
    from .acceptance_service import identity

    return await db.get(AcceptanceRecord, identity(submission_id, "operator_runtime", "verification"))


async def target_probe(
    service: AcceptanceService, observation: OperatorObservation, owner: Any,
) -> tuple[str, str | None, dict[str, Any]]:
    """Host-side content checks; identity was already fixed by :func:`context`."""
    if isinstance(observation, OperatorRuntimeObservation):
        configured = binding(service)
        materialization = service.database.artifact_materialization
        if materialization is None:
            raise PermissionError("The native artifact materialization service is unavailable.")
        outcome, gap, digest, size = "failed", None, None, None
        try:
            materialized = await materialization.materialize(
                owner, configured.probe_artifact_id, maximum_bytes=configured.expected_bytes,
            )
            digest, size = hashlib.sha256(materialized.content).hexdigest(), len(materialized.content)
            if (digest, size) == (configured.expected_sha256, configured.expected_bytes):
                outcome = "passed"
            else:
                gap = "artifact_content_mismatch"
        except HTTPException:
            gap = "artifact_authorization_or_size_refused"
        except (OSError, ValueError, InvalidToken, ClientError):
            gap = "artifact_material_unavailable"
        return outcome, gap, {
            "scenario": configured.scenario, "artifact_id": configured.probe_artifact_id,
            "sha256": digest, "size": size,
        }
    assert isinstance(observation, (DeploymentObservation, OperationObservation))
    unmet = sorted(item.check for item in observation.behavior if not item.satisfied)
    if unmet:
        return "failed", "behavior_unmet:" + ",".join(unmet), {}
    if isinstance(observation, DeploymentObservation):
        try:
            await service.objects.get(observation.artifact_digest)
        except (OSError, ValueError, InvalidToken, ClientError):
            return "failed", "artifact_missing", {}
        return "passed", None, {
            "target": observation.target, "artifact_digest": observation.artifact_digest,
            "generation": observation.generation, "manifest_digest": observation.manifest_digest,
        }
    return "passed", None, {
        "resource": observation.resource, "intent_digest": observation.intent_digest,
        "observed_state_digest": observation.observed_state_digest,
    }


async def verify_operator(service: AcceptanceService, evidence_path, evidence_sha256: str) -> dict[str, Any]:
    from .runtime_operator import read_runtime_evidence

    # File protection + installer command authority authenticate admission, not
    # model validation, a receipt-shaped JSON object, or its caller's claims.
    observation: OperatorObservation = TypeAdapter(OperatorEvidence).validate_python(
        read_runtime_evidence(evidence_path, evidence_sha256),
    )
    async with service.database.sessions.begin() as db:
        row, _value, owner, dispatch = await context(service, db, observation)
        await service.database.goals.lock(db, owner, row.session_id)
        await context(service, db, observation, final=True)
        previous = await operator_record(service, db, row.id)
        if previous is not None:
            retained = json.loads(await service.objects.get(previous.object_id))
            if retained["evidence_sha256"] != evidence_sha256 or retained["observation"] != observation.model_dump(mode="json"):
                raise PermissionError("This candidate already has a different immutable operator observation.")
            return {"submission_id": row.id, "receipt_id": previous.id, "outcome": retained["probe"]["outcome"], "duplicate": True}
    configured = binding(service)
    outcome, gap, extra = await target_probe(service, observation, owner)
    probe = {"kind": observation.kind, "outcome": outcome, "gap": gap, **extra}
    async with service.database.sessions.begin() as db:
        row, _value, current_owner, dispatch = await context(service, db, observation)
        await service.database.goals.lock(db, current_owner, row.session_id)
        await context(service, db, observation, final=True)
        record = await service.record(db, row.id, "operator_runtime", "verification", {
            "kind": observation.kind, "basis": "operator_attested_main_session_and_host_artifact_materialization",
            "operator_uid": os.geteuid(), "native_owner_basis": "operator_attested_main_session",
            "binding": configured.model_dump(mode="json"), "evidence_sha256": evidence_sha256,
            "observation": observation.model_dump(mode="json"), "verified_at": datetime.now(UTC).isoformat(),
            "probe": probe,
        })
        # Reviewers are assigned but not dispatched until authenticated target
        # and host behavior evidence exists. This adds no extra model role.
        reviewer_turn = await db.get(Turn, dispatch.reviewer_turn_id)
        reviewer_session = await db.get(Session, dispatch.reviewer_session_id)
        if reviewer_turn is not None and reviewer_turn.status == "waiting":
            reviewer_turn.status = "queued"
            if reviewer_session is not None:
                reviewer_session.status = "queued"
        return {"submission_id": row.id, "receipt_id": record.id, "outcome": outcome, "duplicate": False}


async def retained(service: AcceptanceService, db: AsyncSession, row: AcceptanceSubmission, value: Submission):
    record = await operator_record(service, db, row.id)
    if record is None:
        return None
    data = json.loads(await service.objects.get(record.object_id))
    if data.get("binding") != binding(service).model_dump(mode="json"):
        raise PermissionError("The operator-owned release/scenario binding changed after verification.")
    observation = TypeAdapter(OperatorEvidence).validate_python(data["observation"])
    current, current_value, _owner, _dispatch = await context(service, db, observation, final=True)
    if current.id != row.id or current_value != value:
        raise PermissionError("Runtime evidence belongs to a different current submission.")
    return record, data


async def material(service: AcceptanceService, scope) -> str:
    from .acceptance_service import identity

    await service.database.authorize_scope(scope)
    async with service.database.sessions.begin() as db:
        dispatch = await service.authorize_reviewer(db, scope)
        if dispatch is None:
            raise PermissionError("Only the assigned reviewer may consume runtime verification.")
        row, value = await service.load(db, dispatch.submission_id)
        if value.candidate.phase not in OPERATOR_VERIFICATION_PHASES:
            raise PermissionError("The assigned review phase does not require runtime verification.")
        selected = await retained(service, db, row, value)
        if selected is None:
            raise PermissionError("Independent operator runtime verification is still missing.")
        record, data = selected
        await service.database.authorize_scope(scope, db=db)
        await service.authorize_reviewer(db, scope)
        await service.record(db, row.id, "material_read", identity(scope.turn_id, record.object_id), {
            "turn_id": scope.turn_id, "material_object": record.object_id,
        })
        return canonical(data)


async def receipt(service: AcceptanceService, db: AsyncSession, row: AcceptanceSubmission, value: Submission):
    from .acceptance_service import identity

    selected = await retained(service, db, row, value)
    if selected is None:
        return []
    record, data = selected
    dispatch = await db.get(AcceptanceDispatch, row.id)
    if dispatch is None or dispatch.reviewer_turn_id is None:
        raise PermissionError("The assigned runtime reviewer is unavailable.")
    read = await db.get(AcceptanceRecord, identity(row.id, "material_read", identity(dispatch.reviewer_turn_id, record.object_id)))
    if read is None or json.loads(await service.objects.get(read.object_id)) != {
        "turn_id": dispatch.reviewer_turn_id, "material_object": record.object_id,
    }:
        raise PermissionError("The assigned reviewer has not consumed the retained runtime observation.")
    observation = TypeAdapter(OperatorEvidence).validate_python(data["observation"])
    outcome = data["probe"]["outcome"]
    common = {
        "candidate": value.candidate, "issuer": "taskonaut:operator-verified-target",
        "evidence_reference": record.object_id, "outcome": outcome,
    }
    if isinstance(observation, DeploymentObservation):
        target_receipt = DeploymentReceipt(
            receipt_id=identity(row.id, "runtime", "verified"), **common,
            target=observation.target, source_sha=observation.source_sha,
            manifest_digest=observation.manifest_digest, artifact_digest=observation.artifact_digest,
            generation=observation.generation, data_preserved=observation.data_preserved,
            recovery=observation.recovery,
        )
    elif isinstance(observation, OperationObservation):
        target_receipt = OperationReceipt(
            receipt_id=identity(row.id, "runtime", "verified"), **common,
            resource=observation.resource, intent_digest=observation.intent_digest,
            observed_state_digest=observation.observed_state_digest,
        )
    else:
        configured = binding(service)
        target_receipt = RuntimeReceipt(
            receipt_id=identity(row.id, "runtime", "verified"), **common,
            target=configured.target, artifact_id=configured.artifact_id, artifact_source_sha=configured.source_sha,
        )
    await service.record(db, row.id, "runtime", "verified", target_receipt.model_dump(mode="json"))
    entrypoints = (
        tuple(sorted({role.native_owner.role for role in observation.roles}))
        if isinstance(observation, OperatorRuntimeObservation)
        else observation.entrypoints
    )
    if not entrypoints:
        return [target_receipt]
    target = (
        observation.target if isinstance(observation, DeploymentObservation)
        else observation.resource if isinstance(observation, OperationObservation)
        else binding(service).target
    )
    execution = ExecutionReceipt(
        receipt_id=identity(row.id, "runtime", "executed"), **common,
        target=target, entrypoints=entrypoints,
    )
    await service.record(db, row.id, "runtime", "executed", execution.model_dump(mode="json"))
    return [target_receipt, execution]
