"""A Decisions route is visible, but inference needs a verified per-key bound."""

import hashlib
import unittest
from decimal import Decimal

from pydantic import ValidationError

from taskonaut.inference_budget import InferenceBudget, RouteTariff
from taskonaut.inference_routes import (
    DecisionBound,
    InferenceRoute,
    verified_decision_bound,
)
from taskonaut.model_catalog import ModelSelection, describe_model, validate_selection

GATEWAY = hashlib.sha256(b"https://gateway.test/v1").hexdigest()
KEY = hashlib.sha256(b"sk-virtual").hexdigest()


def bound(**overrides):
    values = {
        "gateway_sha256": GATEWAY,
        "key_sha256": KEY,
        "model": "gpt-6-luna",
        "max_output_tokens": 256,
        "evidence": "https://gateway.test/docs/decisions-output-bound",
    }
    values.update(overrides)
    return DecisionBound(**values)


def input_bound(**overrides):
    values = {
        "gateway_sha256": GATEWAY,
        "key_sha256": KEY,
        "model": "gpt-6-luna",
        "max_input_tokens": 65536,
        "evidence": "https://docs.example/models#free-output",
    }
    values.update(overrides)
    return DecisionBound(**values)


def route(**overrides):
    values = {
        "alias": "classifier",
        "model": "gpt-6-luna",
        "transport": "litellm",
        "protocol": "decisions",
    }
    values.update(overrides)
    return InferenceRoute(**values)


def budget():
    return InferenceBudget(
        output_limit=1024,
        max_input_tokens=131072,
        request_bytes=131072,
        max_cost_usd=Decimal(10),
        tariffs=(RouteTariff(
            alias="classifier",
            input_usd_per_million=Decimal(1),
            output_usd_per_million=Decimal(2),
        ),),
    )


