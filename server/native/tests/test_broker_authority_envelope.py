"""The signed broker envelope carries goal authority, including the owner deadline."""

import unittest
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

import httpx2
from itsdangerous import URLSafeTimedSerializer

from taskonaut.acceptance_contracts import ResearchAcceptancePolicy
from taskonaut.agent_graph_contracts import GraphBinding, GraphReference
from taskonaut.contracts import Grant, RunScope
from taskonaut.goal_contracts import EngineeringGoalTerms, GoalContractSnapshot
from taskonaut.inference_routes import InferenceRoute
from taskonaut.inference_usage import InferenceActivity
from taskonaut.model_catalog import ModelSelection
from taskonaut.product_identity import ProductGrant
from taskonaut.product_inference import InferenceAdmissionError, ProductInferenceService
from taskonaut.product_inference_routes import _denied, _signer, _verify, broker_request
from taskonaut.settings import Settings

DEADLINE = datetime(2026, 12, 1, 12, 30, tzinfo=UTC)
BODY = b'{"model":"test","input":"hello"}'
CREDENTIAL = "sealed-connector-credential"


def service() -> ProductInferenceService:
    # Explicit synthetic route: the envelope fixtures never read a gateway and
    # never fall back to a static or discovered catalogue.
    settings = Settings(
        _env_file=None, default_model="test",
        model_routes=[InferenceRoute(alias="test", model="test", transport="litellm")],
    )
    settings.provision_models(("test",))
    product = SimpleNamespace(
        session_secret="broker-test-secret", litellm_api_base="https://gateway.example.test/v1",
        public_url="https://taskonaut.example.test", cloudflare_access_client_id="",
    )
    return ProductInferenceService(SimpleNamespace(settings=settings), product, None)


def scope(*, goal: bool) -> RunScope:
    base = RunScope(
        "session", "turn", "actor", "test",
        grants=[Grant("grant", "gitlab", 3, CREDENTIAL, False, {"project": "1"})],
        product_grant=ProductGrant("actor", "authority-version"),
        graph=GraphBinding(
            run_id="run", graph=GraphReference(id="graph", revision=2), revision_digest="a" * 64,
            manifest_digest="b" * 64, policy_digest="c" * 64, node_id="worker",
            selection=ModelSelection(model="test", effort=None), visit=1,
        ),
    )
    if not goal:
        return base
    terms = EngineeringGoalTerms(
        version=1, allowed_targets=("grant:grant",), allowed_effects=("read",), deadline=DEADLINE,
        acceptance_phase="research", acceptance_policy=ResearchAcceptancePolicy(coverage=("sources",)),
    )
    return replace(base, goal_generation=1, goal_contract=GoalContractSnapshot(
        generation=1, session_id="session", objective="Research", terms=terms))


def signed(owner: ProductInferenceService, run_scope: RunScope, body: bytes = BODY) -> tuple[str, str]:
    activity = InferenceActivity(
        SimpleNamespace(settings=owner.database.settings), run_scope, "activity-1",
        logical_identity="logical-1", foreground=True,
    )
    request = httpx2.Request("POST", "https://gateway.example.test/v1/responses", content=body)
    brokered = broker_request(owner, request, activity.capture(request))
    token = brokered.headers["authorization"].removeprefix("Bearer ")
    return token, brokered.url.path.removeprefix("/broker/native/v1/")


