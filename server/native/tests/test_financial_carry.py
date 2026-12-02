"""Zero-cost financial carry validation and crash-boundary tests."""

import json
import os
import tempfile
import unittest
import uuid
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import psycopg
from sqlalchemy import text

from taskonaut.financial_carry import (
    REQUEST_COLUMNS,
    REQUESTS,
    USAGE,
    USAGE_COLUMNS,
    bind_carried_request_membership,
    carried_request_ids,
    expected_reference,
    install_financial_state,
    load_manifest,
    sha256,
    validate_document,
    verify_activation_carry,
)
from taskonaut.inference_budget import (
    InferenceBudget,
    OperatingInferenceGrant,
    RouteTariff,
    grant_history_entry,
)
from taskonaut.postgres import create_engine
from taskonaut.deployment_config import InstallationError
from taskonaut.product_schema import provision_product_schema

SINCE = "2026-11-06T09:30:12.701722+00:00"


def budget(alias="terra", max_input=524288, request_bytes=131072, max_cost="10"):
    return InferenceBudget(
        output_limit=1024, max_input_tokens=max_input, request_bytes=request_bytes,
        max_cost_usd=Decimal(max_cost), since=__import__("datetime").datetime.fromisoformat(SINCE),
        tariffs=(RouteTariff(alias=alias, input_usd_per_million=Decimal("0.1"),
                             output_usd_per_million=Decimal("0.2")),),
    )


def grant_chain():
    original_budget = budget()
    amended_budget = budget(max_input=262144, request_bytes=65536, max_cost="10")
    original = OperatingInferenceGrant(
        version=1, grant_id="grant-1", owner_reference="owner", acceptance_reference="accept-1",
        budget=original_budget, budget_digest=original_budget.digest,
        predecessor_budget=original_budget, predecessor_digest=original_budget.digest,
        predecessor_configuration_sha256="1" * 64, source_state_sha256="2" * 64,
        source_revision="a" * 40, target_revision="b" * 40,
    )
    current = OperatingInferenceGrant(
        version=1, grant_id="grant-1", owner_reference="owner", acceptance_reference="accept-2",
        budget=amended_budget, budget_digest=amended_budget.digest,
        predecessor_budget=original_budget, predecessor_digest=original_budget.digest,
        predecessor_configuration_sha256="3" * 64, source_state_sha256="4" * 64,
        source_revision="a" * 40, target_revision="b" * 40,
    )
    return current, [original]


def request_row(index, *, cost=None, reserved=None, status="settled"):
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
        "cost_status": "actual", "cost_source": "provider", "status": "settled",
        "coverage_error": None, "graph_run_id": None, "authority_root_id": None,
        "authority_id": None, "graph_revision": None, "graph_digest": None,
        "graph_node_id": None, "graph_visit": None, "graph_policy_digest": None,
        "graph_effort": None,
    }
    return [values[name] for name in USAGE_COLUMNS]


def document():
    current, history = grant_chain()
    requests_rows = [
        request_row(1, cost="0.02966675"),
        request_row(2, reserved="0.3158016", status="failed"),
    ]
    usage_rows = [usage_row()]
    request_dicts = [dict(zip(REQUEST_COLUMNS, row)) for row in requests_rows]
    usage_dicts = [dict(zip(USAGE_COLUMNS, row)) for row in usage_rows]
    reference = expected_reference(current, request_dicts, usage_dicts)
    return {
        "version": 1,
        "source": {
            "revision": "a" * 40, "image": "registry/taskonaut@sha256:" + "c" * 64,
            "exported_at": "2026-11-10T10:00:00+00:00", "database_schema": "moyai_agents",
            "native_schema": "moyai_agents_n", "grant_sha256": current.canonical_sha256,
            "grant_history_sha256": sha256([grant_history_entry(item) for item in history]),
        },
        "target": {"database_schema": "taskonaut", "native_schema": "taskonaut_native"},
        "grant": current.model_dump(mode="json"),
        "grant_history": [grant_history_entry(item) for item in history],
        "reference": reference,
        "tables": {
            REQUESTS: {"columns": list(REQUEST_COLUMNS), "rows": requests_rows},
            USAGE: {"columns": list(USAGE_COLUMNS), "rows": usage_rows},
        },
        "totals": {
            "requests": 2, "usage": 1, "settled_usd": reference["settled_usd"],
            "reserved_usd": reference["open_reservations_usd"],
        },
    }


