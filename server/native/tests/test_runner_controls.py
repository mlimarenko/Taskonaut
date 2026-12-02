"""Fail closed while fixed desktop authority and transport are integrated."""

import asyncio
import base64
import importlib.util
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from fastapi import HTTPException
from pydantic import TypeAdapter
from pydantic_ai.workspaces import Workspace, WorkspaceRef

from taskonaut.browser import agent_request, reserve_agent
from taskonaut.browser_outcomes import BrowserNotDispatched
from taskonaut.computer import DESKTOP_VERSION, guest_request, lease, request, routes, supports_surface
from taskonaut.computer_startup import OnDemandAcquisition
from taskonaut.computer_stream import StreamAccess, bind, upstream, validate
from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.models import Base, ComputerDesktop, Session, Turn, User
from taskonaut.runner_contracts import RunnerBinding, RunnerScope
from taskonaut.runner_workspace import RunnerBackend
from taskonaut.security import Security
from taskonaut.settings import Settings


class RetainedControls(unittest.IsolatedAsyncioTestCase):
    async def test_existing_runner_still_uses_the_workspace_ensurer(self):
        wrapped = SimpleNamespace(id=None, defer_loading=False, wrap_run=AsyncMock(return_value="result"))
        capability = OnDemandAcquisition(wrapped)
        ctx = SimpleNamespace(workspace=SimpleNamespace(ref=WorkspaceRef(provider="runner", id="runner:storage")))
        handler = AsyncMock()
        self.assertEqual(await capability.wrap_run(ctx, handler=handler), "result")
        wrapped.wrap_run.assert_awaited_once_with(ctx, handler=handler)
        handler.assert_not_awaited()

    async def test_retained_controls_do_not_dispatch(self):
        workspace = SimpleNamespace(ref=WorkspaceRef(provider="docker", id="retained"), write_bytes=AsyncMock(), run=AsyncMock(), exists=AsyncMock())
        with self.assertRaises(HTTPException):
            await guest_request(workspace, {"action": "start"})
        workspace.write_bytes.assert_not_awaited()
        workspace.exists.assert_not_awaited()
        workspace.run.assert_not_awaited()
        for provider in ("modal", "lambda", "docker"):
            with self.subTest(provider=provider):
                reference = WorkspaceRef(provider=provider, id="retained")
                session = SimpleNamespace(workspace=TypeAdapter(WorkspaceRef).dump_json(reference).decode())
                with self.assertRaises(HTTPException):
                    await request(SimpleNamespace(), session, {"action": "start"}, actor_id="actor")
                access = StreamAccess("session", SimpleNamespace(), "client", session.workspace, None)
                with self.assertRaises(HTTPException):
                    async with upstream(SimpleNamespace(), access):
                        self.fail("retained stream opened")
                for surface in ("desktop", "browser", "browser_login", "stream"):
                    self.assertFalse(supports_surface(provider, surface))

                handler = AsyncMock()
                ctx = SimpleNamespace(workspace=SimpleNamespace(ref=reference))
                await OnDemandAcquisition.wrap_run(None, ctx, handler=handler)
                handler.assert_awaited_once()

    async def test_unavailable_prepared_display_is_not_replaced(self):
        path = Path(__file__).resolve().parents[1] / "desktop.py"
        spec = importlib.util.spec_from_file_location("prepared_desktop_test", path)
        desktop = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(desktop)
        with (patch.object(desktop.shutil, "which", return_value="/installed"),
              patch.object(desktop.importlib.util, "find_spec", return_value=object()),
              patch.object(desktop, "display_alive", return_value=False),
              patch.object(desktop, "launch") as launch):
            with self.assertRaises(RuntimeError):
                desktop.start(0)
            launch.assert_not_called()


