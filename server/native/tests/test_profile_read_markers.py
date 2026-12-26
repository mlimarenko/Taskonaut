"""Profile-backed legacy read markers preserve unrelated preferences."""

import json
import tempfile
import unittest
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from taskonaut.models import User
from taskonaut.product_history import ProfileReadMarkers


class ProfileReadMarkersTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.engine = create_async_engine(
            f"sqlite+aiosqlite:///{Path(self.directory.name) / 'markers.sqlite'}"
        )
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as db:
            await db.run_sync(User.__table__.create)
            await db.execute(text(
                "INSERT INTO taskonaut_users(id,username,display_name,password,role,enabled,auth_version,preferences) "
                "VALUES(:id,'member','Member','x','member',1,1,:preferences)"
            ), {"id": "member", "preferences": json.dumps({"general": {"delivery_mode": "asap"}, "keep": True})})

    async def test_mark_read_is_bounded_and_preserves_other_preferences(self):
        markers = ProfileReadMarkers(self.engine)
        markers.LIMIT = 2
        self.assertEqual(await markers.read("member"), {})
        runs = [uuid4().hex for _ in range(3)]
        for index, run_id in enumerate(runs):
            await markers.mark("member", run_id, f"2026-12-23T00:0{index}:00Z")
        self.assertEqual(set(await markers.read("member")), set(runs[1:]))
        await markers.mark("member", runs[2], "2026-12-23T00:03:00Z")
        self.assertEqual((await markers.read("member"))[runs[2]], "2026-12-23T00:03:00Z")
        async with self.engine.connect() as db:
            stored = await db.scalar(text("SELECT preferences FROM taskonaut_users WHERE id='member'"))
        document = json.loads(stored)
        self.assertEqual(document["general"], {"delivery_mode": "asap"})
        self.assertIs(document["keep"], True)
        self.assertEqual(document["legacy_session_reads"], await markers.read("member"))

    async def test_invalid_markers_and_missing_accounts_are_rejected(self):
        markers = ProfileReadMarkers(self.engine)
        for run_id, marker in (("root", "now"), (uuid4().hex, ""), (uuid4().hex, "x" * 65)):
            with self.subTest(run_id=run_id), self.assertRaises(ValueError):
                await markers.mark("member", run_id, marker)
        with self.assertRaises(HTTPException) as missing:
            await markers.mark("missing", uuid4().hex, "now")
        self.assertEqual(missing.exception.status_code, 404)
