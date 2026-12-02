import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pydantic_ai.workspaces import WorkspaceRef, WorkspaceUnavailableError

from taskonaut.runner_contracts import RunnerBinding, RunnerScope
from taskonaut.runner_control import ObservationError, RunnerControl
from taskonaut.runner_workspace import RunnerBackend


class WorkspaceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.binding = RunnerBinding(runner_id="test", scope={"actor_id": "actor", "workspace_key": "a" * 64},
            image="test@sha256:" + "b" * 64, source_sha="c" * 40, storage_id="store", helpers_sha256="d" * 64,
            shell_url="http://shell.internal:8080", desktop_url="http://desktop.internal:8080")
        self.settings = SimpleNamespace(runner_bindings=[self.binding], runner_identity_token_file="/missing")

    async def test_scope_rejected_before_io(self):
        with patch("taskonaut.runner_control.RunnerComputer.alive", new_callable=AsyncMock) as alive:
            with self.assertRaises(PermissionError):
                await RunnerControl(self.settings).get(self.binding.workspace_id, scope=RunnerScope(actor_id="other", workspace_key="a" * 64))
            alive.assert_not_awaited()
            with self.assertRaises(PermissionError):
                await RunnerControl(self.settings).get(self.binding.workspace_id, scope=RunnerScope(actor_id="actor", workspace_key="b" * 64))
            alive.assert_not_awaited()

    async def test_retained_ref_never_dispatches(self):
        with patch("taskonaut.runner_control.RunnerComputer.alive", new_callable=AsyncMock) as alive:
            backend = RunnerBackend(self.settings, scope=self.binding.scope, ref=WorkspaceRef(provider="docker", id="old"))
            with self.assertRaisesRegex(WorkspaceUnavailableError, "history"):
                await backend.run(["true"])
            self.assertEqual(backend.ref, WorkspaceRef(provider="docker", id="old"))
            alive.assert_not_awaited()

    async def test_missing_auth_fails_closed(self):
        with self.assertRaises(WorkspaceUnavailableError):
            await RunnerControl(self.settings).get(self.binding.workspace_id, scope=self.binding.scope)

    async def test_lost_ack_only_observes(self):
        from taskonaut.workspace_providers import GuestCommandBackend
        class Computer:
            def __init__(self):
                self.calls = []
            async def request(self, path, body):
                self.calls.append(path)
                if path == "/command":
                    raise ObservationError("lost acknowledgement")
                return {"state": "done", "stdout": "b2s=", "stderr": "", "exit_code": 0}
        vm = Computer()
        result = await GuestCommandBackend()._run_command(vm, ["echo", "ok"], {}, 2)
        self.assertEqual(result.stdout, "ok")
        self.assertEqual(vm.calls, ["/command", "/command/read"])

    async def test_uncertain_monitor_terminates_original_caller_without_replay(self):
        from taskonaut.workspace_providers import GuestCommandBackend

        class Computer:
            def __init__(self):
                self.calls = []

            async def request(self, path, body):
                self.calls.append((path, body["id"]))
                if path == "/command/read":
                    return {"state": "uncertain", "stdout": "", "stderr": ""}
                return {"ok": True}

        vm = Computer()
        with self.assertRaises(ObservationError):
            await asyncio.wait_for(GuestCommandBackend()._run_command(vm, ["true"], {}, 2), timeout=1)
        self.assertEqual([path for path, _ in vm.calls], ["/command", "/command/read", "/command/stop"])
        self.assertEqual(len({job for _, job in vm.calls}), 1)

    async def test_control_reads_token(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "token"
            path.write_bytes(__import__("secrets").token_hex(32).encode())
            self.settings.runner_identity_token_file = path
            with patch("taskonaut.runner_control.RunnerComputer.alive", new_callable=AsyncMock):
                computer = await RunnerControl(self.settings).get(self.binding.workspace_id, scope=self.binding.scope)
            self.assertTrue(computer.auth_headers["Authorization"].startswith("Bearer "))
            path.write_text("rotated-token")
            self.assertEqual(computer.auth_headers["Authorization"], "Bearer rotated-token")

    async def test_workspace_reference_pins_storage(self):
        with patch.object(RunnerControl, "get", new_callable=AsyncMock) as get:
            backend = RunnerBackend(self.settings, scope=self.binding.scope,
                                    ref=WorkspaceRef(provider="runner", id=self.binding.workspace_id))
            await backend._get()
            self.assertEqual(backend.ref, WorkspaceRef(provider="runner", id="test:store"))
            get.assert_awaited_once_with("test:store", scope=self.binding.scope, mode="shell")
            get.reset_mock()
            resumed = RunnerBackend(self.settings, scope=self.binding.scope, ref=backend.ref)
            await resumed._get()
            get.assert_awaited_once_with("test:store", scope=self.binding.scope, mode="shell")

    async def test_fresh_session_cannot_take_a_historical_binding_without_authority(self):
        with patch.object(RunnerControl, "get", new_callable=AsyncMock) as get:
            backend = RunnerBackend(self.settings, scope=self.binding.scope)
            with self.assertRaisesRegex(WorkspaceUnavailableError, "authorized native session"):
                await backend._get()
            self.assertIsNone(backend.ref)
            get.assert_not_awaited()

    async def test_desktop_adapter_selects_desktop_without_mutating_backend_state(self):
        from taskonaut.runner_workspace import RunnerProductComputer

        with patch.object(RunnerControl, "get", new_callable=AsyncMock) as get:
            computer = RunnerProductComputer(
                self.settings, self.binding.workspace_id, scope=self.binding.scope, mode="desktop",
            )
            await computer.backend._get()
            get.assert_awaited_once_with("test:store", scope=self.binding.scope, mode="desktop")

    async def test_missing_workspace_scope_rejects_controls_and_stream_before_io(self):
        from fastapi import HTTPException

        from taskonaut.computer import request
        from taskonaut.computer_stream import upstream

        reference = json.dumps({"provider": "runner", "id": self.binding.workspace_id})
        session = SimpleNamespace(workspace=reference, workspace_scope=None)
        runtime = SimpleNamespace(settings=self.settings)
        access = SimpleNamespace(workspace=reference, session_id="session", actor=SimpleNamespace(id="actor"))
        with patch.object(RunnerControl, "get", new_callable=AsyncMock) as get:
            with self.assertRaises(HTTPException) as refused:
                await request(runtime, session, {"action": "start"}, actor_id="actor")
            self.assertEqual(refused.exception.status_code, 409)
            with (
                patch("taskonaut.computer_stream.authorize", new=AsyncMock(return_value=session)),
                self.assertRaises(HTTPException) as refused_stream,
            ):
                async with upstream(runtime, access):
                    self.fail("Unbound stream must not open")
            self.assertEqual(refused_stream.exception.status_code, 409)
            get.assert_not_awaited()

    async def test_bare_and_changed_storage_refuse_before_io(self):
        with patch("taskonaut.runner_control.read_control_token") as read_token, patch(
            "taskonaut.runner_control.RunnerComputer.alive", new_callable=AsyncMock
        ) as alive:
            for identity in ("test", "test:different-store"):
                with self.subTest(identity=identity):
                    with self.assertRaises(WorkspaceUnavailableError):
                        await RunnerControl(self.settings).get(identity, scope=self.binding.scope)
                    backend = RunnerBackend(self.settings, scope=self.binding.scope,
                                            ref=WorkspaceRef(provider="runner", id=identity))
                    with self.assertRaises(WorkspaceUnavailableError):
                        await backend._get()
            read_token.assert_not_called()
            alive.assert_not_awaited()
