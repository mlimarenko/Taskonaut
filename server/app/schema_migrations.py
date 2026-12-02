"""Offline schema setup and fail-closed, opt-in PostgreSQL runtime admission.

Increment SCHEMA_REVISION when changing any initializer or default/backfill below.
The migrator holds the exclusive runtime lock through the final readiness receipt.
It never imports app.main, constructs clients, or starts application lifecycles.
"""
import argparse
import base64
import json
import threading
import weakref
from dataclasses import dataclass
from pathlib import Path

from .database import DatabaseError, identifier

SCHEMA_REVISION = 2
# One fresh baseline; compatibility is the same exact revision.
SCHEMA_COMPATIBILITY_REVISION = 2
# Dependency order; optional features are prepared even when disabled at runtime.
COMPONENTS = (
    'external_identities', 'session_privacy', 'personal_slack', 'user_roles', 'authentication_policy', 'sandbox_settings', 'github_repositories', 'github_write_access',
    'github', 'repository_context', 'session_pull_requests', 'durable_runner', 'prepared_sandboxes',
    'user_preferences', 'environments', 'infrastructure_costs', 'spend', 'agents',
    'tracing', 'credentials', 'skills', 'memory', 'memory_review', 'skill_learning', 'lens_feedback',
    'session_titles', 'automations', 'automation_events', 'automation_tools', 'automation_permissions',
    'model_tools', 'session_folders', 'media_shares', 'computer', 'github_setup', 'swarms', 'swarm_collaboration', 'swarm_chat',
    'coordinator_handoff',
    'broker_ownership', 'performance',
    'session_journal', 'goals', 'slack_sources', 'published_artifacts', 'computer_operations', 'broker_payloads',
    'session_events', 'slack_notifications',
)


def schema_support():
    """The single exact baseline this binary admits."""
    return {'protocol': 1, 'required': SCHEMA_REVISION, 'compatibility': SCHEMA_COMPATIBILITY_REVISION}


def schema_digest(revision=SCHEMA_REVISION):
    return json.loads(Path(__file__).with_name('schema_versions.json').read_text())[str(revision)]


# Material connection keys and references of this baseline. Runtime admission
# reads them back from pg_catalog; it never parses DDL text or a migration ledger.
MATERIAL_KEYS = {
    'connections': {'primary': ('instance_id',), 'unique': (('provider', 'name'),)},
    'connection_policies': {'primary': ('instance_id',)},
    'connection_audit': {'primary': ('id',)},
    'oauth_states': {'primary': ('state_hash',)},
    'github_app': {'primary': ('instance_id',)},
    'github_repositories': {'primary': ('instance_id', 'installation_id', 'repository_id')},
    'personal_slack_grants': {'primary': ('owner_id', 'instance_id'),
                              'unique': (('instance_id',), ('owner_id', 'name'))},
    'personal_slack_states': {'primary': ('state_hash',)},
    'slack_events': {'primary': ('instance_id', 'event_id')},
    'slack_threads': {'primary': ('instance_id', 'team_id', 'channel', 'thread_ts'),
                      'unique': (('run_id',),)},
    'slack_receipts': {'primary': ('instance_id', 'event_id'),
                       'unique': (('instance_id', 'team_id', 'channel', 'message_ts'),)},
    'users': {'primary': ('id',),
              'unique': (('slack_instance_id', 'slack_team_id', 'slack_user_id'),)},
}
# (child table, child column, parent table, parent column, ON DELETE action)
MATERIAL_REFERENCES = (
    ('connection_policies', 'instance_id', 'connections', 'instance_id', 'c'),
    ('connection_audit', 'instance_id', 'connections', 'instance_id', 'r'),
    ('oauth_states', 'instance_id', 'connections', 'instance_id', 'c'),
    ('github_app', 'instance_id', 'connections', 'instance_id', 'c'),
    ('github_repositories', 'instance_id', 'connections', 'instance_id', 'c'),
    ('personal_slack_grants', 'owner_id', 'users', 'id', 'a'),
    ('personal_slack_states', ('owner_id', 'instance_id'),
     'personal_slack_grants', ('owner_id', 'instance_id'), 'c'),
    ('slack_events', 'run_id', 'runs', 'id', 'a'),
    ('slack_threads', 'run_id', 'runs', 'id', 'a'),
    ('slack_receipts', 'run_id', 'runs', 'id', 'a'),
    ('users', 'linked_user_id', 'users', 'id', 'a'),
)


