"""A one-slot gateway rejection must not be confused with an unknown send.

The pinned LiteLLM 1.106.6 proxy raises its parallel-request limit as a 429
with a ``detail`` string and a ``retry-after`` header. Its serializer carries no
bounded, typed parallel-capacity reason. This test therefore proves the neutral
rate-limit path, not a "one slot" claim. It also reproduces the later
same-logical-key admission refusal in isolation; that branch is a reproduction
hypothesis, not a historical ledger fact.
"""

import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx2 as httpx
from cryptography.fernet import Fernet
from openai import AsyncOpenAI, DefaultAsyncHttpxClient
from opentelemetry import trace
from pydantic_ai._model_errors import stream_error
from pydantic_ai.durable_exec.temporal._model_errors import (
    model_errors_as_application_errors,
    rebuilt_model_errors,
)
from pydantic_ai.exceptions import (
    ModelConnectionError,
    ModelHTTPError,
    ModelOverloadedError,
    ModelRateLimitError,
    ModelServerError,
)
from pydantic_ai.messages import ModelRequest
from pydantic_ai.models import ModelRequestParameters
from pydantic_ai.models.openai import OpenAIResponsesModel
from pydantic_ai.providers.litellm import LiteLLMProvider
from sqlalchemy import event, select
from taskonaut.activities import fail_turn
from taskonaut.agent import make_durability
from taskonaut.contracts import PreparedTurn, RunScope
from taskonaut.database import Database
from taskonaut.execution import AuthorizedActivity
from taskonaut.failure_diagnostics import capture_failure
from taskonaut.inference_acceptance import InferenceAcceptance
from taskonaut.inference_usage import (
    INFERENCE_ACTIVITY,
    InferenceActivity,
    InferenceUsageTransport,
)
from taskonaut.models import Base, Session, Turn, User
from taskonaut.product_continuation_errors import (
    GATEWAY_BUDGET_EXCEEDED_MESSAGE,
    GATEWAY_BUDGET_EXCEEDED_TYPE,
    GRAPH_MODEL_STEPS_EXHAUSTED_TYPE,
    INFERENCE_ADMISSION_DENIED_MESSAGE,
    INFERENCE_ADMISSION_DENIED_TYPE,
    INFERENCE_BUDGET_EXHAUSTED_MESSAGE,
    INFERENCE_BUDGET_EXHAUSTED_TYPE,
    INFERENCE_GRAPH_MODEL_STEPS_MESSAGE,
    INFERENCE_OVERLOAD_MESSAGE,
    INFERENCE_PRIOR_DISPATCH_MESSAGE,
    INFERENCE_PRIOR_DISPATCH_TYPE,
    INFERENCE_RATE_LIMIT_MESSAGE,
    PENDING_EFFECT_MESSAGE,
    admission_error_type,
    public_inference_message,
)
from taskonaut.product_identity import ProductGrant
from taskonaut.product_inference import (
    InferenceAdmissionError,
    ProductInferenceRequest,
    ProductInferenceService,
)
from taskonaut.product_inference_routes import _denied
from taskonaut.security import Security
from taskonaut.settings import Settings
from taskonaut.workflow import TurnWorkflow
from temporalio.exceptions import ActivityError, ApplicationError, ChildWorkflowError


class _Stream(httpx.AsyncByteStream):
    def __init__(self, data: bytes):
        self.data = data

    async def __aiter__(self):
        yield self.data

    async def aclose(self):
        return None


def _response(status: int, payload: str, **headers) -> httpx.Response:
    return httpx.Response(
        status, stream=_Stream(payload.encode()),
        headers={"content-type": "application/json", **headers},
    )


def _serialized_model_error(error):
    try:
        with model_errors_as_application_errors((ModelRateLimitError, ModelOverloadedError)):
            raise error
    except ApplicationError as application:
        return application
    raise AssertionError("The model error was not serialized as an application error.")


def _activity_error(application):
    activity = ActivityError(
        "model activity failed", scheduled_event_id=1, started_event_id=2, identity="worker",
        activity_type="model_request", activity_id="activity", retry_state=None,
    )
    activity.__cause__ = application
    return activity


def _rebuilt_model_error(application, expected):
    try:
        with rebuilt_model_errors():
            raise _activity_error(application)
    except expected as rebuilt:
        return rebuilt
    raise AssertionError("The activity failure did not rebuild the expected model error.")


