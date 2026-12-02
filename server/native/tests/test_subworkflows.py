"""Pinned subworkflows dispatch bounded children and join typed results."""

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from fastapi import HTTPException
from pydantic import ValidationError
from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy import func, select
from temporalio.exceptions import ApplicationError

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    ConditionNode,
    GraphReference,
    InputBinding,
    LiteralBinding,
    NodeLimits,
    NodeResult,
    ReferenceBinding,
    SubworkflowFanOut,
    SubworkflowJoin,
    SubworkflowNode,
    SubworkflowPlan,
    SubworkflowTerminalMap,
    TimerWait,
    WaitNode,
    WorkspaceCommandSpec,
    WorkspaceNode,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphClosure,
    AgentGraphInvocation,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_service import GraphBudgetExceeded
from taskonaut.contracts import PreparedTurn, RunScope
from taskonaut.database import Database
from taskonaut.goal_models import Goal, GoalTurn
from taskonaut.inference_routes import InferenceRoute
from taskonaut.inference_usage import InferenceUsage
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Session, Turn, User
from taskonaut.runner_contracts import RunnerIdentity, RunnerScope
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.workflow import TurnWorkflow

MODEL = "test-model"


def agent_graph(graph_id, *, require_item=True, outputs=("draft",), model=MODEL):
    inputs = {"item": InputBinding(key="item")} if require_item else {}
    node = AgentNode(
        id="draft", label="Draft", selection=ModelSelection(model=model, effort=None),
        instructions="Draft one bounded item.", inputs=inputs, outputs=outputs,
        outcomes=("done", "failed"), limits=NodeLimits(visits=4, inference_requests=4),
    )
    return AgentGraphDefinition(
        id=graph_id, name=graph_id, entry_node_id="draft", nodes=(node,),
        edges=(
            AgentEdge(id="finish", source_node_id="draft", on_outcome="done", target_node_id=None),
            AgentEdge(id="stop", source_node_id="draft", on_outcome="failed", target_node_id=None),
        ),
        limits={"visits": 32, "transitions": 32, "model_steps": 20, "inference_requests": 20,
                "tool_calls": 20, "deadline_seconds": 3600},
    )


def subworkflow_node(graph_id, revision=1, *, items=None, inputs=None, on_error="collect",
                     workspace="none", max_items=64, max_concurrency=1,
                     terminal_maps=None, limits=None):
    fan_out = None
    if items is not None:
        fan_out = SubworkflowFanOut(
            items=LiteralBinding(value=items), item_key="item",
            max_items=max_items, max_concurrency=max_concurrency,
        )
    return SubworkflowNode(
        id="fan", label="Fan out", graph_id=graph_id, revision=revision,
        inputs=inputs or {}, fan_out=fan_out,
        terminal_maps=terminal_maps or {
            "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
            "stop": SubworkflowTerminalMap(outcome="failure"),
        },
        outcomes=("done", "failed"), success_outcome="done", failure_outcome="failed",
        on_error=on_error, workspace=workspace,
        limits=limits or {"visits": 8, "inference_requests": 8, "deadline_seconds": 600},
    )


def root_graph(graph_id, node, extra_nodes=(), extra_edges=()):
    return AgentGraphDefinition(
        id=graph_id, name=graph_id, entry_node_id=node.id, nodes=(node, *extra_nodes),
        edges=(
            *extra_edges,
            *(AgentEdge(id="finish" if outcome == "done" else "stop", source_node_id=node.id,
                        on_outcome=outcome, target_node_id=None) for outcome in node.outcomes
              if not any(edge.source_node_id == node.id and edge.on_outcome == outcome
                         for edge in extra_edges)),
        ),
        limits={"visits": 32, "transitions": 32, "model_steps": 20, "inference_requests": 20,
                "tool_calls": 20, "deadline_seconds": 3600},
    )


def multi_node_child(graph_id):
    first = AgentNode(
        id="first", label="First", selection=ModelSelection(model=MODEL, effort=None),
        instructions="Draft the item.", inputs={"item": InputBinding(key="item")},
        outputs=("draft",), outcomes=("done",),
        limits=NodeLimits(visits=2, inference_requests=2, deadline_seconds=600),
    )
    second = AgentNode(
        id="second", label="Second", selection=ModelSelection(model=MODEL, effort=None),
        instructions="Refine the draft.",
        inputs={"draft": ReferenceBinding(node_id="first", field="draft")},
        outputs=("draft",), outcomes=("done",),
        limits=NodeLimits(visits=2, inference_requests=2, deadline_seconds=600),
    )
    return AgentGraphDefinition(
        id=graph_id, name=graph_id, entry_node_id="first", nodes=(first, second),
        edges=(
            AgentEdge(id="next", source_node_id="first", on_outcome="done",
                      target_node_id="second"),
            AgentEdge(id="finish", source_node_id="second", on_outcome="done",
                      target_node_id=None),
        ),
        limits={"visits": 8, "transitions": 8, "model_steps": 8, "inference_requests": 8,
                "tool_calls": 8, "deadline_seconds": 600},
    )


def workspace_child(graph_id):
    node = WorkspaceNode(
        id="run", label="Run", remote_inference=False,
        workspace=RunnerIdentity(
            runner_id="test", scope=RunnerScope(actor_id="actor", workspace_key="f" * 64),
            image="test@sha256:" + "d" * 64, source_sha="e" * 40,
            storage_id="test-storage", helpers_sha256="f" * 64,
        ),
        command=WorkspaceCommandSpec(argv=("/usr/bin/true",), cwd=".", timeout_seconds=30,
                                     max_output_bytes=1024),
        outcomes=("success", "failure", "timeout", "output_limit"),
        limits=NodeLimits(visits=1, inference_requests=1, deadline_seconds=300),
    )
    return AgentGraphDefinition(
        id=graph_id, name=graph_id, entry_node_id="run", nodes=(node,),
        edges=tuple(AgentEdge(id=outcome, source_node_id="run", on_outcome=outcome, target_node_id=None)
                    for outcome in node.outcomes),
        limits={"visits": 8, "transitions": 8, "model_steps": 4, "inference_requests": 4,
                "tool_calls": 4, "deadline_seconds": 600},
    )


