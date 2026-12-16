"""Physical admission counts durable rows for the exact native turn."""

import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx2 as httpx
from opentelemetry import trace
from sqlalchemy import event, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from taskonaut.agent_graph_contracts import GraphBinding, GraphReference
from taskonaut.agent_graph_models import AgentGraphAdmission
from taskonaut.inference_acceptance import InferenceAcceptance
from taskonaut.inference_usage import (
    INFERENCE_ACTIVITY,
    InferenceActivity,
    InferenceUsage,
    InferenceUsageTransport,
)
from taskonaut.model_catalog import ModelSelection
from taskonaut.models import Session, Turn, User
from taskonaut.product_inference import (
    InferenceAdmissionError,
    ProductInferenceRequest,
    ProductInferenceService,
)


class AdmissionSession(AsyncSession):
    async def get(self, entity, ident, **kwargs):
        if entity is Turn:
            return SimpleNamespace(id=ident, status="running", actor_id="actor", session_id="session")
        if entity is User:
            return SimpleNamespace(id="actor", role="member", enabled=True)
        if entity is AgentGraphAdmission:
            return None
        return await super().get(entity, ident, **kwargs)

    async def scalar(self, statement, *args, **kwargs):
        if statement.column_descriptions and statement.column_descriptions[0].get("entity") is Session:
            return SimpleNamespace(id="session", deleted=False, status="running", active_turn=self.info["turn"],
                                   visibility="shared")
        return await super().scalar(statement, *args, **kwargs)

    async def refresh(self, instance, *args, **kwargs):
        if not isinstance(instance, SimpleNamespace):
            await super().refresh(instance, *args, **kwargs)


class TurnLimitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        # SQLite supplies the SQL functions only; PostgreSQL concurrency is verified independently.
        @event.listens_for(self.engine.sync_engine, "connect")
        def functions(connection, _record):
            connection.create_function("hashtextextended", 2, lambda _text, _seed: 1)
            connection.create_function("pg_advisory_xact_lock", 1, lambda _key: 1)

        async with self.engine.begin() as conn:
            for table in (Turn.__table__, AgentGraphAdmission.__table__, ProductInferenceRequest.__table__,
                          InferenceUsage.__table__):
                await conn.run_sync(table.create)
        self.sessions = async_sessionmaker(self.engine, class_=AdmissionSession, expire_on_commit=False,
                                           info={"turn": "turn"})
        now = datetime.now(UTC)
        self.policy = InferenceAcceptance.model_validate({
            "id": uuid4(), "selection": {"model": "test", "effort": None}, "deployment_id": uuid4(),
            "started_at": now - timedelta(hours=1), "expires_at": now + timedelta(hours=1),
            "request_limit": 20, "turn_request_limit": 8, "output_limit": 128, "request_bytes": 1024,
            "max_input_tokens": 4096, "input_usd_per_million": Decimal("0.25"),
            "output_usd_per_million": Decimal("0.42"), "max_cost_usd": Decimal(1),
        })
        self.database = SimpleNamespace(sessions=self.sessions, tracer=trace.NoOpTracer(), settings=SimpleNamespace(
            inference_acceptance=self.policy, inference_budget=None, model_timeout_seconds=300),
            _check_product_turn=AsyncMock(), scope_grants=AsyncMock(return_value=[]),
            acceptance=SimpleNamespace(authorize_reviewer=AsyncMock()))
        self.settings = SimpleNamespace(taskonaut_separate_broker=False, max_agent_iterations=0)
        self.service = ProductInferenceService(self.database, self.settings, None)
        self.service.validate_request = lambda request, capture: ("gateway", "key")
        self.service.model_route = lambda scope: SimpleNamespace(
            alias="test", model="test", transport="litellm", protocol="responses", decision_bound=None,
            authorize=lambda role: None,
        )
        self.service.slots = SimpleNamespace(acquire=AsyncMock(return_value=object()),
            release_async=AsyncMock(), ownership=lambda: (1, now.isoformat()))
        self.scope = SimpleNamespace(turn_id="turn", session_id="session", actor_id="actor", model="test",
            surface="review", graph=None, grants=[], acceptance_review_id="review", authority_id=None,
            product_grant=SimpleNamespace(authority_version="v1"))
        async with self.sessions.begin() as db:
            for turn in ("turn", "next-turn"):
                db.add(Turn(id=turn, session_id="session", actor_id="actor", request_key=turn,
                            request_fingerprint="f", prompt="fixture", model="test", status="running",
                            workflow_id=turn))

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def admit(self, identity):
        activity = InferenceActivity(self.database, self.scope, identity, logical_identity=identity)
        request = httpx.Request("POST", "https://example.invalid/responses", json={"model": "test"})
        capture = activity.capture(request)
        admission = await self.service.admit(request, capture)
        await admission.close()

    async def counts(self):
        async with self.sessions() as db:
            return (await db.scalar(select(func.count()).select_from(ProductInferenceRequest)),
                    await db.scalar(select(func.count()).select_from(InferenceUsage)))

    async def test_transport_refuses_before_synthetic_underlying_dispatch(self):
        # Reserve eight real broker rows; no model HTTP response is fabricated.
        for n in range(8):
            await self.admit(str(n))
        self.database.settings.product_mode = "existing"
        self.database.product_inference = self.service

        async def stored_state():
            async with self.sessions() as db:
                requests = (await db.execute(select(
                    ProductInferenceRequest.id, ProductInferenceRequest.status, ProductInferenceRequest.cost_usd,
                    ProductInferenceRequest.cost_source,
                ).order_by(ProductInferenceRequest.id))).all()
                usage = (await db.execute(select(
                    InferenceUsage.id, InferenceUsage.status, InferenceUsage.cost_usd, InferenceUsage.cost_status,
                ).order_by(InferenceUsage.id))).all()
                return requests, usage

        class CountingTransport(httpx.AsyncBaseTransport):
            calls = 0

            async def handle_async_request(self, request):
                self.calls += 1
                return httpx.Response(200, request=request)

        underlying = CountingTransport()  # Synthetic: never sends network traffic.
        transport = InferenceUsageTransport(underlying, require_admission=True)
        activity = InferenceActivity(self.database, self.scope, "ninth", logical_identity="ninth")
        request = httpx.Request("POST", "https://example.invalid/responses", json={"model": "test"})
        before = await stored_state()
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            with self.assertRaisesRegex(InferenceAdmissionError, "turn allowance"):
                await transport.handle_async_request(request)
        finally:
            INFERENCE_ACTIVITY.reset(token)
        self.assertEqual(underlying.calls, 0)
        self.assertEqual(await self.counts(), (8, 8))
        self.assertEqual(await stored_state(), before)

    async def test_parent_graph_bound_admission_counts_exact_turn(self):
        # A sibling turn in the same graph lineage must not debit the parent turn cap.
        async with self.sessions.begin() as db:
            for turn in ("turn", "next-turn"):
                db.add(AgentGraphAdmission(turn_id=turn, root_turn_id="turn", graph_id="graph", revision=1,
                    revision_digest="a" * 64, manifest="{}", routes="{}", manifest_digest="b" * 64,
                    deadline="2099-01-01T00:00:00+00:00"))
        self.sessions.configure(info={"turn": "next-turn"})
        self.scope.turn_id = "next-turn"
        await self.admit("sibling")
        self.sessions.configure(info={"turn": "turn"})
        self.scope.turn_id = "turn"
        self.scope.surface = "web"
        self.scope.acceptance_review_id = None
        self.scope.graph = GraphBinding(
            run_id="turn", graph=GraphReference(id="graph", revision=1),
            revision_digest="a" * 64, manifest_digest="b" * 64, policy_digest="c" * 64,
            node_id="worker", selection=ModelSelection(model="test", effort=None), visit=1,
        )
        self.database.graphs = SimpleNamespace(admit_inference=AsyncMock(), authorize=AsyncMock(),
                                               remaining_seconds=AsyncMock(return_value=300))
        for n in range(8):
            await self.admit(f"parent-{n}")
        with self.assertRaisesRegex(InferenceAdmissionError, "turn allowance"):
            await self.admit("parent-ninth")
        self.assertEqual(await self.counts(), (9, 9))
        self.assertEqual(self.database.graphs.admit_inference.await_count, 9)

    async def test_eight_then_refuse_and_preserve_prior_barrier(self):
        for n in range(8):
            await self.admit(str(n))
        self.assertEqual(await self.counts(), (8, 8))
        with self.assertRaisesRegex(InferenceAdmissionError, "already dispatched"):
            await self.admit("0")
        with self.assertRaisesRegex(InferenceAdmissionError, "turn allowance"):
            await self.admit("different-logical-activity")
        self.assertEqual(await self.counts(), (8, 8))
        self.assertEqual(self.database.acceptance.authorize_reviewer.await_count, 10)

    async def test_consumed_statuses_and_new_turn_global_allowance(self):
        for n in range(8):
            await self.admit(str(n))
        async with self.sessions.begin() as db:
            rows = (await db.scalars(select(ProductInferenceRequest).order_by(ProductInferenceRequest.created_at))).all()
            rows[0].status, rows[1].status, rows[2].status = "unknown", "failed", "not_dispatched"
        await self.admit("replacement")
        with self.assertRaisesRegex(InferenceAdmissionError, "turn allowance"):
            await self.admit("ninth-consumed")
        self.sessions.configure(info={"turn": "next-turn"})
        self.scope.turn_id = "next-turn"
        await self.admit("next")
        self.database.settings.inference_acceptance = self.policy.model_copy(update={"request_limit": 9})
        with self.assertRaisesRegex(InferenceAdmissionError, "acceptance allowance"):
            await self.admit("global")
        self.assertEqual(await self.counts(), (10, 10))

    async def test_absent_turn_limit_and_no_acceptance_do_not_add_a_cap(self):
        self.database.settings.inference_acceptance = self.policy.model_copy(update={"turn_request_limit": None})
        for n in range(9):
            await self.admit(str(n))
        self.database.settings.inference_acceptance = None
        await self.admit("no-acceptance")
        self.assertEqual(await self.counts(), (10, 10))
