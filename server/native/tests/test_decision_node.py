"""One published Decisions graph visit through the real Temporal activity.

The test publishes a valid graph, pins its Decision visit and calls the real
``execute_decision_node`` activity. The provider is answered by an HTTPX mock,
so no model request leaves the process. The graph admission, publication gate,
``ProductInferenceService``, SDK transport, ledger and ``AgentGraphs.complete``
settlement are real.

The two branches are mechanical ``ConditionNode`` steps: the Decision node is
the only model step, so the published graph does not try to run a Decisions-model
alias as a Responses agent. Product turn authority, grant resolution and
``Database.prepare``/``Database.authorize_scope`` remain the synthetic stand-ins
used by ``test_decision_admission``; the parent's Temporal smoke owns those.

The gateway catalog check is stubbed so the recorded wire holds exactly the one
paid Decisions POST.
"""

import hashlib
import json
import unittest
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
from app.security import digest
from app.spend import gateway_scope
from fastapi import HTTPException
from opentelemetry.trace import INVALID_SPAN
from pydantic import SecretStr
from pydantic_ai import Conversation, ConversationTypeAdapter
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from temporalio.exceptions import ApplicationError

from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    ConditionNode,
    DecisionNode,
    ModelSelection,
    NodeResult,
)
from taskonaut.agent_graph_models import (
    AgentGraphRevision,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_runtime import execute_decision_node
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.contracts import RunScope
from taskonaut.inference_budget import InferenceBudget, RouteTariff
from taskonaut.inference_routes import DecisionOutputBound, InferenceRoute
from taskonaut.inference_usage import INFERENCE_ACTIVITY, InferenceActivity, InferenceUsage
from taskonaut.models import Base, Session, Turn, User
from taskonaut.product_continuation_errors import PREPARATION_BLOCKED_TYPE
from taskonaut.product_inference import (
    ProductInferenceRequest,
    ProductInferenceService,
)

BASE = "https://gateway.test/v1"
KEY = "sk-virtual"
ALIAS = "classifier"
MODEL = "gpt-6-luna"
GATEWAY = gateway_scope(BASE)
KEY_HASH = digest(KEY)
PROMPT = "The customer cannot open the invoice."
INSTRUCTIONS = "Choose the handling branch."
CHOICES = {"billing": "Invoices", "technical": "Product failure"}
EXPECTED_QUESTION = [{
    "type": "choice", "name": "route", "instructions": INSTRUCTIONS,
    "choices": [{"value": key, "description": value} for key, value in sorted(CHOICES.items())],
}]


def bound(**overrides):
    values = {
        "gateway_sha256": GATEWAY,
        "key_sha256": KEY_HASH,
        "model": MODEL,
        "max_output_tokens": 256,
        "evidence": "https://gateway.test/docs/decisions-output-bound",
    }
    values.update(overrides)
    return DecisionOutputBound(**values)


_MISSING = object()


def route(*, decision_bound=_MISSING):
    if decision_bound is _MISSING:
        decision_bound = bound()
    return InferenceRoute(
        alias=ALIAS, model=MODEL, transport="litellm", protocol="decisions",
        decision_bound=decision_bound,
    )


def recorded(answer=None):
    values = answer or {
        "type": "choice", "name": "route", "choice": "billing", "confidence": 0.9,
        "probabilities": [
            {"value": "billing", "probability": 0.9},
            {"value": "technical", "probability": 0.1},
        ],
    }
    return {
        "answers": [values],
        "model": MODEL,
        "usage": {
            "input_tokens": 10,
            "input_tokens_details": {"cache_write_tokens": 0, "cached_tokens": 0},
            "output_tokens": 5,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 15,
        },
    }


def decision_body():
    return {
        "model": MODEL,
        "input": PROMPT,
        "questions": EXPECTED_QUESTION,
        "num_retries": 0,
        "disable_fallbacks": True,
    }


class _Sealed:
    def seal(self, value):
        if isinstance(value, bytes):
            text = value.decode()
        elif isinstance(value, str):
            text = value
        else:
            text = json.dumps(value, sort_keys=True, separators=(",", ":"))
        return "sealed:" + text

    def unseal(self, value):
        text = value if isinstance(value, str) else value.decode()
        return text.removeprefix("sealed:").encode()


class _Objects:
    def __init__(self):
        self.values = {}

    async def put(self, value):
        identity = f"object-{len(self.values)}"
        self.values[identity] = value
        return identity


class DecisionNodeProof(unittest.IsolatedAsyncioTestCase):
    def set_route(self, value):
        self.route = value
        self.database_settings.route_for = lambda alias: self.route

    async def asyncSetUp(self):
        self.directory = TemporaryDirectory(prefix="decision-node-")
        self.addCleanup(self.directory.cleanup)
        database = Path(self.directory.name) / "proof.db"
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{database}")

        @event.listens_for(self.engine.sync_engine, "connect")
        def functions(connection, _record):
            connection.create_function("hashtextextended", 2, lambda _text, _seed: 1)
            connection.create_function("pg_advisory_xact_lock", 1, lambda _key: 1)

        async with self.engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(self.engine, expire_on_commit=False)

        self.route = route()
        self.budget = InferenceBudget(
            max_input_tokens=131072, request_bytes=131072, max_cost_usd=Decimal(10),
            tariffs=(RouteTariff(
                alias=ALIAS, input_usd_per_million=Decimal(1), output_usd_per_million=Decimal(2),
            ),),
        )
        self.database_settings = SimpleNamespace(
            models=[ALIAS], model_routes=(self.route,), route_for=lambda alias: self.route,
            inference_budget=self.budget, inference_acceptance=None, product_mode="existing",
            postgres_url=None, model_timeout_seconds=30, model_request_limit=1024, gateway_url=BASE,
            gateway_key=SecretStr(KEY),
        )
        self.service_settings = SimpleNamespace(
            taskonaut_separate_broker=False, taskonaut_runtime_role="standalone",
            litellm_api_base=BASE, litellm_api_key=KEY, max_concurrent_model_requests=2,
            max_agent_iterations=0, model_timeout_seconds=30, product_mode="existing",
            gateway_url=BASE, gateway_key=SecretStr(KEY), models=[ALIAS],
            route_for=lambda alias: self.route,
        )
        self.database = SimpleNamespace(
            sessions=self.sessions, settings=self.database_settings, security=_Sealed(),
            product_mode="existing", postgres_url=None, graphs=None, product_inference=None,
            tracer=SimpleNamespace(start_span=lambda *_args, **_kwargs: INVALID_SPAN),
            _check_product_turn=AsyncMock(), scope_grants=AsyncMock(return_value=[]),
            acceptance=SimpleNamespace(authorize_reviewer=AsyncMock()),
            authorize_scope=AsyncMock(),
            execution_context=AsyncMock(return_value=SimpleNamespace(visibility="private", surface="web")),
            resolve_grants=AsyncMock(return_value=[]),
        )
        self.graphs = AgentGraphs(self.database)
        self.database.graphs = self.graphs
        self.service = ProductInferenceService(self.database, self.service_settings, None)
        self.service.started = True
        self.service.verify_gateway_model = AsyncMock()
        self.service.slots = SimpleNamespace(
            capacity=2, acquire=AsyncMock(return_value=object()), release_async=AsyncMock(),
            ownership=lambda: (1, datetime.now(UTC).isoformat()),
        )
        self.database.product_inference = self.service
        self.objects = _Objects()
        self.runtime = SimpleNamespace(
            database=self.database, settings=self.service_settings, objects=self.objects,
            security=self.database.security, product_inference=self.service,
        )
        self.sent = []
        self.response = recorded()
        async with self.sessions.begin() as db:
            db.add(User(
                id="actor", username="actor", display_name="Actor", password="unused", role="admin",
            ))
            await db.flush()
            db.add(Session(
                id="session", owner_id="actor", model=ALIAS, visibility="private", surface="web",
                status="running", active_turn="turn",
            ))
            await db.flush()
            db.add(Turn(
                id="turn", session_id="session", actor_id="actor", request_key="turn",
                request_fingerprint="f", prompt=self.database.security.seal(PROMPT), model=ALIAS, status="running",
                workflow_id="turn", connections="[]",
            ))

    async def asyncTearDown(self):
        await self.engine.dispose()

    def manifest(self):
        outcomes = ("true", "false", "missing", "error")

        def condition(identity, label):
            return ConditionNode(id=identity, label=label, predicate="1 == 1", outcomes=outcomes)

        edges = [
            AgentEdge(id="billing-branch", source_node_id="route", on_outcome="billing",
                      target_node_id="billing"),
            AgentEdge(id="technical-branch", source_node_id="route", on_outcome="technical",
                      target_node_id="technical"),
        ]
        for identity in ("billing", "technical"):
            edges.extend(
                AgentEdge(id=f"{identity}-{outcome}", source_node_id=identity, on_outcome=outcome,
                          target_node_id=None)
                for outcome in outcomes
            )
        return AgentGraphDefinition(
            id="support", name="Support", entry_node_id="route",
            nodes=(
                DecisionNode(
                    id="route", label="Route", selection=ModelSelection(model=ALIAS),
                    choices=dict(CHOICES), outcomes=("billing", "technical"),
                    instructions=INSTRUCTIONS,
                ),
                condition("billing", "Billing"),
                condition("technical", "Technical"),
            ),
            edges=tuple(edges),
        )

    async def admit_graph(self, *, publish=True):
        manifest = self.manifest()
        async with self.sessions() as db:
            actor = await db.get(User, "actor")
            assert actor is not None
        if publish:
            self.graphs.validate(manifest, actor)
            draft = await self.graphs.save(manifest, 0, actor)
            publication = await self.graphs.publish(manifest.id, draft.version, actor)
            async with self.sessions.begin() as db:
                revision = await db.get(AgentGraphRevision, (publication.graph.id, publication.graph.revision))
                assert revision is not None
                turn = await db.get(Turn, "turn")
                assert turn is not None
                await self.graphs.admit(db, turn, revision, manifest, grants=[])
                binding, node = await self.graphs.binding(db, "turn")
                self.assertIsInstance(node, DecisionNode)
            self.publication = publication
        else:
            revision = AgentGraphRevision(
                graph_id=manifest.id, revision=1, definition="{}", digest="a" * 64, author_id="actor",
            )
            async with self.sessions.begin() as db:
                turn = await db.get(Turn, "turn")
                assert turn is not None
                await self.graphs.admit(db, turn, revision, manifest, grants=[])
                binding, node = await self.graphs.binding(db, "turn")
                self.assertIsInstance(node, DecisionNode)
        self.binding = binding
        self.scope = RunScope(
            "session", "turn", "actor", ALIAS, graph=binding,
            product_grant=SimpleNamespace(authority_version="v1"),
        )

    def activity(self):
        return InferenceActivity(
            self.database, self.scope, "decision-request", logical_identity="decisions/turn/1",
        )

    def transport_handler(self):
        async def handle(_transport, request):
            self.sent.append(request)
            return httpx2.Response(
                200, headers={"content-type": "application/json"},
                stream=httpx2.ByteStream(json.dumps(self.response).encode()),
            )

        return handle

    async def run_activity(self):
        token = INFERENCE_ACTIVITY.set(self.activity())
        try:
            with (
                patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", self.transport_handler()),
                patch("taskonaut.runtime.current", return_value=self.runtime),
            ):
                return await execute_decision_node(self.scope, "turn", PROMPT)
        finally:
            INFERENCE_ACTIVITY.reset(token)

    async def settle(self, result):
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="session")).decode()
        return await self.graphs.complete(self.scope, result, conversation, self.objects)

    async def assert_blocked(self):
        with self.assertRaises(ApplicationError) as caught:
            await self.run_activity()
        self.assertEqual(caught.exception.type, PREPARATION_BLOCKED_TYPE)
        self.assertEqual(list(caught.exception.details), ["decision_unavailable"])
        self.assertEqual(self.sent, [])
        async with self.sessions() as db:
            run = await db.get(AgentGraphRun, "turn")
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            assert run is not None and visit is not None
            self.assertEqual((run.node_id, run.visit), ("route", 1))
            self.assertIsNone(visit.output)
            self.assertIsNone(visit.next_visit)
            self.assertEqual(list((await db.scalars(select(ProductInferenceRequest))).all()), [])
            self.assertEqual(list((await db.scalars(select(InferenceUsage))).all()), [])

    async def assert_billing_settled(self):
        async with self.sessions() as db:
            run = await db.get(AgentGraphRun, "turn")
            assert run is not None
            self.assertEqual((run.node_id, run.visit, run.transitions), ("billing", 2, 1))
            first = await db.get(AgentGraphVisit, ("turn", 1))
            second = await db.get(AgentGraphVisit, ("turn", 2))
            third = await db.get(AgentGraphVisit, ("turn", 3))
            assert first is not None and second is not None
            self.assertEqual(first.next_visit, 2)
            self.assertEqual(second.node_id, "billing")
            self.assertIsNone(third)
            self.assertEqual(
                NodeResult.model_validate_json(self.database.security.unseal(first.output)).outcome,
                "billing",
            )
            requests = list((await db.scalars(select(ProductInferenceRequest))).all())
            self.assertEqual(len(requests), 1)
            request = requests[0]
            self.assertEqual((request.turn_id, request.model, request.status), ("turn", ALIAS, "completed"))
            self.assertEqual(
                request.logical_key,
                hashlib.sha256(b"decisions/turn/1/1").hexdigest(),
            )
            self.assertTrue(request.created_at)
            self.assertTrue(request.finished_at)
            usage = await db.get(InferenceUsage, request.request_key)
            assert usage is not None
            self.assertEqual(
                (usage.graph_run_id, usage.graph_node_id, usage.graph_visit), ("turn", "route", 1),
            )
            self.assertEqual((usage.model, usage.input_tokens, usage.output_tokens), (ALIAS, 10, 5))
            self.assertEqual(usage.status, "completed")
            self.assertTrue(usage.created_at)
            self.assertTrue(usage.finished_at)
            self.assertLessEqual(
                datetime.fromisoformat(request.created_at),
                datetime.fromisoformat(request.finished_at),
            )

    async def test_published_graph_selects_billing_and_settles_its_edge(self):
        await self.admit_graph()
        self.assertEqual((self.publication.graph.revision, self.binding.visit), (1, 1))
        edges = {(edge.source_node_id, edge.on_outcome): edge for edge in self.manifest().edges}
        self.assertEqual(edges[("route", "billing")].id, "billing-branch")
        self.assertEqual(edges[("route", "billing")].target_node_id, "billing")

        result = await self.run_activity()
        self.assertEqual(result.outcome, "billing")
        self.assertEqual([(request.method, request.url.path) for request in self.sent], [
            ("POST", "/v1/decisions"),
        ])
        wire = json.loads(self.sent[0].content)
        self.assertEqual(wire["model"], MODEL)
        self.assertEqual(wire["input"], PROMPT)
        self.assertEqual(wire["questions"], EXPECTED_QUESTION)
        self.assertEqual(wire["num_retries"], 0)
        self.assertIs(wire["disable_fallbacks"], True)
        self.assertNotIn("tools", wire)

        self.assertFalse(await self.settle(result))
        await self.assert_billing_settled()

    async def test_publication_rejects_a_decision_without_a_bound(self):
        self.set_route(route(decision_bound=None))
        manifest = self.manifest()
        async with self.sessions() as db:
            actor = await db.get(User, "actor")
            assert actor is not None
        with self.assertRaises(HTTPException) as caught:
            self.graphs.validate(manifest, actor)
        self.assertEqual(caught.exception.status_code, 422)
        with self.assertRaises(HTTPException):
            await self.graphs.save(manifest, 0, actor)
        self.assertEqual(self.sent, [])

    async def test_activity_refuses_without_a_bound_before_the_provider(self):
        self.set_route(route(decision_bound=None))
        # The publication gate rejects this graph; admit it directly only to
        # prove the activity itself refuses before the provider.
        await self.admit_graph(publish=False)
        await self.assert_blocked()

    async def test_activity_refuses_a_bound_for_another_key_before_the_provider(self):
        self.set_route(route(decision_bound=bound(key_sha256=digest("sk-other"))))
        await self.admit_graph(publish=False)
        await self.assert_blocked()

    async def test_answer_outside_the_pinned_choices_is_blocked_without_fallback(self):
        self.response = recorded({
            "type": "choice", "name": "route", "choice": "refund", "confidence": 0.9,
            "probabilities": [
                {"value": "refund", "probability": 0.9},
                {"value": "billing", "probability": 0.1},
            ],
        })
        await self.admit_graph()
        with self.assertRaises(ApplicationError) as caught:
            await self.run_activity()
        self.assertEqual(caught.exception.type, PREPARATION_BLOCKED_TYPE)
        self.assertEqual(list(caught.exception.details), ["decision_unavailable"])
        self.assertEqual(len(self.sent), 1)
        async with self.sessions() as db:
            run = await db.get(AgentGraphRun, "turn")
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            assert run is not None and visit is not None
            self.assertEqual((run.node_id, run.visit), ("route", 1))
            self.assertIsNone(visit.output)
            self.assertIsNone(visit.next_visit)

    async def test_refused_enum_is_blocked_without_fallback(self):
        self.response = recorded({"type": "refusal", "name": "route"})
        await self.admit_graph()
        with self.assertRaises(ApplicationError) as caught:
            await self.run_activity()
        self.assertEqual(caught.exception.type, PREPARATION_BLOCKED_TYPE)
        self.assertEqual(list(caught.exception.details), ["decision_unavailable"])
        self.assertEqual(len(self.sent), 1)
        async with self.sessions() as db:
            run = await db.get(AgentGraphRun, "turn")
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            assert run is not None and visit is not None
            self.assertEqual((run.node_id, run.visit), ("route", 1))
            self.assertIsNone(visit.output)

    async def test_admission_requires_the_pinned_question_and_original_request(self):
        await self.admit_graph()
        async with self.sessions.begin() as db:
            self.assertIsNone(await self.graphs.admit_inference(
                db, self.scope, decision_body(), {"request_key": "accepted"},
                logical_identity="decisions/turn/1", fingerprint="f",
            ))
        changed = decision_body()
        changed["questions"] = [{
            **EXPECTED_QUESTION[0],
            "choices": [
                {"value": "billing", "description": "Invoices"},
                {"value": "refund", "description": "Product failure"},
            ],
        }]
        for request in (changed, {**decision_body(), "input": PROMPT + "\nPrevious node output."}):
            async with self.sessions.begin() as db:
                with self.assertRaises(PermissionError):
                    await self.graphs.admit_inference(
                        db, self.scope, request, {"request_key": "refused"},
                        logical_identity="decisions/turn/1", fingerprint="f",
                    )


if __name__ == "__main__":
    unittest.main()
