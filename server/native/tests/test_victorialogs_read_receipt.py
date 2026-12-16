"""A VictoriaLogs deterministic read keeps only a safe failure cause in its receipt."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import test_gitlab_account_authority as fixtures
from app.api_operations import VICTORIALOGS_INFERENCE_STREAM
from app.infrastructure_connections import VICTORIALOGS_QUERY_PATH
from connection_instances import connect
from pydantic import TypeAdapter
from pydantic_ai import Conversation, ConversationTypeAdapter

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    DeterministicNode,
    LiteralBinding,
    ResultContract,
    ResultOutput,
)
from taskonaut.agent_graph_models import AgentGraphAdmission, AgentGraphRun, AgentGraphVisit
from taskonaut.agent_graph_result import read_result_receipt
from taskonaut.contracts import PreparedTurn
from taskonaut.models import Session, Turn

TOKEN = "synthetic-victorialogs-read-token"
BODY_MARKER = "synthetic-provider-body-must-not-survive"
ARGS = {
    "trace_id": "a" * 32,
    "span_id": "b" * 16,
    "turn_id": "00000000-0000-4000-8000-000000000001",
    "broker_request_id": "00000000-0000-4000-8000-000000000002",
    "boundary_at": "2026-01-01T10:38:36.137329Z",
}


def pair():
    common = {
        "service.name": "taskonaut", "taskonaut.role": "broker",
        "trace_id": ARGS["trace_id"], "span_id": ARGS["span_id"],
        "_time": "2026-01-01T10:38:36.138Z", "_msg": BODY_MARKER,
    }
    boundary = common | {k: ARGS[k] for k in ("turn_id", "broker_request_id", "boundary_at")} | {
        "event": "inference.stream_boundary", "boundary": "eof", "chunks_received": "13",
        "upstream_wait_ns": "4", "chunk_processing_ns": "18", "downstream_pause_ns": "3",
    }
    control = common | {"event": "inference.attempt", "outcome": "completed", "upstream_status": "200"}
    return b"".join((json.dumps(row) + "\n").encode() for row in (boundary, control))


class ResponseStream(httpx.AsyncByteStream):
    def __init__(self, body):
        self.body = body

    async def __aiter__(self):
        yield self.body


def response(status, body, *, content_type="application/json"):
    return httpx.Response(status, headers={"content-type": content_type}, stream=ResponseStream(body))


class VictoriaLogsReadReceiptTests(fixtures.AccountAuthorityFixture):
    def save_instance(self, instance_id, credentials, label):
        connect(self.store, self.service.security, instance_id, credentials, label)

    async def prepare(self):
        """Dispatch one deterministic VictoriaLogs read through the canonical host path."""
        self.api_instance = self.service.connectors.create_instance("api", "VictoriaLogs")["instance_id"]
        self.save_instance(
            self.api_instance,
            {"kind": "personal", "base_url": "https://victorialogs.example.test",
             "token": TOKEN, "paths": [VICTORIALOGS_QUERY_PATH]},
            "VictoriaLogs",
        )
        catalog = await self.service.catalog("actor")
        selections = [row["id"] for row in catalog if row["instance_id"] == self.api_instance]
        grants = await self.service.resolve_grants("actor", selections)
        grant, = (item for item in grants if item.kind == "api")
        scope = replace(self.scope, grants=grants)

        self.database.settings.artifact_bucket = ""
        self.database.settings.artifact_endpoint = ""
        from taskonaut.source_captures import SourceCaptures
        from taskonaut.storage import ObjectStore

        self.service.source_captures = SourceCaptures(
            self.database, ObjectStore(self.database.settings, self.database.security), self.service,
        )

        node = DeterministicNode(
            id="read", label="Read VictoriaLogs", operation=VICTORIALOGS_INFERENCE_STREAM,
            grant_id=grant.id,
            inputs={key: LiteralBinding(value=value) for key, value in ARGS.items()},
            outputs=("state", "boundary", "control"),
            outcomes=("success", "read_refused"), error_outcome="read_refused",
        )
        definition = AgentGraphDefinition(
            id="victorialogs-read", name="VictoriaLogs read", entry_node_id="read",
            nodes=(node,),
            edges=tuple(AgentEdge(id=outcome, source_node_id="read", on_outcome=outcome, target_node_id=None)
                        for outcome in node.outcomes),
            result_contract=ResultContract(
                version=1, terminal_edges=("read_refused",),
                outputs=(ResultOutput(name="state", type="string"),),
            ),
        )
        graphs = self.database.graphs
        routes = graphs.route_pins(definition)
        async with self.database.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.prompt = self.database.security.seal("Synthetic VictoriaLogs read")
            turn.connections = json.dumps([item.id for item in grants])
            (await db.get(Session, "session")).workspace_scope = scope.workspace_key
            db.add(AgentGraphAdmission(
                turn_id="turn", root_turn_id="turn", graph_id=definition.id, revision=1,
                revision_digest="a" * 64, manifest=definition.model_dump_json(), routes=routes,
                manifest_digest=graphs.manifest_digest(definition, routes),
                deadline=(datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            ))
            db.add(AgentGraphRun(turn_id="turn", node_id="read", visit=1, transitions=0, state="active"))
            db.add(AgentGraphVisit(turn_id="turn", ordinal=1, node_id="read",
                                   started_at=datetime.now(UTC).isoformat()))
        async with self.database.sessions() as db:
            binding, _ = await graphs.binding(db, "turn")
        scope = replace(scope, graph=binding)
        async with self.database.sessions.begin() as db:
            (await db.get(Turn, "turn")).preparation = self.database.security.seal(
                TypeAdapter(PreparedTurn).dump_json(PreparedTurn(scope=scope, prompt="")),
            )
        return graphs, scope

    def client(self, handler):
        # The shared fixture patches httpx.AsyncClient globally, so the real
        # class is kept on the fixture instance before that patch starts.
        def factory(**options):
            return self.original_client(transport=httpx.MockTransport(handler), **options)

        return patch("app.api_operations.httpx.AsyncClient", new=factory)

    def assert_request(self, request):
        self.assertEqual(request.url.host, "victorialogs.example.test")
        self.assertEqual(request.url.path, VICTORIALOGS_QUERY_PATH)
        self.assertEqual(request.headers["authorization"], f"Bearer {TOKEN}")
        params = request.url.params
        self.assertEqual(params["limit"], "3")
        self.assertIn(f'span_id:="{ARGS["span_id"]}"', params["query"])

    async def execute(self, graphs, scope, handler):
        with self.client(handler), patch("taskonaut.runtime.current",
                                         return_value=SimpleNamespace(product_connections=self.service)):
            return await graphs.execute_deterministic(scope, "turn")

    async def test_http_503_keeps_a_safe_code_and_numeric_status(self):
        graphs, scope = await self.prepare()

        def handler(request):
            self.assert_request(request)
            return response(503, json.dumps({"message": BODY_MARKER}).encode())

        result = await self.execute(graphs, scope, handler)
        self.assertEqual((result.outcome, result.error), ("read_refused", "Operation failed."))
        self.assertEqual(result.data, {"failure_reason": "provider_http_error", "failure_status": 503})
        self.assertNotIn(BODY_MARKER, result.model_dump_json())
        self.assertNotIn(TOKEN, result.model_dump_json())

    async def test_transport_and_parser_refusals_stay_distinguishable_and_safe(self):
        graphs, scope = await self.prepare()

        def offline(request):
            self.assert_request(request)
            raise httpx.ConnectError(BODY_MARKER)

        transport = await self.execute(graphs, scope, offline)
        self.assertEqual((transport.outcome, transport.data),
                         ("read_refused", {"failure_reason": "connection_unavailable"}))
        self.assertNotIn(BODY_MARKER, transport.model_dump_json())
        self.assertNotIn(TOKEN, transport.model_dump_json())

        def malformed(request):
            self.assert_request(request)
            return response(200, f"{BODY_MARKER}\n".encode())

        parser = await self.execute(graphs, scope, malformed)
        self.assertEqual((parser.outcome, parser.data),
                         ("read_refused", {"failure_reason": "response_unavailable"}))
        self.assertNotIn(BODY_MARKER, parser.model_dump_json())
        self.assertNotIn(TOKEN, parser.model_dump_json())

    async def test_matching_pair_keeps_the_previous_success_format(self):
        graphs, scope = await self.prepare()

        def handler(request):
            self.assert_request(request)
            return response(200, pair(), content_type="application/x-ndjson")

        result = await self.execute(graphs, scope, handler)
        self.assertEqual(result.outcome, "success")
        self.assertEqual(result.data["state"], "matched")
        self.assertEqual(result.data["trace_id"], ARGS["trace_id"])
        self.assertEqual(result.data["boundary"]["chunks_received"], 13)
        self.assertEqual(result.data["control"]["upstream_status"], 200)
        self.assertNotIn(BODY_MARKER, result.model_dump_json())
        self.assertNotIn(TOKEN, result.model_dump_json())

    async def test_failure_receipt_does_not_satisfy_a_result_contract(self):
        graphs, scope = await self.prepare()

        def handler(request):
            self.assert_request(request)
            return response(503, json.dumps({"message": BODY_MARKER}).encode())

        result = await self.execute(graphs, scope, handler)
        self.assertEqual(result.data, {"failure_reason": "provider_http_error", "failure_status": 503})

        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="turn")).decode()
        objects = SimpleNamespace(put=AsyncMock(return_value="c" * 64))
        self.assertTrue(await graphs.complete(scope, result, conversation, objects))

        async with self.database.sessions() as db:
            receipt = await read_result_receipt(db, self.database, "turn")
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            run = await db.get(AgentGraphRun, "turn")
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.state, "unsatisfied")
        self.assertEqual({reason.code for reason in receipt.reasons}, {"output_missing"})
        self.assertEqual(run.state, "blocked")
        self.assertIsNotNone(visit.output_digest)
        retained = self.database.security.unseal(visit.output)
        text = retained.decode() if isinstance(retained, bytes) else str(retained)
        self.assertEqual(json.loads(text)["data"],
                         {"failure_reason": "provider_http_error", "failure_status": 503})
        self.assertNotIn(BODY_MARKER, text)
        self.assertNotIn(TOKEN, text)
