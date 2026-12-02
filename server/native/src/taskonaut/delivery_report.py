"""Delivery completeness for retained artifacts, bound to their producing step.

An existing file proves creation only. This reader separates creation,
retention, download and external delivery, and keeps a requested output whose
creation failed visible instead of silently absent. It reads the same retained
tool outcomes as work progress and never replays a tool call.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, cast

from cryptography.fernet import InvalidToken
from pydantic import BaseModel, ConfigDict
from pydantic_ai.messages import RetryPromptPart, ToolCallPart
from pydantic_ai_harness.step_persistence import StepEvent
from sqlalchemy import select

from .api_views import FailureCauseView
from .artifacts import SOURCE_CAPTURE_PREFIX
from .failure_diagnostics import FAILURE_KIND, safe_failure_metadata
from .history_handoff import failed_attempts, turn_events
from .models import Artifact, Delivery, Event, Turn, User

if TYPE_CHECKING:
    from .runtime import Runtime

DELIVERABLE_LIMIT = 50
TURN_LIMIT = 50
MISSING_LIMIT = 50
INTEGRITY_ITEMS = 16
INTEGRITY_ITEM_BYTES = 512 * 1024
INTEGRITY_TOTAL_BYTES = 8 * 1024 * 1024

StageName = Literal["creation", "retention", "download", "external_delivery"]
StageState = Literal["complete", "pending", "failed", "unavailable"]
NextAction = Literal["none", "download", "refresh", "request_artifact", "retry_external_delivery"]
DeliverableSource = Literal["save_artifact", "acceptance_report", "recorded"]


class DeliveryStep(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    tool_call_id: str
    tool: Literal["save_artifact"]


class DeliveryStage(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    name: StageName
    state: StageState
    # Stable application-owned diagnostic. Never a provider body or tool payload.
    code: str
    retryable: bool
    next_action: NextAction


class Deliverable(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    name: str
    artifact_id: str
    content_revision: str
    size: int
    media_type: str
    created_at: str
    turn_id: str
    turn_status: str
    source: DeliverableSource
    requested_path: str | None
    step: DeliveryStep | None
    download_url: str
    stages: list[DeliveryStage]


class DeliveryFailure(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    exception_chain: list[FailureCauseView]


class MissingDeliverable(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    name: str
    requested_path: str | None
    turn_id: str | None
    code: str
    retryable: bool
    next_action: NextAction
    failure: DeliveryFailure | None


class TurnExecution(BaseModel):
    """Whether the turn ran, independent of acceptance and delivery."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    turn_id: str
    status: str


