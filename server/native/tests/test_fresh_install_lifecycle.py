"""Zero-cost fresh-install contract: initialize, financial carry, activation."""

import asyncio
import copy
import hashlib
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from datetime import datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import psycopg
from app.config import Settings as ProductSettings
from app.schema_migrations import SCHEMA_REVISION
from cryptography.fernet import Fernet

from taskonaut import deployment
from taskonaut import financial_carry as carry_module
from taskonaut.deployment_config import (
    InstallationError,
    configuration,
    preactivation_provisioning,
    read_state,
    validate_operating_budget,
    write_state,
)
from taskonaut.financial_carry import (
    MEMBERSHIP_COLUMNS,
    REQUEST_COLUMNS,
    REQUESTS,
    USAGE,
    USAGE_COLUMNS,
    _row_hash,
    expected_reference,
    sha256,
)
from taskonaut.inference_budget import (
    InferenceBudget,
    OperatingInferenceGrant,
    RouteTariff,
    grant_history_entry,
)
from taskonaut.product_config import load_product_config
from taskonaut.product_drain_models import BOOTSTRAP_FINGERPRINT

SINCE = "2026-11-06T09:30:12.701722+00:00"
BUILD = "a" * 40
BOOTSTRAP_ROW = (1, 0, True, "bootstrap", BOOTSTRAP_FINGERPRINT, None, None, None)
# The packaged carry Job cannot supply these: the persisted installation owns them.
STATE_SUPPLIED = (
    "TASKONAUT_PRODUCT_MODE", "TASKONAUT_RUNTIME_ROLE", "TASKONAUT_SCHEMA_MODE",
    "TASKONAUT_NATIVE_SCHEMA_MODE", "TASKONAUT_DATABASE_INITIALIZE", "TEMPORAL_ENABLED",
    "TASKONAUT_SEPARATE_BROKER", "TASKONAUT_COORDINATOR_HANDOFF",
    "SESSION_SECRET", "ENCRYPTION_KEY", "TASKONAUT_NATIVE_ENCRYPTION_KEY",
)


def budget(max_input=262144, request_bytes=65536, max_cost="10"):
    return InferenceBudget(
        output_limit=1024, max_input_tokens=max_input, request_bytes=request_bytes,
        max_cost_usd=Decimal(max_cost), since=datetime.fromisoformat(SINCE),
        tariffs=(RouteTariff(alias="terra", input_usd_per_million=Decimal("0.1"),
                             output_usd_per_million=Decimal("0.2")),),
    )


def grant_chain():
    original = budget(max_input=524288, request_bytes=131072)
    amended = budget()
    history = OperatingInferenceGrant(
        version=1, grant_id="grant-1", owner_reference="owner", acceptance_reference="accept-1",
        budget=original, budget_digest=original.digest,
        predecessor_budget=original, predecessor_digest=original.digest,
        predecessor_configuration_sha256="1" * 64, source_state_sha256="2" * 64,
        source_revision="a" * 40, target_revision="b" * 40,
    )
    current = OperatingInferenceGrant(
        version=1, grant_id="grant-1", owner_reference="owner", acceptance_reference="accept-2",
        budget=amended, budget_digest=amended.digest,
        predecessor_budget=original, predecessor_digest=original.digest,
        predecessor_configuration_sha256="3" * 64, source_state_sha256="4" * 64,
        source_revision="a" * 40, target_revision="b" * 40,
    )
    return current, [history]


def request_row(index, *, cost=None, reserved=None, status="completed"):
    values = {
        "id": f"req-{index}", "request_key": f"rk-{index}", "logical_key": f"lk-{index}",
        "session_id": "session", "turn_id": "turn", "actor_id": "actor",
        "authority_version": "v1", "authority_root_id": None, "authority_id": None,
        "model": "terra", "gateway_scope": "gateway", "key_hash": "k" * 64, "status": status,
        "gateway_id": f"gw-{index}", "cost_receipt_id": None, "receipt_key": f"receipt-{index}",
        "created_at": "2026-11-07T00:00:00+00:00", "finished_at": "2026-11-07T00:00:01+00:00",
        "cost_usd": cost, "cost_source": "provider" if cost else None,
        "reserved_usd": reserved, "budget_digest": None, "recovery_attempts": 0,
        "recovery_error": None, "next_attempt_at": None, "owner_pid": 1,
        "owner_started": "2026-11-07T00:00:00+00:00",
    }
    return [values[name] for name in REQUEST_COLUMNS]


def usage_row():
    values = {
        "id": "usage-1", "request_key": "rk-1", "session_id": "session", "turn_id": "turn",
        "actor_id": "actor", "model": "terra", "response_model": "terra", "provider": "litellm",
        "provider_request_id": "p1", "response_id": "r1", "provider_scope": "gateway",
        "operation": "generation", "receipt_key": "usage-receipt-1",
        "created_at": "2026-11-07T00:00:00+00:00", "finished_at": "2026-11-07T00:00:01+00:00",
        "provider_timestamp": "2026-11-07T00:00:01+00:00", "input_tokens": 10,
        "output_tokens": 10, "total_tokens": 20, "cache_read_tokens": None,
        "cache_write_tokens": None, "reasoning_tokens": None, "cost_usd": "0.02966675",
        "cost_status": "actual", "cost_source": "provider", "status": "completed",
        "coverage_error": None, "graph_run_id": None, "authority_root_id": None,
        "authority_id": None, "graph_revision": None, "graph_digest": None,
        "graph_node_id": None, "graph_visit": None, "graph_policy_digest": None,
        "graph_effort": None,
    }
    return [values[name] for name in USAGE_COLUMNS]


