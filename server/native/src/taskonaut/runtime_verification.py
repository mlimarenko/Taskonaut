"""Privileged operator evidence admission and host-computed target verification.

Only the native installer command admits a protected hash-pinned observation.
Models can read its content-free projection, but cannot upload observations or
mint receipts. One union of self, deployment and operation observations enters
through :func:`verify_operator`; that ingress refuses an observation whose kind
does not match the admitted candidate subject.
"""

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
from sqlalchemy import select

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


_OPERATOR_EVIDENCE = TypeAdapter(OperatorEvidence)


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


def deployment_binding(value: Submission, observation: DeploymentObservation) -> None:
    terms = value.scope.goal_contract.terms if value.scope.goal_contract else None
    subject = value.candidate.subject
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
    completion = terms.review_completion
    if completion is not None and not set(completion.checks) <= {item.check for item in observation.behavior}:
        raise PermissionError("The deployment observation omits required review completion checks.")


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
        deployment_binding(value, observation)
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


async def verified_observation(service: AcceptanceService, data: dict) -> OperatorObservation:
    """Bind the normalized observation to the exact file admitted by the operator."""
    from .runtime_operator import InstallationError, parse_runtime_evidence

    try:
        raw = await service.objects.get(data["evidence_object"])
        if hashlib.sha256(raw).hexdigest() != data["evidence_sha256"]:
            raise ValueError
        observation = _OPERATOR_EVIDENCE.validate_python(parse_runtime_evidence(raw))
        if canonical(observation.model_dump(mode="json")) != canonical(data["observation"]):
            raise ValueError
        return observation
    except (InstallationError, KeyError, ValueError, TypeError, OSError, InvalidToken, ClientError) as error:
        raise PermissionError("The original operator evidence is missing or inconsistent.") from error


def same_deployment(first: DeploymentObservation, later: DeploymentObservation) -> bool:
    return first.model_copy(update={
        "observation_id": later.observation_id, "collected_at": later.collected_at,
    }) == later


async def deployment_history(service, db, original, data, first: DeploymentObservation):
    """Follow immutable object links; a gap or a conflicting observation ends the proof."""
    from .acceptance_service import identity

    links = list(await db.scalars(select(AcceptanceRecord).where(
        AcceptanceRecord.submission_id == original.submission_id, AcceptanceRecord.kind == "deployment_confirmation",
    ).limit(257)))
    if len(links) > 256:
        raise PermissionError("The deployment confirmation limit was exceeded.")
    previous = original
    observation = first
    admitted = datetime.fromisoformat(data["verified_at"])
    if not first.fresh(admitted) or data["binding"] != binding(service).model_dump(mode="json"):
        raise PermissionError("The original deployment admission is invalid.")
    history = {first.observation_id: (original, first, admitted, data["evidence_sha256"])}
    by_parent = {row.identity: row for row in links}
    while by_parent:
        link = by_parent.pop(previous.object_id, None)
        if link is None or link.id != identity(original.submission_id, "deployment_confirmation", previous.object_id):
            raise PermissionError("The deployment confirmation chain is incomplete.")
        stored = json.loads(await service.objects.get(link.object_id))
        current = await verified_observation(service, stored)
        verified = datetime.fromisoformat(stored["verified_at"])
        if (not isinstance(current, DeploymentObservation) or not same_deployment(first, current)
                or current.observation_id in history or not admitted < current.collected_at
                or not observation.fresh(verified) or not current.fresh(verified)
                or stored["previous"] != previous.object_id or stored["original"] != original.object_id
                or stored["probe"] != data["probe"] or stored["probe"]["outcome"] != "passed"
                or stored["binding"] != data["binding"] or stored["operator_uid"] != data["operator_uid"]):
            raise PermissionError("The deployment changed or its evidence expired during review.")
        history[current.observation_id] = (link, current, verified, stored["evidence_sha256"])
        previous, observation, admitted = link, current, verified
    return history


