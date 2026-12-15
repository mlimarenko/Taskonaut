"""Resolve tracker settlement from the original delivery and its independent review."""

import json
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from fastapi import HTTPException

from .acceptance_contracts import DeliverySubject, review_outcome
from .acceptance_models import AcceptanceDispatch, AcceptanceRecord
from .acceptance_service import delivery_ci_comparison, identity, provider_checks
from .agent_graph_delivery_result import delivery_status
from .agent_graph_delivery_return import CHILD, HANDOFF, receipt, return_origin
from .agent_graph_instance import admitted_parameters
from .goal_models import Goal
from .models import Turn, User


class MissingClaimParameters(PermissionError):
    """Safe diagnostic containing only the names of required launch parameters."""


@dataclass(frozen=True)
class DeliveryDecision:
    root_turn_id: str
    claim_turn_id: str
    issue_id: str
    claim_comment_id: str
    reviewer_session_id: str
    sha: str
    project_id: int
    iid: int
    mr_url: str
    pipeline_url: str
    accepted: bool


def _verified_url(url, suffix):
    if not isinstance(url, str) or re.search(r"[\s\x00-\x1f`\\]", url):
        raise PermissionError("The provider URL is unavailable.")
    parsed = urlsplit(url)
    if (parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or not parsed.path.endswith(suffix)):
        raise PermissionError("The provider URL does not identify the delivery.")
    return url.removesuffix(suffix)


async def delivery_decision(database, scope, submission_id: str) -> DeliveryDecision:
    try:
        async with database.sessions() as db:
            return await _decision(db, database, scope, submission_id)
    except MissingClaimParameters:
        raise
    except (HTTPException, KeyError, ValueError, OSError, TypeError) as error:
        raise PermissionError("The delivery evidence is incomplete.") from error


