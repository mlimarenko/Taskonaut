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
                            encryption_key=Fernet.generate_key().decode())
        bootstrap = settings.model_copy(update={'auth_login_policy_bootstrap': 'sso'})
        changed = settings.model_copy(update={'session_secret': 'y' * 40})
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
                CREATE TABLE users(id TEXT PRIMARY KEY,kind TEXT,email TEXT,name TEXT,created_at TEXT,enabled INTEGER,is_active INTEGER);
                CREATE TABLE user_roles(email TEXT,role TEXT,revision INTEGER);
                CREATE TABLE external_identities(issuer TEXT,subject TEXT,email TEXT,user_id TEXT);
                CREATE TABLE taskonaut_users(id TEXT PRIMARY KEY,enabled INTEGER,auth_version INTEGER,role TEXT,password TEXT);
            ''')
            # No named local administrator: local not ready; SSO ready with clean config
            self.assertEqual(readiness_in(db, settings, roles), (False, True))
            # A disabled named local administrator does not make local ready
            db.execute("INSERT INTO users VALUES('local:aaa','local','','Admin','now',1,1)")
            db.execute("INSERT INTO taskonaut_users VALUES('local:aaa',0,1,'admin','scrypt:hash')")
            self.assertEqual(readiness_in(db, settings, roles), (False, True))
            # Enabled named local administrator makes local ready
            db.execute("UPDATE taskonaut_users SET enabled=1")
            self.assertEqual(readiness_in(db, settings, roles), (True, True))
            # Disabling via users.enabled revokes local readiness
            db.execute("UPDATE users SET enabled=0")
            self.assertEqual(readiness_in(db, settings, roles), (False, True))
            db.execute("UPDATE users SET enabled=1, is_active=0")
            self.assertEqual(readiness_in(db, settings, roles), (False, True))
            db.execute("UPDATE users SET is_active=1")
            # An oidc admin user without external binding blocks sso readiness
            db.execute("INSERT INTO users VALUES('historical','oidc','admin@example.test','Admin','now',1,1)")
            self.assertEqual(readiness_in(db, settings, roles), (True, False))
            db.execute("INSERT INTO external_identities VALUES(?, 'subject', 'admin@example.test', 'historical')",
                       (settings.oidc_issuer,))
            self.assertEqual(readiness_in(db, settings, roles), (True, True))
            # Disabling the local administrator removes local but keeps sso
            db.execute("UPDATE taskonaut_users SET enabled=0")
            local, sso = readiness_in(db, settings, roles)
            self.assertEqual((local, sso), (False, True))
            self.assertEqual(supported_modes(settings, local, sso), ['sso'])
            # Restoring local restores both
            db.execute("UPDATE taskonaut_users SET enabled=1")
            local, sso = readiness_in(db, settings, roles)
            self.assertEqual((local, sso), (True, True))
            self.assertEqual(supported_modes(settings, local, sso), ['local', 'sso', 'both'])