async def confirm_deployment(service, db, original, observation, owner, raw, evidence_sha256):
    data = json.loads(await service.objects.get(original.object_id))
    first = await verified_observation(service, data)
    if not isinstance(first, DeploymentObservation) or os.geteuid() != data["operator_uid"]:
        raise PermissionError("Only the original deployment operator may confirm this observation.")
    history = await deployment_history(service, db, original, data, first)
    if observation.observation_id in history:
        record, saved, _, digest = history[observation.observation_id]
        if saved == observation and digest == evidence_sha256:
            return {"submission_id": original.submission_id, "receipt_id": record.id,
                    "outcome": data["probe"]["outcome"], "duplicate": True}
        if same_deployment(first, observation):
            raise PermissionError("The operator observation identity is already in use.")
    previous, latest, admitted, _ = next(reversed(history.values()))
    unchanged = same_deployment(first, observation)
    if unchanged and (len(history) > 256 or observation.collected_at <= admitted):
        raise PermissionError("A new deployment observation after the previous admission is required.")
    if unchanged:
        outcome, gap, extra = await target_probe(service, observation, owner)
        probe = {"kind": observation.kind, "outcome": outcome, "gap": gap, **extra}
    else:
        probe = {"kind": observation.kind, "outcome": "failed", "gap": "deployment_changed"}
    raw_id = await service.objects.put(raw)
    await authority(service, db, observation)
    verified = datetime.now(UTC)
    if not latest.fresh(verified) or not observation.fresh(verified):
        raise PermissionError("A deployment confirmation cannot bridge a stale observation.")
    # Persist a contrary observation under the same lock instead of rolling it back on refusal.
    matches = probe == data["probe"] and probe["outcome"] == "passed"
    link = await service.record(db, original.submission_id, "deployment_confirmation", previous.object_id, {
        "original": original.object_id, "previous": previous.object_id, "probe": probe,
        "binding": data["binding"], "operator_uid": os.geteuid(), "verified_at": verified.isoformat(),
        "observation": observation.model_dump(mode="json"), "evidence_object": raw_id,
        "evidence_sha256": evidence_sha256,
    })
    return {"submission_id": original.submission_id, "receipt_id": link.id,
            "outcome": "passed" if matches else "failed", "duplicate": False}


