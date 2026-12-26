"""Tests for transactional agent graph revision rollback."""

import copy
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from test_graph_historical_integrity import OLD_GRAPH

from taskonaut.agent_graph_contracts import AgentGraphDefinition
from taskonaut.agent_graph_models import (
    AgentGraphDraft,
    AgentGraphPublication,
    AgentGraphRevision,
)
from taskonaut.agent_graph_rollback import rollback_revision
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.inference_routes import InferenceRoute
from taskonaut.models import Base, User


class AgentGraphRollbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)
        route = InferenceRoute(alias="test", model="test", transport="litellm")
        self.database = SimpleNamespace(
            sessions=self.sessions,
            settings=SimpleNamespace(postgres_url="", model_request_limit=100, route_for=lambda _alias: route),
            security=None,
            swarms=SimpleNamespace(member=AsyncMock(return_value=None)),
        )
        self.graphs = AgentGraphs(self.database)
        self.database.graphs = self.graphs
        self.graphs.confirm_models = AsyncMock()
        self.admin = User(id="u-admin", username="admin", display_name="Admin", password="x", role="admin", enabled=True)
        self.editor = User(id="u-editor", username="editor", display_name="Editor", password="x", role="member", enabled=True)
        self.stranger = User(id="u-stranger", username="stranger", display_name="Stranger", password="x", role="member", enabled=True)
        async with self.sessions.begin() as db:
            db.add_all([self.admin, self.editor, self.stranger])

    async def asyncTearDown(self) -> None:
        await self.engine.dispose()

    async def _seed_two_revisions(self) -> tuple[AgentGraphDefinition, AgentGraphDefinition]:
        v1 = AgentGraphDefinition.model_validate(copy.deepcopy(OLD_GRAPH))
        v2_data = copy.deepcopy(OLD_GRAPH)
        v2_data["name"] = "Updated v2"
        v2_data["nodes"][0]["label"] = "Step v2"
        v2 = AgentGraphDefinition.model_validate(v2_data)

        draft1 = await self.graphs.save(v1, 0, self.admin)
        await self.graphs.publish(v1.id, draft1.version, self.admin)

        async with self.sessions.begin() as db:
            row = await db.get(AgentGraphDraft, v1.id)
            assert row is not None
            scope = self.graphs.ownership(row).model_copy(update={"editor_ids": (self.editor.id,), "visibility": "shared"})
            row.document = AgentGraphDraft.encode(row.definition, scope.model_dump())

        draft2 = await self.graphs.save(v2, draft1.version + 1, self.admin)
        await self.graphs.publish(v2.id, draft2.version, self.admin)
        return v1, v2

    async def test_rollback_to_draft_preserves_publication_and_revisions(self) -> None:
        v1, v2 = await self._seed_two_revisions()
        async with self.sessions.begin() as db:
            current_draft = await db.get(AgentGraphDraft, v1.id)
            assert current_draft is not None
            result = await rollback_revision(
                self.graphs,
                db,
                self.editor,
                v1.id,
                1,
                expected_version=current_draft.version,
                publish=False,
            )
        self.assertIsNone(result.publication)
        self.assertEqual(result.restored_from.revision, 1)
        self.assertEqual(result.draft.definition.name, v1.name)
        self.assertEqual(result.draft.published_revision, 2)

        async with self.sessions() as db:
            pub = await db.get(AgentGraphPublication, v1.id)
            assert pub is not None
            self.assertEqual(pub.revision, 2)
            self.assertEqual(AgentGraphDefinition.model_validate_json(pub.definition).name, v2.name)

    async def test_rollback_and_publish_creates_new_immutable_revision(self) -> None:
        v1, _ = await self._seed_two_revisions()
        async with self.sessions.begin() as db:
            current_draft = await db.get(AgentGraphDraft, v1.id)
            assert current_draft is not None
            result = await rollback_revision(
                self.graphs,
                db,
                self.admin,
                v1.id,
                1,
                expected_version=current_draft.version,
                publish=True,
            )
        assert result.publication is not None
        self.assertEqual(result.publication.graph.revision, 3)
        self.assertEqual(result.publication.definition.name, v1.name)
        self.assertEqual(result.draft.published_revision, 2)  # snapshot before publish inside tx

        async with self.sessions() as db:
            pub = await db.get(AgentGraphPublication, v1.id)
            assert pub is not None
            self.assertEqual(pub.revision, 3)
            retained_count = await db.scalar(
                select(func.count()).select_from(AgentGraphRevision).where(AgentGraphRevision.graph_id == v1.id),
            )
            self.assertEqual(retained_count, 2)

    async def test_editor_cannot_rollback_and_publish(self) -> None:
        v1, _ = await self._seed_two_revisions()
        async with self.sessions.begin() as db:
            current_draft = await db.get(AgentGraphDraft, v1.id)
            assert current_draft is not None
            with self.assertRaises(HTTPException) as ctx:
                await rollback_revision(
                    self.graphs,
                    db,
                    self.editor,
                    v1.id,
                    1,
                    expected_version=current_draft.version,
                    publish=True,
                )
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_stale_expected_version_conflicts(self) -> None:
        v1, _ = await self._seed_two_revisions()
        async with self.sessions.begin() as db:
            with self.assertRaises(HTTPException) as ctx:
                await rollback_revision(
                    self.graphs,
                    db,
                    self.admin,
                    v1.id,
                    1,
                    expected_version=1,
                    publish=False,
                )
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_stranger_cannot_rollback(self) -> None:
        v1, _ = await self._seed_two_revisions()
        async with self.sessions.begin() as db:
            current_draft = await db.get(AgentGraphDraft, v1.id)
            assert current_draft is not None
            with self.assertRaises(HTTPException) as ctx:
                await rollback_revision(
                    self.graphs,
                    db,
                    self.stranger,
                    v1.id,
                    1,
                    expected_version=current_draft.version,
                    publish=False,
                )
        self.assertEqual(ctx.exception.status_code, 403)