def verify_schema_structure(owner, schema):
    """Compare material connector keys and references with the baseline contract.

    A same-revision database with different keys, references or uniqueness is a
    foreign schema even when its receipt matches, so it is refused before any
    restamp.
    """
    tables = sorted(MATERIAL_KEYS)
    keys = {name: {'primary': None, 'unique': set()} for name in tables}
    rows = owner.execute('''SELECT t.relname, c.contype, c.convalidated,
            (SELECT array_agg(a.attname ORDER BY k.ord)
               FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum,ord)
               JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.attnum)
        FROM pg_constraint c
        JOIN pg_class t ON t.oid=c.conrelid
        JOIN pg_namespace n ON n.oid=t.relnamespace
        WHERE n.nspname=%s AND c.contype IN ('p','u') AND t.relname=ANY(%s)''', (schema, tables)).fetchall()
    for name, kind, validated, columns in rows:
        columns = tuple(columns or ())
        if kind == 'p':
            keys[name]['primary'] = columns if validated else None
        else:
            keys[name]['unique'].add(columns if validated else ())
    for name in tables:
        expected = MATERIAL_KEYS[name]
        if (keys[name]['primary'] != expected.get('primary')
                or keys[name]['unique'] != set(expected.get('unique', ()))):
            raise DatabaseError(f'The source schema connection keys for {name} do not match this baseline. '
                                'Provision a reviewed baseline; in-place repair is not supported.')
    references = set()
    rows = owner.execute('''SELECT t.relname, rt.relname, rn.nspname, c.convalidated, c.confdeltype,
            (SELECT array_agg(a.attname ORDER BY k.ord)
               FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum,ord)
               JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.attnum),
            (SELECT array_agg(a.attname ORDER BY k.ord)
               FROM unnest(c.confkey) WITH ORDINALITY AS k(attnum,ord)
               JOIN pg_attribute a ON a.attrelid=c.confrelid AND a.attnum=k.attnum)
        FROM pg_constraint c
        JOIN pg_class t ON t.oid=c.conrelid
        JOIN pg_class rt ON rt.oid=c.confrelid
        JOIN pg_namespace n ON n.oid=t.relnamespace
        JOIN pg_namespace rn ON rn.oid=rt.relnamespace
        WHERE n.nspname=%s AND c.contype='f' AND t.relname=ANY(%s)''', (schema, tables)).fetchall()
    for name, parent, parent_namespace, validated, action, columns, parent_columns in rows:
        # A same-named relation in another namespace, or an unvalidated reference,
        # binds different authority even when the local columns look identical.
        if parent_namespace != schema or not validated:
            references.add((name, 'foreign', parent, parent_namespace, action))
        elif len(columns or ()) != 1 or len(parent_columns or ()) != 1:
            references.add((name, tuple(columns or ()), parent, tuple(parent_columns or ()), action))
        else:
            references.add((name, columns[0], parent, parent_columns[0], action))
    if references != set(MATERIAL_REFERENCES):
        raise DatabaseError('The source schema connection references do not match this baseline. '
                            'Provision a reviewed baseline; in-place repair is not supported.')


def schema_receipt(owner, table):
    """The single id=1 receipt row, or None when the table is empty."""
    rows = owner.execute(f'SELECT id,revision,dirty FROM {table}').fetchall()
    if not rows:
        return None
    if len(rows) != 1 or rows[0][0] != 1:
        raise DatabaseError('Schema receipt is not the single id=1 row. Import a verified copy; '
                            'in-place repair is not supported.')
    return rows[0][1], rows[0][2]