class ManifestValidationTests(unittest.TestCase):
    def test_valid_amended_chain_is_accepted(self):
        manifest = validate_document(document(), sha256(document()))
        self.assertEqual(manifest.grant.grant_id, "grant-1")
        self.assertEqual(len(manifest.history), 1)

    def test_changed_grant_or_history_is_refused(self):
        for mutate in (
            lambda doc: doc["grant"].__setitem__("grant_id", "new-id"),
            lambda doc: doc["grant_history"][0].__setitem__("grant_sha256", "0" * 64),
            lambda doc: doc["grant"].__setitem__("budget_digest", "0" * 64),
        ):
            changed = document()
            mutate(changed)
            with self.assertRaises(Exception):
                validate_document(changed, sha256(changed))

    def test_duplicate_dispatch_and_false_source_are_refused(self):
        duplicate = document()
        duplicate["tables"][REQUESTS]["rows"].append(duplicate["tables"][REQUESTS]["rows"][0])
        duplicate["totals"]["requests"] = 3
        with self.assertRaises(Exception):
            validate_document(duplicate, sha256(duplicate))
        dispatching = document()
        dispatching["tables"][REQUESTS]["rows"][0][REQUEST_COLUMNS.index("status")] = "dispatching"
        with self.assertRaises(Exception):
            validate_document(dispatching, sha256(dispatching))
        false_source = document()
        false_source["source"]["database_schema"] = "taskonaut"
        false_source["source"]["native_schema"] = "taskonaut_native"
        with self.assertRaises(Exception):
            validate_document(false_source, sha256(false_source))

    def test_wrong_totals_and_digest_are_refused(self):
        wrong = document()
        wrong["totals"]["settled_usd"] = "0"
        with self.assertRaises(Exception):
            validate_document(wrong, sha256(wrong))
        try:
            load_manifest("/nonexistent", "0" * 64)
        except Exception:
            pass
        else:
            self.fail("missing manifest accepted")


def _state(environment, native="taskonaut_native"):
    path = Path(environment["DATA_DIR"]) / "installation.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "version": 2, "scope_protocol": 2, "product_schema": "taskonaut",
        "native_schema": native, "scope": "s" * 64,
        "secrets": {name: "x" * 32 for name in (
            "WORKSPACE_PASSWORD", "SESSION_SECRET", "ENCRYPTION_KEY", "TASKONAUT_NATIVE_ENCRYPTION_KEY")},
        "phase": "initialized", "revision": "c" * 40, "activation_pending": True,
    }, sort_keys=True))
    path.chmod(0o600)


_TEST_TMP = os.environ.get("TASKONAUT_TEST_TMP", "/data/tmp")