def manifest_document(target_database_identity):
    current, history = grant_chain()
    requests = [request_row(1, cost="0.02966675"), request_row(2, reserved="0.3158016", status="failed")]
    usage = [usage_row()]
    reference = expected_reference(
        current,
        [dict(zip(REQUEST_COLUMNS, row)) for row in requests],
        [dict(zip(USAGE_COLUMNS, row)) for row in usage],
    )
    source = {
        "revision": "a" * 40, "image": "registry/taskonaut@sha256:" + "c" * 64,
        "exported_at": "2026-11-10T10:00:00+00:00", "database_schema": "legacy_agents",
        "native_schema": "legacy_agents_native",
        "database_identity": "6" * 64,
        "grant_sha256": current.canonical_sha256,
        "grant_history_sha256": sha256([grant_history_entry(item) for item in history]),
    }
    source_receipt = {
        "manifest_sha256": "d" * 64,
        "state_sha256": "e" * 64,
        "source_revision": "4" * 40, "source_image": "registry/taskonaut@sha256:" + "5" * 64,
        "source_database_schema": "earlier_export",
        "source_native_schema": "earlier_export_native",
        "target_database_schema": source["database_schema"], "target_native_schema": source["native_schema"],
        "requests_count": len(requests), "usage_count": len(usage),
        "requests_sha256": _row_hash(REQUEST_COLUMNS, requests),
        "usage_sha256": _row_hash(USAGE_COLUMNS, usage),
        "settled_usd": "0", "reserved_usd": "0", "reference_json": "{}",
        "imported_at": "2026-11-10T10:00:00+00:00",
    }
    source_receipt["receipt_sha256"] = sha256(source_receipt)
    return {
        "version": 2,
        "source": source,
        "target": {
            "database_schema": "taskonaut", "native_schema": "taskonaut_native",
            "database_identity": target_database_identity,
        },
        "grant": current.model_dump(mode="json"),
        "grant_history": [grant_history_entry(item) for item in history],
        "reference": reference,
        "tables": {
            REQUESTS: {"columns": list(REQUEST_COLUMNS), "rows": requests},
            USAGE: {"columns": list(USAGE_COLUMNS), "rows": usage},
        },
        "totals": {
            "requests": 2, "usage": 1, "settled_usd": reference["settled_usd"],
            "reserved_usd": reference["open_reservations_usd"],
        },
        "carried": {
            "present": True,
            "source_receipt": source_receipt,
            "source_membership": {
                "columns": list(MEMBERSHIP_COLUMNS),
                "rows": [
                    [row[0], row[1], source_receipt["manifest_sha256"], json.dumps(
                        row, sort_keys=True, separators=(",", ":"),
                    )]
                    for row in requests
                ],
            },
            "absence": None,
            "request_ids": sorted(row[0] for row in requests),
            "count": len(requests),
            "requests_sha256": source_receipt["requests_sha256"],
        },
    }


def manifest_bytes(target_database_identity):
    return json.dumps(
        manifest_document(target_database_identity), sort_keys=True, separators=(",", ":"),
    ).encode()


def actual_identity(url):
    with psycopg.connect(url) as connection:
        system_identifier, database_oid = connection.execute(
            "SELECT (SELECT system_identifier FROM pg_catalog.pg_control_system()), "
            "(SELECT oid FROM pg_database WHERE datname = current_database())"
        ).fetchone()
    return sha256({"system_identifier": str(system_identifier), "database_oid": int(database_oid)})


_TEST_TMP = os.environ.get("TASKONAUT_TEST_TMP", "/data/tmp")


