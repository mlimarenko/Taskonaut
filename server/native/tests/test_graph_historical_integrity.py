"""Historical graph authority remains valid through the native service."""

import hashlib
import json
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from taskonaut.agent_graph_contracts import AgentGraphDefinition, GraphReference, NodeResult
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphDraft,
    AgentGraphPublication,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.contracts import RunScope
from taskonaut.models import Base, Turn, User
from taskonaut.product_automation_models import ProductAutomationOccurrence

OLD_NODE = {
    "id": "worker",
    "label": "Worker",
    "selection": {"model": "test", "effort": None},
    "instructions": "",
    "tools": [],
    "outcomes": ["done"],
    "limits": {"visits": 16, "inference_requests": 32, "deadline_seconds": 900},
}
OLD_GRAPH = {
    "id": "example",
    "name": "Example",
    "entry_node_id": "worker",
    "nodes": [OLD_NODE],
    "edges": [{"id": "end", "source_node_id": "worker", "on_outcome": "done", "target_node_id": None}],
    "limits": {
        "visits": 32,
        "transitions": 32,
        "model_steps": 100,
        "inference_requests": 100,
        "tool_calls": 256,
        "deadline_seconds": 3600,
    },
    "allow_entry_override": False,
    "system_policy": "native-v1",
}
OLD_RESULT = {"outcome": "done", "summary": "Finished", "artifacts": []}
BASE_NODE = {**OLD_NODE, "kind": "agent", "inputs": {}, "outputs": []}
BASE_GRAPH = {**OLD_GRAPH, "nodes": [BASE_NODE]}
BASE_RESULT = {**OLD_RESULT, "data": {}, "error": None}
ROUTES = '{"worker":"route"}'
PUBLICATION_DIGEST = "dc415bfa58ecbc74cfadc54b77be71e8b1902f84b90c52038f0504e422d25baa"
POLICY_DIGEST = "e6848c963e5a5689bed3123d571bd270ff1400b3831dbf62653fda86efae3d84"
MANIFEST_DIGEST = "bf9d80defb55593551498ac63cc03672318c98445c6cb523bb0b4a488df0d29c"
OUTPUT_DIGEST = "86cff7d3699b2db9dd3205c1ce6542b448f2f498d83ea052d81a86229543b0d8"


