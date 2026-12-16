"""Real product admission and accounting for one synthetic Decisions request.

The test never calls a provider. It exercises the same admission service and
usage transport the product uses, with an in-memory ledger and a recording
underlying transport, so a request that is not admitted can be proven unsent.
"""

import asyncio
import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
from app.security import digest
from app.spend import gateway_scope
from native.tests.test_inference_budget import AdmissionSession, grant
from opentelemetry.trace import INVALID_SPAN
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.agent_graph_models import AgentGraphAdmission
from taskonaut.deployment_config import write_state
from taskonaut.inference_budget import InferenceBudget, RouteTariff, grant_history_entry
from taskonaut.inference_routes import DecisionBound, InferenceRoute
from taskonaut.inference_usage import (
    INFERENCE_ACTIVITY,
    InferenceActivity,
    InferenceUsage,
    InferenceUsageTransport,
)
from taskonaut.models import Turn
from taskonaut.product_inference import (
    InferenceAdmissionError,
    ProductInferenceRequest,
    ProductInferenceService,
    read_standing_budget,
)

BASE = "https://gateway.test/v1"
KEY = "sk-virtual"
ALIAS = "classifier"
MODEL = "gpt-6-luna"
GATEWAY = gateway_scope(BASE)
KEY_HASH = digest(KEY)
RESPONSE = {
    "answers": [{
        "type": "choice", "name": "route", "choice": "billing", "confidence": 0.9,
        "probabilities": [
            {"value": "billing", "probability": 0.9},
            {"value": "technical", "probability": 0.1},
        ],
    }],
    "model": MODEL,
    "usage": {
        "input_tokens": 10,
        "input_tokens_details": {"cache_write_tokens": 0, "cached_tokens": 0},
        "output_tokens": 5,
        "output_tokens_details": {"reasoning_tokens": 0},
        "total_tokens": 15,
    },
}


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
        "max_input_tokens": 65536,
        "evidence": "https://docs.example/models#free-output",
    }
    values.update(overrides)
    return DecisionBound(**values)


_MISSING = object()


def route(*, protocol="decisions", decision_bound=_MISSING):
    if decision_bound is _MISSING:
        decision_bound = bound() if protocol == "decisions" else None
    return InferenceRoute(
        alias=ALIAS, model=MODEL, transport="litellm", protocol=protocol,
        decision_bound=decision_bound,
    )


def decision_body(**overrides):
    values = {
        "model": MODEL,
        "input": "The customer cannot open the invoice.",
        "questions": [{
            "type": "choice",
            "name": "route",
            "instructions": "Pick the handling branch.",
            "choices": [
                {"value": "billing", "description": "Invoice or payment work."},
                {"value": "technical", "description": "Product failure."},
            ],
        }],
        "num_retries": 0,
        "disable_fallbacks": True,
    }
    values.update(overrides)
    return values


class DecisionAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")

        @event.listens_for(self.engine.sync_engine, "connect")
        def functions(connection, _record):
            connection.create_function("hashtextextended", 2, lambda _text, _seed: 1)
            connection.create_function("pg_advisory_xact_lock", 1, lambda _key: 1)

        async with self.engine.begin() as conn:
            for table in (
                Turn.__table__, AgentGraphAdmission.__table__,
                ProductInferenceRequest.__table__, InferenceUsage.__table__,
            ):
                await conn.run_sync(table.create)
        self.sessions = async_sessionmaker(
            self.engine, class_=AdmissionSession, expire_on_commit=False, info={"turn": "turn"},
        )
        self.budget = InferenceBudget(
            max_input_tokens=131072, request_bytes=131072, max_cost_usd=Decimal(10),
            tariffs=(RouteTariff(
                alias=ALIAS, input_usd_per_million=Decimal(1), output_usd_per_million=Decimal(2),
            ),),
        )
        self.route = route()
        self.database = SimpleNamespace(
            sessions=self.sessions,
            settings=SimpleNamespace(
                inference_acceptance=None, inference_budget=self.budget, product_mode="existing",
                model_timeout_seconds=300,
                models=[ALIAS], model_routes=(self.route,),
                route_for=lambda _alias: self.route,
            ),
            _check_product_turn=AsyncMock(), scope_grants=AsyncMock(return_value=[]),
            tracer=SimpleNamespace(start_span=lambda *_args, **_kwargs: INVALID_SPAN),
            acceptance=SimpleNamespace(
                authorize_reviewer=AsyncMock(),
                authorize_review_decision=AsyncMock(),
            ),
        )
        self.service = ProductInferenceService(
            self.database,
            SimpleNamespace(
                taskonaut_separate_broker=False, taskonaut_runtime_role="standalone",
                litellm_api_base=BASE, litellm_api_key=KEY, max_concurrent_model_requests=2,
                max_agent_iterations=0, model_timeout_seconds=30,
            ),
            None,
        )
        self.service.started = True
        self.service.verify_gateway_model = AsyncMock()
        self.service.slots = SimpleNamespace(
            capacity=2, acquire=AsyncMock(return_value=object()), release_async=AsyncMock(),
            ownership=lambda: (1, datetime.now(UTC).isoformat()),
        )
        self.database.product_inference = self.service
        self.sent = []
        self.rows_before_send = []
        self.scope = SimpleNamespace(
            turn_id="turn", root_run_id="turn", session_id="session", actor_id="actor", model=ALIAS,
            surface="review", graph=None, grants=[], acceptance_review_id="review",
            product_grant=SimpleNamespace(authority_version="v1"),
        )
        async with self.sessions.begin() as db:
            db.add(Turn(
                id="turn", session_id="session", actor_id="actor", request_key="turn",
                request_fingerprint="f", prompt="fixture", model=ALIAS, status="running",
                workflow_id="turn",
            ))

    async def asyncTearDown(self):
        await self.engine.dispose()

    def transport(self, *, cost=None):
        async def handler(request):
            async with self.sessions() as db:
                self.rows_before_send = list((await db.scalars(select(ProductInferenceRequest))).all())
            self.sent.append(request)
            headers = {"content-type": "application/json"}
            if cost is not None:
                headers["x-litellm-response-cost"] = cost
            return httpx2.Response(200, headers=headers, stream=httpx2.ByteStream(json.dumps(RESPONSE).encode()))

        return InferenceUsageTransport(
            httpx2.MockTransport(handler), require_admission=True, route=self.route, settings=None,
        )

    async def send(self, *, body=None, path="/decisions", key=KEY, logical="logical", cost=None):
        activity = InferenceActivity(self.database, self.scope, "identity", logical_identity=logical)
        request = httpx2.Request(
            "POST", BASE + path, content=json.dumps(body or decision_body()).encode(),
            headers={"Authorization": "Bearer " + key},
        )
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            response = await self.transport(cost=cost).handle_async_request(request)
        finally:
            INFERENCE_ACTIVITY.reset(token)
        await response.aread()
        await response.aclose()
        return response

    async def refused(self, *, body=None, path="/decisions", key=KEY):
        with self.assertRaises(InferenceAdmissionError):
            await self.send(body=body, path=path, key=key)
        self.assertEqual(self.sent, [])
        async with self.sessions() as db:
            self.assertEqual(list((await db.scalars(select(ProductInferenceRequest))).all()), [])

    async def test_request_without_budget_never_leaves(self):
        self.database.settings.inference_budget = None
        await self.refused()

    async def test_request_without_bound_never_leaves(self):
        self.route = route(decision_bound=None)
        await self.refused()

    async def test_bound_for_another_key_never_leaves(self):
        self.route = route(decision_bound=bound(key_sha256=digest("sk-other")))
        await self.refused()

    async def test_bound_for_another_gateway_never_leaves(self):
        self.route = route(decision_bound=bound(gateway_sha256=gateway_scope("https://other.test/v1")))
        await self.refused()

    async def test_wrong_protocol_never_leaves(self):
        self.route = route(protocol="responses", decision_bound=None)
        await self.refused()
        self.route = route()
        await self.refused(path="/responses")

    async def test_retry_or_fallback_fence_is_not_weakened(self):
        await self.refused(body=decision_body(disable_fallbacks=False))
        await self.refused(body=decision_body(num_retries=1))

    async def test_request_above_the_input_bound_never_leaves(self):
        self.database.settings.inference_budget = self.budget.model_copy(update={"request_bytes": 262144})
        await self.refused(body=decision_body(input="x" * 131072))
        self.database.settings.inference_budget = self.budget.model_copy(update={"request_bytes": 1024})
        await self.refused(body=decision_body(input="x" * 1024))

    async def test_budget_above_fifty_dollars_refuses_before_dispatch(self):
        self.database.settings.inference_budget = self.budget.model_copy(update={"max_cost_usd": Decimal("50.01")})
        await self.refused()

    async def test_approved_amendment_above_fifty_allows_one_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            previous = self.budget.model_copy(update={
                "since": datetime.now(UTC) - timedelta(minutes=1), "request_bytes": None,
                "output_limit": 1024,
            })
            raised = previous.model_copy(update={"max_cost_usd": Decimal("50.01")})
            original = grant(previous)
            amended = grant(raised, predecessor=previous, acceptance="acceptance/raised")
            write_state({"DATA_DIR": directory}, {
                "version": 2, "scope_protocol": 2, "scope": "scope", "product_schema": "product",
                "native_schema": "native", "phase": "initialized",
                "secrets": {name: "fixture" for name in (
                    "WORKSPACE_PASSWORD", "SESSION_SECRET", "ENCRYPTION_KEY", "TASKONAUT_NATIVE_ENCRYPTION_KEY",
                )},
                "operating_inference_grant": amended.model_dump(mode="json"),
                "operating_inference_grant_history": [grant_history_entry(original)],
            })
            self.database.settings.installation_root = directory
            self.database.settings.inference_budget = raised
            await self.send()
            self.assertEqual(len(self.sent), 1)

    async def test_active_hold_waits_then_dispatches_once(self):
        async with self.sessions.begin() as db:
            db.add(ProductInferenceRequest(
                id="hold", request_key="hold", logical_key="hold", session_id="session", turn_id="turn",
                actor_id="actor", authority_version="v1", model=ALIAS, gateway_scope=GATEWAY,
                key_hash=KEY_HASH, status="dispatching", created_at=datetime.now(UTC).isoformat(),
                reserved_usd="9.99", owner_pid=1, owner_started=datetime.now(UTC).isoformat(),
            ))
        with patch("taskonaut.product_inference.BUDGET_HOLD_WAIT_SECONDS", 2), \
             patch("taskonaut.product_inference.BUDGET_HOLD_POLL_SECONDS", 0.01):
            task = asyncio.create_task(self.send())
            for _ in range(100):
                if self.service.slots.release_async.await_count:
                    break
                await asyncio.sleep(0.01)
            self.assertFalse(task.done())
            self.assertEqual(self.sent, [])
            async with self.sessions.begin() as db:
                row = await db.get(ProductInferenceRequest, "hold")
                row.status, row.cost_usd, row.cost_source = "completed", "1", "gateway"
            await asyncio.wait_for(task, 1)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.rows_before_send), 2)

    async def test_allowed_choice_reserves_the_bound_before_transport(self):
        await self.send()
        self.assertEqual(len(self.sent), 1)
        row = self.rows_before_send[0]
        expected = self.budget.reservation(ALIAS, output_tokens=256)
        self.assertEqual(row.status, "dispatching")
        self.assertEqual(row.reserved_usd, str(expected))
        self.assertEqual(row.model, ALIAS)
        self.assertEqual(row.gateway_scope, GATEWAY)
        self.assertEqual(row.key_hash, KEY_HASH)
        self.assertLessEqual(expected, Decimal(10))
        wire = json.loads(self.sent[0].content)
        self.assertEqual(wire["model"], MODEL)
        self.assertEqual(wire["num_retries"], 0)
        self.assertIs(wire["disable_fallbacks"], True)
        async with self.sessions() as db:
            standing = await read_standing_budget(db, self.budget)
            self.assertEqual(standing.committed_usd, expected)
            self.assertEqual(standing.remaining_usd, Decimal(10) - expected)

    async def test_full_output_ceiling_is_reserved_and_never_exceeded(self):
        self.route = route(decision_bound=bound(max_output_tokens=1024))
        await self.send()
        row = self.rows_before_send[0]
        expected = self.budget.reservation(ALIAS, output_tokens=1024)
        self.assertEqual(row.reserved_usd, str(expected))
        self.assertEqual(expected, Decimal("0.13312"))
        self.assertLessEqual(expected, Decimal(10))

    async def test_same_logical_key_is_not_reserved_or_sent_twice(self):
        await self.send()
        self.assertEqual(len(self.sent), 1)
        with self.assertRaisesRegex(InferenceAdmissionError, "already dispatched"):
            await self.send()
        self.assertEqual(len(self.sent), 1)
        async with self.sessions() as db:
            self.assertEqual(len(list((await db.scalars(select(ProductInferenceRequest))).all())), 1)

    async def test_reviewer_decision_refusal_prevents_reservation_and_transport(self):
        authorization = self.database.acceptance.authorize_review_decision
        authorization.side_effect = PermissionError("The structured review decision is not assigned.")
        await self.refused()
        authorization.assert_awaited_once()

    def free_output_budget(self, *, output_price=Decimal(0)):
        return InferenceBudget(
            max_input_tokens=131072, request_bytes=131072, max_cost_usd=Decimal(10),
            tariffs=(RouteTariff(
                alias=ALIAS, input_usd_per_million=Decimal("0.042"),
                output_usd_per_million=output_price,
            ),),
        )

    async def test_free_output_route_reserves_input_only_and_records_real_usage(self):
        self.route = route(decision_bound=input_bound())
        self.budget = self.free_output_budget()
        self.database.settings.inference_budget = self.budget
        await self.send(cost="0.00000042")
        row = self.rows_before_send[0]
        expected = Decimal(65536) * Decimal("0.042") / Decimal(1_000_000)
        self.assertEqual(row.reserved_usd, str(expected))
        self.assertGreater(expected, 0)
        async with self.sessions() as db:
            usage = await db.get(InferenceUsage, row.request_key)
            assert usage is not None
            # Output is free, but its reported tokens are still recorded.
            self.assertEqual((usage.input_tokens, usage.output_tokens), (10, 5))
            self.assertEqual((usage.cost_status, Decimal(usage.cost_usd)), ("actual", Decimal("0.00000042")))

    async def test_input_only_bound_with_a_paid_output_tariff_never_leaves(self):
        self.route = route(decision_bound=input_bound())
        self.database.settings.inference_budget = self.free_output_budget(
            output_price=Decimal("0.001"),
        )
        await self.refused()


if __name__ == "__main__":
    unittest.main()