def admit_migration_target(owner, schema, exists, state):
    """Only this exact baseline receipt may start or repeat a migration.

    A predecessor revision, an unreadable receipt or leftover relations have no
    reviewed conversion in this baseline, so admitting them would adopt a
    foreign schema and stamp it ready.
    """
    if exists:
        if state is None:
            raise DatabaseError('The source schema has a schema_state table without a receipt row. '
                                'Refusing to adopt it; import a verified copy or use an empty schema.')
        if state[1] not in (0, 1):
            raise DatabaseError('The source schema receipt has an invalid dirty flag. '
                                'Import a verified copy or use an empty schema.')
        if state[0] == SCHEMA_REVISION:
            return
        if state[0] < SCHEMA_REVISION:
            raise DatabaseError('The source schema belongs to a previous baseline revision. This release '
                                'requires a fresh installation; an in-place upgrade is not supported.')
        raise DatabaseError('Database schema is newer than this migrator. Use the current release; downgrades are not supported.')
    populated = owner.execute('''SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=%s AND c.relkind IN ('r','p','v','m','S','f') LIMIT 1''', (schema,)).fetchone()
    if populated:
        raise DatabaseError('The source schema is not empty and has no schema receipt. '
                            'Refusing to adopt existing relations; import a verified copy or use an empty schema.')


def prepare_schema(owner, schema, mode):
    table = identifier(schema) + '.schema_state'
    exists = owner.execute('SELECT to_regclass(%s)', (table,)).fetchone()[0]
    if mode == 'auto':
        if exists:
            raise DatabaseError('This schema uses explicit migrations. Set TASKONAUT_SCHEMA_MODE=verify.')
        admit_migration_target(owner, schema, exists=False, state=None)
        return
    state = schema_receipt(owner, table) if exists else None
    if mode == 'verify':
        if state != (SCHEMA_REVISION, 0):
            raise DatabaseError('Schema is missing, incomplete, or incompatible. Run the offline migration command before starting Taskonaut.')
        verify_schema_structure(owner, schema)
        return
    # Refuse an unreceipted, predecessor or altered schema before any dirty
    # marker or DDL. An interrupted run is the only state admitted without a
    # complete structure, because its initializers must finish.
    admit_migration_target(owner, schema, exists, state)
    if state == (SCHEMA_REVISION, 0):
        verify_schema_structure(owner, schema)
    # Commit a dirty marker before the first schema/data change. A failed or
    # killed migration can be retried, but cannot leave an old ready receipt.
    with owner.transaction():
        owner.execute(f'''CREATE TABLE IF NOT EXISTS {table} (
            id INTEGER PRIMARY KEY CHECK(id=1), revision INTEGER NOT NULL, dirty INTEGER NOT NULL)''')
        owner.execute(f'''INSERT INTO {table} VALUES(1,%s,1)
            ON CONFLICT(id) DO UPDATE SET revision=excluded.revision,dirty=1''', (SCHEMA_REVISION,))


def initialize_components(store):
    from . import schema_initializers
    for name in COMPONENTS:
        getattr(schema_initializers, 'initialize_' + name)(store)
    for table in sorted(schema_initializers.TABLES):
        schema_initializers.initialize_trace_outbox(store, table)


def initialize_defaults(store, settings):
    from cryptography.fernet import Fernet
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    store.execute('INSERT INTO organization(id,name) VALUES(1,?) ON CONFLICT DO NOTHING', (settings.organization_name,))
    if not store.rows('SELECT 1 FROM sandbox_settings WHERE id=1'):
        key = settings.substrate_signing_key or base64.b64encode(Ed25519PrivateKey.generate().private_bytes_raw()).decode()
        encrypted = Fernet(settings.encryption_key.encode()).encrypt(json.dumps({'substrate_signing_key': key}).encode()).decode()
        store.execute('INSERT INTO sandbox_settings VALUES(1,0,?)', (encrypted,))


@dataclass(frozen=True)
class PreparedSourceDescriptor:
    database_oid: int
    source_schema: str
    native_schema: str
    revision: int
    digest: str
    owner_pid: int
    backend_start: object


_prepared_lock = threading.Lock()
_prepared = weakref.WeakKeyDictionary()


@dataclass(eq=False)
class PreparedSourceMigration:
    store: object
    descriptor: PreparedSourceDescriptor
    closed: bool = False

    def close(self):
        with _prepared_lock:
            _prepared.pop(self, None)
        if not self.closed:
            self.closed = True
            self.store.close()


def require_prepared_source(preparation):
    """Require the exact live handle minted after source initialization."""
    if not isinstance(preparation, PreparedSourceMigration):
        raise DatabaseError('Source preparation is not live.')
    with _prepared_lock:
        binding = _prepared.get(preparation)
        if (binding is None or preparation.closed or binding[0] is not preparation.store
                or binding[1] is not preparation.descriptor
                or binding[2] != tuple(vars(preparation.descriptor).values())):
            raise DatabaseError('Source preparation is not live or its identity changed.')
        return binding[1]