def historical_digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class HistoricalIntegrityTests(unittest.IsolatedAsyncioTestCase):
    async def test_published_fallback_without_effort_keeps_its_pinned_digests(self):
        historical = {**BASE_GRAPH, "nodes": [{**BASE_NODE, "fallback_model": "reserve"}]}
        raw = json.dumps(historical, sort_keys=True, separators=(",", ":"))
        parsed = AgentGraphDefinition.model_validate_json(raw)
        self.assertNotIn("fallback_effort", parsed.model_dump(mode="json")["nodes"][0])
        self.assertEqual(historical_digest(json.loads(raw)), "58ef50c067606f0d8bdb1c296406ca95cbd5d1c420a14642658de34358b5eca9")
        self.assertEqual(
            AgentGraphs.manifest_digest(parsed, ROUTES, serialized=raw),
            "8d58e859d1f3a87df1ce0a46d94bbc4a0e3aa2d09dd8cf66b03ec0397c72590b",
        )
        self.assertEqual(parsed.node("worker").model_selections()[1].effort, None)

    async def asyncSetUp(self):
        assert ProductAutomationOccurrence.__table__ is not None
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        self.route = SimpleNamespace(authority_identity="route", protocol="responses", decision_bound=None, authorize=lambda role: None)
        self.database = SimpleNamespace(
            sessions=self.sessions,
            settings=SimpleNamespace(route_for=lambda alias: self.route),
            security=SimpleNamespace(seal=lambda value: value, unseal=lambda value: value.encode()),
            authorize_scope=AsyncMock(),
        )
        self.graphs = AgentGraphs(self.database)
        self.objects = SimpleNamespace(put=AsyncMock(return_value="conversation"))
        self.conversation = ConversationTypeAdapter.dump_json(Conversation()).decode()

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def seed(self, *, definition=None, manifest=None, output=None, settled=False, base=False):
        original_graph = BASE_GRAPH if base else OLD_GRAPH
        original_result = BASE_RESULT if base else OLD_RESULT
        graph_text = json.dumps(original_graph)
        async with self.sessions.begin() as db:
            db.add(
                User(
                    id="actor",
                    username="actor",
                    display_name="Actor",
                    password="unused",
                    role="admin",
                    enabled=True,
                )
            )
            db.add(
                Turn(
                    id="turn",
                    session_id="session",
                    actor_id="actor",
                    request_key="turn",
                    request_fingerprint="f",
                    prompt="fixture",
                    model="test",
                    status="completed" if settled else "running",
                    workflow_id="workflow",
                )
            )
            db.add(AgentGraphDraft(id="example", version=1, definition=graph_text, published_revision=1))
            db.add(
                AgentGraphPublication(
                    graph_id="example",
                    revision=1,
                    definition=definition
                    if isinstance(definition, str)
                    else json.dumps(definition or original_graph),
                    digest=historical_digest(original_graph),
                    author_id="actor",
                )
            )
            db.add(
                AgentGraphAdmission(
                    turn_id="turn",
                    root_turn_id="turn",
                    graph_id="example",
                    revision=1,
                    revision_digest=historical_digest(original_graph),
                    manifest=manifest
                    if isinstance(manifest, str)
                    else json.dumps(manifest or original_graph),
                    routes=ROUTES,
                    manifest_digest=historical_digest([original_graph, json.loads(ROUTES)]),
                    deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
                )
            )
            db.add(
                AgentGraphRun(
                    turn_id="turn",
                    node_id="worker",
                    visit=1,
                    transitions=int(settled),
                    state="completed" if settled else "active",
                )
            )
            db.add(
                AgentGraphVisit(
                    turn_id="turn",
                    ordinal=1,
                    node_id="worker",
                    started_at=datetime.now(UTC).isoformat(),
                    output=json.dumps(output or original_result) if settled else None,
                    output_digest=historical_digest(original_result) if settled else None,
                    conversation_ref="conversation" if settled else None,
                )
            )

    async def scope(self):
        async with self.sessions() as db:
            binding, _ = await self.graphs.binding(db, "turn")
        return RunScope(session_id="session", turn_id="turn", actor_id="actor", model="test", graph=binding)

    async def check_historical_consumers(self, base):
        await self.seed(base=base)
        original = BASE_GRAPH if base else OLD_GRAPH
        async with self.sessions() as db:
            revision = await self.graphs.published(db, GraphReference(id="example", revision=1))
            manifest = AgentGraphDefinition.model_validate(original)
            identity = await self.graphs.steering_identity(db, "turn")
            self.assertEqual(identity[:3], ("example", 1, revision.digest))
            self.assertTrue(await self.graphs.matches_request(db, "turn", revision, manifest))
            self.assertTrue(await self.graphs.compatible_steering(db, "turn", "turn"))
            reference, selection, parameters = await self.graphs.inherited(db, "turn")
            self.assertEqual((reference.id, reference.revision, selection, parameters), ("example", 1, None, {}))
            receipt = await self.graphs.launch(db, "turn")
            self.assertEqual(receipt.policy_digest, historical_digest(BASE_NODE if base else OLD_NODE))
            self.assertEqual(receipt.manifest_digest, identity[3])

    async def test_pretyped_historical_consumers(self):
        await self.check_historical_consumers(False)

    async def test_base_historical_consumers(self):
        await self.check_historical_consumers(True)

    async def test_historical_publication_and_active_authority(self):
        await self.seed()
        async with self.sessions() as db:
            row = await self.graphs.published(db, GraphReference(id="example", revision=1))
            binding, node = await self.graphs.binding(db, "turn")
            scope = RunScope(
                session_id="session", turn_id="turn", actor_id="actor", model="test", graph=binding
            )
            authorized = await self.graphs.authorize(db, scope)
        self.assertEqual(historical_digest(OLD_GRAPH), PUBLICATION_DIGEST)
        self.assertEqual(historical_digest(OLD_NODE), POLICY_DIGEST)
        self.assertEqual(historical_digest([OLD_GRAPH, json.loads(ROUTES)]), MANIFEST_DIGEST)
        self.assertEqual(historical_digest(OLD_RESULT), OUTPUT_DIGEST)
        self.assertEqual(row.digest, PUBLICATION_DIGEST)
        self.assertEqual(binding.policy_digest, POLICY_DIGEST)
        self.assertEqual((node.id, authorized.id), ("worker", "worker"))

    async def test_historical_settlement_retry(self):
        await self.seed(settled=True)
        scope = await self.scope()
        self.assertTrue(
            await self.graphs.complete(
                scope, NodeResult.model_validate(OLD_RESULT), self.conversation, self.objects
            )
        )
        with self.assertRaises(PermissionError):
            await self.graphs.complete(
                scope, NodeResult(outcome="done", summary="Altered"), self.conversation, self.objects
            )

    async def test_base_publication_and_active_authority(self):
        await self.seed(base=True)
        async with self.sessions() as db:
            row = await self.graphs.published(db, GraphReference(id="example", revision=1))
            binding, node = await self.graphs.binding(db, "turn")
            scope = RunScope(
                session_id="session", turn_id="turn", actor_id="actor", model="test", graph=binding
            )
            authorized = await self.graphs.authorize(db, scope)
        self.assertEqual(row.digest, historical_digest(BASE_GRAPH))
        self.assertEqual(binding.policy_digest, historical_digest(BASE_NODE))
        self.assertEqual((node.id, authorized.id), ("worker", "worker"))

    async def test_base_settlement_retry(self):
        await self.seed(base=True, settled=True)
        scope = await self.scope()
        self.assertTrue(
            await self.graphs.complete(
                scope, NodeResult.model_validate(BASE_RESULT), self.conversation, self.objects
            )
        )
        with self.assertRaises(PermissionError):
            await self.graphs.complete(
                scope, NodeResult(outcome="done", summary="Altered"), self.conversation, self.objects
            )

    async def test_tampered_base_publication_is_rejected(self):
        await self.seed(base=True, definition={**BASE_GRAPH, "name": "Tampered"})
        async with self.sessions() as db:
            with self.assertRaises(PermissionError):
                await self.graphs.published(db, GraphReference(id="example", revision=1))

    async def test_tampered_base_manifest_is_rejected(self):
        await self.seed(base=True, manifest={**BASE_GRAPH, "name": "Tampered"})
        async with self.sessions() as db:
            with self.assertRaises(PermissionError):
                await self.graphs.binding(db, "turn")

    async def test_tampered_base_output_is_rejected(self):
        await self.seed(base=True, settled=True, output={**BASE_RESULT, "summary": "Tampered"})
        scope = await self.scope()
        with self.assertRaises(PermissionError):
            await self.graphs.complete(
                scope, NodeResult.model_validate(BASE_RESULT), self.conversation, self.objects
            )

    async def test_tampered_publication_is_rejected(self):
        await self.seed(definition={**OLD_GRAPH, "name": "Tampered"})
        async with self.sessions() as db:
            with self.assertRaises(PermissionError):
                await self.graphs.published(db, GraphReference(id="example", revision=1))

    async def test_tampered_manifest_is_rejected(self):
        await self.seed(manifest={**OLD_GRAPH, "name": "Tampered"})
        async with self.sessions() as db:
            with self.assertRaises(PermissionError):
                await self.graphs.binding(db, "turn")

    async def test_ambiguous_manifest_is_rejected(self):
        raw = json.dumps(OLD_GRAPH).replace('"name": "Example"', '"name": "Tampered", "name": "Example"')
        await self.seed(manifest=raw)
        async with self.sessions() as db:
            with self.assertRaises((PermissionError, ValueError)):
                await self.graphs.binding(db, "turn")

    async def test_tampered_stored_output_is_rejected(self):
        await self.seed(settled=True, output={**OLD_RESULT, "summary": "Tampered"})
        scope = await self.scope()
        with self.assertRaises(PermissionError):
            await self.graphs.complete(
                scope, NodeResult.model_validate(OLD_RESULT), self.conversation, self.objects
            )
