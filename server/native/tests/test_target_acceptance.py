"""Target acceptance: exact deployment/operation identity and execution evidence."""

import hashlib
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from cryptography.fernet import Fernet
from pydantic import ValidationError
from sqlalchemy import select

from taskonaut.acceptance import (
    Candidate,
    DeploymentReceipt,
    ExecutionReceipt,
    OperationReceipt,
    ReviewerIdentity,
    ReviewReceipt,
    evaluate_acceptance,
)
from taskonaut.acceptance_contracts import (
    DeliveryAcceptancePolicy,
    DeploymentSubject,
    OperationSubject,
    RequiredDeliverable,
    ResearchSubject,
)
from taskonaut.acceptance_models import AcceptanceDispatch, AcceptanceRecord, AcceptanceSubmission
from taskonaut.acceptance_service import AcceptanceService, ReviewOpinion, Submission, identity
from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goal_models import Goal
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import Base, Session, Turn, User
from taskonaut.runtime_verification_contracts import SelfRuntimeBinding
from taskonaut.security import Security
from taskonaut.settings import Settings

SHA = "a" * 40
MANIFEST = "b" * 64
INTENT = "c" * 64
STATE = "d" * 64


def reviewer() -> ReviewerIdentity:
    return ReviewerIdentity(principal_id="agent:reviewer", session_id="reviewer")


def opinion() -> ReviewOpinion:
    return ReviewOpinion(outcome="accepted", reason="independent target review")


def provider_observation() -> dict:
    pipeline = {"id": 1, "project_id": "1", "sha": SHA, "ref": "main", "source": "push", "status": "success"}
    return {"started_at": "2026-01-01T00:00:00Z", "finished_at": "2026-01-01T00:00:01Z", "observation": {
        "complete": True, "project_id": "1", "sha": SHA, "ref": "main", "source": "push", "pipeline": pipeline,
        "trigger_jobs": [], "jobs": [{"id": 1, "name": "test", "allow_failure": False, "stage": "test",
                                      "status": "success"}],
    }}