class SubworkflowFixture(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="subworkflow-")
        self.addCleanup(self.directory.cleanup)
        self.security = Security(Fernet.generate_key())
        self.settings = Settings(
            _env_file=None, data_dir=Path(self.directory.name),
            database_url=f"sqlite+aiosqlite:///{Path(self.directory.name) / 'test.db'}",
            product_mode="standalone", database_schema="", default_model=MODEL,
            model_routes=[
                InferenceRoute(alias=MODEL, model=MODEL, transport="litellm"),
                InferenceRoute(alias="other-model", model="other-model", transport="litellm"),
            ],
        )
        self.database = Database(self.settings, self.security)
        self.graphs = self.database.graphs
        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)
        async with self.database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused",
                        role="admin", enabled=True, auth_version=1))
        async with self.database.sessions.begin() as db:
            db.add(Session(id="session", owner_id="actor", model=MODEL, visibility="private",
                           surface="web", status="running"))

    async def asyncTearDown(self):
        await self.database.engine.dispose()

    async def publish(self, definition, expected=None):
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            from taskonaut.agent_graph_models import AgentGraphDraft

            draft = await db.get(AgentGraphDraft, definition.id)
            expected = draft.version if draft is not None and expected is None else (expected or 0)
            draft = await self.graphs.save(definition, expected, actor, transaction=db)
            return await self.graphs.publish(definition.id, draft.version, actor, transaction=db)

    async def new_turn(self, graph_id, definition, turn_id="root", *, model=MODEL, limits=None):
        publication = await self.publish(definition)
        async with self.database.sessions.begin() as db:
            turn = Turn(
                id=turn_id, session_id="session", actor_id="actor", model=model, status="queued",
                request_key=turn_id, request_fingerprint=turn_id,
                prompt=self.security.seal("root prompt sentinel"), workflow_id=f"turn-{turn_id}",
                connections="[]",
            )
            db.add(turn)
            await db.flush()
            session = await db.get(Session, "session")
            session.active_turn = turn_id
            await self.graphs.admit(
                db, turn,
                SimpleNamespace(graph_id=graph_id, revision=publication.graph.revision,
                                digest=publication.digest, definition=publication.definition),
                definition,
            )
            binding, _ = await self.graphs.binding(db, turn_id)
            scope = RunScope("session", turn_id, "actor", model, visibility="private",
                             surface="web", graph=binding)
            admission = await db.get(AgentGraphAdmission, turn_id)
            policy_limits = limits or {}
            from taskonaut.agent_graph_contracts import GraphAuthorityPolicy

            policy = GraphAuthorityPolicy(
                models=policy_limits.get("models", (model,)),
                tools=policy_limits.get("tools", ()),
                grants=(),
                capability_pins=self.graphs.capability_pins(policy_limits.get("tools", ())),
                deadline=min(datetime.fromisoformat(admission.deadline),
                             datetime.now(UTC) + timedelta(minutes=30)),
                visits=32, transitions=32, model_steps=20, inference_requests=20,
                tool_calls=20, output_bytes=262144,
            )
            authority = await self.graphs.admit_root_authority(db, admission, scope, policy)
            scope = replace(scope, authority_id=authority.id)
            turn.status = "running"
            return scope, publication

    async def plan(self, scope):
        async with self.database.sessions():
            return await self.graphs.plan_subworkflow(scope)

    async def invocations(self, root="root"):
        async with self.database.sessions() as db:
            return list((await db.scalars(select(AgentGraphInvocation).where(
                AgentGraphInvocation.root_turn_id == root,
            ).order_by(AgentGraphInvocation.item_ordinal))).all())

    async def settle(self, invocation, result, edge="finish", root="root"):
        async with self.database.sessions.begin() as db:
            row = await db.get(AgentGraphInvocation, invocation.id)
            await self.graphs.record_invocation(db, row, result, edge)

    async def join(self, scope):
        async with self.database.sessions():
            return await self.graphs.join_subworkflow(scope)