def prepare_migration(settings, *, before_migrate=None):
    from .db import Store

    if (not settings.taskonaut_database_url or not settings.encryption_key or not settings.session_secret
            or not settings.taskonaut_native_schema or settings.taskonaut_native_schema == settings.taskonaut_database_schema):
        raise DatabaseError('Offline migration requires PostgreSQL, distinct source and native schemas and existing explicit keys.')
    store = Store(settings.data_dir, default_model=settings.resolve_model(),
        database_url=settings.taskonaut_database_url, database_schema=settings.taskonaut_database_schema,
        database_initialize=settings.taskonaut_database_initialize, database_pool_size=1,
        application_instance=True, runtime_role='standalone', schema_mode='migrate',
        migration_guard=before_migrate)
    try:
        initialize_components(store)
        initialize_defaults(store, settings)
        store.database.check_owner()
        owner = store.database.owner
        database_oid, pid, started = owner.execute('''SELECT d.oid, a.pid, a.backend_start
            FROM pg_database d JOIN pg_stat_activity a ON a.datid=d.oid
            WHERE d.datname=current_database() AND a.pid=pg_backend_pid()''').fetchone()
        digest = json.loads(Path(__file__).with_name('schema_versions.json').read_text())[str(SCHEMA_REVISION)]
        preparation = PreparedSourceMigration(store, PreparedSourceDescriptor(
            database_oid, settings.taskonaut_database_schema, settings.taskonaut_native_schema,
            SCHEMA_REVISION, digest, pid, started))
        with _prepared_lock:
            _prepared[preparation] = (store, preparation.descriptor, tuple(vars(preparation.descriptor).values()))
        return preparation
    except BaseException:
        store.close()
        raise


def finalize_migration(preparation, settings):
    from .authentication import seed_authentication_policy_in

    descriptor = require_prepared_source(preparation)
    digest = json.loads(Path(__file__).with_name('schema_versions.json').read_text())[str(SCHEMA_REVISION)]
    if (preparation.closed or descriptor.source_schema != settings.taskonaut_database_schema
            or descriptor.native_schema != settings.taskonaut_native_schema
            or descriptor.revision != SCHEMA_REVISION or descriptor.digest != digest):
        raise DatabaseError('Prepared source migration identity changed.')
    preparation.store.database.check_owner()
    identity = preparation.store.database.owner.execute('''SELECT d.oid, a.pid, a.backend_start
        FROM pg_database d JOIN pg_stat_activity a ON a.datid=d.oid
        WHERE d.datname=current_database() AND a.pid=pg_backend_pid()''').fetchone()
    if not identity or tuple(identity) != (descriptor.database_oid, descriptor.owner_pid, descriptor.backend_start):
        raise DatabaseError('Prepared source migration ownership changed.')
    # The ready receipt is written only for the exact baseline structure.
    verify_schema_structure(preparation.store.database.owner, descriptor.source_schema)
    with preparation.store.connect() as conn:
        conn.begin_write()
        row = conn.execute('SELECT revision,dirty FROM schema_state WHERE id=1').fetchone()
        if not row or tuple(row) != (SCHEMA_REVISION, 1):
            raise DatabaseError('Prepared source migration state changed.')
        seed_authentication_policy_in(conn, preparation.store, settings)
        result = conn.execute('UPDATE schema_state SET dirty=0 WHERE id=1 AND revision=? AND dirty=1', (SCHEMA_REVISION,))
        if result.rowcount != 1:
            raise DatabaseError('Prepared source migration could not be finalized.')
    return {'schema_revision': SCHEMA_REVISION, 'status': 'ready'}


def migrate(settings, *, before_migrate=None):
    preparation = prepare_migration(settings, before_migrate=before_migrate)
    try:
        return finalize_migration(preparation, settings)
    finally:
        preparation.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true', required=True,
        help='Apply schema/backfills while all runtime owners are stopped; never starts jobs.')
    parser.parse_args()
    from .config import Settings
    try:
        print(json.dumps(migrate(Settings())))
    except DatabaseError as exc:
        parser.exit(1, str(exc) + '\n')


if __name__ == '__main__':
    main()
