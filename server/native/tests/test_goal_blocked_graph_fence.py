"""A delivery goal stops on one explicitly blocked root graph result.

The fence reads the admitted manifest, the root run/visits and the retained
result receipt. It never keys on a node name, prompt text or a caller convention,
and it leaves ordinary goals, multi-turn graphs, pending acceptance, steering,
new generations and uncertain writes to their existing owners.
"""

import hashlib
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from sqlalchemy import select

from taskonaut.acceptance_contracts import DeliveryAcceptancePolicy, GitAcceptancePolicy
from taskonaut.acceptance_models import AcceptanceDispatch, AcceptanceSubmission
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    EvidenceGateNode,
    GraphArtifactOutput,
    GraphNeed,
    GraphResultReceipt,
    NodeResult,
    ResultContract,
    ResultEvidenceRequirement,
    ResultReason,
    persisted_content_digest,
)
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphRun, AgentGraphVisit
from taskonaut.agent_graph_result import contract_digest
from taskonaut.database import Database, grant_fingerprint
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.goal_models import Goal, GoalTurn
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Base, Effect, Event, Session, Turn, User
from taskonaut.security import Security
from taskonaut.settings import Settings


def worker_graph(outcomes=("done", "blocked"), *, result_contract=None):
    return AgentGraphDefinition(
        id="delivery-graph", name="Delivery graph", entry_node_id="worker",
        nodes=(AgentNode(
            id="worker", label="Worker", outcomes=outcomes,
            selection=ModelSelection(model="test"), instructions="Work carefully.",
        ),),
        edges=tuple(
            AgentEdge(id=f"{outcome}-end", source_node_id="worker", on_outcome=outcome, target_node_id=None)
            for outcome in outcomes
        ),
        result_contract=result_contract,
    )


def retry_graph():
    return AgentGraphDefinition(
        id="retry-graph", name="Retry graph", entry_node_id="worker",
        nodes=(
            AgentNode(id="worker", label="Worker", outcomes=("blocked", "done"),
                      selection=ModelSelection(model="test"), instructions="Work."),
            AgentNode(id="repair", label="Repair", outcomes=("done",),
                      selection=ModelSelection(model="test"), instructions="Repair."),
        ),
        edges=(
            AgentEdge(id="retry", source_node_id="worker", on_outcome="blocked", target_node_id="repair"),
            AgentEdge(id="worker-end", source_node_id="worker", on_outcome="done", target_node_id=None),
            AgentEdge(id="repair-end", source_node_id="repair", on_outcome="done", target_node_id=None),
        ),
    )


def typed_gate_graph(success="approved"):
    return AgentGraphDefinition(
        id="gate-graph", name="Gate graph", entry_node_id="author",
        nodes=(
            AgentNode(id="author", label="Author", outcomes=("ready",), outputs=("plan",),
                      selection=ModelSelection(model="test"), instructions="Author."),
            AgentNode(id="review", label="Review", outcomes=("done",),
                      selection=ModelSelection(model="test"), instructions="Review."),
            EvidenceGateNode(
                id="gate", label="Gate", outcomes=(success, "halt"),
                success_outcome=success, blocked_outcome="halt", subject=("plan",), deciders=("review",),
                required_decisions=1,
            ),
        ),
        edges=(
            AgentEdge(id="author-review", source_node_id="author", on_outcome="ready", target_node_id="review"),
            AgentEdge(id="review-gate", source_node_id="review", on_outcome="done", target_node_id="gate"),
            AgentEdge(id="gate-approved", source_node_id="gate", on_outcome=success, target_node_id=None),
            AgentEdge(id="gate-halt", source_node_id="gate", on_outcome="halt", target_node_id=None),
        ),
        artifact_outputs=(GraphArtifactOutput(id="plan", node_id="author", name="plan.txt", type="text"),),
        needs=(
            GraphNeed(node_id="review", source_node_id="author", artifact_ids=("plan",)),
            GraphNeed(node_id="gate", source_node_id="review", artifact_ids=()),
        ),
    )


def result_contract():
    return ResultContract(
        version=1, terminal_edges=("done-end",),
        evidence=(ResultEvidenceRequirement(kind="acceptance"),),
    )


class GoalBlockedGraphFenceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="goal-blocked-graph-")
        self.addCleanup(directory.cleanup)
        self.security = Security(Fernet.generate_key())
        self.settings = Settings(
            _env_file=None, data_dir=Path(directory.name), database_url="sqlite+aiosqlite:///:memory:",
            product_mode="standalone", database_schema="", default_model="test",
            model_routes=[__import__("taskonaut.inference_routes", fromlist=["InferenceRoute"]).InferenceRoute(
                alias="test", model="test", transport="litellm",
            )],
        )
        self.settings.provision_models(("test",))
        self.database = Database(self.settings, self.security)
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)

    def terms(self, policy):
        if policy == "delivery":
            return EngineeringGoalTerms(
                version=1, allowed_targets=("grant:grant",), allowed_effects=("read",),
                deadline=None, acceptance_phase="source",
                acceptance_policy=DeliveryAcceptancePolicy(
                    grant_id="grant", project_id="1", target_branch="develop",
                ),
            )
        if policy == "git":
            return EngineeringGoalTerms(
                version=1, allowed_targets=("grant:grant",), allowed_effects=("read",),
                deadline=None, acceptance_phase="source",
                acceptance_policy=GitAcceptancePolicy(
                    grant_id="grant", project_id="42", ref="develop", pipeline_source="push",
                ),
            )
        return None

    async def seed(
        self, *, definition, visits, run_state="completed", policy="delivery",
        binding_decision=None, goal_generation=1, binding_generation=1,
        acceptance_summary=None, result_receipt=None,
    ):
        terms = self.terms(policy)
        snapshot = GoalContractSnapshot(
            generation=goal_generation, session_id="session", objective="Ship the change", terms=terms,
        ) if terms is not None else None
        root_created = "2026-12-15T10:00:00+00:00"
        async with self.database.sessions.begin() as db:
            db.add(User(
                id="owner", username="owner", display_name="Owner", password="unused",
                auth_version=1, enabled=True, role="admin",
            ))
            await db.flush()
            db.add(Session(
                id="session", owner_id="owner", model=self.settings.default_model,
                visibility="private", surface="web", status="idle", active_turn=None,
            ))
            await db.flush()
            db.add(Turn(
                id="root", session_id="session", actor_id="owner", request_key="root",
                request_fingerprint="root", prompt=self.security.seal("ship"),
                model=self.settings.default_model, status="completed", result_accepted=True,
                result_fingerprint="root-fp", workflow_id="workflow-root", connections="[]",
                created_at=root_created, finished_at=root_created,
            ))
            await db.flush()
            db.add(Goal(
                session_id="session", owner_id="owner", auth_version=1,
                objective=self.security.seal("Ship the change"), status="active",
                generation=goal_generation, model=self.settings.default_model, connections="[]",
                grants_key=grant_fingerprint([]),
                contract_terms=self.security.seal(terms.model_dump_json()) if terms is not None else None,
                acceptance_summary=(
                    self.security.seal(json.dumps(acceptance_summary)) if acceptance_summary is not None else None
                ),
                source_turn_id="root", created_at="2026-12-15T09:59:00+00:00",
            ))
            await db.flush()
            db.add(GoalTurn(
                turn_id="root", session_id="session", generation=binding_generation,
                contract_snapshot=(
                    self.security.seal(snapshot.model_dump_json()) if snapshot is not None else None
                ),
                decision=binding_decision, settled=False,
            ))
            manifest = definition.model_dump_json()
            routes = self.database.graphs.route_pins(definition)
            manifest_digest = self.database.graphs.manifest_digest(definition, routes)
            db.add(AgentGraphAdmission(
                turn_id="root", root_turn_id="root", graph_id=definition.id, revision=1,
                revision_digest="a" * 64, manifest=manifest, routes=routes,
                manifest_digest=manifest_digest,
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            final_node, final_ordinal = visits[-1][0], len(visits)
            db.add(AgentGraphRun(
                turn_id="root", node_id=final_node, visit=final_ordinal,
                transitions=len(visits), state=run_state,
            ))
            for ordinal, (node_id, output) in enumerate(visits, 1):
                raw = output.model_dump_json()
                db.add(AgentGraphVisit(
                    turn_id="root", ordinal=ordinal, node_id=node_id,
                    started_at=root_created, output=self.security.seal(output.model_dump_json()),
                    output_digest=persisted_content_digest(raw), conversation_ref="conversation",
                ))
            if result_receipt is not None:
                receipt = result_receipt(definition, manifest_digest)
                db.add(Event(
                    session_id="session", turn_id="root", kind="graph_result",
                    identity="graph-result:root:root",
                    content=self.security.seal(receipt.model_dump_json()),
                ))
        return manifest_digest

    async def tick(self):
        enqueue = AsyncMock()
        with patch.object(self.database.goals, "enqueue", enqueue):
            await self.database.goals.tick("session")
        return enqueue

    async def goal(self):
        async with self.database.sessions() as db:
            goal = await db.get(Goal, "session", populate_existing=True)
            assert goal is not None
            reason = self.security.unseal(goal.reason).decode() if goal.reason else ""
            turns = list(await db.scalars(select(Turn).where(Turn.session_id == "session")))
        return goal, reason, turns

    async def test_delivery_goal_settles_blocked_on_explicit_terminal_outcome(self):
        await self.seed(
            definition=worker_graph(),
            visits=(("worker", NodeResult(
                outcome="blocked", summary="Checkpoint blocked: confirmed MR head is stale.",
            )),),
        )
        enqueue = await self.tick()
        goal, reason, turns = await self.goal()
        self.assertEqual(goal.status, "blocked")
        self.assertEqual(reason, "The root graph ended with a blocked outcome. Inspect it before resuming.")
        self.assertNotIn("confirmed MR head is stale", reason)
        self.assertEqual([turn.id for turn in turns], ["root"])
        enqueue.assert_not_awaited()

    async def test_delivery_goal_settles_blocked_on_typed_gate_outcome(self):
        await self.seed(
            definition=typed_gate_graph(),
            visits=(
                ("author", NodeResult(outcome="ready", summary="Authored.", data={"plan": "text"})),
                ("review", NodeResult(outcome="done", summary="Reviewed.")),
                ("gate", NodeResult(outcome="halt", summary="Decision gate blocked: changes_requested.")),
            ),
        )
        enqueue = await self.tick()
        goal, reason, turns = await self.goal()
        self.assertEqual(goal.status, "blocked")
        self.assertIn("blocked outcome", reason)
        self.assertEqual([turn.id for turn in turns], ["root"])
        enqueue.assert_not_awaited()

    async def test_typed_gate_success_named_blocked_continues(self):
        await self.seed(
            definition=typed_gate_graph(success="blocked"),
            visits=(("author", NodeResult(outcome="ready", summary="Authored.")),
                    ("review", NodeResult(outcome="done", summary="Reviewed.")),
                    ("gate", NodeResult(outcome="blocked", summary="Approved."))),
        )
        enqueue = await self.tick()
        goal, _, _ = await self.goal()
        self.assertEqual(goal.status, "active")
        enqueue.assert_awaited_once()

    async def test_missing_digest_blocks_delivery(self):
        await self.seed(
            definition=worker_graph(),
            visits=(("worker", NodeResult(outcome="done", summary="Private summary")),),
        )
        async with self.database.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("root", 1))
            visit.output_digest = None
        enqueue = await self.tick()
        goal, reason, _ = await self.goal()
        self.assertEqual(goal.status, "blocked")
        self.assertNotIn("Private summary", reason)
        enqueue.assert_not_awaited()

    async def test_missing_output_blocks_delivery(self):
        await self.seed(
            definition=worker_graph(),
            visits=(("worker", NodeResult(outcome="done", summary="Private summary")),),
        )
        async with self.database.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("root", 1))
            visit.output = None
        enqueue = await self.tick()
        goal, reason, _ = await self.goal()
        self.assertEqual(goal.status, "blocked")
        self.assertNotIn("Private summary", reason)
        enqueue.assert_not_awaited()

    async def test_delivery_goal_blocks_on_rejected_result_contract_receipt(self):
        def receipt(definition, manifest_digest):
            contract = definition.result_contract
            assert contract is not None
            policy = {
                "manifest_digest": manifest_digest,
                "revision": [definition.id, 1, "a" * 64],
                "goal": None,
            }
            policy_digest = hashlib.sha256(
                json.dumps(policy, sort_keys=True, separators=(",", ":")).encode(),
            ).hexdigest()
            return GraphResultReceipt(
                run_id="root", visit=1, terminal_edge="done-end", state="unsatisfied",
                contract_digest=contract_digest(contract), manifest_digest=manifest_digest,
                policy=policy, policy_digest=policy_digest, contract=contract,
                reasons=(ResultReason(
                    requirement="evidence", code="acceptance_not_accepted",
                    message="No accepted host acceptance decision covers this result.",
                ),),
                evaluated_at=datetime.now(UTC).isoformat(),
            )

        await self.seed(
            definition=worker_graph(outcomes=("done",), result_contract=result_contract()),
            visits=(("worker", NodeResult(outcome="done", summary="Completed work.")),),
            run_state="blocked", result_receipt=receipt,
        )
        enqueue = await self.tick()
        goal, reason, turns = await self.goal()
        self.assertEqual(goal.status, "blocked")
        self.assertNotIn("Completed work.", reason)
        self.assertNotIn("No accepted host acceptance decision covers this result.", reason)
        self.assertEqual([turn.id for turn in turns], ["root"])
        enqueue.assert_not_awaited()

    async def test_ordinary_goal_without_contract_keeps_automatic_continuation(self):
        await self.seed(
            definition=worker_graph(), policy=None,
            visits=(("worker", NodeResult(outcome="blocked", summary="Blocked predicate.")),),
        )
        enqueue = await self.tick()
        goal, reason, _turns = await self.goal()
        self.assertEqual(goal.status, "active")
        self.assertEqual(reason, "")
        enqueue.assert_awaited_once()
        self.assertTrue(enqueue.await_args.kwargs["generated"])

    async def test_git_acceptance_goal_keeps_automatic_continuation(self):
        await self.seed(
            definition=worker_graph(), policy="git",
            visits=(("worker", NodeResult(outcome="blocked", summary="Blocked predicate.")),),
        )
        enqueue = await self.tick()
        goal, reason, _turns = await self.goal()
        self.assertEqual(goal.status, "active")
        self.assertEqual(reason, "")
        enqueue.assert_awaited_once()
        self.assertTrue(enqueue.await_args.kwargs["generated"])

    async def test_nonterminal_blocked_outcome_keeps_multi_turn_workflow(self):
        await self.seed(
            definition=retry_graph(),
            visits=(
                ("worker", NodeResult(outcome="blocked", summary="Needs repair.")),
                ("repair", NodeResult(outcome="done", summary="Recovered.")),
            ),
        )
        enqueue = await self.tick()
        goal, reason, _turns = await self.goal()
        self.assertEqual(goal.status, "active")
        self.assertEqual(reason, "")
        enqueue.assert_awaited_once()
        self.assertTrue(enqueue.await_args.kwargs["generated"])

    async def test_pending_reviewer_acceptance_stays_intact(self):
        await self.seed(
            definition=worker_graph(),
            visits=(("worker", NodeResult(outcome="blocked", summary="Blocked while review is pending.")),),
            acceptance_summary={"submission_id": "submission", "candidate": {"generation": 1}},
        )
        async with self.database.sessions.begin() as db:
            db.add(AcceptanceSubmission(
                id="submission", session_id="session", turn_id="root", input_id="root",
                generation=1, object_id="object",
            ))
            await db.flush()
            db.add(AcceptanceDispatch(
                submission_id="submission", state="reviewing", summary="{}",
            ))
        enqueue = await self.tick()
        goal, reason, _turns = await self.goal()
        self.assertEqual(goal.status, "active")
        self.assertEqual(reason, "")
        enqueue.assert_not_awaited()
        async with self.database.sessions() as db:
            dispatch = await db.get(AcceptanceDispatch, "submission")
            assert dispatch is not None
            self.assertEqual(dispatch.state, "reviewing")

    async def test_new_owner_steering_keeps_fence_open(self):
        await self.seed(
            definition=worker_graph(),
            visits=(("worker", NodeResult(outcome="blocked", summary="Blocked before owner steering.")),),
        )
        async with self.database.sessions.begin() as db:
            db.add(Turn(
                id="steer", session_id="session", actor_id="owner", request_key="steer",
                request_fingerprint="steer", prompt=self.security.seal("Use the confirmed head."),
                model=self.settings.default_model, status="queued", workflow_id="workflow-steer",
                connections="[]", created_at="2026-12-15T10:00:05+00:00",
            ))
            await db.flush()
            db.add(GoalTurn(
                turn_id="steer", session_id="session", generation=1,
                contract_snapshot=None, decision=None, settled=False,
            ))
        enqueue = await self.tick()
        goal, reason, _turns = await self.goal()
        self.assertEqual(goal.status, "active")
        self.assertEqual(reason, "")
        enqueue.assert_not_awaited()

    async def test_old_generation_blocked_result_does_not_block_resumed_goal(self):
        await self.seed(
            definition=worker_graph(), goal_generation=2, binding_generation=1,
            visits=(("worker", NodeResult(outcome="blocked", summary="Old generation blocked.")),),
        )
        enqueue = await self.tick()
        goal, reason, _turns = await self.goal()
        self.assertEqual(goal.status, "active")
        self.assertEqual(reason, "")
        enqueue.assert_awaited_once()
        self.assertEqual(enqueue.await_args.args[3], "goal:2:0")
        self.assertTrue(enqueue.await_args.kwargs["generated"])

    async def test_pending_effect_keeps_uncertain_write_fence(self):
        await self.seed(
            definition=worker_graph(),
            visits=(("worker", NodeResult(outcome="blocked", summary="Blocked graph result.")),),
        )
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id="effect", session_id="session", turn_id="root", actor_id="owner",
                tool_name="test_write", arguments=self.security.seal("{}"),
                fingerprint="f" * 64, state="pending",
            ))
        enqueue = await self.tick()
        goal, reason, _turns = await self.goal()
        self.assertEqual(goal.status, "blocked")
        self.assertIn("unconfirmed outcome", reason)
        self.assertNotIn("Blocked graph result.", reason)
        enqueue.assert_not_awaited()
