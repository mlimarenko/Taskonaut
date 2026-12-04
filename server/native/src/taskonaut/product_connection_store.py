"""Finite read-only canonical Store seam on the caller's SQLAlchemy transaction."""

import re
from typing import Any

from sqlalchemy import text

QUERIES = {
    "SELECT * FROM connections": "connections",
    "SELECT * FROM connections WHERE instance_id=?": "connections",
    "SELECT encrypted FROM connections WHERE instance_id=? AND provider='github'": "connections",
    "SELECT * FROM connection_policies": "connection_policies",
    "SELECT enabled,read_only,checked_at,check_status,excluded_tools FROM connection_policies WHERE instance_id=?": "connection_policies",
    "SELECT instance_id,MAX(id) AS revision FROM connection_audit GROUP BY instance_id": "connection_audit",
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

    def __init__(self, session: Any, schema: str | None):
        if schema is not None and not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", schema):
            raise ValueError("Invalid canonical schema.")
        self.session, self.schema = session, schema

    def rows(self, query: str, parameters=(), *, connection=None):
        if connection is not None or query not in QUERIES:
            raise RuntimeError("The canonical grant query changed; review its transaction adapter.")
        table = QUERIES[query]
        qualified = f'"{self.schema}"."{table}"' if self.schema else f'"{table}"'
        query = query.replace("FROM " + table, "FROM " + qualified, 1)
        pieces = query.split("?")
        if len(parameters) != len(pieces) - 1:
            raise ValueError("The canonical grant query parameters changed.")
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
