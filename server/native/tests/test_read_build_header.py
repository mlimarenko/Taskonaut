"""Successful conversation reads identify the API build that served them."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from cryptography.fernet import Fernet

from taskonaut.api import COOKIE, create_app
from taskonaut.models import Base, Session, User
from taskonaut.runtime import Runtime
from taskonaut.settings import Settings

BUILD = "a" * 40


class ReadBuildHeaderTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="read-build-header-")
        self.addCleanup(directory.cleanup)
        self.runtime = Runtime(Settings(
            _env_file=None, data_dir=Path(directory.name), product_mode="standalone",
            database_url="", encryption_key=Fernet.generate_key().decode(),
        ))
        self.addAsyncCleanup(self.runtime.close)
        async with self.runtime.database.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        async with self.runtime.database.sessions.begin() as db:
            user = User(
                id="actor", username="actor", display_name="Actor", password="unused", role="admin",
            )
            db.add(user)
            await db.flush()
            db.add(Session(
                id="session-one", owner_id=user.id, title="Readable", model="", visibility="private",
            ))
        cookie, csrf = self.runtime.security.issue_session("actor", 1)
        with patch.dict(os.environ, {"TASKONAUT_BUILD_SHA": BUILD}):
            app = create_app(self.runtime, run_dispatcher=False)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://synthetic",
            cookies={COOKIE: cookie}, headers={"x-taskonaut-csrf": csrf},
        )
        self.addAsyncCleanup(self.client.aclose)
        self.anonymous = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://synthetic",
        )
        self.addAsyncCleanup(self.anonymous.aclose)

    async def test_history_list_and_session_detail_report_the_exact_build(self):
        for path in ("/api/history/sessions", "/api/sessions/session-one"):
            with self.subTest(path=path):
                response = await self.client.get(path)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.headers.get("X-Taskonaut-Build"), BUILD)
                self.assertNotIn("X-Taskonaut-Owner", response.headers)

    async def test_failed_and_other_reads_do_not_report_the_build(self):
        for path in ("/api/history/sessions", "/api/sessions/session-one"):
            with self.subTest(path=path, unauthenticated=True):
                response = await self.anonymous.get(path)
                self.assertEqual(response.status_code, 401, response.text)
                self.assertNotIn("x-taskonaut-build", response.headers)
        for path in ("/api/history/sessions/missing", "/api/sessions/missing"):
            with self.subTest(path=path, missing=True):
                params = {"source": "native"} if path.startswith("/api/history/") else {}
                response = await self.client.get(path, params=params)
                self.assertEqual(response.status_code, 404, response.text)
                self.assertNotIn("x-taskonaut-build", response.headers)
        for path, params in (
            ("/api/sessions", {}),
            ("/api/sessions/search", {"parent_id": "session-one", "query": "Readable"}),
            ("/api/history/search", {"source": "native"}),
            ("/api/history/sessions/session-one", {"source": "native"}),
            ("/api/sessions/session-one/messages", {}),
        ):
            with self.subTest(path=path, other=True):
                response = await self.client.get(path, params=params)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertNotIn("x-taskonaut-build", response.headers)
