"""Included-only routes cross the real broker, transport and SDK wire."""

import asyncio
import contextlib
import hashlib
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx2
from app.security import digest
from cryptography.fernet import Fernet
from native.tests.test_inference_budget import AdmissionSession
from opentelemetry.trace import INVALID_SPAN
from pydantic import SecretStr
from pydantic_ai.messages import ModelRequest
from pydantic_ai.models import ModelRequestParameters
from sqlalchemy import delete, event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.acceptance_review import AcceptanceReviewSelection
from taskonaut.agent import inference_models
from taskonaut.agent_graph_contracts import (
    AgentEdge,
    AgentGraphDefinition,
    AgentNode,
    GraphAuthorityPolicy,
    ModelSelection,
)
from taskonaut.agent_graph_models import (
    AgentGraphAdmission,
    AgentGraphDraft,
    AgentGraphReservation,
    AgentGraphRevision,
)
from taskonaut.contracts import RunScope
from taskonaut.database import Database
from taskonaut.inference_budget import InferenceBudget, RouteTariff
from taskonaut.inference_routes import INCLUDED_RESPONSES_FIELDS, InferenceRoute, ReasoningEffort
from taskonaut.inference_usage import (
    INFERENCE_ACTIVITY,
    InferenceActivity,
    InferenceUsage,
    InferenceUsageTransport,
    UsageCapture,
)
from taskonaut.models import Connection, Session, Turn, User
from taskonaut.product_inference import (
    INCLUDED_COST_SOURCE,
    INCLUDED_PROVIDER,
    InferenceAdmissionError,
    ProductInferenceRequest,
    ProductInferenceService,
    included_gateway_scope,
    read_standing_budget,
)
from taskonaut.security import Security
from taskonaut.settings import Settings

BASE = "https://gateway.example.test/v1"
PAID = "sk-paid-credential"
INCLUDED = "sk-included-credential"
ALIAS = "bonus"
MODEL = "vendor/included-model"
INCLUDED_SCOPE = included_gateway_scope(digest(INCLUDED))
KEY_HASH = digest(INCLUDED)


def included_route(alias=ALIAS, model=MODEL):
    return InferenceRoute(
        alias=alias, model=model, transport="litellm", included_only=True,
        supported_efforts=("low", "high"),
        native_window={"model": model, "input_tokens": 200000, "output_tokens": 16000},
    )


def response_body():
    return json.dumps({
        "id": "resp-included", "object": "response", "model": MODEL, "created_at": 1,
        "status": "completed", "output": [{
            "type": "message", "id": "msg", "role": "assistant", "status": "completed",
            "content": [{"type": "output_text", "text": "OK", "annotations": []}],
        }],
        "usage": {"input_tokens": 2, "output_tokens": 2, "total_tokens": 4},
    }).encode()


class IncludedRouteDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{directory.name}/ledger.sqlite")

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
        self.route = included_route()
        self.budget = InferenceBudget(
            output_limit=64, max_input_tokens=1024, max_cost_usd=Decimal(10), tariffs=(),
        )
        self.database = SimpleNamespace(
            sessions=self.sessions,
            settings=SimpleNamespace(
                inference_acceptance=None, inference_budget=self.budget, product_mode="existing",
                models=[ALIAS], model_routes=(self.route,),
                route_for=lambda alias: self.route if alias == ALIAS else (_ for _ in ()).throw(ValueError()),
                gateway_url=BASE, gateway_key=SecretStr(PAID),
                gateway_included_key=SecretStr(INCLUDED), model_timeout_seconds=5,
            ),
            _check_product_turn=AsyncMock(), scope_grants=AsyncMock(return_value=[]),
            tracer=SimpleNamespace(start_span=lambda *_args, **_kwargs: INVALID_SPAN),
            acceptance=SimpleNamespace(authorize_reviewer=AsyncMock(return_value=object())),
        )
        self.product_settings = SimpleNamespace(
            taskonaut_separate_broker=False, taskonaut_runtime_role="broker",
            litellm_api_base=BASE, litellm_api_key=PAID,
            litellm_included_api_key=INCLUDED, max_concurrent_model_requests=2,
            max_agent_iterations=0, model_timeout_seconds=5,
            cloudflare_access_client_id="", public_url="https://broker.example.test",
            session_secret="broker-test-secret",
        )
        store = SimpleNamespace(database=SimpleNamespace(check_owner=Mock()))
        self.service = ProductInferenceService(self.database, self.product_settings, store)
        self.service.started = True
        self.service.verify_gateway_model = AsyncMock()
        self.service.slots = SimpleNamespace(
            capacity=2, acquire=AsyncMock(return_value=object()), release_async=AsyncMock(),
            ownership=lambda: (1, datetime.now(UTC).isoformat()), check=Mock(),
        )
        self.service._check_owner()
        store.database.check_owner.assert_called_once_with()
        self.service.slots.check.assert_called_once_with()
        self.database.product_inference = self.service
        self.scope = RunScope(
            turn_id="turn", session_id="session", actor_id="actor", model=ALIAS,
            surface="review", acceptance_review_id="review", product_grant=SimpleNamespace(authority_version="v1"),
        )
        async with self.sessions.begin() as db:
            db.add(Turn(
                id="turn", session_id="session", actor_id="actor", request_key="turn",
                request_fingerprint="f", prompt="fixture", model=ALIAS, status="running",
                workflow_id="turn",
            ))

    async def asyncTearDown(self):
        await self.engine.dispose()

    async def reset_ledger(self):
        async with self.sessions.begin() as db:
            await db.execute(delete(ProductInferenceRequest))
            await db.execute(delete(InferenceUsage))

    async def dispatch(self, *, status=200, headers=None, body=None, streaming=False,
                       request_headers=None, content=None, handler=None):
        headers = dict(headers or {})
        if "content-type" not in headers:
            headers["content-type"] = "text/event-stream" if streaming else "application/json"
        sent = []

        async def gateway(request):
            sent.append(request)
            if handler is not None:
                return await handler(request, len(sent))
            content_value = body if body is not None else response_body()
            return httpx2.Response(
                status, headers=headers,
                stream=httpx2.ByteStream(content_value),
            )

        if content is None:
            payload = {
                "model": MODEL, "input": "hello", "reasoning": {"effort": "high"},
            }
            content = json.dumps(payload).encode()
        async with httpx2.AsyncClient() as client:
            request = self.service.upstream_request(client, "responses", content, self.scope)
        if request_headers:
            for name, value in request_headers.items():
                request.headers[name] = value
        activity = InferenceActivity(
            self.database, self.scope, "included-attempt", logical_identity="included-logical",
        )
        transport = InferenceUsageTransport(
            httpx2.MockTransport(gateway), require_admission=True, settings=self.database.settings,
        )
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            response = await transport.handle_async_request(request)
            await response.aread()
            await response.aclose()
        finally:
            INFERENCE_ACTIVITY.reset(token)
            await transport.aclose()
        return sent, response

    async def rows(self):
        async with self.sessions() as db:
            request = (await db.scalars(select(ProductInferenceRequest))).one()
            usage = (await db.scalars(select(InferenceUsage))).one()
            standing = await read_standing_budget(db, self.budget)
            return request, usage, standing

    async def test_broker_wire_uses_included_credential_and_records_proven_missing_price(self):
        sent, response = await self.dispatch(
            headers={
                "x-inference-billing": "included-only",
                "x-litellm-model-id": MODEL,
                "x-litellm-call-id": "call-included",
            },
            request_headers={
                "x-inference-billing": "included-only",
                "x-litellm-model-id": MODEL,
                "x-inference-dispatch": "not-sent",
                "x-litellm-response-cost": "0",
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(sent), 1)
        gateway_request = sent[0]
        self.assertEqual(gateway_request.headers["authorization"], "Bearer " + INCLUDED)
        self.assertNotIn("x-inference-billing", gateway_request.headers)
        self.assertNotIn("x-litellm-model-id", gateway_request.headers)
        self.assertNotIn("x-litellm-response-cost", gateway_request.headers)
        self.assertNotIn("x-inference-dispatch", gateway_request.headers)
        self.assertEqual(json.loads(gateway_request.content)["model"], MODEL)
        self.assertEqual(self.service.verify_gateway_model.await_args.args[0], self.scope)
        request, usage, standing = await self.rows()
        self.assertEqual((request.model, request.gateway_scope, request.key_hash), (ALIAS, INCLUDED_SCOPE, KEY_HASH))
        self.assertEqual((usage.id, usage.request_key, usage.model, usage.provider, usage.provider_scope),
                         (request.request_key, request.request_key, ALIAS, INCLUDED_PROVIDER, INCLUDED_SCOPE))
        self.assertEqual((request.status, usage.status), ("completed", "completed"))
        self.assertIsNone(request.cost_usd)
        self.assertIsNone(usage.cost_usd)
        self.assertEqual(usage.cost_status, "missing")
        self.assertEqual((request.cost_source, usage.cost_source), (INCLUDED_COST_SOURCE, INCLUDED_COST_SOURCE))
        self.assertIsNone(request.reserved_usd)
        self.assertEqual((standing.excluded_subscription_requests, standing.coverage,
                          standing.settled_usd, standing.open_reservations_usd,
                          standing.unknown_dispatched_count), (1, "complete", Decimal(0), Decimal(0), 0))

    async def _reviewer_fallback_fixture(self):
        metered = InferenceRoute(
            alias="metered", model="vendor/metered-model", transport="litellm", supported_efforts=("medium",),
        )
        self.database.settings.models = [ALIAS, "metered"]
        routes = {ALIAS: self.route, "metered": metered}
        self.database.settings.route_for = lambda alias: routes[alias]
        self.database.settings.model_routes = (self.route, metered)
        self.budget = InferenceBudget(
            output_limit=64, max_input_tokens=1024, max_cost_usd=Decimal(10),
            tariffs=(RouteTariff(
                alias="metered", input_usd_per_million=Decimal(1), output_usd_per_million=Decimal(2),
            ),),
        )
        self.database.settings.inference_budget = self.budget
        self.scope.model = ALIAS
        self.scope.graph = None
        self.scope.acceptance_review_id = "review"
        self.scope.acceptance_review = AcceptanceReviewSelection.model_validate({
            "primary": {"model": ALIAS, "effort": "low"},
            "fallback": {"model": "metered", "effort": "medium"},
        })
        return metered

    async def test_metered_waits_while_included_response_is_dispatching(self):
        metered = await self._reviewer_fallback_fixture()
        finish = asyncio.Event()
        sends = []

        class DelayedStream(httpx2.AsyncByteStream):
            async def __aiter__(self):
                await finish.wait()
                yield response_body()

        async def handler(request):
            sends.append(request)
            return httpx2.Response(
                200, headers={"content-type": "application/json", "x-inference-billing": "included-only",
                              "x-litellm-model-id": MODEL},
                stream=DelayedStream(),
            )

        async def open_included():
            content = json.dumps({"model": MODEL, "input": "hello", "reasoning": {"effort": "low"}}).encode()
            async with httpx2.AsyncClient() as client:
                request = self.service.upstream_request(client, "responses", content, self.scope)
            activity = InferenceActivity(self.database, self.scope, "included", logical_identity="included")
            token = INFERENCE_ACTIVITY.set(activity)
            transport = InferenceUsageTransport(
                httpx2.MockTransport(handler), require_admission=True, settings=self.database.settings,
            )
            try:
                return await transport.handle_async_request(request), transport
            finally:
                INFERENCE_ACTIVITY.reset(token)

        with patch("taskonaut.product_inference.BUDGET_HOLD_WAIT_SECONDS", 2), \
             patch("taskonaut.product_inference.BUDGET_HOLD_POLL_SECONDS", 0.01):
            included = asyncio.create_task(open_included())
            response, transport = await asyncio.wait_for(included, 1)
            try:
                self.assertTrue(included.done())
                self.assertEqual(len(self.service.active_included), 1)
                self.service.model_route = lambda scope: metered
                self.service.validate_request = lambda request, capture: ("metered-gateway", "metered-key")
                scope = replace(self.scope, model="metered")
                probe = InferenceActivity(self.database, scope, "probe", logical_identity="probe")
                probe_request = httpx2.Request("POST", BASE + "/responses", json={"model": "metered"})
                with patch("taskonaut.product_inference._active_included_pair", return_value=False):
                    with self.assertRaises(InferenceAdmissionError) as caught:
                        await self.service.admit(probe_request, probe.capture(probe_request))
                    self.assertEqual(caught.exception.basis, "incomplete_coverage")
                activity = InferenceActivity(self.database, scope, "paid", logical_identity="paid")
                request = httpx2.Request("POST", BASE + "/responses", json={"model": "metered"})
                capture = activity.capture(request)
                releases = self.service.slots.release_async.await_count
                paid_task = asyncio.create_task(self.service.admit(request, capture))
                for _ in range(100):
                    if self.service.slots.release_async.await_count > releases:
                        break
                    await asyncio.sleep(0.01)
                self.assertFalse(paid_task.done())
                finish.set()
                self.assertEqual(response.status_code, 200)
                await response.aread()
                await response.aclose()
                paid = await asyncio.wait_for(paid_task, 1)
                await paid.close()
                self.assertEqual(len(sends), 1)
                async with self.sessions() as db:
                    standing = await read_standing_budget(db, self.budget)
                    rows = (await db.scalars(select(ProductInferenceRequest))).all()
                    self.assertEqual((standing.coverage, standing.excluded_subscription_requests), ("complete", 1))
                    self.assertEqual(len(rows), 2)
                    self.assertEqual(sum(row.reserved_usd is not None for row in rows), 1)
            finally:
                finish.set()
                await response.aclose()
                await transport.aclose()
        self.assertEqual(self.service.slots.acquire.await_count, self.service.slots.release_async.await_count)

    async def test_reviewer_included_primary_falls_back_to_metered_selection(self):
        metered = await self._reviewer_fallback_fixture()
        refusal = json.dumps({
            "error": {
                "message": "No subscription has an approved remaining allowance.",
                "type": "internal_server_error", "code": "503",
            },
        }).encode()
        paid_payload = json.loads(response_body())
        paid_payload["model"] = metered.model
        paid_body = json.dumps(paid_payload).encode()

        async def handler(_request, index):
            if index == 1:
                return httpx2.Response(
                    503,
                    headers={
                        "content-type": "application/json",
                        "content-length": str(len(refusal)),
                        "x-inference-dispatch": "not-sent",
                        "x-litellm-model-id": MODEL,
                    },
                    stream=httpx2.ByteStream(refusal),
                )
            return httpx2.Response(
                200,
                headers={
                    "content-type": "application/json",
                    "content-length": str(len(paid_body)),
                    "x-litellm-response-cost": "0.001",
                },
                stream=httpx2.ByteStream(paid_body),
            )

        sent, response = await self.dispatch(
            handler=handler,
            content=json.dumps({
                "model": MODEL, "input": "hello", "reasoning": {"effort": "low"},
                "max_output_tokens": 32,
            }).encode(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0].headers["authorization"], "Bearer " + INCLUDED)
        self.assertEqual(json.loads(sent[0].content)["reasoning"], {"effort": "low"})
        self.assertEqual(sent[1].headers["authorization"], "Bearer " + PAID)
        fallback_body = json.loads(sent[1].content)
        self.assertEqual(fallback_body["model"], metered.model)
        self.assertEqual(fallback_body["reasoning"], {"effort": "medium"})
        self.assertEqual((fallback_body["num_retries"], fallback_body["disable_fallbacks"]), (0, True))
        async with self.sessions() as db:
            requests = list((await db.scalars(select(ProductInferenceRequest))).all())
            standing = await read_standing_budget(db, self.budget)
        primary = next(row for row in requests if row.model == ALIAS)
        paid = next(row for row in requests if row.model == "metered")
        self.assertEqual(primary.status, "not_dispatched")
        self.assertEqual(paid.status, "completed")
        self.assertEqual(paid.reserved_usd, str(self.budget.reservation("metered")))
        self.assertEqual(paid.cost_usd, "0.001")
        self.assertEqual((standing.excluded_subscription_requests, standing.coverage), (0, "complete"))

    async def test_reviewer_without_configured_fallback_keeps_rejection(self):
        await self._reviewer_fallback_fixture()
        self.scope.acceptance_review = AcceptanceReviewSelection.model_validate({
            "primary": {"model": ALIAS, "effort": "low"},
        })
        refusal = json.dumps({
            "error": {
                "message": "No subscription has an approved remaining allowance.",
                "type": "internal_server_error", "code": "503",
            },
        }).encode()

        async def handler(_request, _index):
            return httpx2.Response(
                503,
                headers={
                    "content-type": "application/json",
                    "content-length": str(len(refusal)),
                    "x-inference-dispatch": "not-sent",
                    "x-litellm-model-id": MODEL,
                },
                stream=httpx2.ByteStream(refusal),
            )

        sent, response = await self.dispatch(
            handler=handler,
            content=json.dumps({
                "model": MODEL, "input": "hello", "reasoning": {"effort": "low"},
            }).encode(),
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual((response.status_code, response.content), (503, refusal))

    async def test_reviewer_without_selection_receipt_ignores_current_configuration(self):
        await self._reviewer_fallback_fixture()
        self.scope.acceptance_review = None
        self.database.settings.acceptance_review = AcceptanceReviewSelection.model_validate({
            "primary": {"model": ALIAS, "effort": "low"},
            "fallback": {"model": "metered", "effort": "medium"},
        })
        refusal = json.dumps({
            "error": {
                "message": "No subscription has an approved remaining allowance.",
                "type": "internal_server_error", "code": "503",
            },
        }).encode()

        async def handler(_request, _index):
            return httpx2.Response(
                503,
                headers={
                    "content-type": "application/json",
                    "content-length": str(len(refusal)),
                    "x-inference-dispatch": "not-sent",
                    "x-litellm-model-id": MODEL,
                },
                stream=httpx2.ByteStream(refusal),
            )

        sent, response = await self.dispatch(
            handler=handler,
            content=json.dumps({
                "model": MODEL, "input": "hello", "reasoning": {"effort": "low"},
            }).encode(),
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual((response.status_code, response.content), (503, refusal))

    async def test_reviewer_wire_effort_must_match_its_admitted_selection(self):
        await self._reviewer_fallback_fixture()
        with self.assertRaises(InferenceAdmissionError):
            await self.dispatch(content=json.dumps({
                "model": MODEL, "input": "hello", "reasoning": {"effort": "high"},
            }).encode())

    async def test_explicit_zero_price_from_gateway_is_consistent_included_proof(self):
        zero_body = json.loads(response_body())
        zero_body["usage"]["cost"] = "0"
        sent, _response = await self.dispatch(
            headers={
                "x-inference-billing": "included-only",
                "x-litellm-model-id": MODEL,
                "x-litellm-response-cost": "0.00",
            },
            body=json.dumps(zero_body).encode(),
        )
        self.assertEqual(len(sent), 1)
        request, usage, standing = await self.rows()
        self.assertEqual((request.cost_usd, usage.cost_usd, usage.cost_status), ("0", "0", "actual"))
        self.assertEqual((request.cost_source, usage.cost_source), (INCLUDED_COST_SOURCE, INCLUDED_COST_SOURCE))
        self.assertEqual(standing.excluded_subscription_requests, 1)
        self.assertEqual(standing.coverage, "complete")
        self.assertEqual(standing.settled_usd, Decimal(0))

    async def test_incomplete_stream_and_missing_or_conflicting_evidence_fail_closed(self):
        success_headers = {"x-inference-billing": "included-only", "x-litellm-model-id": MODEL}
        incomplete = json.loads(response_body())
        incomplete["status"] = "incomplete"
        errored = json.loads(response_body())
        errored["error"] = {"type": "server_error"}
        no_status = json.loads(response_body())
        no_status.pop("status")
        failed_event = json.dumps({
            "type": "response.failed",
            "response": {
                "id": "resp-stream", "object": "response", "model": MODEL, "created_at": 1,
                "status": "failed",
                "usage": {"input_tokens": 2, "output_tokens": 2, "total_tokens": 4},
            },
        }).encode()
        wrong_status_event = json.dumps({
            "type": "response.completed",
            "response": {
                "id": "resp-stream", "object": "response", "model": MODEL, "created_at": 1,
                "status": "failed",
                "usage": {"input_tokens": 2, "output_tokens": 2, "total_tokens": 4},
            },
        }).encode()
        cases = (
            ("missing billing header", 200, {"x-litellm-model-id": MODEL}, response_body(), False),
            ("wrong billing header", 200, {"x-inference-billing": "metered", "x-litellm-model-id": MODEL},
             response_body(), False),
            ("missing model header", 200, {"x-inference-billing": "included-only"}, response_body(), False),
            ("wrong model header", 200, {"x-inference-billing": "included-only", "x-litellm-model-id": ALIAS},
             response_body(), False),
            ("positive price", 200, {**success_headers, "x-litellm-response-cost": "0.25"},
             response_body(), False),
            ("conflicting prices", 200, {**success_headers, "x-litellm-response-cost": "0"},
             json.dumps({**json.loads(response_body()), "usage": {
                 "input_tokens": 2, "output_tokens": 2, "total_tokens": 4, "cost": "0.25",
             }}).encode(), False),
            ("invalid price", 200, {**success_headers, "x-litellm-response-cost": "not-money"},
             response_body(), False),
            ("http failure", 500, success_headers, b'{"error":{"type":"server_error"}}', False),
            ("incomplete stream", 200, success_headers,
             b'event: response.output_text.delta\ndata: {"type":"response.output_text.delta","delta":"x"}\n\n', True),
            ("nonstream incomplete response", 200, success_headers, json.dumps(incomplete).encode(), False),
            ("nonstream error response", 200, success_headers, json.dumps(errored).encode(), False),
            ("nonstream missing status", 200, success_headers, json.dumps(no_status).encode(), False),
            ("done sentinel alone", 200, success_headers, b"data: [DONE]\n\n", True),
            ("failed stream event", 200, success_headers,
             b"event: response.failed\ndata: " + failed_event + b"\n\n", True),
            ("completed event with failed nested status", 200, success_headers,
             b"event: response.completed\ndata: " + wrong_status_event + b"\n\n", True),
        )
        for index, (label, status, headers, body, streaming) in enumerate(cases):
            with self.subTest(case=label):
                await self.reset_ledger()
                sent, _response = await self.dispatch(
                    status=status, headers=headers, body=body, streaming=streaming,
                    request_headers={
                        "x-inference-billing": "included-only", "x-litellm-model-id": MODEL,
                        "x-inference-dispatch": "not-sent",
                    },
                    content=json.dumps({
                        "model": MODEL, "input": f"case-{index}", "reasoning": {"effort": "high"},
                    }).encode(),
                )
                self.assertEqual(len(sent), 1)
                self.assertEqual(sent[0].headers["authorization"], "Bearer " + INCLUDED)
                self.assertNotIn("x-inference-billing", sent[0].headers)
                self.assertNotIn("x-litellm-model-id", sent[0].headers)
                self.assertNotIn("x-inference-dispatch", sent[0].headers)
                request, usage, standing = await self.rows()
                self.assertIsNone(request.cost_usd)
                self.assertIsNone(usage.cost_usd)
                self.assertIsNone(request.cost_source)
                self.assertIsNone(usage.cost_source)
                self.assertEqual(standing.excluded_subscription_requests, 0)
                self.assertEqual(standing.unknown_dispatched_count, 1)
                self.assertEqual(standing.coverage, "incomplete")
                self.assertEqual(standing.settled_usd, Decimal(0))

    async def test_completed_stream_proves_included_attempt(self):
        event = {
            "type": "response.completed",
            "response": {
                "id": "resp-stream", "object": "response", "model": MODEL, "created_at": 1,
                "status": "completed", "usage": {
                    "input_tokens": 2, "output_tokens": 2, "total_tokens": 4, "cost": "0",
                },
            },
        }
        body = b"event: response.completed\ndata: " + json.dumps(event).encode() + b"\n\n"
        sent, _response = await self.dispatch(
            headers={
                "x-inference-billing": "included-only", "x-litellm-model-id": MODEL,
                "x-litellm-response-cost": "0",
            },
            body=body, streaming=True,
            content=json.dumps({
                "model": MODEL, "input": "hello", "stream": True, "reasoning": {"effort": "high"},
            }).encode(),
        )
        self.assertEqual(len(sent), 1)
        request, usage, standing = await self.rows()
        self.assertEqual((request.status, usage.status, usage.cost_status), ("completed", "completed", "actual"))
        self.assertEqual(usage.cost_usd, "0")
        self.assertEqual((request.cost_source, usage.cost_source), (INCLUDED_COST_SOURCE, INCLUDED_COST_SOURCE))
        self.assertEqual(standing.excluded_subscription_requests, 1)

    async def test_included_stream_without_response_object_has_no_completion_proof(self):
        body = b'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'
        with self.assertRaisesRegex(RuntimeError, "without a completed response"):
            await self.dispatch(
                headers={"x-inference-billing": "included-only", "x-litellm-model-id": MODEL},
                body=body, streaming=True,
                content=json.dumps({
                    "model": MODEL, "input": "hello", "stream": True, "reasoning": {"effort": "high"},
                }).encode(),
            )
        request, usage, standing = await self.rows()
        self.assertIsNone(request.cost_usd)
        self.assertEqual(usage.cost_status, "missing")
        self.assertEqual(standing.excluded_subscription_requests, 0)

    async def test_conflicting_stream_terminals_never_prove_included_receipt(self):
        class UntimedAsyncio:
            # This case proves terminal classification, not the write deadline:
            # keep the real SQL write and remove only its wall-clock race.
            def __getattr__(self, name):
                return getattr(asyncio, name)

            def timeout(self, *_args, **_kwargs):
                return contextlib.nullcontext()

        complete = {
            "type": "response.completed",
            "response": {"object": "response", "status": "completed", "usage": {"cost": "0", "output_tokens": 2}},
        }
        failed = {"type": "response.failed", "response": {"object": "response", "status": "failed"}}
        other = {**complete, "response": {**complete["response"], "usage": {"cost": "0", "output_tokens": 3}}}
        for events in ((failed, complete), (complete, failed), (complete, other)):
            with self.subTest(first=events[0]["type"], second=events[1]["type"]):
                await self.reset_ledger()
                body = b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)
                with patch("taskonaut.inference_usage.asyncio", UntimedAsyncio()), \
                     self.assertRaisesRegex(RuntimeError, "without a completed response"):
                    await self.dispatch(
                        headers={"x-inference-billing": "included-only", "x-litellm-model-id": MODEL,
                                 "x-litellm-response-cost": "0"},
                        body=body, streaming=True,
                        content=json.dumps({
                            "model": MODEL, "input": "hello", "stream": True, "reasoning": {"effort": "high"},
                        }).encode(),
                    )
                request, usage, standing = await self.rows()
                self.assertEqual((request.status, usage.status), ("unknown", "interrupted"))
                self.assertEqual(usage.coverage_error, "inconsistent_response_terminal")
                if events[1] is other:
                    self.assertEqual(usage.output_tokens, 2)
                self.assertIsNone(request.cost_usd)
                self.assertIsNone(usage.cost_usd)
                self.assertEqual(usage.cost_status, "missing")
                self.assertEqual(standing.excluded_subscription_requests, 0)
                self.assertEqual(standing.unknown_dispatched_count, 1)
                self.assertEqual(standing.coverage, "incomplete")

    async def test_usage_write_error_and_timeout_fail_closed_without_provider_retry(self):
        headers = {
            "x-inference-billing": "included-only",
            "x-litellm-model-id": MODEL,
            "x-litellm-response-cost": "0",
        }

        async def blocked(_capture):
            await asyncio.Event().wait()

        for case in ("error", "timeout"):
            with self.subTest(case=case):
                await self.reset_ledger()
                observe = AsyncMock(
                    side_effect=RuntimeError("database is locked") if case == "error" else blocked,
                )
                deadline = (
                    patch("taskonaut.inference_usage.WRITE_TIMEOUT_SECONDS", 0.05)
                    if case == "timeout" else contextlib.nullcontext()
                )
                with patch.object(self.service, "observe", observe), deadline:
                    sent, response = await self.dispatch(headers=headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(sent), 1)
                self.assertEqual(observe.await_count, 1)
                request, usage, standing = await self.rows()
                self.assertEqual((request.status, usage.status), ("dispatching", "pending"))
                self.assertIsNone(request.cost_usd)
                self.assertIsNone(usage.cost_usd)
                self.assertEqual(usage.cost_status, "missing")
                self.assertEqual(standing.excluded_subscription_requests, 0)
                self.assertEqual(standing.coverage, "incomplete")
                self.assertEqual(standing.unknown_dispatched_count, 1)
                self.assertEqual(standing.settled_usd, Decimal(0))

    async def test_unterminated_completion_cannot_become_included_proof_during_finish(self):
        body = b'data: {"type":"response.completed","response":{"object":"response","status":"completed"}}'
        with self.assertRaisesRegex(RuntimeError, "without a completed response"):
            await self.dispatch(
                headers={"x-inference-billing": "included-only", "x-litellm-model-id": MODEL,
                         "x-litellm-response-cost": "0"},
                body=body, streaming=True,
                content=json.dumps({
                    "model": MODEL, "input": "hello", "stream": True, "reasoning": {"effort": "high"},
                }).encode(),
            )
        request, usage, standing = await self.rows()
        self.assertEqual((request.status, usage.status), ("unknown", "interrupted"))
        self.assertIsNone(request.cost_usd)
        self.assertEqual(usage.cost_status, "missing")
        self.assertEqual(standing.excluded_subscription_requests, 0)

    async def _fallback_fixture(self, primary, fallback, *, fallback_effort="high"):
        self.database.settings.models = [primary.alias, fallback.alias]
        routes = {primary.alias: primary, fallback.alias: fallback}
        self.database.settings.route_for = lambda alias: routes[alias]
        self.database.settings.model_routes = (primary, fallback)
        self.budget = InferenceBudget(
            output_limit=64, max_input_tokens=1024, max_cost_usd=Decimal(10),
            tariffs=(RouteTariff(
                alias="metered", input_usd_per_million=Decimal(1),
                output_usd_per_million=Decimal(2),
            ),),
        )
        self.database.settings.inference_budget = self.budget
        self.database.authorize_scope = AsyncMock()
        node = AgentNode(
            id="agent", label="Agent", outcomes=("done",),
            selection=ModelSelection(model=primary.alias, effort="high"),
            fallback_model=fallback.alias,
            fallback_effort=fallback_effort,
        )
        self.database.graphs = SimpleNamespace(
            admit_inference=AsyncMock(return_value=None), authorize=AsyncMock(return_value=node),
            remaining_seconds=AsyncMock(return_value=60),
        )
        self.scope.model = primary.alias
        self.scope.graph = SimpleNamespace(
            run_id="turn", visit=1, node_id="agent", graph=SimpleNamespace(revision=1),
            manifest_digest="manifest", policy_digest="policy", selection=None, invocation_id=None,
        )

    async def test_included_affinity_is_scoped_to_one_authorized_graph_visit(self):
        metered = InferenceRoute(
            alias="metered", model="vendor/metered", transport="litellm", supported_efforts=("high",),
        )
        await self._fallback_fixture(self.route, metered)

        async def group(text):
            await self.reset_ledger()
            sent, _ = await self.dispatch(
                request_headers={"x-litellm-session-id": "foreign", "x-litellm-trace-id": "foreign"},
                content=json.dumps({"model": MODEL, "input": text, "reasoning": {"effort": "high"}}).encode(),
                headers={"x-inference-billing": "included-only", "x-litellm-model-id": MODEL},
            )
            request, = sent
            self.assertNotIn("x-litellm-trace-id", request.headers)
            self.assertEqual(json.loads(request.content)["input"], text)
            return request.headers["x-litellm-session-id"], request.headers["x-litellm-call-id"]

        first, call_id = await group("before tool")
        self.assertRegex(first, r"^[0-9a-f]{64}$")
        second, next_call_id = await group("after tool")
        self.assertEqual(first, second)
        self.assertNotEqual(call_id, next_call_id)
        self.scope.graph.visit += 1
        self.assertNotEqual(first, (await group("another visit"))[0])

    async def test_missing_included_proof_never_falls_back_to_the_paid_route(self):
        metered = InferenceRoute(
            alias="metered", model="vendor/metered", transport="litellm", supported_efforts=("high",),
        )
        await self._fallback_fixture(self.route, metered)
        sent, _response = await self.dispatch(
            headers={"x-litellm-model-id": MODEL},
            content=json.dumps({
                "model": MODEL, "input": "hello", "reasoning": {"effort": "high"},
            }).encode(),
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].headers["authorization"], "Bearer " + INCLUDED)
        _request, _usage, standing = await self.rows()
        self.assertEqual(standing.excluded_subscription_requests, 0)
        self.assertEqual(standing.coverage, "incomplete")

    async def test_proven_pre_dispatch_proof_classifies_without_configured_fallback(self):
        metered = InferenceRoute(
            alias="metered", model="vendor/metered", transport="litellm", supported_efforts=("high",),
        )
        await self._fallback_fixture(self.route, metered)
        node = AgentNode(
            id="agent", label="Agent", outcomes=("done",),
            selection=ModelSelection(model=ALIAS, effort="high"),
        )
        self.database.graphs.authorize = AsyncMock(return_value=node)
        refusal = json.dumps({
            "error": {
                "message": "No subscription has an approved remaining allowance.",
                "type": "internal_server_error", "code": "503",
            },
        }).encode()

        async def handler(_request, _index):
            return httpx2.Response(
                503,
                headers={
                    "content-type": "application/json",
                    "content-length": str(len(refusal)),
                    "x-inference-dispatch": "not-sent",
                    "x-litellm-model-id": MODEL,
                    "x-litellm-response-cost": "0",
                },
                stream=httpx2.ByteStream(refusal),
            )

        sent, response = await self.dispatch(
            handler=handler,
            content=json.dumps({
                "model": MODEL, "input": "hello", "reasoning": {"effort": "high"},
            }).encode(),
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.content, refusal)
        async with self.sessions() as db:
            request = (await db.scalars(select(ProductInferenceRequest))).one()
            usage = (await db.scalars(select(InferenceUsage))).one()
            standing = await read_standing_budget(db, self.budget)
        self.assertEqual(request.status, "not_dispatched")
        self.assertEqual(usage.coverage_error, "not_dispatched")
        self.assertEqual((standing.coverage, standing.unknown_dispatched_count,
                          standing.excluded_subscription_requests, standing.settled_usd),
                         ("complete", 0, 0, Decimal(0)))

    async def test_proven_pre_dispatch_proof_classifies_with_nonreplayable_payload(self):
        metered = InferenceRoute(
            alias="metered", model="vendor/metered", transport="litellm", supported_efforts=("high",),
        )
        await self._fallback_fixture(self.route, metered, fallback_effort="high")
        self.service.validate_request = lambda request, capture: (INCLUDED_SCOPE, KEY_HASH)
        refusal = json.dumps({
            "error": {"type": "internal_server_error", "code": "503"},
        }).encode()

        async def handler(_request, _index):
            return httpx2.Response(
                503,
                headers={
                    "content-type": "application/json",
                    "content-length": str(len(refusal)),
                    "x-inference-dispatch": "not-sent",
                    "x-litellm-model-id": MODEL,
                },
                stream=httpx2.ByteStream(refusal),
            )

        sent, response = await self.dispatch(
            handler=handler,
            content=json.dumps({
                "model": MODEL, "input": "hello", "reasoning": {"effort": "high"},
                "previous_response_id": "resp-prev",
            }).encode(),
        )
        self.assertEqual(len(sent), 1)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.content, refusal)
        async with self.sessions() as db:
            request = (await db.scalars(select(ProductInferenceRequest))).one()
            usage = (await db.scalars(select(InferenceUsage))).one()
            standing = await read_standing_budget(db, self.budget)
        self.assertEqual(request.status, "not_dispatched")
        self.assertEqual(usage.coverage_error, "not_dispatched")
        self.assertEqual((standing.coverage, standing.unknown_dispatched_count,
                          standing.excluded_subscription_requests, standing.settled_usd),
                         ("complete", 0, 0, Decimal(0)))

    async def test_proven_pre_dispatch_503_switches_included_to_paid(self):
        metered = InferenceRoute(
            alias="metered", model="vendor/metered-model", transport="litellm",
            supported_efforts=("high",),
        )
        await self._fallback_fixture(self.route, metered)
        refusal = json.dumps({
            "error": {
                "message": "No subscription has an approved remaining allowance.",
                "type": "internal_server_error", "code": "503",
            },
        }).encode()
        paid_payload = json.loads(response_body())
        paid_payload["model"] = metered.model
        paid_body = json.dumps(paid_payload).encode()

        async def handler(request, index):
            if index == 1:
                return httpx2.Response(
                    503,
                    headers={
                        "content-type": "application/json",
                        "content-length": str(len(refusal)),
                        "x-inference-dispatch": "not-sent",
                        "x-litellm-model-id": MODEL,
                    },
                    stream=httpx2.ByteStream(refusal),
                )
            return httpx2.Response(
                200,
                headers={
                    "content-type": "application/json",
                    "content-length": str(len(paid_body)),
                    "x-litellm-response-cost": "0.001",
                },
                stream=httpx2.ByteStream(paid_body),
            )

        sent, response = await self.dispatch(
            handler=handler,
            request_headers={"x-inference-dispatch": "not-sent"},
            content=json.dumps({
                "model": MODEL, "input": "hello", "reasoning": {"effort": "high"},
                "max_output_tokens": 32,
            }).encode(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0].headers["authorization"], "Bearer " + INCLUDED)
        self.assertNotIn("x-inference-dispatch", sent[0].headers)
        self.assertIn("x-litellm-session-id", sent[0].headers)
        self.assertNotIn("x-litellm-session-id", sent[1].headers)
        self.assertEqual(sent[1].headers["authorization"], "Bearer " + PAID)
        for header in (
            "x-inference-dispatch", "x-inference-billing", "x-litellm-model-id",
            "x-litellm-response-cost",
        ):
            self.assertNotIn(header, sent[1].headers)
        fallback_body = json.loads(sent[1].content)
        self.assertEqual(fallback_body["model"], metered.model)
        self.assertEqual(fallback_body["reasoning"], {"effort": "high"})
        self.assertEqual((fallback_body["num_retries"], fallback_body["disable_fallbacks"]), (0, True))
        async with self.sessions() as db:
            requests = list((await db.scalars(select(ProductInferenceRequest))).all())
            usages = list((await db.scalars(select(InferenceUsage))).all())
            standing = await read_standing_budget(db, self.budget)
        self.assertEqual(len(requests), 2)
        self.assertEqual(len({row.request_key for row in requests}), 2)
        self.assertEqual({row.request_key for row in requests}, {row.request_key for row in usages})
        primary = next(row for row in requests if row.model == ALIAS)
        paid = next(row for row in requests if row.model == "metered")
        primary_usage = next(row for row in usages if row.model == ALIAS)
        paid_usage = next(row for row in usages if row.model == "metered")
        self.assertEqual(primary.status, "not_dispatched")
        self.assertEqual((primary.cost_usd, primary.cost_source, primary.reserved_usd), (None, None, None))
        self.assertEqual((primary.gateway_scope, primary.key_hash), (INCLUDED_SCOPE, KEY_HASH))
        self.assertEqual(
            (primary_usage.provider, primary_usage.status, primary_usage.coverage_error,
             primary_usage.cost_usd, primary_usage.cost_source),
            (INCLUDED_PROVIDER, "failed", "not_dispatched", None, None),
        )
        self.assertEqual(paid.status, "completed")
        self.assertEqual(paid.reserved_usd, str(self.budget.reservation("metered")))
        self.assertEqual(paid.cost_usd, "0.001")
        self.assertEqual((paid_usage.provider, paid_usage.model), ("litellm", "metered"))
        self.assertEqual((paid_usage.graph_node_id, paid_usage.graph_visit), ("agent", 1))
        self.assertEqual((primary_usage.graph_node_id, primary_usage.graph_visit), ("agent", 1))
        self.assertEqual(standing.excluded_subscription_requests, 0)
        self.assertEqual(standing.coverage, "complete")
        self.assertEqual(standing.settled_usd, Decimal("0.001"))

    async def test_pre_dispatch_zero_cost_accepts_both_requested_stream_modes(self):
        metered = InferenceRoute(
            alias="metered", model="vendor/metered-model", transport="litellm",
            supported_efforts=("high",),
        )
        await self._fallback_fixture(self.route, metered)
        refusal = json.dumps({
            "error": {
                "message": "No subscription has an approved remaining allowance.",
                "type": "internal_server_error", "code": "503",
            },
        }).encode()
        paid_payload = json.loads(response_body())
        paid_payload["model"] = metered.model
        paid_payload["usage"]["cost"] = "0.001"
        paid_body = json.dumps(paid_payload).encode()
        paid_stream = json.dumps({
            "type": "response.completed",
            "response": paid_payload,
        }).encode()
        paid_sse = b"event: response.completed\ndata: " + paid_stream + b"\n\n"

        for stream_requested in (False, True):
            with self.subTest(stream=stream_requested):
                await self.reset_ledger()

                async def handler(request, index):
                    if index == 1:
                        return httpx2.Response(
                            503,
                            headers={
                                "content-type": "application/json",
                                "content-length": str(len(refusal)),
                                "x-inference-dispatch": "not-sent",
                                "x-litellm-model-id": MODEL,
                                "x-litellm-response-cost": "0.00",
                            },
                            stream=httpx2.ByteStream(refusal),
                        )
                    body = paid_sse if json.loads(request.content).get("stream") is True else paid_body
                    return httpx2.Response(
                        200,
                        headers={
                            "content-type": "text/event-stream" if body is paid_sse else "application/json",
                            "content-length": str(len(body)),
                        },
                        stream=httpx2.ByteStream(body),
                    )

                sent, response = await self.dispatch(
                    handler=handler,
                    content=json.dumps({
                        "model": MODEL, "input": "hello", "stream": stream_requested,
                        "reasoning": {"effort": "high"}, "max_output_tokens": 32,
                    }).encode(),
                )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(len(sent), 2)
                self.assertEqual(sent[0].headers["authorization"], "Bearer " + INCLUDED)
                self.assertEqual(sent[1].headers["authorization"], "Bearer " + PAID)
                self.assertEqual(json.loads(sent[1].content)["stream"], stream_requested)
                async with self.sessions() as db:
                    requests = list((await db.scalars(select(ProductInferenceRequest))).all())
                    standing = await read_standing_budget(db, self.budget)
                primary = next(row for row in requests if row.model == ALIAS)
                paid = next(row for row in requests if row.model == "metered")
                self.assertEqual(primary.status, "not_dispatched")
                self.assertEqual((paid.status, paid.cost_usd), ("completed", "0.001"))
                self.assertEqual(paid.reserved_usd, str(self.budget.reservation("metered")))
                self.assertEqual(standing.excluded_subscription_requests, 0)
                self.assertEqual(standing.coverage, "complete")
                self.assertEqual(standing.settled_usd, Decimal("0.001"))

    async def test_final_accounting_failure_preserves_hold_and_reports_only_error_type(self):
        body = b'{"error":{"code":"server_is_overloaded"}}'
        with (
            patch.object(self.service, "observe", side_effect=TimeoutError("private database detail")),
            self.assertLogs("taskonaut.inference_usage", "WARNING") as logs,
        ):
            sent, response = await self.dispatch(status=503, body=body)
        self.assertEqual(len(sent), 1)
        self.assertEqual((response.status_code, response.content), (503, body))
        request, usage, standing = await self.rows()
        self.assertEqual((request.status, usage.status), ("dispatching", "pending"))
        self.assertEqual(standing.unknown_dispatched_count, 1)
        self.assertTrue(standing.admission_blocked)
        self.assertIn(request.request_key, logs.output[0])
        self.assertIn("TimeoutError", logs.output[0])
        self.assertNotIn("private database detail", str(logs.output))

    async def test_unproven_or_conflicting_pre_dispatch_refusals_never_fall_back(self):
        metered = InferenceRoute(
            alias="metered", model="vendor/metered", transport="litellm", supported_efforts=("high",),
        )
        await self._fallback_fixture(self.route, metered)
        generic = json.dumps({
            "error": {"type": "internal_server_error", "code": "503"},
        }).encode()
        wrong_type = json.dumps({
            "error": {"type": "service_unavailable_error", "code": "503"},
        }).encode()
        canonical = json.dumps({
            "error": {
                "message": "No subscription has an approved remaining allowance.",
                "type": "internal_server_error", "code": "503",
            },
        }).encode()
        extra_evidence = json.loads(canonical)
        extra_evidence["error"]["usage"] = {"input_tokens": 1}
        extra_evidence = json.dumps(extra_evidence).encode()
        duplicate = (
            b'{"error":{"type":"internal_server_error","code":"503"},'
            b'"error":{"type":"internal_server_error","code":"503"}}'
        )
        cases = (
            (
                "generic 503", 503,
                {"content-type": "application/json", "content-length": str(len(generic))},
                generic,
            ),
            (
                "dispatched uncertainty", 503,
                {"content-type": "application/json", "content-length": str(len(canonical)),
                 "x-inference-dispatch": "sent", "x-litellm-model-id": MODEL},
                canonical,
            ),
            (
                "wrong model header", 503,
                {"content-type": "application/json", "content-length": str(len(canonical)),
                 "x-inference-dispatch": "not-sent", "x-litellm-model-id": ALIAS},
                canonical,
            ),
            (
                "billing conflict", 503,
                {"content-type": "application/json", "content-length": str(len(canonical)),
                 "x-inference-dispatch": "not-sent", "x-litellm-model-id": MODEL,
                 "x-inference-billing": "included-only"},
                canonical,
            ),
            (
                "zero cost alone", 503,
                {"content-type": "application/json", "content-length": str(len(generic)),
                 "x-litellm-response-cost": "0"},
                generic,
            ),
            (
                "positive cost conflict", 503,
                {"content-type": "application/json", "content-length": str(len(canonical)),
                 "x-inference-dispatch": "not-sent", "x-litellm-model-id": MODEL,
                 "x-litellm-response-cost": "0.001"},
                canonical,
            ),
            (
                "malformed zero cost", 503,
                {"content-type": "application/json", "content-length": str(len(canonical)),
                 "x-inference-dispatch": "not-sent", "x-litellm-model-id": MODEL,
                 "x-litellm-response-cost": "0.0.0"},
                canonical,
            ),
            (
                "signed zero cost", 503,
                {"content-type": "application/json", "content-length": str(len(canonical)),
                 "x-inference-dispatch": "not-sent", "x-litellm-model-id": MODEL,
                 "x-litellm-response-cost": "-0"},
                canonical,
            ),
            (
                "duplicate zero cost", 503,
                httpx2.Headers([
                    ("content-type", "application/json"),
                    ("content-length", str(len(canonical))),
                    ("x-inference-dispatch", "not-sent"),
                    ("x-litellm-model-id", MODEL),
                    ("x-litellm-response-cost", "0"),
                    ("x-litellm-response-cost", "0"),
                ]),
                canonical,
            ),
            (
                "conflicting duplicate cost", 503,
                httpx2.Headers([
                    ("content-type", "application/json"),
                    ("content-length", str(len(canonical))),
                    ("x-inference-dispatch", "not-sent"),
                    ("x-litellm-model-id", MODEL),
                    ("x-litellm-response-cost", "0"),
                    ("x-litellm-response-cost", "0.001"),
                ]),
                canonical,
            ),
            (
                "zero cost with billing conflict", 503,
                {"content-type": "application/json", "content-length": str(len(canonical)),
                 "x-inference-dispatch": "not-sent", "x-litellm-model-id": MODEL,
                 "x-inference-billing": "included-only", "x-litellm-response-cost": "0"},
                canonical,
            ),
            (
                "wrong error type", 503,
                {"content-type": "application/json", "content-length": str(len(wrong_type)),
                 "x-inference-dispatch": "not-sent", "x-litellm-model-id": MODEL},
                wrong_type,
            ),
            (
                "noncanonical duplicate key", 503,
                {"content-type": "application/json", "content-length": str(len(duplicate)),
                 "x-inference-dispatch": "not-sent", "x-litellm-model-id": MODEL},
                duplicate,
            ),
            (
                "extra error evidence", 503,
                {"content-type": "application/json",
                 "content-length": str(len(extra_evidence)), "x-inference-dispatch": "not-sent",
                 "x-litellm-model-id": MODEL},
                extra_evidence,
            ),
            (
                "old generic paid rejection", 503,
                {"content-type": "application/json",
                 "content-length": str(len(b'{"error":{"type":"service_unavailable_error","code":"server_is_overloaded"}}')),
                 "x-inference-dispatch": "not-sent", "x-litellm-model-id": MODEL},
                b'{"error":{"type":"service_unavailable_error","code":"server_is_overloaded"}}',
            ),
            (
                "old paid 402", 402,
                {"content-type": "application/json",
                 "content-length": str(len(b'{"error":{"type":"payment_required","code":"402"}}'))},
                b'{"error":{"type":"payment_required","code":"402"}}',
            ),
        )
        for label, status, headers, body in cases:
            with self.subTest(case=label):
                await self.reset_ledger()

                async def handler(_request, _index, status=status, headers=headers, body=body):
                    return httpx2.Response(status, headers=headers, stream=httpx2.ByteStream(body))

                sent, response = await self.dispatch(
                    handler=handler,
                    content=json.dumps({
                        "model": MODEL, "input": "hello", "reasoning": {"effort": "high"},
                    }).encode(),
                )
                self.assertEqual(len(sent), 1)
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.content, body)
                self.assertEqual(sent[0].headers["authorization"], "Bearer " + INCLUDED)
                async with self.sessions() as db:
                    request = (await db.scalars(select(ProductInferenceRequest))).one()
                    standing = await read_standing_budget(db, self.budget)
                self.assertEqual(request.status, "failed")
                self.assertIsNone(request.cost_usd)
                self.assertIsNone(request.cost_source)
                self.assertEqual(standing.excluded_subscription_requests, 0)
                self.assertEqual(standing.unknown_dispatched_count, 1)
                self.assertEqual(standing.coverage, "incomplete")

    async def test_fallback_requires_explicit_supported_effort_both_directions(self):
        metered = InferenceRoute(
            alias="metered", model="vendor/metered", transport="litellm", supported_efforts=("high",),
        )
        canonical = json.dumps({
            "error": {
                "message": "No subscription available.", "type": "internal_server_error", "code": "503",
            },
        }).encode()
        for label, effort, expected_effort in (
            ("missing included fallback effort", None, None),
            ("unsupported included fallback effort", "low", None),
        ):
            with self.subTest(case=label):
                await self.reset_ledger()
                await self._fallback_fixture(self.route, metered, fallback_effort=effort)
                async def handler(_request, index, canonical=canonical):
                    if index == 1:
                        return httpx2.Response(
                            503, headers={
                                "content-type": "application/json",
                                "content-length": str(len(canonical)),
                                "x-inference-dispatch": "not-sent",
                                "x-litellm-model-id": MODEL,
                            }, stream=httpx2.ByteStream(canonical),
                        )
                    return httpx2.Response(200, headers={"content-type": "application/json"},
                                           stream=httpx2.ByteStream(response_body()))
                sent, response = await self.dispatch(
                    handler=handler,
                    content=json.dumps({
                        "model": MODEL, "input": "hello", "reasoning": {"effort": "high"},
                    }).encode(),
                )
                self.assertEqual(len(sent), 1)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.content, canonical)
                async with self.sessions() as db:
                    request = (await db.scalars(select(ProductInferenceRequest))).one()
                    usage = (await db.scalars(select(InferenceUsage))).one()
                    standing = await read_standing_budget(db, self.budget)
                self.assertEqual(request.status, "not_dispatched")
                self.assertEqual(usage.coverage_error, "not_dispatched")
                self.assertEqual((standing.coverage, standing.unknown_dispatched_count),
                                 ("complete", 0))
        # Paid primary -> included fallback also requires explicit supported effort.
        included_primary = InferenceRoute(
            alias=ALIAS, model=MODEL, transport="litellm", included_only=True,
            supported_efforts=("low", "high"),
            native_window={"model": MODEL, "input_tokens": 200000, "output_tokens": 16000},
        )
        rejected = b'{"error":{"type":"payment_required","code":"402"}}'
        for label, effort in (
            ("missing paid-to-included fallback effort", None),
            ("unsupported paid-to-included fallback effort", "max"),
        ):
            with self.subTest(case=label):
                await self.reset_ledger()
                await self._fallback_fixture(metered, included_primary, fallback_effort=effort)

                async def paid_handler(_request, index):
                    if index == 1:
                        return httpx2.Response(
                            402, headers={"content-type": "application/json",
                                          "content-length": str(len(rejected))},
                            stream=httpx2.ByteStream(rejected),
                        )
                    return httpx2.Response(200, headers={"content-type": "application/json"},
                                           stream=httpx2.ByteStream(response_body()))
                sent, response = await self.dispatch(
                    handler=paid_handler,
                    content=json.dumps({
                        "model": metered.model, "input": "hello", "reasoning": {"effort": "high"},
                        "max_output_tokens": 32, "num_retries": 0, "disable_fallbacks": True,
                    }).encode(),
                )
                self.assertEqual(len(sent), 1)
                self.assertEqual(response.status_code, 402)

    async def test_paid_primary_falls_back_to_included_with_closed_provider_contract(self):
        metered = InferenceRoute(
            alias="metered", model="vendor/metered-model", transport="litellm",
            supported_efforts=("high",),
        )
        await self._fallback_fixture(metered, self.route, fallback_effort="high")
        rejected = b'{"error":{"type":"payment_required","code":"402"}}'
        proof_body = response_body()

        async def handler(request, index):
            if index == 1:
                return httpx2.Response(
                    402,
                    headers={"content-type": "application/json",
                             "content-length": str(len(rejected))},
                    stream=httpx2.ByteStream(rejected),
                )
            return httpx2.Response(
                200,
                headers={
                    "content-type": "application/json",
                    "content-length": str(len(proof_body)),
                    "x-inference-billing": "included-only",
                    "x-litellm-model-id": MODEL,
                    "x-litellm-response-cost": "0",
                },
                stream=httpx2.ByteStream(proof_body),
            )

        sent, response = await self.dispatch(
            handler=handler,
            request_headers={"x-inference-dispatch": "not-sent"},
            content=json.dumps({
                "model": metered.model, "input": "hello", "reasoning": {"effort": "high"},
                "max_output_tokens": 32, "num_retries": 0, "disable_fallbacks": True,
                "metadata": {"taskonaut_turn_id": "turn", "custom": "keep"},
            }).encode(),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(sent), 2)
        self.assertEqual(sent[0].headers["authorization"], "Bearer " + PAID)
        self.assertEqual(sent[1].headers["authorization"], "Bearer " + INCLUDED)
        self.assertNotIn("x-litellm-session-id", sent[0].headers)
        self.assertIn("x-litellm-session-id", sent[1].headers)
        fallback_body = json.loads(sent[1].content)
        self.assertEqual(fallback_body["model"], MODEL)
        self.assertEqual(fallback_body["reasoning"], {"effort": "high"})
        self.assertTrue(set(fallback_body) <= INCLUDED_RESPONSES_FIELDS)
        self.assertEqual(fallback_body["metadata"], {"custom": "keep"})
        for header in (
            "x-inference-dispatch", "x-inference-billing", "x-litellm-model-id",
            "x-litellm-response-cost",
        ):
            self.assertNotIn(header, sent[1].headers)
        async with self.sessions() as db:
            requests = list((await db.scalars(select(ProductInferenceRequest))).all())
            standing = await read_standing_budget(db, self.budget)
        primary = next(row for row in requests if row.model == "metered")
        fallback = next(row for row in requests if row.model == ALIAS)
        self.assertEqual((primary.status, primary.reserved_usd),
                         ("failed", str(self.budget.reservation("metered"))))
        self.assertEqual(
            (fallback.status, fallback.cost_usd, fallback.cost_source),
            ("completed", "0", INCLUDED_COST_SOURCE),
        )
        self.assertEqual(standing.excluded_subscription_requests, 1)
        self.assertEqual(standing.coverage, "complete")
        self.assertEqual(standing.settled_usd, Decimal(0))
        self.assertEqual(standing.open_reservations_usd,
                         self.budget.reservation("metered"))

    async def test_worker_envelope_uses_the_scoped_broker_included_credential(self):
        from fastapi import FastAPI

        from taskonaut.contracts import RunScope
        from taskonaut.product_identity import ProductGrant
        from taskonaut.product_inference_routes import product_inference_routes
        from taskonaut.product_inference_transport import BrokerUpstream

        sent = []

        async def gateway(request):
            sent.append(request)
            payload = json.loads(response_body())
            payload["usage"]["cost"] = "0"
            return httpx2.Response(
                200,
                headers={
                    "content-type": "application/json", "x-inference-billing": "included-only",
                    "x-litellm-model-id": MODEL, "x-litellm-call-id": "broker-call",
                    "x-litellm-response-cost": "0",
                },
                stream=httpx2.ByteStream(json.dumps(payload).encode()),
            )

        self.service.upstream = BrokerUpstream(2, transport=httpx2.MockTransport(gateway))
        self.service.started = True
        self.database.authorize_scope = AsyncMock()
        worker_settings = SimpleNamespace(
            taskonaut_separate_broker=True, taskonaut_runtime_role="worker",
            litellm_api_base=BASE, litellm_api_key="",
            litellm_included_api_key="", max_concurrent_model_requests=2,
            max_agent_iterations=0, model_timeout_seconds=5,
            cloudflare_access_client_id="", public_url="https://broker.example.test",
            session_secret="broker-test-secret",
        )
        worker_database = SimpleNamespace(
            settings=SimpleNamespace(
                inference_acceptance=None, inference_budget=self.budget, product_mode="existing",
                models=[ALIAS], model_routes=(self.route,),
                route_for=lambda alias: self.route, gateway_url=BASE,
                gateway_key=SecretStr(""), gateway_included_key=SecretStr(""),
                model_timeout_seconds=5,
            ),
        )
        worker = ProductInferenceService(worker_database, worker_settings, None)
        worker.started = True
        payload = {
            "model": MODEL, "input": "hello", "reasoning": {"effort": "high"},
        }
        content = json.dumps(payload).encode()
        worker_request = httpx2.Request(
            "POST", BASE + "/responses", content=content,
            headers={"Authorization": "Bearer worker-fixture", "x-inference-billing": "included-only",
                     "x-litellm-model-id": MODEL, "x-inference-dispatch": "not-sent"},
        )
        worker_request.extensions["taskonaut_route"] = self.route
        scope = RunScope(
            "session", "turn", "actor", ALIAS, grants=[],
            product_grant=ProductGrant("actor", "v1"), acceptance_review_id="review",
        )
        worker_activity = InferenceActivity(
            worker_database, scope, "worker-activity", logical_identity="worker-logical",
        )
        with INFERENCE_ACTIVITY.set(worker_activity):
            brokered = worker.proxy_request(worker_request, worker_activity.capture(worker_request))
        app = FastAPI()
        app.include_router(product_inference_routes(self.service))
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=app), base_url="https://broker.example.test",
        ) as client:
            reply = await client.request(
                brokered.method, brokered.url.path, content=brokered.content,
                headers=dict(brokered.headers),
            )
        self.assertEqual(reply.status_code, 200, reply.text)
        for header in (
            "x-inference-billing", "x-litellm-model-id", "x-inference-dispatch",
            "x-litellm-response-cost",
        ):
            self.assertNotIn(header, reply.headers)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].headers["authorization"], "Bearer " + INCLUDED)
        self.assertNotIn("x-inference-billing", sent[0].headers)
        self.assertNotIn("x-litellm-model-id", sent[0].headers)
        self.assertNotIn("x-inference-dispatch", sent[0].headers)
        request, usage, standing = await self.rows()
        self.assertEqual(request.model, ALIAS)
        self.assertEqual(request.gateway_scope, INCLUDED_SCOPE)
        self.assertEqual(usage.provider, INCLUDED_PROVIDER)
        self.assertEqual(usage.cost_usd, "0")
        self.assertEqual(usage.cost_source, INCLUDED_COST_SOURCE)
        self.assertEqual(standing.excluded_subscription_requests, 1)
        self.assertEqual(standing.coverage, "complete")

    async def test_stream_completion_is_persisted_before_downstream_closes(self):
        complete = b"data: " + json.dumps({
            "type": "response.completed", "response": json.loads(response_body()),
        }).encode() + b"\n\n"
        release, reading = asyncio.Event(), asyncio.Event()

        class Provider(httpx2.AsyncByteStream):
            async def __aiter__(self):
                yield b": keepalive\n\n"
                yield complete
                reading.set()
                await release.wait()
                yield b"data: [DONE]\n\n"

        async def gateway(_request):
            return httpx2.Response(200, headers={
                "content-type": "text/event-stream", "x-inference-billing": "included-only",
                "x-litellm-model-id": MODEL,
            }, stream=Provider())

        content = json.dumps({"model": MODEL, "input": "hello", "stream": True,
                              "reasoning": {"effort": "high"}}).encode()
        async with httpx2.AsyncClient() as client:
            request = self.service.upstream_request(client, "responses", content, self.scope)
        activity = InferenceActivity(self.database, self.scope, "included-attempt",
                                     logical_identity="included-logical")
        transport = InferenceUsageTransport(httpx2.MockTransport(gateway), require_admission=True,
                                            settings=self.database.settings)
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            response = await transport.handle_async_request(request)
            iterator = response.aiter_raw()
            self.assertEqual(await anext(iterator), b": keepalive\n\n")
            pending = asyncio.create_task(anext(iterator))
            await asyncio.wait_for(reading.wait(), 1)
            self.assertFalse(pending.done())
            release.set()
            self.assertEqual(await pending, complete + b"data: [DONE]\n\n")
            await response.aclose()
            request_row, usage, _ = await self.rows()
            self.assertEqual(request_row.cost_source, INCLUDED_COST_SOURCE)
            self.assertEqual(usage.cost_source, INCLUDED_COST_SOURCE)
        finally:
            INFERENCE_ACTIVITY.reset(token)
            await transport.aclose()

    async def broker_disconnect_scenario(self, case):
        from starlette.requests import Request

        from taskonaut.product_inference_routes import product_inference_routes
        from taskonaut.product_inference_transport import BrokerUpstream

        complete = b"data: " + json.dumps({
            "type": "response.completed", "response": json.loads(response_body()),
        }).encode() + b"\n\n"
        failed = b'data: {"type":"response.failed","response":{"status":"failed"}}\n\n'
        reading, release = asyncio.Event(), asyncio.Event()
        sent = []

        class Provider(httpx2.AsyncByteStream):
            async def __aiter__(self):
                yield b": keepalive\n\n"
                if case != "no_terminal":
                    yield complete
                reading.set()
                await release.wait()
                if case == "success":
                    yield b"data: [DONE]\n\n"
                elif case == "conflict":
                    yield failed
                elif case == "duplicate":
                    yield complete
                elif case == "overflow":
                    yield b":" + b"x" * (256 * 1024 + 1)
                else:
                    await asyncio.Event().wait()

        async def gateway(request):
            sent.append(request)
            return httpx2.Response(200, headers={
                "content-type": "text/event-stream", "x-inference-billing": "included-only",
                "x-litellm-model-id": MODEL,
            }, stream=Provider())

        self.service.upstream = BrokerUpstream(2, transport=httpx2.MockTransport(gateway))
        self.database.authorize_scope = AsyncMock()
        # Admission and the retained tail are separate budgets. The admission
        # deadline (and the upstream client timeout sampled from it) covers
        # real database and scheduler work before the first provider byte, so
        # it must not expire because of a slow __aexit__.
        self.database.settings.model_timeout_seconds = 30
        content = json.dumps({"model": MODEL, "input": "hello", "stream": True,
                              "reasoning": {"effort": "high"}}).encode()
        async def receive():
            return {"type": "http.request", "body": content, "more_body": False}

        request = Request({"type": "http", "method": "POST", "path": "/broker/native/v1/responses",
                           "headers": [], "query_string": b""}, receive)
        endpoint = product_inference_routes(self.service).routes[0].endpoint
        with patch("taskonaut.product_inference_routes._verify", return_value=(
            self.scope, "activity", "logical", 1, False, None, self.budget.digest,
        )):
            response = await endpoint(request, "responses")
        self.assertEqual(response.status_code, 200, response.body if hasattr(response, "body") else None)
        # The stream deadline is sampled when the body starts being forwarded.
        # It bounds the live forward and the retained tail on its own, so the
        # tail keeps a real bound independent of admission.
        self.database.settings.model_timeout_seconds = 5
        iterator = aiter(response.body_iterator)
        self.assertEqual(await anext(iterator), b": keepalive\n\n")
        pending = asyncio.create_task(anext(iterator))
        # The live forward keeps a liveness bound strictly inside the 5 s
        # stream deadline, so a stalled read fails as itself instead of
        # cancelling this test task at the deadline.
        await asyncio.wait_for(reading.wait(), 3)
        self.assertFalse(pending.done())
        pending.cancel()
        release.set()
        # The retained tail keeps its own 5 s bound; this liveness bound must
        # outlast it for the timeout case while the stream is still open.
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(pending, 10)
        request_row, usage, _ = await self.rows()
        self.assertEqual(len(sent), 1)
        expected = INCLUDED_COST_SOURCE if case == "success" else None
        self.assertEqual((request_row.cost_source, usage.cost_source), (expected, expected))

    async def test_broker_disconnect_tail_is_bounded_and_fail_closed(self):
        for case in ("success", "conflict", "duplicate", "overflow", "timeout", "no_terminal"):
            with self.subTest(case=case):
                await self.reset_ledger()
                await self.broker_disconnect_scenario(case)

    async def test_broker_closes_upstream_if_asgi_start_fails(self):
        from starlette.requests import ClientDisconnect, Request

        from taskonaut.product_inference_routes import product_inference_routes

        closed = asyncio.Event()

        class Provider(httpx2.AsyncByteStream):
            async def __aiter__(self):
                yield b"unused"

            async def aclose(self):
                closed.set()

        upstream = httpx2.Response(200, stream=Provider())
        client = SimpleNamespace(send=AsyncMock(return_value=upstream), aclose=AsyncMock())
        service = SimpleNamespace(
            remote=False, database=self.database, upstream_client=lambda: client,
            upstream_request=lambda *_args: httpx2.Request("POST", BASE + "/responses"),
        )
        self.database.authorize_scope = AsyncMock()

        async def receive():
            return {"type": "http.request", "body": b"{}", "more_body": False}

        request = Request({"type": "http", "method": "POST", "path": "/", "headers": [],
                           "query_string": b""}, receive)
        endpoint = product_inference_routes(service).routes[0].endpoint
        with patch("taskonaut.product_inference_routes._verify", return_value=(
            self.scope, "activity", "logical", 1, False, None, None,
        )):
            response = await endpoint(request, "responses")

        async def send(_message):
            raise OSError("downstream closed")

        with self.assertRaises(ClientDisconnect):
            await response({"type": "http", "asgi": {"spec_version": "2.4"}}, receive, send)
        self.assertTrue(closed.is_set())
        client.aclose.assert_awaited_once()

    async def test_broker_validation_requires_included_credential_window_and_efforts(self):
        async with httpx2.AsyncClient() as client:
            valid = self.service.upstream_request(
                client, "responses",
                json.dumps({
                    "model": MODEL, "input": "hello", "reasoning": {"effort": "high"},
                }).encode(),
                self.scope,
            )
        activity = InferenceActivity(self.database, self.scope, "validate", logical_identity="validate")
        self.assertEqual(self.service.validate_request(valid, activity.capture(valid)),
                         (INCLUDED_SCOPE, KEY_HASH))
        paid = httpx2.Request(
            valid.method, valid.url, headers={**valid.headers, "authorization": "Bearer " + PAID},
            content=valid.content, extensions=valid.extensions,
        )
        activity = InferenceActivity(self.database, self.scope, "paid", logical_identity="paid")
        with self.assertRaisesRegex(InferenceAdmissionError, "credential scope"):
            self.service.validate_request(paid, activity.capture(paid))
        for label, changes in (
            ("over window", {"max_output_tokens": 16001}),
            ("unsupported effort", {"reasoning": {"effort": "max"}}),
            ("missing reasoning", {"reasoning": None}),
            ("missing effort", {"reasoning": {}}),
            ("retry field", {"num_retries": 0}),
            ("fallback field", {"disable_fallbacks": True}),
            ("service tier", {"service_tier": "flex"}),
            ("previous response", {"previous_response_id": "resp-1"}),
            ("gateway internal metadata", {"litellm_metadata": {}}),
            ("taskonaut metadata", {"metadata": {"taskonaut_turn_id": "turn"}}),
            ("encrypted reasoning input", {"input": [{
                "type": "reasoning", "encrypted_content": "sealed",
            }]}),
            ("missing input", {"input": None}),
        ):
            with self.subTest(case=label):
                body = {
                    "model": MODEL, "input": "hello", "reasoning": {"effort": "high"}, **changes,
                }
                async with httpx2.AsyncClient() as client:
                    request = self.service.upstream_request(
                        client, "responses", json.dumps(body).encode(), self.scope,
                    )
                activity = InferenceActivity(self.database, self.scope, label, logical_identity=f"l-{label}")
                with self.assertRaises(InferenceAdmissionError):
                    self.service.validate_request(request, activity.capture(request))
        for path in ("responses/compact", "chat/completions", "decisions"):
            with self.subTest(path=path):
                async with httpx2.AsyncClient() as client:
                    request = self.service.upstream_request(
                        client, path,
                        json.dumps({
                            "model": MODEL, "input": "hello", "reasoning": {"effort": "high"},
                        }).encode(),
                        self.scope,
                    )
                activity = InferenceActivity(self.database, self.scope, path, logical_identity=f"path-{path}")
                with self.assertRaises(InferenceAdmissionError):
                    self.service.validate_request(request, activity.capture(request))

    async def test_included_verification_uses_only_the_included_credential_catalog(self):
        self.service.verify_gateway_model = ProductInferenceService.verify_gateway_model.__get__(
            self.service, ProductInferenceService,
        )
        with patch("taskonaut.gateway_catalog.fetch_gateway_models",
                   new=AsyncMock(return_value=(MODEL,))) as fetch:
            await self.service.verify_gateway_model(self.scope)
        self.assertEqual(fetch.await_args.args, (BASE, SecretStr(INCLUDED)))
        with patch("taskonaut.gateway_catalog.fetch_gateway_models",
                   new=AsyncMock(return_value=("other",))), self.assertRaisesRegex(
            InferenceAdmissionError, "no longer available",
        ):
            await self.service.verify_gateway_model(self.scope)


class IncludedSdkWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_sdk_wire_uses_included_credential_model_and_response_proof(self):
        route = included_route()
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(
                _env_file=None, data_dir=Path(directory), product_mode="standalone",
                default_model=ALIAS, model_routes=[route],
                gateway_url=BASE, gateway_key=SecretStr(PAID),
                gateway_included_key=SecretStr(INCLUDED), model_timeout_seconds=10,
            )
        settings.provision_models((), included_ids=(MODEL,))
        requests = []

        async def gateway(_transport, request):
            requests.append(request)
            payload = {
                "id": "resp-sdk", "object": "response", "model": MODEL, "created_at": 1,
                "status": "completed", "output": [{
                    "type": "message", "id": "msg_sdk", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": "Done.", "annotations": []}],
                }],
                "usage": {"input_tokens": 2, "output_tokens": 2, "total_tokens": 4, "cost": "0"},
            }
            return httpx2.Response(
                200,
                headers={
                    "content-type": "application/json", "x-inference-billing": "included-only",
                    "x-litellm-model-id": MODEL, "x-litellm-call-id": "sdk-call",
                },
                stream=httpx2.ByteStream(json.dumps(payload).encode()),
            )

        class Sessions:
            async def __aenter__(self):
                return SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(enabled=True, role="member")))

            async def __aexit__(self, *args):
                return False

        database = SimpleNamespace(
            settings=settings, sessions=Sessions,
            tracer=SimpleNamespace(start_span=lambda *_args, **_kwargs: INVALID_SPAN),
        )
        scope = SimpleNamespace(
            turn_id="turn", root_run_id="turn", session_id="session", actor_id="actor", model=ALIAS,
            surface="task", graph=None, grants=[], acceptance_review_id=None, authority_id=None,
            product_grant=None,
        )
        activity = InferenceActivity(database, scope, "sdk-wire", logical_identity="sdk-wire")
        with INFERENCE_ACTIVITY.set(activity):
            with (
                patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", gateway),
                patch("taskonaut.inference_usage.UsageCapture.persist", new=AsyncMock()),
            ):
                model = inference_models(settings)[ALIAS]
                response = await model.request(
                    [ModelRequest.user_text_prompt("Synthetic")],
                    {"openai_reasoning_effort": ReasoningEffort.HIGH.value},
                    ModelRequestParameters(),
                )
        self.assertEqual(response.text, "Done.")
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0].headers["authorization"], "Bearer " + INCLUDED)
        body = json.loads(requests[0].content)
        self.assertEqual(body["model"], MODEL)
        self.assertTrue(set(body) <= INCLUDED_RESPONSES_FIELDS)
        self.assertNotIn("num_retries", body)
        self.assertNotIn("disable_fallbacks", body)
        self.assertNotIn("taskonaut", requests[0].content.decode())
        values = activity.latest.values
        self.assertEqual(values["provider"], INCLUDED_PROVIDER)
        self.assertEqual(values["provider_scope"], INCLUDED_SCOPE)
        self.assertEqual((values["status"], values["cost_usd"], values["cost_status"], values["cost_source"]),
                         ("completed", "0", "actual", INCLUDED_COST_SOURCE))

    async def test_sdk_wire_does_not_prove_included_without_completed_routes_evidence(self):
        route = included_route()
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(
                _env_file=None, data_dir=Path(directory), product_mode="standalone",
                default_model=ALIAS, model_routes=[route],
                gateway_url=BASE, gateway_key=SecretStr(PAID),
                gateway_included_key=SecretStr(INCLUDED), model_timeout_seconds=10,
            )
        settings.provision_models((), included_ids=(MODEL,))
        requests = []

        async def gateway(_transport, request):
            requests.append(request)
            payload = {
                "id": "resp-sdk", "object": "response", "model": MODEL, "created_at": 1,
                "status": "completed", "output": [{
                    "type": "message", "id": "msg_sdk", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": "Done.", "annotations": []}],
                }],
                "usage": {"input_tokens": 2, "output_tokens": 2, "total_tokens": 4},
            }
            return httpx2.Response(
                200,
                headers={"content-type": "application/json", "x-litellm-model-id": MODEL},
                stream=httpx2.ByteStream(json.dumps(payload).encode()),
            )

        class Sessions:
            async def __aenter__(self):
                return SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(enabled=True, role="member")))

            async def __aexit__(self, *args):
                return False

        database = SimpleNamespace(
            settings=settings, sessions=Sessions,
            tracer=SimpleNamespace(start_span=lambda *_args, **_kwargs: INVALID_SPAN),
        )
        scope = SimpleNamespace(
            turn_id="turn", root_run_id="turn", session_id="session", actor_id="actor", model=ALIAS,
            surface="task", graph=None, grants=[], acceptance_review_id=None, authority_id=None,
            product_grant=None,
        )
        activity = InferenceActivity(database, scope, "sdk-unproved", logical_identity="sdk-unproved")
        with INFERENCE_ACTIVITY.set(activity):
            with (
                patch.object(httpx2.AsyncHTTPTransport, "handle_async_request", gateway),
                patch("taskonaut.inference_usage.UsageCapture.persist", new=AsyncMock()),
            ):
                model = inference_models(settings)[ALIAS]
                response = await model.request(
                    [ModelRequest.user_text_prompt("Synthetic")],
                    {"openai_reasoning_effort": ReasoningEffort.HIGH.value},
                    ModelRequestParameters(),
                )
        self.assertEqual(response.text, "Done.")
        self.assertEqual(len(requests), 1)
        values = activity.latest.values
        self.assertEqual(values["provider"], INCLUDED_PROVIDER)
        self.assertEqual((values["cost_usd"], values["cost_status"], values["cost_source"]),
                         (None, "missing", None))


