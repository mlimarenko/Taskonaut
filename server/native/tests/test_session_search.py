"""Session picker search through the HTTP entrypoint."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
from cryptography.fernet import Fernet
from fastapi import HTTPException

from taskonaut.api import create_app
from taskonaut.delegation_models import DelegatedSession
from taskonaut.models import Base, Session, Turn, User
from taskonaut.runtime import Runtime
from taskonaut.settings import Settings
from taskonaut.swarm_models import SwarmMember, SwarmMission


class SessionSearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="session-search-")
        self.addCleanup(directory.cleanup)
        self.runtime = Runtime(Settings(
            _env_file=None, data_dir=Path(directory.name), product_mode="standalone",
            database_url="", encryption_key=Fernet.generate_key().decode(),
        ))
        self.addAsyncCleanup(self.runtime.close)
        self.db = self.runtime.database
        async with self.db.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        async with self.db.sessions() as db:
            db.add_all([User(id=i, username=i, display_name=i, password="x", role="member",
                             enabled=True, auth_version=1) for i in ("owner", "other")])
            await db.commit()
        token, _ = self.runtime.security.issue_session("owner", 1)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(
            app=create_app(self.runtime, run_dispatcher=False)), base_url="http://synthetic")
        self.client.cookies["taskonaut_session"] = token
        self.addAsyncCleanup(self.client.aclose)

    async def insert(self, *rows):
        async with self.db.sessions() as db:
            db.add_all(rows)
            await db.commit()

    def row(self, id, *, title=None, owner="owner", visibility="shared", date="2026-01-01", **kwargs):
        return Session(id=id, owner_id=owner, model="test", title=title or id,
                       visibility=visibility, status="idle", updated_at=date, **kwargs)

    async def get(self, query="", **params):
        response = await self.client.get("/api/sessions/search", params={
            "parent_id": "current", "query": query, **params,
        })
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_route_empty_query_permissions_and_current(self):
        await self.insert(self.row("current"), self.row("visible"),
                          self.row("private", owner="other", visibility="private"),
                          self.row("shared", owner="other"), self.row("archived", archived=True),
                          self.row("deleted", deleted=True))
        result = await self.get()
        self.assertEqual({row["id"] for row in result["sessions"]}, {"visible", "shared"})
        self.assertEqual(set(result["sessions"][0]), {"id", "title", "visibility"})
        self.assertIsNone(result["next_cursor"])
        missing = await self.client.get("/api/sessions/search", params={"query": ""})
        self.assertEqual(missing.status_code, 422)
        self.client.cookies.clear()
        self.assertEqual((await self.client.get("/api/sessions/search", params={
            "parent_id": "current", "query": "",
        })).status_code, 401)

    async def test_search_beyond_hundred_and_equal_dates(self):
        await self.insert(*(self.row(f"item-{i:03}", title=f"match {i}") for i in range(125)))
        cursor = None
        seen = []
        while True:
            page = await self.get("match", limit=17, **({"cursor": cursor} if cursor else {}))
            seen.extend(row["id"] for row in page["sessions"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
            self.assertLess(len(seen), 150)
        self.assertEqual(seen, sorted((f"item-{i:03}" for i in range(125)), reverse=True))
        self.assertEqual((await self.get("match 0"))["sessions"][0]["id"], "item-000")
        self.assertEqual((await self.get("match 1"))["sessions"][-1]["id"], "item-001")
        bad = await self.client.get("/api/sessions/search", params={
            "parent_id": "current", "query": "", "cursor": "!!!bad!!!",
        })
        self.assertEqual(bad.status_code, 422)

    async def test_literal_search_and_cursor_scope(self):
        await self.insert(self.row("one", title="A%_B"), self.row("two", title="AxB"))
        self.assertEqual([row["id"] for row in (await self.get("a%_"))["sessions"]], ["one"])
        cursor = (await self.get(limit=1))["next_cursor"]
        for parent, term in [("other", ""), ("current", "A")]:
            response = await self.client.get("/api/sessions/search", params={
                "parent_id": parent, "query": term, "cursor": cursor,
            })
            self.assertEqual(response.status_code, 422)

    async def test_cyrillic_title_ignores_case(self):
        await self.insert(self.row("report", title="Отчёт за Май"))
        for term in ("отчёт", "МАЙ"):
            self.assertEqual([row["id"] for row in (await self.get(term))["sessions"]], ["report"])

    async def test_prefetch_outside_transaction_rechecks_and_keeps_cursor(self):
        await self.insert(*(self.row(id) for id in ("a", "b", "c")))
        original = self.db.allowed_session
        async def allowed(db, session_id, actor, **kwargs):
            if session_id == "c":
                raise HTTPException(404)
            return await original(db, session_id, actor, **kwargs)
        self.db.allowed_session = allowed
        machine = AsyncMock(wraps=self.db.machine_readable)
        self.db.machine_readable = machine
        async def prefetch(actor, ids, **kwargs):
            self.assertEqual(ids, ["c", "b"])
            async with self.db.sessions() as db:
                item = await db.get(Session, "b")
                item.visibility = "private"
                item.owner_id = "other"
                await db.commit()
        self.db.prefetch_session_audiences = prefetch
        page = await self.get(limit=2)
        self.assertEqual(page["sessions"], [])
        self.assertIsNotNone(page["next_cursor"])
        self.assertEqual(machine.await_count, 1)
        self.db.prefetch_session_audiences = AsyncMock()
        page = await self.get(limit=2, cursor=page["next_cursor"])
        self.assertEqual([row["id"] for row in page["sessions"]], ["a"])

    async def test_swarm_member_selection_matches_listing(self):
        await self.insert(self.row("root"), self.row("member"))
        await self.insert(Turn(id="turn", session_id="root", actor_id="owner",
            request_key="turn", request_fingerprint="turn", prompt="x", model="test",
            status="idle", workflow_id="workflow"))
        await self.insert(SwarmMission(id="root", owner_id="owner", auth_version=1,
            request_key="r", fingerprint="f", source_turn_id="turn", goal="g",
            connections="{}", grants_key="g"))
        await self.insert(SwarmMember(session_id="member", mission_id="root", position=1, name="m", model="test"))
        page = await self.get()
        listing = await self.client.get("/api/sessions")
        self.assertEqual(listing.status_code, 200, listing.text)
        self.assertEqual({r["id"] for r in page["sessions"]}, {r["id"] for r in listing.json()})
        self.assertEqual({r["id"] for r in page["sessions"]}, {"root"})

    async def test_delegated_conversation_is_not_parent_exclusion(self):
        await self.insert(self.row("current"), self.row("child"))
        await self.insert(Turn(id="turn", session_id="current", actor_id="owner",
            request_key="turn", request_fingerprint="turn", prompt="x", model="test",
            status="idle", workflow_id="workflow"))
        await self.insert(DelegatedSession(session_id="child", parent_session_id="current",
            parent_turn_id="turn", initial_turn_id="turn", actor_id="owner", tool_call_id="tc",
            fingerprint="f" * 64, depth=1, name="child", avatar=1, grants="{}"))
        page = await self.get()
        self.assertEqual([row["id"] for row in page["sessions"]], ["child"])
