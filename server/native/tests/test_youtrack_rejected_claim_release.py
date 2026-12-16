"""A later owner turn may release only an independently rejected root claim."""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from unittest import skipUnless
from unittest.mock import AsyncMock, patch

from native.tests.test_youtrack_direct_goal_settlement import (
    CLAIM_COMMENT,
    ISSUE,
    PROJECT,
    DirectGoalSettlement,
)

from taskonaut.acceptance import evaluate_acceptance
from taskonaut.acceptance_models import AcceptanceDispatch, AcceptanceSubmission
from taskonaut.acceptance_service import ReviewOpinion
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    DeterministicNode,
    GraphResultReceipt,
    LiteralBinding,
    NodeResult,
    ResultContract,
    ResultEvidenceRequirement,
    ResultReason,
    persisted_content_digest,
)
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphRun, AgentGraphVisit
from taskonaut.agent_graph_result import contract_digest
from taskonaut.connections import scoped_operation_name
from taskonaut.connector_effects import (
    ConnectorBinding,
    ConnectorDispatch,
    ConnectorEvidence,
    ConnectorObservation,
    ConnectorStep,
    load_evidence,
)
from taskonaut.delegation_models import DelegatedSession
from taskonaut.goal_models import Goal
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Effect, Event, Session, Turn
from taskonaut.product_connector_execution import HostInvocation


