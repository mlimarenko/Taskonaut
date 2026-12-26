"""Public presentation of current goal acceptance records, never object-store access."""

import asyncio
import json
from typing import TYPE_CHECKING, Literal, get_args

from app.github_setup import json_body
from botocore.exceptions import ClientError
from cryptography.fernet import InvalidToken
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError
from sqlalchemy import select
from temporalio.service import RPCError

from .acceptance_models import AcceptanceDispatch, AcceptanceRecord, AcceptanceSubmission
from .acceptance_service import (
    AcceptanceCINotification,
    AcceptanceCIReceipt,
    AcceptanceSummary,
    PushReobservationReceipt,
    PushReobservationRequest,
)
from .acceptance_workflow import AcceptanceWorkflow
from .deployment_artifact import DeploymentArtifactReceipt, DeploymentArtifactRequest, materialize
from .goal_models import Goal
from .models import Artifact, Delivery, Turn, User
from .presentation import redact
from .product_requester import answer_actor
from .progress import progress_secrets

if TYPE_CHECKING:
    from .runtime import Runtime

EvidenceKind = Literal[
    "origin", "review", "opinion", "opinion_conflict", "material_read", "check", "research",
    "provider", "decision", "operator_runtime", "runtime", "merge", "delivery_stand",
    "external_decision",
]
KINDS = frozenset(get_args(EvidenceKind))
_EVIDENCE_KIND = TypeAdapter(EvidenceKind)
RECORD_LIMIT = 100


