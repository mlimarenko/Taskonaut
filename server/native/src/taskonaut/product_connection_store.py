"""Finite read-only connection queries on one authority transaction."""

import re
from typing import Any

from app.connection_authority import POLICY_AUDIT_REVISIONS_QUERY
from sqlalchemy import text

POLICY_FIELDS = ("enabled", "read_only", "checked_at", "check_status", "excluded_tools")
GITHUB_CONNECTION = "SELECT encrypted FROM connections WHERE instance_id=? AND provider='github'"

QUERIES = {
    "SELECT * FROM connections": "connections",
    "SELECT * FROM connections WHERE instance_id=?": "connections",
    GITHUB_CONNECTION: "connections",
    "SELECT * FROM connection_policies": "connection_policies",
    f"SELECT {','.join(POLICY_FIELDS)} FROM connection_policies WHERE instance_id=?": "connection_policies",
    POLICY_AUDIT_REVISIONS_QUERY: "connection_audit",
    "SELECT * FROM users WHERE id=?": "users",
    "SELECT id,email FROM users WHERE kind IN ('google','cloudflare','oidc')": "users",
    "SELECT * FROM users WHERE id IN (?,?)": "users",
    "SELECT * FROM personal_slack_grants WHERE owner_id=? AND instance_id=?": "personal_slack_grants",
    "SELECT * FROM personal_slack_grants WHERE owner_id=? ORDER BY instance_id": "personal_slack_grants",
    "SELECT encrypted FROM github_app WHERE instance_id=?": "github_app",
    "SELECT * FROM github_repositories WHERE instance_id=? AND installation_id=?": "github_repositories",
    "SELECT login_policy,revision FROM authentication_policy WHERE id=1": "authentication_policy",
}


class ConnectionSnapshot:
    schema_updates = False

    def __init__(self, session: Any, schema: str | None, *, reuse_connection_rows: bool = False,
                 store: Any = None):
        if schema is not None and not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", schema):
            raise ValueError("Invalid canonical schema.")
        self.session, self.schema = session, schema
        self.store = store
        # A fresh snapshot per grant check observes revocations on the next call.
        self._reuse_connection_rows = reuse_connection_rows
        self._instances: dict[str, dict[str, dict[str, Any]]] = {}

    def rows(self, query: str, parameters=(), *, connection=None):
        if connection is not None or query not in QUERIES:
            raise RuntimeError("The canonical grant query changed; review its transaction adapter.")
        if len(parameters) != query.count("?"):
            raise ValueError("The canonical grant query parameters changed.")
        table = QUERIES[query]
        if self._reuse_connection_rows and table in {"connections", "connection_policies"}:
            if table not in self._instances:
                rows = self._select(table, f"SELECT * FROM {table}", ())
                index = {row["instance_id"]: row for row in rows}
                if len(index) != len(rows):
                    raise PermissionError("Connection instance identity is ambiguous.")
                self._instances[table] = index
            index = self._instances[table]
            if not parameters:
                return [row.copy() for row in index.values()]
            row = index.get(parameters[0])
            if row is None:
                return []
            if table == "connection_policies":
                return [{key: row[key] for key in POLICY_FIELDS}]
            if query == GITHUB_CONNECTION:
                return [{"encrypted": row["encrypted"]}] if row["provider"] == "github" else []
            return [row.copy()]
        return self._select(table, query, parameters)

    def _select(self, table, query, parameters):
        if self.store is not None:
            return self.store.rows(query, parameters, connection=self.session)
        qualified = f'"{self.schema}"."{table}"' if self.schema else f'"{table}"'
        query = query.replace("FROM " + table, "FROM " + qualified, 1)
        pieces = query.split("?")
        statement = pieces[0] + "".join(f":p{i}" + part for i, part in enumerate(pieces[1:]))
        return [dict(row) for row in self.session.execute(
            text(statement), {f"p{i}": value for i, value in enumerate(parameters)},
        ).mappings()]

    def authentication_policy(self):
        """Read the persisted sign-in policy on the caller's admission transaction.

        The admission transaction already holds the source authority shared lock
        (``authorize_admission``), so this snapshot cannot race a policy apply.
        """
        from app.authentication import MODES, AuthenticationPolicy

        rows = self.rows("SELECT login_policy,revision FROM authentication_policy WHERE id=1")
        if (not rows or rows[0]["login_policy"] not in MODES
                or type(rows[0]["revision"]) is not int or rows[0]["revision"] < 1):
            raise ValueError("Authentication policy is unavailable or invalid.")
        return AuthenticationPolicy(rows[0]["login_policy"], rows[0]["revision"])