class TargetHarness(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="target-acceptance-")
        self.addCleanup(directory.cleanup)
        evidence_directory = tempfile.TemporaryDirectory(prefix="target-evidence-", dir="/tmp")
        self.addCleanup(evidence_directory.cleanup)
        self.evidence_directory = Path(evidence_directory.name)
        self.content = b"immutable deployment artifact"
        probe = b"probe"
        self.binding = SelfRuntimeBinding(
            target="taskonaut:self", scenario="artifact_materialization_sha256_v1",
            installation_id="installation", cluster="cluster", namespace="taskonaut", origin="operator.internal",
            project_id="1", source_sha=SHA, artifact_id="sha256:" + "e" * 64,
            operator_principal_id="agent:operator", probe_owner_id="owner", probe_artifact_id=str(uuid4()),
            expected_bytes=len(probe), expected_sha256=hashlib.sha256(probe).hexdigest(),
        )
        settings = Settings(_env_file=None, data_dir=Path(directory.name), product_mode="standalone",
                            default_model="openai/gpt-6-astra",
                            model_routes=[InferenceRoute(
                                alias="openai/gpt-6-astra", model="openai/gpt-6-astra", transport="litellm",
                            )],
                            self_runtime_binding=self.binding)
        settings.provision_models(("openai/gpt-6-astra",))
        self.database = Database(settings, Security(Fernet.generate_key()))
        self.addAsyncCleanup(self.database.engine.dispose)
        self.service = AcceptanceService(self.database)
        async with self.database.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.artifact_digest = await self.service.objects.put(self.content)
        async with self.database.sessions.begin() as db:
            db.add(User(id="owner", username="owner", display_name="Owner", password="unused", auth_version=1))
            await db.flush()
            db.add_all([Session(id="session", owner_id="owner", model="openai/gpt-6-astra", visibility="private"),
                        Session(id="reviewer", owner_id="owner", model="openai/gpt-6-astra", visibility="private", status="waiting")])
            await db.flush()
            db.add_all([Turn(id="turn", session_id="session", actor_id="owner", model="openai/gpt-6-astra", status="completed",
                             request_key="request", request_fingerprint="request", prompt="deploy", workflow_id="turn",
                             result_accepted=True, result_fingerprint="origin"),
                        Turn(id="review-turn", session_id="reviewer", actor_id="owner", model="openai/gpt-6-astra", status="waiting",
                             request_key="review", request_fingerprint="review", prompt="review", workflow_id="review")])
            await db.flush()
            db.add(Goal(session_id="session", owner_id="owner", auth_version=1, source_turn_id="turn",
                        objective="deploy", model="openai/gpt-6-astra",
                        grants_key=RunScope("session", "turn", "owner", "openai/gpt-6-astra").grants_key))
        async def check(db, row, value):
            return await db.get(Goal, row.session_id)

        self.check_patch = patch.object(self.service, "check", new=check)
        self.check_patch.start()
        self.addCleanup(self.check_patch.stop)
        self.addCleanup(patch.stopall)

    def terms(self, **overrides) -> EngineeringGoalTerms:
        value = {
            "version": 1, "allowed_targets": [], "allowed_effects": [], "deadline": None,
            "acceptance_phase": "runtime",
            "acceptance_policy": {"kind": "git", "grant_id": "grant", "project_id": "1", "ref": "main",
                                  "pipeline_source": "push"},
            "deployment": {"kind": "deployment", "target": "staging", "source_sha": SHA,
                           "manifest_digest": MANIFEST, "artifact_digest": self.artifact_digest,
                           "minimum_generation": 3, "recovery_outcome": "rollback_ready"},
        }
        value.update(overrides)
        return EngineeringGoalTerms.model_validate(value)

    async def seed(self, terms: EngineeringGoalTerms, subject, *, deliverables=()) -> str:
        scope = RunScope(session_id="session", turn_id="turn", actor_id="owner", model="openai/gpt-6-astra")
        scope.goal_contract = GoalContractSnapshot(generation=1, session_id="session", objective="ship", terms=terms)
        candidate = Candidate(session_id="session", generation=1, phase=terms.acceptance_phase, subject=subject)
        self.candidate = candidate
        self.scope = scope
        value = Submission(candidate=candidate, scope=scope, input_id="input", run_id="run", call_id="call",
                           report_object="report", evidence_objects=(), owner_direction_object="direction",
                           implementers=(ReviewerIdentity(principal_id="agent:session", session_id="session"),))
        submission_id = uuid4().hex
        envelope = await self.service.objects.put(value.model_dump_json().encode())
        async with self.database.sessions.begin() as db:
            db.add(AcceptanceSubmission(id=submission_id, session_id="session", turn_id="turn", input_id="input",
                                        generation=1, object_id=envelope))
            await db.flush()
            db.add(AcceptanceDispatch(submission_id=submission_id, reviewer_session_id="reviewer",
                                      reviewer_turn_id="review-turn", state="pending"))
        self.value = value
        return submission_id

    def evidence(self, observation: dict) -> tuple[Path, str]:
        data = json.dumps(observation).encode()
        path = self.evidence_directory / f"{uuid4().hex}.json"
        path.write_bytes(data)
        path.chmod(0o600)
        return path, hashlib.sha256(data).hexdigest()

    async def verify(self, observation: dict) -> dict:
        return await self.service.verify_runtime_operator(*self.evidence(observation))

    async def read_material(self) -> str:
        scope = RunScope(session_id="reviewer", turn_id="review-turn", actor_id="owner", model="openai/gpt-6-astra")
        with patch.object(self.database, "authorize_scope", new=AsyncMock()):
            return await self.service.runtime_material(scope)

    async def settle(self, submission_id: str, observation) -> tuple:
        review = ReviewReceipt(receipt_id="review", candidate=self.candidate, issuer="taskonaut:assigned-review",
                               evidence_reference="review-evidence", reviewer=reviewer(), outcome="accepted")
        async with self.database.sessions.begin() as db:
            row, value = await self.service.load(db, submission_id)
            return await self.service.decision(db, row, value, review, "fingerprint", opinion(), observation)

    def deployment_observation(self, submission_id: str, **overrides) -> dict:
        value = {
            "kind": "deployment", "observation_id": "observation", "submission_id": submission_id,
            "candidate": self.candidate.model_dump(mode="json"), "input_id": "input",
            "reviewer": {"principal_id": "agent:reviewer", "session_id": "reviewer"},
            "reviewer_turn_id": "review-turn", "owner_id": "owner", "owner_auth_version": 1,
            "observer": {"principal_id": "agent:operator", "session_id": "operator-session"},
            "collected_at": datetime.now(UTC).isoformat(), "target": "staging", "source_sha": SHA,
            "manifest_digest": MANIFEST, "artifact_digest": self.artifact_digest, "generation": 4,
            "data_preserved": True, "recovery": "rollback_ready",
            "behavior": [{"check": "http://staging/health", "satisfied": True}],
            "entrypoints": ["/app/bin/taskonaut-server"],
        }
        value.update(overrides)
        return value

    def operation_observation(self, submission_id: str, **overrides) -> dict:
        value = {
            "kind": "operation", "observation_id": "observation", "submission_id": submission_id,
            "candidate": self.candidate.model_dump(mode="json"), "input_id": "input",
            "reviewer": {"principal_id": "agent:reviewer", "session_id": "reviewer"},
            "reviewer_turn_id": "review-turn", "owner_id": "owner", "owner_auth_version": 1,
            "observer": {"principal_id": "agent:operator", "session_id": "operator-session"},
            "collected_at": datetime.now(UTC).isoformat(), "resource": "db:primary", "intent_digest": INTENT,
            "observed_state_digest": STATE,
            "behavior": [{"check": "replication-lag", "satisfied": True}],
        }
        value.update(overrides)
        return value


