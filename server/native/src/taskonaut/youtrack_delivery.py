"""Resolve tracker settlement from the original delivery and its independent review."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from app.youtrack_tools import CLAIM_OPERATION, SETTLE_OPERATION
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import select

from .acceptance import CheckReceipt, MergeReceipt
from .acceptance_contracts import DeliveryAcceptancePolicy, DeliverySubject, review_outcome
from .acceptance_models import AcceptanceDispatch, AcceptanceRecord
from .acceptance_service import (
    PUSH_REOBSERVATION_TTL,
    PushReobservationRequest,
    delivery_ci_comparison,
    identity,
    provider_checks,
    push_reobservation_now,
    push_reobservation_record_id,
    reobservation_policy,
    validate_fresh_push_observation,
)
from .agent_graph_delivery_result import delivery_status
from .agent_graph_delivery_return import CHILD, HANDOFF, receipt, return_origin
from .agent_graph_instance import admitted_parameters
from .agent_graph_models import AgentGraphAdmission
from .connections import scoped_operation_name
from .connector_effects import load_evidence
from .contracts import Grant
from .goal_models import Goal, GoalTurn
from .models import Effect, Event, Message, MessageSource, Session, Turn, User
from .youtrack_claim import confirmed_claim


class MissingClaimParameters(PermissionError):
    """Safe diagnostic containing only the names of required launch parameters."""


class DirectSettlementDenied(PermissionError):
    """Safe refusal for a direct host-merge settlement binding."""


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
    direct_goal: bool = False
    tracker_completion_stage: str | None = None


@dataclass(frozen=True)
class DirectSettlementContext:
    """Canonical accepted source host-merge goal records ready for settlement."""

    row: Any
    value: Any
    final: Any
    subject: DeliverySubject
    actor: User
    session: Session
    root: Turn
    goal: Goal
    policy: DeliveryAcceptancePolicy
    dispatch: AcceptanceDispatch
    reviewer_session_id: str
    merge: MergeReceipt
    observation: dict[str, Any]
    reference: str
    pipeline_url: str
    grant: Grant
    issue_id: str
    project: str
    claim_comment_id: str
    current_grants: list[Grant]


def _verified_url(url, suffix):
    if not isinstance(url, str) or re.search(r"[\s\x00-\x1f`\\]", url):
        raise PermissionError("The provider URL is unavailable.")
    parsed = urlsplit(url)
    if (parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or not parsed.path.endswith(suffix)):
        raise PermissionError("The provider URL does not identify the delivery.")
    return url.removesuffix(suffix)


async def delivery_decision(database, scope, submission_id: str, *, grant=None,
                            issue_id=None, project=None, arguments=None) -> DeliveryDecision:
    try:
        async with database.sessions() as db:
            return await _decision(
                db, database, scope, submission_id, grant=grant, issue_id=issue_id,
                project=project, arguments=arguments,
            )
    except (MissingClaimParameters, DirectSettlementDenied):
        raise
    except (HTTPException, KeyError, ValueError, OSError, TypeError, InvalidToken) as error:
        raise PermissionError("The delivery evidence is incomplete.") from error


async def _decision(db, database, scope, submission_id, *, grant=None, issue_id=None,
                    project=None, arguments=None):
    acceptance = database.acceptance
    row, value = await acceptance.load(db, submission_id)
    final = await acceptance.final(db, submission_id)
    subject = value.candidate.subject
    actor = await db.get(User, scope.actor_id)
    contract = value.scope.goal_contract
    terms = contract.terms if contract is not None else None
    policy = terms.acceptance_policy if terms is not None else None
    if isinstance(policy, DeliveryAcceptancePolicy) and policy.external_decision is None:
        return await _direct_decision(
            db, database, scope, submission_id, row, value, final, subject, actor,
            policy=policy, terms=terms, grant=grant, issue_id=issue_id, project=project,
            arguments=arguments,
        )
    return await _terminal_decision(db, database, scope, submission_id, row, value, final, subject, actor)


async def _terminal_decision(db, database, scope, submission_id, row, value, final, subject, actor):
    acceptance = database.acceptance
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


async def _direct_decision(db, database, scope, submission_id, row, value, final, subject, actor,
                           *, policy, terms, grant, issue_id, project, arguments):
    """Resolve an ordinary owner-authored source host-merge goal from saved records."""
    try:
        return await _direct_decision_records(
            db, database, scope, submission_id, row, value, final, subject, actor,
            policy=policy, terms=terms, grant=grant, issue_id=issue_id, project=project,
            arguments=arguments,
        )
    except DirectSettlementDenied:
        raise
    except PermissionError as error:
        raise DirectSettlementDenied(str(error)) from error


async def direct_settlement_context(
    database, db, session_id: str, submission_id: str, actor,
    *, grant=None, issue_id=None, project=None, reobserve=False,
) -> DirectSettlementContext:
    """Validate the accepted source host-merge records shared by settlement admission."""
    acceptance = database.acceptance
    row, value = await acceptance.load(db, submission_id)
    final = await acceptance.final(db, submission_id)
    subject = value.candidate.subject
    contract = value.scope.goal_contract
    terms = contract.terms if contract is not None else None
    policy = terms.acceptance_policy if terms is not None else None
    if (not actor or not actor.enabled or value.scope.actor_id != actor.id
            or not isinstance(subject, DeliverySubject) or final is None
            or value.candidate.phase != "source" or terms is None or terms.acceptance_phase != "source"
            or not isinstance(policy, DeliveryAcceptancePolicy)
            or subject.pipeline_source != "merge_request_event"
            or policy.pipeline_source != "merge_request_event"
            or policy.external_decision is not None or policy.structured_review is not None):
        raise PermissionError("Only an ordinary owner-authored source host-merge goal can settle directly.")
    if (policy.grant_id != subject.grant_id or policy.project_id != subject.project_id
            or policy.target_branch != subject.target_branch
            or policy.expected_target_protected != subject.target_protected
            or subject.web_url is None or not re.fullmatch(r"[1-9][0-9]*", subject.project_id)):
        raise PermissionError("The source submission does not match the owner host-merge terms.")
    push = policy.default_branch_push
    if push is not None and (push.target_branch != policy.target_branch
            or push.base_sha != subject.base_sha
            or subject.pipeline_id is not None or not subject.target_protected):
        raise PermissionError("The default-branch push policy does not match the source submission.")
    if push is None and subject.pipeline_id is None:
        raise PermissionError("A missing merge request pipeline requires default-branch push delivery.")

    session = await database.allowed_session(db, session_id, actor, metadata_only=True)
    if (session.owner_id != actor.id or session.visibility != "private" or session.surface != "web"
            or session.deleted or session.archived or value.scope.visibility != "private"
            or value.scope.surface != "web" or value.scope.session_id != session.id
            or row.session_id != session.id):
        raise PermissionError("Only the same private web delivery session can settle this goal.")

    root = await db.get(Turn, row.turn_id)
    goal = await db.get(Goal, row.session_id)
    if (root is None or root.session_id != session.id or root.actor_id != actor.id
            or root.parent_turn is not None or root.status != "completed"
            or root.result_accepted is not True or not root.result_fingerprint):
        raise PermissionError("The source submission requires its original completed web root.")
    if (not goal or goal.session_id != session.id or goal.owner_id != actor.id
            or goal.auth_version != actor.auth_version or goal.generation != row.generation
            or goal.source_turn_id != root.id or goal.status != ("blocked" if reobserve else "complete")
            or not goal.acceptance_summary):
        raise PermissionError("The direct host-merge goal is not complete for its current owner.")
    binding = await db.get(GoalTurn, root.id)
    if (binding is None or binding.session_id != session.id
            or binding.generation != goal.generation or binding.generated is not False):
        raise PermissionError("The source submission is not the owner-authored goal root.")
    if (root.request_key.startswith("terminal-delivery:")
            or await db.scalar(select(Event.id).where(Event.identity.in_((
                f"graph-terminal-delivery-child:{root.id}", f"graph-terminal-delivery:{root.id}",
            ))).limit(1))):
        raise PermissionError("A terminal executor delivery cannot settle as a direct goal.")

    if (contract is None or contract.generation != goal.generation or contract.session_id != session.id
            or value.scope.goal_generation != goal.generation):
        raise PermissionError("The source submission lost its admitted goal contract.")
    try:
        current_contract = database.goals.contract(goal)
    except (ValueError, TypeError, InvalidToken) as error:
        raise PermissionError("The admitted engineering goal contract is unreadable.") from error
    if current_contract is None or current_contract != contract:
        raise PermissionError("The admitted engineering goal contract changed.")

    message = await db.scalar(select(Message).where(Message.identity == f"user:{root.id}"))
    source = await db.get(MessageSource, f"user:{root.id}")
    if (message is None or (message.session_id, message.turn_id, message.author_id, message.role)
            != (session.id, root.id, actor.id, "user")
            or source is None or source.kind != "web"):
        raise PermissionError("The source goal root has no owner-authored web input.")
    try:
        provenance = json.loads(database.security.unseal(source.data))
    except (InvalidToken, ValueError, TypeError) as error:
        raise PermissionError("The source goal root provenance is unreadable.") from error
    if not isinstance(provenance, dict) or provenance.get("sent_as_goal") is not True:
        raise PermissionError("The source goal root is not an owner-authored goal input.")

    origin_row = await db.get(AcceptanceRecord, identity(submission_id, "origin", root.id))
    if origin_row is None:
        raise PermissionError("The source submission has no retained origin receipt for its completed root.")
    try:
        origin_value = json.loads(await acceptance.objects.get(origin_row.object_id))
    except (FileNotFoundError, OSError, ValueError, TypeError) as error:
        raise PermissionError("The source submission origin receipt is unreadable.") from error
    if (not isinstance(origin_value, dict)
            or origin_value.get("candidate") != value.candidate.model_dump(mode="json")
            or origin_value.get("input_id") != row.input_id
            or origin_value.get("answer_fingerprint") != root.result_fingerprint
            or origin_value.get("implementers") != [item.model_dump() for item in value.implementers]):
        raise PermissionError("The source submission does not match its original completed root.")

    try:
        current_grants = await database.scope_grants(db, value.scope, session)
    except (HTTPException, PermissionError) as error:
        raise PermissionError("The original account grants are no longer current.") from error
    if current_grants != value.scope.grants:
        raise PermissionError("The original account grants are no longer current.")

    if grant is None:
        enrolled = database.settings.youtrack_claim_grant
        matches = [item for item in current_grants if item.kind == "youtrack" and item.id == enrolled]
        if not isinstance(enrolled, str) or not enrolled or len(matches) != 1:
            raise PermissionError("The enrolled YouTrack claim grant is unavailable for this source goal.")
        grant = matches[0]
    if grant.kind != "youtrack" or not any(
        (item.id, item.kind, item.revision) == (grant.id, grant.kind, grant.revision)
        for item in current_grants
    ):
        raise PermissionError("The current YouTrack grant was not selected for this source goal.")

    claim_name = scoped_operation_name(grant.kind, grant.id, CLAIM_OPERATION)
    claim_rows = list(await db.scalars(select(Effect).where(
        Effect.session_id == session.id, Effect.turn_id == root.id,
        Effect.tool_name == claim_name, Effect.state == "confirmed",
    )))
    if len(claim_rows) != 1:
        raise PermissionError("The source goal requires one unambiguous original same-turn YouTrack claim.")
    claim_row = claim_rows[0]
    try:
        evidence = load_evidence(database, claim_row)
    except (ToolFailed, ValueError) as error:
        raise PermissionError("The original claim receipt is unreadable.") from error
    claim_binding = evidence.binding
    if (claim_row.actor_id != actor.id or claim_row.settled_at is None
            or evidence.requester_auth_version != actor.auth_version
            or evidence.requester_role != actor.role
            or claim_binding.grant_id != grant.id or claim_binding.operation != CLAIM_OPERATION
            or claim_binding.scope.session_id != session.id or claim_binding.scope.actor_id != actor.id
            or claim_binding.scope.turn_id != root.id
            or claim_binding.scope.visibility != "private" or claim_binding.scope.surface != "web"
            or claim_binding.scope.grants_key != value.scope.grants_key):
        raise PermissionError("The original claim receipt does not belong to this private source scope and grant.")
    if issue_id is None or project is None:
        raw = evidence.readbacks[-1] if evidence.readbacks else None
        raw_issue = raw.get("issue_id") if isinstance(raw, dict) else None
        raw_project = raw.get("project") if isinstance(raw, dict) else None
        if (not isinstance(raw_issue, str) or not re.fullmatch(r"\d+-\d+", raw_issue)
                or not isinstance(raw_project, dict) or set(raw_project) != {"id"}
                or not isinstance(raw_project["id"], str) or not re.fullmatch(r"\d+-\d+", raw_project["id"])):
            raise PermissionError("The original claim receipt does not belong to this private source scope and grant.")
        if issue_id is not None and issue_id != raw_issue or project is not None and project != raw_project["id"]:
            raise PermissionError("The original same-turn YouTrack claim is not confirmed for this issue and project.")
        issue_id, project = raw_issue, raw_project["id"]
    claim_value = confirmed_claim(evidence, grant, issue_id, project)
    if claim_value is None or not re.fullmatch(r"\d+-\d+", str(claim_value.get("comment_id"))):
        raise PermissionError("The original same-turn YouTrack claim is not confirmed for this issue and project.")
    comment_id = claim_value["comment_id"]

    other_claims = list(await db.scalars(select(Effect).where(
        Effect.session_id == session.id, Effect.tool_name == claim_name, Effect.state == "confirmed",
    )))
    for other in other_claims:
        if other.id == claim_row.id:
            continue
        if other.turn_id == root.id:
            raise PermissionError("The source goal has ambiguous confirmed claims in the same turn.")
        if (not other.created_at or not claim_row.created_at
                or other.created_at >= claim_row.created_at
                or not other.settled_at or other.settled_at >= claim_row.settled_at):
            raise PermissionError("A later claim superseded the original source claim.")

    dispatch = await db.get(AcceptanceDispatch, submission_id)
    if (final is None or final.pending
            or (final.outcome not in {"blocked", "failed"} if reobserve else
                not final.accepted or final.outcome != "accepted" or bool(final.gaps))
            or final.decision_id != acceptance.decision_id(submission_id)
            or final.submission_id != submission_id or final.candidate != value.candidate
            or not final.required_checks
            or (not reobserve and any(item.state != "success" for item in final.required_checks))
            or not await acceptance.matches_final_summary(db, final)):
        raise PermissionError("The current goal decision is not complete and accepted.")
    if (dispatch is None or dispatch.state != ("blocked" if reobserve else "accepted")
            or dispatch.summary.encode() != database.security.unseal(goal.acceptance_summary)
            or json.loads(dispatch.summary) != final.model_dump(mode="json")):
        raise PermissionError("The session no longer has this accepted goal settlement.")

    review, opinion, fingerprint = await acceptance.assigned_review(db, submission_id)
    reviewer = review.reviewer.session_id
    saved = await db.get(AcceptanceRecord, identity(submission_id, "review", reviewer))
    if (not saved or dispatch.reviewer_session_id != reviewer
            or review.reviewer.principal_id != f"agent:{reviewer}"
            or reviewer in {session.id, root.session_id}
            or reviewer in {item.session_id for item in value.implementers}
            or review.outcome != "accepted" or opinion.outcome != "accepted"
            or review.candidate != final.candidate or review.receipt_id not in final.receipt_references
            or review.judgments != final.review_judgments):
        raise PermissionError("The independent review does not match the accepted decision.")
    try:
        saved_review = json.loads(await acceptance.objects.get(saved.object_id))
    except (FileNotFoundError, OSError, ValueError, TypeError) as error:
        raise PermissionError("The independent review receipt is unreadable.") from error
    if saved_review != {"receipt": review.model_dump(mode="json"), "answer_fingerprint": fingerprint}:
        raise PermissionError("The independent review does not match the accepted decision.")

    merge_row = await db.get(AcceptanceRecord, identity(submission_id, "merge", "receipt"))
    if merge_row is None:
        raise PermissionError("The accepted source goal has no host merge receipt.")
    try:
        merge = MergeReceipt.model_validate_json(await acceptance.objects.get(merge_row.object_id))
    except (FileNotFoundError, OSError, ValueError, TypeError) as error:
        raise PermissionError("The host merge receipt is unreadable.") from error
    if (merge.receipt_id != merge_row.id or merge.receipt_id != identity(submission_id, "merge", "receipt")
            or merge.candidate != value.candidate or merge.outcome != "merged"
            or merge.merge_commit_sha is None or not merge.matches(subject)
            or merge.issuer != "taskonaut:reviewed-delivery"
            or merge.evidence_reference != merge.receipt_id
            or merge.receipt_id not in final.receipt_references):
        raise PermissionError("The host merge receipt does not match this accepted source goal.")

    if reobserve:
        if push is None:
            raise PermissionError("Reobservation requires a default-branch push delivery.")
        observation, reference = await decision_linked_push_observation(
            db, acceptance, submission_id, value, final, merge,
        )
        pipeline = observation["pipeline"]
        pipeline_url = pipeline.get("web_url")
        if _verified_url(subject.web_url, f"/-/merge_requests/{subject.iid}") != _verified_url(
            pipeline_url, f"/-/pipelines/{pipeline['id']}",
        ):
            raise PermissionError("The pipeline and merge request belong to different projects.")
        return DirectSettlementContext(
            row, value, final, subject, actor, session, root, goal, policy, dispatch, reviewer,
            merge, observation, reference, pipeline_url, grant, issue_id, project, comment_id,
            current_grants,
        )
    observation, reference, preflight, provider_value = await _direct_provider_observation(
        db, database, acceptance, submission_id, value, final,
    )
    try:
        if push is None:
            if preflight != provider_value:
                raise PermissionError("The provider evidence does not match the saved host merge preflight.")
            if subject.pipeline_id is None:
                raise PermissionError("The exact merge request pipeline identity is unavailable.")
            if observation.get("complete") is not True:
                raise PermissionError("The exact merge request pipeline evidence is incomplete.")
            if "draft" in observation and observation.get("draft") is not False:
                raise PermissionError("The merge request is not a confirmed non-draft delivery.")
            if "mr_id" in observation and observation.get("mr_id") != subject.mr_id:
                raise PermissionError("The provider evidence names another merge request.")
            if subject.base_sha is not None:
                if observation.get("draft") is not False or observation.get("mr_id") != subject.mr_id:
                    raise PermissionError("The exact merge request delivery is not confirmed.")
                comparison = delivery_ci_comparison(subject, observation)
                if comparison.state != "green":
                    raise PermissionError("The exact merge request pipeline was not confirmed green.")
            elif observation.get("comparison") is not None:
                raise PermissionError("The CI comparison does not identify this exact delivery subject.")
            checked = provider_checks(value, observation, reference)
        else:
            _validate_direct_push_preflight(policy, subject, preflight)
            if (observation.get("complete") is not True
                    or observation.get("unavailable") is not None
                    or observation.get("comparison") is not None):
                raise PermissionError("The exact default push pipeline evidence is incomplete.")
            checked = provider_checks(value, observation, reference, merge_receipt=merge)
    except PermissionError:
        raise
    except (ValueError, TypeError, KeyError) as error:
        raise PermissionError("The exact merge request pipeline provider evidence is invalid.") from error
    pipeline = observation["pipeline"]
    if (pipeline.get("status") != "success" or not checked.ready(subject)
            or {item.name for item in final.required_checks} != set(checked.required)
            or any(item.receipt_id not in final.receipt_references for item in checked.receipts)):
        raise PermissionError("The exact merge request pipeline was not confirmed successful.")
    pipeline_url = pipeline.get("web_url")
    pipeline_id = subject.pipeline_id if push is None else pipeline.get("id")
    if _verified_url(subject.web_url, f"/-/merge_requests/{subject.iid}") != _verified_url(
        pipeline_url, f"/-/pipelines/{pipeline_id}",
    ):
        raise PermissionError("The pipeline and merge request belong to different projects.")
    return DirectSettlementContext(
        row, value, final, subject, actor, session, root, goal, policy, dispatch, reviewer,
        merge, observation, reference, pipeline_url, grant, issue_id, project, comment_id,
        current_grants,
    )


async def _reobservation_record(
    database, db, submission_id: str, record_id: str, key: str,
) -> dict[str, Any]:
    acceptance = database.acceptance
    row = await db.get(AcceptanceRecord, record_id)
    if (row is None or row.id != record_id or row.submission_id != submission_id
            or row.kind != "push_reobservation" or row.identity != key):
        raise PermissionError("The reobservation evidence is unavailable.")
    try:
        value = json.loads(await acceptance.objects.get(row.object_id))
    except (FileNotFoundError, OSError, ValueError, TypeError) as error:
        raise PermissionError("The reobservation evidence is unreadable.") from error
    if not isinstance(value, dict):
        raise PermissionError("The reobservation evidence is malformed.")
    return value


async def require_reobservation(
    database, db, submission_id: str, context: DirectSettlementContext, actor: User, *,
    settlement_turn_id: str | None = None,
) -> None:
    """Revalidate sealed owner consent, freshness and exact evidence before dispatch."""
    consent_id = push_reobservation_record_id(submission_id, "consent")
    success_id = push_reobservation_record_id(submission_id, "success")
    consent = await _reobservation_record(database, db, submission_id, consent_id, "consent")
    success = await _reobservation_record(database, db, submission_id, success_id, "success")
    if set(consent) != {
        "request", "actor_id", "auth_version", "started_at", "expires_at",
        "decision_id", "provider_reference", "merge_receipt_id",
    }:
        raise PermissionError("The reobservation consent is malformed.")
    if set(success) != {
        "consent_id", "decision_id", "provider_reference", "merge_receipt_id",
        "policy", "observation", "finished_at",
    }:
        raise PermissionError("The reobservation success evidence is malformed.")
    try:
        request = PushReobservationRequest.model_validate(consent["request"])
        started = datetime.fromisoformat(consent["started_at"])
        expires = datetime.fromisoformat(consent["expires_at"])
        finished = datetime.fromisoformat(success["finished_at"])
        if started.tzinfo is None or expires.tzinfo is None or finished.tzinfo is None:
            raise ValueError("Naive reobservation authority timestamps are invalid.")
    except (ValueError, TypeError) as error:
        raise PermissionError("The reobservation authority is malformed.") from error
    current = push_reobservation_now()
    if current >= expires:
        raise PermissionError("The reobservation authority expired.")
    if (expires <= started or expires - started > PUSH_REOBSERVATION_TTL
            or finished < started or finished > expires or started > current):
        raise PermissionError("The reobservation authority is not fresh or bounded.")
    if (actor.id != context.value.scope.actor_id or consent["actor_id"] != actor.id
            or consent["auth_version"] != actor.auth_version
            or consent["decision_id"] != context.final.decision_id
            or consent["provider_reference"] != context.reference
            or consent["merge_receipt_id"] != context.merge.receipt_id
            or request.submission_id != submission_id
            or request.pipeline_id != context.observation["pipeline"]["id"]):
        raise PermissionError("The reobservation consent does not match this delivery authority.")
    if (success["consent_id"] != consent_id
            or success["decision_id"] != context.final.decision_id
            or success["provider_reference"] != context.reference
            or success["merge_receipt_id"] != context.merge.receipt_id):
        raise PermissionError("The reobservation success does not match this delivery decision.")
    try:
        replacement = reobservation_policy(context, request)
        if success["policy"] != replacement.model_dump(mode="json"):
            raise PermissionError("The reobservation policy does not match the sealed consent.")
        validate_fresh_push_observation(context, replacement, success["observation"])
    except PermissionError:
        raise
    except (ValueError, TypeError, KeyError, IndexError) as error:
        raise PermissionError("The reobservation evidence is invalid.") from error
    if settlement_turn_id is not None:
        turn = await db.get(Turn, settlement_turn_id)
        if (turn is None or turn.session_id != context.session.id or turn.actor_id != actor.id
                or turn.parent_turn is not None
                or turn.request_key != f"youtrack-settlement:{submission_id}"):
            raise PermissionError("Only the host-generated settlement turn can settle this reobservation.")
        if (await db.scalar(select(Message.id).where(Message.turn_id == turn.id).limit(1)) is not None
                or await db.get(MessageSource, f"user:{turn.id}") is not None):
            raise PermissionError("Only the host-generated settlement turn can settle this reobservation.")
        admission = await db.get(AgentGraphAdmission, turn.id)
        if admission is None or admission.turn_id != turn.id or admission.root_turn_id != turn.id:
            raise PermissionError("The reobservation settlement turn is not host-admitted.")


async def direct_reobservation_context(
    database, db, session_id: str, submission_id: str, actor,
    *, grant=None, issue_id=None, project=None, settlement_turn_id: str | None = None,
) -> DirectSettlementContext:
    """Reuse the blocked direct-settlement validation and its owner reobservation binding."""
    context = await direct_settlement_context(
        database, db, session_id, submission_id, actor,
        grant=grant, issue_id=issue_id, project=project, reobserve=True,
    )
    await require_reobservation(
        database, db, submission_id, context, actor, settlement_turn_id=settlement_turn_id,
    )
    return context


async def _direct_decision_records(db, database, scope, submission_id, row, value, final, subject, actor,
                                   *, policy, terms, grant, issue_id, project, arguments):
    missing = [name for name, item in (("grant", grant), ("issue", issue_id), ("project", project))
               if item is None]
    if missing:
        raise PermissionError("The direct host-merge settlement is missing: " + ", ".join(missing) + ".")
    if (not isinstance(issue_id, str) or not re.fullmatch(r"\d+-\d+", issue_id)
            or not isinstance(project, str) or not re.fullmatch(r"\d+-\d+", project)):
        raise PermissionError("The direct host-merge settlement requires exact YouTrack issue and project IDs.")
    if grant.kind != "youtrack":
        raise PermissionError("The direct host-merge settlement requires the enrolled YouTrack grant.")
    reobservation = await db.get(
        AcceptanceRecord, push_reobservation_record_id(submission_id, "success"),
    ) is not None
    if reobservation:
        context = await direct_reobservation_context(
            database, db, scope.session_id, submission_id, actor,
            grant=grant, issue_id=issue_id, project=project, settlement_turn_id=scope.turn_id,
        )
    else:
        context = await direct_settlement_context(
            database, db, scope.session_id, submission_id, actor,
            grant=grant, issue_id=issue_id, project=project,
        )
    if scope.visibility != "private" or scope.surface != "web":
        raise PermissionError("Only the same private web delivery session can settle this goal.")
    settlement_turn = await db.get(Turn, scope.turn_id)
    if (settlement_turn is None or settlement_turn.session_id != context.session.id
            or settlement_turn.actor_id != actor.id or settlement_turn.status != "running"
            or context.session.active_turn != settlement_turn.id or context.session.status != "running"):
        raise PermissionError("The settlement does not belong to this private delivery session.")
    if not any(
        (item.id, item.kind, item.revision) == (grant.id, grant.kind, grant.revision)
        for item in scope.grants
    ):
        raise PermissionError("The YouTrack settlement grant is not current for this scope.")
    await _require_direct_effects_clear(
        db, database, scope, context.session, context.value, actor, context.grant,
        issue_id=context.issue_id, project=context.project, submission_id=submission_id,
        arguments=arguments,
    )
    return DeliveryDecision(
        context.root.id, context.root.id, context.issue_id, context.claim_comment_id,
        context.reviewer_session_id, context.subject.sha, int(context.subject.project_id),
        context.subject.iid, context.subject.web_url, context.pipeline_url, True, direct_goal=True,
        tracker_completion_stage="review" if reobservation else context.policy.tracker_completion_stage,
    )


async def _require_direct_effects_clear(
    db, database, scope, session, value, actor, grant, *, issue_id, project, submission_id,
    arguments,
):
    """Allow only the exact current settlement invocation while reserved or active."""
    settle_name = scoped_operation_name(grant.kind, grant.id, SETTLE_OPERATION)
    session_ids = {session.id, *(item.session_id for item in value.implementers)}
    rows = list(await db.scalars(select(Effect).where(Effect.session_id.in_(session_ids))))
    graph = scope.graph
    frontier = await database.goals.acceptance_input_frontier(db, scope.turn_id)
    product = grant.policy.get("product") or {}
    expected_arguments = dict(arguments) if isinstance(arguments, dict) else {
        "issue_id": issue_id, "submission_id": submission_id,
        **({"project": project} if product.get("account_scope") == "full" else {}),
    }
    allowed = False
    for row in rows:
        if row.state in {"confirmed", "not_dispatched"}:
            continue
        if row.state != "pending" or allowed:
            raise PermissionError("An unresolved action remains in the delivery session.")
        try:
            evidence = load_evidence(database, row)
            stored_arguments = json.loads(database.security.unseal(row.arguments))
        except (ToolFailed, ValueError, TypeError, InvalidToken) as error:
            raise PermissionError("An unresolved action remains in the delivery session.") from error
        binding = evidence.binding
        if (graph is None or row.session_id != scope.session_id or row.turn_id != scope.turn_id
                or row.actor_id != actor.id or row.tool_name != settle_name
                or row.fingerprint != hashlib.sha256(
                    f"{row.tool_name}:{json.dumps(stored_arguments, sort_keys=True, default=str)}".encode(),
                ).hexdigest()
                or stored_arguments != expected_arguments
                or evidence.requester_auth_version != actor.auth_version
                or evidence.requester_role != actor.role
                or binding.operation != SETTLE_OPERATION or binding.grant_id != grant.id
                or binding.scope != scope or binding.run_id != scope.root_run_id
                or binding.call_id != f"visit_{graph.visit}" or binding.input_turn_id != ""
                or binding.input_id != frontier or row.id != binding.effect_id()):
            raise PermissionError("An unresolved action remains in the delivery session.")
        if evidence.phase == "reserved":
            valid = (
                evidence.dispatch is None and evidence.acknowledgement is None
                and not evidence.observations and not evidence.readbacks
                and evidence.host_result is None
            )
        elif evidence.phase == "dispatch_claimed":
            dispatch = evidence.dispatch
            valid = (
                dispatch is not None and evidence.acknowledgement is None
                and not evidence.observations and not evidence.readbacks
                and evidence.host_result is None
                and dispatch.method == "POST" and dispatch.path == "/api/commands"
                and dispatch.payload == {
                    "query": "State: Review", "issues": [{"id": issue_id}], "silent": True,
                }
                and dispatch.before == {"issue_id": issue_id, "project_id": project}
            )
        else:
            valid = False
        if not valid:
            raise PermissionError("An unresolved action remains in the delivery session.")
        allowed = True


def _validate_direct_push_preflight(policy, subject, preflight):
    """Check the saved pre-merge proof against the same sealed default push policy."""
    push = policy.default_branch_push
    if (not isinstance(preflight, dict)
            or set(preflight) != {"merge_request", "base_sha", "ci_config_digest"}):
        raise PermissionError("The saved host merge preflight receipt is not the default push proof.")
    facts = preflight["merge_request"]
    if not isinstance(facts, dict):
        raise PermissionError("The saved host merge preflight merge request proof is unavailable.")
    if any(facts.get(key) != expected for key, expected in (
        ("project_id", policy.project_id),
        ("iid", subject.iid),
        ("mr_id", subject.mr_id),
        ("source_branch", subject.source_branch),
        ("target_branch", push.target_branch),
        ("sha", subject.sha),
        ("pipeline_id", None),
        ("pipeline_source", policy.pipeline_source),
        ("target_protected", True),
        ("state", "opened"),
        ("web_url", subject.web_url),
        ("diff_refs", {"base_sha": push.base_sha, "head_sha": subject.sha}),
    )):
        raise PermissionError("The saved host merge preflight does not match the default push delivery.")
    if (preflight.get("base_sha") != push.base_sha or push.base_sha != subject.base_sha
            or preflight.get("ci_config_digest") != push.ci_config_digest):
        raise PermissionError("The saved host merge preflight does not match the sealed protected config.")


async def _direct_provider_observation(db, database, acceptance, submission_id, value, final):
    """Tie the exact provider observation to the final accepted decision and preflight."""
    records = list(await db.scalars(select(AcceptanceRecord).where(
        AcceptanceRecord.submission_id == submission_id, AcceptanceRecord.kind == "check",
    )))
    checks = {}
    for record in records:
        try:
            receipt = CheckReceipt.model_validate_json(await acceptance.objects.get(record.object_id))
        except (FileNotFoundError, OSError, ValueError, TypeError) as error:
            raise PermissionError("The accepted pipeline check receipt is unreadable.") from error
        if receipt.receipt_id not in final.receipt_references:
            continue
        if receipt.candidate != value.candidate or receipt.check in checks:
            raise PermissionError("The accepted pipeline check receipts are ambiguous.")
        checks[receipt.check] = receipt
    required = {item.name for item in final.required_checks}
    if not required or not required <= set(checks) or any(checks[name].state != "success" for name in required):
        raise PermissionError("The accepted goal decision has no successful required pipeline receipts.")
    references = {item.evidence_reference for item in checks.values()}
    if len(references) != 1:
        raise PermissionError("The accepted pipeline receipts name different provider evidence.")
    reference = next(iter(references))
    provider_rows = list(await db.scalars(select(AcceptanceRecord).where(
        AcceptanceRecord.submission_id == submission_id,
        AcceptanceRecord.kind == "provider", AcceptanceRecord.object_id == reference,
    )))
    if len(provider_rows) != 1:
        raise PermissionError("The accepted pipeline has no single canonical provider receipt.")
    try:
        provider_value = json.loads(await acceptance.objects.get(provider_rows[0].object_id))
        if not isinstance(provider_value, dict) or not isinstance(provider_value.get("observation"), dict):
            raise PermissionError("The canonical provider pipeline receipt is unreadable.")
        observation = provider_value["observation"]
    except PermissionError:
        raise
    except (FileNotFoundError, OSError, ValueError, TypeError, KeyError) as error:
        raise PermissionError("The canonical provider pipeline receipt is unreadable.") from error
    preflight_row = await db.get(AcceptanceRecord, identity(submission_id, "delivery_preflight", "receipt"))
    if preflight_row is None:
        raise PermissionError("The accepted host merge has no saved provider preflight receipt.")
    try:
        preflight = json.loads(await acceptance.objects.get(preflight_row.object_id))
    except (FileNotFoundError, OSError, ValueError, TypeError) as error:
        raise PermissionError("The saved host merge preflight receipt is unreadable.") from error
    return observation, reference, preflight, provider_value


async def decision_linked_push_observation(db, acceptance, submission_id, value, final, merge):
    """Recover the one complete push observation referenced by a final decision."""
    subject = value.candidate.subject
    terms = value.scope.goal_contract.terms if value.scope.goal_contract else None
    policy = terms.acceptance_policy if terms else None
    if (not isinstance(subject, DeliverySubject) or not isinstance(policy, DeliveryAcceptancePolicy)
            or policy.default_branch_push is None or final is None or final.pending
            or final.submission_id != submission_id or final.candidate != value.candidate
            or not await acceptance.matches_final_summary(db, final)
            or merge.receipt_id != identity(submission_id, "merge", "receipt")
            or merge.receipt_id not in final.receipt_references or merge.candidate != value.candidate
            or merge.outcome != "merged" or not merge.matches(subject)
            or merge.issuer != "taskonaut:reviewed-delivery" or merge.evidence_reference != merge.receipt_id):
        raise PermissionError("The final decision does not bind this default push delivery.")
    records = list(await db.scalars(select(AcceptanceRecord).where(
        AcceptanceRecord.submission_id == submission_id, AcceptanceRecord.kind == "check",
        AcceptanceRecord.id.in_(final.receipt_references),
    )))
    checks = []
    try:
        for record in records:
            receipt = CheckReceipt.model_validate_json(await acceptance.objects.get(record.object_id))
            if receipt.receipt_id != record.id or receipt.candidate != value.candidate:
                raise PermissionError("The decision-linked check receipt does not match the candidate.")
            checks.append(receipt)
        references = {item.evidence_reference for item in checks}
        if len(references) != 1:
            raise PermissionError("The decision-linked push observations are unavailable or ambiguous.")
        reference = next(iter(references))
        providers = list(await db.scalars(select(AcceptanceRecord).where(
            AcceptanceRecord.submission_id == submission_id, AcceptanceRecord.kind == "provider",
            AcceptanceRecord.object_id == reference,
        )))
        if len(providers) != 1:
            raise PermissionError("The decision-linked push observation is unavailable or ambiguous.")
        provider = json.loads(await acceptance.objects.get(reference))
        observation = provider["observation"]
        if not isinstance(observation, dict) or observation.get("unavailable") is not None:
            raise PermissionError("The decision-linked push observation is unavailable.")
        if (not isinstance(observation.get("pipeline"), dict)
                or type(observation["pipeline"].get("id")) is not int
                or observation["pipeline"]["id"] <= 0):
            raise PermissionError("The decision-linked push pipeline identity is unavailable.")
        checked = provider_checks(value, observation, reference, merge_receipt=merge)
        if ({item.receipt_id: item for item in checks}
                != {item.receipt_id: item for item in checked.receipts}):
            raise PermissionError("The decision-linked push inventory does not match its check receipts.")
        required = {item.name: item.state for item in final.required_checks}
        states = {item.check: item.state for item in checked.receipts}
        if (len(required) != len(final.required_checks) or set(required) != set(checked.required)
                or any(states.get(name) != state for name, state in required.items())):
            raise PermissionError("The decision-linked required checks do not match the push inventory.")
        preflight_row = await db.get(AcceptanceRecord, identity(submission_id, "delivery_preflight", "receipt"))
        if preflight_row is None:
            raise PermissionError("The saved host merge preflight is unavailable.")
        preflight = json.loads(await acceptance.objects.get(preflight_row.object_id))
        _validate_direct_push_preflight(policy, subject, preflight)
        return observation, reference
    except PermissionError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise PermissionError("The decision-linked push evidence is invalid.") from error
