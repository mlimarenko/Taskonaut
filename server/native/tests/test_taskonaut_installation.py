import hashlib
import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from app.automation_webhook_auth import verify_webhook
from app.config import Settings as ProductSettings
from cryptography.fernet import Fernet
from fastapi import HTTPException
from pydantic import ValidationError

from taskonaut.deployment_config import (
    SECRET_NAMES,
    InstallationError,
    _configuration_scope,
    _scope_digest,
    configuration,
    new_state,
)
from taskonaut.install_config import prepare
from taskonaut.product_config import ProductConfigurationError, load_product_config
from taskonaut.product_start import create_application
from taskonaut.settings import Settings
from taskonaut.telemetry import RequestTracing


class TaskonautInstallationTests(unittest.TestCase):
    def environment(self):
        return {
            "TASKONAUT_PUBLIC_URL": "https://example.invalid",
            "TASKONAUT_DATABASE_URL": "postgresql://localhost/taskonaut",
            "OBJECT_STORAGE_BUCKET": "example",
            "TEMPORAL_ADDRESS": "localhost:7233",
            "TEMPORAL_NAMESPACE": "default",
            "TASKONAUT_BUILD_SHA": "a" * 40,
            "LITELLM_API_BASE": "https://example.invalid/v1",
            "LITELLM_API_KEY": "synthetic",
            "AGENT_MODEL": "example",
        }

    def prepare(self, **extra):
        return prepare(
            {**self.environment(), **extra}, image="example.invalid/taskonaut:latest",
            topology="standalone", temporal="external", secrets_from_env=False,
        )[0]

    def test_state_volume_fresh_and_explicit_existing(self):
        fresh = self.prepare()
        self.assertEqual(fresh["TASKONAUT_INSTALLATION_ID"], "taskonaut")
        self.assertEqual(fresh["COMPOSE_PROJECT_NAME"], "taskonaut-taskonaut")
        self.assertEqual(fresh["TASKONAUT_STATE_VOLUME"], "taskonaut-taskonaut_taskonaut-state")
        existing = self.prepare(COMPOSE_PROJECT_NAME="retained", TASKONAUT_STATE_VOLUME="retained-taskonaut-state")
        self.assertEqual(existing["COMPOSE_PROJECT_NAME"], "retained")
        self.assertEqual(existing["TASKONAUT_STATE_VOLUME"], "retained-taskonaut-state")
        with self.assertRaises(InstallationError):
            self.prepare(TASKONAUT_STATE_VOLUME="../invalid")

    def test_from_env_retains_the_explicit_receipt_origin_and_opt_out(self):
        self.assertEqual(self.prepare()["LITELLM_SPEND_RECOVERY_BASE"], "")
        origin = "https://receipts.example.invalid"
        values = self.prepare(LITELLM_SPEND_RECOVERY_BASE=origin, LITELLM_SPEND_RECOVERY_ENABLED="false")
        self.assertEqual(values["LITELLM_SPEND_RECOVERY_BASE"], origin)
        self.assertEqual(values["LITELLM_SPEND_RECOVERY_ENABLED"], "false")
        self.assertEqual(values["LITELLM_API_BASE"], self.environment()["LITELLM_API_BASE"])

    def test_bundled_services_own_database_and_object_storage(self):
        environment = dict(
            self.environment(),
            TASKONAUT_DATABASE_URL="postgresql://external.example/taskonaut",
            OBJECT_STORAGE_ENDPOINT="https://storage.example",
        )
        options = {"image": "example.invalid/taskonaut:latest", "topology": "standalone",
                   "temporal": "bundled", "secrets_from_env": True}
        values, overlay = prepare(environment, **options, bundled_services=True)
        self.assertIn("compose.bundled.yaml", values["COMPOSE_FILE"].split(":"))
        self.assertEqual(values["TASKONAUT_DATABASE_URL"].split("@")[1], "app-db:5432/taskonaut")
        self.assertTrue(values["TASKONAUT_DATABASE_URL"].startswith("postgresql://taskonaut:"))
        self.assertEqual(values["OBJECT_STORAGE_ENDPOINT"], "http://object-storage:7070")
        self.assertEqual(values["OBJECT_STORAGE_BUCKET"], "taskonaut")
        self.assertEqual(values["OBJECT_STORAGE_ACCESS_KEY_ID"], "taskonaut")
        self.assertEqual(len(values["TASKONAUT_DATABASE_PASSWORD"]), 48)
        self.assertEqual(len(values["TASKONAUT_OBJECT_STORAGE_PASSWORD"]), 48)
        self.assertEqual(values["OBJECT_STORAGE_SECRET_ACCESS_KEY"], values["TASKONAUT_OBJECT_STORAGE_PASSWORD"])
        forwarded = overlay["services"]["app"]["environment"]
        self.assertNotIn("TASKONAUT_DATABASE_URL", forwarded)
        self.assertNotIn("OBJECT_STORAGE_ACCESS_KEY_ID", forwarded)
        self.assertNotIn("OBJECT_STORAGE_SECRET_ACCESS_KEY", forwarded)
        with self.assertRaises(InstallationError):
            prepare({**environment, "TASKONAUT_DATABASE_PASSWORD": "not a password"}, **options,
                    bundled_services=True)

    def test_packaged_shell_uses_the_verified_image_and_only_its_project_volumes(self):
        image = "registry.example/runner@sha256:" + "1" * 64
        environment = dict(
            self.environment(), COMPOSE_PROJECT_NAME="example", AUTH_LOGIN_POLICY_BOOTSTRAP="local",
            TASKONAUT_RUNNER_IMAGE=image, TASKONAUT_RUNNER_STORAGE_ROOT="/srv/example/slot",
            TASKONAUT_RUNNER_METADATA=json.dumps({"source_sha": "a" * 40, "helpers_sha256": "b" * 64, "service_sha256": "c" * 64}),
        )
        options = {"image": "example/server", "topology": "split", "temporal": "external", "secrets_from_env": True}
        values, _ = prepare(environment, **options)
        slot, = json.loads(values["TASKONAUT_RUNNER_CAPACITY"])
        self.assertEqual((slot["image"], slot["source_sha"], slot["helpers_sha256"]), (image, "a" * 40, "b" * 64))
        for component in ("projects", "home", "downloads", "journal"):
            self.assertEqual(slot[f"{component}_id"], f"example-runner-{component}")
        self.assertIn("compose.runner.yaml", values["COMPOSE_FILE"].split(":"))
        with self.assertRaises(InstallationError):
            prepare(dict(environment, TASKONAUT_RUNNER_IDENTITY_TOKEN_FILE="/external/token"), **options)
        with self.assertRaises(InstallationError):
            prepare(environment, **{**options, "topology": "standalone"})

    def test_current_environment_and_fresh_queue(self):
        with patch.dict(os.environ, {"TASKONAUT_CORE": "pydantic"}, clear=True):
            product = ProductSettings(_env_file=None)
            self.assertEqual(product.taskonaut_core, "pydantic")
            self.assertEqual(product.temporal_task_queue, "taskonaut-original-v1")
            self.assertEqual(product.taskonaut_database_schema, "taskonaut")
            self.assertEqual(product.object_storage_prefix, "taskonaut")
            self.assertFalse(hasattr(product, "moyai_core"))
            native = Settings(_env_file=None)
            self.assertEqual(native.temporal_queue, "taskonaut-native-v1")
            self.assertTrue(native.sqlalchemy_url.endswith("/taskonaut.db"))
        with patch.dict(os.environ, {"TEMPORAL_TASK_QUEUE": "retained-taskonaut-v1", "TASKONAUT_DATABASE_URL": "sqlite+aiosqlite:///retained/taskonaut.db"}, clear=True):
            native = Settings(_env_file=None)
            self.assertEqual(native.temporal_queue, "retained-taskonaut-v1")
            self.assertEqual(native.sqlalchemy_url, "sqlite+aiosqlite:///retained/taskonaut.db")

    def test_explicit_canonical_schema_and_object_prefix(self):
        with patch.dict(os.environ, {"TASKONAUT_DATABASE_SCHEMA": "taskonaut_retained", "OBJECT_STORAGE_PREFIX": "taskonaut/retained"}, clear=True):
            settings = ProductSettings(_env_file=None)
            self.assertEqual(settings.taskonaut_database_schema, "taskonaut_retained")
            self.assertEqual(settings.object_storage_prefix, "taskonaut/retained")
        with (
            patch.dict(os.environ, {"TASKONAUT_DATABASE_SCHEMA": "moyai_retained"}, clear=True),
            self.assertRaises(ValidationError),
        ):
            ProductSettings(_env_file=None)
        self.assertEqual(load_product_config({}).native_object_prefix, "taskonaut")
        self.assertEqual(load_product_config({"TASKONAUT_NATIVE_OBJECT_PREFIX": "taskonaut/retained"}).native_object_prefix, "taskonaut/retained")
        with self.assertRaises(ProductConfigurationError):
            load_product_config({"TASKONAUT_NATIVE_OBJECT_PREFIX": "../unsafe"})

    def test_webhook_delivery_id_is_not_silently_discarded(self):
        headers = {"x-webhook-secret": "secret", "x-taskonaut-event-id": "event-1"}
        delivery, _, _ = verify_webhook("custom", b"secret", b"{}", headers)
        self.assertEqual(delivery, "custom:event-1")
        with self.assertRaises(HTTPException) as raised:
            verify_webhook("custom", b"secret", b"{}", {"x-webhook-secret": "secret", "x-moyai-event-id": "event-1"})
        self.assertEqual(raised.exception.status_code, 400)