class DeliveryPolicyTests(unittest.TestCase):
    def test_an_optional_sonar_project_is_retained_and_omitted_when_absent(self):
        policy = DeliveryAcceptancePolicy(
            grant_id="grant", project_id="77", target_branch="main",
            sonar_project="example:example-app",
        )
        self.assertEqual(policy.sonar_project, "example:example-app")
        self.assertIn("sonar_project", policy.model_dump())
        self.assertNotIn("sonar_project", DeliveryAcceptancePolicy(
            grant_id="grant", project_id="77", target_branch="main",
        ).model_dump())


class DeploymentAcceptanceTests(TargetHarness):
    async def deployment(self, **overrides) -> tuple[str, dict]:
        terms = self.terms(**overrides.pop("terms", {}))
        subject = DeploymentSubject(target="staging", source_sha=SHA, manifest_digest=MANIFEST,
                                    artifact_digest=self.artifact_digest)
        submission_id = await self.seed(terms, subject)
        return submission_id, terms

    async def test_accepted_deployment_binds_exact_artifact_target_and_generation(self):
        submission_id, _terms = await self.deployment()
        result = await self.verify(self.deployment_observation(submission_id))
        self.assertEqual(result["outcome"], "passed")
        await self.read_material()
        decision, pending = await self.settle(submission_id, provider_observation())

        self.assertFalse(pending)
        self.assertTrue(decision.accepted, decision.gaps)
        self.assertEqual(decision.gaps, ())
        async with self.database.sessions() as db:
            record = await db.get(AcceptanceRecord, identity(submission_id, "runtime", "verified"))
            receipt = DeploymentReceipt.model_validate_json(await self.service.objects.get(record.object_id))
            self.assertEqual((receipt.target, receipt.artifact_digest, receipt.generation),
                             ("staging", self.artifact_digest, 4))
            execution_record = await db.get(AcceptanceRecord, identity(submission_id, "runtime", "executed"))
            execution = ExecutionReceipt.model_validate_json(await self.service.objects.get(execution_record.object_id))
            self.assertEqual(execution.entrypoints, ("/app/bin/taskonaut-server",))

    async def test_foreign_artifact_digest_is_refused(self):
        submission_id, _terms = await self.deployment()
        foreign = hashlib.sha256(b"another artifact").hexdigest()
        with self.assertRaisesRegex(PermissionError, "foreign target, source, manifest or artifact"):
            await self.verify(self.deployment_observation(submission_id, artifact_digest=foreign))

    async def test_foreign_manifest_digest_is_refused(self):
        submission_id, _terms = await self.deployment()
        with self.assertRaisesRegex(PermissionError, "foreign target, source, manifest or artifact"):
            await self.verify(self.deployment_observation(submission_id, manifest_digest="e" * 64))

    async def test_stale_generation_below_the_owner_minimum_is_refused(self):
        submission_id, _terms = await self.deployment()
        with self.assertRaisesRegex(PermissionError, "older than the owner minimum"):
            await self.verify(self.deployment_observation(submission_id, generation=2))

    async def test_missing_artifact_is_not_accepted(self):
        missing = "f" * 64
        terms = self.terms(deployment={"kind": "deployment", "target": "staging", "source_sha": SHA,
                                       "manifest_digest": MANIFEST, "artifact_digest": missing,
                                       "minimum_generation": 3, "recovery_outcome": "rollback_ready"})
        submission_id = await self.seed(terms, DeploymentSubject(
            target="staging", source_sha=SHA, manifest_digest=MANIFEST, artifact_digest=missing,
        ))
        result = await self.verify(self.deployment_observation(submission_id, artifact_digest=missing))
        self.assertEqual(result["outcome"], "failed")
        await self.read_material()
        decision, _pending = await self.settle(submission_id, provider_observation())
        self.assertFalse(decision.accepted)
        self.assertIn("deployment_verification_failed", {gap.code for gap in decision.gaps})

    async def test_unmet_target_behavior_is_not_accepted(self):
        submission_id, _terms = await self.deployment()
        result = await self.verify(self.deployment_observation(
            submission_id, behavior=[{"check": "http://staging/health", "satisfied": False}],
        ))
        self.assertEqual(result["outcome"], "failed")
        await self.read_material()
        decision, _pending = await self.settle(submission_id, provider_observation())
        self.assertFalse(decision.accepted)
        self.assertIn("deployment_verification_failed", {gap.code for gap in decision.gaps})

    async def test_data_loss_and_unpinned_recovery_are_refused_at_the_boundary(self):
        submission_id, _terms = await self.deployment()
        with self.assertRaises(ValidationError):
            await self.verify(self.deployment_observation(submission_id, data_preserved=False))
        with self.assertRaisesRegex(PermissionError, "recovery outcome"):
            await self.verify(self.deployment_observation(submission_id, recovery="restore_verified"))

    async def test_runnable_phase_requires_observed_execution(self):
        submission_id, _terms = await self.deployment(
            terms={"acceptance_phase": "runnable", "required_deliverables": [
                {"kind": "source_commit"}, {"kind": "artifact"}, {"kind": "runnable"},
            ]},
        )
        self.assertEqual(self.candidate.phase, "runnable")
        unexecuted = self.deployment_observation(submission_id)
        del unexecuted["entrypoints"]
        self.assertEqual((await self.verify(unexecuted))["outcome"], "passed")
        await self.read_material()
        decision, _pending = await self.settle(submission_id, provider_observation())
        self.assertFalse(decision.accepted)
        self.assertIn("deliverable_missing:runnable", {gap.code for gap in decision.gaps})

    async def test_operator_replay_is_idempotent(self):
        submission_id, _terms = await self.deployment()
        observation = self.deployment_observation(submission_id)
        first = await self.verify(observation)
        replay = await self.verify(observation)
        self.assertFalse(first["duplicate"])
        self.assertTrue(replay["duplicate"])
        self.assertEqual(first["receipt_id"], replay["receipt_id"])
        await self.read_material()
        async with self.database.sessions.begin() as db:
            row, value = await self.service.load(db, submission_id)
            from taskonaut.runtime_verification import receipt

            first_receipts = await receipt(self.service, db, row, value)
            self.assertEqual([item.receipt_id for item in await receipt(self.service, db, row, value)],
                             [item.receipt_id for item in first_receipts])


