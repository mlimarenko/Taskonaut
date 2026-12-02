"""Source connector schema: one instance identity with enforced references.

The fresh baseline stores every connector under an explicit connection instance
UUID. These tests read the real SQLite shape created by the owning initializers
and prove the constraints and access indexes that consumers rely on. PostgreSQL
admission at migrate entry is covered by ``test_prepared_source_admission``.
"""
import tempfile
import unittest
from pathlib import Path

from app.db import Store
from app.schema_initializers import (
    initialize_github,
    initialize_github_repositories,
    initialize_personal_slack,
)


class SourceConnectorSchemaTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix='connector-schema-')
        self.addCleanup(self.directory.cleanup)
        self.store = Store(Path(self.directory.name))
        self.addCleanup(self.store.close)
        initialize_personal_slack(self.store)
        initialize_github(self.store)
        initialize_github_repositories(self.store)

    @staticmethod
    def columns(conn, table):
        return {row[0] for row in conn.execute(
            'SELECT name FROM pragma_table_info(?)', (table,)).fetchall()}

    def instance(self, provider='github', name='Organization', encrypted=None, label=''):
        self.instances = getattr(self, 'instances', 0) + 1
        instance_id = f'00000000-0000-4000-8000-{self.instances:0>12}'
        with self.store.connect() as conn:
            conn.execute(
                'INSERT INTO connections(instance_id,provider,name,encrypted,label,updated_at) VALUES(?,?,?,?,?,?)',
                (instance_id, provider, name, encrypted, label, '2026-11-28T00:00:00+00:00'))
        return instance_id

    def integrity(self, statement, parameters=()):
        with self.store.connect() as conn, self.assertRaises(Exception) as caught:
            conn.execute(statement, parameters)
        self.assertIn('constraint', str(caught.exception).lower())

    def test_connection_instance_identity_and_generation(self):
        instance_id = self.instance()
        with self.store.connect() as conn:
            row = conn.execute('SELECT provider,name,encrypted,generation FROM connections WHERE instance_id=?',
                               (instance_id,)).fetchone()
            self.assertEqual(tuple(row), ('github', 'Organization', None, 1))
        self.integrity('INSERT INTO connections(instance_id,provider,name,label,updated_at) VALUES(?,?,?,?,?)',
                       ('00000000-0000-4000-8000-000000000099', 'github', 'Organization', '',
                        '2026-11-28T00:00:00+00:00'))
        self.instance(provider='slack', name='Organization')
        with self.store.connect() as conn:
            self.assertEqual(self.columns(conn, 'connections'),
                             {'instance_id', 'provider', 'name', 'encrypted', 'label',
                              'generation', 'updated_at'})
        self.integrity('INSERT INTO connections(instance_id,provider,name,label,updated_at) '
                       'VALUES(?,?,?,?,?)',
                       (None, 'github', 'Null identity', '', '2026-11-28T00:00:00+00:00'))
        self.integrity('UPDATE connections SET generation=0 WHERE instance_id=?', (instance_id,))

    def test_optional_policy_row_carries_only_its_own_defaults(self):
        instance_id = self.instance()
        with self.store.connect() as conn:
            conn.execute('INSERT INTO connection_policies(instance_id) VALUES(?)', (instance_id,))
            row = conn.execute('SELECT enabled,read_only,excluded_tools '
                               'FROM connection_policies WHERE instance_id=?', (instance_id,)).fetchone()
            self.assertEqual(tuple(row), (1, 0, '[]'))
            columns = {row[0] for row in conn.execute(
                'SELECT name FROM pragma_table_info(?)', ('connection_policies',)).fetchall()}
            self.assertEqual(columns, {'instance_id', 'enabled', 'read_only', 'checked_at',
                                       'check_status', 'excluded_tools'})
        self.integrity('INSERT INTO connection_policies(instance_id) VALUES(?)',
                       ('00000000-0000-4000-8000-000000000099',))

    def test_audit_keeps_numeric_history_with_its_exact_instance(self):
        instance_id = self.instance()
        with self.store.connect() as conn:
            for action in ('connected', 'verified'):
                conn.execute('INSERT INTO connection_audit(instance_id,action,actor,created_at) '
                             'VALUES(?,?,?,?)', (instance_id, action, 'Organization admin',
                                                 '2026-11-28T00:00:00+00:00'))
            self.assertEqual(
                conn.execute('SELECT MAX(id) FROM connection_audit WHERE instance_id=?',
                             (instance_id,)).fetchone()[0], 2)
            self.assertIn('idx_connection_audit_instance',
                          {row[0] for row in conn.execute(
                              "SELECT name FROM sqlite_master WHERE type='index'").fetchall()})
        # A preserved audit row pins its exact instance: no detached history.
        self.integrity('DELETE FROM connections WHERE instance_id=?', (instance_id,))
        self.integrity('INSERT INTO connection_audit(instance_id,action,actor,created_at) VALUES(?,?,?,?)',
                       ('00000000-0000-4000-8000-000000000099', 'connected', 'admin',
                        '2026-11-28T00:00:00+00:00'))
        with self.store.connect() as conn:
            rows = conn.execute('SELECT id,instance_id FROM connection_audit ORDER BY id').fetchall()
            self.assertEqual([tuple(row) for row in rows],
                             [(1, instance_id), (2, instance_id)])

    def test_oauth_state_pairs_instance_with_expected_generation(self):
        instance_id = self.instance()
        with self.store.connect() as conn:
            conn.execute('INSERT INTO oauth_states VALUES(?,?,?,?,?,?)',
                         ('state', 'github_app', 'session', 1.0, instance_id, 3))
            conn.execute('INSERT INTO oauth_states VALUES(?,?,?,?,?,?)',
                         ('personal', 'slack', 'session', 1.0, None, None))
        self.integrity('INSERT INTO oauth_states VALUES(?,?,?,?,?,?)',
                       ('half', 'github_app', 'session', 1.0, '00000000-0000-4000-8000-000000000099', None))
        self.integrity('INSERT INTO oauth_states VALUES(?,?,?,?,?,?)',
                       ('orphan', 'github_app', 'session', 1.0, '00000000-0000-4000-8000-000000000099', 1))
        self.integrity('INSERT INTO oauth_states VALUES(?,?,?,?,?,?)',
                       ('zero', 'github_app', 'session', 1.0, instance_id, 0))
        with self.store.connect() as conn:
            conn.execute('DELETE FROM connections WHERE instance_id=?', (instance_id,))
            self.assertEqual(conn.execute(
                "SELECT state_hash FROM oauth_states WHERE state_hash='state'").fetchall(), [])

    def test_github_app_and_repository_inventory_are_instance_scoped(self):
        instance_id = self.instance()
        with self.store.connect() as conn:
            conn.execute('INSERT INTO github_app(instance_id,encrypted) VALUES(?,?)', (instance_id, 'sealed'))
            conn.execute('INSERT INTO github_repositories(instance_id,installation_id,repository_id,'
                         'owner_id,full_name,aliases) VALUES(?,?,?,?,?,?)',
                         (instance_id, 7, 11, 3, 'org/repo', '["org/repo"]'))
            self.assertEqual(conn.execute(
                'SELECT COUNT(*) FROM github_repositories WHERE installation_id=?', (7,)).fetchone()[0], 1)
            self.assertIn('github_repositories_installation',
                          {row[0] for row in conn.execute(
                              "SELECT name FROM sqlite_master WHERE type='index'").fetchall()})
        self.integrity('INSERT INTO github_app(instance_id,encrypted) VALUES(?,?)', (instance_id, 'again'))
        self.integrity('INSERT INTO github_app(instance_id,encrypted) VALUES(?,?)',
                       ('00000000-0000-4000-8000-000000000099', 'sealed'))
        self.integrity('INSERT INTO github_repositories(instance_id,installation_id,repository_id,'
                       'owner_id,full_name,aliases) VALUES(?,?,?,?,?,?)',
                       (instance_id, 7, 11, 4, 'org/other', '[]'))

    def test_personal_slack_grants_and_states_key_their_own_instance(self):
        # Personal Slack instances are owner-derived and need no shared connection row.
        personal, other = '4d1c7d7f-0f3f-5f2a-8c2f-0b0f0c0d0e0f', '5e2d8e80-1a4a-5a3b-9d3a-1c1a1d1e1f10'
        self.instance()
        with self.store.connect() as conn:
            conn.execute("INSERT INTO users(id,kind,email,name,created_at,updated_at) "
                         "VALUES(?,?,?,?,?,?)", ('owner', 'local', 'owner@example.invalid', 'Owner',
                                                 '2026-11-28T00:00:00+00:00', '2026-11-28T00:00:00+00:00'))
            for instance_id, name in ((personal, 'Personal'), (other, 'Second')):
                conn.execute('INSERT INTO personal_slack_grants(owner_id,instance_id,name,revision,'
                             'created_at,updated_at) VALUES(?,?,?,?,?,?)',
                             ('owner', instance_id, name, 'secret',
                              '2026-11-28T00:00:00+00:00', '2026-11-28T00:00:00+00:00'))
            self.assertEqual(self.columns(conn, 'personal_slack_grants'),
                             {'owner_id', 'instance_id', 'name', 'revision', 'encrypted', 'label',
                              'health', 'enabled', 'read_only', 'excluded_tools', 'policy_audit',
                              'created_at', 'updated_at'})
            self.assertEqual(self.columns(conn, 'personal_slack_states'),
                             {'state_hash', 'session_hash', 'owner_id', 'instance_id', 'revision', 'expires'})
            row = conn.execute('SELECT enabled,read_only,excluded_tools,policy_audit,health '
                               'FROM personal_slack_grants WHERE instance_id=?', (personal,)).fetchone()
            self.assertEqual(tuple(row), (1, 1, '[]', None, 'absent'))
            conn.execute('INSERT INTO personal_slack_states VALUES(?,?,?,?,?,?)',
                         ('state', 'session', 'owner', personal, 'secret', 1.0))
            indexes = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'").fetchall()}
            self.assertIn('personal_slack_states_instance', indexes)
            self.assertIn('personal_slack_states_grant', indexes)
        self.integrity('INSERT INTO personal_slack_grants(owner_id,instance_id,name,revision,'
                       'created_at,updated_at) VALUES(?,?,?,?,?,?)',
                       ('owner', personal, 'Duplicate', 'another',
                        '2026-11-28T00:00:00+00:00', '2026-11-28T00:00:00+00:00'))
        self.integrity('INSERT INTO personal_slack_grants(owner_id,instance_id,name,revision,'
                       'created_at,updated_at) VALUES(?,?,?,?,?,?)',
                       ('owner', '6f3e9f91-2b5b-5b4c-ae4b-2d2b2e2f2a21', 'Personal', 'another',
                        '2026-11-28T00:00:00+00:00', '2026-11-28T00:00:00+00:00'))
        self.integrity('INSERT INTO personal_slack_grants(owner_id,instance_id,name,revision,'
                       'created_at,updated_at) VALUES(?,?,?,?,?,?)',
                       ('stranger', '7a4f0a02-3c6c-5c5d-bf5c-3e3c3f3a3b32', 'Personal', 'another',
                        '2026-11-28T00:00:00+00:00', '2026-11-28T00:00:00+00:00'))
        self.integrity('INSERT INTO personal_slack_states VALUES(?,?,?,?,?,?)',
                       ('orphan', 'session', 'owner', '8b5a1b13-4d7d-5d6e-ca6d-4f4d4a4b4c43', 'secret', 1.0))
        with self.store.connect() as conn:
            conn.execute('DELETE FROM personal_slack_grants WHERE owner_id=? AND instance_id=?',
                         ('owner', personal))
            self.assertEqual(conn.execute('SELECT COUNT(*) FROM personal_slack_states').fetchone()[0], 0)


if __name__ == '__main__':
    unittest.main()