class RejectedClaimRelease(DirectGoalSettlement):
    async def pre_submission_blocked(self, *, submit_tool=True):
        binding = ConnectorBinding(
            scope=self.scope, operation="youtrack_issue_claim", grant_id=self.youtrack_grant.id,
            run_id="turn:visit:1", call_id="visit_1", input_id="turn",
        )
        await self.seed_claim(effect_id=binding.effect_id())
        node = AgentNode(
            id="worker", label="Worker", outcomes=("blocked", "done"),
            selection=ModelSelection(model="test"), instructions="Work.",
            tools=(BuiltinToolRef(name="get_goal"),) + (
                (BuiltinToolRef(name="submit_acceptance_candidate"),) if submit_tool else ()
            ),
        )
        definition = AgentGraphDefinition(
            id="worker-graph", name="Worker", entry_node_id="worker", nodes=(node,),
            edges=tuple(AgentEdge(id=f"{outcome}-end", source_node_id="worker",
                                  on_outcome=outcome, target_node_id=None)
                        for outcome in node.outcomes),
        )
        routes = self.database.graphs.route_pins(definition)
        output = NodeResult(outcome="blocked", summary="Blocked.").model_dump_json()
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.status, turn.result_accepted, turn.result_fingerprint = "completed", True, "origin"
            (await db.get(Goal, "session")).status = "blocked"
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id=definition.id, revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=self.database.graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="worker", visit=1, transitions=1, state="completed"))
            db.add(AgentGraphVisit(
                turn_id="turn", ordinal=1, node_id="worker", output=self.security.seal(output),
                output_digest=persisted_content_digest(output), conversation_ref="conversation",
            ))
        await self.add_settlement_turn()

    async def failed_not_sent(self, *, node_operation="gitlab_create_commit"):
        binding = ConnectorBinding(
            scope=self.scope, operation="youtrack_issue_claim", grant_id=self.youtrack_grant.id,
            run_id="turn:visit:1", call_id="visit_1", input_id="turn",
        )
        await self.seed_claim(effect_id=binding.effect_id())
        node = DeterministicNode(
            id="commit", label="Commit", operation=node_operation, grant_id="grant",
            outputs=("id",), outcomes=("success", "blocked"), error_outcome="blocked",
        )
        definition = AgentGraphDefinition(
            id="failed-commit-graph", name="Failed commit", entry_node_id="commit", nodes=(node,),
            edges=(
                AgentEdge(id="commit-done", source_node_id="commit", on_outcome="success",
                          target_node_id=None),
                AgentEdge(id="commit-blocked", source_node_id="commit", on_outcome="blocked",
                          target_node_id=None),
            ),
        )
        graphs = self.database.graphs
        routes = graphs.route_pins(definition)
        args = {
            "project_id": "1", "start_sha": "a" * 40, "commit_message": "Change",
            "actions": [{"action": "update", "file_path": "file", "content": "x"}],
        }
        serialized = json.dumps(args, sort_keys=True, default=str)
        tool_name = scoped_operation_name("gitlab", "grant", "gitlab_create_commit")
        commit_binding = ConnectorBinding(
            scope=self.scope, operation="gitlab_create_commit", grant_id="grant",
            run_id="turn:visit:2", call_id="visit_2", input_id="turn",
        )
        evidence = ConnectorEvidence(
            binding=commit_binding, requester_auth_version=1, requester_role="admin",
            phase="reserved",
            readbacks=[None],
            observations=[ConnectorObservation(
                outcome="not_dispatched", basis="stale_before_image",
                observed_at="2026-12-15T10:01:01+00:00",
            )],
        )
        find_name = scoped_operation_name(
            "youtrack", self.youtrack_grant.id, "youtrack_issue_find_or_create",
        )
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.status, turn.result_accepted, turn.result_fingerprint = "failed", None, None
            (await db.get(Goal, "session")).status = "blocked"
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id=definition.id, revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="commit", visit=2, transitions=1, state="blocked"))
            db.add(AgentGraphVisit(
                turn_id="turn", ordinal=2, node_id="commit",
                started_at=datetime.now(UTC).isoformat(),
            ))
            db.add(Effect(
                id="find-effect", session_id="session", turn_id="turn", actor_id="owner",
                tool_name=find_name, arguments=self.security.seal("{}"), fingerprint="find",
                state="confirmed", created_at="2026-12-15T09:59:00+00:00",
                settled_at="2026-12-15T09:59:01+00:00",
            ))
            db.add(Effect(
                id=commit_binding.effect_id(), session_id="session", turn_id="turn", actor_id="owner",
                tool_name=tool_name, arguments=self.security.seal(serialized),
                fingerprint=hashlib.sha256(f"{tool_name}:{serialized}".encode()).hexdigest(),
                state="not_dispatched", resolution=self.security.seal(evidence.model_dump_json()),
                created_at="2026-12-15T10:01:00+00:00",
                settled_at="2026-12-15T10:01:01+00:00",
            ))
        await self.add_settlement_turn()
        return commit_binding.effect_id()

    async def test_failed_not_dispatched_commit_releases_exact_claim(self):
        await self.failed_not_sent()
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)
        with self.assertRaises(PermissionError):
            await self.release("9-8")

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_failed_not_dispatched_private_stop_writer(self):
        await self.failed_not_sent()
        await self.private_stop_writer()

    async def test_failed_root_without_withheld_commit_refuses_release(self):
        effect_id = await self.failed_not_sent()
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, effect_id)
            await db.delete(row)
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_failed_root_refuses_sent_or_unsettled_commit(self):
        effect_id = await self.failed_not_sent()
        for state in ("confirmed", "failed", "pending"):
            async with self.database.sessions.begin() as db:
                (await db.get(Effect, effect_id)).state = state
            with self.subTest(state=state), self.assertRaises(PermissionError):
                await self.release()

    async def test_failed_root_refuses_competing_post_claim_effect(self):
        await self.failed_not_sent()
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id="competing", session_id="session", turn_id="turn", actor_id="owner",
                tool_name="youtrack_yt_issue_comment", arguments=self.security.seal("{}"),
                fingerprint="competing", state="confirmed",
                created_at="2026-12-15T10:02:00+00:00",
                settled_at="2026-12-15T10:02:01+00:00",
            ))
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_failed_root_refuses_uncertain_descendant_work(self):
        await self.failed_not_sent()
        async with self.database.sessions.begin() as db:
            db.add(Session(id="child", owner_id="owner", model="test", visibility="private",
                           surface="web", status="idle"))
            await db.flush()
            db.add(Turn(id="child-turn", session_id="child", actor_id="owner", model="test",
                        status="completed", request_key="child", request_fingerprint="child",
                        prompt=self.security.seal("work"), workflow_id="child"))
            await db.flush()
            db.add(DelegatedSession(
                session_id="child", parent_session_id="session", parent_turn_id="turn",
                initial_turn_id="child-turn", actor_id="owner", tool_call_id="delegate",
                fingerprint="child", grants=self.security.seal("{}"), depth=1,
                name="Child", avatar=0,
            ))
            db.add(Effect(
                id="child-effect", session_id="child", turn_id="child-turn", actor_id="owner",
                tool_name="unknown", arguments=self.security.seal("{}"),
                fingerprint="child", state="failed",
                created_at="2026-12-15T09:58:00+00:00",
            ))
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(Effect, "child-effect")).state = "not_dispatched"
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)

    async def test_failed_root_refuses_submission_history(self):
        await self.failed_not_sent()
        async with self.database.sessions.begin() as db:
            db.add(AcceptanceSubmission(
                id="historical", session_id="session", turn_id="turn",
                input_id="historical", generation=0, object_id="object",
            ))
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_failed_root_allows_confirmed_pre_claim_descendant(self):
        await self.failed_not_sent()
        async with self.database.sessions.begin() as db:
            db.add(Session(id="child", owner_id="owner", model="test", visibility="private",
                           surface="web", status="idle"))
            await db.flush()
            db.add(Turn(id="child-turn", session_id="child", actor_id="owner", model="test",
                        status="completed", request_key="child", request_fingerprint="child",
                        prompt=self.security.seal("work"), workflow_id="child"))
            await db.flush()
            db.add(DelegatedSession(
                session_id="child", parent_session_id="session", parent_turn_id="turn",
                initial_turn_id="child-turn", actor_id="owner", tool_call_id="delegate",
                fingerprint="child", grants=self.security.seal("{}"), depth=1,
                name="Child", avatar=0,
            ))
            db.add(Effect(
                id="child-effect", session_id="child", turn_id="child-turn", actor_id="owner",
                tool_name="unknown", arguments=self.security.seal("{}"),
                fingerprint="child", state="confirmed",
                created_at="2026-12-15T09:58:00+00:00",
            ))
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)

    async def test_failed_root_refuses_wrong_owner_session_goal_or_generation(self):
        await self.failed_not_sent()
        cases = (
            ("private session", lambda: self._set_session_visibility("shared")),
            ("goal status", lambda: self._set_goal_status("active")),
            ("goal generation", lambda: self._bump_goal_generation()),
            ("goal source", lambda: self._set_goal_source()),
            ("goal review summary", lambda: self._set_acceptance_summary("summary")),
        )
        for label, mutate in cases:
            await mutate()
            with self.subTest(label=label), self.assertRaises(PermissionError):
                await self.release()
            await self._restore_failed_fixture()
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)

    async def test_failed_root_refuses_unproven_commit_evidence(self):
        effect_id = await self.failed_not_sent()
        async with self.database.sessions() as db:
            row = await db.get(Effect, effect_id)
            original = row.resolution
            original_evidence = load_evidence(self.database, row)

        def changed(**updates):
            return original_evidence.model_copy(update=updates)

        cases = {
            "phase": changed(phase="dispatch_claimed"),
            "dispatch": changed(dispatch=ConnectorDispatch(
                method="POST", path="/projects/1/repository/commits", payload={},
                before={}, desired={}, claimed_at="2026-12-15T10:01:00+00:00",
            )),
            "acknowledgement": changed(acknowledgement={"id": "a" * 40}),
            "host result": changed(host_result={"value": {"id": "a" * 40}}),
            "missing readback": changed(readbacks=[]),
            "extra readback": changed(readbacks=[None, None]),
            "provider readback": changed(readbacks=[{"id": "a" * 40}]),
            "manual intervention": changed(manual=[{"action": "resolve"}]),
            "retained progress": changed(progress=[ConnectorStep(
                name="comment", method="POST", path="/comments", payload={},
                claimed_at="2026-12-15T10:01:00+00:00",
            )]),
            "confirmed observation": changed(observations=[ConnectorObservation(
                outcome="confirmed", basis="current_state",
                observed_at="2026-12-15T10:01:01+00:00",
            )]),
            "refused basis": changed(observations=[ConnectorObservation(
                outcome="not_dispatched", basis="refused",
                observed_at="2026-12-15T10:01:01+00:00",
            )]),
            "missing observation": changed(observations=[]),
            "duplicate observation": changed(observations=[
                *original_evidence.observations, *original_evidence.observations,
            ]),
        }
        for label, evidence in cases.items():
            async with self.database.sessions.begin() as db:
                row = await db.get(Effect, effect_id)
                row.resolution = self.security.seal(evidence.model_dump_json())
            with self.subTest(label=label), self.assertRaises(PermissionError):
                await self.release()
            async with self.database.sessions.begin() as db:
                (await db.get(Effect, effect_id)).resolution = original
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)

    async def test_failed_root_refuses_unbound_commit_receipt_identity(self):
        effect_id = await self.failed_not_sent()
        async with self.database.sessions() as db:
            row = await db.get(Effect, effect_id)
            original_resolution = row.resolution
            original_fingerprint = row.fingerprint
            original_state = row.state
            original_evidence = load_evidence(self.database, row)

        binding = original_evidence.binding
        scope = binding.scope
        cases = {
            "call identity": original_evidence.model_copy(update={
                "binding": binding.model_copy(update={"call_id": "visit_9"}),
            }),
            "grant identity": original_evidence.model_copy(update={
                "binding": binding.model_copy(update={"grant_id": "other"}),
            }),
            "scope turn": original_evidence.model_copy(update={
                "binding": binding.model_copy(update={
                    "scope": replace(scope, turn_id="other"),
                }),
            }),
            "scope visibility": original_evidence.model_copy(update={
                "binding": binding.model_copy(update={
                    "scope": replace(scope, visibility="shared"),
                }),
            }),
            "goal generation": original_evidence.model_copy(update={
                "binding": binding.model_copy(update={
                    "scope": replace(scope, goal_generation=2),
                }),
            }),
            "requester role": original_evidence.model_copy(update={"requester_role": "user"}),
        }
        for label, evidence in cases.items():
            async with self.database.sessions.begin() as db:
                row = await db.get(Effect, effect_id)
                row.resolution = self.security.seal(evidence.model_dump_json())
            with self.subTest(label=label), self.assertRaises(PermissionError):
                await self.release()
            async with self.database.sessions.begin() as db:
                (await db.get(Effect, effect_id)).resolution = original_resolution
        async with self.database.sessions.begin() as db:
            (await db.get(Effect, effect_id)).fingerprint = "0" * 64
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, effect_id)
            row.fingerprint, row.state = original_fingerprint, original_state
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)

    async def test_failed_root_refuses_unblocked_or_ambiguous_graph(self):
        await self.failed_not_sent()
        async with self.database.sessions.begin() as db:
            (await db.get(AgentGraphRun, "turn")).state = "active"
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(AgentGraphRun, "turn")).state = "blocked"
        async with self.database.sessions() as db:
            visit = await db.get(AgentGraphVisit, ("turn", 2))
            original_output_digest = visit.output_digest
        async with self.database.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("turn", 2))
            visit.output, visit.output_digest = self.security.seal(
                NodeResult(outcome="blocked", summary="Blocked.").model_dump_json()
            ), persisted_content_digest(
                NodeResult(outcome="blocked", summary="Blocked.").model_dump_json()
            )
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("turn", 2))
            visit.output, visit.output_digest = None, original_output_digest
            db.add(AgentGraphVisit(
                turn_id="turn", ordinal=3, node_id="commit",
                started_at=datetime.now(UTC).isoformat(),
            ))
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_failed_root_refuses_unsupported_commit_graph_node(self):
        await self.failed_not_sent(node_operation="gitlab_update_merge_request")
        with self.assertRaises(PermissionError):
            await self.release()

    async def _restore_failed_fixture(self):
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "session")).visibility = "private"
            goal = await db.get(Goal, "session")
            goal.status, goal.generation, goal.source_turn_id = "blocked", 1, "turn"
            goal.acceptance_summary = None

    async def _set_session_visibility(self, visibility):
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "session")).visibility = visibility

    async def _set_goal_status(self, status):
        async with self.database.sessions.begin() as db:
            (await db.get(Goal, "session")).status = status

    async def _bump_goal_generation(self):
        async with self.database.sessions.begin() as db:
            (await db.get(Goal, "session")).generation += 1

    async def _set_goal_source(self):
        async with self.database.sessions.begin() as db:
            (await db.get(Goal, "session")).source_turn_id = "settle"

    async def _set_acceptance_summary(self, summary):
        async with self.database.sessions.begin() as db:
            (await db.get(Goal, "session")).acceptance_summary = summary

    async def test_pre_submission_blocked_root_allows_exact_claim(self):
        await self.pre_submission_blocked()
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)
        with self.assertRaises(PermissionError):
            await self.release("9-8")

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_pre_submission_blocked_private_stop_writer(self):
        await self.pre_submission_blocked()
        await self.private_stop_writer()

    async def test_pre_submission_refuses_unverified_or_competing_work(self):
        await self.pre_submission_blocked()
        async with self.database.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            original_digest = visit.output_digest
            visit.output_digest = "0" * 64
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(AgentGraphVisit, ("turn", 1))).output_digest = original_digest
            (await db.get(AgentGraphRun, "turn")).state = "active"
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(AgentGraphRun, "turn")).state = "completed"
            db.add(Effect(id="uncertain", session_id="session", turn_id="turn", actor_id="owner",
                          tool_name="unknown", arguments=self.security.seal("{}"),
                          fingerprint="unknown", state="pending"))
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(Effect, "uncertain")).state = "confirmed"
            db.add(Turn(id="competing", session_id="session", actor_id="owner", model="test",
                        status="queued", request_key="competing", request_fingerprint="competing",
                        prompt=self.security.seal("work"), workflow_id="competing"))
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_pre_submission_requires_an_engineering_goal_without_a_summary(self):
        await self.pre_submission_blocked()
        async with self.database.sessions.begin() as db:
            (await db.get(Goal, "session")).acceptance_summary = ""
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, "session")
            goal.acceptance_summary = None
            goal.contract_terms = None
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_pre_submission_refuses_wrong_outcome(self):
        await self.pre_submission_blocked()
        async with self.database.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            output = NodeResult(outcome="done", summary="Done.").model_dump_json()
            visit.output, visit.output_digest = self.security.seal(output), persisted_content_digest(output)
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_pre_submission_refuses_missing_submit_tool(self):
        await self.pre_submission_blocked(submit_tool=False)
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_pre_submission_refuses_multiple_terminals(self):
        await self.pre_submission_blocked()
        async with self.database.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            db.add(AgentGraphVisit(
                turn_id="turn", ordinal=2, node_id=visit.node_id, output=visit.output,
                output_digest=visit.output_digest, conversation_ref=visit.conversation_ref,
            ))
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_pre_submission_refuses_uncertain_delegated_work(self):
        await self.pre_submission_blocked()
        async with self.database.sessions.begin() as db:
            db.add(Session(id="child", owner_id="owner", model="test", visibility="private",
                           surface="web", status="idle"))
            await db.flush()
            db.add(Turn(id="child-turn", session_id="child", actor_id="owner", model="test",
                        status="completed", request_key="child", request_fingerprint="child",
                        prompt=self.security.seal("work"), workflow_id="child"))
            await db.flush()
            db.add(DelegatedSession(session_id="child", parent_session_id="session", parent_turn_id="turn",
                                    initial_turn_id="child-turn", actor_id="owner", tool_call_id="delegate",
                                    fingerprint="child", grants=self.security.seal("{}"),
                                    depth=1, name="Child", avatar=0))
            db.add(Effect(id="child-effect", session_id="child", turn_id="child-turn", actor_id="owner",
                          tool_name="unknown", arguments=self.security.seal("{}"),
                          fingerprint="child", state="failed"))
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(Effect, "child-effect")).state = "not_dispatched"
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)

    async def test_pre_submission_refuses_historical_submission(self):
        await self.pre_submission_blocked()
        async with self.database.sessions.begin() as db:
            db.add(AcceptanceSubmission(id="historical", session_id="session", turn_id="turn",
                                        input_id="historical", generation=0, object_id="object"))
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_pre_submission_result_receipt_must_be_satisfied(self):
        await self.pre_submission_blocked()
        async with self.database.sessions.begin() as db:
            admission = await db.get(AgentGraphAdmission, "turn")
            contract = ResultContract(version=1, terminal_edges=("blocked-end",),
                                      evidence=(ResultEvidenceRequirement(kind="revision"),))
            policy = {"manifest_digest": admission.manifest_digest}
            receipt = GraphResultReceipt(
                run_id="turn", visit=1, terminal_edge="blocked-end", state="satisfied",
                contract_digest=contract_digest(contract), manifest_digest=admission.manifest_digest,
                policy=policy, policy_digest=hashlib.sha256(
                    json.dumps(policy, sort_keys=True, separators=(",", ":")).encode(),
                ).hexdigest(), contract=contract, evaluated_at=datetime.now(UTC).isoformat(),
            )
            event = Event(session_id="session", turn_id="turn", kind="graph_result",
                          identity="graph-result:turn:root", content=self.security.seal(receipt.model_dump_json()))
            db.add(event)
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)
        async with self.database.sessions.begin() as db:
            event = await db.get(Event, event.id)
            receipt = receipt.model_copy(update={
                "state": "unsatisfied",
                "reasons": (ResultReason(requirement="evidence", code="missing", message="Missing."),),
            })
            event.content = self.security.seal(receipt.model_dump_json())
        with self.assertRaises(PermissionError):
            await self.release()

    async def rejected(self, *, clean_gaps=False):
        submission = await self.submit()
        reviewer = await self.open_review(submission)
        await self.finish_review(reviewer, ReviewOpinion(outcome="changes_requested", reason="Fix it."))
        binding = ConnectorBinding(
            scope=self.scope, operation="youtrack_issue_claim", grant_id=self.youtrack_grant.id,
            run_id="turn:visit:1", call_id="visit_1", input_id="turn",
        )
        await self.seed_claim(effect_id=binding.effect_id())
        def evaluate(*args, **kwargs):
            decision = evaluate_acceptance(*args, **kwargs)
            if clean_gaps:
                decision = decision.model_copy(update={
                    "gaps": tuple(gap for gap in decision.gaps if gap.code not in {
                        "independent_review_missing", "delivery_merge_missing",
                    }),
                })
            return decision

        with patch("taskonaut.acceptance_service.evaluate_acceptance", side_effect=evaluate):
            self.assertTrue(await self.service.advance(submission))
        await self.add_settlement_turn()
        return submission

    async def release(self, issue=ISSUE):
        return await self.connections.execution._confirmed_tracker_issue(
            self.settlement_scope, self.youtrack_grant,
            {"issue_id": issue, "project": PROJECT}, action="youtrack_issue_stop",
        )

    async def failed_review(self, *, opinion=False):
        submission = await self.submit()
        reviewer = await self.open_review(submission)
        if opinion:
            await self.finish_review(reviewer, ReviewOpinion(outcome="accepted", reason="An opinion exists."))
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "review")
            turn.status, turn.result_accepted = "failed", None
            (await db.get(Session, "reviewer")).active_turn = None
            db.add(DelegatedSession(
                session_id="reviewer", parent_session_id="session", parent_turn_id="turn",
                initial_turn_id="review", actor_id="owner", tool_call_id=f"acceptance:{submission}",
                fingerprint="review", grants=self.security.seal("{}"), depth=1, name="Review", avatar=0,
            ))
        binding = ConnectorBinding(
            scope=self.scope, operation="youtrack_issue_claim", grant_id=self.youtrack_grant.id,
            run_id="turn:visit:1", call_id="visit_1", input_id="turn",
        )
        await self.seed_claim(effect_id=binding.effect_id())
        await self.database.goals.block_acceptance(submission, "reviewer failed")
        await self.add_settlement_turn()
        return submission

    async def test_rejected_root_claim_release(self):
        submission = await self.rejected()
        async with self.database.sessions() as db:
            final = await self.service.final(db, submission)
            self.assertIn("review_changes_requested", [gap.code for gap in final.gaps])
        result = await self.release()
        self.assertEqual(result["comment_id"], CLAIM_COMMENT)
        with self.assertRaises(PermissionError):
            await self.release("9-8")

    async def test_rejected_root_accepts_decision_without_secondary_gaps(self):
        submission = await self.rejected(clean_gaps=True)
        async with self.database.sessions() as db:
            final = await self.service.final(db, submission)
            self.assertEqual([gap.code for gap in final.gaps], ["review_changes_requested"])
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)

    async def test_failed_review_without_opinion_allows_explicit_release(self):
        submission = await self.failed_review()
        async with self.database.sessions() as db:
            final = await self.service.final(db, submission)
            self.assertEqual([gap.code for gap in final.gaps], ["acceptance_infrastructure_failed"])
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(Turn, "review")).status, "failed")

    async def test_failed_review_with_opinion_refuses_release(self):
        await self.failed_review(opinion=True)
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_infrastructure_failure_needs_failed_assigned_review(self):
        submission = await self.failed_review()
        for status in ("completed", "stopped", "running"):
            async with self.database.sessions.begin() as db:
                (await db.get(Turn, "review")).status = status
            with self.subTest(status=status), self.assertRaises(PermissionError):
                await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "review")).status = "failed"
            (await db.get(DelegatedSession, "reviewer")).tool_call_id = "acceptance:other"
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(DelegatedSession, "reviewer")).tool_call_id = f"acceptance:{submission}"
            (await db.get(Turn, "review")).result_accepted = True
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_failed_review_refuses_uncertain_effects_and_merge(self):
        submission = await self.failed_review()
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id="uncertain-review", session_id="reviewer", turn_id="review", actor_id="owner",
                tool_name="unknown", arguments=self.security.seal("{}"), fingerprint="unknown",
                state="pending",
            ))
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(Effect, "uncertain-review")).state = "not_dispatched"
            dispatch = await db.get(AcceptanceDispatch, submission)
            dispatch.state = "reviewing"
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(AcceptanceDispatch, submission)).state = "blocked"
            await self.service.record(db, submission, "merge", "receipt", {"outcome": "unknown"})
        with self.assertRaises(PermissionError):
            await self.release()

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_rejected_root_private_stop_writer(self):
        await self.rejected()
        await self.private_stop_writer()

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_failed_review_private_stop_writer(self):
        await self.failed_review()
        await self.private_stop_writer()
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(Turn, "review")).status, "failed")

    async def private_stop_writer(self):
        grant = self.youtrack_grant
        args = {"issue_id": ISSUE, "project": PROJECT}
        node = DeterministicNode(
            id="stop", label="Stop", operation="youtrack_issue_stop", grant_id=grant.id,
            inputs={key: LiteralBinding(value=value) for key, value in args.items()},
            outputs=("state", "comment_id"), outcomes=("success",),
        )
        definition = AgentGraphDefinition(
            id="stop-graph", name="Stop graph", entry_node_id="stop", nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id="stop", on_outcome="success", target_node_id=None),),
        )
        graphs = self.database.graphs
        routes = graphs.route_pins(definition)
        async with self.database.sessions.begin() as db:
            db.add(AgentGraphAdmission(
                turn_id="settle", root_turn_id="settle", graph_id=definition.id, revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="settle", node_id="stop", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(
                turn_id="settle", ordinal=1, node_id="stop", started_at=datetime.now(UTC).isoformat(),
            ))
        async with self.database.sessions() as db:
            graph, _ = await graphs.binding(db, "settle")
        scope = replace(self.settlement_scope, graph=graph)
        state = {"State": {"name": "In Progress"}, "Agent": "taskonaut",
                 "Agent Session": "session", "Agent Host": "qa-taskonaut"}
        comments = [{"id": CLAIM_COMMENT, "created": 1, "updated": None, "deleted": False,
                     "text": "## Взял\n\n- **Кто:** taskonaut, сессия `session`, `qa-taskonaut`"}]
        writes = []
        path = f"/api/issues/{ISSUE}"

        def request(method, url, params, body):
            if method == "GET":
                if url == "/api/issues":
                    return []
                if url == path + "/comments":
                    return comments
                if url.startswith(path + "/comments/"):
                    return next(row for row in comments if url.endswith("/" + row["id"]))
                self.assertEqual(url, path)
                return {"id": ISSUE, "idReadable": "TSK-9", "project": {"id": PROJECT},
                        "summary": "Needle", "description": "Body", "created": 1, "updated": 100,
                        "customFields": [{"name": name, "value": value} for name, value in state.items()]}
            writes.append((method, url))
            if url == "/api/commands":
                self.assertEqual(body["query"], "State: Open")
                state["State"] = {"name": "Open"}
                return None
            if url == path + "/comments":
                row = {"id": "7-11", "created": 20, "updated": None, "deleted": False, "text": body["text"]}
                comments.append(row)
                return row
            if url == path:
                state.update({item["name"]: item["value"] for item in body["customFields"]})
                return None
            self.fail(f"Unexpected write {method} {url}")

        host = HostInvocation(scope.root_run_id, f"visit_{scope.graph.visit}", scope.turn_id,
                              scoped_operation_name("youtrack", grant.id, "youtrack_issue_stop"), args)
        self.assertEqual(writes, [])
        with patch("agent_workspace.youtrack.transport.http_transport", return_value=request):
            result = await self.connections.execution.tool(
                scope, grant, "youtrack_issue_stop", args, host_invocation=host,
            )
        self.assertEqual(result["state"], "Open")
        self.assertIn(("POST", "/api/commands"), writes)
        binding = ConnectorBinding(
            scope=scope, operation="youtrack_issue_stop", grant_id=grant.id,
            run_id=host.run_id, call_id=host.call_id, input_id=host.input_id,
        )
        async with self.database.sessions.begin() as db:
            row = await db.get(Effect, binding.effect_id())
            row.state = "failed"
        async def recover_with_authorization(effect, *args, **kwargs):
            await effect.authorize()
            return result

        with (
            patch("taskonaut.youtrack_claim.recover_stop_operation", new_callable=AsyncMock,
                  side_effect=recover_with_authorization) as recover,
            patch.object(self.connections.execution, "_retain_confirmed_result", new_callable=AsyncMock,
                         return_value=result),
        ):
            recovered = await self.connections.execution.recover_host_result(
                scope, grant, "youtrack_issue_stop", args, host_invocation=host,
            )
            self.assertEqual(recovered, result)
            recover.assert_awaited_once()
            async with self.database.sessions.begin() as db:
                db.add(Effect(
                    id="another-uncertain", session_id="session", turn_id="settle", actor_id="owner",
                    tool_name="unknown", arguments=self.security.seal("{}"), fingerprint="unknown",
                    state="pending",
                ))
            with self.assertRaises(PermissionError):
                await self.connections.execution.recover_host_result(
                    scope, grant, "youtrack_issue_stop", args, host_invocation=host,
                )
            recover.assert_awaited_once()

    async def test_rejected_root_refuses_ambiguous_evidence(self):
        submission = await self.rejected()
        async with self.database.sessions() as db:
            final = await self.service.final(db, submission)
        cases = (
            final.model_copy(update={"pending": True}),
            final.model_copy(update={"outcome": "accepted"}),
            final.model_copy(update={"gaps": ()}),
            final.model_copy(update={"submission_id": "other"}),
        )
        for invalid in cases:
            with (self.subTest(final=invalid), patch.object(self.service, "final", return_value=invalid),
                  self.assertRaises(PermissionError)):
                await self.release()
        async with self.database.sessions.begin() as db:
            dispatch = await db.get(AcceptanceDispatch, submission)
            dispatch.state = "reviewing"
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            dispatch = await db.get(AcceptanceDispatch, submission)
            dispatch.state = "blocked"
            goal = await db.get(Goal, "session")
            goal.generation += 1
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_rejected_root_refuses_uncertain_effect_and_merge(self):
        submission = await self.rejected()
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id="uncertain", session_id="session", turn_id="turn", actor_id="owner",
                tool_name="unknown", arguments=self.security.seal("{}"), fingerprint="unknown",
                state="pending",
            ))
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(Effect, "uncertain")).state = "not_dispatched"
            await self.service.record(db, submission, "merge", "receipt", {"outcome": "unknown"})
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_rejected_root_refuses_changed_owner(self):
        await self.rejected()
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "session")).visibility = "shared"
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_rejected_root_requires_independent_refusal_receipt(self):
        await self.rejected()
        original = self.service.assigned_review

        async def accepted_review(db, submission):
            review, opinion, fingerprint = await original(db, submission)
            return (review.model_copy(update={"outcome": "accepted"}),
                    opinion.model_copy(update={"outcome": "accepted"}), fingerprint)

        with (patch.object(self.service, "assigned_review", side_effect=accepted_review),
              self.assertRaises(PermissionError)):
            await self.release()

    async def test_rejected_root_refuses_other_current_turn_effect(self):
        await self.rejected()
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id="other-current", session_id="session", turn_id="settle", actor_id="owner",
                tool_name="unknown", arguments=self.security.seal("{}"), fingerprint="unknown",
                state="pending",
            ))
        with self.assertRaises(PermissionError):
            await self.release()
