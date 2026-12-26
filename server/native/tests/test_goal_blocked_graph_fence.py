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
        admission_deadline: datetime | None = None,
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
                deadline=(admission_deadline or datetime.now(UTC) + timedelta(hours=1)).isoformat(),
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

    async def seed_review_repair(self, db, root, binding, goal):
        from taskonaut.goal_models import GoalTurn
        from taskonaut.review_repair_contracts import (
            ReviewRepairAttempt,
            ReviewRepairContract,
            ReviewRepairSubject,
            review_repair_contract_id,
            review_repair_turn_key,
            save_review_repair_attempt,
            save_review_repair_contract,
        )

        created = "2026-12-15T09:57:00+00:00"
        db.add(Turn(
            id="origin", session_id="session", actor_id="owner", request_key="goal-command",
            request_fingerprint="origin-fp", prompt=self.security.seal("/goal Ship the change"),
            model=self.settings.default_model, status="completed", result_accepted=True,
            result_fingerprint="origin-result", workflow_id="workflow-origin", connections="[]",
            created_at=created, finished_at=created,
        ))
        await db.flush()
        db.add(Turn(
            id="source", session_id="session", actor_id="owner", request_key="folder-resume:origin",
            request_fingerprint="source-fp", prompt=self.security.seal("resume"),
            model=self.settings.default_model, status="completed", result_accepted=True,
            result_fingerprint="source-result", workflow_id="workflow-source", connections="[]",
            created_at="2026-12-15T09:58:00+00:00", finished_at="2026-12-15T09:58:00+00:00",
        ))
        await db.flush()
        snapshot = binding.contract_snapshot
        db.add(GoalTurn(
            turn_id="origin", session_id="session", generation=goal.generation,
            contract_snapshot=snapshot, decision="complete", settled=True,
        ))
        db.add(GoalTurn(
            turn_id="source", session_id="session", generation=goal.generation,
            generated=True, contract_snapshot=snapshot, decision="complete", settled=True,
        ))
        db.add(Event(
            session_id="session", turn_id="source", kind="folder_resume",
            identity="folder-resume:source",
            content=self.security.seal(json.dumps({
                "origin": "origin", "fingerprint": "source-fp",
                "generation": goal.generation, "revision": 1,
            })),
        ))
        contract_id = review_repair_contract_id("session", "source", goal.generation)
        contract = ReviewRepairContract(
            contract_id=contract_id, session_id="session", owner_id="owner",
            generation=goal.generation, origin_turn_id="origin", source_turn_id="source",
            source_fingerprint="source-result", issue_id="1-2", issue_key="ABC-1",
            project="3-4", claim_comment_id="old", grant_id="grant",
            subject=ReviewRepairSubject(
                grant_id="grant", project_id="68", iid=7, mr_id=70,
                source_branch="taskonaut/ABC-1-x", target_branch="develop", sha="a" * 40,
            ),
            finding={"summary": "repair"},
        )
        root.request_key = review_repair_turn_key(contract_id, 1)
        binding.generated = binding.settled = True
        await save_review_repair_contract(db, self.database, contract)
        await save_review_repair_attempt(db, self.database, ReviewRepairAttempt(
            contract_id=contract_id, ordinal=1, session_id="session", turn_id=root.id,
            previous_turn_id="source", request_fingerprint=root.request_fingerprint,
        ))
        await db.flush()
        return contract

    async def test_unplanned_repair_keeps_the_cursor_and_rejects_repeated_resume(self):
        from types import SimpleNamespace

        from fastapi import HTTPException
        from pydantic import TypeAdapter
        from test_subworkflows import root_graph, subworkflow_node

        from taskonaut.contracts import PreparedTurn, RunScope

        node = subworkflow_node("history")
        definition = root_graph("delivery", node)
        await self.seed(definition=definition, visits=((node.id, NodeResult(outcome="done", summary="seed")),),
                        run_state="blocked")
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "session")
            session.status = "failed"
            goal = await db.get(Goal, "session")
            goal.status, goal.turns = "blocked", 3
            root = await db.get(Turn, "root")
            root.status, root.workflow_id = "failed", "taskonaut-turn-root"
            root.result_accepted, root.result_fingerprint = None, None
            admission = await db.get(AgentGraphAdmission, root.id)
            binding = await db.get(GoalTurn, root.id)
            binding.generated = binding.settled = True
            run = await db.get(AgentGraphRun, root.id)
            visit = await db.get(AgentGraphVisit, (root.id, 1))
            visit.output = visit.output_digest = visit.conversation_ref = None
            contract = self.database.goals.contract(goal)
            scope = RunScope("session", "root", "owner", "test", [], "private", "web",
                             graph=self.database.graphs.pin(admission, node, 1), goal_contract=contract)
            root.preparation = self.security.seal(TypeAdapter(PreparedTurn).dump_json(PreparedTurn(scope, "work")))
            db.add(Event(session_id=session.id, turn_id=root.id, kind="failure_diagnostics",
                         identity="failure-diagnostics:root", content=self.security.seal({"exception_chain": [
                             {"type": "ActivityError", "activity_type": "taskonaut_plan_subworkflow_v1"},
                             {"type": "ApplicationError", "application_type": "HTTPException"},
                         ]})))
            for index in range(2):
                db.add(Effect(id=str(index), session_id=session.id, turn_id=root.id, actor_id="owner",
                              tool_name="tracker", arguments="{}", fingerprint=str(index), state="confirmed",
                              created_at=f"2026-12-15T09:59:0{index}+00:00", settled_at="2026-12-15T09:59:05+00:00"))
            await db.flush()
            repair_contract = await self.seed_review_repair(db, root, binding, goal)
            claim = {"issue": repair_contract.issue_id, "key": repair_contract.issue_key,
                     "project": repair_contract.project,
                     "grant": SimpleNamespace(id=repair_contract.grant_id), "comment": "new"}
            args = db, session, goal, root, admission, binding, run, contract
            with (patch("taskonaut.integrations.gitlab_issue_proof._claim", return_value=claim),
                  patch.object(self.database, "scope_grants", return_value=[]),
                  patch("taskonaut.connector_effects.load_evidence", side_effect=[
                      SimpleNamespace(binding=SimpleNamespace(operation=op))
                      for op in ("youtrack_issue_find_or_create", "youtrack_issue_claim")
                  ])):
                visit.plan = "already planned"
                with self.assertRaises(HTTPException):
                    await self.database.goals.resume_unplanned_child(*args)
                visit.plan = None
                self.assertTrue(await self.database.goals.resume_unplanned_child(*args))
                self.assertEqual((run.visit, run.state, root.status, goal.generation), (1, "active", "queued", 1))
                with self.assertRaises(HTTPException):
                    await self.database.goals.resume_unplanned_child(*args)

    async def test_expired_unplanned_repair_opens_one_fresh_root_without_rewriting_admission(self):
        from types import SimpleNamespace

        from fastapi import HTTPException
        from pydantic import TypeAdapter
        from test_subworkflows import root_graph, subworkflow_node

        from taskonaut.contracts import PreparedTurn, RunScope

        node = subworkflow_node("history")
        definition = root_graph("delivery", node)
        expired = datetime.now(UTC) - timedelta(minutes=5)
        await self.seed(definition=definition, visits=((node.id, NodeResult(outcome="done", summary="seed")),),
                        run_state="blocked", admission_deadline=expired)
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "session")
            session.status = "failed"
            goal = await db.get(Goal, "session")
            goal.status, goal.turns = "blocked", 3
            root = await db.get(Turn, "root")
            root.status, root.workflow_id = "failed", "taskonaut-turn-root"
            root.result_accepted, root.result_fingerprint = None, None
            admission = await db.get(AgentGraphAdmission, root.id)
            binding = await db.get(GoalTurn, root.id)
            binding.generated = binding.settled = True
            run = await db.get(AgentGraphRun, root.id)
            visit = await db.get(AgentGraphVisit, (root.id, 1))
            visit.output = visit.output_digest = visit.conversation_ref = None
            contract = self.database.goals.contract(goal)
            scope = RunScope("session", "root", "owner", "test", [], "private", "web",
                             graph=self.database.graphs.pin(admission, node, 1), goal_contract=contract)
            root.preparation = self.security.seal(TypeAdapter(PreparedTurn).dump_json(PreparedTurn(scope, "work")))
            db.add(Event(session_id=session.id, turn_id=root.id, kind="failure_diagnostics",
                         identity="failure-diagnostics:root", content=self.security.seal({"exception_chain": [
                             {"type": "ActivityError", "activity_type": "taskonaut_plan_subworkflow_v1"},
                             {"type": "ApplicationError", "application_type": "HTTPException"},
                         ]})))
            for index in range(2):
                db.add(Effect(id=str(index), session_id=session.id, turn_id=root.id, actor_id="owner",
                              tool_name="tracker", arguments="{}", fingerprint=str(index), state="confirmed",
                              created_at=f"2026-12-15T09:59:0{index}+00:00", settled_at="2026-12-15T09:59:05+00:00"))
            await db.flush()
            repair_contract = await self.seed_review_repair(db, root, binding, goal)
            claim = {"issue": repair_contract.issue_id, "key": repair_contract.issue_key,
                     "project": repair_contract.project,
                     "grant": SimpleNamespace(id=repair_contract.grant_id), "comment": "new"}
            args = db, session, goal, root, admission, binding, run, contract
            calls = []

            async def fake_enqueue(db_session, actor, current_goal, key, prompt, *, generated,
                                   review_repair=False, review_repair_contract=None,
                                   review_repair_include_head=True):
                calls.append((key, generated, review_repair, review_repair_contract, review_repair_include_head))
                turn = Turn(
                    id="retry", session_id="session", actor_id="owner", request_key=key,
                    request_fingerprint="retry", prompt=self.security.seal(prompt),
                    model=self.settings.default_model, status="queued",
                    workflow_id="taskonaut-turn-retry", connections="[]",
                )
                db_session.add(turn)
                await db_session.flush()
                return turn

            with (patch("taskonaut.integrations.gitlab_issue_proof._claim", return_value=claim),
                  patch.object(self.database, "scope_grants", return_value=[]),
                  patch("taskonaut.connector_effects.load_evidence", side_effect=[
                      SimpleNamespace(binding=SimpleNamespace(operation=op))
                      for op in ("youtrack_issue_find_or_create", "youtrack_issue_claim")
                  ]),
                  patch.object(self.database.goals, "enqueue", side_effect=fake_enqueue)):
                from taskonaut.review_repair_contracts import (
                    load_review_repair_attempt,
                    review_repair_turn_key,
                )

                self.assertTrue(await self.database.goals.resume_unplanned_child(*args))
                self.assertEqual(admission.deadline, expired.isoformat())
                self.assertEqual(calls[0][0], review_repair_turn_key(repair_contract.contract_id, 2))
                self.assertTrue(calls[0][1])
                self.assertTrue(calls[0][2])
                self.assertEqual(calls[0][3], repair_contract)
                self.assertTrue(calls[0][4])
                self.assertEqual(goal.source_turn_id, "retry")
                self.assertEqual(goal.turns, 2)
                attempt = await load_review_repair_attempt(db, self.database, "retry", "session")
                self.assertEqual(
                    (attempt.contract_id, attempt.ordinal, attempt.previous_turn_id),
                    (repair_contract.contract_id, 2, "root"),
                )
                self.assertEqual((root.status, run.state, visit.plan), ("failed", "blocked", None))
                self.assertIsNone(await db.scalar(select(Event).where(Event.identity == "plan-resume:root")))
                with self.assertRaises(HTTPException):
                    await self.database.goals.resume_unplanned_child(*args)
                self.assertEqual(len(calls), 1)

    async def test_refused_source_refresh_opens_one_fresh_existing_mr_root(self):
        from types import SimpleNamespace

        from fastapi import HTTPException
        from pydantic import TypeAdapter

        from taskonaut.agent_graph_contracts import AgentEdge, DeterministicNode
        from taskonaut.contracts import PreparedTurn, RunScope

        refresh = DeterministicNode(
            id="refresh_source", label="Refresh", operation="gitlab_refresh_merge_request",
            grant_id="grant", outputs=("sha",), outcomes=("success", "unavailable"),
            success_outcome="success", error_outcome="unavailable",
        )
        definition = AgentGraphDefinition(
            id="refresh-graph", name="Refresh graph", entry_node_id="refresh_source", nodes=(refresh,),
            edges=(
                AgentEdge(id="refresh-ok", source_node_id="refresh_source", on_outcome="success",
                          target_node_id=None),
                AgentEdge(id="refresh-fail", source_node_id="refresh_source", on_outcome="unavailable",
                          target_node_id=None),
            ),
        )
        await self.seed(definition=definition, visits=(("refresh_source", NodeResult(
            outcome="success", summary="seed",
        )),), run_state="blocked")
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "session")
            session.status = "failed"
            goal = await db.get(Goal, "session")
            goal.status, goal.turns = "blocked", 3
            root = await db.get(Turn, "root")
            root.status, root.workflow_id = "failed", "taskonaut-turn-root"
            root.result_accepted, root.result_fingerprint = None, None
            admission = await db.get(AgentGraphAdmission, root.id)
            binding = await db.get(GoalTurn, root.id)
            binding.generated = binding.settled = True
            run = await db.get(AgentGraphRun, root.id)
            visit = await db.get(AgentGraphVisit, (root.id, 1))
            visit.output = visit.output_digest = visit.conversation_ref = None
            contract = self.database.goals.contract(goal)
            scope = RunScope("session", "root", "owner", "test", [], "private", "web",
                             graph=self.database.graphs.pin(admission, refresh, 1), goal_contract=contract)
            root.preparation = self.security.seal(TypeAdapter(PreparedTurn).dump_json(PreparedTurn(scope, "work")))
            db.add(Event(session_id=session.id, turn_id=root.id, kind="failure_diagnostics",
                         identity="failure-diagnostics:root", content=self.security.seal({"exception_chain": [
                             {"type": "ActivityError", "activity_type": "taskonaut_execute_deterministic_node_v1"},
                             {"type": "ApplicationError", "application_type": "PermissionError"},
                         ]})))
            for index in range(2):
                db.add(Effect(id=str(index), session_id=session.id, turn_id=root.id, actor_id="owner",
                              tool_name="tracker", arguments="{}", fingerprint=str(index), state="confirmed",
                              created_at=f"2026-12-15T09:59:0{index}+00:00", settled_at="2026-12-15T09:59:05+00:00"))
            await db.flush()
            repair_contract = await self.seed_review_repair(db, root, binding, goal)
            claim = {"issue": repair_contract.issue_id, "key": repair_contract.issue_key,
                     "project": repair_contract.project,
                     "grant": SimpleNamespace(id=repair_contract.grant_id), "comment": "new"}
            args = db, session, goal, root, admission, binding, run, contract
            calls = []

            async def fake_enqueue(db_session, actor, current_goal, key, prompt, *, generated,
                                   review_repair=False, review_repair_contract=None,
                                   review_repair_include_head=True):
                calls.append((key, generated, review_repair_contract, review_repair_include_head))
                turn = Turn(
                    id="retry", session_id="session", actor_id="owner", request_key=key,
                    request_fingerprint="retry", prompt=self.security.seal(prompt),
                    model=self.settings.default_model, status="queued",
                    workflow_id="taskonaut-turn-retry", connections="[]",
                )
                db_session.add(turn)
                await db_session.flush()
                return turn

            with (patch("taskonaut.integrations.gitlab_issue_proof._claim", return_value=claim),
                  patch.object(self.database, "scope_grants", return_value=[]),
                  patch("taskonaut.connector_effects.load_evidence", side_effect=[
                      SimpleNamespace(binding=SimpleNamespace(operation=op))
                      for op in ("youtrack_issue_find_or_create", "youtrack_issue_claim")
                  ]),
                  patch.object(self.database.goals, "enqueue", side_effect=fake_enqueue)):
                from taskonaut.review_repair_contracts import review_repair_turn_key

                self.assertTrue(await self.database.goals.resume_unplanned_child(*args))
                self.assertEqual(calls[0][0], review_repair_turn_key(repair_contract.contract_id, 2))
                self.assertEqual(calls[0][2], repair_contract)
                self.assertFalse(calls[0][3])
                self.assertEqual(goal.source_turn_id, "retry")
                self.assertEqual(goal.turns, 2)
                self.assertEqual((root.status, run.state), ("failed", "blocked"))
                with self.assertRaises(HTTPException):
                    await self.database.goals.resume_unplanned_child(*args)
                self.assertEqual(len(calls), 1)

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

    async def test_review_repair_source_builds_explicit_contract(self):
        from types import SimpleNamespace

        from taskonaut.acceptance_contracts import DeliveryAcceptancePolicy
        from taskonaut.goal_contracts import EngineeringGoalTerms
        from taskonaut.integrations.delivery_review_return import review_repair_source

        commit_sha = "a" * 40
        await self.seed(
            definition=worker_graph(),
            visits=(
                ("review_initial", NodeResult(
                    outcome="failure", summary="review failed",
                    data={"results": [{
                        "error_code": "child_failure",
                        "mapped_data": {
                            "reviewed_head_sha": commit_sha,
                            "finding": {"file": "a.py", "related_files": []},
                        },
                    }]},
                )),
                ("prepare_repair", NodeResult(
                    outcome="unavailable", summary="repair unavailable",
                    data={"failure_reason": "repair_scope_mismatch"},
                )),
                ("stop", NodeResult(outcome="observed", summary="stopped")),
                ("checkpoint", NodeResult(outcome="blocked", summary="blocked")),
            ),
            run_state="completed",
        )
        self.database.settings.youtrack_claim_grant = "yt"
        terms = EngineeringGoalTerms(
            version=1, allowed_targets=("grant:grant", "grant:yt"),
            allowed_effects=("read", "write", "publish"),
            deadline=datetime.now(UTC) + timedelta(hours=1), acceptance_phase="source",
            acceptance_policy=DeliveryAcceptancePolicy(
                grant_id="grant", project_id="68", target_branch="develop",
                tracker_completion_stage="review", review_return="once",
            ),
        )
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "session")
            goal = await db.get(Goal, "session")
            goal.status, goal.turns = "blocked", 2
            goal.contract_terms = self.security.seal(terms.model_dump_json())
            actor = await db.get(User, "owner")
            root = await db.get(Turn, "root")
            root.request_key, root.request_fingerprint = "folder-resume:origin", "root"
            binding = await db.get(GoalTurn, "root")
            binding.generated = binding.settled = True
            snapshot = binding.contract_snapshot
            db.add(Turn(
                id="origin", session_id="session", actor_id="owner", request_key="goal-command",
                request_fingerprint="origin", prompt=self.security.seal("/goal Ship"),
                model=self.settings.default_model, status="completed", result_accepted=True,
                result_fingerprint="origin-result", workflow_id="workflow-origin", connections="[]",
                created_at="2026-12-15T09:58:00+00:00", finished_at="2026-12-15T09:58:00+00:00",
            ))
            await db.flush()
            db.add(GoalTurn(
                turn_id="origin", session_id="session", generation=goal.generation,
                contract_snapshot=snapshot, decision="complete", settled=True,
            ))
            db.add(Event(
                session_id="session", turn_id="root", kind="folder_resume",
                identity="folder-resume:root",
                content=self.security.seal(json.dumps({
                    "origin": "origin", "fingerprint": "root",
                    "generation": goal.generation, "revision": 1,
                })),
            ))
            rows = []
            for index in range(5):
                row = Effect(
                    id=f"e{index}", session_id="session", turn_id="root", actor_id="owner",
                    tool_name=f"tool{index}", arguments=self.security.seal("{}"),
                    fingerprint=str(index), state="confirmed",
                    created_at=f"2026-12-15T09:59:0{index}+00:00",
                    settled_at=f"2026-12-15T09:59:0{index}+00:00",
                )
                db.add(row)
                rows.append(row)
            await db.flush()
            contract_model = self.database.goals.contract(goal)
            scope = SimpleNamespace(
                turn_id="root", session_id="session", actor_id="owner",
                goal_contract=contract_model, grants_key=goal.grants_key,
            )
            operations = (
                "youtrack_issue_find_or_create", "youtrack_issue_claim",
                "gitlab_create_commit", "gitlab_create_merge_request", "youtrack_issue_stop",
            )
            evidence = []
            for row, operation in zip(rows, operations, strict=True):
                grant_id = "grant" if operation.startswith("gitlab_") else "yt"
                evidence.append(SimpleNamespace(
                    binding=SimpleNamespace(
                        scope=scope, operation=operation, grant_id=grant_id,
                        effect_id=lambda row=row: row.id,
                    ),
                    manual=[], requester_auth_version=actor.auth_version,
                    requester_role=actor.role,
                    readbacks=[{"id": "1-2"}] if row is rows[0] else [{"iid": 7}],
                ))
            claim = {
                "issue": "1-2", "key": "ABC-1", "project": "3-4",
                "grant": SimpleNamespace(id="yt"), "comment": "7-10",
            }
            with (
                patch("taskonaut.integrations.delivery_review_return.load_evidence",
                      side_effect=evidence),
                patch("taskonaut.integrations.gitlab_issue_proof._claim", return_value=claim),
                patch("taskonaut.integrations.gitlab_issue_proof._stopped_release",
                      new=AsyncMock(return_value=True)),
                patch("taskonaut.integrations.gitlab_issue_proof._merge_request_record",
                      return_value={
                          "id": 70, "iid": 7, "project_id": "68",
                          "source_branch": "taskonaut/ABC-1-x", "target_branch": "develop",
                          "source_sha": commit_sha,
                      }),
                patch("taskonaut.integrations.gitlab_issue_proof._commit_record",
                      return_value={"id": commit_sha, "creates_branch": True}),
                patch.object(self.database, "scope_grants", new=AsyncMock(return_value=[])),
            ):
                contract = await review_repair_source(
                    self.database, db, root, goal, actor, session, "origin",
                )
            self.assertEqual(contract.origin_turn_id, "origin")
            self.assertEqual(contract.source_turn_id, "root")
            self.assertEqual(contract.source_fingerprint, "root-fp")
            self.assertEqual(
                (contract.issue_id, contract.issue_key, contract.project, contract.claim_comment_id),
                ("1-2", "ABC-1", "3-4", "7-10"),
            )
            self.assertEqual(
                (contract.subject.grant_id, contract.subject.project_id, contract.subject.iid,
                 contract.subject.mr_id, contract.subject.sha),
                ("grant", "68", 7, 70, commit_sha),
            )
            self.assertEqual(contract.finding, {"file": "a.py", "related_files": []})

    async def test_review_repair_contract_chain_and_candidate_validation(self):
        from native.tests.test_gitlab_issue_proof import ProofFixtureBase

        from taskonaut.acceptance_contracts import DeliverySubject
        from taskonaut.contracts import Grant, RunScope
        from taskonaut.goal_models import GoalReceipt
        from taskonaut.integrations.delivery_review_return import (
            require_repair_candidate,
            review_repair_authorization,
        )
        from taskonaut.review_repair_contracts import (
            ReviewRepairAttempt,
            review_repair_attempt_record_id,
            review_repair_turn_key,
            save_review_repair_attempt,
        )

        await self.seed(
            definition=worker_graph(),
            visits=(("worker", NodeResult(outcome="done", summary="seed")),),
            run_state="blocked",
        )
        async with self.database.sessions.begin() as db:
            (await db.get(Session, "session")).status = "failed"
            goal = await db.get(Goal, "session")
            goal.status, goal.turns = "blocked", 3
            root = await db.get(Turn, "root")
            root.status, root.result_accepted, root.result_fingerprint = "failed", None, None
            binding = await db.get(GoalTurn, "root")
            binding.generated = binding.settled = True
            repair_contract = await self.seed_review_repair(db, root, binding, goal)
            snapshot = binding.contract_snapshot
            db.add(Turn(
                id="attempt2", session_id="session", actor_id="owner",
                request_key=review_repair_turn_key(repair_contract.contract_id, 2),
                request_fingerprint="attempt2", prompt=self.security.seal("repair"),
                model=self.settings.default_model, status="completed", result_accepted=True,
                result_fingerprint="attempt2-result", workflow_id="workflow-attempt2",
                connections="[]", created_at="2026-12-15T10:01:00+00:00",
                finished_at="2026-12-15T10:01:00+00:00",
            ))
            await db.flush()
            db.add(GoalTurn(
                turn_id="attempt2", session_id="session", generation=goal.generation,
                generated=True, contract_snapshot=snapshot, decision="complete", settled=False,
            ))
            goal.source_turn_id = "attempt2"
            await db.flush()
            await save_review_repair_attempt(db, self.database, ReviewRepairAttempt(
                contract_id=repair_contract.contract_id, ordinal=2, session_id="session",
                turn_id="attempt2", previous_turn_id="root", request_fingerprint="attempt2",
            ))
        async with self.database.sessions() as db:
            attempt2 = await db.get(Turn, "attempt2")
            pin = await self.database.goals.folder_origin(db, attempt2)
            self.assertEqual(pin, "origin")
            authorization = await review_repair_authorization(self.database, db, attempt2)
            self.assertEqual([item.ordinal for item in authorization.chain], [1, 2])
            self.assertEqual((await self.database.goals.folder_origin(db, attempt2)), "origin")
            from taskonaut.integrations.delivery_review_return import repair_pin
            repair_pin_value = await repair_pin(self.database, db, attempt2)
            self.assertEqual(
                (repair_pin_value["contract_id"], repair_pin_value["attempt"], repair_pin_value["origin"]),
                (repair_contract.contract_id, 2, "origin"),
            )
        grant = Grant(
            id=repair_contract.subject.grant_id, kind="gitlab", revision=1,
            credential="git-sealed", read_only=False,
            policy={"product": {"provider": "gitlab", "account_scope": "full"}},
        )
        scope = RunScope("session", "attempt2", "owner", "test", [grant], "private", "web")
        fixture = ProofFixtureBase()
        fixture.database, fixture.security = self.database, self.security
        fixture.live_grants, fixture.gitlab_grant = scope.grants, grant
        repaired_sha = "b" * 40
        await fixture.seed_commit(
            scope=scope, commit_id=repaired_sha, parent=repair_contract.subject.sha,
            branch=repair_contract.subject.source_branch,
            project=repair_contract.subject.project_id, creates_branch=False,
        )
        subject = DeliverySubject(
            grant_id=repair_contract.subject.grant_id, origin="https://gitlab.example",
            project_id=repair_contract.subject.project_id, iid=repair_contract.subject.iid,
            mr_id=repair_contract.subject.mr_id, source_branch=repair_contract.subject.source_branch,
            target_branch=repair_contract.subject.target_branch, sha=repaired_sha,
            pipeline_id=9, pipeline_source="merge_request_event", target_protected=True,
        )
        async with self.database.sessions() as db:
            attempt2 = await db.get(Turn, "attempt2")
            repaired_pin = await require_repair_candidate(
                self.database, db, attempt2, scope, subject,
            )
            self.assertEqual(repaired_pin["attempt"], 2)
            for bad in (
                subject.model_copy(update={"sha": repair_contract.subject.sha, "pipeline_id": 10}),
                subject.model_copy(update={"sha": "8" * 40}),
                subject.model_copy(update={"iid": 8}),
            ):
                with self.assertRaises(PermissionError):
                    await require_repair_candidate(self.database, db, attempt2, scope, bad)
        async with self.database.sessions.begin() as db:
            row = await db.get(GoalReceipt, review_repair_attempt_record_id("attempt2"))
            row.fingerprint = "0" * 64
        async with self.database.sessions() as db:
            attempt2 = await db.get(Turn, "attempt2")
            with self.assertRaises(PermissionError):
                await review_repair_authorization(self.database, db, attempt2)