@unittest.skipUnless(os.environ.get("TASKONAUT_TEST_POSTGRES"), "isolated PostgreSQL DSN not provided")
class PostgresCarryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.url = os.environ["TASKONAUT_TEST_POSTGRES"]
        self.directory = tempfile.TemporaryDirectory(prefix="financial-carry-", dir=_TEST_TMP)
        self.addCleanup(self.directory.cleanup)
        self.environment = {"DATA_DIR": self.directory.name}
        _state(self.environment)
        with psycopg.connect(self.url) as connection:
            connection.execute('DROP SCHEMA IF EXISTS "taskonaut_native" CASCADE')
            connection.execute('DROP SCHEMA IF EXISTS "taskonaut" CASCADE')
            connection.execute('CREATE SCHEMA "taskonaut"')
            connection.commit()
        self.engine = create_engine(self.url)
        self.addCleanup(self._dispose)
        await provision_product_schema(self.engine, schema="taskonaut_native", source_schema="taskonaut")

    async def _dispose(self):
        await self.engine.dispose()

    async def test_membership_is_receipt_bound_and_fails_closed(self):
        from taskonaut import financial_carry as module

        manifest = validate_document(document(), sha256(document()))
        state_sha = module._state_sha256(self.environment)
        async with self.engine.begin() as connection:
            await connection.execute(text('SET LOCAL search_path TO "taskonaut_native", pg_catalog'))
            self.assertEqual(await carried_request_ids(connection), frozenset())
        await install_financial_state(self.engine, self.environment, manifest=manifest, state_sha256=state_sha)
        async with self.engine.begin() as connection:
            await bind_carried_request_membership(connection, manifest)
            await connection.execute(text('SET LOCAL search_path TO "taskonaut_native", pg_catalog'))
            self.assertEqual(await carried_request_ids(connection), frozenset({"req-1", "req-2"}))
            # Native additions do not alter the original receipt-bound set.
            await connection.execute(text(
                'INSERT INTO taskonaut_product_inference_requests '
                '(id, request_key, logical_key, session_id, turn_id, actor_id, authority_version, '
                'model, gateway_scope, key_hash, status, created_at, recovery_attempts, owner_pid, owner_started) '
                "VALUES ('native','native','l','s','t','a','v','m','g','k','settled','2026-11-07T00:00:00+00:00',0,1,'x')"
            ))
            self.assertEqual(await carried_request_ids(connection), frozenset({"req-1", "req-2"}))
        for statement in (
            "DELETE FROM taskonaut_financial_carry_requests WHERE request_id='req-1'",
            "UPDATE taskonaut_financial_carry_requests SET request_key='forged' WHERE request_id='req-1'",
            "UPDATE taskonaut_financial_carry_requests SET request_json='[]' WHERE request_id='req-1'",
            "UPDATE taskonaut_financial_carry_receipt SET requests_sha256='forged'",
            "ALTER TABLE taskonaut_financial_carry_requests DROP CONSTRAINT taskonaut_financial_carry_requests_manifest_sha256_fkey",
            "DROP TABLE taskonaut_financial_carry_requests",
        ):
            async with self.engine.connect() as connection:
                transaction = await connection.begin()
                await connection.execute(text('SET LOCAL search_path TO "taskonaut_native", pg_catalog'))
                await connection.execute(text(statement))
                with self.assertRaisesRegex(InstallationError, "membership is missing or invalid"):
                    await carried_request_ids(connection)
                if statement.startswith("DELETE"):
                    with self.assertRaisesRegex(InstallationError, "membership is missing or invalid"):
                        await bind_carried_request_membership(connection, manifest)
                await transaction.rollback()

    async def test_explicit_binding_requires_original_rows(self):
        from taskonaut import financial_carry as module

        manifest = validate_document(document(), sha256(document()))
        state_sha = module._state_sha256(self.environment)
        await install_financial_state(self.engine, self.environment, manifest=manifest, state_sha256=state_sha)
        async with self.engine.begin() as connection:
            await connection.execute(text('DROP TABLE "taskonaut_native".taskonaut_financial_carry_requests'))
            await connection.execute(text(
                'UPDATE "taskonaut_native".taskonaut_product_inference_requests SET recovery_attempts=1 WHERE id=\'req-1\''
            ))
            with self.assertRaisesRegex(InstallationError, "membership is missing or invalid"):
                await bind_carried_request_membership(connection, manifest)
            await connection.execute(text(
                'UPDATE "taskonaut_native".taskonaut_product_inference_requests SET recovery_attempts=0 WHERE id=\'req-1\''
            ))
            await bind_carried_request_membership(connection, manifest)
            await bind_carried_request_membership(connection, manifest)

    async def test_retry_refuses_missing_membership(self):
        from taskonaut import financial_carry as module

        manifest = validate_document(document(), sha256(document()))
        state_sha = module._state_sha256(self.environment)
        await install_financial_state(self.engine, self.environment, manifest=manifest, state_sha256=state_sha)
        async with self.engine.begin() as connection:
            await connection.execute(text('DROP TABLE "taskonaut_native".taskonaut_financial_carry_requests'))
        with self.assertRaisesRegex(InstallationError, "membership is missing or invalid"):
            await install_financial_state(self.engine, self.environment, manifest=manifest, state_sha256=state_sha)

    async def test_import_crash_and_retry(self):
        from taskonaut import financial_carry as module

        manifest = validate_document(document(), sha256(document()))
        state_sha = module._state_sha256(self.environment)
        with patch.object(module, "write_state", side_effect=RuntimeError("state write failed")):
            with self.assertRaises(RuntimeError):
                await install_financial_state(self.engine, self.environment, manifest=manifest, state_sha256=state_sha)
        from taskonaut.deployment_config import read_state
        self.assertIsNone(read_state(self.environment).get("operating_inference_grant"))
        self.assertIsNone(read_state(self.environment).get("financial_carry_receipt"))
        with psycopg.connect(self.url) as connection:
            self.assertEqual(connection.execute('SELECT count(*) FROM "taskonaut_native"."taskonaut_product_inference_requests"').fetchone()[0], 2)
            self.assertEqual(connection.execute('SELECT count(*) FROM "taskonaut_native"."taskonaut_inference_usage"').fetchone()[0], 1)
            self.assertEqual(connection.execute('SELECT count(*) FROM "taskonaut_native"."taskonaut_financial_carry_receipt"').fetchone()[0], 1)
        result = await install_financial_state(self.engine, self.environment, manifest=manifest, state_sha256=state_sha)
        self.assertIn(result["financial_carry"], {"installed", "already_carried"})
        with psycopg.connect(self.url) as connection:
            self.assertEqual(connection.execute('SELECT count(*) FROM "taskonaut_native"."taskonaut_product_inference_requests"').fetchone()[0], 2)
        state = read_state(self.environment)
        await verify_activation_carry(self.engine, state, manifest.grant.budget)
        second = await install_financial_state(self.engine, self.environment, manifest=manifest, state_sha256=state_sha)
        self.assertEqual(second["financial_carry"], "already_carried")
        with psycopg.connect(self.url) as connection:
            self.assertEqual(connection.execute('SELECT count(*) FROM "taskonaut_native"."taskonaut_financial_carry_receipt"').fetchone()[0], 1)

    async def test_missing_carry_and_changed_manifest_refuse(self):
        manifest = validate_document(document(), sha256(document()))
        with self.assertRaises(Exception):
            await verify_activation_carry(
                self.engine,
                {"operating_inference_grant": manifest.grant.model_dump(mode="json")},
                manifest.grant.budget,
            )
        from taskonaut import financial_carry as module
        state_sha = module._state_sha256(self.environment)
        await install_financial_state(self.engine, self.environment, manifest=manifest, state_sha256=state_sha)
        changed = document()
        changed["tables"][REQUESTS]["rows"][0][REQUEST_COLUMNS.index("cost_usd")] = "0.1"
        changed["totals"]["settled_usd"] = "0.1"
        with self.assertRaises(Exception):
            await install_financial_state(
                self.engine, self.environment,
                manifest=validate_document(changed, sha256(changed)), state_sha256=state_sha,
            )

    async def test_prerequisites_refuse_before_mutation(self):
        from taskonaut import financial_carry as module

        manifest = validate_document(document(), sha256(document()))
        state_sha = module._state_sha256(self.environment)
        marker = Path(self.environment["DATA_DIR"]) / "ingress" / "ready"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        with self.assertRaises(Exception):
            await install_financial_state(self.engine, self.environment, manifest=manifest, state_sha256=state_sha)
        marker.unlink()
        with psycopg.connect(self.url) as connection:
            connection.execute(
                'INSERT INTO "taskonaut_native"."taskonaut_product_inference_requests" '
                '("id","request_key","logical_key","session_id","turn_id","actor_id","authority_version",'
                '"model","gateway_scope","key_hash","status","created_at","recovery_attempts","owner_pid","owner_started") '
                "VALUES ('leftover','leftover','l','s','t','a','v','m','g','k','settled','2026-11-07T00:00:00+00:00',0,1,'x')"
            )
            connection.commit()
        with self.assertRaises(Exception):
            await install_financial_state(self.engine, self.environment, manifest=manifest, state_sha256=state_sha)

    async def test_active_writer_refuses(self):
        from taskonaut import financial_carry as module

        manifest = validate_document(document(), sha256(document()))
        state_sha = module._state_sha256(self.environment)
        with psycopg.connect(self.url, autocommit=True) as holder:
            holder.execute(
                "SELECT pg_advisory_lock(726940, (SELECT oid::int FROM pg_namespace WHERE nspname='taskonaut_native'))"
            )
            with self.assertRaises(Exception):
                await install_financial_state(
                    self.engine, self.environment, manifest=manifest, state_sha256=state_sha,
                )