async def _decision(db, database, scope, submission_id):
    acceptance = database.acceptance
    row, value = await acceptance.load(db, submission_id)
    final = await acceptance.final(db, submission_id)
    subject = value.candidate.subject
    actor = await db.get(User, scope.actor_id)
    if (not actor or value.scope.actor_id != actor.id or not isinstance(subject, DeliverySubject)
            or value.candidate.phase != "source" or subject.pipeline_source != "merge_request_event"
            or final is None or final.pending or final.candidate != value.candidate
            or final.submission_id != submission_id or final.decision_id != acceptance.decision_id(submission_id)):
        raise PermissionError("No final source decision matches this candidate.")
    parent = await database.allowed_session(db, scope.session_id, actor, metadata_only=True)
    if parent.owner_id != actor.id or parent.visibility != "private" or parent.deleted or parent.archived:
        raise PermissionError("Only the private delivery owner can settle a tracker issue.")
    child = await db.get(Turn, row.turn_id)
    goal = await db.get(Goal, row.session_id)
    dispatch = await db.get(AcceptanceDispatch, submission_id)
    if (not child or child.session_id != row.session_id or child.actor_id != actor.id or child.status != "completed"
            or not goal or goal.owner_id != actor.id or goal.auth_version != actor.auth_version
            or goal.generation != row.generation or not goal.acceptance_summary or not dispatch
            or dispatch.summary.encode() != database.security.unseal(goal.acceptance_summary)
            or json.loads(dispatch.summary) != final.model_dump(mode="json")):
        raise PermissionError("The session no longer has this settlement.")

    child_event, origin = await receipt(db, database, CHILD, child.id)
    root_id = origin["root_turn_id"]
    root, _, _, _ = await database.graphs.read_terminal_delivery_pin(db, root_id)
    handoff_event, handoff = await receipt(db, database, HANDOFF, root_id)
    if (root.session_id != scope.session_id or root.actor_id != actor.id or root.status != "completed"
            or root.result_accepted is not True or goal.source_turn_id not in {root.id, child.id}
            or child.request_key != f"terminal-delivery:{root.id}"
            or (child_event.session_id, child_event.turn_id) != (child.session_id, child.id)
            or origin != {"root_turn_id": root.id, "child_turn_id": child.id, "child_session_id": child.session_id}
            or (handoff_event.session_id, handoff_event.turn_id) != (root.session_id, root.id)
            or handoff["child_turn_id"] != child.id or handoff["child_session_id"] != child.session_id
            or handoff["proof"]["root_turn_id"] != root.id):
        raise PermissionError("The delivery belongs to another preparation.")
    pins = await admitted_parameters(database, db, root.id)
    missing = [key for key in ("youtrack_claim_turn_id", "youtrack_issue_id", "youtrack_claim_comment_id")
               if not pins.get(key)]
    if missing:
        raise MissingClaimParameters("Missing original delivery launch parameters: " + ", ".join(missing))
    claim_turn = pins["youtrack_claim_turn_id"]
    issue = pins["youtrack_issue_id"]
    comment = pins["youtrack_claim_comment_id"]
    if (not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", claim_turn) or not re.fullmatch(r"\d+-\d+", issue)
            or not re.fullmatch(r"\d+-\d+", comment)):
        raise PermissionError("The preparation did not pin the original claim.")
    original = await db.get(Turn, claim_turn)
    if (not original or original.session_id != root.session_id or original.actor_id != actor.id
            or original.status != "completed" or original.result_accepted is not True
            or original.created_at >= root.created_at):
        raise PermissionError("The original claim did not precede this delivery.")
    review, _, fingerprint = await acceptance.assigned_review(db, submission_id)
    reviewer = review.reviewer.session_id
    expected = "accepted" if final.accepted else "changes_requested"
    saved = await db.get(AcceptanceRecord, identity(submission_id, "review", reviewer))
    if (not saved or dispatch.reviewer_session_id != reviewer or reviewer in {scope.session_id, child.session_id}
            or review.candidate != final.candidate or review.outcome != expected
            or review.receipt_id not in final.receipt_references
            or review.judgments != final.review_judgments or review_outcome(review.judgments) != expected
            or json.loads(await acceptance.objects.get(saved.object_id)) != {
                "receipt": review.model_dump(mode="json"), "answer_fingerprint": fingerprint,
            }):
        raise PermissionError("The independent review does not match the decision.")
    if final.accepted:
        session = await database.allowed_session(db, child.session_id, actor, metadata_only=True)
        status, _ = await delivery_status(db, database, session, child, goal)
        if (status != "accepted" or goal.status != "complete" or final.gaps or not final.required_checks
                or any(check.state != "success" for check in final.required_checks)):
            raise PermissionError("The delivery has not been accepted.")
    else:
        returned = await return_origin(db, database, actor, child.session_id, submission_id)
        if returned.root.id != root.id or not returned.steps or dispatch.state != "blocked":
            raise PermissionError("No approved rework route remains.")

    head = await db.get(AcceptanceRecord, identity(submission_id, "provider", "submitted_head"))
    if not head:
        raise PermissionError("The submitted head has no provider receipt.")
    observation = json.loads(await acceptance.objects.get(head.object_id))["observation"]
    if (observation.get("draft") is not False or observation.get("mr_id") != subject.mr_id
            or delivery_ci_comparison(subject, observation).state != "green"
            or not provider_checks(value, observation, head.object_id).ready(subject)):
        raise PermissionError("The exact merge request pipeline was not confirmed green.")
    pipeline_url = observation["pipeline"]["web_url"]
    if _verified_url(subject.web_url, f"/-/merge_requests/{subject.iid}") != _verified_url(
        pipeline_url, f"/-/pipelines/{subject.pipeline_id}",
    ):
        raise PermissionError("The pipeline and merge request belong to different projects.")
    return DeliveryDecision(root.id, claim_turn, issue, comment, reviewer, subject.sha, int(subject.project_id),
                            subject.iid, subject.web_url, pipeline_url, final.accepted)
