import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import inspect, select, text
from sqlalchemy.ext.asyncio import create_async_engine

from taskonaut.database import Database
from taskonaut.identity_config_guard import LegacyConfigurationError
from taskonaut.product_config import ProductConfigurationError, load_product_config
from taskonaut.product_schema import ProductSchemaError
from taskonaut.security import Security
from taskonaut.settings import Settings


class ConfigurationAdmissionTests(unittest.TestCase):
    def test_native_settings_reject_retired_environment_without_values(self):
        with (
            patch.dict(os.environ, {"MOYAI_DATABASE_URL": "private-value"}, clear=True),
            self.assertRaises(LegacyConfigurationError) as raised,
        ):
            Settings(_env_file=None)
        self.assertNotIn("private-value", str(raised.exception))

    def test_selected_dotenv_is_checked_even_when_environment_has_current_alias(self):
        with tempfile.TemporaryDirectory() as directory:
            selected = Path(directory) / "installation.env"
            selected.write_text("MOYAI_DATABASE_URL=private-value\n")
            with (
                patch.dict(os.environ, {"TASKONAUT_DATABASE_URL": ""}, clear=True),
                self.assertRaises(LegacyConfigurationError),
            ):
                Settings(_env_file=selected)

    def test_unused_dotenv_does_not_override_explicit_selection(self):
        with patch.dict(os.environ, {}, clear=True):
            settings = Settings(_env_file=None)
        self.assertEqual(settings.database_url, "")
        self.assertEqual(settings.temporal_queue, "taskonaut-native-v1")

    def test_product_settings_check_the_selected_dotenv(self):
        from app.config import Settings as ProductSettings

        with tempfile.TemporaryDirectory() as directory:
            selected = Path(directory) / "installation.env"
            selected.write_text("MOYAI_DATABASE_URL=private-value\n")
            with patch.dict(os.environ, {}, clear=True), self.assertRaises(LegacyConfigurationError):
                ProductSettings(_env_file=selected)

    def test_product_configuration_refuses_obsolete_input_before_mode_selection(self):
        with self.assertRaises(ProductConfigurationError) as raised:
            load_product_config({"MOYAI_DATABASE_URL": "private-value"})
        self.assertNotIn("private-value", str(raised.exception))
        self.assertEqual(load_product_config({}).product_mode, "standalone")


