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
from datetime import UTC, datetime, timedelta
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
    AgentNode,
    ConditionNode,
    DecisionNode,
    EvidenceGateNode,
    EvidenceReworkPolicy,
    EvidenceVerdict,
    GraphArtifactOutput,
    GraphAuthorityPolicy,
    GraphNeed,
    ModelSelection,
    NodeResult,
    persisted_content_digest,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphDraft,
    AgentGraphPublication,
    AgentGraphRun,
    AgentGraphVisit,
)
from taskonaut.agent_graph_runtime import execute_decision_node
from taskonaut.agent_graph_service import AgentGraphs
from taskonaut.contracts import ExecutionContext, RunScope
from taskonaut.inference_budget import InferenceBudget, RouteTariff
from taskonaut.inference_routes import DecisionBound, InferenceRoute
from taskonaut.inference_usage import INFERENCE_ACTIVITY, InferenceActivity, InferenceUsage
from taskonaut.models import Base, Event, Session, Turn, User
from taskonaut.product_continuation_errors import PREPARATION_BLOCKED_TYPE
from taskonaut.product_identity import ProductGrant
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
FLASH_ALIAS = "flash"
FLASH_MODEL = "flash-model"
ACCEPTED_REASON = "The plan satisfies the authored criteria."
REJECTED_REASON = "The plan misses an authored check."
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
    return DecisionBound(**values)


def input_bound(**overrides):
    values = {
        "gateway_sha256": GATEWAY,
        "key_sha256": KEY_HASH,
        "model": MODEL,
        "response_model": "jev-1.14.0",
        "max_input_tokens": 65536,
        "evidence": "https://docs.example/models#free-output",
    }
    values.update(overrides)
    return DecisionBound(**values)


_MISSING = object()


def route(*, decision_bound=_MISSING):
    if decision_bound is _MISSING:
        decision_bound = bound()
    return InferenceRoute(
        alias=ALIAS, model=MODEL, transport="litellm", protocol="decisions",
        decision_bound=decision_bound,
    )


