"""Canonical connector rows and credential authority mutations."""

import hashlib
import json
import re
import secrets
from contextlib import contextmanager
from uuid import UUID, uuid4

from .connector_errors import ConnectorError
from .database import INTEGRITY_ERRORS
from .db import now

AUTHORITY = "_taskonaut_authority"
ADDITIVE_NAMESPACE_AUDIT_ACTION = "Expanded organization connection Kubernetes namespaces"
# Grant identity tracks the latest policy audit; this additive namespace audit is
# recorded for accountability without revoking prior scoped grants.
POLICY_AUDIT_PREDICATE = f"action <> '{ADDITIVE_NAMESPACE_AUDIT_ACTION}'"
POLICY_AUDIT_REVISIONS_QUERY = (
    "SELECT instance_id,MAX(id) AS revision FROM connection_audit "
    f"WHERE {POLICY_AUDIT_PREDICATE} GROUP BY instance_id"
)


def authority(credentials, encrypted):
    # A transferred envelope without a marker keeps its original ciphertext identity.
    return credentials.get(AUTHORITY) or hashlib.sha256(encrypted.encode()).hexdigest()


def new_credentials(credentials):
    return {**credentials, AUTHORITY: secrets.token_hex(32)}


def _not_found():
    return ConnectorError("This connection instance was not found.", code="connection_not_found", dispatched=False)


def _changed():
    return ConnectorError("The connection changed. Start again from Connections.",
                          code="access_changed", dispatched=False)


def _instance_uuid(instance_id):
    if not isinstance(instance_id, str):
        raise _not_found()
    try:
        if str(UUID(instance_id)) == instance_id:
            return instance_id
    except ValueError:
        pass
    raise _not_found()


def connection_row(store, instance_id, *, connection=None):
    rows = store.rows("SELECT * FROM connections WHERE instance_id=?",
                      (_instance_uuid(instance_id),), connection=connection)
    if not rows:
        raise _not_found()
    return rows[0]


def instance_metadata(row):
    return {**{key: row[key] for key in ("instance_id", "provider", "name", "label", "updated_at", "generation")},
            "connected": row["encrypted"] is not None}


def _name(value):
    name = value.strip() if isinstance(value, str) else ""
    if not name or "\x00" in name:
        raise ConnectorError("Enter a connection name.", code="invalid_connection_name", dispatched=False)
    return name


def _name_taken():
    return ConnectorError("Another connection for this provider already uses that name.",
                          code="connection_name_taken", dispatched=False)


def create_instance(store, provider, name):
    instance_id = str(uuid4())
    name = _name(name)
    with store.connect() as conn:
        conn.begin_write()
        row = conn.execute(
            """INSERT INTO connections(instance_id,provider,name,encrypted,label,updated_at)
               VALUES(?,?,?,NULL,'',?) ON CONFLICT(provider,name) DO NOTHING RETURNING *""",
            (instance_id, provider, name, now()),
        ).fetchone()
        if row is None:
            raise _name_taken()
        return instance_metadata(row)


def rename_instance(store, instance_id, name):
    try:
        with store.connect() as conn:
            conn.begin_write()
            row = conn.execute("UPDATE connections SET name=? WHERE instance_id=? RETURNING *",
                               (_name(name), _instance_uuid(instance_id))).fetchone()
            if row is None:
                raise _not_found()
            return instance_metadata(row)
    except INTEGRITY_ERRORS as exc:
        raise _name_taken() from exc


@contextmanager
def _writer(store, connection):
    if connection is not None:
        yield connection
    else:
        with store.connect() as conn:
            conn.begin_write()
            yield conn


def _expect_generation(row, expected_generation):
    if type(expected_generation) is not int or row["generation"] != expected_generation:
        raise _changed()


def _seal(security, credentials):
    return security.encrypt(json.dumps(credentials))


