"""Explicit durable contract for a review repair continuation and its attempts."""

import hashlib
import json
from typing import Any, Literal

from cryptography.fernet import InvalidToken
from pydantic import BaseModel, ConfigDict, Field

from .acceptance_contracts import CommitSHA, Identifier
from .goal_models import GoalReceipt


def _identity(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class ReviewRepairSubject(BaseModel):
    """The exact unsubmitted merge request head the owner agreed to repair."""

    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)

    grant_id: Identifier
    project_id: Identifier
    iid: int = Field(gt=0, strict=True)
    mr_id: int = Field(gt=0, strict=True)
    source_branch: Identifier
    target_branch: Identifier
    sha: CommitSHA

    def matches_identity(self, subject: object) -> bool:
        return all(
            getattr(subject, field) == getattr(self, field)
            for field in type(self).model_fields
            if field != "sha"
        )


class ReviewRepairContract(BaseModel):
    """One immutable authorization for a bounded chain of repair attempts."""

    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)

    version: Literal[1] = 1
    contract_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    session_id: Identifier
    owner_id: Identifier
    generation: int = Field(ge=1, strict=True)
    origin_turn_id: Identifier
    source_turn_id: Identifier
    source_fingerprint: Identifier
    issue_id: str = Field(pattern=r"^[0-9]+-[0-9]+$")
    issue_key: Identifier
    project: str = Field(pattern=r"^[0-9]+-[0-9]+$")
    claim_comment_id: Identifier
    grant_id: Identifier
    subject: ReviewRepairSubject
    finding: dict[str, Any]


class ReviewRepairAttempt(BaseModel):
    """One host-generated root turn that belongs to a repair contract."""

    model_config = ConfigDict(frozen=True, extra="forbid", json_schema_serialization_defaults_required=True)

    version: Literal[1] = 1
    contract_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    ordinal: int = Field(ge=1, strict=True)
    session_id: Identifier
    turn_id: Identifier
    previous_turn_id: Identifier
    request_fingerprint: Identifier


def review_repair_contract_id(session_id: str, source_turn_id: str, generation: int) -> str:
    return _identity("review-repair-contract", session_id, source_turn_id, str(generation))


def review_repair_attempt_record_id(turn_id: str) -> str:
    return _identity("review-repair-attempt", turn_id)


REPAIR_CONTRACT_PREFIX = "review-repair-contract:"


def review_repair_turn_key(contract_id: str, ordinal: int) -> str:
    return f"{REPAIR_CONTRACT_PREFIX}{contract_id}:{ordinal}"


def _canonical(value: BaseModel) -> bytes:
    return json.dumps(
        value.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False,
    ).encode()


async def _save_record(
    db, database, record_id: str, session_id: str, value: BaseModel,
) -> None:
    try:
        raw = _canonical(value)
    except (TypeError, ValueError) as error:
        raise PermissionError("The review repair contract is not bounded JSON.") from error
    fingerprint = hashlib.sha256(raw).hexdigest()
    row = await db.get(GoalReceipt, record_id)
    if row is not None:
        if row.session_id != session_id or row.fingerprint != fingerprint:
            raise PermissionError("The review repair contract record cannot be replaced.")
        try:
            existing = database.security.unseal(row.result)
        except InvalidToken:
            raise PermissionError("The retained review repair contract is unreadable.") from None
        if existing != raw:
            raise PermissionError("The review repair contract record cannot be replaced.")
        return
    db.add(GoalReceipt(
        id=record_id, session_id=session_id, fingerprint=fingerprint,
        result=database.security.seal(raw.decode()),
    ))
    await db.flush()


async def _load_record(db, database, record_id: str, session_id: str, model: type[BaseModel]):
    row = await db.get(GoalReceipt, record_id)
    if row is None:
        return None
    if row.session_id != session_id:
        raise PermissionError("The review repair contract belongs to another session.")
    try:
        raw = database.security.unseal(row.result)
    except InvalidToken:
        raise PermissionError("The retained review repair contract is unreadable.") from None
    if hashlib.sha256(raw).hexdigest() != row.fingerprint:
        raise PermissionError("The retained review repair contract digest does not match.")
    try:
        value = model.model_validate_json(raw)
        if _canonical(value) != raw:
            raise PermissionError("The retained review repair contract bytes are not canonical.")
    except (TypeError, ValueError):
        raise PermissionError("The retained review repair contract is invalid.") from None
    return value


async def save_review_repair_contract(db, database, contract: ReviewRepairContract) -> None:
    await _save_record(db, database, contract.contract_id, contract.session_id, contract)


async def load_review_repair_contract(
    db, database, contract_id: str, session_id: str,
) -> ReviewRepairContract | None:
    value = await _load_record(db, database, contract_id, session_id, ReviewRepairContract)
    if value is not None and value.contract_id != contract_id:
        raise PermissionError("The retained review repair contract identity does not match.")
    return value


async def save_review_repair_attempt(db, database, attempt: ReviewRepairAttempt) -> None:
    await _save_record(
        db, database, review_repair_attempt_record_id(attempt.turn_id),
        attempt.session_id, attempt,
    )


async def load_review_repair_attempt(
    db, database, turn_id: str, session_id: str,
) -> ReviewRepairAttempt | None:
    value = await _load_record(
        db, database, review_repair_attempt_record_id(turn_id), session_id, ReviewRepairAttempt,
    )
    if value is not None and (value.turn_id != turn_id or value.session_id != session_id):
        raise PermissionError("The retained review repair attempt identity does not match.")
    return value
