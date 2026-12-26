"""A later owner turn may release only an independently rejected root claim."""

import hashlib
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import AsyncMock, patch

from app.integrations.gitlab import REFRESH_OPERATION, commit_change
from native.tests import test_reviewed_merge as reviewed_merge
from native.tests import test_youtrack_direct_goal_settlement as direct_settlement
from native.tests.test_youtrack_review_return_settlement import ReviewReturnSettlement

CLAIM_COMMENT = direct_settlement.CLAIM_COMMENT
ISSUE = direct_settlement.ISSUE
PROJECT = direct_settlement.PROJECT
from sqlalchemy import select

from taskonaut.acceptance import evaluate_acceptance
from taskonaut.acceptance_models import AcceptanceDispatch, AcceptanceSubmission
from taskonaut.acceptance_service import ReviewOpinion, identity
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    ConditionNode,
    DecisionNode,
    DeterministicNode,
    GraphAuthorityPolicy,
    GraphReference,
    GraphResultReceipt,
    LiteralBinding,
    NodeResult,
    PredicateWait,
    ReferenceBinding,
    ResultContract,
    ResultEvidenceRequirement,
    ResultReason,
    SubworkflowInvocationPlan,
    SubworkflowNode,
    SubworkflowPlan,
    SubworkflowTerminalMap,
    SubworkflowTerminalReceipt,
    WaitNode,
    persisted_content_digest,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphAuthority,
    AgentGraphClosure,
    AgentGraphInvocation,
    AgentGraphReservation,
    AgentGraphRun,
    AgentGraphVisit,
)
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
from taskonaut.failure_diagnostics import FAILURE_KIND
from taskonaut.goal_models import Goal, GoalTurn
from taskonaut.inference_routes import InferenceRoute
from taskonaut.inference_usage import InferenceUsage
from taskonaut.integrations.delivery_review_return import (
    RELEASE_PREFIX,
    REPAIR_PREFIX,
    rejected_source,
    repair_pin,
)
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Connection, Effect, Event, Session, Turn
from taskonaut.product_connector_execution import HostInvocation
from taskonaut.product_continuation_errors import INFERENCE_ADMISSION_DENIED_TYPE
from taskonaut.product_inference import ProductInferenceRequest, included_gateway_scope
from taskonaut.product_inference_recovery import ProductInferenceRecovery

TIMEOUT_REQUEST = "00000000-0000-4000-8000-000000000002"
TERMINAL_FAILURE_REQUEST = "00000000-0000-4000-8000-000000000199"
TERMINAL_FAILURE_KEY = "9" * 64
SOURCE_BRANCH = "taskonaut/TSK-9-example-0123456789abcdef"
HANDOFF_ACTIVITY = "agent__taskonaut__model_request_stream"


