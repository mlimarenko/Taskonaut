"""Host observation of the optional stand of a reviewed delivery."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from app.connector_errors import ConnectorError

from .acceptance import DeliveryStandReceipt, MergeReceipt
from .acceptance_contracts import DeliveryAcceptancePolicy, DeliverySubject
from .acceptance_models import AcceptanceRecord
from .connection_policy import ConnectionPolicy

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .acceptance_models import AcceptanceSubmission
    from .acceptance_service import AcceptanceService, Submission
    from .contracts import Grant
    from .goal_contracts import EngineeringGoalTerms


OBSERVATION_WINDOW = timedelta(minutes=5)


def selected(terms: EngineeringGoalTerms, grants: list[Grant]) -> tuple[Grant, str, str]:
    policy = terms.acceptance_policy
    if not isinstance(policy, DeliveryAcceptancePolicy) or policy.stand is None:
        raise PermissionError("This delivery does not request stand verification.")
    grant_id = policy.stand.grant_id
    matches = [grant for grant in grants if grant.id == grant_id and grant.kind == "api" and grant.read_only]
    if len(matches) != 1 or f"grant:{grant_id}" not in terms.allowed_targets or "read" not in terms.allowed_effects:
        raise PermissionError("Stand verification requires a selected read-only API grant and read allowance.")
    grant = matches[0]
    from app.capabilities import descriptor_for

    connection_policy = ConnectionPolicy.model_validate(grant.policy)
    target = connection_policy.product or {}
    path, fingerprint = target.get("path_prefix"), target.get("target_sha256")
    descriptor = descriptor_for("api_read")
    if (descriptor is None or not connection_policy.allows("api_read")
            or connection_policy.needs_approval(descriptor.approval)
            or not isinstance(path, str) or not path
            or not isinstance(fingerprint, str) or not re.fullmatch(r"[a-f0-9]{64}", fingerprint)):
        raise PermissionError("Stand verification requires one admitted API path and permitted read operation.")
    return grant, path, fingerprint


def read_result(response: dict[str, Any], merge_sha: str) -> tuple[str | None, str | None]:
    headers, body = response["headers"], response["body"]
    media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json" or not isinstance(body, dict):
        return None, None
    sha = body.get("source_sha")
    if not isinstance(sha, str) or not re.fullmatch(r"(?:[a-f0-9]{40}|[a-f0-9]{64})", sha):
        return None, None
    result = body.get("result")
    if sha != merge_sha or not isinstance(result, dict) or not result:
        return sha, None
    try:
        encoded = json.dumps(result, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    except (ValueError, RecursionError):
        return sha, None
    return sha, hashlib.sha256(encoded).hexdigest()


async def receipt(
    service: AcceptanceService, db: AsyncSession, submission_id: str,
) -> AcceptanceRecord | None:
    from .acceptance_service import identity

    return await db.get(AcceptanceRecord, identity(submission_id, "delivery_stand", "receipt"))


async def observe(
    service: AcceptanceService, row: AcceptanceSubmission, value: Submission, merge: MergeReceipt,
) -> None:
    subject = value.candidate.subject
    contract = value.scope.goal_contract
    if (contract is None or not isinstance(subject, DeliverySubject) or merge.candidate != value.candidate
            or not merge.matches(subject) or merge.outcome != "merged" or merge.merge_commit_sha is None):
        raise PermissionError("Stand verification requires this delivery's own accepted merge.")
    grant, path, fingerprint = selected(contract.terms, value.scope.grants)
    from .acceptance_service import identity

    async with service.database.sessions() as db:
        await service.check(db, row, value)
        if await receipt(service, db, row.id) is not None:
            return
        merged = await db.get(AcceptanceRecord, identity(row.id, "merge", "receipt"))
        if merged is None:
            raise PermissionError("The accepted merge receipt is unavailable.")
        deadline = datetime.fromisoformat(merged.created_at) + OBSERVATION_WINDOW

    async def authorize() -> None:
        async with service.database.sessions() as db:
            await service.check(db, row, value)
        if datetime.now(UTC) >= deadline:
            raise TimeoutError("The stand observation window ended.")

    source_sha, digest = None, None
    if datetime.now(UTC) < deadline:
        connections = service.database.product_connections
        if connections is None:
            raise PermissionError("The selected stand connection is unavailable.")
        try:
            credentials = await connections.credentials_for_grant(grant, authorize=authorize)
            response = await connections.execution.call(
                lambda bound: bound.api.read(path, credentials=credentials), authorize=authorize, recheck=True,
            )
            source_sha, digest = read_result(response, merge.merge_commit_sha)
        except (ConnectorError, TimeoutError, RecursionError):
            pass
        if datetime.now(UTC) >= deadline:
            source_sha, digest = None, None
        elif source_sha != merge.merge_commit_sha:
            return

    receipt_id = identity(row.id, "delivery_stand", "receipt")
    result = DeliveryStandReceipt(
        receipt_id=receipt_id, candidate=value.candidate, issuer="taskonaut:delivery-stand",
        evidence_reference=receipt_id, grant_id=grant.id, target_sha256=fingerprint,
        merge_commit_sha=merge.merge_commit_sha, source_sha=source_sha, result_sha256=digest,
    )
    async with service.database.sessions.begin() as db:
        goal = await service.check(db, row, value)
        if await receipt(service, db, row.id) is not None:
            return
        await service.record(db, row.id, "delivery_stand", "receipt", result.model_dump(mode="json"))
        owner = await service.database.goals.saved_actor(db, goal)
        await service.database.goals.lock(db, owner, row.session_id)
        await service.check(db, row, value)