class SubworkflowCoreTests(SubworkflowFixture):
    async def test_retired_optional_tools_do_not_block_nested_child_planning(self):
        child = agent_graph("child-graph")
        node = child.nodes[0].model_copy(update={"tools": (
            BuiltinToolRef(name="read_memory"),
            BuiltinToolRef(name="search_memory"),
            BuiltinToolRef(name="read_plan", required=True),
        )})
        child = child.model_copy(update={"nodes": (node,)})
        original = self.graphs.builtin_snapshot

        def snapshot(name):
            if name == "read_plan":
                return SimpleNamespace(name=name), "test-owner", "a" * 64
            return original(name)

        with patch.object(self.graphs, "builtin_snapshot", side_effect=snapshot):
            await self.publish(child)
            middle = root_graph("middle", subworkflow_node("child-graph", items=["synthetic"]))
            await self.publish(middle)
            outer = subworkflow_node("middle", items=["synthetic"], terminal_maps={
                "finish": SubworkflowTerminalMap(outcome="success", outputs=("results",)),
                "stop": SubworkflowTerminalMap(outcome="failure"),
            })
            scope, _ = await self.new_turn(
                "root", root_graph("root", outer), limits={"tools": ("read_plan",)},
            )
            async with self.database.sessions() as db:
                report = await self.graphs.capability_report(db, "root")
                self.assertEqual(set(report.blocked_operations), {"read_memory", "search_memory"})
            with (patch.object(self.graphs, "capability_report", new=AsyncMock(return_value=None)),
                  self.assertRaises(HTTPException) as caught):
                await self.plan(scope)
            self.assertEqual(caught.exception.status_code, 403)
            self.assertEqual(await self.invocations(), [])
            outer_plan = await self.plan(scope)
            async with self.database.sessions() as db:
                invocation = await db.get(AgentGraphInvocation, outer_plan.items[0].invocation_id)
                binding, _ = await self.graphs.binding(db, "root", invocation_id=invocation.id)
                middle_scope = replace(scope, graph=binding, authority_id=invocation.authority_id)
            inner_plan = await self.plan(middle_scope)
            async with self.database.sessions() as db:
                invocation = await db.get(AgentGraphInvocation, inner_plan.items[0].invocation_id)
                binding, _ = await self.graphs.binding(db, "root", invocation_id=invocation.id)
                child_scope = replace(scope, graph=binding, authority_id=invocation.authority_id)
                policy = await self.graphs.authorize_authority(db, child_scope)
            self.assertEqual(policy.tools, ("read_plan",))
            self.assertEqual(policy.models, (MODEL,))

    async def test_required_retired_tool_is_refused_at_admission(self):
        child = agent_graph("child-graph")
        node = child.nodes[0].model_copy(update={"tools": (BuiltinToolRef(name="read_memory", required=True),)})
        await self.publish(child.model_copy(update={"nodes": (node,)}))
        with self.assertRaises(HTTPException) as caught:
            await self.new_turn("root", root_graph("root", subworkflow_node("child-graph", items=["x"])))
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(caught.exception.detail["reason"], "missing_tool")

    async def test_child_cannot_widen_parent_tool_authority(self):
        child = agent_graph("child-graph")
        node = child.nodes[0].model_copy(update={"tools": (BuiltinToolRef(name="read_plan", required=True),)})
        with patch.object(self.graphs, "builtin_snapshot",
                          return_value=(SimpleNamespace(name="read_plan"), "test-owner", "a" * 64)):
            await self.publish(child.model_copy(update={"nodes": (node,)}))
            scope, _ = await self.new_turn(
                "root", root_graph("root", subworkflow_node("child-graph", items=["x"])),
            )
            with self.assertRaises(HTTPException) as caught:
                await self.plan(scope)
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(await self.invocations(), [])

    async def test_closure_retains_complete_pinned_dependency_closure(self):
        await self.publish(agent_graph("child-graph"))
        parent = root_graph("parent-graph", subworkflow_node("child-graph", items=["a"]))
        await self.publish(parent)
        # The nested parent is itself a subworkflow caller.
        nested_node = subworkflow_node(
            "parent-graph", items=["a"],
            terminal_maps={
                "finish": SubworkflowTerminalMap(outcome="success", outputs=("results",)),
                "stop": SubworkflowTerminalMap(outcome="failure"),
            },
        )
        root = root_graph("root", nested_node)
        scope, _ = await self.new_turn("root", root)
        async with self.database.sessions() as db:
            rows = list((await db.scalars(select(AgentGraphClosure).order_by(
                AgentGraphClosure.graph_id))).all())
        self.assertEqual([(row.graph_id, row.revision, row.depth) for row in rows],
                         [("child-graph", 1, 2), ("parent-graph", 1, 1)])
        self.assertEqual(len({row.closure_digest for row in rows}), 1)
        plan = await self.plan(scope)
        self.assertEqual(plan.graph, GraphReference(id="parent-graph", revision=1))

    async def test_plan_is_idempotent_and_orders_frozen_inputs(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["a", "b"],
                                                        max_concurrency=2)),
        )
        plan = await self.plan(scope)
        self.assertEqual([item.ordinal for item in plan.items], [0, 1])
        self.assertEqual([item.inputs["item"] for item in plan.items], ["a", "b"])
        self.assertEqual(len({item.invocation_id for item in plan.items}), 2)
        self.assertEqual(len({item.visit for item in plan.items}), 2)
        repeated = await self.plan(scope)
        self.assertEqual(repeated, plan)
        async with self.database.sessions() as db:
            history = await self.graphs.steps(db, "root")
        self.assertEqual([step.node_id for step in history.steps], ["fan", "draft", "draft"])
        self.assertTrue(all(step.ordinal == index + 1 for index, step in enumerate(history.steps)))
        rows = await self.invocations()
        self.assertEqual([(row.item_ordinal, row.cursor) for row in rows],
                         [(0, plan.items[0].visit), (1, plan.items[1].visit)])
        async with self.database.sessions() as db:
            visits = await db.scalar(select(func.count()).select_from(AgentGraphVisit))
        self.assertEqual(visits, 3)

    async def test_empty_fan_out_completes_without_dispatch(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=[])),
        )
        plan = await self.plan(scope)
        self.assertEqual(plan.items, ())
        self.assertEqual(await self.invocations(), [])
        join = await self.join(scope)
        self.assertTrue(join.complete)
        self.assertEqual(join.result.outcome, "done")
        self.assertEqual(join.result.data, {"results": []})

    async def test_join_orders_reversed_completion_and_maps_outputs(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["a", "b"],
                                                        max_concurrency=2)),
        )
        await self.plan(scope)
        first, second = await self.invocations()
        await self.settle(second, NodeResult(outcome="done", summary="second",
                                             data={"draft": "B"}))
        await self.settle(first, NodeResult(outcome="done", summary="first",
                                            data={"draft": "A"}))
        join = await self.join(scope)
        self.assertTrue(join.complete)
        self.assertEqual(join.result.outcome, "done")
        self.assertEqual([item["ordinal"] for item in join.result.data["results"]], [0, 1])
        self.assertEqual([item["mapped_data"]["draft"] for item in join.result.data["results"]],
                         ["A", "B"])
        self.assertTrue(all(item["state"] == "succeeded" for item in join.result.data["results"]))

    async def test_collect_policy_keeps_sibling_and_propagates_failure(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["a", "b"],
                                                        max_concurrency=2)),
        )
        await self.plan(scope)
        first, second = await self.invocations()
        await self.settle(first, NodeResult(outcome="done", summary="ok", data={"draft": "A"}))
        await self.settle(second, NodeResult(outcome="failed", summary="child failed"), "stop")
        join = await self.join(scope)
        self.assertTrue(join.complete)
        self.assertEqual(join.result.outcome, "failed")
        self.assertEqual([item["state"] for item in join.result.data["results"]],
                         ["succeeded", "failed"])
        self.assertEqual(join.result.data["results"][1]["error_code"], "child_failure")

    async def test_cancel_remaining_marks_undispatched_and_requests_active(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a", "b", "c"], max_concurrency=2, on_error="cancel_remaining",
            )),
        )
        await self.plan(scope)
        first, second, third = await self.invocations()
        await self.settle(first, NodeResult(outcome="failed", summary="failed"), "stop")
        join = await self.join(scope)
        self.assertFalse(join.complete)
        self.assertEqual(join.cancel_requested, (second.id, third.id))
        async with self.database.sessions():
            cancelled = await self.graphs.cancel_undispatched(
                SimpleNamespace(graph=scope.graph),
            )
        self.assertEqual(cancelled, 2)
        join = await self.join(scope)
        self.assertTrue(join.complete)
        self.assertEqual(join.result.outcome, "failed")
        self.assertEqual([item["state"] for item in join.result.data["results"]],
                         ["failed", "cancelled", "cancelled"])
        self.assertEqual([item["error_code"] for item in join.result.data["results"][1:]],
                         ["not_dispatched", "not_dispatched"])

    async def test_republish_does_not_change_active_run_pins(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["a"])),
        )
        plan = await self.plan(scope)
        async with self.database.sessions() as db:
            before = list((await db.scalars(select(AgentGraphClosure))).all())
        await self.publish(agent_graph("child-graph", require_item=False), expected=2)
        async with self.database.sessions() as db:
            after = list((await db.scalars(select(AgentGraphClosure))).all())
            pinned = await self.graphs.pinned_for_node(
                db, "root", subworkflow_node("child-graph"),
            )
        self.assertEqual([row.closure_digest for row in before], [row.closure_digest for row in after])
        self.assertEqual(pinned.graph, GraphReference(id="child-graph", revision=1))
        self.assertEqual((await self.plan(scope)), plan)
        self.assertEqual((await self.invocations())[0].revision, 1)

    async def test_recursion_depth_and_terminal_mapping_refused_before_dispatch(self):
        recursive = root_graph("recursive", subworkflow_node("recursive", items=["a"]))
        async with self.database.sessions.begin() as db:
            turn = Turn(id="recursive", session_id="session", actor_id="actor", model=MODEL,
                        status="queued", request_key="recursive", request_fingerprint="recursive",
                        prompt=self.security.seal("x"), workflow_id="recursive", connections="[]")
            db.add(turn)
            await db.flush()
            with self.assertRaises(HTTPException) as error:
                await self.graphs.admit(
                    db, turn,
                    SimpleNamespace(graph_id="recursive", revision=1, digest="a" * 64,
                                    definition=recursive),
                    recursive,
                )
        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("recursiv", error.exception.detail)

        await self.publish(agent_graph("depth-leaf", require_item=False))
        deeper = "depth-leaf"
        for index in range(9, 0, -1):
            definition = root_graph(f"depth-{index}", subworkflow_node(deeper))
            await self.publish(definition)
            deeper = f"depth-{index}"
        deep_root = root_graph("depth-root", subworkflow_node("depth-1"))
        async with self.database.sessions.begin() as db:
            turn = Turn(id="deep", session_id="session", actor_id="actor", model=MODEL,
                        status="queued", request_key="deep", request_fingerprint="deep",
                        prompt=self.security.seal("x"), workflow_id="deep", connections="[]")
            db.add(turn)
            await db.flush()
            with self.assertRaises(HTTPException) as error:
                await self.graphs.admit(
                    db, turn,
                    SimpleNamespace(graph_id="depth-root", revision=1, digest="b" * 64,
                                    definition=deep_root),
                    deep_root,
                )
        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("depth", error.exception.detail)

        await self.publish(agent_graph("mapped-child"))
        missing = root_graph("unmapped", subworkflow_node(
            "mapped-child", items=["a"],
            terminal_maps={"finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",))},
        ))
        async with self.database.sessions.begin() as db:
            turn = Turn(id="unmapped", session_id="session", actor_id="actor", model=MODEL,
                        status="queued", request_key="unmapped", request_fingerprint="unmapped",
                        prompt=self.security.seal("x"), workflow_id="unmapped", connections="[]")
            db.add(turn)
            await db.flush()
            with self.assertRaises(HTTPException) as error:
                await self.graphs.admit(
                    db, turn,
                    SimpleNamespace(graph_id="unmapped", revision=1, digest="c" * 64,
                                    definition=missing),
                    missing,
                )
        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("every pinned child terminal edge", error.exception.detail)

    async def test_child_wait_nodes_refused_before_dispatch(self):
        node = WaitNode(
            id="delay", label="Delay", wait=TimerWait(duration_seconds=1), timeout_seconds=2,
            reason="Wait before the next step", outcomes=("satisfied", "timeout", "unavailable"),
            limits=NodeLimits(visits=4, inference_requests=1, deadline_seconds=60),
        )
        child = AgentGraphDefinition(
            id="waiting-child", name="Waiting child", entry_node_id="delay", nodes=(node,),
            edges=(
                AgentEdge(id="satisfied", source_node_id="delay", on_outcome="satisfied", target_node_id=None),
                AgentEdge(id="timeout", source_node_id="delay", on_outcome="timeout", target_node_id=None),
                AgentEdge(id="unavailable", source_node_id="delay", on_outcome="unavailable", target_node_id=None),
            ),
            limits={"visits": 4, "transitions": 4, "model_steps": 1, "inference_requests": 1,
                    "tool_calls": 1, "deadline_seconds": 60},
        )
        await self.publish(child)
        root = root_graph("wait-root", subworkflow_node(
            "waiting-child", items=["a"],
            terminal_maps={
                "satisfied": SubworkflowTerminalMap(outcome="success"),
                "timeout": SubworkflowTerminalMap(outcome="failure"),
                "unavailable": SubworkflowTerminalMap(outcome="failure"),
            },
        ))
        async with self.database.sessions.begin() as db:
            turn = Turn(id="wait-root", session_id="session", actor_id="actor", model=MODEL,
                        status="queued", request_key="wait-root", request_fingerprint="wait-root",
                        prompt=self.security.seal("x"), workflow_id="wait-root", connections="[]")
            db.add(turn)
            await db.flush()
            with self.assertRaises(HTTPException) as error:
                await self.graphs.admit(
                    db, turn,
                    SimpleNamespace(graph_id="wait-root", revision=1, digest="d" * 64, definition=root),
                    root,
                )
        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("wait nodes", error.exception.detail)

    async def test_fan_out_item_limit_refused_before_dispatch(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["a", "b"],
                                                        max_items=1)),
        )
        with self.assertRaises(GraphBudgetExceeded):
            await self.plan(scope)
        self.assertEqual(await self.invocations(), [])

    async def test_child_authority_narrows_and_widening_is_refused(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["a"])),
        )
        await self.plan(scope)
        invocation = (await self.invocations())[0]
        async with self.database.sessions() as db:
            root_policy = await self.graphs.authorize_authority(db, scope)
            binding, child_node = await self.graphs.binding(db, "root", invocation_id=invocation.id)
            child_scope = replace(scope, graph=binding, authority_id=invocation.authority_id)
            child_policy = await self.graphs.authorize_authority(db, child_scope)
        self.assertEqual(child_node.id, "draft")
        self.assertNotEqual(invocation.authority_id, scope.authority_id)
        self.assertEqual(set(child_policy.models), {MODEL})
        self.assertLessEqual(set(child_policy.tools), set(root_policy.tools))
        self.assertLessEqual(set(child_policy.grants), set(root_policy.grants))
        self.assertLessEqual(child_policy.deadline, root_policy.deadline)
        self.assertEqual(child_policy.visits, root_policy.visits)

        reviewer = AgentNode(
            id="reviewer", label="Reviewer", selection=ModelSelection(model="other-model", effort=None),
            instructions="Review.", outcomes=("done",),
            limits=NodeLimits(visits=1, inference_requests=1, deadline_seconds=600),
        )
        widening = root_graph(
            "widening", subworkflow_node("child-graph", items=["a"]),
            extra_nodes=(reviewer,),
            extra_edges=(
                AgentEdge(id="review", source_node_id="fan", on_outcome="done",
                          target_node_id="reviewer"),
                AgentEdge(id="reviewer-done", source_node_id="reviewer", on_outcome="done",
                          target_node_id=None),
            ),
        )
        # The reviewer is reachable but not entered, so the root policy may admit only it.
        scope, _ = await self.new_turn("widening", widening, turn_id="widen", limits={
            "models": ("other-model",),
        })
        with self.assertRaises(HTTPException) as error:
            await self.plan(scope)
        self.assertEqual(error.exception.status_code, 403)
        self.assertIn("outside the root authority", error.exception.detail)

    async def test_invocation_cursor_is_local_and_unique(self):
        await self.publish(agent_graph("child-graph", outputs=("draft",)))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["a", "b"],
                                                        max_concurrency=2)),
        )
        await self.plan(scope)
        first, second = await self.invocations()
        for invocation, value in ((first, "A"), (second, "B")):
            async with self.database.sessions() as db:
                binding, node = await self.graphs.binding(db, "root", invocation_id=invocation.id)
                child_scope = replace(scope, graph=binding, authority_id=invocation.authority_id)
                conversation = ConversationTypeAdapter.dump_json(
                    Conversation(conversation_id=child_scope.conversation_id),
                ).decode()
            self.assertEqual(node.id, "draft")
            self.assertTrue(await self.graphs.complete(
                child_scope, NodeResult(outcome="done", summary=value, data={"draft": value}),
                conversation, SimpleNamespace(put=AsyncMock(return_value="ref")),
            ))
        async with self.database.sessions() as db:
            run = await db.get(AgentGraphRun, "root")
            rows = list((await db.scalars(select(AgentGraphInvocation).order_by(
                AgentGraphInvocation.item_ordinal))).all())
        self.assertEqual(run.visit, 1)
        self.assertEqual([row.state for row in rows], ["succeeded", "succeeded"])
        self.assertNotEqual(rows[0].cursor, rows[1].cursor)
        join = await self.join(scope)
        self.assertEqual([item["mapped_data"]["draft"] for item in join.result.data["results"]],
                         ["A", "B"])

    async def test_prepare_invocation_isolates_prompt_and_conversation(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["a", "b"],
                                                        max_concurrency=2)),
        )
        await self.plan(scope)
        first, second = await self.invocations()
        prepared = await self.database.prepare("root", invocation_id=first.id)
        self.assertIsNone(prepared.conversation)
        self.assertIsNone(prepared.workspace)
        self.assertIn("Pinned subworkflow inputs", prepared.prompt)
        self.assertIn('"item":"a"', prepared.prompt)
        self.assertNotIn("root prompt sentinel", prepared.prompt)
        self.assertEqual(prepared.scope.graph.invocation_id, first.id)
        self.assertEqual(prepared.graph_node.id, "draft")
        other = await self.database.prepare("root", invocation_id=second.id)
        self.assertIn('"item":"b"', other.prompt)
        self.assertNotEqual(prepared.scope.conversation_id, other.scope.conversation_id)
        root_scope = replace(scope, graph=scope.graph)
        self.assertNotEqual(prepared.scope.conversation_id, root_scope.conversation_id)
        # Beginning the child must not write the root turn's preparation.
        begun = await self.graphs.begin(prepared, SimpleNamespace())
        self.assertEqual(begun.graph_node.id, "draft")
        async with self.database.sessions() as db:
            turn = await db.get(Turn, "root")
        self.assertIsNone(turn.preparation)

    async def test_child_multi_visit_settles_only_on_terminal_edge(self):
        await self.publish(multi_node_child("multi-child"))
        root = root_graph("root", subworkflow_node(
            "multi-child", items=["a"],
            terminal_maps={"finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",))},
        ))
        scope, _ = await self.new_turn("root", root)
        await self.plan(scope)
        invocation = (await self.invocations())[0]
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="child")).decode()
        objects = SimpleNamespace(
            put=AsyncMock(return_value="ref-1"),
            get=AsyncMock(return_value=conversation.encode()),
        )

        prepared = await self.database.prepare("root", invocation_id=invocation.id)
        first = await self.graphs.begin(prepared, objects)
        self.assertEqual(first.graph_node.id, "first")
        self.assertIn('"item":"a"', first.prompt)
        terminal = await self.graphs.complete(
            first.scope, NodeResult(outcome="done", summary="first", data={"draft": "A"}),
            conversation, objects,
        )
        self.assertFalse(terminal)
        async with self.database.sessions() as db:
            row = await db.get(AgentGraphInvocation, invocation.id)
            self.assertIsNone(row.result)
            self.assertEqual(row.state, "active")
            self.assertGreater(row.cursor, first.scope.graph.visit)

        prepared = await self.database.prepare("root", invocation_id=invocation.id)
        second = await self.graphs.begin(prepared, objects)
        self.assertEqual(second.graph_node.id, "second")
        self.assertIn('"draft":"A"', second.prompt)
        self.assertIn("Previous node handoff", second.prompt)
        terminal = await self.graphs.complete(
            second.scope, NodeResult(outcome="done", summary="second", data={"draft": "B"}),
            conversation, objects,
        )
        self.assertTrue(terminal)
        join = await self.join(scope)
        self.assertEqual(join.result.outcome, "done")
        self.assertEqual(join.result.data["results"][0]["mapped_data"]["draft"], "B")

    async def test_prepare_invocation_carries_admitted_goal_authority(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["a"])),
        )
        async with self.database.sessions.begin() as db:
            db.add(Goal(
                session_id="session", owner_id="actor", auth_version=1,
                objective=self.security.seal("Research the bounded item."), status="active",
                generation=1, model=MODEL, connections="[]", grants_key=scope.grants_key,
                tokens_used=0, turns=0,
            ))
            db.add(GoalTurn(
                turn_id="root", session_id="session", generation=1, generated=False,
                settled=False, evidence="",
            ))
        scope = replace(scope, goal_generation=1)
        await self.plan(scope)
        invocation = (await self.invocations())[0]
        prepared = await self.database.prepare("root", invocation_id=invocation.id)
        self.assertEqual(prepared.scope.goal_generation, 1)
        self.assertIsNone(prepared.scope.goal_contract)

    async def test_child_begin_reuses_only_its_invocation_conversation(self):
        from taskonaut.agent_graph_contracts import persisted_content_digest

        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["a"])),
        )
        await self.plan(scope)
        invocation = (await self.invocations())[0]
        async with self.database.sessions.begin() as db:
            conversation = ConversationTypeAdapter.dump_json(
                Conversation(conversation_id="child"),
            ).decode()
            previous = await db.get(AgentGraphVisit, ("root", invocation.cursor))
            payload = json.dumps(
                {"outcome": "done", "summary": "earlier", "data": {"draft": "A"}},
                sort_keys=True, separators=(",", ":"),
            )
            previous.conversation_ref = "conversation-ref"
            previous.output = self.security.seal(payload)
            previous.output_digest = persisted_content_digest(payload)
            db.add(AgentGraphVisit(
                turn_id="root", ordinal=99, node_id="draft", invocation_id=invocation.id,
            ))
            row = await db.get(AgentGraphInvocation, invocation.id)
            row.cursor = 99
        prepared = await self.database.prepare("root", invocation_id=invocation.id)
        objects = SimpleNamespace(get=AsyncMock(return_value=conversation.encode()))
        begun = await self.graphs.begin(prepared, objects)
        self.assertEqual(begun.conversation, conversation)
        objects.get.assert_awaited_once_with("conversation-ref")

    async def test_workspace_none_cannot_run_workspace_child(self):
        await self.publish(workspace_child("workspace-child"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "workspace-child", items=[1],
                terminal_maps={
                    "success": SubworkflowTerminalMap(outcome="success"),
                    "failure": SubworkflowTerminalMap(outcome="failure"),
                    "timeout": SubworkflowTerminalMap(outcome="failure"),
                    "output_limit": SubworkflowTerminalMap(outcome="failure"),
                },
            )),
            limits={"models": ()},
        )
        with self.assertRaises(HTTPException) as error:
            await self.plan(scope)
        self.assertEqual(error.exception.status_code, 422)
        self.assertIn("workspace-free", error.exception.detail)

    async def test_shared_serial_requires_serial_contract_and_admitted_workspace(self):
        with self.assertRaises(ValidationError):
            subworkflow_node("child-graph", items=["a"], workspace="shared_serial",
                             max_concurrency=2)

        await self.publish(agent_graph("child-graph"))
        serial = subworkflow_node("child-graph", items=["a"], workspace="shared_serial")
        scope, _ = await self.new_turn("root-serial", root_graph("root-serial", serial), turn_id="serial")
        await self.plan(scope)
        invocation = (await self.invocations("serial"))[0]
        with self.assertRaises(PermissionError):
            await self.database.prepare("serial", invocation_id=invocation.id)

        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "session")
            workspace_key = RunScope("session", "serial", "actor", MODEL, visibility="private").workspace_key
            session.workspace = json.dumps({"provider": "runner", "ref": {"id": "admitted"}})
            session.workspace_scope = workspace_key
        prepared = await self.database.prepare("serial", invocation_id=invocation.id)
        self.assertEqual(prepared.workspace, {"provider": "runner", "ref": {"id": "admitted"}})

        plain = subworkflow_node("child-graph", items=["a"], workspace="none")
        scope, _ = await self.new_turn("root-plain", root_graph("root-plain", plain), turn_id="plain")
        await self.plan(scope)
        invocation = (await self.invocations("plain"))[0]
        prepared = await self.database.prepare("plain", invocation_id=invocation.id)
        self.assertIsNone(prepared.workspace)


