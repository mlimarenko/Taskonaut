"""Bind verified answer histories to one historical, independently refused delivery."""

import json
import re
from uuid import UUID

from sqlalchemy import select

from .acceptance_contracts import AdvisoryCIPolicy, DeliveryAcceptancePolicy, DeliverySubject
from .acceptance_models import AcceptanceDispatch, AcceptanceRecord, AcceptanceSubmission
from .acceptance_push_policy import UnconfirmedAdvisoryFailure
from .acceptance_service import identity, provider_checks
from .delegation_models import DelegatedSession, session_tree
from .goal_models import Goal, GoalTurn
from .models import Effect, Session, Turn, User


def _answer(receipt, turn):
    fields = {"turn_id", "session_id", "actor_id", "run_id", "scheduled_event_id",
              "completed_event_id", "answer_fingerprint"}
    if not isinstance(receipt, dict) or set(receipt) != fields:
        raise PermissionError("The verified answer history identity is malformed.")
    try:
        run = UUID(receipt["run_id"])
    except (ValueError, TypeError, AttributeError):
        raise PermissionError("The verified answer history run is malformed.") from None
    if (str(run) != receipt["run_id"]
            or type(receipt["scheduled_event_id"]) is not int
            or type(receipt["completed_event_id"]) is not int
            or receipt["scheduled_event_id"] <= 0
            or receipt["completed_event_id"] <= receipt["scheduled_event_id"]
            or not isinstance(receipt["answer_fingerprint"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", receipt["answer_fingerprint"])
            or (receipt["turn_id"], receipt["session_id"], receipt["actor_id"], receipt["answer_fingerprint"])
            != (turn.id, turn.session_id, turn.actor_id, turn.result_fingerprint)
            or turn.status != "completed" or turn.result_accepted is not True):
        raise PermissionError("The verified answer history no longer matches its turn.")


async def refusal_proof(database, db, submission_id: str, root_answer: dict, reviewer_answer: dict) -> dict:
    """Rebuild the bound evidence; this function never records or settles anything."""
    service = database.acceptance
    row, value = await service.load(db, submission_id)
    root = await db.get(Turn, row.turn_id, populate_existing=True)
    session = await db.get(Session, row.session_id, populate_existing=True)
    goal = await db.get(Goal, row.session_id, populate_existing=True)
    binding = await db.get(GoalTurn, row.turn_id, populate_existing=True)
    actor = await db.get(User, value.scope.actor_id, populate_existing=True)
    dispatch = await db.get(AcceptanceDispatch, row.id, populate_existing=True)
    final = await service.final(db, row.id)
    contract = value.scope.goal_contract
    subject = value.candidate.subject
    policy = contract.terms.acceptance_policy if contract else None
    if (root is None or session is None or goal is None or binding is None or actor is None
            or not actor.enabled or session.deleted or session.archived or session.visibility != "private"
            or session.surface != "web" or value.scope.surface != "web"
            or session.owner_id != actor.id or goal.owner_id != actor.id or goal.auth_version != actor.auth_version
            or root.parent_turn is not None or root.actor_id != actor.id or root.session_id != session.id
            or goal.source_turn_id != root.id or goal.status != "blocked" or binding.generated is not False
            or binding.session_id != session.id or binding.generation != goal.generation
            or value.scope.actor_id != actor.id or value.scope.session_id != session.id
            or value.scope.turn_id != root.id or value.scope.visibility != "private"
            or value.scope.goal_generation != goal.generation or row.generation != goal.generation
            or contract is None or contract.session_id != session.id or contract.generation != goal.generation
            or database.goals.contract(goal) != contract or value.candidate.phase != "source"
            or not isinstance(subject, DeliverySubject) or not isinstance(policy, DeliveryAcceptancePolicy)
            or not isinstance(policy.advisory_ci, AdvisoryCIPolicy) or subject.base_sha is not None
            or policy.external_decision is not None or policy.default_branch_push is not None
            or policy.extra_required_checks
            or policy.pipeline_source != "merge_request_event"
            or (subject.grant_id, subject.project_id, subject.target_branch, subject.pipeline_source,
                subject.target_protected) != (policy.grant_id, policy.project_id, policy.target_branch,
                                               policy.pipeline_source, policy.expected_target_protected)
            or dispatch is None or dispatch.state != "blocked" or final is None or final.pending
            or final.outcome != "failed" or final.submission_id != row.id or final.candidate != value.candidate
            or [gap.code for gap in final.gaps] != ["acceptance_infrastructure_failed"]
            or final.receipt_references or final.review_judgments
            or not await service.matches_final_summary(db, final)
            or not goal.acceptance_summary
            or json.loads(database.security.unseal(goal.acceptance_summary)) != final.model_dump(mode="json")
            or json.loads(dispatch.summary) != final.model_dump(mode="json")):
        raise PermissionError("The historical refusal is not the exact blocked direct delivery.")
    if await database.scope_grants(db, value.scope, session) != value.scope.grants:
        raise PermissionError("The historical delivery grants changed.")
    grants = [grant for grant in value.scope.grants if grant.id == subject.grant_id and grant.kind == "gitlab"]
    if len(grants) != 1 or grants[0].policy.get("product", {}).get("base_url") != subject.origin:
        raise PermissionError("The historical delivery grant does not match the subject.")
    if len(list(await db.scalars(select(AcceptanceSubmission.id).where(
        AcceptanceSubmission.session_id == session.id, AcceptanceSubmission.generation == row.generation,
    )))) != 1:
        raise PermissionError("The historical submission is ambiguous.")
    if await db.scalar(select(AcceptanceDispatch.submission_id).join(
        AcceptanceSubmission, AcceptanceSubmission.id == AcceptanceDispatch.submission_id,
    ).where(
        AcceptanceSubmission.session_id == session.id, AcceptanceDispatch.submission_id != row.id,
        AcceptanceDispatch.state.not_in(("blocked", "accepted", "obsolete")),
    ).limit(1)):
        raise PermissionError("Another acceptance dispatch is pending.")
    if await db.scalar(select(AcceptanceRecord.id).join(
        AcceptanceSubmission, AcceptanceSubmission.id == AcceptanceRecord.submission_id,
    ).where(
        AcceptanceSubmission.session_id == session.id, AcceptanceSubmission.turn_id == root.id,
        AcceptanceRecord.kind == "merge",
    ).limit(1)):
        raise PermissionError("The original delivery has a merge receipt.")
    reviewer = await db.get(Turn, dispatch.reviewer_turn_id, populate_existing=True) if dispatch.reviewer_turn_id else None
    reviewer_session = await db.get(Session, dispatch.reviewer_session_id, populate_existing=True) if dispatch.reviewer_session_id else None
    delegation = await db.get(DelegatedSession, dispatch.reviewer_session_id) if dispatch.reviewer_session_id else None
    if (reviewer is None or reviewer_session is None or delegation is None
            or reviewer.session_id != reviewer_session.id or reviewer.actor_id != actor.id
            or reviewer_session.id == session.id or reviewer_session.owner_id != actor.id
            or reviewer_session.visibility != "private" or reviewer_session.deleted or reviewer_session.archived
            or (delegation.parent_session_id, delegation.parent_turn_id, delegation.initial_turn_id,
                delegation.actor_id, delegation.tool_call_id)
            != (session.id, root.id, reviewer.id, actor.id, f"acceptance:{row.id}")):
        raise PermissionError("The assigned reviewer delegation changed.")
    _answer(root_answer, root)
    _answer(reviewer_answer, reviewer)
    if root_answer["run_id"] == reviewer_answer["run_id"]:
        raise PermissionError("The answer histories are not independent runs.")
    review, opinion, fingerprint = await service.assigned_review(db, row.id)
    if (review.reviewer.session_id != reviewer_session.id
            or review.reviewer.principal_id != f"agent:{reviewer_session.id}"
            or review.candidate != value.candidate or review.outcome != "changes_requested"
            or opinion.outcome != "changes_requested" or fingerprint != reviewer_answer["answer_fingerprint"]):
        raise PermissionError("The assigned independent review did not request changes.")
    records = list(await db.scalars(select(AcceptanceRecord).where(AcceptanceRecord.submission_id == row.id)))
    kinds = [record.kind for record in records]
    if (sorted(k for k in kinds if k != "refusal_history") != ["decision", "opinion", "provider"]
            or kinds.count("refusal_history") > 1):
        raise PermissionError("The historical acceptance records are missing or conflicting.")
    opinion_row = next(record for record in records if record.kind == "opinion")
    provider = next(record for record in records if record.kind == "provider")
    if opinion_row.id != identity(row.id, "opinion", reviewer.id):
        raise PermissionError("The historical review opinion identity changed.")
    opinion_data = json.loads(await service.objects.get(opinion_row.object_id))
    if opinion_data.get("turn_id") != reviewer.id or opinion_data.get("input_id") != reviewer.id:
        raise PermissionError("The historical review opinion is not bound to the assigned turn.")
    observation_value = json.loads(await service.objects.get(provider.object_id))
    key = identity(json.dumps(observation_value, sort_keys=True))
    if provider.identity != key or provider.id != identity(row.id, "provider", key):
        raise PermissionError("The retained provider record does not match the observation.")
    observation = observation_value["observation"]
    try:
        provider_checks(value, observation, provider.object_id)
    except UnconfirmedAdvisoryFailure:
        if (observation["pipeline"]["status"] != "success"
                or any(not job["allow_failure"] or job["status"] not in {"success", "failed"}
                       for job in observation["jobs"] + observation["trigger_jobs"])):
            raise PermissionError("The historical advisory inventory is not final.") from None
    else:
        raise PermissionError("The retained CI is not an all-advisory failure.")
    if await db.scalar(select(Effect.id).where(
        Effect.session_id.in_(session_tree(session.id)),
        Effect.tool_name.like("%gitlab_merge_merge_request"),
    ).limit(1)):
        raise PermissionError("A merge was attempted.")
    if await db.scalar(select(Effect.id).where(
        Effect.session_id.in_(session_tree(session.id)), Effect.session_id != session.id,
        Effect.state.not_in(("confirmed", "not_dispatched")),
    ).limit(1)):
        raise PermissionError("A descendant action is unresolved.")
    from app.capabilities import descriptor_for

    from .connector_effects import load_evidence
    from .integrations.gitlab_issue_proof import _refresh_record

    refreshes = []
    for effect in await db.scalars(select(Effect).where(
        Effect.session_id == session.id, Effect.turn_id == root.id,
    )):
        evidence = load_evidence(database, effect)
        descriptor = descriptor_for(evidence.binding.operation)
        if (descriptor is None or effect.actor_id != actor.id
                or evidence.requester_auth_version != actor.auth_version or evidence.requester_role != actor.role
                or evidence.binding.scope.visibility != "private"
                or evidence.binding.scope.goal_generation != goal.generation
                or evidence.binding.scope.goal_contract != contract
                or evidence.binding.scope.grants_key != value.scope.grants_key
                or evidence.binding.scope.session_id != session.id
                or evidence.binding.scope.turn_id != root.id or evidence.binding.scope.actor_id != actor.id
                or evidence.binding.effect_id() != effect.id or effect.state != "confirmed"
                or (descriptor.write and evidence.binding.operation not in {
                    "youtrack_issue_find_or_create", "youtrack_issue_claim", "gitlab_refresh_merge_request",
                })):
            raise PermissionError("The original delivery has an unproven or competing action.")
        if evidence.binding.operation == "gitlab_refresh_merge_request":
            if evidence.binding.grant_id != subject.grant_id:
                raise PermissionError("The refresh used another grant.")
            refreshed = _refresh_record(database, evidence, effect, grants[0], {
                "id": subject.mr_id, "project_id": subject.project_id, "iid": subject.iid,
                "source_branch": subject.source_branch, "target_branch": subject.target_branch,
            })
            if refreshed is None or refreshed["id"] != subject.sha:
                raise PermissionError("The confirmed refresh does not match the submitted head.")
            refreshes.append(effect.id)
    if len(refreshes) != 1:
        raise PermissionError("The original delivery does not have one exact confirmed refresh.")
    for effect in await db.scalars(select(Effect).where(
        Effect.session_id.in_(session_tree(session.id)), Effect.session_id != session.id,
    )):
        evidence = load_evidence(database, effect)
        descriptor = descriptor_for(evidence.binding.operation)
        if (descriptor is None or descriptor.write or evidence.binding.scope.session_id != effect.session_id
                or evidence.binding.scope.turn_id != effect.turn_id or evidence.binding.scope.actor_id != actor.id
                or evidence.binding.effect_id() != effect.id):
            raise PermissionError("A descendant has an unproven or mutating action.")
    if await db.scalar(select(Turn.id).where(
        Turn.session_id.in_(session_tree(session.id)), Turn.session_id != session.id,
        Turn.status.not_in(("completed", "failed", "stopped", "included")),
    ).limit(1)):
        raise PermissionError("A descendant is still active.")
    return {
        "submission_id": row.id, "submission_object": row.object_id,
        "decision_object": next(record.object_id for record in records if record.kind == "decision"),
        "opinion_object": opinion_row.object_id, "provider_id": provider.id,
        "provider_object": provider.object_id, "candidate": value.candidate.model_dump(mode="json"),
        "owner_auth_version": actor.auth_version,
        "delegation_fingerprint": delegation.fingerprint,
        "grant_id": grants[0].id, "grant_revision": grants[0].revision,
        "refresh_effect_id": refreshes[0],
        "root_answer": root_answer, "reviewer_answer": reviewer_answer,
    }
