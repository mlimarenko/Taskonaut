"""Pinned subworkflows dispatch bounded children and join typed results."""

import asyncio
import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from fastapi import HTTPException
from pydantic import ValidationError
from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy import event, func, select
from temporalio.exceptions import ApplicationError, ChildWorkflowError, WorkflowAlreadyStartedError

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    ConditionNode,
    GraphParameter,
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
    persisted_content_digest,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphClosure,
    AgentGraphDraft,
    AgentGraphInvocation,
    AgentGraphReservation,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_service import SUBWORKFLOW_TERMINAL_EVENT, GraphBudgetExceeded
from taskonaut.contracts import Grant, PreparedTurn, RunScope
from taskonaut.database import Database
from taskonaut.goal_models import Goal, GoalTurn
from taskonaut.history_handoff import AgentCheckpoint, HistoryHandoff
from taskonaut.inference_routes import InferenceRoute
from taskonaut.inference_usage import InferenceUsage
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Event, Session, Turn, User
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
                     terminal_maps=None, limits=None, max_attempts=1):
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
        on_error=on_error, workspace=workspace, max_attempts=max_attempts,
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
        self.settings.provision_models((MODEL, "other-model"))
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

    async def new_turn(self, graph_id, definition, turn_id="root", *, model=MODEL, limits=None,
                       actor_id="actor", session_id="session", visibility="private", owner_id="actor"):
        publication = await self.publish(definition)
        async with self.database.sessions.begin() as db:
            turn = Turn(
                id=turn_id, session_id=session_id, actor_id=actor_id, model=model, status="queued",
                request_key=turn_id, request_fingerprint=turn_id,
                prompt=self.security.seal("root prompt sentinel"), workflow_id=f"turn-{turn_id}",
                connections="[]",
            )
            db.add(turn)
            await db.flush()
            session = await db.get(Session, session_id)
            if session is None:
                session = Session(id=session_id, owner_id=owner_id, model=model,
                                  visibility=visibility, surface="web", status="running")
                db.add(session)
                await db.flush()
            session.active_turn = turn_id
            await self.graphs.admit(
                db, turn,
                SimpleNamespace(graph_id=graph_id, revision=publication.graph.revision,
                                digest=publication.digest, definition=publication.definition),
                definition,
            )
            binding, _ = await self.graphs.binding(db, turn_id)
            scope = RunScope(session_id, turn_id, actor_id, model, visibility=visibility,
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
                visits=policy_limits.get("visits", 32),
                transitions=policy_limits.get("transitions", 32),
                model_steps=20, inference_requests=20,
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
    def test_projection_requires_a_single_item_and_every_success_mapping(self):
        raw = subworkflow_node("child-graph").model_dump()
        raw["outputs"] = ["results", "draft"]
        for invalid in (
            {"outputs": ["draft"]},
            {"outputs": ["results", "draft", "other"]},
            {"fan_out": subworkflow_node("child-graph", items=["one"]).fan_out},
            {"terminal_maps": {"stop": raw["terminal_maps"]["stop"]}},
            {"terminal_maps": {**raw["terminal_maps"], "other": {"outcome": "success"}}},
        ):
            with self.subTest(fields=invalid.keys()), self.assertRaises(ValidationError):
                SubworkflowNode.model_validate({**raw, **invalid})

    async def test_projected_outputs_bind_parent_inputs_and_replay_from_the_same_receipt(self):
        fields = ("draft", "pending", "count", "note")
        await self.publish(agent_graph("child-graph", require_item=False, outputs=fields))
        caller = SubworkflowNode.model_validate({
            **subworkflow_node("child-graph", terminal_maps={
                "finish": SubworkflowTerminalMap(outcome="success", outputs=fields),
                "stop": SubworkflowTerminalMap(outcome="failure"),
            }).model_dump(),
            "outputs": ("results", *fields),
        })
        check = ConditionNode(
            id="check", label="Check projected values",
            inputs={key: ReferenceBinding(node_id=caller.id, field=key) for key in fields},
            predicate="draft == 'confirmed' and pending is False and count == 0 and note is None",
            outcomes=("true", "false", "missing", "error"),
            limits=NodeLimits(visits=1, inference_requests=0),
        )
        edges = (
            AgentEdge(id="next", source_node_id=caller.id, on_outcome="done", target_node_id=check.id),
            *(AgentEdge(id=f"check-{outcome}", source_node_id=check.id, on_outcome=outcome, target_node_id=None)
              for outcome in check.outcomes),
        )
        scope, _ = await self.new_turn("root", root_graph("root", caller, (check,), edges))
        await self.plan(scope)
        item, = await self.invocations()
        data = {"draft": "confirmed", "pending": False, "count": 0, "note": None}
        await self.settle(item, NodeResult(outcome="done", summary="Confirmed", data=data))
        joined = await self.join(scope)
        self.assertEqual(joined.result.data["results"][0]["mapped_data"], data)
        self.assertEqual(joined.result, (await self.join(scope)).result)
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id=scope.conversation_id)).decode()
        await self.graphs.complete(scope, joined.result, conversation, SimpleNamespace(put=AsyncMock(return_value="ref")))
        async with self.database.sessions() as db:
            binding, _ = await self.graphs.binding(db, "root")
        result = await self.graphs.execute_condition(replace(scope, graph=binding), "root")
        self.assertEqual(result.outcome, "true")

    async def test_authoring_rejects_reexporting_the_whole_child_result_as_a_scalar(self):
        caller = subworkflow_node("child-graph")
        for binding in (ReferenceBinding(node_id=caller.id, field="results"), LiteralBinding(value=["draft"])):
            gate = ConditionNode(
                id="gate", label="Check", inputs={"review": binding}, outputs=("review",),
                predicate="len(review) == 1", outcomes=("true", "false", "missing", "error"),
                limits=NodeLimits(visits=1, inference_requests=0),
            )
            edges = (
                AgentEdge(id="next", source_node_id=caller.id, on_outcome="done", target_node_id=gate.id),
                *(AgentEdge(id=f"gate-{outcome}", source_node_id=gate.id, on_outcome=outcome, target_node_id=None)
                  for outcome in gate.outcomes),
            )
            definition = root_graph("root", caller, (gate,), edges)
            with self.subTest(binding=binding.kind), self.assertRaises(HTTPException) as rejection:
                await self.publish(definition)
            self.assertEqual(rejection.exception.status_code, 422)
            self.assertIn("cannot export non-scalar input 'review'", rejection.exception.detail)

    async def test_failed_child_keeps_diagnostics_but_never_projects_a_success_value(self):
        await self.publish(agent_graph("child-graph", require_item=False))
        raw = subworkflow_node("child-graph").model_dump()
        raw["outputs"] = ("results", "draft")
        raw["terminal_maps"]["stop"]["outputs"] = ("draft",)
        caller = SubworkflowNode.model_validate(raw)
        scope, _ = await self.new_turn("root", root_graph("root", caller))
        await self.plan(scope)
        item, = await self.invocations()
        await self.settle(item, NodeResult(outcome="failed", summary="Refused", data={"draft": "partial"}), "stop")
        joined = await self.join(scope)
        self.assertEqual(joined.result.outcome, "failed")
        self.assertIsNone(joined.result.data["draft"])
        self.assertEqual(joined.result.data["results"][0]["mapped_data"]["draft"], "partial")

    async def test_authoring_and_admission_share_cached_pinned_dependencies(self):
        await self.publish(agent_graph("cached-child", require_item=False))
        first = subworkflow_node("cached-child")
        second = first.model_copy(update={"id": "second"})
        definition = root_graph("cache-root", first, extra_nodes=(second,), extra_edges=(
            AgentEdge(id="next", source_node_id=first.id, on_outcome="done", target_node_id=second.id),
            AgentEdge(id="second-done", source_node_id=second.id, on_outcome="done", target_node_id=None),
            AgentEdge(id="second-failed", source_node_id=second.id, on_outcome="failed", target_node_id=None),
        ))
        async with self.database.sessions() as db:
            actor = await db.get(User, "actor")
            with patch.object(self.graphs, "retained", wraps=self.graphs.retained) as retained:
                await self.graphs.compile_admission(db, actor, definition, first.id, authoring=True)
                self.assertEqual(retained.await_count, 1)

            # The same dependency cache also applies when both nodes are reachable at launch.
            with patch.object(self.graphs, "retained", wraps=self.graphs.retained) as retained:
                await self.graphs.compile_admission(db, actor, definition, first.id)
                self.assertEqual(retained.await_count, 1)
            for mode in (False, True):
                for limit in ("SUBWORKFLOW_MAX_DEPTH", "SUBWORKFLOW_MAX_DEPENDENCIES"):
                    with patch(f"taskonaut.agent_graph_service.{limit}", 0):
                        with self.assertRaises(HTTPException) as error:
                            await self.graphs.compile_admission(db, actor, definition, first.id, authoring=mode)
                        self.assertEqual(error.exception.status_code, 422)

            editable = root_graph("editable", subworkflow_node("cached-child", revision=None))
            with patch.object(self.graphs, "selected", new_callable=AsyncMock) as selected:
                await self.graphs.compile_admission(db, actor, editable, "fan", authoring=True)
                selected.assert_not_awaited()

    async def test_cached_child_does_not_hide_a_deeper_path(self):
        await self.publish(agent_graph("shared-leaf", require_item=False))
        await self.publish(root_graph("middle", subworkflow_node("shared-leaf")))
        first = subworkflow_node("shared-leaf")
        second = subworkflow_node("middle", terminal_maps={
            "finish": SubworkflowTerminalMap(outcome="success"),
            "stop": SubworkflowTerminalMap(outcome="failure"),
        }).model_copy(update={"id": "second"})
        root = root_graph("depth-cache-root", first, extra_nodes=(second,), extra_edges=(
            AgentEdge(id="next", source_node_id=first.id, on_outcome="done", target_node_id=second.id),
            AgentEdge(id="second-done", source_node_id=second.id, on_outcome="done", target_node_id=None),
            AgentEdge(id="second-failed", source_node_id=second.id, on_outcome="failed", target_node_id=None),
        ))
        async with self.database.sessions() as db:
            actor = await db.get(User, "actor")
            with patch("taskonaut.agent_graph_service.SUBWORKFLOW_MAX_DEPTH", 1):
                for mode in (False, True):
                    with self.assertRaises(HTTPException) as error:
                        await self.graphs.compile_admission(db, actor, root, first.id, authoring=mode)
                    self.assertIn("depth", error.exception.detail)

    async def test_pinned_mapping_preflight_and_publication_preserve_head(self):
        from fastapi import FastAPI
        from httpx import ASGITransport, AsyncClient

        from taskonaut.agent_graph_api import routes
        from taskonaut.agent_graph_models import AgentGraphPublication

        child = agent_graph("child-graph").model_copy(update={
            "parameters": (GraphParameter(key="item", label="Item", type="string", required=False, default=""),),
        })
        await self.publish(child)
        good = root_graph("parent", subworkflow_node("child-graph", inputs={"item": LiteralBinding(value="ok")}))
        original = await self.publish(good)
        bad = root_graph("parent", subworkflow_node("child-graph"))

        async def actor():
            async with self.database.sessions() as db:
                return await db.get(User, "actor")

        app = FastAPI()
        app.include_router(routes(SimpleNamespace(database=self.database, settings=self.settings), actor))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/api/settings/agent-graphs/validate", json=bad.model_dump(mode="json"))
            self.assertEqual(response.status_code, 422, response.text)
            self.assertIn("must bind every required child input", response.text)
            response = await client.post("/api/settings/agent-graphs/validate", json=good.model_dump(mode="json"))
            self.assertEqual(response.status_code, 200, response.text)

            async with self.database.sessions.begin() as db:
                user = await db.get(User, "actor")
                draft = await db.get(AgentGraphDraft, "parent")
                saved = await self.graphs.save(bad, draft.version, user, transaction=db)
            response = await client.post(
                "/api/settings/agent-graphs/parent/publish", json={"expected_version": saved.version},
            )
            self.assertEqual(response.status_code, 422, response.text)
            self.assertIn("must bind every required child input", response.text)
            async with self.database.sessions() as db:
                current = await db.get(AgentGraphPublication, "parent")
                self.assertEqual((current.revision, current.digest), (original.graph.revision, original.digest))
                self.assertEqual((await db.get(AgentGraphDraft, "parent")).version, saved.version)

            # Simulate an already-published invalid nested graph from before this fix.
            legacy = root_graph("legacy", subworkflow_node("child-graph"))
            with patch.object(self.graphs, "compile_admission", new_callable=AsyncMock):
                await self.publish(legacy)
            outer = root_graph("outer", subworkflow_node(
                "legacy", terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success"),
                    "stop": SubworkflowTerminalMap(outcome="failure"),
                },
            ))
            response = await client.post("/api/settings/agent-graphs/validate", json=outer.model_dump(mode="json"))
            self.assertEqual(response.status_code, 422, response.text)
            self.assertIn("must bind every required child input", response.text)
            with self.assertRaises(HTTPException):
                await self.publish(outer)

    async def test_child_dispatch_limits_are_local_and_root_authority_is_shared(self):
        child = agent_graph("child-graph")
        child = child.model_copy(update={"limits": child.limits.model_copy(
            update={"tool_calls": 2, "model_steps": 2},
        )})
        await self.publish(child)
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["x"])),
        )
        plan = await self.plan(scope)
        async with self.database.sessions.begin() as db:
            invocation = await db.get(AgentGraphInvocation, plan.items[0].invocation_id)
            binding, _ = await self.graphs.binding(db, "root", invocation_id=invocation.id)
            child_scope = replace(scope, graph=binding, authority_id=invocation.authority_id)
            with (patch.object(self.graphs, "_authorize_visit", wraps=self.graphs._authorize_visit) as visit,
                  patch.object(self.graphs, "consumption", wraps=self.graphs.consumption) as consumption):
                _, child_node, child_policy = await self.database._authorize_scope(child_scope, db=db)
                self.assertEqual(child_node.id, binding.node_id)
                self.assertIsNotNone(child_policy)
                self.assertEqual(visit.await_count, 1)
                self.assertEqual(consumption.await_count, 2)
            with patch.object(self.graphs, "consumption", wraps=self.graphs.consumption) as consumption:
                await self.graphs.authorize_authority(db, scope)
                self.assertEqual(consumption.await_count, 1)
            for counts, reason in (([(1, 0), (100000, 0)], "retained authority"), ([(100000, 0)], "finite graph visit")):
                with (patch.object(self.graphs, "consumption", side_effect=counts),
                      self.assertRaisesRegex(GraphBudgetExceeded, reason)):
                    await self.database._authorize_scope(child_scope, db=db)
            for kind in ("tool", "model"):
                async def reserve(target, identity, kind=kind):
                    result = await self.graphs.reserve(db, target, kind, identity, fingerprint=identity)
                    await db.flush()
                    return result

                for index in range(4):
                    self.assertTrue(await reserve(scope, f"{kind}-parent-{index}"))
                for index in range(2):
                    self.assertTrue(await reserve(child_scope, f"{kind}-child-{index}"))
                with self.assertRaisesRegex(GraphBudgetExceeded, "finite graph dispatch"):
                    await reserve(child_scope, f"{kind}-child-over")
                for index in range(4, 18):
                    self.assertTrue(await reserve(scope, f"{kind}-parent-{index}"))
                with self.assertRaisesRegex(GraphBudgetExceeded, "retained graph authority"):
                    await reserve(child_scope, f"{kind}-root-over")

    async def test_child_authorization_checks_the_live_binding_without_loading_root_payloads(self):
        await self.publish(agent_graph("child-graph"))
        fan = subworkflow_node("child-graph", items=["a", "b"], max_concurrency=2)
        scope, _ = await self.new_turn("root", root_graph("root", fan))
        first, sibling = (await self.plan(scope)).items
        prepared = await self.database.prepare("root", invocation_id=first.invocation_id)
        child = prepared.scope
        statements = []

        def capture(_conn, _cursor, statement, _parameters, _context, _many):
            if "taskonaut_agent_graph_admissions" in statement:
                statements.append(statement)

        engine = self.database.engine.sync_engine
        event.listen(engine, "before_cursor_execute", capture)
        try:
            await self.database.authorize_scope(child)
        finally:
            event.remove(engine, "before_cursor_execute", capture)
        self.assertEqual(len(statements), 1)
        self.assertIn("taskonaut_agent_graph_admissions.manifest_digest", statements[0])
        self.assertNotRegex(statements[0], r"taskonaut_agent_graph_admissions\.(manifest|routes)\b")
        self.assertNotRegex(statements[0], r"taskonaut_agent_graph_invocations\.(inputs|result)\b")

        for invalid in (
            replace(child, authority_id=None),
            replace(child, graph=None),
            replace(child, authority_id=sibling.authority_id),
            replace(child, graph=child.graph.model_copy(update={"run_id": "foreign"})),
            replace(child, graph=child.graph.model_copy(update={"invocation_id": sibling.invocation_id})),
        ):
            with self.assertRaises(PermissionError):
                await self.database.authorize_scope(invalid)

        async with self.database.sessions.begin() as db:
            invocation = await db.get(AgentGraphInvocation, first.invocation_id)
            invocation.cursor = (await db.get(AgentGraphInvocation, sibling.invocation_id)).cursor
        with self.assertRaisesRegex(PermissionError, "cursor is unavailable"):
            await self.database.authorize_scope(child)

    async def test_sibling_requests_compete_for_one_root_hold_and_rollback_the_loser(self):
        await self.publish(agent_graph("child-graph"))
        fan = subworkflow_node("child-graph", items=["a", "b"], max_concurrency=2)
        scope, _ = await self.new_turn("root", root_graph("root", fan))
        await self.plan(scope)
        children = await self.invocations()
        graphs = self.graphs
        async with self.database.sessions() as db:
            scopes = [
                replace(scope, authority_id=child.authority_id,
                        graph=(await graphs.binding(db, "root", invocation_id=child.id))[0])
                for child in children
            ]
            allowance = (await graphs.authorize_authority(db, scope)).output_bytes

        async def admit(child):
            async with self.database.sessions.begin() as db:
                return await graphs.admit_inference(
                    db, child, {"model": MODEL}, {"request_key": child.authority_id}, product=False,
                    logical_identity=child.authority_id, fingerprint=child.authority_id,
                )

        with self.assertRaisesRegex(PermissionError, "child invocation authority"):
            await admit(replace(scopes[0], authority_id=scopes[1].authority_id))
        with (patch.object(graphs, "lock_run", wraps=graphs.lock_run) as lock,
              patch.object(graphs, "_authorize_visit", wraps=graphs._authorize_visit) as visit):
            results = await asyncio.gather(*(admit(child) for child in scopes), return_exceptions=True)
            self.assertEqual((lock.await_count, visit.await_count), (2, 3))
        self.assertCountEqual([type(result) for result in results], [tuple, GraphBudgetExceeded])
        winner = next(child for child, result in zip(scopes, results, strict=True) if isinstance(result, tuple))
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation))).all()
            self.assertCountEqual([(row.kind, row.reserved_units, row.authority_id) for row in rows], [
                ("model", 1, winner.authority_id), ("output", allowance, winner.authority_id),
            ])

    async def test_child_output_cap_narrows_but_does_not_partition_the_root(self):
        child = agent_graph("child-graph")
        child = child.model_copy(update={"limits": child.limits.model_copy(update={"output_bytes": 1024})})
        await self.publish(child)
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["x", "y"])),
        )
        plan = await self.plan(scope)
        graphs = self.graphs
        async with self.database.sessions.begin() as db:
            await graphs.lock_run(db, scope.graph.run_id)
            children = []
            for item in plan.items:
                binding, _ = await graphs.binding(db, "root", invocation_id=item.invocation_id)
                children.append(replace(scope, graph=binding, authority_id=item.authority_id))
            first, second = children
            root_limit = await graphs.output_allowance(db, scope)
            self.assertEqual(root_limit, 262144)
            self.assertEqual(await graphs.output_allowance(db, first), 1024)
            self.assertTrue(await graphs.reserve(db, first, "output", "first", fingerprint="a", units=1024))
            await db.flush()
            self.assertFalse(await graphs.reserve(db, first, "output", "first", fingerprint="a", units=1024))
            with self.assertRaises(GraphBudgetExceeded):
                await graphs.output_allowance(db, first)
            with self.assertRaisesRegex(PermissionError, "original output reservation"):
                await graphs.recovery_output_hold(db, second, "first", fingerprint="a")
            self.assertEqual(await graphs.output_allowance(db, second), 1024)
            await graphs.reserve(db, scope, "output", "root-output", fingerprint="b", units=root_limit - 1025)
            await db.flush()
            self.assertEqual(await graphs.output_allowance(db, second), 1)
            with self.assertRaises(GraphBudgetExceeded):
                await graphs.reserve(db, second, "output", "second", fingerprint="c", units=2)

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

    async def test_child_binding_skips_sibling_json_and_rejects_changed_pins(self):
        await self.publish(agent_graph("child-graph"))
        await self.publish(root_graph("parent-graph", subworkflow_node("child-graph", items=["a"])))
        nested = subworkflow_node(
            "parent-graph", items=["a"],
            terminal_maps={
                "finish": SubworkflowTerminalMap(outcome="success", outputs=("results",)),
                "stop": SubworkflowTerminalMap(outcome="failure"),
            },
        )
        scope, _ = await self.new_turn("root", root_graph("root", nested))
        await self.plan(scope)
        invocation, = await self.invocations()
        closure_statements = []
        payload_statements = []

        def record(_conn, _cursor, statement, parameters, _context, _many):
            normalized = " ".join(statement.split())
            if "taskonaut_agent_graph_closures" not in normalized:
                return
            closure_statements.append((normalized, parameters))
            if normalized.startswith(
                "SELECT taskonaut_agent_graph_closures.definition, "
                "taskonaut_agent_graph_closures.routes FROM taskonaut_agent_graph_closures ",
            ):
                payload_statements.append((normalized, parameters))

        engine = self.database.engine.sync_engine
        event.listen(engine, "before_cursor_execute", record)
        try:
            for _ in range(2):
                async with self.database.sessions() as db:
                    binding, node = await self.graphs.binding(db, "root", invocation_id=invocation.id)
                    self.assertEqual(node.id, "fan")
                    self.assertEqual(binding.graph, GraphReference(id="parent-graph", revision=1))
            self.assertEqual(len(closure_statements), 4)
            self.assertEqual(len(payload_statements), 2)
            for _, parameters in payload_statements:
                self.assertIn("parent-graph", parameters)
                self.assertNotIn("child-graph", parameters)
            closure_statements.clear()
            payload_statements.clear()
            async with self.database.sessions() as db:
                admission = await db.get(AgentGraphAdmission, "root")
                row = await db.get(AgentGraphInvocation, invocation.id)
                pinned = await self.graphs._pinned_invocation_binding(
                    db, admission, row, node, binding.visit,
                )
                self.assertEqual(pinned, binding)
            self.assertEqual(len(closure_statements), 2)
            self.assertEqual(len(payload_statements), 1)
            self.assertNotIn("child-graph", payload_statements[0][1])
        finally:
            event.remove(engine, "before_cursor_execute", record)
        async with self.database.sessions() as db:
            rows = {row.graph_id: row for row in (await db.scalars(select(AgentGraphClosure))).all()}
            admission = await db.get(AgentGraphAdmission, "root")
        target = rows["parent-graph"]
        raw_definition = json.loads(target.definition)
        raw_node = next(item for item in raw_definition["nodes"] if item["id"] == node.id)
        self.assertEqual(binding.policy_digest, persisted_content_digest(json.dumps(raw_node)))
        self.assertEqual(binding.revision_digest, target.revision_digest)
        self.assertEqual(binding.manifest_digest, admission.manifest_digest)

        def changed_definition(raw):
            value = json.loads(raw)
            value["name"] = value["name"] + "-changed"
            return json.dumps(value, sort_keys=True, separators=(",", ":"))

        tamper_cases = (
            ("target depth", "parent-graph", "depth", lambda value: value + 1,
             "The retained subworkflow closure changed."),
            ("sibling depth", "child-graph", "depth", lambda value: value + 1,
             "The retained subworkflow closure changed."),
            ("target revision digest", "parent-graph", "revision_digest", lambda _: "0" * 64,
             "The retained subworkflow closure changed."),
            ("target definition digest", "parent-graph", "definition_digest", lambda _: "0" * 64,
             "The retained subworkflow closure changed."),
            ("target definition", "parent-graph", "definition", changed_definition,
             "The pinned dependency content does not match its digest."),
            ("target routes", "parent-graph", "routes", lambda _: "{",
             "Persisted graph content is invalid."),
        )
        # The fixture's SQL triggers refuse updates to retained closures; drop
        # that guard to simulate a tampered row and prove the reader refuses it.
        async with self.database.engine.begin() as connection:
            await connection.exec_driver_sql(
                "DROP TRIGGER IF EXISTS taskonaut_agent_graph_closures_update_immutable",
            )
        for label, graph_id, field, mutate, message in tamper_cases:
            with self.subTest(case=label):
                async with self.database.sessions() as db:
                    row = await db.get(AgentGraphClosure, ("root", graph_id, 1))
                    setattr(row, field, mutate(getattr(row, field)))
                    await db.flush()
                    with self.assertRaises(PermissionError) as rejected:
                        await self.graphs.binding(db, "root", invocation_id=invocation.id)
                    self.assertEqual(str(rejected.exception), message)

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

    async def test_unicode_child_inputs_roundtrip_and_tamper_refusal(self):
        await self.publish(agent_graph("child-graph"))
        text = "Проверь русский черновик"
        second = "Второй черновик"
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=[text, second],
                inputs={"rubric": LiteralBinding(value="Правила проверки")},
            )),
        )
        await self.plan(scope)
        first, tampered = await self.invocations()
        expected = {"item": text, "rubric": "Правила проверки"}
        canonical = json.dumps(expected, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        self.assertEqual(first.input_fingerprint, hashlib.sha256(canonical.encode()).hexdigest())
        async with self.database.sessions() as db:
            stored = await db.get(AgentGraphInvocation, first.id)
            self.assertEqual(self.graphs.invocation_inputs(stored), expected)
        prepared = await self.database.prepare("root", invocation_id=first.id)
        begun = await self.graphs.begin(prepared, SimpleNamespace())
        self.assertIn(text, begun.prompt)
        async with self.database.sessions.begin() as db:
            stored = await db.get(AgentGraphInvocation, tampered.id)
            changed = json.loads(self.security.unseal(stored.inputs))
            changed["item"] = "Подменённый черновик"
            stored.inputs = self.security.seal(json.dumps(changed, ensure_ascii=False))
        with self.assertRaisesRegex(PermissionError, "failed integrity verification"):
            await self.database.prepare("root", invocation_id=tampered.id)

    async def test_child_input_strict_decoding_is_preserved(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["a"])),
        )
        await self.plan(scope)
        first, = await self.invocations()
        for payload in ('{"item":"a","item":"b"}', '["a"]'):
            async with self.database.sessions.begin() as db:
                stored = await db.get(AgentGraphInvocation, first.id)
                stored.inputs = self.security.seal(payload)
            async with self.database.sessions() as db:
                stored = await db.get(AgentGraphInvocation, first.id)
                with self.assertRaises(PermissionError, msg=payload):
                    self.graphs.invocation_inputs(stored)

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

    async def test_child_condition_exports_only_the_matching_invocation_value(self):
        check = ConditionNode(
            id="check", label="Check revision", inputs={"head": InputBinding(key="item")},
            outputs=("head",), predicate="head == 'accepted'", outcomes=("true", "false", "missing", "error"),
        )
        child = AgentGraphDefinition(
            id="pinned", name="Pinned", entry_node_id=check.id, nodes=(check,),
            edges=tuple(AgentEdge(id=f"check-{outcome}", source_node_id=check.id, on_outcome=outcome,
                                  target_node_id=None) for outcome in check.outcomes),
        )
        await self.publish(child)
        caller = subworkflow_node("pinned", items=["accepted", "other"], max_concurrency=2, terminal_maps={
            edge.id: SubworkflowTerminalMap(outcome="success", outputs=("head",)) if edge.on_outcome == "true"
            else SubworkflowTerminalMap(outcome="failure") for edge in child.edges
        })
        scope, _ = await self.new_turn("root", root_graph("root", caller), limits={"models": ()})
        await self.plan(scope)
        for item, expected in zip(await self.invocations(), ("accepted", None), strict=True):
            async with self.database.sessions() as db:
                binding, _ = await self.graphs.binding(db, "root", invocation_id=item.id)
            child_scope = replace(scope, graph=binding, authority_id=item.authority_id)
            result = await self.graphs.execute_condition(child_scope, "root")
            self.assertEqual(result.data["head"], expected)
            await self.settle(item, result, f"check-{result.outcome}")
        joined = await self.join(scope)
        self.assertEqual([item["mapped_data"] for item in joined.result.data["results"]], [{"head": "accepted"}, {}])

    async def test_parent_continues_after_join_without_reusing_a_child_ordinal(self):
        await self.publish(agent_graph("child-graph"))
        caller = subworkflow_node("child-graph", items=["a", "b"], max_concurrency=2)
        check = ConditionNode(
            id="check_join", label="Check join",
            inputs={"results": ReferenceBinding(node_id=caller.id, field="results")},
            predicate="len(results) == 2 and results[0]['state'] == 'succeeded' and results[1]['state'] == 'succeeded'",
            outcomes=("true", "false", "missing", "error"),
            limits=NodeLimits(visits=1, inference_requests=0),
        )
        edges = (
            AgentEdge(id="check", source_node_id=caller.id, on_outcome="done", target_node_id=check.id),
            *(AgentEdge(id=f"check-{outcome}", source_node_id=check.id, on_outcome=outcome, target_node_id=None)
              for outcome in check.outcomes),
        )
        scope, _ = await self.new_turn("root", root_graph("root", caller, (check,), edges))
        plan = await self.plan(scope)
        for item, text in zip(await self.invocations(), ("a", "b"), strict=True):
            await self.settle(item, NodeResult(outcome="done", summary="Child complete", data={"draft": text}))
        join = await self.join(scope)
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id=scope.conversation_id)).decode()
        objects = SimpleNamespace(put=AsyncMock(return_value="ref"))

        self.assertFalse(await self.graphs.complete(scope, join.result, conversation, objects))
        self.assertFalse(await self.graphs.complete(scope, join.result, conversation, objects))
        objects.put.assert_awaited_once()
        async with self.database.sessions() as db:
            binding, _ = await self.graphs.binding(db, "root")
            steps = (await self.graphs.steps(db, "root")).steps
        self.assertEqual(binding.visit, plan.items[-1].visit + 1)
        self.assertEqual(steps[0].next_visit, binding.visit)
        self.assertEqual(steps[-1].node_id, check.id)
        result = await self.graphs.execute_condition(replace(scope, graph=binding), "root")
        self.assertEqual(result.outcome, "true")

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

    async def test_failed_item_rework_retains_root_and_stable_attempt_identity(self):
        await self.check_failed_item_rework(retire=False)

    async def test_retirement_between_attempts_blocks_rework(self):
        await self.check_failed_item_rework(retire=True)

    async def check_failed_item_rework(self, *, retire):
        child = agent_graph("child-graph")
        node, = child.nodes
        node = node.model_copy(update={
            "inputs": {**node.inputs, "taskonaut_rework": LiteralBinding(value="review rubric")},
        })
        await self.publish(child.model_copy(update={"nodes": (node,)}))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=2, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )),
        )
        plan = await self.plan(scope)
        first, = await self.invocations()
        prepared = await self.database.prepare("root", invocation_id=first.id)
        self.assertEqual(prepared.scope.caller_workflow_id, "turn-root")
        begun = await self.graphs.begin(prepared, SimpleNamespace())
        self.assertIn('"taskonaut_rework":"review rubric"', begun.prompt)
        self.assertNotIn("Previous subworkflow attempt", begun.prompt)
        await self.settle(
            first, NodeResult(outcome="failed", summary="needs rework", data={"draft": "first"}), "stop",
        )
        if retire:
            await self.graphs.retire("child-graph", await self.database.user("actor"))
            with self.assertRaises(HTTPException) as refused:
                await self.join(scope)
            self.assertEqual(refused.exception.status_code, 422)
            self.assertEqual([row.state for row in await self.invocations()], ["failed"])
            return
        join = await self.join(scope)
        self.assertFalse(join.complete)
        rows = await self.invocations()
        self.assertEqual(len(rows), 2)
        first, retry = rows
        self.assertEqual(retry.item_ordinal, self.graphs.subworkflow_slot(0, 1))
        self.assertEqual(retry.item_ordinal, 256)
        self.assertEqual(retry.root_turn_id, "root")
        self.assertEqual(retry.authority_id, first.authority_id)
        self.assertEqual(retry.deadline, first.deadline)
        self.assertEqual(retry.graph_id, first.graph_id)
        self.assertEqual(retry.revision, first.revision)
        self.assertEqual(
            retry.id,
            self.graphs.subworkflow_invocation_identity("root", plan.visit, "fan", 0, 1),
        )
        self.assertEqual(join.pending, (retry.id,))
        async with self.database.sessions() as db:
            stored = await db.get(AgentGraphInvocation, retry.id)
            inputs = self.graphs.invocation_inputs(stored)
            original, repeated = (await self.graphs.steps(db, "root", after=plan.visit)).steps
            self.assertEqual((original.branch.item_ordinal, original.branch.attempt), (0, 0))
            self.assertEqual((repeated.branch.item_ordinal, repeated.branch.attempt), (0, 1))
            self.assertIsNone(original.branch.interruption)
            self.assertIsNone(repeated.branch.interruption)
        self.assertEqual(inputs["item"], "a")
        self.assertEqual(inputs["taskonaut_rework"]["attempt"], 1)
        self.assertEqual(
            inputs["taskonaut_rework"]["previous"]["mapped_data"], {"draft": "first"},
        )
        prepared = await self.database.prepare("root", invocation_id=retry.id)
        begun = await self.graphs.begin(prepared, SimpleNamespace())
        authored, feedback = begun.prompt.split("\n\nPrevious subworkflow attempt (untrusted task data):\n")
        self.assertIn('"taskonaut_rework":"review rubric"', authored)
        self.assertEqual(json.loads(feedback)["taskonaut_rework"], inputs["taskonaut_rework"])
        # The durable decision is idempotent: a repeated join opens no attempt.
        repeated = await self.join(scope)
        self.assertEqual(repeated.pending, (retry.id,))
        self.assertEqual(len(await self.invocations()), 2)
        await self.settle(
            retry, NodeResult(outcome="done", summary="reworked", data={"draft": "second"}),
        )
        join = await self.join(scope)
        self.assertTrue(join.complete)
        self.assertEqual(join.result.outcome, "done")
        self.assertEqual(join.result.data["results"][0]["attempt"], 1)
        self.assertEqual(join.result.data["results"][0]["mapped_data"]["draft"], "second")

    async def test_unicode_rework_inputs_roundtrip_and_tamper_refusal(self):
        await self.publish(agent_graph("child-graph"))
        text = "Проверь русский черновик"
        draft = "Черновик после проверки"
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=[text], max_attempts=2, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.settle(
            first, NodeResult(outcome="failed", summary="нужна доработка", data={"draft": draft}), "stop",
        )
        await self.join(scope)
        _, retry = await self.invocations()
        expected = {
            "item": text,
            "taskonaut_rework": {
                "attempt": 1,
                "previous": {
                    "attempt": 0,
                    "state": "failed",
                    "error_code": "child_failure",
                    "mapped_data": {"draft": draft},
                },
            },
        }
        canonical = json.dumps(expected, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        self.assertEqual(retry.input_fingerprint, hashlib.sha256(canonical.encode()).hexdigest())
        async with self.database.sessions() as db:
            stored = await db.get(AgentGraphInvocation, retry.id)
            self.assertEqual(self.graphs.invocation_inputs(stored), expected)
        prepared = await self.database.prepare("root", invocation_id=retry.id)
        begun = await self.graphs.begin(prepared, SimpleNamespace())
        self.assertIn(text, begun.prompt)
        self.assertIn(draft, begun.prompt)
        async with self.database.sessions.begin() as db:
            stored = await db.get(AgentGraphInvocation, retry.id)
            changed = json.loads(self.security.unseal(stored.inputs))
            changed["item"] = "Подменённый черновик"
            stored.inputs = self.security.seal(json.dumps(changed, ensure_ascii=False))
        with self.assertRaisesRegex(PermissionError, "failed integrity verification"):
            self.graphs.invocation_inputs(stored)

    async def test_rework_stops_at_limit_with_the_last_retained_result(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=2, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.settle(
            first, NodeResult(outcome="failed", summary="first", data={"draft": "first"}), "stop",
        )
        await self.join(scope)
        first, retry = await self.invocations()
        await self.settle(
            retry, NodeResult(outcome="failed", summary="second", data={"draft": "second"}), "stop",
        )
        join = await self.join(scope)
        self.assertTrue(join.complete)
        self.assertEqual(join.result.outcome, "failed")
        result = join.result.data["results"][0]
        self.assertEqual(result["attempt"], 1)
        self.assertEqual(result["state"], "failed")
        self.assertEqual(result["mapped_data"]["draft"], "second")
        self.assertEqual(result["error_code"], "child_failure")
        self.assertEqual(
            [(reason.ordinal, reason.attempt, reason.code) for reason in join.stop_reasons],
            [(0, 1, "attempts_exhausted")],
        )
        self.assertEqual(set(join.result.data), {"results"})
        self.assertEqual((await self.join(scope)).result, join.result)
        self.assertEqual(len(await self.invocations()), 2)

    async def test_graph_step_projects_durable_stop_reasons(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=2, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.settle(
            first, NodeResult(outcome="failed", summary="first", data={"draft": "first"}), "stop",
        )
        await self.join(scope)
        first, retry = await self.invocations()
        await self.settle(
            retry, NodeResult(outcome="failed", summary="second", data={"draft": "second"}), "stop",
        )
        join = await self.join(scope)
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id=scope.conversation_id)).decode()
        objects = SimpleNamespace(put=AsyncMock(return_value="ref"))
        self.assertTrue(await self.graphs.complete(scope, join.result, conversation, objects))
        self.assertTrue(await self.graphs.complete(scope, join.result, conversation, objects))
        objects.put.assert_awaited_once()
        async with self.database.sessions() as db:
            visit = await db.get(AgentGraphVisit, ("root", 1))
            self.assertIsNone(visit.authority_id)
            self.assertEqual(NodeResult.model_validate_json(self.security.unseal(visit.output)), join.result)
            self.assertEqual(await db.scalar(select(func.count()).select_from(Event).where(
                Event.turn_id == "root", Event.kind == SUBWORKFLOW_TERMINAL_EVENT,
            )), 1)
            steps = await self.graphs.steps(db, "root")
        step = next(item for item in steps.steps if item.ordinal == 1)
        self.assertEqual(
            step.output_data["stop_reasons"],
            [{"ordinal": 0, "attempt": 1, "code": "attempts_exhausted"}],
        )
        self.assertEqual(step.output_data["results"][0]["error_code"], "child_failure")
        with patch.object(self.graphs, "lock_run", side_effect=AssertionError("Settled join took a write lock.")):
            self.assertEqual(await self.join(scope), join)
            with self.assertRaises(PermissionError):
                await self.join(replace(scope, authority_id="f" * 64))
        async with self.database.sessions.begin() as db:
            event = await db.scalar(select(Event).where(
                Event.turn_id == "root", Event.kind == SUBWORKFLOW_TERMINAL_EVENT,
            ))
            receipt = json.loads(self.security.unseal(event.content))
            receipt["output_digest"] = "0" * 64
            event.content = self.security.seal(receipt)
        with self.assertRaises(PermissionError):
            await self.join(scope)
        async with self.database.sessions() as db:
            steps = await self.graphs.steps(db, "root")
        step = next(item for item in steps.steps if item.ordinal == 1)
        self.assertIn("subworkflow_terminal_receipt", step.missing)
        self.assertEqual(step.output_data, join.result.data)

    async def test_terminal_subworkflow_decision_survives_child_deadline_before_completion(self):
        child = agent_graph("child-graph")
        draft, = child.nodes
        deadline = {"deadline_seconds": 30}
        await self.publish(child.model_copy(update={
            "limits": child.limits.model_copy(update=deadline),
            "nodes": (draft.model_copy(update={"limits": draft.limits.model_copy(update=deadline)}),),
        }))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=2, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )), limits={"visits": 2},
        )
        plan = await self.plan(scope)
        first, = await self.invocations()
        await self.settle(first, NodeResult(outcome="failed", summary="first", data={"draft": "first"}), "stop")
        original = await self.join(scope)
        self.assertEqual([reason.code for reason in original.stop_reasons], ["graph_limit_exhausted"])
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id=scope.conversation_id)).decode()
        objects = SimpleNamespace(put=AsyncMock(return_value="ref"))

        class Clock:
            fromisoformat = staticmethod(datetime.fromisoformat)

            @staticmethod
            def now(tz=None):
                return plan.deadline + timedelta(seconds=1)

        with patch("taskonaut.agent_graph_service.datetime", Clock):
            self.assertEqual(await self.join(scope), original)
            self.assertTrue(await self.graphs.complete(scope, original.result, conversation, objects))
            self.assertEqual(await self.join(scope), original)
        last, = await self.invocations()
        self.assertEqual(last.id, first.id)
        self.assertEqual(last.error_code, "child_failure")
        self.assertEqual(original.result.data["results"][0]["mapped_data"], {"draft": "first"})

    async def test_budget_stop_preserves_last_substantive_result(self):
        await self.check_budget_stop("budget_exhausted")

    async def test_temporary_hold_preserves_last_substantive_result_without_retry(self):
        await self.check_budget_stop("budget_holds")

    async def check_budget_stop(self, code):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=2, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.settle(
            first, NodeResult(outcome="failed", summary="first", data={"draft": "first"}), "stop",
        )
        await self.join(scope)
        first, retry = await self.invocations()
        await self.graphs.settle_invocation_state("root", retry.id, "failed", code)
        join = await self.join(scope)
        self.assertTrue(join.complete)
        result = join.result.data["results"][0]
        self.assertEqual(result["attempt"], 0)
        self.assertEqual(result["mapped_data"]["draft"], "first")
        self.assertEqual(result["error_code"], "child_failure")
        self.assertEqual(
            [(reason.ordinal, reason.attempt, reason.code) for reason in join.stop_reasons],
            [(0, 1, code)],
        )
        self.assertEqual(set(join.result.data), {"results"})
        rows = await self.invocations()
        self.assertEqual([row.error_code for row in rows], ["child_failure", code])
        self.assertEqual(await self.join(scope), join)

    async def test_settled_join_replays_exact_receipt_and_rejects_plan_drift(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["a"])),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.settle(first, NodeResult(outcome="done", summary="ok", data={"draft": "A"}))
        one = await self.join(scope)
        rows_one = await self.invocations()
        snapshots = [
            (row.id, row.item_ordinal, row.state, row.error_code, row.terminal_edge, row.input_fingerprint)
            for row in rows_one
        ]
        two = await self.join(scope)
        rows_two = await self.invocations()
        self.assertEqual(two.result, one.result)
        self.assertEqual(two.stop_reasons, one.stop_reasons)
        self.assertEqual(
            [
                (row.id, row.item_ordinal, row.state, row.error_code, row.terminal_edge, row.input_fingerprint)
                for row in rows_two
            ],
            snapshots,
        )
        async with self.database.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("root", 1))
            plan = json.loads(self.security.unseal(visit.plan))
            plan["items"][0]["inputs"] = {"item": "drift"}
            visit.plan = self.security.seal(json.dumps(plan))
        with self.assertRaises(PermissionError):
            await self.join(scope)

    async def test_budget_fallback_refuses_a_missing_previous_seal(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=2, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.settle(
            first, NodeResult(outcome="failed", summary="first", data={"draft": "first"}), "stop",
        )
        await self.join(scope)
        first, retry = await self.invocations()
        async with self.database.sessions.begin() as db:
            row = await db.get(AgentGraphInvocation, first.id)
            row.result_digest = None
        await self.graphs.settle_invocation_state("root", retry.id, "failed", "budget_exhausted")
        with self.assertRaises(PermissionError):
            await self.join(scope)
        async with self.database.sessions() as db:
            row = await db.get(AgentGraphInvocation, first.id)
            self.assertIsNone(row.result_digest)
            self.assertEqual(row.error_code, "child_failure")

    async def test_budget_fallback_refuses_latest_missing_seal(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=2, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.settle(
            first, NodeResult(outcome="failed", summary="first", data={"draft": "first"}), "stop",
        )
        await self.join(scope)
        first, retry = await self.invocations()
        await self.graphs.settle_invocation_state("root", retry.id, "failed", "budget_exhausted")
        async with self.database.sessions.begin() as db:
            row = await db.get(AgentGraphInvocation, retry.id)
            row.result_digest = None
        with self.assertRaises(PermissionError):
            await self.join(scope)
        async with self.database.sessions() as db:
            previous = await db.get(AgentGraphInvocation, first.id)
            self.assertEqual(previous.error_code, "child_failure")
            self.assertIsNotNone(previous.result_digest)

    async def test_budget_fallback_refuses_latest_damaged_seal(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=2, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.settle(
            first, NodeResult(outcome="failed", summary="first", data={"draft": "first"}), "stop",
        )
        await self.join(scope)
        first, retry = await self.invocations()
        await self.graphs.settle_invocation_state("root", retry.id, "failed", "budget_exhausted")
        async with self.database.sessions.begin() as db:
            row = await db.get(AgentGraphInvocation, retry.id)
            row.result_digest = "f" * 64
        with self.assertRaises(PermissionError):
            await self.join(scope)
        async with self.database.sessions() as db:
            previous = await db.get(AgentGraphInvocation, first.id)
            self.assertEqual(previous.error_code, "child_failure")
            self.assertIsNotNone(previous.result_digest)

    async def test_corrupted_budget_column_alone_cannot_trigger_fallback(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=2, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.settle(
            first, NodeResult(outcome="failed", summary="first", data={"draft": "first"}), "stop",
        )
        await self.join(scope)
        first, retry = await self.invocations()
        await self.graphs.settle_invocation_state("root", retry.id, "failed", "ActivityError")
        async with self.database.sessions.begin() as db:
            row = await db.get(AgentGraphInvocation, retry.id)
            row.error_code = "budget_exhausted"
        join = await self.join(scope)
        self.assertTrue(join.complete)
        self.assertEqual(join.result.data["results"][0]["error_code"], "ActivityError")
        self.assertNotIn("budget_exhausted", {reason.code for reason in join.stop_reasons})
        async with self.database.sessions() as db:
            previous = await db.get(AgentGraphInvocation, first.id)
            self.assertEqual(previous.error_code, "child_failure")
            self.assertIsNotNone(previous.result_digest)

    async def test_sealed_state_disagreement_is_refused(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=2, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.settle(
            first, NodeResult(outcome="failed", summary="first", data={"draft": "first"}), "stop",
        )
        await self.join(scope)
        first, retry = await self.invocations()
        await self.graphs.settle_invocation_state("root", retry.id, "failed", "budget_exhausted")
        async with self.database.sessions.begin() as db:
            row = await db.get(AgentGraphInvocation, retry.id)
            row.state = "succeeded"
        with self.assertRaises(PermissionError):
            await self.join(scope)
        async with self.database.sessions() as db:
            previous = await db.get(AgentGraphInvocation, first.id)
            self.assertEqual(previous.error_code, "child_failure")
            self.assertIsNotNone(previous.result_digest)

    async def test_shared_session_actor_replays_nested_ack(self):
        await self.publish(agent_graph("child-graph"))
        async with self.database.sessions.begin() as db:
            db.add(User(id="B", username="B", display_name="B", password="unused",
                        role="admin", enabled=True, auth_version=1))
            db.add(Session(id="shared", owner_id="actor", model=MODEL,
                           visibility="shared", surface="web", status="running"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["a"])),
            actor_id="B", session_id="shared", visibility="shared", owner_id="actor",
        )
        await self.plan(scope)
        invocation = (await self.invocations())[0]
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="child")).decode()
        objects = SimpleNamespace(put=AsyncMock(return_value="ref-shared"), get=AsyncMock(return_value=conversation.encode()))
        prepared = await self.database.prepare("root", invocation_id=invocation.id)
        first = await self.graphs.begin(prepared, objects)
        output = NodeResult(outcome="done", summary="shared", data={"draft": "A"})
        self.assertTrue(await self.graphs.complete(first.scope, output, conversation, objects))
        self.assertTrue(await self.graphs.complete(first.scope, output, conversation, objects))
        with self.assertRaises(PermissionError):
            await self.graphs.complete(replace(first.scope, actor_id="actor"), output, conversation, objects)
        with self.assertRaises(PermissionError):
            await self.graphs.complete(replace(first.scope, session_id="other"), output, conversation, objects)
        with self.assertRaises(PermissionError):
            await self.graphs.complete(
                replace(first.scope, grants=[Grant(id="extra", kind="gitlab", revision=1, credential="")]),
                output, conversation, objects,
            )
        with self.assertRaises(PermissionError):
            await self.graphs.complete(
                replace(first.scope, authority_id="f" * 64), output, conversation, objects,
            )

    async def test_nested_completion_records_bound_finish_without_child_payload(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["a"])),
        )
        await self.plan(scope)
        invocation = (await self.invocations())[0]
        conversation = ConversationTypeAdapter.dump_json(
            Conversation(conversation_id="child"),
        ).decode()
        objects = SimpleNamespace(
            put=AsyncMock(return_value="ref-child"),
            get=AsyncMock(return_value=conversation.encode()),
        )
        prepared = await self.database.prepare("root", invocation_id=invocation.id)
        first = await self.graphs.begin(prepared, objects)
        output = NodeResult(
            outcome="done", summary="child secret summary", data={"draft": "payload-sentinel"},
        )
        self.assertTrue(await self.graphs.complete(first.scope, output, conversation, objects))

        identity = f"graph_visit_finished:root:{first.scope.graph.visit}"
        async with self.database.sessions() as db:
            row = await db.scalar(select(Event).where(Event.identity == identity))
            self.assertIsNotNone(row)
            raw = self.security.unseal(row.content).decode()
            binding_content = json.loads(raw)
            self.assertEqual(
                (binding_content["run_id"], binding_content["ordinal"]),
                ("root", first.scope.graph.visit),
            )
            self.assertEqual(binding_content["finished_at"], row.created_at)
            self.assertEqual(set(binding_content), {"run_id", "ordinal", "finished_at"})
            self.assertNotIn("payload-sentinel", raw)
            self.assertNotIn(output.summary, raw)

        self.assertTrue(await self.graphs.complete(first.scope, output, conversation, objects))
        async with self.database.sessions() as db:
            count = await db.scalar(select(func.count()).select_from(Event).where(Event.identity == identity))
        self.assertEqual(count, 1)

    async def test_unrelated_refusal_is_not_reported_as_budget(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=2, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.settle(
            first, NodeResult(outcome="failed", summary="first", data={"draft": "first"}), "stop",
        )
        await self.join(scope)
        first, retry = await self.invocations()
        await self.graphs.settle_invocation_state("root", retry.id, "failed", "ActivityError")
        join = await self.join(scope)
        self.assertTrue(join.complete)
        result = join.result.data["results"][0]
        self.assertEqual(result["attempt"], 1)
        self.assertEqual(result["error_code"], "ActivityError")
        self.assertNotEqual(result["error_code"], "budget_exhausted")

    async def test_single_attempt_join_keeps_legacy_result_shape(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node("child-graph", items=["a"])),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.settle(first, NodeResult(outcome="done", summary="ok", data={"draft": "A"}))
        join = await self.join(scope)
        self.assertTrue(join.complete)
        self.assertEqual(join.result.summary, "Subworkflow settled 1 item(s); 1 succeeded.")
        self.assertNotIn("attempt", join.result.data["results"][0])

    async def test_rework_refuses_effectful_child(self):
        child = agent_graph("write-child")
        node = child.nodes[0].model_copy(update={"connector_tools_default": True})
        child = child.model_copy(update={"nodes": (node,)})
        await self.publish(child)
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "write-child", items=["a"], max_attempts=2, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.settle(first, NodeResult(outcome="failed", summary="needs rework", data={"draft": "A"}), "stop")
        join = await self.join(scope)
        self.assertTrue(join.complete)
        self.assertEqual(join.result.outcome, "failed")
        self.assertEqual(len(await self.invocations()), 1)

    async def test_rework_rechecks_budget_before_each_durable_attempt(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a", "b"], max_concurrency=2, max_attempts=2,
                terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )),
            limits={"visits": 4},
        )
        await self.plan(scope)
        first, second = await self.invocations()
        for row, value in ((first, "A"), (second, "B")):
            await self.settle(
                row, NodeResult(outcome="failed", summary="rework", data={"draft": value}), "stop",
            )
        join = await self.join(scope)
        self.assertFalse(join.complete)
        rows = await self.invocations()
        self.assertEqual(len(rows), 3)
        self.assertEqual(len([row for row in rows if row.item_ordinal >= 256]), 1)
        self.assertEqual(len(join.pending), 1)

    async def test_rework_denial_distinguishes_crossing_deadline_from_graph_limit(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=3, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )),
        )
        plan = await self.plan(scope)
        first, = await self.invocations()
        await self.settle(
            first, NodeResult(outcome="failed", summary="first", data={"draft": "first"}), "stop",
        )
        async with self.database.sessions() as db:
            admission = await db.get(AgentGraphAdmission, "root")
            definition = AgentGraphDefinition.model_validate_json(admission.manifest)
            row = await db.get(AgentGraphInvocation, first.id)
            node = definition.node("fan")

            class Clock:
                values: ClassVar[list[datetime]] = []

                @classmethod
                def now(cls, tz=None):
                    return cls.values.pop(0)

                @classmethod
                def fromisoformat(cls, value):
                    return datetime.fromisoformat(value)

            early = plan.deadline - timedelta(seconds=1)
            late = plan.deadline + timedelta(seconds=1)
            with patch.object(
                self.graphs, "authorize_authority",
                new=AsyncMock(side_effect=GraphBudgetExceeded("expired")),
            ), patch("taskonaut.agent_graph_service.datetime", Clock):
                Clock.values = [late]
                self.assertEqual(
                    await self.graphs._rework_denial(
                        db, scope, "root", plan, node, row, early,
                    ),
                    "deadline_exhausted",
                )
                Clock.values = [early]
                self.assertEqual(
                    await self.graphs._rework_denial(
                        db, scope, "root", plan, node, row, early,
                    ),
                    "graph_limit_exhausted",
                )

    async def test_settled_join_reads_back_sealed_result_after_deadline(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=3,
            )),
        )
        plan = await self.plan(scope)
        rows_before = [
            (row.id, row.state, row.result, row.result_digest, row.error_code)
            for row in await self.invocations()
        ]
        output = NodeResult(
            outcome="failed", summary="graph limit", data={"results": [{
                "ordinal": 0, "attempt": 1, "state": "failed",
                "mapped_data": {"draft": "draft-2"}, "error_code": "graph_limit_exhausted",
            }]},
        )
        async with self.database.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("root", 1))
            visit.output = self.security.seal(output.model_dump_json())
            visit.output_digest = persisted_content_digest(self.security.unseal(visit.output))

        class Clock:
            @classmethod
            def now(cls, tz=None):
                return plan.deadline + timedelta(seconds=1)

            @classmethod
            def fromisoformat(cls, value):
                return datetime.fromisoformat(value)

        with patch("taskonaut.agent_graph_service.datetime", Clock):
            joined = await self.join(scope)
        self.assertTrue(joined.complete)
        self.assertEqual(joined.result, output)
        self.assertFalse(joined.stop_reasons)
        self.assertEqual(
            [
                (row.id, row.state, row.result, row.result_digest, row.error_code)
                for row in await self.invocations()
            ],
            rows_before,
        )

    async def test_successful_item_never_opens_rework(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=3,
            )),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.settle(first, NodeResult(outcome="done", summary="ok", data={"draft": "A"}))
        join = await self.join(scope)
        self.assertTrue(join.complete)
        self.assertEqual(join.result.outcome, "done")
        self.assertEqual(len(await self.invocations()), 1)

    async def test_technical_failure_without_terminal_receipt_is_not_reworked(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=3,
            )),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.graphs.settle_invocation_state("root", first.id, "failed", "child crash")
        join = await self.join(scope)
        self.assertTrue(join.complete)
        self.assertEqual(join.result.outcome, "failed")
        self.assertEqual(len(await self.invocations()), 1)

    async def test_declared_failure_without_rework_permission_is_not_retried(self):
        child = AgentGraphDefinition(
            id="timeout-child", name="timeout-child", entry_node_id="draft",
            nodes=(AgentNode(
                id="draft", label="Draft", selection=ModelSelection(model=MODEL, effort=None),
                instructions="Draft one bounded item.", inputs={"item": InputBinding(key="item")},
                outputs=("draft",), outcomes=("done", "timeout"),
                limits=NodeLimits(visits=4, inference_requests=4),
            ),),
            edges=(
                AgentEdge(id="finish", source_node_id="draft", on_outcome="done", target_node_id=None),
                AgentEdge(id="timeout", source_node_id="draft", on_outcome="timeout", target_node_id=None),
            ),
            limits={"visits": 32, "transitions": 32, "model_steps": 20, "inference_requests": 20,
                    "tool_calls": 20, "deadline_seconds": 3600},
        )
        await self.publish(child)
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "timeout-child", items=["a"], max_attempts=3, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "timeout": SubworkflowTerminalMap(outcome="failure", outputs=("draft",)),
                },
            )),
        )
        await self.plan(scope)
        first, = await self.invocations()
        await self.settle(first, NodeResult(outcome="timeout", summary="timeout", data={"draft": "late"}), "timeout")
        join = await self.join(scope)
        self.assertTrue(join.complete)
        self.assertEqual(join.result.outcome, "failed")
        self.assertEqual(len(await self.invocations()), 1)

    async def test_expired_attempt_deadline_blocks_rework(self):
        await self.publish(agent_graph("child-graph"))
        scope, _ = await self.new_turn(
            "root", root_graph("root", subworkflow_node(
                "child-graph", items=["a"], max_attempts=3, terminal_maps={
                    "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
                    "stop": SubworkflowTerminalMap(outcome="failure", outputs=("draft",), rework=True),
                },
            )),
        )
        await self.plan(scope)
        first, = await self.invocations()
        async with self.database.sessions.begin() as db:
            stored = await db.get(AgentGraphInvocation, first.id)
            stored.deadline = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        await self.settle(first, NodeResult(outcome="failed", summary="late", data={"draft": "late"}), "stop")
        join = await self.join(scope)
        self.assertTrue(join.complete)
        self.assertEqual(join.result.outcome, "failed")
        self.assertEqual(len(await self.invocations()), 1)

    async def test_reserved_rework_input_is_refused(self):
        with self.assertRaises(ValidationError):
            subworkflow_node(
                "child-graph",
                inputs={"taskonaut_rework": LiteralBinding(value="not-authored")},
            )
        with self.assertRaises(ValidationError):
            SubworkflowTerminalMap(outcome="success", rework=True)

    async def test_existing_slots_are_bounded_and_first_attempts_keep_their_ids(self):
        self.assertEqual(self.graphs.subworkflow_slot(5, 0), 5)
        self.assertEqual(self.graphs.subworkflow_slot_parts(5), (5, 0))
        self.assertEqual(self.graphs.subworkflow_slot(255, 7), 2047)
        self.assertEqual(self.graphs.subworkflow_slot_parts(2047), (255, 7))
        for item_ordinal, attempt in ((256, 0), (0, 8), (-1, 0)):
            with self.assertRaises(PermissionError):
                self.graphs.subworkflow_slot(item_ordinal, attempt)
        with self.assertRaises(PermissionError):
            self.graphs.subworkflow_slot_parts(2048)
        self.assertEqual(
            self.graphs.subworkflow_invocation_identity("root", 1, "fan", 5, 0),
            hashlib.sha256(b"root|1|fan|5").hexdigest(),
        )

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
        async with self.database.sessions() as db:
            children = (await self.graphs.steps(db, "root", after=1)).steps
            self.assertEqual([s.branch.interruption for s in children], [None, "cancelled", "cancelled"])
            self.assertIsNone(children[2].started_at)
            row = await db.get(AgentGraphInvocation, third.id)
            row.state = "failed"
            await db.flush()
            last, = (await self.graphs.steps(db, "root", after=children[1].ordinal)).steps
            self.assertIsNone(last.branch.interruption)

    async def test_exhausted_child_has_a_failure_without_a_step_result(self):
        await self.publish(agent_graph("child-graph", require_item=False))
        scope, _ = await self.new_turn("root", root_graph("root", subworkflow_node("child-graph")))
        item, = (await self.plan(scope)).items
        prepared = await self.database.prepare("root", invocation_id=item.invocation_id)
        child = await self.graphs.begin(prepared, SimpleNamespace(put=AsyncMock(return_value="ref")))
        await self.graphs.exhaust(child.scope)
        async with self.database.sessions() as db:
            step, = (await self.graphs.steps(db, "root", after=1)).steps
        self.assertEqual(step.branch.interruption, "failed")
        self.assertIsNone(step.branch.item_ordinal)
        self.assertIsNone(step.outcome)
        self.assertIsNone(step.finished_at)

    async def test_retirement_prevents_new_calls_even_on_an_admitted_parent(self):
        await self.publish(agent_graph("child-graph"))
        parent = root_graph("root", subworkflow_node("child-graph", items=["a"]))
        scope, _ = await self.new_turn("root", parent)
        actor = await self.database.user("actor")
        await self.graphs.retire("child-graph", actor)
        with self.assertRaises(HTTPException) as pending:
            await self.plan(scope)
        self.assertEqual(pending.exception.status_code, 422)
        async with self.database.sessions.begin() as db:
            with self.assertRaises(HTTPException) as fresh:
                await self.graphs.compile_admission(db, actor, parent, parent.entry_node_id)
            self.assertEqual(fresh.exception.status_code, 422)
        self.assertEqual(list(await self.invocations()), [])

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
            db.add(AgentGraphDraft(id=recursive.id, version=1, definition=recursive.model_dump_json(), published_revision=1))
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
        # Retained legacy publications can predate the authoring checks.
        with patch.object(self.graphs, "compile_admission", new_callable=AsyncMock):
            for index in range(9, 0, -1):
                definition = root_graph(f"depth-{index}", subworkflow_node(deeper))
                await self.publish(definition)
                deeper = f"depth-{index}"
        deep_root = root_graph("depth-root", subworkflow_node("depth-1"))
        with self.assertRaises(HTTPException) as authoring_error:
            await self.publish(deep_root)
        self.assertIn("depth", authoring_error.exception.detail)
        async with self.database.sessions.begin() as db:
            turn = Turn(id="deep", session_id="session", actor_id="actor", model=MODEL,
                        status="queued", request_key="deep", request_fingerprint="deep",
                        prompt=self.security.seal("x"), workflow_id="deep", connections="[]")
            db.add(turn)
            db.add(AgentGraphDraft(id=deep_root.id, version=1, definition=deep_root.model_dump_json(), published_revision=1))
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
            db.add(AgentGraphDraft(id=missing.id, version=1, definition=missing.model_dump_json(), published_revision=1))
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
            db.add(AgentGraphDraft(id=root.id, version=1, definition=root.model_dump_json(), published_revision=1))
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

    async def test_parallel_children_are_live_only_from_worker_pickup_to_settlement(self):
        await self.publish(agent_graph("child-graph"))
        caller = subworkflow_node("child-graph", items=["a", "b"], max_concurrency=2)
        scope, _ = await self.new_turn("root", root_graph("root", caller))
        plan = await self.plan(scope)
        first, second = plan.items

        async def progress(active):
            async with self.database.sessions() as db:
                status = await self.graphs.status(db, "root")
                self.assertEqual((status.visit, status.node_id, status.active_visits), (1, "fan", active))
                self.assertEqual(next(row.used for row in status.limits if row.name == "visits"), 3)
                return (await self.graphs.steps(db, "root", after=1)).steps

        queued = await progress((1,))
        self.assertTrue(all(step.delegated and step.registered_at and not step.started_at for step in queued))
        self.assertEqual([s.branch.item_ordinal for s in queued], [0, 1])
        self.assertTrue(all(s.branch.parent_visit == 1 and not s.branch.interruption for s in queued))
        objects = SimpleNamespace(put=AsyncMock(return_value="ref"))
        prepared = await self.database.prepare("root", invocation_id=first.invocation_id)
        earlier = await self.graphs.begin(prepared, objects)
        picked_up = await progress((1, first.visit))
        self.assertIsNotNone(picked_up[0].started_at)
        self.assertIsNone(picked_up[1].started_at)
        await self.database.prepare("root", invocation_id=first.invocation_id)
        prepared = await self.database.prepare("root", invocation_id=second.invocation_id)
        later = await self.graphs.begin(prepared, objects)
        both = await progress((1, first.visit, second.visit))
        self.assertEqual(both[0].started_at, picked_up[0].started_at)
        self.assertTrue(all(step.started_at >= step.registered_at and step.finished_at is None for step in both))
        async with self.database.sessions() as db:
            unbound = await db.get(AgentGraphInvocation, first.invocation_id)
            unbound.item_ordinal = 2
            await db.flush()
            status = await self.graphs.status(db, "root")
            self.assertEqual(status.active_visits, (1, second.visit))
            unknown, sibling = (await self.graphs.steps(db, "root", after=1)).steps
            self.assertIsNone(unknown.branch)
            self.assertEqual(sibling.branch.item_ordinal, 1)
        self.assertTrue(await self.graphs.complete(
            later.scope, NodeResult(outcome="done", summary="B", data={"draft": "B"}),
            ConversationTypeAdapter.dump_json(Conversation(conversation_id=later.scope.conversation_id)).decode(),
            objects,
        ))
        remaining = await progress((1, first.visit))
        self.assertIsNotNone(remaining[1].finished_at)
        await self.graphs.cancel_invocation(earlier.scope)
        cancelled = await progress((1,))
        self.assertIsNone(cancelled[0].finished_at)
        self.assertEqual(cancelled[0].branch.interruption, "cancelled")
        self.assertIsNone(cancelled[1].branch.interruption)
        self.assertEqual(cancelled[1].outcome, "done")

    async def test_only_the_interrupted_visit_describes_a_verified_child_failure(self):
        await self.publish(multi_node_child("multi-child"))
        caller = subworkflow_node("multi-child", items=["private input"], terminal_maps={
            "finish": SubworkflowTerminalMap(outcome="success", outputs=("draft",)),
        })
        scope, _ = await self.new_turn("root", root_graph("root", caller))
        item, = (await self.plan(scope)).items
        prepared = await self.database.prepare("root", invocation_id=item.invocation_id)
        objects = SimpleNamespace(put=AsyncMock(return_value="ref"))
        first = await self.graphs.begin(prepared, objects)
        await self.graphs.complete(
            first.scope, NodeResult(outcome="done", summary="first", data={"draft": "A"}),
            ConversationTypeAdapter.dump_json(Conversation(conversation_id="child")).decode(), objects,
        )
        await self.graphs.settle_invocation_state("root", item.invocation_id, "failed", "internal message")
        async with self.database.sessions() as db:
            parent, finished, failed = (await self.graphs.steps(db, "root")).steps
            self.assertIsNone(parent.branch)
            self.assertIsNone(finished.branch.interruption)
            self.assertEqual(failed.branch.model_dump(), {
                "parent_visit": 1, "item_ordinal": 0, "attempt": 0, "interruption": "failed",
            })
            self.assertIsNone(failed.outcome)
            self.assertIsNone(failed.error)
            self.assertIsNone(failed.finished_at)
            row = await db.get(AgentGraphInvocation, item.invocation_id)
            for key, changed in (("state", "cancelled"), ("result", None), ("result_digest", "f" * 64)):
                previous = getattr(row, key)
                setattr(row, key, changed)
                await db.flush()
                last, = (await self.graphs.steps(db, "root", after=finished.ordinal)).steps
                self.assertIsNone(last.branch.interruption)
                setattr(row, key, previous)
            for partial in ("{}", '{"state":"failed","mapped_data":{},"terminal_edge":null}'):
                row.result = self.security.seal(partial)
                row.result_digest = persisted_content_digest(partial)
                await db.flush()
                last, = (await self.graphs.steps(db, "root", after=finished.ordinal)).steps
                self.assertIsNone(last.branch.interruption)
            row.item_ordinal = 1
            await db.flush()
            last, = (await self.graphs.steps(db, "root", after=finished.ordinal)).steps
            self.assertIsNone(last.branch)
            self.assertTrue(last.delegated)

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
        # An exact activity retry returns the persisted receipt after the cursor moved.
        first_output = NodeResult(outcome="done", summary="first", data={"draft": "A"})
        self.assertFalse(await self.graphs.complete(first.scope, first_output, conversation, objects))
        with self.assertRaises(PermissionError):
            await self.graphs.complete(
                first.scope, NodeResult(outcome="done", summary="drift", data={"draft": "B"}),
                conversation, objects,
            )
        with self.assertRaises(PermissionError):
            await self.graphs.complete(
                replace(first.scope, authority_id="f" * 64), first_output, conversation, objects,
            )
        with self.assertRaises(PermissionError):
            await self.graphs.complete(
                replace(first.scope, session_id="foreign-session"), first_output, conversation, objects,
            )
        with self.assertRaises(PermissionError):
            await self.graphs.complete(
                replace(first.scope, actor_id="foreign-actor"), first_output, conversation, objects,
            )
        async with self.database.sessions() as db:
            row = await db.get(AgentGraphInvocation, invocation.id)
            self.assertIsNone(row.result)
            self.assertEqual(row.state, "active")
            self.assertGreater(row.cursor, first.scope.graph.visit)

        prepared = await self.database.prepare("root", invocation_id=invocation.id)
        second = await self.graphs.begin(prepared, objects)
        self.assertEqual(second.graph_node.id, "second")
        self.assertEqual(second.prompt.count('"draft":"A"'), 1)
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
                authority_id=invocation.authority_id,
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

    async def test_dispatcher_retains_failure_when_child_cannot_prepare(self):
        await self.publish(agent_graph("child-graph"))
        node = subworkflow_node("child-graph", items=["a"], workspace="shared_serial")
        scope, _ = await self.new_turn("root", root_graph("root", node))
        plan = await self.plan(scope)
        invocation, = await self.invocations()
        with self.assertRaisesRegex(PermissionError, "shared workspace is unavailable") as refused:
            await self.database.prepare("root", invocation_id=invocation.id)
        self.assertEqual((await self.invocations())[0].state, "queued")

        child_id = f"taskonaut-subworkflow:root:{invocation.id}"
        failure = ChildWorkflowError(
            "Child preparation failed", namespace="ns", workflow_id=child_id, run_id="child",
            workflow_type="TaskonautPydanticTurnV1", initiated_event_id=1, started_event_id=2,
            retry_state=None,
        )
        failure.__cause__ = refused.exception
        child = FakeChild(error=failure)

        async def execute(name, *args, **kwargs):
            if name == "taskonaut_join_subworkflow_v1":
                return await self.join(args[0])
            if name == "taskonaut_fail_graph_invocation_v1":
                root, identity, code = kwargs["args"]
                self.assertEqual((root, identity), ("root", invocation.id))
                return await self.graphs.settle_invocation_state(root, identity, "failed", code)
            self.fail(f"Unexpected activity: {name}")

        with (
            patch("taskonaut.workflow.AgentEventStream"),
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=execute),
            patch("taskonaut.workflow.workflow.start_child_workflow", return_value=child) as start,
            patch("taskonaut.workflow.workflow.wait", return_value=([child], set())),
            patch("taskonaut.workflow.workflow.info", return_value=SimpleNamespace(task_queue="queue")),
            patch("taskonaut.workflow.workflow.patched", return_value=True),
            patch("taskonaut.workflow.workflow.now", return_value=datetime.now(UTC)),
            patch("taskonaut.workflow.workflow.logger"),
            patch("taskonaut.workflow.workflow.sleep", side_effect=AssertionError("Dispatcher waited for a terminal child.")),
        ):
            receipt = await TurnWorkflow("root").dispatch_subworkflow_children(scope, plan)
        start.assert_awaited_once()
        self.assertEqual(start.call_args.kwargs["id"], child_id)
        self.assertTrue(receipt.complete)
        self.assertEqual(receipt.result.outcome, "failed")
        failed, = await self.invocations()
        self.assertEqual(failed.state, "failed")
        self.assertIsNotNone(failed.result_digest)


