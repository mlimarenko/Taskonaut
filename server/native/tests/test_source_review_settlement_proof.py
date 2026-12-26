"""Focused retained proof of a prior direct source Review-only settlement."""

import hashlib
import json
import unittest
from dataclasses import replace
from importlib.util import find_spec
from unittest.mock import patch

from app.integrations.youtrack import SETTLE_OPERATION
from native.tests import test_reviewed_merge as reviewed_merge
from native.tests import test_youtrack_direct_goal_settlement as direct_goal
from native.tests.asyncio_debug import configure_loop_debug
from sqlalchemy import select

from taskonaut.acceptance_contracts import DeliveryAcceptancePolicy
from taskonaut.acceptance_models import AcceptanceRecord
from taskonaut.agent_graph_contracts import NodeResult, persisted_content_digest
from taskonaut.agent_graph_models import AgentGraphVisit
from taskonaut.connections import scoped_operation_name
from taskonaut.connector_effects import (
    ConnectorBinding,
    ConnectorDispatch,
    ConnectorEvidence,
    ConnectorObservation,
    load_evidence,
)
from taskonaut.goal_models import Goal, GoalTurn
from taskonaut.models import Effect, Message, Session, Turn, User
from taskonaut.product_connector_execution import HostInvocation
from taskonaut.target_claim_models import TargetClaim
from taskonaut.integrations.targets import connector_claim_target
from taskonaut.integrations.youtrack_claim import REVIEW_REMAINDER, claim_fence
from taskonaut.integrations.youtrack_delivery import confirmed_direct_source_review_settlement

ISSUE = direct_goal.ISSUE
PROJECT = direct_goal.PROJECT
CLAIM_COMMENT = direct_goal.CLAIM_COMMENT
HEAD = reviewed_merge.HEAD
MERGE = reviewed_merge.MERGE
SUBMISSION_COMMENT = "7-11"
HISTORICAL_SUMMARY = "Historical retained wording: source accepted, live verification pending."
NOW = "2026-12-16T00:00:00Z"


