import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic import TypeAdapter
from pydantic_ai import Conversation, ConversationTypeAdapter
from pydantic_ai.workspaces import WorkspaceRef, WorkspaceUnavailableError
from sqlalchemy import select
from temporalio.exceptions import ApplicationError

from taskonaut.answer_settlement import AnswerSettlement, ProviderSnapshots
from taskonaut.contracts import Grant, PreparedTurn, RunScope
from taskonaut.database import Database
from taskonaut.maintenance_workspace import capture_available
from taskonaut.models import Base, Connection, Message, Session, Turn, User
from taskonaut.product_continuation_workspace import ProductWorkspaceCompatibility
from taskonaut.runner_contracts import RunnerBinding, RunnerScope
from taskonaut.runner_control import RunnerControl
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.workspace_recovery import (
    WorkspaceCheckpoint,
    checkpoint,
    live_sandbox,
    prepare_workspace,
    require_settled,
)


class RunnerLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_refused_credentials_do_not_acquire_computer_or_read_checkout(self):
        from pydantic_ai.messages import ToolCallPart
        from pydantic_ai.tools import ToolDefinition
        from pydantic_ai_harness import RepoContext

        from taskonaut.computer_startup import OnDemandRepository

        for in_workflow in (False, True):
            with self.subTest(in_workflow=in_workflow):
                publish = AsyncMock()
                workspace = SimpleNamespace(working_dir=AsyncMock(side_effect=AssertionError("computer I/O")))
                context = SimpleNamespace(workspace=workspace)
                owner = OnDemandRepository(RepoContext(), publish, deferred=True)
                args = {"request": {"command": "untrusted README command"}}
                with (
                    patch("taskonaut.computer_startup.workflow.in_workflow", return_value=in_workflow),
                ):
                    result = await owner.before_tool_execute(
                        context, call=ToolCallPart("credentials_run", args, tool_call_id="refused"),
                        tool_def=ToolDefinition(name="credentials_run"), args=args,
                    )
                self.assertIs(result, args)
                workspace.working_dir.assert_not_awaited()
                publish.assert_not_awaited()

    async def test_retained_turn_prepares_and_answers_without_computer_io(self):
        from pydantic_ai import Agent
        from pydantic_ai.models.test import TestModel

        from taskonaut.agent import make_durability
        from taskonaut.computer_startup import on_demand_coder
        from taskonaut.runner_workspace import RunnerSandbox

        prepared, session, turn, database = self.fixture()
        prepared.workspace = {"provider": "docker", "id": "historical"}
        session.workspace = json.dumps(prepared.workspace)
        db = SimpleNamespace(get=AsyncMock(return_value=None), scalar=AsyncMock(return_value=None))

        @asynccontextmanager
        async def begin():
            yield db

        class Sessions:
            def __call__(self):
                return begin()
            def begin(self):
                return begin()

        database.sessions = Sessions()
        settings = Settings(_env_file=None)
        runtime = SimpleNamespace(database=database, settings=settings, product_identity=None)
        owner = ProductWorkspaceCompatibility(runtime)
        model = TestModel(call_tools=[], custom_output_text="answer")
        publish = AsyncMock(side_effect=AssertionError("workspace rebind"))
        agent = Agent(model, name="taskonaut", deps_type=RunScope, capabilities=[
            RunnerSandbox(settings), on_demand_coder(publish, database),
            make_durability(settings, {"test": model}, computer=True),
        ])
        with patch("taskonaut.runner_control.RunnerControl.get", new=AsyncMock(side_effect=AssertionError("I/O"))) as get, \
             patch("taskonaut.workspace_recovery.locked_scope", new=AsyncMock(return_value=(session, turn))), \
             patch("taskonaut.workspace_recovery.require_settled", new=AsyncMock()), \
             patch.object(owner.restorer, "prepare", new=AsyncMock(side_effect=AssertionError("restore"))) as restore:
            result = await owner.prepare(prepared, recover_workspace=True)
            response = await agent.run("question", deps=result.scope, workspace=WorkspaceRef(**result.workspace))
            self.assertEqual(response.output, "answer")
            self.assertEqual(response.workspace.ref, WorkspaceRef(**result.workspace))
            self.assertEqual(result.workspace, {"provider": "docker", "id": "historical"})
            self.assertEqual(session.workspace_scope, prepared.scope.workspace_key)
            with self.assertRaises(WorkspaceUnavailableError):
                await agent.run("use the computer", deps=result.scope, workspace=WorkspaceRef(**result.workspace),
                                model=TestModel(call_tools=["shell"]))
            get.assert_not_awaited()
            publish.assert_not_awaited()
            restore.assert_not_awaited()

    def fixture(self):
        scope = RunScope(session_id="session", turn_id="turn", actor_id="actor", model="model")
        reference = {"provider": "runner", "id": "runner:storage"}
        prepared = PreparedTurn(scope=scope, prompt="", workspace=reference)
        turn = SimpleNamespace(preparation=TypeAdapter(PreparedTurn).dump_json(prepared))
        session = SimpleNamespace(id="session", workspace=json.dumps(reference), workspace_scope=scope.workspace_key,
                                  revision=1, snapshot=None)
        db = SimpleNamespace(get=AsyncMock(return_value=turn))

        @asynccontextmanager
        async def begin():
            yield db

        class Sessions:
            def __call__(self):
                return begin()
            def begin(self):
                return begin()

        database = SimpleNamespace(sessions=Sessions(), settings=SimpleNamespace(),
                                   security=SimpleNamespace(unseal=lambda data: data), authorize_scope=AsyncMock())
        return prepared, session, turn, database

    def test_unassigned(self):
        self.assertEqual(Settings(_env_file=None).runner_bindings, [])

    def test_checkpoint_round_trip(self):
        original = WorkspaceCheckpoint(
            session_id="session", workspace={"provider": "modal", "id": "retained"},
            scope="scope", turn_id="turn", result_fingerprint="result",
            conversation_digest="digest", image_id="image",
        ).model_dump_json()
        self.assertEqual(checkpoint(original).model_dump_json(), original)

    async def test_retained_guards(self):
        for provider in ("modal", "lambda", "docker"):
            reference = {"provider": provider, "id": "retained"}
            with self.assertRaisesRegex(RuntimeError, "read-only"):
                await ProviderSnapshots(None).capture(WorkspaceRef(**reference), require_live=True)
            with self.assertRaisesRegex(RuntimeError, "read-only"):
                await capture_available(None, reference)
            with self.assertRaisesRegex(RuntimeError, "read-only"):
                await live_sandbox(reference)

    async def test_retained_settlement_preserves_reference_and_rejects_changed_scope(self):
        prepared, session, turn, database = self.fixture()
        prepared.workspace = {"provider": "modal", "id": "historical"}
        turn.status = "saving"
        turn.preparation = TypeAdapter(PreparedTurn).dump_json(prepared)
        session.workspace = json.dumps(prepared.workspace)
        session.snapshot = "historical checkpoint"
        owner = AnswerSettlement(database)
        with patch("taskonaut.answer_settlement.locked_scope", new=AsyncMock(return_value=(session, turn))), \
             patch("taskonaut.answer_settlement.require_settled", new=AsyncMock()), \
             patch("taskonaut.runner_control.RunnerControl.get", new=AsyncMock(side_effect=AssertionError("I/O"))) as get, \
             patch.object(owner, "_settle_answer") as settle:
            await owner.save_computer("turn", prepared.workspace, product=False)
            settle.assert_called_once()
            self.assertEqual(session.snapshot, "historical checkpoint")
            session.workspace_scope = "different"
            with self.assertRaises(PermissionError):
                await owner.save_computer("turn", prepared.workspace, product=False)
            get.assert_not_awaited()

    async def test_scope_rejected_before_io(self):
        scope = RunnerScope(actor_id="actor", workspace_key="a" * 64)
        binding = RunnerBinding(
            runner_id="runner", scope=scope, image="example/image@sha256:" + "b" * 64,
            source_sha="c" * 40, storage_id="storage", helpers_sha256="d" * 64,
            shell_url="https://shell.example", desktop_url="https://desktop.example",
        )
        control = RunnerControl(SimpleNamespace(runner_bindings=[binding], runner_identity_token_file=None))
        with patch("taskonaut.runner_control.RunnerComputer.alive", new_callable=AsyncMock) as alive:
            for other in (RunnerScope(actor_id="other", workspace_key="a" * 64),
                          RunnerScope(actor_id="actor", workspace_key="e" * 64)):
                with self.assertRaises(PermissionError):
                    await control.get(binding.workspace_id, scope=other)
            alive.assert_not_awaited()
            for identity in ("runner", "runner:other-storage"):
                with self.assertRaises(WorkspaceUnavailableError):
                    await control.get(identity, scope=scope)
            alive.assert_not_awaited()

    async def test_persistent_settlement_checks_health_and_warns_on_failure(self):
        prepared, session, turn, database = self.fixture()
        owner = AnswerSettlement(database)
        with patch("taskonaut.answer_settlement.locked_scope", new=AsyncMock(return_value=(session, turn))), \
             patch("taskonaut.answer_settlement.require_settled", new=AsyncMock()), \
             patch("taskonaut.runner_control.RunnerControl.get", new=AsyncMock()) as get, \
             patch.object(owner, "_settle_answer") as settle:
            await owner.save_computer("turn", prepared.workspace, product=False)
            get.assert_awaited_once()
            self.assertIsNone(settle.call_args.kwargs["warning"])
            get.side_effect = WorkspaceUnavailableError("unavailable")
            await owner.save_computer("turn", prepared.workspace, product=False)
            self.assertIn("unavailable", settle.call_args.kwargs["warning"])
            settle.reset_mock()
            get.side_effect = RuntimeError("unexpected failure")
            with self.assertRaisesRegex(RuntimeError, "unexpected failure"):
                await owner.save_computer("turn", prepared.workspace, product=False)
            settle.assert_not_called()

    async def test_continuation_checks_same_reference_and_preserves_uncertainty(self):
        prepared, session, turn, database = self.fixture()
        runtime = SimpleNamespace(database=database, settings=database.settings)
        with patch("taskonaut.workspace_recovery.locked_scope", new=AsyncMock(return_value=(session, turn))), \
             patch("taskonaut.workspace_recovery.require_settled", new=AsyncMock()) as settled, \
             patch("taskonaut.runner_control.RunnerControl.get", new=AsyncMock()) as get:
            self.assertIs(await prepare_workspace(runtime, prepared), prepared)
            self.assertEqual(get.call_args.args[0], "runner:storage")
            get.side_effect = RuntimeError("storage unavailable")
            with self.assertRaisesRegex(RuntimeError, "storage unavailable"):
                await prepare_workspace(runtime, prepared)
            get.reset_mock(side_effect=True)
            settled.side_effect = RuntimeError("uncertain effect")
            with self.assertRaisesRegex(RuntimeError, "uncertain effect"):
                await prepare_workspace(runtime, prepared)
            get.assert_not_awaited()

    async def test_pending_effect_blocks_without_mutation(self):
        db = SimpleNamespace(scalar=AsyncMock(return_value="pending-effect"), get=AsyncMock())
        with self.assertRaises(ApplicationError) as raised:
            await require_settled(db, "session")
        self.assertEqual(raised.exception.details, ("workspace_uncertain_effect",))
        db.get.assert_not_awaited()


class RetainedPublicationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="retained-publication-")
        self.addCleanup(directory.cleanup)
        settings = Settings(_env_file=None, data_dir=directory.name)
        self.database = Database(settings, Security(b"AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="))
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        self.grant = Grant(id="connection", kind="example", revision=1, credential="synthetic")
        self.scope = RunScope("session", "turn", "actor", "test", grants=[self.grant])
        self.reference = {"provider": "docker", "id": "historic"}
        self.workspace_bytes = '{ "id": "historic", "provider": "docker" }'
        self.snapshot = "retained checkpoint bytes"
        self.prepared = PreparedTurn(scope=self.scope, prompt="question", workspace=self.reference)
        async with self.database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused"))
            await db.flush()
            db.add(Connection(id="connection", owner_id="actor", kind="example", name="selected",
                              credential="synthetic", revision=1))
            db.add(Session(id="session", owner_id="actor", model="test", visibility="private", status="running",
                           active_turn="turn", workspace=self.workspace_bytes, workspace_scope=self.scope.workspace_key,
                           snapshot=self.snapshot))
            await db.flush()
            db.add(Turn(id="turn", session_id="session", actor_id="actor", model="test", status="running",
                        request_key="request", request_fingerprint="request", prompt="question", workflow_id="turn",
                        connections='["connection"]',
                        preparation=self.database.security.seal(TypeAdapter(PreparedTurn).dump_json(self.prepared))))

    async def publish(self, scope=None):
        return await self.database.save_result(scope or self.scope, conversation="conversation", output="answer",
                                               workspace=self.reference, usage={}, checkpoint_workspace=True)

    async def assert_unpublished(self, workspace=None):
        async with self.database.sessions() as db:
            session = await db.get(Session, "session")
            turn = await db.get(Turn, "turn")
            self.assertEqual(session.workspace, workspace or self.workspace_bytes)
            self.assertEqual(session.snapshot, self.snapshot)
            self.assertIsNone(turn.result)
            self.assertIsNone(await db.scalar(select(Message.id).where(Message.turn_id == "turn")))

    async def test_real_publication_and_settlement_preserve_history(self):
        runtime = SimpleNamespace(database=self.database, settings=self.database.settings, product_identity=None)
        owner = ProductWorkspaceCompatibility(runtime)
        with patch("taskonaut.runner_control.RunnerControl.get", new=AsyncMock(side_effect=AssertionError("runner I/O"))) as get, \
             patch("taskonaut.answer_settlement.ProviderSnapshots.capture", new=AsyncMock(side_effect=AssertionError("capture"))) as capture, \
             patch.object(owner.restorer, "prepare", new=AsyncMock(side_effect=AssertionError("restore"))) as restore:
            self.assertIs(await owner.prepare(self.prepared, recover_workspace=True), self.prepared)
            self.assertTrue(await self.publish())
            await self.database.answers.save_computer("turn", self.reference, product=False)
            get.assert_not_awaited()
            capture.assert_not_awaited()
            restore.assert_not_awaited()
        async with self.database.sessions() as db:
            session, turn = await db.get(Session, "session"), await db.get(Turn, "turn")
            answer = await db.scalar(select(Message).where(Message.turn_id == "turn", Message.role == "assistant"))
            self.assertEqual(session.workspace, self.workspace_bytes)
            self.assertEqual(session.workspace_scope, self.scope.workspace_key)
            self.assertEqual(session.snapshot, self.snapshot)
            self.assertEqual((session.status, session.active_turn, turn.status), ("idle", None, "completed"))
            self.assertEqual(self.database.security.unseal(answer.content).decode(), "answer")
            self.assertEqual(self.database.security.unseal(turn.result).decode(), "answer")
            self.assertTrue(turn.result_accepted)

    async def test_changed_workspace_or_preparation_refuses_without_publication(self):
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "session")
            session.workspace = '{"provider":"docker","id":"other"}'
        with self.assertRaises(PermissionError):
            await self.publish()
        await self.assert_unpublished('{"provider":"docker","id":"other"}')

    async def test_deferred_answer_remains_waiting_without_checkpoint_capture(self):
        conversation = ConversationTypeAdapter.dump_json(Conversation()).decode()
        self.assertTrue(await self.database.save_result(
            self.scope, conversation=conversation, output="", workspace=self.reference, usage={},
            deferred=True, checkpoint_workspace=True,
        ))
        await self.database.answers.save_computer("turn", self.reference, product=False)
        async with self.database.sessions() as db:
            session, turn = await db.get(Session, "session"), await db.get(Turn, "turn")
            self.assertEqual((session.status, session.active_turn, turn.status), ("waiting", "turn", "waiting"))
            self.assertEqual(session.workspace, self.workspace_bytes)
            self.assertEqual(session.snapshot, self.snapshot)

    async def test_stale_grant_refuses_without_publication(self):
        async with self.database.sessions.begin() as db:
            connection = await db.get(Connection, "connection")
            connection.revision += 1
        with self.assertRaises(PermissionError):
            await self.publish()
        await self.assert_unpublished()

    async def test_changed_workspace_scope_refuses_without_publication(self):
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "session")
            session.workspace_scope = "changed"
        with self.assertRaises(PermissionError):
            await self.publish()
        await self.assert_unpublished()

    async def test_disabled_actor_and_wrong_actor_refuse_without_publication(self):
        with self.assertRaises(PermissionError):
            await self.publish(replace(self.scope, actor_id="other"))
        async with self.database.sessions.begin() as db:
            actor = await db.get(User, "actor")
            actor.enabled = False
        with self.assertRaises(PermissionError):
            await self.publish()
        await self.assert_unpublished()

    async def test_stale_preparation_refuses_without_publication(self):
        stale = replace(self.prepared, scope=replace(self.scope, turn_id="other"))
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.preparation = self.database.security.seal(TypeAdapter(PreparedTurn).dump_json(stale))
        with self.assertRaises(PermissionError):
            await self.publish()
        await self.assert_unpublished()