class BrokerAuthorityEnvelopeTests(unittest.TestCase):
    def verify(self, owner, token, route="responses", body=BODY):
        return _verify(owner, "Bearer " + token, route, body)

    def test_goal_scope_round_trips_with_deadline_and_stripped_credentials(self):
        owner, original = service(), scope(goal=True)
        token, route = signed(owner, original)
        result, activity, logical, ordinal, foreground, digest, budget_digest = self.verify(owner, token, route)
        self.assertEqual(result, replace(original, grants=[replace(original.grants[0], credential="")]))
        self.assertEqual(result.goal_contract.terms.deadline, DEADLINE)
        self.assertEqual(result.product_grant, original.product_grant)
        self.assertEqual(result.graph, original.graph)
        self.assertEqual((activity, logical, ordinal, foreground, digest, budget_digest),
                         ("activity-1", "logical-1", 1, True, None, None))
        self.assertEqual(original.grants[0].credential, CREDENTIAL)
        self.assertEqual(URLSafeTimedSerializer("broker-test-secret", salt="taskonaut-native-inference-v1")
                         .loads(token)["scope"]["grants"][0]["credential"], "")

    def test_denied_response_carries_only_typed_local_basis(self):
        with patch("taskonaut.product_inference_routes.log_event") as logged:
            budget = _denied(
                InferenceAdmissionError("The standing inference budget is exhausted.", basis="standing_budget"), 409,
            )
            incomplete = _denied(
                InferenceAdmissionError("The standing inference budget has incomplete coverage.", basis="incomplete_coverage"),
                409,
            )
            graph = _denied(
                InferenceAdmissionError(
                    "Product graph admission refused; no new model request was dispatched.",
                    basis="graph_model_steps",
                ),
                409,
            )
            general = _denied(InferenceAdmissionError("secret-token=do-not-echo"), 409)
            # A broker-supplied value that this worker does not know is never echoed.
            unknown = _denied(SimpleNamespace(basis="provider_quota"), 409, reason="secret=raw")
            scope_denied = _denied(None, 403, reason="scope_unauthorized")
        self.assertEqual(budget.headers["x-taskonaut-inference-denied"], "1")
        self.assertEqual(budget.headers["x-taskonaut-inference-basis"], "standing_budget")
        self.assertEqual(incomplete.headers["x-taskonaut-inference-basis"], "incomplete_coverage")
        self.assertEqual(graph.headers["x-taskonaut-inference-basis"], "graph_model_steps")
        self.assertEqual(general.headers["x-taskonaut-inference-basis"], "other")
        self.assertEqual(unknown.headers["x-taskonaut-inference-basis"], "other")
        self.assertEqual(scope_denied.status_code, 403)
        self.assertEqual(
            [call.kwargs["reason"] for call in logged.call_args_list],
            [
                "standing_budget_exhausted",
                "incomplete_coverage",
                "graph_authority_denied",
                "other",
                "other",
                "scope_unauthorized",
            ],
        )
        self.assertNotIn("do-not-echo", str(logged.call_args_list))
        self.assertNotIn("secret=raw", str(logged.call_args_list))

    def test_goal_free_scope_round_trips(self):
        owner, original = service(), scope(goal=False)
        token, route = signed(owner, original)
        result = self.verify(owner, token, route)[0]
        self.assertEqual(result, replace(original, grants=[replace(original.grants[0], credential="")]))
        self.assertIsNone(result.goal_contract)

    def test_envelope_rejects_changed_body_route_signature_and_authority(self):
        owner = service()
        token, route = signed(owner, scope(goal=True))
        for kwargs in ({"body": BODY + b" "}, {"route": "chat/completions"}):
            with self.assertRaises(InferenceAdmissionError):
                self.verify(owner, token, **{"route": route, **kwargs})
        signature = token.rindex(".") + 1
        changed = token[:signature] + ("A" if token[signature] != "A" else "B") + token[signature + 1:]
        with self.assertRaises(InferenceAdmissionError):
            self.verify(owner, changed, route)
        payload = _signer(owner).loads(token)
        payload["scope"]["goal_contract"]["terms"]["deadline"] = "not-a-deadline"
        with self.assertRaises(InferenceAdmissionError):
            self.verify(owner, _signer(owner).dumps(payload), route)
        payload = _signer(owner).loads(token)
        payload["scope"]["product_grant"] = None
        with self.assertRaises(InferenceAdmissionError):
            self.verify(owner, _signer(owner).dumps(payload), route)


if __name__ == "__main__":
    unittest.main()