class DeploymentConfigurationTests(unittest.TestCase):
    def test_scope_derivation_preserves_version_and_only_changes_origin(self):
        environment = self.environment(TASKONAUT_INSTALLATION_ID="taskonaut", TASKONAUT_TEMPORAL_MODE="bundled")
        state = {"version": 2, "product_schema": "taskonaut", "native_schema": "taskonaut_native"}
        _, original, _ = _configuration_scope(environment, state)
        _, target, _ = _configuration_scope(
            {**environment, "TASKONAUT_PUBLIC_URL": "https://target.invalid"}, state,
        )
        self.assertEqual({**original, "public_url": "https://target.invalid"}, target)
        self.assertEqual(_scope_digest(original), self.digest(original))
        self.assertEqual(original["scope_version"], 2)

    @staticmethod
    def digest(scope):
        return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()

    @staticmethod
    def environment(**extra):
        return {
            "TASKONAUT_DATABASE_URL": "postgresql://localhost/taskonaut",
            "OBJECT_STORAGE_BUCKET": "example",
            "TASKONAUT_PUBLIC_URL": "https://example.invalid",
            "TASKONAUT_BUILD_SHA": "a" * 40,
            "TEMPORAL_ADDRESS": "localhost:7233",
            "TEMPORAL_NAMESPACE": "taskonaut",
            **extra,
        }

    @staticmethod
    def secrets():
        return {name: "x" * 32 for name in SECRET_NAMES}

    @staticmethod
    def existing_environment():
        return {
            "TASKONAUT_PRODUCT_MODE": "existing", "TASKONAUT_RUNTIME_ROLE": "worker",
            "TASKONAUT_DATABASE_URL": "postgresql://localhost/retained",
            "TASKONAUT_DATABASE_SCHEMA": "taskonaut", "TASKONAUT_NATIVE_SCHEMA": "taskonaut_n",
            "TASKONAUT_SCHEMA_MODE": "verify", "TASKONAUT_NATIVE_SCHEMA_MODE": "verify",
            "TASKONAUT_DATABASE_INITIALIZE": "false", "TEMPORAL_ENABLED": "true",
            "TASKONAUT_SEPARATE_BROKER": "true", "TASKONAUT_COORDINATOR_HANDOFF": "true",
            "SESSION_SECRET": "x" * 32, "ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "TASKONAUT_NATIVE_ENCRYPTION_KEY": "y" * 32,
            "TASKONAUT_NATIVE_KEY_FORMAT": "sha256-text-fernet-v1",
            "TASKONAUT_NATIVE_OBJECT_FORMAT": "fernet-hmac-sha256-v1",
            "TASKONAUT_NATIVE_OBJECT_PREFIX": "taskonaut/native",
            "OBJECT_STORAGE_BUCKET": "example", "OBJECT_STORAGE_PREFIX": "taskonaut/product",
            "TEMPORAL_ADDRESS": "localhost:7233", "TEMPORAL_NAMESPACE": "taskonaut-taskonaut",
            "TASKONAUT_PUBLIC_URL": "https://example.invalid",
        }

    def test_native_api_requires_explicit_reporting_origin_and_dsn_file(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "dsn"
            path.write_text("http://fixture@receiver.fixture.svc:8000/42", encoding="ascii")
            origin = {"TASKONAUT_ERROR_REPORTING_ORIGIN": "http://receiver.fixture.svc:8000"}
            dsn_file = {"TASKONAUT_ERROR_REPORTING_DSN_FILE": str(path)}
            environment = {
                **self.existing_environment(), "DATA_DIR": directory, "TASKONAUT_RUNTIME_ROLE": "api",
                "TASKONAUT_NATIVE_TASK_QUEUE": "taskonaut-native-v1",
                "TASKONAUT_BUILD_SHA": "a" * 40, "TRACE_ENVIRONMENT": "dev",
                "OTEL_SERVICE_NAME": "taskonaut-api",
                "WORKSPACE_PASSWORD": Fernet.generate_key().decode(),
            }
            for options, enabled in (({}, False), (origin, False), (dsn_file, False), ({**origin, **dsn_file}, True)):
                app = create_application(load_product_config({**environment, **options}))
                request_tracing = next(m for m in app.user_middleware if m.cls is RequestTracing)
                self.assertEqual(callable(request_tracing.kwargs["report_internal_error"]), enabled)
            config = load_product_config({**environment, **origin, **dsn_file})
            self.assertEqual(
                (config.api_error_reporting.release, config.api_error_reporting.environment,
                 config.api_error_reporting.service),
                ("a" * 40, "dev", "taskonaut-api"),
            )
            coordinator = load_product_config({
                **environment, **origin, **dsn_file, "TASKONAUT_RUNTIME_ROLE": "coordinator",
            })
            self.assertIsNone(coordinator.api_error_reporting)

    def test_product_queue_default_matches_canonical_fresh_queue(self):
        environment = self.existing_environment()
        with self.assertRaises(ProductConfigurationError):
            load_product_config({**environment, "TASKONAUT_NATIVE_TASK_QUEUE": "taskonaut-original-v1"})
        accepted = load_product_config({**environment, "TASKONAUT_NATIVE_TASK_QUEUE": "taskonaut-native-v1"})
        self.assertEqual(accepted.native_task_queue, "taskonaut-native-v1")
        explicit = load_product_config({
            **environment, "TASKONAUT_NATIVE_TASK_QUEUE": "taskonaut-native-v1",
            "TEMPORAL_TASK_QUEUE": "taskonaut-original-v1",
        })
        self.assertEqual(explicit.native_task_queue, "taskonaut-native-v1")
        with self.assertRaises(ProductConfigurationError):
            load_product_config({
                **environment, "TASKONAUT_NATIVE_TASK_QUEUE": "taskonaut-original-v1",
                "TEMPORAL_TASK_QUEUE": "taskonaut-original-v1",
            })

    def test_fresh_standalone_configuration_uses_canonical_identities(self):
        values = configuration(self.environment(), None)
        self.assertEqual(values["TASKONAUT_INSTALLATION_ID"], "taskonaut")
        self.assertEqual(values["TASKONAUT_NATIVE_DATABASE_SCHEMA"], "taskonaut_native")
        self.assertNotIn("TASKONAUT_DATABASE_SCHEMA", values)
        self.assertEqual(values["OBJECT_STORAGE_PREFIX"], "taskonaut/product")
        self.assertEqual(values["TASKONAUT_NATIVE_OBJECT_PREFIX"], "taskonaut/native")
        self.assertEqual(values["TEMPORAL_TASK_QUEUE"], "taskonaut-native-v1")
        self.assertEqual(values["TASKONAUT_NATIVE_TASK_QUEUE"], "taskonaut-native-v1")

    def test_fresh_split_configuration_uses_canonical_schemas_and_queues(self):
        values = configuration(self.environment(TASKONAUT_INSTALL_TOPOLOGY="split"), None)
        self.assertEqual(values["TASKONAUT_DATABASE_SCHEMA"], "taskonaut")
        self.assertEqual(values["TASKONAUT_NATIVE_SCHEMA"], "taskonaut_native")
        self.assertEqual(values["TEMPORAL_TASK_QUEUE"], "taskonaut-original-v1")
        self.assertEqual(values["TASKONAUT_NATIVE_TASK_QUEUE"], "taskonaut-native-v1")

    def test_installation_id_accepts_nine_letters_and_rejects_ten(self):
        values = configuration(self.environment(TASKONAUT_INSTALLATION_ID="taskonaut"), None)
        self.assertEqual(values["TASKONAUT_INSTALLATION_ID"], "taskonaut")
        with self.assertRaises(InstallationError):
            configuration(self.environment(TASKONAUT_INSTALLATION_ID="taskonautx"), None)

    def test_fresh_bundled_namespace_uses_canonical_product_name(self):
        environment = self.environment(TASKONAUT_TEMPORAL_MODE="bundled")
        environment.pop("TEMPORAL_ADDRESS")
        environment.pop("TEMPORAL_NAMESPACE")
        values = configuration(environment, None)
        self.assertEqual(values["TEMPORAL_NAMESPACE"], "taskonaut-taskonaut")

    def test_restart_with_existing_state_keeps_scope_and_refuses_changes(self):
        environment = self.environment()
        values = configuration(environment, None)
        state = new_state(environment, values)
        restarted = configuration(environment, state)
        self.assertEqual(restarted["TASKONAUT_INSTALL_SCOPE"], state["scope"])
        self.assertEqual(restarted["TASKONAUT_NATIVE_DATABASE_SCHEMA"], "taskonaut_native")
        for field, value in (
            ("OBJECT_STORAGE_PREFIX", "other/product"),
            ("TASKONAUT_INSTALLATION_ID", "another"),
            ("TEMPORAL_NAMESPACE", "another-namespace"),
        ):
            with self.subTest(field=field), self.assertRaises(InstallationError):
                configuration({**environment, field: value}, state)

    def test_existing_v2_state_keeps_its_explicit_schemas(self):
        environment = self.environment(
            TASKONAUT_INSTALLATION_ID="retained", TASKONAUT_INSTALL_TOPOLOGY="split",
            TEMPORAL_NAMESPACE="retained-namespace",
        )
        scope = {
            "topology": "split", "installation": "retained",
            "database": "postgresql://localhost:5432/taskonaut",
            "product_schema": "taskonaut_retained", "native_schema": "taskonaut_retained_native",
            "bucket": "example", "endpoint": "", "region": "us-east-1",
            "product_prefix": "retained/product", "native_prefix": "retained/native",
            "temporal_address": "localhost:7233", "temporal_namespace": "retained-namespace",
            "public_url": "https://example.invalid", "scope_version": 2,
        }
        state = {
            "version": 2, "scope_protocol": 2,
            "product_schema": "taskonaut_retained", "native_schema": "taskonaut_retained_native",
            "scope": self.digest(scope), "secrets": self.secrets(), "phase": "initialized",
        }
        values = configuration(environment, state)
        self.assertEqual(values["TASKONAUT_DATABASE_SCHEMA"], "taskonaut_retained")
        self.assertEqual(values["TASKONAUT_NATIVE_SCHEMA"], "taskonaut_retained_native")
        self.assertEqual(values["TASKONAUT_NATIVE_DATABASE_SCHEMA"], "taskonaut_retained_native")


if __name__ == "__main__":
    unittest.main()
