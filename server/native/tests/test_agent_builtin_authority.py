"""Native builtin execution through a synthetic workspace activity boundary."""

import asyncio
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import test_gitlab_account_authority
import test_graph_capability_admission
from pydantic_ai import RunContext
from pydantic_ai.capabilities import SetToolMetadata
from pydantic_ai.durable_exec._toolset import unwrap_tool_call_result
from pydantic_ai.durable_exec._workspace import WorkspaceCall, execute_call
from pydantic_ai.durable_exec.temporal._toolset import CallToolParams, call_tool_in_activity
from pydantic_ai.durable_exec.temporal._transports import _WorkspaceCallWire
from pydantic_ai.exceptions import ModelRetry, ToolFailed
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from pydantic_ai.workspaces import CommandResult, FileEntry, Workspace, WorkspaceRef
from pydantic_ai_harness.file_system import FileSystemToolset
from sqlalchemy import select
from temporalio.exceptions import ApplicationError
from temporalio.worker import ExecuteActivityInput

from taskonaut.agent import (
    READ_TOOL_TEMPORAL,
    READ_TOOLS,
    Authority,
    HarnessActivityContext,
    PinnedModelAgent,
    make_acceptance_reviewer,
    make_agent,
)
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    ConnectorToolRef,
    GraphReference,
)
from taskonaut.agent_graph_models import AgentGraphReservation
from taskonaut.agent_graph_service import GraphBudgetExceeded
from taskonaut.contracts import NativeToolInvocation, NewMessage
from taskonaut.effects import EffectReceipts
from taskonaut.execution import AuthorizedActivity
from taskonaut.inference_usage import InferenceUsage
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Connection, Session, Turn, User
from taskonaut.storage import ObjectStore
from taskonaut.stores import NativeStores


class SyntheticRunner:
    def __init__(self):
        self.calls = []
        self.content = b"synthetic\n"
        self.allow_shell_setup = False
        self.ref = WorkspaceRef(provider="runner", id="synthetic")

    async def working_dir(self):
        self.calls.append("working_dir")
        return "/workspace"

    async def realpath(self, path):
        self.calls.append("realpath")
        return path

    async def stat(self, path):
        self.calls.append("stat")
        return FileEntry(name="file.txt", path=path, is_dir=False, size=10)

    async def read_bytes(self, path):
        self.calls.append("read_bytes")
        if path.endswith("status.json"):
            return b'{"pid":123,"exit_code":0}'
        return self.content

    async def run(self, command, *, shell=False, env=None, timeout=None):
        self.calls.append("run")
        return CommandResult(exit_code=0, stdout="123 -\n", stderr="")

    async def exists(self, path):
        self.calls.append("exists")
        return True

    async def write_bytes(self, path, data):
        raise AssertionError("Unexpected runner write")

    async def list_dir(self, path):
        raise AssertionError("Unexpected runner listing")

    async def make_dir(self, path):
        if self.allow_shell_setup:
            self.calls.append("make_dir")
            return
        raise AssertionError("Unexpected runner mutation")

    async def remove(self, path):
        raise AssertionError("Unexpected runner mutation")


class BuiltinAuthorityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_gitlab_account_authority.AccountAuthorityTests.asyncSetUp(self)
        test_graph_capability_admission.configure_shell_admission(self.database.settings)
        if not self.database.settings.default_model:
            self.database.settings.default_model = "synthetic"
        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)
        self.file_tools = FileSystemToolset(id="builtin-files", allowed_patterns=[], denied_patterns=[],
            max_read_lines=200, max_read_chars=10000, max_list_results=100,
            max_search_results=100, max_find_results=100, tools=("read_file",))
        self.database.graphs.native_toolsets = (self.file_tools,)
        route = self.database.settings.route_for(self.database.settings.default_model)
        node = AgentNode(id="agent", label="Agent", selection=ModelSelection(model=route.alias),
                         tools=(BuiltinToolRef(name="read_file"),), outcomes=("done",))
        graph = AgentGraphDefinition(id="builtin-seam", name="Builtin seam", entry_node_id="agent", nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done", target_node_id=None),))
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="builtin-session", owner_id="actor", model=route.alias,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "builtin-session", NewMessage(
            prompt="Read file", request_key="builtin", graph=GraphReference(id=graph.id, revision=1),
        ))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "builtin-session")
            session.active_turn, session.status = turn.id, "queued"
        self.scope = (await self.database.prepare(turn.id)).scope
        self.turn_id = turn.id
        self.runner = SyntheticRunner()
        self.authority = Authority(self.database)
        self.info = SimpleNamespace(activity_type="agent__taskonaut__workspace__call", workflow_namespace="test",
            workflow_id="workflow", workflow_run_id="run", activity_id="activity", attempt=1)

    async def test_competing_tool_calls_share_one_hold_and_reauthorize_replay(self):
        graphs = self.database.graphs
        definition, _, _ = graphs.builtin_snapshot("read_file")
        async with self.database.sessions.begin() as db:
            policy = await graphs.authorize_authority(db, self.scope)
            child = await graphs.narrow_authority(
                db, self.scope, "reader", policy.model_copy(update={"output_bytes": 64}),
            )
        scope = replace(self.scope, authority_id=child.id)

        async def reserve(call_id, path="file.txt"):
            return await self.authority.reserve_native_tool(
                scope, definition, {"path": path}, scope.root_run_id, call_id, self.turn_id,
            )

        with (patch.object(graphs, "lock_run", wraps=graphs.lock_run) as lock,
              patch.object(graphs, "_authorize_visit", wraps=graphs._authorize_visit) as visit):
            results = await asyncio.gather(reserve("a"), reserve("b"), return_exceptions=True)
            # Both calls enter the lock; only the winner reaches the final live check.
            self.assertEqual((lock.await_count, visit.await_count), (2, 3))
        self.assertCountEqual([type(result) for result in results], [NativeToolInvocation, GraphBudgetExceeded])
        receipt = next(result for result in results if isinstance(result, NativeToolInvocation))
        self.assertEqual(receipt.output_hold, 64)
        self.assertEqual(await reserve(receipt.call_id), receipt)
        with self.assertRaises(PermissionError):
            await reserve(receipt.call_id, "changed.txt")
        async with self.database.sessions.begin() as db:
            rows = (await db.scalars(select(AgentGraphReservation))).all()
            self.assertCountEqual([(row.kind, row.reserved_units) for row in rows], [("tool", 1), ("output", 64)])
            (await db.get(User, scope.actor_id)).enabled = False
        with self.assertRaises(PermissionError):
            await reserve(receipt.call_id)

    async def test_native_tool_rechecks_requester_after_output_estimate(self):
        graphs = self.database.graphs
        definition, _, _ = graphs.builtin_snapshot("read_file")
        allowance = graphs.output_allowance

        async def disable_during_estimate(db, scope):
            hold = await allowance(db, scope)
            (await db.get(User, scope.actor_id)).enabled = False
            await db.flush()
            return hold

        with (patch.object(graphs, "output_allowance", side_effect=disable_during_estimate),
              self.assertRaises(PermissionError)):
            await self.authority.reserve_native_tool(
                self.scope, definition, {"path": "file.txt"}, self.scope.root_run_id, "call", self.turn_id,
            )
        async with self.database.sessions() as db:
            self.assertEqual((await db.scalars(select(AgentGraphReservation))).all(), [])

    async def test_file_tool_uses_one_retained_invocation(self):
        root_scope = self.scope
        async with self.database.sessions.begin() as db:
            policy = await self.database.graphs.authorize_authority(db, root_scope)
            if getattr(self, "output_limit", None) is not None:
                policy = policy.model_copy(update={"output_bytes": self.output_limit})
            child = await self.database.graphs.narrow_authority(db, root_scope, "child", policy)
        self.scope = replace(root_scope, authority_id=child.id)
        runner = self.runner
        ctx = RunContext(deps=self.scope, model=TestModel(), usage=RunUsage(),
                         run_id=self.scope.root_run_id, tool_call_id="file-call", metadata={})
        ctx.workspace = Workspace(runner)
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, self.scope.session_id)
            session.workspace = json.dumps({"provider": "runner", "id": "synthetic"})
            session.workspace_scope = self.scope.workspace_key
        prepared_toolset = SetToolMetadata(tools=READ_TOOLS, temporal=READ_TOOL_TEMPORAL).get_wrapper_toolset(self.file_tools)
        tools = await prepared_toolset.get_tools(ctx)
        definition = (await EffectReceipts(self.database).prepare_tools(ctx, [tools["read_file"].tool_def]))[0]
        call = ToolCallPart("read_file", {"path": "file.txt"}, tool_call_id="file-call")
        validated = self.file_tools.tools["read_file"].function_schema.validator.validate_python({"path": "file.txt"})
        args = await self.authority.before_tool_execute(ctx, call=call, tool_def=definition, args=validated)
        with self.assertRaises(PermissionError):
            await self.authority.before_tool_execute(ctx, call=call, tool_def=definition, args={"path": "changed.txt"})
        with self.assertRaises(PermissionError):
            await self.authority.before_tool_execute(ctx, call=call, tool_def=replace(definition, strict=True), args=args)
        with self.assertRaises(PermissionError):
            await self.authority.before_tool_execute(replace(ctx, deps=root_scope, metadata={}),
                                                     call=call, tool_def=definition, args=args)
        self.assertEqual(runner.calls, [])
        selected = replace(tools["read_file"], tool_def=definition)

        async def unexpected_workspace(_input):
            raise AssertionError("An injected workspace call reached the runner.")

        injected = AuthorizedActivity(SimpleNamespace(execute_activity=unexpected_workspace), self.database)
        for candidate in (WorkspaceCall(method="read_bytes", path="file.txt"),
                          WorkspaceCall(method="read_bytes", path="other.txt"),
                          WorkspaceCall(method="write_bytes", path="forged.txt", data=b"forged"),
                          WorkspaceCall(method="run", command=["/bin/true"])):
            wire = _WorkspaceCallWire(call=candidate, ref=runner.ref,
                serialized_run_context=HarnessActivityContext.serialize_run_context(ctx))
            activity_input = ExecuteActivityInput(fn=unexpected_workspace, args=[wire, self.scope], executor=None, headers={})
            with patch("taskonaut.execution.activity.info", return_value=self.info), self.assertRaises(ApplicationError):
                await injected.execute_activity(activity_input)
        self.assertEqual(runner.calls, [])

        async def unexpected(_input):
            raise AssertionError("A forged activity reached the tool owner.")

        info = SimpleNamespace(**{**self.info.__dict__,
            "activity_type": "agent__taskonaut__toolset__builtin-files__call_tool"})
        serialized = HarnessActivityContext.serialize_run_context(ctx)
        attempts = (
            CallToolParams(name="read_file", tool_args={**args, "path": "other.txt"}, tool_def=definition,
                           serialized_run_context=serialized),
            CallToolParams(name="read_file", original_name="write_file", tool_args=args, tool_def=definition,
                           serialized_run_context=serialized),
            CallToolParams(name="read_file", tool_args=args, tool_def=definition,
                           serialized_run_context={**serialized, "workspace_ref": {"provider": "runner", "id": "other"}}),
        )
        interceptor = AuthorizedActivity(SimpleNamespace(execute_activity=unexpected), self.database)
        for wire in attempts:
            activity_input = ExecuteActivityInput(fn=unexpected, args=[wire, self.scope], executor=None, headers={})
            with patch("taskonaut.execution.activity.info", return_value=info), self.assertRaises(ApplicationError):
                await interceptor.execute_activity(activity_input)
        self.assertEqual(runner.calls, [])

        async def handler(arguments):
            activity_ctx = HarnessActivityContext(deps=self.scope, model=TestModel(), usage=RunUsage(),
                run_id=ctx.run_id, tool_call_id=ctx.tool_call_id, metadata=ctx.metadata, workspace=ctx.workspace)
            wire = CallToolParams(name="read_file", tool_args=arguments, tool_def=definition,
                serialized_run_context=HarnessActivityContext.serialize_run_context(ctx))

            async def execute(_input):
                result = await call_tool_in_activity(self.file_tools, "read_file", arguments, activity_ctx, selected)
                return unwrap_tool_call_result(result)

            interceptor = AuthorizedActivity(SimpleNamespace(execute_activity=execute), self.database)
            activity_input = ExecuteActivityInput(fn=execute, args=[wire, self.scope], executor=None, headers={})
            with patch("taskonaut.execution.activity.info", return_value=info):
                return await interceptor.execute_activity(activity_input)

        result = await self.authority.wrap_tool_execute(ctx, call=call, tool_def=definition, args=args, handler=handler)
        self.assertIn("synthetic", result)
        self.assertIn("read_bytes", runner.calls)
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == self.turn_id))).all()
            self.assertEqual({row.kind for row in rows}, {"tool", "output"})
            self.assertEqual(len(rows), 2)
            self.assertGreater(next(row.settled_units for row in rows if row.kind == "output"), 0)

    async def test_constructed_agent_exposes_static_builtin_owners_without_runner(self):
        stores = NativeStores(self.database.settings)
        await stores.start()
        self.addAsyncCleanup(stores.close)
        path = "private/synthetic/main/preserved.md"
        await stores.memory.write(path, "synthetic private note", expected_version=None)
        objects = ObjectStore(self.database.settings, self.database.security)
        make_agent(self.database.settings, self.database, stores, objects,
                   models={self.database.settings.default_model: TestModel()})
        for name in ("read_file", "shell", "search_tools"):
            definition, _, digest = self.database.graphs.builtin_snapshot(name)
            self.assertEqual(definition.name, name)
            self.assertEqual(len(digest), 64)
        self.assertIsNot(self.database.graphs.builtin_activity_config("read_file"), False)
        self.assertIsNot(self.database.graphs.builtin_activity_config("shell"), False)
        self.assertIs(self.database.graphs.builtin_activity_config("search_tools"), False)
        for name in ("read_memory", "search_memory", "write_memory", "delete_memory"):
            with self.assertRaises(PermissionError):
                self.database.graphs.builtin_snapshot(name)
        self.assertEqual(await stores.memory.list_paths("private/synthetic/", limit=10), [path])
        self.assertEqual((await stores.memory.read(path, max_chars=100)).content, "synthetic private note")
        self.assertEqual(self.runner.calls, [])

    async def test_missing_default_requires_explicit_pinned_model(self):
        from pydantic_ai.durable_exec.temporal import AgentPlugin, TemporalDurability

        stores = NativeStores(self.database.settings)
        await stores.start()
        self.addAsyncCleanup(stores.close)
        objects = ObjectStore(self.database.settings, self.database.security)
        beta = TestModel()
        for models in ({}, {"other": beta}):
            agent, _ = make_agent(self.database.settings, self.database, stores, objects, models=models)
            reviewer = make_acceptance_reviewer(self.database.settings, self.database, stores, models)
            for candidate in (agent, reviewer):
                AgentPlugin(candidate)
                with self.subTest(models=list(models), agent=candidate.name), self.assertRaisesRegex(
                    PermissionError, "explicit model",
                ):
                    await candidate.run("synthetic", deps=self.scope, model=TestModel())
                with self.assertRaisesRegex(PermissionError, "explicit model"):
                    await candidate.run("synthetic", deps=self.scope)
                if models:
                    scope = replace(self.scope, model="other", graph=None)
                    with self.assertRaisesRegex(PermissionError, "explicit model"):
                        await candidate.run("synthetic", deps=scope)
        beta = TestModel(custom_output_text="synthetic result")
        probe = PinnedModelAgent(
            "absent", admitted_models={"other": beta}, name="synthetic-pinned",
            defer_model_check=True, capabilities=[TemporalDurability(models={"other": beta})],
        )
        AgentPlugin(probe)
        result = await probe.run("synthetic", deps=SimpleNamespace(model="other"), model=beta)
        self.assertEqual(result.output, "synthetic result")
        self.assertEqual(self.runner.calls, [])

    async def test_composed_preparation_retains_admitted_builtin_authority(self):
        from pydantic_ai.agent import _build_run_capabilities
        from pydantic_ai.capabilities import Capability

        from taskonaut.agent import builtin_definition_digest
        from taskonaut.agent_graph_runtime import NodePolicy

        stores = NativeStores(self.database.settings)
        await stores.start()
        self.addAsyncCleanup(stores.close)
        with patch("taskonaut.agent.make_durability", return_value=Capability(id="local-durability")):
            agent, _ = make_agent(
                self.database.settings, self.database, stores,
                ObjectStore(self.database.settings, self.database.security),
                models={self.database.settings.default_model: TestModel()},
            )
        route = self.database.settings.route_for(self.database.settings.default_model)
        node = AgentNode(
            id="agent", label="Agent", selection=ModelSelection(model=route.alias),
            tools=(BuiltinToolRef(name="shell"), BuiltinToolRef(name="read_file")), outcomes=("done",),
        )
        graph = AgentGraphDefinition(
            id="prepared-builtins", name="Prepared builtins", entry_node_id="agent", nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done", target_node_id=None),),
        )
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="prepared-session", owner_id="actor", model=route.alias,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "prepared-session", NewMessage(
            prompt="Prepare tools", request_key="prepared", graph=GraphReference(id=graph.id, revision=1),
        ))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "prepared-session")
            session.active_turn, session.status = turn.id, "queued"
        scope = (await self.database.prepare(turn.id)).scope
        ctx = RunContext(
            deps=scope, model=TestModel(), usage=RunUsage(), run_id=scope.root_run_id, metadata={},
            workspace=Workspace(self.runner), capabilities=_build_run_capabilities(agent.root_capability),
        )
        toolset = agent._get_toolset(run_capability=agent.root_capability)
        tools = await toolset.get_tools(ctx)
        policy = NodePolicy(self.database)
        for name in ("shell", "read_file"):
            self.assertIn(name, tools)
            definition = tools[name].tool_def
            _, owner, pin = self.database.graphs.builtin_snapshot(name)
            self.assertEqual(builtin_definition_digest(owner, definition, {}), pin)
            self.assertTrue(await policy.permitted_tool(scope, definition))
            self.assertFalse(await policy.permitted_tool(scope, replace(definition, sequential=not definition.sequential)))
        self.assertNotIn("write_file", tools)
        undeclared, _, _ = self.database.graphs.builtin_snapshot("write_file")
        self.assertFalse(await policy.permitted_tool(scope, undeclared))
        catalog = [tools["shell"].tool_def, undeclared, definition, replace(definition, sequential=not definition.sequential)]
        graphs = self.database.graphs
        with (patch.object(graphs, "_verify_authority_chain", wraps=graphs._verify_authority_chain) as verify,
              patch.object(graphs, "_authorize_visit", wraps=graphs._authorize_visit) as visit):
            self.assertEqual(await policy.permitted_tools(scope, catalog[:1]), [True])
            one = verify.await_count
            self.assertEqual(one, 1)
            self.assertEqual(visit.await_count, 1)
            verify.reset_mock()
            visit.reset_mock()
            self.assertEqual(await policy.permitted_tools(scope, catalog), [True, False, True, False])
            self.assertEqual(verify.await_count, one)
            self.assertEqual(visit.await_count, 1)
            visit.reset_mock()
            self.assertEqual(await policy.binding(scope), node)
            self.assertEqual(visit.await_count, 1)
        with patch.object(graphs, "_authorize_authority", side_effect=PermissionError), self.assertRaises(PermissionError):
            await policy.permitted_tools(scope, catalog)
        superseded = replace(scope, graph=scope.graph.model_copy(update={"visit": scope.graph.visit + 1}))
        with self.assertRaises(PermissionError):
            await policy.permitted_tools(superseded, catalog)
        self.assertEqual(self.runner.calls, [])

    async def test_missing_and_forged_workspace_origin_never_reaches_runner(self):
        _, _, digest = self.database.graphs.builtin_snapshot("read_file")
        fingerprint = NativeToolInvocation.request_fingerprint(operation="read_file", grant_id=None,
            definition_digest=digest, arguments={"path": "file.txt"}, input_id=self.turn_id)
        forged = NativeToolInvocation(root_id=self.scope.graph.run_id, authority_id=self.scope.authority_id,
            visit=self.scope.graph.visit, run_id=self.scope.root_run_id, call_id="forged", operation="read_file",
            input_id=self.turn_id, definition_digest=digest, arguments_json='{"path":"file.txt"}',
            fingerprint=fingerprint, output_hold=100)

        async def execute(_input):
            return await execute_call(Workspace(self.runner), WorkspaceCall(method="read_bytes", path="/workspace/file.txt"))

        interceptor = AuthorizedActivity(SimpleNamespace(execute_activity=execute), self.database)
        for raw in (None, forged.model_dump(mode="json")):
            metadata = {"taskonaut_input_id": self.turn_id}
            if raw is not None:
                metadata["taskonaut_tool_invocation"] = raw
            wire = _WorkspaceCallWire(call=WorkspaceCall(method="read_bytes", path="/workspace/file.txt"),
                ref=None, serialized_run_context={"run_id": self.scope.root_run_id, "tool_call_id": "forged",
                                                  "metadata": metadata})
            activity_input = ExecuteActivityInput(fn=execute, args=[wire, self.scope], executor=None, headers={})
            with patch("taskonaut.execution.activity.info", return_value=self.info), self.assertRaises(ApplicationError):
                await interceptor.execute_activity(activity_input)
        startup = _WorkspaceCallWire(call=WorkspaceCall(method="ensure"), ref=None,
            serialized_run_context={"run_id": self.scope.root_run_id, "tool_call_id": None,
                                    "metadata": {"taskonaut_input_id": self.turn_id}})
        activity_input = ExecuteActivityInput(fn=execute, args=[startup, self.scope], executor=None, headers={})
        with patch("taskonaut.execution.activity.info", return_value=self.info), self.assertRaises(ApplicationError):
            await interceptor.execute_activity(activity_input)
        self.assertEqual(self.runner.calls, [])

    async def test_changed_retained_arguments_refuse_before_runner(self):
        definition, _, _ = self.database.graphs.builtin_snapshot("read_file")
        ctx = RunContext(deps=self.scope, model=TestModel(), usage=RunUsage(), run_id=self.scope.root_run_id,
                         tool_call_id="retained-call", metadata={})
        call = ToolCallPart("read_file", {"path": "file.txt"}, tool_call_id="retained-call")
        await self.authority.before_tool_execute(ctx, call=call, tool_def=definition, args={"path": "file.txt"})
        original = ctx.metadata["taskonaut_tool_invocation"]
        self.assertEqual(original["arguments_json"], '{"path":"file.txt"}')
        changed = {**original, "arguments_json": '{"path":"other.txt"}'}
        rebound = {**changed, "fingerprint": NativeToolInvocation.request_fingerprint(
            operation="read_file", grant_id=None, definition_digest=original["definition_digest"],
            arguments={"path": "other.txt"}, input_id=self.turn_id,
        )}

        async def execute(_input):
            return await execute_call(Workspace(self.runner), WorkspaceCall(method="read_bytes", path="other.txt"))

        interceptor = AuthorizedActivity(SimpleNamespace(execute_activity=execute), self.database)
        for raw in (changed, rebound):
            wire = _WorkspaceCallWire(call=WorkspaceCall(method="read_bytes", path="other.txt"), ref=None,
                serialized_run_context={"run_id": self.scope.root_run_id, "tool_call_id": "retained-call",
                    "metadata": {"taskonaut_input_id": self.turn_id, "taskonaut_tool_invocation": raw}})
            activity_input = ExecuteActivityInput(fn=execute, args=[wire, self.scope], executor=None, headers={})
            with patch("taskonaut.execution.activity.info", return_value=self.info), self.assertRaises(ApplicationError):
                await interceptor.execute_activity(activity_input)
        self.assertEqual(self.runner.calls, [])

    async def test_oversized_workspace_output_remains_reserved(self):
        self.runner.content = b"x" * 300000
        self.output_limit = 64
        with self.assertRaises((PermissionError, ToolFailed, ModelRetry)):
            await self.test_file_tool_uses_one_retained_invocation()
        self.assertIn("read_bytes", self.runner.calls)
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == self.turn_id, AgentGraphReservation.kind == "output"))).all()
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0].settled_units)
            self.assertEqual(rows[0].reserved_units, 64)

    async def test_browser_only_shell_refused_before_runner_io(self):
        from pydantic_ai_harness.shell._toolset import ShellToolset

        from taskonaut.shell_recovery import ReadyShellToolset

        self.database.product_connections = None
        native = ShellToolset(id="shell-test", allowed_commands=[], denied_commands=[], denied_operators=[],
            default_timeout=10, max_output_chars=4096, persist_cwd=False, allow_interactive=False, tools=("shell",))
        self.database.graphs.native_toolsets = (ReadyShellToolset(native, self.database),)
        route = self.database.settings.route_for(self.database.settings.default_model)
        node = AgentNode(id="agent", label="Agent", selection=ModelSelection(model=route.alias),
                         tools=(BuiltinToolRef(name="shell"),), outcomes=("done",))
        graph = AgentGraphDefinition(id="browser-shell", name="Browser shell", entry_node_id="agent", nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done", target_node_id=None),))
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Connection(id="browser-only", owner_id="actor", kind="gitlab", name="Browser", credential="sealed",
                              policy='{"browser_only":true}'))
            db.add(Session(id="browser-session", owner_id="actor", model=route.alias,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "browser-session", NewMessage(prompt="Run command",
            request_key="browser", connections=["browser-only"], graph=GraphReference(id=graph.id, revision=1)))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "browser-session")
            session.active_turn, session.status = turn.id, "queued"
        scope = (await self.database.prepare(turn.id)).scope
        definition, _, _ = self.database.graphs.builtin_snapshot("shell")
        ctx = RunContext(deps=scope, model=TestModel(), usage=RunUsage(), run_id=scope.root_run_id,
                         tool_call_id="shell-call", metadata={})
        call = ToolCallPart("shell", {"command": "true"}, tool_call_id="shell-call")
        with self.assertRaisesRegex(PermissionError, "Browser-only"):
            await self.authority.before_tool_execute(ctx, call=call, tool_def=definition, args={"command": "true"})
        self.assertEqual(self.runner.calls, [])

    async def test_shell_activity_launches_once_and_refuses_replay(self):
        from pydantic_ai_harness.shell._toolset import ShellToolset

        from taskonaut.effects import effect_id
        from taskonaut.shell_recovery import ReadyShellToolset

        self.runner.allow_shell_setup = True
        native = ShellToolset(id="shell-atomic", allowed_commands=[], denied_commands=[], denied_operators=[],
            default_timeout=10, max_output_chars=4096, persist_cwd=False, allow_interactive=False, tools=("shell",))
        shell = ReadyShellToolset(native, self.database)
        self.database.graphs.native_toolsets = (shell,)
        route = self.database.settings.route_for(self.database.settings.default_model)
        node = AgentNode(id="agent", label="Agent", selection=ModelSelection(model=route.alias),
                         tools=(BuiltinToolRef(name="shell"),), outcomes=("done",))
        graph = AgentGraphDefinition(id="shell-seam", name="Shell seam", entry_node_id="agent", nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done", target_node_id=None),))
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="shell-session", owner_id="actor", model=route.alias, visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "shell-session", NewMessage(prompt="Run command",
            request_key="shell", graph=GraphReference(id=graph.id, revision=1)))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "shell-session")
            session.active_turn, session.status = turn.id, "queued"
        scope = (await self.database.prepare(turn.id)).scope
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, scope.session_id)
            session.workspace = json.dumps({"provider": "runner", "id": "synthetic"})
            session.workspace_scope = scope.workspace_key
        ctx = RunContext(deps=scope, model=TestModel(), usage=RunUsage(), run_id=scope.root_run_id,
                         tool_call_id="shell-call", metadata={}, workspace=Workspace(self.runner))
        tools = await shell.get_tools(ctx)
        definition = (await EffectReceipts(self.database).prepare_tools(ctx, [tools["shell"].tool_def]))[0]
        args = native.tools["shell"].function_schema.validator.validate_python({"command": "true", "mode": "background"})
        call = ToolCallPart("shell", args, tool_call_id="shell-call")
        args = await self.authority.before_tool_execute(ctx, call=call, tool_def=definition, args=args)
        # wrap_tool_execute clears the slot after the call; restore the receipt
        # for the explicit replay check so the effect receipt is the refuser.
        receipt = ctx.metadata["taskonaut_tool_invocation"]
        await EffectReceipts(self.database).reserve(scope, effect_id(ctx, call), "shell", args, shell_readiness=True)
        selected = replace(tools["shell"], tool_def=definition)
        info = SimpleNamespace(**{**self.info.__dict__, "activity_type": "agent__taskonaut__toolset__shell-atomic__call_tool"})

        async def handler(arguments):
            wire = CallToolParams(name="shell", tool_args=arguments, tool_def=definition,
                serialized_run_context=HarnessActivityContext.serialize_run_context(ctx))

            async def execute(_input):
                activity_ctx = HarnessActivityContext(deps=scope, model=TestModel(), usage=RunUsage(),
                    run_id=ctx.run_id, tool_call_id=ctx.tool_call_id, metadata=ctx.metadata, workspace=ctx.workspace)
                return unwrap_tool_call_result(await call_tool_in_activity(shell, "shell", arguments, activity_ctx, selected))

            interceptor = AuthorizedActivity(SimpleNamespace(execute_activity=execute), self.database)
            activity_input = ExecuteActivityInput(fn=execute, args=[wire, scope], executor=None, headers={})
            with patch("taskonaut.execution.activity.info", return_value=info):
                return await interceptor.execute_activity(activity_input)

        result = await self.authority.wrap_tool_execute(ctx, call=call, tool_def=definition, args=args, handler=handler)
        self.assertIn("PID: 123", result.return_value)
        self.assertEqual(self.runner.calls.count("run"), 1)
        ctx.metadata["taskonaut_tool_invocation"] = receipt
        with self.assertRaises(ToolFailed):
            await handler(args)
        self.assertEqual(self.runner.calls.count("run"), 1)

    async def test_configured_search_does_not_reveal_undeclared_connectors(self):
        from taskonaut.connection_catalog import ConnectionToolSearch, connection_search
        from taskonaut.connections import connection_tools

        capability = ConnectionToolSearch(strategy=connection_search, max_results=100, tool_description="Find tools")
        self.database.graphs.native_capabilities = (capability,)
        route = self.database.settings.route_for(self.database.settings.default_model)
        node = AgentNode(id="agent", label="Agent", selection=ModelSelection(model=route.alias),
            tools=(BuiltinToolRef(name="search_tools"), ConnectorToolRef(operation="gitlab_api_read")),
            outcomes=("done",))
        graph = AgentGraphDefinition(id="search-seam", name="Search seam", entry_node_id="agent", nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done", target_node_id=None),))
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="search-session", owner_id="actor", model=route.alias,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "search-session", NewMessage(prompt="Find tool", request_key="search",
            connections=[self.grant.id], graph=GraphReference(id=graph.id, revision=1)))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "search-session")
            session.active_turn, session.status = turn.id, "queued"
        scope = (await self.database.prepare(turn.id)).scope
        ctx = RunContext(deps=scope, model=TestModel(), usage=RunUsage(), run_id=scope.root_run_id,
                         tool_call_id="search-call", metadata={})
        source = connection_tools(self.database.security).get_toolset()
        with patch("taskonaut.runtime.current", return_value=SimpleNamespace(product_connections=self.service)):
            source = await source.for_run(ctx)
            source = await source.for_run_step(ctx)
            wrapper = capability.get_wrapper_toolset(source)
            tools = await wrapper.get_tools(ctx)
        self.assertIn("search_tools", tools)
        from taskonaut.agent_graph_runtime import NodePolicy

        node_policy = NodePolicy(self.database)
        self.assertTrue(await node_policy.permitted_tool(scope, tools["search_tools"].tool_def))
        undeclared = next(item.tool_def for name, item in tools.items() if name != "search_tools"
                          and (item.tool_def.metadata or {}).get("taskonaut_connection", {}).get("operation")
                          not in {None, "gitlab_api_read"})
        self.assertFalse(await node_policy.permitted_tool(scope, undeclared))
        search = tools["search_tools"]
        definition = tools["search_tools"].tool_def
        call = ToolCallPart("search_tools", {"queries": ["gitlab"]}, tool_call_id="search-call")
        args = await self.authority.before_tool_execute(ctx, call=call, tool_def=definition, args={"queries": ["gitlab"]})

        async def handler(arguments):
            return await wrapper.call_tool("search_tools", arguments, ctx, search)

        result = await self.authority.wrap_tool_execute(ctx, call=call, tool_def=definition, args=args, handler=handler)
        allowed = f"gitlab_{self.grant.id[:8]}_api_read"
        names = {item["name"] for item in result["discovered_tools"]}
        self.assertEqual(names, {allowed})
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == turn.id))).all()
            self.assertEqual({row.kind for row in rows}, {"tool", "output"})
            self.assertEqual(len(rows), 2)
            self.assertGreater(next(row.settled_units for row in rows if row.kind == "output"), 0)
