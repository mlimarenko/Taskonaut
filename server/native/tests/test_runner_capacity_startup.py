"""Lazy native acquisition reserves before transport and never substitutes a slot."""

import errno
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import test_runner_capacity as fixtures
from pydantic_ai.workspaces import WorkspaceRef, WorkspaceUnavailableError

from taskonaut.models import User
from taskonaut.runner_capacity import RunnerCapacity
from taskonaut.runner_contracts import PreparedDesktopSlot
from taskonaut.runner_control import ObservationError, RunnerControl
from taskonaut.runner_workspace import RunnerBackend, RunnerSandbox


class CapacityStartupTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = fixtures.CapacityTest.asyncSetUp
    runner_scope = fixtures.CapacityTest.runner_scope

    def backend(self, scope, ref=None):
        return RunnerSandbox(self.settings, self.db).get_workspace(SimpleNamespace(deps=scope), ref=ref)

    def transport(self, *, lose_ack=False, refuse=False):
        assigned, calls = {}, []

        def handle(request):
            body = json.loads(request.content)
            calls.append((request.url.host, request.url.path, body))
            key = request.url.host
            if request.url.path == "/assignment/read":
                identity = assigned.get(key)
                if identity is None:
                    return httpx.Response(200, json={"status": "unassigned", "mode": "shell", "protocol": 2})
            elif request.url.path == "/assignment":
                if refuse:
                    return httpx.Response(400, json={"error": "Not prepared"})
                assigned[key] = identity = body["identity"]
                if lose_ack:
                    raise httpx.ReadError("Canary acknowledgement lost", request=request)
            elif request.url.path == "/health":
                identity = assigned[key]
            else:
                self.fail("Acquisition must not dispatch a command")
            return httpx.Response(200, json={**identity, "mode": "shell", "status": "ready", "protocol": 2})

        client = httpx.AsyncClient
        transport = httpx.MockTransport(handle)
        return patch("taskonaut.runner_control.httpx.AsyncClient", side_effect=lambda **kw: client(transport=transport, **kw)), calls

    async def token(self):
        path = Path(self.settings.data_dir) / "control-token"
        path.write_text("synthetic-control-assertion")
        self.settings.runner_identity_token_file = path

    async def test_lost_birth_ack_recovers_same_assignment_and_restart(self):
        await self.token()
        mock, calls = self.transport(lose_ack=True)
        with mock:
            backend = self.backend(self.scopes[0])
            await backend._get()
            allocation = await RunnerCapacity(self.db).allocation(
                self.scopes[0].session_id, self.runner_scope(self.scopes[0]), backend.ref.id,
            )
            self.assertEqual(allocation.state, "prepared")
            restarted = self.backend(self.scopes[0])
            await restarted._get()
            self.assertEqual(restarted.ref, backend.ref)
            retained = self.backend(self.scopes[0], backend.ref)
            await retained._get()
        self.assertEqual(sum(path == "/assignment" for _, path, _ in calls), 1)
        self.assertEqual(sum(path == "/assignment/read" for _, path, _ in calls), 3)
        self.assertTrue(all(not path.startswith("/command") for _, path, _ in calls))

    async def test_equal_scope_sessions_receive_distinct_environments(self):
        await self.token()
        mock, calls = self.transport()
        with mock:
            first, second = self.backend(self.scopes[0]), self.backend(self.scopes[1])
            await first._get()
            await second._get()
            self.assertNotEqual(first.ref, second.ref)
            self.assertEqual(first.scope, second.scope)
            before = len(calls)
            with self.assertRaises(WorkspaceUnavailableError):
                await self.backend(self.scopes[1], first.ref)._get()
            self.assertEqual(len(calls), before)
            with self.assertRaises(WorkspaceUnavailableError):
                await self.backend(self.scopes[2])._get()
            self.assertEqual(len(calls), before)

    async def test_failed_prepare_retains_original_reservation_without_reference(self):
        await self.token()
        mock, _ = self.transport(refuse=True)
        with mock:
            backend = self.backend(self.scopes[0])
            with self.assertRaises(WorkspaceUnavailableError):
                await backend._get()
            self.assertIsNone(backend.ref)
            binding = await RunnerCapacity(self.db).resolve(self.scopes[0].session_id, backend.scope)
            record = await RunnerCapacity(self.db).allocation(self.scopes[0].session_id, backend.scope, binding.workspace_id)
            self.assertEqual(record.state, "reserved")
            retry = self.backend(self.scopes[0])
            with self.assertRaises(WorkspaceUnavailableError):
                await retry._get()
            self.assertEqual(await RunnerCapacity(self.db).resolve(self.scopes[0].session_id, backend.scope), binding)

    async def test_partial_assignment_never_publishes_or_reassigns_shell(self):
        paired = fixtures.slot(1).model_copy(update={"desktop": PreparedDesktopSlot(
            url="http://desktop.internal", home_id="desktop-home", journal_id="desktop-journal")})
        self.settings.runner_capacity = [paired]
        backend = self.backend(self.scopes[0])
        calls = []

        async def assignment(slot, reservation, binding, *, mode, observe=False):
            calls.append((mode, observe))
            if mode == "desktop":
                raise ObservationError("unknown acknowledgement")
            return not observe

        with (patch.object(backend.control, "assignment", side_effect=assignment),
              self.assertRaises(ObservationError)):
            await backend._acquire()
        self.assertIsNone(backend.ref)
        binding = await RunnerCapacity(self.db).resolve(self.scopes[0].session_id, backend.scope)
        record = await RunnerCapacity(self.db).allocation(self.scopes[0].session_id, backend.scope, binding.workspace_id)
        self.assertEqual(record.state, "reserved")
        self.assertEqual(calls, [("shell", True), ("shell", False), ("desktop", True)])
        with self.assertRaises(WorkspaceUnavailableError):
            await RunnerCapacity(self.db).resolve(self.scopes[1].session_id, backend.scope,
                                                  allocate=True, authority=self.scopes[1])

    async def test_receipt_storage_failure_preserves_pair_claims(self):
        paired = fixtures.slot(1).model_copy(update={"desktop": PreparedDesktopSlot(
            url="http://desktop.internal", home_id="desktop-home", journal_id="desktop-journal")})
        self.settings.runner_capacity = [paired]
        for error in (errno.ENOSPC, errno.EDQUOT):
            backend = self.backend(self.scopes[0])
            with (patch.object(backend.control, "assignment", new=AsyncMock(return_value=True)),
                  patch.object(RunnerCapacity, "record_preparation", new=AsyncMock(side_effect=OSError(error, "full"))),
                  self.assertRaises(OSError)):
                await backend._acquire()
            self.assertIsNone(backend.ref)
            binding = await RunnerCapacity(self.db).resolve(self.scopes[0].session_id, backend.scope)
            record = await RunnerCapacity(self.db).allocation(self.scopes[0].session_id, backend.scope,
                                                               binding.workspace_id)
            self.assertEqual(record.state, "reserved")
            with self.assertRaises(WorkspaceUnavailableError):
                await RunnerCapacity(self.db).resolve(self.scopes[1].session_id, backend.scope,
                                                      allocate=True, authority=self.scopes[1])

    async def test_acquisition_uses_admitted_graph_modes(self):
        scope = self.scopes[0]
        scope.graph = object()
        paired = fixtures.slot(1).model_copy(update={"desktop": PreparedDesktopSlot(
            url="http://desktop.internal", home_id="desktop-home", journal_id="desktop-journal")})
        backend = self.backend(scope)
        binding = paired.identity_for(backend.scope)
        allocation = SimpleNamespace(slot=paired, reservation_id="a" * 64)
        report = SimpleNamespace(runner=SimpleNamespace(admissible=True, modes=("desktop", "shell")))
        with (patch.object(self.db.graphs, "capability_report", new=AsyncMock(return_value=report)),
              patch.object(self.db, "authorize_scope", new=AsyncMock()),
              patch.object(RunnerCapacity, "resolve", new=AsyncMock(return_value=binding)) as resolve,
              patch.object(RunnerCapacity, "allocation", new=AsyncMock(return_value=allocation)),
              patch.object(RunnerCapacity, "record_preparation", new=AsyncMock()),
              patch.object(backend.control, "assignment", new=AsyncMock(return_value=True))):
            self.assertEqual(await backend._acquire(), binding)
            self.assertEqual(resolve.await_args.kwargs["modes"], ("desktop", "shell"))

    async def test_desktop_start_and_observation_keep_same_identity(self):
        from taskonaut.runner_control import RunnerComputer

        binding = fixtures.slot(1).identity_for(self.runner_scope(self.scopes[0])).model_copy(
            update={"desktop_url": "http://desktop.internal"})
        control = RunnerControl(self.settings)
        with patch.object(RunnerComputer, "_post", new=AsyncMock(side_effect=[
            {"status": "stopped", "start_id": None},
            {"status": "ready", "start_id": "effect-1"},
            {"status": "ready", "start_id": "effect-1"},
            {"status": "ready", "start_id": "different"},
        ])) as post:
            await control.start_desktop(binding, "effect-1")
            await control.desktop_observation(binding, "effect-1")
            with self.assertRaises(ObservationError):
                await control.desktop_observation(binding, "effect-1")
        self.assertEqual([call.args[0] for call in post.await_args_list],
                         ["/desktop/read", "/desktop/start", "/desktop/read", "/desktop/read"])
        self.assertTrue(all(call.args[1]["start_id"] == "effect-1" for call in post.await_args_list))

    async def test_lost_desktop_start_ack_is_only_observed(self):
        from taskonaut.runner_control import RunnerComputer

        binding = fixtures.slot(1).identity_for(self.runner_scope(self.scopes[0])).model_copy(
            update={"desktop_url": "http://desktop.internal"})
        control = RunnerControl(self.settings)
        with (patch.object(RunnerComputer, "_post", new=AsyncMock(side_effect=[
            {"status": "stopped", "start_id": None}, ObservationError("lost acknowledgement"),
            {"status": "ready", "start_id": "effect-1"},
        ])) as post, self.assertRaises(ObservationError)):
            await control.start_desktop(binding, "effect-1")
        self.assertEqual([call.args[0] for call in post.await_args_list],
                         ["/desktop/read", "/desktop/start", "/desktop/read"])
        self.assertTrue(all(call.args[1]["start_id"] == "effect-1" for call in post.await_args_list))

    async def test_later_start_attempt_only_observes(self):
        from taskonaut.runner_control import RunnerComputer

        binding = fixtures.slot(1).identity_for(self.runner_scope(self.scopes[0])).model_copy(
            update={"desktop_url": "http://desktop.internal"})
        with (patch.object(RunnerComputer, "_post", new=AsyncMock(
            return_value={"status": "ready", "start_id": "effect-1"})) as post,
              self.assertRaises(ObservationError)):
            await RunnerControl(self.settings).start_desktop(binding, "effect-1")
        self.assertEqual([call.args[0] for call in post.await_args_list], ["/desktop/read"])

    async def test_desktop_start_deadline_and_ambiguous_timeout(self):
        await self.token()
        binding = fixtures.slot(1).identity_for(self.runner_scope(self.scopes[0])).model_copy(
            update={"desktop_url": "http://desktop.internal"})
        client = httpx.AsyncClient
        for delay, succeeds in ((16, True), (151, False)):
            calls = []
            state = {"started": False}

            def respond(request, delay=delay, calls=calls, state=state):
                payload = json.loads(request.content)
                read_timeout = request.extensions["timeout"]["read"]
                calls.append((request.url.path, read_timeout, payload["start_id"]))
                if request.url.path == "/desktop/start":
                    state["started"] = True
                    if delay > read_timeout:
                        raise httpx.ReadTimeout("synthetic delayed acknowledgement", request=request)
                    return httpx.Response(200, json={"status": "ready", "start_id": payload["start_id"]})
                return httpx.Response(200, json={"status": "ready" if state["started"] else "stopped",
                                                "start_id": payload["start_id"] if state["started"] else None})

            with patch("taskonaut.runner_control.httpx.AsyncClient",
                       side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw)):
                control = RunnerControl(self.settings)
                if succeeds:
                    self.assertEqual((await control.start_desktop(binding, "effect-1")).status, "ready")
                else:
                    with self.assertRaises(ObservationError):
                        await control.start_desktop(binding, "effect-1")
                    with self.assertRaises(ObservationError):
                        await control.start_desktop(binding, "effect-1")
            self.assertEqual(sum(path == "/desktop/start" for path, _, _ in calls), 1)
            self.assertTrue(all(timeout == 15 for path, timeout, _ in calls if path == "/desktop/read"))
            self.assertTrue(all(timeout >= 120 for path, timeout, _ in calls if path == "/desktop/start"))
            self.assertTrue(all(start_id == "effect-1" for _, _, start_id in calls))

    async def test_desktop_control_uses_supervisor_observation_without_restart(self):
        import os

        import test_runner_desktop

        from taskonaut.runner_service import SlotRuntime, shutdown_desktop

        if os.geteuid() != 0:
            self.skipTest("Prepared synthetic roots require root ownership")
        guest = test_runner_desktop.DesktopTest(methodName="test_assignment_and_identity_precede_start")
        guest.setUp()
        self.addCleanup(guest.doCleanups)
        guest.lifecycle.release()
        runtime = SlotRuntime(guest.slot, guest.paths[5], guest.paths[0], guest.paths[4], guest.paths[3], mode="desktop")
        self.addCleanup(runtime.desktop.release)
        runtime.desktop.launcher = guest.launch
        runtime.dispatch("/assignment", {"slot": guest.slot.model_dump(), "reservation_id": "e" * 64,
                                         "identity": guest.identity.model_dump()})
        token = Path(self.settings.data_dir) / "synthetic-control-token"
        token.write_text("synthetic-control-token")
        self.settings.runner_identity_token_file = token
        binding = guest.slot.identity_for(guest.identity.scope)
        calls = []

        def dispatch(request):
            calls.append(request.url.path)
            return httpx.Response(200, json=runtime.dispatch(request.url.path, json.loads(request.content)))

        client = httpx.AsyncClient
        with patch("taskonaut.runner_control.httpx.AsyncClient",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(dispatch), **kw)):
            control = RunnerControl(self.settings)
            ready = await control.start_desktop(binding, "start-1")
            self.assertEqual((ready.status, ready.start_id), ("ready", "start-1"))
            with self.assertRaises(ObservationError):
                await control.start_desktop(binding, "start-1")
            with patch("taskonaut.runner_service.fence_private_namespace") as fence:
                shutdown_desktop(runtime, Mock())
            fence.assert_called_once()
            runtime.desktop.release()
            runtime = SlotRuntime(guest.slot, guest.paths[5], guest.paths[0], guest.paths[4], guest.paths[3],
                                  mode="desktop")
            self.addCleanup(runtime.desktop.release)
            runtime.desktop.launcher = guest.launch
            with self.assertRaises(ObservationError):
                await control.start_desktop(binding, "start-1")
            ready = await control.start_desktop(binding, "start-2")
            self.assertEqual((ready.status, ready.start_id), ("ready", "start-2"))
        self.assertEqual(calls, ["/desktop/read", "/desktop/start", "/desktop/read", "/desktop/read",
                                 "/desktop/read", "/desktop/start"])
        self.assertEqual(guest.starts, [True, False])

    async def test_revoked_authority_precedes_desktop_dispatch(self):
        from taskonaut.browser import agent_request
        from taskonaut.browser_outcomes import BrowserNotDispatched

        scope = self.scopes[0]
        async with self.db.sessions.begin() as db:
            (await db.get(User, scope.actor_id)).enabled = False
        with (patch("taskonaut.runner_control.httpx.AsyncClient") as transport,
              self.assertRaises(BrowserNotDispatched)):
            await agent_request(self.db, scope, SimpleNamespace(ref=None), {"action": "start"},
                                writing=True, surface="desktop", start_id="effect-1")
        transport.assert_not_called()

    async def test_ordinary_created_session_prepares_pair_before_publication(self):
        from taskonaut.agent import acquire_prepared_workspace
        from taskonaut.contracts import NewSession, RunScope
        from taskonaut.inference_routes import InferenceRoute
        from taskonaut.models import Session, Turn

        paired = fixtures.slot(1).model_copy(update={"desktop": PreparedDesktopSlot(
            url="http://desktop.internal", home_id="desktop-home", journal_id="desktop-journal")})
        self.settings.runner_capacity = [paired]
        async with self.db.sessions() as db:
            actor = await db.get(User, "actor")
        route = InferenceRoute(alias="test", model="test", transport="litellm")
        with patch.object(type(self.settings), "authorize_model", return_value=route):
            session = await self.db.create_session(actor, NewSession(model="test"))
        self.assertIsNone(session.workspace)
        scope = RunScope(session.id, "fresh-turn", "actor", "test", visibility="shared")
        async with self.db.sessions.begin() as db:
            current = await db.get(Session, session.id)
            current.status, current.active_turn = "running", scope.turn_id
            db.add(Turn(id=scope.turn_id, session_id=session.id, actor_id="actor", model="test",
                        status="running", request_key=scope.turn_id, request_fingerprint="synthetic",
                        prompt="synthetic", workflow_id=scope.turn_id))
        calls = []

        async def assignment(slot, reservation, binding, *, mode, observe=False):
            calls.append((mode, observe))
            return not observe

        with (patch.object(RunnerControl, "assignment", side_effect=assignment),
              patch.object(RunnerControl, "get", new=AsyncMock(return_value=SimpleNamespace()))):
            reference, directory = await acquire_prepared_workspace(scope, self.db)
            self.assertEqual(directory, "/workspace")
            async with self.db.sessions() as db:
                self.assertIsNone((await db.get(Session, session.id)).workspace)
            await self.db.save_workspace_reference(scope, reference)
        self.assertEqual(calls, [("shell", True), ("shell", False), ("desktop", True), ("desktop", False)])
        async with self.db.sessions() as db:
            self.assertEqual(json.loads((await db.get(Session, session.id)).workspace), reference)

    async def test_shell_only_desktop_refusal_precedes_control_token_and_transport(self):
        scope = self.scopes[0]
        binding = await RunnerCapacity(self.db).resolve(
            scope.session_id, self.runner_scope(scope), allocate=True, authority=scope,
        )
        control = RunnerControl(self.settings, database=self.db, session_id=scope.session_id)
        with patch("taskonaut.runner_control.read_control_token") as token:
            with self.assertRaisesRegex(WorkspaceUnavailableError, "no desktop"):
                await control.get(binding.workspace_id, scope=binding.scope, mode="desktop")
            token.assert_not_called()

    async def test_historical_reference_does_not_need_allocation_authority(self):
        historical = fixtures.slot(9).identity_for(self.runner_scope(self.scopes[0]))
        self.settings.runner_bindings = [historical]
        backend = RunnerBackend(self.settings, scope=historical.scope,
                                ref=WorkspaceRef(provider="runner", id=historical.workspace_id))
        with patch.object(RunnerControl, "get"):
            await backend._get()
        self.assertEqual(backend.ref.id, historical.workspace_id)

    async def test_revoked_saved_reference_fails_before_token_or_transport(self):
        scope = self.scopes[0]
        binding = await RunnerCapacity(self.db).resolve(
            scope.session_id, self.runner_scope(scope), allocate=True, authority=scope,
        )
        retained = self.backend(scope, WorkspaceRef(provider="runner", id=binding.workspace_id))
        async with self.db.sessions.begin() as db:
            actor = await db.get(User, scope.actor_id)
            actor.enabled = False
        with (
            patch("taskonaut.runner_control.read_control_token") as token,
            patch("taskonaut.runner_control.httpx.AsyncClient") as client,
            self.assertRaises(PermissionError),
        ):
            await retained._get()
        token.assert_not_called()
        client.assert_not_called()
        self.assertIsNone(retained.vm)


