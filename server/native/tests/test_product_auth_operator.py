"""One sign-in-policy mutation owner and its operator transport gates."""

import unittest
from types import SimpleNamespace

from app.authentication import (
    PolicyConflict,
    PolicyError,
    PolicyNoAdministrator,
    PolicyNotConfigured,
    apply_policy_in,
)
from app.database import sqlite_connection
from app.user_roles import UserRoles

from taskonaut.product_auth_cli import AuthOperatorError, verify_scope

SCHEMA = '''
    CREATE TABLE authentication_policy(id INTEGER PRIMARY KEY, login_policy TEXT, revision INTEGER,
        updated_by TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '');
    CREATE TABLE users(id TEXT PRIMARY KEY, kind TEXT, email TEXT, name TEXT, created_at TEXT, enabled INTEGER);
    CREATE TABLE user_roles(email TEXT, role TEXT, revision INTEGER, updated_by TEXT, updated_at TEXT);
    CREATE TABLE external_identities(issuer TEXT, subject TEXT, email TEXT, user_id TEXT);
    CREATE TABLE login_states(state_hash TEXT);
    CREATE TABLE native.taskonaut_users(id TEXT PRIMARY KEY, enabled INTEGER, auth_version INTEGER,
        role TEXT, password TEXT);
'''


class PolicyOwnerTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite_connection(':memory:')
        self.conn.execute("ATTACH DATABASE ':memory:' AS native")
        self.conn.executescript(SCHEMA)
        self.conn.execute("INSERT INTO authentication_policy VALUES(1,'sso',1,'bootstrap','then')")
        self.conn.execute("INSERT INTO login_states VALUES('pending')")
        self.conn.execute("INSERT INTO users VALUES('local:aaa','local','','Admin','now',1)")
        self.conn.execute("INSERT INTO native.taskonaut_users VALUES('local:aaa',1,1,'admin','scrypt:hash')")
        self.conn.commit()
        self.settings = SimpleNamespace(
            taskonaut_native_schema='native', cloudflare_access_login=False, oidc_issuer='https://issuer.example',
            oidc_enabled=lambda: True,
            organization_admins=lambda: {'admin@example.test'},
            organization_identity_allowed=lambda email: True,
        )
        self.roles = UserRoles(SimpleNamespace(schema_updates=False), self.settings)

    def tearDown(self):
        self.conn.close()

    def apply(self, **values):
        body = {'mode': 'both', 'revision': 1, 'actor': 'operator:admin@example.test'} | values
        return apply_policy_in(self.conn, self.settings, self.roles, **body)

    def policy(self):
        return self.conn.execute('SELECT login_policy,revision,updated_by FROM authentication_policy').fetchone()

    def test_enabling_password_records_operator_and_clears_pending_states(self):
        policy, local, sso, changed = self.apply()
        self.assertTrue(changed)
        self.assertTrue(local)
        self.assertTrue(sso)
        self.assertEqual((policy.login_policy, policy.revision), ('both', 2))
        row = self.policy()
        self.assertEqual((row['login_policy'], row['revision']), ('both', 2))
        self.assertEqual(row['updated_by'], 'operator:admin@example.test')
        self.assertEqual(self.conn.execute('SELECT count(*) FROM login_states').fetchone()[0], 0)

    def test_stale_revision_is_refused_without_writing(self):
        with self.assertRaises(PolicyConflict):
            self.apply(revision=2)
        row = self.policy()
        self.assertEqual((row['login_policy'], row['revision'], row['updated_by']), ('sso', 1, 'bootstrap'))
        self.assertEqual(self.conn.execute('SELECT count(*) FROM login_states').fetchone()[0], 1)

    def test_local_mode_does_not_require_workspace_password(self):
        policy, local, sso, changed = self.apply(mode='local')
        self.assertTrue(changed)
        self.assertTrue(local)
        self.assertTrue(sso)
        self.assertEqual((policy.login_policy, policy.revision), ('local', 2))
        row = self.policy()
        self.assertEqual((row['login_policy'], row['revision']), ('local', 2))
        self.assertEqual(self.conn.execute('SELECT count(*) FROM login_states').fetchone()[0], 0)

    def test_missing_oidc_refuses_sso_modes(self):
        self.settings.oidc_enabled = lambda: False
        self.conn.execute("UPDATE authentication_policy SET login_policy='local'")
        for mode in ('sso', 'both'):
            with self.subTest(mode=mode), self.assertRaises(PolicyNotConfigured):
                self.apply(mode=mode)
        self.assertEqual(self.policy()['revision'], 1)

    def test_policy_without_usable_administrator_is_refused(self):
        self.conn.execute("INSERT INTO users VALUES('local:bbb','local','','Admin','now',0)")
        self.conn.execute("INSERT INTO native.taskonaut_users VALUES('local:bbb',0,1,'admin','scrypt:hash')")
        self.conn.execute(
            "INSERT INTO users VALUES('oidc:admin','oidc','admin@example.test','Admin','now',0)",
        )
        with self.assertRaises(PolicyNoAdministrator):
            self.apply()
        self.assertEqual(self.policy()['revision'], 1)

    def test_already_stored_mode_reports_no_change(self):
        self.conn.execute("UPDATE authentication_policy SET login_policy='both',revision=5,updated_by='earlier'")
        policy, _, _, changed = self.apply(revision=5)
        self.assertFalse(changed)
        self.assertEqual(policy.revision, 5)
        self.assertEqual(self.policy()['updated_by'], 'earlier')

    def test_invalid_input_is_refused(self):
        for values in (
            {'actor': '  '}, {'mode': 'password'}, {'revision': 0}, {'revision': True},
        ):
            with self.subTest(values=values), self.assertRaises(PolicyError):
                self.apply(**values)

    def test_unacknowledged_update_fails_closed(self):
        class DropUpdate:
            def __init__(self, conn):
                self.conn = conn

            def execute(self, statement, parameters=()):
                if statement.lstrip().upper().startswith('UPDATE AUTHENTICATION_POLICY'):
                    return self.conn.execute('SELECT 1 WHERE 0')
                return self.conn.execute(statement, parameters)

        with self.assertRaises(PolicyError) as raised:
            body = {'mode': 'both', 'revision': 1, 'actor': 'operator:admin@example.test'}
            apply_policy_in(DropUpdate(self.conn), self.settings, self.roles, **body)
        self.assertIn('not acknowledged', str(raised.exception))
        self.assertEqual(self.policy()['revision'], 1)


class OperatorScopeTests(unittest.TestCase):
    def config(self, **values):
        base = dict(
            product_mode='existing', role='api', local_rehearsal=False,
            native_schema='next', product_schema='product',
        )
        base.update(values)
        return SimpleNamespace(**base)

    def body(self, **values):
        base = dict(native_schema='next', product_schema='product')
        base.update(values)
        return SimpleNamespace(**base)

    def test_only_the_existing_product_api_role_may_change_policy(self):
        with self.assertRaises(AuthOperatorError):
            verify_scope(self.config(product_mode='standalone'), self.body())
        with self.assertRaises(AuthOperatorError):
            verify_scope(self.config(role='worker'), self.body())
        with self.assertRaises(AuthOperatorError):
            verify_scope(self.config(native_schema=''), self.body())

    def test_schema_scope_must_match_the_installation(self):
        with self.assertRaises(AuthOperatorError):
            verify_scope(self.config(), self.body(native_schema='other'))
        with self.assertRaises(AuthOperatorError):
            verify_scope(self.config(), self.body(product_schema='other'))

    def test_matching_scope_is_accepted(self):
        config = verify_scope(self.config(), self.body())
        self.assertEqual(config.role, 'api')
