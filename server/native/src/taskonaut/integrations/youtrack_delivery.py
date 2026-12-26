"""Resolve tracker settlement from the original delivery and its independent review."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from app.integrations.youtrack import CLAIM_OPERATION, SETTLE_OPERATION
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic_ai.exceptions import ToolFailed
from sqlalchemy import select

from ..acceptance import CheckReceipt, MergeReceipt
from ..acceptance_contracts import (
    DeliveryAcceptancePolicy,
    DeliverySubject,
    DeploymentSubject,
    GitAcceptancePolicy,
    review_outcome,
)
from ..acceptance_models import AcceptanceDispatch, AcceptanceRecord
from ..acceptance_push_policy import push_reobservation_now
from ..acceptance_service import (
    PUSH_REOBSERVATION_TTL,
    PushReobservationRequest,
    delivery_ci_comparison,
    identity,
    provider_checks,
    push_reobservation_record_id,
    reobservation_policy,
    validate_fresh_push_observation,
)
from ..agent_graph_contracts import DeterministicNode
from ..agent_graph_delivery_result import delivery_status
from ..agent_graph_delivery_return import CHILD, HANDOFF, receipt, return_origin
from ..agent_graph_instance import admitted_parameters
from ..agent_graph_models import AgentGraphAdmission, AgentGraphVisit
from ..connections import scoped_operation_name
from ..connector_effects import load_evidence
from ..contracts import Grant
from ..goal_models import Goal, GoalTurn
from ..models import Effect, Event, Message, MessageSource, Session, Turn, User
from .youtrack_claim import REVIEW_REMAINDER, claim_fence, confirmed_claim

if TYPE_CHECKING:
    from ..deployment_artifact import ProducerArtifact


DIFFERENT_PROJECTS = "The pipeline and merge request belong to different projects."
ORIGINAL_CLAIM_UNCONFIRMED = "The original same-turn YouTrack claim is not confirmed for this issue and project."
UNRESOLVED_ACTION_REMAINS = "An unresolved action remains in the delivery session."
ISSUE_NUMBER_PATTERN = r"\d+-\d+"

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
    review_comment_id: str | None = None


@dataclass(frozen=True)
class ReviewReleaseSource:
    """Original claim identity needed to verify a retained stop."""

    value: Any
    actor: User
    session: Session
    root: Turn
    grant: Grant
    issue_id: str
    project: str
    claim_comment_id: str
    issue_key: str | None


@dataclass(frozen=True)
class DirectSourceClaim(ReviewReleaseSource):
    """Source identity and ownership only; these do not authorize settlement."""

    row: Any
    final: Any
    subject: DeliverySubject
    goal: Goal
    policy: DeliveryAcceptancePolicy
    current_grants: list[Grant]


@dataclass(frozen=True)
class DirectSettlementContext(DirectSourceClaim):
    """Canonical accepted source host-merge goal records ready for settlement."""

    dispatch: AcceptanceDispatch
    reviewer_session_id: str
    merge: MergeReceipt
    observation: dict[str, Any]
    reference: str
    pipeline_url: str


@dataclass(frozen=True)
class DirectSourceReviewSettlement:
    """Immutable retained proof of one prior direct source Review settlement."""

    row: Any
    value: Any
    final: Any
    subject: DeliverySubject
    policy: DeliveryAcceptancePolicy
    actor: User
    session: Session
    root: Turn
    grant: Grant
    issue_id: str
    project: str
    owner_id: str
    claim_comment_id: str
    issue_key: str
    submission_id: str
    submission_comment_id: str
    reviewer_session_id: str
    merge: MergeReceipt
    observation: dict[str, Any]
    pipeline_url: str
    settlement_turn: Turn
    effect: Effect
    receipt: dict[str, Any]


@dataclass(frozen=True)
class ReviewCompletionContext:
    """Current runtime goal and the original, already consumed source claim."""

    root: Turn
    session: Session
    goal: Goal
    value: Any
    current_grants: list[Grant]
    grant: Grant
    issue_id: str
    project: str
    source: DirectSourceReviewSettlement
    reviewer_session_id: str
    pipeline_url: str


def _verified_url(url, suffix):
    if not isinstance(url, str) or re.search(r"[\s\x00-\x1f`\\]", url):
        raise PermissionError("The provider URL is unavailable.")
    parsed = urlsplit(url)
    if (parsed.scheme not in {"https", "http"} or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment or not parsed.path.endswith(suffix)):
        raise PermissionError("The provider URL does not identify the delivery.")
    return url.removesuffix(suffix)


async def delivery_decision(database, scope, submission_id: str, *, grant=None,
                            issue_id=None, project=None, arguments=None, dispatch_db=None) -> DeliveryDecision:
    from contextlib import nullcontext

    try:
        async with (nullcontext(dispatch_db) if dispatch_db is not None else database.sessions()) as db:
            if dispatch_db is not None:
                await db.get(User, scope.actor_id, with_for_update={"read": True}, populate_existing=True)
                await db.get(Session, scope.session_id, with_for_update=True, populate_existing=True)
                await db.get(Goal, scope.session_id, with_for_update=True, populate_existing=True)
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
    if (terms is not None and terms.review_completion is not None
            or isinstance(policy, DeliveryAcceptancePolicy) and policy.external_decision is None):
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
    if (not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", claim_turn) or not re.fullmatch(ISSUE_NUMBER_PATTERN, issue)
            or not re.fullmatch(ISSUE_NUMBER_PATTERN, comment)):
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
        raise PermissionError(DIFFERENT_PROJECTS)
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


async def direct_source_claim(
    database, db, session_id: str, submission_id: str, actor,
    *, blocked: bool, grant=None, issue_id=None, project=None,
) -> DirectSourceClaim:
    """Verify the owner, source contract, candidate, live grants and sole current claim."""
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

    session, root, goal, current_grants, grant, repair = await _direct_goal_origin(
        database, db, session_id, row, value, actor, grant, blocked=blocked,
    )
    claim = await _direct_claim_receipt(database, db, value, actor, session, root, grant, repair, issue_id, project)
    return DirectSourceClaim(
        **vars(claim), row=row, final=final, subject=subject, goal=goal, policy=policy, current_grants=current_grants,
    )


async def _direct_goal_origin(database, db, session_id, row, value, actor, grant, *, blocked=False):
    contract = value.scope.goal_contract
    policy = contract.terms.acceptance_policy if contract else None
    subject = value.candidate.subject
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
            or goal.source_turn_id != root.id or goal.status != ("blocked" if blocked else "complete")
            or not goal.acceptance_summary):
        raise PermissionError("The direct host-merge goal is not complete for its current owner.")
    binding = await db.get(GoalTurn, root.id)
    if binding is None or binding.session_id != session.id or binding.generation != goal.generation:
        raise PermissionError("The source submission is not bound to this goal.")
    repair = None
    if binding.generated:
        from .delivery_review_return import require_repair_candidate, review_repair_authorization

        continuation = await review_repair_authorization(database, db, root)
        if continuation is not None or not await database.goals.folder_origin(db, root):
            if (not isinstance(policy, DeliveryAcceptancePolicy)
                    or policy.review_return is None or row.input_id != root.id):
                raise PermissionError("A generated turn requires its own verified review return.")
            repair = await require_repair_candidate(database, db, root, value.scope, subject)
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

    await _require_web_origin(database, db, row, value, actor, session, root, repair)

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

    return session, root, goal, current_grants, grant, repair


async def _direct_claim_receipt(database, db, value, actor, session, root, grant, repair, issue_id, project):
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
        if (not isinstance(raw_issue, str) or not re.fullmatch(ISSUE_NUMBER_PATTERN, raw_issue)
                or not isinstance(raw_project, dict) or set(raw_project) != {"id"}
                or not isinstance(raw_project["id"], str) or not re.fullmatch(ISSUE_NUMBER_PATTERN, raw_project["id"])):
            raise PermissionError("The original claim receipt does not belong to this private source scope and grant.")
        if issue_id is not None and issue_id != raw_issue or project is not None and project != raw_project["id"]:
            raise PermissionError(ORIGINAL_CLAIM_UNCONFIRMED)
        issue_id, project = raw_issue, raw_project["id"]
    claim_value = confirmed_claim(evidence, grant, issue_id, project)
    if claim_value is None or not re.fullmatch(ISSUE_NUMBER_PATTERN, str(claim_value.get("comment_id"))):
        raise PermissionError(ORIGINAL_CLAIM_UNCONFIRMED)
    comment_id = claim_value["comment_id"]
    if repair and (
        (grant.id, issue_id, project, claim_value.get("id_readable"))
        != (repair["grant_id"], repair["issue_id"], repair["project"], repair["issue_key"])
        or comment_id == repair["claim_comment_id"]
    ):
        raise PermissionError("The repaired delivery requires a fresh claim on its original issue.")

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

    return ReviewReleaseSource(
        value=value, actor=actor, session=session, root=root, grant=grant, issue_id=issue_id,
        project=project, claim_comment_id=comment_id, issue_key=claim_value.get("id_readable"),
    )


async def direct_settlement_context(
    database, db, session_id: str, submission_id: str, actor,
    *, grant=None, issue_id=None, project=None, reobserve=False,
) -> DirectSettlementContext:
    """Validate the accepted source host-merge records shared by settlement admission."""
    source = await direct_source_claim(
        database, db, session_id, submission_id, actor, blocked=reobserve,
        grant=grant, issue_id=issue_id, project=project,
    )
    value, final, subject = source.value, source.final, source.subject
    session, root, goal = source.session, source.root, source.goal
    policy = source.policy
    dispatch, reviewer = await _accepted_goal_review(
        database, db, submission_id, value, final, session, root, goal, reobserve=reobserve,
    )
    merge = await _require_host_merge(database, db, submission_id, value, final, subject)
    observation, reference, pipeline_url = await _require_direct_provider(
        database, db, submission_id, value, final, subject, policy, merge,
        reobserve=reobserve,
    )
    return DirectSettlementContext(
        **vars(source), dispatch=dispatch, reviewer_session_id=reviewer, merge=merge,
        observation=observation, reference=reference, pipeline_url=pipeline_url,
    )


async def _accepted_goal_review(database, db, submission_id, value, final, session, root, goal, *, reobserve=False):
    acceptance = database.acceptance
    dispatch = await db.get(AcceptanceDispatch, submission_id)
    await _require_accepted_final(
        acceptance, db, submission_id, value, final, reobserve=reobserve,
    )
    if (dispatch is None or dispatch.state != ("blocked" if reobserve else "accepted")
            or dispatch.summary.encode() != database.security.unseal(goal.acceptance_summary)
            or json.loads(dispatch.summary) != final.model_dump(mode="json")):
        raise PermissionError("The session no longer has this accepted goal settlement.")
    reviewer = await _require_accepted_review(
        database, db, submission_id, value, final, session, root, dispatch,
    )
    return dispatch, reviewer


async def _require_accepted_final(
    acceptance, db, submission_id: str, value: Any, final: Any, *,
    reobserve: bool = False,
    message: str = "The current goal decision is not complete and accepted.",
) -> None:
    if (final is None or final.pending
            or (final.outcome not in {"blocked", "failed"} if reobserve else
                not final.accepted or final.outcome != "accepted" or bool(final.gaps))
            or final.decision_id != acceptance.decision_id(submission_id)
            or final.submission_id != submission_id or final.candidate != value.candidate
            or not final.required_checks
            or (not reobserve and any(item.state != "success" for item in final.required_checks))
            or not await acceptance.matches_final_summary(db, final)):
        raise PermissionError(message)


async def _require_accepted_review(
    database, db, submission_id: str, value: Any, final: Any, session: Session,
    root: Turn, dispatch: AcceptanceDispatch | None,
) -> str:
    acceptance = database.acceptance
    review, opinion, fingerprint = await acceptance.assigned_review(db, submission_id)
    reviewer = review.reviewer.session_id
    saved = await db.get(AcceptanceRecord, identity(submission_id, "review", reviewer))
    if (not saved or dispatch is None or dispatch.reviewer_session_id != reviewer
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
    return reviewer


async def _require_host_merge(
    database, db, submission_id: str, value: Any, final: Any, subject: DeliverySubject,
) -> MergeReceipt:
    acceptance = database.acceptance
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
    return merge


async def _require_direct_provider(
    database, db, submission_id: str, value: Any, final: Any, subject: DeliverySubject,
    policy: DeliveryAcceptancePolicy, merge: MergeReceipt, *, reobserve: bool = False,
) -> tuple[dict[str, Any], str, str]:
    acceptance = database.acceptance
    push = policy.default_branch_push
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
            raise PermissionError(DIFFERENT_PROJECTS)
        return observation, reference, pipeline_url
    observation, reference, preflight, provider_value = await _direct_provider_observation(
        db, database, acceptance, submission_id, value, final,
    )
    comparison = None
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
                if policy.advisory_ci is not None and observation.get("diff_refs") != {
                    "base_sha": subject.base_sha, "head_sha": subject.sha,
                }:
                    raise PermissionError("The provider diff refs do not match the reviewed delivery.")
                if comparison.state not in {"green", "unchanged_failures"}:
                    raise PermissionError("The exact merge request pipeline was not confirmed green.")
            elif observation.get("comparison") is not None:
                raise PermissionError("The CI comparison does not identify this exact delivery subject.")
            checked = provider_checks(value, observation, reference)
            if comparison is not None and comparison.state == "unchanged_failures":
                degraded = set(comparison.degraded)
                failed = {item.check for item in checked.receipts if item.state == "failed"}
                if failed != degraded or not degraded <= set(checked.advisory):
                    raise PermissionError("The unchanged GitLab CI failures are not independently confirmed.")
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
        raise PermissionError(DIFFERENT_PROJECTS)
    return observation, reference, pipeline_url


async def _read_verified_acceptance_object(acceptance, row, message: str) -> bytes:
    try:
        raw = await acceptance.objects.get(row.object_id)
    except (FileNotFoundError, OSError, ValueError, TypeError) as error:
        raise PermissionError(message) from error
    if (not isinstance(raw, (bytes, bytearray))
            or acceptance.database.security.object_id(bytes(raw)) != row.object_id):
        raise PermissionError(message)
    return bytes(raw)


async def confirmed_direct_source_review_settlement(
    database, db, session_id: str, submission_id: str, actor,
    *, grant=None, issue_id=None, project=None,
) -> DirectSourceReviewSettlement:
    """Prove one retained direct source Review-only settlement without live I/O.

    Only immutable submission, acceptance, tracker-effect and fence receipts are
    read; the mutable current goal row is deliberately ignored so the proof
    remains valid after a later generation starts in the same private session.
    """
    acceptance = database.acceptance
    if (not actor or not isinstance(actor, User) or not actor.enabled):
        raise PermissionError("The retained source Review settlement requires the authenticated owner.")
    current_actor = await db.get(User, actor.id)
    if (current_actor is None or not current_actor.enabled
            or current_actor.auth_version != actor.auth_version or current_actor.role != actor.role):
        raise PermissionError("The retained source Review settlement requires the authenticated owner.")
    row, value = await acceptance.load(db, submission_id)
    final = await acceptance.final(db, submission_id)
    subject = value.candidate.subject
    contract = value.scope.goal_contract
    terms = contract.terms if contract is not None else None
    policy = terms.acceptance_policy if terms is not None else None
    if (not isinstance(subject, DeliverySubject) or final is None
            or value.candidate.phase != "source" or terms is None or terms.acceptance_phase != "source"
            or not isinstance(policy, DeliveryAcceptancePolicy)
            or value.scope.actor_id != actor.id
            or subject.pipeline_source != "merge_request_event"
            or policy.pipeline_source != "merge_request_event"
            or policy.external_decision is not None or policy.structured_review is not None
            or policy.tracker_completion_stage != "review"):
        raise PermissionError("The retained submission is not a direct source Review settlement.")
    if (policy.grant_id != subject.grant_id or policy.project_id != subject.project_id
            or policy.target_branch != subject.target_branch
            or policy.expected_target_protected != subject.target_protected
            or subject.web_url is None or not re.fullmatch(r"[1-9][0-9]*", subject.project_id)):
        raise PermissionError("The source submission does not match the direct Review host-merge terms.")
    push = policy.default_branch_push
    if push is not None and (push.target_branch != policy.target_branch
            or push.base_sha != subject.base_sha
            or subject.pipeline_id is not None or not subject.target_protected):
        raise PermissionError("The default-branch push policy does not match the source submission.")
    if push is None and subject.pipeline_id is None:
        raise PermissionError("A missing merge request pipeline requires default-branch push delivery.")

    session = await database.allowed_session(db, session_id, actor, metadata_only=True)
    if (session.owner_id != actor.id or session.visibility != "private"
            or session.surface != "web" or session.deleted or session.archived
            or value.scope.visibility != "private" or value.scope.surface != "web"
            or value.scope.session_id != session.id or row.session_id != session.id
            or value.candidate.session_id != session.id):
        raise PermissionError("Only the same private web owner session can prove this source settlement.")
    root = await db.get(Turn, row.turn_id)
    if (root is None or root.session_id != session.id or root.actor_id != actor.id
            or root.parent_turn is not None or root.status != "completed"
            or root.result_accepted is not True or not root.result_fingerprint):
        raise PermissionError("The source submission requires its original completed web root.")
    if (contract is None or contract.generation != row.generation or contract.session_id != session.id
            or value.scope.goal_generation != row.generation
            or value.candidate.generation != row.generation):
        raise PermissionError("The source submission lost its admitted immutable goal contract.")
    binding = await db.get(GoalTurn, root.id)
    if binding is None or binding.session_id != session.id or binding.generation != row.generation:
        raise PermissionError("The source submission is not bound to its original goal generation.")

    repair = None
    if binding.generated:
        from .delivery_review_return import require_repair_candidate, review_repair_authorization

        continuation = await review_repair_authorization(database, db, root)
        if continuation is not None:
            if policy.review_return is None or row.input_id != root.id:
                raise PermissionError("A generated source turn requires its retained review repair.")
            repair = continuation.pin(root)
            subject_repair = await require_repair_candidate(database, db, root, value.scope, subject)
            if subject_repair != repair:
                raise PermissionError("The generated source turn does not match its retained repair contract.")
        elif not await database.goals.folder_origin(db, root):
            prefix = "review-repair:"
            previous_submission = root.request_key.removeprefix(prefix)
            repair_row = await db.get(
                AcceptanceRecord, identity(previous_submission, "review_return", "repair"),
            ) if root.request_key.startswith(prefix) and previous_submission else None
            if (policy.review_return is None or row.input_id != root.id
                    or repair_row is None
                    or (repair_row.submission_id, repair_row.kind, repair_row.identity)
                    != (previous_submission, "review_return", "repair")):
                raise PermissionError("A generated source turn requires its retained review repair.")
            try:
                raw = await _read_verified_acceptance_object(
                    acceptance, repair_row, "The retained review repair receipt is unreadable.",
                )
                repair = json.loads(raw)
                previous = DeliverySubject.model_validate(repair.get("subject")) if isinstance(repair, dict) else None
            except (ValueError, TypeError, InvalidToken) as error:
                raise PermissionError("The retained review repair receipt is unreadable.") from error
            if (not isinstance(repair, dict) or previous is None
                    or repair.get("repair_turn_id") != root.id
                    or repair.get("session_id") != session.id or repair.get("owner_id") != actor.id
                    or repair.get("generation") != row.generation - 1
                    or repair.get("request_fingerprint") != root.request_fingerprint
                    or not isinstance(repair.get("source_turn_id"), str) or not repair["source_turn_id"]
                    or subject.sha == previous.sha
                    or subject.model_dump(exclude={"sha", "pipeline_id"})
                    != previous.model_dump(exclude={"sha", "pipeline_id"})):
                raise PermissionError("The generated source turn does not match its retained review repair.")

    if repair is None and row.input_id != root.id:
        raise PermissionError("The source submission does not match its original completed root.")

    await _require_web_origin(database, db, row, value, actor, session, root, repair)
    return await _source_review_receipt(
        database, db, row, value, final, actor, session, root, repair, grant, issue_id, project,
    )


async def require_web_goal_input(database, db, actor, session, owner_turn_id):
    from .delivery_review_return import (
        REPAIR_PREFIX,
        repair_origin_turn_id,
        review_repair_authorization,
    )

    seen = set()
    while owner_turn_id and owner_turn_id not in seen:
        seen.add(owner_turn_id)
        source_turn = await db.get(Turn, owner_turn_id)
        if source_turn is None:
            break
        authorization = await review_repair_authorization(database, db, source_turn)
        if authorization is not None:
            owner_turn_id = authorization.contract.origin_turn_id
            continue
        if source_turn.request_key.startswith("folder-resume:"):
            owner_turn_id = await database.goals.folder_origin(db, source_turn) or owner_turn_id
            continue
        if source_turn.request_key.startswith(REPAIR_PREFIX):
            previous = await repair_origin_turn_id(database, db, source_turn)
            if not previous or previous == owner_turn_id:
                raise PermissionError("The review repair owner origin is unavailable.")
            owner_turn_id = previous
            continue
        break
    message = await db.scalar(select(Message).where(Message.identity == f"user:{owner_turn_id}"))
    source = await db.get(MessageSource, f"user:{owner_turn_id}")
    if (message is None or (message.session_id, message.turn_id, message.author_id, message.role)
            != (session.id, owner_turn_id, actor.id, "user")
            or source is None or source.kind != "web"):
        raise PermissionError("The source goal root has no owner-authored web input.")
    try:
        provenance = json.loads(database.security.unseal(source.data))
    except (InvalidToken, ValueError, TypeError) as error:
        raise PermissionError("The source goal root provenance is unreadable.") from error
    if not isinstance(provenance, dict) or provenance.get("sent_as_goal") is not True:
        raise PermissionError("The source goal root is not an owner-authored goal input.")


async def _require_web_origin(database, db, row, value, actor, session, root, repair):
    await require_web_goal_input(database, db, actor, session, repair["source_turn_id"] if repair else root.id)
    origin_row = await db.get(AcceptanceRecord, identity(row.id, "origin", root.id))
    if origin_row is None:
        raise PermissionError("The source submission has no retained origin receipt for its completed root.")
    try:
        origin_value = json.loads(await database.acceptance.objects.get(origin_row.object_id))
    except (FileNotFoundError, OSError, ValueError, TypeError) as error:
        raise PermissionError("The source submission origin receipt is unreadable.") from error
    if (not isinstance(origin_value, dict)
            or origin_value.get("candidate") != value.candidate.model_dump(mode="json")
            or origin_value.get("input_id") != row.input_id
            or origin_value.get("answer_fingerprint") != root.result_fingerprint
            or origin_value.get("implementers") != [item.model_dump() for item in value.implementers]):
        raise PermissionError("The source submission does not match its original completed root.")


async def _validated_settlement_turn(
    database, db, *, session: Session, root: Turn, actor: User, grant: Grant,
    settle_name: str, expected_arguments: dict[str, Any], turn: Turn,
    effect_state: str, label: str,
) -> tuple[DeterministicNode, AgentGraphVisit, Message, Effect, dict[str, Any]]:
    try:
        admission, definition, _routes = await database.graphs.definition_for(db, turn.id)
    except (PermissionError, HTTPException, ValueError, TypeError) as error:
        raise PermissionError(f"{label} has no admitted graph definition.") from error
    if (turn.id == root.id or turn.actor_id != actor.id
            or turn.parent_turn is not None
            or turn.status != "completed" or turn.result_accepted is not True
            or not turn.result or not turn.result_fingerprint
            or admission.turn_id != turn.id or admission.root_turn_id != turn.id):
        raise PermissionError(f"{label} is not a completed host-generated turn.")
    visits = list(await db.scalars(select(AgentGraphVisit).where(
        AgentGraphVisit.turn_id == turn.id,
    ).order_by(AgentGraphVisit.ordinal).limit(2)))
    if len(visits) != 1:
        raise PermissionError(f"{label} requires one retained terminal graph visit.")
    visit = visits[0]
    if (visit.ordinal != 1 or visit.invocation_id is not None or visit.next_visit is not None):
        raise PermissionError(f"{label} visit is not a retained terminal root visit.")
    try:
        node = definition.node(visit.node_id)
    except StopIteration:
        raise PermissionError(f"{label} visit names a foreign graph node.") from None
    outgoing = [edge for edge in definition.edges if edge.source_node_id == node.id]
    if (not isinstance(node, DeterministicNode) or node.operation != SETTLE_OPERATION
            or node.grant_id != grant.id or not outgoing
            or any(edge.target_node_id is not None for edge in outgoing)):
        raise PermissionError(f"{label} visit is not the admitted terminal settlement node.")
    messages = list(await db.scalars(select(Message).where(
        Message.turn_id == turn.id,
    ).order_by(Message.id).limit(4)))
    if turn.request_key.startswith("api:"):
        if len(messages) != 2:
            raise PermissionError(f"{label} requires one canonical assistant output.")
        outputs = [item for item in messages if item.identity == f"answer:{turn.id}"]
        inputs = [item for item in messages if item.identity == f"user:{turn.id}"]
        if len(outputs) != 1 or len(inputs) != 1:
            raise PermissionError(f"{label} message has conflicting input metadata.")
        output_message, input_message = outputs[0], inputs[0]
    else:
        if len(messages) != 1:
            raise PermissionError(f"{label} requires one canonical assistant output.")
        output_message, input_message = messages[0], None
    if (output_message.session_id != session.id or output_message.turn_id != turn.id
            or output_message.role != "assistant" or output_message.author_id is not None
            or output_message.identity != f"answer:{turn.id}"
            or await db.get(MessageSource, output_message.identity) is not None):
        raise PermissionError(f"{label} message has conflicting input metadata.")
    if input_message is not None and (
        input_message.session_id != session.id or input_message.turn_id != turn.id
        or input_message.role != "user" or input_message.author_id != actor.id
    ):
        raise PermissionError(f"{label} message has conflicting input metadata.")
    effects = list(await db.scalars(select(Effect).where(
        Effect.turn_id == turn.id,
    ).order_by(Effect.id).limit(2)))
    if len(effects) != 1:
        raise PermissionError(f"{label} requires one sole settle effect.")
    effect_row = effects[0]
    if (effect_row.session_id != session.id or effect_row.actor_id != actor.id
            or effect_row.tool_name != settle_name or effect_row.state != effect_state
            or not effect_row.settled_at):
        if effect_state == "confirmed":
            raise PermissionError(f"{label} has no confirmed Review-only settle effect.")
        raise PermissionError(f"{label} has no proven not_dispatched settle effect.")
    try:
        arguments = json.loads(database.security.unseal(effect_row.arguments))
    except (InvalidToken, ValueError, TypeError) as error:
        raise PermissionError(f"{label} arguments are unreadable.") from error
    if (arguments != expected_arguments
            or effect_row.fingerprint != hashlib.sha256(
                f"{effect_row.tool_name}:{json.dumps(arguments, sort_keys=True, default=str)}".encode(),
            ).hexdigest()):
        raise PermissionError(f"{label} does not target this source submission.")
    return node, visit, output_message, effect_row, arguments


async def _source_review_receipt(database, db, row, value, final, actor, session, root, repair,
                                 grant, issue_id, project):
    acceptance = database.acceptance
    submission_id = row.id
    subject = value.candidate.subject
    policy = value.scope.goal_contract.terms.acceptance_policy
    source_grants = list(value.scope.grants)
    if grant is None:
        enrolled = database.settings.youtrack_claim_grant
        matches = [item for item in source_grants if item.kind == "youtrack" and item.id == enrolled]
        if not isinstance(enrolled, str) or not enrolled or len(matches) != 1:
            raise PermissionError("The original YouTrack grant is unavailable for this source settlement.")
        grant = matches[0]
    if (not isinstance(grant, Grant) or grant.kind != "youtrack"
            or not any(
                (item.id, item.kind, item.revision) == (grant.id, grant.kind, grant.revision)
                for item in source_grants
            )):
        raise PermissionError("The original YouTrack grant does not match this source settlement.")

    claim = await _direct_claim_receipt(database, db, value, actor, session, root, grant, repair, issue_id, project)
    issue_id, project = claim.issue_id, claim.project
    if (not isinstance(issue_id, str) or not re.fullmatch(ISSUE_NUMBER_PATTERN, issue_id)
            or not isinstance(project, str) or not re.fullmatch(ISSUE_NUMBER_PATTERN, project)):
        raise PermissionError("The original same-turn YouTrack claim requires exact issue and project identities.")
    comment_id, issue_key = claim.claim_comment_id, claim.issue_key
    if not isinstance(issue_key, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*-[1-9][0-9]*", issue_key):
        raise PermissionError(ORIGINAL_CLAIM_UNCONFIRMED)
    product = grant.policy.get("product") if isinstance(grant.policy, dict) else None
    product = product if isinstance(product, dict) else {}
    full = product.get("account_scope") == "full"
    if not full and product.get("project_id") != project:
        raise PermissionError("The original YouTrack grant does not match the source project.")

    dispatch = await db.get(AcceptanceDispatch, submission_id)
    await _require_accepted_final(
        acceptance, db, submission_id, value, final,
        message="The retained source decision is not accepted and complete.",
    )
    if dispatch is None or dispatch.state != "accepted":
        raise PermissionError("The retained source Review settlement has no accepted dispatch.")
    reviewer = await _require_accepted_review(
        database, db, submission_id, value, final, session, root, dispatch,
    )
    merge = await _require_host_merge(database, db, submission_id, value, final, subject)
    observation, _, pipeline_url = await _require_direct_provider(
        database, db, submission_id, value, final, subject, policy, merge,
    )

    settle_name = scoped_operation_name(grant.kind, grant.id, SETTLE_OPERATION)
    settlement_key = f"youtrack-settlement:{submission_id}"
    automatic_turns = list(await db.scalars(select(Turn).where(
        Turn.session_id == session.id, Turn.request_key == settlement_key,
    )))
    if len(automatic_turns) != 1:
        raise PermissionError("The retained source Review settlement has no single host settlement turn.")
    automatic_turn = automatic_turns[0]
    expected_arguments = {
        "issue_id": issue_id, "submission_id": submission_id,
        **({"project": project} if full else {}),
    }
    automatic_effects = list(await db.scalars(select(Effect).where(
        Effect.turn_id == automatic_turn.id,
    ).order_by(Effect.id).limit(2)))
    if any(effect.state == "confirmed" for effect in automatic_effects):
        settlement_turn = automatic_turn
        effect_row = None
    else:
        confirmed_settlements = list(await db.scalars(select(Effect).where(
            Effect.session_id == session.id, Effect.tool_name == settle_name,
            Effect.state == "confirmed",
        ).order_by(Effect.id)))
        explicit = []
        for candidate in confirmed_settlements:
            try:
                candidate_arguments = json.loads(database.security.unseal(candidate.arguments))
            except (InvalidToken, ValueError, TypeError) as error:
                raise PermissionError("A conflicting settlement receipt is unreadable.") from error
            if not isinstance(candidate_arguments, dict) or candidate_arguments.get("submission_id") != submission_id:
                continue
            candidate_turn = await db.get(Turn, candidate.turn_id)
            if (candidate_turn is not None and candidate_turn.session_id == session.id
                    and candidate_turn.request_key.startswith("api:")):
                explicit.append((candidate, candidate_turn))
        if len(explicit) > 1:
            raise PermissionError("The review settlement has multiple confirmed Review-only settle effects.")
        if explicit:
            effect_row, settlement_turn = explicit[0]
            _, _, _, automatic_effect, _ = await _validated_settlement_turn(
                database, db, session=session, root=root, actor=actor, grant=grant,
                settle_name=settle_name, expected_arguments=expected_arguments,
                turn=automatic_turn, effect_state="not_dispatched",
                label="The automatic settlement attempt",
            )
            try:
                automatic_evidence = load_evidence(database, automatic_effect)
            except (ToolFailed, ValueError, InvalidToken, TypeError) as error:
                raise PermissionError("The automatic settlement attempt provider evidence is unreadable.") from error
            automatic_binding = automatic_evidence.binding
            automatic_scope = automatic_binding.scope
            if (automatic_evidence.phase != "reserved" or automatic_evidence.dispatch is not None
                    or automatic_evidence.acknowledgement is not None or automatic_evidence.host_result is not None
                    or automatic_evidence.readbacks != [None] or automatic_evidence.progress
                    or automatic_evidence.manual or len(automatic_evidence.observations) != 1
                    or automatic_evidence.observations[0].outcome != "not_dispatched"
                    or automatic_binding.effect_id() != automatic_effect.id
                    or automatic_binding.operation != SETTLE_OPERATION or automatic_binding.grant_id != grant.id
                    or automatic_scope.turn_id != automatic_turn.id or automatic_scope.session_id != session.id
                    or automatic_scope.actor_id != actor.id or automatic_scope.visibility != "private"
                    or automatic_scope.surface != "web"
                    or not any((item.id, item.kind, item.revision) == (grant.id, grant.kind, grant.revision)
                               for item in automatic_scope.grants)):
                raise PermissionError("The automatic settlement attempt is not a proven non-dispatch.")
        else:
            settlement_turn = automatic_turn
            effect_row = None
    node, visit, output_message, effect_row, arguments = await _validated_settlement_turn(
        database, db, session=session, root=root, actor=actor, grant=grant,
        settle_name=settle_name, expected_arguments=expected_arguments,
        turn=settlement_turn, effect_state="confirmed", label="The review settlement",
    )

    try:
        evidence = load_evidence(database, effect_row)
    except (ToolFailed, ValueError, InvalidToken, TypeError) as error:
        raise PermissionError("The review settlement provider receipt is unreadable.") from error
    binding = evidence.binding
    scope = binding.scope
    host = database.settings.installation_id
    if (not isinstance(host, str) or not host
            or evidence.manual
            or evidence.requester_auth_version != actor.auth_version
            or evidence.requester_role != actor.role
            or binding.effect_id() != effect_row.id
            or binding.operation != SETTLE_OPERATION or binding.grant_id != grant.id
            or scope.turn_id != settlement_turn.id or scope.session_id != session.id
            or scope.actor_id != actor.id or scope.visibility != "private" or scope.surface != "web"
            or (scope.goal_generation is not None and scope.goal_generation != row.generation)
            or not any((item.id, item.kind, item.revision) == (grant.id, grant.kind, grant.revision)
                       for item in scope.grants)):
        raise PermissionError("The review settlement effect does not belong to this source and grant.")
    from .targets import connector_claim_target

    expected_claim_targets = (connector_claim_target(
        SETTLE_OPERATION, arguments, grant_id=grant.id, provider=grant.kind,
    ),)
    if (evidence.phase != "dispatch_claimed" or evidence.dispatch is None
            or evidence.dispatch.method != "POST" or evidence.dispatch.path != "/api/commands"
            or evidence.dispatch.params is not None
            or evidence.dispatch.claim_targets != expected_claim_targets
            or evidence.dispatch.before != {"issue_id": issue_id, "project_id": project}
            or evidence.dispatch.desired != {
                "Agent": "taskonaut", "Agent Session": session.id, "Agent Host": host, "State": "Review",
            }
            or evidence.dispatch.payload != {
                "query": "State: Review", "issues": [{"id": issue_id}], "silent": True,
            }):
        raise PermissionError("The review settlement is not the exact Review-only transition.")
    response = evidence.readbacks[-1] if evidence.readbacks else None
    if (len(evidence.observations) != 1
            or evidence.observations[0].outcome != "confirmed"
            or len(evidence.readbacks) != 1 or not isinstance(response, dict)):
        raise PermissionError("The review settlement provider readback is missing.")
    submission_comment_id = response.get("comment_id")
    expected_response = {
        "issue_id": issue_id, "id_readable": issue_key, "project": {"id": project},
        "state": "Review", "session_id": session.id,
        "comment_id": submission_comment_id, "submission_comment_id": submission_comment_id,
        "sha": subject.sha, "remaining_verification": REVIEW_REMAINDER,
    }
    if (not isinstance(submission_comment_id, str)
            or not re.fullmatch(ISSUE_NUMBER_PATTERN, submission_comment_id)
            or submission_comment_id == comment_id
            or response != expected_response
            or evidence.acknowledgement != {"comment_id": submission_comment_id}
            or (evidence.host_result is not None and evidence.host_result != {"value": response})):
        raise PermissionError("The review settlement provider readback does not match this source and claim.")
    terminal = database.graphs.retained_output(visit)
    if terminal.outcome != node.success_outcome or terminal.error is not None:
        raise PermissionError("The retained settlement terminal result is not successful.")
    declared = set(node.outputs)
    if any(name not in terminal.data for name in declared):
        raise PermissionError("The retained settlement terminal result misses declared outputs.")
    expected_data = dict(response)
    if "failure_reason" in declared:
        expected_data["failure_reason"] = None
    if terminal.data != expected_data:
        raise PermissionError("The retained settlement terminal result data does not match the confirmed readback.")
    try:
        output = database.security.unseal(output_message.content).decode()
        result_output = database.security.unseal(settlement_turn.result).decode()
    except (InvalidToken, ValueError, TypeError) as error:
        raise PermissionError("The review settlement output is unreadable.") from error
    if output != terminal.summary or result_output != terminal.summary:
        raise PermissionError("The review settlement output does not match its retained terminal result.")

    fence, claim_digest = claim_fence(grant.id, issue_id, comment_id)
    try:
        await database.target_claims.verify_once(
            scope, target=fence, effect="write", intent=SETTLE_OPERATION,
            digest=claim_digest, db=db,
        )
    except PermissionError as error:
        raise PermissionError("The review settlement did not consume the original source claim fence.") from error

    others = list(await db.scalars(select(Effect).where(
        Effect.session_id == session.id, Effect.state == "confirmed",
        Effect.tool_name.like("%issue_settle"),
    )))
    for other in others:
        if other.id == effect_row.id:
            continue
        try:
            other_arguments = json.loads(database.security.unseal(other.arguments))
            other_evidence = load_evidence(database, other)
        except (ToolFailed, InvalidToken, ValueError, TypeError) as error:
            raise PermissionError("A conflicting settlement receipt is unreadable.") from error
        other_response = other_evidence.readbacks[-1] if other_evidence.readbacks else None
        other_issue = (other_arguments.get("issue_id") if isinstance(other_arguments, dict) else None)
        if other_issue is None and isinstance(other_response, dict):
            other_issue = other_response.get("issue_id")
        if (other_issue == issue_id
                or (isinstance(other_arguments, dict)
                    and other_arguments.get("submission_id") == submission_id)
                or other_evidence.binding.scope.turn_id == settlement_turn.id):
            raise PermissionError("A newer settlement conflicts with the retained source Review settlement.")

    return DirectSourceReviewSettlement(
        row=row, value=value, final=final, subject=subject, policy=policy, actor=actor,
        session=session, root=root, grant=grant, issue_id=issue_id, project=project,
        owner_id=actor.id, claim_comment_id=comment_id, issue_key=issue_key,
        submission_id=submission_id, submission_comment_id=submission_comment_id,
        reviewer_session_id=reviewer, merge=merge, observation=observation,
        pipeline_url=pipeline_url, settlement_turn=settlement_turn,
        effect=effect_row, receipt=dict(response),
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


async def review_completion_source(database, db, session_id, actor, terms, grants, generation, *,
                                   issue_id=None, project=None) -> tuple[DirectSourceReviewSettlement, ProducerArtifact, bytes]:
    """Bind the reviewed merge and its verified producer bytes in the same authorization."""
    from ..deployment_artifact import require_review_artifact

    policy = terms.acceptance_policy
    completion = terms.review_completion
    if (completion is None or terms.expired(datetime.now(UTC)) or terms.deployment is None
            or not isinstance(policy, GitAcceptancePolicy) or policy.pipeline_source != "push"):
        raise PermissionError("The runtime review needs current deployment terms.")
    tracker = [g for g in grants if g.kind == "youtrack" and g.id == database.settings.youtrack_claim_grant]
    git = [g for g in grants if g.kind == "gitlab" and g.id == policy.grant_id]
    if (len(tracker) != 1 or tracker[0].read_only or len(git) != 1
            or not {f"grant:{tracker[0].id}", f"grant:{policy.grant_id}"} <= set(terms.allowed_targets)):
        raise PermissionError("The runtime review requires the original tracker and GitLab grants.")
    source = await confirmed_direct_source_review_settlement(
        database, db, session_id, completion.submission_id, actor,
        grant=tracker[0], issue_id=issue_id, project=project,
    )
    if (source.row.generation >= generation or not source.subject.target_protected
            or git[0] not in source.value.scope.grants or tracker[0] not in source.value.scope.grants
            or (policy.grant_id, policy.project_id, policy.ref, terms.deployment.source_sha) != (
                source.subject.grant_id, source.subject.project_id, source.subject.target_branch,
                source.merge.merge_commit_sha,
            )):
        raise PermissionError("The deployment does not match the reviewed merge and original grants.")
    artifact, raw = await require_review_artifact(database.acceptance, db, source, terms.deployment)
    return source, artifact, raw


async def review_completion_context(database, db, session_id, submission_id, actor, *,
                                    grant=None, issue_id=None, project=None) -> ReviewCompletionContext:
    from ..runtime_verification import require_completed_deployment

    acceptance = database.acceptance
    row, value = await acceptance.load(db, submission_id)
    final = await acceptance.final(db, submission_id)
    acceptance.selected(value.scope)
    terms = value.scope.goal_contract.terms
    subject = value.candidate.subject
    if (not actor or not actor.enabled or actor.id != value.scope.actor_id
            or value.candidate.phase != "runtime" or not isinstance(subject, DeploymentSubject)
            or value.scope.turn_id != row.turn_id or row.input_id != row.turn_id
            or row.input_id != await database.goals.acceptance_input_frontier(db, row.turn_id)):
        raise PermissionError("The runtime review needs a current owner-authored deployment goal.")
    session, root, goal, current_grants, grant, _ = await _direct_goal_origin(
        database, db, session_id, row, value, actor, grant,
    )
    source, _, _ = await review_completion_source(
        database, db, session_id, actor, terms, current_grants, row.generation, issue_id=issue_id, project=project,
    )
    if (grant != source.grant or subject.source_sha != source.merge.merge_commit_sha
            or await acceptance.owner_direction(value) != await database.goals.acceptance_owner_direction(
                db, value.scope, row.input_id,
            )):
        raise PermissionError("The deployment owner direction or tracker allowance changed.")
    dispatch, reviewer = await _accepted_goal_review(
        database, db, submission_id, value, final, session, root, goal,
    )
    await require_completed_deployment(acceptance, db, row, value, final, actor, dispatch)
    observation, _ = await _decision_linked_push_checks(db, acceptance, submission_id, value, final)
    pipeline = observation["pipeline"]
    url = pipeline.get("web_url")
    if (pipeline.get("status") != "success"
            or _verified_url(url, f"/-/pipelines/{pipeline['id']}") != _verified_url(
                source.subject.web_url, f"/-/merge_requests/{source.subject.iid}",
            )):
        raise PermissionError("The deployed merge requires its own successful push pipeline.")
    return ReviewCompletionContext(
        root, session, goal, value, current_grants, grant, source.issue_id, source.project, source, reviewer, url,
    )


async def _direct_decision_records(db, database, scope, submission_id, row, value, final, subject, actor,
                                   *, policy, terms, grant, issue_id, project, arguments):
    missing = [name for name, item in (("grant", grant), ("issue", issue_id), ("project", project))
               if item is None]
    if missing:
        raise PermissionError("The direct host-merge settlement is missing: " + ", ".join(missing) + ".")
    if (not isinstance(issue_id, str) or not re.fullmatch(ISSUE_NUMBER_PATTERN, issue_id)
            or not isinstance(project, str) or not re.fullmatch(ISSUE_NUMBER_PATTERN, project)):
        raise PermissionError("The direct host-merge settlement requires exact YouTrack issue and project IDs.")
    if grant.kind != "youtrack":
        raise PermissionError("The direct host-merge settlement requires the enrolled YouTrack grant.")
    reobservation = await db.get(
        AcceptanceRecord, push_reobservation_record_id(submission_id, "success"),
    ) is not None
    if terms.review_completion is not None:
        if reobservation:
            raise PermissionError("A deployment cannot be a source reobservation.")
        context = await review_completion_context(
            database, db, scope.session_id, submission_id, actor, grant=grant, issue_id=issue_id, project=project,
        )
    elif reobservation:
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
        arguments=arguments, completion=isinstance(context, ReviewCompletionContext),
    )
    if isinstance(context, ReviewCompletionContext):
        source = context.source
        if (settlement_turn.request_key != f"youtrack-settlement:{submission_id}"
                or settlement_turn.parent_turn is not None or scope.graph is None
                or scope.graph.run_id != settlement_turn.id or scope.graph.invocation_id is not None):
            raise PermissionError("The runtime settlement must be the host's own deterministic turn.")
        return DeliveryDecision(
            source.root.id, source.root.id, source.issue_id, source.claim_comment_id,
            context.reviewer_session_id, subject.source_sha, int(source.subject.project_id),
            source.subject.iid, source.subject.web_url, context.pipeline_url, True, direct_goal=True,
            tracker_completion_stage="done", review_comment_id=source.submission_comment_id,
        )
    return DeliveryDecision(
        context.root.id, context.root.id, context.issue_id, context.claim_comment_id,
        context.reviewer_session_id, context.subject.sha, int(context.subject.project_id),
        context.subject.iid, context.subject.web_url, context.pipeline_url, True, direct_goal=True,
        tracker_completion_stage="review" if reobservation else context.policy.tracker_completion_stage,
    )


async def _require_direct_effects_clear(
    db, database, scope, session, value, actor, grant, *, issue_id, project, submission_id,
    arguments, completion=False,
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
            raise PermissionError(UNRESOLVED_ACTION_REMAINS)
        try:
            evidence = load_evidence(database, row)
            stored_arguments = json.loads(database.security.unseal(row.arguments))
        except (ToolFailed, ValueError, TypeError, InvalidToken) as error:
            raise PermissionError(UNRESOLVED_ACTION_REMAINS) from error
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
            raise PermissionError(UNRESOLVED_ACTION_REMAINS)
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
                and dispatch.method == "POST"
                and ((dispatch.path == f"/api/issues/{issue_id}/comments"
                      and dispatch.params == {"fields": "id,created"}
                      and set(dispatch.payload) == {"text"} and isinstance(dispatch.payload["text"], str)
                      and bool(dispatch.payload["text"].strip())) if completion else (
                          dispatch.path == "/api/commands" and dispatch.payload == {
                              "query": "State: Review", "issues": [{"id": issue_id}], "silent": True,
                          }
                      ))
                and dispatch.before == {"issue_id": issue_id, "project_id": project}
            )
        else:
            valid = False
        if not valid:
            raise PermissionError(UNRESOLVED_ACTION_REMAINS)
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
    observation, reference = await _decision_linked_push_checks(db, acceptance, submission_id, value, final, merge)
    preflight_row = await db.get(AcceptanceRecord, identity(submission_id, "delivery_preflight", "receipt"))
    if preflight_row is None:
        raise PermissionError("The saved host merge preflight is unavailable.")
    try:
        preflight = json.loads(await acceptance.objects.get(preflight_row.object_id))
        _validate_direct_push_preflight(policy, subject, preflight)
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise PermissionError("The decision-linked push evidence is invalid.") from error
    return observation, reference


async def _decision_linked_push_checks(db, acceptance, submission_id, value, final, merge=None):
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
        return observation, reference
    except PermissionError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as error:
        raise PermissionError("The decision-linked push evidence is invalid.") from error
