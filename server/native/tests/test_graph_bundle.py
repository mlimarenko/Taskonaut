"""Multi-process bundle export, preflight preview, and import contracts."""

import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_graph_historical_integrity import OLD_GRAPH, historical_digest

from taskonaut.agent_graph_api import routes
from taskonaut.agent_graph_contracts import (
    MAX_GRAPH_BUNDLE_REQUEST_BYTES,
    persisted_content_digest,
)
from taskonaut.agent_graph_models import (
    AgentGraphDraft,
    AgentGraphPublication,
    AgentGraphRevision,
)
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import Base, User
from taskonaut.product_automation_models import ProductAutomationOccurrence


def portable(graph: dict) -> dict:
    return {"definition": graph, "digest": persisted_content_digest(json.dumps(graph))}


def graph_def(graph_id: str, name: str, **extra) -> dict:
    base = copy.deepcopy(OLD_GRAPH)
    base["id"] = graph_id
    base["name"] = name
    base.update(extra)
    return base


def parent_with_subworkflow(graph_id: str, name: str, child_id: str, child_rev: int = 1) -> dict:
    return graph_def(
        graph_id,
        name,
        entry_node_id="sub",
        nodes=[{
            "kind": "subworkflow",
            "id": "sub",
            "label": "Run child",
            "graph_id": child_id,
            "revision": child_rev,
            "outputs": ["results"],
            "outcomes": ["done", "failed"],
            "success_outcome": "done",
            "failure_outcome": "failed",
            "terminal_maps": {"end": {"outcome": "success", "outputs": []}},
        }],
        edges=[
            {"id": "ok", "source_node_id": "sub", "on_outcome": "done", "target_node_id": None},
            {"id": "fail", "source_node_id": "sub", "on_outcome": "failed", "target_node_id": None},
        ],
    )


class GraphBundleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        assert ProductAutomationOccurrence.__table__ is not None
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        self.admin = User(
            id="admin", username="admin", display_name="Admin",
            password="unused", role="admin", enabled=True,
        )
        self.member = User(
            id="member", username="member", display_name="Member",
            password="unused", role="member", enabled=True,
        )
        self.actor = self.admin
        route = InferenceRoute(alias="test", model="test", transport="litellm")
        settings = SimpleNamespace(model_request_limit=100, route_for=lambda alias: route)
        database = SimpleNamespace(
            sessions=self.sessions,
            settings=settings,
            allowed_session=AsyncMock(),
            swarms=SimpleNamespace(member=AsyncMock(return_value=None)),
        )
        database.graphs = AgentGraphs(database)
        self.database = database
        self.graphs = database.graphs

        async with self.sessions.begin() as db:
            db.add_all([self.admin, self.member])

        async def actor():
            return self.actor

        app = FastAPI()
        app.include_router(routes(SimpleNamespace(database=database, settings=settings), actor))
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    async def asyncTearDown(self):
        await self.client.aclose()
        await self.engine.dispose()

    async def _seed_graph(
        self, definition: dict, *, published: bool = True, owner: User | None = None,
        visibility: str | None = None,
    ) -> None:
        raw = json.dumps(definition)
        user = owner or self.admin
        ownership = {
            "owner_id": user.id,
            "last_editor_id": user.id,
            "visibility": visibility or ("shared" if user.role == "admin" else "private"),
            "viewer_ids": [],
            "editor_ids": [],
        }
        async with self.sessions.begin() as db:
            db.add(AgentGraphDraft(
                id=definition["id"],
                version=1,
                document=AgentGraphDraft.encode(raw, ownership),
                published_revision=1 if published else None,
            ))
            if published:
                db.add(AgentGraphPublication(
                    graph_id=definition["id"],
                    revision=1,
                    definition=raw,
                    digest=historical_digest(definition),
                    author_id=user.id,
                ))

    async def test_export_bundle_sources_dependencies_and_skips(self):
        child = graph_def("child", "Child", internal=True)
        parent = parent_with_subworkflow("parent", "Parent", "child", child_rev=1)
        draft_only = graph_def("draft_only", "Draft Only")
        archived = graph_def("archived", "Archived", retired=True)
        await self._seed_graph(child, published=True)
        await self._seed_graph(parent, published=True)
        await self._seed_graph(draft_only, published=False)
        await self._seed_graph(archived, published=True)

        # Published scope pulls internal subworkflow dependency before parent and skips draft-only.
        resp = await self.client.post("/api/settings/agent-graphs/export", json={
            "graph_ids": [],
            "source": "published",
            "include_dependencies": True,
            "include_internal": False,
            "include_archived": False,
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        bundle = resp.json()
        self.assertEqual(bundle["format"], "taskonaut-process-bundle")
        self.assertEqual(bundle["version"], 1)
        self.assertEqual([item["graph_id"] for item in bundle["processes"]], ["child", "parent"])
        self.assertTrue(bundle["processes"][0]["dependency"])
        self.assertFalse(bundle["processes"][1]["dependency"])
        self.assertEqual(
            [(s["graph_id"], s["reason"]) for s in bundle["skipped"]],
            [("draft_only", "no_publication")],
        )

        # Explicit selection without dependencies exports only parent.
        only_parent = await self.client.post("/api/settings/agent-graphs/export", json={
            "graph_ids": ["parent"],
            "source": "published",
            "include_dependencies": False,
        })
        self.assertEqual(only_parent.status_code, 200, only_parent.text)
        self.assertEqual([item["graph_id"] for item in only_parent.json()["processes"]], ["parent"])

        # Explicit selection reports archived skip when include_archived is false.
        explicit_archived = await self.client.post("/api/settings/agent-graphs/export", json={
            "graph_ids": ["parent", "archived"],
            "source": "published",
            "include_dependencies": False,
            "include_archived": False,
        })
        self.assertEqual(explicit_archived.status_code, 200, explicit_archived.text)
        self.assertEqual(
            [(s["graph_id"], s["reason"]) for s in explicit_archived.json()["skipped"]],
            [("archived", "archived")],
        )

        # Latest includes draft-only as source=draft.
        latest = await self.client.post("/api/settings/agent-graphs/export", json={
            "graph_ids": ["draft_only", "parent"],
            "source": "latest",
            "include_dependencies": False,
        })
        self.assertEqual(latest.status_code, 200, latest.text)
        by_id = {item["graph_id"]: item for item in latest.json()["processes"]}
        self.assertEqual(by_id["draft_only"]["source"], "draft")
        self.assertIsNone(by_id["draft_only"]["revision"])
        self.assertEqual(by_id["parent"]["source"], "published")
        self.assertEqual(by_id["parent"]["revision"], 1)

        # Draft source returns updated draft bytes rather than published rev 1.
        updated_parent = {**parent, "name": "Parent Edited"}
        save = await self.client.put("/api/settings/agent-graphs/parent", json={
            "expected_version": 1, "definition": updated_parent,
        })
        self.assertEqual(save.status_code, 200, save.text)
        draft_export = await self.client.post("/api/settings/agent-graphs/export", json={
            "graph_ids": ["parent"],
            "source": "draft",
            "include_dependencies": False,
        })
        self.assertEqual(draft_export.status_code, 200, draft_export.text)
        exported_parent = draft_export.json()["processes"][0]
        self.assertEqual(exported_parent["source"], "draft")
        self.assertEqual(exported_parent["name"], "Parent Edited")

        # Admin opting into internal + archived gets everything.
        everything = await self.client.post("/api/settings/agent-graphs/export", json={
            "graph_ids": [],
            "source": "latest",
            "include_dependencies": False,
            "include_internal": True,
            "include_archived": True,
        })
        self.assertEqual(everything.status_code, 200, everything.text)
        self.assertEqual(
            {item["graph_id"] for item in everything.json()["processes"]},
            {"child", "parent", "draft_only", "archived"},
        )

    async def test_export_bundle_enforces_access_for_non_admin(self):
        mine = graph_def("mine", "Mine")
        secret = graph_def("secret", "Secret")
        internal_proc = graph_def("internal_proc", "Internal", internal=True)
        await self._seed_graph(mine, owner=self.member, visibility="private")
        await self._seed_graph(secret, owner=self.admin, visibility="private")
        await self._seed_graph(internal_proc, owner=self.admin, visibility="shared")

        self.actor = self.member
        resp = await self.client.post("/api/settings/agent-graphs/export", json={
            "graph_ids": [],
            "source": "latest",
            "include_internal": True,
            "include_archived": True,
        })
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual([item["graph_id"] for item in resp.json()["processes"]], ["mine"])

        for forbidden in ("secret", "internal_proc"):
            denied = await self.client.post("/api/settings/agent-graphs/export", json={
                "graph_ids": [forbidden],
                "source": "latest",
                "include_internal": True,
            })
            self.assertEqual(denied.status_code, 403, denied.text)

    async def test_preview_and_import_bundle_dependency_order_and_publish(self):
        child = graph_def("child", "Child")
        parent = parent_with_subworkflow("parent", "Parent", "child", child_rev=1)
        await self._seed_graph(child, published=True)
        await self._seed_graph(parent, published=True)
        exported = await self.client.post("/api/settings/agent-graphs/export", json={
            "graph_ids": ["parent"],
            "source": "published",
            "include_dependencies": True,
        })
        self.assertEqual(exported.status_code, 200, exported.text)
        bundle = exported.json()
        # Reverse order on purpose to verify topological ordering during preview & apply.
        bundle["processes"] = list(reversed(bundle["processes"]))

        async with self.sessions.begin() as db:
            await db.execute(delete(AgentGraphPublication))
            await db.execute(delete(AgentGraphRevision))
            await db.execute(delete(AgentGraphDraft))

        preview = await self.client.post("/api/settings/agent-graphs/import/preview", json={
            "document": bundle,
            "mode": "upsert",
            "publish": False,
        })
        self.assertEqual(preview.status_code, 200, preview.text)
        pdata = preview.json()
        self.assertEqual(pdata["format"], "bundle")
        self.assertEqual([i["graph_id"] for i in pdata["items"]], ["child", "parent"])
        self.assertEqual((pdata["create_count"], pdata["error_count"]), (2, 0))
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphDraft)), 0)

        applied = await self.client.post("/api/settings/agent-graphs/import/bundle", json={
            "document": bundle,
            "mode": "upsert",
            "publish": True,
            "selected_graph_ids": ["child", "parent"],
            "expected_versions": {"child": 0, "parent": 0},
        })
        self.assertEqual(applied.status_code, 200, applied.text)
        receipt = applied.json()
        self.assertEqual(
            (receipt["created_count"], receipt["published_count"], receipt["failed_count"]),
            (2, 2, 0),
        )
        self.assertEqual([i["target_graph_id"] for i in receipt["items"]], ["child", "parent"])
        self.assertEqual([i["published_revision"] for i in receipt["items"]], [1, 1])

    async def test_import_bundle_single_modes_copy_and_conflict_guard(self):
        existing = graph_def("existing", "Existing")
        fresh = graph_def("fresh", "Fresh")
        bad = graph_def("bad", "Bad")
        bad["nodes"][0]["tools"] = [{"kind": "connector", "operation": "missing_tool"}]
        await self._seed_graph(existing, published=False)

        # Single GraphPortable works in preview & import.
        single_preview = await self.client.post("/api/settings/agent-graphs/import/preview", json={
            "document": portable(fresh),
            "mode": "upsert",
        })
        self.assertEqual(single_preview.status_code, 200, single_preview.text)
        self.assertEqual(single_preview.json()["format"], "single")
        self.assertEqual(single_preview.json()["items"][0]["action"], "create")

        bundle = {
            "format": "taskonaut-process-bundle",
            "version": 1,
            "exported_at": "2026-12-21T00:00:00+00:00",
            "processes": [
                {"graph_id": "existing", "name": "Existing", "source": "draft", "revision": None, "dependency": False, "document": portable(graph_def("existing", "Existing Updated"))},
                {"graph_id": "fresh", "name": "Fresh", "source": "draft", "revision": None, "dependency": False, "document": portable(fresh)},
                {"graph_id": "bad", "name": "Bad", "source": "draft", "revision": None, "dependency": False, "document": portable(bad)},
            ],
            "skipped": [],
        }

        # Preview catches invalid authoring rule without mutating DB.
        create_preview = await self.client.post("/api/settings/agent-graphs/import/preview", json={
            "document": bundle,
            "mode": "create",
        })
        self.assertEqual(create_preview.status_code, 200, create_preview.text)
        actions = {i["graph_id"]: i["action"] for i in create_preview.json()["items"]}
        self.assertEqual(actions, {"existing": "skip", "fresh": "create", "bad": "error"})

        # Stale expected_version fails only existing while fresh still creates.
        apply_conflict = await self.client.post("/api/settings/agent-graphs/import/bundle", json={
            "document": bundle,
            "mode": "upsert",
            "selected_graph_ids": ["existing", "fresh"],
            "expected_versions": {"existing": 9, "fresh": 0},
        })
        self.assertEqual(apply_conflict.status_code, 200, apply_conflict.text)
        statuses = {i["graph_id"]: i for i in apply_conflict.json()["items"]}
        self.assertEqual(statuses["existing"]["status"], "failed")
        self.assertIn("changed", statuses["existing"]["error"])
        self.assertEqual(statuses["fresh"]["status"], "created")

        # Update mode skips unknown ID and updates existing.
        update_bundle = {
            **bundle,
            "processes": [
                bundle["processes"][0],
                {"graph_id": "missing", "name": "Missing", "source": "draft", "revision": None, "dependency": False, "document": portable(graph_def("missing", "Missing"))},
            ],
        }
        updated = await self.client.post("/api/settings/agent-graphs/import/bundle", json={
            "document": update_bundle,
            "mode": "update",
            "expected_versions": {"existing": 1},
        })
        self.assertEqual(updated.status_code, 200, updated.text)
        upd_statuses = {i["graph_id"]: i["status"] for i in updated.json()["items"]}
        self.assertEqual(upd_statuses, {"existing": "updated", "missing": "skipped"})

        # Copy mode creates a new ID and leaves existing untouched.
        copied = await self.client.post("/api/settings/agent-graphs/import/bundle", json={
            "document": portable(existing),
            "mode": "copy",
        })
        self.assertEqual(copied.status_code, 200, copied.text)
        copy_item = copied.json()["items"][0]
        self.assertEqual(copy_item["status"], "copied")
        self.assertNotEqual(copy_item["target_graph_id"], "existing")

    async def test_bundle_import_route_rejects_duplicates_and_oversized_body(self):
        payload = json.dumps({
            "mode": "upsert",
            "document": portable(graph_def("dup", "Dup")),
        })
        duplicate = payload.replace('"mode": "upsert"', '"mode": "create", "mode": "upsert"')
        headers = {"Content-Type": "application/json"}
        for path in ("/api/settings/agent-graphs/import/preview", "/api/settings/agent-graphs/import/bundle"):
            resp = await self.client.post(path, content=duplicate, headers=headers)
            self.assertEqual(resp.status_code, 422, resp.text)
            self.assertIn("unambiguous", resp.text)
        oversized = await self.client.post(
            "/api/settings/agent-graphs/import/bundle",
            content=b" " * (MAX_GRAPH_BUNDLE_REQUEST_BYTES + 1),
            headers=headers,
        )
        self.assertEqual(oversized.status_code, 413)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(func.count()).select_from(AgentGraphDraft)), 0)