class IncludedGraphOutputHoldTests(unittest.IsolatedAsyncioTestCase):
    """The included proof must settle its admitted graph output hold exactly once."""

    async def prepare_graph(self, *, fallback_model: str | None = None):
        directory = tempfile.TemporaryDirectory(prefix="included-graph-")
        self.addCleanup(directory.cleanup)
        self.route = included_route()
        routes = [self.route]
        if fallback_model is not None:
            routes.append(InferenceRoute(
                alias=fallback_model, model="vendor/metered-model", transport="litellm",
                supported_efforts=("high",),
            ))
        settings = Settings(
            _env_file=None, data_dir=Path(directory.name),
            database_url=f"sqlite+aiosqlite:///{directory.name}/ledger.sqlite",
            product_mode="standalone", database_schema="", default_model=ALIAS,
            model_routes=routes, gateway_url=BASE,
            gateway_key=SecretStr(PAID), gateway_included_key=SecretStr(INCLUDED),
            model_timeout_seconds=10,
        )
        settings.provision_models(
            ("vendor/metered-model",) if fallback_model is not None else (),
            included_ids=(MODEL,),
        )
        self.security = Security(Fernet.generate_key())
        self.database = Database(settings, self.security)
        self.addAsyncCleanup(self.database.engine.dispose)
        async with self.database.engine.begin() as connection:
            await connection.run_sync(ProductInferenceRequest.metadata.create_all)
        node = AgentNode(
            id="agent", label="Agent", outcomes=("done",), tools=(),
            connector_tools_default=True, connector_reads_only=True,
            selection=ModelSelection(model=ALIAS, effort="high"),
            fallback_model=fallback_model,
            fallback_effort="high" if fallback_model is not None else None,
        )
        definition = AgentGraphDefinition(
            id="graph", name="Graph", entry_node_id="agent", nodes=(node,),
            edges=(AgentEdge(
                id="end", source_node_id="agent", on_outcome="done", target_node_id=None,
            ),),
        )
        async with self.database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Actor", password="unused", role="admin"))
            await db.flush()
            db.add(Connection(
                id="grant", owner_id="actor", kind="gitlab", name="GitLab", credential="sealed",
                read_only=False,
                policy=json.dumps({
                    "require_approval": False, "excluded_tools": [],
                    "product": {
                        "provider": "gitlab", "personal_owner": False,
                        "access": "project", "project_id": "1",
                    },
                }),
            ))
            await db.flush()
            db.add(Session(
                id="session", owner_id="actor", model=ALIAS, visibility="private",
                surface="web", status="running",
            ))
            await db.flush()
            turn = Turn(
                id="turn", session_id="session", actor_id="actor", model=ALIAS, status="queued",
                request_key="request", request_fingerprint="request", prompt=self.security.seal(""),
                workflow_id="turn", connections='["grant"]',
            )
            db.add(turn)
            await db.flush()
            (await db.get(Session, "session")).active_turn = "turn"
            revision = AgentGraphRevision(
                graph_id="graph", revision=1, definition="{}", digest="a" * 64, author_id="actor",
            )
            db.add(AgentGraphDraft(
                id=definition.id, version=1, definition=definition.model_dump_json(),
                published_revision=1,
            ))
            await db.flush()
            await self.database.graphs.admit(db, turn, revision, definition)
            binding, _ = await self.database.graphs.binding(db, "turn")
            self.scope = RunScope(
                "session", "turn", "actor", ALIAS, visibility="private", graph=binding,
                grants=await self.database.resolve_grants(
                    db, "actor", ["grant"], shared_session=False, surface="web",
                ),
            )
            admission = await db.get(AgentGraphAdmission, "turn")
            report = await self.database.graphs.capability_report(db, "turn")
            operations = tuple(sorted(
                state.operation for state in report.capabilities
                if state.kind == "connector" and state.admissible
            ))
            policy = GraphAuthorityPolicy(
                models=tuple(item.model for item in node.model_selections()),
                tools=operations,
                capability_pins=self.database.graphs.capability_pins(operations),
                grants=("grant",), deadline=datetime.now(UTC) + timedelta(minutes=5),
                visits=32, transitions=32, model_steps=3, inference_requests=3,
                tool_calls=2, output_bytes=4096,
            )
            root = await self.database.graphs.admit_root_authority(db, admission, self.scope, policy)
            self.root = replace(self.scope, authority_id=root.id)
            turn.status = "running"

    @staticmethod
    def request_content():
        return json.dumps({
            "model": MODEL, "input": "hello", "reasoning": {"effort": "high"},
        }).encode()

    @staticmethod
    def output_fingerprint(content: bytes) -> str:
        return hashlib.sha256(hashlib.sha256(content).hexdigest().encode()).hexdigest()

    def graph_call(self, handler):
        sent = []
        settings = self.database.settings
        route = settings.route_for(ALIAS)

        async def gateway(request):
            sent.append(request)
            return await handler(request, len(sent))

        transport = InferenceUsageTransport(
            httpx2.MockTransport(gateway), route=route, settings=settings,
        )
        activity = InferenceActivity(
            self.database, self.root, "graph-attempt", logical_identity="included-graph",
        )
        request = httpx2.Request(
            "POST", BASE + "/responses", content=self.request_content(),
            headers={"content-type": "application/json"},
        )
        return sent, transport, activity, request

    async def output_reservations(self):
        async with self.database.sessions() as db:
            return list((await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.kind == "output",
            ))).all())

    @staticmethod
    def refusal():
        return json.dumps({
            "error": {
                "message": "No subscription has an approved remaining allowance.",
                "type": "internal_server_error", "code": "503",
            },
        }).encode()

    @staticmethod
    def refusal_headers(body: bytes, **overrides):
        return {
            "content-type": "application/json", "content-length": str(len(body)),
            "x-inference-dispatch": "not-sent", "x-litellm-model-id": MODEL,
            **overrides,
        }

    async def run_graph_call(self, handler):
        sent, transport, activity, request = self.graph_call(handler)
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            response = await transport.handle_async_request(request)
            await response.aread()
            await response.aclose()
        finally:
            INFERENCE_ACTIVITY.reset(token)
            await transport.aclose()
        return sent, response

    async def await_cancellation_phase(self, task, phase, *, timeout=5):
        waiting = asyncio.create_task(phase.wait())
        try:
            done, _ = await asyncio.wait(
                {task, waiting}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
        if task in done:
            task.result()
            self.fail("The request finished before the cancellation phase started.")
        if waiting not in done:
            self.fail(f"The request did not reach the cancellation phase within {timeout} seconds.")

    @staticmethod
    async def finish_request_task(task, *, release=None):
        if release is not None:
            release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def broker_disconnect_during_graph_authorization(self, *, deny):
        from starlette.requests import Request

        from taskonaut.product_inference_routes import product_inference_routes

        await self.prepare_graph()
        prefix = b": keepalive\n\n"
        complete = b"data: " + json.dumps({
            "type": "response.completed", "response": json.loads(response_body()),
        }).encode() + b"\n\n"
        tail = b"data: [DONE]\n\n"
        terminal_seen, authorizing, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        class Provider(httpx2.AsyncByteStream):
            async def __aiter__(self):
                yield prefix
                yield complete
                await release.wait()
                yield tail

        async def handler(_request, _index):
            return httpx2.Response(200, headers={
                "content-type": "text/event-stream", "x-inference-billing": "included-only",
                "x-litellm-model-id": MODEL,
            }, stream=Provider())

        sent, transport, _activity, upstream_request = self.graph_call(handler)
        upstream_request = httpx2.Request("POST", BASE + "/responses", json={
            "model": MODEL, "input": "hello", "stream": True, "reasoning": {"effort": "high"},
        })
        service = SimpleNamespace(
            remote=False, database=self.database,
            upstream_client=lambda: httpx2.AsyncClient(transport=transport),
            upstream_request=lambda *_args: upstream_request,
        )
        original_feed = UsageCapture.feed
        original_authorize = self.database.authorize_scope
        blocked = False

        def feed(capture, chunk):
            original_feed(capture, chunk)
            if capture.included_completed:
                terminal_seen.set()

        async def authorize(scope, **kwargs):
            nonlocal blocked
            if terminal_seen.is_set() and not blocked:
                blocked = True
                authorizing.set()
                await release.wait()
                if deny:
                    raise PermissionError("revoked")
            return await original_authorize(scope, **kwargs)

        async def receive():
            return {"type": "http.request", "body": upstream_request.content, "more_body": False}

        request = Request({"type": "http", "method": "POST", "path": "/broker/native/v1/responses",
                           "headers": [], "query_string": b""}, receive)
        endpoint = product_inference_routes(service).routes[0].endpoint
        with patch.object(UsageCapture, "feed", feed), \
                patch.object(self.database, "authorize_scope", side_effect=authorize), \
                patch.object(self.database.graphs, "settle_output", wraps=self.database.graphs.settle_output) as settle, \
                patch("taskonaut.product_inference_routes._verify", return_value=(
                    self.root, "activity", "logical", 1, False, None, None,
                )):
            response = await endpoint(request, "responses")
            self.assertEqual(response.status_code, 200)
            iterator = aiter(response.body_iterator)
            self.assertEqual(await anext(iterator), prefix)
            pending = asyncio.create_task(anext(iterator))
            await asyncio.wait_for(authorizing.wait(), 1)
            pending.cancel()
            release.set()
            expected = PermissionError if deny else asyncio.CancelledError
            with self.assertRaises(expected):
                await asyncio.wait_for(pending, 2)
            self.assertEqual(len(sent), 1)
            settle.assert_awaited_once()
            (reservation,) = await self.output_reservations()
            if not deny:
                wire = prefix + complete + tail
                self.assertEqual(reservation.settled_units, len(wire))
                self.assertEqual(reservation.result_digest, hashlib.sha256(wire).hexdigest())

    async def test_broker_disconnect_during_graph_authorization_settles_all_provider_bytes(self):
        await self.broker_disconnect_during_graph_authorization(deny=False)

    async def test_broker_disconnect_does_not_swallow_graph_authorization_denial(self):
        await self.broker_disconnect_during_graph_authorization(deny=True)

    async def test_asgi_disconnect_during_send_closes_and_settles_graph_stream(self):
        from starlette.requests import Request

        from taskonaut.product_inference_routes import product_inference_routes

        await self.prepare_graph()
        first, second = b": first\n\n", b": second\n\n"
        complete = b"data: " + json.dumps({
            "type": "response.completed", "response": json.loads(response_body()),
        }).encode() + b"\n\n"
        tail = b"data: [DONE]\n\n"
        allow_terminal, terminal_seen, send_blocked, disconnect = (
            asyncio.Event(), asyncio.Event(), asyncio.Event(), asyncio.Event()
        )
        closed = asyncio.Event()

        class Provider(httpx2.AsyncByteStream):
            async def __aiter__(self):
                yield first
                yield second
                await allow_terminal.wait()
                yield complete
                yield tail

            async def aclose(self):
                closed.set()

        async def handler(_request, _index):
            return httpx2.Response(200, headers={
                "content-type": "text/event-stream", "x-inference-billing": "included-only",
                "x-litellm-model-id": MODEL,
            }, stream=Provider())

        sent, transport, _activity, _request = self.graph_call(handler)
        upstream_request = httpx2.Request("POST", BASE + "/responses", json={
            "model": MODEL, "input": "hello", "stream": True, "reasoning": {"effort": "high"},
        })
        service = SimpleNamespace(
            remote=False, database=self.database,
            upstream_client=lambda: httpx2.AsyncClient(transport=transport),
            upstream_request=lambda *_args: upstream_request,
        )
        original_feed = UsageCapture.feed

        def feed(capture, chunk):
            original_feed(capture, chunk)
            if capture.included_completed:
                terminal_seen.set()

        async def request_body():
            return {"type": "http.request", "body": upstream_request.content, "more_body": False}

        request = Request({"type": "http", "method": "POST", "path": "/", "headers": [],
                           "query_string": b""}, request_body)
        endpoint = product_inference_routes(service).routes[0].endpoint
        forwarded = []

        async def send(message):
            if message["type"] == "http.response.body":
                forwarded.append(message["body"])
                if message["body"] == second:
                    send_blocked.set()
                    await asyncio.Event().wait()

        async def receive():
            await disconnect.wait()
            return {"type": "http.disconnect"}

        with patch.object(UsageCapture, "feed", feed), \
                patch.object(transport, "aclose", wraps=transport.aclose) as transport_close, \
                patch.object(self.database.graphs, "settle_output", wraps=self.database.graphs.settle_output) as settle, \
                patch("taskonaut.product_inference_routes._verify", return_value=(
                    self.root, "activity", "logical", 1, False, None, None,
                )):
            response = await endpoint(request, "responses")
            self.assertEqual(response.status_code, 200)
            running = asyncio.create_task(response({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send))
            await asyncio.wait_for(send_blocked.wait(), 2)
            allow_terminal.set()
            await asyncio.wait_for(terminal_seen.wait(), 2)
            disconnect.set()
            await asyncio.wait_for(running, 2)
            self.assertEqual(forwarded, [first, second])
            self.assertEqual(len(sent), 1)
            self.assertTrue(closed.is_set())
            transport_close.assert_awaited_once()
            settle.assert_awaited_once()
            (reservation,) = await self.output_reservations()
            wire = first + second + complete + tail
            self.assertEqual(reservation.settled_units, len(wire))
            self.assertEqual(reservation.result_digest, hashlib.sha256(wire).hexdigest())
            async with self.database.sessions() as db:
                usage = (await db.scalars(select(InferenceUsage))).one()
            self.assertEqual(usage.cost_source, INCLUDED_COST_SOURCE)

    async def test_proven_refusal_settles_primary_hold_without_fallback(self):
        await self.prepare_graph()
        refusal = self.refusal()

        async def handler(_request, _index):
            return httpx2.Response(
                503, headers=self.refusal_headers(refusal),
                stream=httpx2.ByteStream(refusal),
            )

        sent, response = await self.run_graph_call(handler)
        self.assertEqual(len(sent), 1)
        self.assertEqual((response.status_code, response.content), (503, refusal))
        reservations = await self.output_reservations()
        self.assertEqual(len(reservations), 1)
        (reservation,) = reservations
        self.assertEqual(reservation.fingerprint,
                         self.output_fingerprint(self.request_content()))
        self.assertEqual(reservation.reserved_units, 4096)
        self.assertEqual(reservation.settled_units, len(refusal))
        self.assertEqual(reservation.result_digest, hashlib.sha256(refusal).hexdigest())
        async with self.database.sessions() as db:
            usage = (await db.scalars(select(InferenceUsage))).one()
        self.assertEqual((usage.status, usage.cost_usd, usage.coverage_error),
                         ("failed", None, "not_dispatched"))

    async def test_proven_refusal_settles_primary_hold_before_fallback(self):
        await self.prepare_graph(fallback_model="metered")
        refusal = self.refusal()
        paid = json.loads(response_body())
        paid["model"] = "vendor/metered-model"
        paid_body = json.dumps(paid).encode()

        async def handler(_request, index):
            if index == 1:
                return httpx2.Response(
                    503, headers=self.refusal_headers(refusal),
                    stream=httpx2.ByteStream(refusal),
                )
            return httpx2.Response(
                200, headers={
                    "content-type": "application/json", "content-length": str(len(paid_body)),
                },
                stream=httpx2.ByteStream(paid_body),
            )

        sent, response = await self.run_graph_call(handler)
        self.assertEqual((response.status_code, len(sent)), (200, 2))
        reservations = {row.fingerprint: row for row in await self.output_reservations()}
        primary = reservations[self.output_fingerprint(self.request_content())]
        self.assertEqual(primary.settled_units, len(refusal))
        self.assertEqual(primary.result_digest, hashlib.sha256(refusal).hexdigest())
        fallback = reservations[self.output_fingerprint(sent[1].content)]
        self.assertEqual(fallback.settled_units, len(paid_body))
        self.assertEqual(fallback.result_digest, hashlib.sha256(paid_body).hexdigest())
        async with self.database.sessions() as db:
            models = (await db.scalars(select(AgentGraphReservation).where(
                AgentGraphReservation.kind == "model"))).all()
        # The confirmed pre-dispatch rejection and its fallback are one model step.
        self.assertEqual([row.identity for row in models],
                         [hashlib.sha256(b"inference:included-graph").hexdigest()])

    async def test_malformed_refusal_settles_actual_body_bytes(self):
        await self.prepare_graph()
        body = b'{"error":'
        proof_size = str(len(body))

        async def handler(_request, _index):
            return httpx2.Response(
                503, headers=self.refusal_headers(body, **{"content-length": proof_size}),
                stream=httpx2.ByteStream(body),
            )

        sent, response = await self.run_graph_call(handler)
        self.assertEqual(len(sent), 1)
        self.assertEqual((response.status_code, response.content), (503, body))
        reservations = await self.output_reservations()
        self.assertEqual(len(reservations), 1)
        (reservation,) = reservations
        self.assertEqual(reservation.settled_units, len(body))
        self.assertEqual(reservation.result_digest, hashlib.sha256(body).hexdigest())
        async with self.database.sessions() as db:
            usage = (await db.scalars(select(InferenceUsage))).one()
        self.assertEqual((usage.status, usage.cost_usd), ("failed", None))
        self.assertNotEqual(usage.coverage_error, "not_dispatched")

    async def test_interrupted_refusal_read_settles_partial_bytes(self):
        await self.prepare_graph()
        partial = b'{"error":'

        class Broken(httpx2.AsyncByteStream):
            async def __aiter__(self):
                yield partial
                raise httpx2.ReadError("The model rejection stream was interrupted.")

            async def aclose(self):
                return None

        async def handler(_request, _index):
            return httpx2.Response(
                503, headers=self.refusal_headers(partial, **{"content-length": "100"}),
                stream=Broken(),
            )

        sent, transport, activity, request = self.graph_call(handler)
        token = INFERENCE_ACTIVITY.set(activity)
        try:
            with self.assertRaises(httpx2.ReadError):
                await transport.handle_async_request(request)
        finally:
            INFERENCE_ACTIVITY.reset(token)
            await transport.aclose()
        self.assertEqual(len(sent), 1)
        reservations = await self.output_reservations()
        self.assertEqual(len(reservations), 1)
        (reservation,) = reservations
        self.assertEqual(reservation.settled_units, len(partial))
        self.assertEqual(reservation.result_digest, hashlib.sha256(partial).hexdigest())
        async with self.database.sessions() as db:
            usage = (await db.scalars(select(InferenceUsage))).one()
        self.assertEqual((usage.status, usage.cost_usd), ("failed", None))

    async def test_cancelled_settlement_still_commits_and_propagates(self):
        await self.prepare_graph()
        refusal = self.refusal()
        settle_started = asyncio.Event()
        release_settle = asyncio.Event()
        original = self.database.graphs.settle_output

        async def slow_settle(*args, **kwargs):
            settle_started.set()
            await release_settle.wait()
            return await original(*args, **kwargs)

        self.database.graphs.settle_output = slow_settle

        async def handler(_request, _index):
            return httpx2.Response(
                503, headers=self.refusal_headers(refusal),
                stream=httpx2.ByteStream(refusal),
            )

        sent, transport, activity, request = self.graph_call(handler)
        token = INFERENCE_ACTIVITY.set(activity)
        task = asyncio.create_task(transport.handle_async_request(request))
        try:
            await self.await_cancellation_phase(task, settle_started)
            task.cancel()
            release_settle.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            await self.finish_request_task(task, release=release_settle)
            INFERENCE_ACTIVITY.reset(token)
            await transport.aclose()
        self.assertEqual(len(sent), 1)
        reservations = await self.output_reservations()
        self.assertEqual(len(reservations), 1)
        (reservation,) = reservations
        self.assertEqual(reservation.settled_units, len(refusal))
        self.assertEqual(reservation.result_digest, hashlib.sha256(refusal).hexdigest())
        async with self.database.sessions() as db:
            usage = (await db.scalars(select(InferenceUsage))).one()
        self.assertEqual((usage.status, usage.cost_usd, usage.coverage_error),
                         ("failed", None, "not_dispatched"))

    async def test_cancelled_refusal_read_settles_partial_bytes_and_propagates(self):
        await self.prepare_graph()
        partial = b'{"error":'
        read_started = asyncio.Event()

        class Blocking(httpx2.AsyncByteStream):
            async def __aiter__(self):
                yield partial
                read_started.set()
                await asyncio.Event().wait()

            async def aclose(self):
                return None

        async def handler(_request, _index):
            return httpx2.Response(
                503, headers=self.refusal_headers(partial, **{"content-length": "100"}),
                stream=Blocking(),
            )

        sent, transport, activity, request = self.graph_call(handler)
        token = INFERENCE_ACTIVITY.set(activity)
        task = asyncio.create_task(transport.handle_async_request(request))
        try:
            await self.await_cancellation_phase(task, read_started)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        finally:
            await self.finish_request_task(task)
            INFERENCE_ACTIVITY.reset(token)
            await transport.aclose()
        self.assertEqual(len(sent), 1)
        reservations = await self.output_reservations()
        self.assertEqual(len(reservations), 1)
        (reservation,) = reservations
        self.assertEqual(reservation.settled_units, len(partial))
        self.assertEqual(reservation.result_digest, hashlib.sha256(partial).hexdigest())
        async with self.database.sessions() as db:
            usage = (await db.scalars(select(InferenceUsage))).one()
        self.assertEqual((usage.status, usage.cost_usd), ("failed", None))


class IncludedCatalogBindingTests(unittest.IsolatedAsyncioTestCase):
    async def test_runtime_fetches_each_credential_catalog_and_binds_routes_strictly(self):
        from taskonaut.runtime import Runtime

        metered = InferenceRoute(alias="primary", model="metered-model", transport="litellm")
        route = included_route()
        with tempfile.TemporaryDirectory() as directory:
            settings = Settings(
                _env_file=None, data_dir=Path(directory), product_mode="standalone",
                default_model="primary", model_routes=[metered, route],
                gateway_url=BASE, gateway_key=SecretStr(PAID),
                gateway_included_key=SecretStr(INCLUDED),
            )
        runtime = Runtime.__new__(Runtime)
        runtime.settings = settings
        runtime.product_config = None
        runtime.product_inference = None
        calls = []

        async def fetch(base, key):
            calls.append((base, key.get_secret_value()))
            if key.get_secret_value() == PAID:
                return ("metered-model", "vendor/included-model")
            return ("vendor/included-model",)

        with patch("taskonaut.runtime.fetch_gateway_models", side_effect=fetch):
            await runtime.provision_gateway_catalog()
        self.assertEqual(calls, [(BASE, PAID), (BASE, INCLUDED)])
        self.assertEqual(settings.models, ["primary", ALIAS])

        async def missing_included(_base, key):
            if key.get_secret_value() == PAID:
                return ("metered-model", "vendor/included-model")
            return ("other",)

        settings.provision_models(())
        with patch("taskonaut.runtime.fetch_gateway_models", side_effect=missing_included):
            await runtime.provision_gateway_catalog()
        self.assertEqual(settings.models, ["primary"])
        with self.assertRaisesRegex(ValueError, "explicitly enabled"):
            settings.route_for(ALIAS)


class IncludedCompactionWindowTests(unittest.TestCase):
    def test_included_route_window_drives_compaction_without_paid_caps(self):
        from taskonaut.agent import Authority, _compaction

        route = included_route()
        metered = InferenceRoute(alias="metered", model="vendor/metered", transport="litellm")
        budget = InferenceBudget(
            output_limit=64, max_input_tokens=1024, max_cost_usd=Decimal(10), tariffs=(),
        )
        settings = SimpleNamespace(
            model_routes=(route, metered), inference_budget=budget, inference_output_limit=64,
            inference_acceptance=None, route_for=lambda alias: route if alias == ALIAS else metered,
        )
        database = SimpleNamespace(settings=settings)
        compaction = _compaction(settings, Authority(database))
        self.assertEqual(compaction.window_for_alias(ALIAS), 200000)
        self.assertEqual(compaction.window_for_alias("metered"), 1024)
        ctx = SimpleNamespace(deps=SimpleNamespace(session_id="s", turn_id="t", actor_id="a", model=ALIAS),
                              run_id="run")
        self.assertNotIn("max_tokens", Authority(database).get_model_settings()(ctx))
        ctx_metered = SimpleNamespace(
            deps=SimpleNamespace(session_id="s", turn_id="t", actor_id="a", model="metered"), run_id="run",
        )
        self.assertEqual(Authority(database).get_model_settings()(ctx_metered)["max_tokens"], 64)


if __name__ == "__main__":
    unittest.main()