def recorded(answer=None, *, model=MODEL, output_tokens=5, input_tokens=10):
    values = answer or {
        "type": "choice", "name": "route", "choice": "billing", "confidence": 0.9,
        "probabilities": [
            {"value": "billing", "probability": 0.9},
            {"value": "technical", "probability": 0.1},
        ],
    }
    return {
        "answers": [values],
        "model": model,
        "usage": {
            "input_tokens": input_tokens,
            "input_tokens_details": {"cache_write_tokens": 0, "cached_tokens": 0},
            "output_tokens": output_tokens,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": input_tokens + output_tokens,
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
                revision = await db.get(AgentGraphPublication, publication.graph.id)
                assert revision is not None
                turn = await db.get(Turn, "turn")
                assert turn is not None
                await self.graphs.admit(db, turn, revision, manifest, grants=[])
                binding, node = await self.graphs.binding(db, "turn")
                self.assertIsInstance(node, DecisionNode)
            self.publication = publication
        else:
            revision = AgentGraphPublication(
                graph_id=manifest.id, revision=1, definition="{}", digest="a" * 64, author_id="actor",
            )
            async with self.sessions.begin() as db:
                turn = await db.get(Turn, "turn")
                assert turn is not None
                db.add(AgentGraphDraft(id=manifest.id, version=1, definition=manifest.model_dump_json(), published_revision=1))
                db.add(revision)
                await db.flush()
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

    async def run_activity(self, prompt=PROMPT):
        with INFERENCE_ACTIVITY.set(self.activity()):
            with (
                patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", self.transport_handler()),
                patch("taskonaut.runtime.current", return_value=self.runtime),
            ):
                return await execute_decision_node(self.scope, "turn", prompt)

    async def settle(self, result):
        conversation = ConversationTypeAdapter.dump_json(Conversation(conversation_id="session")).decode()
        return await self.graphs.complete(self.scope, result, conversation, self.objects)

    def use_typed_routes(self):
        author_route = InferenceRoute(alias=FLASH_ALIAS, model=FLASH_MODEL, transport="litellm")

        def route_for(alias):
            return author_route if alias == FLASH_ALIAS else self.route

        self.database_settings.route_for = route_for
        self.database_settings.models = [ALIAS, FLASH_ALIAS]
        self.service_settings.route_for = route_for
        self.service_settings.models = self.database_settings.models

    def evidence_manifest(self):
        return AgentGraphDefinition(
            id="typed-evidence", name="Typed evidence", entry_node_id="author",
            nodes=(
                AgentNode(
                    id="author", label="Flash author",
                    selection=ModelSelection(model=FLASH_ALIAS),
                    instructions="Write the implementation plan.",
                    outcomes=("ready",), outputs=("plan",),
                ),
                DecisionNode(
                    id="typed", label="Typed reviewer",
                    selection=ModelSelection(model=ALIAS),
                    instructions="Judge the exact plan against the authored criteria.",
                    choices={"accepted": "Accept the plan.", "changes_requested": "Return the plan."},
                    outcomes=("accepted", "changes_requested"),
                ),
                EvidenceGateNode(
                    id="gate", label="Gate", outcomes=("approved", "blocked"),
                    subject=("plan",), deciders=("typed",), required_decisions=1,
                    distinct_model=True,
                    verdicts=(
                        EvidenceVerdict(
                            decider="typed", choice="accepted", outcome="accepted",
                            explanation=ACCEPTED_REASON,
                        ),
                        EvidenceVerdict(
                            decider="typed", choice="changes_requested", outcome="changes_requested",
                            explanation=REJECTED_REASON, step="author",
                        ),
                    ),
                    rework=EvidenceReworkPolicy(from_nodes=("author",), max_attempts=2),
                ),
            ),
            edges=(
                AgentEdge(id="author-typed", source_node_id="author", on_outcome="ready",
                          target_node_id="typed"),
                AgentEdge(id="typed-accepted", source_node_id="typed", on_outcome="accepted",
                          target_node_id="gate"),
                AgentEdge(id="typed-changes", source_node_id="typed", on_outcome="changes_requested",
                          target_node_id="gate"),
                AgentEdge(id="gate-approved", source_node_id="gate", on_outcome="approved",
                          target_node_id=None),
                AgentEdge(id="gate-blocked", source_node_id="gate", on_outcome="blocked",
                          target_node_id=None),
            ),
            artifact_outputs=(
                GraphArtifactOutput(id="plan", node_id="author", name="plan.txt", type="text"),
            ),
            needs=(
                GraphNeed(node_id="typed", source_node_id="author", artifact_ids=("plan",)),
                GraphNeed(node_id="gate", source_node_id="typed", artifact_ids=()),
            ),
        )

    async def admit_evidence_graph(self):
        self.use_typed_routes()
        self.database.execution_context = AsyncMock(
            return_value=ExecutionContext("private", "web"),
        )
        self.database_settings.authorize_model = (
            lambda alias, _role: self.database_settings.route_for(alias)
        )
        self.database_settings.model_request_limit = 1024
        manifest = self.evidence_manifest()
        async with self.sessions.begin() as db:
            turn = await db.get(Turn, "turn")
            turn.model = FLASH_ALIAS
            turn.status = "queued"
            db.add(AgentGraphDraft(
                id=manifest.id, version=1, definition=manifest.model_dump_json(), published_revision=1,
            ))
            await db.flush()
            revision = AgentGraphPublication(
                graph_id=manifest.id, revision=1, definition="{}", digest="a" * 64, author_id="actor",
            )
            db.add(revision)
            await self.graphs.admit(db, turn, revision, manifest, grants=[])
            binding, node = await self.graphs.binding(db, "turn")
            admission = await db.get(AgentGraphAdmission, "turn")
            models, tools = await self.graphs.authority_footprint(db, admission)
            # The gate footprint reserves the agent submission tool even when
            # this graph has only a typed decider. This harness does not build
            # native agent toolsets, and the typed path never calls that tool.
            tools = {tool for tool in tools if tool != "submit_evidence_decision"}
            policy = GraphAuthorityPolicy(
                models=tuple(sorted(models)), tools=tuple(sorted(tools)), grants=(),
                capability_pins=self.graphs.capability_pins(tuple(sorted(tools))),
                deadline=min(
                    datetime.fromisoformat(admission.deadline),
                    datetime.now(UTC) + timedelta(minutes=30),
                ),
                visits=32, transitions=32, model_steps=32, inference_requests=32,
                tool_calls=32, output_bytes=262144,
            )
            await self.graphs.admit_root_authority(
                db, admission, self.scope_for(binding), policy,
            )
            turn.status = "running"
        self.binding = binding
        self.manifest_value = manifest
        self.scope = self.scope_for(binding)
        return binding, node

    def scope_for(self, binding):
        return RunScope(
            "session", "turn", "actor",
            binding.selection.model if binding.selection is not None else ALIAS,
            graph=binding, product_grant=ProductGrant("actor", "v1"),
        )

    async def settle_author(self):
        self.scope = self.scope_for(self.binding)
        await self.settle(NodeResult(outcome="ready", summary="Plan ready.", data={"plan": "Plan v1"}))
        frontier = await self.graphs.frontier("turn", self.objects)
        [ordinal] = frontier.ready_visits
        async with self.sessions() as db:
            binding, node = await self.graphs.binding(db, "turn", root_visit=ordinal)
        self.binding = binding
        self.scope = self.scope_for(binding)
        return binding, node

    async def node_prompt_for(self, scope):
        async with self.sessions() as db:
            _admission, definition, _routes = await self.graphs.definition_for(db, "turn")
            node = definition.node(scope.graph.node_id)
            return await self.graphs.node_prompt(db, scope, definition, node)

    async def decision_rows(self):
        from taskonaut.agent_graph_evidence import EVIDENCE_EVENT_KIND, DecisionRecord

        async with self.sessions() as db:
            rows = list((await db.scalars(select(Event).where(Event.kind == EVIDENCE_EVENT_KIND))).all())
        return [DecisionRecord.model_validate_json(self.database.security.unseal(row.content)) for row in rows]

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

    async def test_free_output_route_settles_input_only_and_records_output(self):
        self.route = route(decision_bound=input_bound())
        self.budget = InferenceBudget(
            max_input_tokens=131072, request_bytes=131072, max_cost_usd=Decimal(10),
            tariffs=(RouteTariff(
                alias=ALIAS, input_usd_per_million=Decimal("0.042"),
                output_usd_per_million=Decimal(0),
            ),),
        )
        self.database_settings.inference_budget = self.budget
        self.response = recorded(model="jev-1.14.0", input_tokens=327, output_tokens=31)
        await self.admit_graph()
        result = await self.run_activity()
        self.assertEqual(result.outcome, "billing")
        self.assertFalse(await self.settle(result))
        async with self.sessions() as db:
            request = (await db.scalars(select(ProductInferenceRequest))).one()
            expected = Decimal(65536) * Decimal("0.042") / Decimal(1_000_000)
            self.assertEqual(request.reserved_usd, str(expected))
            usage = await db.get(InferenceUsage, request.request_key)
            assert usage is not None
            self.assertEqual((usage.input_tokens, usage.output_tokens), (327, 31))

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

    async def test_typed_reviewer_records_the_authored_verdict_and_gate_approves(self):
        from taskonaut.agent_graph_evidence import subject_version

        self.response = recorded({
            "type": "choice", "name": "route", "choice": "accepted", "confidence": 0.9,
            "probabilities": [
                {"value": "accepted", "probability": 0.9},
                {"value": "changes_requested", "probability": 0.1},
            ],
        })
        await self.admit_evidence_graph()
        binding, node = await self.settle_author()
        self.assertIsInstance(node, DecisionNode)
        self.scope = self.scope_for(binding)
        prompt = await self.node_prompt_for(self.scope)
        self.assertNotIn(PROMPT, prompt)
        self.assertIn("Plan v1", prompt)

        result = await self.run_activity(prompt)
        self.assertEqual(result.outcome, "accepted")
        wire = json.loads(self.sent[0].content)
        self.assertEqual(wire["input"], prompt)
        self.assertNotIn("tools", wire)
        self.assertEqual(wire["questions"], [{
            "type": "choice", "name": "route",
            "instructions": "Judge the exact plan against the authored criteria.",
            "choices": [
                {"value": "accepted", "description": "Accept the plan."},
                {"value": "changes_requested", "description": "Return the plan."},
            ],
        }])

        rows = await self.decision_rows()
        self.assertEqual(len(rows), 1)
        record = rows[0]
        self.assertEqual(
            (record.decider, record.outcome, record.reason, record.step),
            ("typed", "accepted", ACCEPTED_REASON, None),
        )
        async with self.sessions() as db:
            _admission, definition, _routes = await self.graphs.definition_for(db, "turn")
            gate = next(item for item in definition.nodes if isinstance(item, EvidenceGateNode))
            version = await subject_version(db, self.database, self.scope, definition, gate)
        self.assertEqual(record.version_digest, version.digest)

        # A retry after a lost completion keeps the first retained verdict and
        # cannot be overwritten by a later, different choice.
        from taskonaut.agent_graph_evidence import record_verdict

        async with self.sessions.begin() as db:
            _identity, again = await record_verdict(
                db, self.database, self.scope, definition, gate, version, "accepted",
            )
        self.assertEqual((again.outcome, again.reason, again.step), ("accepted", ACCEPTED_REASON, None))
        async with self.sessions.begin() as db:
            with self.assertRaises(PermissionError):
                await record_verdict(
                    db, self.database, self.scope, definition, gate, version, "changes_requested",
                )
        self.assertEqual(len(await self.decision_rows()), 1)

        await self.settle(result)
        frontier = await self.graphs.frontier("turn", self.objects)
        [ordinal] = frontier.ready_visits
        async with self.sessions() as db:
            gate_binding, gate_node = await self.graphs.binding(db, "turn", root_visit=ordinal)
        self.assertEqual(gate_node.id, "gate")
        gate_result = await self.graphs.execute_evidence_gate(self.scope_for(gate_binding), "turn")
        self.assertEqual(gate_result.outcome, "approved")
        self.assertEqual(
            gate_result.data["decisions"],
            [record.model_dump(mode="json")],
        )

    async def test_typed_rejection_retains_the_authored_reason_and_repair_step(self):
        await self.admit_evidence_graph()
        binding, _node = await self.settle_author()
        self.scope = self.scope_for(binding)
        prompt = await self.node_prompt_for(self.scope)
        self.response = recorded({
            "type": "choice", "name": "route", "choice": "changes_requested", "confidence": 0.9,
            "probabilities": [
                {"value": "changes_requested", "probability": 0.9},
                {"value": "accepted", "probability": 0.1},
            ],
        })

        result = await self.run_activity(prompt)
        self.assertEqual(result.outcome, "changes_requested")
        [record] = await self.decision_rows()
        self.assertEqual((record.outcome, record.reason, record.step),
                         ("changes_requested", REJECTED_REASON, "author"))

        await self.settle(result)
        frontier = await self.graphs.frontier("turn", self.objects)
        [ordinal] = frontier.ready_visits
        async with self.sessions() as db:
            gate_binding, gate_node = await self.graphs.binding(db, "turn", root_visit=ordinal)
        self.assertEqual(gate_node.id, "gate")
        gate_result = await self.graphs.execute_evidence_gate(self.scope_for(gate_binding), "turn")
        self.assertEqual(gate_result.outcome, "blocked")
        self.assertEqual(gate_result.data["reasons"][0]["reason"], REJECTED_REASON)
        self.assertEqual(gate_result.data["decisions"][0]["step"], "author")

    async def test_typed_reviewer_refuses_a_changed_version_before_the_provider(self):
        await self.admit_evidence_graph()
        binding, _node = await self.settle_author()
        self.scope = self.scope_for(binding)
        prompt = await self.node_prompt_for(self.scope)
        async with self.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            visit.output = self.database.security.seal(NodeResult(
                outcome="ready", summary="Plan v2.", data={"plan": "Plan v2"},
            ).model_dump_json())
            visit.output_digest = persisted_content_digest(self.database.security.unseal(visit.output))

        with (
            patch("taskonaut.agent_graph_runtime.log_event") as logged,
            self.assertRaises(ApplicationError) as caught,
        ):
            await self.run_activity(prompt)
        self.assertEqual(caught.exception.type, PREPARATION_BLOCKED_TYPE)
        self.assertEqual(self.sent, [])
        self.assertEqual(await self.decision_rows(), [])
        logged.assert_called_once()
        self.assertEqual(logged.call_args.args[0], "decision.blocked")
        self.assertEqual(logged.call_args.kwargs["reason"], "stale_state")
        self.assertEqual(logged.call_args.kwargs["node_id"], binding.node_id)
        self.assertEqual(logged.call_args.kwargs["turn_id"], self.scope.turn_id)

    async def test_typed_reviewer_refuses_an_unauthored_choice_without_a_record(self):
        await self.admit_evidence_graph()
        binding, _node = await self.settle_author()
        self.scope = self.scope_for(binding)
        prompt = await self.node_prompt_for(self.scope)
        self.response = recorded({
            "type": "choice", "name": "route", "choice": "refund", "confidence": 0.9,
            "probabilities": [
                {"value": "refund", "probability": 0.9},
                {"value": "accepted", "probability": 0.1},
            ],
        })

        with (
            patch("taskonaut.agent_graph_runtime.log_event") as logged,
            self.assertRaises(ApplicationError) as caught,
        ):
            await self.run_activity(prompt)
        self.assertEqual(caught.exception.type, PREPARATION_BLOCKED_TYPE)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(await self.decision_rows(), [])
        logged.assert_called_once()
        self.assertEqual(logged.call_args.args[0], "decision.blocked")
        self.assertEqual(logged.call_args.kwargs["reason"], "sdk_error")
        self.assertEqual(logged.call_args.kwargs["error_type"], "UnexpectedModelBehavior")
        self.assertNotIn("refund", str(logged.call_args))

    def test_require_decision_answer_reports_specific_static_reasons(self):
        from pydantic_ai.models.decision import ChoiceAnswer, DecisionResponse
        from pydantic_ai.usage import RequestUsage

        from taskonaut.agent_graph_runtime import _DecisionAnswerError, require_decision_answer

        node = DecisionNode(
            id="decide", label="Decide", selection=ModelSelection(model=ALIAS),
            instructions=INSTRUCTIONS, choices=dict(CHOICES), outcomes=("billing", "technical"),
        )
        decision_bound = input_bound(max_input_tokens=1024)
        ok_usage = RequestUsage(input_tokens=10, output_tokens=0)
        ok_answer = ChoiceAnswer(choice="billing", confidence=0.9, probabilities={"billing": 0.9, "technical": 0.1})
        cases = [
            ("model_name_mismatch", DecisionResponse(model_name="other-model", answers={"route": ok_answer}, usage=ok_usage)),
            ("invalid_answer_shape", DecisionResponse(model_name=decision_bound.response_identity, answers={}, usage=ok_usage)),
            (
                "invalid_choice",
                DecisionResponse(
                    model_name=decision_bound.response_identity,
                    answers={"route": ChoiceAnswer(choice="refund", confidence=0.9, probabilities={"refund": 0.9})},
                    usage=ok_usage,
                ),
            ),
            (
                "usage_exceeded",
                DecisionResponse(
                    model_name=decision_bound.response_identity,
                    answers={"route": ok_answer},
                    usage=RequestUsage(input_tokens=1025, output_tokens=0),
                ),
            ),
        ]
        for expected, response in cases:
            with self.subTest(expected=expected), self.assertRaises(_DecisionAnswerError) as caught:
                require_decision_answer(response, node, decision_bound)
            self.assertEqual(caught.exception.reason, expected)

    async def test_typed_verdict_does_not_approve_after_the_subject_changes(self):
        self.response = recorded({
            "type": "choice", "name": "route", "choice": "accepted", "confidence": 0.9,
            "probabilities": [
                {"value": "accepted", "probability": 0.9},
                {"value": "changes_requested", "probability": 0.1},
            ],
        })
        await self.admit_evidence_graph()
        binding, _node = await self.settle_author()
        self.scope = self.scope_for(binding)
        prompt = await self.node_prompt_for(self.scope)
        result = await self.run_activity(prompt)
        await self.settle(result)

        async with self.sessions.begin() as db:
            visit = await db.get(AgentGraphVisit, ("turn", 1))
            visit.output = self.database.security.seal(NodeResult(
                outcome="ready", summary="Plan v2.", data={"plan": "Plan v2"},
            ).model_dump_json())
            visit.output_digest = persisted_content_digest(self.database.security.unseal(visit.output))
        frontier = await self.graphs.frontier("turn", self.objects)
        [ordinal] = frontier.ready_visits
        async with self.sessions() as db:
            gate_binding, gate_node = await self.graphs.binding(db, "turn", root_visit=ordinal)
        self.assertEqual(gate_node.id, "gate")
        gate_result = await self.graphs.execute_evidence_gate(self.scope_for(gate_binding), "turn")
        self.assertEqual(gate_result.outcome, "blocked")
        self.assertEqual(gate_result.data["decisions"], [])
        self.assertIn("decision_missing", [item["code"] for item in gate_result.data["reasons"]])


if __name__ == "__main__":
    unittest.main()
