"""One fresh native baseline: inventory identity and fail-closed admission."""

import unittest
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import create_async_engine

from taskonaut.product_schema import (
    PRODUCT_SCHEMA_VERSION,
    RECEIPTS,
    ProductSchemaError,
    _manifest,
    application_metadata,
    provision_product_schema,
    verify_product_schema,
)


class _Mapping:
    def one_or_none(self):
        return None


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return self.rows

    def mappings(self):
        return _Mapping()


class _Connection:
    def __init__(self, *, relation_count, has_receipt, receipt_rows=()):
        self.relation_count = relation_count
        self.has_receipt = has_receipt
        self.receipt_rows = receipt_rows

    async def scalar(self, statement, parameters=None):
        if "relation_count" in str(statement) or "count(*)" in str(statement):
            return self.relation_count
        return True

    async def execute(self, statement, parameters=None):
        return _Rows(list(self.receipt_rows))

    async def run_sync(self, function):
        return self.has_receipt if function.__name__ == "<lambda>" else None

    async def exec_driver_sql(self, statement):
        return None


class _Engine:
    dialect = type("Dialect", (), {"name": "postgresql"})()

    def __init__(self, connection):
        self.connection = connection

    @asynccontextmanager
    async def begin(self):
        yield self.connection


class FreshBaselineTests(unittest.IsolatedAsyncioTestCase):
    def test_baseline_identity_and_inventory(self):
        self.assertEqual(PRODUCT_SCHEMA_VERSION, "taskonaut-baseline-v2")
        self.assertEqual(RECEIPTS, "taskonaut_schema_versions")
        metadata = application_metadata("native")
        self.assertIn("native.taskonaut_users", metadata.tables)
        self.assertIn("native.taskonaut_target_claims", metadata.tables)
        self.assertIn("native.taskonaut_product_execution_delegations", metadata.tables)
        self.assertIn("native.taskonaut_agent_graph_defaults", metadata.tables)
        self.assertNotIn("moyai_users", metadata.tables)
        self.assertEqual(_manifest(metadata), _manifest(application_metadata("native")))
        with self.assertRaises(ProductSchemaError):
            application_metadata("native", version="2026-11-07-target-claims-v34")

    async def test_only_postgresql_is_admitted(self):
        engine = create_async_engine("sqlite+aiosqlite://")
        try:
            with self.assertRaises(ProductSchemaError):
                await provision_product_schema(engine, schema="native")
            with self.assertRaises(ProductSchemaError):
                await verify_product_schema(engine, schema="native")
        finally:
            await engine.dispose()

    async def test_unreceipted_non_empty_schema_is_refused(self):
        engine = _Engine(_Connection(relation_count=1, has_receipt=False))
        with self.assertRaisesRegex(ProductSchemaError, "without a baseline receipt"):
            await provision_product_schema(engine, schema="native")

    async def test_changed_receipt_is_refused(self):
        engine = _Engine(_Connection(
            relation_count=1, has_receipt=True, receipt_rows=[("other-version", "0" * 64)],
        ))
        with self.assertRaisesRegex(ProductSchemaError, "receipt differs"):
            await provision_product_schema(engine, schema="native")

    async def test_identical_source_and_native_schema_are_refused(self):
        engine = _Engine(_Connection(relation_count=0, has_receipt=False))
        with self.assertRaises(ProductSchemaError):
            await provision_product_schema(engine, schema="native", source_schema="native")


if __name__ == "__main__":
    unittest.main()
