"""Zero-cost financial carry: whole ledger plus source-validated carried subset."""

import copy
import json
import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import psycopg
from sqlalchemy import text
from sqlalchemy.engine import make_url

from taskonaut.deployment_config import InstallationError, read_state, write_state
from taskonaut.financial_carry import (
    MEMBERSHIP_COLUMNS,
    REQUEST_COLUMNS,
    REQUESTS,
    USAGE,
    USAGE_COLUMNS,
    PinnedTarget,
    TargetSchemas,
    _row_hash,
    actual_database_identity,
    bind_carried_request_membership,
    carried_request_ids,
    carry_pin_from_state,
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
from taskonaut.inference_routes import SUBSCRIPTION_GATEWAY_SCOPE
from taskonaut.postgres import create_engine
from taskonaut.product_inference import (
    INCLUDED_COST_SOURCE,
    INCLUDED_PROVIDER,
    included_gateway_scope,
    read_standing_budget,
)
from taskonaut.product_schema import provision_product_schema

SINCE = "2026-11-06T09:30:12.701722+00:00"
SOURCE_IDENTITY = "1" * 64
TARGET_IDENTITY = "2" * 64
SOURCE_MANIFEST_SHA = "d" * 64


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


def usage_row(index):
    values = {
        "id": f"usage-{index}", "request_key": f"rk-{index}", "session_id": "session", "turn_id": "turn",
        "actor_id": "actor", "model": "terra", "response_model": "terra", "provider": "litellm",
        "provider_request_id": f"p{index}", "response_id": f"r{index}", "provider_scope": "gateway",
        "operation": "generation", "receipt_key": f"usage-receipt-{index}",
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


def included_rows(index="inc", *, cost=None, reserved=None):
    key_hash = "a" * 64
    scope = included_gateway_scope(key_hash)
    request = dict(zip(REQUEST_COLUMNS, request_row(index, cost=cost, reserved=reserved)))
    request.update(
        gateway_scope=scope, key_hash=key_hash, cost_usd=cost, reserved_usd=reserved,
        cost_source=INCLUDED_COST_SOURCE, status="completed",
    )
    usage = dict(zip(USAGE_COLUMNS, usage_row(index)))
    usage.update(
        id=request["request_key"], request_key=request["request_key"], provider=INCLUDED_PROVIDER,
        provider_scope=scope, cost_usd=cost, cost_source=INCLUDED_COST_SOURCE, status="completed",
        cost_status="missing" if cost is None else "actual",
    )
    return request, usage


CARRIED_ROWS = [
    request_row(1, cost="0.02966675"),
    request_row(2, reserved="0.3158016", status="failed"),
]
NATIVE_ROWS = [
    request_row("native", status="failed"),
]


def _source_receipt(source, carried_rows, carried_usage):
    receipt = {
        "manifest_sha256": SOURCE_MANIFEST_SHA,
        "state_sha256": "e" * 64,
        "source_revision": "4" * 40,
        "source_image": "registry/taskonaut@sha256:" + "5" * 64,
        "source_database_schema": "earlier_export",
        "source_native_schema": "earlier_export_native",
        "target_database_schema": source["database_schema"],
        "target_native_schema": source["native_schema"],
        "requests_count": len(carried_rows),
        "usage_count": len(carried_usage),
        "requests_sha256": _row_hash(REQUEST_COLUMNS, carried_rows),
        "usage_sha256": _row_hash(USAGE_COLUMNS, carried_usage),
        "settled_usd": "0",
        "reserved_usd": "0",
        "reference_json": "{}",
        "imported_at": "2026-11-10T10:00:00+00:00",
    }
    receipt["receipt_sha256"] = sha256(receipt)
    return receipt


def document(
    *, target=None, carried_rows=None, native_rows=None, present=True,
    same_identity=False, source_identity=None, usage_rows=None,
):
    target = target or PinnedTarget("taskonaut", "taskonaut_native", TARGET_IDENTITY)
    carried_rows = copy.deepcopy(CARRIED_ROWS if carried_rows is None else carried_rows)
    native_rows = copy.deepcopy(NATIVE_ROWS if native_rows is None else native_rows)
    current, history = grant_chain()
    all_rows = [*carried_rows, *native_rows]
    carried_keys = {row[1] for row in carried_rows}
    if usage_rows is None:
        carried_usage = [] if not present else [usage_row(index) for index in ("1", "2")]
        native_usage = [usage_row("native")]
        usagerows = [*carried_usage, *native_usage]
    else:
        usagerows = copy.deepcopy(usage_rows)
        carried_usage = [
            row for row in usagerows
            if row[USAGE_COLUMNS.index("request_key")] in carried_keys
        ] if present else []
    request_dicts = [dict(zip(REQUEST_COLUMNS, row)) for row in all_rows]
    usage_dicts = [dict(zip(USAGE_COLUMNS, row)) for row in usagerows]
    reference = expected_reference(current, request_dicts, usage_dicts)
    source = {
        "revision": "a" * 40, "image": "registry/taskonaut@sha256:" + "c" * 64,
        "exported_at": "2026-11-10T10:00:00+00:00",
        "database_schema": target.product_schema, "native_schema": target.native_schema,
        "database_identity": target.database_identity if same_identity else (source_identity or SOURCE_IDENTITY),
        "grant_sha256": current.canonical_sha256,
        "grant_history_sha256": sha256([grant_history_entry(item) for item in history]),
    }
    if present:
        receipt = _source_receipt(source, carried_rows, carried_usage)
        membership_rows = [
            [row[0], row[1], receipt["manifest_sha256"], json.dumps(
                row, sort_keys=True, separators=(",", ":"),
            )]
            for row in carried_rows
        ]
        carried = {
            "present": True,
            "source_receipt": receipt,
            "source_membership": {
                "columns": list(MEMBERSHIP_COLUMNS), "rows": membership_rows,
            },
            "absence": None,
            "request_ids": sorted(row[0] for row in carried_rows),
            "count": len(carried_rows),
            "requests_sha256": receipt["requests_sha256"],
        }
    else:
        carried = {
            "present": False,
            "source_receipt": None,
            "source_membership": None,
            "absence": {
                "source_record": "no_receipt_and_no_membership",
                "source_state_sha256": "f" * 64,
                "source_database_schema": source["database_schema"],
                "source_native_schema": source["native_schema"],
                "source_database_identity": source["database_identity"],
            },
            "request_ids": [],
            "count": 0,
            "requests_sha256": _row_hash(REQUEST_COLUMNS, []),
        }
    return {
        "version": 2,
        "source": source,
        "target": {
            "database_schema": target.product_schema,
            "native_schema": target.native_schema,
            "database_identity": target.database_identity,
        },
        "grant": current.model_dump(mode="json"),
        "grant_history": [grant_history_entry(item) for item in history],
        "reference": reference,
        "tables": {
            REQUESTS: {"columns": list(REQUEST_COLUMNS), "rows": all_rows},
            USAGE: {"columns": list(USAGE_COLUMNS), "rows": usagerows},
        },
        "totals": {
            "requests": len(all_rows), "usage": len(usagerows),
            "settled_usd": reference["settled_usd"],
            "reserved_usd": reference["open_reservations_usd"],
        },
        "carried": carried,
    }


class ManifestValidationTests(unittest.TestCase):
    def target(self, product="taskonaut", native="taskonaut_native"):
        return TargetSchemas(product, native)

    def test_valid_whole_ledger_with_carried_subset_is_accepted(self):
        payload = document()
        manifest = validate_document(payload, sha256(payload), target=self.target())
        self.assertEqual(manifest.carried_ids, frozenset({"req-1", "req-2"}))
        self.assertEqual(len(manifest.requests), 3)
        self.assertEqual(manifest.grant.grant_id, "grant-1")

    def test_source_names_may_match_the_target_on_a_distinct_database(self):
        payload = document()
        self.assertEqual(
            (payload["source"]["database_schema"], payload["source"]["native_schema"]),
            ("taskonaut", "taskonaut_native"),
        )
        self.assertNotEqual(payload["source"]["database_identity"], payload["target"]["database_identity"])
        validate_document(payload, sha256(payload), target=self.target())

    def test_same_actual_database_pin_is_refused(self):
        payload = document(same_identity=True)
        with self.assertRaisesRegex(InstallationError, "distinct actual databases"):
            validate_document(payload, sha256(payload), target=self.target())

    def test_lineage_partial_membership_and_malformed_pins_are_refused(self):
        mutations = [
            lambda doc: doc["carried"]["source_receipt"].__setitem__("receipt_sha256", "0" * 64),
            lambda doc: doc["carried"]["source_receipt"].__setitem__("source_revision", "b" * 40),
            lambda doc: doc["carried"]["source_membership"]["rows"].pop(),
            lambda doc: doc["carried"]["request_ids"].pop(),
            lambda doc: doc["carried"]["request_ids"].append("req-native"),
            lambda doc: doc["carried"].__setitem__("count", 1),
            lambda doc: doc["carried"]["source_membership"]["rows"][0].__setitem__(
                3, json.dumps(request_row(1, cost="0.5"), separators=(",", ":")),
            ),
            lambda doc: doc["carried"].__setitem__("source_receipt", None),
            lambda doc: doc["carried"].__setitem__("absence", {"source_record": "unknown"}),
            lambda doc: doc["source"].__setitem__("grant_sha256", "0" * 64),
            lambda doc: doc["grant_history"][0].__setitem__("grant_sha256", "0" * 64),
            lambda doc: doc["grant"].__setitem__("budget_digest", "0" * 64),
            lambda doc: doc["target"].__setitem__("native_schema", "taskonaut_other"),
            lambda doc: doc["target"].__setitem__("database_identity", "not-a-hash"),
        ]
        for mutate in mutations:
            with self.subTest(mutation=mutate):
                changed = copy.deepcopy(document())
                mutate(changed)
                with self.assertRaises(InstallationError):
                    validate_document(changed, sha256(changed), target=self.target())

    def test_self_hashed_receipt_from_another_installation_is_refused(self):
        payload = document()
        receipt = payload["carried"]["source_receipt"]
        receipt["target_native_schema"] = "other_native"
        receipt["receipt_sha256"] = sha256({k: v for k, v in receipt.items() if k != "receipt_sha256"})
        with self.assertRaisesRegex(InstallationError, "did not target the current source schemas"):
            validate_document(payload, sha256(payload), target=self.target())

    def test_missing_absence_evidence_is_not_proven_empty(self):
        for mutate in (
            lambda doc: doc["carried"].__setitem__("absence", None),
            lambda doc: doc["carried"].__setitem__("absent", True),
            lambda doc: doc["carried"]["absence"].pop("source_state_sha256"),
            lambda doc: doc["carried"].__setitem__("request_ids", ["req-native"]),
        ):
            with self.subTest(mutation=mutate):
                changed = document(present=False)
                mutate(changed)
                with self.assertRaises(InstallationError):
                    validate_document(changed, sha256(changed), target=self.target())

    def test_explicit_absence_transfers_an_empty_subset(self):
        payload = document(present=False, carried_rows=[], native_rows=[request_row("native", status="unknown")])
        manifest = validate_document(payload, sha256(payload), target=self.target())
        self.assertEqual(manifest.carried_ids, frozenset())
        self.assertEqual(manifest.carried["count"], 0)
        self.assertEqual(len(manifest.requests), 1)

    def test_subscription_usage_joins_request_key_not_request_id(self):
        current, _history = grant_chain()
        request = dict(zip(REQUEST_COLUMNS, request_row(1, cost="1")))
        request["gateway_scope"] = SUBSCRIPTION_GATEWAY_SCOPE
        usage = dict(zip(USAGE_COLUMNS, usage_row("1")))
        usage["id"] = request["request_key"]
        usage["provider"] = "openai_subscription"
        usage["provider_scope"] = SUBSCRIPTION_GATEWAY_SCOPE
        reference = expected_reference(current, [request], [usage])
        self.assertEqual(reference["excluded_subscription_requests"], 1)
        self.assertEqual(reference["settled_usd"], "0")
        wrong = dict(usage)
        wrong["id"] = request["id"]
        unmatched = expected_reference(current, [request], [wrong])
        self.assertEqual(unmatched["excluded_subscription_requests"], 0)
        self.assertEqual(unmatched["settled_usd"], "1")

    def test_included_attempt_proof_excludes_missing_or_zero_included_rows(self):
        current, _history = grant_chain()
        request, usage = included_rows()
        reference = expected_reference(current, [request], [usage])
        self.assertEqual(
            (reference["excluded_subscription_requests"], reference["settled_usd"],
             reference["open_reservations_usd"], reference["unknown_dispatched_count"],
             reference["coverage"]),
            (1, "0", "0", 0, "complete"),
        )
        self.assertIsNone(usage["cost_usd"])
        self.assertEqual(usage["cost_status"], "missing")
        zero_request, zero_usage = included_rows("zero", cost="0")
        zero_reference = expected_reference(current, [zero_request], [zero_usage])
        self.assertEqual(zero_reference["excluded_subscription_requests"], 1)
        self.assertEqual(zero_reference["settled_usd"], "0")

    def test_included_proof_fails_closed_on_mismatched_metered_or_inconsistent_rows(self):
        current, _history = grant_chain()

        def assert_not_excluded(label, mutate, *, settled="0", reserved="0", unknown=0):
            with self.subTest(case=label):
                request, usage = included_rows()
                mutate(request, usage)
                reference = expected_reference(current, [request], [usage])
                self.assertEqual(reference["excluded_subscription_requests"], 0)
                self.assertEqual(reference["settled_usd"], settled)
                self.assertEqual(reference["open_reservations_usd"], reserved)
                self.assertEqual(reference["unknown_dispatched_count"], unknown)
                self.assertEqual(reference["coverage"], "incomplete" if unknown else "complete")

        assert_not_excluded(
            "metered provider with included source", lambda r, u: u.update(provider="litellm"), unknown=1,
        )
        assert_not_excluded(
            "historical provider outside subscription scope",
            lambda r, u: u.update(provider="openai_subscription"), unknown=1,
        )
        assert_not_excluded(
            "ordinary gateway scope",
            lambda r, u: (r.update(gateway_scope="gateway"), u.update(provider_scope="gateway")), unknown=1,
        )
        for side, field in ((0, "cost_source"), (1, "cost_source")):
            def missing_source(request, usage, side=side, field=field):
                (request if side == 0 else usage)[field] = None
            assert_not_excluded(f"{'request' if side == 0 else 'usage'} missing cost source", missing_source, unknown=1)
        assert_not_excluded(
            "request not completed", lambda r, u: r.update(status="failed"), unknown=1,
        )
        assert_not_excluded(
            "usage not completed", lambda r, u: u.update(status="failed"), unknown=1,
        )
        assert_not_excluded(
            "usage coverage error", lambda r, u: u.update(coverage_error="duplicate_provider_receipt"), unknown=1,
        )
        assert_not_excluded(
            "missing cost marked actual", lambda r, u: u.update(cost_status="actual"), unknown=1,
        )
        assert_not_excluded(
            "inconsistent zero and missing price",
            lambda r, u: r.update(cost_usd="0", cost_source=INCLUDED_COST_SOURCE), settled="0",
        )
        for field in ("id", "request_key", "session_id", "turn_id", "actor_id", "model", "provider_scope"):
            def join_mismatch(request, usage, field=field):
                usage[field] = "mismatch"
            assert_not_excluded(f"usage join mismatch {field}", join_mismatch, unknown=1)
        request, usage = included_rows(cost="0.5")
        positive = expected_reference(current, [request], [usage])
        self.assertEqual(positive["excluded_subscription_requests"], 0)
        self.assertEqual(positive["settled_usd"], "0.5")
        request, usage = included_rows()
        request["cost_usd"], usage["cost_usd"], usage["cost_status"] = "0.5", "0.4", "actual"
        inconsistent = expected_reference(current, [request], [usage])
        self.assertEqual(inconsistent["excluded_subscription_requests"], 0)
        self.assertEqual(inconsistent["settled_usd"], "0.5")
        request, usage = included_rows(reserved="0.25")
        held = expected_reference(current, [request], [usage])
        self.assertEqual(held["excluded_subscription_requests"], 0)
        self.assertEqual(held["open_reservations_usd"], "0.25")

    def test_included_conflicting_request_zero_and_positive_usage_is_not_hidden(self):
        current, _history = grant_chain()
        request, usage = included_rows()
        request["cost_usd"] = "0"
        request["cost_source"] = INCLUDED_COST_SOURCE
        usage["cost_usd"] = "0.25"
        usage["cost_status"] = "actual"
        usage["cost_source"] = INCLUDED_COST_SOURCE
        reference = expected_reference(current, [request], [usage])
        self.assertEqual(reference["excluded_subscription_requests"], 0)
        self.assertEqual(reference["settled_usd"], "0.25")
        self.assertEqual(reference["coverage"], "complete")

    def test_included_manifest_validation_keeps_hashes_and_missing_cost(self):
        request, usage = included_rows()
        request_list = [request[name] for name in REQUEST_COLUMNS]
        usage_list = [usage[name] for name in USAGE_COLUMNS]
        payload = document(
            native_rows=[request_list],
            usage_rows=[usage_row(1), usage_row(2), usage_list],
        )
        manifest = validate_document(payload, sha256(payload), target=self.target())
        self.assertEqual(manifest.reference["excluded_subscription_requests"], 1)
        self.assertEqual(manifest.reference["settled_usd"], "0.02966675")
        imported_request = next(row for row in manifest.requests if row["request_key"] == request["request_key"])
        imported_usage = next(row for row in manifest.usage if row["request_key"] == usage["request_key"])
        self.assertIsNone(imported_request["cost_usd"])
        self.assertEqual(imported_request["cost_source"], INCLUDED_COST_SOURCE)
        self.assertIsNone(imported_usage["cost_usd"])
        self.assertEqual(imported_usage["cost_status"], "missing")

    def test_duplicate_dispatch_false_source_and_wrong_totals_are_refused(self):
        duplicate = document()
        duplicate["tables"][REQUESTS]["rows"].append(duplicate["tables"][REQUESTS]["rows"][0])
        duplicate["totals"]["requests"] += 1
        with self.assertRaises(InstallationError):
            validate_document(duplicate, sha256(duplicate), target=self.target())
        dispatching = document()
        dispatching["tables"][REQUESTS]["rows"][0][REQUEST_COLUMNS.index("status")] = "dispatching"
        with self.assertRaises(InstallationError):
            validate_document(dispatching, sha256(dispatching), target=self.target())
        wrong = document()
        wrong["totals"]["settled_usd"] = "0"
        with self.assertRaises(InstallationError):
            validate_document(wrong, sha256(wrong), target=self.target())

    def test_load_manifest_requires_the_pinned_canonical_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "manifest.json"
            payload = document()
            raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
            path.write_bytes(raw)
            manifest, digest = load_manifest(str(path), sha256(raw), target=self.target())
            self.assertEqual(manifest.raw_sha256, digest)
            with self.assertRaises(InstallationError):
                load_manifest(str(path), "0" * 64, target=self.target())
            path.write_bytes(json.dumps(payload, sort_keys=True).encode())
            with self.assertRaises(InstallationError):
                load_manifest(str(path), sha256(path.read_bytes()), target=self.target())
        with self.assertRaises(InstallationError):
            load_manifest("/nonexistent", "0" * 64, target=self.target())


def _state(environment, product="taskonaut", native="taskonaut_native"):
    path = Path(environment["DATA_DIR"]) / "installation.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "version": 2, "scope_protocol": 2, "product_schema": product,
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
        self.schemas = ("taskonaut", "taskonaut_native")
        _state(self.environment, *self.schemas)
        with psycopg.connect(self.url) as connection:
            for schema in ("taskonaut_native", "taskonaut", "taskonaut_example_native", "taskonaut_example"):
                connection.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            connection.execute('CREATE SCHEMA "taskonaut"')
            connection.execute('CREATE SCHEMA "taskonaut_example"')
            connection.commit()
        self.engine = create_engine(self.url)
        self.addCleanup(self._dispose)
        await provision_product_schema(self.engine, schema="taskonaut_native", source_schema="taskonaut")
        await provision_product_schema(
            self.engine, schema="taskonaut_example_native", source_schema="taskonaut_example",
        )

    async def _dispose(self):
        await self.engine.dispose()

    async def actual_for(self, url):
        engine = create_engine(url)
        try:
            async with engine.connect() as connection:
                return await actual_database_identity(connection)
        finally:
            await engine.dispose()

    async def target(self, product=None, native=None):
        return TargetSchemas(product or self.schemas[0], native or self.schemas[1])

    async def manifest(self, *, schemas=None, actual=None, **kwargs):
        schemas = schemas or await self.target()
        if actual is None:
            actual = await self.actual_for(self.url)
        payload = document(
            target=PinnedTarget(schemas.product_schema, schemas.native_schema, actual), **kwargs,
        )
        return validate_document(payload, sha256(payload), target=schemas), schemas

    async def install(self, *, schemas=None, actual=None, **kwargs):
        manifest, schemas = await self.manifest(schemas=schemas, actual=actual, **kwargs)
        from taskonaut import financial_carry as module

        result = await install_financial_state(
            self.engine, self.environment, manifest=manifest,
            state_sha256=module._state_sha256(self.environment), target=schemas,
        )
        return result, manifest, schemas

    def pin(self):
        return carry_pin_from_state(read_state(self.environment))

    def recovery(self):
        from sqlalchemy.ext.asyncio import async_sessionmaker

        from taskonaut.product_inference_recovery import ProductInferenceRecovery

        native_engine = create_engine(self.url, connect_args={
            "server_settings": {"search_path": f'"{self.schemas[1]}",pg_catalog'},
        })
        self.addAsyncCleanup(native_engine.dispose)
        sessions = async_sessionmaker(native_engine, expire_on_commit=False)
        return ProductInferenceRecovery(SimpleNamespace(
            database=SimpleNamespace(sessions=sessions, settings=SimpleNamespace(
                route_for=lambda _: SimpleNamespace(transport="litellm", protocol="responses", decision_bound=None),
                product_mode="existing",
                installation_root=Path(self.environment["DATA_DIR"]),
                data_dir=Path(self.environment["DATA_DIR"]),
            )),
            settings=SimpleNamespace(litellm_spend_recovery_enabled=True,
                                     litellm_spend_recovery_base="https://receipts.example.test"),
            scope=lambda: ("gateway", "k" * 64),
        ))

    async def test_mixed_ledger_keeps_only_the_carried_subset_historical(self):
        result, manifest, _target = await self.install()
        self.assertEqual(result["financial_carry"], "installed")
        self.assertEqual((result["carried_count"], result["carried_sha256"]),
                         (2, manifest.carried["requests_sha256"]))
        async with self.engine.begin() as connection:
            await connection.execute(text('SET LOCAL search_path TO "taskonaut_native", pg_catalog'))
            self.assertEqual(await carried_request_ids(connection, pin=self.pin()), frozenset({"req-1", "req-2"}))
            self.assertEqual(await connection.scalar(text(
                "SELECT count(*) FROM taskonaut_financial_carry_requests"
            )), 2)
            self.assertEqual(await connection.scalar(text(
                "SELECT count(*) FROM taskonaut_product_inference_requests"
            )), 3)
        # Native additions after the carry do not change the original subset.
        async with self.engine.begin() as connection:
            await connection.execute(text(
                'INSERT INTO taskonaut_native.taskonaut_product_inference_requests '
                '(id, request_key, logical_key, session_id, turn_id, actor_id, authority_version, '
                'model, gateway_scope, key_hash, status, created_at, recovery_attempts, owner_pid, owner_started) '
                "VALUES ('native-add','native-add','l','s','t','a','v','m','g','k','settled','2026-11-07T00:00:00+00:00',0,1,'x')"
            ))
            await connection.execute(text('SET LOCAL search_path TO "taskonaut_native", pg_catalog'))
            self.assertEqual(await carried_request_ids(connection, pin=self.pin()), frozenset({"req-1", "req-2"}))

    async def test_recovery_waits_for_durable_activation_then_processes_only_native_rows(self):
        from app.spend_recovery import ReceiptError

        from taskonaut.product_drain_models import ProductDrainState
        from taskonaut.product_inference import ProductInferenceRequest

        due = "2026-11-01T00:00:00+00:00"
        carried_rows, native_rows = copy.deepcopy((CARRIED_ROWS, NATIVE_ROWS))
        for row in (carried_rows[1], native_rows[0]):
            row[REQUEST_COLUMNS.index("next_attempt_at")] = due
        _, manifest, target = await self.install(carried_rows=carried_rows, native_rows=native_rows)
        recovery = self.recovery()
        sessions = recovery.service.database.sessions
        lookup = AsyncMock(side_effect=ReceiptError("not_found"))
        with patch.object(recovery, "_lookup", lookup):
            self.assertEqual(await recovery.poll(client=object()), 0)
            # Resume can commit before the installation file records activation.
            async with sessions.begin() as db:
                drain = await db.get(ProductDrainState, 1)
                drain.generation, drain.paused = 1, False
            self.assertEqual(await recovery.poll(client=object()), 0)
            lookup.assert_not_awaited()
            state = read_state(self.environment)
            await verify_activation_carry(self.engine, state, manifest.grant.budget, target)
            write_state(self.environment, {**state, "activation_pending": False})
            self.assertEqual(await recovery.poll(client=object()), 1)
        self.assertEqual([call.args[1].id for call in lookup.await_args_list], ["req-native"])
        async with sessions() as db:
            self.assertEqual((await db.get(ProductInferenceRequest, "req-native")).recovery_attempts, 1)
            carried = await db.get(ProductInferenceRequest, "req-2")
            self.assertEqual((carried.recovery_attempts, carried.next_attempt_at), (0, due))

    async def test_example_empty_subset_uses_state_pinned_schemas(self):
        self.schemas = ("taskonaut_example", "taskonaut_example_native")
        _state(self.environment, *self.schemas)
        result, manifest, target = await self.install(
            present=False, carried_rows=[], native_rows=[request_row("native", status="unknown")],
        )
        self.assertEqual((result["carried_count"], manifest.carried_ids), (0, frozenset()))
        self.assertEqual(target.native_schema, "taskonaut_example_native")
        async with self.engine.begin() as connection:
            self.assertIsNone(await connection.scalar(text(
                "SELECT to_regclass('taskonaut_native.taskonaut_financial_carry_receipt')"
            )))
            await connection.execute(text('SET LOCAL search_path TO "taskonaut_example_native", pg_catalog'))
            self.assertEqual(await carried_request_ids(connection, pin=self.pin()), frozenset())
            self.assertEqual(await connection.scalar(text(
                "SELECT count(*) FROM taskonaut_product_inference_requests"
            )), 1)

    async def test_state_write_crash_replays_without_duplicates(self):
        from taskonaut import financial_carry as module
        from taskonaut.deployment_config import read_state

        manifest, target = await self.manifest()
        state_sha = module._state_sha256(self.environment)
        with (
            patch.object(module, "write_state", side_effect=RuntimeError("state write failed")),
            self.assertRaises(RuntimeError),
        ):
            await install_financial_state(
                self.engine, self.environment, manifest=manifest, state_sha256=state_sha, target=target,
            )
        self.assertIsNone(read_state(self.environment).get("operating_inference_grant"))
        self.assertIsNone(read_state(self.environment).get("financial_carry_receipt"))
        with psycopg.connect(self.url) as connection:
            self.assertEqual(connection.execute(
                'SELECT count(*) FROM "taskonaut_native"."taskonaut_product_inference_requests"',
            ).fetchone()[0], 3)
            self.assertEqual(connection.execute(
                'SELECT count(*) FROM "taskonaut_native"."taskonaut_financial_carry_requests"',
            ).fetchone()[0], 2)
            self.assertEqual(connection.execute(
                'SELECT count(*) FROM "taskonaut_native"."taskonaut_financial_carry_receipt"',
            ).fetchone()[0], 1)
        result = await install_financial_state(
            self.engine, self.environment, manifest=manifest, state_sha256=state_sha, target=target,
        )
        self.assertEqual(result["financial_carry"], "installed")
        second = await install_financial_state(
            self.engine, self.environment, manifest=manifest, state_sha256=state_sha, target=target,
        )
        self.assertEqual(second["financial_carry"], "already_carried")
        state = read_state(self.environment)
        await verify_activation_carry(self.engine, state, manifest.grant.budget, target)
        with psycopg.connect(self.url) as connection:
            self.assertEqual(connection.execute(
                'SELECT count(*) FROM "taskonaut_native"."taskonaut_financial_carry_receipt"',
            ).fetchone()[0], 1)
            self.assertEqual(connection.execute(
                'SELECT count(*) FROM "taskonaut_native"."taskonaut_financial_carry_requests"',
            ).fetchone()[0], 2)

    async def test_membership_tamper_and_partial_membership_fail_closed(self):
        _result, manifest, _target = await self.install()
        for statement in (
            "DELETE FROM taskonaut_financial_carry_requests WHERE request_id='req-1'",
            "UPDATE taskonaut_financial_carry_requests SET request_key='forged' WHERE request_id='req-1'",
            "UPDATE taskonaut_financial_carry_requests SET request_json='[]' WHERE request_id='req-1'",
            "UPDATE taskonaut_financial_carry_receipt SET requests_sha256='forged'",
            "UPDATE taskonaut_financial_carry_receipt SET carried_sha256='forged'",
            "UPDATE taskonaut_financial_carry_receipt SET carried_count=3",
            "ALTER TABLE taskonaut_financial_carry_requests DROP CONSTRAINT taskonaut_financial_carry_requests_manifest_sha256_fkey",
            "DROP TABLE taskonaut_financial_carry_requests",
        ):
            async with self.engine.connect() as connection:
                transaction = await connection.begin()
                await connection.execute(text('SET LOCAL search_path TO "taskonaut_native", pg_catalog'))
                await connection.execute(text(statement))
                with self.assertRaisesRegex(InstallationError, "membership is missing or invalid"):
                    await carried_request_ids(connection, pin=self.pin())
                await transaction.rollback()
        async with self.engine.connect() as connection:
            transaction = await connection.begin()
            await connection.execute(text('DROP TABLE "taskonaut_native".taskonaut_financial_carry_requests'))
            await connection.execute(text(
                "UPDATE \"taskonaut_native\".taskonaut_product_inference_requests "
                "SET cost_usd='0.5' WHERE id='req-1'"
            ))
            with self.assertRaisesRegex(InstallationError, "membership is missing or invalid"):
                await bind_carried_request_membership(connection, manifest, "taskonaut_native")
            await transaction.rollback()
        async with self.engine.begin() as connection:
            await connection.execute(text('DROP TABLE "taskonaut_native".taskonaut_financial_carry_requests'))
            await bind_carried_request_membership(connection, manifest, "taskonaut_native")
            await connection.execute(text('SET LOCAL search_path TO "taskonaut_native", pg_catalog'))
            self.assertEqual(await carried_request_ids(connection, pin=self.pin()), frozenset({"req-1", "req-2"}))

    async def test_two_dsn_aliases_share_the_actual_database_identity(self):
        alias = make_url(self.url).update_query_dict(
            {"application_name": "taskonaut-carry-alias"},
        ).render_as_string(hide_password=False)
        self.assertEqual(await self.actual_for(self.url), await self.actual_for(alias))

    async def test_dsn_alias_target_pin_is_not_a_distinct_database_proof(self):
        from taskonaut import financial_carry as module

        schemas = await self.target()
        actual = await self.actual_for(self.url)
        payload = document(
            target=PinnedTarget(schemas.product_schema, schemas.native_schema, "9" * 64),
            source_identity=actual,
        )
        manifest = validate_document(payload, sha256(payload), target=schemas)
        with self.assertRaisesRegex(InstallationError, "actual identity"):
            await install_financial_state(
                self.engine, self.environment, manifest=manifest,
                state_sha256=module._state_sha256(self.environment), target=schemas,
            )

    async def test_same_actual_database_is_refused_on_the_locked_connection(self):
        from taskonaut import financial_carry as module

        schemas = await self.target()
        actual = await self.actual_for(self.url)
        payload = document(
            target=PinnedTarget(schemas.product_schema, schemas.native_schema, actual),
        )
        manifest = validate_document(payload, sha256(payload), target=schemas)
        manifest.document["source"]["database_identity"] = actual
        with self.assertRaisesRegex(InstallationError, "same actual database"):
            await install_financial_state(
                self.engine, self.environment, manifest=manifest,
                state_sha256=module._state_sha256(self.environment), target=schemas,
            )

    async def test_genuinely_separate_database_is_accepted(self):
        name = f"tsk957_other_{os.getpid()}"
        with psycopg.connect(self.url, autocommit=True) as connection:
            connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
            connection.execute(f'CREATE DATABASE "{name}"')
        self.addCleanup(self._drop_database, name)
        other_url = make_url(self.url).set(database=name).render_as_string(hide_password=False)
        other_actual = await self.actual_for(other_url)
        target_actual = await self.actual_for(self.url)
        self.assertNotEqual(other_actual, target_actual)
        result, manifest, _schemas = await self.install(
            actual=target_actual, source_identity=other_actual,
        )
        self.assertEqual(result["financial_carry"], "installed")
        self.assertNotEqual(
            manifest.document["source"]["database_identity"],
            manifest.target.database_identity,
        )

    def _drop_database(self, name):
        with psycopg.connect(self.url, autocommit=True) as connection:
            connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')

    async def test_activation_refuses_db_receipt_without_protected_state(self):
        from taskonaut import financial_carry as module

        manifest, schemas = await self.manifest()
        state_sha = module._state_sha256(self.environment)
        with (
            patch.object(module, "write_state", side_effect=RuntimeError("state write failed")),
            self.assertRaises(RuntimeError),
        ):
            await install_financial_state(
                self.engine, self.environment, manifest=manifest, state_sha256=state_sha, target=schemas,
            )
        state = read_state(self.environment)
        self.assertIsNone(state.get("financial_carry_receipt"))
        with self.assertRaisesRegex(InstallationError, "database financial carry exists"):
            await verify_activation_carry(self.engine, state, None, schemas)
        await install_financial_state(
            self.engine, self.environment, manifest=manifest, state_sha256=state_sha, target=schemas,
        )
        await verify_activation_carry(
            self.engine, read_state(self.environment), manifest.grant.budget, schemas,
        )

    async def test_activation_refuses_replaced_grant_or_history_with_unchanged_budget(self):
        _result, manifest, schemas = await self.install()
        state = read_state(self.environment)
        replacement = {"acceptance_reference": "different-acceptance"}
        changed_grant = manifest.grant.model_copy(update=replacement)
        changed_prior = manifest.history[0].model_copy(update=replacement)
        self.assertEqual(changed_grant.budget_digest, manifest.grant.budget_digest)
        for field, value, failure in (
            ("operating_inference_grant", changed_grant.model_dump(mode="json"), "grant hash"),
            ("operating_inference_grant_history", [grant_history_entry(changed_prior)], "grant history hash"),
        ):
            with self.subTest(field=field), self.assertRaisesRegex(InstallationError, failure):
                await verify_activation_carry(
                    self.engine, {**state, field: value}, manifest.grant.budget, schemas,
                )

    async def test_activation_verifies_later_owner_amendments_against_original_receipt(self):
        _result, manifest, schemas = await self.install()
        state = read_state(self.environment)
        first_budget = manifest.grant.budget.model_copy(update={"max_cost_usd": Decimal(60)})
        first = manifest.grant.model_copy(update={
            "acceptance_reference": "accept-3", "budget": first_budget, "budget_digest": first_budget.digest,
            "predecessor_budget": manifest.grant.budget, "predecessor_digest": manifest.grant.budget_digest,
        })
        second_budget = first_budget.model_copy(update={"max_cost_usd": Decimal(70)})
        second = first.model_copy(update={
            "acceptance_reference": "accept-4", "budget": second_budget, "budget_digest": second_budget.digest,
            "predecessor_budget": first_budget, "predecessor_digest": first_budget.digest,
        })
        amended = {
            **state,
            "operating_inference_grant": second.model_dump(mode="json"),
            "operating_inference_grant_history": [
                *state["operating_inference_grant_history"], grant_history_entry(manifest.grant),
                grant_history_entry(first),
            ],
        }
        original_carry = copy.deepcopy(state["financial_carry_receipt"])
        await verify_activation_carry(self.engine, amended, second_budget, schemas)
        self.assertEqual(amended["financial_carry_receipt"], original_carry)
        with self.assertRaises(InstallationError):
            await verify_activation_carry(self.engine, amended, first_budget, schemas)
        for invalid in (
            second.model_copy(update={"acceptance_reference": first.acceptance_reference}),
            second.model_copy(update={"predecessor_digest": "0" * 64}),
            second.model_copy(update={"budget": second_budget.model_copy(update={"since": None})}),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(InstallationError):
                await verify_activation_carry(
                    self.engine, {**amended, "operating_inference_grant": invalid.model_dump(mode="json")},
                    second_budget, schemas,
                )
        altered = copy.deepcopy(amended)
        altered["financial_carry_receipt"]["reference"]["settled_usd"] = "0"
        with self.assertRaises(InstallationError):
            await verify_activation_carry(self.engine, altered, second_budget, schemas)

    async def test_post_activation_spend_does_not_replay_initial_carry_gate(self):
        from taskonaut import deployment

        _result, manifest, schemas = await self.install()
        state = read_state(self.environment)
        original = copy.deepcopy(state["financial_carry_receipt"])
        await verify_activation_carry(self.engine, state, manifest.grant.budget, schemas)
        async with self.engine.begin() as connection:
            await connection.execute(text(
                'INSERT INTO taskonaut_native.taskonaut_product_inference_requests '
                '(id, request_key, logical_key, session_id, turn_id, actor_id, authority_version, '
                'model, gateway_scope, key_hash, status, created_at, cost_usd, cost_source, '
                'reserved_usd, recovery_attempts, owner_pid, owner_started) '
                "VALUES ('later','later','later','s','t','a','v','terra','g','k','completed',"
                "'2026-11-07T00:00:00+00:00','0.001','gateway','0.002',0,1,'x')"
            ))
        with self.assertRaisesRegex(InstallationError, "financial rows no longer match"):
            await verify_activation_carry(self.engine, state, manifest.grant.budget, schemas)
        state["activation_pending"] = False
        with patch.object(deployment, "require_default_graph", new=AsyncMock()), \
             patch.object(deployment, "ingress"), patch.object(deployment, "health", new=AsyncMock()), \
             patch.object(deployment, "control", new=AsyncMock(return_value={"paused": False})), \
             patch("taskonaut.financial_carry.verify_activation_carry", new=AsyncMock()) as gate:
            result = await deployment.activate(self.environment, state, {})
        self.assertEqual(result["installation"], "active")
        gate.assert_not_awaited()
        self.assertEqual(state["financial_carry_receipt"], original)

    async def test_install_refuses_protected_receipt_when_database_receipt_is_missing(self):
        _result, manifest, schemas = await self.install()
        state_sha = read_state(self.environment)["financial_carry_receipt"]["state_sha256"]
        async with self.engine.begin() as connection:
            await connection.execute(text(
                f'DROP TABLE "{schemas.native_schema}".taskonaut_financial_carry_requests',
            ))
            await connection.execute(text(
                f'DROP TABLE "{schemas.native_schema}".taskonaut_financial_carry_receipt',
            ))
            await connection.execute(text(
                f'DELETE FROM "{schemas.native_schema}".taskonaut_product_inference_requests',
            ))
            await connection.execute(text(
                f'DELETE FROM "{schemas.native_schema}".taskonaut_inference_usage',
            ))
        with self.assertRaisesRegex(InstallationError, "protected financial carry receipt exists"):
            await install_financial_state(
                self.engine, self.environment, manifest=manifest, state_sha256=state_sha, target=schemas,
            )
        with psycopg.connect(self.url) as connection:
            self.assertIsNone(connection.execute(
                f'SELECT to_regclass(\'{schemas.native_schema}.taskonaut_financial_carry_receipt\')',
            ).fetchone()[0])
            self.assertEqual(connection.execute(
                f'SELECT count(*) FROM "{schemas.native_schema}".taskonaut_product_inference_requests',
            ).fetchone()[0], 0)

    async def test_protected_recovery_refuses_missing_carry_tables_without_gateway_call(self):
        await self.install()
        write_state(self.environment, {**read_state(self.environment), "activation_pending": False})
        recovery = self.recovery()
        async with self.engine.begin() as connection:
            await connection.execute(text(
                'DROP TABLE "taskonaut_native".taskonaut_financial_carry_requests',
            ))
            await connection.execute(text(
                'DROP TABLE "taskonaut_native".taskonaut_financial_carry_receipt',
            ))
        lookup = AsyncMock()
        with patch.object(recovery, "_lookup", lookup), self.assertRaises(InstallationError):
            await recovery.poll(client=object())
        lookup.assert_not_awaited()

    async def test_recovery_and_retry_refuse_a_different_self_hashed_receipt(self):
        _result, manifest, schemas = await self.install()
        state = read_state(self.environment)
        protected = state["financial_carry_receipt"]
        async with self.engine.begin() as connection:
            receipt = dict((await connection.execute(text(
                'SELECT * FROM "taskonaut_native".taskonaut_financial_carry_receipt',
            ))).mappings().one())
            receipt.pop("receipt_sha256")
            receipt["imported_at"] = "2026-11-09T00:00:00+00:00"
            different = sha256(receipt)
            self.assertNotEqual(protected["db_receipt_sha256"], different)
            await connection.execute(text(
                'UPDATE "taskonaut_native".taskonaut_financial_carry_receipt '
                'SET imported_at=:imported_at, receipt_sha256=:receipt_sha256',
            ), {"imported_at": receipt["imported_at"], "receipt_sha256": different})

        write_state(self.environment, {**state, "activation_pending": False})
        recovery = self.recovery()
        lookup = AsyncMock()
        with (
            patch.object(recovery, "_lookup", lookup),
            self.assertRaisesRegex(InstallationError, "differs from the protected installation state"),
        ):
            await recovery.poll(client=object())
        lookup.assert_not_awaited()
        write_state(self.environment, state)
        with self.assertRaisesRegex(InstallationError, "differs from the protected installation state"):
            await install_financial_state(
                self.engine, self.environment, manifest=manifest,
                state_sha256=protected["state_sha256"], target=schemas,
            )
        self.assertEqual(read_state(self.environment), state)

    async def test_installation_without_carry_keeps_native_recovery_after_grant_approval(self):
        from app.spend_recovery import ReceiptError

        self.schemas = ("taskonaut_example", "taskonaut_example_native")
        _state(self.environment, *self.schemas)
        with psycopg.connect(self.url) as connection:
            connection.execute(
                'INSERT INTO "taskonaut_example_native"."taskonaut_product_inference_requests" '
                '("id","request_key","logical_key","session_id","turn_id","actor_id","authority_version",'
                '"model","gateway_scope","key_hash","status","created_at","recovery_attempts",'
                '"owner_pid","owner_started","next_attempt_at") '
                "VALUES ('fresh','fresh','l','s','t','a','v','terra','gateway',%s,'failed',"
                "'2026-11-07T00:00:00+00:00',0,1,'2026-11-07T00:00:00+00:00','2026-11-01T00:00:00+00:00')",
                ("k" * 64,),
            )
            connection.commit()
        recovery = self.recovery()
        async with recovery.service.database.sessions() as db:
            self.assertEqual(await recovery.carried_ids(db), frozenset())
        grant, _history = grant_chain()
        state = read_state(self.environment)
        write_state(self.environment, {
            **state,
            "activation_pending": False,
            "operating_inference_grant": grant.model_dump(mode="json"),
        })
        lookup = AsyncMock(side_effect=ReceiptError("not_found"))
        with patch.object(recovery, "_lookup", lookup):
            self.assertEqual(await recovery.poll(client=object()), 1)
        self.assertEqual([call.args[1].id for call in lookup.await_args_list], ["fresh"])

    async def test_subscription_reference_matches_standing_budget(self):
        request = request_row("sub", cost="1")
        request[REQUEST_COLUMNS.index("gateway_scope")] = SUBSCRIPTION_GATEWAY_SCOPE
        usage = usage_row("sub")
        usage[USAGE_COLUMNS.index("id")] = "rk-sub"
        usage[USAGE_COLUMNS.index("provider")] = "openai_subscription"
        usage[USAGE_COLUMNS.index("provider_scope")] = SUBSCRIPTION_GATEWAY_SCOPE
        result, manifest, schemas = await self.install(
            carried_rows=[request], native_rows=[], usage_rows=[usage],
        )
        self.assertEqual(result["financial_carry"], "installed")
        self.assertEqual(manifest.reference["excluded_subscription_requests"], 1)
        self.assertEqual(manifest.reference["settled_usd"], "0")
        async with self.engine.begin() as connection:
            await connection.execute(text(f'SET LOCAL search_path TO "{schemas.native_schema}", pg_catalog'))
            standing = await read_standing_budget(connection, manifest.grant.budget)
        self.assertEqual(standing.excluded_subscription_requests, 1)
        self.assertEqual(str(standing.settled_usd), "0")

    async def test_included_reference_matches_standing_budget(self):
        request, usage = included_rows("inc")
        request_list = [request[name] for name in REQUEST_COLUMNS]
        usage_list = [usage[name] for name in USAGE_COLUMNS]
        result, manifest, schemas = await self.install(
            carried_rows=[request_list], native_rows=[], usage_rows=[usage_list],
        )
        self.assertEqual(result["financial_carry"], "installed")
        self.assertEqual(manifest.reference["excluded_subscription_requests"], 1)
        self.assertEqual(manifest.reference["settled_usd"], "0")
        async with self.engine.begin() as connection:
            await connection.execute(text(f'SET LOCAL search_path TO "{schemas.native_schema}", pg_catalog'))
            standing = await read_standing_budget(connection, manifest.grant.budget)
        self.assertEqual(standing.excluded_subscription_requests, 1)
        self.assertEqual(str(standing.settled_usd), "0")
        self.assertEqual((standing.unknown_dispatched_count, standing.coverage), (0, "complete"))

    async def test_prerequisites_and_changed_manifest_refuse_before_mutation(self):
        from taskonaut import financial_carry as module

        manifest, target = await self.manifest()
        state_sha = module._state_sha256(self.environment)
        marker = Path(self.environment["DATA_DIR"]) / "ingress" / "ready"
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
        with self.assertRaises(InstallationError):
            await install_financial_state(
                self.engine, self.environment, manifest=manifest, state_sha256=state_sha, target=target,
            )
        marker.unlink()
        with psycopg.connect(self.url) as connection:
            connection.execute(
                'INSERT INTO "taskonaut_native"."taskonaut_product_inference_requests" '
                '("id","request_key","logical_key","session_id","turn_id","actor_id","authority_version",'
                '"model","gateway_scope","key_hash","status","created_at","recovery_attempts","owner_pid","owner_started") '
                "VALUES ('leftover','leftover','l','s','t','a','v','m','g','k','settled','2026-11-07T00:00:00+00:00',0,1,'x')"
            )
            connection.commit()
        with self.assertRaises(InstallationError):
            await install_financial_state(
                self.engine, self.environment, manifest=manifest, state_sha256=state_sha, target=target,
            )
        with psycopg.connect(self.url) as connection:
            self.assertIsNone(connection.execute(
                'SELECT to_regclass(\'taskonaut_native.taskonaut_financial_carry_receipt\')',
            ).fetchone()[0])

    async def test_active_writer_refuses(self):
        manifest, target = await self.manifest()
        from taskonaut import financial_carry as module

        state_sha = module._state_sha256(self.environment)
        with psycopg.connect(self.url, autocommit=True) as holder:
            holder.execute(
                "SELECT pg_advisory_lock(726940, (SELECT oid::int FROM pg_namespace WHERE nspname='taskonaut_native'))"
            )
            with self.assertRaises(InstallationError):
                await install_financial_state(
                    self.engine, self.environment, manifest=manifest, state_sha256=state_sha, target=target,
                )
