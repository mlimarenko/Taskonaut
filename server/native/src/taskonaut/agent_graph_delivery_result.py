"""Show the owner's terminal delivery in the conversation that authorized it."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import load_only

from .acceptance_contracts import REVIEW_JUDGMENT_AREAS, DeliverySubject
from .acceptance_models import AcceptanceDispatch, AcceptanceSubmission
from .agent_graph_delivery_return import CHILD, HANDOFF, receipt, receipt_value
from .goal_models import Goal
from .models import Event, Session, Turn, User

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from .database import Database

DeliveryResultState = Literal["running", "checking", "blocked", "awaiting_decision", "accepted"]


class DeliveryMergeRequest(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    iid: int
    url: str


class TerminalDeliveryResult(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    turn_id: str
    session_id: str
    state: DeliveryResultState
    merge_request: DeliveryMergeRequest | None


async def delivery_status(
    db: AsyncSession, database: Database, session: Session, child: Turn, goal: Goal,
) -> tuple[DeliveryResultState, DeliveryMergeRequest | None]:
    from .acceptance_service import AcceptanceSummary

    active = goal.status == "active" and not session.archived
    if child.status != "completed" or child.result_accepted is not True:
        return ("running" if active and child.status not in {"completed", "failed", "stopped"} else "blocked"), None
    if goal.acceptance_summary is None:
        return ("checking" if active else "blocked"), None
    try:
        retained = database.security.unseal(goal.acceptance_summary)
        summary = AcceptanceSummary.model_validate_json(retained)
    except (InvalidToken, ValueError):
        return "blocked", None
    submission = await db.get(AcceptanceSubmission, summary.submission_id)
    candidate = summary.candidate
    subject = candidate.subject
    if (
        submission is None or (submission.session_id, submission.turn_id, submission.generation)
        != (child.session_id, child.id, goal.generation)
        or (candidate.session_id, candidate.generation) != (child.session_id, goal.generation)
        or not isinstance(subject, DeliverySubject) or subject.pipeline_source != "merge_request_event"
    ):
        return "blocked", None
    judgments = summary.review_judgments
    reviewed = (
        len(judgments) == len(REVIEW_JUDGMENT_AREAS)
        and {item.area for item in judgments if item.verdict == "accepted"} == set(REVIEW_JUDGMENT_AREAS)
    )
    # The MR exists as soon as the candidate is pinned, even when acceptance is
    # still blocked or pending. The source chat must link it instead of showing
    # only a generic blocked state.
    mr = DeliveryMergeRequest(iid=subject.iid, url=subject.web_url) if subject.web_url else None
    if reviewed and mr is not None:
        dispatch = await db.get(AcceptanceDispatch, summary.submission_id)
        # Settlement saves the same pinned candidate in both rows atomically.
        if dispatch is None or dispatch.summary.encode() != retained:
            return "blocked", None
        if (
            active and dispatch.state == "waiting_ci" and summary.pending and summary.decision_id is None
            and summary.delivery_ci_ready is True
            and tuple(gap.code for gap in summary.gaps) == ("external_decision_pending",)
        ):
            return "awaiting_decision", mr
        if (
            dispatch.state == "accepted" and summary.accepted and not summary.pending
            and await database.acceptance.matches_final_summary(db, summary)
        ):
            return "accepted", mr
    # A blocked settlement still leaves the exact merge request as the owner's
    # next action. Paused, stopped or archived work keeps it hidden.
    visible = not session.archived and goal.status in {"active", "blocked"}
    return ("checking" if active and summary.pending else "blocked"), (mr if visible else None)


async def terminal_delivery_results(
    db: AsyncSession, database: Database, actor: User, parent: Session,
) -> list[TerminalDeliveryResult]:
    """Project current acceptance; never copy the child's answer into shared history."""
    principal = getattr(actor, "product_principal", None)
    if (parent.owner_id != actor.id or parent.surface != "web" or parent.deleted
            or (principal is not None and (principal.machine or not principal.individual))):
        return []
    handoffs = await db.scalars(
        select(Event).join(Turn, (Turn.id == Event.turn_id) & (Turn.session_id == Event.session_id)).where(
            Event.session_id == parent.id, Event.kind == HANDOFF, Turn.actor_id == actor.id,
            Turn.status == "completed", Turn.result_accepted.is_(True),
        ).order_by(Event.id)
    )
    results = []
    for event in handoffs:
        root_id = event.turn_id
        if event.identity != f"graph-terminal-delivery:{root_id}":
            continue
        try:
            handoff = receipt_value(database, event)
            child_id, child_session = handoff.get("child_turn_id"), handoff.get("child_session_id")
            proof = handoff.get("proof")
            if (not isinstance(child_id, str) or not isinstance(child_session, str)
                    or not isinstance(proof, dict) or proof.get("root_turn_id") != root_id):
                continue
            child_event, origin = await receipt(db, database, CHILD, child_id)
            if ((child_event.session_id, child_event.turn_id) != (child_session, child_id)
                    or origin != {"root_turn_id": root_id, "child_session_id": child_session, "child_turn_id": child_id}):
                continue
            session = await database.allowed_session(db, child_session, actor, metadata_only=True)
        except HTTPException as error:
            if error.status_code not in {403, 404, 409}:
                raise
            continue
        if session.owner_id != actor.id or (session.visibility, session.surface) != ("private", "web"):
            continue
        child = await db.get(Turn, child_id, options=(load_only(
            Turn.id, Turn.session_id, Turn.actor_id, Turn.request_key, Turn.status, Turn.result_accepted, raiseload=True,
        ),))
        goal = await db.get(Goal, child_session)
        if (
            child is None or (child.session_id, child.actor_id, child.request_key)
            != (child_session, actor.id, f"terminal-delivery:{root_id}")
            or goal is None or goal.owner_id != actor.id or goal.source_turn_id not in {root_id, child_id}
        ):
            continue
        state, merge_request = await delivery_status(db, database, session, child, goal)
        results.append(TerminalDeliveryResult(
            turn_id=root_id, session_id=child_session, state=state, merge_request=merge_request,
        ))
    return results
