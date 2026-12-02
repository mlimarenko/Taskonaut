"""Prepared-runner pinned command boundary tests without a live guest."""

import asyncio
import hashlib
import io
import json
import secrets
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from pydantic_ai.workspaces import WorkspaceUnavailableError
from test_runner_protocol import identity

from taskonaut.runner_contracts import RunnerBinding, RunnerScope
from taskonaut.runner_control import ObservationError, RunnerComputer, UnknownCommand
from taskonaut.runner_service import Runtime
from taskonaut.runner_workspace import RunnerBackend


class PinnedRunnerTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self.runtime = Runtime(identity(), "shell", self.root, self.workspace)
        self.request = {"identity": identity().model_dump(), "mode": "shell", "id": "a" * 32,
                        "command": ["/bin/true"], "timeout": 2, "cwd": ".", "stdin": "",
                        "max_output_bytes": 128}

    def test_invalid_and_symlink_paths_never_spawn(self):
        (self.workspace / "link").symlink_to(self.root)
        with patch("taskonaut.runner_service.subprocess.Popen") as popen:
            for path in ("../escape", "/absolute", "a//b", "a/./b", "link", "a\\b"):
                with self.subTest(path=path), self.assertRaises((ValueError, OSError)):
                    self.runtime.dispatch("/command", {**self.request, "cwd": path})
            with self.assertRaises(ValueError):
                self.runtime.dispatch("/command", {**self.request, "env": {"EXTRA": "no"}})
            popen.assert_not_called()

    def test_spawn_failure_has_complete_settlement(self):
        with patch("taskonaut.runner_service.subprocess.Popen", side_effect=OSError("synthetic")):
            self.runtime.dispatch("/command", self.request)
        result = self.runtime.dispatch("/command/read", self.request)
        self.assertEqual((result["state"], result["exit_code"], result["timed_out"], result["output_limited"]),
                         ("done", 127, False, False))

    def test_missing_stdin_pipe_aborts_without_reported_settlement(self):
        process = SimpleNamespace(stdin=None, stdout=io.BytesIO(), stderr=io.BytesIO())
        with (patch("taskonaut.runner_service.subprocess.Popen", return_value=process),
              patch.object(self.runtime, "_abort_unmonitored") as abort,
              patch("taskonaut.runner_service.threading.Thread.start") as start,
              self.assertRaisesRegex(RuntimeError, "input pipe")):
            self.runtime.dispatch("/command", self.request)
        abort.assert_called_once_with(self.request["id"], process)
        start.assert_not_called()
        result = self.runtime.dispatch("/command/read", self.request)
        self.assertEqual(result["state"], "uncertain")

    def test_timeout_output_race_has_one_limit_cause(self):
        directory = self.root / "race"
        directory.mkdir()
        process = SimpleNamespace(pid=123, stdout=io.BytesIO(b"x" * 256), stderr=io.BytesIO(),
            wait=Mock(side_effect=[subprocess.TimeoutExpired("cmd", 1), -9]))
        with (patch.object(self.runtime, "_stop"), patch.object(self.runtime, "_group_running", return_value=False)):
            self.runtime._monitor_command("a" * 32, process, directory, "f" * 64, 1, 16)
        result = json.loads((directory / "receipt.json").read_text())
        self.assertNotEqual(result["timed_out"], result["output_limited"])
        self.assertEqual(result["exit_code"], -9)

    def test_invalid_utf8_respects_returned_text_limit(self):
        directory = self.root / "utf8"
        directory.mkdir()
        process = SimpleNamespace(pid=123, stdout=io.BytesIO(b"\xff" * 6), stderr=io.BytesIO(),
                                  wait=Mock(return_value=0))
        with (patch.object(self.runtime, "_stop"), patch.object(self.runtime, "_group_running", return_value=False)):
            self.runtime._monitor_command("a" * 32, process, directory, "f" * 64, 1, 10, True)
        result = json.loads((directory / "receipt.json").read_text())
        output = (directory / "stdout").read_bytes()
        self.assertLessEqual(len(output), 10)
        self.assertEqual(output.decode(), "\ufffd" * 3)
        self.assertTrue(result["output_limited"])
        self.assertFalse(result["timed_out"])


class PinnedRunnerHealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_old_runner_refuses_before_command(self):
        binding = SimpleNamespace(identity=identity())
        vm = SimpleNamespace(binding=binding, lock=asyncio.Lock(),
                             _post=AsyncMock(return_value={**identity().model_dump(), "mode": "shell", "status": "ready"}),
                             request=AsyncMock())
        backend = RunnerBackend(SimpleNamespace(), scope=identity().scope)
        with (patch.object(backend, "_get", new=AsyncMock(return_value=vm)),
              self.assertRaises(WorkspaceUnavailableError)):
            await backend.pinned({"id": "a" * 32, "timeout": 2, "max_output_bytes": 100}, "f" * 64,
                                 dispatch=True, authorize=AsyncMock())
        vm.request.assert_not_awaited()

    async def test_the_wire_fingerprint_is_computed_before_dispatch(self):
        request = {"id": "b" * 32, "command": ["/bin/true"], "env": {}, "timeout": 2}
        wire = {**request, "identity": identity().model_dump(), "mode": "shell"}
        expected = hashlib.sha256(json.dumps(wire, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        calls = []

        async def post(path, body):
            calls.append((path, body))
            if path == "/health":
                return {**identity().model_dump(), "mode": "shell", "status": "ready", "protocol": 2}
            if path == "/command":
                return {"state": "running"}
            return {"state": "done", "exit_code": 0, "timed_out": False, "output_limited": False,
                    "fingerprint": expected, "stdout": "", "stderr": ""}

        vm = SimpleNamespace(binding=SimpleNamespace(identity=identity()), lock=asyncio.Lock(), _post=post)
        backend = RunnerBackend(SimpleNamespace(), scope=identity().scope)
        with patch.object(backend, "_get", new=AsyncMock(return_value=vm)):
            result = await backend.pinned(request, dispatch=True, authorize=AsyncMock())
        self.assertEqual(result["exit_code"], 0)
        paths = [path for path, _ in calls]
        self.assertEqual(paths[0], "/health")
        self.assertEqual(paths[-1], "/command/read")
        command = next(body for path, body in calls if path == "/command")
        self.assertEqual(command, wire)
        self.assertEqual(calls[-1][1]["id"], request["id"])


class RunnerAbsenceTests(unittest.IsolatedAsyncioTestCase):
    """Only the runner's own answer about an unknown identity may settle a refusal."""

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.token = Path(self.directory.name) / "token"
        self.token.write_bytes(secrets.token_hex(32).encode())
        self.client_class = httpx.AsyncClient
        self.binding = RunnerBinding(
            runner_id="test", scope=RunnerScope(actor_id="actor", workspace_key="a" * 64),
            image="test@sha256:" + "b" * 64, source_sha="c" * 40, storage_id="store",
            helpers_sha256="d" * 64, shell_url="http://shell.internal:8080",
            desktop_url="http://desktop.internal:8080",
        )

    def client(self, handler):
        def factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return self.client_class(*args, **kwargs)
        return factory

    async def test_a_missing_command_is_not_a_transport_failure(self):
        def handler(_request):
            return httpx.Response(404, json={"error": "unknown command"})

        computer = RunnerComputer(self.binding, "shell", self.token)
        with (patch("taskonaut.runner_control.httpx.AsyncClient", side_effect=self.client(handler)),
              self.assertRaises(UnknownCommand) as error):
            await computer._post("/command/read", {"id": "a" * 32})
        self.assertIsInstance(error.exception, ObservationError)

    async def test_a_transport_failure_never_settles_a_refusal(self):
        def handler(_request):
            raise httpx.ConnectError("synthetic")

        computer = RunnerComputer(self.binding, "shell", self.token)
        with (patch("taskonaut.runner_control.httpx.AsyncClient", side_effect=self.client(handler)),
              self.assertRaises(ObservationError) as error):
            await computer._post("/command/read", {"id": "a" * 32})
        self.assertNotIsInstance(error.exception, UnknownCommand)

