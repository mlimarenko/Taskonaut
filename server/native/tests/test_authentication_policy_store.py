import sqlite3
import unittest
from contextlib import contextmanager
from types import SimpleNamespace

from app.authentication import policy_in, seed_authentication_policy, seed_authentication_policy_in
from app.database import sqlite_connection


class PolicyStoreTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite_connection(':memory:')
        self.conn.execute("ATTACH DATABASE ':memory:' AS native")
        self.conn.executescript('''
            CREATE TABLE authentication_policy (id INTEGER PRIMARY KEY, login_policy TEXT,
                revision INTEGER, updated_by TEXT, updated_at TEXT);
            CREATE TABLE users (id TEXT PRIMARY KEY, kind TEXT, email TEXT, enabled INTEGER);
            CREATE TABLE user_roles (email TEXT, role TEXT, revision INTEGER);
            CREATE TABLE external_identities (issuer TEXT, subject TEXT, email TEXT, user_id TEXT);
            CREATE TABLE native.taskonaut_users (id TEXT PRIMARY KEY, enabled INTEGER, auth_version INTEGER,
                role TEXT, password TEXT);
        ''')
        self.settings = SimpleNamespace(
            taskonaut_native_schema='native', auth_login_policy_bootstrap='local', cloudflare_access_login=False,
            oidc_issuer='https://issuer.example', oidc_enabled=lambda: False,
            organization_admins=lambda: set(), organization_identity_allowed=lambda email: True,
        )
        self.store = SimpleNamespace(connect=self.connect, schema_updates=False)

    @contextmanager
    def connect(self):
        try:
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def tearDown(self):
        self.conn.close()

    def test_seed_is_once_and_does_not_reinterpret_bootstrap(self):
        self.conn.execute("INSERT INTO users VALUES('local:aaa','local','',1)")
        self.conn.execute("INSERT INTO native.taskonaut_users VALUES('local:aaa',1,1,'admin','scrypt:hash')")
        self.conn.commit()
        self.assertEqual(seed_authentication_policy(self.store, self.settings).revision, 1)
        self.settings.auth_login_policy_bootstrap = 'invalid'
        self.assertEqual(seed_authentication_policy(self.store, self.settings).login_policy, 'local')
        self.assertEqual(policy_in(self.conn).revision, 1)

    def test_disabled_native_projection_rejects_seed_without_changing_controls(self):
        self.conn.execute("INSERT INTO users VALUES('local:aaa','local','',1)")
        self.conn.execute("INSERT INTO native.taskonaut_users VALUES('local:aaa',0,1,'admin','scrypt:hash')")
        self.conn.commit()
        with self.assertRaises(ValueError):
            seed_authentication_policy(self.store, self.settings)
        self.assertIsNone(self.conn.execute('SELECT 1 FROM authentication_policy').fetchone())
        row = self.conn.execute('SELECT enabled,auth_version FROM native.taskonaut_users').fetchone()
        self.assertEqual((row['enabled'], row['auth_version']), (0, 1))

    def test_missing_policy_and_missing_native_schema_fail_closed(self):
        with self.assertRaises(ValueError):
            policy_in(self.conn)
        self.settings.taskonaut_native_schema = ''
        with self.assertRaises(ValueError):
            seed_authentication_policy(self.store, self.settings)

    def test_existing_policy_is_validated_without_rewriting_attribution(self):
        self.conn.execute("INSERT INTO authentication_policy VALUES (1,'local',7,'reviewed-admin','stamp')")
        self.conn.execute("INSERT INTO users VALUES('local:aaa','local','',1)")
        self.conn.execute("INSERT INTO native.taskonaut_users VALUES('local:aaa',0,1,'admin','scrypt:hash')")
        self.conn.commit()
        self.conn.begin_write()
        with self.assertRaises(ValueError):
            seed_authentication_policy_in(self.conn, self.store, self.settings)
        self.conn.rollback()
        row = self.conn.execute('SELECT login_policy,revision,updated_by,updated_at FROM authentication_policy').fetchone()
        self.assertEqual(tuple(row), ('local', 7, 'reviewed-admin', 'stamp'))
        self.assertEqual(tuple(self.conn.execute('SELECT enabled,auth_version FROM native.taskonaut_users').fetchone()), (0, 1))

    def test_existing_ready_policy_uses_caller_transaction_and_ignores_bootstrap(self):
        self.conn.execute("INSERT INTO users VALUES('local:aaa','local','',1)")
        self.conn.execute("INSERT INTO native.taskonaut_users VALUES('local:aaa',1,1,'admin','scrypt:hash')")
        self.conn.execute("INSERT INTO authentication_policy VALUES (1,'local',7,'reviewed-admin','stamp')")
        self.conn.commit()
        self.settings.auth_login_policy_bootstrap = 'invalid'
        self.conn.begin_write()
        policy = seed_authentication_policy_in(self.conn, self.store, self.settings)
        self.assertEqual((policy.login_policy, policy.revision), ('local', 7))
        self.assertTrue(self.conn.in_transaction)
        row = self.conn.execute('SELECT login_policy,revision,updated_by,updated_at FROM authentication_policy').fetchone()
        self.assertEqual(tuple(row), ('local', 7, 'reviewed-admin', 'stamp'))
        self.conn.rollback()

    def test_sso_first_enrollment_requires_intact_native_relation(self):
        self.settings.oidc_enabled = lambda: True
        self.settings.organization_admins = lambda: {'admin@example.test'}
        self.settings.auth_login_policy_bootstrap = 'sso'
        self.conn.execute('DROP TABLE native.taskonaut_users')
        self.conn.commit()
        with self.assertRaises(sqlite3.OperationalError):
            seed_authentication_policy(self.store, self.settings)
        self.assertIsNone(self.conn.execute('SELECT 1 FROM authentication_policy').fetchone())
        self.conn.execute('CREATE TABLE native.taskonaut_users (id TEXT PRIMARY KEY, enabled INTEGER)')
        self.conn.commit()
        with self.assertRaises(sqlite3.OperationalError):
            seed_authentication_policy(self.store, self.settings)

    def configure_access(self):
        self.settings.cloudflare_access_login = True
        self.settings.cloudflare_access_team_domain = 'team.cloudflareaccess.com'
        self.settings.cloudflare_access_audience = 'access-audience'
        self.settings.cloudflare_access_broker_audience = ''
        self.settings.cloudflare_access_webhook_paths = []
        self.settings.auth_login_policy_bootstrap = 'sso'
        self.settings.organization_admins = lambda: {'admin@example.test'}

    def test_access_only_bootstrap_and_saved_policy(self):
        self.configure_access()
        result = seed_authentication_policy(self.store, self.settings)
        self.assertEqual((result.login_policy, result.revision), ('sso', 1))
        self.settings.auth_login_policy_bootstrap = 'local'
        self.assertEqual(seed_authentication_policy(self.store, self.settings), result)

    def test_access_admin_requires_correct_binding_and_enabled_controls(self):
        self.configure_access()
        self.conn.execute("INSERT INTO users VALUES('access:admin','cloudflare','admin@example.test',1)")
        self.conn.execute("INSERT INTO external_identities VALUES('https://issuer.example','sub','admin@example.test','access:admin')")
        self.conn.execute("INSERT INTO native.taskonaut_users VALUES('access:admin',1,7,'admin','scrypt:hash')")
        self.conn.commit()
        with self.assertRaises(ValueError):
            seed_authentication_policy(self.store, self.settings)
        self.conn.execute("UPDATE external_identities SET issuer='https://team.cloudflareaccess.com'")
        self.conn.execute("UPDATE native.taskonaut_users SET enabled=0")
        self.conn.commit()
        with self.assertRaises(ValueError):
            seed_authentication_policy(self.store, self.settings)
        self.assertEqual(tuple(self.conn.execute('SELECT enabled,auth_version FROM native.taskonaut_users').fetchone()), (0, 7))
        self.conn.execute("UPDATE native.taskonaut_users SET enabled=1")
        self.conn.execute("UPDATE users SET enabled=0")
        self.conn.commit()
        with self.assertRaises(ValueError):
            seed_authentication_policy(self.store, self.settings)
        self.conn.execute("UPDATE users SET enabled=1")
        self.conn.commit()
        self.assertEqual(seed_authentication_policy(self.store, self.settings).login_policy, 'sso')

    def test_access_first_enrollment_requires_native_controls(self):
        self.configure_access()
        self.conn.execute('DROP TABLE native.taskonaut_users')
        self.conn.commit()
        with self.assertRaises(sqlite3.OperationalError):
            seed_authentication_policy(self.store, self.settings)

    def test_access_first_enrollment_requires_configured_audience(self):
        self.configure_access()
        self.settings.cloudflare_access_audience = ''
        with self.assertRaises(ValueError):
            seed_authentication_policy(self.store, self.settings)