async def verify_operator(service: AcceptanceService, evidence_path, evidence_sha256: str) -> dict[str, Any]:
    from .runtime_operator import parse_runtime_evidence, read_pinned_bytes

    # File protection + installer command authority authenticate admission, not
    # model validation, a receipt-shaped JSON object, or its caller's claims.
    raw = read_pinned_bytes(evidence_path, evidence_sha256)
    observation: OperatorObservation = _OPERATOR_EVIDENCE.validate_python(parse_runtime_evidence(raw))
    async with service.database.sessions.begin() as db:
        if isinstance(observation, DeploymentObservation):
            row, value, owner, dispatch, _ = await authority(service, db, observation)
        else:
            row, value, owner, dispatch = await context(service, db, observation)
        await service.database.goals.lock(db, owner, row.session_id)
        previous = await operator_record(service, db, row.id)
        completion = (isinstance(observation, DeploymentObservation) and value.scope.goal_contract is not None
                      and value.scope.goal_contract.terms.review_completion is not None)
        if previous is not None and completion:
            await authority(service, db, observation)
            return await confirm_deployment(service, db, previous, observation, owner, raw, evidence_sha256)
        await context(service, db, observation, final=True)
        if previous is not None:
            retained = json.loads(await service.objects.get(previous.object_id))
            if await verified_observation(service, retained) != observation or retained["evidence_sha256"] != evidence_sha256:
                raise PermissionError("This candidate already has a different immutable operator observation.")
            return {"submission_id": row.id, "receipt_id": previous.id, "outcome": retained["probe"]["outcome"], "duplicate": True}
    configured = binding(service)
    outcome, gap, extra = await target_probe(service, observation, owner)
    probe = {"kind": observation.kind, "outcome": outcome, "gap": gap, **extra}
    async with service.database.sessions.begin() as db:
        row, _value, current_owner, dispatch = await context(service, db, observation)
        await service.database.goals.lock(db, current_owner, row.session_id)
        await context(service, db, observation, final=True)
        if completion and (previous := await operator_record(service, db, row.id)) is not None:
            return await confirm_deployment(service, db, previous, observation, current_owner, raw, evidence_sha256)
        record = await service.record(db, row.id, "operator_runtime", "verification", {
            "kind": observation.kind, "basis": "operator_attested_main_session_and_host_artifact_materialization",
            "operator_uid": os.geteuid(), "native_owner_basis": "operator_attested_main_session",
            "binding": configured.model_dump(mode="json"), "evidence_sha256": evidence_sha256,
            "evidence_object": await service.objects.put(raw),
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


def covering_observation(history, at: datetime):
    for record, observation, admitted, _ in reversed(history.values()):
        if admitted <= at:
            if observation.fresh(at):
                return record.object_id
            break
    raise PermissionError("The deployment observation is stale or does not cover this decision.")


async def retained(service: AcceptanceService, db: AsyncSession, row: AcceptanceSubmission, value: Submission,
                   *, settlement=None):
    record = await operator_record(service, db, row.id)
    if record is None:
        return None
    data = json.loads(await service.objects.get(record.object_id))
    if data.get("binding") != binding(service).model_dump(mode="json"):
        raise PermissionError("The operator-owned release/scenario binding changed after verification.")
    observation = await verified_observation(service, data)
    del data["evidence_object"]
    if (isinstance(observation, DeploymentObservation) and value.scope.goal_contract
            and value.scope.goal_contract.terms.review_completion is not None):
        history = await deployment_history(service, db, record, data, observation)
        latest, observation, admitted, _ = next(reversed(history.values()))
        if admitted > datetime.now(UTC):
            raise PermissionError("The deployment admission is in the future.")
        if settlement is not None and settlement.accepted and not settlement.pending:
            await service.record(db, row.id, "deployment_coverage", "settlement", {
                "decision": settlement.decision_id, "settled_at": settlement.settled_at,
                "covering": covering_observation(history, datetime.fromisoformat(settlement.settled_at)),
                "latest": latest.object_id,
            })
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
        if value.scope.goal_contract and value.scope.goal_contract.terms.review_completion is not None:
            goal = await service.check(db, row, value)
            owner = await service.database.goals.saved_actor(db, goal)
            await service.database.goals.lock(db, owner, row.session_id)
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
    observation = _OPERATOR_EVIDENCE.validate_python(data["observation"])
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


async def require_completed_deployment(
    service: AcceptanceService, db: AsyncSession, row: AcceptanceSubmission, value: Submission,
    final, owner, dispatch: AcceptanceDispatch,
) -> None:
    """Revalidate retained deployment evidence without invoking the active-goal admission path."""
    from .acceptance_service import identity

    async def record(kind: str, key: str) -> tuple[AcceptanceRecord, Any]:
        record_id = identity(row.id, kind, key)
        item = await db.get(AcceptanceRecord, record_id)
        if item is None or (item.id, item.submission_id, item.kind, item.identity) != (
            record_id, row.id, kind, key,
        ):
            raise PermissionError("The completed deployment evidence is missing or conflicting.")
        return item, json.loads(await service.objects.get(item.object_id))

    try:
        terms = value.scope.goal_contract.terms if value.scope.goal_contract else None
        if (terms is None or terms.review_completion is None or value.candidate.phase != "runtime"
                or not isinstance(value.candidate.subject, DeploymentSubject)
                or final is None or not final.accepted or final.pending or final.candidate != value.candidate
                or final.submission_id != row.id or not final.settled_at
                or dispatch is None or dispatch.submission_id != row.id
                or not dispatch.reviewer_session_id or not dispatch.reviewer_turn_id
                or not await service.matches_final_summary(db, final)):
            raise PermissionError("The completed deployment decision is unavailable.")
        configured = binding(service)
        operator_record_row, data = await record("operator_runtime", "verification")
        if (not isinstance(data, dict) or set(data) != {
                "kind", "basis", "operator_uid", "native_owner_basis", "binding",
                "evidence_sha256", "evidence_object", "observation", "verified_at", "probe",
            } or data["kind"] != "deployment"
                or data["basis"] != "operator_attested_main_session_and_host_artifact_materialization"
                or data["native_owner_basis"] != "operator_attested_main_session"
                or type(data["operator_uid"]) is not int or data["operator_uid"] < 0
                or data["binding"] != configured.model_dump(mode="json")):
            raise PermissionError("The retained operator evidence or binding changed.")
        observation = await verified_observation(service, data)
        if not isinstance(observation, DeploymentObservation):
            raise PermissionError("The retained operator evidence is not a deployment.")
        reviewer = ReviewerIdentity(principal_id=f"agent:{dispatch.reviewer_session_id}",
                                    session_id=dispatch.reviewer_session_id)
        if ((observation.submission_id, observation.candidate, observation.input_id,
             observation.reviewer, observation.reviewer_turn_id, observation.owner_id,
             observation.owner_auth_version) != (
                row.id, value.candidate, row.input_id, reviewer, dispatch.reviewer_turn_id,
                owner.id, owner.auth_version,
            ) or observation.observer.principal_id != configured.operator_principal_id
                or any(identity_.principal_id == implementer.principal_id
                       or identity_.session_id == implementer.session_id
                       for identity_ in (reviewer, observation.observer) for implementer in value.implementers)):
            raise PermissionError("The retained operator evidence has different authority.")
        deployment_binding(value, observation)
        now = datetime.now(UTC)
        verified_at = datetime.fromisoformat(data["verified_at"])
        settled_at = datetime.fromisoformat(final.settled_at)
        if (verified_at.tzinfo is None or settled_at.tzinfo is None
                or not observation.fresh(verified_at) or not verified_at <= settled_at <= now):
            raise PermissionError("The completed deployment evidence is stale or has inconsistent times.")
        history = await deployment_history(service, db, operator_record_row, data, observation)
        coverage_row, coverage = await record("deployment_coverage", "settlement")
        if (coverage != {
                "decision": final.decision_id, "settled_at": final.settled_at,
                "covering": covering_observation(history, settled_at),
                "latest": covering_observation(history, now),
            } or not settled_at <= datetime.fromisoformat(coverage_row.created_at) <= now):
            raise PermissionError("The deployment confirmation does not cover the settled decision.")
        outcome, gap, extra = await target_probe(service, observation, owner)
        if data["probe"] != {"kind": "deployment", "outcome": outcome, "gap": gap, **extra} or outcome != "passed":
            raise PermissionError("The completed deployment behavior or artifact is not confirmed.")
        read, read_data = await record("material_read", identity(dispatch.reviewer_turn_id, operator_record_row.object_id))
        if read_data != {"turn_id": dispatch.reviewer_turn_id, "material_object": operator_record_row.object_id}:
            raise PermissionError("The assigned reviewer did not read this runtime material.")

        target_row, target_data = await record("runtime", "verified")
        execution_row, execution_data = await record("runtime", "executed")
        common = {"candidate": value.candidate, "issuer": "taskonaut:operator-verified-target",
                  "evidence_reference": operator_record_row.object_id, "outcome": "passed"}
        expected_target = DeploymentReceipt(
            receipt_id=target_row.id, **common, target=observation.target, source_sha=observation.source_sha,
            manifest_digest=observation.manifest_digest, artifact_digest=observation.artifact_digest,
            generation=observation.generation, data_preserved=observation.data_preserved,
            recovery=observation.recovery,
        )
        expected_execution = ExecutionReceipt(
            receipt_id=execution_row.id, **common, target=observation.target, entrypoints=observation.entrypoints,
        )
        runtime_records = list(await db.scalars(select(AcceptanceRecord.id).where(
            AcceptanceRecord.submission_id == row.id, AcceptanceRecord.kind == "runtime",
        )))
        if (DeploymentReceipt.model_validate_json(json.dumps(target_data)) != expected_target
                or ExecutionReceipt.model_validate_json(json.dumps(execution_data)) != expected_execution
                or set(runtime_records) != {target_row.id, execution_row.id}
                or final.receipt_references.count(target_row.id) != 1
                or final.receipt_references.count(execution_row.id) != 1):
            raise PermissionError("The final decision does not bind the exact deployment and execution receipts.")
        times = [datetime.fromisoformat(item.created_at)
                 for item in (operator_record_row, read, target_row, execution_row)]
        if any(time.tzinfo is None for time in times) or not (
            verified_at <= times[0] <= times[1] <= settled_at
            and times[1] <= times[2] <= settled_at and times[1] <= times[3] <= settled_at
        ):
            raise PermissionError("The completed deployment evidence order is inconsistent.")
        if covering_observation(history, datetime.now(UTC)) != coverage["latest"]:
            raise PermissionError("The deployment observation expired while checking the tracker evidence.")
    except PermissionError:
        raise
    except (ValueError, TypeError, KeyError, OSError, UnicodeError, InvalidToken, ClientError) as error:
        raise PermissionError("The completed deployment evidence is unreadable or invalid.") from error