class AcceptanceEvidenceItem(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    id: str
    kind: EvidenceKind
    state: Literal["available", "missing", "corrupt"]
    text: str | None
    offset: int
    next_offset: int | None
    total_chars: int
    revision: str | None


class AcceptanceEvidence(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    submission_id: str
    generation: int
    items: list[AcceptanceEvidenceItem]
    next_record_offset: int | None
    limited: bool
    missing_references: list[str]


def public_record(kind: str, value: dict) -> dict:
    """Closed trees; unknown SDK, prompt and credential fields are never copied."""
    scalar_keys = {
        "receipt_id", "issuer", "evidence_reference", "outcome", "reason", "check", "state",
        "answer_fingerprint", "input_id", "turn_id", "started_at", "finished_at", "complete",
        "project_id", "sha", "ref", "source", "status", "id", "name", "allow_failure",
        "basis", "atomic", "attribution", "evidence", "pending", "submission_id",
        "kind", "origin", "generation", "phase", "session_id", "principal_id", "report_object",
        "material_object", "original_opinion_reference",
        "target", "artifact_id", "artifact_source_sha", "scenario", "installation_id", "revision",
        "cluster", "namespace", "source_sha", "release_source_sha", "release_artifact_id",
        "operator_principal_id", "probe_owner_id", "probe_artifact_id", "expected_bytes", "expected_sha256",
        "evidence_sha256", "verified_at", "collected_at", "observation_id", "reviewer_turn_id",
        "operator_uid",
        "owner_id", "owner_auth_version", "role", "pid", "backend_start", "source_policy", "role_policy",
        "pod_uid", "controller_uid", "container_id", "image_id", "ready", "terminating", "size", "sha256", "gap",
        "next_action", "decision_id", "settled_at", "code", "category",
        "manifest_digest", "artifact_digest", "resource", "intent_digest", "observed_state_digest",
        "data_preserved", "recovery", "satisfied",
        "grant_id", "iid", "mr_id", "source_branch", "target_branch", "base_sha",
        "target_sha256", "merge_commit_sha", "result_sha256",
        "note_id", "note_url", "pipeline_id", "base_pipeline_id", "baseline_pipeline_id",
        "decision", "user_id", "username", "provider",
        "area", "verdict", "rationale",
    }
    list_keys = {"covered_items", "advisories", "receipt_references", "evidence_objects", "entrypoints", "checks", "degraded"}
    tree_keys = {"candidate", "subject", "reviewer", "receipt", "opinion", "conflicting_opinion", "observation", "pipeline",
                 "comparison",
                 "binding", "observer", "installation", "native_owner", "probe"}

    def project(data: dict, depth: int = 0) -> dict:
        if depth > 5:
            raise ValueError("Unexpected receipt nesting.")
        result = {}
        for key, item in data.items():
            if (key in scalar_keys and (item is None or type(item) in {str, int, bool, float})) or (
                key in list_keys and isinstance(item, list) and all(isinstance(v, str) for v in item)
            ):
                result[key] = item
            elif key in tree_keys and isinstance(item, dict):
                result[key] = project(item, depth + 1)
            elif key in {"jobs", "trigger_jobs", "implementers", "roles", "gaps", "behavior",
                         "approvers", "reviewers", "judgments"} and isinstance(item, list):
                if len(item) > 1000 or not all(isinstance(v, dict) for v in item):
                    raise ValueError("Receipt collection exceeds presentation bound.")
                result[key] = [project(v, depth + 1) for v in item]
        return result

    if kind == "opinion" and not isinstance(value.get("opinion"), dict):
        raise ValueError("Missing opinion.")
    if kind == "review" and not isinstance(value.get("receipt"), dict):
        raise ValueError("Missing review receipt.")
    result = project(value)
    if not result:
        raise ValueError("No public receipt fields.")
    return result


async def current_goal(runtime: Runtime, user: User, session_id: str) -> tuple[AcceptanceSummary, Turn, list[str]]:
    fresh = await runtime.database.user(user.id)
    if fresh.auth_version != user.auth_version:
        raise HTTPException(401, "Your session expired.")
    await runtime.database.session(user, session_id)
    async with runtime.database.sessions() as db:
        goal = await db.get(Goal, session_id)
        if goal is None or goal.status == "cleared" or not goal.acceptance_summary:
            raise HTTPException(404, "No current acceptance submission.")
        try:
            summary = AcceptanceSummary.model_validate_json(runtime.security.unseal(goal.acceptance_summary))
        except (ValueError, InvalidToken):
            raise HTTPException(409, "The current acceptance summary is unreadable.") from None
        row = await db.get(AcceptanceSubmission, summary.submission_id)
        if row is None or (row.session_id, row.generation) != (session_id, goal.generation) or (
            summary.candidate.session_id, summary.candidate.generation
        ) != (session_id, goal.generation):
            raise HTTPException(409, "The acceptance submission is no longer current.")
        turn = await db.get(Turn, row.turn_id)
        if turn is None or turn.session_id != session_id:
            raise HTTPException(409, "The acceptance origin is unavailable.")
        try:
            _row, retained = await runtime.database.acceptance.load(db, row.id)
            if retained.candidate != summary.candidate:
                raise ValueError("Candidate mismatch.")
        except (ValueError, PermissionError, OSError, InvalidToken, ClientError):
            raise HTTPException(409, "The acceptance provenance is unreadable.") from None
        dispatch = await db.get(AcceptanceDispatch, row.id)
        reviewer = await db.get(Turn, dispatch.reviewer_turn_id) if dispatch and dispatch.reviewer_turn_id else None
        turns = [turn, *([reviewer] if reviewer else [])]
    secrets = [*progress_secrets(runtime, source) for source in turns]
    return summary, turn, secrets


async def project_report_file(runtime: Runtime, artifact: Artifact, raw: bytes) -> bytes:
    # Only the host-created research report projection changes. Immutable objects
    # and other file bytes remain untouched; preview and download share this path.
    if artifact.name != f"research-report-{artifact.digest}.json":
        return raw
    from .acceptance_contracts import ResearchReport
    async with runtime.database.sessions() as db:
        turn = await db.get(Turn, artifact.turn_id)
    if turn is None:
        raise HTTPException(404, "Report origin unavailable.")
    try:
        value = ResearchReport.model_validate_json(raw).model_dump(mode="json")
    except ValidationError:
        raise HTTPException(409, "Retained research report is unreadable.") from None
    projected = redact(value, progress_secrets(runtime, turn))
    # Preserve the immutable artifact identity when no secret needs removal.
    # Formatting alone must not change a normal report download or Slack upload.
    return raw if projected == value else json.dumps(projected, ensure_ascii=False, indent=2).encode()


async def delivery_artifact_bytes(runtime: Runtime, delivery: Delivery, digest: str) -> bytes:
    """Use the same current report projection for queued Slack and HTTP delivery."""
    raw = await runtime.objects.get(digest)
    async with runtime.database.sessions() as db:
        report = await db.scalar(select(Artifact).where(
            Artifact.session_id == delivery.session_id, Artifact.turn_id == delivery.turn_id,
            Artifact.digest == digest, Artifact.name == f"research-report-{digest}.json",
        ))
    return await project_report_file(runtime, report, raw) if report is not None else raw


def routes(runtime: Runtime, actor) -> APIRouter:
    router = APIRouter()

    @router.post("/api/sessions/{session_id}/goal/deployment-artifact", operation_id="materializeGoalDeploymentArtifact")
    async def deployment_artifact(
        session_id: str, body: DeploymentArtifactRequest, user: User = Depends(actor),
    ) -> DeploymentArtifactReceipt:
        try:
            return await materialize(runtime.database.acceptance, user, session_id, body)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error

    @router.post(
        "/api/sessions/{session_id}/goal/push-reobservation",
        operation_id="reobserveGoalPushPipeline",
    )
    async def reobserve_push(
        session_id: str, body: PushReobservationRequest, user: User = Depends(actor),
    ) -> PushReobservationReceipt:
        try:
            return await runtime.database.acceptance.reobserve_push(user, session_id, body)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error

    @router.post(
        "/api/sessions/{session_id}/goal/acceptance-ci-notifications", status_code=202,
        operation_id="notifyGoalAcceptanceCI", openapi_extra=json_body(AcceptanceCINotification),
    )
    async def notify_ci(session_id: str, request: Request, user: User = Depends(actor)) -> AcceptanceCIReceipt:
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 4096:
                raise HTTPException(413, "CI notifications must be 4096 bytes or smaller.")
        try:
            body = AcceptanceCINotification.model_validate_json(raw)
        except ValidationError:
            raise HTTPException(422, "Provide a bounded candidate CI notification.") from None
        async with runtime.database.sessions() as db:
            await runtime.database.allowed_session(db, session_id, user)
            row = await db.get(AcceptanceSubmission, body.submission_id)
            turn = await db.get(Turn, row.turn_id) if row and row.session_id == session_id else None
            if turn is None:
                raise HTTPException(404, "The selected candidate is unavailable.")
        requester = await answer_actor(runtime, user, turn)
        try:
            receipt = await runtime.database.acceptance.notify_ci(requester, session_id, body)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        try:
            async with asyncio.timeout(3):
                client = await runtime.connect()
                await client.get_workflow_handle("acceptance:" + body.submission_id).signal(
                    AcceptanceWorkflow.ci_changed, receipt.receipt_id,
                )
        except (OSError, RuntimeError, RPCError, TimeoutError):
            # Admission is already durable. Initial dispatch or the existing
            # timer re-observes; retrying this same key may retry only the wake.
            pass
        return receipt

    @router.get("/api/sessions/{session_id}/goal/acceptance-evidence", operation_id="getGoalAcceptanceEvidence")
    async def evidence(
        session_id: str, request: Request, response: Response, user: User = Depends(actor),
        submission_id: str = Query(..., pattern="^[a-f0-9]{64}$"),
        record_offset: int = Query(0, ge=0, le=10000),
        receipt_id: str | None = Query(None, pattern="^[a-f0-9]{64}$"),
        offset: int = Query(0, ge=0), limit: int = Query(20000, ge=1, le=100000),
        revision: str | None = Query(None, pattern="^[a-f0-9]{64}$"),
    ) -> AcceptanceEvidence:
        if offset and (receipt_id is None or revision is None):
            raise HTTPException(422, "Receipt continuation requires its ID and public revision.")
        summary, _turn, secrets = await current_goal(runtime, user, session_id)
        if summary.submission_id != submission_id:
            raise HTTPException(409, "The acceptance submission changed. Reopen goal details.")
        async with runtime.database.sessions() as db:
            query = select(AcceptanceRecord).where(
                AcceptanceRecord.submission_id == submission_id, AcceptanceRecord.kind.in_(KINDS),
            ).order_by(AcceptanceRecord.created_at, AcceptanceRecord.id)
            if receipt_id is not None:
                query = query.where(AcceptanceRecord.id == receipt_id)
            records = list(await db.scalars(query.offset(record_offset).limit(RECORD_LIMIT + 1)))
            if receipt_id and not records:
                raise HTTPException(404, "Receipt not found in this submission.")
            all_ids = set(await db.scalars(select(AcceptanceRecord.id).where(
                AcceptanceRecord.submission_id == submission_id,
                AcceptanceRecord.id.in_(summary.receipt_references),
            )))
        items = []
        for row in records[:RECORD_LIMIT]:
            state, text = "available", None
            try:
                raw = await runtime.objects.get(row.object_id)
                if len(raw) > 4_000_000 or runtime.security.object_id(raw) != row.object_id:
                    raise ValueError("Receipt object identity mismatch.")
                value = json.loads(raw)
                if not isinstance(value, dict):
                    raise TypeError("Receipt is not an object.")
                text = json.dumps(redact(public_record(row.kind, value), secrets), ensure_ascii=False, indent=2)
            except FileNotFoundError:
                state = "missing"
            except ClientError as error:
                if error.response.get("Error", {}).get("Code") not in {"NoSuchKey", "404"}:
                    raise HTTPException(503, "Receipt storage is unavailable.") from None
                state = "missing"
            except (ValueError, TypeError, InvalidToken, UnicodeError):
                state = "corrupt"
            start = offset if receipt_id else 0
            total = len(text) if text is not None else 0
            public_revision = runtime.security.object_id((text or "").encode()) if text is not None else None
            if receipt_id and revision is not None and revision != public_revision:
                raise HTTPException(409, "The public receipt changed. Reopen acceptance evidence.")
            if start > total:
                raise HTTPException(422, "The window starts beyond the public receipt.")
            items.append(AcceptanceEvidenceItem(
                id=row.id, kind=_EVIDENCE_KIND.validate_python(row.kind), state=state,
                text=text[start:start + limit] if text is not None else None,
                offset=start, total_chars=total, next_offset=start + limit if start + limit < total else None,
                revision=public_revision,
            ))
        fresh, _turn, _secrets = await current_goal(runtime, user, session_id)
        if fresh != summary:
            raise HTTPException(409, "The acceptance summary changed. Reopen goal details.")
        if runtime.product_identity is not None:
            await runtime.product_identity.require_request_current(request)
        response.headers["Cache-Control"] = "no-store"
        limited = len(records) > RECORD_LIMIT
        return AcceptanceEvidence(
            submission_id=submission_id, generation=summary.candidate.generation, items=items,
            next_record_offset=record_offset + RECORD_LIMIT if limited else None, limited=limited,
            missing_references=sorted(set(summary.receipt_references) - all_ids),
        )

    return router