class SharedRunnerControl(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="runner-control-")
        self.addCleanup(directory.cleanup)
        settings = Settings(_env_file=None, data_dir=directory.name)
        self.database = Database(settings, Security(Fernet.generate_key()))
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.user = User(id="actor", username="actor", display_name="Actor", password="unused")
        self.scopes = [RunScope(f"s{i}", f"t{i}", "actor", "test", visibility="private") for i in (1, 2)]
        self.binding = RunnerBinding(
            runner_id="desk", storage_id="storage", scope=RunnerScope(
                actor_id="actor", workspace_key=self.scopes[0].workspace_key,
            ), image="runner@sha256:" + "a" * 64, source_sha="b" * 40,
            helpers_sha256="c" * 64, shell_url="http://shell.internal:8080",
            desktop_url="http://desktop.internal:8080",
        )
        settings.runner_bindings = [self.binding]
        reference = TypeAdapter(WorkspaceRef).dump_json(WorkspaceRef(provider="runner", id="desk:storage")).decode()
        async with self.database.sessions.begin() as db:
            db.add(self.user)
            await db.flush()
            for scope in self.scopes:
                db.add(Session(id=scope.session_id, owner_id="actor", model="test", visibility="private",
                               status="running", active_turn=scope.turn_id, workspace=reference,
                               workspace_scope=scope.workspace_key))
                await db.flush()
                db.add(Turn(id=scope.turn_id, session_id=scope.session_id, actor_id="actor", model="test",
                            status="running", request_key=scope.turn_id, request_fingerprint="test",
                            prompt="test", workflow_id=scope.turn_id))
        self.runtime = SimpleNamespace(settings=settings, database=self.database, product_identity=None)

    async def test_another_session_cannot_claim_or_dispatch_until_release(self):
        await lease(self.runtime, "s1", self.user, "claim", "client-one")
        with self.assertRaises(HTTPException):
            await lease(self.runtime, "s2", self.user, "claim", "client-two")
        with self.assertRaises(BrowserNotDispatched):
            await reserve_agent(self.database, self.scopes[1], starting=False)
        await lease(self.runtime, "s1", self.user, "release", "client-one")
        await lease(self.runtime, "s2", self.user, "claim", "client-two")

    async def test_state_matches_full_workspace_identity(self):
        router = routes(self.runtime, lambda: self.user)
        endpoint = next(route.endpoint for route in router.routes if getattr(route, "operation_id", None) == "getComputer")
        self.assertEqual((await endpoint("s1", "", self.user)).workspace_state, "assigned")
        async with self.database.sessions.begin() as db:
            session = await db.get(Session, "s1")
            session.workspace = TypeAdapter(WorkspaceRef).dump_json(WorkspaceRef(provider="runner", id="desk:other")).decode()
        self.assertEqual((await endpoint("s1", "", self.user)).workspace_state, "unavailable")

    async def test_agent_rejects_wrong_runner_scope_before_dispatch(self):
        ref = WorkspaceRef(provider="runner", id="desk:storage")
        for wrong in (RunnerScope(actor_id="other", workspace_key=self.scopes[0].workspace_key),
                      RunnerScope(actor_id="actor", workspace_key="0" * 64)):
            workspace = Workspace(RunnerBackend(self.runtime.settings, scope=wrong, ref=ref))
            with patch("taskonaut.browser.guest_request", new=AsyncMock()) as dispatch:
                with self.assertRaises(BrowserNotDispatched):
                    await agent_request(self.database, self.scopes[0], workspace, {"action": "open"}, writing=True)
                dispatch.assert_not_awaited()

    async def test_desktop_command_uses_storage_pinned_identity_and_mode(self):
        scope = RunnerScope(actor_id="actor", workspace_key=self.scopes[0].workspace_key)
        workspace = Workspace(RunnerBackend(self.runtime.settings, scope=scope,
                                           ref=WorkspaceRef(provider="runner", id="desk:storage")))
        calls = []

        async def operation(path, body):
            calls.append((path, body))
            if path == "/command":
                return {"state": "running"}
            return {"state": "done", "exit_code": 0, "stdout": base64.b64encode(b'{"available":true}').decode(), "stderr": ""}

        vm = SimpleNamespace(lock=asyncio.Lock(), request=operation)
        with patch("taskonaut.runner_workspace.RunnerControl.get", new=AsyncMock(return_value=vm)) as get:
            result = await guest_request(workspace, {"action": "start"})
        self.assertTrue(result["available"])
        get.assert_awaited_once_with("desk:storage", scope=scope, mode="desktop")
        self.assertEqual(calls[0][1]["command"][:2], ["python3", "/opt/taskonaut/helpers/desktop.py"])

    async def test_reconnect_fences_previous_control_epoch(self):
        await lease(self.runtime, "s1", self.user, "claim", "client-one")
        async with self.database.sessions.begin() as db:
            desktop = await db.get(ComputerDesktop, "s1")
            desktop.workspace_id = "desk:storage"
            desktop.version = DESKTOP_VERSION
        previous = await bind(self.runtime, "s1", self.user, "client-one", controlling=True)
        current = await bind(self.runtime, "s1", self.user, "client-one", controlling=True)
        with self.assertRaises(HTTPException):
            await validate(self.runtime, previous)
        await validate(self.runtime, current)
        await lease(self.runtime, "s1", self.user, "release", "client-one")
        with self.assertRaises(HTTPException):
            await validate(self.runtime, current)

    async def test_stream_connect_uses_desktop_view_endpoint_without_replay(self):
        received = []

        async def serve(reader, writer):
            received.append(await reader.readuntil(b"\r\n\r\n"))
            writer.write(b"HTTP/1.0 200 Connection Established\r\n\r\n")
            await writer.drain()
            received.append(await reader.read(1024))
            writer.write(b"pixels")
            await writer.drain()
            writer.close()
            await writer.wait_closed()

        server = await asyncio.start_server(serve, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        port = server.sockets[0].getsockname()[1]
        runner = SimpleNamespace(url=f"http://127.0.0.1:{port}", auth_headers={"Authorization": "Bearer test"})
        control = SimpleNamespace(get=AsyncMock(return_value=runner))
        async with self.database.sessions() as db:
            session = await db.get(Session, "s1")
            encoded = session.workspace
        access = StreamAccess("s1", self.user, "client", encoded, None)
        with patch("taskonaut.computer_stream.RunnerControl", return_value=control):
            async with upstream(self.runtime, access) as remote:
                await remote.send(b"one")
                self.assertEqual([chunk async for chunk in remote], [b"pixels"])
        self.assertIn(b"CONNECT /desktop/stream/view HTTP/1.1", received[0])
        self.assertEqual(received[1], b"one")
        self.assertEqual(control.get.await_args.kwargs["mode"], "desktop")
        self.assertEqual(control.get.await_count, 1)
