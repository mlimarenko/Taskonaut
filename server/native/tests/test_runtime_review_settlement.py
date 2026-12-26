"""Review completion through host admission and the durable tracker connector."""

import hashlib
import json
import tempfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import HTTPException
from native.tests import test_source_review_settlement_proof as source
from native.tests.test_reviewed_merge import MERGE, TARGET_BRANCH
from sqlalchemy import select

from taskonaut.acceptance_models import AcceptanceDispatch, AcceptanceRecord
from taskonaut.acceptance_service import ReviewOpinion
from taskonaut.acceptance_tools import AcceptanceCapability
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    ConditionNode,
    ConnectorToolRef,
    GraphParameter,
    GraphReference,
    InputBinding,
)
from taskonaut.agent_graph_instance import LaunchInputs, admitted_parameters, chat_instance, record_inputs
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphDefault
from taskonaut.agent_graph_service import REVIEW_COMPLETION_INPUT
from taskonaut.connector_effects import load_evidence
from taskonaut.contracts import ExecutionContext, NewMessage, RunScope
from taskonaut.deployment_artifact import DeploymentArtifactRequest, materialize
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goal_models import Goal, GoalTurn
from taskonaut.goal_tools import GoalCapability
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Effect, Message, MessageSource, ProductTurnAuthority, Session, Turn, User
from taskonaut.product_identity import ProductGrant
from taskonaut.runtime_verification_contracts import SelfRuntimeBinding
from taskonaut.target_claim_models import TargetClaim
from taskonaut.integrations.youtrack_claim import review_completion_fence
from taskonaut.integrations.youtrack_delivery import review_completion_context, review_completion_source