class SourceReviewHarness(reviewed_merge.ReviewedDelivery):
    enable_youtrack = direct_goal.DirectGoalSettlement.enable_youtrack
    seed_claim = direct_goal.DirectGoalSettlement.seed_claim
    add_settlement_turn = direct_goal.DirectGoalSettlement.add_settlement_turn
    prepare_settlement_graph = direct_goal.DirectGoalSettlement.prepare_settlement_graph
    accepted_direct = direct_goal.DirectGoalSettlement.accepted_direct

    async def asyncSetUp(self):
        configure_loop_debug()
        await self.initialize_delivery()
        await self.enable_youtrack()
        policy = self.policy.model_dump(mode="json")
        policy["tracker_completion_stage"] = "review"
        self.policy = DeliveryAcceptancePolicy.model_validate(policy)
        self.terms = self.terms.model_copy(update={"acceptance_policy": self.policy})
        self.snapshot = self.snapshot.model_copy(update={"terms": self.terms})
        self.scope.goal_contract = self.snapshot
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, "session")
            goal.contract_terms = self.security.seal(self.terms.model_dump_json())
            binding = await db.get(GoalTurn, "turn")
            binding.contract_snapshot = self.security.seal(self.snapshot.model_dump_json())

    def response(self):
        return {
            "issue_id": ISSUE, "id_readable": "TSK-9", "project": {"id": PROJECT},
            "state": "Review", "session_id": "session",
            "comment_id": SUBMISSION_COMMENT, "submission_comment_id": SUBMISSION_COMMENT,
            "sha": HEAD, "remaining_verification": REVIEW_REMAINDER,
        }

    def effect_evidence(self):
        response = self.response()
        binding = ConnectorBinding(
            scope=self.settlement_scope, operation=SETTLE_OPERATION, grant_id=self.youtrack_grant.id,
            run_id="settle:visit:1", call_id="visit_1", input_id="settle",
        )
        dispatch = ConnectorDispatch(
            claim_targets=(connector_claim_target(
                SETTLE_OPERATION, {"issue_id": ISSUE}, grant_id=self.youtrack_grant.id, provider="youtrack",
            ),),
            method="POST", path="/api/commands",
            payload={"query": "State: Review", "issues": [{"id": ISSUE}], "silent": True},
            params=None,
            before={"issue_id": ISSUE, "project_id": PROJECT},
            desired={
                "Agent": "taskonaut", "Agent Session": "session",
                "Agent Host": self.settings.installation_id, "State": "Review",
            },
            claimed_at=NOW,
        )
        return ConnectorEvidence(
            binding=binding, requester_auth_version=1, requester_role="admin",
            phase="dispatch_claimed", dispatch=dispatch,
            acknowledgement={"comment_id": SUBMISSION_COMMENT},
            observations=[ConnectorObservation(
                outcome="confirmed", basis="current_state", observed_at=NOW,
            )],
            readbacks=[response],
            host_result={"value": response},
        ), response

    async def seed_review_settlement(self, submission_id):
        scope = self.settlement_scope
        evidence, response = self.effect_evidence()
        arguments = {"issue_id": ISSUE, "project": PROJECT, "submission_id": submission_id}
        serialized = json.dumps(arguments, sort_keys=True, default=str)
        tool_name = scoped_operation_name("youtrack", self.youtrack_grant.id, SETTLE_OPERATION)
        fingerprint = hashlib.sha256(f"{tool_name}:{serialized}".encode()).hexdigest()
        effect_id = evidence.binding.effect_id()
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id=effect_id, session_id="session", turn_id="settle", actor_id="owner",
                tool_name=tool_name, arguments=self.security.seal(serialized), fingerprint=fingerprint,
                state="confirmed", resolution=self.security.seal(evidence.model_dump_json()),
                created_at=NOW, settled_at=NOW,
            ))
        fence, digest = claim_fence(self.youtrack_grant.id, ISSUE, CLAIM_COMMENT)
        reservation = await self.database.target_claims.reserve_once(
            scope, target=fence, effect="write", intent=SETTLE_OPERATION, digest=digest,
        )
        self.assertEqual(reservation.status, "reserved")
        return effect_id, fence, response

    async def seed_visit_output(self, output):
        raw = output.model_dump_json()
        async with self.database.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("settle", 1))
            self.assertIsNotNone(visit)
            visit.output = self.security.seal(raw)
            visit.output_digest = persisted_content_digest(raw)

    async def accepted_review_settlement(self):
        submission_id = await self.accepted_direct()
        await self.prepare_settlement_graph(submission_id)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "settle")
            turn.request_key = f"youtrack-settlement:{submission_id}"
            turn.status, turn.result_accepted = "completed", True
            turn.result = self.security.seal(HISTORICAL_SUMMARY)
            turn.result_fingerprint = hashlib.sha256(b"settle-result").hexdigest()
            db.add(Message(
                session_id="session", turn_id="settle", role="assistant",
                content=self.security.seal(HISTORICAL_SUMMARY), identity="answer:settle",
            ))
            session = await db.get(Session, "session")
            session.active_turn, session.status = None, "idle"
        await self.seed_visit_output(NodeResult(
            outcome="success", summary=HISTORICAL_SUMMARY, data=self.response(),
        ))
        effect_id, fence, _response = await self.seed_review_settlement(submission_id)
        return submission_id, effect_id, fence

    async def confirm(self, submission_id, **kwargs):
        async with self.database.sessions() as db:
            owner = await db.get(User, "owner")
            return await confirmed_direct_source_review_settlement(
                self.database, db, "session", submission_id, owner, **kwargs,
            )


