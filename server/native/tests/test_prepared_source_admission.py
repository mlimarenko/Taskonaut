import argparse
import asyncio
import os
import secrets
import tempfile
import unittest
import uuid
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import psycopg
from app.database import DatabaseError
from app.schema_migrations import (
    PreparedSourceMigration,
    SCHEMA_REVISION,
    finalize_migration,
    prepare_migration,
    prepare_schema,
    verify_schema_structure,
)
from cryptography.fernet import Fernet
from pydantic import SecretStr
from sqlalchemy import text

from taskonaut.postgres import create_engine
from taskonaut.product_config import ProductConfig
from taskonaut.product_deployment import ProductDeploymentError, verify_prepared_source
from taskonaut.product_start import provision_product_schemas


_TEST_TMP = os.environ.get("TASKONAUT_TEST_TMP", "/data/tmp")


@unittest.skipUnless(os.environ.get('TSK724_TEST_POSTGRES_URL'), 'isolated PostgreSQL fixture not configured')
class PreparedSourceAdmissionTests(unittest.IsolatedAsyncioTestCase):
    async def test_protected_initialize_and_recover_setup(self):
        from taskonaut import deployment
        from taskonaut.deployment_config import read_state

        name = 'p' + uuid.uuid4().hex[:8]
        environment = {
            'DATA_DIR': tempfile.mkdtemp(prefix='tsk724-install-', dir=_TEST_TMP),
            'TASKONAUT_INSTALLATION_ID': name, 'TASKONAUT_INSTALL_TOPOLOGY': 'split',
            'TASKONAUT_ADMIN_LOGIN': 'first', 'TASKONAUT_ADMIN_PASSWORD': secrets.token_urlsafe(24),
            'TASKONAUT_DATABASE_URL': os.environ['TSK724_TEST_POSTGRES_URL'],
            'TASKONAUT_PUBLIC_URL': 'https://example.invalid', 'OBJECT_STORAGE_BUCKET': 'fixture',
            'TEMPORAL_ADDRESS': 'localhost:7233', 'TEMPORAL_NAMESPACE': 'fixture',
            'TASKONAUT_BUILD_SHA': 'a' * 40, 'TASKONAUT_MODEL': 'fixture',
        }
        with patch.object(deployment.deployment_checks, 'check', new=AsyncMock(return_value={})):
            with self.assertRaises(ValueError):
                await deployment.initialize(environment)
            self.assertEqual(read_state(environment)['phase'], 'failed')
            result = await deployment.dispatch(argparse.Namespace(command='recover-setup'), {
                **environment, 'AUTH_LOGIN_POLICY_BOOTSTRAP': 'local',
            })
            fresh = {**environment, 'DATA_DIR': tempfile.mkdtemp(prefix='tsk724-install-', dir=_TEST_TMP),
                     'TASKONAUT_INSTALLATION_ID': 'p' + uuid.uuid4().hex[:8],
                     'AUTH_LOGIN_POLICY_BOOTSTRAP': 'local'}
            self.assertEqual((await deployment.initialize(fresh))['installation'], 'initialized')
        self.assertEqual(result['installation'], 'initialized')
        self.assertEqual(read_state(environment)['phase'], 'initialized')
        with psycopg.connect(environment['TASKONAUT_DATABASE_URL']) as conn:
            self.assertEqual(conn.execute(f'SELECT revision,dirty FROM "taskonaut_{name}".schema_state').fetchone(), (SCHEMA_REVISION, 0))
            self.assertEqual(conn.execute(f'SELECT login_policy,revision FROM "taskonaut_{name}".authentication_policy').fetchone(), ('local', 1))

    async def test_fresh_provision_and_recovery(self):
        from app.config import Settings

        url = os.environ['TSK724_TEST_POSTGRES_URL']
        suffix = uuid.uuid4().hex[:12]
        source, native = 'taskonaut_t' + suffix, 'taskonaut_t' + suffix + '_n'
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(f'CREATE SCHEMA "{source}"')
        settings = Settings(_env_file=None, data_dir=tempfile.mkdtemp(prefix='tsk724-', dir=_TEST_TMP),
                            taskonaut_database_url=url, taskonaut_database_schema=source,
                            taskonaut_native_schema=native, agent_model='fixture',
                            encryption_key=Fernet.generate_key().decode(),
                            session_secret=secrets.token_urlsafe(32),
                            auth_login_policy_bootstrap='local')
        config = ProductConfig('existing', 'standalone', url, source, native, 'verify',
                               SecretStr(secrets.token_urlsafe(32)), 'test-queue',
                               'sha256-text-fernet-v1', 'test/native', 'fernet-hmac-sha256-v1', True, settings)
        no_bootstrap = replace(config, _source=settings.model_copy(update={'auth_login_policy_bootstrap': None}))
        with self.assertRaises(ValueError):
            await provision_product_schemas(no_bootstrap, fresh=True)
        with psycopg.connect(url) as conn:
            self.assertEqual(conn.execute(f'SELECT revision,dirty FROM "{source}".schema_state').fetchone(), (SCHEMA_REVISION, 1))
            self.assertIsNotNone(conn.execute('SELECT to_regclass(%s)', (f'"{native}".taskonaut_users',)).fetchone()[0])
            with self.assertRaises(DatabaseError):
                prepare_schema(conn, source, 'verify')
        result = await provision_product_schemas(config, fresh=True, recovery=True,
                                                 admin_login='first', admin_password=secrets.token_urlsafe(24))
        self.assertEqual(result['product']['status'], 'ready')
        from taskonaut import product_start

        entered, release = asyncio.Event(), asyncio.Event()
        native_prepare = product_start.prepare_native_schema

        async def delayed_native(*args, **kwargs):
            entered.set()
            await release.wait()
            return await native_prepare(*args, **kwargs)

        with patch.object(product_start, 'prepare_native_schema', delayed_native):
            task = asyncio.create_task(provision_product_schemas(config, fresh=True, recovery=True))
            await entered.wait()
            task.cancel()
            with psycopg.connect(url, autocommit=True) as conn:
                self.assertFalse(conn.execute('SELECT pg_try_advisory_lock(726940,%s::regnamespace::oid::int)',
                                              (source,)).fetchone()[0])
            release.set()
            with self.assertRaises(asyncio.CancelledError):
                await task
        with psycopg.connect(url) as conn:
            self.assertEqual(conn.execute(f'SELECT revision,dirty FROM "{source}".schema_state').fetchone(), (SCHEMA_REVISION, 0))
        with psycopg.connect(url) as conn:
            self.assertEqual(conn.execute(f'SELECT login_policy,revision FROM "{source}".authentication_policy').fetchone(), ('local', 1))
        result = await provision_product_schemas(config, fresh=True, recovery=True)
        self.assertEqual(result['product']['status'], 'ready')

    async def test_live_exclusive_owner_and_identity(self):
        from app.config import Settings

        url = os.environ['TSK724_TEST_POSTGRES_URL']
        suffix = uuid.uuid4().hex[:12]
        source, native = 'taskonaut_t' + suffix, 'taskonaut_t' + suffix + '_n'
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(f'CREATE SCHEMA "{source}"')
        settings = Settings(_env_file=None, data_dir=tempfile.mkdtemp(prefix='tsk724-', dir=_TEST_TMP),
                            taskonaut_database_url=url, taskonaut_database_schema=source,
                            taskonaut_native_schema=native, taskonaut_database_initialize=True, agent_model='fixture',
                            encryption_key=Fernet.generate_key().decode(), session_secret=secrets.token_urlsafe(32))
        preparation = await asyncio.to_thread(prepare_migration, settings)
        owner = preparation.store.database.owner
        engine = create_engine(url)
        try:
            descriptor = preparation.descriptor
            async with engine.connect() as conn:
                await verify_prepared_source(conn, preparation, source_schema=source, native_schema=native)
                forged = PreparedSourceMigration(preparation.store, descriptor)
                with self.assertRaises(ProductDeploymentError):
                    await verify_prepared_source(conn, forged, source_schema=source, native_schema=native)
                with self.assertRaises(DatabaseError):
                    finalize_migration(forged, settings)
                for changed in (replace(descriptor, native_schema='other'),
                                replace(descriptor, owner_pid=descriptor.owner_pid + 1),
                                replace(descriptor, digest='0' * 64)):
                    preparation.descriptor = changed
                    with self.assertRaises(ProductDeploymentError):
                        await verify_prepared_source(conn, preparation, source_schema=source, native_schema=native)
                preparation.descriptor = descriptor
                original_store = preparation.store
                preparation.store = object()
                with self.assertRaises(ProductDeploymentError):
                    await verify_prepared_source(conn, preparation, source_schema=source, native_schema=native)
                preparation.store = original_store
                owner.execute('SELECT pg_advisory_unlock(726940, %s::regnamespace::oid::int)', (source,))
                with self.assertRaises(ProductDeploymentError):
                    await verify_prepared_source(conn, preparation, source_schema=source, native_schema=native)
                owner.execute('SELECT pg_advisory_lock_shared(726940, %s::regnamespace::oid::int)', (source,))
                with self.assertRaises(ProductDeploymentError):
                    await verify_prepared_source(conn, preparation, source_schema=source, native_schema=native)
                preparation.close()
                with self.assertRaises(ProductDeploymentError):
                    await verify_prepared_source(conn, preparation, source_schema=source, native_schema=native)
                with self.assertRaises(DatabaseError):
                    finalize_migration(preparation, settings)
                await conn.execute(text('SELECT 1'))
        finally:
            preparation.close()
            await engine.dispose()

    async def test_migrate_entry_admits_only_this_exact_baseline(self):
        url = os.environ['TSK724_TEST_POSTGRES_URL']
        source = 'taskonaut_t' + uuid.uuid4().hex[:12]

        def reset(*statements):
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute(f'DROP SCHEMA IF EXISTS "{source}" CASCADE')
                conn.execute(f'CREATE SCHEMA "{source}"')
                conn.execute(f'SET search_path TO "{source}"')
                for statement in statements:
                    conn.execute(statement)

        def state(*statements):
            return f'''CREATE TABLE schema_state (id INTEGER PRIMARY KEY CHECK(id=1),
                revision INTEGER NOT NULL, dirty INTEGER NOT NULL)''', *statements

        predecessor_connections = f'''CREATE TABLE connections (
            provider TEXT PRIMARY KEY, encrypted TEXT NOT NULL,
            label TEXT NOT NULL, updated_at TEXT NOT NULL)'''

        def receipt():
            with psycopg.connect(url, autocommit=True) as conn:
                return tuple(conn.execute(f'SELECT revision,dirty FROM "{source}".schema_state').fetchone())

        try:
            # Leftover relations without any receipt: refuse before the dirty marker.
            reset('CREATE TABLE legacy_connections (provider TEXT PRIMARY KEY)')
            with psycopg.connect(url, autocommit=True) as conn:
                for mode in ('migrate', 'auto'):
                    with self.subTest(mode=mode), self.assertRaisesRegex(DatabaseError, 'no schema receipt'):
                        prepare_schema(conn, source, mode)
                self.assertIsNone(conn.execute('SELECT to_regclass(%s)', (f'"{source}".schema_state',)).fetchone()[0])

            # A predecessor revision has no reviewed conversion in this baseline.
            reset(*state(f'INSERT INTO schema_state VALUES(1,{SCHEMA_REVISION - 1},0)'))
            with psycopg.connect(url, autocommit=True) as conn:
                with self.assertRaisesRegex(DatabaseError, 'previous baseline revision'):
                    prepare_schema(conn, source, 'migrate')
                self.assertIsNone(conn.execute('SELECT to_regclass(%s)', (f'"{source}".runs',)).fetchone()[0])
            self.assertEqual(receipt(), (SCHEMA_REVISION - 1, 0))

            # A newer revision still refuses a downgrade.
            reset(*state(f'INSERT INTO schema_state VALUES(1,{SCHEMA_REVISION + 1},0)'))
            with psycopg.connect(url, autocommit=True) as conn:
                with self.assertRaisesRegex(DatabaseError, 'newer than this migrator'):
                    prepare_schema(conn, source, 'migrate')
            self.assertEqual(receipt(), (SCHEMA_REVISION + 1, 0))

            # A receipt table without its row is not an admission.
            reset(*state())
            with psycopg.connect(url, autocommit=True) as conn:
                with self.assertRaisesRegex(DatabaseError, 'without a receipt row'):
                    prepare_schema(conn, source, 'migrate')

            # An invalid dirty flag is not an interrupted run.
            reset(*state(f'INSERT INTO schema_state VALUES(1,{SCHEMA_REVISION},2)'))
            with psycopg.connect(url, autocommit=True) as conn:
                with self.assertRaisesRegex(DatabaseError, 'invalid dirty flag'):
                    prepare_schema(conn, source, 'migrate')
            self.assertEqual(receipt(), (SCHEMA_REVISION, 2))

            # A second receipt row is not the single baseline receipt.
            reset('CREATE TABLE schema_state (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL, '
                  'dirty INTEGER NOT NULL)',
                  f'INSERT INTO schema_state VALUES(1,{SCHEMA_REVISION},0)',
                  f'INSERT INTO schema_state VALUES(2,{SCHEMA_REVISION},0)')
            with psycopg.connect(url, autocommit=True) as conn:
                with self.assertRaisesRegex(DatabaseError, 'single id=1 row'):
                    prepare_schema(conn, source, 'migrate')

            # A same-revision predecessor shape is refused before its restamp.
            reset(*state(f'INSERT INTO schema_state VALUES(1,{SCHEMA_REVISION},0)'), predecessor_connections)
            with psycopg.connect(url, autocommit=True) as conn:
                with self.assertRaisesRegex(DatabaseError, 'connection keys'):
                    prepare_schema(conn, source, 'migrate')
                self.assertIsNone(conn.execute('SELECT to_regclass(%s)', (f'"{source}".runs',)).fetchone()[0])
            self.assertEqual(receipt(), (SCHEMA_REVISION, 0))

            # A same-revision receipt with no connector relations is not ready.
            reset(*state(f'INSERT INTO schema_state VALUES(1,{SCHEMA_REVISION},0)'))
            with psycopg.connect(url, autocommit=True) as conn:
                with self.assertRaisesRegex(DatabaseError, 'connection keys'):
                    prepare_schema(conn, source, 'migrate')
                with self.assertRaisesRegex(DatabaseError, 'connection keys'):
                    prepare_schema(conn, source, 'verify')
            self.assertEqual(receipt(), (SCHEMA_REVISION, 0))

        finally:
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute(f'DROP SCHEMA IF EXISTS "{source}" CASCADE')

    async def test_resume_interrupted_fresh_source_initialization(self):
        from pathlib import Path

        from app.config import Settings
        from app.db import Store

        url = os.environ['TSK724_TEST_POSTGRES_URL']
        source = 'taskonaut_t' + uuid.uuid4().hex[:12]
        native = source + '_n'
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(f'CREATE SCHEMA "{source}"')
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='tsk783-interrupted-')))
        try:
            interrupted = Store(
                directory, database_url=url, database_schema=source, database_initialize=True,
                application_instance=True, database_pool_size=1, schema_mode='migrate',
            )
            interrupted.close()
            with psycopg.connect(url) as conn:
                marker = conn.execute(f'SELECT revision,dirty FROM "{source}".schema_state').fetchone()
                self.assertEqual(marker, (SCHEMA_REVISION, 1))
                self.assertIsNotNone(conn.execute('SELECT to_regclass(%s)', (f'"{source}".connections',)).fetchone()[0])
                self.assertIsNone(conn.execute('SELECT to_regclass(%s)', (f'"{source}".github_app',)).fetchone()[0])
                with self.assertRaises(DatabaseError):
                    prepare_schema(conn, source, 'verify')

            settings = Settings(
                _env_file=None, data_dir=directory, taskonaut_database_url=url, agent_model='fixture',
                taskonaut_database_schema=source, taskonaut_native_schema=native,
                taskonaut_database_initialize=True, encryption_key=Fernet.generate_key().decode(),
                session_secret=secrets.token_urlsafe(32),
                auth_login_policy_bootstrap='local',
            )
            config = ProductConfig(
                'existing', 'standalone', url, source, native, 'verify',
                SecretStr(secrets.token_urlsafe(32)), 'test-queue', 'sha256-text-fernet-v1',
                'test/native', 'fernet-hmac-sha256-v1', True, settings,
            )
            result = await provision_product_schemas(config, fresh=True, recovery=True,
                                                     admin_login='first', admin_password=secrets.token_urlsafe(24))
            self.assertEqual(result['product']['status'], 'ready')
            with psycopg.connect(url) as conn:
                prepare_schema(conn, source, 'verify')
                self.assertEqual(conn.execute(
                    f'SELECT revision,dirty FROM "{source}".schema_state'
                ).fetchone(), (SCHEMA_REVISION, 0))
        finally:
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute(f'DROP SCHEMA IF EXISTS "{native}" CASCADE')
                conn.execute(f'DROP SCHEMA IF EXISTS "{source}" CASCADE')

    async def test_connector_instance_lifecycle_on_postgresql(self):
        from pathlib import Path
        from types import SimpleNamespace

        from app import connection_authority
        from app.config import Settings
        from app.connector_errors import ConnectorError

        url = os.environ['TSK724_TEST_POSTGRES_URL']
        suffix = uuid.uuid4().hex[:12]
        source, native = 'taskonaut_t' + suffix, 'taskonaut_t' + suffix + '_n'
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute(f'CREATE SCHEMA "{source}"')
        settings = Settings(_env_file=None, data_dir=Path(tempfile.mkdtemp(prefix='tsk783-')), agent_model='fixture',
                            taskonaut_database_url=url, taskonaut_database_schema=source,
                            taskonaut_native_schema=native, taskonaut_database_initialize=True,
                            encryption_key=Fernet.generate_key().decode(),
                            session_secret=secrets.token_urlsafe(32),
                            auth_login_policy_bootstrap='local')
        security = SimpleNamespace(encrypt=lambda text: 'sealed:' + text,
                                   decrypt=lambda text: text.removeprefix('sealed:'))
        preparation = await asyncio.to_thread(prepare_migration, settings)
        try:
            store = preparation.store
            created = connection_authority.create_instance(store, 'github', 'Organization')
            instance_id = created['instance_id']
            self.assertEqual((created['provider'], created['name'], created['generation']),
                             ('github', 'Organization', 1))
            self.assertFalse(created['connected'])

            # A draft has no ciphertext: the nullable expected value admits the first save.
            connection_authority.save_if_unchanged(
                store, security, instance_id, {'kind': 'oauth', 'account_id': 7}, 'Organization label',
                None, expected_generation=1, read_only=True)
            raw = connection_authority.connection_row(store, instance_id)
            self.assertEqual((raw['generation'], raw['label']), (2, 'Organization label'))
            self.assertTrue(raw['encrypted'])
            saved = connection_authority.instance_metadata(raw)
            self.assertTrue(saved['connected'])
            with store.connect() as conn:
                policy = conn.execute('SELECT read_only FROM connection_policies '
                                      'WHERE instance_id=?', (instance_id,)).fetchone()
                self.assertEqual(tuple(policy), (1,))

            # A stale generation is refused by the same row condition.
            with self.assertRaises(ConnectorError):
                connection_authority.save_if_unchanged(store, security, instance_id, {}, '', raw['encrypted'],
                                                       expected_generation=1)

            renamed = connection_authority.rename_instance(store, instance_id, 'Renamed organization')
            self.assertEqual((renamed['name'], renamed['generation']), ('Renamed organization', 2))

            connection_authority.audit(store, instance_id, 'revoked')
            connection_authority.revoke_connection(store, instance_id, expected_generation=renamed["generation"])
            revoked = connection_authority.connection_row(store, instance_id)
            self.assertEqual((revoked['encrypted'], revoked['label'], revoked['generation']), (None, '', 3))
            with store.connect() as conn:
                row = conn.execute('SELECT id,instance_id,action FROM connection_audit ORDER BY id').fetchone()
                self.assertIsInstance(row[0], int)
                self.assertEqual(tuple(row[1:]), (instance_id, 'revoked'))

            # The provisioned relations match the declared admission inventory.
            verify_schema_structure(store.database.owner, source)
        finally:
            preparation.close()
            with psycopg.connect(url, autocommit=True) as conn:
                conn.execute(f'DROP SCHEMA IF EXISTS "{source}" CASCADE')
