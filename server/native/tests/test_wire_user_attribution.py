"""Provider ``user`` attribution is pseudonymous and inside OpenAI's 64-ASCII cap."""

import hashlib
import json
import unittest
from decimal import Decimal
from types import SimpleNamespace

import httpx2 as httpx
from openai import AsyncOpenAI, DefaultAsyncHttpxClient
from pydantic_ai.messages import ModelRequest
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.providers.litellm import LiteLLMProvider
from pydantic_ai.usage import RunUsage, UsageLimits

from taskonaut.acceptance_review import AcceptanceReviewSelection
from taskonaut.agent import Authority
from taskonaut.agent_graph_runtime import GraphCompaction
from taskonaut.inference_budget import InferenceBudget
from taskonaut.inference_routes import InferenceRoute
from taskonaut.inference_usage import InferenceActivity
from taskonaut.model_catalog import ModelSelection
from taskonaut.product_inference import InferenceAdmissionError, ProductInferenceService

LONG_OIDC = "oidc:" + "a" * 64
LONG_OIDC_USER = "348257f30079d34cd88f0120a2b6beadb77785af25af0eceab58f7705fe91db1"
SHORT_ACTOR = "actor"
SHORT_ACTOR_USER = "50c9c4aeb40b5b206b6d98f516f8b8c0efd29ce2e56a76b345fb9240c225a1b7"
OTHER_PREFIX = "google:" + "a" * 64
OTHER_PREFIX_USER = "03ef3180930744c6fdc38b7372920f64206b9a2bb3841324b2d75f9b88104425"

RESPONSE_BODY = {
    "id": "resp_1", "object": "response", "created_at": 0, "status": "completed",
    "model": "gpt-6.1-sol",
    "output": [{
        "type": "message", "id": "msg_1", "role": "assistant", "status": "completed",
        "content": [{"type": "output_text", "text": "ok", "annotations": []}],
    }],
    "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
}


class CapturingTransport(httpx.AsyncBaseTransport):
    """Capture the real SDK request bytes; never send provider traffic."""

    def __init__(self):
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json=RESPONSE_BODY)


def budget() -> InferenceBudget:
    return InferenceBudget.model_validate({
        "output_limit": 100, "max_input_tokens": 1024, "request_bytes": 64 * 1024,
        "max_cost_usd": Decimal("0.001"),
        "tariffs": ({"alias": "gpt-6.1-sol", "input_usd_per_million": Decimal("0.5"),
                     "output_usd_per_million": Decimal(1)},),
    })


class WireUserAttributionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.route = InferenceRoute(alias="gpt-6.1-sol", model="gpt-6.1-sol", transport="litellm")
        self.budget = budget()
        self.settings = SimpleNamespace(
            product_mode="existing", inference_acceptance=None, inference_budget=self.budget,
            inference_output_limit=100, model_routes=(self.route,), models=["gpt-6.1-sol"],
            litellm_api_base="https://llm.example/v1", litellm_api_key="secret",
            max_concurrent_model_requests=1, taskonaut_separate_broker=False,
            taskonaut_runtime_role="standalone",
        )
        self.settings.route_for = lambda alias: self.route
        self.database = SimpleNamespace(settings=self.settings)
        self.service = ProductInferenceService(
            self.database,
            SimpleNamespace(taskonaut_separate_broker=False, taskonaut_runtime_role="standalone",
                            litellm_api_base="https://llm.example/v1", litellm_api_key="secret",
                            max_concurrent_model_requests=1),
            None,
        )
        self.service.started = True
        self.service.slots = SimpleNamespace(capacity=1)
        self.service.scope = lambda: ("gateway", "key")
        self.transport = CapturingTransport()
        client = AsyncOpenAI(
            base_url="https://llm.example/v1", api_key="secret", max_retries=0,
            http_client=DefaultAsyncHttpxClient(
                transport=self.transport, headers={"Accept-Encoding": "identity"},
            ),
        )
        self.model = OpenAIResponsesModel(
            self.route.model, provider=LiteLLMProvider(openai_client=client),
        )

    def context(self, actor_id: str):
        return SimpleNamespace(
            deps=SimpleNamespace(model=self.route.alias, session_id="session",
                                 turn_id="turn", actor_id=actor_id),
            run_id="run",
        )

    async def payload(self, actor_id: str) -> dict:
        settings = Authority(self.database).get_model_settings()(self.context(actor_id))
        await self.model.request([ModelRequest.user_text_prompt("hi")], settings, ModelRequestParameters())
        return json.loads(self.transport.requests[-1].content)

    async def test_long_oidc_actor_is_pseudonymous_and_fits_the_provider_cap(self):
        body = await self.payload(LONG_OIDC)
        self.assertEqual(len(LONG_OIDC), 69)
        self.assertEqual(body["user"], LONG_OIDC_USER)
        self.assertEqual(len(body["user"]), 64)
        self.assertTrue(body["user"].isascii())

    async def test_graph_summary_uses_the_same_paid_request_fence_as_the_agent(self):
        ctx = self.context(LONG_OIDC)
        ctx.deps.graph = SimpleNamespace(selection=ModelSelection(model=self.route.alias, effort="high"))
        ctx.model, ctx.conversation_id = self.model, "session"
        ctx.usage, ctx.usage_limits = RunUsage(), UsageLimits()
        compaction = GraphCompaction(max_fraction=0.75, request_settings=Authority(self.database).get_model_settings())
        summary = await compaction._summarize([ModelRequest.user_text_prompt("hi")], ctx)
        self.assertEqual(summary, "ok")
        request, = self.transport.requests
        body = json.loads(request.content)
        self.budget.validate_wire(self.route.alias, body)
        self.assertEqual(body["user"], LONG_OIDC_USER)
        self.assertEqual(body["max_output_tokens"], self.budget.output_limit)
        self.assertEqual(body["reasoning"]["effort"], "high")
        self.assertEqual(body["metadata"]["taskonaut_turn_id"], ctx.deps.turn_id)

    async def test_native_summary_inherits_settings_without_injecting_an_output_limit(self):
        self.settings.inference_output_limit = None
        ctx = self.context(LONG_OIDC)
        ctx.deps.graph = None
        ctx.model, ctx.conversation_id = self.model, "session"
        ctx.usage, ctx.usage_limits = RunUsage(), UsageLimits()
        compaction = GraphCompaction(
            max_fraction=0.75, model_settings={"openai_reasoning_effort": "high"},
            request_settings=Authority(self.database).get_model_settings(),
        )
        await compaction._summarize([ModelRequest.user_text_prompt("hi")], ctx)
        body = json.loads(self.transport.requests[-1].content)
        self.assertEqual(body["reasoning"]["effort"], "high")
        self.assertNotIn("max_output_tokens", body)

    async def test_reviewer_primary_effort_reaches_request_and_compaction(self):
        selection = AcceptanceReviewSelection.model_validate({
            "primary": {"model": self.route.alias, "effort": "low"},
        })
        ctx = self.context(LONG_OIDC)
        ctx.deps.graph = None
        ctx.deps.acceptance_review_id = "review"
        ctx.deps.acceptance_review = selection
        settings = Authority(self.database).get_model_settings()(ctx)
        await self.model.request([ModelRequest.user_text_prompt("hi")], settings, ModelRequestParameters())
        self.assertEqual(json.loads(self.transport.requests[-1].content)["reasoning"]["effort"], "low")
        ctx.model, ctx.conversation_id = self.model, "session"
        ctx.usage, ctx.usage_limits = RunUsage(), UsageLimits()
        compaction = GraphCompaction(max_fraction=0.75, request_settings=Authority(self.database).get_model_settings())
        await compaction._summarize([ModelRequest.user_text_prompt("hi")], ctx)
        self.assertEqual(json.loads(self.transport.requests[-1].content)["reasoning"]["effort"], "low")

    async def test_short_actor_and_distinct_prefixes_use_the_same_canonical_mapping(self):
        self.assertEqual((await self.payload(SHORT_ACTOR))["user"], SHORT_ACTOR_USER)
        self.assertEqual((await self.payload(OTHER_PREFIX))["user"], OTHER_PREFIX_USER)
        self.assertNotEqual(LONG_OIDC_USER, OTHER_PREFIX_USER)

    async def test_full_identity_mapping_is_stable_and_the_native_actor_stays_raw(self):
        first = await self.payload(LONG_OIDC)
        second = await self.payload(LONG_OIDC)
        self.assertEqual(first["user"], second["user"])
        self.assertEqual(self.context(LONG_OIDC).deps.actor_id, LONG_OIDC)

    async def test_matching_wire_user_is_admitted_with_raw_native_correlation(self):
        body = await self.payload(LONG_OIDC)
        request = self.transport.requests[-1]
        activity = InferenceActivity(self.database, SimpleNamespace(
            session_id="session", turn_id="turn", actor_id=LONG_OIDC, model=self.route.alias,
            surface="task", graph=None,
        ), "wire-user")
        capture = activity.capture(request)
        self.assertEqual(capture.values["actor_id"], LONG_OIDC)
        self.assertEqual(capture.values["request_key"],
                         hashlib.sha256(b"wire-user/1").hexdigest())
        self.assertEqual(self.service.validate_request(request, capture), ("gateway", "key"))
        self.assertEqual(json.loads(request.content)["user"], body["user"])

    async def test_raw_or_mismatched_wire_user_cannot_impersonate_the_admitted_actor(self):
        body = await self.payload(LONG_OIDC)
        activity = InferenceActivity(self.database, SimpleNamespace(
            session_id="session", turn_id="turn", actor_id=LONG_OIDC, model=self.route.alias,
            surface="task", graph=None,
        ), "wire-user")
        for forged in (LONG_OIDC, SHORT_ACTOR_USER):
            with self.subTest(user=forged):
                request = httpx.Request(
                    "POST", "https://llm.example/v1/responses",
                    json={**body, "user": forged}, headers={"authorization": "Bearer secret"},
                )
                with self.assertRaises(InferenceAdmissionError):
                    self.service.validate_request(request, activity.capture(request))
