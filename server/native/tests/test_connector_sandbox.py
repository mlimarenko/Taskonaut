"""Exercise connector metadata and durable dispatch during sandbox activation."""

import os
import re
import unittest
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from temporalio import workflow
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Worker

from taskonaut import workflow as turn_workflow

with workflow.unsafe.imports_passed_through():
    from pydantic_ai.durable_exec.temporal import PydanticAIPlugin, PydanticAIWorkflow
    from pydantic_ai.messages import ToolCallPart
    from pydantic_ai.tools import ToolDefinition

    from taskonaut import runtime
    from taskonaut.agent import Authority
    from taskonaut.connection_policy import approval_requirement, read_only_tool
    from taskonaut.contracts import RunScope


def _test_server_download_dir() -> str:
    """Keep the 84 MB test-server binary off the CI test tmpfs.

    The SDK writes the extracted binary into its download directory, which
    defaults to ``TMPDIR``; the native shards run with ``TMPDIR=/dev/shm``
    (64 MiB), smaller than the 84,478,216-byte binary.
    """
    directory = Path(os.environ.get(
        "TASKONAUT_TEMPORAL_TEST_SERVER_DIR",
        Path.home() / ".cache" / "taskonaut" / "temporal-test-server",
    ))
    directory.mkdir(parents=True, exist_ok=True)
    return str(directory)


async def _start_time_skipping(**kwargs) -> WorkflowEnvironment:
    kwargs["download_dest_dir"] = _test_server_download_dir()
    try:
        return await WorkflowEnvironment.start_time_skipping(**kwargs)
    except RuntimeError as exc:
        if not re.match(
            "Failed starting test server: failed to download ephemeral server executable: "
            r"error sending request for url \(https://temporal\.download/temporal-test-server/default[?)]",
            str(exc),
        ):
            raise
    return await WorkflowEnvironment.start_time_skipping(**kwargs)


class TestServerDownloadRetryTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_download_transport_failure_is_retried_once(self):
        error = RuntimeError(
            "Failed starting test server: failed to download ephemeral server executable: "
            "error sending request for url (https://temporal.download/temporal-test-server/default?x)"
        )
        result = object()
        with patch(__name__ + "._test_server_download_dir", return_value="/cache"), patch.object(
            WorkflowEnvironment, "start_time_skipping", side_effect=[error, result]
        ) as start:
            self.assertIs(await _start_time_skipping(plugins=["plugin"]), result)
            self.assertEqual(start.call_count, 2)
            for call in start.call_args_list:
                self.assertEqual(call.kwargs, {"plugins": ["plugin"], "download_dest_dir": "/cache"})

        with patch(__name__ + "._test_server_download_dir", return_value="/cache"), patch.object(
            WorkflowEnvironment, "start_time_skipping", side_effect=error
        ) as start:
            with self.assertRaises(RuntimeError):
                await _start_time_skipping()
            self.assertEqual(start.call_count, 2)

    async def test_other_failures_are_not_retried(self):
        import asyncio

        errors = [
            RuntimeError("server startup failed"),
            RuntimeError("Failed starting test server: failed to download ephemeral server executable: bad archive"),
            RuntimeError("Failed starting test server: failed to download ephemeral server executable: "
                         "error sending request for url (https://other.example/)"),
            ValueError("invalid input"),
            asyncio.CancelledError(),
        ]
        for error in errors:
            with self.subTest(error=error), patch(
                __name__ + "._test_server_download_dir", return_value="/cache"
            ), patch.object(WorkflowEnvironment, "start_time_skipping", side_effect=error) as start:
                with self.assertRaises(type(error)):
                    await _start_time_skipping()
                self.assertEqual(start.call_count, 1)


@workflow.defn
class ConnectorMetadataWorkflow:
    @workflow.run
    async def run(self) -> list[str]:
        assert turn_workflow.TurnWorkflow
        read = ToolDefinition(name="gitlab_file", metadata={
            "taskonaut_connection": {"operation": "gitlab_repository_file"},
        })
        write = ToolDefinition(name="gitlab_write", metadata={
            "taskonaut_connection": {"operation": "gitlab_create_commit"},
        })
        return [str(read_only_tool(read)), approval_requirement(read),
                str(read_only_tool(write)), approval_requirement(write)]


