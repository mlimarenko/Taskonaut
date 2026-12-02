"""Settlement of the agreed result: one immutable decision, its gaps and replay."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from sqlalchemy import func, select

from taskonaut.acceptance import (
    AcceptancePolicy,
    Candidate,
    CheckReceipt,
    ResearchReceipt,
    ReviewerIdentity,
    ReviewReceipt,
    acceptance_gap,
    evaluate_acceptance,
)
from taskonaut.acceptance_contracts import (
    GitSubject,
    RequiredDeliverable,
    ResearchSubject,
)
from taskonaut.acceptance_models import AcceptanceDispatch, AcceptanceRecord, AcceptanceSubmission
from taskonaut.acceptance_service import AcceptanceSummary, ReviewOpinion, Submission, identity, settlement_summary
from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goal_models import Goal, GoalTurn
from taskonaut.models import Base, Session, Turn, User
from taskonaut.security import Security
from taskonaut.settings import Settings

SHA = "a" * 40


def reviewer() -> ReviewerIdentity:
    return ReviewerIdentity(principal_id="agent:reviewer", session_id="reviewer")


def implementer() -> ReviewerIdentity:
    return ReviewerIdentity(principal_id="agent:implementer", session_id="implementer")


def review(candidate: Candidate, outcome: str = "accepted") -> ReviewReceipt:
    return ReviewReceipt(receipt_id="review", candidate=candidate, issuer="taskonaut:assigned-review",
                         evidence_reference="review-evidence", reviewer=reviewer(), outcome=outcome)


def check(candidate: Candidate, name: str = "test", state: str = "success") -> CheckReceipt:
    return CheckReceipt(receipt_id=f"check-{name}", candidate=candidate, issuer="taskonaut:gitlab-observer",
                        evidence_reference="provider", check=name, state=state)


def source_candidate() -> Candidate:
    return Candidate.model_validate({
        "session_id": "session", "generation": 1, "phase": "source",
        "subject": {"kind": "git", "origin": "gitlab", "project_id": "1", "sha": SHA},
    })


def terms(**overrides) -> EngineeringGoalTerms:
    value = {
        "version": 1, "allowed_targets": ["grant:git"], "allowed_effects": ["read"], "deadline": None,
        "acceptance_phase": "source",
        "acceptance_policy": {"kind": "git", "grant_id": "git", "project_id": "1",
                              "ref": "main", "pipeline_source": "push"},
    }
    value.update(overrides)
    return EngineeringGoalTerms.model_validate(value)


class DeliverableContractTests(unittest.TestCase):
    def test_a_missing_required_deliverable_blocks_the_source_candidate(self):
        candidate = source_candidate()
        policy = AcceptancePolicy(
            candidate=candidate, implementers=(implementer(),), required_checks=("test",),
            required_deliverables=(RequiredDeliverable(kind="source_commit"), RequiredDeliverable(kind="report")),
        )
        receipts = {"review": review(candidate), "check-test": check(candidate)}
        decision = evaluate_acceptance(policy, tuple(receipts), trusted_receipts=receipts)

        self.assertEqual(decision.outcome, "blocked")
        self.assertFalse(decision.accepted)
        gap = next(item for item in decision.gaps if item.code == "deliverable_missing:report")
        self.assertEqual(gap.category, "deliverable_missing")
        self.assertTrue(gap.next_action.strip())

        authored = terms(required_deliverables=[{"kind": "source_commit"}, {"kind": "report"}])
        self.assertEqual([item.code for item in authored.required_deliverables], ["source_commit", "report"])

    def test_canonical_phase_deliverables_cannot_be_removed_or_widened(self):
        self.assertEqual([item.code for item in terms().required_deliverables], ["source_commit"])
        self.assertEqual(
            [item.code for item in terms(acceptance_phase="research", acceptance_policy={
                "kind": "research", "coverage": ["sources"]}).required_deliverables],
            ["report"],
        )
        self.assertEqual(
            [item.code for item in terms(acceptance_phase="runtime", runtime_requirement={
                "target": "taskonaut:self", "artifact_id": "sha256:" + "b" * 64, "source_sha": SHA}).required_deliverables],
            ["source_commit", "artifact", "target_observation"],
        )
        with self.assertRaisesRegex(ValueError, "cannot be removed"):
            terms(required_deliverables=[{"kind": "report"}, {"kind": "artifact"}])
        with self.assertRaisesRegex(ValueError, "not permissible"):
            terms(required_deliverables=[{"kind": "source_commit"}, {"kind": "artifact"}])
        with self.assertRaisesRegex(ValueError, "unique"):
            terms(required_deliverables=[{"kind": "source_commit"}, {"kind": "report", "code": "source_commit"}])

    def test_advisory_findings_keep_the_candidate_accepted(self):
        candidate = source_candidate()
        policy = AcceptancePolicy(
            candidate=candidate, implementers=(implementer(),), required_checks=("test",),
            advisory_checks=("lint",), required_deliverables=(RequiredDeliverable(kind="source_commit"),),
        )
        receipts = {"review": review(candidate), "check-test": check(candidate),
                    "check-lint": check(candidate, name="lint", state="failed")}
        decision = evaluate_acceptance(policy, tuple(receipts), trusted_receipts=receipts)

        self.assertEqual(decision.outcome, "accepted", decision.gaps)
        self.assertEqual(decision.gaps, ())
        self.assertEqual(decision.advisories, ("check_not_successful:lint:failed",))
        summary = settlement_summary(submission_id="s" * 64, candidate=candidate, decision=decision,
                                    pending=False, recorded=True)
        self.assertEqual(summary.outcome, "accepted")
        self.assertEqual(summary.advisories, decision.advisories)
        self.assertIsNone(summary.next_action)

    def test_research_delivers_a_report_and_a_source_candidate_is_never_target_delivery(self):
        subject = ResearchSubject(report_object="report-object", evidence_objects=("evidence-object",))
        candidate = Candidate.model_validate({
            "session_id": "session", "generation": 1, "phase": "research",
            "subject": subject.model_dump(mode="json"),
        })
        policy = AcceptancePolicy(
            candidate=candidate, implementers=(implementer(),), research_coverage=("sources", "findings"),
            required_deliverables=(RequiredDeliverable(kind="report"),),
        )
        research = ResearchReceipt(receipt_id="research", candidate=candidate, issuer="taskonaut:assigned-review",
                                   evidence_reference="review-evidence", covered_items=("sources", "findings"),
                                   outcome="passed")
        receipts = {"review": review(candidate), "research": research}
        decision = evaluate_acceptance(policy, tuple(receipts), trusted_receipts=receipts)
        self.assertEqual(decision.outcome, "accepted", decision.gaps)
        self.assertEqual(decision.gaps, ())

        source = source_candidate()
        delivery = AcceptancePolicy(
            candidate=source, implementers=(implementer(),), required_checks=("test",),
            required_deliverables=(RequiredDeliverable(kind="source_commit"),
                                   RequiredDeliverable(kind="target_observation")),
        )
        observed = {"review": review(source), "check-test": check(source)}
        refused = evaluate_acceptance(delivery, tuple(observed), trusted_receipts=observed)
        self.assertEqual(refused.outcome, "blocked")
        self.assertEqual({item.code for item in refused.gaps}, {"deliverable_missing:target_observation"})
        self.assertEqual(next(item for item in refused.gaps if item.code.startswith("deliverable"))
                         .category, "deliverable_missing")

    def test_a_historical_summary_without_a_decision_is_unsettled(self):
        candidate = source_candidate()
        historical = AcceptanceSummary.model_validate({
            "submission_id": "s" * 64, "candidate": candidate.model_dump(mode="json"),
            "pending": True, "advisories": [], "receipt_references": [],
        })
        self.assertIsNone(historical.outcome)
        self.assertIsNone(historical.next_action)
        self.assertIsNone(historical.decision_id)
        self.assertEqual(historical.gaps, ())
        self.assertFalse(historical.accepted)


class SettlementHarness(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="acceptance-settlement-")
        self.addCleanup(directory.cleanup)
        settings = Settings(_env_file=None, data_dir=Path(directory.name), product_mode="standalone")
        self.database = Database(settings, Security(Fernet.generate_key()))
        self.addAsyncCleanup(self.database.engine.dispose)
        self.service = self.database.acceptance
        async with self.database.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        # Admission of a candidate is owned by the acceptance check tests; this
        # harness settles an already admitted submission and keeps its boundary
        # stubbed so a settlement regression is not hidden by admission behavior.
        async def admitted(db, row, value, **_kwargs):
            return await db.get(Goal, row.session_id)

        patch.object(self.service, "check", new=admitted).start()
        patch.object(self.database.goals, "saved_actor",
                     new=AsyncMock(return_value=SimpleNamespace(id="owner"))).start()
        patch.object(self.database.goals, "lock", new=AsyncMock()).start()
        self.addCleanup(patch.stopall)

    async def seed(self, *, deliverables=(), phase="source"):
        authored = terms(acceptance_phase=phase,
                         **({"required_deliverables": [{"kind": kind} for kind in deliverables]}
                            if deliverables else {}))
        scope = RunScope(session_id="session", turn_id="turn", actor_id="owner", model="test")
        scope.goal_contract = GoalContractSnapshot(generation=1, session_id="session", objective="ship",
                                                  terms=authored)
        subject = GitSubject(origin="gitlab", project_id="1", sha=SHA)
        self.candidate = Candidate(session_id="session", generation=1, phase=phase, subject=subject)
        value = Submission(candidate=self.candidate, scope=scope, input_id="input", run_id="run",
                           call_id="call", report_object="report", evidence_objects=(),
                           owner_direction_object="direction", implementers=(implementer(),))
        submission_id = identity("turn", "input")
        envelope = await self.service.objects.put(value.model_dump_json().encode())
        summary = settlement_summary(submission_id=submission_id, candidate=self.candidate,
                                     decision=evaluate_acceptance(
                                         AcceptancePolicy(candidate=self.candidate, implementers=(implementer(),),
                                                          required_checks=("test",)),
                                         (), trusted_receipts={}),
                                     pending=True)
        async with self.database.sessions.begin() as db:
            db.add(User(id="owner", username="owner", display_name="Owner", password="unused",
                        auth_version=1, enabled=True, role="admin"))
            await db.flush()
            db.add_all([
                Session(id="session", owner_id="owner", model="test", visibility="private"),
                Session(id="reviewer", owner_id="owner", model="test", visibility="private"),
            ])
            await db.flush()
            db.add_all([
                Turn(id="turn", session_id="session", actor_id="owner", model="test", request_key="turn",
                     request_fingerprint="turn", prompt="ship", workflow_id="turn", status="completed",
                     result_accepted=True, result_fingerprint="origin-fingerprint"),
                Turn(id="review-turn", session_id="reviewer", actor_id="owner", model="test",
                     request_key="review-turn", request_fingerprint="review-turn", prompt="review",
                     workflow_id="review-turn", status="completed", result_accepted=True,
                     result_fingerprint="review-fingerprint"),
            ])
            await db.flush()
            db.add(Goal(session_id="session", owner_id="owner", auth_version=1, source_turn_id="turn",
                        objective=self.database.security.seal("ship"), model="test", grants_key="grants",
                        status="active", generation=1, blocker="",
                        acceptance_summary=self.database.security.seal(summary.model_dump_json())))
            db.add(GoalTurn(turn_id="turn", session_id="session", generation=1, decision="complete",
                            evidence=self.database.security.seal("candidate")))
            await db.flush()
            db.add(AcceptanceSubmission(id=submission_id, session_id="session", turn_id="turn",
                                        input_id="input", generation=1, object_id=envelope))
            await db.flush()
            db.add(AcceptanceDispatch(submission_id=submission_id, reviewer_session_id="reviewer",
                                      reviewer_turn_id="review-turn", state="reviewing"))
        return submission_id

    @staticmethod
    def observation(state="success", pipeline="success"):
        return {"observation": {
            "complete": True, "project_id": "1", "sha": SHA, "ref": "main", "source": "push",
            "pipeline": {"id": 1, "project_id": "1", "sha": SHA, "ref": "main", "source": "push",
                         "status": pipeline},
            "trigger_jobs": [],
            "jobs": [{"id": 1, "name": "test", "allow_failure": False, "stage": "test", "status": state}],
        }}

    async def settle(self, submission_id, observation, *, outcome="accepted"):
        return await self.database.goals.settle_acceptance(
            submission_id,
            review(self.candidate, outcome="accepted" if outcome == "accepted" else "changes_requested"),
            "review-fingerprint", ReviewOpinion(outcome=outcome, reason="independent review"), observation,
        )

    async def summary(self, submission_id):
        async with self.database.sessions() as db:
            return await self.service.final(db, submission_id)


class SettlementTests(SettlementHarness, unittest.IsolatedAsyncioTestCase):
    async def test_a_non_accepted_settlement_leaves_the_goal_open_with_gaps(self):
        submission_id = await self.seed(deliverables=("source_commit", "report"))
        self.assertTrue(await self.settle(submission_id, self.observation()))

        recorded = await self.summary(submission_id)
        assert recorded is not None
        self.assertEqual(recorded.outcome, "blocked")
        self.assertEqual([gap.code for gap in recorded.gaps], ["deliverable_missing:report"])
        self.assertTrue(recorded.next_action and recorded.next_action.strip())
        self.assertIsNotNone(recorded.decision_id)
        self.assertIsNotNone(recorded.settled_at)

        async with self.database.sessions() as db:
            goal = await db.get(Goal, "session")
            self.assertNotEqual(goal.status, "complete")
            self.assertEqual(goal.status, "blocked")
            self.assertEqual(goal.blocked_count, 1)
            self.assertEqual((await db.get(AcceptanceDispatch, submission_id)).state, "blocked")
            self.assertEqual(self.database.security.unseal(goal.reason).decode(), "deliverable_missing:report")
            view = self.database.goals.view(goal)
            assert view is not None
            self.assertEqual(view["acceptance"]["outcome"], "blocked")
            self.assertEqual([gap["code"] for gap in view["acceptance"]["gaps"]],
                             ["deliverable_missing:report"])
            self.assertEqual(view["acceptance"]["next_action"], recorded.next_action)

    async def test_replay_after_a_lost_acknowledgement_keeps_one_decision(self):
        submission_id = await self.seed()
        self.assertTrue(await self.settle(submission_id, self.observation()))
        recorded = await self.service.settlement(submission_id)
        self.assertEqual(recorded.outcome, "accepted")
        self.assertEqual(recorded.decision_id, identity(submission_id, "decision", "final"))

        # The acknowledgement is lost, and the retry carries contrary evidence.
        with (
            patch.object(self.service, "decision",
                         new=AsyncMock(side_effect=AssertionError("the settlement was re-evaluated"))),
            patch.object(self.service, "observe",
                         new=AsyncMock(side_effect=AssertionError("a provider was observed again"))),
        ):
            self.assertTrue(await self.settle(submission_id, self.observation(state="failed", pipeline="failed"),
                                             outcome="changes_requested"))
            self.assertTrue(await self.service.advance(submission_id))

        replayed = await self.service.settlement(submission_id)
        self.assertEqual((replayed.decision_id, replayed.outcome), (recorded.decision_id, "accepted"))
        self.assertEqual(replayed.settled_at, recorded.settled_at)
        async with self.database.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(AcceptanceRecord).where(
                AcceptanceRecord.kind == "decision",
            )), 1)
            self.assertIsNotNone(await db.get(AcceptanceRecord, identity(submission_id, "decision", "final")))
            goal = await db.get(Goal, "session")
            self.assertEqual((goal.status, goal.blocked_count), ("complete", 0))
            self.assertEqual((await db.get(AcceptanceDispatch, submission_id)).state, "accepted")