class SourceReviewSettlementProof(SourceReviewHarness):
    async def test_accepts_retained_receipt_across_next_generation_read_only(self):
        submission_id, effect_id, fence = await self.accepted_review_settlement()
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, "session")
            goal.generation += 1
            goal.status = "active"
            goal.acceptance_summary = None
            goal.source_turn_id = None
            goal.objective = self.security.seal("Next runtime goal")
        async with self.database.sessions() as db:
            records_before = len(list(await db.scalars(select(AcceptanceRecord))))
            effects_before = len(list(await db.scalars(select(Effect))))
            effect_before = await db.get(Effect, effect_id)
            claim_before = await db.get(TargetClaim, fence)
            before = (
                effect_before.state, effect_before.resolution, effect_before.settled_at,
                claim_before.state, claim_before.digests, claim_before.turn_id,
                (await db.get(Goal, "session")).generation,
                (await db.get(Session, "session")).revision,
            )
        proof = await self.confirm(submission_id)
        self.assertEqual(proof.issue_id, ISSUE)
        self.assertEqual(proof.project, PROJECT)
        self.assertEqual(proof.grant.id, self.youtrack_grant.id)
        self.assertEqual(proof.owner_id, "owner")
        self.assertEqual(proof.claim_comment_id, CLAIM_COMMENT)
        self.assertEqual(proof.submission_comment_id, SUBMISSION_COMMENT)
        self.assertNotEqual(proof.claim_comment_id, proof.submission_comment_id)
        self.assertEqual(proof.reviewer_session_id, "reviewer")
        self.assertEqual(proof.subject.sha, HEAD)
        self.assertEqual(proof.merge.merge_commit_sha, MERGE)
        self.assertEqual(proof.settlement_turn.id, "settle")
        self.assertEqual(proof.effect.id, effect_id)
        self.assertEqual(proof.receipt["state"], "Review")
        self.assertEqual(proof.receipt["remaining_verification"], REVIEW_REMAINDER)
        self.assertEqual(proof.policy.tracker_completion_stage, "review")
        async with self.database.sessions() as db:
            records_after = len(list(await db.scalars(select(AcceptanceRecord))))
            effects_after = len(list(await db.scalars(select(Effect))))
            effect_after = await db.get(Effect, effect_id)
            claim_after = await db.get(TargetClaim, fence)
            after = (
                effect_after.state, effect_after.resolution, effect_after.settled_at,
                claim_after.state, claim_after.digests, claim_after.turn_id,
                (await db.get(Goal, "session")).generation,
                (await db.get(Session, "session")).revision,
            )
        self.assertEqual(after, before)
        self.assertEqual((records_after, effects_after), (records_before, effects_before))

    async def test_exposes_expected_original_identities_and_rejects_mismatch(self):
        submission_id, _, _ = await self.accepted_review_settlement()
        proof = await self.confirm(
            submission_id, grant=self.youtrack_grant, issue_id=ISSUE, project=PROJECT,
        )
        self.assertEqual((proof.grant.id, proof.issue_id, proof.project), ("yt", ISSUE, PROJECT))
        for kwargs in (
            {"issue_id": "9-8"},
            {"project": "0-2"},
            {"grant": replace(self.youtrack_grant, revision=2)},
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(PermissionError):
                await self.confirm(submission_id, **kwargs)

    async def test_rejects_disabled_owner_and_shared_session(self):
        submission_id, _, _ = await self.accepted_review_settlement()
        async with self.database.sessions.begin() as db:
            (await db.get(User, "owner")).enabled = False
        with self.assertRaisesRegex(PermissionError, "authenticated owner"):
            await self.confirm(submission_id)
        async with self.database.sessions.begin() as db:
            owner = await db.get(User, "owner")
            owner.enabled = True
            (await db.get(Session, "session")).visibility = "shared"
        with self.assertRaisesRegex(PermissionError, "private web owner session"):
            await self.confirm(submission_id)

    async def test_rejects_corrupted_or_missing_acceptance_receipts(self):
        submission_id, _, _ = await self.accepted_review_settlement()
        async with self.database.sessions() as db:
            rows = list(await db.scalars(select(AcceptanceRecord).where(
                AcceptanceRecord.submission_id == submission_id,
            )))
        merge_record = next(row for row in rows if row.kind == "merge")
        decision_record = next(row for row in rows if row.kind == "decision")
        original_get = self.service.objects.get
        cases = (
            (merge_record.object_id, lambda value: value.update(merge_commit_sha=None), "host merge"),
            (merge_record.object_id, lambda value: value.update(outcome="failed"), "host merge"),
            (decision_record.object_id, lambda value: value.update(outcome="failed"),
             "decision is not accepted"),
        )
        for object_id, mutate, message in cases:
            async def tampered(candidate, object_id=object_id, mutate=mutate):
                raw = await original_get(candidate)
                if candidate == object_id:
                    value = json.loads(raw)
                    mutate(value)
                    return json.dumps(value, sort_keys=True).encode()
                return raw
            with self.subTest(object_id=object_id, message=message), patch.object(
                self.service.objects, "get", new=tampered,
            ), self.assertRaisesRegex(PermissionError, message):
                await self.confirm(submission_id)

        async def missing(candidate):
            if candidate == merge_record.object_id:
                raise FileNotFoundError(candidate)
            return await original_get(candidate)
        with patch.object(self.service.objects, "get", new=missing), \
                self.assertRaises(PermissionError):
            await self.confirm(submission_id)

    async def test_rejects_review_mismatch(self):
        submission_id, _, _ = await self.accepted_review_settlement()
        async with self.database.sessions.begin() as db:
            from taskonaut.acceptance_models import AcceptanceDispatch
            db.add(Session(
                id="other-reviewer", owner_id="owner", model=self.settings.default_model,
                visibility="private", surface="web", status="idle",
            ))
            await db.flush()
            dispatch = await db.get(AcceptanceDispatch, submission_id)
            dispatch.reviewer_session_id = "other-reviewer"
        with self.assertRaisesRegex(PermissionError, "independent review"):
            await self.confirm(submission_id)

    async def test_rejects_corrupted_or_missing_settle_evidence(self):
        submission_id, effect_id, _ = await self.accepted_review_settlement()
        async with self.database.sessions() as db:
            original = (await db.get(Effect, effect_id)).resolution
        original_evidence = load_evidence(self.database, await self._effect(effect_id))
        cases = (
            ("dispatch", lambda evidence: evidence.dispatch.payload.update(query="State: Done")),
            ("readback", lambda evidence: evidence.readbacks[-1].update(comment_id="7-12")),
            ("state", lambda evidence: evidence.readbacks[-1].update(state="Done")),
            ("sha", lambda evidence: evidence.readbacks[-1].update(sha="b" * 40)),
            ("session", lambda evidence: evidence.readbacks[-1].update(session_id="reviewer")),
            ("ack", lambda evidence: evidence.acknowledgement.update(comment_id="7-12")),
        )
        for name, mutate in cases:
            evidence = original_evidence.model_copy(deep=True)
            mutate(evidence)
            async with self.database.sessions.begin() as db:
                row = await db.get(Effect, effect_id)
                row.resolution = self.security.seal(evidence.model_dump_json())
            with self.subTest(name=name), self.assertRaises(PermissionError):
                await self.confirm(submission_id)
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, effect_id)
            row.resolution = original
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, effect_id)
            row.state = "failed"
        with self.assertRaisesRegex(PermissionError, "confirmed Review-only settle effect"):
            await self.confirm(submission_id)

    async def _effect(self, effect_id):
        async with self.database.sessions() as db:
            return await db.get(Effect, effect_id)

    async def test_rejects_missing_or_conflicting_settlement(self):
        submission_id, effect_id, fence = await self.accepted_review_settlement()
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, effect_id)
            original = row.resolution
            scope = load_evidence(self.database, row).binding.scope

        evidence = ConnectorEvidence(
            binding=ConnectorBinding(
                scope=replace(scope, turn_id="later-settle"), operation=SETTLE_OPERATION,
                grant_id=self.youtrack_grant.id, run_id="later-settle:visit:1",
                call_id="visit_1", input_id="later-settle",
            ),
            requester_auth_version=1, requester_role="admin", phase="dispatch_claimed",
            dispatch=ConnectorDispatch(
                method="POST", path="/api/commands",
                payload={"query": "State: Done", "issues": [{"id": ISSUE}], "silent": True},
                params=None, before={"issue_id": ISSUE, "project_id": PROJECT},
                desired={
                    "Agent": "taskonaut", "Agent Session": "reviewer",
                    "Agent Host": self.settings.installation_id, "State": "Done",
                }, claimed_at=NOW,
            ),
            acknowledgement={"comment_id": "7-13"},
            observations=[ConnectorObservation(outcome="confirmed", basis="current_state", observed_at=NOW)],
            readbacks=[{
                "issue_id": ISSUE, "id_readable": "TSK-9", "project": {"id": PROJECT},
                "state": "Done", "session_id": "reviewer", "comment_id": "7-13",
                "submission_comment_id": "7-11", "sha": HEAD,
            }],
        )
        arguments = {"issue_id": ISSUE, "project": PROJECT, "submission_id": submission_id}
        serialized = json.dumps(arguments, sort_keys=True, default=str)
        tool_name = scoped_operation_name("youtrack", self.youtrack_grant.id, SETTLE_OPERATION)
        fingerprint = hashlib.sha256(f"{tool_name}:{serialized}".encode()).hexdigest()
        async with self.database.sessions.begin() as db:
            db.add(Turn(
                id="later-settle", session_id="session", actor_id="owner", model=self.settings.default_model,
                status="completed", request_key="later-settle", request_fingerprint="later-settle",
                prompt=self.security.seal("later"), workflow_id="later-settle", connections="[]",
                result_accepted=True, result_fingerprint="later-result",
            ))
            await db.flush()
            db.add(Effect(
                id="later-effect", session_id="session", turn_id="later-settle", actor_id="owner",
                tool_name=tool_name, arguments=self.security.seal(serialized), fingerprint=fingerprint,
                state="confirmed", resolution=self.security.seal(evidence.model_dump_json()),
                created_at="2026-12-16T01:00:00+00:00", settled_at="2026-12-16T01:00:00+00:00",
            ))
        with self.assertRaisesRegex(PermissionError, "newer settlement conflicts"):
            await self.confirm(submission_id)
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, "later-effect")
            await db.delete(row)
            row = await db.get(Effect, effect_id)
            row.state = "failed"
        with self.assertRaisesRegex(PermissionError, "confirmed Review-only settle effect"):
            await self.confirm(submission_id)
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, effect_id)
            row.state = "confirmed"
            row.resolution = original
        async with self.database.sessions.begin() as db:
            await db.delete(await db.get(TargetClaim, fence))
        with self.assertRaisesRegex(PermissionError, "claim fence"):
            await self.confirm(submission_id)

    async def test_rejects_corrupted_source_fence_and_claim_receipt(self):
        submission_id, _, fence = await self.accepted_review_settlement()
        async with self.database.sessions.begin() as db:
            claim = await db.get(TargetClaim, fence)
            original_digests = claim.digests
            claim.digests = json.dumps([{"digest": "0" * 64, "effect": "write"}])
        with self.assertRaisesRegex(PermissionError, "claim fence"):
            await self.confirm(submission_id)
        async with self.database.sessions.begin() as db:
            claim = await db.get(TargetClaim, fence)
            claim.digests = original_digests
        async with self.database.sessions() as db:
            claim_rows = list(await db.scalars(select(Effect).where(
                Effect.session_id == "session", Effect.turn_id == "turn",
                Effect.tool_name == scoped_operation_name("youtrack", self.youtrack_grant.id, "youtrack_issue_claim"),
                Effect.state == "confirmed",
            )))
        claim_row = claim_rows[0]
        async with self.database.sessions() as db:
            original_resolution = claim_row.resolution
        claim_evidence = load_evidence(self.database, await self._effect(claim_row.id))
        claim_evidence.readbacks[-1]["comment_id"] = "7-99"
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, claim_row.id)
            row.resolution = self.security.seal(claim_evidence.model_dump_json())
        with self.assertRaisesRegex(PermissionError, "original same-turn YouTrack claim"):
            await self.confirm(submission_id)
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, claim_row.id)
            row.resolution = original_resolution

    async def test_rejects_missing_origin_and_immutable_repair_binding(self):
        submission_id, _, _ = await self.accepted_review_settlement()
        async with self.database.sessions() as db:
            origin = await db.get(
                AcceptanceRecord,
                next(
                    record.id for record in list(await db.scalars(select(AcceptanceRecord).where(
                        AcceptanceRecord.submission_id == submission_id,
                        AcceptanceRecord.kind == "origin",
                    )))
                ),
            )
        original_get = self.service.objects.get

        async def missing(candidate):
            if candidate == origin.object_id:
                raise FileNotFoundError(candidate)
            return await original_get(candidate)
        with patch.object(self.service.objects, "get", new=missing), \
                self.assertRaises(PermissionError):
            await self.confirm(submission_id)

    @unittest.skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_accepts_real_settlement_writer_and_answer_publication(self):
        submission_id = await self.accepted_direct()
        args = await self.prepare_settlement_graph(submission_id)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "settle")).request_key = f"youtrack-settlement:{submission_id}"
        scope, grant = self.settlement_scope, self.youtrack_grant
        path = f"/api/issues/{ISSUE}"
        state = {
            "State": {"name": "In Progress"}, "Agent": "taskonaut",
            "Agent Session": "session", "Agent Host": "qa-taskonaut",
        }
        comments = [{
            "id": CLAIM_COMMENT, "created": 1, "updated": None, "deleted": False,
            "text": "## Взял\n\n- **Кто:** taskonaut, сессия `session`, `qa-taskonaut`",
        }]
        activities, transitions = [], []

        def request(method, url, params, body):
            if method == "GET":
                if url == "/api/issues":
                    return []
                if url == path + "/comments":
                    return comments
                if url == path + "/activities":
                    return activities
                if url.startswith(path + "/comments/"):
                    comment_id = url.rsplit("/", 1)[-1]
                    return next(row for row in comments if row["id"] == comment_id)
                self.assertEqual(url, path)
                return {
                    "id": ISSUE, "idReadable": "TSK-9", "project": {"id": PROJECT},
                    "summary": "Needle", "description": "Body", "created": 1, "updated": 100,
                    "customFields": [
                        {"name": name, "value": value, "projectCustomField": {"field": {"id": name}}}
                        for name, value in state.items()
                    ],
                }
            self.assertEqual(method, "POST")
            timestamp = 10 + len(activities)
            event = {"id": f"9-{timestamp}", "timestamp": timestamp}
            if url == path + "/comments":
                row = {
                    "id": f"7-{timestamp}", "created": timestamp, "updated": None,
                    "deleted": False, "text": body["text"],
                }
                comments.append(row)
                activities.append({
                    **event, "$type": "CommentActivityItem", "added": [row],
                    "target": {"id": row["id"]}, "removed": [],
                })
                return row
            if url == path:
                state.update({field["name"]: field["value"] for field in body["customFields"]})
                return None
            self.assertEqual(url, "/api/commands")
            self.assertEqual(body["issues"], [{"id": ISSUE}])
            destination = body["query"].removeprefix("State: ")
            transitions.append(destination)
            state["State"] = {"name": destination}
            activities.append({**event, "field": {"id": "State"}, "added": [state["State"]]})
            return None

        host = HostInvocation(
            scope.root_run_id, f"visit_{scope.graph.visit}", scope.turn_id,
            scoped_operation_name("youtrack", grant.id, "youtrack_issue_settle"), args,
        )
        with patch("agent_workspace.youtrack.transport.http_transport", return_value=request):
            result = await self.connections.execution.tool(
                scope, grant, "youtrack_issue_settle", args, host_invocation=host,
            )
        self.assertEqual(transitions, ["Review"])
        self.assertEqual(result, self.response())
        async with self.database.sessions() as db:
            _admission, definition, _routes = await self.database.graphs.definition_for(db, "settle")
            node = definition.node("settle")
        terminal = self.database.graphs.deterministic_result(node, result)
        self.assertEqual(terminal.data, result)
        await self.seed_visit_output(terminal)
        accepted = await self.database.answers.save_result(
            scope, conversation='{"messages":[]}', output=terminal.summary,
            workspace=None, usage={}, deferred=False, checkpoint_workspace=False,
        )
        self.assertTrue(accepted)
        await self.database.answers.settle("settle")
        proof = await self.confirm(submission_id)
        self.assertEqual(proof.receipt, result)
        self.assertEqual(proof.submission_comment_id, result["comment_id"])
        self.assertEqual(proof.merge.merge_commit_sha, MERGE)

    async def test_rejects_conflicting_settlement_input_and_output_messages(self):
        submission_id, _, _ = await self.accepted_review_settlement()
        async with self.database.sessions() as db:
            message = await db.scalar(select(Message).where(Message.identity == "answer:settle"))
            original = (
                message.session_id, message.turn_id, message.author_id,
                message.role, message.content, message.identity,
            )
        cases = (
            ("user role", lambda row: setattr(row, "role", "user"),
             "conflicting input metadata"),
            ("system role", lambda row: setattr(row, "role", "system"),
             "conflicting input metadata"),
            ("author", lambda row: setattr(row, "author_id", "owner"),
             "conflicting input metadata"),
            ("identity", lambda row: setattr(row, "identity", "user:settle"),
             "conflicting input metadata"),
            ("content", lambda row: setattr(row, "content", self.security.seal("other output")),
             "retained terminal result"),
        )
        for name, mutate, message_regex in cases:
            async with self.database.sessions.begin() as db:
                row = await db.scalar(select(Message).where(Message.turn_id == "settle"))
                (row.session_id, row.turn_id, row.author_id,
                 row.role, row.content, row.identity) = original
                mutate(row)
            with self.subTest(name=name), self.assertRaisesRegex(PermissionError, message_regex):
                await self.confirm(submission_id)
        async with self.database.sessions.begin() as db:
            row = await db.scalar(select(Message).where(Message.turn_id == "settle"))
            row.session_id, row.turn_id, row.author_id, row.role, row.content, row.identity = original
            db.add(Message(
                session_id="session", turn_id="settle", author_id="owner", role="user",
                content=self.security.seal("conflicting input"), identity="user:settle",
            ))
        with self.assertRaisesRegex(PermissionError, "one canonical assistant output"):
            await self.confirm(submission_id)
        async with self.database.sessions.begin() as db:
            await db.delete(await db.scalar(select(Message).where(Message.identity == "user:settle")))
            row = await db.scalar(select(Message).where(Message.turn_id == "settle"))
            row.content = self.security.seal("conflicting output")
        with self.assertRaisesRegex(PermissionError, "retained terminal result"):
            await self.confirm(submission_id)
        async with self.database.sessions.begin() as db:
            row = await db.scalar(select(Message).where(Message.turn_id == "settle"))
            row.session_id, row.turn_id, row.author_id, row.role, row.content, row.identity = original
            (await db.get(Turn, "settle")).result = self.security.seal("other result")
        with self.assertRaisesRegex(PermissionError, "retained terminal result"):
            await self.confirm(submission_id)

    async def test_accepts_changed_settlement_wording_from_retained_output(self):
        submission_id, _, _ = await self.accepted_review_settlement()
        changed = "Reworded answer retained from the original settlement run."
        await self.seed_visit_output(NodeResult(
            outcome="success", summary=changed, data=self.response(),
        ))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "settle")).result = self.security.seal(changed)
            message = await db.scalar(select(Message).where(Message.turn_id == "settle"))
            message.content = self.security.seal(changed)
        proof = await self.confirm(submission_id)
        self.assertEqual(proof.receipt, self.response())

    async def test_rejects_altered_retained_result_data_digest_and_node(self):
        submission_id, _, _ = await self.accepted_review_settlement()
        await self.seed_visit_output(NodeResult(
            outcome="success", summary=HISTORICAL_SUMMARY,
            data={**self.response(), "state": "Done"},
        ))
        with self.assertRaisesRegex(PermissionError, "does not match the confirmed readback"):
            await self.confirm(submission_id)
        await self.seed_visit_output(NodeResult(
            outcome="error", summary=HISTORICAL_SUMMARY, data=self.response(),
        ))
        with self.assertRaisesRegex(PermissionError, "not successful"):
            await self.confirm(submission_id)
        await self.seed_visit_output(NodeResult(
            outcome="success", summary=HISTORICAL_SUMMARY, data=self.response(),
        ))
        async with self.database.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("settle", 1))
            visit.output = self.security.seal(NodeResult(
                outcome="success", summary="tampered", data=self.response(),
            ).model_dump_json())
        with self.assertRaisesRegex(PermissionError, "integrity verification"):
            await self.confirm(submission_id)
        await self.seed_visit_output(NodeResult(
            outcome="success", summary=HISTORICAL_SUMMARY, data=self.response(),
        ))
        async with self.database.sessions.begin() as db:
            (await db.get(AgentGraphVisit, ("settle", 1))).node_id = "foreign"
        with self.assertRaisesRegex(PermissionError, "foreign graph node"):
            await self.confirm(submission_id)


if __name__ == "__main__":
    unittest.main()
