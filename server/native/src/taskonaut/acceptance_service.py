"""Authenticated acceptance admission, immutable evidence and goal settlement."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, NamedTuple
from uuid import NAMESPACE_OID, uuid5

from app.connector_errors import ConnectorError
from cryptography.fernet import InvalidToken
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from sqlalchemy import func, or_, select, update

from .acceptance import (
    AcceptanceDecision,
    AcceptanceGap,
    AcceptanceOutcome,
    AcceptancePolicy,
    Candidate,
    CheckReceipt,
    CheckState,
    ResearchReceipt,
    ReviewerIdentity,
    ReviewReceipt,
    acceptance_gap,
    evaluate_acceptance,
    settlement_outcome,
)
from .acceptance_contracts import (
    CommitSHA,
    DeploymentAcceptancePolicy,
    DeploymentSubject,
    GitAcceptancePolicy,
    GitSubject,
    OperationAcceptancePolicy,
    OperationSubject,
    ResearchAcceptancePolicy,
    ResearchReport,
    ResearchSubject,
)
from .acceptance_models import AcceptanceDispatch, AcceptanceRecord, AcceptanceSubmission
from .contracts import RunScope
from .delegation_models import DelegatedSession
from .goal_models import Goal, GoalTurn
from .models import Effect, Event, Session, Turn, User, now
from .storage import ObjectStore

if TYPE_CHECKING:
    from pydantic_ai import RunContext
    from sqlalchemy.ext.asyncio import AsyncSession

    from .database import Database

PENDING_STATES = ("pending", "dispatched", "reviewing", "waiting_ci")


def identity(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


class Submission(BaseModel):
    model_config = ConfigDict(extra="forbid")
    candidate: Candidate
    scope: RunScope
    input_id: str
    run_id: str
    call_id: str
    report_object: str
    evidence_objects: tuple[str, ...]
    # Historical retained envelopes remain readable, but cannot authorize a new
    # review without server-retained owner direction (check() fails closed).
    owner_direction_object: str | None = None
    implementers: tuple[ReviewerIdentity, ...]


class ReviewOpinion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    outcome: Literal["accepted", "changes_requested"]
    reason: str = Field(min_length=1, max_length=20000)
    covered_items: tuple[str, ...] = ()


class AcceptanceSummary(BaseModel):
    """The one settlement projection a Harness client reads before and after a loss.

    ``outcome is None`` means no settlement was recorded for this historical
    candidate: it is unsettled, never accepted and never blocked by default.
    """

    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    submission_id: str
    candidate: Candidate
    pending: bool
    outcome: AcceptanceOutcome | None = None
    gaps: tuple[AcceptanceGap, ...] = ()
    next_action: str | None = None
    decision_id: str | None = None
    settled_at: str | None = None
    advisories: tuple[str, ...]
    receipt_references: tuple[str, ...]
    research_report: ResearchReport | None = None
    report_artifact_id: str | None = None
    report_download_url: str | None = None

    @property
    def accepted(self) -> bool:
        return self.outcome == "accepted"


def settlement_summary(
    *, submission_id: str, candidate: Candidate, decision: AcceptanceDecision, pending: bool,
    research_report: ResearchReport | None = None, report_artifact_id: str | None = None,
    report_download_url: str | None = None, recorded: bool = False,
) -> AcceptanceSummary:
    """Build the projection; the decision id names the immutable record when one exists."""
    return AcceptanceSummary(
        submission_id=submission_id, candidate=candidate, pending=pending, outcome=decision.outcome,
        gaps=decision.gaps, next_action=decision.gaps[0].next_action if decision.gaps else None,
        decision_id=identity(submission_id, "decision", "final") if recorded else None,
        settled_at=now() if recorded else None, advisories=decision.advisories,
        receipt_references=decision.receipt_ids, research_report=research_report,
        report_artifact_id=report_artifact_id, report_download_url=report_download_url,
    )


def pending_decision(code: str) -> AcceptanceDecision:
    """One unsettled decision: nothing is accepted before the host observes it."""
    gap = acceptance_gap(code)
    return AcceptanceDecision(outcome=settlement_outcome((gap,)), gaps=(gap,), advisories=(), receipt_ids=())


def retained_report(retained: dict[str, Any]) -> ResearchReport | None:
    """Carry a retained research report across settlement rewrites."""
    value = retained.get("research_report")
    return ResearchReport.model_validate(value) if isinstance(value, dict) else None


class AcceptanceCINotification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    submission_id: str = Field(pattern=r"^[a-f0-9]{64}$")
    request_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")
    input_id: str = Field(min_length=1, max_length=200)
    project_id: str = Field(min_length=1, max_length=512)
    ref: str = Field(min_length=1, max_length=512)
    sha: CommitSHA


class AcceptanceCIReceipt(BaseModel):
    model_config = ConfigDict(json_schema_serialization_defaults_required=True)
    receipt_id: str
    expires_at: str


class AcceptanceService:
    def __init__(self, database: Database):
        self.database = database
        self.objects = ObjectStore(database.settings, database.security)

    async def notify_ci(self, actor: User, session_id: str, body: AcceptanceCINotification) -> AcceptanceCIReceipt:
        """Retain an untrusted wake hint under the existing session admission fence."""
        async with self.database.sessions.begin() as db:
            await db.execute(update(Session).where(Session.id == session_id).values(revision=Session.revision + 1))
            await self.database.allowed_session(db, session_id, actor)
            fresh = await self.database.user(actor.id)
            if fresh.auth_version != actor.auth_version:
                raise HTTPException(401, "Your session expired.")
            row, value = await self.load(db, body.submission_id)
            if row.session_id != session_id or value.scope.actor_id != actor.id:
                raise HTTPException(403, "Only the selected candidate requester may notify CI.")
            policy, _grant = self.selected(value.scope)
            subject = value.candidate.subject
            if not isinstance(subject, GitSubject) or (
                body.input_id, body.project_id, body.ref, body.sha
            ) != (row.input_id, subject.project_id, policy.ref, subject.sha):
                raise HTTPException(409, "The notification does not identify the admitted candidate.")
            await self.check(db, row, value, allow_origin_running=True)
            expiry = datetime.fromisoformat(row.created_at) + timedelta(hours=1)
            terms = value.scope.goal_contract.terms if value.scope.goal_contract else None
            if terms and terms.deadline:
                expiry = min(expiry, terms.deadline)
            if datetime.now(UTC) >= expiry:
                raise HTTPException(409, "The candidate notification lifetime expired.")
            receipt_id = identity(row.id, "ci-notification", body.request_key)
            key = "acceptance-ci:" + receipt_id
            previous = await db.scalar(select(Event).where(Event.identity == key))
            content = body.model_dump(mode="json")
            expires_at = expiry.isoformat()
            if previous is not None:
                retained = json.loads(self.database.security.unseal(previous.content))
                if retained["notification"] != content:
                    raise HTTPException(409, "This notification identity belongs to a different body.")
                expires_at = retained["expires_at"]
                if datetime.now(UTC) >= datetime.fromisoformat(expires_at):
                    raise HTTPException(409, "The notification expired.")
            else:
                count = await db.scalar(select(func.count()).select_from(Event).where(
                    Event.turn_id == row.turn_id, Event.kind == "acceptance_ci_notification",
                ))
                if count is not None and count >= 32:
                    raise HTTPException(409, "The candidate notification limit was reached.")
                db.add(Event(session_id=session_id, turn_id=row.turn_id, kind="acceptance_ci_notification",
                             identity=key, content=self.database.security.seal(json.dumps({
                                 "notification": content, "expires_at": expires_at,
                             }))))
        return AcceptanceCIReceipt(receipt_id=receipt_id, expires_at=expires_at)

    async def record(
        self, db: AsyncSession, submission_id: str, kind: str, key: str, value: dict[str, Any],
    ) -> AcceptanceRecord:
        # Persist objects first. A lost SQL commit leaves an unreferenced object,
        # never a receipt whose material is missing. Retries compare exact bytes.
        object_id = await self.objects.put(json.dumps(value, sort_keys=True).encode())
        record_id = identity(submission_id, kind, key)
        previous = await db.get(AcceptanceRecord, record_id)
        if previous is not None:
            if previous.object_id != object_id:
                raise ValueError("Immutable acceptance evidence cannot be replaced.")
            return previous
        row = AcceptanceRecord(id=record_id, submission_id=submission_id, kind=kind, identity=key, object_id=object_id)
        db.add(row)
        await db.flush()
        return row

    async def load(self, db: AsyncSession, submission_id: str) -> tuple[AcceptanceSubmission, Submission]:
        row = await db.get(AcceptanceSubmission, submission_id)
        if row is None:
            raise PermissionError("The acceptance submission is unavailable.")
        value = Submission.model_validate_json(await self.objects.get(row.object_id))
        if (value.candidate.session_id, value.candidate.generation, value.scope.turn_id, value.input_id) != (
            row.session_id, row.generation, row.turn_id, row.input_id,
        ):
            raise PermissionError("Acceptance provenance does not match its retained object.")
        return row, value

    @staticmethod
    def decision_id(submission_id: str) -> str:
        """The Harness-side idempotency key of this submission's one settlement."""
        return identity(submission_id, "decision", "final")

    async def final(self, db: AsyncSession, submission_id: str) -> AcceptanceSummary | None:
        """The recorded settlement, or None before one is written."""
        record = await db.get(AcceptanceRecord, self.decision_id(submission_id))
        if record is None:
            return None
        try:
            return AcceptanceSummary.model_validate_json(await self.objects.get(record.object_id))
        except (ValueError, OSError, UnicodeError) as error:
            raise PermissionError("The recorded acceptance decision is unreadable.") from error

    async def settlement(self, submission_id: str) -> AcceptanceSummary:
        """The one settlement projection, preferring the immutable decision record."""
        async with self.database.sessions() as db:
            row, _value = await self.load(db, submission_id)
            recorded = await self.final(db, submission_id)
            if recorded is not None:
                return recorded
            goal = await self._goal(db, row.session_id)
            if not goal.acceptance_summary:
                raise PermissionError("This submission has no retained settlement.")
            retained = AcceptanceSummary.model_validate_json(self.database.security.unseal(goal.acceptance_summary))
            if retained.submission_id != submission_id:
                raise PermissionError("The retained settlement belongs to another submission.")
            return retained

    async def reconcile(self, db: AsyncSession, row: AcceptanceSubmission, recorded: AcceptanceSummary) -> None:
        """Apply the recorded settlement; never re-decide and never settle twice."""
        dispatch = await db.get(AcceptanceDispatch, row.id, populate_existing=True)
        if dispatch is None:
            raise PermissionError("The acceptance dispatch is unavailable.")
        goal = await self._goal(db, row.session_id)
        dispatch.summary = recorded.model_dump_json()
        goal.acceptance_summary = self.database.security.seal(recorded.model_dump_json())
        if dispatch.state in {"accepted", "blocked", "obsolete"}:
            return
        dispatch.state = "accepted" if recorded.accepted else "blocked"
        if recorded.accepted:
            self.database.goals.change(goal, "complete", "Authenticated acceptance completed.")
            return
        self.database.goals.change(
            goal, "blocked", recorded.gaps[0].code if recorded.gaps else "acceptance_not_settled",
        )
        goal.blocked_count += 1

    async def replay(self, submission_id: str) -> bool:
        """Settle from the recorded decision alone: no observation, no re-evaluation."""
        async with self.database.sessions.begin() as db:
            row, _value = await self.load(db, submission_id)
            recorded = await self.final(db, submission_id)
            if recorded is None:
                return False
            await self.reconcile(db, row, recorded)
            return True

    @staticmethod
    def selected(scope: RunScope) -> tuple[GitAcceptancePolicy, Any]:
        terms = scope.goal_contract.terms if scope.goal_contract else None
        policy = terms.acceptance_policy if terms else None
        if not isinstance(policy, GitAcceptancePolicy):
            raise PermissionError("Owner-selected GitLab acceptance policy is missing.")
        grants = [g for g in scope.grants if g.id == policy.grant_id and g.kind == "gitlab"]
        if len(grants) != 1:
            raise PermissionError("The owner-selected GitLab grant is unavailable.")
        grant = grants[0]
        product = grant.policy.get("product", {})
        if product.get("account_scope") != "full" or "project_id" in product or not product.get("base_url"):
            raise PermissionError("The selected GitLab account does not have admitted account-wide consent.")
        if terms is None or f"grant:{grant.id}" not in terms.allowed_targets or "read" not in terms.allowed_effects:
            raise PermissionError("Acceptance needs owner-authorized reads of the selected GitLab project.")
        return policy, grant

    async def submit(
        self, scope: RunScope, *, run_id: str, call_id: str, input_id: str,
        sha: str | None, report: str | ResearchReport, evidence: tuple[str, ...],
    ) -> str:
        if run_id != scope.root_run_id or scope.goal_contract is None or scope.delegation_depth or scope.swarm_id:
            raise PermissionError("Only the authenticated originating root run may submit a candidate.")
        terms = scope.goal_contract.terms
        if (terms.acceptance_phase == "research") != isinstance(report, ResearchReport):
            raise ValueError("Research requires a structured ResearchReport; source/runtime require text.")
        report_text = report.model_dump_json() if isinstance(report, ResearchReport) else report
        if not report_text.strip() or len(report_text) > 200000 or len(evidence) > 100 or any(
            not item.strip() or len(item) > 200000 for item in evidence
        ):
            raise ValueError("Retained report/evidence must be nonblank and bounded.")
        await self.database.authorize_scope(scope, input_id=input_id)
        if isinstance(report, ResearchReport) and any(
            source.evidence_index is not None and source.evidence_index >= len(evidence) for source in report.sources
        ):
            raise ValueError("Research source names missing retained evidence.")
        evidence_objects = tuple([await self.objects.put(item.encode()) for item in evidence])
        if isinstance(report, ResearchReport):
            report = report.pin_materials(evidence_objects)
            report_text = report.model_dump_json()
            if len(report_text) > 200000:
                raise ValueError("Retained structured research report exceeds its size limit.")
        report_object = await self.objects.put(report_text.encode())
        terms = scope.goal_contract.terms
        if terms.acceptance_phase == "research":
            if not isinstance(terms.acceptance_policy, ResearchAcceptancePolicy) or sha is not None or not evidence:
                raise PermissionError("Research requires owner coverage and retained evidence, not a Git SHA.")
            subject = ResearchSubject(report_object=report_object, evidence_objects=evidence_objects)
        elif terms.acceptance_phase == "operation":
            if not isinstance(terms.operation, OperationAcceptancePolicy) or sha is not None:
                raise PermissionError("Operation acceptance requires admitted resource terms and no Git SHA.")
            subject = OperationSubject(
                resource=terms.operation.resource, intent_digest=terms.operation.intent_digest,
                observed_state_digest=terms.operation.observed_state_digest,
            )
        else:
            policy, grant = self.selected(scope)
            deployment = terms.deployment
            if isinstance(deployment, DeploymentAcceptancePolicy):
                source_sha = TypeAdapter(CommitSHA).validate_python(sha)
                if source_sha != deployment.source_sha:
                    raise PermissionError("Deployment acceptance requires the owner-pinned source SHA.")
                subject = DeploymentSubject(
                    target=deployment.target, source_sha=source_sha,
                    manifest_digest=deployment.manifest_digest, artifact_digest=deployment.artifact_digest,
                )
            else:
                source_sha = TypeAdapter(CommitSHA).validate_python(sha)
                if terms.acceptance_phase in {"runtime", "runnable"} and (
                    terms.runtime_requirement is None or terms.runtime_requirement.source_sha != source_sha
                ):
                    raise PermissionError("Runtime acceptance requires an owner-pinned artifact, target and source SHA.")
                subject = GitSubject(origin=grant.policy["product"]["base_url"], project_id=policy.project_id, sha=source_sha)
        candidate = Candidate(session_id=scope.session_id, generation=scope.goal_contract.generation,
                              phase=terms.acceptance_phase, subject=subject)
        submission_id = identity(scope.turn_id, input_id)
        async with self.database.sessions.begin() as db:
            owner_direction = await self.database.goals.acceptance_owner_direction(db, scope, input_id)
            owner_direction_object = await self.objects.put(json.dumps(owner_direction, sort_keys=True).encode())
            links = list(await db.scalars(select(DelegatedSession).where(
                DelegatedSession.parent_session_id == scope.session_id,
            )))
            if links:
                links += list(await db.scalars(select(DelegatedSession).where(
                    DelegatedSession.parent_session_id.in_([link.session_id for link in links]),
                )))
            implementers = tuple(ReviewerIdentity(principal_id=f"agent:{session}", session_id=session)
                                 for session in sorted({scope.session_id, *(link.session_id for link in links)}))
            envelope = Submission(candidate=candidate, scope=scope, input_id=input_id, run_id=run_id,
                                  call_id=call_id, report_object=report_object, evidence_objects=evidence_objects,
                                  implementers=implementers, owner_direction_object=owner_direction_object)
            object_id = await self.objects.put(envelope.model_dump_json().encode())
            actor = await self.database.goals.saved_actor(db, await self._goal(db, scope.session_id))
            await self.database.goals.lock(db, actor, scope.session_id)
            await self.database.authorize_scope(scope, input_id=input_id, db=db)
            if input_id != await self.database.goals.acceptance_input_frontier(db, scope.turn_id):
                raise PermissionError("Submit a candidate for the current authenticated input frontier.")
            previous = await db.get(AcceptanceSubmission, submission_id)
            if previous:
                if previous.object_id != object_id:
                    raise ValueError("This accepted input already submitted a different candidate.")
                return submission_id
            db.add(AcceptanceSubmission(id=submission_id, session_id=scope.session_id, turn_id=scope.turn_id,
                                       input_id=input_id, generation=candidate.generation, object_id=object_id))
            await db.flush()
            db.add(AcceptanceDispatch(submission_id=submission_id))
            artifact_id = None
            if isinstance(report, ResearchReport):
                from .artifacts import retained_artifact

                artifact_id = str(uuid5(NAMESPACE_OID, identity(submission_id, "research-report", report_object)))
                db.add(retained_artifact(
                    artifact_id=artifact_id, session_id=scope.session_id, turn_id=scope.turn_id,
                    name=f"research-report-{report_object}.json", digest=report_object, content=report_text.encode(),
                ))
            binding = await db.get(GoalTurn, scope.turn_id)
            if binding is None:
                raise PermissionError("Candidate submission requires an admitted goal turn.")
            binding.decision, binding.evidence = "complete", self.database.security.seal(report_text)
            summary = settlement_summary(
                submission_id=submission_id, candidate=candidate, decision=pending_decision("acceptance_pending"),
                pending=True, research_report=report if isinstance(report, ResearchReport) else None,
                report_artifact_id=artifact_id,
                report_download_url=f"/api/files/{artifact_id}" if artifact_id else None,
            )
            goal = await self._goal(db, scope.session_id)
            goal.acceptance_summary = self.database.security.seal(summary.model_dump_json())
        return submission_id

    async def _goal(self, db: AsyncSession, session_id: str) -> Goal:
        goal = await db.get(Goal, session_id, populate_existing=True)
        if goal is None:
            raise PermissionError("The originating goal is unavailable.")
        return goal

    async def supersede_input(
        self, db: AsyncSession, goal: Goal, input_id: str, *, origin_turn_id: str | None = None,
    ) -> None:
        """Permanently retire prior intent under the caller's admission/session fence."""
        query = select(AcceptanceDispatch, AcceptanceSubmission).join(
            AcceptanceSubmission, AcceptanceSubmission.id == AcceptanceDispatch.submission_id,
        ).where(AcceptanceSubmission.session_id == goal.session_id,
                AcceptanceSubmission.generation == goal.generation, AcceptanceSubmission.input_id != input_id,
                AcceptanceDispatch.state.in_(PENDING_STATES))
        if origin_turn_id is not None:
            query = query.where(AcceptanceSubmission.turn_id == origin_turn_id)
        current = json.loads(self.database.security.unseal(goal.acceptance_summary)) if goal.acceptance_summary else {}
        for dispatch, row in (await db.execute(query)).all():
            reviewer = await db.get(Turn, dispatch.reviewer_turn_id) if dispatch.reviewer_turn_id else None
            if reviewer is not None and reviewer.status in {"completed", "failed", "stopped"}:
                goal.tokens_used += self.database.goals.turn_tokens(reviewer)
            dispatch.state = "obsolete"
            if current.get("submission_id") == row.id:
                settled = settlement_summary(
                    submission_id=row.id, candidate=Candidate.model_validate(current["candidate"]),
                    decision=pending_decision("input_superseded"), pending=False, recorded=True,
                    research_report=retained_report(current),
                    report_artifact_id=current.get("report_artifact_id"),
                    report_download_url=current.get("report_download_url"),
                )
                dispatch.summary = settled.model_dump_json()
                goal.acceptance_summary = self.database.security.seal(settled.model_dump_json())
                await self.record(db, row.id, "decision", "final", settled.model_dump(mode="json"))

    async def check(
        self, db: AsyncSession, row: AcceptanceSubmission, value: Submission, *, allow_origin_running: bool = False,
    ) -> Goal:
        goal = await self._goal(db, row.session_id)
        actor = await self.database.goals.saved_actor(db, goal)
        turn = await db.get(Turn, row.turn_id, populate_existing=True)
        session = await self.database.execution_session(db, row.session_id, actor)
        dispatch = await db.get(AcceptanceDispatch, row.id, populate_existing=True)
        if dispatch is None or dispatch.state not in PENDING_STATES or (
            row.input_id != await self.database.goals.acceptance_input_frontier(db, row.turn_id)
        ):
            raise PermissionError("The candidate input was superseded; a fresh authenticated candidate submission is required.")
        if value.owner_direction_object is None:
            raise PermissionError("Server-retained owner direction is missing. Submit a fresh candidate on current input.")
        origin_running = (allow_origin_running and turn is not None and turn.status in {"running", "saving"}
                          and session.active_turn == turn.id)
        if not origin_running and (
            turn is None or turn.status != "completed" or not turn.result_accepted or not turn.result_fingerprint
        ):
            raise PermissionError("Candidate origin has no settled accepted answer.")
        if turn is None:
            raise PermissionError("The candidate origin is unavailable.")
        binding = await db.get(GoalTurn, row.turn_id)
        if binding is None or binding.decision != "complete":
            raise PermissionError("The accepted candidate completion intent was superseded.")
        if goal.generation != row.generation or session.deleted or session.archived:
            raise PermissionError("The goal was paused, stopped or superseded.")
        if goal.token_budget is not None and goal.tokens_used >= goal.token_budget:
            raise PermissionError("The goal token budget was reached before acceptance execution. Owner reauthorization is required.")
        if goal.status != "active":
            raise PermissionError("The goal was paused, stopped or superseded.")
        current = json.loads(self.database.security.unseal(goal.acceptance_summary)) if goal.acceptance_summary else {}
        if current.get("submission_id") != row.id:
            raise PermissionError("A newer candidate intent superseded this submission.")
        await self.database._check_product_turn(db, turn, value.scope.product_grant)
        if await self.database.goals.authorize(db, turn) is None:
            raise PermissionError("The candidate lost its admitted goal authority.")
        if self.database.goals.contract(goal) != value.scope.goal_contract:
            raise PermissionError("The admitted acceptance contract changed.")
        if await self.database.scope_grants(db, value.scope, session) != value.scope.grants:
            raise PermissionError("The original account grants changed.")
        newer = await db.scalar(select(Turn.id).where(
            Turn.session_id == row.session_id, Turn.created_at > turn.created_at,
            Turn.status != "stopped",
            or_(Turn.status != "included", Turn.parent_turn.is_distinct_from(turn.id)),
        ).limit(1))
        if (session.active_turn and not origin_running) or newer is not None or await self.database.latest_guidance(db, turn.id):
            raise PermissionError("New input or execution superseded this candidate.")
        if await db.scalar(select(Effect.id).where(
            Effect.session_id.in_([i.session_id for i in value.implementers]), Effect.state == "pending",
        ).limit(1)):
            raise PermissionError("An implementing action has an unresolved outcome.")
        links = list(await db.scalars(select(DelegatedSession.session_id).where(
            DelegatedSession.parent_session_id == row.session_id,
        )))
        if links:
            links += list(await db.scalars(select(DelegatedSession.session_id).where(
                DelegatedSession.parent_session_id.in_(links),
            )))
        dispatch = await db.get(AcceptanceDispatch, row.id)
        implementers = {item.session_id for item in value.implementers}
        if set(links) - implementers - {dispatch.reviewer_session_id if dispatch else None}:
            raise PermissionError("Additional implementing agents were admitted after this candidate intent.")
        if await db.scalar(select(Turn.id).where(
            Turn.session_id.in_(implementers - {row.session_id}),
            Turn.status.in_(["queued", "starting", "running", "saving", "waiting", "steering", "signal_sent", "accepted"]),
        ).limit(1)):
            raise PermissionError("An implementing agent still has unfinished execution.")
        return goal

    async def reviewer(self, db: AsyncSession, session_id: str) -> AcceptanceDispatch | None:
        return await db.scalar(select(AcceptanceDispatch).where(AcceptanceDispatch.reviewer_session_id == session_id))

    async def check_review_consistency(self, db: AsyncSession, submission_id: str, turn_id: str) -> None:
        if await db.get(AcceptanceRecord, identity(submission_id, "opinion_conflict", turn_id)) is not None:
            raise PermissionError("Conflicting authenticated review opinions invalidated this review. Owner attention is required.")

    async def authorize_reviewer(self, db: AsyncSession, scope: RunScope) -> AcceptanceDispatch | None:
        dispatch = await self.reviewer(db, scope.session_id)
        if dispatch is None:
            return None
        if dispatch.reviewer_turn_id != scope.turn_id or dispatch.state not in {"pending", "reviewing"}:
            raise PermissionError("Only the assigned acceptance review turn can execute in this session.")
        await self.check_review_consistency(db, dispatch.submission_id, scope.turn_id)
        row, value = await self.load(db, dispatch.submission_id)
        await self.check(db, row, value)
        if scope.session_id in {i.session_id for i in value.implementers}:
            raise PermissionError("An implementing agent cannot review its candidate.")
        return dispatch

    async def authorize_tool(self, scope: RunScope, name: str, args: dict[str, Any]) -> bool:
        async with self.database.sessions() as db:
            dispatch = await self.authorize_reviewer(db, scope)
            if dispatch is None:
                return False
            if name not in {"read_acceptance_material", "read_acceptance_git_file", "read_acceptance_git_tree",
                            "read_acceptance_runtime_verification",
                            "submit_acceptance_opinion"}:
                _, value = await self.load(db, dispatch.submission_id)
                subject = value.candidate.subject
                terms = value.scope.goal_contract.terms if value.scope.goal_contract else None
                policy = terms.acceptance_policy if terms else None
                sha = (
                    subject.sha if isinstance(subject, GitSubject)
                    else subject.source_sha if isinstance(subject, DeploymentSubject)
                    else None
                )
                if name not in {"gitlab_repository_file", "gitlab_repository_tree"} or sha is None or not isinstance(
                    policy, GitAcceptancePolicy,
                ) or str(args.get("project_id")) != policy.project_id or args.get("ref") != sha:
                    raise PermissionError("Acceptance reviewers may only read pinned materials and submit their own opinion.")
            return True

    async def verify_runtime_operator(self, evidence_path, evidence_sha256: str) -> dict[str, Any]:
        """Private installer ingress; never mounted as an HTTP or agent tool."""
        from .runtime_verification import verify_operator

        return await verify_operator(self, evidence_path, evidence_sha256)

    async def runtime_material(self, scope: RunScope) -> str:
        from .runtime_verification import material

        return await material(self, scope)

    async def runtime_fence(self, db: AsyncSession, row: AcceptanceSubmission, value: Submission) -> None:
        if value.candidate.phase in {"runtime", "runnable", "operation"}:
            from .runtime_verification import retained

            if await retained(self, db, row, value) is None:
                raise PermissionError("Independent operator runtime verification is missing.")

    async def material(self, scope: RunScope, reference: str) -> str:
        await self.database.authorize_scope(scope)
        async with self.database.sessions() as db:
            dispatch = await self.authorize_reviewer(db, scope)
            if dispatch is None:
                raise PermissionError("This is not an assigned reviewer.")
            _, value = await self.load(db, dispatch.submission_id)
            if reference not in {value.owner_direction_object, value.report_object, *value.evidence_objects}:
                raise PermissionError("Review reads must name a pinned candidate material.")
        content = (await self.objects.get(reference)).decode()
        if isinstance(value.candidate.subject, ResearchSubject):
            # No read receipt is admitted before integrity and post-I/O authority
            # checks. The immutable key fences retries to this turn and version.
            await self.database.authorize_scope(scope)
            async with self.database.sessions.begin() as db:
                await self.database.authorize_scope(scope, db=db)
                current = await self.authorize_reviewer(db, scope)
                if current is None or current.submission_id != dispatch.submission_id:
                    raise PermissionError("The assigned research review changed during the read.")
                await self.record(db, current.submission_id, "material_read",
                                  identity(scope.turn_id, value.report_object, reference), {
                                      "turn_id": scope.turn_id, "report_object": value.report_object,
                                      "material_object": reference,
                                  })
        return content

    async def research_materials(
        self, db: AsyncSession, row: AcceptanceSubmission, value: Submission, reviewer_turn_id: str,
    ) -> ResearchReport:
        terms = value.scope.goal_contract.terms if value.scope.goal_contract else None
        if terms is None or not isinstance(terms.acceptance_policy, ResearchAcceptancePolicy):
            raise PermissionError("Owner research policy is missing.")
        report = ResearchReport.model_validate_json(await self.objects.get(value.report_object))
        required = report.required_materials(terms.acceptance_policy.coverage, value.evidence_objects)
        for reference in {value.report_object, *required}:
            # Re-read actual bytes at settlement, even when an earlier read receipt exists.
            await self.objects.get(reference)
            receipt = await db.get(AcceptanceRecord, identity(
                row.id, "material_read", identity(reviewer_turn_id, value.report_object, reference),
            ))
            expected = {"turn_id": reviewer_turn_id, "report_object": value.report_object,
                        "material_object": reference}
            if receipt is None or json.loads(await self.objects.get(receipt.object_id)) != expected:
                raise PermissionError("Assigned reviewer has not read the pinned report and required source materials.")
        return report

    async def owner_direction(self, value: Submission) -> dict[str, Any]:
        if value.owner_direction_object is None:
            raise PermissionError("Server-retained owner direction is unavailable.")
        direction = json.loads(await self.objects.get(value.owner_direction_object))
        if not isinstance(direction, dict) or any(direction.get(key) != expected for key, expected in (
            ("session_id", value.candidate.session_id), ("generation", value.candidate.generation),
            ("frontier_input_id", value.input_id), ("origin_turn_id", value.scope.turn_id),
            ("objective", value.scope.goal_contract.objective if value.scope.goal_contract else None),
        )):
            raise PermissionError("Retained owner direction does not match the submitted input frontier.")
        return direction

    async def git_read(
        self, scope: RunScope, path: str, *, tree: bool, ctx: RunContext[RunScope], page: int = 1,
    ) -> Any:
        await self.database.authorize_scope(scope)
        async with self.database.sessions() as db:
            dispatch = await self.authorize_reviewer(db, scope)
            if dispatch is None:
                raise PermissionError("This is not an assigned reviewer.")
            _, value = await self.load(db, dispatch.submission_id)
        subject = value.candidate.subject
        if isinstance(subject, GitSubject):
            ref = subject.sha
        elif isinstance(subject, DeploymentSubject):
            ref = subject.source_sha
        else:
            raise PermissionError("Review cannot read an unbound Git project.")
        policy, grant = self.selected(value.scope)
        service = self.database.product_connections
        if service is None:
            raise PermissionError("Authenticated GitLab observation is unavailable.")
        # Do not expose ordinary connector dispatch to a reviewer. The only
        # provider arguments here are a path/page and server-pinned project/SHA.
        arguments: dict[str, Any] = {"project_id": policy.project_id, "ref": ref,
                                     "path" if tree else "file_path": path}
        if tree:
            arguments["page"] = page
        return await service.execution.tool(scope, grant, "gitlab_repository_tree" if tree else "gitlab_repository_file",
                                             arguments, ctx=ctx)

    async def opinion(self, scope: RunScope, opinion: ReviewOpinion, *, input_id: str) -> str:
        await self.database.authorize_scope(scope, input_id=input_id)
        async with self.database.sessions.begin() as db:
            await db.execute(update(Session).where(Session.id == scope.session_id).values(revision=Session.revision + 1))
            dispatch = await self.authorize_reviewer(db, scope)
            if dispatch is None:
                raise PermissionError("An ordinary delegated child is not an assigned reviewer.")
            await self.database.authorize_scope(scope, input_id=input_id, db=db)
            value = {"turn_id": scope.turn_id, "input_id": input_id, "opinion": opinion.model_dump(mode="json")}
            previous = await db.get(AcceptanceRecord, identity(dispatch.submission_id, "opinion", scope.turn_id))
            conflict = previous is not None and previous.object_id != self.database.security.object_id(
                json.dumps(value, sort_keys=True).encode(),
            )
            if conflict:
                assert previous is not None
                row = await self.record(db, dispatch.submission_id, "opinion_conflict", scope.turn_id,
                                        {"original_opinion_reference": previous.object_id, "conflicting_opinion": value})
            else:
                row = await self.record(db, dispatch.submission_id, "opinion", scope.turn_id, value)
        # Commit the immutable guard before reporting failure. Raising inside the
        # transaction would leave the first accepted verdict erroneously usable.
        if conflict:
            raise PermissionError("Conflicting authenticated review opinions invalidated this review. Owner attention is required.")
        return row.id

    async def pending_for_turn(self, db: AsyncSession, turn_id: str) -> AcceptanceDispatch | None:
        binding = await db.get(GoalTurn, turn_id)
        if binding is None:
            return None
        goal = await self._goal(db, binding.session_id)
        frontier = await self.database.goals.acceptance_input_frontier(db, turn_id)
        await self.supersede_input(db, goal, frontier, origin_turn_id=turn_id)
        return await db.scalar(select(AcceptanceDispatch).join(
            AcceptanceSubmission, AcceptanceSubmission.id == AcceptanceDispatch.submission_id,
        ).where(AcceptanceSubmission.turn_id == turn_id, AcceptanceSubmission.input_id == frontier,
                AcceptanceDispatch.state.in_(PENDING_STATES)).limit(1))

    async def pending_for_goal(self, db: AsyncSession, goal: Goal) -> AcceptanceDispatch | None:
        current = json.loads(self.database.security.unseal(goal.acceptance_summary)) if goal.acceptance_summary else {}
        row = await db.scalar(select(AcceptanceSubmission).join(
            AcceptanceDispatch, AcceptanceDispatch.submission_id == AcceptanceSubmission.id,
        ).where(AcceptanceSubmission.session_id == goal.session_id, AcceptanceSubmission.generation == goal.generation,
                AcceptanceSubmission.id == current.get("submission_id"), AcceptanceDispatch.state.in_(PENDING_STATES)))
        return await self.pending_for_turn(db, row.turn_id) if row is not None else None

    async def observe(self, submission_id: str) -> dict[str, Any]:
        async with self.database.sessions() as db:
            row, value = await self.load(db, submission_id)
            await self.check(db, row, value)
        policy, grant = self.selected(value.scope)
        subject = value.candidate.subject
        if isinstance(subject, DeploymentSubject):
            sha = subject.source_sha
        elif isinstance(subject, GitSubject):
            sha = subject.sha
        else:
            raise PermissionError("GitLab observations require a Git or deployment subject.")
        service = self.database.product_connections
        if service is None:
            raise PermissionError("Authenticated GitLab observation is unavailable.")

        async def authorize():
            async with self.database.sessions() as db:
                current, saved = await self.load(db, submission_id)
                await self.check(db, current, saved)

        # Resolve current canonical credentials only after settled-origin
        # authorization; authorize_scope() intentionally requires a running turn.
        credentials = await service.credentials_for_grant(grant, authorize=authorize)
        started_at = now()
        observation = await service.execution.call(
            lambda bound: bound.gitlab.observe_acceptance(
                policy.project_id, sha, policy.ref, policy.pipeline_source, credentials=credentials,
            ), authorize=authorize, recheck=True,
        )
        await authorize()
        return {"started_at": started_at, "finished_at": now(), "observation": observation}

    async def advance(self, submission_id: str) -> bool:
        """One durable activity step; no network/model work holds goal locks."""
        from .delegation import DelegationService

        try:
            if await self.replay(submission_id):
                return True
            async with self.database.sessions() as db:
                row, value = await self.load(db, submission_id)
                dispatch = await db.get(AcceptanceDispatch, submission_id)
                if dispatch is None or dispatch.state in {"accepted", "blocked", "obsolete"}:
                    return True
                turn = await db.get(Turn, row.turn_id)
                if turn is not None and turn.status in {"running", "saving", "starting", "queued"}:
                    return False
                binding = await db.get(GoalTurn, row.turn_id)
                if binding is not None and not binding.settled:
                    return False
                await self.check(db, row, value)
            await DelegationService(self.database).start_acceptance_review(submission_id)
            async with self.database.sessions() as db:
                dispatch = await db.get(AcceptanceDispatch, submission_id)
                assert dispatch is not None
                review_turn = await db.get(Turn, dispatch.reviewer_turn_id)
                if value.candidate.phase in {"runtime", "runnable", "operation"} and review_turn is not None and review_turn.status == "waiting":
                    return False  # The assigned reviewer awaits the privileged operator observation.
                if review_turn is None or review_turn.status in {"queued", "starting", "running", "saving"}:
                    return False
                if review_turn.status != "completed" or not review_turn.result_accepted:
                    raise PermissionError("The assigned review did not settle an accepted answer.")
                await self.check_review_consistency(db, submission_id, review_turn.id)
                opinion_row = await db.get(AcceptanceRecord, identity(submission_id, "opinion", review_turn.id))
                if opinion_row is None:
                    raise PermissionError("The assigned review supplied no structured opinion.")
                opinion_data = json.loads(await self.objects.get(opinion_row.object_id))
                opinion = ReviewOpinion.model_validate(opinion_data["opinion"])
                reviewer = ReviewerIdentity(principal_id=f"agent:{review_turn.session_id}", session_id=review_turn.session_id)
                review = ReviewReceipt(receipt_id=identity(submission_id, "review", reviewer.session_id), candidate=value.candidate,
                                       issuer="taskonaut:assigned-review", evidence_reference=opinion_row.object_id,
                                       reviewer=reviewer, outcome=opinion.outcome)
                review_fingerprint = review_turn.result_fingerprint
            observation = await self.observe(submission_id) if isinstance(
                value.candidate.subject, GitSubject | DeploymentSubject,
            ) else None
            if observation is not None:
                async with self.database.sessions.begin() as db:
                    await self.check(db, row, value)
                    await self.record(db, submission_id, "provider", identity(json.dumps(observation, sort_keys=True)), observation)
            return await self.database.goals.settle_acceptance(submission_id, review, review_fingerprint, opinion, observation)
        except (FileNotFoundError, InvalidToken):
            await self.database.goals.block_acceptance(submission_id, "Required retained acceptance material is missing or corrupt.")
            return True
        except (PermissionError, HTTPException, ValueError) as error:
            await self.database.goals.block_acceptance(submission_id, str(error))
            return True
        except (ConnectorError, TimeoutError):
            await self.database.goals.block_acceptance(submission_id, "Authenticated provider observation is unavailable.")
            return True

    async def decision(
        self, db: AsyncSession, row: AcceptanceSubmission, value: Submission, review: ReviewReceipt,
        review_fingerprint: str | None, opinion: ReviewOpinion, observation: dict[str, Any] | None,
    ) -> tuple[AcceptanceDecision, bool]:
        origin = await db.get(Turn, row.turn_id)
        assert origin is not None
        dispatch = await db.get(AcceptanceDispatch, row.id)
        if dispatch is None or dispatch.reviewer_turn_id is None:
            raise PermissionError("The assigned review is unavailable.")
        await self.check_review_consistency(db, row.id, dispatch.reviewer_turn_id)
        await self.record(db, row.id, "origin", row.turn_id, {
            "candidate": value.candidate.model_dump(mode="json"), "input_id": row.input_id,
            "answer_fingerprint": origin.result_fingerprint, "implementers": [i.model_dump() for i in value.implementers],
        })
        await self.record(db, row.id, "review", review.reviewer.session_id, {
            "receipt": review.model_dump(mode="json"), "answer_fingerprint": review_fingerprint,
        })
        terms = value.scope.goal_contract.terms if value.scope.goal_contract else None
        if terms is None:
            raise PermissionError("Owner acceptance policy is unavailable.")
        receipts: dict[str, Any] = {review.receipt_id: review}
        checks: tuple[str, ...] = ()
        advisory: tuple[str, ...] = ()
        pending = False
        if isinstance(value.candidate.subject, GitSubject | DeploymentSubject):
            if observation is None:
                raise PermissionError("Provider observation is missing.")
            provider = await self.record(db, row.id, "provider", identity(json.dumps(observation, sort_keys=True)), observation)
            checks, advisory, check_receipts, pending = provider_checks(value, observation["observation"], provider.object_id)
            receipts.update({r.receipt_id: r for r in check_receipts})
            for receipt in check_receipts:
                await self.record(db, row.id, "check", identity(provider.object_id, receipt.check), receipt.model_dump(mode="json"))
        elif isinstance(terms.acceptance_policy, ResearchAcceptancePolicy):
            await self.research_materials(db, row, value, dispatch.reviewer_turn_id)
            coverage = set(opinion.covered_items)
            if not coverage <= set(terms.acceptance_policy.coverage):
                raise PermissionError("The reviewer named coverage outside the owner's policy.")
            if coverage:
                research = ResearchReceipt(receipt_id=identity(row.id, "research", review.reviewer.session_id), candidate=value.candidate,
                                           issuer="taskonaut:assigned-review", evidence_reference=review.evidence_reference,
                                           covered_items=tuple(sorted(coverage)),
                                           outcome="passed" if opinion.outcome == "accepted" else "failed")
                await self.record(db, row.id, "research", review.reviewer.session_id, research.model_dump(mode="json"))
                receipts[research.receipt_id] = research
        policy = AcceptancePolicy(candidate=value.candidate, implementers=value.implementers,
                                  required_checks=checks, advisory_checks=advisory,
                                  research_coverage=terms.acceptance_policy.coverage
                                  if isinstance(terms.acceptance_policy, ResearchAcceptancePolicy) else (),
                                  runtime_requirement=terms.runtime_requirement,
                                  deployment=terms.deployment, operation=terms.operation,
                                  required_deliverables=terms.required_deliverables)
        if value.candidate.phase in {"runtime", "runnable", "operation"} and review.outcome == "accepted" and not pending and all(
            item.state == "success" for item in receipts.values()
            if isinstance(item, CheckReceipt) and item.check in checks
        ):
            from .runtime_verification import receipt

            for runtime_receipt in await receipt(self, db, row, value):
                receipts[runtime_receipt.receipt_id] = runtime_receipt
        return evaluate_acceptance(policy, tuple(receipts), trusted_receipts=receipts), pending


