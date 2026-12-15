"""Status of the local GitLab delivery check service: module and endpoint."""

from __future__ import annotations

import json
import socketserver
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi import FastAPI, Header, HTTPException

from taskonaut.database import Database
from taskonaut.delivery_check_status import DeliveryCheckStatus, fetch_delivery_check_status
from taskonaut.models import Session, User
from taskonaut.settings import Settings


def _status_app(payload: bytes):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/status":
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    return Handler


class DeliveryCheckModuleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.socket = self.root / "status.sock"

    async def test_missing_socket_means_not_configured(self):
        with patch("taskonaut.delivery_check_status.STATUS_SOCKET", Path("/nonexistent/no.sock")):
            status = await fetch_delivery_check_status()
        self.assertEqual(status, DeliveryCheckStatus())

    async def test_status_socket_returns_jobs(self):
        payload = json.dumps({
            "capacity": 2,
            "jobs": [{
                "session_id": str(uuid4()),
                "project_id": "77",
                "base_sha": "4" * 40,
                "state": "passed",
                "checks": [{"name": "tests", "state": "passed"}],
                "created_at": "2026-12-13T00:00:00+00:00",
            }],
        }).encode()
        server = socketserver.UnixStreamServer(str(self.socket), _status_app(payload))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with patch("taskonaut.delivery_check_status.STATUS_SOCKET", self.socket):
            status = await fetch_delivery_check_status()
        self.assertTrue(status.configured)
        self.assertEqual(status.capacity, 2)
        self.assertEqual(len(status.jobs), 1)
        job = status.jobs[0]
        self.assertEqual(job.state, "passed")
        self.assertEqual(job.checks[0].name, "tests")
        self.assertEqual(job.checks[0].state, "passed")


class DeliveryCheckEndpointTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.database = Database(Settings.model_construct(database_url="sqlite+aiosqlite:///:memory:"), None)
        self.engine, self.sessions = self.database.engine, self.database.sessions
        async with self.engine.begin() as connection:
            await connection.run_sync(User.__table__.create)
            await connection.run_sync(Session.__table__.create)
        async with self.sessions.begin() as session:
            session.add(User(id="admin", username="admin", display_name="Admin", password="x", role="admin"))
            session.add(User(id="member", username="member", display_name="Member", password="x", role="member"))

        async def user(identity):
            async with self.sessions() as db:
                return await db.get(User, identity)

        async def actor(x_test_actor: str | None = Header(default=None)):
            if not x_test_actor:
                raise HTTPException(401, "Signed out")
            found = await user(x_test_actor)
            if found is None:
                raise HTTPException(401, "Unknown actor")
            return found

        app = FastAPI()
        app.include_router(__import__("taskonaut.agent_graph_api", fromlist=["routes"]).routes(
            SimpleNamespace(database=self.database, product_identity=None), actor))
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://synthetic")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()

    async def test_admin_reads_delivery_check_status(self):
        with patch("taskonaut.delivery_check_status.STATUS_SOCKET", Path("/nonexistent/no.sock")):
            response = await self.client.get("/api/settings/delivery-check-status", headers={"x-test-actor": "admin"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["configured"])
        self.assertEqual(body["capacity"], 0)
        self.assertEqual(body["jobs"], [])

    async def test_only_the_admins_own_existing_delivery_is_linked(self):
        ids = [str(uuid4()) for _ in range(4)]
        async with self.sessions.begin() as db:
            db.add_all([Session(id=identity, owner_id=owner, visibility="private", model="test", deleted=i == 2)
                        for i, (identity, owner) in enumerate(zip(ids[:3], ("admin", "member", "admin"), strict=True))])
        status = DeliveryCheckStatus.model_validate({"configured": True, "capacity": 2, "jobs": [
            {"session_id": identity, "project_id": "7", "base_sha": "f" * 40, "state": "passed",
             "created_at": "2026-12-13T00:00:00Z", "can_open_session": True} for identity in ids
        ]})
        with patch("taskonaut.agent_graph_api.fetch_delivery_check_status", return_value=status):
            response = await self.client.get("/api/settings/delivery-check-status", headers={"x-test-actor": "admin"})
        self.assertEqual([job["can_open_session"] for job in response.json()["jobs"]], [True, False, False, False])

    async def test_non_admin_cannot_read_delivery_check_status(self):
        response = await self.client.get("/api/settings/delivery-check-status", headers={"x-test-actor": "member"})
        self.assertEqual(response.status_code, 403)

    async def test_signed_out_cannot_read_delivery_check_status(self):
        response = await self.client.get("/api/settings/delivery-check-status")
        self.assertEqual(response.status_code, 401)
