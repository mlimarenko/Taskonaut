"""Graph model requests report node allowance and end ordinary last requests on output."""

import json
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
from openai import AsyncOpenAI
from pydantic import TypeAdapter
from pydantic_ai import Agent, RunContext, Tool
from pydantic_ai.durable_exec._capability_operation import (
    CapabilityOperationResult,
    capability_operation_result_type,
)
from pydantic_ai.messages import InstructionPart, ToolCallPart
from pydantic_ai.models import ModelRequestContext, ModelRequestParameters
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.usage import RunUsage
from pydantic_ai_harness import RepoContext
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.agent import Authority
from taskonaut.agent_graph_contracts import (
    AgentNode,
    BuiltinToolRef,
    GraphBinding,
    GraphNode,
    GraphReference,
    ModelSelection,
    NodeLimits,
    NodeResult,
)
from taskonaut.agent_graph_evidence import EVIDENCE_TOOL
from taskonaut.agent_graph_models import AgentGraphAdmission
from taskonaut.agent_graph_runtime import NodePolicy, NodeRequestAllowance
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.computer_startup import OnDemandRepository
from taskonaut.connection_catalog import ConnectionToolSearch
from taskonaut.contracts import RunScope
from taskonaut.inference_usage import InferenceUsage
from taskonaut.models import Turn
from taskonaut.product_inference import ProductInferenceRequest


class GraphNodeAllowanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            for table in (
                Turn.__table__,
                AgentGraphAdmission.__table__,
                InferenceUsage.__table__,
                ProductInferenceRequest.__table__,
            ):
                await connection.run_sync(table.create)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

    async def asyncTearDown(self):
        await self.engine.dispose()

    def node(self, *, limit=3, outcomes=("done", "blocked"), tools=None, node_id="implement"):
        return AgentNode(
            id=node_id,
            label="Implement",
            selection=ModelSelection(model="test", effort=None),
            outcomes=outcomes,
            tools=tuple(tools if tools is not None else (BuiltinToolRef(name="read_file"),)),
            limits=NodeLimits(visits=4, inference_requests=limit, deadline_seconds=600),
        )

    def scope(self, node_id="implement"):
        binding = GraphBinding(
            run_id="run",
            graph=GraphReference(id="graph", revision=1),
            revision_digest="a" * 64,
            manifest_digest="b" * 64,
            node_id=node_id,
            selection=ModelSelection(model="test", effort=None),
            visit=1,
            policy_digest="c" * 64,
        )
        return RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model="test",
            visibility="private", graph=binding,
        )

    def request(self, tools=None, *, settings=None):
        function_tools = tools if tools is not None else [ToolDefinition(name="read_file")]
        return ModelRequestContext(
            model=TestModel(),
            messages=[],
            model_settings=dict(settings or {"tool_choice": "auto"}),
            model_request_parameters=ModelRequestParameters(
                function_tools=function_tools,
                output_mode="tool",
                output_tools=[ToolDefinition(name="final_result")],
                allow_text_output=False,
                instruction_parts=[InstructionPart(content="Base instructions.")],
            ),
        )

    async def add_usage(self, key, *, node="implement", status="completed", run="run"):
        async with self.sessions.begin() as db:
            db.add(InferenceUsage(
                id=key,
                request_key=key,
                session_id="session",
                turn_id="turn",
                actor_id="actor",
                model="test",
                provider_scope="gateway",
                created_at="2026-12-15T00:00:00Z",
                status=status,
                graph_run_id=run,
                graph_node_id=node,
            ))

    async def add_product_request(self, key, *, turn="turn", status="completed", node="implement"):
        async with self.sessions.begin() as db:
            db.add(ProductInferenceRequest(
                id=key,
                request_key=key,
                logical_key=key,
                session_id="session",
                turn_id=turn,
                actor_id="actor",
                authority_version="v1",
                model="test",
                gateway_scope="gateway",
                key_hash="d" * 64,
                status=status,
                created_at="2026-12-15T00:00:00Z",
                owner_pid=1,
                owner_started="2026-12-15T00:00:00Z",
            ))
        await self.add_usage(key, node=node, status=status)

    def database(self, node, *, product=False):
        database = type("Database", (), {})()
        database.sessions = self.sessions
        database.settings = SimpleNamespace(included_routes=())
        database.authorize_scope = AsyncMock()
        database._authorize_scope = AsyncMock(return_value=([], None, None))
        database.product_mode = "existing" if product else "standalone"
        graphs = AgentGraphs(database)
        graphs.authorize = AsyncMock(return_value=node)
        database.graphs = graphs
        return database

    def ctx(self, scope):
        return RunContext(deps=scope, model=TestModel(), usage=RunUsage(), metadata={})

    async def test_reply_clock_tracks_the_run_across_requests_without_accumulating_instructions(self):
        policy = NodePolicy(self.database(self.node(limit=4)))
        ctx = self.ctx(self.scope())
        ctx.metadata["taskonaut_chat_started_at"] = "2026-12-16T09:50:54.850504+00:00"
        request = self.request()
        with patch("taskonaut.agent_graph_runtime.datetime", wraps=datetime) as clock:
            for minute, elapsed in ((52, "1:36"), (53, "2:36")):
                clock.now.return_value = datetime(2026, 12, 16, 9, minute, 31, tzinfo=UTC)
                result = await policy.before_model_request(ctx, request)
                parts = result.model_request_parameters.instruction_parts
                self.assertIn(elapsed, parts[-1].content)
                self.assertEqual(sum("Elapsed" in part.content for part in parts), 1)

    async def test_remaining_node_allowance_includes_current_request_and_ignores_other_nodes(self):
        await self.add_usage("used-1", node="implement")
        await self.add_usage("used-other", node="other")
        await self.add_usage("not-dispatched", node="implement", status="not_dispatched")
        node = self.node(limit=4)
        policy = NodePolicy(self.database(node))
        result = await policy.before_model_request(self.ctx(self.scope()), self.request())
        parameters = result.model_request_parameters
        self.assertEqual([tool.name for tool in parameters.function_tools], ["read_file"])
        self.assertEqual([tool.name for tool in parameters.output_tools], ["final_result"])
        self.assertIn(
            "This node has 3 of 4 inference requests remaining including the current request.",
            parameters.instruction_parts[-1].content,
        )
        self.assertNotIn("last authorized", parameters.instruction_parts[-1].content)
        self.assertEqual(result.model_settings, {"tool_choice": "auto"})

    async def test_last_authorized_request_presents_only_output_tools_and_guides_declared_result(self):
        await self.add_usage("used-1")
        await self.add_usage("used-2")
        node = self.node(limit=3)
        result = await NodePolicy(self.database(node)).before_model_request(
            self.ctx(self.scope()), self.request(),
        )
        parameters = result.model_request_parameters
        self.assertEqual(parameters.function_tools, [])
        self.assertEqual([tool.name for tool in parameters.output_tools], ["final_result"])
        self.assertEqual(parameters.native_tools, [])
        guidance = parameters.instruction_parts[-1].content
        self.assertIn("1 of 3 inference requests remaining including the current request.", guidance)
        self.assertIn("last authorized model request", guidance)
        self.assertIn("final_result", guidance)
        self.assertIn('return the declared "blocked" outcome', guidance)
        self.assertEqual(result.model_settings, {"tool_choice": "auto"})
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(
                select(InferenceUsage.id).where(InferenceUsage.id == "used-3")
            ), None)

    async def test_last_request_without_blocked_outcome_does_not_invent_it(self):
        await self.add_usage("used-1")
        await self.add_usage("used-2")
        node = self.node(limit=3, outcomes=("done",))
        result = await NodePolicy(self.database(node)).before_model_request(
            self.ctx(self.scope()), self.request(),
        )
        guidance = result.model_request_parameters.instruction_parts[-1].content
        self.assertIn("last authorized model request", guidance)
        self.assertNotIn("blocked", guidance)

    async def test_required_tools_and_forced_tool_choice_keep_their_tools(self):
        await self.add_usage("used-1")
        await self.add_usage("used-2")
        node = self.node(
            limit=3,
            tools=(BuiltinToolRef(name="browser_assert", required=True), BuiltinToolRef(name="read_file")),
        )
        request = self.request([
            ToolDefinition(name="browser_assert"),
            ToolDefinition(name="read_file"),
        ])
        result = await NodePolicy(self.database(node)).before_model_request(self.ctx(self.scope()), request)
        self.assertEqual(
            [tool.name for tool in result.model_request_parameters.function_tools],
            ["browser_assert", "read_file"],
        )
        self.assertNotIn(
            "last authorized", result.model_request_parameters.instruction_parts[-1].content,
        )

    async def test_evidence_decider_and_forced_choice_are_respected(self):
        await self.add_usage("used-1")
        await self.add_usage("used-2")
        node = self.node(limit=3)
        policy = NodePolicy(self.database(node))
        admitted = [ToolDefinition(name=EVIDENCE_TOOL), ToolDefinition(name="read_file")]
        policy._filter_permitted = AsyncMock(return_value=admitted)
        request = self.request(
            [ToolDefinition(name=EVIDENCE_TOOL), ToolDefinition(name="read_file")],
            settings={"tool_choice": [EVIDENCE_TOOL], "max_tokens": 12},
        )
        ctx = self.ctx(self.scope())
        result = await policy.before_model_request(ctx, request)
        self.assertEqual(result.model_request_parameters.function_tools, admitted)
        self.assertEqual(result.model_settings, {"tool_choice": [EVIDENCE_TOOL], "max_tokens": 12})
        self.assertFalse(ctx.metadata["taskonaut_output_only_request"])
        guidance = result.model_request_parameters.instruction_parts[-1].content
        self.assertIn("1 of 3 inference requests remaining including the current request.", guidance)
        self.assertNotIn("last authorized", guidance)

    async def test_recorded_old_binding_shape_keeps_previous_request_behavior(self):
        node = self.node(limit=3)
        policy = NodePolicy(self.database(node))
        policy.binding = AsyncMock(return_value=node)
        admitted = [ToolDefinition(name="read_file")]
        policy._filter_permitted = AsyncMock(return_value=admitted)
        request = self.request()
        result = await policy.before_model_request(self.ctx(self.scope()), request)
        self.assertEqual(result.model_request_parameters.function_tools, admitted)
        self.assertEqual(
            [part.content for part in result.model_request_parameters.instruction_parts],
            ["Base instructions."],
        )
        policy.binding.assert_awaited_once()

    async def test_old_workflow_history_calls_the_old_binding_and_skips_guidance(self):
        node = self.node(limit=3)
        policy = NodePolicy(self.database(node))
        scope = self.scope()
        policy.binding = AsyncMock(return_value=node)
        admitted = [ToolDefinition(name="read_file")]
        policy._filter_permitted = AsyncMock(return_value=admitted)
        request = self.request()
        with (
            patch("taskonaut.agent_graph_runtime.workflow.in_workflow", return_value=True),
            patch("taskonaut.agent_graph_runtime.workflow.patched", return_value=False),
        ):
            result = await policy.before_model_request(self.ctx(scope), request)
        policy.binding.assert_awaited_once_with(scope)
        self.assertEqual(result.model_request_parameters.function_tools, admitted)
        self.assertEqual(
            [part.content for part in result.model_request_parameters.instruction_parts],
            ["Base instructions."],
        )

    async def test_old_binding_result_decodes_under_the_allowance_result_type(self):
        node = self.node(limit=3)
        old = CapabilityOperationResult(value=node, usage_delta=RunUsage())
        old_payload = TypeAdapter(
            capability_operation_result_type(GraphNode),
        ).dump_python(old, mode="json")
        decoded = TypeAdapter(
            capability_operation_result_type(GraphNode | NodeRequestAllowance),
        ).validate_python(old_payload)
        self.assertIsInstance(decoded.value, AgentNode)
        self.assertEqual(decoded.value.id, "implement")

        new = CapabilityOperationResult(
            value=NodeRequestAllowance(node=node, used=2, limit=3), usage_delta=RunUsage(),
        )
        new_payload = TypeAdapter(
            capability_operation_result_type(GraphNode | NodeRequestAllowance),
        ).dump_python(new, mode="json")
        wrapped = TypeAdapter(
            capability_operation_result_type(GraphNode | NodeRequestAllowance),
        ).validate_python(new_payload)
        self.assertEqual(wrapped.value.remaining, 1)

    async def test_authoritative_counts_use_product_lineage_and_node_identity(self):
        async with self.sessions.begin() as db:
            db.add(AgentGraphAdmission(
                turn_id="turn",
                root_turn_id="run",
                graph_id="graph",
                revision=1,
                revision_digest="a" * 64,
                manifest="{}",
                routes="{}",
                manifest_digest="b" * 64,
                deadline="2026-12-15T01:00:00Z",
            ))
        await self.add_product_request("active-implement", node="implement")
        await self.add_product_request("active-other", node="other")
        await self.add_product_request("undispatched", node="implement", status="not_dispatched")
        node = self.node(limit=3)
        database = self.database(node, product=True)
        async with self.sessions() as db:
            total, node_total = await database.graphs.inference_request_counts(
                db, self.scope(), node, product=True,
            )
        self.assertEqual((total, node_total), (2, 1))

        policy = NodePolicy(database)
        binding = await policy.binding(self.scope(), with_allowance=True)
        self.assertIsInstance(binding, NodeRequestAllowance)
        self.assertEqual((binding.used, binding.limit, binding.remaining), (1, 3, 2))

    async def test_included_reminder_changes_only_the_request_tail(self):
        database = self.database(self.node(limit=2))
        database.settings.included_routes = (SimpleNamespace(alias="test"),)
        policy = NodePolicy(database)
        wire = []

        def gateway(request):
            wire.append(json.loads(request.content))
            return httpx2.Response(200, json={
                "id": "response", "object": "response", "model": "fixture", "created_at": 1,
                "status": "completed", "output": [{
                    "type": "function_call", "name": "read_file" if len(wire) == 1 else "final_result",
                    "call_id": f"call_{len(wire)}", "id": f"fc_{len(wire)}", "status": "completed",
                    "arguments": '{}' if len(wire) == 1 else '{"outcome":"done","summary":"ok","data":{}}',
                }], "usage": {"input_tokens": 2, "output_tokens": 2, "total_tokens": 4},
            })

        async def read_file() -> str:
            await self.add_usage("first")
            return "receipt"

        client = AsyncOpenAI(
            api_key="fixture", base_url="https://fixture.invalid/v1", max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(gateway)),
        )
        self.addAsyncCleanup(client.close)
        model = OpenAIResponsesModel("fixture", provider=OpenAIProvider(openai_client=client))
        agent = Agent(model, deps_type=RunScope, output_type=NodeResult, instructions="Stable policy.",
                      tools=[read_file], capabilities=[policy])
        result = await agent.run("fixture", deps=self.scope(), metadata={"fixture": True})
        first, last = wire
        self.assertEqual(first["instructions"], "Stable policy.")
        self.assertEqual(first["instructions"], last["instructions"])
        self.assertEqual(first["input"][:-1], last["input"][:len(first["input"]) - 1])
        for remaining, body in ((2, first), (1, last)):
            self.assertEqual(body["input"][-1]["role"], "system")
            self.assertIn(f"{remaining} of 2 inference requests", body["input"][-1]["content"])
        self.assertEqual([tool["name"] for tool in last["tools"]], ["final_result"])
        self.assertIn("last authorized", last["input"][-1]["content"])
        self.assertNotIn("2 of 2 inference requests", str(last))
        self.assertNotIn("inference requests remaining", str(result.all_messages()))

    async def test_product_last_request_fences_sdk_execution_table_on_the_wire(self):
        async with self.sessions.begin() as db:
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="run", graph_id="graph", revision=1,
                revision_digest="a" * 64, manifest="{}", routes="{}", manifest_digest="b" * 64,
                deadline="2026-12-15T01:00:00Z",
            ))
        await self.add_product_request("first")
        # An unknown physical attempt consumes allowance too.
        await self.add_product_request("unknown", status="unknown")
        node = self.node(limit=3)
        policy = NodePolicy(self.database(node, product=True))
        policy._filter_permitted = AsyncMock(side_effect=lambda scope, definitions: definitions)
        policy.permitted_tool = AsyncMock(return_value=True)
        calls = []
        wire = []

        def gitlab_repository_file(path: str) -> str:
            calls.append(path)
            return "fixture"

        def deferred_connector(query: str) -> str:
            calls.append(query)
            return "fixture"

        response_name = "gitlab_repository_file"

        def gateway(request):
            wire.append(json.loads(request.content))
            arguments = {
                "gitlab_repository_file": '{"path":"README.md"}',
                "search_tools": '{"queries":["gitlab"]}',
                "final_result": '{"outcome":"done","summary":"ok","data":{}}',
            }[response_name]
            return httpx2.Response(200, json={
                "id": "response", "object": "response", "model": "fixture", "created_at": 1,
                "status": "completed", "output": [{
                    "type": "function_call", "name": response_name, "call_id": "call",
                    "id": "function", "status": "completed", "arguments": arguments,
                }], "usage": {"input_tokens": 2, "output_tokens": 2, "total_tokens": 4},
            })

        client = AsyncOpenAI(
            api_key="fixture", base_url="https://fixture.invalid/v1", max_retries=0,
            http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(gateway)),
        )
        self.addAsyncCleanup(client.close)
        model = OpenAIResponsesModel("fixture", provider=OpenAIProvider(openai_client=client))
        authority = Authority(policy.database)
        authority.get_model_settings = lambda: None
        authority.check = AsyncMock(return_value=True)
        agent = Agent(
            model, deps_type=RunScope, output_type=NodeResult,
            tools=[Tool(gitlab_repository_file), Tool(deferred_connector, defer_loading=True)],
            capabilities=[authority, ConnectionToolSearch(), policy],
        )
        agent.instrument = False
        with self.assertRaisesRegex(PermissionError, "permits only its output tool"):
            await agent.run("fixture", deps=self.scope(), metadata={"fixture": True})
        self.assertEqual([tool["name"] for tool in wire[0]["tools"]], ["final_result"])
        self.assertEqual(calls, [])

        response_name = "search_tools"
        with self.assertRaisesRegex(PermissionError, "permits only its output tool"):
            await agent.run("fixture", deps=self.scope(), metadata={"fixture": True})
        self.assertEqual([tool["name"] for tool in wire[1]["tools"]], ["final_result"])

        response_name = "final_result"
        result = await agent.run("fixture", deps=self.scope(), metadata={"fixture": True})
        self.assertEqual(result.output.outcome, "done")
        self.assertEqual(calls, [])

    async def test_execution_guard_respects_required_tools_and_old_replay(self):
        await self.add_usage("used-1")
        await self.add_usage("used-2")
        node = self.node(tools=(BuiltinToolRef(name="read_file", required=True),))
        policy = NodePolicy(self.database(node))
        policy.permitted_tool = AsyncMock(return_value=True)
        ctx = self.ctx(self.scope())
        await policy.before_model_request(ctx, self.request())
        self.assertFalse(ctx.metadata["taskonaut_output_only_request"])
        definition = ToolDefinition(name="read_file")
        args = {"path": "fixture"}
        self.assertEqual(await policy.before_tool_execute(
            ctx, call=ToolCallPart(tool_name="read_file", args=args), tool_def=definition, args=args,
        ), args)

        ordinary = self.node()
        policy = NodePolicy(self.database(ordinary))
        policy.permitted_tool = AsyncMock(return_value=True)
        ctx = self.ctx(self.scope())
        with (
            patch("taskonaut.agent_graph_runtime.workflow.in_workflow", return_value=True),
            patch("taskonaut.agent_graph_runtime.workflow.patched", side_effect=lambda name: (
                name != "node-policy-output-only-execution-v1"
            )),
        ):
            result = await policy.before_model_request(ctx, self.request())
        self.assertEqual(result.model_request_parameters.function_tools, [])
        self.assertNotIn("taskonaut_output_only_request", ctx.metadata)
        self.assertEqual(await policy.before_tool_execute(
            ctx, call=ToolCallPart(tool_name="read_file", args=args), tool_def=definition, args=args,
        ), args)

    async def test_production_capability_chain_refuses_before_reservation_and_computer(self):
        database = self.database(self.node())
        authority = Authority(database)
        authority.check = AsyncMock(return_value=True)
        authority.reserve_native_tool = AsyncMock()
        prepare = AsyncMock()
        repository = OnDemandRepository(RepoContext(), AsyncMock(), deferred=True, prepare=prepare)
        repository.before_tool_execute = AsyncMock()
        policy = NodePolicy(database)
        agent = Agent(
            TestModel(), deps_type=RunScope,
            capabilities=[authority, ConnectionToolSearch(), repository, policy],
        )
        scope = replace(self.scope(), authority_id="authority")
        ctx = self.ctx(scope)
        ctx.metadata["taskonaut_output_only_request"] = True
        call = ToolCallPart(tool_name="read_file", args={"path": "README.md"})
        definition = ToolDefinition(name="read_file")
        handler = AsyncMock()

        async def lifecycle(args):
            args = await agent.root_capability.before_tool_execute(ctx, call=call, tool_def=definition, args=args)
            return await handler(args)

        with self.assertRaisesRegex(PermissionError, "permits only its output tool"):
            await agent.root_capability.wrap_tool_execute(
                ctx, call=call, tool_def=definition, args={"path": "README.md"}, handler=lifecycle,
            )
        authority.check.assert_not_awaited()
        authority.reserve_native_tool.assert_not_awaited()
        repository.before_tool_execute.assert_not_awaited()
        prepare.assert_not_awaited()
        handler.assert_not_awaited()

        events = []
        authority.reserve_native_tool.return_value = SimpleNamespace(model_dump=lambda **_: {})
        authority.reserve_native_tool.side_effect = lambda *a, **kw: (
            events.append("reserve") or SimpleNamespace(model_dump=lambda **_: {})
        )
        repository.before_tool_execute.side_effect = lambda *a, **kw: events.append("computer") or kw["args"]
        policy.permitted_tool = AsyncMock(return_value=True)
        ctx.metadata["taskonaut_output_only_request"] = False
        await agent.root_capability.before_tool_execute(
            ctx, call=call, tool_def=definition, args={"path": "README.md"},
        )
        self.assertEqual(events, ["reserve", "computer"])

    async def test_correct_handoff_before_dispatch_without_replaying_tools(self):
        from app.capabilities import descriptor_for
        from pydantic_ai.exceptions import UnexpectedModelBehavior
        from pydantic_ai.messages import ModelResponse, ToolReturnPart
        from pydantic_ai.models.function import FunctionModel
        from temporalio.exceptions import ApplicationError

        from taskonaut.agent_graph_contracts import (
            AgentEdge,
            AgentGraphDefinition,
            ConditionNode,
            DeterministicNode,
            ExclusiveReferenceBinding,
            ReferenceBinding,
            graph_result_output,
        )
        from taskonaut.failure_diagnostics import exhausted_output_error, output_failure_notice

        source = self.node(limit=40).model_copy(update={"outputs": ("edits",)})
        ref = ReferenceBinding(node_id=source.id, field="edits")
        gate = ConditionNode(id="gate", label="Gate", predicate="len(items) > 0", inputs={"items": ref},
                             outcomes=("true", "false", "missing", "error"))
        target = DeterministicNode(
            id="publish", label="Publish", operation="gitlab_create_commit", grant_id="grant",
            outcomes=("success",), inputs={
                "actions": ExclusiveReferenceBinding(kind="exclusive_reference", sources=(
                    ref, ReferenceBinding(node_id="other", field="edits"),
                )),
                "project_id": {"kind": "literal", "value": "1"},
                "start_sha": {"kind": "literal", "value": "b" * 40},
                "commit_message": {"kind": "literal", "value": "Update"},
            },
        )
        graph = AgentGraphDefinition.model_construct(
            nodes=(source, gate, target), edges=(
                AgentEdge(id="a", source_node_id=source.id, on_outcome="done", target_node_id=gate.id),
                AgentEdge(id="b", source_node_id=gate.id, on_outcome="true", target_node_id=target.id),
            ),
        )
        database = self.database(source)
        graphs = database.graphs
        graphs.definition_for = AsyncMock(return_value=(None, graph, {}))
        graphs.node_prompt = AsyncMock(return_value="fixture")
        graphs.previous_outputs = AsyncMock(return_value={})
        graphs.execute_deterministic = AsyncMock()
        calls = []

        def read_file() -> str:
            calls.append("read")
            return "source"

        def edits(length):
            items = [{"action": "create", "file_path": f"src/{i}.rs", "content": "private body"}
                     for i in range(13)]
            items[11] = {"action": "update", "file_path": "src/router.rs", "replace_exact": {
                "start_line": 748, "end_line": 748, "range_sha256": "c" * 64,
                "file_sha256": "a" * length, "replacement": "private replacement",
            }}
            return items

        attempts = []

        def model(messages, info):
            attempts.append(1)
            if len(attempts) == 1:
                return ModelResponse(parts=[ToolCallPart("read_file", {})])
            if len(attempts) > 2:
                feedback = next(part.content for part in messages[-1].parts if isinstance(part, ToolReturnPart))
                self.assertIn("actions[11].replace_exact.file_sha256", feedback)
                self.assertIn("src/router.rs:748", feedback)
                self.assertIn("expected 64 characters (lowercase hex), got 40", feedback)
                self.assertNotIn("private", feedback)
                self.assertNotIn("a" * 40, feedback)
                self.assertEqual(info.function_tools, [])
            return ModelResponse(parts=[ToolCallPart("final_result", {
                "outcome": "done", "summary": "Ready.", "data": {"edits": edits(64 if fix and len(attempts) > 2 else 40)},
            })])

        policy = NodePolicy(database)
        policy.permitted_tools = AsyncMock(return_value=[True])
        policy.permitted_tool = AsyncMock(return_value=True)
        agent = Agent(FunctionModel(model), tools=[read_file], capabilities=[ConnectionToolSearch(), policy],
                      deps_type=RunScope, output_type=graph_result_output(source, ()), retries=2)
        fix = True
        result = await agent.run("fixture", deps=self.scope(), metadata={"fixture": True})
        self.assertEqual(result.output.data["edits"], edits(64))
        self.assertEqual((len(attempts), calls), (3, ["read"]))
        args = graphs.resolve_inputs(target, {source.id: result.output.data}, "", graph)
        descriptor_for(target.operation).schema.model_validate(args)
        attempts.clear()
        fix = False
        with self.assertRaises(UnexpectedModelBehavior) as failure:
            await agent.run("fixture", deps=self.scope(), metadata={"fixture": True})
        diagnostic = exhausted_output_error(failure.exception)
        self.assertIsInstance(diagnostic, ApplicationError)
        transported = ApplicationError("untrusted", *diagnostic.details, type=diagnostic.type)
        self.assertIn("src/router.rs:748", output_failure_notice(transported))
        self.assertNotIn("private", output_failure_notice(transported))
        self.assertEqual((len(attempts), calls), (4, ["read", "read"]))
        graphs.execute_deterministic.assert_not_awaited()

        invalid = edits(64)
        invalid[11]["file_path"] = "../private\npath"
        invalid[11]["replace_exact"]["range_sha256"] = "Z" * 64
        proposal = NodeResult(outcome="done", summary="Ready.", data={"edits": invalid})
        async with self.sessions() as db:
            issue = await graphs.check_handoff(db, self.scope(), source, proposal)
            self.assertIn("actions[11].replace_exact.range_sha256", issue.notice())
            self.assertNotIn("private", issue.notice())
            skipped = proposal.model_copy(update={"outcome": "blocked"})
            self.assertIsNone(await graphs.check_handoff(db, self.scope(), source, skipped))
            empty = proposal.model_copy(update={"data": {"edits": []}})
            self.assertIsNone(await graphs.check_handoff(db, self.scope(), source, empty))
            with self.subTest("a failed scalar export does not reach the connector"):
                failed_gate = gate.model_copy(update={"outputs": ("items",)})
                graphs.definition_for.return_value = (None, graph.model_copy(update={
                    "nodes": (source, failed_gate, target),
                }), {})
                self.assertIsNone(await graphs.check_handoff(db, self.scope(), source, proposal))
            with self.subTest("the connector consumes the condition's exported scalar"):
                exported = gate.model_copy(update={
                    "inputs": {**gate.inputs, "project": target.inputs["project_id"]}, "outputs": ("project",),
                })
                downstream = target.model_copy(update={"inputs": {
                    **target.inputs, "project_id": ReferenceBinding(node_id=gate.id, field="project"),
                }})
                graphs.definition_for.return_value = (None, graph.model_copy(update={
                    "nodes": (source, exported, downstream),
                }), {})
                issue = await graphs.check_handoff(db, self.scope(), source, proposal)
                self.assertIsNotNone(issue)
                self.assertEqual(issue.issue.field, "actions[11].replace_exact.range_sha256")
        with patch("taskonaut.agent_graph_runtime.workflow.in_workflow", return_value=True), \
                patch("taskonaut.agent_graph_runtime.workflow.patched", return_value=False), \
                patch.object(policy, "binding", AsyncMock(return_value=source)) as binding:
            ctx = self.ctx(self.scope())
            self.assertIs(await policy.after_output_validate(ctx, output_context=None, output=proposal), proposal)
            binding.assert_awaited_once_with(ctx.deps)

    async def test_last_request_without_run_metadata_fails_closed(self):
        await self.add_usage("used-1")
        await self.add_usage("used-2")
        ctx = self.ctx(self.scope())
        ctx.metadata = None
        with self.assertRaisesRegex(PermissionError, "request-scoped tool authorization"):
            await NodePolicy(self.database(self.node())).before_model_request(ctx, self.request())


if __name__ == "__main__":
    unittest.main()
