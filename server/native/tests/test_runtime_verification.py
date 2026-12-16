"""Runtime evidence is bound to live owners and host-read retained bytes."""

import hashlib
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from cryptography.fernet import Fernet
from pydantic import SecretStr, ValidationError
from pydantic_ai import RunContext
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from sqlalchemy import func, select

from taskonaut.acceptance import Candidate, ReviewerIdentity, ReviewReceipt, RuntimeReceipt
from taskonaut.acceptance_models import AcceptanceDispatch, AcceptanceRecord, AcceptanceSubmission
from taskonaut.acceptance_review import (
    ACCEPTANCE_REVIEW_SELECTION_KIND,
    AcceptanceReviewSelection,
    selection_event_identity,
)
from taskonaut.acceptance_service import (
    AcceptanceService,
    AcceptanceSummary,
    ReviewOpinion,
    Submission,
    identity,
)
from taskonaut.acceptance_tools import AcceptanceCapability
from taskonaut.artifact_materialization import ArtifactMaterialization
from taskonaut.artifacts import SOURCE_CAPTURE_PREFIX
from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.delegation import DelegationService
from taskonaut.delegation_models import DelegatedSession, DelegatedTurn
from taskonaut.deployment_config import InstallationError
from taskonaut.goal_models import Goal, GoalTurn
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import Artifact, Base, Event, Session, Turn, User
from taskonaut.runtime_verification import context, receipt
from taskonaut.runtime_verification_contracts import OperatorRuntimeObservation, SelfRuntimeBinding
from taskonaut.security import Security
from taskonaut.settings import Settings


class RuntimeVerificationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="runtime-verification-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        # Control files need protected ancestors even when CI's TMPDIR is shared.
        evidence_directory = tempfile.TemporaryDirectory(prefix="runtime-evidence-", dir="/tmp")
        self.addCleanup(evidence_directory.cleanup)
        self.evidence_directory = Path(evidence_directory.name)
        self.content = b"host materialized bytes"
        self.artifact_id = str(uuid4())
        self.sha = "a" * 40
        self.image = "sha256:" + "b" * 64
        self.binding = SelfRuntimeBinding(
            target="taskonaut:self", scenario="artifact_materialization_sha256_v1", installation_id="installation",
            cluster="cluster", namespace="namespace", origin="gitlab", project_id="1", source_sha=self.sha,
            artifact_id=self.image, operator_principal_id="operator", probe_owner_id="owner",
            probe_artifact_id=self.artifact_id, expected_bytes=len(self.content),
            expected_sha256=hashlib.sha256(self.content).hexdigest(),
        )
        settings = Settings(
            _env_file=None, data_dir=self.directory, product_mode="standalone",
            self_runtime_binding=self.binding, default_model="test",
            model_routes=[InferenceRoute(alias="test", model="test", transport="litellm")],
        )
        settings.provision_models(("test",))
        self.database = Database(settings, Security(Fernet.generate_key()))
        self.addAsyncCleanup(self.database.engine.dispose)
        self.service = AcceptanceService(self.database)
        runtime = SimpleNamespace(database=self.database, objects=self.service.objects)
        self.database.artifact_materialization = ArtifactMaterialization(runtime)
        async with self.database.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.owner = User(id="owner", username="owner", display_name="Owner", password="unused", auth_version=1)
        self.candidate = Candidate.model_validate({"session_id": "session", "generation": 1, "phase": "runtime",
            "subject": {"kind": "git", "origin": "gitlab", "project_id": "1", "sha": self.sha}})
        scope = RunScope(session_id="session", turn_id="turn", actor_id="owner", model="test")
        from taskonaut.goal_contracts import GoalContractSnapshot

        scope.goal_contract = GoalContractSnapshot.model_validate({"generation": 1, "session_id": "session",
            "objective": "verify", "terms": {"version": 1, "allowed_targets": [], "allowed_effects": [],
                "deadline": None, "acceptance_phase": "runtime", "runtime_requirement": {
                    "target": "taskonaut:self", "artifact_id": self.image, "source_sha": self.sha},
                "acceptance_policy": {"kind": "git", "grant_id": "grant", "project_id": "1",
                                      "ref": "main", "pipeline_source": "push"}}})
        self.value = Submission(candidate=self.candidate, scope=scope, input_id="input", run_id="run", call_id="call",
            report_object="report", evidence_objects=(), implementers=(ReviewerIdentity(
                principal_id="agent:session", session_id="session"),))
        self.submission_id = "c" * 64
        envelope = await self.service.objects.put(self.value.model_dump_json().encode())
        digest = await self.service.objects.put(self.content)
        async with self.database.sessions.begin() as db:
            db.add(self.owner)
            await db.flush()
            db.add_all([Session(id="session", owner_id="owner", model="test", visibility="private"),
                        Session(id="reviewer", owner_id="owner", model="test", visibility="private", status="waiting")])
            await db.flush()
            db.add_all([Turn(id="turn", session_id="session", actor_id="owner", model="test", request_key="request",
                             request_fingerprint="request", prompt="test", workflow_id="turn"),
                        Turn(id="review-turn", session_id="reviewer", actor_id="owner", model="test", status="waiting",
                             request_key="review", request_fingerprint="review", prompt="review", workflow_id="review")])
            await db.flush()
            db.add(Goal(session_id="session", owner_id="owner", auth_version=1, source_turn_id="turn",
                        objective="verify", model="test", grants_key=scope.grants_key))
            db.add(Artifact(id=self.artifact_id, session_id="session", turn_id="turn", name="probe.bin",
                            media_type="application/octet-stream", digest=digest, content_hash="unused", size=len(self.content)))
            await db.flush()
            db.add(AcceptanceSubmission(id=self.submission_id, session_id="session", turn_id="turn", input_id="input",
                                        generation=1, object_id=envelope))
            await db.flush()
            db.add(AcceptanceDispatch(submission_id=self.submission_id, reviewer_session_id="reviewer",
                                      reviewer_turn_id="review-turn", state="pending"))
        roles = [{"role": role, "pid": i + 1, "backend_start": f"start-{i}", "source_policy": "d" * 64,
                  "role_policy": "e" * 64} for i, role in enumerate(("api", "coordinator", "broker", "worker"))]
        self.installation = {"installation_id": "installation", "revision": self.sha, "generation": 1,
                             "source_policy": "d" * 64, "roles": roles}
        self.observation = {"kind": "self", "observation_id": "observation", "submission_id": self.submission_id,
            "candidate": self.candidate.model_dump(mode="json"), "input_id": "input",
            "reviewer": {"principal_id": "agent:reviewer", "session_id": "reviewer"},
            "reviewer_turn_id": "review-turn", "owner_id": "owner", "owner_auth_version": 1,
            "observer": {"principal_id": "operator", "session_id": "operator-session"},
            "collected_at": datetime.now(UTC).isoformat(), "target": "taskonaut:self",
            "scenario": "artifact_materialization_sha256_v1", "cluster": "cluster", "namespace": "namespace",
            "release_source_sha": self.sha, "release_artifact_id": self.image, "installation": self.installation,
            "roles": [{"native_owner": role, "pod_uid": f"pod-{i}", "controller_uid": f"controller-{i}",
                       "container_id": f"container-{i}", "image_id": self.image, "ready": True,
                       "terminating": False} for i, role in enumerate(roles)]}
        # Product admission is a separate boundary; all evidence, storage, dispatch,
        # materialization and reviewer checks below use their real implementations.
        async def check(db, row, value):
            return await db.get(Goal, row.session_id)
        self.check_patch = patch.object(self.service, "check", new=check)
        self.check_patch.start()
        self.addCleanup(self.check_patch.stop)
        self.live_patch = patch("taskonaut.runtime_operator.current_installation", new=AsyncMock(return_value=self.installation))
        self.live_patch.start()
        self.addCleanup(self.live_patch.stop)

    def evidence(self, observation=None):
        data = json.dumps(observation or self.observation).encode()
        path = self.evidence_directory / "evidence.json"
        path.write_bytes(data)
        path.chmod(0o600)
        return path, hashlib.sha256(data).hexdigest()

    async def verify(self, observation=None):
        return await self.service.verify_runtime_operator(*self.evidence(observation))

    async def read_material(self, scope=None):
        scope = scope or RunScope(session_id="reviewer", turn_id="review-turn", actor_id="owner", model="test")
        with patch.object(self.database, "authorize_scope", new=AsyncMock()):
            return await self.service.runtime_material(scope)

    async def decide(self, state="success", pipeline="success"):
        review = ReviewReceipt(receipt_id="review", candidate=self.candidate, issuer="reviewer",
            evidence_reference="review-evidence", reviewer=ReviewerIdentity(
                principal_id="agent:reviewer", session_id="reviewer"), outcome="accepted")
        observation = {"observation": {"complete": True, "project_id": "1", "sha": self.sha,
            "ref": "main", "source": "push", "pipeline": {"id": 1, "project_id": "1", "sha": self.sha,
                "ref": "main", "source": "push", "status": pipeline}, "trigger_jobs": [],
            "jobs": [{"id": 1, "name": "test", "allow_failure": False, "stage": "test", "status": state}]}}
        async with self.database.sessions.begin() as db:
            row, value = await self.service.load(db, self.submission_id)
            return await self.service.decision(db, row, value, review, "fingerprint",
                ReviewOpinion(outcome="accepted", reason="independent review"), observation)

    async def test_pass_duplicate_and_reviewer_read(self):
        result = await self.verify()
        self.assertEqual(result["outcome"], "passed")
        self.assertTrue((await self.verify())["duplicate"])
        async with self.database.sessions.begin() as db:
            record = await db.get(AcceptanceRecord, result["receipt_id"])
            payload = json.loads(await self.service.objects.get(record.object_id))
            self.assertEqual(payload["probe"]["sha256"], hashlib.sha256(self.content).hexdigest())
            self.assertEqual(payload["probe"]["size"], len(self.content))
            self.assertEqual((await db.get(Turn, "review-turn")).status, "queued")
            row, value = await self.service.load(db, self.submission_id)
            with self.assertRaises(PermissionError):
                await receipt(self.service, db, row, value)
        scope = RunScope("reviewer", "review-turn", "owner", "test",
                         goal_contract=self.value.scope.goal_contract, acceptance_review_id=self.submission_id)
        ctx = RunContext(deps=scope, model=TestModel(), usage=RunUsage())
        capability = AcceptanceCapability(self.service)
        tools = await capability.get_toolset().get_tools(ctx)
        visible = await capability.prepare_tools(ctx, [tool.tool_def for tool in tools.values()])
        self.assertIn("read_acceptance_runtime_verification", {tool.name for tool in visible})
        await self.read_material(scope)
        async with self.database.sessions.begin() as db:
            row, value = await self.service.load(db, self.submission_id)
            self.assertEqual((await receipt(self.service, db, row, value))[0].outcome, "passed")
        changed = {**self.observation, "observation_id": "other"}
        with self.assertRaises(PermissionError):
            await self.verify(changed)

    async def test_observation_expiring_during_installation_snapshot_is_refused(self):
        collected = datetime.now(UTC)
        clock = [collected + timedelta(seconds=59)]
        observation = OperatorRuntimeObservation.model_validate({
            **self.observation, "collected_at": collected.isoformat(),
        })

        async def slow_installation(*args, **kwargs):
            clock[0] += timedelta(seconds=2)
            return self.installation

        with (patch("taskonaut.runtime_verification.datetime", wraps=datetime) as mocked_datetime,
              patch("taskonaut.runtime_operator.current_installation", new=slow_installation)):
            mocked_datetime.now.side_effect = lambda _tz: clock[0]
            async with self.database.sessions.begin() as db:
                with self.assertRaisesRegex(PermissionError, "not fresh"):
                    await context(self.service, db, observation)

    async def test_installation_snapshot_uses_caller_transaction(self):
        observation = OperatorRuntimeObservation.model_validate(self.observation)
        with patch("taskonaut.runtime_operator.current_installation", new=AsyncMock(return_value=self.installation)) as live:
            async with self.database.sessions.begin() as db:
                await context(self.service, db, observation)
                live.assert_awaited_once_with(self.database.artifact_materialization.runtime, observation.installation.roles, db=db, final=False)

    async def test_retained_owner_set_is_reused_and_labeled(self):
        from taskonaut.acceptance_evidence import public_record

        with patch("taskonaut.runtime_operator.current_installation", new=AsyncMock(return_value=self.installation)) as live:
            result = await self.verify()
            await self.read_material()
            expected = OperatorRuntimeObservation.model_validate(self.observation).installation.roles
            self.assertGreaterEqual(live.await_count, 5)
            self.assertTrue(all(call.args[1] == expected for call in live.await_args_list))
            async with self.database.sessions.begin() as db:
                record = await db.get(AcceptanceRecord, result["receipt_id"])
                data = json.loads(await self.service.objects.get(record.object_id))
                self.assertIn("operator_attested_main_session", public_record("operator_runtime", data)["basis"])

    async def test_changed_owner_after_artifact_io_is_refused(self):
        current = dict(self.installation)
        async def materialize(*args, **kwargs):
            current["generation"] += 1
            return SimpleNamespace(content=self.content)
        with (patch("taskonaut.runtime_operator.current_installation", new=AsyncMock(side_effect=lambda *a, **k: current)),
              patch.object(self.database.artifact_materialization, "materialize", new=materialize),
              self.assertRaises(PermissionError)):
            await self.verify()

    async def test_bad_material_fails_closed(self):
        self.database.settings.self_runtime_binding = self.binding.model_copy(update={"expected_sha256": "f" * 64})
        result = await self.verify()
        self.assertEqual(result["outcome"], "failed")
        await self.read_material()
        decision, _ = await self.decide()
        self.assertFalse(decision.accepted)

    async def test_foreign_stale_or_unobserved_identity_refused(self):
        cases = [
            {"cluster": "other"}, {"namespace": "other"}, {"input_id": "other"},
            {"owner_auth_version": 2}, {"reviewer_turn_id": "other"},
            {"observer": {"principal_id": "agent:session", "session_id": "session"}},
            {"collected_at": (datetime.now(UTC) - timedelta(minutes=2)).isoformat()},
            {"roles": [{**role, "image_id": "image:latest"} for role in self.observation["roles"]]},
            {"installation": {**self.installation, "generation": 2}},
            {"release_source_sha": "f" * 40}, {"release_artifact_id": "sha256:" + "f" * 64},
            {"reviewer": {"principal_id": "agent:other", "session_id": "other"}},
            {"owner_id": "other"},
            {"roles": [{**role, "native_owner": {**role["native_owner"], "pid": 99}}
                       for role in self.observation["roles"]]},
        ]
        for change in cases:
            with self.subTest(change=change), self.assertRaises(PermissionError):
                await self.verify({**self.observation, **change})

    async def test_capture_and_unavailable_are_failed(self):
        async with self.database.sessions.begin() as db:
            (await db.get(Artifact, self.artifact_id)).name = SOURCE_CAPTURE_PREFIX + "capture"
        self.assertEqual((await self.verify())["outcome"], "failed")

    async def test_missing_object_is_failed(self):
        async with self.database.sessions.begin() as db:
            artifact = await db.get(Artifact, self.artifact_id)
            path = self.service.objects.directory / artifact.digest[:2] / artifact.digest
        path.unlink()
        self.assertEqual((await self.verify())["outcome"], "failed")

    async def test_corrupt_object_is_failed(self):
        async with self.database.sessions.begin() as db:
            artifact = await db.get(Artifact, self.artifact_id)
            path = self.service.objects.directory / artifact.digest[:2] / artifact.digest
        path.write_bytes(b"corrupt")
        self.assertEqual((await self.verify())["outcome"], "failed")

    async def test_decision_requires_read_then_accepts_host_receipt(self):
        await self.verify()
        with self.assertRaises(PermissionError):
            await self.decide()
        with self.assertRaises(PermissionError):
            await self.read_material(RunScope(session_id="session", turn_id="turn", actor_id="owner", model="test"))
        await self.read_material()
        decision, pending = await self.decide()
        self.assertTrue(decision.accepted, decision.gaps)
        self.assertFalse(pending)

    async def test_required_red_blocks_real_decision(self):
        await self.verify()
        await self.read_material()
        decision, pending = await self.decide(state="failed")
        self.assertFalse(decision.accepted)
        self.assertFalse(pending)
        self.assertTrue(any("test" in gap.code for gap in decision.gaps), decision.gaps)
        async with self.database.sessions() as db:
            self.assertIsNone(await db.get(AcceptanceRecord, identity(self.submission_id, "runtime", "verified")))

    async def test_pending_ci_blocks_real_decision(self):
        await self.verify()
        await self.read_material()
        decision, pending = await self.decide(state="running", pipeline="running")
        self.assertFalse(decision.accepted)
        self.assertTrue(pending)
        self.assertIn("check_pending:test", {gap.code for gap in decision.gaps})
        async with self.database.sessions() as db:
            self.assertIsNone(await db.get(AcceptanceRecord, identity(self.submission_id, "runtime", "verified")))

    async def test_missing_summary_refuses_reviewer_without_orphans(self):
        self.database.acceptance = self.service
        async with self.database.sessions.begin() as db:
            dispatch = await db.get(AcceptanceDispatch, self.submission_id)
            dispatch.reviewer_session_id = dispatch.reviewer_turn_id = None
            (await db.get(Goal, "session")).acceptance_summary = None

        async def submit(actor, session_id, message, *, db, **kwargs):
            turn = Turn(id="assigned-turn", session_id=session_id, actor_id=actor.id, model="test",
                        request_key=message.request_key, request_fingerprint="assigned", prompt=message.prompt,
                        workflow_id="assigned-turn", status="queued")
            db.add(turn)
            await db.flush()
            return turn

        with (patch.object(self.service, "owner_direction", new=AsyncMock(return_value="owner direction")),
              patch.object(self.database, "submit", new=submit), self.assertRaises(PermissionError)):
            await DelegationService(self.database).start_acceptance_review(self.submission_id)
        async with self.database.sessions() as db:
            dispatch = await db.get(AcceptanceDispatch, self.submission_id)
            self.assertIsNone(dispatch.reviewer_session_id)
            self.assertIsNone(dispatch.reviewer_turn_id)
            self.assertEqual(dispatch.state, "pending")
            self.assertEqual(await db.scalar(select(func.count()).select_from(DelegatedSession)), 0)
            self.assertEqual(await db.scalar(select(func.count()).select_from(DelegatedTurn)), 0)
            self.assertIsNone(await db.get(Turn, "assigned-turn"))
            self.assertEqual(await db.scalar(select(func.count()).select_from(Session)), 2)

    async def test_dispatch_waits_until_operator_queues_assigned_reviewer(self):
        self.database.acceptance = self.service
        summary = AcceptanceSummary(submission_id=self.submission_id, candidate=self.candidate, pending=True,
                                    advisories=(), receipt_references=())
        async with self.database.sessions.begin() as db:
            dispatch = await db.get(AcceptanceDispatch, self.submission_id)
            dispatch.reviewer_session_id = dispatch.reviewer_turn_id = None
            (await db.get(Goal, "session")).acceptance_summary = self.database.security.seal(summary.model_dump_json())

        async def submit(actor, session_id, message, *, db, **kwargs):
            turn = Turn(id="assigned-turn", session_id=session_id, actor_id=actor.id, model="test",
                        request_key=message.request_key, request_fingerprint="assigned", prompt=message.prompt,
                        workflow_id="assigned-turn", status="queued")
            db.add(turn)
            await db.flush()
            return turn

        with (patch.object(self.service, "owner_direction", new=AsyncMock(return_value="owner direction")),
              patch.object(self.database, "submit", new=submit)):
            reviewer = await DelegationService(self.database).start_acceptance_review(self.submission_id)
        async with self.database.sessions() as db:
            dispatch = await db.get(AcceptanceDispatch, self.submission_id)
            self.assertEqual((dispatch.reviewer_session_id, dispatch.reviewer_turn_id), (reviewer, "assigned-turn"))
            self.assertEqual((await db.get(Session, reviewer)).status, "waiting")
            turn = await db.get(Turn, "assigned-turn")
            self.assertEqual(turn.status, "waiting")
            self.assertIn("read_acceptance_runtime_verification", turn.prompt)
            goal = await db.get(Goal, "session")
            result = AcceptanceSummary.model_validate_json(self.database.security.unseal(goal.acceptance_summary))
            self.assertTrue(result.pending)
            self.assertIn("runtime_operator_verification_pending", {gap.code for gap in result.gaps})
            self.assertEqual(await db.scalar(select(func.count()).select_from(DelegatedSession)), 1)
        observation = {**self.observation, "reviewer": {"principal_id": f"agent:{reviewer}",
                        "session_id": reviewer}, "reviewer_turn_id": "assigned-turn"}
        self.assertEqual((await self.verify(observation))["outcome"], "passed")
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(Session, reviewer)).status, "queued")
            self.assertEqual((await db.get(Turn, "assigned-turn")).status, "queued")
            self.assertEqual(await db.scalar(select(func.count()).select_from(DelegatedSession)), 1)

    def configure_review_selection(self):
        included = InferenceRoute(
            alias="bonus", model="vendor/included-model", transport="litellm", included_only=True,
            supported_efforts=("low",), native_window={
                "model": "vendor/included-model", "input_tokens": 200000, "output_tokens": 16000,
            },
        )
        reserve = InferenceRoute(
            alias="reserve", model="reserve-model", transport="litellm", supported_efforts=("medium",),
        )
        self.database.settings.model_routes = [*self.database.settings.model_routes, included, reserve]
        self.database.settings.gateway_key = SecretStr("paid-key")
        self.database.settings.gateway_included_key = SecretStr("included-key")
        self.database.settings.acceptance_review = AcceptanceReviewSelection.model_validate({
            "primary": {"model": "bonus", "effort": "low"},
            "fallback": {"model": "reserve", "effort": "medium"},
        })
        self.database.settings.provision_models(
            ("test", "reserve-model"), included_ids=("vendor/included-model",),
        )
        return self.database.settings.acceptance_review

    async def test_assignment_pins_reviewer_model_and_selection_receipt(self):
        self.database.acceptance = self.service
        selection = self.configure_review_selection()
        summary = AcceptanceSummary(submission_id=self.submission_id, candidate=self.candidate, pending=True,
                                    advisories=(), receipt_references=())
        async with self.database.sessions.begin() as db:
            dispatch = await db.get(AcceptanceDispatch, self.submission_id)
            dispatch.reviewer_session_id = dispatch.reviewer_turn_id = None
            (await db.get(Goal, "session")).acceptance_summary = self.database.security.seal(summary.model_dump_json())

        async def submit(actor, session_id, message, *, db, **kwargs):
            session = await db.get(Session, session_id)
            turn = Turn(id="assigned-turn", session_id=session_id, actor_id=actor.id, model=session.model,
                        request_key=message.request_key, request_fingerprint="assigned", prompt=message.prompt,
                        workflow_id="assigned-turn", status="queued")
            db.add(turn)
            await db.flush()
            return turn

        with (patch.object(self.service, "owner_direction", new=AsyncMock(return_value="owner direction")),
              patch.object(self.database, "submit", new=submit)):
            reviewer = await DelegationService(self.database).start_acceptance_review(self.submission_id)
        async with self.database.sessions() as db:
            session = await db.get(Session, reviewer)
            turn = await db.get(Turn, "assigned-turn")
            receipt = await db.scalar(select(Event).where(
                Event.identity == selection_event_identity(self.submission_id),
            ))
            self.assertEqual((session.model, turn.model), ("bonus", "bonus"))
            self.assertEqual((receipt.kind, receipt.session_id, receipt.turn_id),
                             (ACCEPTANCE_REVIEW_SELECTION_KIND, reviewer, "assigned-turn"))
            self.assertEqual(
                AcceptanceReviewSelection.model_validate_json(self.database.security.unseal(receipt.content)),
                selection,
            )

    async def test_preparation_preserves_persisted_selection_and_rejects_changed_pin(self):
        self.database.acceptance = self.service
        selection = self.configure_review_selection()
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "reviewer")
            turn = await db.get(Turn, "review-turn")
            session.model = turn.model = "bonus"
            session.active_turn, session.status = "review-turn", "running"
            turn.status = "running"
            turn.prompt = self.database.security.seal("review")
            db.add(Event(
                session_id="reviewer", turn_id="review-turn", kind=ACCEPTANCE_REVIEW_SELECTION_KIND,
                identity=selection_event_identity(self.submission_id),
                content=self.database.security.seal(selection.model_dump_json()),
            ))
        self.database.settings.acceptance_review = AcceptanceReviewSelection.model_validate({
            "primary": {"model": "bonus", "effort": "low"},
        })
        prepared = await self.database.prepare("review-turn")
        self.assertEqual(prepared.scope.model, "bonus")
        self.assertEqual(prepared.scope.acceptance_review, selection)
        self.assertEqual(prepared.scope.acceptance_review_id, self.submission_id)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "review-turn")
            turn.model = "test"
        with self.assertRaisesRegex(PermissionError, "changed after assignment"):
            await self.database.prepare("review-turn")

    async def test_unpinned_reviewer_turn_does_not_inherit_current_selection(self):
        self.database.acceptance = self.service
        self.configure_review_selection()
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "reviewer")
            turn = await db.get(Turn, "review-turn")
            session.active_turn, session.status = "review-turn", "running"
            turn.status = "running"
            turn.prompt = self.database.security.seal("review")
        prepared = await self.database.prepare("review-turn")
        self.assertEqual(prepared.scope.model, "test")
        self.assertIsNone(prepared.scope.acceptance_review)

    async def test_forged_receipt_cannot_replace_operator_observation(self):
        fake = RuntimeReceipt(receipt_id="forged", candidate=self.candidate, issuer="operator",
            evidence_reference="forged", target="taskonaut:self", artifact_id=self.image,
            artifact_source_sha=self.sha, outcome="passed")
        path, digest = self.evidence(fake.model_dump(mode="json"))
        with self.assertRaises(ValidationError):
            await self.service.verify_runtime_operator(path, digest)
        with self.assertRaises(InstallationError):
            await self.service.verify_runtime_operator(fake, digest)
        decision, _ = await self.decide()
        self.assertFalse(decision.accepted)

    async def test_changed_binding_after_verification_fences_read(self):
        await self.verify()
        self.database.settings.self_runtime_binding = self.binding.model_copy(update={"probe_artifact_id": str(uuid4())})
        with self.assertRaises(PermissionError):
            await self.read_material()
        async with self.database.sessions.begin() as db:
            row, value = await self.service.load(db, self.submission_id)
            with self.assertRaises(PermissionError):
                await self.service.runtime_fence(db, row, value)

    async def test_missing_image_and_foreign_target_rejected_at_boundary(self):
        roles = [dict(role) for role in self.observation["roles"]]
        del roles[0]["image_id"]
        for change in ({"roles": roles}, {"target": "other"}, {"extra_receipt": "passed"}):
            with self.subTest(change=change), self.assertRaises(ValidationError):
                await self.verify({**self.observation, **change})

    async def test_foreign_probe_artifact_fails(self):
        self.database.settings.self_runtime_binding = self.binding.model_copy(update={"probe_artifact_id": str(uuid4())})
        self.assertEqual((await self.verify())["outcome"], "failed")

    async def test_denied_probe_actor_fails(self):
        async with self.database.sessions.begin() as db:
            db.add(User(id="other", username="other", display_name="Other", password="unused"))
            await db.flush()
            (await db.get(Session, "session")).owner_id = "other"
        # Keep owner admission available, then let the real artifact ACL refuse it.
        with patch.object(self.database.goals, "saved_actor", new=AsyncMock(return_value=self.owner)), \
             patch.object(self.database.goals, "lock", new=AsyncMock()):
            self.assertEqual((await self.verify())["outcome"], "failed")

    async def test_existing_native_check_rejects_stale_frontier_and_generation(self):
        # Exercise the unchanged native check, replacing only its input-frontier
        # transport; the database goal and settled turn are real SQLite rows.
        self.check_patch.stop()
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, "session")
            goal.acceptance_summary = self.database.security.seal(json.dumps({"submission_id": self.submission_id}))
            turn = await db.get(Turn, "turn")
            turn.status = "completed"
            turn.result_accepted = True
            turn.result_fingerprint = "fingerprint"
            db.add(GoalTurn(turn_id="turn", session_id="session", generation=1, decision="complete"))
        value = self.value.model_copy(update={"owner_direction_object": "retained"})
        async with self.database.sessions.begin() as db:
            row = await db.get(AcceptanceSubmission, self.submission_id)
            with (patch.object(self.database.goals, "acceptance_input_frontier", new=AsyncMock(return_value="new-input")),
                  self.assertRaisesRegex(PermissionError, "superseded")):
                await self.service.check(db, row, value)
            (await db.get(Goal, "session")).generation = 2
            await db.flush()
            with (patch.object(self.database.goals, "acceptance_input_frontier", new=AsyncMock(return_value="input")),
                  self.assertRaisesRegex(PermissionError, "superseded")):
                await self.service.check(db, row, value)