class OperationAcceptanceTests(TargetHarness):
    async def operation(self) -> str:
        terms = self.terms(acceptance_phase="operation", acceptance_policy=None,
                           deployment=None, operation={"kind": "operation", "resource": "db:primary",
                                                       "intent_digest": INTENT, "observed_state_digest": STATE})
        subject = OperationSubject(resource="db:primary", intent_digest=INTENT, observed_state_digest=STATE)
        return await self.seed(terms, subject)

    async def test_operation_without_git_is_accepted_from_authenticated_identity(self):
        submission_id = await self.operation()
        result = await self.verify(self.operation_observation(submission_id))
        self.assertEqual(result["outcome"], "passed")
        await self.read_material()
        decision, pending = await self.settle(submission_id, None)
        self.assertFalse(pending)
        self.assertTrue(decision.accepted, decision.gaps)
        async with self.database.sessions() as db:
            record = await db.get(AcceptanceRecord, identity(submission_id, "runtime", "verified"))
            receipt = OperationReceipt.model_validate_json(await self.service.objects.get(record.object_id))
            self.assertEqual((receipt.resource, receipt.intent_digest, receipt.observed_state_digest),
                             ("db:primary", INTENT, STATE))

    async def test_foreign_resource_or_intent_is_refused(self):
        submission_id = await self.operation()
        for change in ({"resource": "db:replica"}, {"intent_digest": "e" * 64},
                       {"observed_state_digest": "f" * 64}):
            with self.subTest(change=change), self.assertRaisesRegex(PermissionError, "foreign resource, intent"):
                await self.verify(self.operation_observation(submission_id, **change))

    async def test_unmet_operation_behavior_is_not_accepted(self):
        submission_id = await self.operation()
        result = await self.verify(self.operation_observation(
            submission_id, behavior=[{"check": "replication-lag", "satisfied": False}],
        ))
        self.assertEqual(result["outcome"], "failed")
        await self.read_material()
        decision, _pending = await self.settle(submission_id, None)
        self.assertFalse(decision.accepted)
        self.assertIn("operation_verification_failed", {gap.code for gap in decision.gaps})