class TurnAcceptance(BaseModel):
    """Whether the retained result was accepted; never inferred from delivery."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    turn_id: str
    accepted: bool | None
    accepted_at: str | None


class NotificationDelivery(BaseModel):
    """One external notification attempt, separate from execution and outputs."""

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    event_id: str
    kind: Literal["completed", "failed", "stopped", "input"]
    turn_id: str
    destination_id: str
    state: Literal["pending", "sending", "delivered", "failed", "suppressed"]
    attempts: int
    error_code: str | None


class SessionDelivery(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    deliverables: list[Deliverable]
    missing: list[MissingDeliverable]
    limited: bool
    execution: list[TurnExecution]
    acceptance: list[TurnAcceptance]
    notifications: list[NotificationDelivery]


@dataclass(frozen=True)
class _Produced:
    call_id: str
    requested_path: str | None


@dataclass(frozen=True)
class _Missing:
    turn_id: str
    requested_path: str | None
    known: bool


def stage(
    name: StageName, state: StageState, code: str, retryable: bool = False,
    next_action: NextAction = "none",
) -> DeliveryStage:
    return DeliveryStage(name=name, state=state, code=code, retryable=retryable, next_action=next_action)


def _save_calls(events: list[StepEvent]) -> list[tuple[str, str]]:
    return [
        (event.tool_call_id, event.run_id) for event in events
        if event.tool_name == "save_artifact" and event.tool_call_id and event.run_id
    ]


def save_outcome(snapshot, run_id: str, call_id: str) -> tuple[str | None, dict | None, str | None]:
    """Read one retained save_artifact call: requested path, produced result, outcome.

    The third value is ``"failed"``, ``"unknown"`` or ``None`` for a completion.
    The produced result is the retained tool return, not a later lookup that
    could attribute a different revision to this request.
    """
    from .work_progress import retained_failed, retained_returns

    path: str | None = None
    produced: dict | None = None
    outcome: str | None = "unknown"
    for part in retained_returns(snapshot, run_id, call_id, "save_artifact"):
        if isinstance(part, ToolCallPart):
            args = part.args
            path = args.get("path") if isinstance(args, dict) and isinstance(args.get("path"), str) else None
            continue
        if retained_failed(part) or isinstance(part, RetryPromptPart):
            outcome = "failed"
            continue
        content = part.content
        if isinstance(content, dict) and isinstance(content.get("id"), str):
            produced, outcome = cast(dict, content), None
        else:
            outcome = "unknown"
    return path, produced, outcome


async def _turn_failure(runtime: Runtime, turn_id: str) -> DeliveryFailure | None:
    async with runtime.database.sessions() as db:
        recorded = await db.scalar(select(Event).where(
            Event.turn_id == turn_id, Event.kind == FAILURE_KIND,
        ).order_by(Event.id).limit(1))
    metadata = safe_failure_metadata(
        json.loads(runtime.security.unseal(recorded.content))
    ) if recorded is not None else None
    return DeliveryFailure.model_validate(metadata) if metadata else None


async def _saves(
    runtime: Runtime, turns: list[Turn],
) -> tuple[dict[str, _Produced], list[_Missing], bool]:
    produced: dict[str, _Produced] = {}
    missing: list[_Missing] = []
    limited = False
    for turn in turns:
        try:
            events = await turn_events(runtime, turn.id)
            if turn.status == "failed":
                # A run preflight can reject the call before the lifecycle event
                # exists; its saved failed result is still an authoritative attempt.
                events = sorted([*events, *(await failed_attempts(runtime, turn.id, events))],
                                key=lambda event: event.timestamp)
        except Exception:  # noqa: BLE001 - a history-store outage must not hide retained artifacts.
            limited = True
            continue
        snapshots: dict[str, object] = {}
        for call_id, run_id in _save_calls(events):
            if run_id not in snapshots:
                snapshots[run_id] = await runtime.stores.steps.latest_snapshot(
                    run_id=run_id, include_interrupted=True,
                )
            path, item, outcome = save_outcome(snapshots[run_id], run_id, call_id)
            if item is not None:
                produced[item["id"]] = _Produced(call_id=call_id, requested_path=path)
            elif len(missing) < MISSING_LIMIT:
                missing.append(_Missing(turn_id=turn.id, requested_path=path, known=outcome == "failed"))
            else:
                limited = True
    return produced, missing, limited


async def _retention(runtime: Runtime, row: Artifact, verified: list[int]) -> DeliveryStage:
    try:
        present = await runtime.objects.exists(row.digest)
    except Exception:  # noqa: BLE001 - storage outages are reported, never claimed as retained.
        return stage("retention", "unavailable", "retention_unchecked", True, "refresh")
    if present is False:
        return stage("retention", "failed", "object_missing", True, "request_artifact")
    attempt = (
        len(verified) < INTEGRITY_ITEMS
        and 0 <= row.size <= INTEGRITY_ITEM_BYTES
        and sum(verified) + row.size <= INTEGRITY_TOTAL_BYTES
    )
    if not attempt:
        return stage("retention", "complete", "presence_checked")
    try:
        content = await runtime.objects.get(row.digest)
    except FileNotFoundError:
        return stage("retention", "failed", "object_missing", True, "request_artifact")
    except (InvalidToken, ValueError):
        return stage("retention", "failed", "object_corrupt", False, "request_artifact")
    except Exception:  # noqa: BLE001
        return stage("retention", "unavailable", "retention_unchecked", True, "refresh")
    verified.append(len(content))
    if len(content) != row.size or hashlib.sha256(content).hexdigest() != row.content_hash:
        return stage("retention", "failed", "content_revision_mismatch", False, "request_artifact")
    return stage("retention", "complete", "digest_verified")


def _download(stages: list[DeliveryStage]) -> DeliveryStage:
    retention = stages[1]
    if retention.state == "failed":
        return stage("download", "failed", "source_unavailable", False, "request_artifact")
    if retention.state == "unavailable":
        return stage("download", "pending", "retention_unchecked", True, "refresh")
    return stage("download", "complete", "authorized", next_action="download")


def _external(row: Artifact, turn_status: str, statuses: dict[str, str], surface: str | None) -> DeliveryStage:
    if surface != "slack":
        return stage("external_delivery", "unavailable", "not_connected")
    if turn_status != "completed":
        return stage("external_delivery", "unavailable", "result_not_settled")
    status = statuses.get(f"product-slack:{row.turn_id}:completed:artifact:{row.id}")
    if status == "sent":
        return stage("external_delivery", "complete", "delivered")
    if status in {"pending", "sending"}:
        return stage("external_delivery", "pending", "queued", False, "refresh")
    if status == "rejected":
        return stage("external_delivery", "failed", "rejected", True, "retry_external_delivery")
    if status == "suppressed":
        return stage("external_delivery", "unavailable", "suppressed")
    return stage("external_delivery", "pending", "not_staged", True, "refresh")


async def delivery_report(runtime: Runtime, actor: User, session_id: str) -> SessionDelivery:
    async with runtime.database.sessions() as db:
        session = await runtime.database.allowed_session(db, session_id, actor, metadata_only=True)
        rows = list(await db.scalars(select(Artifact).where(
            Artifact.session_id == session_id,
            ~Artifact.name.startswith(SOURCE_CAPTURE_PREFIX),
        ).order_by(Artifact.created_at.desc(), Artifact.id.desc()).limit(DELIVERABLE_LIMIT + 1)))
        limited = len(rows) > DELIVERABLE_LIMIT
        rows = rows[:DELIVERABLE_LIMIT]
        turns = list(await db.scalars(select(Turn).where(
            Turn.session_id == session_id,
        ).order_by(Turn.created_at.desc()).limit(TURN_LIMIT + 1)))
        limited = limited or len(turns) > TURN_LIMIT
        turns = turns[:TURN_LIMIT]
        turn_status = {turn.id: turn.status for turn in turns}
        statuses = {
            identity: status for identity, status in (await db.execute(select(
                Delivery.identity, Delivery.status,
            ).where(
                Delivery.session_id == session_id,
                Delivery.identity.startswith("product-slack:"),
            ))).all()
        }
        from .goal_models import Goal
        goal = await db.get(Goal, session_id)
        goal_view = runtime.database.goals.view(goal)
        notification_service = getattr(runtime, "product_notifications", None)
        notification_states = (
            await notification_service.states(db, session_id) if notification_service is not None else []
        )
    produced, requested, saves_limited = await _saves(runtime, turns)
    limited = limited or saves_limited
    acceptance = (goal_view or {}).get("acceptance") or {}
    report_id = acceptance.get("report_artifact_id")
    artifact_ids = {row.id for row in rows}
    verified: list[int] = []
    deliverables: list[Deliverable] = []
    for row in rows:
        first = produced.get(row.id)
        source: DeliverableSource = (
            "save_artifact" if first is not None else "acceptance_report" if row.id == report_id else "recorded"
        )
        stages = [
            stage("creation", "complete", "step_recorded" if first is not None else "recorded_without_step"),
            await _retention(runtime, row, verified),
        ]
        stages.append(_download(stages))
        stages.append(_external(row, turn_status.get(row.turn_id, "unknown"), statuses, session.surface))
        deliverables.append(Deliverable(
            name=row.name, artifact_id=row.id, content_revision=row.content_hash,
            size=row.size, media_type=row.media_type, created_at=row.created_at,
            turn_id=row.turn_id, turn_status=turn_status.get(row.turn_id, "unknown"),
            source=source, requested_path=first.requested_path if first else None,
            step=DeliveryStep(tool_call_id=first.call_id, tool="save_artifact") if first else None,
            download_url=f"/api/files/{row.id}", stages=stages,
        ))
    missing: list[MissingDeliverable] = []
    seen: set[tuple[str, str, str]] = set()
    for item in requested:
        name = item.requested_path or "save_artifact"
        key = (name, item.turn_id, "failed" if item.known else "unknown")
        if key in seen:
            continue
        seen.add(key)
        missing.append(MissingDeliverable(
            name=name, requested_path=item.requested_path, turn_id=item.turn_id,
            code="creation_failed" if item.known else "creation_unverified",
            retryable=item.known,
            next_action="request_artifact" if item.known else "refresh",
            failure=await _turn_failure(runtime, item.turn_id) if item.known else None,
        ))
    if acceptance:
        if report_id and report_id not in artifact_ids:
            missing.append(MissingDeliverable(
                name="research-report.json", requested_path=None, turn_id=None,
                code="report_artifact_missing", retryable=False, next_action="refresh", failure=None,
            ))
        elif not report_id and acceptance.get("research_report"):
            missing.append(MissingDeliverable(
                name="research-report.json", requested_path=None, turn_id=None,
                code="report_not_attached", retryable=True, next_action="request_artifact", failure=None,
            ))
    return SessionDelivery(
        deliverables=deliverables, missing=missing[:MISSING_LIMIT], limited=limited,
        execution=[TurnExecution(turn_id=turn.id, status=turn.status) for turn in turns],
        acceptance=[
            TurnAcceptance(turn_id=turn.id, accepted=turn.result_accepted, accepted_at=turn.accepted_at)
            for turn in turns
        ],
        notifications=[
            NotificationDelivery(
                event_id=state.event_id, kind=state.kind, turn_id=state.turn_id,
                destination_id=state.destination_id, state=state.state,
                attempts=state.attempts, error_code=state.error_code,
            ) for state in notification_states
        ],
    )