class GraphFirstToolCapacityTests(unittest.IsolatedAsyncioTestCase):
    async def test_ordinary_session_graph_prepares_and_publishes_pair(self):
        from dataclasses import replace

        import test_computer_preparation
        import test_gitlab_account_authority
        from pydantic_ai.toolsets import FunctionToolset
        from pydantic_ai_harness.filesystem._toolset import FileSystemToolset

        from taskonaut.agent import Authority
        from taskonaut.agent_graph_contracts import (
            AgentEdge,
            AgentGraphDefinition,
            AgentNode,
            BuiltinToolRef,
            GraphReference,
        )
        from taskonaut.contracts import NewMessage, NewSession
        from taskonaut.inference_usage import InferenceUsage
        from taskonaut.model_catalog import ModelSelection
        from taskonaut.models import Event, Session, Turn

        await test_gitlab_account_authority.AccountAuthorityTests.asyncSetUp(self)
        self.client_patch.stop()
        async with self.database.engine.begin() as connection:
            await connection.run_sync(InferenceUsage.metadata.create_all)
        token = self.directory / "runner-token"
        token.write_text("synthetic-control-token")
        self.database.settings.runner_identity_token_file = token
        paired = fixtures.slot(1).model_copy(update={"desktop": PreparedDesktopSlot(
            url="http://desktop.internal", home_id="desktop-home", journal_id="desktop-journal")})
        self.database.settings.runner_capacity = [paired]
        self.tools = FileSystemToolset(id="builtin-files", allowed_patterns=[], denied_patterns=[],
            max_read_lines=200, max_read_chars=10000, max_list_results=100, max_search_results=100,
            max_find_results=100, tools=("write_file",))
        desktop_tools = FunctionToolset(id="synthetic-desktop")

        @desktop_tools.tool_plain
        def desktop_read() -> str:
            return "unused"

        self.database.graphs.native_toolsets = (self.tools, desktop_tools)
        route = self.database.settings.route_for(self.database.settings.default_model)
        node = AgentNode(id="agent", label="Agent", selection=ModelSelection(model=route.alias),
            tools=(BuiltinToolRef(name="write_file"), BuiltinToolRef(name="desktop_read")), outcomes=("done",))
        graph = AgentGraphDefinition(id="paired-first-tool", name="Paired first tool", entry_node_id="agent",
            nodes=(node,), edges=(AgentEdge(id="end", source_node_id="agent", on_outcome="done", target_node_id=None),))
        await self.database.graphs.save(graph, 0, self.user)
        await self.database.graphs.publish(graph.id, 1, self.user)
        session = await self.database.create_session(self.user, NewSession(model=route.alias, visibility="private"))
        self.assertIsNone(session.workspace)
        turn = await self.database.submit(self.user, session.id, NewMessage(
            prompt="Prepare", request_key="prepare-paired", graph=GraphReference(id=graph.id, revision=1)))
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, turn.id)).status = "starting"
            saved = await db.get(Session, session.id)
            saved.active_turn, saved.status = turn.id, "queued"
        root = (await self.database.prepare(turn.id)).scope
        async with self.database.sessions.begin() as db:
            policy = await self.database.graphs.authorize_authority(db, root)
            child = await self.database.graphs.narrow_authority(db, root, "child", policy)
            report = await self.database.graphs.capability_report(db, turn.id)
        self.assertEqual(set(report.runner.modes), {"shell", "desktop"})
        self.scope = replace(root, authority_id=child.id)
        receipt = await test_computer_preparation.ComputerPreparationTests._invocation(self)
        calls, assigned = [], {}

        def transport(request):
            mode = "desktop" if request.url.host == "desktop.internal" else "shell"
            calls.append((mode, request.url.path))
            if request.url.path == "/assignment/read" and mode not in assigned:
                return httpx.Response(200, json={"status": "unassigned", "mode": mode, "protocol": 2})
            if request.url.path == "/assignment":
                assigned[mode] = json.loads(request.content)["identity"]
            return httpx.Response(200, json={**assigned[mode], "mode": mode, "status": "ready", "protocol": 2})

        client = httpx.AsyncClient
        with patch("taskonaut.runner_control.httpx.AsyncClient",
                   side_effect=lambda **kw: client(transport=httpx.MockTransport(transport), **kw)):
            result = await Authority(self.database).prepare_computer(
                self.scope, receipt.model_dump(mode="json"), receipt.input_id,
            )
        self.assertEqual(calls, [("shell", "/assignment/read"), ("shell", "/assignment"),
                                 ("desktop", "/assignment/read"), ("desktop", "/assignment"),
                                 ("shell", "/health")])
        async with self.database.sessions() as db:
            saved = await db.get(Session, session.id)
            self.assertEqual(json.loads(saved.workspace), result["reference"])
            from sqlalchemy import select
            self.assertIsNotNone(await db.scalar(select(Event.id).where(Event.kind == "graph_computer_ready")))
