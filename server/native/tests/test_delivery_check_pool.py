import asyncio
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from app.connector_errors import ConnectorError
from app.delivery_checks import check_delivery

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2] / "deploy/docker/checks"), *sys.path]):
    import pool


class CheckPoolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.origin = "https://git.example.test"
        self.pool = pool.Pool({"capacity": 1, "projects": [{
            "origin": self.origin, "project_id": "7", "image": "sha256:" + "a" * 64, "timeout": 5,
            "checks": {"tests": ["python3", "-m", "pytest"]},
        }]})
        self.addCleanup(self.pool.workers.shutdown)
        self.socket = root / "check.sock"
        server = self.enterContext(pool.Server(self.socket, self.pool, True))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        transport = httpx.AsyncHTTPTransport
        self.enterContext(patch("app.delivery_checks.httpx.AsyncHTTPTransport",
                                side_effect=lambda **_: transport(uds=str(self.socket))))

    async def check(self, session, project="7"):
        return await check_delivery(session, self.origin, project, "b" * 40, b"source", [
            {"action": "create", "file_path": "test.py", "content": "private text"},
        ], "f" * 64)

    async def test_queue_and_private_status(self):
        started = threading.Event()
        release = threading.Event()

        def run(image, archive, actions, checks, timeout, cancel, progress, *, tree_sha256, oid_length):
            self.assertEqual((tree_sha256, oid_length), ("f" * 64, 40))
            self.assertEqual(archive, b"source")
            self.assertEqual(checks, [("tests", ["python3", "-m", "pytest"])])
            self.assertEqual(actions[0]["content"], "private text")
            progress("tests", "running")
            started.set()
            self.assertTrue(release.wait(5))
            progress("tests", "passed")
            return "passed"

        queued = threading.Event()
        submit = self.pool.submit

        def enqueue(*args):
            future = submit(*args)
            queued.set()
            return future

        with patch.object(pool, "run_job", run):
            first = asyncio.create_task(self.check(str(uuid4())))
            self.assertTrue(await asyncio.to_thread(started.wait, 3))
            with patch.object(self.pool, "submit", enqueue):
                second = asyncio.create_task(self.check(str(uuid4())))
                self.assertTrue(await asyncio.to_thread(queued.wait, 3))
            snapshot = self.pool.status()
            self.assertNotIn(b"private text", snapshot)
            self.assertEqual([j["state"] for j in json.loads(snapshot)["jobs"]], ["queued", "running"])
            release.set()
            for result in await asyncio.gather(first, second):
                self.assertEqual(result["passed"], ["tests"])

    async def test_disconnected_waiter_releases_capacity_before_first_job_finishes(self):
        started, queued, freed = threading.Event(), threading.Event(), threading.Event()
        release = threading.Event()
        initial = self.pool.available
        submit, refund = self.pool.submit, self.pool.release
        reply = pool.Handler.reply
        available_at_reply = []

        def run(*args, **kwargs):
            started.set()
            release.wait(5)
            return "failed"

        def enqueue(*args):
            future = submit(*args)
            queued.set()
            return future

        def refunded(cost):
            refund(cost)
            freed.set()

        def respond(handler, status, body=b""):
            available_at_reply.append(self.pool.available)
            reply(handler, status, body)

        with (
            patch.object(pool, "run_job", run),
            patch.object(self.pool, "release", refunded),
            patch.object(pool.Handler, "reply", respond),
        ):
            first = asyncio.create_task(self.check(str(uuid4())))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 3))
                running = self.pool.available
                with patch.object(self.pool, "submit", enqueue):
                    second = asyncio.create_task(self.check(str(uuid4())))
                    self.assertTrue(await asyncio.to_thread(queued.wait, 3))
                    second.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await second
                self.assertTrue(await asyncio.to_thread(freed.wait, 3))
                self.assertEqual(self.pool.available, running)
                self.assertEqual([j["state"] for j in json.loads(self.pool.status())["jobs"]], ["canceled", "running"])
            finally:
                release.set()
                with self.assertRaises(ConnectorError):
                    await first
        self.assertEqual(available_at_reply, [initial])
        self.assertEqual(initial, self.pool.available)

    def test_large_requests_are_bounded_independently_of_job_count(self):
        self.assertTrue(self.pool.reserve(36 * 1024**2))
        self.assertFalse(self.pool.reserve(36 * 1024**2))
        self.assertTrue(self.pool.reserve(1024))

    async def test_missing_profile_and_failed_checks_refuse_publication(self):
        with patch.object(pool, "run_job", return_value="failed") as run:
            with self.assertRaisesRegex(ConnectorError, "No local check profile"):
                await self.check(str(uuid4()), "8")
            run.assert_not_called()
            with self.assertRaisesRegex(ConnectorError, "No commit was sent") as error:
                await self.check(str(uuid4()))
            self.assertFalse(error.exception.dispatched)
            run.assert_called_once()

    async def test_status_socket_cannot_submit(self):
        server = self.enterContext(pool.Server(self.socket.with_name("status.sock"), self.pool, False))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        with patch.object(self, "socket", self.socket.with_name("status.sock")):
            async with httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(uds=str(self.socket))) as client:
                self.assertEqual((await client.post("http://localhost/check")).status_code, 404)
                self.assertEqual((await client.get("http://localhost/status")).json(), {"capacity": 1, "jobs": []})