def refresh_connection(store, security, instance_id, original, credentials, *, connection=None):
    instance_id = _instance_uuid(instance_id)
    if original["instance_id"] != instance_id or original["encrypted"] is None:
        raise _changed()
    previous = json.loads(security.decrypt(original["encrypted"]))
    fresh = {**credentials, AUTHORITY: authority(previous, original["encrypted"])}
    with _writer(store, connection) as conn:
        changed = conn.execute(
            """UPDATE connections SET encrypted=?,updated_at=?
               WHERE instance_id=? AND generation=? AND encrypted=?""",
            (_seal(security, fresh), now(), instance_id, original["generation"], original["encrypted"]),
        ).rowcount
        if changed != 1:
            raise _changed()
    return fresh


def save_if_unchanged(store, security, instance_id, credentials, label, expected, *,
                      expected_generation, read_only=None, audit_action: str | None = None,
                      preserve_authority: bool = False, connection=None):
    """Enroll only the captured instance and generation, with its initial policy.

    ``audit_action`` records the verified health and the administrative audit in
    this same transaction; without it the historical credential-only behavior is
    unchanged. No-op or stale writes therefore append no authority revision.
    ``preserve_authority`` keeps the prior credential epoch across a caller-verified
    additive scope change; normal writes always rotate to a fresh authority.
    """
    with _writer(store, connection) as conn:
        row = connection_row(store, instance_id, connection=conn)
        _expect_generation(row, expected_generation)
        if preserve_authority:
            if row["encrypted"] is None or row["encrypted"] != expected:
                raise _changed()
            previous = json.loads(security.decrypt(row["encrypted"]))
            saved = {**credentials, AUTHORITY: authority(previous, row["encrypted"])}
        else:
            saved = new_credentials(credentials)
        changed = conn.execute(
            """UPDATE connections SET encrypted=?,label=?,updated_at=?,generation=generation+1
               WHERE instance_id=? AND generation=? AND encrypted IS NOT DISTINCT FROM ?""",
            (_seal(security, saved), label, now(), instance_id, expected_generation, expected),
        ).rowcount
        if changed != 1:
            raise _changed()
        if read_only is not None:
            conn.execute(
                """INSERT INTO connection_policies(instance_id,read_only) VALUES(?,?)
                   ON CONFLICT(instance_id) DO UPDATE SET read_only=excluded.read_only""",
                (instance_id, int(bool(read_only))),
            )
        team = ((credentials.get('bot') or {}).get('team') or {}).get('id') if row["provider"] == 'slack' else None
        if isinstance(team, str) and re.fullmatch(r'T[A-Z0-9]{7,30}', team):
            # Let the next signed message retry verification without reopening identity fences.
            conn.execute("UPDATE users SET profile_next_check=0 WHERE kind='slack' "
                         "AND slack_instance_id=? AND slack_team_id=?", (instance_id, team))
        if audit_action is not None:
            conn.execute(
                """INSERT INTO connection_policies(instance_id,checked_at,check_status) VALUES(?,?,?)
                   ON CONFLICT(instance_id) DO UPDATE SET checked_at=excluded.checked_at,
                   check_status=excluded.check_status""",
                (instance_id, now(), "healthy"),
            )
            _write_audit(conn, instance_id, audit_action)


def invalidate_connection(store, security, instance_id, *, expected_generation, connection=None):
    """Invalidate retained execution and pending enrollment before changing signing/App authority."""
    with _writer(store, connection) as conn:
        row = connection_row(store, instance_id, connection=conn)
        _expect_generation(row, expected_generation)
        encrypted = row["encrypted"]
        if encrypted is not None:
            credentials = json.loads(security.decrypt(encrypted))
            encrypted = _seal(security, new_credentials(credentials))
        changed = conn.execute(
            """UPDATE connections SET encrypted=?,updated_at=?,generation=generation+1
               WHERE instance_id=? AND generation=?""",
            (encrypted, now(), instance_id, expected_generation),
        ).rowcount
        if changed != 1:
            raise _changed()