class ProviderChecks(NamedTuple):
    required: tuple[str, ...]
    advisory: tuple[str, ...]
    receipts: list[CheckReceipt]
    pending: bool


def provider_checks(value: Submission, observation: dict[str, Any], reference: str) -> ProviderChecks:
    """Fail-closed current provider policy, independent of model-selected names."""
    subject = value.candidate.subject
    terms = value.scope.goal_contract.terms if value.scope.goal_contract else None
    policy = terms.acceptance_policy if terms else None
    if not isinstance(subject, GitSubject | DeploymentSubject) or not isinstance(policy, GitAcceptancePolicy):
        raise PermissionError("GitLab policy/subject mismatch.")
    sha = subject.sha if isinstance(subject, GitSubject) else subject.source_sha
    if observation.get("complete") is not True or any(observation.get(k) != expected for k, expected in (
        ("project_id", policy.project_id), ("sha", sha), ("ref", policy.ref), ("source", policy.pipeline_source),
    )):
        raise ValueError("Provider observation is incomplete or does not match the owner-selected candidate.")
    pipeline = observation.get("pipeline")
    if not isinstance(pipeline, dict) or type(pipeline.get("id")) is not int:
        raise PermissionError("No applicable exact-SHA pipeline is available.")
    if any(str(pipeline.get(k)) != str(expected) for k, expected in (
        ("project_id", policy.project_id), ("sha", sha), ("ref", policy.ref), ("source", policy.pipeline_source),
    )):
        raise PermissionError("Pipeline identity mismatch.")
    known = {"created", "waiting_for_resource", "preparing", "pending", "running", "success", "failed",
              "canceled", "canceling", "skipped", "manual", "scheduled"}
    in_progress = {"created", "waiting_for_resource", "preparing", "pending", "running", "scheduled", "canceling"}
    states: dict[str, CheckState] = {"success": "success", "canceled": "cancelled", "failed": "failed",
                                   "running": "running", "skipped": "skipped"}
    required: set[str] = set()
    advisory: set[str] = set()
    exempted_release: set[str] = set()
    current_states: dict[str, str] = {}
    receipts = []

    def receipt(name: str, status: Any):
        if not isinstance(status, str) or status not in known:
            raise ValueError("Unknown provider check state.")
        state = states.get(status, "pending")
        receipts.append(CheckReceipt(receipt_id=identity(identity(value.scope.turn_id, value.input_id), "check", identity(reference, name)), candidate=value.candidate,
                                     issuer="taskonaut:gitlab-observer", evidence_reference=reference, check=name, state=state))

    if not isinstance(pipeline.get("status"), str) or pipeline["status"] not in known:
        raise ValueError("Unknown provider pipeline state.")
    seen_ids = set()
    names = set()
    for collection in ("jobs", "trigger_jobs"):
        rows = observation.get(collection)
        if not isinstance(rows, list):
            raise PermissionError("Provider job/trigger-job coverage is unavailable.")
        for item in rows:
            if not isinstance(item, dict) or type(item.get("id")) is not int or (
                collection, item["id"]
            ) in seen_ids or not isinstance(item.get("name"), str) or not item["name"].strip() or (
                type(item.get("allow_failure")) is not bool or not isinstance(item.get("stage"), str)
            ):
                raise ValueError("Malformed or duplicate provider check.")
            seen_ids.add((collection, item["id"]))
            for key, expected in (("project_id", policy.project_id), ("pipeline_id", pipeline["id"]),
                                  ("sha", sha), ("ref", policy.ref), ("source", policy.pipeline_source)):
                if key in item and str(item[key]) != str(expected):
                    raise ValueError("Provider check identity mismatch.")
            name, status = item["name"], item.get("status")
            if not isinstance(status, str) or status not in known:
                raise ValueError("Unknown provider check state.")
            if collection == "trigger_jobs" and "downstream_pipeline" not in item:
                raise ValueError("Trigger-job downstream coverage is unavailable.")
            if collection == "trigger_jobs" and item["downstream_pipeline"] is not None:
                downstream = item["downstream_pipeline"]
                if not isinstance(downstream, dict) or type(downstream.get("id")) is not int or (
                    not isinstance(downstream.get("status"), str) or downstream["status"] not in known
                ):
                    raise ValueError("Downstream pipeline summary is malformed or unavailable.")
                if downstream["status"] != "success":
                    status = downstream["status"]
            if name in names:
                raise ValueError("Provider check names must identify one current check.")
            names.add(name)
            current_states[name] = status
            if (value.candidate.phase == "source" and item["stage"].casefold() == "release"
                and item.get("status") == "manual" and status == "manual" and name not in policy.extra_required_checks
                and (collection != "trigger_jobs" or item["downstream_pipeline"] is None)
                and "started_at" in item and "finished_at" in item
                and item["started_at"] is None and item["finished_at"] is None):
                exempted_release.add(name)
                advisory.add(name)
            elif item["allow_failure"]:
                advisory.add(name)
            else:
                required.add(name)
            receipt(name, status)
    if not set(policy.extra_required_checks) <= names:
        raise ValueError("An owner-required extra check is absent from the current pipeline.")
    required.update(policy.extra_required_checks)
    if not required:
        raise PermissionError("The pipeline has no effective required check.")
    advisory -= required
    # Only required checks decide this candidate. Advisory jobs may still run or
    # may carry a non-success aggregate state; neither can hold or reject
    # complete required evidence. A failed required check is returned as a
    # receipt, so the acceptance decision blocks it; identity, coverage and
    # required-failure evidence stay fail-closed above.
    pending = any(current_states[name] in in_progress for name in required)
    return ProviderChecks(tuple(sorted(required)), tuple(sorted(advisory)), receipts, pending)