def decision_body(**overrides):
    values = {
        "model": "gpt-6-luna",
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


class DecisionRouteContractTests(unittest.TestCase):
    def test_verified_bound_returns_only_for_its_exact_gateway_and_key(self):
        route_with_bound = route(decision_bound=bound())
        self.assertEqual(
            verified_decision_bound(
                route_with_bound, gateway_sha256=GATEWAY, key_sha256=KEY,
            ).max_output_tokens,
            256,
        )
        for gateway, key in (
            (hashlib.sha256(b"https://other.test/v1").hexdigest(), KEY),
            (GATEWAY, hashlib.sha256(b"sk-other").hexdigest()),
        ):
            with self.assertRaises(ValueError):
                verified_decision_bound(route_with_bound, gateway_sha256=gateway, key_sha256=key)

    def test_visible_route_without_bound_is_refused(self):
        with self.assertRaises(ValueError):
            verified_decision_bound(route(), gateway_sha256=GATEWAY, key_sha256=KEY)

    def test_decisions_requires_the_gateway_transport(self):
        with self.assertRaises(ValidationError):
            route(transport="openai_subscription", account="team")

    def test_only_decisions_routes_carry_a_bound(self):
        with self.assertRaises(ValidationError):
            route(protocol="responses", decision_bound=bound())

    def test_bound_names_the_route_model_and_respects_the_ceiling(self):
        with self.assertRaises(ValidationError):
            route(decision_bound=bound(model="another-model"))
        with self.assertRaises(ValidationError):
            bound(max_output_tokens=1025)
        with self.assertRaises(ValidationError):
            bound(evidence=" ")

    def test_one_paid_ceiling_is_required(self):
        with self.assertRaises(ValidationError):
            bound(max_output_tokens=None)
        with self.assertRaises(ValidationError):
            bound(max_input_tokens=65536)
        with self.assertRaises(ValidationError):
            input_bound(max_output_tokens=256)

    def test_agent_selection_cannot_use_a_decisions_route(self):
        with self.assertRaises(ValueError):
            validate_selection(route(decision_bound=bound()), ModelSelection(model="classifier"))
        self.assertEqual(describe_model(route(decision_bound=bound())).protocol, "decisions")
        self.assertTrue(describe_model(route(decision_bound=bound())).decision_bound_configured)
        self.assertFalse(describe_model(route()).decision_bound_configured)
        self.assertTrue(describe_model(route(decision_bound=input_bound())).decision_bound_configured)


class DecisionWireContractTests(unittest.TestCase):
    def test_accepts_one_bounded_choice_question(self):
        budget().validate_decision_wire(
            "classifier", decision_body(), len(b"{}"), output_tokens=256,
        )

    def test_absent_or_empty_instructions_are_the_standard_spelling(self):
        absent = decision_body()
        del absent["questions"][0]["instructions"]
        empty = decision_body()
        empty["questions"][0]["instructions"] = ""
        for body in (absent, empty):
            budget().validate_decision_wire(
                "classifier", body, len(b"{}"), output_tokens=256,
            )

    def test_refuses_unbounded_or_untyped_requests(self):
        cases = {
            "missing retry fence": decision_body(num_retries=1),
            "fallbacks": decision_body(disable_fallbacks=False),
            "prose input": decision_body(input={"type": "input_text", "text": "x"}),
            "tools": decision_body(tools=[{"type": "function", "name": "x"}]),
            "max tokens": decision_body(max_output_tokens=256),
            "score question": decision_body(questions=[{
                "type": "score", "name": "route", "instructions": "Rate.",
                "levels": [{"label": "low"}, {"label": "high"}],
            }]),
            "one choice": decision_body(questions=[{
                "type": "choice", "name": "route", "instructions": "Pick.",
                "choices": [{"value": "billing"}],
            }]),
            "duplicate choice": decision_body(questions=[{
                "type": "choice", "name": "route", "instructions": "Pick.",
                "choices": [{"value": "billing"}, {"value": "billing"}],
            }]),
            "too many questions": decision_body(questions=[{
                "type": "choice", "name": f"q{index}", "instructions": "Pick.",
                "choices": [{"value": "a"}, {"value": "b"}],
            } for index in range(9)]),
        }
        for name, body in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                budget().validate_decision_wire(
                    "classifier", body, len(b"{}"), output_tokens=256,
                )

    def test_refuses_a_bound_above_the_budget_ceiling(self):
        with self.assertRaises(ValueError):
            budget().validate_decision_wire(
                "classifier", decision_body(), len(b"{}"), output_tokens=1025,
            )
        with self.assertRaises(ValueError):
            budget().reservation("classifier", output_tokens=1025)

    def test_reserves_the_documented_bound(self):
        self.assertLess(
            budget().reservation("classifier", output_tokens=256),
            budget().reservation("classifier"),
        )

    def test_refuses_a_request_above_the_input_bound(self):
        with self.assertRaises(ValueError):
            budget().validate_decision_wire(
                "classifier", decision_body(), 131073, output_tokens=256,
            )

    def test_requires_an_admitted_tariff(self):
        with self.assertRaises(ValueError):
            budget().validate_decision_wire("other", decision_body(), len(b"{}"), output_tokens=256)


class DecisionInputBoundContractTests(unittest.TestCase):
    """A free-output provider reserves its documented input side only."""

    def free_budget(self, **overrides):
        values = {
            "max_input_tokens": 131072, "request_bytes": 131072, "max_cost_usd": Decimal(10),
            "tariffs": (RouteTariff(
                alias="jev", input_usd_per_million=Decimal("0.042"),
                output_usd_per_million=Decimal(0),
            ),),
        }
        values.update(overrides)
        return InferenceBudget(**values)

    def jev_bound(self, **overrides):
        values = {
            "gateway_sha256": GATEWAY, "key_sha256": KEY, "model": "typesafe/jev-1.14.0",
            "response_model": "jev-1.14.0", "max_input_tokens": 65536,
            "evidence": "https://docs.typesafe.ai/models.md",
        }
        values.update(overrides)
        return DecisionBound(**values)

    def jev_route(self):
        return InferenceRoute(
            alias="jev", model="typesafe/jev-1.14.0", transport="litellm",
            protocol="decisions", decision_bound=self.jev_bound(),
        )

    def test_reserves_the_documented_input_ceiling_and_free_output(self):
        budget = self.free_budget()
        route = self.jev_route()
        bound = verified_decision_bound(route, gateway_sha256=GATEWAY, key_sha256=KEY)
        self.assertEqual(bound.response_identity, "jev-1.14.0")
        self.assertEqual(
            budget.reservation("jev", input_tokens=bound.max_input_tokens, output_tokens=0),
            Decimal("0.002752512"),
        )
        self.assertEqual(
            budget.validate_decision_wire(
                "jev", decision_body(model="typesafe/jev-1.14.0"), len(b"{}"),
                input_tokens=bound.max_input_tokens,
            ),
            None,
        )

    def test_nonzero_output_tariff_refuses_an_input_only_bound(self):
        budget = self.free_budget(tariffs=(RouteTariff(
            alias="jev", input_usd_per_million=Decimal("0.042"),
            output_usd_per_million=Decimal("0.001"),
        ),))
        with self.assertRaises(ValueError):
            budget.validate_decision_wire(
                "jev", decision_body(model="typesafe/jev-1.14.0"), len(b"{}"), input_tokens=65536,
            )
        with self.assertRaises(ValueError):
            budget.reservation("jev", input_tokens=65536, output_tokens=0)

    def test_input_bound_above_the_budget_ceiling_is_refused(self):
        budget = self.free_budget(max_input_tokens=65535)
        with self.assertRaises(ValueError):
            budget.validate_decision_wire(
                "jev", decision_body(model="typesafe/jev-1.14.0"), len(b"{}"), input_tokens=65536,
            )
        with self.assertRaises(ValueError):
            budget.reservation("jev", input_tokens=65536, output_tokens=0)

    def test_output_bound_on_a_free_output_tariff_is_refused(self):
        budget = self.free_budget()
        with self.assertRaises(ValueError):
            budget.validate_decision_wire(
                "jev", decision_body(model="typesafe/jev-1.14.0"), len(b"{}"), output_tokens=256,
            )


if __name__ == "__main__":
    unittest.main()