@workflow.defn
class ToolDiscoveryWorkflow:
    @workflow.run
    async def run(self) -> str:
        scope = RunScope(session_id="session", turn_id="turn", actor_id="actor", model="fake")
        ctx = SimpleNamespace(deps=scope, run_id="run", metadata={})

        async def discover(args):
            return args["query"]

        return await Authority(SimpleNamespace(tracer=None)).wrap_tool_execute(
            ctx, call=ToolCallPart("search_tools", {"query": "gitlab"}, tool_call_id="search"),
            tool_def=ToolDefinition(name="search_tools"), args={"query": "gitlab"}, handler=discover,
        )


@workflow.defn
class ConnectorDispatchWorkflow(PydanticAIWorkflow):
    """Drive the real native agent, with its real NodePolicy, in the sandbox."""

    @workflow.run
    async def run(self, args: RunScope) -> str:
        result = await runtime.current().agent.run("Read the Piping catalog.", deps=args)
        return result.output


class ConnectorSandboxTests(unittest.IsolatedAsyncioTestCase):
    async def test_tool_discovery_reaches_the_handler_in_the_sandbox(self):
        async with await _start_time_skipping(plugins=[PydanticAIPlugin()]) as env:
            queue = f"tool-discovery-{uuid.uuid4()}"
            async with Worker(env.client, task_queue=queue, workflows=[ToolDiscoveryWorkflow]):
                result = await env.client.execute_workflow(
                    ToolDiscoveryWorkflow.run, id=queue, task_queue=queue,
                    execution_timeout=timedelta(seconds=15),
                )
                self.assertEqual(result, "gitlab")

    async def test_gitlab_metadata_during_sandbox_activation(self):
        async with await _start_time_skipping(
        ) as env:
            queue = f"connector-sandbox-{uuid.uuid4()}"
            async with Worker(env.client, task_queue=queue, workflows=[ConnectorMetadataWorkflow]):
                result = await env.client.execute_workflow(
                    ConnectorMetadataWorkflow.run, id=queue, task_queue=queue,
                    execution_timeout=timedelta(seconds=15),
                )
                self.assertEqual(result, ["True", "never", "False", "connection"])

    async def test_registered_turn_workflow_with_gitlab_metadata(self):
        import app.capabilities as host_capabilities
        import app.connectors as host_connectors
        from pydantic_ai import Conversation
        from pydantic_ai.messages import ModelMessagesTypeAdapter
        from temporalio import activity
        from temporalio.contrib.pydantic import pydantic_data_converter

        from taskonaut import runtime as runtime_module
        from taskonaut.agent_graph_contracts import GraphBinding, GraphReference, NodeResult
        from taskonaut.connection_policy import ConnectionPolicy
        from taskonaut.contracts import CompletedTurn, PreparedTurn, RunScope
        from taskonaut.default_workflow import build_default_workflow
        from taskonaut.effects import requires_receipt
        from taskonaut.history_handoff import HistoryLimits
        from taskonaut.product_drain import DrainDecision

        turn_workflow.ConversationTypeAdapter.rebuild()
        ModelMessagesTypeAdapter.rebuild()
        scope = RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model="fake",
            graph=GraphBinding(
                run_id="turn", graph=GraphReference(id="graph", revision=1),
                revision_digest="a" * 64, manifest_digest="b" * 64,
                node_id="answer", visit=1, policy_digest="c" * 64,
            ),
        )
        node = next(n for n in build_default_workflow("fake").nodes if n.id == "answer")
        prepared = PreparedTurn(scope=scope, prompt="Read the repository.", graph_node=node)
        observations = []
        preparations = []

        class FakeAgent:
            @asynccontextmanager
            async def iter(self, *args, **kwargs):
                read = ToolDefinition(name="gitlab_repository_file", metadata={
                    "taskonaut_connection": {"operation": "gitlab_repository_file"},
                })
                write = ToolDefinition(name="gitlab_create_commit", metadata={
                    "taskonaut_connection": {"operation": "gitlab_create_commit"},
                })
                read_policy = read_only_tool(read)
                read_receipt = requires_receipt(read)
                write_policy = read_only_tool(write)
                write_receipt = requires_receipt(write)
                write_approval = ConnectionPolicy().needs_approval(approval_requirement(write))
                import app.capabilities
                import app.connectors

                observations.append((
                    app.capabilities is host_capabilities, app.connectors is host_connectors,
                    read_policy, read_receipt, write_policy, write_receipt, write_approval,
                ))
                conversation = Conversation(conversation_id=scope.conversation_id)
                result = SimpleNamespace(
                    output=NodeResult(outcome="answered", summary="Fake answer"),
                    conversation=conversation, usage=conversation.usage,
                    workspace=SimpleNamespace(ref=None),
                )

                class Run:
                    def __init__(self):
                        self.result = result

                    def __aiter__(self):
                        return self

                    async def __anext__(self):
                        raise StopAsyncIteration

                yield Run()

        @activity.defn(name="taskonaut_product_drain_checkpoint_v1")
        async def drain(turn_id: str, boundary: str) -> DrainDecision:
            return DrainDecision(generation=0, paused=False)

        @activity.defn(name="taskonaut_prepare_turn_v1")
        async def prepare(
            turn_id: str, recover_workspace: bool, invocation_id: str | None,
            root_visit: int | None, parent_workflow_id: str | None, check_caller: bool,
        ) -> PreparedTurn:
            preparations.append((turn_id, recover_workspace, invocation_id, root_visit, parent_workflow_id, check_caller))
            return prepared

        @activity.defn(name="taskonaut_begin_graph_visit_v1")
        async def begin(value: PreparedTurn) -> PreparedTurn:
            return value

        @activity.defn(name="taskonaut_history_limits_v1")
        async def limits() -> HistoryLimits:
            return HistoryLimits(max_bytes=1000000, max_events=10000)

        @activity.defn(name="taskonaut_graph_frontier_v1")
        async def frontier(turn_id: str):
            # This admitted graph keeps the serial cursor; the frontier answers
            # its typed serial status and the workflow stays on that path.
            from taskonaut.graph_frontier import GraphFrontier
            return GraphFrontier(ready_visits=(), status="serial")

        @activity.defn(name="taskonaut_keep_computer_alive_v1")
        async def keepalive(value: RunScope):
            from taskonaut.computer_keepalive import Keepalive
            return Keepalive(False)

        @activity.defn(name="taskonaut_complete_graph_visit_v1")
        async def complete(value: RunScope, result: NodeResult, conversation: str) -> bool:
            return True

        @activity.defn(name="taskonaut_graph_usage_v1")
        async def usage(value: RunScope, conversation: str) -> dict:
            return {"requests": 0}

        @activity.defn(name="taskonaut_save_answer_v1")
        async def save(value: CompletedTurn) -> bool:
            return value.output == "Fake answer"

        @activity.defn(name="taskonaut_save_computer_v1")
        async def save_computer(turn_id: str, reference: dict | None) -> None:
            return None

        @activity.defn(name="taskonaut_preserve_failed_workspace_v1")
        async def preserve(turn_id: str) -> None:
            return None

        @activity.defn(name="taskonaut_fail_turn_v1")
        async def fail(turn_id: str, message: str, diagnostics: dict) -> None:
            return None

        fake_runtime = SimpleNamespace(
            agent=FakeAgent(), models={"fake": object()},
            settings=SimpleNamespace(model_request_limit=10),
        )
        activities = [drain, prepare, begin, limits, frontier, keepalive, complete, usage, save,
                      save_computer, preserve, fail]
        with patch.object(runtime_module, "_runtime", fake_runtime):
            async with await _start_time_skipping(
                data_converter=pydantic_data_converter,
            ) as env:
                queue = f"production-connector-{uuid.uuid4()}"
                async with Worker(env.client, task_queue=queue, workflows=[turn_workflow.TurnWorkflow], activities=activities):
                    result = await env.client.execute_workflow(
                        turn_workflow.TurnWorkflow.run, "turn", id=queue, task_queue=queue,
                        execution_timeout=timedelta(seconds=15),
                    )
        self.assertEqual(result, {"turn_id": "turn", "status": "completed"})
        self.assertEqual(preparations, [("turn", True, None, None, None, True)])
        self.assertEqual(observations, [(True, True, True, False, False, True, True)])

    async def test_admitted_mcp_catalog_dispatches_through_real_node_policy(self):
        from app.mcp_tools import MCP_OPERATIONS

        for kind, operation in MCP_OPERATIONS.items():
            with self.subTest(kind=kind):
                await self._mcp_dispatch(kind, operation)

    async def test_failing_native_read_is_not_dispatched_again(self):
        await self._mcp_dispatch("toolbox", "toolbox_mcp", fail_read=True)

    async def _mcp_dispatch(self, kind, operation_name, *, fail_read=False):
        """The sandboxed NodePolicy admission must not break the durable connector call.

        ``NodePolicy.before_tool_execute`` runs in workflow code before the SDK's
        ``__call_tool`` activity. It classifies the connector call through
        ``connector_goal_effect``; that import must stay dependency-light, or the
        workflow fails before any catalog request is dispatched. This drives the
        real agent, the real ``NodePolicy`` and real Temporal durability, and only
        stubs the remote MCP transport.
        """
        from pydantic_ai import Agent
        from pydantic_ai.capabilities import durable_operation
        from pydantic_ai.durable_exec.temporal import AgentPlugin
        from pydantic_ai.messages import ToolReturnPart
        from pydantic_ai.models.function import DeltaToolCall, FunctionModel

        from taskonaut.agent import make_durability
        from taskonaut.agent_graph_contracts import (
            AgentNode,
            ConnectorToolRef,
            GraphBinding,
            GraphReference,
        )
        from taskonaut.agent_graph_runtime import NodePolicy
        from taskonaut.computer_startup import on_demand_coder
        from taskonaut.connection_catalog import ConnectionToolSearch, connection_search
        from taskonaut.connections import connection_tools
        from taskonaut.contracts import Grant, NativeToolInvocation
        from taskonaut.effects import EffectReceipts, requires_receipt
        from taskonaut.model_catalog import ModelSelection
        from taskonaut.product_connections import ProductConnections
        from taskonaut.runner_workspace import RunnerSandbox
        from taskonaut.settings import Settings
        from taskonaut.tools.tool_caller import ToolCaller
        from taskonaut.worker_capacity import ActivityCapacity

        admitted, unadmitted = "testgrant", "sparegrant"
        tool_name = f"{kind}_{admitted[:8]}_mcp"
        read_only = kind == "toolbox"
        seen: list[object] = []
        dispatched: list[tuple[str, dict]] = []

        async def dispatch(scope, grant, name, args, *, ctx):
            dispatched.append((name, dict(args)))
            if fail_read:
                raise TimeoutError("read timed out")
            if args.get("method") == "tools/list":
                return {
                    "tools": [{"name": "read_inventory", "inputSchema": {"type": "object"}}],
                    "nextCursor": "page-2",
                }
            return {"content": [{"type": "text", "text": "ok"}]}

        async def model(messages, info):
            returns = [
                part for message in messages for part in message.parts if isinstance(part, ToolReturnPart)
            ]
            if not returns:
                seen.append([tool.name for tool in info.function_tools])
                yield {0: DeltaToolCall(tool_name, '{"method":"tools/list"}', tool_call_id="list")}
            elif fail_read:
                seen.append(returns[-1].content)
                yield "done"
            elif len(returns) == 1:
                seen.append(returns[-1].content)
                yield {0: DeltaToolCall(
                    tool_name,
                    '{"method":"tools/call","name":"read_inventory","arguments":{}}',
                    tool_call_id="call",
                )}
            else:
                yield "done"

        class _Sessions:
            def __call__(self):
                return self

            async def __aenter__(self):
                return None

            async def __aexit__(self, *_exc):
                return False

        class _Graphs:
            def __init__(self, node):
                self.node, self.calls = node, []

            async def authorize(self, _db, _scope):
                return self.node

            async def authorize_authority(self, _db, _scope):
                return operation_name, admitted

            async def check_operation(self, _db, _scope, node, policy, operation, grant_id, _definition):
                self.calls.append((operation, grant_id))
                if node is not self.node or (operation, grant_id) != policy:
                    raise PermissionError("The operation is outside the admitted authority.")

            async def inference_request_counts(self, _db, _scope, _node, *, product, lineage=None):
                return 0, 0

        class _Database:
            def __init__(self, node):
                self.sessions, self.graphs, self.tracer = _Sessions(), _Graphs(node), None
                self.settings = SimpleNamespace(included_routes=())

            async def authorize_scope(self, *_args, **_kwargs):
                return None

            async def _authorize_scope(self, scope, **_kwargs):
                return [], self.graphs.node, (operation_name, admitted) if scope.authority_id is not None else None

        class _Authority(Authority):
            def get_model_settings(self):
                return None

            @durable_operation("reserve_native_tool")
            async def reserve_native_tool(self, scope: RunScope, definition: ToolDefinition, args: dict,
                                          run_id: str, call_id: str, input_id: str) -> NativeToolInvocation:
                from app.capabilities import descriptor_for

                descriptor = descriptor_for(operation_name)
                if (definition.name != tool_name or descriptor is None
                        or requires_receipt(definition) == read_only
                        or definition.parameters_json_schema != descriptor.schema.model_json_schema()):
                    raise PermissionError("The prepared connector schema changed.")
                common = {"operation": operation_name, "grant_id": admitted,
                          "definition_digest": descriptor.authority_digest(), "input_id": input_id}
                return NativeToolInvocation(
                    root_id=scope.graph.run_id, authority_id=scope.authority_id,
                    visit=scope.graph.visit, run_id=run_id, call_id=call_id,
                    arguments_json=NativeToolInvocation.canonical_arguments(args),
                    fingerprint=NativeToolInvocation.request_fingerprint(arguments=args, **common),
                    output_hold=10000, **common,
                )

            @durable_operation("settle_connector")
            async def settle_connector(self, scope: RunScope, receipt: NativeToolInvocation,
                                       size: int, digest: str) -> None:
                return None

        function_model = FunctionModel(stream_function=model)
        node = AgentNode(
            id="answer", label="Answer", outcomes=("answered",),
            tools=(ConnectorToolRef(operation=operation_name, grant_id=admitted, mcp_tools=("read_inventory",)),),
            selection=ModelSelection(model="fake"),
        )
        database = _Database(node)
        authority = _Authority(SimpleNamespace(authorize_scope=database.authorize_scope, tracer=None))
        class _ReadCaller(ToolCaller):
            async def call(self, *args, **kwargs):
                if fail_read and not kwargs.get("once_only"):
                    raise AssertionError("Native connector read was not marked once-only.")
                return await super().call(*args, **kwargs)

        authority.tool_caller = _ReadCaller()
        settings = Settings()
        agent = Agent(function_model, name="taskonaut", deps_type=RunScope, capabilities=[
            make_durability(settings, {function_model.model_name: function_model}, computer=True),
            RunnerSandbox(settings, database),
            on_demand_coder(authority.save_workspace, database, authority.prepare_computer),
            connection_tools(SimpleNamespace()),
            ConnectionToolSearch(strategy=connection_search, max_results=6),
            authority,
            NodePolicy(database),
            *([EffectReceipts(database)] if read_only else []),
        ])
        services = SimpleNamespace(execution=SimpleNamespace(tool=dispatch))
        services.toolset = lambda scope, grant: ProductConnections._canonical_tools(services, scope, grant)
        ConnectorDispatchWorkflow.__pydantic_ai_agents__ = [agent]

        def grant(identity):
            return Grant(id=identity, kind=kind, revision=1, credential="test-only",
                         read_only=read_only,
                         policy={"product": {"provider": kind, "account_scope": "full"},
                                 "allowed_tools": [operation_name]})

        scope = RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model=function_model.model_name,
            grants=[grant(admitted), grant(unadmitted)],
            graph=GraphBinding(
                run_id="turn", graph=GraphReference(id="graph", revision=1),
                revision_digest="a" * 64, manifest_digest="b" * 64, node_id="answer",
                visit=1, policy_digest="c" * 64,
            ),
            authority_id="d" * 64,
        )
        with patch.object(runtime, "_runtime", SimpleNamespace(
            agent=agent, product_connections=services,
        )):
            async with await _start_time_skipping(
                plugins=[PydanticAIPlugin()],
            ) as env, AsyncExitStack() as stack:
                queue = f"{kind}-dispatch-{uuid.uuid4()}"
                await stack.enter_async_context(Worker(
                    env.client, task_queue=queue, workflows=[ConnectorDispatchWorkflow],
                    interceptors=[ActivityCapacity()],
                ))
                for pool in ("control", "model", "tools"):
                    await stack.enter_async_context(Worker(
                        env.client, task_queue=f"{queue}-{pool}", plugins=[AgentPlugin(agent)],
                    ))
                handle = await env.client.start_workflow(
                    ConnectorDispatchWorkflow.run, scope, id=queue, task_queue=queue,
                    execution_timeout=timedelta(seconds=60),
                )
                result = await handle.result()
                history = await handle.fetch_history()

        activities = [
            event.activity_task_scheduled_event_attributes.activity_type.name
            for event in history.events
            if event.HasField("activity_task_scheduled_event_attributes")
        ]
        self.assertEqual(result, "done")
        self.assertFalse(any("__workspace__" in name for name in activities))
        # NodePolicy advertises only the admitted grant's connector.
        self.assertEqual(seen[0], [tool_name])
        if fail_read:
            self.assertIn("timed out", str(seen[1]))
            self.assertEqual(dispatched, [(operation_name, {"method": "tools/list"})])
            self.assertEqual(len([name for name in activities if name.endswith("__call_tool")]), 1)
            return
        self.assertIsInstance(seen[1], dict)
        self.assertEqual(seen[1]["nextCursor"], "page-2")
        self.assertEqual(seen[1]["tools"][0]["name"], "read_inventory")
        self.assertEqual(dispatched, [
            (operation_name, {"method": "tools/list"}),
            (operation_name, {"method": "tools/call", "name": "read_inventory", "arguments": {}}),
        ])
        calls = [name for name in activities if name.endswith("__call_tool")]
        self.assertEqual(len(calls), 2)
        self.assertTrue(any(name.endswith("node_policy__permitted_tools") for name in activities))
        self.assertTrue(any(name.endswith("node_policy__permitted_tool") for name in activities))
        from app.capabilities import descriptor_for

        context_effect = any(name.endswith("node_policy__context_effect") for name in activities)
        if descriptor_for(operation_name).effect == "read":
            self.assertFalse(context_effect)
        else:
            self.assertTrue(context_effect)
        self.assertEqual(set(database.graphs.calls), {(operation_name, admitted)})

    async def test_toolbox_selected_read_passes_read_only_goal_and_rejects_unselected_tool(self):
        from taskonaut.agent_graph_contracts import AgentNode, ConnectorToolRef
        from taskonaut.connections import explicit_connector_selection
        from taskonaut.contracts import Grant, RunScope
        from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
        from taskonaut.goals import Goals
        from taskonaut.model_catalog import ModelSelection

        operation = "toolbox_mcp"
        grant = Grant(
            id="toolbox-grant", kind="toolbox", revision=1, credential="", read_only=True,
            policy={"product": {"provider": "toolbox"}, "allowed_tools": [operation]},
        )
        target = f"grant:{grant.id}"
        scope = RunScope(
            session_id="session", turn_id="turn", actor_id="actor", model="test",
            grants=[grant], goal_generation=1,
            goal_contract=GoalContractSnapshot(
                generation=1, session_id="session", objective="Read the selected query",
                terms=EngineeringGoalTerms(
                    version=1, allowed_targets=(target,), allowed_effects=("read",),
                    deadline=None, acceptance_phase="source",
                ),
            ),
        )
        selected = {"method": "tools/call", "name": "read_inventory", "arguments": {}}
        admitted = Goals.authorize_tool(scope, operation, selected, [grant], grant_id=grant.id)
        self.assertEqual((admitted.target, admitted.effect), (target, "read"))
        node = AgentNode(
            id="answer", label="Answer", outcomes=("answered",),
            selection=ModelSelection(model="test"),
            tools=(ConnectorToolRef(operation=operation, grant_id=grant.id, mcp_tools=("read_inventory",)),),
        )
        self.assertEqual(explicit_connector_selection(node, grant.id, operation, selected), {"read_inventory"})
        with self.assertRaisesRegex(PermissionError, "not selected"):
            explicit_connector_selection(
                node, grant.id, operation,
                {"method": "tools/call", "name": "other_tool", "arguments": {}},
            )