class FreshInstallConfigurationTests(unittest.TestCase):
    def environment(self, **extra):
        return {
            "TASKONAUT_INSTALLATION_ID": "taskonaut",
            "TASKONAUT_INSTALL_TOPOLOGY": "split",
            "TASKONAUT_DATABASE_URL": "postgresql://localhost/taskonaut",
            "TASKONAUT_DATABASE_SCHEMA": "taskonaut",
            "TASKONAUT_NATIVE_SCHEMA": "taskonaut_native",
            "TASKONAUT_NATIVE_DATABASE_SCHEMA": "taskonaut_native",
            "OBJECT_STORAGE_BUCKET": "fixture",
            "TASKONAUT_PUBLIC_URL": "https://example.invalid",
            "TEMPORAL_ADDRESS": "localhost:7233",
            "TEMPORAL_NAMESPACE": "taskonaut",
            "TASKONAUT_BUILD_SHA": BUILD,
            **extra,
        }

    def test_fresh_split_schema_pair_is_the_canonical_contract(self):
        values = configuration(self.environment(), None)
        self.assertEqual(values["TASKONAUT_DATABASE_SCHEMA"], "taskonaut")
        self.assertEqual(values["TASKONAUT_NATIVE_DATABASE_SCHEMA"], "taskonaut_native")
        self.assertEqual(values["TASKONAUT_NATIVE_SCHEMA"], "taskonaut_native")

    def test_default_derivation_appends_the_native_suffix(self):
        environment = self.environment()
        environment.pop("TASKONAUT_NATIVE_SCHEMA")
        environment.pop("TASKONAUT_NATIVE_DATABASE_SCHEMA")
        self.assertEqual(configuration(environment, None)["TASKONAUT_NATIVE_DATABASE_SCHEMA"], "taskonaut_native")
        renamed = {**environment, "TASKONAUT_INSTALLATION_ID": "demo"}
        self.assertEqual(configuration(renamed, None)["TASKONAUT_NATIVE_DATABASE_SCHEMA"], "taskonaut_demo_native")

    def test_disagreeing_native_schema_inputs_are_refused(self):
        with self.assertRaises(InstallationError):
            configuration(self.environment(TASKONAUT_NATIVE_SCHEMA="other_native"), None)
        with self.assertRaises(InstallationError):
            configuration(self.environment(TASKONAUT_NATIVE_SCHEMA="taskonaut_native",
                                           TASKONAUT_NATIVE_DATABASE_SCHEMA="taskonaut_n"), None)

    def test_preactivation_budget_needs_the_explicit_install_path(self):
        environment = self.environment(TASKONAUT_INFERENCE_BUDGET=json.dumps(budget().model_dump(mode="json")))
        with self.assertRaises(InstallationError):
            configuration(environment, None)
        with preactivation_provisioning():
            values = configuration(environment, None)
            self.assertEqual(
                json.loads(values["TASKONAUT_INFERENCE_BUDGET"]),
                budget().model_dump(mode="json"),
            )
        with preactivation_provisioning():
            with self.assertRaises(InstallationError):
                validate_operating_budget(budget(), {"phase": "initialized", "activation_pending": False})
            validate_operating_budget(budget(), {
                "phase": "initialized", "activation_pending": True, "upgrade": None,
            })

    def test_activation_requires_grant_and_carry_together(self):
        grant = {"grant_id": "g"}
        carry = {"manifest_sha256": "m"}
        with self.assertRaises(InstallationError):
            deployment.require_financial_state({"financial_carry_receipt": carry})
        with self.assertRaises(InstallationError):
            deployment.require_financial_state({"operating_inference_grant": grant})
        self.assertEqual(
            deployment.require_financial_state({"operating_inference_grant": grant,
                                                "financial_carry_receipt": carry}),
            (grant, carry),
        )
        self.assertEqual(deployment.require_financial_state({}), (None, None))

    def test_reserved_source_queue_defaults_to_the_installer_identity(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(ProductSettings(_env_file=None).temporal_task_queue, "taskonaut-original-v1")
        accepted = load_product_config({
            "TASKONAUT_PRODUCT_MODE": "existing", "TASKONAUT_RUNTIME_ROLE": "worker",
            "TASKONAUT_DATABASE_URL": "postgresql://localhost/taskonaut",
            "TASKONAUT_DATABASE_SCHEMA": "taskonaut", "TASKONAUT_NATIVE_SCHEMA": "taskonaut_native",
            "TASKONAUT_SCHEMA_MODE": "verify", "TASKONAUT_NATIVE_SCHEMA_MODE": "verify",
            "TASKONAUT_DATABASE_INITIALIZE": "false", "TEMPORAL_ENABLED": "true",
            "TASKONAUT_SEPARATE_BROKER": "true", "TASKONAUT_COORDINATOR_HANDOFF": "true",
            "SESSION_SECRET": "s" * 32, "ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "TASKONAUT_NATIVE_ENCRYPTION_KEY": "y" * 32,
            "TASKONAUT_NATIVE_KEY_FORMAT": "sha256-text-fernet-v1",
            "TASKONAUT_NATIVE_OBJECT_FORMAT": "fernet-hmac-sha256-v1",
            "TASKONAUT_NATIVE_OBJECT_PREFIX": "taskonaut/native",
            "TASKONAUT_NATIVE_TASK_QUEUE": "taskonaut-native-v1",
            "OBJECT_STORAGE_BUCKET": "fixture", "OBJECT_STORAGE_PREFIX": "taskonaut/product",
            "TEMPORAL_ADDRESS": "localhost:7233", "TEMPORAL_NAMESPACE": "taskonaut",
            "TASKONAUT_PUBLIC_URL": "https://example.invalid",
        })
        self.assertEqual(accepted.native_task_queue, "taskonaut-native-v1")


class FakeObjectStore:
    def __init__(self, settings, security):
        self.values = {}

    async def put(self, data):
        digest = hashlib.sha256(data).hexdigest()
        self.values[digest] = data
        return digest

    async def get(self, digest):
        return self.values[digest]


class GatewayHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"data": [{"id": "terra-model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


STATUS = {
    "generation": 0, "request_key": "bootstrap", "state": "drained", "paused": False,
    "counts": {"turns": 0, "effects": 0, "requests": 0},
    "workers": [{
        "pid": 4321, "backend_start": "2026-11-10T00:00:00+00:00",
        "source_policy": "a" * 64, "worker_policy": "b" * 64,
    }],
}


@unittest.skipUnless(os.environ.get("TASKONAUT_TEST_POSTGRES"), "isolated PostgreSQL DSN not provided")
class FreshInstallLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.url = os.environ["TASKONAUT_TEST_POSTGRES"]
        self.directory = tempfile.TemporaryDirectory(prefix="fresh-install-", dir=_TEST_TMP)
        self.addCleanup(self.directory.cleanup)
        with psycopg.connect(self.url, autocommit=True) as connection:
            for schema in ("taskonaut_native", "taskonaut"):
                connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), GatewayHandler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        current, _history = grant_chain()
        self.environment = {
            "DATA_DIR": self.directory.name,
            "TASKONAUT_INSTALLATION_ID": "taskonaut",
            "TASKONAUT_INSTALL_TOPOLOGY": "split",
            "TASKONAUT_PRODUCT_MODE": "existing",
            "TASKONAUT_RUNTIME_ROLE": "worker",
            "TASKONAUT_DATABASE_URL": self.url,
            "TASKONAUT_DATABASE_SCHEMA": "taskonaut",
            "TASKONAUT_NATIVE_SCHEMA": "taskonaut_native",
            "TASKONAUT_NATIVE_DATABASE_SCHEMA": "taskonaut_native",
            "TASKONAUT_SCHEMA_MODE": "verify",
            "TASKONAUT_NATIVE_SCHEMA_MODE": "verify",
            "TASKONAUT_DATABASE_INITIALIZE": "false",
            "TASKONAUT_PUBLIC_URL": "https://example.invalid",
            "OBJECT_STORAGE_BUCKET": "fixture",
            "OBJECT_STORAGE_PREFIX": "taskonaut/product",
            "TASKONAUT_NATIVE_OBJECT_PREFIX": "taskonaut/native",
            "TASKONAUT_NATIVE_KEY_FORMAT": "sha256-text-fernet-v1",
            "TASKONAUT_NATIVE_OBJECT_FORMAT": "fernet-hmac-sha256-v1",
            "TASKONAUT_NATIVE_TASK_QUEUE": "taskonaut-native-v1",
            "TEMPORAL_TASK_QUEUE": "taskonaut-original-v1",
            "TEMPORAL_ADDRESS": "127.0.0.1:7233",
            "TEMPORAL_NAMESPACE": "taskonaut",
            "TEMPORAL_ENABLED": "true",
            "TASKONAUT_SEPARATE_BROKER": "true",
            "TASKONAUT_COORDINATOR_HANDOFF": "true",
            "TASKONAUT_BUILD_SHA": BUILD,
            "TASKONAUT_ADMIN_LOGIN": "admin",
            "TASKONAUT_ADMIN_PASSWORD": "w" * 16,
            "SESSION_SECRET": "s" * 32,
            "ENCRYPTION_KEY": Fernet.generate_key().decode(),
            "TASKONAUT_NATIVE_ENCRYPTION_KEY": "n" * 32,
            "AUTH_LOGIN_POLICY_BOOTSTRAP": "local",
            "LITELLM_API_BASE": f"http://127.0.0.1:{self.server.server_address[1]}/v1",
            "LITELLM_API_KEY": "fixture-key",
            "TASKONAUT_MODEL": "terra",
            "TASKONAUT_MODEL_ROUTES": json.dumps([
                {"alias": "terra", "model": "terra-model", "transport": "litellm"},
            ]),
            "TASKONAUT_INFERENCE_BUDGET": json.dumps(current.budget.model_dump(mode="json")),
        }
        for target, attribute, replacement in (
            (deployment.deployment_checks, "ObjectStore", FakeObjectStore),
            (deployment.deployment_checks, "temporal", AsyncMock(return_value=object())),
            (deployment, "require_default_graph", AsyncMock(return_value=None)),
            (deployment, "health", AsyncMock(return_value=None)),
            (deployment, "control", AsyncMock(return_value=STATUS)),
            (deployment, "reconcile_control", AsyncMock(return_value=STATUS)),
        ):
            patcher = patch.object(target, attribute, replacement)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_cli(self, argv, *, environment=None, expect_error=False):
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, environment or self.environment, clear=True), \
                patch.object(sys, "argv", ["taskonaut", *argv]), \
                redirect_stdout(out), redirect_stderr(err):
            if expect_error:
                with self.assertRaises(SystemExit) as raised:
                    deployment.main()
                self.assertNotEqual(raised.exception.code, 0)
                return None
            deployment.main()
        return json.loads(out.getvalue())

    def prepare_upgrade_state(self, *, legacy_workspace_password: bool = False):
        state = read_state(self.environment)
        state["phase"] = "upgrading"
        state["upgrade"] = {
            "source": state["revision"], "target": state["revision"], "intent": "intent",
            "phase": "drained", "generation": 1, "drain_command": {"placeholder": True},
        }
        if legacy_workspace_password:
            state["secrets"]["WORKSPACE_PASSWORD"] = "legacy-shared-password"
            path = Path(self.directory.name) / "installation.json"
            path.write_text(json.dumps(state))
            path.chmod(0o600)
        else:
            write_state(self.environment, state)
        return state

    def upgrade_harness(self, verify_check=None):
        from contextlib import asynccontextmanager

        from taskonaut import deployment_bootstrap, deployment_guard

        events, seen = [], {}

        @asynccontextmanager
        async def unlocked(_values):
            yield

        @asynccontextmanager
        async def guard(*_args, **_kwargs):
            events.append("guard_enter")
            try:
                yield "taskonaut-baseline-v3"
            finally:
                events.append("guard_exit")

        async def verify(_values, *, upgrade_harness):
            self.assertTrue(upgrade_harness)
            seen["at_verify"] = list(events)
            if verify_check is not None:
                verify_check()
            events.append("verify")
            return {"app_schema": "verified"}

        stack = ExitStack()
        for target, name, value in (
            (deployment_guard, "recorded_upgrade_pause",
             lambda *_args, **_kwargs: SimpleNamespace(generation=1, fingerprint="a" * 64)),
            (deployment_guard, "split_guard", guard),
            (deployment_bootstrap, "installation_lock", unlocked),
            (deployment_bootstrap, "source_upgrade_state", lambda _values: "current"),
            (deployment_bootstrap, "verify", verify),
            (deployment.catalog_provisioning, "materialize", AsyncMock(return_value=None)),
        ):
            stack.enter_context(patch.object(target, name, value))
        return stack, events, seen

    def without_admin_credentials(self, **overrides):
        environment = {
            key: value for key, value in self.environment.items()
            if key not in {"TASKONAUT_ADMIN_LOGIN", "TASKONAUT_ADMIN_PASSWORD"}
        }
        environment.update(overrides)
        return environment

    def test_split_upgrade_seeds_the_first_local_administrator_before_verify(self):
        from taskonaut.security import check_password

        self.run_cli(["initialize"])
        self.install_carry()
        with psycopg.connect(self.url) as connection:
            connection.execute('DELETE FROM "taskonaut_native".taskonaut_users')
            connection.execute('DELETE FROM "taskonaut".users')
            connection.execute(
                'UPDATE "taskonaut".authentication_policy SET login_policy=\'both\' WHERE id=1',
            )
            connection.commit()
        self.prepare_upgrade_state(legacy_workspace_password=True)
        password = "n" * 20
        seen_rows = {}

        def verify_check():
            with psycopg.connect(self.url) as connection:
                seen_rows["rows"] = connection.execute(
                    'SELECT u.id, u.kind, u.email, n.username, n.role, n.enabled, n.auth_version, n.password '
                    'FROM "taskonaut".users u JOIN "taskonaut_native".taskonaut_users n ON n.id=u.id '
                    "WHERE u.kind='local'",
                ).fetchall()

        stack, events, seen = self.upgrade_harness(verify_check=verify_check)
        environment = self.without_admin_credentials(TASKONAUT_ADMIN_LOGIN="owner")
        with stack, patch.object(sys, "stdin", io.StringIO(password + "\n")):
            result = self.run_cli(["apply-upgrade", "--admin-password-stdin"], environment=environment)
        self.assertEqual(result, {"upgrade": "prepared", "revision": BUILD, "execution": "paused"})
        self.assertEqual(events, ["guard_enter", "verify", "guard_exit"])
        self.assertEqual(seen["at_verify"], ["guard_enter"])
        self.assertEqual(len(seen_rows["rows"]), 1)
        row = seen_rows["rows"][0]
        self.assertTrue(row[0].startswith("local:"))
        self.assertEqual((row[1], row[2], row[3], row[4], row[5], row[6]), (
            "local", "", "owner", "admin", True, 1,
        ))
        self.assertTrue(check_password(password, row[7]))
        with psycopg.connect(self.url) as connection:
            self.assertEqual(connection.execute(
                'SELECT login_policy FROM "taskonaut".authentication_policy WHERE id=1',
            ).fetchone()[0], "both")
            self.assertEqual(connection.execute(
                'SELECT count(*) FROM "taskonaut_native".taskonaut_users',
            ).fetchone()[0], 1)

    def test_split_upgrade_sso_only_transfers_legacy_grants_without_creating_an_account(self):
        from taskonaut import deployment_bootstrap

        self.run_cli(["initialize"])
        self.install_carry()
        with psycopg.connect(self.url) as connection:
            connection.execute('DELETE FROM "taskonaut_native".taskonaut_users')
            connection.execute('DELETE FROM "taskonaut".users')
            connection.execute(
                'UPDATE "taskonaut".authentication_policy SET login_policy=\'sso\' WHERE id=1',
            )
            connection.commit()
        state = self.prepare_upgrade_state(legacy_workspace_password=True)
        with self.assertRaisesRegex(deployment.InstallationError, "apply-upgrade without --verify-only"):
            asyncio.run(deployment.apply_upgrade(
                {}, copy.deepcopy(state),
                {"TASKONAUT_PRODUCT_MODE": "existing", "TASKONAUT_BUILD_SHA": BUILD},
                verify_only=True,
            ))
        stack, events, seen = self.upgrade_harness()
        transfer_seen = {}

        async def transfer(_db, _settings, previous):
            transfer_seen["previous"] = dict(previous)

        transfer = AsyncMock(side_effect=transfer)
        with stack, patch.object(deployment_bootstrap, "transfer_external_grants", transfer):
            result = self.run_cli(
                ["apply-upgrade"], environment=self.without_admin_credentials(),
            )
        self.assertEqual(result, {"upgrade": "prepared", "revision": BUILD, "execution": "paused"})
        self.assertEqual(events, ["guard_enter", "verify", "guard_exit"])
        self.assertEqual(seen["at_verify"], ["guard_enter"])
        transfer.assert_awaited_once()
        self.assertIn("WORKSPACE_PASSWORD", transfer_seen["previous"])
        with psycopg.connect(self.url) as connection:
            self.assertEqual(connection.execute(
                'SELECT count(*) FROM "taskonaut".users WHERE kind=\'local\'',
            ).fetchone()[0], 0)
            self.assertEqual(connection.execute(
                'SELECT count(*) FROM "taskonaut_native".taskonaut_users',
            ).fetchone()[0], 0)
            self.assertEqual(connection.execute(
                'SELECT login_policy FROM "taskonaut".authentication_policy WHERE id=1',
            ).fetchone()[0], "sso")
        self.assertNotIn("WORKSPACE_PASSWORD", read_state(self.environment)["secrets"])

    def test_split_upgrade_keeps_existing_local_accounts_unchanged(self):
        self.run_cli(["initialize"])
        self.install_carry()
        query = (
            'SELECT u.id, u.kind, u.email, u.name, u.created_at, u.updated_at, '
            'n.username, n.display_name, n.password, n.role, n.enabled, n.auth_version '
            'FROM "taskonaut".users u JOIN "taskonaut_native".taskonaut_users n ON n.id=u.id '
            "WHERE u.kind='local' ORDER BY u.id"
        )
        with psycopg.connect(self.url) as connection:
            before = connection.execute(query).fetchall()
        self.assertEqual(len(before), 1)
        self.prepare_upgrade_state(legacy_workspace_password=True)
        stack, events, _seen = self.upgrade_harness()
        environment = self.without_admin_credentials(
            TASKONAUT_ADMIN_LOGIN="replacement", TASKONAUT_ADMIN_PASSWORD="z" * 20,
        )
        with stack:
            result = self.run_cli(["apply-upgrade"], environment=environment)
        self.assertEqual(result, {"upgrade": "prepared", "revision": BUILD, "execution": "paused"})
        self.assertEqual(events, ["guard_enter", "verify", "guard_exit"])
        with psycopg.connect(self.url) as connection:
            self.assertEqual(connection.execute(query).fetchall(), before)
            self.assertEqual(connection.execute(
                'SELECT login_policy FROM "taskonaut".authentication_policy WHERE id=1',
            ).fetchone()[0], "local")

    def test_split_upgrade_without_legacy_marker_does_not_seed_an_administrator(self):
        from taskonaut import deployment_bootstrap

        self.run_cli(["initialize"])
        self.install_carry()
        with psycopg.connect(self.url) as connection:
            connection.execute('DELETE FROM "taskonaut_native".taskonaut_users')
            connection.execute('DELETE FROM "taskonaut".users')
            connection.execute(
                'UPDATE "taskonaut".authentication_policy SET login_policy=\'local\' WHERE id=1',
            )
            connection.commit()
        self.prepare_upgrade_state()
        stack, events, _seen = self.upgrade_harness()
        transfer = AsyncMock()
        with stack, patch.object(deployment_bootstrap, "transfer_external_grants", transfer):
            result = self.run_cli(
                ["apply-upgrade"], environment=self.without_admin_credentials(),
            )
        self.assertEqual(result, {"upgrade": "prepared", "revision": BUILD, "execution": "paused"})
        self.assertEqual(events, ["guard_enter", "verify", "guard_exit"])
        transfer.assert_not_awaited()
        with psycopg.connect(self.url) as connection:
            self.assertEqual(connection.execute(
                'SELECT count(*) FROM "taskonaut".users WHERE kind=\'local\'',
            ).fetchone()[0], 0)
            self.assertEqual(connection.execute(
                'SELECT count(*) FROM "taskonaut_native".taskonaut_users',
            ).fetchone()[0], 0)

    def install_arguments(self, manifest_path, manifest_digest, state_sha, **override):
        values = {
            "--manifest": manifest_path, "--manifest-sha256": manifest_digest,
            "--state-sha256": state_sha, "--source-image": "registry/taskonaut@sha256:" + "c" * 64,
            "--source-revision": "a" * 40, **override,
        }
        return [*pair for pair in values.items()]

    def marker(self):
        return Path(self.directory.name) / "ingress" / "ready"

    def count(self, table):
        with psycopg.connect(self.url) as connection:
            return connection.execute(
                f'SELECT count(*) FROM "taskonaut_native"."{table}"',
            ).fetchone()[0]

    def write_manifest(self):
        directory = tempfile.TemporaryDirectory(prefix="manifest-", dir=_TEST_TMP)
        self.addCleanup(directory.cleanup)
        raw = manifest_bytes(actual_identity(self.url))
        path = Path(directory.name) / "manifest.json"
        path.write_bytes(raw)
        return str(path), hashlib.sha256(raw).hexdigest()

    def packaged_environment(self):
        return {name: value for name, value in self.environment.items() if name not in STATE_SUPPLIED}

    def drain_rows(self):
        with psycopg.connect(self.url) as connection:
            return connection.execute(
                'SELECT id,generation,paused,request_key,request_fingerprint,owner_pid,owner_started,source_policy '
                'FROM "taskonaut_native".taskonaut_product_drain_state ORDER BY id',
            ).fetchall()

    def clear_drain_row(self):
        with psycopg.connect(self.url) as connection:
            connection.execute('DELETE FROM "taskonaut_native".taskonaut_product_drain_state')
            connection.commit()

    def put_drain_row(self, generation, paused, request_key, fingerprint):
        with psycopg.connect(self.url) as connection:
            connection.execute(
                'INSERT INTO "taskonaut_native".taskonaut_product_drain_state '
                '(id,generation,paused,request_key,request_fingerprint,requested_at,owner_pid,owner_started,source_policy) '
                "VALUES (1,%s,%s,%s,%s,'2026-11-10T00:00:00+00:00',NULL,NULL,NULL)",
                (generation, paused, request_key, fingerprint),
            )
            connection.commit()

    def unsettled_request(self, *, status):
        with psycopg.connect(self.url) as connection:
            connection.execute(
                f'INSERT INTO "taskonaut_native"."{REQUESTS}" '
                '("id","request_key","logical_key","session_id","turn_id","actor_id","authority_version",'
                '"model","gateway_scope","key_hash","status","created_at","cost_usd","cost_source",'
                '"reserved_usd","recovery_attempts","owner_pid","owner_started","receipt_key") '
                "VALUES ('probe-1','probe-rk-1','probe-lk-1','session','turn','actor','v1','terra','gateway',"
                "%s,%s,'2026-11-08T00:00:00+00:00',NULL,NULL,NULL,0,1,"
                "'2026-11-08T00:00:00+00:00','probe-receipt-1')",
                ("k" * 64, status),
            )
            connection.commit()

    def clear_requests(self):
        with psycopg.connect(self.url) as connection:
            connection.execute(f'DELETE FROM "taskonaut_native"."{REQUESTS}" WHERE id=%s', ("probe-1",))
            connection.commit()

    def control_observation(self):
        """Read the control row through the drain service's own session factory."""
        async def observe():
            from sqlalchemy.ext.asyncio import async_sessionmaker

            from taskonaut.postgres import create_engine
            from taskonaut.product_drain import ProductDrainService

            engine = create_engine(self.url, connect_args={"server_settings": {
                "search_path": '"taskonaut_native",pg_catalog',
            }})
            try:
                sessions = async_sessionmaker(engine, expire_on_commit=False)
                service = ProductDrainService(
                    sessions=lambda: sessions, authority=lambda: None,
                    native_schema="taskonaut_native", task_queue="taskonaut-native-v1",
                )
                status = await service.status()
                async with sessions() as db:
                    admitted = await service.admit(db)
                return status, admitted
            finally:
                await engine.dispose()

        return asyncio.run(observe())

    def require_role_bootstrap(self, role):
        """Drive the serving-role guard for one role's canonical configuration."""
        async def check(config):
            from sqlalchemy.ext.asyncio import async_sessionmaker

            from taskonaut.postgres import create_engine
            from taskonaut.product_drain import require_bootstrap_receipt

            engine = create_engine(config.database_url, connect_args={"server_settings": {
                "search_path": f'"{config.native_schema}",pg_catalog',
            }})
            try:
                await require_bootstrap_receipt(async_sessionmaker(engine, expire_on_commit=False))
            finally:
                await engine.dispose()

        with preactivation_provisioning():
            values = configuration(self.environment, read_state(self.environment), role=role)
        config = load_product_config(values)
        self.assertEqual(config.role, role)
        self.assertEqual((config.native_schema, config.native_task_queue),
                         ("taskonaut_native", "taskonaut-native-v1"))
        asyncio.run(check(config))

    def install_carry(self):
        manifest_path, manifest_digest = self.write_manifest()
        state_sha = hashlib.sha256(
            (Path(self.directory.name) / "installation.json").read_bytes(),
        ).hexdigest()
        result = self.run_cli([
            "install-financial-state",
            *self.install_arguments(manifest_path, manifest_digest, state_sha),
        ])
        self.assertEqual(result["financial_carry"], "installed")
        return manifest_path, manifest_digest, state_sha

    def test_initialize_seeds_the_closed_preactivation_control_state(self):
        result = self.run_cli(["initialize"])
        self.assertEqual(result["installation"], "initialized")
        self.assertEqual(self.drain_rows(), [BOOTSTRAP_ROW])
        status, admitted = self.control_observation()
        self.assertFalse(admitted)
        self.assertEqual((status["generation"], status["request_key"], status["state"]),
                         (0, "bootstrap", "drained"))
        self.assertEqual(status["request_fingerprint"], BOOTSTRAP_FINGERPRINT)
        self.assertFalse(any(status["counts"].values()))
        self.assertFalse(self.marker().exists())
        self.run_cli(["initialize"])
        self.assertEqual(self.drain_rows(), [BOOTSTRAP_ROW])
        for role in ("api", "coordinator", "broker", "worker"):
            self.require_role_bootstrap(role)

    def test_receipted_schema_refuses_a_changed_catalog_listing_default(self):
        from taskonaut.postgres import create_engine
        from taskonaut.product_schema import ProductSchemaError, verify_product_schema

        self.run_cli(["initialize"])

        async def verify():
            engine = create_engine(self.url)
            try:
                await verify_product_schema(engine, schema="taskonaut_native")
            finally:
                await engine.dispose()

        asyncio.run(verify())
        with psycopg.connect(self.url) as connection:
            connection.execute(
                'ALTER TABLE "taskonaut_native".taskonaut_agent_graph_publications '
                'ALTER COLUMN listed SET DEFAULT false',
            )
        with self.assertRaisesRegex(ProductSchemaError, "default differs: taskonaut_agent_graph_publications.listed"):
            asyncio.run(verify())

    def test_first_graph_authenticates_before_any_role_starts(self):
        self.environment.pop("TASKONAUT_INFERENCE_BUDGET")
        self.run_cli(["initialize"])
        command = ["install-first-graph", "--model", "terra", "--login", "admin", "--password-stdin"]
        with patch.object(sys, "stdin", io.StringIO(self.environment["TASKONAUT_ADMIN_PASSWORD"] + "\n")):
            result = self.run_cli(command)
        self.assertEqual(result["graph"], {"id": "universal-default", "revision": 1})
        self.assertEqual(result["model_execution"], "not_requested")
        self.assertFalse(self.marker().exists())
        self.assertEqual(self.drain_rows(), [BOOTSTRAP_ROW])
        with patch.object(sys, "stdin", io.StringIO(self.environment["TASKONAUT_ADMIN_PASSWORD"] + "\n")):
            self.run_cli(command, expect_error=True)

    def test_financial_carry_reads_the_persisted_installation(self):
        self.run_cli(["initialize"])
        manifest_path, manifest_digest = self.write_manifest()
        state_sha = hashlib.sha256(
            (Path(self.directory.name) / "installation.json").read_bytes(),
        ).hexdigest()
        packaged = self.packaged_environment()
        result = self.run_cli(
            ["install-financial-state", *self.install_arguments(manifest_path, manifest_digest, state_sha)],
            environment=packaged,
        )
        self.assertEqual(result["financial_carry"], "installed")
        self.assertEqual((self.count(REQUESTS), self.count(USAGE)), (2, 1))
        self.assertEqual(self.count("taskonaut_financial_carry_receipt"), 1)
        state = read_state(self.environment)
        self.assertIsNotNone(state["operating_inference_grant"])
        self.assertEqual(state["financial_carry_receipt"]["manifest_sha256"], manifest_digest)

    def test_financial_carry_refuses_a_conflicting_schema_pin(self):
        self.run_cli(["initialize"])
        manifest_path, manifest_digest = self.write_manifest()
        state_sha = hashlib.sha256(
            (Path(self.directory.name) / "installation.json").read_bytes(),
        ).hexdigest()
        self.run_cli(
            ["install-financial-state", *self.install_arguments(manifest_path, manifest_digest, state_sha)],
            environment={**self.packaged_environment(), "TASKONAUT_NATIVE_SCHEMA": "taskonaut_other"},
            expect_error=True,
        )
        self.assertIsNone(read_state(self.environment).get("operating_inference_grant"))
        with psycopg.connect(self.url) as connection:
            self.assertIsNone(connection.execute(
                "SELECT to_regclass('taskonaut_native.taskonaut_financial_carry_receipt')",
            ).fetchone()[0])

    def test_namespace_pre_step_runs_with_the_configured_since_budget(self):
        calls = []

        class WorkflowService:
            async def describe_namespace(self, request):
                calls.append("describe")

        with patch("temporalio.client.Client.connect",
                   new=AsyncMock(return_value=SimpleNamespace(workflow_service=WorkflowService()))):
            result = self.run_cli(["namespace"], environment={
                **self.environment, "TASKONAUT_TEMPORAL_MODE": "bundled",
            })
        self.assertEqual(result, {"temporal_namespace": "ready"})
        self.assertEqual(calls, ["describe"])
        self.assertIsNone(read_state(self.environment))

    def test_recover_maintenance_bootstrap_restores_only_the_control_row(self):
        self.run_cli(["initialize"])
        _manifest_path, manifest_digest, _state_sha = self.install_carry()
        before = copy.deepcopy(read_state(self.environment))
        state_bytes = (Path(self.directory.name) / "installation.json").read_bytes()
        self.clear_drain_row()
        self.assertEqual(self.drain_rows(), [])

        packaged = self.packaged_environment()
        seeded = self.run_cli(["recover-maintenance-bootstrap"], environment=packaged)
        self.assertEqual(seeded["maintenance_bootstrap"], "seeded")
        self.assertEqual((seeded["previous_revision"], seeded["revision"]), (BUILD, BUILD))
        self.assertEqual(self.drain_rows(), [BOOTSTRAP_ROW])
        self.assertEqual(read_state(self.environment), before)
        self.assertEqual((Path(self.directory.name) / "installation.json").read_bytes(), state_bytes)
        self.assertEqual((self.count(REQUESTS), self.count(USAGE)), (2, 1))
        self.assertEqual(self.count("taskonaut_financial_carry_receipt"), 1)
        self.assertFalse(self.marker().exists())

        again = self.run_cli(["recover-maintenance-bootstrap"], environment=packaged)
        self.assertEqual(again["maintenance_bootstrap"], "already_seeded")
        self.assertEqual(self.drain_rows(), [BOOTSTRAP_ROW])
        self.assertEqual(read_state(self.environment), before)

        self.clear_drain_row()
        self.put_drain_row(4, False, "worker:other", "0" * 64)
        self.run_cli(["recover-maintenance-bootstrap"], environment=packaged, expect_error=True)
        self.assertEqual(self.drain_rows(), [(1, 4, False, "worker:other", "0" * 64, None, None, None)])

        self.clear_drain_row()
        self.marker().parent.mkdir(parents=True, exist_ok=True)
        self.marker().write_text("open\n")
        self.run_cli(["recover-maintenance-bootstrap"], environment=packaged, expect_error=True)
        self.assertEqual(self.drain_rows(), [])
        self.marker().unlink()

        self.unsettled_request(status="dispatching")
        self.run_cli(["recover-maintenance-bootstrap"], environment=packaged, expect_error=True)
        self.assertEqual(self.drain_rows(), [])
        self.clear_requests()
        self.assertEqual(self.run_cli(
            ["recover-maintenance-bootstrap"], environment=packaged,
        )["maintenance_bootstrap"], "seeded")

        with psycopg.connect(self.url) as connection:
            connection.execute(
                'DELETE FROM "taskonaut_native"."taskonaut_product_drain_state" WHERE id=1',
            )
            connection.execute(
                'INSERT INTO "taskonaut_native"."taskonaut_product_drain_state" '
                '(id,generation,paused,request_key,request_fingerprint,requested_at) '
                "VALUES (1,0,true,'worker:stale',%s,'2026-11-10T00:00:00+00:00')",
                (BOOTSTRAP_FINGERPRINT,),
            )
            connection.commit()
        self.run_cli(["recover-maintenance-bootstrap"], environment=packaged, expect_error=True)
        self.assertEqual(len(self.drain_rows()), 1)
        self.assertEqual(read_state(self.environment)["financial_carry_receipt"]["manifest_sha256"],
                         manifest_digest)

    def test_recover_records_the_verifying_image_before_activation(self):
        self.run_cli(["initialize"])
        _manifest_path, manifest_digest, _state_sha = self.install_carry()
        self.clear_drain_row()
        next_revision = "b" * 40
        environment = {**self.environment, "TASKONAUT_BUILD_SHA": next_revision}
        recovery = self.run_cli(["recover-maintenance-bootstrap"], environment=environment)
        self.assertEqual((recovery["previous_revision"], recovery["revision"]), (BUILD, next_revision))
        state = read_state(self.environment)
        self.assertEqual(state["revision"], next_revision)
        self.assertTrue(state["activation_pending"])
        self.assertEqual(state["financial_carry_receipt"]["manifest_sha256"], manifest_digest)
        self.assertIsNotNone(state["operating_inference_grant"])
        self.assertEqual(self.drain_rows(), [BOOTSTRAP_ROW])
        self.assertEqual((self.count(REQUESTS), self.count(USAGE)), (2, 1))
        self.assertFalse(self.marker().exists())

        self.run_cli(["ready"], environment=environment, expect_error=True)
        self.assertFalse(self.marker().exists())
        activated = self.run_cli(["activate"], environment=environment)
        self.assertEqual(activated["installation"], "active")
        self.assertTrue(self.marker().is_file())
        self.assertFalse(read_state(self.environment)["activation_pending"])

    def test_initialize_carry_activate_and_post_activation_usage(self):
        result = self.run_cli(["initialize"])
        self.assertEqual(result["installation"], "initialized")
        state = read_state(self.environment)
        self.assertEqual(state["native_schema"], "taskonaut_native")
        self.assertEqual(state["phase"], "initialized")
        self.assertTrue(state["activation_pending"])
        self.assertFalse(self.marker().exists())
        with psycopg.connect(self.url) as connection:
            self.assertEqual(connection.execute(
                'SELECT version FROM "taskonaut_native".taskonaut_schema_versions',
            ).fetchone()[0], "taskonaut-baseline-v3")
            self.assertEqual(connection.execute(
                'SELECT revision,dirty FROM "taskonaut".schema_state',
            ).fetchone(), (SCHEMA_REVISION, 0))
        self.run_cli(["ready"], expect_error=True)
        self.assertFalse(self.marker().exists())

        manifest_path, manifest_digest = self.write_manifest()
        state_sha = hashlib.sha256((Path(self.directory.name) / "installation.json").read_bytes()).hexdigest()
        arguments = self.install_arguments(manifest_path, manifest_digest, state_sha)
        with patch.object(carry_module, "write_state", side_effect=RuntimeError("state write failed")):
            self.run_cli(["install-financial-state", *arguments], expect_error=True)
        self.assertIsNone(read_state(self.environment).get("operating_inference_grant"))
        self.assertEqual((self.count(REQUESTS), self.count(USAGE)), (2, 1))
        self.assertEqual(self.count("taskonaut_financial_carry_receipt"), 1)
        installed = self.run_cli(["install-financial-state", *arguments])
        self.assertEqual(installed["financial_carry"], "installed")
        self.assertEqual((self.count(REQUESTS), self.count(USAGE)), (2, 1))
        self.assertFalse(self.marker().exists())

        with psycopg.connect(self.url) as connection:
            receipt_hash = connection.execute(
                'SELECT receipt_sha256 FROM "taskonaut_native"."taskonaut_financial_carry_receipt"',
            ).fetchone()[0]
            connection.execute(
                'UPDATE "taskonaut_native"."taskonaut_financial_carry_receipt" SET receipt_sha256=%s',
                ("0" * 64,),
            )
            connection.commit()
        self.run_cli(["activate"], expect_error=True)
        self.assertFalse(self.marker().exists())
        with psycopg.connect(self.url) as connection:
            connection.execute(
                'UPDATE "taskonaut_native"."taskonaut_financial_carry_receipt" SET receipt_sha256=%s',
                (receipt_hash,),
            )
            connection.commit()

        intact = copy.deepcopy(read_state(self.environment))
        without_carry = {key: value for key, value in intact.items() if key != "financial_carry_receipt"}
        write_state(self.environment, without_carry)
        self.run_cli(["activate"], expect_error=True)
        self.assertFalse(self.marker().exists())
        without_grant = {key: value for key, value in intact.items() if key != "operating_inference_grant"}
        write_state(self.environment, without_grant)
        self.run_cli(["activate"], expect_error=True)
        self.assertFalse(self.marker().exists())
        write_state(self.environment, intact)

        result = self.run_cli(["activate"])
        self.assertEqual(result["installation"], "active")
        self.assertTrue(self.marker().is_file())
        self.assertFalse(read_state(self.environment)["activation_pending"])

        with psycopg.connect(self.url) as connection:
            connection.execute(
                f'INSERT INTO "taskonaut_native"."{REQUESTS}" '
                '("id","request_key","logical_key","session_id","turn_id","actor_id","authority_version",'
                '"model","gateway_scope","key_hash","status","created_at","cost_usd","cost_source",'
                '"reserved_usd","recovery_attempts","owner_pid","owner_started","receipt_key") '
                "VALUES ('new-1','new-rk-1','new-lk-1','session','turn','actor','v1','terra','gateway',"
                "%s,'completed','2026-11-08T00:00:00+00:00','0.05','provider','0.05',0,1,"
                "'2026-11-08T00:00:00+00:00','new-receipt-1')",
                ("k" * 64,),
            )
            connection.commit()
        self.assertEqual(self.count(REQUESTS), 3)
        with psycopg.connect(self.url) as connection:
            self.assertEqual(connection.execute(
                'SELECT requests_count,usage_count FROM "taskonaut_native"."taskonaut_financial_carry_receipt"',
            ).fetchone(), (2, 1))
            self.assertEqual(connection.execute(
                'SELECT cost_usd FROM "taskonaut_native"."taskonaut_product_inference_requests" WHERE id=%s',
                ("req-1",),
            ).fetchone()[0], "0.02966675")
        self.assertTrue(deployment.validate_configuration(self.environment))
        self.assertEqual(self.run_cli(["activate"])["installation"], "active")
        self.assertTrue(self.marker().is_file())
        checked = self.run_cli(["check"])
        self.assertEqual(checked["model_execution"], "not_checked")

    def test_activation_refuses_database_carry_missing_from_the_installation_file(self):
        self.run_cli(["initialize"])
        manifest_path, manifest_digest = self.write_manifest()
        state_sha = hashlib.sha256((Path(self.directory.name) / "installation.json").read_bytes()).hexdigest()
        arguments = self.install_arguments(manifest_path, manifest_digest, state_sha)
        with patch.object(carry_module, "write_state", side_effect=RuntimeError("state write failed")):
            self.run_cli(["install-financial-state", *arguments], expect_error=True)
        self.assertIsNone(read_state(self.environment).get("financial_carry_receipt"))
        self.assertEqual(self.count("taskonaut_financial_carry_receipt"), 1)
        without_budget = {
            name: value for name, value in self.environment.items()
            if name != "TASKONAUT_INFERENCE_BUDGET"
        }
        self.run_cli(["activate"], environment=without_budget, expect_error=True)
        self.assertFalse(self.marker().exists())
        installed = self.run_cli(["install-financial-state", *arguments])
        self.assertEqual(installed["financial_carry"], "installed")
        self.assertIsNotNone(read_state(self.environment).get("financial_carry_receipt"))
        with psycopg.connect(self.url) as installer:
            installer.execute("SELECT pg_advisory_lock(hashtextextended(%s,0))",
                              ("taskonaut-install:taskonaut_native",))
            self.run_cli(["activate"], expect_error=True)
            self.assertFalse(self.marker().exists())
            self.assertEqual(self.drain_rows(), [BOOTSTRAP_ROW])
        activated = self.run_cli(["activate"])
        self.assertEqual(activated["installation"], "active")
        self.assertTrue(self.marker().is_file())

    def test_activation_refuses_an_unreceipted_ledger_even_without_pending_requests(self):
        self.environment.pop("TASKONAUT_INFERENCE_BUDGET")
        self.run_cli(["initialize"])
        self.unsettled_request(status="completed")
        self.assertEqual(self.count(REQUESTS), 1)
        self.assertEqual(self.drain_rows(), [BOOTSTRAP_ROW])
        self.run_cli(["activate"], expect_error=True)
        self.assertFalse(self.marker().exists())
        self.assertTrue(read_state(self.environment)["activation_pending"])
        self.assertEqual(self.count(REQUESTS), 1)

    def test_financial_command_negatives_fail_before_mutation(self):
        self.run_cli(["initialize"])
        manifest_path, manifest_digest = self.write_manifest()
        state_sha = hashlib.sha256((Path(self.directory.name) / "installation.json").read_bytes()).hexdigest()
        self.run_cli(
            ["install-financial-state",
             *self.install_arguments(manifest_path, manifest_digest, state_sha,
                                     **{"--source-revision": "b" * 40})],
            expect_error=True,
        )
        self.run_cli(
            ["install-financial-state",
             *self.install_arguments(manifest_path, "0" * 64, state_sha)],
            expect_error=True,
        )
        self.run_cli(
            ["install-financial-state",
             *self.install_arguments("/nonexistent/manifest.json", manifest_digest, state_sha)],
            expect_error=True,
        )
        wrong_budget = json.dumps(budget(max_cost="9").model_dump(mode="json"))
        self.run_cli(
            ["install-financial-state", *self.install_arguments(manifest_path, manifest_digest, state_sha)],
            environment={**self.environment, "TASKONAUT_INFERENCE_BUDGET": wrong_budget},
            expect_error=True,
        )
        self.assertIsNone(read_state(self.environment).get("operating_inference_grant"))
        with psycopg.connect(self.url) as connection:
            self.assertIsNone(connection.execute(
                "SELECT to_regclass('taskonaut_native.taskonaut_financial_carry_receipt')",
            ).fetchone()[0])


if __name__ == "__main__":
    unittest.main()
