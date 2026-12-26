"""Workflow-side file tools are bound to their retained invocation arguments."""

import json
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

import test_gitlab_account_authority
import test_graph_capability_admission
from pydantic_ai import RunContext
from pydantic_ai.durable_exec._workspace import (
    DurableWorkspace,
    WorkspaceCall,
    WorkspaceCallError,
    WorkspaceCallParams,
    WorkspaceCallResult,
)
from pydantic_ai.durable_exec.temporal._transports import _WorkspaceCallTransport, _WorkspaceCallWire
from pydantic_ai.messages import ToolCallPart
from pydantic_ai.models.test import TestModel
from pydantic_ai.usage import RunUsage
from pydantic_ai.workspaces import FileEntry, WorkspaceRef
from pydantic_ai_harness.file_system import FileSystemToolset
from sqlalchemy import select
from temporalio.exceptions import ApplicationError
from temporalio.worker import ExecuteActivityInput

from taskonaut.agent import Authority, HarnessActivityContext
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    BuiltinToolRef,
    GraphReference,
)
from taskonaut.agent_graph_models import AgentGraphReservation
from taskonaut.contracts import MAX_OUTPUT_HOLD, NativeToolInvocation, NewMessage
from taskonaut.execution import AuthorizedActivity
from taskonaut.inference_usage import InferenceUsage
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Event, Session, Turn
from taskonaut.workspace_operations import WorkspaceOperations


