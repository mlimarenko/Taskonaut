"""The provisioned gateway route table is the only active model source."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pydantic import ValidationError

from taskonaut.inference_budget import InferenceBudget
from taskonaut.inference_routes import InferenceRoute
from taskonaut.model_catalog import ModelSelection, describe_model, validate_selection
from taskonaut.settings import Settings, gateway_secret_values


class ModelRoutePolicyTests(unittest.TestCase):
    def settings(self, **values) -> Settings:
        directory = tempfile.TemporaryDirectory(prefix="model-route-")
        self.addCleanup(directory.cleanup)
        with patch.dict(os.environ, {}, clear=True):
            return Settings(_env_file=None, data_dir=Path(directory.name), **values)

    def test_unprovisioned_settings_expose_no_model(self):
        settings = self.settings()
        self.assertEqual(settings.default_model, "")
        for action in (
            lambda: settings.models,
            lambda: settings.route_for("openai/gpt-6-astra"),
            lambda: settings.authorize_model("openai/gpt-6-astra", "admin"),
        ):
            with self.assertRaisesRegex(ValueError, "not provisioned"):
                action()

    def test_discovered_ids_keep_their_own_name_and_closed_role(self):
        settings = self.settings()
        settings.provision_models(("gpt-b", "gpt-a", "gpt-b"))
        self.assertEqual(settings.models, ["gpt-b", "gpt-a"])
        route = settings.authorize_model("gpt-a", "admin")
        self.assertEqual((route.alias, route.model, route.transport), ("gpt-a", "gpt-a", "litellm"))
        self.assertEqual(route.roles, ("admin",))
        with self.assertRaises(PermissionError):
            settings.authorize_model("gpt-a", "member")

    def test_allowlist_never_widens_to_listed_gateway_ids(self):
        settings = self.settings(
            default_model="primary",
            model_routes=[InferenceRoute(
                alias="primary", model="gpt-a", transport="litellm",
                roles=("admin", "member"), label="Primary",
            )],
        )
        settings.provision_models(("gpt-a", "gpt-b"))
        self.assertEqual(settings.models, ["primary"])
        for alias in ("gpt-a", "gpt-b"):
            with self.subTest(alias=alias), self.assertRaisesRegex(ValueError, "explicitly enabled"):
                settings.route_for(alias)
        self.assertEqual(settings.authorize_model("primary", "member").model, "gpt-a")

    def test_disappeared_gateway_model_stops_being_visible(self):
        settings = self.settings()
        settings.provision_models(("gpt-a",))
        self.assertEqual(settings.models, ["gpt-a"])
        settings.provision_models(("gpt-b",))
        self.assertEqual(settings.models, ["gpt-b"])
        with self.assertRaisesRegex(ValueError, "explicitly enabled"):
            settings.route_for("gpt-a")

    def test_allowlist_route_without_a_listed_model_is_hidden(self):
        settings = self.settings(
            default_model="primary",
            model_routes=[InferenceRoute(alias="primary", model="gpt-a", transport="litellm")],
        )
        settings.provision_models(("gpt-b",))
        self.assertEqual(settings.models, [])
        with self.assertRaisesRegex(ValueError, "explicitly enabled"):
            settings.route_for("primary")

    def test_declared_admin_only_route_refuses_a_shared_role(self):
        settings = self.settings(
            default_model="primary",
            model_routes=[InferenceRoute(
                alias="primary", model="gpt-a", transport="litellm", roles=("admin",),
            )],
        )
        settings.provision_models(("gpt-a",))
        self.assertEqual(settings.authorize_model("primary", "admin").roles, ("admin",))
        with self.assertRaises(PermissionError):
            settings.authorize_model("primary", "member")

    def test_gateway_efforts_come_only_from_route_configuration(self):
        cases = (("flash", ("low", "max")), ("luna", ("medium",)), ("terra", ("high",)),
                 ("astra", ("low", "high")), ("sol", ("medium", "xhigh")))
        for alias, efforts in cases:
            with self.subTest(alias=alias):
                route = InferenceRoute(alias=alias, model="arbitrary/" + alias, transport="litellm",
                                       supported_efforts=efforts)
                self.assertEqual(describe_model(route).supported_efforts, efforts)
                self.assertEqual(describe_model(route).capability_source, "configured_gateway_route")
                for effort in efforts:
                    validate_selection(route, ModelSelection(model=alias, effort=effort))
                with self.assertRaises(ValueError):
                    validate_selection(route, ModelSelection(model=alias, effort="minimal"))
        unnamed = InferenceRoute(alias="x", model="openai/gpt-6.2-sol", transport="litellm")
        self.assertEqual(describe_model(unnamed).supported_efforts, ())
        validate_selection(unnamed, ModelSelection(model="x"))
        with self.assertRaises(ValueError):
            validate_selection(unnamed, ModelSelection(model="x", effort="max"))

    def test_effort_configuration_is_bounded_and_route_forced_choice_capability_is_enforced(self):
        for efforts in ((), ("high", "high"), ("unsupported",)):
            with self.subTest(efforts=efforts), self.assertRaises(ValueError):
                InferenceRoute(alias="x", model="x", transport="litellm", supported_efforts=efforts)
        with self.assertRaises(ValueError):
            InferenceRoute(alias="x", model="x", transport="litellm", protocol="decisions",
                           supported_efforts=("high",))
        with self.assertRaises(ValueError):
            InferenceRoute(alias="x", model="x", transport="litellm", protocol="decisions",
                           supports_images=True)
        with patch("taskonaut.inference_routes.SDK_EFFORTS", frozenset({"low"})), self.assertRaises(ValueError):
            InferenceRoute(alias="x", model="x", transport="litellm", supported_efforts=("high",))
        default = InferenceRoute(alias="default", model="vendor/default", transport="litellm",
                                 supported_efforts=("low", "max"))
        validate_selection(default, ModelSelection(model="default", effort="low"), requires_forced_tool_choice=True)
        restricted = InferenceRoute(alias="restricted", model="vendor/restricted", transport="litellm",
                                    supported_efforts=("none", "low", "max"),
                                    supports_forced_tool_choice_with_thinking=False)
        validate_selection(restricted, ModelSelection(model="restricted", effort="none"), requires_forced_tool_choice=True)
        with self.assertRaises(ValueError):
            validate_selection(restricted, ModelSelection(model="restricted", effort="low"),
                               requires_forced_tool_choice=True)

    def test_policy_validation_is_offline_and_grants_no_inference(self):
        declared = InferenceRoute(alias="primary", model="gpt-a", transport="litellm")
        settings = self.settings(default_model="primary", model_routes=[declared])
        self.assertEqual(settings.policy_route("primary"), declared)
        with self.assertRaisesRegex(ValueError, "route policy declares no model"):
            settings.policy_route("missing")
        with self.assertRaisesRegex(ValueError, "not provisioned"):
            _ = settings.models

    def test_static_catalog_and_subscription_configuration_are_refused(self):
        directory = tempfile.TemporaryDirectory(prefix="model-route-")
        self.addCleanup(directory.cleanup)
        with (patch.dict(os.environ, {"TASKONAUT_MODELS": "terra"}, clear=True),
              self.assertRaisesRegex(ValueError, "TASKONAUT_MODELS is retired")):
            Settings(_env_file=None, data_dir=Path(directory.name))
        with self.assertRaisesRegex(ValueError, "Direct subscription routes are retired"):
            Settings(_env_file=None, data_dir=Path(directory.name), model_routes=[InferenceRoute(
                alias="owner", model="gpt-a", transport="openai_subscription", account="owner",
            )])
        with self.assertRaisesRegex(ValueError, "default model must have an explicit route"):
            self.settings(model_routes=[InferenceRoute(alias="primary", model="gpt-a", transport="litellm")])

    def test_included_route_requires_explicit_metadata_window_and_efforts(self):
        route = InferenceRoute(
            alias="bonus", model="vendor/arbitrary-model", transport="litellm",
            label="Included model", provider="Gateway provider", included_only=True,
            supported_efforts=("low", "high"),
            native_window={"model": "vendor/arbitrary-model", "input_tokens": 200000, "output_tokens": 16000},
        )
        self.assertTrue(route.included_only)
        self.assertEqual(route.native_window.input_tokens, 200000)
        self.assertEqual(route.native_window.output_tokens, 16000)
        self.assertEqual(route.supported_efforts, ("low", "high"))
        validate_selection(route, ModelSelection(model="bonus", effort="low"))
        with self.assertRaisesRegex(ValueError, "explicit reasoning effort"):
            validate_selection(route, ModelSelection(model="bonus"))
        with self.assertRaisesRegex(ValueError, "does not support this reasoning effort"):
            validate_selection(route, ModelSelection(model="bonus", effort="max"))
        valid = {
            "alias": "bonus", "model": "vendor/model", "transport": "litellm",
            "included_only": True, "supported_efforts": ("high",),
            "native_window": {"model": "vendor/model", "input_tokens": 1000, "output_tokens": 100},
        }
        for changes in (
            {"native_window": None},
            {"supported_efforts": None},
            {"protocol": "decisions"},
            {"decision_bound": {
                "gateway_sha256": "a" * 64, "key_sha256": "b" * 64, "model": "vendor/model",
                "max_output_tokens": 100, "evidence": "fixture",
            }},
            {"native_window": {"model": "other", "input_tokens": 1000, "output_tokens": 100}},
            {"native_window": {"model": "vendor/model", "input_tokens": 1000, "output_tokens": 0}},
            {"native_window": {
                "model": "vendor/model", "input_tokens": 1000, "output_tokens": 100,
                "peak_input_usd_per_million": "1",
            }},
        ):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                InferenceRoute(**{**valid, **changes})
        with self.assertRaises(ValidationError):
            InferenceRoute(
                alias="metered", model="vendor/model", transport="litellm",
                native_window={"model": "vendor/model", "input_tokens": 1000, "output_tokens": 100},
            )

    def test_included_route_identity_preserves_existing_route_tuples(self):
        metered = InferenceRoute(
            alias="primary", model="gpt-a", transport="litellm",
            supported_efforts=("high",), label="Primary", selectable=False,
        )
        self.assertEqual(metered.authority_identity, ("primary", "gpt-a", "litellm", None, ("admin", "member")))
        included = InferenceRoute(
            alias="bonus", model="vendor/model", transport="litellm", included_only=True,
            supported_efforts=("low", "high"),
            native_window={"model": "vendor/model", "input_tokens": 200000, "output_tokens": 16000},
        )
        identity = included.authority_identity
        self.assertEqual(identity[:5], ("bonus", "vendor/model", "litellm", None, ("admin", "member")))
        self.assertEqual(identity[5], "included_only")
        self.assertRegex(identity[6], r"^[0-9a-f]{64}$")
        edited = included.model_copy(update={"label": "Presentation", "provider": "Display", "selectable": False})
        self.assertEqual(edited.authority_identity, identity)
        changed_window = InferenceRoute(
            alias="bonus", model="vendor/model", transport="litellm", included_only=True,
            supported_efforts=("low", "high"),
            native_window={"model": "vendor/model", "input_tokens": 300000, "output_tokens": 16000},
        )
        self.assertNotEqual(changed_window.authority_identity, identity)

    def test_included_routes_bind_only_to_their_credential_catalog(self):
        directory = tempfile.TemporaryDirectory(prefix="model-route-")
        self.addCleanup(directory.cleanup)
        metered = InferenceRoute(alias="primary", model="gpt-a", transport="litellm")
        included = InferenceRoute(
            alias="bonus", model="vendor/model", transport="litellm", included_only=True,
            supported_efforts=("high",),
            native_window={"model": "vendor/model", "input_tokens": 200000, "output_tokens": 16000},
        )
        settings = self.settings(
            default_model="primary", model_routes=[metered, included],
            gateway_url="https://gateway.test/v1", gateway_key="paid-key",
            gateway_included_key="included-key",
        )
        self.assertEqual(settings.policy_route("bonus"), included)
        self.assertEqual(settings.gateway_key_for(included).get_secret_value(), "included-key")
        self.assertEqual(settings.gateway_key_for(metered).get_secret_value(), "paid-key")
        self.assertEqual(gateway_secret_values(settings), ("paid-key", "included-key"))
        settings.validate_worker()
        settings.provision_models(("gpt-a", "vendor/model"))
        self.assertEqual(settings.models, ["primary"])
        settings.provision_models(("gpt-a",), included_ids=("vendor/model",))
        self.assertEqual(settings.models, ["primary", "bonus"])
        settings.provision_models(("gpt-a", "vendor/model"), included_ids=())
        self.assertEqual(settings.models, ["primary"])
        missing = self.settings(
            default_model="primary", model_routes=[metered, included],
            gateway_url="https://gateway.test/v1", gateway_key="paid-key",
        )
        with self.assertRaisesRegex(ValueError, "LITELLM_INCLUDED_API_KEY"):
            missing.validate_worker()
        with self.assertRaisesRegex(ValueError, "must differ"):
            self.settings(
                default_model="primary", model_routes=[metered, included],
                gateway_key="same-key", gateway_included_key="same-key",
            )

    def test_included_routes_reject_paid_tariffs_and_allow_explicit_default(self):
        directory = tempfile.TemporaryDirectory(prefix="model-route-")
        self.addCleanup(directory.cleanup)
        metered = InferenceRoute(alias="primary", model="gpt-a", transport="litellm")
        included = InferenceRoute(
            alias="bonus", model="vendor/model", transport="litellm", included_only=True,
            supported_efforts=("high",),
            native_window={"model": "vendor/model", "input_tokens": 200000, "output_tokens": 16000},
        )
        budget = InferenceBudget.model_validate({
            "max_cost_usd": "10",
            "tariffs": [{"alias": "bonus", "input_usd_per_million": "1", "output_usd_per_million": "1"}],
        })
        with patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(
            ValueError, "Included-only routes cannot carry a paid tariff",
        ):
            Settings(
                _env_file=None, data_dir=Path(directory.name), installation_root=Path(directory.name),
                product_mode="existing", database_url="postgresql://localhost/taskonaut",
                default_model="primary", model_routes=[metered, included],
                gateway_key="paid-key", gateway_included_key="included-key",
                inference_budget=budget,
            )
        defaulted = self.settings(
            default_model="bonus", model_routes=[metered, included],
            gateway_key="paid-key", gateway_included_key="included-key",
        )
        self.assertEqual(defaulted.default_model, "bonus")

    def test_provisioned_default_is_never_substituted(self):
        settings = self.settings()
        settings.provision_models(("gpt-a",))
        self.assertEqual(settings.models, ["gpt-a"])
        self.assertEqual(settings.default_model, "")

    def test_acceptance_review_selection_validates_routes_and_admitted_efforts(self):
        included = InferenceRoute(
            alias="bonus", model="vendor/model", transport="litellm", included_only=True,
            supported_efforts=("low", "high"),
            native_window={"model": "vendor/model", "input_tokens": 100000, "output_tokens": 8000},
        )
        metered = InferenceRoute(
            alias="reserve", model="metered-model", transport="litellm",
            supported_efforts=("medium", "high"),
        )
        decisions = InferenceRoute(alias="classifier", model="classifier-model", transport="litellm",
                                   protocol="decisions")
        base = {
            "default_model": "reserve", "model_routes": [included, metered, decisions],
            "gateway_key": "paid-key", "gateway_included_key": "included-key",
        }
        configured = self.settings(**base, acceptance_review={
            "primary": {"model": "bonus", "effort": "low"},
            "fallback": {"model": "reserve", "effort": "medium"},
        })
        self.assertEqual(configured.acceptance_review.model_selections(), (
            ModelSelection(model="bonus", effort="low"),
            ModelSelection(model="reserve", effort="medium"),
        ))
        primary_only = self.settings(**base, acceptance_review={
            "primary": {"model": "bonus", "effort": "low"},
        })
        self.assertIsNone(primary_only.acceptance_review.fallback)
        for label, review in (
            ("missing primary effort on included route", {"primary": {"model": "bonus"}}),
            ("unsupported primary effort", {"primary": {"model": "bonus", "effort": "medium"}}),
            ("unsupported fallback effort", {
                "primary": {"model": "bonus", "effort": "low"},
                "fallback": {"model": "reserve", "effort": "low"},
            }),
            ("missing fallback effort from included primary", {
                "primary": {"model": "bonus", "effort": "low"},
                "fallback": {"model": "reserve"},
            }),
            ("same fallback model", {
                "primary": {"model": "bonus", "effort": "low"},
                "fallback": {"model": "bonus", "effort": "high"},
            }),
            ("unknown route", {"primary": {"model": "absent", "effort": "low"}}),
            ("decisions route", {"primary": {"model": "classifier"}}),
        ):
            with self.subTest(case=label), self.assertRaises(ValueError):
                self.settings(**base, acceptance_review=review)
        with self.assertRaisesRegex(ValueError, "configured model route"):
            self.settings(default_model="", model_routes=[], acceptance_review={
                "primary": {"model": "absent", "effort": "low"},
            })
        with self.assertRaisesRegex(ValueError, "explicit reasoning effort"):
            self.settings(**base, acceptance_review={
                "primary": {"model": "bonus", "effort": "low"},
                "fallback": {"model": "reserve"},
            })


if __name__ == "__main__":
    unittest.main()