class FakeChild:
    """A child workflow handle double for the workflow-level dispatch unit."""

    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.cancelled = False

    def __await__(self):
        async def settled():
            if self.error is not None:
                raise self.error
            return self.result
        return settled().__await__()

    async def cancel(self):
        self.cancelled = True


class SubworkflowWorkflowTests(unittest.IsolatedAsyncioTestCase):
    def scope(self, invocation_id=None):
        from taskonaut.agent_graph_contracts import GraphBinding

        return RunScope(
            "session", "turn", "actor", MODEL,
            graph=GraphBinding(
                run_id="turn", graph=GraphReference(id="root", revision=1),
                revision_digest="a" * 64, manifest_digest="b" * 64, node_id="fan",
                visit=1, policy_digest="c" * 64, invocation_id=invocation_id,
            ),
        )

    def plan(self, count=2, max_concurrency=2, on_error="collect"):
        from taskonaut.agent_graph_contracts import SubworkflowInvocationPlan

        items = tuple(
            SubworkflowInvocationPlan(
                invocation_id=f"{index:064x}", ordinal=index, inputs={"item": str(index)},
                input_fingerprint=f"{index + 10:064x}", authority_id=f"{index + 20:064x}",
                visit=index + 2, deadline=datetime.now(UTC) + timedelta(minutes=5),
            ) for index in range(count)
        )
        return SubworkflowPlan(
            digest="d" * 64, node_id="fan", visit=1, graph=GraphReference(id="child", revision=1),
            dependency_digest="e" * 64, item_key="item", max_concurrency=max_concurrency,
            on_error=on_error, workspace="none", deadline=datetime.now(UTC) + timedelta(minutes=5),
            items=items,
        )

    def node(self, **kwargs):
        return subworkflow_node("child", **kwargs)

    async def run_root(self, *, plan=None, joins=None, handles=None):
        node = self.node(items=["a", "b"])
        prepared = PreparedTurn(scope=self.scope(), prompt="fan out", graph_node=node)
        calls = []
        started = []

        joins = list(joins or [SubworkflowJoin(complete=True, result=NodeResult(
            outcome="done", summary="joined", data={"results": []},
        ))])
        plan = plan or self.plan()
        joins.insert(0, SubworkflowJoin(
            complete=False, pending=tuple(item.invocation_id for item in plan.items),
        ))

        async def execute(name, *positional, **kwargs):
            calls.append(name)
            if name in {"taskonaut_prepare_turn_v1", "taskonaut_begin_graph_visit_v1"}:
                return prepared
            if name == "taskonaut_plan_subworkflow_v1":
                return plan
            if name == "taskonaut_join_subworkflow_v1":
                return joins.pop(0)
            if name == "taskonaut_cancel_undispatched_subworkflow_v1":
                return 1
            if name == "taskonaut_complete_graph_visit_v1":
                return True
            if name == "taskonaut_graph_usage_v1":
                return {"requests": 0}
            if name in {"taskonaut_save_answer_v1"}:
                return True
            if name in {"taskonaut_save_computer_v1"}:
                return None
            if name == "taskonaut_product_drain_checkpoint_v1":
                return SimpleNamespace(paused=False, generation=0)
            if name == "taskonaut_history_limits_v1":
                return SimpleNamespace(max_bytes=10**9, max_events=10**6)
            if name == "taskonaut_preserve_failed_workspace_v1":
                return None
            raise AssertionError(f"Unexpected activity: {name}")

        async def start(*args, **kwargs):
            started.append((args, kwargs))
            return handles.pop(0) if handles else FakeChild(result={"status": "invocation_complete"})

        async def wait(tasks, *, return_when):
            return list(tasks), set()

        with (
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=execute),
            patch("taskonaut.workflow.workflow.start_child_workflow", side_effect=start),
            patch("taskonaut.workflow.workflow.wait", side_effect=wait),
            patch("taskonaut.workflow.workflow.wait_condition", new_callable=AsyncMock),
            patch("taskonaut.workflow.workflow.info",
                  return_value=SimpleNamespace(task_queue="queue")),
            patch("taskonaut.workflow.workflow.now", return_value=datetime(2026, 11, 7, tzinfo=UTC)),
            patch("taskonaut.workflow.AgentEventStream"),
            patch("taskonaut.workflow.current",
                  return_value=SimpleNamespace(agent=SimpleNamespace())),
        ):
            instance = TurnWorkflow("turn")
            value = await instance.run_visit("turn")
        return value, calls, started

    async def test_root_dispatches_bounded_ordered_children_and_saves_once(self):
        value, calls, started = await self.run_root()
        self.assertEqual(value["status"], "completed")
        self.assertEqual(len(started), 2)
        self.assertEqual([item[1]["args"][2] for item in started],
                         [f"{0:064x}", f"{1:064x}"])
        self.assertEqual({item[1]["id_reuse_policy"].name for item in started}, {"REJECT_DUPLICATE"})
        self.assertEqual(calls.count("taskonaut_plan_subworkflow_v1"), 1)
        self.assertEqual(calls.count("taskonaut_join_subworkflow_v1"), 2)
        self.assertEqual(calls.count("taskonaut_save_answer_v1"), 1)

    async def test_cancel_remaining_cancels_active_and_skips_undispatched(self):
        from taskonaut.agent_graph_contracts import SubworkflowInvocationPlan

        plan = SubworkflowPlan(
            digest="d" * 64, node_id="fan", visit=1, graph=GraphReference(id="child", revision=1),
            dependency_digest="e" * 64, item_key="item", max_concurrency=2,
            on_error="cancel_remaining", workspace="none",
            deadline=datetime.now(UTC) + timedelta(minutes=5),
            items=tuple(
                SubworkflowInvocationPlan(
                    invocation_id=f"{index:064x}", ordinal=index, inputs={"item": str(index)},
                    input_fingerprint=f"{index + 10:064x}", authority_id=f"{index + 20:064x}",
                    visit=index + 2, deadline=datetime.now(UTC) + timedelta(minutes=5),
                ) for index in range(3)
            ),
        )
        handles = [FakeChild(result={"status": "invocation_complete"}),
                   FakeChild(result={"status": "invocation_complete"})]
        joins = [
            SubworkflowJoin(complete=False, pending=(f"{0:064x}", f"{1:064x}"),
                            cancel_requested=(f"{0:064x}", f"{1:064x}")),
            SubworkflowJoin(complete=True, result=NodeResult(
                outcome="failed", summary="joined", data={"results": []},
            )),
        ]
        value, calls, started = await self.run_root(plan=plan, joins=joins, handles=handles)
        self.assertEqual(value["status"], "completed")
        self.assertEqual(len(started), 2)
        self.assertTrue(all(handle.cancelled for handle in handles))
        self.assertEqual(calls.count("taskonaut_cancel_undispatched_subworkflow_v1"), 1)

    async def test_child_settlement_never_saves_public_answer(self):
        node = ConditionNode(id="check", label="Check", predicate="True",
                             outcomes=("true", "false", "missing", "error"))
        prepared = PreparedTurn(scope=self.scope(invocation_id="a" * 64), prompt="Check.",
                                graph_node=node)
        calls = []
        output = NodeResult(outcome="true", summary="Checked.", data={"result": True})

        async def execute(name, *positional, **kwargs):
            calls.append(name)
            if name in {"taskonaut_prepare_turn_v1", "taskonaut_begin_graph_visit_v1"}:
                return prepared
            if name == "taskonaut_execute_condition_node_v1":
                return output
            if name == "taskonaut_complete_graph_visit_v1":
                return True
            if name == "taskonaut_product_drain_checkpoint_v1":
                return SimpleNamespace(paused=False, generation=0)
            if name == "taskonaut_history_limits_v1":
                return SimpleNamespace(max_bytes=10**9, max_events=10**6)
            if name == "taskonaut_preserve_failed_workspace_v1":
                return None
            raise AssertionError(f"Unexpected activity: {name}")

        with (
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=execute),
            patch("taskonaut.workflow.workflow.wait_condition", new_callable=AsyncMock),
            patch("taskonaut.workflow.workflow.now", return_value=datetime(2026, 11, 7, tzinfo=UTC)),
            patch("taskonaut.workflow.AgentEventStream"),
            patch("taskonaut.workflow.current", return_value=SimpleNamespace(agent=SimpleNamespace())),
        ):
            instance = TurnWorkflow("turn", invocation="a" * 64)
            value = await instance.run_visit("turn")
        self.assertEqual(value, {"turn_id": "turn", "status": "invocation_complete"})
        self.assertNotIn("taskonaut_save_answer_v1", calls)
        self.assertNotIn("taskonaut_stopped_turn_v1", calls)
        self.assertNotIn("taskonaut_fail_turn_v1", calls)
        self.assertNotIn("taskonaut_save_computer_v1", calls)

    async def test_child_failure_settles_invocation_only(self):
        node = ConditionNode(id="check", label="Check", predicate="True",
                             outcomes=("true", "false", "missing", "error"))
        prepared = PreparedTurn(scope=self.scope(invocation_id="b" * 64), prompt="Check.",
                                graph_node=node)
        calls = []

        async def execute(name, *positional, **kwargs):
            calls.append(name)
            if name in {"taskonaut_prepare_turn_v1", "taskonaut_begin_graph_visit_v1"}:
                return prepared
            if name == "taskonaut_execute_condition_node_v1":
                raise PermissionError("Revoked.")
            if name == "taskonaut_fail_graph_invocation_v1":
                return None
            if name == "taskonaut_product_drain_checkpoint_v1":
                return SimpleNamespace(paused=False, generation=0)
            if name == "taskonaut_history_limits_v1":
                return SimpleNamespace(max_bytes=10**9, max_events=10**6)
            if name == "taskonaut_preserve_failed_workspace_v1":
                return None
            raise AssertionError(f"Unexpected activity: {name}")

        with (
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=execute),
            patch("taskonaut.workflow.workflow.wait_condition", new_callable=AsyncMock),
            patch("taskonaut.workflow.workflow.now", return_value=datetime(2026, 11, 7, tzinfo=UTC)),
            patch("taskonaut.workflow.AgentEventStream"),
            patch("taskonaut.workflow.current", return_value=SimpleNamespace(agent=SimpleNamespace())),
        ):
            instance = TurnWorkflow("turn", invocation="b" * 64)
            with self.assertRaises(ApplicationError):
                await instance.run_visit("turn")
        self.assertIn("taskonaut_fail_graph_invocation_v1", calls)
        self.assertNotIn("taskonaut_fail_turn_v1", calls)
        self.assertNotIn("taskonaut_stopped_turn_v1", calls)


if __name__ == "__main__":
    unittest.main()
