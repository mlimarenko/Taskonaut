"""Server-side search and filtering across full authorized Skills & Automations catalogs."""

import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.models import Base
from taskonaut.product_automation_models import ProductAutomationBinding
from taskonaut.product_automations import ProductAutomationService
from taskonaut.product_config import CORE_IDENTITY
from taskonaut.product_identity import ProductPrincipal
from taskonaut.product_skill_catalog import MAX_SKILL_OFFSET, ProductSkillCatalog
from taskonaut.product_skill_catalog import routes as skill_catalog_routes
from taskonaut.settings import Settings
from taskonaut.skill_invocations import SkillInvocations


class FakeIdentity:
    def __init__(self, engine, principal):
        self.source_engine = engine
        self.principal = principal
        self._sessions = async_sessionmaker(engine, expire_on_commit=False)

    @staticmethod
    def _table(name: str) -> str:
        return name

    @asynccontextmanager
    async def _reader(self, _engine):
        async with self._sessions() as db:
            yield db

    async def require_current(self, _grant):
        return self.principal

    async def authenticate(self, _request, *, mutation=False):
        if mutation:
            raise AssertionError("Catalog search must use read authorization.")
        return self.principal


class ProductSkillCatalogSearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as conn:
            await conn.execute(text(
                "CREATE TABLE skills ("
                "id TEXT PRIMARY KEY, name TEXT, description TEXT, scope TEXT, icon TEXT, "
                "owner_id TEXT, revision INTEGER, archived INTEGER, created_at TEXT, updated_at TEXT, encrypted TEXT)"
            ))
            rows = [
                ("0" * 31 + "1", "alpha-one", "First skill", "organization", "", "org", 1, 0, "2026-01-01T00:00:00Z", "2026-01-01T00:00:00Z", "enc"),
                ("0" * 31 + "2", "beta-two", "Second skill", "organization", "", "org", 1, 0, "2026-01-02T00:00:00Z", "2026-01-02T00:00:00Z", "enc"),
                ("0" * 31 + "3", "gamma-needle", "Deep beyond page one", "organization", "", "org", 1, 0, "2026-01-03T00:00:00Z", "2026-01-03T00:00:00Z", "enc"),
                ("0" * 31 + "4", "personal-needle", "Owned by current user", "personal", "", "user-1", 1, 0, "2026-01-04T00:00:00Z", "2026-01-04T00:00:00Z", "enc"),
                ("0" * 31 + "5", "other-personal-needle", "Private to user-2", "personal", "", "user-2", 1, 0, "2026-01-05T00:00:00Z", "2026-01-05T00:00:00Z", "enc"),
                ("0" * 31 + "6", "archived-needle", "Archived org skill", "organization", "", "org", 1, 1, "2026-01-06T00:00:00Z", "2026-01-06T00:00:00Z", "enc"),
                ("0" * 31 + "7", "discount-100%-rule", "Literal percent", "organization", "", "org", 1, 0, "2026-01-07T00:00:00Z", "2026-01-07T00:00:00Z", "enc"),
                ("0" * 31 + "8", "discount-1000-rule", "No percent", "organization", "", "org", 1, 0, "2026-01-08T00:00:00Z", "2026-01-08T00:00:00Z", "enc"),
            ]
            for row in rows:
                await conn.execute(text(
                    "INSERT INTO skills VALUES (:id, :name, :description, :scope, :icon, :owner_id, :revision, :archived, :created_at, :updated_at, :encrypted)"
                ), dict(zip(["id", "name", "description", "scope", "icon", "owner_id", "revision", "archived", "created_at", "updated_at", "encrypted"], row)))
        self.principal = ProductPrincipal(
            id="user-1", kind="oidc", method="oidc", email="member@example.test", name="Member",
            role="member", enabled=True, authority_version="fixture",
        )
        self.catalog = ProductSkillCatalog(FakeIdentity(self.engine, self.principal))
        self.grant = self.principal.grant

    async def test_search_finds_items_beyond_first_page_and_enforces_visibility_and_archive(self):
        # First page without search has limit=2 -> only alpha-one and beta-two
        page1 = await self.catalog.listing(self.grant, limit=2, offset=0)
        self.assertEqual([s["name"] for s in page1["skills"]], ["alpha-one", "beta-two"])
        self.assertTrue(page1["has_more"])
        self.assertEqual(page1["next_offset"], 2)

        # Search finds records beyond page 1, excluding other user's personal skill and archived skills
        found = await self.catalog.listing(self.grant, limit=2, offset=0, q="needle")
        self.assertEqual([s["name"] for s in found["skills"]], ["gamma-needle", "personal-needle"])
        self.assertFalse(found["has_more"])

        # Archived=True includes archived org matches, still excludes user-2's private skill
        with_archived = await self.catalog.listing(self.grant, limit=10, offset=0, q="needle", archived=True)
        self.assertEqual(
            [s["name"] for s in with_archived["skills"]],
            ["archived-needle", "gamma-needle", "personal-needle"],
        )

        # Scope filter narrows cleanly
        personal_only = await self.catalog.listing(self.grant, limit=10, offset=0, q="needle", scope="personal")
        self.assertEqual([s["name"] for s in personal_only["skills"]], ["personal-needle"])

    async def test_search_escapes_sql_like_wildcards(self):
        found = await self.catalog.listing(self.grant, limit=10, offset=0, q="100%")
        self.assertEqual([s["name"] for s in found["skills"]], ["discount-100%-rule"])

    async def test_bare_slash_orders_by_name_across_scopes_before_the_page_limit(self):
        async with self.engine.begin() as conn:
            await conn.execute(text("UPDATE skills SET name='a-mine' WHERE name='personal-needle'"))
        invocations = SkillInvocations(SimpleNamespace(product_skill_catalog=self.catalog))
        user = SimpleNamespace(product_grant=self.grant)
        first = await invocations.listing(user, shared=False, offset=0, limit=1)
        self.assertEqual(first["skills"][0]["reference"], "personal:a-mine")
        shared = await invocations.listing(user, shared=True, offset=0, limit=1)
        self.assertEqual(shared["skills"][0]["reference"], "org:alpha-one")
        library = await self.catalog.listing(self.grant, limit=1)
        self.assertEqual(library["skills"][0]["reference"], "org:alpha-one")

    async def test_picker_ranks_exact_name_or_reference_before_paginating_visible_matches(self):
        async with self.engine.begin() as conn:
            await conn.execute(text("UPDATE skills SET description='See personal:personal-needle' WHERE name='alpha-one'"))
        invocations = SkillInvocations(SimpleNamespace(product_skill_catalog=self.catalog))
        user = SimpleNamespace(product_grant=self.grant)
        for term in ("PERSONAL-needle", "personal:personal-needle"):
            first = await invocations.listing(user, shared=False, offset=0, limit=1, q=term)
            self.assertEqual([row["reference"] for row in first["skills"]], ["personal:personal-needle"])
            more = await invocations.listing(user, shared=False, offset=first["next_offset"], limit=1, q=term)
            self.assertEqual([row["reference"] for row in more["skills"]], ["org:alpha-one"])
            self.assertFalse(more["has_more"])
        shared = await invocations.listing(user, shared=True, offset=0, limit=10, q="needle")
        self.assertEqual([row["name"] for row in shared["skills"]], ["alpha-one", "gamma-needle"])

    async def test_skill_api_accepts_its_own_continuation_after_ten_thousand(self):
        async with self.engine.begin() as conn:
            await conn.execute(text(
                "WITH RECURSIVE items(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM items WHERE n<10100) "
                "INSERT INTO skills SELECT printf('%032x', n+8), 'item-' || n, description, scope, icon, "
                "owner_id, revision, archived, created_at, updated_at, encrypted FROM skills, items WHERE name='alpha-one'"
            ))
        app = FastAPI()
        app.include_router(skill_catalog_routes(self.catalog, None))
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://synthetic") as client:
            page = await client.get("/api/product/skills", params={"offset": 10000})
            self.assertEqual(page.status_code, 200)
            offset = page.json()["next_offset"]
            self.assertEqual(offset, 10100)
            tail = await client.get("/api/product/skills", params={"offset": offset})
            self.assertEqual(tail.status_code, 200)
            self.assertEqual(tail.json()["skills"][-1]["reference"], "personal:personal-needle")
            self.assertIsNone(tail.json()["next_offset"])
            beyond = await client.get("/api/product/skills", params={"offset": MAX_SKILL_OFFSET + 1})
            self.assertEqual(beyond.status_code, 422)


class ProductAutomationSearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text(
                "CREATE TABLE automations ("
                "id TEXT PRIMARY KEY, owner_id TEXT, definition TEXT, "
                "paused INTEGER, revision INTEGER, updated_at TEXT)"
            ))
            def make_def(name: str, triggers: list[dict]) -> str:
                return json.dumps({
                    "name": name, "prompt": "Run automated check", "triggers": triggers,
                    "overlap": "allow_all", "harness": CORE_IDENTITY,
                })
            daily = [{"id": "t1", "schedule": {"frequency": "daily", "time": "09:00"}}]
            gitlab = [{"id": "t2", "event": {"provider": "gitlab", "event": "merge_request", "repository": "org/repo"}}]
            rows = [
                ("a" * 32, "user-1", make_def("Morning standup", daily), 0, 1, "2026-01-05T00:00:00Z"),
                ("b" * 32, "user-1", make_def("Nightly backup", daily), 1, 1, "2026-01-04T00:00:00Z"),
                ("c" * 32, "user-1", make_def("Deploy canary", gitlab), 0, 1, "2026-01-03T00:00:00Z"),
                ("d" * 32, "user-2", make_def("Deploy secret", daily), 0, 1, "2026-01-02T00:00:00Z"),
            ]
            for row in rows:
                await conn.execute(text(
                    "INSERT INTO automations VALUES (:id, :owner_id, :definition, :paused, :revision, :updated_at)"
                ), dict(zip(["id", "owner_id", "definition", "paused", "revision", "updated_at"], row)))
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        async with self.sessions.begin() as db:
            db.add(ProductAutomationBinding(
                id="c" * 32, owner_id="user-1", authority_version="x" * 64,
                source_revision=1, generation=1, state="active", sync_state="ready",
                definition_digest="d" * 64, synced_generation=1,
            ))
        directory = tempfile.TemporaryDirectory(prefix="automation-search-")
        self.addCleanup(directory.cleanup)
        settings = Settings(_env_file=None, data_dir=Path(directory.name), product_mode="standalone")
        database = SimpleNamespace(
            sessions=self.sessions,
            settings=settings,
            engine=SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
        )
        self.principal = SimpleNamespace(id="user-1", role="member")
        self.service = ProductAutomationService(database, SimpleNamespace(schema="main"), SimpleNamespace(), AsyncMock())
        self.service.identity = SimpleNamespace(require_current=AsyncMock(return_value=self.principal))
        self.grant = SimpleNamespace()

    async def test_query_limit_counts_input_before_lowercase_expands_dotted_i(self):
        page = await self.service.listing(self.grant, q="İ" * 200)
        self.assertEqual(page["automations"], [])
        with self.assertRaises(HTTPException) as rejected:
            await self.service.listing(self.grant, q="İ" * 201)
        self.assertEqual(rejected.exception.status_code, 422)

    async def test_search_and_state_filter_reach_beyond_first_page_and_respect_ownership(self):
        # Page 1 without search (limit=2) returns only top 2 by updated_at DESC
        page1 = await self.service.listing(self.grant, limit=2, offset=0, shared_library=True)
        self.assertEqual([a["name"] for a in page1["automations"]], ["Morning standup", "Nightly backup"])
        self.assertEqual(page1["next_offset"], 2)

        # Server-side search finds "Deploy canary" beyond page 1 (and matches event provider "gitlab")
        found = await self.service.listing(self.grant, limit=2, offset=0, shared_library=True, q="gitlab")
        self.assertEqual([a["name"] for a in found["automations"]], ["Deploy canary"])
        self.assertIsNone(found["next_offset"])

        # State filter finds active / paused / unmigrated accurately
        active = await self.service.listing(self.grant, limit=10, offset=0, shared_library=True, state="active")
        self.assertEqual([a["name"] for a in active["automations"]], ["Deploy canary"])

        paused = await self.service.listing(self.grant, limit=10, offset=0, shared_library=True, state="paused")
        self.assertEqual([a["name"] for a in paused["automations"]], ["Nightly backup"])

        # Owner-only library never exposes user-2's "Deploy secret"
        private_search = await self.service.listing(self.grant, limit=10, offset=0, shared_library=False, q="deploy")
        self.assertEqual([a["name"] for a in private_search["automations"]], ["Deploy canary"])


class SkillInvocationsStandaloneSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_standalone_filters_before_page_and_ranks_exact_matches(self):
        rows = [
            {"id": "1", "name": "needle", "description": "Exact", "scope": "personal",
             "reference": "personal:needle", "icon": "sparkles"},
            {"id": "2", "name": "a-needle", "description": "Partial name", "scope": "personal",
             "reference": "personal:a-needle", "icon": "sparkles"},
            {"id": "3", "name": "a-guide", "description": "Mentions personal:needle", "scope": "shared",
             "reference": "shared:a-guide", "icon": "sparkles"},
            {"id": "4", "name": "special%_name", "description": "Literal specials", "scope": "personal",
             "reference": "personal:special%_name", "icon": "sparkles"},
        ]
        invocations = SkillInvocations(SimpleNamespace(product_skill_catalog=None))
        invocations.native_rows = AsyncMock(return_value=rows)
        user = SimpleNamespace(id="user-1")

        first = await invocations.listing(user, shared=False, offset=0, limit=1)
        self.assertEqual(first["skills"][0]["reference"], "shared:a-guide")
        found = await invocations.listing(user, shared=False, offset=0, limit=1, q="NEEDLE")
        self.assertEqual([row["name"] for row in found["skills"]], ["needle"])
        self.assertEqual(found["next_offset"], 1)
        scoped = await invocations.listing(user, shared=False, offset=0, limit=10, q="personal:needle")
        self.assertEqual([row["name"] for row in scoped["skills"]], ["needle", "a-guide"])
        special = await invocations.listing(user, shared=False, offset=0, limit=10, q="special%_name")
        self.assertEqual([row["name"] for row in special["skills"]], ["special%_name"])

        with self.assertRaises(HTTPException) as rejected:
            await invocations.listing(user, shared=False, offset=MAX_SKILL_OFFSET + 1, limit=100)
        self.assertEqual(rejected.exception.status_code, 422)