class DeliverablePhaseTests(unittest.TestCase):
    def test_research_report_without_commit_is_accepted(self):
        from taskonaut.acceptance import AcceptancePolicy, ResearchReceipt

        candidate = Candidate.model_validate({
            "session_id": "session", "generation": 1, "phase": "research",
            "subject": ResearchSubject(report_object="report", evidence_objects=("evidence",)).model_dump(mode="json"),
        })
        decision = evaluate_acceptance(
            AcceptancePolicy(candidate=candidate, implementers=(ReviewerIdentity(principal_id="agent:implementer", session_id="session"),), research_coverage=("sources",),
                             required_deliverables=(RequiredDeliverable(kind="report"),)),
            ("research",), trusted_receipts={"research": ResearchReceipt(
                receipt_id="research", candidate=candidate, issuer="taskonaut:assigned-review",
                evidence_reference="evidence", covered_items=("sources",), outcome="passed")},
        )
        self.assertTrue(decision.accepted, decision.gaps)

    def test_source_candidate_is_not_target_delivery(self):
        from taskonaut.acceptance import AcceptancePolicy, CheckReceipt

        candidate = Candidate.model_validate({
            "session_id": "session", "generation": 1, "phase": "source",
            "subject": {"kind": "git", "origin": "gitlab", "project_id": "1", "sha": SHA},
        })
        receipts = {
            "review": ReviewReceipt(receipt_id="review", candidate=candidate, issuer="taskonaut:assigned-review",
                                    evidence_reference="review-evidence", reviewer=reviewer(), outcome="accepted"),
            "check-test": CheckReceipt(receipt_id="check-test", candidate=candidate,
                                       issuer="taskonaut:gitlab-observer", evidence_reference="provider",
                                       check="test", state="success"),
        }
        decision = evaluate_acceptance(
            AcceptancePolicy(candidate=candidate, implementers=(ReviewerIdentity(principal_id="agent:implementer", session_id="session"),), required_checks=("test",),
                             required_deliverables=(RequiredDeliverable(kind="source_commit"),
                                                    RequiredDeliverable(kind="target_observation"))),
            tuple(receipts), trusted_receipts=receipts,
        )
        self.assertFalse(decision.accepted)
        self.assertEqual({gap.code for gap in decision.gaps}, {"deliverable_missing:target_observation"})