class SchemaAdmissionTests(unittest.IsolatedAsyncioTestCase):
    @unittest.skipUnless(os.environ.get("TASKONAUT_TEST_POSTGRES"), "Disposable PostgreSQL DSN not provided")
    async def test_harness_upgrade_requires_intact_receipt_and_keeps_history(self):
        import asyncpg

        from taskonaut.harness_schema import PREVIOUS_VERSIONS, shape, verify
        from taskonaut.postgres import asyncpg_dsn
        from taskonaut.stores import NativeStores

        url = os.environ["TASKONAUT_TEST_POSTGRES"]
        schema = "harness_" + uuid4().hex
        dsn, options = asyncpg_dsn(url)
        owner = await asyncpg.connect(dsn, **options)
        self.addAsyncCleanup(owner.close)
        await owner.execute(f'CREATE SCHEMA "{schema}"')
        self.addAsyncCleanup(owner.execute, f'DROP SCHEMA "{schema}" CASCADE')
        stores = NativeStores(Settings(
            _env_file=None, database_url=url, database_schema=schema, native_schema_mode="verify",
        ))
        self.addAsyncCleanup(stores.close)
        await stores.start(provision=True)
        pool = stores.pool
        async with pool.acquire() as db:
            target = await shape(db)
            await db.execute("""
                CREATE TABLE taskonaut_turns(status text NOT NULL);
                INSERT INTO taskonaut_turns VALUES ('waiting');
                INSERT INTO step_persistence_messages VALUES ('existing', 'saved');
                DROP TABLE step_persistence_instructions;
                DROP TABLE agent_memory;
                CREATE TABLE agent_memory (
                    path TEXT PRIMARY KEY, content TEXT NOT NULL,
                    version BIGINT NOT NULL DEFAULT 1, last_operation_id TEXT
                );
                INSERT INTO agent_memory (path, content) VALUES ('note', 'retained');
            """)
            source = await shape(db, previous=True)
            await db.execute("""
                UPDATE taskonaut_harness_schema SET sdk_version=$1, harness_version=$2, shape='wrong'
            """, *PREVIOUS_VERSIONS)
        with self.assertRaisesRegex(ValueError, "pre-upgrade receipt"):
            await verify(pool, upgrade=True)
        await pool.execute("UPDATE taskonaut_harness_schema SET shape=$1", source)
        with self.assertRaisesRegex(ValueError, "Finish all turns"):
            await verify(pool, upgrade=True)
        await pool.execute("UPDATE taskonaut_turns SET status='completed'")
        with self.assertRaisesRegex(ValueError, "schema/version"):
            await verify(pool)
        async with pool.acquire() as db:
            self.assertEqual(await shape(db, previous=True), source)
        await verify(pool, upgrade=True)
        await verify(pool, upgrade=True)
        await verify(pool)
        async with pool.acquire() as db:
            self.assertEqual(await shape(db), target)
            self.assertEqual(await db.fetchval("SELECT message FROM step_persistence_messages"), "saved")
            self.assertEqual(await db.fetchval("SELECT content FROM agent_memory"), "retained")
            await db.execute("ALTER TABLE step_persistence_instructions DROP CONSTRAINT step_persistence_instructions_pkey")
        with self.assertRaisesRegex(ValueError, "primary index"):
            await verify(pool, upgrade=True)

    def test_supported_long_schema_emits_unique_postgres_index_identities(self):
        from taskonaut.product_schema import _ddl_index_name, application_metadata

        metadata = application_metadata("taskonaut_provision_82a77b1570304b05a53af79834aedda3")
        names = [_ddl_index_name(index) for table in metadata.tables.values() for index in table.indexes]
        self.assertTrue(names)
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(all(len(name.encode()) <= 63 for name in names))

    async def test_fresh_standalone_initializes_and_restarts_the_current_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {}, clear=True):
                settings = Settings(_env_file=None, data_dir=Path(directory))
            for _ in range(2):
                database = Database(settings, Security(settings.master_key))
                try:
                    await database.start()
                    async with database.engine.connect() as connection:
                        relations = await connection.run_sync(lambda sync: inspect(sync).get_table_names())
                    self.assertIn("taskonaut_sessions", relations)
                    self.assertFalse(any(name.startswith("moyai_") for name in relations))
                finally:
                    await database.close()

    async def test_standalone_refuses_old_relations_before_any_bootstrap_ddl(self):
        with tempfile.TemporaryDirectory() as directory:
            with patch.dict(os.environ, {}, clear=True):
                settings = Settings(_env_file=None, data_dir=Path(directory))
            database = Database(settings, Security(settings.master_key))
            try:
                async with database.engine.begin() as connection:
                    await connection.execute(text("CREATE TABLE moyai_sessions (id TEXT PRIMARY KEY)"))
                    await connection.execute(text("INSERT INTO moyai_sessions VALUES ('retained')"))
                with self.assertRaises(ProductSchemaError):
                    await database.start()
                async with database.engine.connect() as connection:
                    relations = await connection.run_sync(lambda sync: inspect(sync).get_table_names())
                    retained = await connection.scalar(text("SELECT id FROM moyai_sessions"))
                self.assertEqual(relations, ["moyai_sessions"])
                self.assertEqual(retained, "retained")
            finally:
                await database.close()

    @unittest.skipUnless(os.environ.get("TASKONAUT_TEST_POSTGRES"), "Disposable PostgreSQL DSN not provided")
    async def test_postgres_refuses_old_relations_without_creating_target_tables(self):
        url = os.environ["TASKONAUT_TEST_POSTGRES"].replace("postgresql://", "postgresql+asyncpg://", 1)
        owner = create_async_engine(url)
        schema = "taskonaut_admission_" + uuid4().hex
        database = None
        try:
            async with owner.begin() as connection:
                await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
                await connection.execute(text(f'CREATE TABLE "{schema}".moyai_sessions (id TEXT PRIMARY KEY)'))
                await connection.execute(text(f"INSERT INTO \"{schema}\".moyai_sessions VALUES ('retained')"))
            with patch.dict(os.environ, {}, clear=True):
                settings = Settings(
                    _env_file=None, database_url=url, database_schema=schema, encryption_key="x" * 32,
                )
            database = Database(settings, Security(settings.master_key))
            with self.assertRaises(ProductSchemaError):
                await database.start()
            async with owner.connect() as connection:
                relations = await connection.run_sync(lambda sync: inspect(sync).get_table_names(schema=schema))
                retained = await connection.scalar(text(f'SELECT id FROM "{schema}".moyai_sessions'))
            self.assertEqual(relations, ["moyai_sessions"])
            self.assertEqual(retained, "retained")
        finally:
            if database is not None:
                await database.close()
            async with owner.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await owner.dispose()

    @unittest.skipUnless(os.environ.get("TASKONAUT_TEST_POSTGRES"), "Disposable PostgreSQL DSN not provided")
    async def test_offline_provision_and_verified_restart_keep_application_data(self):
        from taskonaut.deployment_bootstrap import provision, verify
        from taskonaut.deployment_checks import settings as installation_settings
        from taskonaut.models import LoginAttempt
        from taskonaut.product_schema import PRODUCT_SCHEMA_VERSION

        url = os.environ["TASKONAUT_TEST_POSTGRES"]
        owner = create_async_engine(url.replace("postgresql://", "postgresql+asyncpg://", 1))
        schema = "taskonaut_provision_" + uuid4().hex
        try:
            async with owner.begin() as connection:
                await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            with tempfile.TemporaryDirectory() as directory:
                values = {
                    "TASKONAUT_PRODUCT_MODE": "standalone",
                    "TASKONAUT_DATABASE_URL": url,
                    "TASKONAUT_NATIVE_DATABASE_SCHEMA": schema,
                    "TASKONAUT_NATIVE_SCHEMA_MODE": "verify",
                    "TASKONAUT_DATABASE_POOL_SIZE": "1",
                    "DATA_DIR": directory,
                    "ENCRYPTION_KEY": "source-qualification-only-key-00000000",
                }
                receipt = await provision(values, fresh=True)
                self.assertEqual(receipt["native"]["app_schema"], PRODUCT_SCHEMA_VERSION)
                configured = installation_settings(values)
                database = Database(configured, Security(configured.master_key))
                try:
                    await database.start()
                    async with database.sessions.begin() as session:
                        session.add(LoginAttempt(id="startup-proof", window=7, count=2))
                finally:
                    await database.close()
                repeated = await provision(values, fresh=False)
                self.assertEqual(repeated["native"]["app_schema"], PRODUCT_SCHEMA_VERSION)
                self.assertEqual(await verify(values), {"app_schema": "verified", "harness_schema": "verified"})
                database = Database(configured, Security(configured.master_key))
                try:
                    await database.start()
                    async with database.sessions() as session:
                        row = await session.scalar(select(LoginAttempt).where(LoginAttempt.id == "startup-proof"))
                        self.assertIsNotNone(row)
                        self.assertEqual((row.window, row.count), (7, 2))
                finally:
                    await database.close()
        finally:
            async with owner.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
            await owner.dispose()


if __name__ == "__main__":
    unittest.main()