class ContinuationParameterTests(unittest.TestCase):
    def test_repair_continuation_builds_typed_parameters_without_sentinels_or_json(self):
        from taskonaut.goals import continuation_parameters
        from taskonaut.review_repair_contracts import ReviewRepairContract, ReviewRepairSubject

        base = {
            "repo_id": 68, "issue_key": "OLD-1", "route_hint": "auto", "creation_fields": "{}",
            "existing_only": True, "mr_iid": 7, "repair_head_sha": "a" * 40, "review_context": '{"old": true}',
        }

        def contract(finding):
            return ReviewRepairContract(
                contract_id="0" * 64, session_id="session", owner_id="owner", generation=1,
                origin_turn_id="origin", source_turn_id="source", source_fingerprint="fp",
                issue_id="1-2", issue_key="TSK-1", project="1-2", claim_comment_id="c",
                grant_id="grant",
                subject=ReviewRepairSubject(
                    grant_id="grant", project_id="68", iid=7, mr_id=70,
                    source_branch="taskonaut/TSK-1-x", target_branch="develop", sha="b" * 40,
                ),
                finding=finding,
            )

        continuation = contract({
            "file": "server/a.py", "line": 12, "defect": "Broken.",
            "fix": "Repair it.", "related_files": ["server/b.py", "server/c.py"],
        })
        refreshed = continuation_parameters(base, continuation, stopped=False)
        self.assertIs(refreshed["repair_continuation"], True)
        self.assertEqual(refreshed["issue_key"], "TSK-1")
        self.assertEqual(refreshed["repo_id"], 68)
        self.assertEqual(refreshed["target_ref"], "develop")
        self.assertEqual(refreshed["review_finding_file"], "server/a.py")
        self.assertEqual(refreshed["review_finding_line"], 12)
        self.assertEqual(refreshed["review_finding_defect"], "Broken.")
        self.assertEqual(refreshed["review_finding_fix"], "Repair it.")
        self.assertEqual(refreshed["review_related_files"], "server/b.py\nserver/c.py")
        self.assertEqual(refreshed["creation_fields"], "{}")
        for removed in ("existing_only", "mr_iid", "repair_head_sha", "review_context"):
            self.assertNotIn(removed, refreshed)

        with_head = continuation_parameters(base, continuation, stopped=True)
        self.assertEqual((with_head["mr_iid"], with_head["repair_head_sha"]), (7, "b" * 40))

        malformed = continuation_parameters(
            base, contract({"file": 3, "line": True, "related_files": "server/b.py"}), stopped=False,
        )
        self.assertEqual((malformed["review_finding_file"], malformed["review_finding_line"]), ("", 0))
        self.assertEqual((malformed["review_finding_defect"], malformed["review_finding_fix"], malformed["review_related_files"]), ("", "", ""))
