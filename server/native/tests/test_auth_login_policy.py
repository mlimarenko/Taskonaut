"""Authentication mode boundaries and persisted-policy readiness."""

import sqlite3
import unittest
from contextlib import closing
from types import SimpleNamespace

from app.authentication import readiness_in, supported_modes
from app.config import Settings
from app.database import SQLiteConnection, runtime_fingerprint
from app.user_roles import UserRoles
from cryptography.fernet import Fernet

from taskonaut.product_config import ProductConfigurationError, load_product_config, select_core


class AuthenticationPolicyTests(unittest.TestCase):
    def test_static_fingerprint_excludes_bootstrap_but_tracks_credentials(self):
        settings = Settings(_env_file=None, session_secret='x' * 40,
                            encryption_key=Fernet.generate_key().decode(),
                            workspace_password='a-long-workspace-password')
        bootstrap = settings.model_copy(update={'auth_login_policy_bootstrap': 'sso'})
        changed = settings.model_copy(update={'workspace_password': 'a-different-workspace-password'})
        self.assertEqual(runtime_fingerprint(settings), runtime_fingerprint(bootstrap))
        self.assertNotEqual(runtime_fingerprint(settings), runtime_fingerprint(changed))

    def test_standalone_rejects_retired_and_unsupported_policy(self):
        self.assertEqual(load_product_config({'AUTH_LOGIN_POLICY_BOOTSTRAP': 'local'}).product_mode, 'standalone')
        for mode in ('sso', 'both', 'invalid', ''):
            with self.subTest(mode=mode), self.assertRaises(ProductConfigurationError):
                load_product_config({'AUTH_LOGIN_POLICY_BOOTSTRAP': mode})
        for mode in ('local', 'sso', 'both', 'invalid', ''):
            with self.subTest(retired=mode), self.assertRaises(ProductConfigurationError):
                load_product_config({'AUTH_LOGIN_POLICY': mode})
        with self.assertRaises(ProductConfigurationError):
            select_core({'PASSWORD_LOGIN_ENABLED': 'false'})

    def test_readiness_rejects_unbound_and_disabled_admins(self):
        settings = Settings(_env_file=None, taskonaut_native_schema='main',
                            workspace_password='a-long-workspace-password',
                            oidc_issuer='https://identity.example.test', oidc_client_id='browser',
                            oidc_client_secret='test-secret',
                            oidc_allowed_endpoint_origins=['https://identity.example.test'],
                            organization_allowed_domains='example.test',
                            organization_admin_emails='admin@example.test',
                            session_secret='x' * 40, encryption_key=Fernet.generate_key().decode())
        roles = UserRoles(SimpleNamespace(schema_updates=False), settings)
        with closing(sqlite3.connect(':memory:', factory=SQLiteConnection)) as db:
            db.row_factory = sqlite3.Row
            db.executescript('''
                CREATE TABLE users(id TEXT,kind TEXT,email TEXT,enabled INTEGER);
                CREATE TABLE user_roles(email TEXT,role TEXT,revision INTEGER);
                CREATE TABLE external_identities(issuer TEXT,subject TEXT,email TEXT,user_id TEXT);
                CREATE TABLE taskonaut_users(id TEXT,enabled INTEGER,auth_version INTEGER);
            ''')
            self.assertEqual(readiness_in(db, settings, roles), (True, True))
            db.execute("INSERT INTO users VALUES('historical','oidc','admin@example.test',1)")
            self.assertEqual(readiness_in(db, settings, roles), (True, False))
            db.execute("INSERT INTO external_identities VALUES(?, 'subject', 'admin@example.test', 'historical')",
                       (settings.oidc_issuer,))
            self.assertEqual(readiness_in(db, settings, roles), (True, True))
            db.execute("INSERT INTO taskonaut_users VALUES('historical',0,7)")
            db.execute("INSERT INTO taskonaut_users VALUES('shared:password:admin',0,3)")
            local, sso = readiness_in(db, settings, roles)
            self.assertEqual((local, sso), (False, False))
            self.assertEqual(supported_modes(settings, local, sso), [])
            self.assertEqual(db.execute('SELECT enabled,auth_version FROM taskonaut_users ORDER BY id').fetchall()[0][:], (0, 7))
