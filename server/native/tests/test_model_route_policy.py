"""The provisioned gateway route table is the only active model source."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from taskonaut.inference_routes import InferenceRoute
from taskonaut.model_catalog import ModelSelection, ReasoningEffort, describe_model, validate_selection
from taskonaut.settings import Settings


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

    def test_only_the_known_flash_responses_route_offers_explicit_thinking_levels(self):
        def route(model, *, protocol="responses"):
            return InferenceRoute(alias="flash", model=model, transport="litellm", protocol=protocol)

        off = ModelSelection(model="flash", effort=ReasoningEffort.NONE)
        efforts = (ReasoningEffort.NONE, ReasoningEffort.HIGH, ReasoningEffort.MAX)
        for model in ("deepseek-flash", "deepseek/deepseek-flash"):
            with self.subTest(model=model):
                flash = route(model)
                self.assertEqual(describe_model(flash).supported_efforts, efforts)
                self.assertIsNone(describe_model(flash).default_effort)
                validate_selection(flash, ModelSelection(model="flash"))
                for effort in efforts:
                    validate_selection(flash, ModelSelection(model="flash", effort=effort))
                with self.assertRaises(ValueError):
                    validate_selection(flash, ModelSelection(model="flash", effort=ReasoningEffort.LOW))
        for other in (route("deepseek-v4-pro"), route("deepseek-flash", protocol="decisions")):
            self.assertEqual(describe_model(other).supported_efforts, ())
            with self.assertRaises(ValueError):
                validate_selection(other, off)

    def test_only_the_exact_gateway_sol_identity_accepts_max_without_a_default(self):
        def route(model: str, *, protocol="responses") -> InferenceRoute:
            return InferenceRoute(
                alias=model, model=model, transport="litellm", protocol=protocol, roles=("admin",),
            )

        sol = route("openai/gpt-6.2-sol")
        descriptor = describe_model(sol)
        self.assertEqual(descriptor.supported_efforts, (ReasoningEffort.MAX,))
        self.assertIsNone(descriptor.default_effort)
        validate_selection(sol, ModelSelection(model=sol.alias))
        validate_selection(sol, ModelSelection(model=sol.alias, effort=ReasoningEffort.MAX))
        for effort in (ReasoningEffort.NONE, ReasoningEffort.HIGH):
            with self.subTest(effort=effort), self.assertRaisesRegex(ValueError, "does not support"):
                validate_selection(sol, ModelSelection(model=sol.alias, effort=effort))
        for other in (
            route("openai/gpt-6.2"), route("openai/gpt-6.2-sol-preview"),
            route("openai/gpt-6.2-sol", protocol="decisions"),
            InferenceRoute(
                alias="sol", model="openai/gpt-6.2-sol", transport="openai_subscription",
                account="owner", roles=("admin",),
            ),
        ):
            with self.subTest(model=other.model, transport=other.transport, protocol=other.protocol):
                self.assertEqual(describe_model(other).supported_efforts, ())
                with self.assertRaises(ValueError):
                    validate_selection(other, ModelSelection(model=other.alias, effort=ReasoningEffort.MAX))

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

    def test_provisioned_default_is_never_substituted(self):
        settings = self.settings()
        settings.provision_models(("gpt-a",))
        self.assertEqual(settings.models, ["gpt-a"])
        self.assertEqual(settings.default_model, "")


if __name__ == "__main__":
    unittest.main()