class OneSlotGateway(httpx.AsyncBaseTransport):
    """One admitted request; a competing request is refused before a slot exists."""

    def __init__(self):
        self.first_entered = asyncio.Event()
        self.release_first = asyncio.Event()
        self.calls: list[httpx.Request] = []
        self.responses: list[httpx.Response] = []

    async def handle_async_request(self, request):
        self.calls.append(request)
        if not self.first_entered.is_set():
            self.first_entered.set()
            await self.release_first.wait()
            response = _response(
                200,
                '{"id":"resp-1","model":"test","output":[],"usage":{"input_tokens":3,"output_tokens":1}}',
                **{"x-litellm-call-id": "call-1"},
            )
        else:
            # This is the LiteLLM 1.106.6 wire shape for max_parallel_requests:
            # HTTPException detail plus retry-after, with no typed code/type field.
            response = _response(
                429,
                '{"detail":"LiteLLM Rate Limit Handler. Max parallel request limit reached. '
                'max_parallel_requests: 1"}',
                **{"retry-after": "60"},
            )
        self.responses.append(response)
        return response


def _service(native: Database):
    policy = InferenceAcceptance.model_validate({
        "id": uuid4(), "selection": {"model": "test", "effort": None}, "deployment_id": uuid4(),
        "started_at": datetime.now(UTC) - timedelta(hours=1),
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
        "request_limit": 20, "turn_request_limit": 8, "output_limit": 128, "request_bytes": 1024,
        "max_input_tokens": 4096, "input_usd_per_million": Decimal("0.25"),
        "output_usd_per_million": Decimal("0.42"), "max_cost_usd": Decimal(1),
    })
    database = SimpleNamespace(
        sessions=native.sessions, tracer=trace.get_tracer("gateway-capacity-test"),
        settings=SimpleNamespace(product_mode="existing", postgres_url=None,
                                 model_timeout_seconds=native.settings.model_timeout_seconds,
                                 inference_acceptance=policy, inference_budget=None),
        _check_product_turn=AsyncMock(), scope_grants=AsyncMock(return_value=[]),
        acceptance=SimpleNamespace(authorize_reviewer=AsyncMock()),
    )
    service = ProductInferenceService(
        database, SimpleNamespace(taskonaut_separate_broker=False, max_agent_iterations=0,
                                  model_timeout_seconds=10),
        SimpleNamespace(database=SimpleNamespace(check_owner=lambda: None)),
    )
    service.validate_request = lambda request, capture: ("gateway", "key")
    service.model_route = lambda scope: SimpleNamespace(
        alias="test", model="test", transport="litellm", protocol="responses", decision_bound=None,
        authority_identity="test-route", authorize=lambda role: None,
    )
    service.slots = SimpleNamespace(
        acquire=AsyncMock(return_value=object()), release_async=AsyncMock(),
        ownership=lambda: (1, datetime.now(UTC).isoformat()), check=lambda: None,
    )
    service.verify_gateway_model = AsyncMock()
    database.product_inference = service
    return service


async def _send(service, scope, gateway, identity):
    activity = InferenceActivity(
        service.database, scope, identity, logical_identity=identity, foreground=False,
    )
    request = httpx.Request(
        "POST", "https://gateway.test/v1/responses", json={"model": "test", "input": "fixture"},
    )
    with INFERENCE_ACTIVITY.set(activity):
        response = await InferenceUsageTransport(gateway).handle_async_request(request)
        await response.aread()
        await response.aclose()
        assert activity.latest is not None
        return response, activity.latest, activity


