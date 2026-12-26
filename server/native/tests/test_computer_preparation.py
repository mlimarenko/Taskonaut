"""Durable computer preparation publishes one reference and gates fresh attachment."""

import hashlib
import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import test_gitlab_account_authority
import test_runner_capacity
from pydantic import TypeAdapter
from pydantic_ai import RunContext
from pydantic_ai.durable_exec._workspace import DurableWorkspace, WorkspaceCall, WorkspaceCallResult
from pydantic_ai.durable_exec.temporal._transports import _WorkspaceCallWire
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from pydantic_ai.workspaces import Workspace, WorkspaceRef
from sqlalchemy import select
from temporalio.exceptions import ApplicationError
from temporalio.worker import ExecuteActivityInput

from taskonaut.agent import Authority, acquire_prepared_workspace
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    GraphReference,
)
from taskonaut.agent_graph_models import AgentGraphReservation
from taskonaut.computer_startup import OnDemandRepository
from taskonaut.contracts import MAX_OUTPUT_HOLD, NativeToolInvocation, NewMessage
from taskonaut.execution import AuthorizedActivity
from taskonaut.inference_usage import InferenceUsage
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Event, Session, Turn
from taskonaut.runner_control import RunnerControl


class ComputerPreparationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_gitlab_account_authority.AccountAuthorityTests.asyncSetUp(self)
        self.database.settings.runner_capacity = [test_runner_capacity.slot(1)]
        token = self.directory / "runner-control-token"
        token.write_text("synthetic-control-token")
        self.database.settings.runner_identity_token_file = token
        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)
        from pydantic_ai_harness.file_system import FileSystemToolset

        self.tools = FileSystemToolset(id="builtin-files", allowed_patterns=[], denied_patterns=[],
            max_read_lines=200, max_read_chars=10000, max_list_results=100, max_search_results=100,
            max_find_results=100, tools=("write_file",))
        self.database.graphs.native_toolsets = (self.tools,)
        route = self.database.settings.route_for(self.database.settings.default_model)
        node = AgentNode(id="agent", label="Agent", selection=ModelSelection(model=route.alias),
            tools=(BuiltinToolRef(name="write_file"),), outcomes=("done",))
        graph = AgentGraphDefinition(id="prepare-seam", name="Prepare seam", entry_node_id="agent", nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done", target_node_id=None),))
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="prepare-session", owner_id="actor", model=route.alias,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "prepare-session", NewMessage(
            prompt="Prepare", request_key="prepare", graph=GraphReference(id=graph.id, revision=1)))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "prepare-session")
            session.active_turn, session.status = turn.id, "queued"
        root = (await self.database.prepare(turn.id)).scope
        async with self.database.sessions.begin() as db:
            policy = await self.database.graphs.authorize_authority(db, root)
            child = await self.database.graphs.narrow_authority(db, root, "child", policy)
        self.scope = replace(root, authority_id=child.id)
        self.info = SimpleNamespace(activity_type="agent__taskonaut__workspace__call", workflow_namespace="test",
            workflow_id="workflow", workflow_run_id="run", activity_id="activity", attempt=1)

    async def _invocation(self) -> NativeToolInvocation:
        ctx = RunContext(deps=self.scope, model=TestModel(), usage=RunUsage(),
                         run_id=self.scope.root_run_id, tool_call_id="prepare-call", metadata={})
        definition, _, _ = self.database.graphs.builtin_snapshot("write_file")
        validated = self.tools.tools["write_file"].function_schema.validator.validate_python(
            {"path": "file.txt", "content": "text"})
        await Authority(self.database).before_tool_execute(
            ctx, call=ToolCallPart("write_file", {"path": "file.txt", "content": "text"},
            tool_call_id="prepare-call"), tool_def=definition, args=validated)
        return NativeToolInvocation.model_validate(ctx.metadata["taskonaut_tool_invocation"])

    @staticmethod
    async def _assignment(slot, reservation_id, binding, *, mode, observe=False):
        return not observe

    async def test_preparation_publishes_once_and_replays(self):
        receipt = await self._invocation()
        acquire = AsyncMock(wraps=acquire_prepared_workspace)
        authority = Authority(self.database)
        with (patch("taskonaut.agent.acquire_prepared_workspace", acquire),
              patch.object(RunnerControl, "assignment", side_effect=self._assignment),
              patch.object(RunnerControl, "get", new=AsyncMock(return_value=SimpleNamespace()))):
            first = await authority.prepare_computer(self.scope, receipt.model_dump(mode="json"), receipt.input_id)
            second = await authority.prepare_computer(self.scope, receipt.model_dump(mode="json"), receipt.input_id)
        self.assertEqual(first, {"reference": {"provider": "runner", "id": "runner-1:storage-1"},
                                 "working_dir": "/workspace"})
        self.assertEqual(second, first)
        self.assertEqual(acquire.await_count, 1)
        async with self.database.sessions() as db:
            session = await db.get(Session, self.scope.session_id)
            prepare_rows = (await db.scalars(select(Event).where(Event.kind == "graph_computer_prepare"))).all()
            ready_rows = (await db.scalars(select(Event).where(Event.kind == "graph_computer_ready"))).all()
        self.assertEqual(json.loads(session.workspace), {"provider": "runner", "id": "runner-1:storage-1"})
        self.assertEqual(len(prepare_rows), 1)
        self.assertEqual(len(ready_rows), 1)

    async def test_ensure_refuses_acquiring_without_preparation(self):
        receipt = await self._invocation()
        acquire = AsyncMock(return_value=({"provider": "runner", "id": "synthetic"}, "/workspace"))
        wire = _WorkspaceCallWire(call=WorkspaceCall(method="ensure"), ref=None,
            serialized_run_context={"run_id": self.scope.root_run_id, "metadata": {}})

        async def execute(_input):
            raise AssertionError("An unprepared workspace reached the runner.")

        interceptor = AuthorizedActivity(SimpleNamespace(execute_activity=execute), self.database)
        activity_input = ExecuteActivityInput(fn=execute, args=[wire, self.scope], executor=None, headers={})
        with patch("taskonaut.execution.activity.info", return_value=self.info), \
                patch("taskonaut.agent.acquire_prepared_workspace", acquire), \
                self.assertRaises(ApplicationError):
            await interceptor.execute_activity(activity_input)
        self.assertEqual(acquire.await_count, 0)
        self.assertTrue(receipt.operation == "write_file")

    async def _prepared_startup(self, result: WorkspaceCallResult) -> tuple[object, list]:
        receipt = await self._invocation()
        with (patch.object(RunnerControl, "assignment", side_effect=self._assignment),
              patch.object(RunnerControl, "get", new=AsyncMock(return_value=SimpleNamespace()))):
            await Authority(self.database).prepare_computer(
                self.scope, receipt.model_dump(mode="json"), receipt.input_id,
            )
        wire = _WorkspaceCallWire(call=WorkspaceCall(method="ensure"), ref=None,
            serialized_run_context={"run_id": self.scope.root_run_id, "metadata": {}})
        seen = []

        async def execute(activity_input):
            seen.append(activity_input.args[0])
            return result

        interceptor = AuthorizedActivity(SimpleNamespace(execute_activity=execute), self.database)
        activity_input = ExecuteActivityInput(fn=execute, args=[wire, self.scope], executor=None, headers={})
        return interceptor, activity_input, seen

    async def test_fresh_startup_attaches_the_prepared_reference(self):
        prepared = WorkspaceRef(provider="runner", id="runner-1:storage-1")
        interceptor, activity_input, seen = await self._prepared_startup(
            WorkspaceCallResult(text="/workspace", ref=prepared),
        )
        with patch("taskonaut.execution.activity.info", return_value=self.info):
            result = await interceptor.execute_activity(activity_input)
        self.assertEqual(result.ref, prepared)
        self.assertEqual(seen[0].ref, prepared)

    async def test_fresh_startup_refuses_an_oversized_result(self):
        prepared = WorkspaceRef(provider="runner", id="runner-1:storage-1")
        interceptor, activity_input, _ = await self._prepared_startup(
            WorkspaceCallResult(text="x" * (MAX_OUTPUT_HOLD + 1), ref=prepared),
        )
        with patch("taskonaut.execution.activity.info", return_value=self.info), \
                self.assertRaises(PermissionError):
            await interceptor.execute_activity(activity_input)

    async def test_fresh_startup_refuses_a_different_reference(self):
        interceptor, activity_input, _ = await self._prepared_startup(
            WorkspaceCallResult(text="/workspace", ref=WorkspaceRef(provider="runner", id="other")),
        )
        with patch("taskonaut.execution.activity.info", return_value=self.info), \
                self.assertRaises(PermissionError):
            await interceptor.execute_activity(activity_input)

    async def test_retained_workspace_allows_workspace_work_without_a_tool_receipt(self):
        reference = WorkspaceRef(provider="runner", id="synthetic")
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, self.scope.session_id)
            session.workspace = TypeAdapter(WorkspaceRef).dump_json(reference).decode()
            session.workspace_scope = self.scope.workspace_key
        wire = _WorkspaceCallWire(call=WorkspaceCall(method="stat"), ref=reference,
            serialized_run_context={"run_id": self.scope.root_run_id, "metadata": {}})
        executed = []

        async def execute(value):
            executed.append(value)

        interceptor = AuthorizedActivity(SimpleNamespace(execute_activity=execute), self.database)
        activity_input = ExecuteActivityInput(fn=execute, args=[wire, self.scope], executor=None, headers={})
        with patch("taskonaut.execution.activity.info", return_value=self.info):
            await interceptor.execute_activity(activity_input)
        self.assertEqual(len(executed), 1)

    async def test_non_computer_tools_never_prepare(self):
        prepare = AsyncMock()
        # The early return precedes every wrapper attribute, so only the seam matters.
        repository = object.__new__(OnDemandRepository)
        repository.prepare = prepare
        ctx = RunContext(deps=self.scope, model=TestModel(), usage=RunUsage(),
                         run_id=self.scope.root_run_id, tool_call_id="call", metadata={})
        args = {"path": "file.txt"}
        result = await repository.before_tool_execute(
            ctx, call=ToolCallPart("search_tools", {}), tool_def=SimpleNamespace(name="search_tools"), args=args)
        self.assertIs(result, args)
        self.assertEqual(prepare.await_count, 0)

    async def _receipt_ensure_startup(self, *, prepared: bool):
        """The root ensure of a file tool carries its enclosing call's receipt."""
        receipt = await self._invocation()
        reference = WorkspaceRef(provider="runner", id="runner-1:storage-1")
        if prepared:
            with (patch.object(RunnerControl, "assignment", side_effect=self._assignment),
                  patch.object(RunnerControl, "get", new=AsyncMock(return_value=SimpleNamespace()))):
                await Authority(self.database).prepare_computer(
                    self.scope, receipt.model_dump(mode="json"), receipt.input_id,
                )
        wire = _WorkspaceCallWire(call=WorkspaceCall(method="ensure"), ref=None,
            serialized_run_context={
                "run_id": self.scope.root_run_id,
                "tool_call_id": receipt.call_id,
                "metadata": {
                    "taskonaut_input_id": receipt.input_id,
                    "taskonaut_tool_invocations": {receipt.call_id: receipt.model_dump(mode="json")},
                },
            })
        seen = []

        async def execute(activity_input):
            seen.append(activity_input.args[0].ref)
            return WorkspaceCallResult(text="/workspace", ref=reference)

        interceptor = AuthorizedActivity(SimpleNamespace(execute_activity=execute), self.database)
        activity_input = ExecuteActivityInput(fn=execute, args=[wire, self.scope], executor=None, headers={})
        return interceptor, activity_input, seen

    async def test_root_ensure_with_a_tool_receipt_attaches_the_prepared_reference(self):
        reference = WorkspaceRef(provider="runner", id="runner-1:storage-1")
        interceptor, activity_input, seen = await self._receipt_ensure_startup(prepared=True)
        with patch("taskonaut.execution.activity.info", return_value=self.info):
            result = await interceptor.execute_activity(activity_input)
        self.assertEqual(result.ref, reference)
        self.assertEqual(seen, [reference])

    async def test_root_ensure_with_a_tool_receipt_refuses_without_preparation(self):
        interceptor, activity_input, seen = await self._receipt_ensure_startup(prepared=False)
        with patch("taskonaut.execution.activity.info", return_value=self.info), \
                self.assertRaises(ApplicationError) as caught:
            await interceptor.execute_activity(activity_input)
        self.assertEqual(caught.exception.type, "TaskonautPermissionDenied")
        self.assertEqual(seen, [])

    async def test_first_shell_durable_ensure_reattaches_confirmed_preparation(self):
        from pydantic_ai_harness.shell._toolset import ShellToolset

        from taskonaut.runner_workspace import RunnerSandbox
        from taskonaut.shell_recovery import ReadyShellToolset

        native = ShellToolset(id="shell-preparation", allowed_commands=[], denied_commands=[], denied_operators=[],
                              default_timeout=10, max_output_chars=4096, persist_cwd=False,
                              allow_interactive=False, tools=("shell",))
        self.database.graphs.native_toolsets = (ReadyShellToolset(native, self.database),)
        route = self.database.settings.route_for(self.database.settings.default_model)
        node = AgentNode(id="agent", label="Agent", selection=ModelSelection(model=route.alias),
                         tools=(BuiltinToolRef(name="shell"),), outcomes=("done",))
        graph = AgentGraphDefinition(id="shell-prepare", name="Shell prepare", entry_node_id="agent", nodes=(node,),
                                     edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done",
                                                      target_node_id=None),))
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="shell-prepare-session", owner_id="actor", model=route.alias,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "shell-prepare-session", NewMessage(
            prompt="Prepare shell", request_key="shell-prepare", graph=GraphReference(id=graph.id, revision=1)))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "shell-prepare-session")
            session.active_turn, session.status = turn.id, "queued"
        root = (await self.database.prepare(turn.id)).scope
        async with self.database.sessions.begin() as db:
            policy = await self.database.graphs.authorize_authority(db, root)
            child = await self.database.graphs.narrow_authority(db, root, "shell-child", policy)
        scope = replace(root, authority_id=child.id)
        ctx = RunContext(deps=scope, model=TestModel(), usage=RunUsage(), run_id=scope.root_run_id,
                         tool_call_id="shell-call", metadata={},
                         root_capability=RunnerSandbox(self.database.settings, self.database))
        definition, _, _ = self.database.graphs.builtin_snapshot("shell")
        args = native.tools["shell"].function_schema.validator.validate_python({"command": "true"})
        await Authority(self.database).before_tool_execute(
            ctx, call=ToolCallPart("shell", args, tool_call_id="shell-call"), tool_def=definition, args=args)
        receipt = NativeToolInvocation.model_validate(ctx.metadata["taskonaut_tool_invocation"])
        other_ctx = RunContext(deps=scope, model=TestModel(), usage=RunUsage(), run_id=scope.root_run_id,
                               tool_call_id="other-shell-call", metadata={})
        await Authority(self.database).before_tool_execute(
            other_ctx, call=ToolCallPart("shell", args, tool_call_id="other-shell-call"),
            tool_def=definition, args=args)
        other = NativeToolInvocation.model_validate(other_ctx.metadata["taskonaut_tool_invocation"])
        acquire = AsyncMock(wraps=acquire_prepared_workspace)
        reference = None
        seen = []

        async def execute(value):
            seen.append(value.args[0])
            return WorkspaceCallResult(text="/workspace", ref=reference)

        interceptor = AuthorizedActivity(SimpleNamespace(execute_activity=execute), self.database)
        requests = []

        async def dispatch(params, invocation=receipt):
            requests.append((params.call.method, params.ref))
            wire = _WorkspaceCallWire(call=params.call, ref=params.ref, serialized_run_context={
                "run_id": scope.root_run_id, "tool_call_id": invocation.call_id,
                "metadata": {"taskonaut_input_id": invocation.input_id,
                             "taskonaut_tool_invocations": {invocation.call_id: invocation.model_dump(mode="json")}},
            })
            activity_input = ExecuteActivityInput(fn=execute, args=[wire, scope], executor=None, headers={})
            return await interceptor.execute_activity(activity_input)

        ensure = SimpleNamespace(call=WorkspaceCall(method="ensure"), ref=None)
        with (patch("taskonaut.execution.activity.info", return_value=self.info),
              patch("taskonaut.agent.acquire_prepared_workspace", acquire)):
            with self.assertRaises(ApplicationError) as missing:
                await dispatch(ensure, other)
            self.assertEqual(missing.exception.type, "TaskonautPermissionDenied")
            acquire.assert_not_awaited()
            self.assertEqual(seen, [])
        with (patch("taskonaut.agent.acquire_prepared_workspace", acquire),
              patch.object(RunnerControl, "assignment", side_effect=self._assignment),
              patch.object(RunnerControl, "get", new=AsyncMock(return_value=SimpleNamespace()))):
            prepared = await Authority(self.database).prepare_computer(
                scope, receipt.model_dump(mode="json"), receipt.input_id)
        reference = TypeAdapter(WorkspaceRef).validate_python(prepared["reference"])
        with patch("taskonaut.execution.activity.info", return_value=self.info):
            with self.assertRaises(ApplicationError) as foreign:
                await dispatch(ensure, other)
            self.assertEqual(foreign.exception.type, "TaskonautPermissionDenied")
        self.assertEqual(acquire.await_count, 1)
        self.assertEqual(seen, [])
        requests.clear()
        for call, ref, raw in (
            (WorkspaceCall(method="ensure"), WorkspaceRef(provider="runner", id="foreign"), receipt.model_dump(mode="json")),
            (WorkspaceCall(method="run", command="true"), None, receipt.model_dump(mode="json")),
            (WorkspaceCall(method="stat", path="/workspace/file"), None, receipt.model_dump(mode="json")),
            (WorkspaceCall(method="ensure"), None, {**receipt.model_dump(mode="json"), "fingerprint": "0" * 64}),
        ):
            wire = _WorkspaceCallWire(call=call, ref=ref, serialized_run_context={
                "run_id": scope.root_run_id, "tool_call_id": receipt.call_id,
                "metadata": {"taskonaut_input_id": receipt.input_id,
                             "taskonaut_tool_invocations": {receipt.call_id: raw}},
            })
            activity_input = ExecuteActivityInput(fn=execute, args=[wire, scope], executor=None, headers={})
            with patch("taskonaut.execution.activity.info", return_value=self.info), self.assertRaises(ApplicationError):
                await interceptor.execute_activity(activity_input)
        self.assertEqual(seen, [])

        durability = SimpleNamespace(_call_workspace=dispatch, _replay_stable_token=AsyncMock(return_value="ensure"))
        workspace = DurableWorkspace(Workspace(SimpleNamespace(ref=None)), durability=durability, ctx=ctx)
        with patch("taskonaut.execution.activity.info", return_value=self.info):
            await workspace._ensure()
        self.assertEqual(workspace.ref, reference)
        self.assertEqual(requests, [("ensure", None)])
        self.assertEqual(seen, [])
        self.assertEqual(acquire.await_count, 1)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "cancelled"
        with patch("taskonaut.execution.activity.info", return_value=self.info):
            with self.assertRaises(ApplicationError) as revoked:
                await dispatch(ensure)
            self.assertEqual(revoked.exception.type, "TaskonautPermissionDenied")
        self.assertEqual(acquire.await_count, 1)
        self.assertEqual(seen, [])
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "running"
        async with self.database.sessions.begin() as db:
            row = await db.scalar(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == scope.graph.run_id,
                AgentGraphReservation.kind == "output",
                AgentGraphReservation.identity == hashlib.sha256(
                    (receipt.reservation_identity + ":output").encode()).hexdigest(),
            ))
            row.settled_units = 0
        with patch("taskonaut.execution.activity.info", return_value=self.info), self.assertRaises(ApplicationError):
            await dispatch(SimpleNamespace(call=WorkspaceCall(method="ensure"), ref=None))
        self.assertEqual(seen, [])


if __name__ == "__main__":
    unittest.main()
