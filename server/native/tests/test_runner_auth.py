import asyncio
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from taskonaut.runner_auth import RunnerAuthority
from taskonaut.runner_contracts import PreparedDesktopSlot, PreparedRunnerSlot, RunnerBinding, identity_digest
from taskonaut.runner_control import ObservationError, RunnerComputer
from taskonaut.runner_service import Runtime, SlotRuntime, make_server


class RunnerAuthTest(unittest.TestCase):
    def test_projected_assertion_and_invalid_claims(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        public.pop("key_ops")
        public.update(kid="worker-key", alg="RS256", use="sig")
        verifier = RunnerAuthority("https://issuer.example", "system:serviceaccount:taskonaut:worker", {"keys": [public]})
        now = int(time.time())
        claims = {"iss": verifier.issuer, "sub": verifier.subject, "aud": ["taskonaut-runner-control"],
                  "iat": now, "nbf": now, "exp": now + 600}

        def signed(payload=claims, signing_key=key, headers=None):
            return jwt.encode(payload, signing_key, algorithm="RS256", headers=headers or {"kid": "worker-key"})

        self.assertEqual(verifier.verify(signed()), now + 600)
        for change in ({"iss": "other"}, {"sub": "other"}, {"aud": "other"},
                       {"exp": now - 1}, {"nbf": now + 30}, {"exp": now + 601},
                       {"aud": "taskonaut-runner-control"}, {"aud": ["taskonaut-runner-control", "other"]}):
            with self.assertRaises(ValueError):
                verifier.verify(signed({**claims, **change}))
        wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        for token in (signed(signing_key=wrong_key), signed(headers={"kid": "unknown"}),
                      signed(headers={"kid": "worker-key", "jku": "https://attacker.invalid/keys"}),
                      jwt.encode(claims, "x" * 32, algorithm="HS256", headers={"kid": "worker-key"})):
            with patch("socket.create_connection", side_effect=AssertionError("network forbidden")), self.assertRaises(ValueError):
                verifier.verify(token)

    def test_authority_file_integrity_before_parsing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "authority.json"
            path.write_text("not json")
            path.chmod(0o666)
            with self.assertRaises(PermissionError):
                RunnerAuthority.load(path)

    def test_authority_file_admits_valid_public_configuration(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
        public.pop("key_ops", None)
        public.update(kid="test", alg="RS256", use="sig")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "authority.json"
            path.write_text(json.dumps({"issuer": "https://issuer.example", "subject": "worker", "jwks": {"keys": [public]}}))
            original = Path.stat

            def trusted_stat(item, **kwargs):
                values = list(original(item, **kwargs))
                values[0] &= ~0o022
                values[4] = 0
                return os.stat_result(values)

            with patch.object(Path, "stat", trusted_stat):
                loaded = RunnerAuthority.load(path)
            self.assertEqual(loaded.subject, "worker")


class RunnerTransportTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        public = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        public.pop("key_ops", None)
        public.update(kid="test", alg="RS256", use="sig")
        self.authority = RunnerAuthority("https://issuer.example", "system:serviceaccount:taskonaut:worker", {"keys": [public]})
        self.binding = RunnerBinding(runner_id="test", scope={"actor_id": "actor", "workspace_key": "a" * 64},
            image="test@sha256:" + "b" * 64, source_sha="c" * 40, storage_id="store", helpers_sha256="d" * 64,
            shell_url="http://shell.internal:8080", desktop_url="http://desktop.internal:8080")
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "token"
        root = Path(self.directory.name)
        home, journal = root / "home", root / "journal"
        home.mkdir()
        journal.mkdir()
        (home / ".taskonaut-prepared-slot").mkdir()
        (journal / "preparation.json").write_text("synthetic preparation")
        slot = PreparedRunnerSlot(runner_id=self.binding.runner_id, image=self.binding.image,
            source_sha=self.binding.source_sha, storage_id=self.binding.storage_id,
            helpers_sha256=self.binding.helpers_sha256, shell_url=self.binding.shell_url,
            projects_id="projects", downloads_id="downloads", home_id="shell-home", journal_id="shell-journal",
            desktop=PreparedDesktopSlot(url=self.binding.desktop_url, home_id="desktop-home", journal_id="desktop-journal"))
        assignment = SimpleNamespace(load=lambda: self.binding.identity)
        original_fstat = os.fstat

        def synthetic_root_owner(fd):
            info = list(original_fstat(fd))
            info[4] = 0
            return os.stat_result(info)

        # Transport tests run without root; preparation and ownership have separate product tests.
        self.enterContext(patch("taskonaut.runner_service._private", side_effect=lambda path: path.read_bytes()))
        self.enterContext(patch("taskonaut.runner_service.DesktopLifecycle._profile_receipt", return_value={
            "version": 1, "profile": [1, 2], "home": [3, 4], "slot_digest": "synthetic",
            "identity_digest": "synthetic", "preparation_sha256": "synthetic"}))
        with (patch("taskonaut.runner_service.Assignment", return_value=assignment),
              patch("taskonaut.runner_service.os.fstat", side_effect=synthetic_root_owner)):
            runtime = SlotRuntime(slot, journal, root, home, root, mode="desktop")
            reader, writer = os.pipe()
            output = os.fdopen(reader, "rb", buffering=0)
            self.addCleanup(output.close)
            self.addCleanup(os.close, writer)

            class GuestInput:
                def write(self, data):
                    if data != b"START\n":
                        raise ValueError("Unexpected startup handshake")

                def flush(self):
                    os.write(writer, b"READY\n")

            def launch(create):
                self.assertTrue(create)
                (home / ".taskonaut-browser").mkdir()
                os.write(writer, b"PROFILE 1 2\n")
                return SimpleNamespace(stdout=output, stdin=GuestInput(), poll=lambda: None)

            runtime.desktop.launcher = launch
            self.assertEqual(runtime.dispatch("/desktop/start", {
                "identity": self.binding.identity.model_dump(), "start_id": "transport-start"})["status"], "ready")
        self.addCleanup(runtime.desktop.release)
        self.runtime = runtime
        self.server = make_server(runtime, self.authority, ("127.0.0.1", 0))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def assertion(self, lifetime=600, **changes):
        now = int(time.time())
        claims = {"iss": self.authority.issuer, "sub": self.authority.subject, "aud": ["taskonaut-runner-control"],
                  "iat": now, "nbf": now, "exp": now + lifetime, **changes}
        return jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": "test"})

    async def test_http_reads_rotated_file_without_restarting(self):
        self.path.write_text(self.assertion())
        computer = RunnerComputer(self.binding, "desktop", self.path)
        computer.url = f"http://127.0.0.1:{self.server.server_port}"
        self.assertTrue(await computer.alive())
        self.path.write_text(self.assertion(sub="system:serviceaccount:taskonaut:other"))
        with self.assertRaises(ObservationError):
            await computer.alive()
        self.path.write_text(self.assertion())
        self.assertTrue(await computer.alive())
        self.path.unlink()
        with self.assertRaises(ObservationError):
            await computer.alive()

    async def test_expired_after_header_never_dispatches_body(self):
        import httpx

        headers = {"Authorization": "Bearer assertion", "X-Taskonaut-Runner-Identity": identity_digest(self.binding.identity)}
        with patch.object(self.authority, "verify", return_value=int(time.time()) - 1), \
             patch.object(Runtime, "dispatch") as dispatch:
            async with httpx.AsyncClient(trust_env=False) as client:
                response = await client.post(f"http://127.0.0.1:{self.server.server_port}/health", json={}, headers=headers)
            self.assertEqual(response.status_code, 400)
            dispatch.assert_not_called()

    async def test_connect_expires_even_when_idle(self):
        left, right = socket.socketpair()
        self.addCleanup(right.close)
        client = socket.socket()
        self.addCleanup(client.close)
        client.settimeout(5)
        client.connect(self.server.server_address)
        token = self.assertion(lifetime=2)
        headers = ("CONNECT /desktop/stream/view HTTP/1.1\r\nHost: localhost\r\n"
                   f"Authorization: Bearer {token}\r\nX-Taskonaut-Runner-Identity: {identity_digest(self.binding.identity)}\r\n\r\n")
        with patch("taskonaut.runner_service.socket.create_connection", return_value=left) as connect:
            client.sendall(headers.encode())
            response = await asyncio.to_thread(client.recv, 4096)
            self.assertIn(b" 200 ", response)
            self.assertEqual(connect.call_args.args[0], ("127.0.0.1", 5901))
            self.assertEqual(await asyncio.to_thread(client.recv, 1), b"")

    async def test_connect_refuses_unready_desktop(self):
        self.runtime.desktop.process = None
        client = socket.socket()
        self.addCleanup(client.close)
        client.settimeout(5)
        client.connect(self.server.server_address)
        headers = ("CONNECT /desktop/stream/view HTTP/1.1\r\nHost: localhost\r\n"
                   f"Authorization: Bearer {self.assertion()}\r\n"
                   f"X-Taskonaut-Runner-Identity: {identity_digest(self.binding.identity)}\r\n\r\n")
        with patch("taskonaut.runner_service.socket.create_connection") as connect:
            client.sendall(headers.encode())
            response = await asyncio.to_thread(client.recv, 4096)
        self.assertIn(b" 503 ", response)
        connect.assert_not_called()

    async def test_connect_handshake_reads_rotated_file_and_routes_view_only(self):
        from fastapi import HTTPException

        from taskonaut.computer_stream import upstream

        self.path.write_text(self.assertion())
        computer = RunnerComputer(self.binding, "desktop", self.path)
        computer.url = f"http://127.0.0.1:{self.server.server_port}"
        reference = json.dumps({"provider": "runner", "id": self.binding.workspace_id})
        access = SimpleNamespace(workspace=reference, session_id="s", actor=SimpleNamespace(id="actor"), controlling=False)
        session = SimpleNamespace(workspace=reference, workspace_scope=self.binding.scope.workspace_key)
        runtime = SimpleNamespace(settings=None, database=object())
        left, right = socket.socketpair()
        self.addCleanup(right.close)
        with patch("taskonaut.computer_stream.authorize", new=AsyncMock(return_value=session)), \
             patch("taskonaut.computer_stream.RunnerControl.get", new=AsyncMock(return_value=computer)), \
             patch("taskonaut.runner_service.socket.create_connection", return_value=left) as connect:
            async with upstream(runtime, access):
                self.assertEqual(connect.call_args.args[0], ("127.0.0.1", 5901))
            self.path.write_text(self.assertion(sub="other"))
            with self.assertRaises(HTTPException):
                async with upstream(runtime, access):
                    self.fail("Invalid rotated assertion opened a stream")
