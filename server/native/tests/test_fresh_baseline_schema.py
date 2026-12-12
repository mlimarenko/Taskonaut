"""One fresh native baseline: inventory identity and fail-closed admission."""

import os
import unittest
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from taskonaut.postgres import create_engine
from taskonaut.product_schema import (
    MCP_UPGRADE_SOURCE,
    PRODUCT_SCHEMA_VERSION,
    RECEIPTS,
    ProductSchemaError,
    _install_guards,
    _manifest,
    _seed_drain_bootstrap,
    _verify,
    application_metadata,
    provision_product_schema,
    upgrade_mcp_schema,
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

    @asynccontextmanager
    async def begin(self):
        yield self


class _Engine:
    dialect = type("Dialect", (), {"name": "postgresql"})()

    def __init__(self, connection):
        self.connection = connection

    @asynccontextmanager
    async def begin(self):
        yield self.connection

    @asynccontextmanager
    async def connect(self):
        yield self.connection


class FreshBaselineTests(unittest.IsolatedAsyncioTestCase):
    async def test_verification_rejects_extra_schema_receipts(self):
        metadata = application_metadata("native")
        matching = (PRODUCT_SCHEMA_VERSION, _manifest(metadata))
        with patch("taskonaut.product_schema._has_table", new_callable=AsyncMock, return_value=True):
            await _verify(
                _Connection(relation_count=1, has_receipt=True, receipt_rows=[matching]),
                "native", metadata, version=PRODUCT_SCHEMA_VERSION, structure=False,
            )
            for rows in ([], [(PRODUCT_SCHEMA_VERSION, "wrong")], [matching, ("foreign", "x")]):
                with self.subTest(rows=rows), self.assertRaisesRegex(
                    ProductSchemaError, "version/manifest differs",
                ):
                    await verify_product_schema(
                        _Engine(_Connection(relation_count=1, has_receipt=True, receipt_rows=rows)),
                        schema="native",
                    )

    def test_baseline_identity_and_inventory(self):
        self.assertEqual(PRODUCT_SCHEMA_VERSION, "taskonaut-baseline-v3")
        self.assertEqual(RECEIPTS, "taskonaut_schema_versions")
        metadata = application_metadata("native")
        self.assertIn("native.taskonaut_users", metadata.tables)
        self.assertIn("native.taskonaut_target_claims", metadata.tables)
        self.assertIn("native.taskonaut_product_execution_delegations", metadata.tables)
        self.assertIn("native.taskonaut_agent_graph_defaults", metadata.tables)
        self.assertIn("native.taskonaut_personal_mcp_tokens", metadata.tables)
        self.assertNotIn("moyai_users", metadata.tables)
        self.assertEqual(_manifest(metadata), _manifest(application_metadata("native")))
        with self.assertRaises(ProductSchemaError):
            application_metadata("native", version="2026-11-07-target-claims-v34")
        with self.assertRaises(ProductSchemaError):
            application_metadata("native", version=MCP_UPGRADE_SOURCE)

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


@unittest.skipUnless(os.environ.get("TASKONAUT_TEST_POSTGRES"), "isolated PostgreSQL DSN not provided")
class OfflineMcpUpgradeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.engine = create_engine(os.environ["TASKONAUT_TEST_POSTGRES"])
        self.addAsyncCleanup(self.engine.dispose)
        self.schema = "upgrade_" + uuid4().hex
        self.receipt = f'"{self.schema}"."{RECEIPTS}"'
        self.tokens = f'"{self.schema}".taskonaut_personal_mcp_tokens'
        self.record = Mock()
        source = application_metadata(self.schema)
        source.remove(source.tables[f"{self.schema}.taskonaut_personal_mcp_tokens"])
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql(f'CREATE SCHEMA "{self.schema}"')
            await conn.run_sync(source.create_all)
            await _seed_drain_bootstrap(conn, self.schema, source)
            await _install_guards(conn, self.schema, source)
            await conn.exec_driver_sql(f"CREATE TABLE {self.receipt} (version TEXT PRIMARY KEY, manifest TEXT NOT NULL)")
            await conn.execute(text(f"INSERT INTO {self.receipt} VALUES (:version,:manifest)"),
                               {"version": MCP_UPGRADE_SOURCE, "manifest": _manifest(source)})
            await conn.execute(source.tables[f"{self.schema}.taskonaut_users"].insert().values(
                id="member", username="member", display_name="A member", password="",
            ))
        self.addAsyncCleanup(self.drop_schema)

    async def drop_schema(self):
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql(f'DROP SCHEMA "{self.schema}" CASCADE')

    async def upgrade(self, *, resuming=False):
        await upgrade_mcp_schema(self.engine, schema=self.schema, source_schema=None,
                                 resuming=resuming, record_intent=self.record)

    async def test_only_explicit_verified_upgrade_can_create_the_table(self):
        with self.assertRaises(ProductSchemaError):
            await verify_product_schema(self.engine, schema=self.schema)
        with self.assertRaises(ProductSchemaError):
            await provision_product_schema(self.engine, schema=self.schema)
        async with self.engine.begin() as conn:
            await conn.exec_driver_sql(f"UPDATE {self.receipt} SET manifest='altered'")
        with self.assertRaisesRegex(ProductSchemaError, "version/manifest"):
            await self.upgrade()
        self.record.assert_not_called()
        async with self.engine.connect() as conn:
            self.assertIsNone(await conn.scalar(text("SELECT to_regclass(:table)"), {"table": self.tokens}))

    async def test_rollback_and_recovery_on_either_side_of_commit(self):
        async def fail_final_check(*args, **kwargs):
            await _verify(*args, **kwargs)
            if kwargs["version"] == PRODUCT_SCHEMA_VERSION:
                raise RuntimeError("interrupted before commit")

        with patch("taskonaut.product_schema._verify", fail_final_check), self.assertRaisesRegex(
            RuntimeError, "interrupted before commit",
        ):
            await self.upgrade()
        async with self.engine.connect() as conn:
            self.assertEqual(await conn.scalar(text(f"SELECT version FROM {self.receipt}")), MCP_UPGRADE_SOURCE)
            self.assertIsNone(await conn.scalar(text("SELECT to_regclass(:table)"), {"table": self.tokens}))
        await self.upgrade(resuming=True)
        await self.upgrade(resuming=True)
        self.record.assert_called_once_with()
        with self.assertRaisesRegex(ProductSchemaError, "already exists"):
            await self.upgrade()
        await verify_product_schema(self.engine, schema=self.schema)
        async with self.engine.connect() as conn:
            self.assertEqual(await conn.scalar(text(f"SELECT count(*) FROM {self.tokens}")), 0)
            self.assertEqual(await conn.scalar(text(
                f'SELECT display_name FROM "{self.schema}".taskonaut_users WHERE id=\'member\''
            )), "A member")


if __name__ == "__main__":
    unittest.main()