class RuntimeReviewSettlement(source.SourceReviewHarness):
    install_source_graph = source.direct_goal.DirectGoalSettlement.install_source_graph
    settlement_turns = source.direct_goal.DirectGoalSettlement.settlement_turns

    async def producer_artifact(self, source_id):
        actor = await self.database.user("owner")
        actor.product_grant = ProductGrant("owner", "1")
        request = DeploymentArtifactRequest(
            submission_id=source_id, pipeline_id=97, job_name="bundle", artifact_path="out/release.json",
        )
        content = b'{"revision":"example"}\n'
        with patch.object(source.reviewed_merge.FakeGitLab, "read_deployment_artifact",
                          new=AsyncMock(return_value=(123, content))) as read:
            receipt = await materialize(self.service, actor, "session", request)
        self.assertEqual(read.await_args.args, ("1", 97, MERGE, TARGET_BRANCH, "bundle", "out/release.json"))
        self.assertEqual(receipt.job_id, 123)
        self.assertEqual(receipt.content_sha256, hashlib.sha256(content).hexdigest())
        self.assertEqual(await self.service.objects.get(receipt.artifact_digest), content)
        return receipt

    async def test_only_the_completed_private_owner_review_can_read_a_producer_artifact(self):
        source_id, _, _ = await self.accepted_review_settlement()
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "session")).visibility = "shared"
        with (patch.object(self.connections, "credentials_for_grant", new_callable=AsyncMock) as credentials,
              self.assertRaises(PermissionError)):
            await self.producer_artifact(source_id)
        credentials.assert_not_awaited()

    async def test_new_generation_during_artifact_read_prevents_retention(self):
        source_id, _, _ = await self.accepted_review_settlement()

        async def supersede(*args, **kwargs):
            async with self.database.sessions.begin() as db:
                (await db.get(Goal, "session")).generation += 1
            return 123, b"wrong generation"

        with (patch.object(self.connections.execution, "call", side_effect=supersede) as call,
              self.assertRaisesRegex(PermissionError, "current completed source review")):
            await self.producer_artifact(source_id)
        call.assert_awaited_once()
        async with self.database.sessions() as db:
            self.assertIsNone(await db.scalar(select(AcceptanceRecord.id).where(
                AcceptanceRecord.kind == "deployment_artifact",
            )))

    async def test_identical_artifact_reuses_immutable_receipt_and_tampered_bytes_fail(self):
        source_id, _, _ = await self.accepted_review_settlement()
        terms = await self.runtime_terms(source_id)
        receipt = await self.producer_artifact(source_id)
        self.assertEqual(receipt.manifest_digest, terms.deployment.manifest_digest)
        get = self.service.objects.get

        async def changed(key):
            raw = await get(key)
            return raw + b"\n" if key == receipt.artifact_digest else raw

        async with self.database.sessions() as db:
            records = list(await db.scalars(select(AcceptanceRecord.id).where(
                AcceptanceRecord.kind == "deployment_artifact",
            )))
            self.assertEqual(len(records), 1)
            owner = await db.get(User, "owner")
            reviewed, producer, raw = await review_completion_source(
                self.database, db, "session", owner, terms, self.scope.grants, 2,
            )
            self.assertEqual(reviewed.row.id, source_id)
            self.assertEqual(producer.source_sha, reviewed.merge.merge_commit_sha)
            self.assertEqual(hashlib.sha256(raw).hexdigest(), receipt.content_sha256)
            with (patch.object(self.service.objects, "get", side_effect=changed),
                  self.assertRaisesRegex(PermissionError, "retained deployment artifact changed")):
                await review_completion_source(self.database, db, "session", owner, terms, self.scope.grants, 2)

    async def runtime_terms(self, source_id):
        artifact = await self.producer_artifact(source_id)
        self.settings.self_runtime_binding = SelfRuntimeBinding(
            target="taskonaut:self", scenario="artifact_materialization_sha256_v1",
            installation_id="installation", cluster="cluster", namespace="taskonaut",
            origin="gitlab.example", project_id="1", source_sha=MERGE,
            artifact_id="sha256:" + "e" * 64, operator_principal_id="agent:operator",
            probe_owner_id="owner", probe_artifact_id=str(uuid4()), expected_bytes=0,
            expected_sha256=hashlib.sha256(b"").hexdigest(),
        )
        return EngineeringGoalTerms.model_validate({
            "version": 1, "allowed_targets": ["grant:grant", "grant:yt"],
            "allowed_effects": ["read", "write"], "deadline": (datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
            "acceptance_phase": "runtime",
            "acceptance_policy": {"kind": "git", "grant_id": "grant", "project_id": "1",
                                  "ref": TARGET_BRANCH, "pipeline_source": "push"},
            "deployment": {"kind": "deployment", "target": "staging", "source_sha": MERGE,
                           "manifest_digest": artifact.manifest_digest, "artifact_digest": artifact.artifact_digest,
                           "minimum_generation": 1, "recovery_outcome": "rollback_ready",
                           "review_completion": {"submission_id": source_id, "checks": ["health"]}},
        })

    async def runtime_submission(self):
        source_id, _, original_fence = await self.accepted_review_settlement()
        reference = await self.install_source_graph()
        terms = await self.runtime_terms(source_id)
        snapshot = GoalContractSnapshot(generation=2, session_id="session", objective="Verify deployment", terms=terms)
        scope = replace(self.scope, turn_id="runtime", goal_generation=2, goal_contract=snapshot, graph=None)
        async with self.database.sessions.begin() as db:
            db.add(Turn(id="runtime", session_id="session", actor_id="owner", model=self.settings.default_model,
                        status="running", request_key="runtime", request_fingerprint="runtime",
                        prompt=self.security.seal("Verify deployment"), workflow_id="runtime",
                        connections=json.dumps([g.id for g in scope.grants])))
            await db.flush()
            goal = await db.get(Goal, "session")
            goal.generation, goal.status, goal.source_turn_id = 2, "active", "runtime"
            goal.contract_terms = self.security.seal(terms.model_dump_json())
            goal.objective = self.security.seal("Verify deployment")
            goal.acceptance_summary = None
            session = await db.get(Session, "session")
            session.active_turn, session.status = "runtime", "running"
            db.add(ProductTurnAuthority(turn_id="runtime", actor_id="owner", authority_version="1"))
            db.add(GoalTurn(turn_id="runtime", session_id="session", generation=2,
                            contract_snapshot=self.security.seal(snapshot.model_dump_json())))
            db.add(Message(session_id="session", turn_id="runtime", author_id="owner", role="user",
                           content=self.security.seal("Verify deployment"), identity="user:runtime"))
            await db.flush()
            db.add(MessageSource(message_identity="user:runtime", kind="web", mirror=True,
                                 data=self.security.seal({"kind": "web", "sent_as_goal": True})))
            graph = await self.database.graphs.retained(db, reference)
            definition = AgentGraphDefinition.model_validate_json(graph.definition)
            await self.database.graphs.admit(db, await db.get(Turn, "runtime"), graph, definition,
                                             grants=list(scope.grants), context=ExecutionContext("private", "web"),
                                             entry_node_id=definition.entry_node_id)
        goals = self.database.goals
        goals.acceptance_owner_direction.side_effect = type(goals).acceptance_owner_direction.__get__(goals)
        submission = await self.service.submit(scope, run_id=scope.root_run_id, call_id="runtime-call",
                                               input_id="runtime", sha=MERGE, report="Deployment", evidence=())
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "runtime")
            turn.status, turn.result_accepted, turn.result_fingerprint = "completed", True, "runtime-origin"
            binding = await db.get(GoalTurn, "runtime")
            binding.settled, binding.decision = True, "complete"
            (await db.get(Session, "session")).active_turn = None
            db.add(Session(id="runtime-reviewer", owner_id="owner", model=self.settings.default_model,
                           visibility="private", surface="web", status="running", active_turn="runtime-review"))
            await db.flush()
            db.add(Turn(id="runtime-review", session_id="runtime-reviewer", actor_id="owner",
                        model=self.settings.default_model, status="running", request_key="runtime-review",
                        request_fingerprint="runtime-review", prompt=self.security.seal("review"),
                        workflow_id="runtime-review"))
            await db.flush()
            db.add(GoalTurn(turn_id="runtime-review", session_id="session", generation=2,
                            contract_snapshot=self.security.seal(snapshot.model_dump_json())))
            db.add(ProductTurnAuthority(turn_id="runtime-review", actor_id="owner", authority_version="1"))
            dispatch = await db.get(AcceptanceDispatch, submission)
            dispatch.reviewer_session_id, dispatch.reviewer_turn_id, dispatch.state = (
                "runtime-reviewer", "runtime-review", "reviewing")
        reviewer = RunScope("runtime-reviewer", "runtime-review", "owner", self.settings.default_model,
                            scope.grants, "private", "web")
        reviewer.goal_generation, reviewer.goal_contract = 2, snapshot
        reviewer.product_grant, reviewer.acceptance_review_id, reviewer.delegation_depth = (
            ProductGrant("owner", "1"), submission, 1)
        async with self.database.sessions() as db:
            _, value = await self.service.load(db, submission)
        observation = {
            "kind": "deployment", "observation_id": "observation", "submission_id": submission,
            "candidate": value.candidate.model_dump(mode="json"), "input_id": "runtime",
            "reviewer": {"principal_id": "agent:runtime-reviewer", "session_id": "runtime-reviewer"},
            "reviewer_turn_id": "runtime-review", "owner_id": "owner", "owner_auth_version": 1,
            "observer": {"principal_id": "agent:operator", "session_id": "operator-session"},
            "collected_at": datetime.now(UTC).isoformat(), "target": "staging", "source_sha": MERGE,
            "manifest_digest": terms.deployment.manifest_digest, "artifact_digest": terms.deployment.artifact_digest,
            "generation": 1,
            "data_preserved": True, "recovery": "rollback_ready",
            "behavior": [{"check": "health", "satisfied": True}], "entrypoints": ["/app/server"],
        }
        with tempfile.TemporaryDirectory(prefix="runtime-evidence-") as directory:
            raw = json.dumps(observation).encode()
            path = Path(directory) / "evidence.json"
            path.write_bytes(raw)
            path.chmod(0o600)
            await self.service.verify_runtime_operator(path, hashlib.sha256(raw).hexdigest())
        await self.service.runtime_material(reviewer)
        await self.service.opinion(reviewer, ReviewOpinion(outcome="accepted", reason="Verified runtime"),
                                   input_id="runtime-review")
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "runtime-review")
            turn.status, turn.result_accepted, turn.result_fingerprint = "completed", True, "runtime-review-fp"
            (await db.get(Session, "runtime-reviewer")).active_turn = None
        self.transport.observed_sha = MERGE
        self.transport.observed_pipeline_ref = TARGET_BRANCH
        self.transport.observed_pipeline_source = "push"
        git_request = self.transport.request

        async def request(method, path, **kwargs):
            if method == "GET" and path == "/projects/1/repository/commits/develop":
                return {"id": MERGE}, ""
            return await git_request(method, path, **kwargs)

        self.transport.request = request
        self.runtime_observation = observation
        self.assertTrue(await self.service.advance(submission))
        async with self.database.sessions() as db:
            final = await self.service.final(db, submission)
            self.assertTrue(final and final.accepted, self.security.unseal((await db.get(Goal, "session")).reason))
        return submission, original_fence

    async def test_post_settlement_confirmation_cannot_change_tracker_evidence(self):
        submission, _ = await self.runtime_submission()
        captured = {**self.runtime_observation, "observation_id": "late", "collected_at": datetime.now(UTC).isoformat()}
        with tempfile.TemporaryDirectory(prefix="runtime-evidence-") as directory:
            raw = json.dumps(captured).encode()
            path = Path(directory) / "late.json"
            path.write_bytes(raw)
            path.chmod(0o600)
            with self.assertRaises(PermissionError):
                await self.service.verify_runtime_operator(path, hashlib.sha256(raw).hexdigest())
        async with self.database.sessions() as db:
            self.assertIsNone(await db.scalar(select(AcceptanceRecord.id).where(
                AcceptanceRecord.submission_id == submission, AcceptanceRecord.kind == "deployment_confirmation",
            )))
            await review_completion_context(self.database, db, "session", submission, await db.get(User, "owner"))

    async def test_review_completion_launches_current_default_without_repinning_chat(self):
        source_id, effect_id, fence = await self.accepted_review_settlement()
        old = await self.install_source_graph()
        actor = await self.database.user("owner")
        actor.product_grant = ProductGrant("owner", "1")
        self.database.graphs.native_toolsets = (
            GoalCapability(self.database.goals).get_toolset(),
            AcceptanceCapability(self.service).get_toolset(),
        )
        self.connections.selected_catalog = AsyncMock(return_value=[
            {"id": grant.id, "name": grant.id, "kind": grant.kind, "instance_id": grant.id,
             "read_only": grant.read_only, "policy": grant.policy}
            for grant in self.scope.grants
        ])
        async with self.database.sessions.begin() as db:
            db.add(AgentGraphDefault(id="session:session", graph_id=old.id, revision=old.revision))
            record_inputs(self.database, db, await db.get(Turn, "turn"), LaunchInputs(), start_instance=True)
            goal = await db.get(Goal, "session")
            self.assertEqual((goal.status, goal.generation), ("complete", 1))
            self.assertIsNone((await db.get(Session, "session")).active_turn)
        condition = ConditionNode(
            id="route", label="Route", predicate="completion",
            inputs={"completion": InputBinding(key="taskonaut.review_completion")},
            outcomes=("true", "false", "missing", "error"),
        )
        agent = AgentNode(
            id="verify", label="Verify", selection=ModelSelection(model=self.settings.default_model),
            outcomes=("done",), tools=(
                BuiltinToolRef(name="get_goal", required=True),
                BuiltinToolRef(name="submit_acceptance_candidate", required=True),
                ConnectorToolRef(operation="gitlab_project", grant_id="grant", required=True),
                ConnectorToolRef(operation="youtrack_issue_read", grant_id="yt", required=True),
            ),
        )
        graph = AgentGraphDefinition(
            id=old.id, name="Runtime verification", entry_node_id="route", nodes=(condition, agent),
            parameters=(GraphParameter(key="target_region", label="Region", type="string", required=True),),
            edges=tuple(
                AgentEdge(id=f"route-{outcome}", source_node_id="route", on_outcome=outcome,
                          target_node_id="verify" if outcome == "true" else None)
                for outcome in condition.outcomes
            ) + (AgentEdge(id="verify-end", source_node_id="verify", on_outcome="done", target_node_id=None),),
        )
        draft = await self.database.graphs.save(graph, 2, actor)
        current = (await self.database.graphs.publish(graph.id, draft.version, actor)).graph
        async with self.database.sessions.begin() as db:
            db.add(AgentGraphDefault(id="workspace", graph_id=current.id, revision=current.revision))
            original_admission = await db.get(AgentGraphAdmission, "turn")
            admission_before = (original_admission.graph_id, original_admission.revision, original_admission.manifest)
            instance_before = await chat_instance(self.database, db, "session")
            effect = await db.get(Effect, effect_id)
            claim = await db.get(TargetClaim, fence)
            receipts_before = (effect.state, effect.resolution, claim.state, claim.digests, claim.turn_id)
            turns_before = set(await db.scalars(select(Turn.id).where(Turn.session_id == "session")))
        terms = await self.runtime_terms(source_id)
        with self.assertRaises(HTTPException) as missing:
            await self.database.goals.command(actor, "session", NewMessage(
                prompt="/goal Verify deployment", request_key="missing-region", graph=current,
                engineering_contract=terms,
            ), chat_launch=True)
        self.assertEqual(missing.exception.status_code, 422)
        self.assertIn("target_region", missing.exception.detail)
        graph = graph.model_copy(update={
            "parameters": (graph.parameters[0].model_copy(update={"default": "east"}),),
        })
        draft = await self.database.graphs.save(graph, draft.version + 1, actor)
        current = (await self.database.graphs.publish(graph.id, draft.version, actor)).graph
        async with self.database.sessions.begin() as db:
            (await db.get(AgentGraphDefault, "workspace")).revision = current.revision
        for key, reference, contract in (
            ("stale", old, terms),
            ("foreign", GraphReference(id="foreign", revision=1), terms),
            ("wrong-sha", current, terms.model_copy(update={
                "deployment": terms.deployment.model_copy(update={"source_sha": source.HEAD}),
            })),
        ):
            with self.subTest(key=key):
                with self.assertRaises(HTTPException) as rejection:
                    await self.database.goals.command(actor, "session", NewMessage(
                        prompt="/goal Verify deployment", request_key=key, graph=reference,
                        engineering_contract=contract,
                    ), chat_launch=True)
                self.assertEqual(rejection.exception.status_code, 409)
                if key == "wrong-sha":
                    self.assertIn("does not match the reviewed merge", str(rejection.exception.__cause__))
        with self.assertRaises((HTTPException, PermissionError)):
            await self.database.submit(actor, "session", NewMessage(
                prompt="ordinary process change", request_key="ordinary", graph=current,
            ), chat_launch=True)
        async with self.database.sessions() as db:
            self.assertEqual(set(await db.scalars(select(Turn.id).where(Turn.session_id == "session"))),
                             turns_before)
            self.assertEqual((await db.get(Goal, "session")).generation, 1)
        result = await self.database.goals.command(actor, "session", NewMessage(
            prompt="/goal Verify deployment", request_key="runtime-goal", graph=current,
            engineering_contract=terms,
        ), chat_launch=True)
        async with self.database.sessions() as db:
            goal = await db.get(Goal, "session")
            admission = await db.get(AgentGraphAdmission, goal.source_turn_id)
            self.assertEqual((admission.graph_id, admission.revision), (current.id, current.revision))
            self.assertEqual(result["goal"]["generation"], 2)
            self.assertEqual(await admitted_parameters(self.database, db, goal.source_turn_id), {"target_region": "east"})
            self.assertEqual(await chat_instance(self.database, db, "session"), instance_before)
            original_admission = await db.get(AgentGraphAdmission, "turn")
            self.assertEqual((original_admission.graph_id, original_admission.revision, original_admission.manifest),
                             admission_before)
            effect = await db.get(Effect, effect_id)
            claim = await db.get(TargetClaim, fence)
            self.assertEqual((effect.state, effect.resolution, claim.state, claim.digests, claim.turn_id),
                             receipts_before)
            new_turn_id = goal.source_turn_id
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, new_turn_id)).status = "starting"
            session = await db.get(Session, "session")
            session.active_turn, session.status = new_turn_id, "queued"
        prepared = await self.database.prepare(new_turn_id)
        async with self.database.sessions() as db:
            values = await self.database.graphs.root_input_values(
                db, new_turn_id, graph, {REVIEW_COMPLETION_INPUT},
            )
            self.assertIs(values[REVIEW_COMPLETION_INPUT], True)
        condition_result = await self.database.graphs.execute_condition(prepared.scope, new_turn_id)
        self.assertEqual(condition_result.outcome, "true")
        async with self.database.sessions() as db:
            self.assertEqual(await chat_instance(self.database, db, "session"), instance_before)

    async def test_current_runtime_goal_and_original_tracker_are_required(self):
        submission, _ = await self.runtime_submission()
        async with self.database.sessions() as db:
            owner = await db.get(User, "owner")
            goal = await db.get(Goal, "session")
            context = await review_completion_context(self.database, db, "session", submission, owner)
            self.assertEqual(context.source.merge.merge_commit_sha, MERGE)
            self.assertEqual(context.source.submission_comment_id, source.SUBMISSION_COMMENT)
            self.assertEqual(context.reviewer_session_id, "runtime-reviewer")
            terms = context.value.scope.goal_contract.terms
            for change in (
                {"deployment": terms.deployment.model_copy(update={"source_sha": source.HEAD})},
                {"deployment": terms.deployment.model_copy(update={"manifest_digest": "d" * 64})},
                {"deployment": terms.deployment.model_copy(update={"artifact_digest": "e" * 64})},
                {"acceptance_policy": terms.acceptance_policy.model_copy(update={"project_id": "999"})},
                {"allowed_targets": ("grant:grant",)},
                {"deadline": datetime.now(UTC) - timedelta(seconds=1)},
            ):
                with self.subTest(field=tuple(change)), self.assertRaises(PermissionError):
                    await review_completion_source(
                        self.database, db, "session", owner, terms.model_copy(update=change), context.current_grants, 2,
                    )
            for change in ({"issue_id": "1-777"}, {"project": "9-999"},
                           {"grant": replace(self.youtrack_grant, revision=self.youtrack_grant.revision + 1)}):
                with self.subTest(change=tuple(change)), self.assertRaises(PermissionError):
                    await review_completion_context(self.database, db, "session", submission, owner, **change)
            goal.generation += 1
            with self.assertRaises(PermissionError):
                await review_completion_context(self.database, db, "session", submission, owner)

    async def exercise_completion(self, *, lost):
        submission, original_fence = await self.runtime_submission()
        turns = await self.settlement_turns(submission)
        self.assertEqual(len(turns), 1)
        settlement = turns[0]
        async with self.database.sessions() as db:
            original = await db.get(TargetClaim, original_fence)
            before = (original.state, original.digests, original.turn_id, original.epoch)
        claimed = await self.database.claim_next()
        self.assertEqual(claimed.id, settlement.id)
        prepared = await self.database.prepare(settlement.id)
        path = f"/api/issues/{source.ISSUE}"
        state = {"State": {"name": "Review"}, "Agent": "taskonaut", "Agent Session": "session",
                 "Agent Host": "qa-taskonaut"}
        comments = [
            {"id": source.CLAIM_COMMENT, "created": 1, "updated": None, "deleted": False,
             "text": "## Взял\n\n- **Кто:** taskonaut, сессия `session`, `qa-taskonaut`"},
            {"id": source.SUBMISSION_COMMENT, "created": 3, "updated": None, "deleted": False,
             "text": "## Сделано\n\n- **Кто:** сессия `session`\n"
                     f"- **Коммит:** `{source.HEAD}`\n- **Пайплайн:** https://gitlab.example/p/-/pipelines/11"
                     " — `success`\n- **Сделано:** source"},
        ]
        activities = [
            {"id": "9-1", "timestamp": 2, "field": {"id": "State"}, "added": [{"name": "Review"}]},
            {"id": "9-2", "timestamp": 3, "$type": "CommentActivityItem", "field": None,
             "added": [{"id": source.SUBMISSION_COMMENT, "created": 3}], "removed": [],
             "target": {"id": source.SUBMISSION_COMMENT}},
        ]
        writes = []

        def provider(method, url, params, body):
            if method == "GET":
                if url == path:
                    return {"id": source.ISSUE, "idReadable": "TSK-9", "project": {"id": source.PROJECT},
                            "summary": "Needle", "description": "Body", "created": 1, "updated": 100,
                            "customFields": [
                                {"name": k, "value": v, "projectCustomField": {"field": {"id": k}}}
                                for k, v in state.items()]}
                if url == path + "/comments":
                    return comments
                if url == path + "/activities":
                    return activities
                if url.startswith(path + "/comments/"):
                    return next(row for row in comments if row["id"] == url.rsplit("/", 1)[-1])
                raise AssertionError((method, url))
            self.assertEqual(method, "POST")
            writes.append((url, body))
            if url == path + "/comments":
                row = {"id": "7-12", "created": 4, "updated": None, "deleted": False, "text": body["text"]}
                comments.append(row)
                activities.append({"id": "9-3", "timestamp": 4, "$type": "CommentActivityItem", "field": None,
                                   "added": [{"id": "7-12", "created": 4}], "removed": [],
                                   "target": {"id": "7-12"}})
                if lost:
                    from agent_workspace.youtrack.transport import TrackerError

                    raise TrackerError("synthetic lost acknowledgement")
                return row
            if url == "/api/commands":
                self.assertEqual(body["query"], "State: Done")
                state["State"] = {"name": "Done"}
                activities.append({"id": "9-4", "timestamp": 5, "field": {"id": "State"},
                                   "added": [state["State"]]})
                return None
            if url == path:
                state.update({item["name"]: item["value"] for item in body["customFields"]})
                return None
            raise AssertionError((method, url))

        with (patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.connections)),
              patch("agent_workspace.youtrack.transport.http_transport", return_value=provider)):
            if lost:
                with self.assertRaises(RuntimeError):
                    await self.database.graphs.execute_deterministic(
                        prepared.scope, prepared.guidance_input_id or prepared.scope.turn_id,
                    )
                with self.assertRaisesRegex(PermissionError, "cannot be repeated"):
                    await self.database.graphs.execute_deterministic(
                        prepared.scope, prepared.guidance_input_id or prepared.scope.turn_id,
                    )
                result = None
            else:
                result = await self.database.graphs.execute_deterministic(
                    prepared.scope, prepared.guidance_input_id or prepared.scope.turn_id,
                )
        self.assertEqual([url for url, _ in writes],
                         [path + "/comments"] if lost else [path + "/comments", "/api/commands", path])
        self.assertTrue(writes[0][1]["text"].startswith("## Проверено"))
        if not lost:
            self.assertEqual((result.data["state"], result.data["submission_comment_id"]), ("Done", source.SUBMISSION_COMMENT))
        target, digest = review_completion_fence(self.youtrack_grant.id, source.ISSUE, source.SUBMISSION_COMMENT)
        self.assertNotEqual(target, original_fence)
        async with self.database.sessions() as db:
            original = await db.get(TargetClaim, original_fence)
            self.assertEqual((original.state, original.digests, original.turn_id, original.epoch), before)
            self.assertIsNotNone(await db.get(TargetClaim, target))
            effect = await db.scalar(select(Effect).where(Effect.turn_id == settlement.id))
            evidence = load_evidence(self.database, effect)
            self.assertEqual((evidence.phase, evidence.dispatch.path), ("dispatch_claimed", path + "/comments"))
            if lost:
                self.assertIsNone(evidence.acknowledgement)
                self.assertNotEqual(effect.state, "confirmed")
        repeated = await self.database.target_claims.reserve_once(
            replace(prepared.scope, turn_id="later"), target=target, effect="write",
            intent="youtrack_issue_settle", digest=digest,
        )
        self.assertEqual(repeated.status, "already_reserved")

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_host_completion(self):
        await self.exercise_completion(lost=False)

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_lost_acknowledgement_cannot_replay(self):
        await self.exercise_completion(lost=True)
