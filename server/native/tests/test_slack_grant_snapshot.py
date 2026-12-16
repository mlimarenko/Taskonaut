"""Native grant resolution reads the persisted sign-in policy on its own transaction.

The live send path resolves grants inside the admission transaction. The
connector helpers previously reached for a second source Store connection from
``PersonalSlack.owner``, which the finite snapshot seam does not expose.
"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.connectors import Connectors
from app.requester_identity import same_requester
from taskonaut.product_connection_store import ConnectionSnapshot
from taskonaut.product_connections import ProductConnections


class SlackGrantSnapshotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="slack-grant-snapshot-")
        self.addCleanup(directory.cleanup)
        self.engine = create_async_engine(f"sqlite+aiosqlite:///{Path(directory.name) / 'source.db'}")
        self.addAsyncCleanup(self.engine.dispose)
        async with self.engine.begin() as connection:
            for statement in (
                "CREATE TABLE users (id TEXT PRIMARY KEY, kind TEXT, email TEXT)",
                "CREATE TABLE connections (instance_id TEXT PRIMARY KEY, provider TEXT, name TEXT, "
                "encrypted TEXT, label TEXT, updated_at TEXT, generation INTEGER)",
                (
                    "CREATE TABLE connection_policies (instance_id TEXT PRIMARY KEY, enabled INTEGER, "
                    "read_only INTEGER, checked_at TEXT, check_status TEXT, "
                    "excluded_tools TEXT NOT NULL DEFAULT '[]')"
                ),
                "CREATE TABLE connection_audit (id INTEGER PRIMARY KEY, instance_id TEXT, action TEXT)",
                "CREATE TABLE personal_slack_grants (owner_id TEXT NOT NULL, instance_id TEXT NOT NULL, "
                "name TEXT NOT NULL DEFAULT '', revision TEXT NOT NULL, encrypted TEXT, "
                "label TEXT NOT NULL DEFAULT '', health TEXT NOT NULL DEFAULT 'absent', "
                "enabled INTEGER, read_only INTEGER, excluded_tools TEXT, policy_audit INTEGER, "
                "created_at TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL DEFAULT '', "
                "PRIMARY KEY(owner_id, instance_id), UNIQUE(owner_id, name))",
                "CREATE TABLE authentication_policy (id INTEGER PRIMARY KEY, login_policy TEXT, revision INTEGER)",
            ):
                await connection.execute(text(statement))
            await connection.execute(text(
                "INSERT INTO users VALUES ('actor', 'google', 'actor@example.test')"
            ))
            await connection.execute(text(
                "INSERT INTO connections(instance_id,provider,name,encrypted,label,updated_at,generation) "
                "VALUES ('11111111-1111-4111-8111-111111111111', 'slack', 'Slack', 'sealed-organization', '', '', 1)"
            ))
            await connection.execute(text(
                "INSERT INTO personal_slack_grants(owner_id,instance_id,name,revision,encrypted,"
                "enabled,read_only,excluded_tools) "
                "VALUES ('actor', '6f1f6d0e-4a4b-4f4e-9a4b-2b7c9d1e0a11', 'Personal', 'revision-1', "
                "'sealed-personal', 1, 1, '[]')"
            ))
            await connection.execute(text(
                "INSERT INTO authentication_policy VALUES (1, 'sso', 1)"
            ))

        security = SimpleNamespace(decrypt=lambda _value: "{}")
        settings = SimpleNamespace(
            cloudflare_access_login=False,
            organization_identity_allowed=lambda email: email == "actor@example.test",
        )
        self.security, self.settings = security, settings
        product = SimpleNamespace(
            store_proxy=SimpleNamespace(schema_updates=False),
            security=security,
            settings=settings,
            identity=SimpleNamespace(schema=None),
        )
        self.service = ProductConnections(product, SimpleNamespace(execution_schema=None))

    def grant_pairs(self, session):
        """Every grant the snapshot emits, so a test selects an exact ID."""
        source = ConnectionSnapshot(session, None)
        connectors = Connectors(source, self.security, self.settings)
        connectors.slack_identities = SimpleNamespace(
            same_requester=lambda owner, actor: same_requester(source, owner, actor),
        )
        return self.service._grant_pairs(
            "actor", shared_session=False, surface="web",
            source_store=source, source_connectors=connectors,
            sign_in_policy=source.authentication_policy,
        )

    async def resolve(self, choose):
        async with AsyncSession(self.engine) as db:
            pairs = await db.run_sync(self.grant_pairs)
            ids = [grant.id for _, grant in pairs if choose(grant)]
            return await self.service.resolve_grants("actor", ids, db=db)

    async def test_personal_selection_uses_persisted_sso_policy(self):
        grant, = await self.resolve(
            lambda grant: grant.policy["product"]["access"] == "personal_reads")
        self.assertEqual(grant.policy["product"]["access"], "personal_reads")
        self.assertEqual(grant.policy["product"]["personal_owner"], "actor")
        self.assertTrue(grant.read_only)

    async def test_persisted_local_policy_rejects_a_configured_personal_grant(self):
        from app.connector_errors import ConnectorError

        async with self.engine.begin() as connection:
            await connection.execute(text(
                "UPDATE authentication_policy SET login_policy='local', revision=2 WHERE id=1"
            ))
        with self.assertRaisesRegex(
            ConnectorError, "Sign in again with your individual work account."
        ):
            await self.resolve(
                lambda grant: grant.policy["product"]["access"] == "personal_reads")

    async def test_disabled_slack_does_not_block_an_unrelated_connection(self):
        async with self.engine.begin() as connection:
            await connection.execute(text(
                "UPDATE authentication_policy SET login_policy='local', revision=2 WHERE id=1"
            ))
            await connection.execute(text(
                "INSERT INTO connection_policies(instance_id, enabled, read_only) VALUES ('11111111-1111-4111-8111-111111111111', 0, 1)"
            ))
            await connection.execute(text(
                "INSERT INTO connections(instance_id,provider,name,encrypted,label,updated_at,generation) "
                "VALUES ('22222222-2222-4222-8222-222222222222', 'linear', 'Linear', 'sealed-linear', '', '', 1)"
            ))
            # A disabled personal credential must not lock an unrelated provider;
            # the configured one above still locks (previous test case).
            await connection.execute(text(
                "UPDATE personal_slack_grants SET enabled=0 WHERE owner_id='actor'"
            ))
        grant, = await self.resolve(lambda grant: grant.kind == "linear")
        self.assertEqual(grant.kind, "linear")
        self.assertEqual(grant.policy["product"]["access"], "organization")