def revoke_connection(store, instance_id, *, expected_generation: int, audit_action: str | None = None, connection=None):
    with _writer(store, connection) as conn:
        _expect_generation(connection_row(store, instance_id, connection=conn), expected_generation)
        changed = conn.execute(
            """UPDATE connections SET encrypted=NULL,label='',updated_at=?,generation=generation+1
               WHERE instance_id=? AND generation=?""", (now(), instance_id, expected_generation),
        ).rowcount
        if changed != 1:
            raise _changed()
        conn.execute("DELETE FROM oauth_states WHERE instance_id=?", (instance_id,))
        conn.execute(
            "UPDATE connection_policies SET checked_at=NULL,check_status=NULL WHERE instance_id=?", (instance_id,),
        )
        if audit_action is not None:
            _write_audit(conn, instance_id, audit_action)


def policy_record(store, instance, *, connection=None):
    rows = store.rows("SELECT enabled,read_only,checked_at,check_status,excluded_tools "
                      "FROM connection_policies WHERE instance_id=?", (instance["instance_id"],),
                      connection=connection)
    row = rows[0] if rows else {
        "enabled": True, "read_only": False, "checked_at": None, "check_status": None, "excluded_tools": "[]",
    }
    try:
        excluded = json.loads(row["excluded_tools"])
        if (row["enabled"] not in (0, 1) or row["read_only"] not in (0, 1)
                or not isinstance(excluded, list) or any(not isinstance(name, str) or not name for name in excluded)):
            raise ValueError
    except (TypeError, ValueError):
        raise ConnectorError("The saved connection policy is invalid.", code="invalid_connection_policy",
                             dispatched=False) from None
    return {**row, "enabled": bool(row["enabled"]), "read_only": bool(row["read_only"]),
            "excluded_tools": list(dict.fromkeys(excluded))}


def set_policy(store, security, instance_id, enabled, read_only, excluded_tools=(), *,
               expected_generation=None, audit_action: str | None = None, connection=None):
    excluded = sorted(set(excluded_tools))
    with _writer(store, connection) as conn:
        row = connection_row(store, instance_id, connection=conn)
        if expected_generation is not None:
            _expect_generation(row, expected_generation)
        policy = policy_record(store, row, connection=conn)
        if (policy["enabled"], policy["read_only"], sorted(policy["excluded_tools"])) == (enabled, read_only, excluded):
            return False
        invalidate_connection(store, security, instance_id, expected_generation=row["generation"], connection=conn)
        conn.execute(
            """INSERT INTO connection_policies(instance_id,enabled,read_only,excluded_tools) VALUES(?,?,?,?)
               ON CONFLICT(instance_id) DO UPDATE SET enabled=excluded.enabled,read_only=excluded.read_only,
                excluded_tools=excluded.excluded_tools""",
            (instance_id, int(enabled), int(read_only), json.dumps(excluded, separators=(",", ":"))),
        )
        if audit_action is not None:
            _write_audit(conn, instance_id, audit_action)
        return True


def record_check(store, instance_id, status, *, expected_generation=None, connection=None):
    with _writer(store, connection) as conn:
        row = connection_row(store, instance_id, connection=conn)
        if expected_generation is not None:
            _expect_generation(row, expected_generation)
        conn.execute(
            """INSERT INTO connection_policies(instance_id,checked_at,check_status) VALUES(?,?,?)
               ON CONFLICT(instance_id) DO UPDATE SET checked_at=excluded.checked_at,check_status=excluded.check_status""",
            (instance_id, now(), status),
        )


def _write_audit(connection, instance_id, action):
    connection.execute(
        "INSERT INTO connection_audit(instance_id,action,actor,created_at) VALUES(?,?,?,?)",
        (instance_id, action, "Organization admin", now()),
    )


def audit(store, instance_id, action, *, connection=None):
    with _writer(store, connection) as conn:
        connection_row(store, instance_id, connection=conn)
        _write_audit(conn, instance_id, action)