class RejectedClaimRelease(ReviewReturnSettlement, direct_settlement.DirectGoalSetup, reviewed_merge.ReviewedDelivery):
    def single_child_receipt(self, db, node, child, *, visit, cursor, inputs, terminal_edge,
                             state, mapped_data, authority_id):
        graphs = self.database.graphs
        encoded_child = json.dumps(json.loads(child.model_dump_json()), sort_keys=True, separators=(",", ":"))
        child_digest = persisted_content_digest(encoded_child)
        closure_digest = hashlib.sha256(json.dumps(
            [[child.id, 1, "b" * 64, child_digest, 1]], separators=(",", ":"),
        ).encode()).hexdigest()
        db.add(AgentGraphClosure(
            turn_id="turn", graph_id=child.id, revision=1, revision_digest="b" * 64,
            definition_digest=child_digest, depth=1, definition=encoded_child,
            routes=graphs.route_pins(child), closure_digest=closure_digest,
        ))
        invocation_id = graphs.subworkflow_invocation_identity("turn", visit, node.id, 0, 0)
        encoded_inputs = json.dumps(inputs, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        fingerprint = hashlib.sha256(encoded_inputs.encode()).hexdigest()
        deadline = datetime(2026, 10, 30, 13, 0, tzinfo=UTC)
        item = SubworkflowInvocationPlan(
            invocation_id=invocation_id, ordinal=0, inputs=inputs, input_fingerprint=fingerprint,
            authority_id=authority_id, visit=visit + 1, deadline=deadline,
        )
        graph = GraphReference(id=child.id, revision=1)
        plan = SubworkflowPlan(
            digest=graphs.subworkflow_plan_digest(node, visit, graph, [inputs]), node_id=node.id,
            visit=visit, graph=graph, dependency_digest=child_digest, item_key=None, index_key=None,
            max_concurrency=1, on_error=node.on_error, workspace=node.workspace, deadline=deadline, items=(item,),
        )
        encoded_plan = plan.model_dump_json()
        payload = json.dumps({"mapped_data": mapped_data, "terminal_edge": terminal_edge},
                             sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        invocation = AgentGraphInvocation(
            id=invocation_id, root_turn_id="turn", parent_visit=visit, node_id=node.id, item_ordinal=0,
            graph_id=child.id, revision=1, authority_id=authority_id,
            inputs=self.security.seal(encoded_inputs), input_fingerprint=fingerprint,
            deadline=deadline.isoformat(), cursor=cursor, state=state, terminal_edge=terminal_edge,
            result=self.security.seal(payload), result_digest=persisted_content_digest(payload),
            error_code="child_failure" if state == "failed" else None,
        )
        db.add(invocation)
        output = graphs._join_result(node, [invocation]).model_dump_json()
        return item, invocation, encoded_plan, output

    def single_child_terminal(self, db, visit):
        graphs = self.database.graphs
        db.add(Event(
            session_id="session", turn_id="turn", kind="graph_subworkflow_terminal",
            identity=graphs._subworkflow_terminal_identity(visit),
            content=self.security.seal(SubworkflowTerminalReceipt(
                run_id="turn", visit=visit.ordinal, plan_fingerprint=visit.plan_fingerprint,
                output_digest=visit.output_digest, stop_reasons=(),
            ).model_dump_json()),
        ))

    async def failed_preimplementation_decision(self, *, terminal_failure=False, gateway_id=TERMINAL_FAILURE_REQUEST):
        graphs = self.database.graphs
        self.database.settings.model_routes = [
            *self.database.settings.model_routes,
            InferenceRoute(alias="decision-test", model="decision-test", transport="litellm",
                           protocol="decisions"),
        ]
        self.database.settings.provision_models(("test", "decision-test"))

        def transform(original):
            find, claim, worker = original.nodes
            child_agent = AgentNode(
                id="inspect", label="Inspect", selection=ModelSelection(model="test"),
                instructions="Inspect.", outcomes=("done",),
                tools=(BuiltinToolRef(name="get_goal"),), connector_tools_default=False,
            )
            terminal = ConditionNode(
                id="checked", label="Checked", predicate="True",
                outcomes=("true", "false", "missing", "error"),
            )
            child = AgentGraphDefinition(
                id="inspection", name="Inspection", entry_node_id="inspect", nodes=(child_agent, terminal),
                edges=(
                    AgentEdge(id="inspect-checked", source_node_id="inspect", on_outcome="done",
                              target_node_id="checked"),
                    *(AgentEdge(id=f"checked-{outcome}", source_node_id="checked",
                                on_outcome=outcome, target_node_id=None) for outcome in terminal.outcomes),
                ),
            )
            sub = SubworkflowNode(
                id="inspection", label="Inspection", graph_id=child.id, revision=1,
                inputs={"issue": ReferenceBinding(node_id="find", field="issue_id")},
                terminal_maps={"checked-true": SubworkflowTerminalMap(outcome="success", outputs=("result",))},
                outputs=("results", "result"),
                outcomes=("success", "failure"), success_outcome="success", failure_outcome="failure",
            )
            decision = DecisionNode(
                id="route", label="Route", selection=ModelSelection(model="decision-test"),
                instructions="Choose the implementation path.",
                choices={"implement": "Implement the change", "stop": "Stop"},
                outcomes=("implement", "stop"),
            )
            definition = AgentGraphDefinition(
                id=original.id, name=original.name, entry_node_id="find",
                nodes=(find, claim, sub, decision, worker),
                edges=(
                    original.edges[0],
                    AgentEdge(id="claim-inspection", source_node_id="claim", on_outcome="success",
                              target_node_id="inspection"),
                    AgentEdge(id="inspection-route", source_node_id="inspection", on_outcome="success",
                              target_node_id="route"),
                    AgentEdge(id="inspection-failure", source_node_id="inspection", on_outcome="failure",
                              target_node_id=None),
                    AgentEdge(id="route-implement", source_node_id="route", on_outcome="implement",
                              target_node_id="implement"),
                    AgentEdge(id="route-stop", source_node_id="route", on_outcome="stop",
                              target_node_id=None),
                    original.edges[-1],
                ),
            )
            return definition, child

        definition, child = await self._claimed_worker(transform=transform)
        _, _, sub, decision, worker = definition.nodes
        child_agent, terminal = child.nodes
        async with self.database.sessions.begin() as db:
            admission = await db.get(AgentGraphAdmission, "turn")
            item, invocation, encoded_plan, parent_output = self.single_child_receipt(
                db, sub, child, visit=3, cursor=5, inputs={"issue": ISSUE},
                terminal_edge="checked-true", state="succeeded", mapped_data={"result": True},
                authority_id="a" * 64,
            )
            invocation_id, deadline = invocation.id, item.deadline

            def visit(ordinal, node_id, result=None, next_visit=None, **kwargs):
                output = result.model_dump_json() if result else None
                row = AgentGraphVisit(
                    turn_id="turn", ordinal=ordinal, node_id=node_id,
                    started_at=f"2026-10-30T12:00:0{ordinal}+00:00",
                    output=self.security.seal(output) if output else None,
                    output_digest=persisted_content_digest(output) if output else None,
                    conversation_ref="conversation" if output else None, next_visit=next_visit, **kwargs,
                )
                db.add(row)
                return row

            parent = visit(3, sub.id, NodeResult.model_validate_json(parent_output), 6, plan=self.security.seal(encoded_plan),
                           plan_fingerprint=hashlib.sha256(encoded_plan.encode()).hexdigest())
            visit(4, child_agent.id, NodeResult(outcome="done", summary="Inspected."), 5,
                  invocation_id=invocation_id, authority_id="a" * 64)
            visit(5, terminal.id, NodeResult(outcome="true", summary="Checked.", data={"result": True}),
                  invocation_id=invocation_id, authority_id="a" * 64)
            visit(6, decision.id, NodeResult(outcome="implement", summary="Selected route implement."), 7)
            visit(7, worker.id)
            self.single_child_terminal(db, parent)
            authority = graphs.root_authority_identity("turn")
            scope_digest = await graphs._authority_scope_digest(db, self.scope)
            policy = GraphAuthorityPolicy(
                models=("test", "decision-test"), tools=(), capability_pins=(), grants=("yt", "grant"),
                deadline=deadline, visits=32, transitions=32, model_steps=100, inference_requests=100,
                tool_calls=256, output_bytes=definition.limits.retained_output_bytes(),
            )
            db.add(AgentGraphAuthority(
                id=authority, root_turn_id="turn", parent_id=None, child_key="root",
                manifest_digest=admission.manifest_digest, scope_digest=scope_digest, policy=policy.model_dump_json(),
            ))
            await db.flush()
            db.add(AgentGraphAuthority(
                id=item.authority_id, root_turn_id="turn", parent_id=authority,
                child_key=hashlib.sha256(f"subworkflow/{sub.id}/{invocation_id}".encode()).hexdigest(),
                manifest_digest=admission.manifest_digest, scope_digest=scope_digest,
                policy=policy.model_copy(update={"models": ("test",)}).model_dump_json(),
            ))
            gateway_scope = "3" * 64
            await db.flush()
            dependency = await graphs.pinned_for_node(db, "turn", sub)
            attempts = [
                (4, child_agent, graphs.pin_invocation(admission, dependency, invocation, child_agent, 4), "a" * 64),
                (6, decision, graphs.pin(admission, decision, 6), authority),
                (7, worker, graphs.pin(admission, worker, 7), authority),
            ]
            if terminal_failure:
                attempts.append(attempts[-1])
            for index, (ordinal, node, pin, request_authority) in enumerate(attempts):
                failed = terminal_failure and index == len(attempts) - 1
                request_id = TIMEOUT_REQUEST if ordinal == 6 else f"00000000-0000-4000-8000-{ordinal:012d}"
                request_key = ("2" if ordinal == 6 else str(ordinal)) * 64
                receipt_key = hashlib.sha256(f"receipt-{ordinal}".encode()).hexdigest()
                created = f"2026-10-30T12:00:0{ordinal}.100000+00:00"
                finished = f"2026-10-30T12:00:0{ordinal}.500000+00:00"
                if failed:
                    request_id, request_key = TERMINAL_FAILURE_REQUEST, TERMINAL_FAILURE_KEY
                    created, finished = "2026-10-30T12:00:07.600000+00:00", "2026-10-30T12:00:07.700000+00:00"
                model = node.selection.model
                request = ProductInferenceRequest(
                    id=request_id, request_key=request_key, logical_key=f"attempt-{index}",
                    session_id="session", turn_id="turn", actor_id="owner", authority_version="1",
                    authority_root_id="turn", authority_id=request_authority, model=model,
                    gateway_scope=gateway_scope, key_hash="1" * 64, status="completed",
                    gateway_id=request_id, receipt_key=receipt_key, created_at=created, finished_at=finished,
                    owner_pid=1, owner_started="2026-10-30T12:00:00+00:00",
                )
                usage = InferenceUsage(
                    id=request_key, request_key=request_key, session_id="session", turn_id="turn",
                    actor_id="owner", model=model, response_model=model, provider="litellm",
                    provider_request_id=request_id, provider_scope=gateway_scope, operation="inference",
                    receipt_key=receipt_key, created_at=created, finished_at=finished,
                    cost_status="missing", status="completed", graph_run_id="turn", authority_root_id="turn",
                    authority_id=request_authority, graph_revision=pin.graph.revision,
                    graph_digest=pin.manifest_digest, graph_node_id=node.id, graph_visit=ordinal,
                    graph_policy_digest=pin.policy_digest,
                )
                if failed:
                    request.gateway_id = usage.provider_request_id = gateway_id
                    request.status = usage.status = "failed"
                    request.receipt_key = usage.receipt_key = usage.response_model = None
                db.add_all((request, usage))
                for kind in ("model", "output"):
                    identity = f"{kind}-{index}"
                    db.add(AgentGraphReservation(
                        id=identity, turn_id="turn", visit=ordinal, kind=kind, identity=identity,
                        authority_id=request_authority, fingerprint=request_key, reserved_units=1,
                        settled_units=1 if kind == "output" else None,
                        result_digest="e" * 64 if kind == "output" else None,
                    ))

    async def recover_terminal_failure(self, *, receipt_id=TERMINAL_FAILURE_REQUEST, owner=TERMINAL_FAILURE_REQUEST):
        async with self.database.sessions() as db:
            row = await db.get(ProductInferenceRequest, TERMINAL_FAILURE_REQUEST)
        recovery = ProductInferenceRecovery(SimpleNamespace(
            database=self.database, scope=lambda: (row.gateway_scope, row.key_hash),
            settings=SimpleNamespace(litellm_spend_recovery_enabled=True, litellm_spend_recovery_base="https://spend.test"),
        ))
        record = {
            "request_id": receipt_id, "api_key": row.key_hash, "status": "failure", "spend": "0",
            "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
            "metadata": {"taskonaut_request_id": owner, "error_information": {"error_code": "500"}},
        }
        receipts = {
            "data": [record], "total": 1, "page": 1, "page_size": 2, "total_pages": 1, "total_is_capped": False,
        }
        with (
            patch.object(recovery, "carried_ids", AsyncMock(return_value=frozenset())),
            patch.object(recovery, "_lookup", AsyncMock(return_value=receipts)),
        ):
            await recovery.process(object(), row)

    async def test_preimplementation_decision_releases_exact_claim(self):
        await self.failed_preimplementation_decision()
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)
        with self.assertRaises(PermissionError):
            await self.release("9-8")

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_preimplementation_decision_private_stop_writer(self):
        await self.failed_preimplementation_decision()
        await self.private_stop_writer()

    async def test_preimplementation_decision_rejects_changed_receipts(self):
        await self.failed_preimplementation_decision()
        mutations = (
            (AgentGraphVisit, ("turn", 6), "output_digest", "0" * 64),
            (AgentGraphVisit, ("turn", 6), "next_visit", 5),
            (AgentGraphVisit, ("turn", 6), "conversation_ref", None),
            (AgentGraphVisit, ("turn", 4), "authority_id", "b" * 64),
            (AgentGraphInvocation, None, "input_fingerprint", "0" * 64),
            (AgentGraphInvocation, None, "state", "running"),
            (AgentGraphInvocation, None, "error_code", "cancelled"),
            (Connection, "grant", "revision", 2),
            (InferenceUsage, "2" * 64, "graph_policy_digest", "0" * 64),
            (InferenceUsage, "2" * 64, "graph_visit", 7),
            (InferenceUsage, "2" * 64, "model", "test"),
            (InferenceUsage, "2" * 64, "turn_id", "other"),
            (InferenceUsage, "4" * 64, "status", "pending"),
            (InferenceUsage, "7" * 64, "receipt_key", None),
            (ProductInferenceRequest, TIMEOUT_REQUEST, "status", "unknown"),
            (ProductInferenceRequest, TIMEOUT_REQUEST, "actor_id", "other"),
            (ProductInferenceRequest, TIMEOUT_REQUEST, "authority_version", "other"),
        )
        for model, key, field, changed in mutations:
            async with self.database.sessions.begin() as db:
                row = await db.get(model, key) if key else await db.scalar(select(model))
                original = getattr(row, field)
                setattr(row, field, changed)
            with self.subTest(model=model.__name__, field=field), self.assertRaises(PermissionError):
                await self.release()
            async with self.database.sessions.begin() as db:
                row = await db.get(model, key) if key else await db.scalar(select(model))
                setattr(row, field, original)
        async with self.database.sessions.begin() as db:
            (await db.get(ProductInferenceRequest, TIMEOUT_REQUEST)).model = "test"
            (await db.get(InferenceUsage, "2" * 64)).model = "test"
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(ProductInferenceRequest, TIMEOUT_REQUEST)).model = "decision-test"
            (await db.get(InferenceUsage, "2" * 64)).model = "decision-test"
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)

    async def test_preimplementation_decision_rejects_resealed_result(self):
        await self.failed_preimplementation_decision()
        async with self.database.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("turn", 6))
            changed = self.database.graphs.retained_output(visit).model_copy(update={"data": {"result": True}})
            visit.output = self.security.seal(changed.model_dump_json())
            visit.output_digest = persisted_content_digest(changed.model_dump_json())
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_preimplementation_decision_rejects_missing_inference(self):
        await self.failed_preimplementation_decision()
        async with self.database.sessions.begin() as db:
            await db.delete(await db.get(ProductInferenceRequest, TIMEOUT_REQUEST))
            await db.delete(await db.get(InferenceUsage, "2" * 64))
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_preimplementation_terminal_failure_releases_exact_claim(self):
        await self.failed_preimplementation_decision(terminal_failure=True)
        await self.recover_terminal_failure()
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)
        with self.assertRaises(PermissionError):
            await self.release("9-8")

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_preimplementation_terminal_failure_private_stop_writer(self):
        await self.failed_preimplementation_decision(terminal_failure=True, gateway_id=None)
        await self.recover_terminal_failure(receipt_id="gateway-spend-row")
        await self.private_stop_writer()

    async def test_preimplementation_metadata_binds_distinct_receipt(self):
        await self.failed_preimplementation_decision(terminal_failure=True, gateway_id="gateway-call")
        await self.recover_terminal_failure(receipt_id="spend-row", owner="another-request")
        with self.assertRaises(PermissionError):
            await self.release()
        await self.recover_terminal_failure(receipt_id="spend-row")
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)

    async def test_preimplementation_shortened_receipt_cannot_prove_scoped_key(self):
        await self.failed_preimplementation_decision(terminal_failure=True, gateway_id=None)
        await self.recover_terminal_failure(receipt_id="x" * 201)
        async with self.database.sessions() as db:
            row = await db.get(ProductInferenceRequest, TERMINAL_FAILURE_REQUEST)
            self.assertTrue(row.cost_receipt_id.startswith("sha256:"))
            self.assertEqual(row.cost_usd, "0")
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_preimplementation_terminal_failure_rejects_altered_proof(self):
        await self.failed_preimplementation_decision(terminal_failure=True)
        await self.recover_terminal_failure()
        mutations = (
            (ProductInferenceRequest, TERMINAL_FAILURE_REQUEST, {
                "status": "unknown", "gateway_id": "other", "cost_receipt_id": "other",
                "key_hash": "0" * 64, "receipt_key": None, "cost_source": "response_usage",
                "cost_usd": "0.01", "finished_at": None, "recovery_error": "gateway_unavailable",
                "next_attempt_at": "2026-10-30T12:01:00+00:00",
            }),
            (InferenceUsage, TERMINAL_FAILURE_KEY, {
                "status": "completed", "provider": "litellm_included", "provider_request_id": "other",
                "cost_status": "missing", "cost_usd": None, "cost_source": "response_usage",
                "coverage_error": "inconsistent_response_terminal", "graph_visit": 6, "graph_effort": "high",
                "response_id": "response", "response_model": "test", "provider_timestamp": "2026-10-30T12:00:07+00:00",
                "input_tokens": 1, "output_tokens": 1, "total_tokens": 1, "reasoning_tokens": 1,
                "cache_read_tokens": 1, "cache_write_tokens": 1, "finished_at": None,
            }),
            (AgentGraphReservation, "model-3", {"authority_id": "other", "visit": 4, "fingerprint": None}),
            (AgentGraphReservation, "output-3", {"result_digest": None, "settled_units": 2, "fingerprint": "other"}),
            (Connection, "grant", {"revision": 2}),
        )
        for model, key, fields in mutations:
            for field, value in fields.items():
                with self.subTest(model=model.__name__, field=field):
                    async with self.database.sessions() as db:
                        setattr(await db.get(model, key), field, value)
                        await db.flush()
                        with self.assertRaises(PermissionError):
                            await self.release(db=db)
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)

    async def test_preimplementation_terminal_failure_rejects_unordered_attempts(self):
        await self.failed_preimplementation_decision(terminal_failure=True)
        await self.recover_terminal_failure()
        for case in ("overlap", "later", "missing", "missing_last", "forged", "paid", "unknown", "multiple"):
            with self.subTest(case=case):
                async with self.database.sessions() as db:
                    request = await db.get(ProductInferenceRequest, TERMINAL_FAILURE_REQUEST)
                    usage = await db.get(InferenceUsage, TERMINAL_FAILURE_KEY)
                    earlier = await db.get(ProductInferenceRequest, "00000000-0000-4000-8000-000000000007")
                    previous = await db.get(InferenceUsage, earlier.request_key)
                    if case == "overlap":
                        request.created_at = usage.created_at = "2026-10-30T12:00:07.400000+00:00"
                    elif case == "later":
                        earlier.created_at = previous.created_at = "2026-10-30T12:00:07.800000+00:00"
                        earlier.finished_at = previous.finished_at = "2026-10-30T12:00:07.900000+00:00"
                    elif case == "missing":
                        await db.delete(earlier)
                        await db.delete(previous)
                    elif case == "missing_last":
                        await db.delete(request)
                        await db.delete(usage)
                    elif case == "forged":
                        request.receipt_key = usage.receipt_key = "0" * 64
                    elif case == "paid":
                        request.cost_usd = usage.cost_usd = "0.01"
                    elif case == "unknown":
                        request.status, usage.status = "unknown", "interrupted"
                    else:
                        self.fail_completed_pair(earlier, previous)
                    await db.flush()
                    with self.assertRaises(PermissionError):
                        await self.release(db=db)

    async def test_preimplementation_terminal_failure_rejects_classifier_and_history_error(self):
        await self.failed_preimplementation_decision()
        for key in (TIMEOUT_REQUEST, "00000000-0000-4000-8000-000000000004"):
            with self.subTest(key=key):
                async with self.database.sessions() as db:
                    request = await db.get(ProductInferenceRequest, key)
                    self.fail_completed_pair(request, await db.get(InferenceUsage, request.request_key))
                    await db.flush()
                    with self.assertRaises(PermissionError):
                        await self.release(db=db)

    @staticmethod
    def fail_completed_pair(request, usage):
        request.status = usage.status = "failed"
        usage.response_model = None
        ProductInferenceRecovery._record_charge(request, usage, request.id, "0")

    async def _claimed_worker(self, *, workspace_tool=False, transform=None):
        """Retain the admitted graph and both confirmed tracker writes before implementation."""
        graphs = self.database.graphs
        find = DeterministicNode(
            id="find", label="Find", operation="youtrack_issue_find_or_create", grant_id="yt",
            inputs={key: LiteralBinding(value=value) for key, value in {
                "project": PROJECT, "query": "needle", "summary": "Needle",
            }.items()},
            outputs=("issue_id", "project"), outcomes=("success",),
        )
        claim = DeterministicNode(
            id="claim", label="Claim", operation="youtrack_issue_claim", grant_id="yt",
            inputs={"issue_id": ReferenceBinding(node_id="find", field="issue_id"),
                    "project": LiteralBinding(value=PROJECT)},
            outputs=("issue_id", "project", "state", "comment_id"), outcomes=("success",),
        )
        worker = AgentNode(
            id="implement", label="Implement", selection=ModelSelection(model="test"),
            instructions="Implement.", outcomes=("done",),
            tools=(BuiltinToolRef(name="get_goal"), BuiltinToolRef(name="search_tools")) + (
                (BuiltinToolRef(name="shell"),) if workspace_tool else ()
            ),
        )
        definition = AgentGraphDefinition(
            id="timeout-graph", name="Timeout graph", entry_node_id="find", nodes=(find, claim, worker),
            edges=(
                AgentEdge(id="find-claim", source_node_id="find", on_outcome="success", target_node_id="claim"),
                AgentEdge(id="claim-implement", source_node_id="claim", on_outcome="success",
                          target_node_id="implement"),
                AgentEdge(id="implement-end", source_node_id="implement", on_outcome="done", target_node_id=None),
            ),
        )
        child = None
        if transform is not None:
            definition, child = transform(definition)
        routes = graphs.route_pins(definition)
        admission = AgentGraphAdmission(
            turn_id="turn", root_turn_id="turn", graph_id=definition.id, revision=1,
            revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
            manifest_digest=graphs.manifest_digest(definition, routes),
            deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        )
        authority = graphs.root_authority_identity("turn")
        values = (
            {"issue_id": ISSUE, "id_readable": "TSK-9", "project": {"id": PROJECT}},
            {"issue_id": ISSUE, "id_readable": "TSK-9", "project": {"id": PROJECT},
             "state": "In Progress", "session_id": "session", "comment_id": CLAIM_COMMENT,
             "claim_turn_id": "turn"},
        )
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.status, turn.result, turn.result_accepted, turn.result_fingerprint = "failed", None, None, None
            turn.created_at, turn.finished_at = "2026-10-30T12:00:00+00:00", "2026-10-30T12:00:08+00:00"
            (await db.get(Goal, "session")).status = "blocked"
            db.add(admission)
            db.add(AgentGraphRun(
                turn_id="turn", node_id=worker.id, visit=7 if child else 3,
                transitions=4 if child else 2, state="blocked",
            ))
            for ordinal, node, value in ((1, find, values[0]), (2, claim, values[1])):
                started = f"2026-10-30T12:00:0{ordinal}+00:00"
                settled = f"2026-10-30T12:00:0{ordinal}.500000+00:00"
                pinned = replace(self.scope, graph=graphs.pin(admission, node, ordinal), authority_id=authority)
                binding = ConnectorBinding(
                    scope=pinned, operation=node.operation, grant_id="yt",
                    run_id=f"turn:visit:{ordinal}", call_id=f"visit_{ordinal}", input_id="turn",
                )
                args = ({"project": PROJECT, "query": "needle", "summary": "Needle"} if ordinal == 1
                        else {"project": PROJECT, "issue_id": ISSUE})
                serialized = json.dumps(args, sort_keys=True, default=str)
                name = scoped_operation_name("youtrack", "yt", node.operation)
                evidence = ConnectorEvidence(
                    binding=binding, requester_auth_version=1, requester_role="admin",
                    phase="confirmed" if ordinal == 1 else "dispatch_claimed",
                    dispatch=None if ordinal == 1 else ConnectorDispatch(
                        method="POST", path=f"/api/issues/{ISSUE}/comments",
                        payload={"text": "claim"}, before={"State": "Open"},
                        desired={"State": "In Progress"}, claimed_at=started,
                    ),
                    acknowledgement=None if ordinal == 1 else {"comment_id": CLAIM_COMMENT},
                    observations=[ConnectorObservation(outcome="confirmed", basis="current_state",
                                                       observed_at=settled)],
                    readbacks=[value], host_result={"value": value},
                )
                output = NodeResult(outcome="success", summary=f"Executed {node.operation}",
                                    data=value).model_dump_json()
                db.add(AgentGraphVisit(
                    turn_id="turn", ordinal=ordinal, node_id=node.id, started_at=started,
                    output=self.security.seal(output), output_digest=persisted_content_digest(output),
                    conversation_ref="conversation", next_visit=ordinal + 1,
                ))
                db.add(Effect(
                    id=binding.effect_id(), session_id="session", turn_id="turn", actor_id="owner",
                    tool_name=name, arguments=self.security.seal(serialized),
                    fingerprint=hashlib.sha256(f"{name}:{serialized}".encode()).hexdigest(),
                    state="confirmed", resolution=self.security.seal(evidence.model_dump_json()),
                    created_at=started, settled_at=settled,
                ))
        await self.add_settlement_turn()
        return definition, child

    async def failed_model_timeout(self, *, workspace_tool=False):
        definition, _ = await self._claimed_worker(workspace_tool=workspace_tool)
        graphs = self.database.graphs
        authority = graphs.root_authority_identity("turn")
        worker = definition.node("implement")
        async with self.database.sessions.begin() as db:
            admission = await db.get(AgentGraphAdmission, "turn")
            db.add(AgentGraphVisit(
                turn_id="turn", ordinal=3, node_id="implement", started_at="2026-10-30T12:00:03+00:00",
            ))
            pin = graphs.pin(admission, worker, 3)
            key_hash, request_id, request_key = "1" * 64, TIMEOUT_REQUEST, "2" * 64
            gateway_scope = included_gateway_scope(key_hash)
            receipt_id = "provider-receipt"
            receipt_key = hashlib.sha256(f"{gateway_scope}/{key_hash}/{receipt_id}".encode()).hexdigest()
            db.add(ProductInferenceRequest(
                id=request_id, request_key=request_key, logical_key="logical", session_id="session",
                turn_id="turn", actor_id="owner", authority_version="1", authority_root_id="turn",
                authority_id=authority, model="test", gateway_scope=gateway_scope, key_hash=key_hash,
                status="unknown", gateway_id=request_id, cost_receipt_id=receipt_id, receipt_key=receipt_key,
                cost_source="included_only", created_at="2026-10-30T12:00:04+00:00",
                finished_at="2026-10-30T12:00:06+00:00", owner_pid=1,
                owner_started="2026-10-30T12:00:00+00:00",
            ))
            db.add(InferenceUsage(
                id=request_key, request_key=request_key, session_id="session", turn_id="turn", actor_id="owner",
                model="test", response_model="test", provider="litellm_included",
                provider_request_id=request_id, provider_scope=gateway_scope, operation="inference",
                receipt_key=receipt_key, created_at="2026-10-30T12:00:04+00:00",
                provider_timestamp="2026-10-30T12:00:05+00:00", finished_at="2026-10-30T12:00:06+00:00",
                cost_status="missing", cost_source="included_only", status="interrupted",
                graph_run_id="turn", authority_root_id="turn", authority_id=authority,
                graph_revision=admission.revision, graph_digest=admission.manifest_digest, graph_node_id="implement",
                graph_visit=3, graph_policy_digest=pin.policy_digest,
            ))
            db.add(Event(
                session_id="session", turn_id="turn", kind="inference_included_route_reconciled",
                identity=f"inference-included-route:{request_id}", created_at="2026-10-30T12:00:09+00:00",
                content=json.dumps({
                    "request_id": request_id, "gateway_receipt_id": receipt_id, "previous_cost_source": None,
                    "cost_source": "included_only", "cost": "missing", "evidence": "operator_verified_included_disconnect",
                    "evidence_sha256": "d" * 64, "gateway_pod_uid": "00000000-0000-4000-8000-000000000001",
                }),
            ))

    async def failed_overload_refresh(self, *, commit=False, refusal=INFERENCE_ADMISSION_DENIED_TYPE):
        """Seed one confirmed lookup, claim and GitLab action followed by a read-only CI path."""
        graphs = self.database.graphs
        find = DeterministicNode(
            id="find", label="Find", operation="youtrack_issue_find_or_create", grant_id="yt",
            inputs={key: LiteralBinding(value=value) for key, value in {
                "project": PROJECT, "query": "needle", "summary": "Needle",
            }.items()},
            outputs=("issue_id", "project"), outcomes=("success",),
        )
        claim = DeterministicNode(
            id="claim", label="Claim", operation="youtrack_issue_claim", grant_id="yt",
            inputs={"issue_id": ReferenceBinding(node_id="find", field="issue_id"),
                    "project": LiteralBinding(value=PROJECT)},
            outputs=("issue_id", "project", "state", "comment_id"), outcomes=("success",),
        )
        source_id = "commit_source" if commit else "refresh_source"
        source_node = DeterministicNode(
            id=source_id, label="Commit" if commit else "Refresh",
            operation=("gitlab_create_commit" if commit else REFRESH_OPERATION), grant_id="grant",
            outputs=(("id", "start_sha", "branch", "failure_reason") if commit else
                     ("sha", "parent_ids", "target_current", "source_sha", "target_sha", "failure_reason")),
            outcomes=("success", "unavailable"), success_outcome="success", error_outcome="unavailable",
        )
        pin_id = "commit_pin" if commit else "refresh_pin"
        source_pin = ConditionNode(
            id=pin_id, label="Source pin", predicate="True",
            outcomes=("true", "false", "missing", "error"),
        )
        child_nodes = tuple(
            ConditionNode(
                id=node_id, label=node_id, predicate="True",
                outcomes=("true", "false", "missing", "error"),
            )
            for node_id in ("subject", "identity", "candidate")
        )
        child_edges = []
        for index, node in enumerate(child_nodes):
            for outcome in node.outcomes:
                following = (
                    child_nodes[index + 1].id if outcome == "true" and index + 1 < len(child_nodes) else None
                )
                child_edges.append(AgentEdge(
                    id=f"{node.id}-{outcome}", source_node_id=node.id,
                    on_outcome=outcome, target_node_id=following,
                ))
        child_definition = AgentGraphDefinition(
            id="read-only-child", name="Read only child", entry_node_id="subject",
            nodes=child_nodes, edges=tuple(child_edges),
        )
        ci_policy = SubworkflowNode(
            id="ci_policy", label="CI policy", graph_id=child_definition.id, revision=1,
            terminal_maps={
                "candidate-true": SubworkflowTerminalMap(outcome="success"),
                "candidate-false": SubworkflowTerminalMap(outcome="failure"),
            },
            outcomes=("success", "failure"), success_outcome="success", failure_outcome="failure",
        )
        prior_ci_expected = ConditionNode(
            id="prior_ci_expected", label="Expected CI", predicate="True",
            outcomes=("true", "false", "missing", "error"),
        )
        wait_ci = WaitNode(
            id="wait_ci", label="Wait CI", wait=PredicateWait(
                operation="gitlab_merge_request_ci", grant_id="grant", predicate="True",
                interval_seconds=1, max_attempts=2,
            ),
            timeout_seconds=60, reason="Wait for CI.", outcomes=("satisfied", "timeout", "unavailable"),
        )
        route_ci = ConditionNode(
            id="route_ci", label="Route CI", predicate="True",
            outcomes=("true", "false", "missing", "error"),
        )
        if commit:
            worker = AgentNode(
                id="handoff", label="Handoff", selection=ModelSelection(model="test"),
                instructions="Submit the handoff.", outcomes=("submitted", "blocked"),
                tools=(BuiltinToolRef(name="get_goal"),
                       BuiltinToolRef(name="submit_acceptance_candidate")),
                connector_tools_default=False,
            )
            worker_edges = tuple(
                AgentEdge(id=f"handoff-{outcome}", source_node_id="handoff",
                          on_outcome=outcome, target_node_id=None)
                for outcome in worker.outcomes
            )
        else:
            worker = AgentNode(
                id="ci", label="CI", selection=ModelSelection(model="test"),
                instructions="Check CI.", outputs=("finding",), outcomes=("blocked",),
                tools=(BuiltinToolRef(name="search_tools"),),
            )
            worker_edges = (
                AgentEdge(id="ci-blocked", source_node_id="ci", on_outcome="blocked", target_node_id=None),
            )
        definition = AgentGraphDefinition(
            id="handoff-commit-graph" if commit else "overload-refresh-graph",
            name="Handoff commit graph" if commit else "Overload refresh graph",
            entry_node_id="find",
            nodes=(find, claim, source_node, source_pin, ci_policy, prior_ci_expected, wait_ci,
                   route_ci, worker),
            edges=(
                AgentEdge(id="find-claim", source_node_id="find", on_outcome="success",
                          target_node_id="claim"),
                AgentEdge(id="claim-source", source_node_id="claim", on_outcome="success",
                          target_node_id=source_id),
                AgentEdge(id="source-success", source_node_id=source_id, on_outcome="success",
                          target_node_id=pin_id),
                AgentEdge(id="source-unavailable", source_node_id=source_id, on_outcome="unavailable",
                          target_node_id=None),
                AgentEdge(id=f"{pin_id}-true", source_node_id=pin_id, on_outcome="true",
                          target_node_id="ci_policy"),
                AgentEdge(id=f"{pin_id}-false", source_node_id=pin_id, on_outcome="false",
                          target_node_id=None),
                AgentEdge(id=f"{pin_id}-missing", source_node_id=pin_id, on_outcome="missing",
                          target_node_id=None),
                AgentEdge(id=f"{pin_id}-error", source_node_id=pin_id, on_outcome="error",
                          target_node_id=None),
                AgentEdge(id="policy-success", source_node_id="ci_policy", on_outcome="success",
                          target_node_id=None),
                AgentEdge(id="policy-failure", source_node_id="ci_policy", on_outcome="failure",
                          target_node_id="prior_ci_expected"),
                AgentEdge(id="prior-true", source_node_id="prior_ci_expected", on_outcome="true",
                          target_node_id="wait_ci"),
                AgentEdge(id="prior-false", source_node_id="prior_ci_expected", on_outcome="false",
                          target_node_id=None),
                AgentEdge(id="prior-missing", source_node_id="prior_ci_expected", on_outcome="missing",
                          target_node_id=None),
                AgentEdge(id="prior-error", source_node_id="prior_ci_expected", on_outcome="error",
                          target_node_id=None),
                AgentEdge(id="wait-satisfied", source_node_id="wait_ci", on_outcome="satisfied",
                          target_node_id="route_ci"),
                AgentEdge(id="wait-timeout", source_node_id="wait_ci", on_outcome="timeout",
                          target_node_id=None),
                AgentEdge(id="wait-unavailable", source_node_id="wait_ci", on_outcome="unavailable",
                          target_node_id=None),
                AgentEdge(id="route-true", source_node_id="route_ci", on_outcome="true",
                          target_node_id=None),
                AgentEdge(id="route-false", source_node_id="route_ci", on_outcome="false",
                          target_node_id=worker.id),
                AgentEdge(id="route-missing", source_node_id="route_ci", on_outcome="missing",
                          target_node_id=None),
                AgentEdge(id="route-error", source_node_id="route_ci", on_outcome="error",
                          target_node_id=None),
                *worker_edges,
            ),
        )
        routes = graphs.route_pins(definition)
        admission = AgentGraphAdmission(
            turn_id="turn", root_turn_id="turn", graph_id=definition.id, revision=1,
            revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
            manifest_digest=graphs.manifest_digest(definition, routes),
            deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        )
        authority = graphs.root_authority_identity("turn")
        values = (
            {"issue_id": ISSUE, "id_readable": "TSK-9", "project": {"id": PROJECT}},
            {"issue_id": ISSUE, "id_readable": "TSK-9", "project": {"id": PROJECT},
             "state": "In Progress", "session_id": "session", "comment_id": CLAIM_COMMENT,
             "claim_turn_id": "turn"},
        )
        if commit:
            commit_args = {
                "project_id": "1", "start_sha": "a" * 40, "branch": SOURCE_BRANCH,
                "commit_message": "TSK-9: update the branch",
                "actions": [{"action": "create", "file_path": "file.txt", "content": "changed\n"}],
            }
            commit_payload = {
                "branch": SOURCE_BRANCH,
                "commit_message": commit_args["commit_message"],
                "actions": commit_args["actions"], "force": False,
            }
            commit_desired = {
                "project_id": "1", "branch": SOURCE_BRANCH, "start_sha": commit_args["start_sha"],
                "commit_message": commit_args["commit_message"],
                "changes": [commit_change(action) for action in commit_args["actions"]],
            }
            commit_ack = {
                "id": "e" * 40, "branch": SOURCE_BRANCH,
                "start_sha": commit_args["start_sha"], "project_id": "1",
            }
            commit_host = {
                **commit_ack, "atomic": False,
                "evidence": "Exact isolated branch state observed; attribution is not proven.",
            }
            source_arguments = json.dumps(commit_args, sort_keys=True, default=str)
            source_host = commit_host
            source_output_data = {**commit_host, "failure_reason": None}
            source_operation = "gitlab_create_commit"
            source_dispatch = ConnectorDispatch(
                method="POST", path="/projects/1/repository/commits",
                payload=commit_payload, before={"source_sha": commit_args["start_sha"]},
                desired=commit_desired, claimed_at="2026-10-30T12:00:03+00:00",
            )
            source_ack = commit_ack
            source_readback = commit_ack
        else:
            refresh_args = {
                "project_id": "1", "iid": 7, "mr_id": 70,
                "source_branch": SOURCE_BRANCH,
                "target_branch": "develop", "source_sha": "c" * 40, "target_sha": "d" * 40,
            }
            refresh_desired = {**refresh_args, "sha": "e" * 40, "tree_sha": "f" * 40}
            refresh_result = {
                **refresh_desired, "parent_ids": [refresh_args["source_sha"], refresh_args["target_sha"]],
                "target_current": True, "project_path": "group/project",
            }
            source_arguments = json.dumps(refresh_args, sort_keys=True, default=str)
            source_host = refresh_result
            source_output_data = {**refresh_result, "failure_reason": None}
            source_operation = REFRESH_OPERATION
            source_dispatch = ConnectorDispatch(
                method="POST", path="/group/project.git/git-receive-pack",
                payload=refresh_desired, before=refresh_args, desired=refresh_desired,
                claimed_at="2026-10-30T12:00:03+00:00",
            )
            source_ack = refresh_desired
            source_readback = refresh_result

        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.status, turn.result, turn.result_accepted, turn.result_fingerprint = "failed", None, None, None
            turn.created_at, turn.finished_at = "2026-10-30T12:00:00+00:00", "2026-10-30T12:00:20+00:00"
            goal = await db.get(Goal, "session")
            goal.status = "blocked"
            db.add(admission)
            db.add(AgentGraphRun(turn_id="turn", node_id=worker.id, visit=12, transitions=11, state="blocked"))
            await db.flush()

            def add_visit(ordinal, node_id, *, outcome=None, data=None, next_visit=None,
                          invocation_id=None, started=None, output=None, digest=None, plan=None,
                          plan_fingerprint=None, authority_id=None):
                start = started or f"2026-10-30T12:00:{ordinal:02d}+00:00"
                if output is None and outcome is not None:
                    output = NodeResult(outcome=outcome, summary=f"{node_id} {outcome}",
                                        data=data or {}).model_dump_json()
                row = AgentGraphVisit(
                    turn_id="turn", ordinal=ordinal, node_id=node_id, started_at=start,
                    output=self.security.seal(output) if output is not None else None,
                    output_digest=digest if digest is not None else (
                        persisted_content_digest(output) if output is not None else None
                    ),
                    conversation_ref="conversation" if output is not None else None,
                    next_visit=next_visit, invocation_id=invocation_id, authority_id=authority_id,
                    plan=plan, plan_fingerprint=plan_fingerprint,
                )
                db.add(row)
                return row

            add_visit(1, "find", outcome="success", data=values[0], next_visit=2)
            add_visit(2, "claim", outcome="success", data=values[1], next_visit=3)
            add_visit(3, source_id, outcome="success", data=source_output_data, next_visit=4)
            add_visit(4, pin_id, outcome="true", data={"result": True}, next_visit=5)

            _, invocation, encoded_plan, parent_output = self.single_child_receipt(
                db, ci_policy, child_definition, visit=5, cursor=8, inputs={},
                terminal_edge="candidate-false", state="failed", mapped_data={}, authority_id="a" * 64,
            )
            invocation_id = invocation.id
            policy_visit = add_visit(
                5, "ci_policy", output=parent_output, next_visit=9,
                plan=self.security.seal(encoded_plan),
                plan_fingerprint=hashlib.sha256(encoded_plan.encode()).hexdigest(),
            )
            add_visit(6, "subject", outcome="true", data={"result": True}, next_visit=7,
                      invocation_id=invocation_id, authority_id="a" * 64)
            add_visit(7, "identity", outcome="true", data={"result": True}, next_visit=8,
                      invocation_id=invocation_id, authority_id="a" * 64)
            add_visit(8, "candidate", outcome="false", data={"result": False}, next_visit=None,
                      invocation_id=invocation_id, authority_id="a" * 64)
            self.single_child_terminal(db, policy_visit)
            add_visit(9, "prior_ci_expected", outcome="true", data={"result": True}, next_visit=10)
            wait_data = {"result": {"complete": True, "sha": "e" * 40}}
            add_visit(10, "wait_ci", outcome="satisfied", data=wait_data, next_visit=11)
            add_visit(11, "route_ci", outcome="false", data={"result": False}, next_visit=12)
            add_visit(12, worker.id, started="2026-10-30T12:00:12+00:00")

            for ordinal, node, value in ((1, find, values[0]), (2, claim, values[1])):
                started = f"2026-10-30T12:00:0{ordinal}+00:00"
                settled = f"2026-10-30T12:00:0{ordinal}.500000+00:00"
                pinned = replace(self.scope, graph=graphs.pin(admission, node, ordinal),
                                 authority_id=authority)
                binding = ConnectorBinding(
                    scope=pinned, operation=node.operation, grant_id="yt",
                    run_id=f"turn:visit:{ordinal}", call_id=f"visit_{ordinal}", input_id="turn",
                )
                args = ({"project": PROJECT, "query": "needle", "summary": "Needle"} if ordinal == 1
                        else {"project": PROJECT, "issue_id": ISSUE})
                serialized = json.dumps(args, sort_keys=True, default=str)
                name = scoped_operation_name("youtrack", "yt", node.operation)
                evidence = ConnectorEvidence(
                    binding=binding, requester_auth_version=1, requester_role="admin",
                    phase="confirmed" if ordinal == 1 else "dispatch_claimed",
                    dispatch=None if ordinal == 1 else ConnectorDispatch(
                        method="POST", path=f"/api/issues/{ISSUE}/comments",
                        payload={"text": "claim"}, before={"State": "Open"},
                        desired={"State": "In Progress"}, claimed_at=started,
                    ),
                    acknowledgement=None if ordinal == 1 else {"comment_id": CLAIM_COMMENT},
                    observations=[ConnectorObservation(outcome="confirmed", basis="current_state",
                                                       observed_at=settled)],
                    readbacks=[value], host_result={"value": value},
                )
                db.add(Effect(
                    id=binding.effect_id(), session_id="session", turn_id="turn", actor_id="owner",
                    tool_name=name, arguments=self.security.seal(serialized),
                    fingerprint=hashlib.sha256(f"{name}:{serialized}".encode()).hexdigest(),
                    state="confirmed", resolution=self.security.seal(evidence.model_dump_json()),
                    created_at=started, settled_at=settled,
                ))

            source_pinned = replace(
                self.scope, graph=graphs.pin(admission, source_node, 3), authority_id=authority,
            )
            source_binding = ConnectorBinding(
                scope=source_pinned, operation=source_operation, grant_id="grant",
                run_id="turn:visit:3", call_id="visit_3", input_id="turn",
            )
            source_evidence = ConnectorEvidence(
                binding=source_binding, requester_auth_version=1, requester_role="admin",
                phase="dispatch_claimed", dispatch=source_dispatch,
                acknowledgement=source_ack, readbacks=[source_readback],
                host_result={"value": source_host},
                observations=[ConnectorObservation(
                    outcome="confirmed", basis="current_state",
                    observed_at="2026-10-30T12:00:03.500000+00:00",
                )],
            )
            source_name = scoped_operation_name("gitlab", "grant", source_operation)
            db.add(Effect(
                id=source_binding.effect_id(), session_id="session", turn_id="turn", actor_id="owner",
                tool_name=source_name, arguments=self.security.seal(source_arguments),
                fingerprint=hashlib.sha256(
                    f"{source_name}:{source_arguments}".encode()
                ).hexdigest(),
                state="confirmed", resolution=self.security.seal(source_evidence.model_dump_json()),
                created_at="2026-10-30T12:00:03+00:00", settled_at="2026-10-30T12:00:03.500000+00:00",
            ))

            pinned_wait = graphs.pin(admission, wait_ci, 10)
            from taskonaut.agent_graph_contracts import GraphWaitProgress

            wait_progress = GraphWaitProgress(
                wait_id="graph-wait:turn:10", mode="read_predicate", node_id="wait_ci", visit=10,
                started_at="2026-10-30T12:00:10+00:00", deadline="2026-10-30T12:00:30+00:00",
                attempts=1, max_attempts=2, state="satisfied", reason="Wait for CI.",
            )
            db.add(Event(
                session_id="session", turn_id="turn", kind="graph_wait",
                identity="graph-wait:turn:10",
                content=self.security.seal(json.dumps({
                    "binding": {
                        "manifest_digest": pinned_wait.manifest_digest,
                        "policy_digest": pinned_wait.policy_digest,
                        "node_id": "wait_ci", "visit": 10, "run_id": "turn",
                        "actor_id": "owner", "actor_auth_version": 1, "actor_role": "admin",
                        "input_id": "turn", "goal_generation": goal.generation,
                        "goal_contract": self.database.goals.contract(goal).model_dump(mode="json"),
                        "swarm_id": None,
                    },
                    "progress": wait_progress.model_dump(mode="json"),
                    "result_data": wait_data,
                })),
            ))

            pin = graphs.pin(admission, worker, 12)
            if commit:
                db.add(Event(
                    session_id="session", turn_id="turn", kind=FAILURE_KIND,
                    identity="failure-diagnostics:turn",
                    created_at="2026-10-30T12:00:13+00:00",
                    content=self.security.seal(json.dumps({
                        "exception_chain": [
                            {"type": "ActivityError", "activity_type": HANDOFF_ACTIVITY},
                            {"type": "ApplicationError",
                             "application_type": refusal},
                        ],
                    })),
                ))
            else:
                key_hash, request_id, request_key = "1" * 64, TIMEOUT_REQUEST, "2" * 64
                gateway_scope = included_gateway_scope(key_hash)
                receipt_key = hashlib.sha256(
                    f"{gateway_scope}/{key_hash}/{request_id}".encode(),
                ).hexdigest()
                db.add(ProductInferenceRequest(
                    id=request_id, request_key=request_key, logical_key="logical", session_id="session",
                    turn_id="turn", actor_id="owner", authority_version="1", authority_root_id="turn",
                    authority_id=authority, model="test", gateway_scope=gateway_scope, key_hash=key_hash,
                    status="unknown", gateway_id=request_id, cost_receipt_id=request_id, receipt_key=receipt_key,
                    cost_source="included_only", created_at="2026-10-30T12:00:13+00:00",
                    finished_at="2026-10-30T12:00:14+00:00", owner_pid=1,
                    owner_started="2026-10-30T12:00:00+00:00",
                ))
                db.add(InferenceUsage(
                    id=request_key, request_key=request_key, session_id="session", turn_id="turn",
                    actor_id="owner", model="test", response_model="test", provider="litellm_included",
                    provider_request_id=request_id, provider_scope=gateway_scope, operation="inference",
                    receipt_key=receipt_key, created_at="2026-10-30T12:00:13+00:00",
                    provider_timestamp="2026-10-30T12:00:13.500000+00:00",
                    finished_at="2026-10-30T12:00:14+00:00", cost_status="missing",
                    cost_source="included_only", status="interrupted", graph_run_id="turn",
                    authority_root_id="turn", authority_id=authority, graph_revision=admission.revision,
                    graph_digest=admission.manifest_digest, graph_node_id="ci", graph_visit=12,
                    graph_policy_digest=pin.policy_digest,
                ))
                db.add(Event(
                    session_id="session", turn_id="turn", kind="inference_included_route_reconciled",
                    identity=f"inference-included-route:{request_id}", created_at="2026-10-30T12:00:15+00:00",
                    content=json.dumps({
                        "request_id": request_id, "gateway_receipt_id": request_id,
                        "previous_cost_source": None, "cost_source": "included_only", "cost": "missing",
                        "evidence": "operator_verified_included_overload",
                        "previous_coverage_error": "inconsistent_response_terminal",
                        "evidence_sha256": "d" * 64,
                        "gateway_pod_uid": "00000000-0000-4000-8000-000000000001",
                    }),
                ))
        await self.add_settlement_turn()

    async def test_overload_refresh_ci_releases_exact_claim(self):
        await self.failed_overload_refresh()
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)
        with self.assertRaises(PermissionError):
            await self.release("9-8")

    async def test_overload_refresh_rejects_unverified_refresh_child_and_wait(self):
        await self.failed_overload_refresh()
        refresh_name = scoped_operation_name("gitlab", "grant", REFRESH_OPERATION)
        async with self.database.sessions() as db:
            refresh = await db.scalar(select(Effect).where(Effect.tool_name == refresh_name))
            original_refresh = refresh.resolution
            refresh_evidence = load_evidence(self.database, refresh)
        altered = refresh_evidence.model_copy(update={"acknowledgement": {}})
        async with self.database.sessions.begin() as db:
            refresh = await db.scalar(select(Effect).where(Effect.tool_name == refresh_name))
            refresh.resolution = self.security.seal(altered.model_dump_json())
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            refresh = await db.scalar(select(Effect).where(Effect.tool_name == refresh_name))
            refresh.resolution = original_refresh

        async with self.database.sessions() as db:
            child = await db.get(AgentGraphVisit, ("turn", 8))
            original_authority = child.authority_id
        async with self.database.sessions.begin() as db:
            (await db.get(AgentGraphVisit, ("turn", 8))).authority_id = "b" * 64
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(AgentGraphVisit, ("turn", 8))).authority_id = original_authority

        async with self.database.sessions() as db:
            invocation = await db.scalar(select(AgentGraphInvocation).where(
                AgentGraphInvocation.root_turn_id == "turn",
            ))
            original_state = invocation.state
        async with self.database.sessions.begin() as db:
            (await db.scalar(select(AgentGraphInvocation).where(
                AgentGraphInvocation.root_turn_id == "turn",
            ))).state = "succeeded"
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.scalar(select(AgentGraphInvocation).where(
                AgentGraphInvocation.root_turn_id == "turn",
            ))).state = original_state

        async with self.database.sessions() as db:
            wait = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:10"))
            original_wait = wait.content
        async with self.database.sessions.begin() as db:
            (await db.scalar(select(Event).where(
                Event.identity == "graph-wait:turn:10",
            ))).content = self.security.seal(json.dumps({
                "binding": {}, "progress": {"state": "waiting"}, "result_data": {},
            }))
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.scalar(select(Event).where(
                Event.identity == "graph-wait:turn:10",
            ))).content = original_wait
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)

    async def test_overload_refresh_rejects_mutated_subworkflow_and_wait(self):
        await self.failed_overload_refresh()
        async with self.database.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("turn", 5))
            original_plan = visit.plan
            visit.plan = self.security.seal("{}")
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(AgentGraphVisit, ("turn", 5))).plan = original_plan
            wait = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:10"))
            original_wait = wait.content
            wait.content = self.security.seal(json.dumps({
                "binding": {}, "progress": {"state": "satisfied"},
                "result_data": {"result": {"complete": True, "sha": "e" * 40}},
            }))
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:10"))).content = original_wait
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)

    async def test_handoff_commit_releases_exact_claim(self):
        await self.failed_overload_refresh(commit=True)
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)
        with self.assertRaises(PermissionError):
            await self.release("9-8")

    async def test_handoff_commit_still_releases_after_an_unsent_admission_timeout(self):
        from taskonaut.product_continuation_errors import INFERENCE_ADMISSION_TIMEOUT_TYPE

        await self.failed_overload_refresh(commit=True, refusal=INFERENCE_ADMISSION_TIMEOUT_TYPE)
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)

    async def test_handoff_commit_rejects_unproven_path_and_refusal(self):
        await self.failed_overload_refresh(commit=True)
        commit_name = scoped_operation_name("gitlab", "grant", "gitlab_create_commit")
        async with self.database.sessions() as db:
            commit_row = await db.scalar(select(Effect).where(Effect.tool_name == commit_name))
            original_commit = commit_row.resolution
            commit_evidence = load_evidence(self.database, commit_row)
        for change in ({"force": True}, {"branch": "taskonaut/TSK-8-example-0123456789abcdef"}):
            payload = {**commit_evidence.dispatch.payload, **change}
            altered = commit_evidence.model_copy(update={
                "dispatch": commit_evidence.dispatch.model_copy(update={"payload": payload}),
            })
            async with self.database.sessions.begin() as db:
                row = await db.scalar(select(Effect).where(Effect.tool_name == commit_name))
                row.resolution = self.security.seal(altered.model_dump_json())
            with self.subTest(commit=change), self.assertRaises(PermissionError):
                await self.release()
            async with self.database.sessions.begin() as db:
                row = await db.scalar(select(Effect).where(Effect.tool_name == commit_name))
                row.resolution = original_commit

        async with self.database.sessions() as db:
            wait = await db.scalar(select(Event).where(Event.identity == "graph-wait:turn:10"))
            original_wait_kind = wait.kind
        async with self.database.sessions.begin() as db:
            (await db.scalar(select(Event).where(
                Event.identity == "graph-wait:turn:10",
            ))).kind = "graph_wait_missing"
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.scalar(select(Event).where(
                Event.identity == "graph-wait:turn:10",
            ))).kind = original_wait_kind

        async with self.database.sessions() as db:
            child = await db.scalar(select(Event).where(Event.kind == "graph_subworkflow_terminal"))
            original_child_kind = child.kind
        async with self.database.sessions.begin() as db:
            (await db.scalar(select(Event).where(
                Event.kind == "graph_subworkflow_terminal",
            ))).kind = "graph_subworkflow_terminal_missing"
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.scalar(select(Event).where(
                Event.kind == "graph_subworkflow_terminal_missing",
            ))).kind = original_child_kind

        authority = self.database.graphs.root_authority_identity("turn")
        async with self.database.sessions.begin() as db:
            db.add(ProductInferenceRequest(
                id="handoff-other-request", request_key="3" * 64, logical_key="other",
                session_id="session", turn_id="turn", actor_id="owner",
                authority_version="1", authority_root_id="turn", authority_id=authority,
                model="test", gateway_scope=included_gateway_scope("5" * 64), key_hash="5" * 64,
                status="unknown", created_at="2026-10-30T12:00:13+00:00",
                finished_at="2026-10-30T12:00:14+00:00", owner_pid=1,
                owner_started="2026-10-30T12:00:00+00:00",
            ))
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            await db.delete(await db.get(ProductInferenceRequest, "handoff-other-request"))
            db.add(AgentGraphReservation(
                id="other-reservation", turn_id="turn", visit=12, kind="tool",
                identity="other-reservation", authority_id=authority, fingerprint="a" * 64,
            ))
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            await db.delete(await db.get(AgentGraphReservation, "other-reservation"))

        async with self.database.sessions() as db:
            marker = await db.scalar(select(Event).where(Event.kind == FAILURE_KIND))
            original_marker = marker.content
        async with self.database.sessions.begin() as db:
            (await db.scalar(select(Event).where(Event.kind == FAILURE_KIND))).kind = "missing_admission"
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            marker = await db.scalar(select(Event).where(Event.kind == "missing_admission"))
            marker.kind = FAILURE_KIND
            marker.content = self.security.seal(json.dumps({
                "exception_chain": [
                    {"type": "ActivityError", "activity_type": HANDOFF_ACTIVITY},
                    {"type": "ApplicationError", "application_type": "ModelOverloadedError"},
                ],
            }))
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.scalar(select(Event).where(Event.kind == FAILURE_KIND))).content = original_marker
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)

    async def test_model_timeout_releases_exact_claim(self):
        await self.failed_model_timeout()
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)
        with self.assertRaises(PermissionError):
            await self.release("9-8")

    async def test_overload_requires_request_bound_receipt(self):
        await self.failed_model_timeout()
        async with self.database.sessions.begin() as db:
            event = await db.scalar(select(Event).where(Event.identity == f"inference-included-route:{TIMEOUT_REQUEST}"))
            receipt = json.loads(event.content)
            receipt.update(evidence="operator_verified_included_overload",
                           previous_coverage_error="inconsistent_response_terminal")
            event.content = json.dumps(receipt)
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            request = await db.get(ProductInferenceRequest, TIMEOUT_REQUEST)
            usage = await db.get(InferenceUsage, request.request_key)
            ProductInferenceRecovery._bind_receipt(request, usage, TIMEOUT_REQUEST)
            event = await db.scalar(select(Event).where(Event.identity == f"inference-included-route:{TIMEOUT_REQUEST}"))
            event.content = json.dumps({**receipt, "gateway_receipt_id": TIMEOUT_REQUEST})
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_model_timeout_private_stop_writer(self):
        await self.failed_model_timeout()
        await self.private_stop_writer()

    async def test_model_timeout_rejects_corrupted_path(self):
        await self.failed_model_timeout()
        async with self.database.sessions.begin() as db:
            (await db.get(AgentGraphVisit, ("turn", 1))).next_visit = 3
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_model_timeout_rejects_wrong_inference_binding(self):
        await self.failed_model_timeout()
        async with self.database.sessions.begin() as db:
            (await db.get(InferenceUsage, "2" * 64)).graph_visit = 2
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_model_timeout_rejects_workspace_tools(self):
        await self.failed_model_timeout(workspace_tool=True)
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_model_timeout_rejects_missing_operator_proof(self):
        await self.failed_model_timeout()
        async with self.database.sessions.begin() as db:
            event = await db.scalar(select(Event).where(
                Event.identity == f"inference-included-route:{TIMEOUT_REQUEST}",
            ))
            await db.delete(event)
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_model_timeout_rejects_competing_effect(self):
        await self.failed_model_timeout()
        async with self.database.sessions.begin() as db:
            db.add(Effect(
                id="competing", session_id="session", turn_id="turn", actor_id="owner",
                tool_name="unknown", arguments=self.security.seal("{}"), fingerprint="competing",
                state="confirmed", created_at="2026-10-30T12:00:07+00:00",
                settled_at="2026-10-30T12:00:07+00:00",
            ))
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_model_timeout_rejects_later_inference_request(self):
        await self.failed_model_timeout()
        async with self.database.sessions.begin() as db:
            row = await db.get(ProductInferenceRequest, TIMEOUT_REQUEST)
            db.add(ProductInferenceRequest(
                id="later-request", request_key="3" * 64, logical_key="later",
                session_id=row.session_id, turn_id=row.turn_id, actor_id=row.actor_id,
                authority_version=row.authority_version, authority_root_id=row.authority_root_id,
                authority_id=row.authority_id, model=row.model, gateway_scope=row.gateway_scope,
                key_hash=row.key_hash, status="unknown", created_at="2026-10-30T12:00:07+00:00",
                finished_at="2026-10-30T12:00:07.500000+00:00", owner_pid=1,
                owner_started="2026-10-30T12:00:00+00:00",
            ))
        with self.assertRaises(PermissionError):
            await self.release()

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

    async def failed_not_sent(self, *, node_operation="gitlab_create_commit", refresh=False):
        operation = REFRESH_OPERATION if refresh else "gitlab_create_commit"
        if refresh:
            node_operation = operation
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
            "project_id": 1, "iid": 11, "mr_id": 123,
            "source_branch": "taskonaut/TASK-1-change-0123456789abcdef", "target_branch": "main",
            "source_sha": "a" * 40, "target_sha": "b" * 40,
        } if refresh else {
            "project_id": "1", "start_sha": "a" * 40, "commit_message": "Change",
            "actions": [{"action": "update", "file_path": "file", "content": "x"}],
        }
        serialized = json.dumps(args, sort_keys=True, default=str)
        tool_name = scoped_operation_name("gitlab", "grant", operation)
        commit_binding = ConnectorBinding(
            scope=self.scope, operation=operation, grant_id="grant",
            run_id="turn:visit:2", call_id="visit_2", input_id="turn",
        )
        evidence = ConnectorEvidence(
            binding=commit_binding, requester_auth_version=1, requester_role="admin",
            phase="reserved",
            readbacks=[None],
            observations=[ConnectorObservation(
                outcome="not_dispatched", basis="refused" if refresh else "stale_before_image",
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

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_reconciled_unsent_refresh_releases_only_the_original_claim(self):
        await self.failed_not_sent(refresh=True)
        with self.assertRaises(PermissionError):
            await self.release("9-8")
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
        await self.check_withheld_evidence(refresh=False)

    async def test_failed_root_refuses_unproven_refresh_evidence(self):
        await self.check_withheld_evidence(refresh=True)

    async def check_withheld_evidence(self, *, refresh):
        effect_id = await self.failed_not_sent(refresh=refresh)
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
            "wrong operation basis": changed(observations=[ConnectorObservation(
                outcome="not_dispatched", basis="stale_before_image" if refresh else "refused",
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

    async def blocked_handoff(self, *, opt_in=True):
        from taskonaut.acceptance_tools import AcceptanceCapability

        self.database.graphs.native_toolsets = (AcceptanceCapability(self.service).get_toolset(),)
        if opt_in:
            await self.authorize_review_return()
        await direct_settlement.ReviewReleaseEntry.install_release_graph(self, handoff=True)
        binding = ConnectorBinding(
            scope=self.scope, operation="youtrack_issue_claim", grant_id=self.youtrack_grant.id,
            run_id="turn:visit:1", call_id="visit_1", input_id="turn",
        )
        await self.seed_claim(effect_id=binding.effect_id())
        async with self.database.sessions.begin() as db:
            root = await db.get(Turn, "turn")
            root.status, root.result_accepted, root.result_fingerprint = "completed", True, "origin"
            session = await db.get(Session, "session")
            session.active_turn, session.status = None, "idle"
            run = await db.get(AgentGraphRun, "turn")
            run.state, run.node_id, run.visit = "completed", "handoff", 3
            for ordinal, (node, outcome) in enumerate((("source", "done"), ("route", "false"), ("handoff", "blocked")), 1):
                visit = await db.get(AgentGraphVisit, ("turn", ordinal))
                if visit is None:
                    visit = AgentGraphVisit(turn_id="turn", ordinal=ordinal, node_id=node)
                    db.add(visit)
                raw = NodeResult(outcome=outcome, summary="Recorded result").model_dump_json()
                visit.output, visit.output_digest = self.security.seal(raw), persisted_content_digest(raw)
                visit.conversation_ref = "conversation"
        return "handoff-release:" + binding.effect_id()

    async def test_blocked_handoff_admits_one_stop_and_never_a_repair(self):
        key = await self.blocked_handoff()
        await self.database.goals.tick("session")
        await self.database.goals.tick("session")
        release, = await direct_settlement.ReviewReleaseEntry.release_turns(self, key)
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, "session")
            self.assertEqual((goal.status, goal.source_turn_id, goal.generation), ("blocked", "turn", 1))
            self.assertEqual((await db.get(AgentGraphRun, release.id)).node_id, "stop")
            session = await db.get(Session, "session")
            session.active_turn, session.status = release.id, "running"
            (await db.get(Turn, release.id)).status = "running"
        self.settlement_scope = replace(self.scope, turn_id=release.id)
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)
        async with self.database.sessions.begin() as db:
            (await db.get(Goal, "session")).generation += 1
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_blocked_handoff_requires_owner_opt_in(self):
        key = await self.blocked_handoff(opt_in=False)
        await self.database.goals.tick("session")
        self.assertEqual(await direct_settlement.ReviewReleaseEntry.release_turns(self, key), [])

    async def test_ordinary_turn_with_the_matching_key_has_no_host_release_authority(self):
        key = await self.blocked_handoff()
        await self.add_settlement_turn()
        async with self.database.sessions.begin() as db:
            (await db.get(Goal, "session")).status = "blocked"
            (await db.get(Turn, "settle")).request_key = key
            source = await db.get(AgentGraphAdmission, "turn")
            db.add(AgentGraphAdmission(
                turn_id="settle", root_turn_id="settle", graph_id=source.graph_id,
                revision=source.revision, revision_digest=source.revision_digest,
                manifest=source.manifest, routes=source.routes, manifest_digest=source.manifest_digest,
                deadline=source.deadline,
            ))
            await db.flush()
            db.add(AgentGraphRun(turn_id="settle", node_id="stop", visit=1, transitions=0, state="active"))
        with self.assertRaisesRegex(PermissionError, "blocked handoff changed"):
            await self.release()

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_blocked_handoff_executes_one_stop_without_generating_work(self):
        key = await self.blocked_handoff()
        await self.database.goals.tick("session")
        release, = await direct_settlement.ReviewReleaseEntry.release_turns(self, key)
        await self.finish_release(release, CLAIM_COMMENT)
        async with self.database.sessions() as db:
            turns = list(await db.scalars(select(Turn).where(Turn.session_id == "session")))
            self.assertEqual({t.id for t in turns}, {"turn", release.id})
            self.assertEqual((await db.get(Goal, "session")).status, "blocked")
            stop, = await db.scalars(select(Effect).where(Effect.turn_id == release.id))
            self.assertEqual(stop.state, "confirmed")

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

    async def rejected(self, *, clean_gaps=False, owner_release=True):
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
        if owner_release:
            await self.add_settlement_turn()
        return submission

    async def authorize_review_return(self, value="once"):
        self.policy = self.policy.model_copy(update={"review_return": value, "tracker_completion_stage": "review"})
        self.terms = self.terms.model_copy(update={"acceptance_policy": self.policy})
        self.snapshot = self.snapshot.model_copy(update={"terms": self.terms})
        self.scope.goal_contract = self.snapshot
        async with self.database.sessions.begin() as db:
            goal = await db.get(Goal, "session")
            goal.contract_terms = self.security.seal(self.terms.model_dump_json())
            (await db.get(GoalTurn, "turn")).contract_snapshot = self.security.seal(self.snapshot.model_dump_json())

    async def test_only_opted_in_rejected_source_can_automatically_return(self):
        await direct_settlement.ReviewReleaseEntry.install_release_graph(self)
        submission = await self.rejected(owner_release=False)
        async with self.database.sessions() as db:
            with self.assertRaises(PermissionError):
                await rejected_source(self.database, db, await db.get(Goal, "session"), submission)
        self.assertEqual(await direct_settlement.ReviewReleaseEntry.release_turns(self, RELEASE_PREFIX + submission), [])

    async def test_fixed_project_rejection_admits_release_without_account_scope(self):
        from taskonaut.models import Connection

        product = self.youtrack_grant.policy["product"]
        del product["account_scope"]
        product.update(access="project", project_id=PROJECT)
        async with self.database.sessions.begin() as db:
            (await db.get(Connection, self.youtrack_grant.id)).policy = json.dumps(self.youtrack_grant.policy)
            (await db.get(Goal, "session")).grants_key = self.scope.grants_key
        submission, release = await self.pending_review_release()
        self.assertEqual(release.request_key, RELEASE_PREFIX + submission)

    async def test_rejection_admits_one_pinned_stop_even_after_replay(self):
        await self.authorize_review_return()
        await direct_settlement.ReviewReleaseEntry.install_release_graph(self, include_nonterminal=True)
        submission = await self.rejected(owner_release=False)
        self.assertTrue(await self.service.replay(submission))
        turn, = await direct_settlement.ReviewReleaseEntry.release_turns(self, RELEASE_PREFIX + submission)
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "session")
            session.active_turn, session.status = turn.id, "running"
            (await db.get(Turn, turn.id)).status = "running"
        self.settlement_scope = replace(self.scope, turn_id=turn.id)
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "review")).result_fingerprint = "different"
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_return_requires_same_owner_claim_and_no_concurrent_turn(self):
        await self.authorize_review_return()
        submission = await self.rejected(owner_release=False)
        async with self.database.sessions() as db:
            source = await rejected_source(self.database, db, await db.get(Goal, "session"), submission)
            self.assertEqual(source.claim_comment_id, CLAIM_COMMENT)
            self.assertEqual(source.root.id, "turn")
            self.assertEqual(source.subject.iid, 7)
        await self.add_settlement_turn()
        async with self.database.sessions() as db:
            with self.assertRaises(PermissionError):
                await rejected_source(self.database, db, await db.get(Goal, "session"), submission)

    async def pending_review_release(self, review_return="once"):
        from taskonaut.agent_graph_instance import LaunchInputs, record_inputs

        await self.authorize_review_return(review_return)
        await direct_settlement.ReviewReleaseEntry.install_release_graph(self)
        async with self.database.sessions.begin() as db:
            record_inputs(self.database, db, await db.get(Turn, "turn"),
                          LaunchInputs(parameters={"issue_id": ISSUE, "project": PROJECT}), start_instance=False)
        submission = await self.rejected(owner_release=False)
        turn, = await direct_settlement.ReviewReleaseEntry.release_turns(self, RELEASE_PREFIX + submission)
        return submission, turn

    async def test_unconfirmed_advisory_failure_cannot_mask_review_return(self):
        await self.enable_advisory_ci()
        self.transport.allow_failure = True
        self.transport.job_status = "failed"
        submission, release = await self.pending_review_release()
        self.assertEqual(release.request_key, RELEASE_PREFIX + submission)
        self.assertEqual((self.transport.merge_calls, self.transport.jobs_reads), (0, 0))
        async with self.database.sessions() as db:
            final = await self.service.final(db, submission)
            self.assertFalse(final.accepted)
            self.assertFalse(final.pending)
            self.assertEqual([gap.code for gap in final.gaps], ["review_changes_requested"])
            review, _, _ = await self.service.assigned_review(db, submission)
            self.assertIn(review.receipt_id, final.receipt_references)

    async def saving_review_release(self):
        submission, turn = await self.pending_review_release()
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "session")
            session.active_turn, session.status = turn.id, "saving"
            release = await db.get(Turn, turn.id)
            release.status, release.result_accepted, release.result_fingerprint = "saving", True, "release"
            (await db.get(Goal, "session")).tokens_used = 42
        return submission, turn

    @skipUnless(find_spec("agent_workspace"), "Requires WorkClient")
    async def test_release_answer_starts_one_generated_repair_preserving_terms_and_usage(self):
        goals = self.database.goals
        _, repair = await self.generate_returned_repair()
        async with self.database.sessions() as db:
            goal = await db.get(Goal, "session")
            self.assertEqual((goal.source_turn_id, goal.generation, goal.status, goal.tokens_used),
                             (repair.id, 2, "active", 42))
            self.assertIsNone(goal.acceptance_summary)
            self.assertEqual(self.database.goals.contract(goal).terms, self.terms)
            self.assertIn("Fix it.", self.security.unseal(repair.prompt).decode())
            self.assertEqual((await repair_pin(self.database, db, repair))["source_turn_id"], "turn")
            scope = replace(self.scope, turn_id=repair.id, goal_generation=goal.generation,
                            goal_contract=goals.contract(goal))
            direction = await goals.acceptance_owner_direction(db, scope, repair.id)
            self.assertEqual(direction["owner_inputs"], [{"input_id": "turn", "parent_turn_id": None, "text": "ship"}])
            self.assertEqual(direction["generation"], 2)
            self.assertEqual(direction["origin_turn_id"], repair.id)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, repair.id)
            turn.status, turn.result_accepted = "completed", True
            goal = await db.get(Goal, "session")
            (await db.get(GoalTurn, repair.id)).settled = True
            await goals._tick_in(db, "session")
            self.assertEqual(goal.status, "blocked")

    @skipUnless(find_spec("agent_workspace"), "Requires WorkClient")
    async def test_repeated_review_return_repair_end_without_delivery_still_blocks(self):
        goals = self.database.goals
        _, repair = await self.generate_returned_repair("repeated")
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, repair.id)
            turn.status, turn.result_accepted = "completed", True
            goal = await db.get(Goal, "session")
            (await db.get(GoalTurn, repair.id)).settled = True
            await goals._tick_in(db, "session")
            self.assertEqual(goal.status, "blocked")

    @skipUnless(find_spec("agent_workspace"), "Requires WorkClient")
    async def test_repair_mutation_requires_retained_release_and_review(self):
        submission, repair = await self.generate_returned_repair()
        async with self.database.sessions() as db:
            goal = await db.get(Goal, "session")
            scope = replace(self.scope, turn_id=repair.id, goal_generation=goal.generation,
                            goal_contract=self.database.goals.contract(goal))
            pin = await repair_pin(self.database, db, repair)
            review = await self.database.acceptance.assigned_review(db, submission)
        guard = self.connections.execution._review_repair_mutation
        args = {"issue_id": ISSUE, "project": PROJECT}
        await guard(scope, self.youtrack_grant, "youtrack_issue_claim", args)
        for comment in (None, "7-999"):
            with (patch("taskonaut.integrations.youtrack_claim.confirmed_review_release",
                        new=AsyncMock(return_value={"comment_id": comment})),
                  self.assertRaisesRegex(PermissionError, "release comment")):
                await guard(scope, self.youtrack_grant, "youtrack_issue_claim", args)
        for fingerprint in ("different", None):
            with (patch.object(self.database.acceptance, "assigned_review",
                               new=AsyncMock(return_value=(*review[:2], fingerprint))),
                  self.assertRaisesRegex(PermissionError, "independent review")):
                await guard(scope, self.youtrack_grant, "youtrack_issue_claim", args)
        with (patch.object(self.database.acceptance, "assigned_review", new=AsyncMock(side_effect=PermissionError)),
              self.assertRaises(PermissionError)):
            await guard(scope, self.youtrack_grant, "youtrack_issue_claim", args)
        async with self.database.sessions.begin() as db:
            rows = list(await db.scalars(select(Effect).where(Effect.turn_id == pin["turn_id"])))
            self.assertEqual(len(rows), 1)
            await db.delete(rows[0])
        with self.assertRaises(PermissionError):
            await guard(scope, self.youtrack_grant, "youtrack_issue_claim", args)

    async def test_uncertain_release_preserves_answer_without_return(self):
        submission, release = await self.saving_review_release()
        with patch("taskonaut.integrations.youtrack_claim.confirmed_review_release",
                   new=AsyncMock(side_effect=PermissionError)):
            await self.database.answers.fail(release.id, "interrupted")
        self.assertEqual(await direct_settlement.ReviewReleaseEntry.release_turns(self, REPAIR_PREFIX + submission), [])
        async with self.database.sessions() as db:
            self.assertEqual((await db.get(Turn, release.id)).status, "completed")
            self.assertEqual((await db.get(Goal, "session")).status, "blocked")

    @patch("taskonaut.integrations.youtrack_claim.confirmed_review_release", new=AsyncMock(return_value={"comment_id": "7-100"}))
    async def test_repair_candidate_requires_confirmed_successor_on_the_same_mr(self):
        from native.tests.test_gitlab_issue_proof import ProofFixtureBase

        from taskonaut.acceptance_contracts import DeliverySubject
        from taskonaut.integrations.delivery_review_return import require_repair_candidate

        submission, release = await self.saving_review_release()
        await self.database.answers.settle(release.id)
        repair, = await direct_settlement.ReviewReleaseEntry.release_turns(self, REPAIR_PREFIX + submission)
        async with self.database.sessions() as db:
            pin = await repair_pin(self.database, db, repair)
            subject = DeliverySubject.model_validate(pin["subject"])
            goal = await db.get(Goal, "session")
            scope = replace(self.scope, turn_id=repair.id, goal_generation=goal.generation,
                            goal_contract=self.database.goals.contract(goal))
            changed = subject.model_copy(update={"sha": "9" * 40, "pipeline_id": 88})
            with self.assertRaises(PermissionError):
                await require_repair_candidate(self.database, db, repair, scope, changed)
        fixture = ProofFixtureBase()
        fixture.database, fixture.security = self.database, self.security
        fixture.live_grants = scope.grants
        fixture.gitlab_grant = next(g for g in scope.grants if g.id == subject.grant_id)
        await fixture.seed_commit(scope=scope, commit_id=changed.sha, parent=subject.sha,
                                  branch=subject.source_branch, project=subject.project_id, creates_branch=False)
        async with self.database.sessions() as db:
            self.assertEqual(await require_repair_candidate(self.database, db, repair, scope, changed), pin)
            for bad in (subject, changed.model_copy(update={"iid": 8}), changed.model_copy(update={"sha": "8" * 40})):
                with self.assertRaises(PermissionError):
                    await require_repair_candidate(self.database, db, repair, scope, bad)

    async def release(self, issue=ISSUE, *, db=None):
        return await self.connections.execution._confirmed_tracker_issue(
            self.settlement_scope, self.youtrack_grant,
            {"issue_id": issue, "project": PROJECT}, action="youtrack_issue_stop", dispatch_db=db,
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

    async def historical_refusal(self, *, outcome="changes_requested", record=True, provider=True, wrong_sha=False):
        import native.tests.test_reviewed_merge as reviewed

        from taskonaut.deployment import verify_refusal_history

        await self.enable_advisory_ci()
        branch = "taskonaut/TASK-1-change-0123456789abcdef"
        # The original direct submission predates provider-pinned advisory bases.
        current_subject = self.service.delivery_subject

        async def original_subject(*args, **kwargs):
            subject = await current_subject(*args, **kwargs)
            return subject.model_copy(update={"base_sha": None})

        with patch.object(reviewed, "SOURCE_BRANCH", branch), patch.object(
            self.service, "delivery_subject", original_subject,
        ):
            submission = await self.submit()
        reviewer = await self.open_review(submission)
        await self.finish_review(reviewer, ReviewOpinion(outcome=outcome, reason="Review finding."))
        root_answer = {"turn_id": "turn", "session_id": "session", "actor_id": "owner",
                       "run_id": "00000000-0000-4000-8000-000000000001",
                       "scheduled_event_id": 1, "completed_event_id": 2, "answer_fingerprint": "a" * 64}
        reviewer_answer = {"turn_id": "review", "session_id": "reviewer", "actor_id": "owner",
                           "run_id": "00000000-0000-4000-8000-000000000002",
                           "scheduled_event_id": 3, "completed_event_id": 4, "answer_fingerprint": "b" * 64}
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "turn")).result_fingerprint = root_answer["answer_fingerprint"]
            (await db.get(Turn, "review")).result_fingerprint = reviewer_answer["answer_fingerprint"]
            db.add(DelegatedSession(
                session_id="reviewer", parent_session_id="session", parent_turn_id="turn",
                initial_turn_id="review", actor_id="owner", tool_call_id=f"acceptance:{submission}",
                fingerprint="review", grants=self.security.seal("{}"), depth=1, name="Review", avatar=0,
            ))
            _, value = await self.service.load(db, submission)
            subject = value.candidate.subject
            pipeline = {"id": subject.pipeline_id, "project_id": int(subject.project_id), "sha": subject.sha,
                        "ref": "refs/merge-requests/7/head", "source": "merge_request_event", "status": "success"}
            observation = {"complete": True, "project_id": subject.project_id, "sha": subject.sha,
                           "ref": pipeline["ref"], "source": pipeline["source"], "pipeline": pipeline,
                           "jobs": [{"id": 1, "name": "test", "stage": "test",
                                     "status": "failed", "allow_failure": True}], "trigger_jobs": []}
            if wrong_sha:
                observation["sha"] = "f" * 40
            if provider:
                evidence = {"observation": observation, "started_at": "start", "finished_at": "end"}
                await self.service.record(db, submission, "provider", identity(json.dumps(evidence, sort_keys=True)),
                                          evidence)
        binding = ConnectorBinding(
            scope=self.scope, operation="youtrack_issue_claim", grant_id=self.youtrack_grant.id,
            run_id="turn:visit:1", call_id="visit_1", input_id="turn",
        )
        await self.seed_claim(effect_id=binding.effect_id())
        node = DeterministicNode(id="refresh", label="Refresh", operation=REFRESH_OPERATION, grant_id="grant",
                                 outputs=("sha",), outcomes=("success",))
        definition = AgentGraphDefinition(
            id="refresh-graph", name="Refresh", entry_node_id="refresh", nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id="refresh", on_outcome="success", target_node_id=None),),
        )
        graphs = self.database.graphs
        routes = graphs.route_pins(definition)
        admission = AgentGraphAdmission(
            turn_id="turn", root_turn_id="turn", graph_id=definition.id, revision=1,
            revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
            manifest_digest=graphs.manifest_digest(definition, routes),
            deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
        )
        pinned = replace(self.scope, graph=graphs.pin(admission, node, 2),
                         authority_id=graphs.root_authority_identity("turn"))
        refresh_binding = ConnectorBinding(scope=pinned, operation=REFRESH_OPERATION, grant_id="grant",
                                           run_id=pinned.root_run_id, call_id="visit_2", input_id="turn")
        args = {"project_id": "1", "iid": 7, "mr_id": 70, "source_branch": branch,
                "target_branch": "develop", "source_sha": "c" * 40, "target_sha": "d" * 40}
        desired = {**args, "sha": "a" * 40, "tree_sha": "e" * 40}
        result = {**desired, "parent_ids": [args["source_sha"], args["target_sha"]],
                  "target_current": True, "project_path": "p"}
        evidence = ConnectorEvidence(
            binding=refresh_binding, requester_auth_version=1, requester_role="admin", phase="dispatch_claimed",
            dispatch=ConnectorDispatch(method="POST", path="/p.git/git-receive-pack", payload=desired,
                                       before=args, desired=desired, claimed_at="2026-10-30T12:00:00+00:00"),
            acknowledgement=desired, readbacks=[result], host_result={"value": result},
            observations=[ConnectorObservation(outcome="confirmed", basis="current_state",
                                               observed_at="2026-10-30T12:00:01+00:00")],
        )
        serialized = json.dumps(args, sort_keys=True, default=str)
        name = scoped_operation_name("gitlab", "grant", REFRESH_OPERATION)
        async with self.database.sessions.begin() as db:
            db.add(Effect(id=refresh_binding.effect_id(), session_id="session", turn_id="turn", actor_id="owner",
                          tool_name=name, arguments=self.security.seal(serialized),
                          fingerprint=hashlib.sha256(f"{name}:{serialized}".encode()).hexdigest(),
                          state="confirmed", resolution=self.security.seal(evidence.model_dump_json()),
                          created_at="2026-10-30T12:00:00+00:00", settled_at="2026-10-30T12:00:01+00:00"))
        await self.database.goals.block_acceptance(submission, "failure")
        if record:
            runtime = SimpleNamespace(database=self.database, security=self.security, connect=AsyncMock())
            with patch("taskonaut.saved_answer_history.verified_saved_answer", side_effect=[root_answer, reviewer_answer]):
                result = await verify_refusal_history(runtime, submission, root_answer["run_id"], reviewer_answer["run_id"])
            self.assertEqual(result["receipt_id"], identity(submission, "refusal_history", "release"))
            self.assertEqual(result["tracker_operation"], "not_requested")
        await self.add_settlement_turn()
        return submission, root_answer, reviewer_answer

    async def test_history_refusal_releases_only_exact_claim(self):
        await self.historical_refusal()
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)
        with self.assertRaises(PermissionError):
            await self.release("9-8")

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_history_refusal_dispatches_host_stop(self):
        await self.historical_refusal()
        await self.private_stop_writer()

    async def test_history_refusal_needs_proof_and_rejects_positive_review(self):
        from taskonaut.refusal_history import refusal_proof

        submission, root, reviewer = await self.historical_refusal(outcome="accepted", record=False)
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions() as db:
            with self.assertRaises(PermissionError):
                await refusal_proof(self.database, db, submission, root, reviewer)

    async def test_history_refusal_rejects_missing_provider_and_proof(self):
        from taskonaut.refusal_history import refusal_proof

        submission, root, reviewer = await self.historical_refusal(record=False, provider=False)
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions() as db:
            with self.assertRaises(PermissionError):
                await refusal_proof(self.database, db, submission, root, reviewer)

    async def test_history_refusal_rejects_extra_provider(self):
        submission, _, _ = await self.historical_refusal()
        async with self.database.sessions.begin() as db:
            await self.service.record(db, submission, "provider", "other", {"observation": {}})
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_history_refusal_rejects_wrong_provider_candidate(self):
        from taskonaut.refusal_history import refusal_proof

        submission, root, reviewer = await self.historical_refusal(record=False, wrong_sha=True)
        async with self.database.sessions() as db:
            with self.assertRaises(ValueError):
                await refusal_proof(self.database, db, submission, root, reviewer)
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_history_refusal_rechecks_identity_and_merge_attempt(self):
        await self.historical_refusal()
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "turn")).result_fingerprint = "d" * 64
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "turn")).result_fingerprint = "a" * 64
            (await db.get(DelegatedSession, "reviewer")).fingerprint = "changed"
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(DelegatedSession, "reviewer")).fingerprint = "review"
            (await db.get(Turn, "review")).result_fingerprint = "c" * 64
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "review")).result_fingerprint = "b" * 64
            db.add(Effect(id="merge-attempt", session_id="session", turn_id="turn", actor_id="owner",
                          tool_name="gitlab_grant_gitlab_merge_merge_request", arguments=self.security.seal("{}"),
                          fingerprint="merge", state="not_dispatched"))
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_history_refusal_rejects_bad_answers_and_conflicting_records(self):
        from taskonaut.refusal_history import refusal_proof

        submission, root, reviewer = await self.historical_refusal()
        for bad in (
            {**root, "actor_id": "other"},
            {**root, "scheduled_event_id": True},
            {**root, "completed_event_id": 1},
            {**root, "run_id": "bad"},
            {**root, "extra": 1},
        ):
            async with self.database.sessions() as db:
                with self.subTest(bad=bad), self.assertRaises(PermissionError):
                    await refusal_proof(self.database, db, submission, bad, reviewer)
        async with self.database.sessions.begin() as db:
            await self.service.record(db, submission, "opinion_conflict", "review", {"conflict": True})
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_history_refusal_rejects_unresolved_descendant(self):
        await self.historical_refusal()
        async with self.database.sessions.begin() as db:
            db.add(Effect(id="uncertain-history", session_id="reviewer", turn_id="review", actor_id="owner",
                          tool_name="unknown", arguments=self.security.seal("{}"),
                          fingerprint="unknown", state="pending"))
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_rejected_root_claim_release(self):
        submission = await self.rejected()
        async with self.database.sessions() as db:
            final = await self.service.final(db, submission)
            self.assertIn("review_changes_requested", [gap.code for gap in final.gaps])
        result = await self.release()
        self.assertEqual(result["comment_id"], CLAIM_COMMENT)
        with self.assertRaises(PermissionError):
            await self.release("9-8")

    async def blocked_final_delivery(self, *, merge_failure=False):
        from taskonaut.acceptance import MergeReceipt
        from taskonaut.acceptance_service import delivery_merge_args
        from taskonaut.models import Message, MessageSource

        await self.authorize_review_return()
        if not merge_failure:
            self.policy = self.policy.model_copy(update={"extra_required_checks": ("test:native 3/3",)})
            self.terms = self.terms.model_copy(update={"acceptance_policy": self.policy})
            self.snapshot = self.snapshot.model_copy(update={"terms": self.terms})
            self.scope.goal_contract = self.snapshot
            async with self.database.sessions.begin() as db:
                (await db.get(Goal, "session")).contract_terms = self.security.seal(self.terms.model_dump_json())
                (await db.get(GoalTurn, "turn")).contract_snapshot = self.security.seal(self.snapshot.model_dump_json())
            jobs = self.transport.jobs

            def named_jobs():
                result = jobs()
                result[1]["name"] = "test:native 3/3"
                return result

            self.transport.jobs = named_jobs
        submission = await self.prepare_reviewed_delivery()
        binding = ConnectorBinding(
            scope=self.scope, operation="youtrack_issue_claim", grant_id=self.youtrack_grant.id,
            run_id="turn:visit:1", call_id="visit_1", input_id="turn",
        )
        await self.seed_claim(effect_id=binding.effect_id())
        if merge_failure:
            async with self.database.sessions() as db:
                row, value = await self.service.load(db, submission)
            subject = value.candidate.subject
            merge_scope = await self.service._merge_scope(row, value)
            args = delivery_merge_args(subject, self.policy)
            merge_binding = ConnectorBinding(
                scope=merge_scope, operation="gitlab_merge_merge_request", grant_id=subject.grant_id,
                run_id=merge_scope.root_run_id, call_id="acceptance_merge", input_id=row.input_id,
                input_turn_id=row.turn_id,
            )
            evidence = ConnectorEvidence(
                binding=merge_binding, requester_auth_version=1, requester_role="admin",
                observations=[ConnectorObservation(outcome="not_dispatched", basis="refused",
                                                   observed_at=datetime.now(UTC).isoformat())],
                readbacks=[None],
            )
            name = scoped_operation_name("gitlab", subject.grant_id, "gitlab_merge_merge_request")
            receipt_id = identity(submission, "merge", "receipt")
            receipt = MergeReceipt(
                receipt_id=receipt_id, candidate=value.candidate, issuer="taskonaut:reviewed-delivery",
                evidence_reference=receipt_id, grant_id=subject.grant_id, project_id=subject.project_id,
                iid=subject.iid, mr_id=subject.mr_id, source_branch=subject.source_branch,
                target_branch=subject.target_branch, source_sha=subject.sha, outcome="failed",
            )
            preflight = await self.service.observe(submission, allow_active_turn_id=merge_scope.turn_id)
            async with self.database.sessions.begin() as db:
                db.add(Effect(
                    id=merge_binding.effect_id(), session_id="session", turn_id=merge_scope.turn_id,
                    actor_id="owner", tool_name=name, arguments=self.security.seal(json.dumps(args)),
                    fingerprint=hashlib.sha256(
                        f"{name}:{json.dumps(args, sort_keys=True, default=str)}".encode()
                    ).hexdigest(), state="not_dispatched", resolution=self.security.seal(evidence.model_dump_json()),
                ))
                await self.service.record(db, submission, "delivery_preflight", "receipt", preflight)
                await self.service.record(db, submission, "merge", "receipt", receipt.model_dump(mode="json"))
            await self.service._close_merge_scope(merge_scope, row.turn_id)
        else:
            self.transport.extra_job_status = "failed"
        with patch.object(self.service, "merge_delivery", new=AsyncMock(return_value=None)):
            self.assertTrue(await self.service.advance(submission))
        await self.add_settlement_turn()
        node = DeterministicNode(id="stop", label="Stop", operation="youtrack_issue_stop", grant_id="yt",
                                 outputs=("state",), outcomes=("success",))
        definition = AgentGraphDefinition(
            id="stop-graph", name="Stop graph", entry_node_id="stop", nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id="stop", on_outcome="success", target_node_id=None),),
        )
        routes = self.database.graphs.route_pins(definition)
        async with self.database.sessions.begin() as db:
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id=definition.id, revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=self.database.graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(Message(session_id="session", turn_id="settle", author_id="owner", role="user",
                           content=self.security.seal("release"), identity="user:settle"))
            await db.flush()
            db.add(MessageSource(message_identity="user:settle", kind="web", mirror=True,
                                 data=self.security.seal({"kind": "web"})))
        return submission

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_blocked_checks_explicit_private_stop(self):
        submission = await self.blocked_final_delivery()
        async with self.database.sessions() as db:
            final = await self.service.final(db, submission)
            self.assertEqual((final.outcome, final.pending), ("failed", False))
            self.assertEqual({gap.code for gap in final.gaps},
                             {"check_not_successful:test:native 3/3:failed", "delivery_merge_missing"})
        await self.private_stop_writer()

    @skipUnless(find_spec("agent_workspace"), "Requires the optional WorkClient")
    async def test_undispatched_merge_explicit_private_stop(self):
        submission = await self.blocked_final_delivery(merge_failure=True)
        async with self.database.sessions() as db:
            final = await self.service.final(db, submission)
            self.assertEqual((final.outcome, final.pending), ("failed", False))
            self.assertEqual({gap.code for gap in final.gaps}, {"delivery_merge_failed", "delivery_merge_missing"})
            effect = await db.get(Effect, self.service._merge_effect_id(submission))
            evidence = load_evidence(self.database, effect)
            self.assertEqual((effect.state, evidence.phase), ("not_dispatched", "reserved"))
            self.assertTrue(evidence.proves_refusal("refused"))
        await self.private_stop_writer()

    async def test_blocked_delivery_rechecks_live_identity_and_owner(self):
        from app.connector_errors import ConnectorError

        from taskonaut.models import MessageSource, User

        await self.blocked_final_delivery()
        self.settlement_scope = await self.private_stop_writer(authorize_only=True)
        self.assertEqual((await self.release())["comment_id"], CLAIM_COMMENT)
        self.transport.state = "merged"
        with self.assertRaises((PermissionError, ConnectorError)):
            await self.release()
        self.transport.state = "opened"
        async with self.database.sessions.begin() as db:
            (await db.get(User, "owner")).auth_version = 2
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(User, "owner")).auth_version = 1
            (await db.get(MessageSource, "user:settle")).data = self.security.seal(
                {"kind": "web", "sent_as_goal": True}
            )
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_blocked_delivery_refuses_competing_and_uncertain_work(self):
        await self.blocked_final_delivery()
        self.settlement_scope = await self.private_stop_writer(authorize_only=True)
        async with self.database.sessions.begin() as db:
            db.add(Effect(id="uncertain-release", session_id="reviewer", turn_id="review", actor_id="owner",
                          tool_name="unknown", arguments=self.security.seal("{}"), fingerprint="unknown",
                          state="pending"))
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            (await db.get(Effect, "uncertain-release")).state = "not_dispatched"
            db.add(Turn(id="competing", session_id="reviewer", actor_id="owner",
                        model=self.settings.default_model, status="running", request_key="competing",
                        request_fingerprint="competing", prompt=self.security.seal("work"), workflow_id="competing"))
        with self.assertRaises(PermissionError):
            await self.release()

    async def test_merge_failure_rejects_sent_or_ambiguous_evidence(self):
        submission = await self.blocked_final_delivery(merge_failure=True)
        self.settlement_scope = await self.private_stop_writer(authorize_only=True)
        effect_id = self.service._merge_effect_id(submission)
        async with self.database.sessions.begin() as db:
            (await db.get(Effect, effect_id)).state = "confirmed"
        with self.assertRaises(PermissionError):
            await self.release()
        async with self.database.sessions.begin() as db:
            effect = await db.get(Effect, effect_id)
            effect.state = "not_dispatched"
            evidence = load_evidence(self.database, effect)
            evidence.acknowledgement = {"unexpected": True}
            effect.resolution = self.security.seal(evidence.model_dump_json())
        with self.assertRaises(PermissionError):
            await self.release()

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

    async def private_stop_writer(self, *, authorize_only=False):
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
        if authorize_only:
            return scope
        await self.execute_stop(scope, grant, args, exercise_recovery=True)

    async def execute_stop(self, scope, grant, args, *, exercise_recovery=False, claim_comment=CLAIM_COMMENT):
        state = {"State": {"name": "In Progress"}, "Agent": "taskonaut",
                 "Agent Session": "session", "Agent Host": "qa-taskonaut"}
        comments = [{"id": claim_comment, "created": 1, "updated": None, "deleted": False,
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
        with (
            patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.connections)),
            patch("agent_workspace.youtrack.transport.http_transport", return_value=request),
        ):
            if exercise_recovery:
                result = await self.connections.execution.tool(
                    scope, grant, "youtrack_issue_stop", args, host_invocation=host,
                )
            else:
                result = (await self.database.graphs.execute_deterministic(scope, scope.turn_id)).data
        self.assertEqual(result["state"], "Open")
        self.assertIn(("POST", "/api/commands"), writes)
        if not exercise_recovery:
            return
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
            patch("taskonaut.integrations.youtrack_claim.recover_stop_operation", new_callable=AsyncMock,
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