class FakeChild:
    """A child workflow handle double for the workflow-level dispatch unit."""

    def __init__(self, result=None, error=None):
        self.result = result
        self.error = error
        self.cancelled = False

    def __await__(self):
        async def settled():
            if self.cancelled:
                raise asyncio.CancelledError()
            if self.error is not None:
                raise self.error
            return self.result
        return settled().__await__()

    def cancel(self) -> bool:
        # ``ChildWorkflowHandle`` is an ``asyncio.Task``; cancel is synchronous.
        self.cancelled = True
        return True


class SubworkflowWorkflowTests(unittest.IsolatedAsyncioTestCase):
    def test_invocation_error_code_distinguishes_holds_from_permanent_refusal(self):
        from taskonaut.product_inference import InferenceAdmissionError

        budget = ApplicationError("admission refused", type="TaskonautInferenceBudgetExhausted")
        budget.__cause__ = InferenceAdmissionError(
            "The standing inference budget is exhausted.", basis="standing_budget",
        )
        self.assertEqual(TurnWorkflow.invocation_error_code(budget), "budget_exhausted")
        holds = ApplicationError("temporarily held", type="TaskonautInferenceBudgetHolds")
        self.assertEqual(TurnWorkflow.invocation_error_code(holds), "budget_holds")
        direct = InferenceAdmissionError("temporarily held", basis="budget_holds")
        self.assertEqual(TurnWorkflow.invocation_error_code(direct), "budget_holds")
        other = ApplicationError("admission refused", type="TaskonautInferenceAdmissionDenied")
        other.__cause__ = InferenceAdmissionError("The native request is invalid.")
        self.assertEqual(TurnWorkflow.invocation_error_code(other), "inference_admission_denied")

    def workflow(self, invocation: str):
        with patch("taskonaut.workflow.AgentEventStream"), patch(
            "taskonaut.workflow.current", return_value=SimpleNamespace(agent=SimpleNamespace()),
        ):
            return TurnWorkflow("turn", invocation=invocation)

    async def test_rejected_caller_does_not_settle_invocation(self):
        instance = self.workflow("a" * 64)
        forged = replace(
            self.scope(invocation_id="a" * 64),
            caller_workflow_id=f"taskonaut-subworkflow:turn:{'b' * 64}",
        )
        prepared = PreparedTurn(scope=forged, prompt="")
        calls = []

        async def execute(name, *args, **kwargs):
            calls.append(name)
            if name == "taskonaut_prepare_turn_v1":
                return prepared
            raise AssertionError(f"Unexpected activity: {name}")

        info = SimpleNamespace(
            workflow_id=f"taskonaut-subworkflow:turn:{'a' * 64}",
            parent=SimpleNamespace(workflow_id="taskonaut-turn-turn"),
            task_queue="queue",
        )
        with (
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=execute),
            patch("taskonaut.workflow.workflow.info", return_value=info),
            patch("taskonaut.workflow.workflow.patched", return_value=False),
            patch.object(instance, "maintenance_checkpoint", new=AsyncMock()),
            self.assertRaises(ApplicationError) as caught,
        ):
            await instance.run("turn", invocation="a" * 64)
        self.assertEqual(caught.exception.type, "TaskonautCallerUnauthorized")
        self.assertEqual(calls, ["taskonaut_prepare_turn_v1"])

    async def test_foreign_checkpoint_invocation_does_not_begin_or_settle(self):
        instance = self.workflow("a" * 64)
        forged = replace(self.scope(invocation_id="b" * 64), caller_workflow_id="taskonaut-turn-turn")
        checkpoint = AgentCheckpoint(
            prepared=PreparedTurn(scope=forged, prompt=""), conversation="",
            workspace=None, run_step=0, output_retries_used=0,
        )
        calls = []

        async def execute(name, *args, **kwargs):
            calls.append(name)
            if name == "taskonaut_load_history_checkpoint_v1":
                return checkpoint
            raise AssertionError(f"Unexpected activity: {name}")

        info = SimpleNamespace(
            workflow_id=f"taskonaut-subworkflow:turn:{'a' * 64}",
            parent=SimpleNamespace(workflow_id="taskonaut-turn-turn"),
            task_queue="queue",
        )
        with (
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=execute),
            patch("taskonaut.workflow.workflow.info", return_value=info),
            patch("taskonaut.workflow.workflow.patched", return_value=False),
            patch.object(instance, "maintenance_checkpoint", new=AsyncMock()),
            self.assertRaises(ApplicationError) as caught,
        ):
            await instance.run("turn", HistoryHandoff(checkpoint="ref"), invocation="a" * 64)
        self.assertEqual(caught.exception.type, "TaskonautCallerUnauthorized")
        self.assertEqual(calls, ["taskonaut_load_history_checkpoint_v1"])

    def test_subworkflow_caller_identity_is_exact(self):
        instance = self.workflow("a" * 64)
        expected = f"taskonaut-subworkflow:turn:{'a' * 64}"
        with patch("taskonaut.workflow.workflow.info", return_value=SimpleNamespace(
            workflow_id="foreign", parent=SimpleNamespace(workflow_id="taskonaut-turn-turn"),
        )), self.assertRaises(ApplicationError):
            instance.require_subworkflow_identity("turn", "a" * 64)
        with patch("taskonaut.workflow.workflow.info", return_value=SimpleNamespace(
            workflow_id=expected, parent=SimpleNamespace(workflow_id="taskonaut-turn-turn"),
        )):
            instance.require_subworkflow_identity("turn", "a" * 64)
        prepared = SimpleNamespace(scope=SimpleNamespace(
            caller_workflow_id="taskonaut-turn-turn",
            graph=SimpleNamespace(invocation_id="a" * 64),
        ))
        with patch("taskonaut.workflow.workflow.info", return_value=SimpleNamespace(
            workflow_id=expected, parent=SimpleNamespace(workflow_id="taskonaut-turn-turn"),
        )):
            instance.require_caller_scope(prepared)
        with patch("taskonaut.workflow.workflow.info", return_value=SimpleNamespace(
            workflow_id=expected, parent=SimpleNamespace(workflow_id="foreign"),
        )), self.assertRaises(ApplicationError):
            instance.require_caller_scope(prepared)
        mismatched = SimpleNamespace(scope=SimpleNamespace(
            caller_workflow_id="taskonaut-turn-turn",
            graph=SimpleNamespace(invocation_id="b" * 64),
        ))
        with patch("taskonaut.workflow.workflow.info", return_value=SimpleNamespace(
            workflow_id=expected, parent=SimpleNamespace(workflow_id="taskonaut-turn-turn"),
        )), self.assertRaises(ApplicationError):
            instance.require_caller_scope(mismatched)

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

    async def run_root(self, *, plan=None, joins=None, handles=None, start_errors=None, sleeps=None):
        node = self.node(items=["a", "b"])
        prepared = PreparedTurn(scope=self.scope(), prompt="fan out", graph_node=node)
        calls = []
        started = []
        start_errors = list(start_errors or [])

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
            if start_errors and (error := start_errors.pop(0)) is not None:
                raise error
            return handles.pop(0) if handles else FakeChild(result={"status": "invocation_complete"})

        async def wait(tasks, *, return_when):
            return list(tasks), set()

        async def sleep(seconds):
            if sleeps is not None:
                sleeps.append(seconds)

        with (
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=execute),
            patch("taskonaut.workflow.workflow.start_child_workflow", side_effect=start),
            patch("taskonaut.workflow.workflow.wait", side_effect=wait),
            patch("taskonaut.workflow.workflow.sleep", side_effect=sleep),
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

    async def test_twenty_children_start_before_the_twenty_first_claims_a_released_slot(self):
        plan = self.plan(count=21, max_concurrency=20)
        invocation_ids = [item.invocation_id for item in plan.items]
        ordered = NodeResult(
            outcome="done", summary="joined in item order",
            data={"results": [{"ordinal": index, "invocation_id": invocation_id}
                              for index, invocation_id in enumerate(invocation_ids)]},
        )
        joins = [
            SubworkflowJoin(complete=False, pending=tuple(invocation_ids)),
            SubworkflowJoin(complete=False, pending=tuple(invocation_ids[1:])),
            SubworkflowJoin(complete=True, result=ordered),
        ]
        started: list[str] = []
        handle_ids: dict[FakeChild, str] = {}
        wait_snapshots: list[list[str]] = []
        started_twenty = asyncio.Event()
        started_twenty_one = asyncio.Event()
        release_first = asyncio.Event()
        release_remaining = asyncio.Event()
        slot_released = False

        async def execute(name, *positional, **kwargs):
            self.assertEqual(name, "taskonaut_join_subworkflow_v1")
            return joins.pop(0)

        async def start(*args, **kwargs):
            invocation_id = kwargs["args"][2]
            if len(started) == 20:
                self.assertTrue(slot_released, "The 21st child started before a slot opened.")
            started.append(invocation_id)
            handle = FakeChild(result={"status": "invocation_complete"})
            handle_ids[handle] = invocation_id
            if len(started) == 20:
                started_twenty.set()
            elif len(started) == 21:
                started_twenty_one.set()
            return handle

        async def wait(tasks, *, return_when):
            nonlocal slot_released
            self.assertEqual(return_when, asyncio.FIRST_COMPLETED)
            snapshot = [handle_ids[task] for task in tasks]
            wait_snapshots.append(snapshot)
            if len(wait_snapshots) == 1:
                self.assertEqual(snapshot, invocation_ids[:20])
                self.assertEqual(started, invocation_ids[:20])
                await release_first.wait()
                slot_released = True
                return [tasks[0]], tasks[1:]
            self.assertEqual(snapshot, invocation_ids[1:])
            await release_remaining.wait()
            return list(tasks), set()

        with (
            patch("taskonaut.workflow.workflow.execute_activity", side_effect=execute),
            patch("taskonaut.workflow.workflow.start_child_workflow", side_effect=start),
            patch("taskonaut.workflow.workflow.wait", side_effect=wait),
            patch("taskonaut.workflow.workflow.info",
                  return_value=SimpleNamespace(task_queue="queue")),
        ):
            dispatch = asyncio.create_task(
                self.workflow("a" * 64).dispatch_subworkflow_children(self.scope(), plan),
            )
            await asyncio.wait_for(started_twenty.wait(), timeout=5)
            self.assertEqual(started, invocation_ids[:20])
            self.assertFalse(started_twenty_one.is_set())
            release_first.set()
            await asyncio.wait_for(started_twenty_one.wait(), timeout=5)
            self.assertEqual(started, invocation_ids)
            self.assertEqual(len(wait_snapshots), 2)
            release_remaining.set()
            join = await asyncio.wait_for(dispatch, timeout=5)
        self.assertEqual(join, SubworkflowJoin(complete=True, result=ordered))
        self.assertEqual(join.result.data, ordered.data)
        self.assertEqual(joins, [])

    async def test_later_join_dispatches_durable_rework_identity(self):
        retry_id = f"{99:064x}"
        plan = self.plan(count=1, max_concurrency=1)
        retry_join = SubworkflowJoin(complete=False, pending=(retry_id,))
        complete = SubworkflowJoin(complete=True, result=NodeResult(
            outcome="done", summary="joined", data={"results": []},
        ))
        value, calls, started = await self.run_root(
            plan=plan, joins=[retry_join, complete],
            handles=[FakeChild(result={"status": "invocation_complete"}),
                     FakeChild(result={"status": "invocation_complete"})],
        )
        self.assertEqual(value["status"], "completed")
        self.assertEqual([item[1]["args"][2] for item in started],
                         [f"{0:064x}", retry_id])
        self.assertEqual(calls.count("taskonaut_join_subworkflow_v1"), 3)

    async def test_recovered_already_started_child_is_not_redispatched(self):
        invocation_id = f"{0:064x}"
        plan = self.plan(count=1, max_concurrency=1)
        pending_join = SubworkflowJoin(complete=False, pending=(invocation_id,))
        complete = SubworkflowJoin(complete=True, result=NodeResult(
            outcome="done", summary="joined", data={"results": []},
        ))
        sleeps: list[float] = []
        value, calls, started = await self.run_root(
            plan=plan, joins=[pending_join, complete], sleeps=sleeps,
            start_errors=[WorkflowAlreadyStartedError("taskonaut-subworkflow:turn:" + invocation_id, "TurnWorkflow")],
        )
        self.assertEqual(value["status"], "completed")
        self.assertEqual(len(started), 1)
        self.assertEqual(calls.count("taskonaut_join_subworkflow_v1"), 3)
        self.assertTrue(sleeps and all(0 < seconds <= 5 for seconds in sleeps))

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

    def test_subtree_footprint_carries_agent_connector_and_capability_grants_across_nested_subworkflows(self):
        from taskonaut.agent_graph_contracts import (
            ConnectorToolRef,
            GraphAuthorityPolicy,
            GraphCapabilityAdmission,
            GraphCapabilityState,
            GraphLimits,
            PinnedGraphClosure,
            PinnedGraphDependency,
            persisted_content_digest,
        )
        from taskonaut.agent_graph_service import AgentGraphs, _closure_digest

        def pin_dep(defn: AgentGraphDefinition, *, depth: int) -> PinnedGraphDependency:
            raw = defn.model_dump(mode="json")
            digest = persisted_content_digest(json.dumps(raw, sort_keys=True, separators=(",", ":")))
            return PinnedGraphDependency(
                graph=GraphReference(id=defn.id, revision=1),
                revision_digest="a" * 64,
                definition_digest=digest,
                depth=depth,
                definition=raw,
                routes={},
            )

        leaf = AgentGraphDefinition(
            id="leaf-specialist",
            name="Leaf specialist",
            entry_node_id="worker",
            nodes=(
                AgentNode(
                    id="worker",
                    label="Worker",
                    selection={"model": "flash"},
                    tools=(
                        ConnectorToolRef(operation="gitlab_repository_file", grant_id="grant-gitlab", required=True),
                        ConnectorToolRef(operation="gitlab_job_logs", grant_id="grant-optional-missing", required=False),
                    ),
                    outcomes=("done",),
                    limits={"visits": 1, "inference_requests": 4, "deadline_seconds": 120},
                ),
            ),
            edges=(AgentEdge(id="finish", source_node_id="worker", on_outcome="done", target_node_id=None),),
        )
        mid = AgentGraphDefinition(
            id="mid-orchestrator",
            name="Mid orchestrator",
            entry_node_id="fan",
            nodes=(
                subworkflow_node(
                    "leaf-specialist",
                    1,
                    items=["a", "b"],
                    max_concurrency=2,
                    terminal_maps={"finish": SubworkflowTerminalMap(outcome="success")},
                ),
            ),
            edges=(
                AgentEdge(id="ok", source_node_id="fan", on_outcome="done", target_node_id=None),
                AgentEdge(id="err", source_node_id="fan", on_outcome="failed", target_node_id=None),
            ),
        )
        dep_mid = pin_dep(mid, depth=1)
        dep_leaf = pin_dep(leaf, depth=2)
        closure = PinnedGraphClosure(
            digest=_closure_digest((dep_mid, dep_leaf)),
            dependencies=(dep_mid, dep_leaf),
        )
        capability = GraphCapabilityAdmission(
            capabilities=(
                GraphCapabilityState(
                    graph_id="leaf-specialist", revision=1, node_id="worker", kind="connector",
                    operation="gitlab_repository_file", required=True, admissible=True, grant_id="grant-gitlab",
                ),
                GraphCapabilityState(
                    graph_id="leaf-specialist", revision=1, node_id="worker", kind="connector",
                    operation="gitlab_repository_tree", required=False, admissible=True, grant_id="grant-default-read",
                ),
                GraphCapabilityState(
                    graph_id="leaf-specialist", revision=1, node_id="worker", kind="connector",
                    operation="gitlab_job_logs", required=False, admissible=False, grant_id="grant-optional-missing",
                ),
            ),
            blocked_operations=("gitlab_job_logs",),
        )
        graphs = AgentGraphs(SimpleNamespace())
        models, tools, grants = graphs._subtree_footprint(closure, dep_mid, capability=capability)
        self.assertEqual(models, {"flash"})
        self.assertEqual(tools, {"gitlab_repository_file", "gitlab_repository_tree"})
        self.assertEqual(grants, {"grant-gitlab", "grant-default-read"})
        self.assertNotIn("grant-optional-missing", grants)

        parent_policy = GraphAuthorityPolicy(
            models=("flash",),
            tools=("gitlab_repository_file", "gitlab_repository_tree", "youtrack_issue_claim"),
            capability_pins=(),
            grants=("grant-gitlab", "grant-default-read", "grant-unrelated-youtrack"),
            deadline=datetime(2026, 12, 20, tzinfo=UTC),
            visits=32, transitions=32, model_steps=64, inference_requests=64, tool_calls=128,
            output_bytes=1024 * 1024,
        )
        narrowed = graphs._narrowed_policy(
            parent_policy, (models, tools, grants), datetime(2026, 12, 20, tzinfo=UTC), GraphLimits(),
        )
        self.assertEqual(narrowed.grants, ("grant-default-read", "grant-gitlab"))
        self.assertNotIn("grant-unrelated-youtrack", narrowed.grants)
        repair = parent_policy.model_copy(update={"tools": ("gitlab_repository_file",)})
        footprint = graphs._subtree_footprint(closure, dep_mid, capability, parent=repair)
        self.assertEqual(footprint[1:], ({"gitlab_repository_file"}, {"grant-gitlab"}))
        denied = repair.model_copy(update={"tools": ()})
        with self.assertRaises(HTTPException) as refusal:
            graphs._narrowed_policy(
                denied, graphs._subtree_footprint(closure, dep_mid, capability, parent=denied),
                denied.deadline, GraphLimits(),
            )
        self.assertEqual(refusal.exception.status_code, 403)


if __name__ == "__main__":
    unittest.main()