class GatewayCapacityOutcomeTests(unittest.IsolatedAsyncioTestCase):
    def test_pre_dispatch_denials_survive_broker_and_temporal_without_provider_text(self):
        for basis, expected_type, message_part in (
            ("catalog_unavailable", "TaskonautInferenceCatalogUnavailable", "catalog"),
            ("access_denied", "TaskonautInferenceAccessDenied", "permissions"),
            ("admission_timeout", "TaskonautInferenceAdmissionTimeout", "timed out before dispatch"),
        ):
            with self.subTest(basis=basis):
                denied = InferenceAdmissionError("private detail", basis=basis)
                response = _denied(denied)
                self.assertEqual(response.headers["x-taskonaut-inference-basis"], basis)
                self.assertNotIn("private detail", str(response.headers))
                self.assertEqual(admission_error_type(denied.basis), expected_type)
                error = ApplicationError("private detail", type=expected_type, non_retryable=True)
                notice = public_inference_message(_activity_error(error))
                self.assertIn(message_part, notice)
                self.assertIn("not sent", notice)
                self.assertNotIn("private detail", notice)
                for nested, expected in (
                    (INFERENCE_PRIOR_DISPATCH_TYPE, INFERENCE_PRIOR_DISPATCH_MESSAGE),
                    ("PendingEffectError", PENDING_EFFECT_MESSAGE),
                ):
                    error.__cause__ = _activity_error(ApplicationError("private detail", type=nested))
                    self.assertEqual(public_inference_message(error), expected)

    async def test_gateway_budget_is_not_a_generic_validation_error_or_an_admission_refusal(self):
        requests = []
        refusal = {"message": "private gateway details: budget_exceeded", "code": "422", "type": "budget_exceeded"}

        async def reject(request):
            requests.append(request)
            return httpx.Response(422, json={"error": refusal})

        client = AsyncOpenAI(
            base_url="https://gateway.test/v1", api_key=uuid4().hex, max_retries=0,
            http_client=DefaultAsyncHttpxClient(transport=httpx.MockTransport(reject)),
        )
        self.addAsyncCleanup(client.close)
        model = OpenAIResponsesModel("test", provider=LiteLLMProvider(openai_client=client))
        policy = make_durability(SimpleNamespace(model_timeout_seconds=10), {}, computer=False)

        async def request_model(_input):
            with model_errors_as_application_errors(policy._non_retryable_model_errors):
                async with model.request_stream(
                    [ModelRequest.user_text_prompt("fixture")], None, ModelRequestParameters(),
                ):
                    self.fail("A rejected request cannot start a response stream.")

        scope = RunScope(session_id="session", turn_id="turn", actor_id="actor", model="test")
        info = SimpleNamespace(workflow_namespace="ns", workflow_id="wf", workflow_run_id="run",
                               activity_id="activity", attempt=1)
        interceptor = AuthorizedActivity(
            SimpleNamespace(execute_activity=request_model), SimpleNamespace(tracer=trace.get_tracer(__name__)),
        )
        for kind in ("budget_exceeded", "invalid_request_error"):
            refusal["type"] = kind
            with self.assertRaises(ApplicationError) as failed:
                await interceptor.execute_model_activity(
                    SimpleNamespace(), scope, None, info, identity=kind, logical_identity=kind, foreground=False,
                )
            error = failed.exception
            if kind == "budget_exceeded":
                self.assertEqual(error.type, GATEWAY_BUDGET_EXCEEDED_TYPE)
                self.assertTrue(error.non_retryable)
                self.assertFalse(error.details)
                self.assertIsNone(error.__cause__)
                activity = _activity_error(error)
                self.assertEqual(public_inference_message(activity), GATEWAY_BUDGET_EXCEEDED_MESSAGE)
                self.assertNotIn("private gateway details", str(capture_failure(activity)))
                self.assertNotIn("private gateway details", str(error))
            else:
                self.assertEqual(error.type, "ModelHTTPError")
                self.assertIsNone(public_inference_message(_activity_error(error)))
        self.assertEqual(len(requests), 2)

    async def test_competing_response_reaches_workflow_and_persists_on_its_own_turn(self):
        directory = tempfile.TemporaryDirectory(prefix="tsk876-gateway-")
        self.addCleanup(directory.cleanup)
        settings = Settings(_env_file=None, data_dir=Path(directory.name), product_mode="standalone",
                            database_url="sqlite+aiosqlite:///:memory:")
        database = Database(settings, Security(Fernet.generate_key()))
        self.addAsyncCleanup(database.engine.dispose)

        @event.listens_for(database.engine.sync_engine, "connect")
        def lock_functions(connection, _record):
            connection.create_function("hashtextextended", 2, lambda _text, _seed: 1)
            connection.create_function("pg_advisory_xact_lock", 1, lambda _key: 1)

        async with database.engine.begin() as db:
            await db.run_sync(Base.metadata.create_all)
        a, b = [RunScope(session_id=f"session-{k}", turn_id=f"turn-{k}", actor_id="actor", model="test",
                         surface="review", acceptance_review_id="review", product_grant=ProductGrant("actor", "a" * 64))
                for k in ("a", "b")]
        async with database.sessions.begin() as db:
            db.add(User(id="actor", username="actor", display_name="Reader", password="",
                        auth_version=1, enabled=True, role="member"))
            await db.flush()
            for scope in (a, b):
                db.add(Session(id=scope.session_id, owner_id=scope.actor_id, model=scope.model, visibility="private",
                               status="running", active_turn=scope.turn_id))
                await db.flush()
                db.add(Turn(id=scope.turn_id, session_id=scope.session_id, actor_id=scope.actor_id, model=scope.model,
                            request_key=scope.turn_id, request_fingerprint="f", prompt="fixture",
                            workflow_id=scope.turn_id, status="running"))

        service, gateway = _service(database), OneSlotGateway()
        client = AsyncOpenAI(base_url="https://gateway.test/v1", api_key=uuid4().hex, max_retries=0,
                             http_client=DefaultAsyncHttpxClient(transport=InferenceUsageTransport(gateway)))
        self.addAsyncCleanup(client.close)
        model = OpenAIResponsesModel("test", provider=LiteLLMProvider(openai_client=client))
        policy = make_durability(SimpleNamespace(model_timeout_seconds=10), {}, computer=False)

        @asynccontextmanager
        async def model_iteration(prompt, *, deps, model, **_):
            context = InferenceActivity(service.database, deps, "logical-b",
                                        logical_identity="logical-b", foreground=False)
            with INFERENCE_ACTIVITY.set(context):
                # Only Temporal's delivery of an ActivityError is in-process; the
                # SDK parses the real competing response and rebuilds its own error.
                with rebuilt_model_errors():
                    try:
                        with model_errors_as_application_errors(policy._non_retryable_model_errors):
                            await model.request([ModelRequest.user_text_prompt(prompt)], None, ModelRequestParameters())
                    except ApplicationError as error:
                        self.assertTrue(error.non_retryable)
                        self.assertEqual(error.type, "ModelHTTPError")
                        with self.assertRaisesRegex(InferenceAdmissionError, "already dispatched") as refused:
                            await _send(service, deps, gateway, "logical-b")
                        # The broker maps this refusal to 409; no HTTP replay reached the fixture.
                        denial = _denied(refused.exception)
                        self.assertEqual(denial.status_code, 409)
                        self.assertEqual(getattr(refused.exception, "basis", None), "prior_dispatch")
                        self.assertEqual(denial.headers["x-taskonaut-inference-basis"], "prior_dispatch")
                        wrapped = ApplicationError(
                            "Product inference admission refused; no new model request was dispatched.",
                            type=admission_error_type(refused.exception.basis), non_retryable=True,
                        )
                        self.assertEqual(
                            public_inference_message(_activity_error(wrapped)),
                            INFERENCE_PRIOR_DISPATCH_MESSAGE,
                        )
                        raise _activity_error(error) from error
                self.fail("The competing request unexpectedly produced a model response.")
                yield

        async def execute(name, *args, **kwargs):
            if name == "taskonaut_prepare_turn_v1":
                return PreparedTurn(b, "fixture")
            if name == "taskonaut_product_drain_checkpoint_v1":
                return SimpleNamespace(paused=False)
            if name == "taskonaut_keep_computer_alive_v1":
                return SimpleNamespace(active=False)
            if name in {"taskonaut_history_limits_v1", "taskonaut_preserve_failed_workspace_v1"}:
                return None
            if name == "taskonaut_fail_turn_v1":
                return await fail_turn(*kwargs["args"])
            self.fail(f"Unexpected activity: {name}")

        runtime = SimpleNamespace(acceptance_agent=SimpleNamespace(iter=model_iteration),
                                  models={"test": model}, database=database)
        first = asyncio.create_task(_send(service, a, gateway, "logical-a"))
        try:
            await asyncio.wait_for(gateway.first_entered.wait(), timeout=5)
            # Slow shards reach the ownership monitor while this request holds the slot.
            service._check_owner()
            with (
                patch("taskonaut.workflow.workflow.execute_activity", side_effect=execute),
                patch("taskonaut.workflow.AgentEventStream"),
                patch("taskonaut.workflow.current", return_value=runtime),
                patch("taskonaut.activities.current", return_value=runtime),
                self.assertRaises(ApplicationError) as failed_workflow,
            ):
                await TurnWorkflow(b.turn_id).run_visit(b.turn_id)
            rebuilt = failed_workflow.exception.__cause__
            assert isinstance(rebuilt, ModelRateLimitError)
            self.assertIsNone(rebuilt.provider_error_code)
        finally:
            gateway.release_first.set()
            await asyncio.wait_for(first, timeout=5)

        self.assertEqual([r.status_code for r in gateway.responses], [429, 200])
        self.assertEqual(gateway.responses[0].headers["retry-after"], "60")
        self.assertEqual(len(gateway.calls), 2)
        async with database.sessions() as db:
            limited = await db.get(Turn, b.turn_id)
            rows = dict((await db.execute(select(ProductInferenceRequest.turn_id, ProductInferenceRequest.status))).all())
        self.assertEqual(rows, {a.turn_id: "completed", b.turn_id: "failed"})
        self.assertEqual((limited.status, limited.error), ("failed", INFERENCE_RATE_LIMIT_MESSAGE))

    async def test_in_stream_rate_limit_uses_the_same_true_notice(self):
        error = stream_error(
            "test", "slow down",
            {"code": "rate_limit_exceeded", "type": "rate_limit_error", "message": "slow down"},
        )
        self.assertIsInstance(error, ModelRateLimitError)
        self.assertTrue(error.in_stream)
        application = _serialized_model_error(error)
        rebuilt = _rebuilt_model_error(application, ModelRateLimitError)
        self.assertTrue(rebuilt.in_stream)
        notice = public_inference_message(rebuilt)
        self.assertEqual(notice, INFERENCE_RATE_LIMIT_MESSAGE)
        self.assertIn("may have stopped before or during the model response", notice)
        self.assertNotIn("produced no model response", notice.lower())
        self.assertNotIn("automatic retry", notice.lower())

    async def test_finite_graph_allowance_refusal_reaches_its_platform_notice(self):
        for basis, attribution in (
            ("graph_inference_requests", "process reached"),
            ("node_inference_requests", "process step reached"),
            ("authority_inference_requests", "retained authority"),
        ):
            error = ApplicationError("provider secret", type=admission_error_type(basis), non_retryable=True)
            notice = public_inference_message(_activity_error(error))
            self.assertIn(attribution, notice)
            self.assertIn("request was not sent", notice)
            self.assertNotIn("provider secret", notice)
            self.assertNotIn("budget", notice)
        self.assertEqual(admission_error_type("graph_model_steps"), GRAPH_MODEL_STEPS_EXHAUSTED_TYPE)
        self.assertEqual(admission_error_type("provider_quota"), INFERENCE_ADMISSION_DENIED_TYPE)
        model = ApplicationError(
            "Product inference admission refused; no new model request was dispatched.",
            type=GRAPH_MODEL_STEPS_EXHAUSTED_TYPE, non_retryable=True,
        )
        self.assertEqual(public_inference_message(_activity_error(model)), INFERENCE_GRAPH_MODEL_STEPS_MESSAGE)
        child = ChildWorkflowError(
            "child failed", namespace="ns", workflow_id="child", run_id="run",
            workflow_type="TurnWorkflow", initiated_event_id=1, started_event_id=2, retry_state=None,
        )
        child.__cause__ = model
        self.assertEqual(public_inference_message(child), INFERENCE_GRAPH_MODEL_STEPS_MESSAGE)
        # Admission refusals still name the platform boundary; they never claim
        # that a model response or a charge happened.
        denied = ApplicationError(
            "Product inference admission refused; no new model request was dispatched.",
            type=INFERENCE_ADMISSION_DENIED_TYPE, non_retryable=True,
        )
        self.assertEqual(public_inference_message(denied), INFERENCE_ADMISSION_DENIED_MESSAGE)
        budget = ApplicationError(
            "Product inference admission refused; no new model request was dispatched.",
            type=INFERENCE_BUDGET_EXHAUSTED_TYPE, non_retryable=True,
        )
        self.assertEqual(public_inference_message(budget), INFERENCE_BUDGET_EXHAUSTED_MESSAGE)
        prior = ApplicationError(
            "Product inference admission refused; no new model request was dispatched.",
            type=INFERENCE_PRIOR_DISPATCH_TYPE, non_retryable=True,
        )
        self.assertEqual(admission_error_type("prior_dispatch"), INFERENCE_PRIOR_DISPATCH_TYPE)
        self.assertEqual(public_inference_message(prior), INFERENCE_PRIOR_DISPATCH_MESSAGE)
        self.assertNotEqual(INFERENCE_PRIOR_DISPATCH_MESSAGE, INFERENCE_ADMISSION_DENIED_MESSAGE)
        self.assertIn("no repeat request was sent", INFERENCE_PRIOR_DISPATCH_MESSAGE.lower())
        self.assertIn("may remain unknown", INFERENCE_PRIOR_DISPATCH_MESSAGE.lower())

    async def test_only_the_sdk_category_reaches_a_neutral_notice(self):
        rate = ModelHTTPError.for_category(
            ModelRateLimitError, status_code=429, model_name="test",
            body={"detail": "LiteLLM Rate Limit Handler. max_parallel_requests: 1"},
            headers={"retry-after": "60"}, provider_error_code=None, provider_error_type=None,
        )
        self.assertIsNone(rate.provider_error_code)
        self.assertIsNone(rate.provider_error_type)
        self.assertEqual(public_inference_message(rate), INFERENCE_RATE_LIMIT_MESSAGE)
        for claim in ("slot", "concurrency", "parallel", "temporarily", "no model response",
                      "automatic retry", "are retained", "wait"):
            self.assertNotIn(claim, INFERENCE_RATE_LIMIT_MESSAGE.lower())

        overload = ModelHTTPError.for_category(
            ModelOverloadedError, status_code=529, model_name="test", body={"error": "overloaded"},
        )
        self.assertEqual(public_inference_message(overload), INFERENCE_OVERLOAD_MESSAGE)
        for claim in ("slot", "concurrency", "parallel", "temporarily", "no model response",
                      "automatic retry", "are retained", "wait"):
            self.assertNotIn(claim, INFERENCE_OVERLOAD_MESSAGE.lower())

        # Unknown server and transport outcomes keep the existing inspect-first
        # notice. A prior connect failure may have been retried safely; it is not
        # promoted to a category notice. Admission refusals have their own
        # bounded platform notice because no request was dispatched.
        server = ModelHTTPError.for_category(ModelServerError, status_code=500, model_name="test")
        connect = ModelConnectionError("test", "The connection was refused.", phase="connect")
        write = ModelConnectionError("test", "The connection dropped after write.", phase="write")
        admission = ApplicationError(
            "Product inference admission refused; no new model request was dispatched.",
            type="TaskonautInferenceAdmissionDenied", non_retryable=True,
        )
        for error in (server, connect, write):
            self.assertIsNone(public_inference_message(error))
        self.assertEqual(public_inference_message(admission), INFERENCE_ADMISSION_DENIED_MESSAGE)

        # A child workflow carries only its re-raised application type.
        self.assertEqual(
            public_inference_message(ApplicationError("root visit failed", type="ModelRateLimitError")),
            INFERENCE_RATE_LIMIT_MESSAGE,
        )
        self.assertEqual(
            public_inference_message(ApplicationError("root visit failed", type="ModelOverloadedError")),
            INFERENCE_OVERLOAD_MESSAGE,
        )
        from taskonaut.product_continuation_errors import (
            INFERENCE_QUOTA_EXCEEDED_MESSAGE,
            INFERENCE_UNAVAILABLE_MESSAGE,
        )
        self.assertEqual(
            public_inference_message(ApplicationError("root visit failed", type="ModelUnavailableError")),
            INFERENCE_UNAVAILABLE_MESSAGE,
        )
        self.assertEqual(
            public_inference_message(ApplicationError("root visit failed", type="ModelQuotaExceededError")),
            INFERENCE_QUOTA_EXCEEDED_MESSAGE,
        )

    def test_model_activity_stops_automatic_retry_for_rate_and_overload(self):
        from pydantic_ai.exceptions import ModelQuotaExceededError, ModelUnavailableError
        durability = make_durability(
            SimpleNamespace(model_timeout_seconds=10), {}, computer=False,
        )
        self.assertIn(ModelRateLimitError, durability._non_retryable_model_errors)
        self.assertIn(ModelOverloadedError, durability._non_retryable_model_errors)
        self.assertIn(ModelUnavailableError, durability._non_retryable_model_errors)
        self.assertIn(ModelQuotaExceededError, durability._non_retryable_model_errors)


if __name__ == "__main__":
    unittest.main()
