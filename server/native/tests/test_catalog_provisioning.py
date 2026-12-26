"""The installer's public model snapshot is explicit, bound and never a fallback."""

import json
import os
import secrets
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from pydantic import SecretStr

from taskonaut import catalog_provisioning as provisioning
from taskonaut.deployment_config import SECRET_NAMES, InstallationError, write_state
from taskonaut.gateway_catalog import GatewayCatalogError
from taskonaut.inference_budget import InferenceBudget, RouteTariff
from taskonaut.inference_routes import InferenceRoute
from taskonaut.settings import Settings

ROOT = "gateway.test"
ENDPOINT = f"https://{ROOT}/v1"
KEY = "virtual-installation-key"
REVISION = "b" * 40
SCOPE = "a" * 64
IDENTIFIERS = ("terra-model", "sol-model")


def base_state(*, scope=SCOPE, revision=REVISION, phase="initialized"):
    return {
        "version": 2,
        "scope_protocol": 2,
        "product_schema": "taskonaut",
        "native_schema": "taskonaut_native",
        "scope": scope,
        "secrets": {name: "x" * 32 for name in SECRET_NAMES},
        "phase": phase,
        "revision": revision,
        "standalone_lock_protocol": 1,
    }


def installation_settings(root, *, key=KEY, mode="existing", endpoint=ENDPOINT, installation="taskonaut",
                           budget=None, routes=None, default="terra"):
    routes = routes if routes is not None else [
        InferenceRoute(alias="terra", model="terra-model", transport="litellm"),
    ]
    values = {
        "_env_file": None, "product_mode": mode, "installation_id": installation,
        "gateway_url": endpoint, "gateway_key": SecretStr(key),
        "default_model": default, "model_routes": routes, "inference_budget": budget,
    }
    if mode == "existing":
        values.update(installation_root=root, data_dir=root / "pydantic",
                      database_url="postgresql://user@host/taskonaut")
    else:
        values.update(data_dir=root)
    return Settings(**values)


class SnapshotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="catalog-provisioning-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        patcher = patch.dict(os.environ, {}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def configure(self, *, key=KEY, mode="existing", root=None, endpoint=ENDPOINT, installation="taskonaut",
                  budget=None, routes=None, default="terra"):
        return installation_settings(
            root or self.root, key=key, mode=mode, endpoint=endpoint,
            installation=installation, budget=budget, routes=routes, default=default,
        )

    def persist(self, root, state):
        root.mkdir(parents=True, exist_ok=True)
        write_state({"DATA_DIR": str(root)}, state)

    async def materialize(self, settings, state=None):
        state = state if state is not None else base_state()
        with patch.object(provisioning, "fetch_gateway_models", AsyncMock(return_value=IDENTIFIERS)) as fetch:
            result = await provisioning.materialize(state, settings)
        return state, result, fetch

    async def test_materialize_binds_public_identifiers_and_no_credential(self):
        settings = self.configure()
        state, models, fetch = await self.materialize(settings)
        fetch.assert_awaited_once_with(ENDPOINT, settings.gateway_key)
        self.assertEqual(models, IDENTIFIERS)
        receipt = state[provisioning.SNAPSHOT_FIELD]
        self.assertEqual(set(receipt), {
            "protocol", "endpoint", "installation", "root", "scope", "revision", "models",
        })
        self.assertEqual(
            (receipt["protocol"], receipt["endpoint"], receipt["installation"], receipt["root"],
             receipt["scope"], receipt["revision"], tuple(receipt["models"])),
            (1, ENDPOINT, "taskonaut", str(self.root), SCOPE, REVISION, IDENTIFIERS),
        )
        self.assertNotIn(KEY, json.dumps(receipt))

    async def test_included_catalog_uses_its_credential_and_binds_the_snapshot(self):
        from pydantic import SecretStr

        route = InferenceRoute(
            alias="bonus", model="vendor/included-model", transport="litellm", included_only=True,
            supported_efforts=("high",),
            native_window={
                "model": "vendor/included-model", "input_tokens": 200000, "output_tokens": 16000,
            },
        )
        settings = Settings(
            _env_file=None, product_mode="existing", installation_id="taskonaut",
            installation_root=self.root, data_dir=self.root / "pydantic",
            database_url="postgresql://user@host/taskonaut",
            gateway_url=ENDPOINT, gateway_key=SecretStr(KEY),
            gateway_included_key=SecretStr("included-key"),
            default_model="terra",
            model_routes=[
                InferenceRoute(alias="terra", model="terra-model", transport="litellm"), route,
            ],
        )
        state = base_state()
        fetch = AsyncMock(side_effect=[IDENTIFIERS, ("vendor/included-model",)])
        with patch.object(provisioning, "fetch_gateway_models", fetch):
            result = await provisioning.materialize(state, settings)
        self.assertEqual(result, IDENTIFIERS)
        self.assertEqual([call.args for call in fetch.await_args_list], [
            (ENDPOINT, settings.gateway_key), (ENDPOINT, settings.gateway_included_key),
        ])
        receipt = state[provisioning.SNAPSHOT_FIELD]
        self.assertEqual(tuple(receipt["included_models"]), ("vendor/included-model",))
        self.persist(self.root, state)
        self.assertEqual(provisioning.read_provisioned_models(settings), IDENTIFIERS)
        self.assertEqual(
            provisioning.read_provisioned_included_models(settings), ("vendor/included-model",),
        )
        missing = base_state()
        with patch.object(
            provisioning, "fetch_gateway_models", AsyncMock(side_effect=[IDENTIFIERS, ("other",)]),
        ), self.assertRaises(InstallationError):
            await provisioning.materialize(missing, settings)

    async def test_gateway_presence_is_not_a_yet_empty_model_list(self):
        class EndpointOnly:
            gateway_url = ENDPOINT

            @property
            def models(self):
                raise AssertionError("the unprovisioned model list must not decide gateway presence")

        self.assertTrue(provisioning.needs_gateway(EndpointOnly()))
        self.assertFalse(provisioning.needs_gateway(type(
            "NoGateway", (), {"gateway_url": "", "models": []},
        )()))

    async def test_upgrade_binds_the_target_revision_before_the_state_is_updated(self):
        settings = self.configure()
        state = base_state(revision="f" * 40)
        with patch.object(provisioning, "fetch_gateway_models", AsyncMock(return_value=IDENTIFIERS)):
            await provisioning.materialize(state, settings, revision=REVISION)
        self.assertEqual(state[provisioning.SNAPSHOT_FIELD]["revision"], REVISION)
        self.assertEqual(state["revision"], "f" * 40)

    async def test_missing_gateway_endpoint_makes_no_request_and_clears_stale_receipt(self):
        settings = self.configure(endpoint="")
        state = base_state()
        state[provisioning.SNAPSHOT_FIELD] = {"stale": True}
        with patch.object(provisioning, "fetch_gateway_models", AsyncMock()) as fetch:
            models = await provisioning.materialize(state, settings)
        self.assertIsNone(models)
        fetch.assert_not_awaited()
        self.assertNotIn(provisioning.SNAPSHOT_FIELD, state)

    async def test_historical_subscription_route_does_not_skip_the_catalog(self):
        # Settings now refuses a subscription route at construction, so the
        # presence proof above covers an endpoint without any configured route.
        self.assertTrue(provisioning.needs_gateway(type(
            "NoProvisionedModels", (), {"gateway_url": ENDPOINT, "models": []},
        )()))

    async def test_absent_default_does_not_invent_a_model_or_block_discovery(self):
        settings = self.configure(default="", routes=[])
        state, models, fetch = await self.materialize(settings)
        fetch.assert_awaited_once()
        self.assertEqual(models, IDENTIFIERS)
        self.assertEqual(tuple(state[provisioning.SNAPSHOT_FIELD]["models"]), IDENTIFIERS)

    async def test_unlisted_default_or_pinned_tariff_is_rejected(self):
        settings = self.configure()
        with patch.object(provisioning, "fetch_gateway_models",
                          AsyncMock(return_value=("another-model",))), self.assertRaises(
                              provisioning.InstallationError) as raised:
            await provisioning.materialize(base_state(), settings)
        self.assertIn("default", str(raised.exception))
        budget = InferenceBudget.model_construct(
            output_limit=1024, max_input_tokens=1024, request_bytes=1024,
            max_cost_usd=1, since=None,
            tariffs=(RouteTariff.model_construct(
                alias="terra", input_usd_per_million=1, output_usd_per_million=2,
            ),),
        )
        pinned = settings.model_copy(update={"inference_budget": budget})
        with patch.object(provisioning, "fetch_gateway_models",
                          AsyncMock(return_value=("another-model",))), self.assertRaises(
                              provisioning.InstallationError):
            await provisioning.materialize(base_state(), pinned)

    async def test_reviewer_primary_and_fallback_routes_must_stay_listed(self):
        from pydantic import SecretStr

        included = InferenceRoute(
            alias="bonus", model="vendor/included-model", transport="litellm", included_only=True,
            supported_efforts=("low",), native_window={
                "model": "vendor/included-model", "input_tokens": 200000, "output_tokens": 16000,
            },
        )
        reserve = InferenceRoute(
            alias="reserve", model="reserve-model", transport="litellm", supported_efforts=("medium",),
        )
        settings = Settings(
            _env_file=None, product_mode="existing", installation_id="taskonaut",
            installation_root=self.root, data_dir=self.root / "pydantic",
            database_url="postgresql://user@host/taskonaut",
            gateway_url=ENDPOINT, gateway_key=SecretStr(KEY),
            gateway_included_key=SecretStr("included-key"),
            default_model="terra",
            model_routes=[InferenceRoute(alias="terra", model="terra-model", transport="litellm"), included, reserve],
            acceptance_review={
                "primary": {"model": "bonus", "effort": "low"},
                "fallback": {"model": "reserve", "effort": "medium"},
            },
        )
        listed = ["terra-model", "reserve-model"]
        state = base_state()
        with patch.object(
            provisioning, "fetch_gateway_models",
            AsyncMock(side_effect=[listed, ["vendor/included-model"]]),
        ):
            await provisioning.materialize(state, settings)
        for label, models, included_models in (
            ("missing included primary", listed, ["vendor/other"]),
            ("missing metered fallback", ["terra-model"], ["vendor/included-model"]),
        ):
            with self.subTest(case=label), patch.object(
                provisioning, "fetch_gateway_models",
                AsyncMock(side_effect=[models, included_models]),
            ), self.assertRaises(InstallationError):
                await provisioning.materialize(base_state(), settings)

    async def test_materialize_rejects_the_configured_credential_as_a_model(self):
        settings = self.configure()
        with patch.object(provisioning, "fetch_gateway_models",
                          AsyncMock(return_value=(KEY, "terra-model"))), self.assertRaises(
                              provisioning.InstallationError) as raised:
            await provisioning.materialize(base_state(), settings)
        self.assertIn("credential", str(raised.exception))

    async def test_brokered_worker_reads_the_persisted_snapshot_without_a_request(self):
        install = self.configure()
        state, _models, _fetch = await self.materialize(install)
        self.persist(self.root, state)
        worker = self.configure(key="")
        with patch.object(provisioning, "fetch_gateway_models",
                          AsyncMock(side_effect=AssertionError("no request from a brokered worker"))):
            models = provisioning.read_provisioned_models(worker)
        self.assertEqual(models, IDENTIFIERS)

    async def test_missing_snapshot_is_rejected(self):
        self.persist(self.root, base_state())
        with self.assertRaises(GatewayCatalogError) as raised:
            provisioning.read_provisioned_models(self.configure(key=""))
        self.assertIn("missing or invalid", str(raised.exception))

    async def test_uninitialized_state_is_rejected(self):
        state = base_state(phase="prepared")
        state[provisioning.SNAPSHOT_FIELD] = {
            "protocol": 1, "endpoint": ENDPOINT, "installation": "taskonaut", "root": str(self.root),
            "scope": SCOPE, "revision": REVISION, "models": list(IDENTIFIERS),
        }
        self.persist(self.root, state)
        with self.assertRaises(GatewayCatalogError):
            provisioning.read_provisioned_models(self.configure(key=""))

    async def test_foreign_snapshot_is_rejected(self):
        install = self.configure()
        valid, _models, _fetch = await self.materialize(install)
        receipt = valid[provisioning.SNAPSHOT_FIELD]
        other_root = self.root / "other"
        other_root.mkdir()
        cases = {
            "root": {**receipt, "root": str(other_root)},
            "installation": {**receipt, "installation": "another"},
            "endpoint": {**receipt, "endpoint": "https://elsewhere.test/v1"},
            "scope": {**receipt, "scope": "c" * 64},
            "revision": {**receipt, "revision": "d" * 40},
        }
        for name, candidate in cases.items():
            with self.subTest(name=name):
                state = base_state()
                state[provisioning.SNAPSHOT_FIELD] = candidate
                self.persist(self.root, state)
                with self.assertRaises(GatewayCatalogError) as raised:
                    provisioning.read_provisioned_models(self.configure(key=""))
                self.assertIn("another installation", str(raised.exception))

    async def test_broken_snapshot_is_rejected(self):
        install = self.configure()
        valid, _models, _fetch = await self.materialize(install)
        receipt = valid[provisioning.SNAPSHOT_FIELD]
        cases = {
            "not-a-mapping": [receipt],
            "missing-field": {key: value for key, value in receipt.items() if key != "revision"},
            "extra-field": {**receipt, "credential": KEY},
            "protocol": {**receipt, "protocol": 2},
            "boolean-protocol": {**receipt, "protocol": True},
            "models-type": {**receipt, "models": "terra-model"},
            "invalid-identifier": {**receipt, "models": ["bad id"]},
            "duplicate-identifier": {**receipt, "models": ["terra-model", "terra-model"]},
        }
        for name, candidate in cases.items():
            with self.subTest(name=name):
                state = base_state()
                state[provisioning.SNAPSHOT_FIELD] = candidate
                self.persist(self.root, state)
                with self.assertRaises(GatewayCatalogError):
                    provisioning.read_provisioned_models(self.configure(key=""))
        state = base_state()
        state[provisioning.SNAPSHOT_FIELD] = {**receipt, "models": [KEY]}
        self.persist(self.root, state)
        with self.assertRaises(GatewayCatalogError) as raised:
            provisioning.read_provisioned_models(self.configure())
        self.assertIn("credential", str(raised.exception))

    async def test_persisted_receipt_is_private_and_reloadable(self):
        install = self.configure()
        state, _models, _fetch = await self.materialize(install)
        self.persist(self.root, state)
        self.assertEqual((self.root / "installation.json").stat().st_mode & 0o077, 0)
        self.assertEqual(
            provisioning.read_provisioned_models(self.configure(key="")),
            IDENTIFIERS,
        )


