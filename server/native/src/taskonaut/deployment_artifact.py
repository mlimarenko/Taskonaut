"""Host materialization of a deployment artifact for a settled source review."""

import asyncio
import hashlib
import json
from typing import TYPE_CHECKING

from app.connector_errors import ConnectorError
from app.integrations.gitlab import DeploymentArtifactLocator
from botocore.exceptions import ClientError
from cryptography.fernet import InvalidToken
from pydantic import Field

from .acceptance_contracts import AcceptanceValue, CommitSHA, Digest
from .acceptance_models import AcceptanceRecord
from .acceptance_service import identity
from .goal_models import Goal
from .integrations.youtrack_delivery import confirmed_direct_source_review_settlement

if TYPE_CHECKING:
    from .integrations.youtrack_delivery import DirectSourceReviewSettlement


class DeploymentArtifactRequest(DeploymentArtifactLocator, AcceptanceValue):
    submission_id: Digest


class ProducerArtifact(DeploymentArtifactRequest):
    job_id: int = Field(gt=0, strict=True)
    source_sha: CommitSHA
    content_sha256: Digest
    size: int = Field(gt=0, strict=True)
    artifact_digest: Digest


class DeploymentArtifactReceipt(ProducerArtifact):
    manifest_digest: Digest


def _require_pipeline(source: DirectSourceReviewSettlement, request: DeploymentArtifactRequest) -> None:
    if source.policy.default_branch_push is not None and request.pipeline_id != source.observation["pipeline"]["id"]:
        raise PermissionError("The pipeline does not match the reviewed push.")


def _manifest(source: DirectSourceReviewSettlement, artifact: ProducerArtifact) -> dict:
    return {
        "artifact": artifact.model_dump(mode="json"),
        "owner_id": source.owner_id, "session_id": source.session.id,
        "grant_id": source.subject.grant_id, "origin": source.subject.origin,
        "project_id": source.subject.project_id, "ref": source.subject.target_branch,
    }


async def require_current_review(database, db, source: DirectSourceReviewSettlement):
    session_id, actor = source.session.id, source.actor
    goal = await db.get(Goal, session_id)
    if (goal is None or goal.status != "complete" or goal.grants_key != source.value.scope.grants_key
            or (goal.generation, goal.source_turn_id, goal.owner_id, goal.auth_version) != (
                source.row.generation, source.root.id, actor.id, actor.auth_version,
            )):
        raise PermissionError("Only the current completed source review can supply a deployment artifact.")
    owner = await database.goals.saved_actor(db, goal)
    session = await database.allowed_session(db, session_id, owner, metadata_only=True)
    if (owner.role != actor.role or session.active_turn is not None or session.owner_id != actor.id
            or session.visibility != "private" or session.surface != "web" or session.deleted or session.archived):
        raise PermissionError("The private review session or its owner changed.")


async def materialize(service, actor, session_id: str, request: DeploymentArtifactRequest) -> DeploymentArtifactReceipt:
    database = service.database
    connections = database.product_connections
    if connections is None:
        raise PermissionError("Authenticated GitLab access is unavailable.")

    async def review(db):
        source = await confirmed_direct_source_review_settlement(database, db, session_id, request.submission_id, actor)
        _require_pipeline(source, request)
        await require_current_review(database, db, source)
        return source

    async with database.sessions() as db:
        source = await review(db)
        policy, grant = service.selected(source.value.scope)

    async def authorize():
        async with database.sessions() as db:
            await require_current_review(database, db, source)

    try:
        async with asyncio.timeout(60):
            credentials = await connections.credentials_for_grant(grant, authorize=authorize)
            job_id, raw = await connections.execution.call(
                lambda bound: bound.gitlab.read_deployment_artifact(
                    policy.project_id, request.pipeline_id, source.merge.merge_commit_sha, policy.target_branch,
                    request.job_name, request.artifact_path, credentials=credentials,
                ), authorize=authorize, recheck=True,
            )
    except (ConnectorError, TimeoutError) as error:
        raise PermissionError("GitLab did not confirm the requested deployment artifact.") from error

    async with database.sessions.begin() as db:
        await database.goals.lock(db, actor, session_id)
        source = await review(db)
        artifact = ProducerArtifact(
            **request.model_dump(), job_id=job_id, source_sha=source.merge.merge_commit_sha,
            content_sha256=hashlib.sha256(raw).hexdigest(), size=len(raw),
            artifact_digest=await service.objects.put(raw),
        )
        manifest = _manifest(source, artifact)
        digest = hashlib.sha256(service.record_bytes(manifest)).hexdigest()
        await service.record(db, request.submission_id, "deployment_artifact", digest, manifest)
    return DeploymentArtifactReceipt(**artifact.model_dump(), manifest_digest=digest)


async def require_review_artifact(service, db, source: DirectSourceReviewSettlement, deployment) -> tuple[ProducerArtifact, bytes]:
    digest = deployment.manifest_digest
    key = identity(source.row.id, "deployment_artifact", digest)
    row = await db.get(AcceptanceRecord, key)
    if row is None or (row.submission_id, row.kind, row.identity) != (source.row.id, "deployment_artifact", digest):
        raise PermissionError("The reviewed source has no matching deployment artifact.")
    try:
        manifest = await service.objects.get(row.object_id)
        if hashlib.sha256(manifest).hexdigest() != digest:
            raise PermissionError("The deployment manifest changed.")
        artifact = ProducerArtifact.model_validate(json.loads(manifest)["artifact"])
        _require_pipeline(source, artifact)
        if (artifact.submission_id != source.row.id or artifact.source_sha != source.merge.merge_commit_sha
                or artifact.artifact_digest != deployment.artifact_digest
                or service.record_bytes(_manifest(source, artifact)) != manifest):
            raise PermissionError("The deployment artifact does not match the reviewed source.")
        raw = await service.objects.get(deployment.artifact_digest)
    except PermissionError:
        raise
    except (OSError, InvalidToken, ClientError, KeyError, TypeError, ValueError) as error:
        raise PermissionError("The deployment producer evidence is unavailable.") from error
    if len(raw) != artifact.size or hashlib.sha256(raw).hexdigest() != artifact.content_sha256:
        raise PermissionError("The retained deployment artifact changed.")
    return artifact, raw
