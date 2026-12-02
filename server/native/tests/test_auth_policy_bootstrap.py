import json
import os
import sqlite3
import unittest
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.config import Settings
from app.database import DatabaseError
from app.runtime_compatibility import (
    api_fingerprint,
    background_fingerprint,
    static_authentication_fingerprint,
)
from app.schema_initializers import initialize_authentication_policy
from app.schema_migrations import (
    PreparedSourceDescriptor,
    PreparedSourceMigration,
    SCHEMA_REVISION,
    finalize_migration,
)

from taskonaut.install_config import environment_values
from taskonaut.product_config import ProductConfigurationError, load_product_config


class AuthenticationBootstrapTests(unittest.TestCase):
    def test_finalization_failure_does_not_publish_ready(self):
        from app import authentication
        from app.schema_migrations import MATERIAL_KEYS, MATERIAL_REFERENCES

        def catalog(statement):
            """The declared connector inventory, shaped like pg_constraint rows."""
            if "contype IN ('p','u')" in statement:
                return ([(name, 'p', True, list(keys['primary']))
                         for name, keys in MATERIAL_KEYS.items() if keys.get('primary')]
                        + [(name, 'u', True, list(unique))
                           for name, keys in MATERIAL_KEYS.items()
                           for unique in keys.get('unique', ())])
            return [(child, parent, 'taskonaut', True, action, [column], [parent_column])
                    for child, column, parent, parent_column, action in MATERIAL_REFERENCES]

        class Connection:
            def __init__(self):
                self.statements = []

            def begin_write(self):
                pass

            def execute(self, sql, params=()):
                self.statements.append(sql)
                if 'pg_constraint' in sql:
                    return SimpleNamespace(fetchall=lambda: catalog(sql))
                return SimpleNamespace(fetchone=lambda: (SCHEMA_REVISION, 1), rowcount=1)

        class Owner:
            def execute(self, sql, params=()):
                if 'pg_constraint' in sql:
                    return SimpleNamespace(fetchall=lambda: catalog(sql))
                return SimpleNamespace(fetchone=lambda: (1, 42, 'start'))

        connection = Connection()

        @contextmanager
        def connect():
            yield connection

        owner = Owner()
        store = SimpleNamespace(database=SimpleNamespace(check_owner=Mock(), owner=owner), connect=connect, close=Mock())
        import app.schema_migrations as migrations
        digest = json.loads(Path(migrations.__file__).with_name('schema_versions.json').read_text())[str(SCHEMA_REVISION)]
        descriptor = PreparedSourceDescriptor(1, 'taskonaut', 'native', SCHEMA_REVISION, digest, 42, 'start')
        fake = PreparedSourceMigration(store, descriptor)
        settings = SimpleNamespace(taskonaut_database_schema='taskonaut', taskonaut_native_schema='native',
                                   taskonaut_database_url='postgresql://localhost/test', encryption_key='key',
                                   session_secret='secret', data_dir=Path('/data/tmp'), resolve_model=lambda: '',
                                   taskonaut_database_initialize=False)
        with self.assertRaises(DatabaseError):
            finalize_migration(fake, settings)
        with (patch('app.db.Store', return_value=store), patch.object(migrations, 'initialize_components'),
              patch.object(migrations, 'initialize_defaults')):
            preparation = migrations.prepare_migration(settings)
        with (patch.object(authentication, 'seed_authentication_policy_in', create=True, side_effect=ValueError('unsafe')),
              self.assertRaises(ValueError)):
            finalize_migration(preparation, settings)
        self.assertFalse(any('UPDATE schema_state' in sql for sql in connection.statements))
        with patch.object(authentication, 'seed_authentication_policy_in', create=True), self.assertRaises(DatabaseError):
            finalize_migration(preparation, SimpleNamespace(taskonaut_database_schema='other', taskonaut_native_schema='native'))
        preparation.close()

    def test_static_authentication_fingerprint(self):
        with patch.dict(os.environ, {}, clear=True):
            settings = Settings(_env_file=None, session_secret="test-session-secret", workspace_password="test-password")
        original = static_authentication_fingerprint(settings)
        self.assertNotIn("test-password", original)
        self.assertEqual(original, static_authentication_fingerprint(settings.model_copy(update={
            "auth_login_policy_bootstrap": "sso",
        })))
        self.assertEqual(api_fingerprint(settings), api_fingerprint(settings.model_copy(update={
            "auth_login_policy_bootstrap": "sso",
        })))
        for field, value in (("workspace_password", "another-password"), ("session_secret", "another-secret"),
                             ("oidc_issuer", "https://issuer.invalid"),
                             ("organization_admin_emails", "admin@example.invalid")):
            changed = settings.model_copy(update={field: value})
            self.assertNotEqual(original, static_authentication_fingerprint(changed))
            self.assertNotEqual(api_fingerprint(settings), api_fingerprint(changed))
            self.assertNotEqual(background_fingerprint(settings, "worker"), background_fingerprint(changed, "worker"))
        with self.assertRaises(ValueError):
            static_authentication_fingerprint(settings.model_copy(update={"session_secret": ""}))

    def test_configuration_boundaries(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(Settings(_env_file=None).auth_login_policy_bootstrap)
            for mode in ("local", "sso", "both"):
                self.assertEqual(Settings(_env_file=None, auth_login_policy_bootstrap=mode).auth_login_policy_bootstrap, mode)
            for mode in ("", "invalid"):
                with self.assertRaises(ValueError):
                    Settings(_env_file=None, auth_login_policy_bootstrap=mode)
            for retired in ("AUTH_LOGIN_POLICY", "PASSWORD_LOGIN_ENABLED"):
                with patch.dict(os.environ, {retired: ""}), self.assertRaises(ValueError):
                    Settings(_env_file=None)
                with self.assertRaises(ProductConfigurationError):
                    load_product_config({retired: ""})
                self.assertIn(retired, environment_values({retired: ""}))
            with self.assertRaises(ValueError):
                Settings(_env_file=None, auth_login_policy="local")

    def test_standalone_is_fixed_local(self):
        self.assertEqual(load_product_config({}).product_mode, "standalone")
        self.assertEqual(load_product_config({"AUTH_LOGIN_POLICY_BOOTSTRAP": "local"}).product_mode, "standalone")
        for value in ("", "sso", "both", "invalid"):
            with self.assertRaises(ProductConfigurationError):
                load_product_config({"AUTH_LOGIN_POLICY_BOOTSTRAP": value})

    def test_singleton_constraints_and_offline_boundary(self):
        conn = sqlite3.connect(":memory:")
        self.addCleanup(conn.close)
        initialize_authentication_policy(conn)
        conn.execute("INSERT INTO authentication_policy VALUES (1, 'local', 1, 'bootstrap', 'now')")
        initialize_authentication_policy(conn)
        self.assertEqual(conn.execute("SELECT login_policy, revision FROM authentication_policy").fetchall(), [("local", 1)])
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO authentication_policy VALUES (2, 'sso', 1, 'bootstrap', 'now')")
        for mode, revision in (('invalid', 1), ('both', 0)):
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE authentication_policy SET login_policy=?, revision=?", (mode, revision))
        from app.schema_migrations import schema_support
        self.assertEqual(schema_support(), {'protocol': 1, 'required': 2, 'compatibility': 2})