class SyntheticStore:
    """The external runner's file store; it records every request it serves."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []

    def read(self, path: str) -> bytes:
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]

    def write(self, path: str, data: bytes) -> None:
        self.files[path] = data


class PermitBackend:
    """Workflow-side backend: every call is journaled through the native interceptor."""

    def __init__(self, ctx, store: SyntheticStore, database, info):
        self.ctx, self.store, self.database, self.info = ctx, store, database, info
        self.ref = WorkspaceRef(provider="runner", id="synthetic")
        self.workspace_calls: list[WorkspaceCall] = []

    async def working_dir(self) -> str:
        return "/workspace"

    async def resolve(self, path: str, base: str | None = None) -> str:
        import posixpath

        return posixpath.normpath(posixpath.join(base or "/workspace", path))

    async def _dispatch(self, call: WorkspaceCall) -> WorkspaceCallResult:
        return await self.dispatch(WorkspaceCallParams(run_context=self.ctx, ref=self.ref, call=call))

    async def dispatch(self, params: WorkspaceCallParams) -> WorkspaceCallResult:
        call = params.call
        self.workspace_calls.append(call)
        # Serialize through the pinned SDK transport: this is the production path
        # that decides whether the tool run context's receipt reaches the wire.
        transport = _WorkspaceCallTransport(SimpleNamespace(run_context_type=HarnessActivityContext))
        wire, _ = transport.dump(params)
        # Each durable workspace unit gets its own activity identity; retries reuse it.
        info = SimpleNamespace(**{**self.info.__dict__, "activity_id": f"activity-{len(self.workspace_calls)}"})

        async def execute(_input):
            return await call.execute(_Gateway(self.store))

        activity_input = ExecuteActivityInput(fn=execute, args=[wire, params.run_context.deps], executor=None, headers={})
        interceptor = AuthorizedActivity(SimpleNamespace(execute_activity=execute), self.database)
        with patch("taskonaut.execution.activity.info", return_value=info):
            return await interceptor.execute_activity(activity_input)

    async def realpath(self, path: str) -> str:
        result = await self._dispatch(WorkspaceCall(method="realpath", path=path))
        return result.text

    async def stat(self, path: str) -> FileEntry:
        result = await self._dispatch(WorkspaceCall(method="stat", path=path))
        entry = result.entries[0]
        return FileEntry(name=path.rsplit("/", 1)[-1], path=path, is_dir=entry.is_dir, size=entry.size)

    async def read_bytes(self, path: str) -> bytes:
        return (await self._dispatch(WorkspaceCall(method="read_bytes", path=path))).data

    async def write_bytes(self, path: str, data: bytes) -> None:
        await self._dispatch(WorkspaceCall(method="write_bytes", path=path, data=data))

    async def exists(self, path: str) -> bool:
        return (await self._dispatch(WorkspaceCall(method="realpath", path=path))).text == path

    async def list_dir(self, path: str):
        raise AssertionError("Unexpected workflow listing")

    async def make_dir(self, path: str) -> None:
        raise AssertionError("Unexpected workflow mutation")

    async def remove(self, path: str) -> None:
        raise AssertionError("Unexpected workflow mutation")

    async def run(self, *args, **kwargs):
        raise AssertionError("Unexpected workflow command")


class _Gateway:
    """Executes one journaled call against the external store."""

    ref = WorkspaceRef(provider="runner", id="synthetic")

    def __init__(self, store: SyntheticStore):
        self.store = store

    async def working_dir(self) -> str:
        return "/workspace"

    async def realpath(self, path: str) -> str:
        return path

    async def stat(self, path: str) -> FileEntry:
        if path == "/workspace":
            return FileEntry(name="workspace", path=path, is_dir=True, size=0)
        if path not in self.store.files:
            raise FileNotFoundError(path)
        return FileEntry(name=path.rsplit("/", 1)[-1], path=path, is_dir=False, size=len(self.store.files[path]))

    async def read_bytes(self, path: str) -> bytes:
        return self.store.read(path)

    async def write_bytes(self, path: str, data: bytes) -> None:
        self.store.write(path, data)


class _RecordingDurability:
    """The pinned SDK durability seam: one journaled call per workspace operation."""

    in_durable_context = True
    engine_name = "test"
    durable_unit_plural = "activities"
    durable_unit_noun = "activity"
    run_context_type = HarnessActivityContext

    def __init__(self, dispatch):
        self._dispatch = dispatch

    async def _call_workspace(self, params: WorkspaceCallParams) -> WorkspaceCallResult:
        return await self._dispatch(params)


class WorkflowFilePermitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_gitlab_account_authority.AccountAuthorityTests.asyncSetUp(self)
        test_graph_capability_admission.configure_shell_admission(self.database.settings)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)
        self.tools = FileSystemToolset(id="builtin-files", allowed_patterns=[], denied_patterns=[],
            max_read_lines=200, max_read_chars=10000, max_list_results=100, max_search_results=100,
            max_find_results=100, tools=("write_file", "edit_file"))
        self.database.graphs.native_toolsets = (self.tools,)
        route = self.database.settings.route_for(self.database.settings.default_model)
        node = AgentNode(id="agent", label="Agent", selection=ModelSelection(model=route.alias),
            tools=(BuiltinToolRef(name="write_file"), BuiltinToolRef(name="edit_file")), outcomes=("done",))
        graph = AgentGraphDefinition(id="file-seam", name="File seam", entry_node_id="agent", nodes=(node,),
            edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done", target_node_id=None),))
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        async with self.database.sessions.begin() as db:
            db.add(Session(id="file-session", owner_id="actor", model=route.alias,
                           visibility="private", surface="web"))
        turn = await self.database.submit(self.user, "file-session", NewMessage(
            prompt="Write file", request_key="file", graph=GraphReference(id=graph.id, revision=1)))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            session = await db.get(Session, "file-session")
            session.active_turn, session.status = turn.id, "queued"
        self.root_scope = (await self.database.prepare(turn.id)).scope
        self.turn_id = turn.id
        self.store = SyntheticStore()
        self.info = SimpleNamespace(activity_type="agent__taskonaut__workspace__call", workflow_namespace="test",
            workflow_id="workflow", workflow_run_id="run", activity_id="activity", attempt=1)

    async def _prepare(self, operation: str, arguments: dict) -> tuple[RunContext, NativeToolInvocation]:
        async with self.database.sessions.begin() as db:
            policy = await self.database.graphs.authorize_authority(db, self.root_scope)
            child = await self.database.graphs.narrow_authority(db, self.root_scope, "child", policy)
        scope = replace(self.root_scope, authority_id=child.id)
        ctx = RunContext(deps=scope, model=TestModel(), usage=RunUsage(),
                         run_id=scope.root_run_id, tool_call_id="file-call", metadata={})
        backend = PermitBackend(ctx, self.store, self.database, self.info)
        ctx.workspace = backend
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, scope.session_id)
            session.workspace = json.dumps({"provider": "runner", "id": "synthetic"})
            session.workspace_scope = scope.workspace_key
        definition, _, _ = self.database.graphs.builtin_snapshot(operation)
        validated = self.tools.tools[operation].function_schema.validator.validate_python(arguments)
        call = ToolCallPart(operation, arguments, tool_call_id="file-call")
        await Authority(self.database).before_tool_execute(ctx, call=call, tool_def=definition, args=validated)
        receipt = NativeToolInvocation.model_validate(ctx.metadata["taskonaut_tool_invocation"])
        self.assertEqual(receipt.operation, operation)
        return ctx, receipt

    async def test_write_file_reaches_runner_once_with_retained_bytes(self):
        ctx, receipt = await self._prepare("write_file", {"path": "file.txt", "content": "text"})
        backend = ctx.workspace
        scope = await self.tools._scope(backend)
        message = await self.tools._write_file(scope, None, "file.txt", "text")
        self.assertIn("Wrote 4 chars", message)
        self.assertEqual(self.store.files, {"/workspace/file.txt": b"text"})
        writes = [call for call in backend.workspace_calls if call.method == "write_bytes"]
        self.assertEqual(writes, [WorkspaceCall(method="write_bytes", path="/workspace/file.txt", data=b"text")])
        async with self.database.sessions() as db:
            rows = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.turn_id == self.turn_id))).all()
        self.assertEqual(sorted(row.kind for row in rows), ["output", "tool"])

        # The same genuine receipt must not authorize a different path or payload,
        # including the retained file's own parent directory.
        for forged in (WorkspaceCall(method="write_bytes", path="/workspace/other.txt", data=b"text"),
                       WorkspaceCall(method="write_bytes", path="/workspace", data=b"text"),
                       WorkspaceCall(method="write_bytes", path="/workspace/file.txt", data=b"forged"),
                       WorkspaceCall(method="read_bytes", path="/workspace/file.txt"),
                       WorkspaceCall(method="run", command=["/bin/true"])):
            async def execute(_input):
                raise AssertionError("A forged workflow call reached the runner.")

            wire = _WorkspaceCallWire(call=forged, ref=backend.ref,
                serialized_run_context=HarnessActivityContext.serialize_run_context(ctx))
            activity_input = ExecuteActivityInput(fn=execute, args=[wire, ctx.deps], executor=None, headers={})
            interceptor = AuthorizedActivity(SimpleNamespace(execute_activity=execute), self.database)
            with patch("taskonaut.execution.activity.info", return_value=self.info), \
                    self.assertRaises(ApplicationError):
                await interceptor.execute_activity(activity_input)
        self.assertEqual(self.store.files, {"/workspace/file.txt": b"text"})
        self.assertEqual(receipt.output_hold, MAX_OUTPUT_HOLD)

    async def test_completed_call_replays_and_uncertain_claim_refuses(self):
        ctx, _ = await self._prepare("write_file", {"path": "file.txt", "content": "text"})
        backend = ctx.workspace
        operations = WorkspaceOperations(self.database)
        invocation = NativeToolInvocation.model_validate(ctx.metadata["taskonaut_tool_invocation"])
        target_stat = WorkspaceCall(method="stat", path="/workspace/file.txt")
        missing = WorkspaceCallError(type="FileNotFoundError", message="missing")
        permit = await operations.authorize_workflow_file_call(
            ctx.deps, invocation, backend.ref, target_stat, activity_key="wf:stat-target")
        await operations.observe_workflow_file_result(ctx.deps, permit, WorkspaceCallResult(error=missing))
        replay = await operations.authorize_workflow_file_call(
            ctx.deps, invocation, backend.ref, target_stat, activity_key="wf:stat-target")
        self.assertEqual(replay.result.error.type, "FileNotFoundError")
        with self.assertRaises(PermissionError):
            await operations.authorize_workflow_file_call(
                ctx.deps, invocation, backend.ref,
                WorkspaceCall(method="read_bytes", path="/workspace/file.txt"), activity_key="wf:stat-target")
        parent = await operations.authorize_workflow_file_call(
            ctx.deps, invocation, backend.ref, WorkspaceCall(method="stat", path="/workspace"),
            activity_key="wf:stat-parent")
        await operations.observe_workflow_file_result(ctx.deps, parent, WorkspaceCallResult(entries=[
            FileEntry(name="workspace", path="/workspace", is_dir=True, size=0)]))
        write = WorkspaceCall(method="write_bytes", path="/workspace/file.txt", data=b"text")
        claim = await operations.authorize_workflow_file_call(
            ctx.deps, invocation, backend.ref, write, activity_key="wf:write")
        self.assertIsNone(claim.result)
        # An unobserved claim is an uncertain write: never a fresh one.
        with self.assertRaises(PermissionError):
            await operations.authorize_workflow_file_call(
                ctx.deps, invocation, backend.ref, write, activity_key="wf:write")
        with self.assertRaises(PermissionError):
            await operations.authorize_workflow_file_call(
                ctx.deps, invocation, backend.ref,
                WorkspaceCall(method="write_bytes", path="/workspace/other.txt", data=b"text"),
                activity_key="wf:other")
        async with self.database.sessions() as db:
            row = await db.scalar(select(Event).where(Event.kind == "graph_file_call"))
        state = json.loads(self.database.security.unseal(row.content))
        self.assertEqual(state["mutation"], claim.key)

    async def test_edit_file_writes_only_the_retained_replacement(self):
        from pydantic_ai_harness.file_system._content import normalize_replacements

        self.store.files["/workspace/note.txt"] = b"hello world"
        ctx, _ = await self._prepare("edit_file",
            {"path": "note.txt", "old_text": "world", "new_text": "there"})
        backend = ctx.workspace
        scope = await self.tools._scope(backend)
        message = await self.tools._edit_file(scope, None, "note.txt", normalize_replacements("world", "there", None))
        self.assertIn("Edited note.txt", message)
        self.assertEqual(self.store.files, {"/workspace/note.txt": b"hello there"})
        writes = [call for call in backend.workspace_calls if call.method == "write_bytes"]
        self.assertEqual(writes, [WorkspaceCall(method="write_bytes", path="/workspace/note.txt", data=b"hello there")])


    async def test_real_durable_workspace_carries_the_tool_receipt(self):
        async with self.database.sessions.begin() as db:
            policy = await self.database.graphs.authorize_authority(db, self.root_scope)
            child = await self.database.graphs.narrow_authority(db, self.root_scope, "child", policy)
        scope = replace(self.root_scope, authority_id=child.id)
        ctx = RunContext(deps=scope, model=TestModel(), usage=RunUsage(),
                         run_id=scope.root_run_id, tool_call_id="file-call", metadata={})
        # The pre-run context the SDK stores on the workspace has no receipt; only
        # the ambient tool context does. The pinned transport must serialize the latter.
        pre_run = RunContext(deps=scope, model=TestModel(), usage=RunUsage(),
                             run_id=scope.root_run_id, metadata={})
        backend = PermitBackend(ctx, self.store, self.database, self.info)
        workspace = DurableWorkspace(
            backend, durability=_RecordingDurability(backend.dispatch), ctx=pre_run,
        )
        ctx.workspace = workspace
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, scope.session_id)
            session.workspace = json.dumps({"provider": "runner", "id": "synthetic"})
            session.workspace_scope = scope.workspace_key
        definition, _, _ = self.database.graphs.builtin_snapshot("write_file")
        arguments = {"path": "file.txt", "content": "text"}
        validated = self.tools.tools["write_file"].function_schema.validator.validate_python(arguments)
        call = ToolCallPart("write_file", arguments, tool_call_id="file-call")
        authority = Authority(self.database)

        async def handler(args):
            args = await authority.before_tool_execute(ctx, call=call, tool_def=definition, args=args)
            tool_scope = await self.tools._scope(workspace)
            return await self.tools._write_file(tool_scope, None, args["path"], args["content"])

        message = await authority.wrap_tool_execute(
            ctx, call=call, tool_def=definition, args=validated, handler=handler,
        )
        self.assertIn("Wrote 4 chars", message)
        self.assertEqual(self.store.files, {"/workspace/file.txt": b"text"})
        writes = [item for item in backend.workspace_calls if item.method == "write_bytes"]
        self.assertEqual(writes, [WorkspaceCall(method="write_bytes", path="/workspace/file.txt", data=b"text")])
        # The ensure call also passed through the real transport without a receipt.
        ensure = [item for item in backend.workspace_calls if item.method == "ensure"]
        self.assertEqual(len(ensure), 1)


if __name__ == "__main__":
    unittest.main()