class DeploymentWiringTests(unittest.IsolatedAsyncioTestCase):
    """The installer entrypoint fetches once and persists the receiver's snapshot."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="catalog-install-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        patcher = patch.dict(os.environ, {}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.environment = {
            "DATA_DIR": str(self.root),
            "TASKONAUT_INSTALLATION_ID": "taskonaut",
            "TASKONAUT_PRODUCT_MODE": "standalone",
            "TASKONAUT_ADMIN_LOGIN": "owner",
            "TASKONAUT_ADMIN_PASSWORD": secrets.token_urlsafe(24),
            "TASKONAUT_BUILD_SHA": "e" * 40,
            "TASKONAUT_PUBLIC_URL": "https://taskonaut.invalid",
            "TASKONAUT_DATABASE_URL": "postgresql://taskonaut@127.0.0.1/taskonaut",
            "OBJECT_STORAGE_BUCKET": "fixture",
            "TEMPORAL_ADDRESS": "127.0.0.1:7233",
            "TEMPORAL_NAMESPACE": "taskonaut",
            "TASKONAUT_MODEL": "terra",
            "TASKONAUT_MODEL_ROUTES": json.dumps([
                {"alias": "terra", "model": "terra-model", "transport": "litellm"},
            ]),
            "LITELLM_API_BASE": ENDPOINT,
            "LITELLM_API_KEY": KEY,
        }

    async def test_initialize_fetches_once_and_persists_the_bound_snapshot(self):
        from contextlib import asynccontextmanager

        from taskonaut import deployment

        @asynccontextmanager
        async def unlocked(_values):
            yield

        with (
            patch.object(deployment.deployment_bootstrap, "installation_lock", unlocked),
            patch.object(deployment.deployment_bootstrap, "require_empty", lambda _values: None),
            patch.object(deployment.deployment_bootstrap, "provision",
                         AsyncMock(return_value={"native": {"app_schema": "fixture"}})),
            patch.object(deployment.deployment_checks, "check",
                         AsyncMock(return_value={})) as check,
            patch.object(provisioning, "fetch_gateway_models",
                         AsyncMock(return_value=IDENTIFIERS)) as fetch,
        ):
            result = await deployment.initialize(dict(self.environment))
        self.assertEqual(result["installation"], "initialized")
        fetch.assert_awaited_once()
        check.assert_awaited_once()
        self.assertEqual(check.await_args.kwargs["catalog"], IDENTIFIERS)

        self.assertEqual(
            provisioning.read_provisioned_models(deployment.deployment_checks.settings(self.environment)),
            IDENTIFIERS,
        )
        mode = (self.root / "installation.json").stat().st_mode
        self.assertEqual(mode & 0o077, 0)


class VerifyOnlyApplyUpgradeTests(unittest.IsolatedAsyncioTestCase):
    """--verify-only refuses a non-current source before any migration or state write."""

    SOURCE = "c" * 40
    TARGET = "d" * 40

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="verify-only-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        patcher = patch.dict(os.environ, {}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fence = {"inside": False}

    def state(self):
        state = base_state(revision=self.SOURCE)
        state["schemas"] = {
            "product": {"status": "ready"},
            "native": {"app_schema": "fixture"},
            "kept": True,
        }
        state["financial_carry_receipt"] = {"manifest_sha256": "kept"}
        state["upgrade"] = {
            "source": self.SOURCE, "target": self.TARGET, "intent": "intent",
            "phase": "drained", "generation": 1, "drain_command": {"placeholder": True},
        }
        return state

    def harness(self, *, source_state):
        from contextlib import asynccontextmanager

        from taskonaut import deployment, deployment_bootstrap, deployment_guard
        from taskonaut.product_schema import PRODUCT_SCHEMA_VERSION

        @asynccontextmanager
        async def unlocked(_values):
            yield

        @asynccontextmanager
        async def guard(*_args, **_kwargs):
            self.fence["inside"] = True
            try:
                yield PRODUCT_SCHEMA_VERSION
            finally:
                self.fence["inside"] = False

        verify = AsyncMock()
        provision = AsyncMock()

        async def verify_inside_fence(_values, *, upgrade_harness):
            self.assertFalse(upgrade_harness)
            self.assertTrue(self.fence["inside"])
            return {"app_schema": "verified"}

        verify.side_effect = verify_inside_fence
        stack = (
            patch.object(deployment_guard, "recorded_upgrade_pause",
                         lambda state, values, **kwargs: type("Pin", (), {"generation": 1, "fingerprint": "a" * 64})()),
            patch.object(deployment_guard, "split_guard", guard),
            patch.object(deployment_bootstrap, "installation_lock", unlocked),
            patch.object(deployment_bootstrap, "source_upgrade_state", lambda values: source_state),
            patch.object(deployment_bootstrap, "provision", provision),
            patch.object(deployment_bootstrap, "verify", verify),
            patch.object(deployment.deployment_checks, "settings",
                         Mock(side_effect=AssertionError("settings must not be read"))),
        )
        return stack, provision, verify

    async def test_non_current_source_refuses_before_migration_or_provision(self):
        from taskonaut import deployment

        state = self.state()
        stack, provision, verify = self.harness(source_state="stale")
        with stack[0], stack[1], stack[2], stack[3], stack[4], stack[5], stack[6], \
                patch.object(deployment, "write_state") as written, \
                patch.object(deployment.catalog_provisioning, "materialize", AsyncMock()) as materialize, \
                self.assertRaises(deployment.InstallationError) as raised:
            await deployment.apply_upgrade(
                {"DATA_DIR": str(self.root)}, state, {"TASKONAUT_BUILD_SHA": self.TARGET}, verify_only=True,
            )
        self.assertIn("--verify-only", str(raised.exception))
        provision.assert_not_awaited()
        verify.assert_not_awaited()
        materialize.assert_not_awaited()
        written.assert_not_called()
        self.assertEqual(state["upgrade"]["phase"], "drained")
        self.assertEqual(state["revision"], self.SOURCE)

    async def test_verify_only_refuses_the_mcp_transition_without_modifying_state(self):
        from taskonaut import deployment
        from taskonaut.product_schema import MCP_UPGRADE_SOURCE

        state = self.state()
        state["schemas"]["native"]["app_schema"] = MCP_UPGRADE_SOURCE
        with patch.object(deployment, "write_state") as written, \
                patch.object(deployment, "upgrade_mcp_storage") as migrate, \
                self.assertRaisesRegex(deployment.InstallationError, "--verify-only"):
            await deployment.apply_upgrade({}, state, {"TASKONAUT_BUILD_SHA": self.TARGET}, verify_only=True)
        written.assert_not_called()
        migrate.assert_not_awaited()
        self.assertEqual(state["upgrade"]["phase"], "drained")

    async def test_current_source_records_the_receipt_inside_the_verify_fence(self):
        from taskonaut import deployment
        from taskonaut.product_schema import PRODUCT_SCHEMA_VERSION

        state = self.state()
        stack, provision, verify = self.harness(source_state="current")
        with stack[0], stack[1], stack[2], stack[3], stack[4], stack[5], stack[6], \
                patch.object(deployment.deployment_checks, "settings",
                             lambda values: installation_settings(self.root, key="", mode="standalone")), \
                patch.object(provisioning, "fetch_gateway_models", AsyncMock(return_value=IDENTIFIERS)):
            result = await deployment.apply_upgrade(
                {"DATA_DIR": str(self.root)}, state, {"TASKONAUT_BUILD_SHA": self.TARGET}, verify_only=True,
            )
        self.assertEqual(result, {"upgrade": "prepared", "revision": self.TARGET, "execution": "paused"})
        verify.assert_awaited_once()
        provision.assert_not_awaited()
        self.assertFalse(self.fence["inside"])
        self.assertEqual(state["schemas"]["kept"], True)
        self.assertEqual(state["schemas"]["native"], {"app_schema": PRODUCT_SCHEMA_VERSION})
        self.assertEqual(state["financial_carry_receipt"], {"manifest_sha256": "kept"})
        self.assertEqual(state["upgrade"]["phase"], "awaiting_resume")
        self.assertEqual(state["revision"], self.TARGET)
        self.assertEqual(
            provisioning.read_provisioned_models(installation_settings(self.root, key="", mode="standalone")),
            IDENTIFIERS,
        )


class MaintenanceCatalogTests(unittest.IsolatedAsyncioTestCase):
    """Maintenance graph checks bind the catalog without starting a runtime."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="maintenance-catalog-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        patcher = patch.dict(os.environ, {}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def graph(self, model):
        from taskonaut.agent_graph_contracts import AgentEdge, AgentGraphDefinition, AgentNode, ModelSelection

        return AgentGraphDefinition(
            id="support", name="Support", entry_node_id="answer",
            nodes=(AgentNode(
                id="answer", label="Answer", selection=ModelSelection(model=model), outcomes=("done",),
            ),),
            edges=(AgentEdge(id="end", source_node_id="answer", on_outcome="done", target_node_id=None),),
        )

    async def test_unstarted_runtime_validates_a_graph_only_after_catalog_binding(self):
        from fastapi import HTTPException

        from taskonaut.models import User
        from taskonaut.runtime import Runtime

        runtime = Runtime(installation_settings(self.root, mode="standalone"))
        admin = User(id="admin", username="admin", display_name="Admin", password="unused", role="admin")
        with patch.object(runtime, "close", AsyncMock()):
            with self.assertRaises(HTTPException) as unprovisioned:
                runtime.database.graphs.validate(self.graph("terra"), admin)
            self.assertEqual(unprovisioned.exception.status_code, 422)
            self.assertIn("not provisioned", unprovisioned.exception.detail)
            with patch.object(runtime, "_gateway_model_ids", AsyncMock(return_value=("terra-model",))):
                await runtime.provision_gateway_catalog()
            runtime.database.graphs.validate(self.graph("terra"), admin)
            with self.assertRaises(HTTPException) as missing:
                runtime.database.graphs.validate(self.graph("missing"), admin)
            self.assertEqual(missing.exception.status_code, 422)

    async def test_require_default_graph_binds_catalog_before_reading_the_publication(self):
        from contextlib import asynccontextmanager

        from taskonaut import deployment

        entered = []

        @asynccontextmanager
        async def sessions():
            entered.append(True)
            yield object()

        runtime = SimpleNamespace(
            provision_gateway_catalog=AsyncMock(),
            database=SimpleNamespace(sessions=sessions, graphs=SimpleNamespace(
                selected=AsyncMock(return_value=None),
            )),
            close=AsyncMock(),
        )
        with (
            patch("taskonaut.runtime.Runtime", return_value=runtime),
            patch("taskonaut.product_config.load_product_config", return_value=object()),
            patch.object(deployment.deployment_checks, "settings", lambda values: object()),
            self.assertRaises(deployment.InstallationError) as raised,
        ):
            await deployment.require_default_graph({})
        self.assertIn("default graph", str(raised.exception))
        runtime.provision_gateway_catalog.assert_awaited_once()
        self.assertEqual(entered, [True])
        runtime.close.assert_awaited_once()

    async def test_require_default_graph_refuses_catalog_failure_before_state_io(self):
        from taskonaut import deployment

        runtime = SimpleNamespace(
            provision_gateway_catalog=AsyncMock(side_effect=GatewayCatalogError(
                "The gateway refused the model catalog request.",
            )),
            database=SimpleNamespace(sessions=Mock(side_effect=AssertionError("state read must not run"))),
            close=AsyncMock(),
        )
        with (
            patch("taskonaut.runtime.Runtime", return_value=runtime),
            patch("taskonaut.product_config.load_product_config", return_value=object()),
            patch.object(deployment.deployment_checks, "settings", lambda values: object()),
            self.assertRaises(deployment.InstallationError) as raised,
        ):
            await deployment.require_default_graph({})
        self.assertIn("refused", str(raised.exception))
        runtime.database.sessions.assert_not_called()
        runtime.close.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
