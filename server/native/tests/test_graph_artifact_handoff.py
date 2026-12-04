import base64
import hashlib
import tempfile
import unittest
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from cryptography.fernet import Fernet
from fastapi import HTTPException
from pydantic_ai import FunctionToolCallEvent, FunctionToolResultEvent, ToolDefinition
from pydantic_ai.messages import ToolCallPart, ToolReturnPart
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.api.common.v1 import Payload
from test_graph_execution_guard import branching

from taskonaut.agent_graph_artifacts import (
    MAX_GRAPH_FILE_BYTES,
    describe_inputs,
    read_scoped_file,
    record_artifact_creation,
)
from taskonaut.agent_graph_contracts import (
    BuiltinToolRef,
    GraphBinding,
    GraphReference,
    NodeResult,
    persisted_content_digest,
)
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphVisit
from taskonaut.agent_graph_runtime import permits
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.artifacts import artifact_capability
from taskonaut.contracts import PreparedTurn
from taskonaut.models import Artifact, Event, Session, Turn
from taskonaut.presentation import public_event
from taskonaut.security import Security as RealSecurity
from taskonaut.storage import EncryptedPayloadCodec, ObjectStore


@dataclass
class Scope:
    graph: object
    session_id: str = "session"
    turn_id: str = "root"
    model: str = "model"
    history_segment: int = 0


class Security:
    def seal(self, value):
        return value

    def unseal(self, value):
        return value.encode() if isinstance(value, str) else value


class GraphArtifactHandoffTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            for table in (Artifact.__table__, Event.__table__, AgentGraphVisit.__table__, Turn.__table__):
                await connection.run_sync(lambda sync, table=table: table.create(sync))
        self.sessions = async_sessionmaker(engine, expire_on_commit=False)
        self.database = SimpleNamespace(security=Security())
        self.graphs = AgentGraphs(self.database)
        self.graphs.node_prompt = AsyncMock(return_value="")
        self.producer = SimpleNamespace(id="producer", outcomes=("done",))
        self.binding = GraphBinding(
            run_id="root", graph=GraphReference(id="example", revision=1),
            revision_digest="a" * 64, manifest_digest="b" * 64, node_id="consumer",
            selection=None, visit=4, policy_digest="c" * 64, invocation_id=None,
        )
        self.admission = AgentGraphAdmission(
            turn_id="root", root_turn_id="root", graph_id="example", revision=1,
            revision_digest="a" * 64, manifest="{}", routes="{}",
            manifest_digest="b" * 64, deadline="2099-01-01T00:00:00+00:00",
        )
        self.scope = Scope(graph=self.binding)
        self.outputs = [
            SimpleNamespace(id="file", node_id="producer", name="renamed.md", type="file"),
            SimpleNamespace(id="value", node_id="producer", name="not-the-key", type="json"),
        ]
        self.needs = [
            SimpleNamespace(node_id=name, source_node_id="producer", artifact_ids=("file", "value"))
            for name in ("consumer", "other")
        ]
        self.definition = SimpleNamespace(
            artifact_outputs=self.outputs, needs=self.needs, edges=(), nodes=(), node=lambda _: self.producer, uses_dag=True,
        )
        result = NodeResult(outcome="done", summary="done", artifacts=("abc",), data={"file": "abc", "value": False})
        raw = result.model_dump_json()
        self.artifact = Artifact(
            id="abc", session_id="session", turn_id="root", name="original",
            media_type="text/plain", digest="digest", content_hash=hashlib.sha256(b"x").hexdigest(), size=1,
        )
        producer_scope = SimpleNamespace(
            graph=SimpleNamespace(run_id="root", visit=1, node_id="producer", invocation_id=None),
            session_id="session", turn_id="root",
        )
        async with self.sessions.begin() as db:
            db.add(Turn(
                id="root", session_id="session", actor_id="actor", request_key="root",
                request_fingerprint="root", prompt="root", model="model", status="running",
                workflow_id="workflow",
            ))
            db.add(self.artifact)
            db.add(AgentGraphVisit(
                turn_id="root", ordinal=1, node_id="producer", output=raw,
                output_digest=persisted_content_digest(raw),
            ))
            record_artifact_creation(db, self.database, producer_scope, self.artifact)

    async def resolve(self, name="consumer"):
        async with self.sessions() as db:
            return await self.graphs.resolve_node_inputs(
                db, self.scope, SimpleNamespace(id=name, inputs={}), {}, self.definition,
            )

    async def test_nonadjacent_two_consumers_rename_and_false(self):
        expected = {"graph_outputs": {"file": "abc", "value": False}}
        self.assertEqual(await self.resolve(), expected)
        self.assertEqual(await self.resolve("other"), expected)
        self.assertEqual(await self.resolve("unrelated"), {})

    async def test_missing_foreign_duplicate_and_unconfirmed(self):
        self.needs[0].artifact_ids = ("missing",)
        with self.assertRaises(PermissionError):
            await self.resolve()
        self.outputs[0].node_id = "foreign"
        self.needs[0].artifact_ids = ("file",)
        with self.assertRaises(PermissionError):
            await self.resolve()
        self.outputs[0].node_id = "producer"
        self.outputs.append(self.outputs[0])
        with self.assertRaises(PermissionError):
            await self.resolve()
        self.outputs.pop()
        async with self.sessions.begin() as db:
            receipt = await db.get(Event, 1)
            await db.delete(receipt)
        with self.assertRaises(PermissionError):
            await self.resolve()

    async def test_completion_only_requires_actual_producer(self):
        self.needs[0].artifact_ids = ()
        self.assertEqual(await self.resolve(), {})
        self.needs[0].source_node_id = "skipped"
        with self.assertRaises(PermissionError):
            await self.resolve()

    async def test_foreign_file_and_zero_value(self):
        async with self.sessions.begin() as db:
            row = await db.get(Artifact, "abc")
            row.session_id = "foreign"
        with self.assertRaises(PermissionError):
            await self.resolve()
        async with self.sessions.begin() as db:
            row = await db.get(Artifact, "abc")
            row.session_id = "session"
            visit = await db.get(AgentGraphVisit, ("root", 1))
            raw = NodeResult(
                outcome="done", summary="done", artifacts=("abc",), data={"file": "abc", "value": 0},
            ).model_dump_json()
            visit.output, visit.output_digest = raw, persisted_content_digest(raw)
        self.assertEqual((await self.resolve())["graph_outputs"]["value"], 0)

    async def test_result_must_confirm_each_requested_id(self):
        async with self.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("root", 1))
            raw = NodeResult(outcome="done", summary="done", data={"file": "abc"}).model_dump_json()
            visit.output, visit.output_digest = raw, persisted_content_digest(raw)
        with self.assertRaises(PermissionError):
            await self.resolve()
        self.needs[0].artifact_ids = ("value",)
        with self.assertRaises(PermissionError):
            await self.resolve()

    async def test_prepared_consumer_and_scoped_bytes(self):
        consumer = SimpleNamespace(id="consumer", inputs={})
        async with self.sessions.begin() as db:
            db.add(AgentGraphVisit(
                turn_id="root", ordinal=2, node_id="unrelated", next_visit=4,
                output=NodeResult(outcome="done", summary="secret-predecessor").model_dump_json(),
            ))
        self.definition.node = lambda identity: self.producer if identity == "producer" else consumer
        session = SimpleNamespace(workspace=None)
        actual_sessions = self.sessions

        class Wrapped:
            def __init__(self, db):
                self.db = db

            async def get(self, model, key, **kwargs):
                if model is Session:
                    return session
                return await self.db.get(model, key, **kwargs)

            async def scalars(self, statement):
                if statement.column_descriptions[0].get("entity") is Turn:
                    return []
                return await self.db.scalars(statement)

            async def scalar(self, statement):
                return await self.db.scalar(statement)

        class Sessions:
            @asynccontextmanager
            async def begin(self):
                async with actual_sessions.begin() as db:
                    yield Wrapped(db)

            @asynccontextmanager
            async def __call__(self):
                async with actual_sessions() as db:
                    yield Wrapped(db)

        self.database.sessions = Sessions()
        self.database.authorize_scope = AsyncMock()
        self.database.public_conversation = AsyncMock(return_value=None)
        self.database.guidance_order = lambda: Turn.created_at
        self.database.graphs = self.graphs
        self.graphs.definition_for = AsyncMock(return_value=(self.admission, self.definition, {}))
        self.graphs.authorize = AsyncMock(return_value=consumer)
        self.graphs.pin = lambda *_: self.binding
        objects = SimpleNamespace(get=AsyncMock(return_value=b"x"))
        prepared = await self.graphs.begin(PreparedTurn(scope=self.scope, prompt=""), objects)
        self.assertIn('"file": {"id": "file", "name": "renamed.md"', prepared.prompt)
        self.assertIn('"value": false', prepared.prompt)
        self.assertNotIn("Previous node handoff", prepared.prompt)
        self.assertNotIn("secret-predecessor", prepared.prompt)
        tool = artifact_capability(self.database, objects).tools[3]
        result = await tool(SimpleNamespace(deps=prepared.scope), "abc")
        self.assertEqual(base64.b64decode(result["base64"]), b"x")
        with self.assertRaises(PermissionError):
            await read_scoped_file(self.database, objects, prepared.scope, "foreign")
        self.graphs.authorize.return_value = SimpleNamespace(id="unrelated")
        with self.assertRaises(PermissionError):
            await tool(SimpleNamespace(deps=prepared.scope), "abc")
        other = SimpleNamespace(id="other", inputs={})
        self.definition.node = lambda identity: self.producer if identity == "producer" else other
        other_binding = GraphBinding(
            run_id="root", graph=GraphReference(id="example", revision=1),
            revision_digest="a" * 64, manifest_digest="b" * 64, node_id="other",
            selection=None, visit=5, policy_digest="c" * 64, invocation_id=None,
        )
        self.graphs.authorize.return_value = other
        self.graphs.pin = lambda *_: other_binding
        other_prepared = await self.graphs.begin(
            PreparedTurn(scope=replace(self.scope, graph=other_binding), prompt=""), objects,
        )
        self.assertIn('"file": {"id": "file", "name": "renamed.md"', other_prepared.prompt)
        other_result = await tool(SimpleNamespace(deps=other_prepared.scope), "abc")
        self.assertEqual(base64.b64decode(other_result["base64"]), b"x")

    async def test_declared_file_store_to_two_scoped_consumers(self):
        temp = tempfile.TemporaryDirectory(prefix="graph-handoff-")
        self.addCleanup(temp.cleanup)
        security = RealSecurity(Fernet.generate_key())
        settings = SimpleNamespace(data_dir=Path(temp.name), artifact_bucket="")
        objects = ObjectStore(settings, security)
        self.database.security = security
        self.database.sessions = self.sessions
        self.database.authorize_scope = AsyncMock()
        self.database.graphs = self.graphs
        producer = SimpleNamespace(id="writer", outcomes=("done",))
        first = SimpleNamespace(id="first", outcomes=("done",))
        second = SimpleNamespace(id="second", outcomes=("done",))
        nodes = {item.id: item for item in (producer, first, second)}
        definition = SimpleNamespace(
            artifact_outputs=[SimpleNamespace(id="brief", node_id="writer", name="brief.md", type="file")],
            needs=[SimpleNamespace(node_id=name, source_node_id="writer", artifact_ids=("brief",))
                   for name in ("first", "second")],
            nodes=(),
            node=nodes.__getitem__,
        )
        self.graphs.definition_for = AsyncMock(return_value=(None, definition, {}))
        self.graphs.authorize = AsyncMock(side_effect=lambda db, scope: nodes[scope.graph.node_id])
        instructions = describe_inputs(definition, {}, "writer")
        self.assertIn('"id": "brief", "name": "brief.md", "type": "file"', instructions)
        self.assertIn("NodeResult.data[declaration id]", instructions)
        capability = artifact_capability(self.database, objects)
        write, read = capability.tools[2:]
        producer_scope = Scope(graph=SimpleNamespace(run_id="root", visit=10, invocation_id=None, node_id="writer"))
        with self.assertRaises(PermissionError):
            await write(SimpleNamespace(deps=producer_scope), "foreign", "secret")
        with self.assertRaises(ValueError):
            await write(SimpleNamespace(deps=producer_scope), "brief", "x" * (MAX_GRAPH_FILE_BYTES + 1))
        secret = "private producer bytes"
        result = await write(SimpleNamespace(deps=producer_scope), "brief", secret)
        artifact_id = result["id"]
        async with self.sessions.begin() as db:
            row = await db.get(Artifact, artifact_id)
            self.assertNotIn(secret.encode(), (objects.directory / row.digest[:2] / row.digest).read_bytes())
            output = NodeResult(outcome="done", summary="done", artifacts=(artifact_id,), data={"brief": artifact_id})
            raw = output.model_dump_json()
            db.add(AgentGraphVisit(
                turn_id="root", ordinal=10, node_id="writer", output=security.seal(raw),
                output_digest=persisted_content_digest(raw),
            ))
        for ordinal, name in ((11, "first"), (12, "second")):
            scope = Scope(graph=SimpleNamespace(run_id="root", visit=ordinal, invocation_id=None, node_id=name))
            response = await read(SimpleNamespace(deps=scope), artifact_id)
            self.assertEqual(base64.b64decode(response["base64"]), secret.encode())
        denied = Scope(graph=SimpleNamespace(run_id="root", visit=13, invocation_id=None, node_id="writer"))
        with patch.object(objects, "get", wraps=objects.get) as get:
            with self.assertRaises(PermissionError):
                await read(SimpleNamespace(deps=denied), artifact_id)
            get.assert_not_called()
            async with self.sessions.begin() as db:
                row = await db.get(Artifact, artifact_id)
                row.size = MAX_GRAPH_FILE_BYTES + 1
            with self.assertRaises(PermissionError):
                await read(SimpleNamespace(deps=scope), artifact_id)
            get.assert_not_called()
        call = FunctionToolCallEvent(ToolCallPart("graph_write_file", {"content": secret}))
        returned = FunctionToolResultEvent(ToolReturnPart("graph_read_file", {"base64": base64.b64encode(secret.encode()).decode()}))
        self.assertIsNone(public_event(call)["arguments"])
        self.assertIsNone(public_event(returned)["content"])
        codec = EncryptedPayloadCodec(security, objects, threshold=10000)
        encoded = await codec.encode([Payload(data=secret.encode())])
        self.assertNotIn(secret.encode(), encoded[0].data)

    async def test_new_tools_need_pins_and_dag_rejects_workspace_tools(self):
        graph = branching()
        producer = graph.nodes[0].model_copy(update={"tools": (BuiltinToolRef(name="graph_write_file"),)})
        consumer = graph.nodes[1].model_copy(update={"tools": (BuiltinToolRef(name="graph_read_file"),)})
        graph = graph.model_copy(update={"nodes": (producer, consumer, graph.nodes[2])})
        AgentGraphs.validate_execution_support(graph)
        tool = ToolDefinition(name="graph_read_file", parameters_json_schema={"type": "object"})
        self.assertTrue(permits(consumer, self.scope, tool))
        self.assertFalse(permits(producer, self.scope, tool))
        for unsafe in ("save_artifact", "attachment_copy"):
            node = producer.model_copy(update={"tools": (BuiltinToolRef(name=unsafe),)})
            with self.assertRaises(HTTPException):
                AgentGraphs.validate_execution_support(graph.model_copy(update={"nodes": (node, consumer)}))
        AgentGraphs.validate_execution_support(graph)
