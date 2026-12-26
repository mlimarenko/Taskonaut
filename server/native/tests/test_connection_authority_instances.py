import asyncio
import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from app.config import Settings
from app.connection_authority import (
    AUTHORITY,
    authority,
    connection_row,
    invalidate_connection,
    refresh_connection,
    save_if_unchanged,
    set_policy,
)
from app.connector_errors import ConnectorError
from app.connectors import Connectors
from app.db import Store, now
from app.security import Security
from connection_instances import revoke


class ConnectionInstances(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory(prefix="connection-instances-"))
        settings = Settings.model_construct(data_dir=Path(directory), public_url="http://localhost")
        self.store = Store(settings.data_dir)
        self.addCleanup(self.store.close)
        self.security = Security(settings)
        self.connectors = Connectors(self.store, self.security, settings)

    def draft(self, provider, name):
        return self.connectors.create_instance(provider, name)["instance_id"]

    def product_service(self):
        from taskonaut.product_connections import ProductConnections

        identity = SimpleNamespace(require_current=AsyncMock(return_value=SimpleNamespace(id="actor")))
        return ProductConnections(
            SimpleNamespace(store_proxy=self.store, security=self.security, settings=self.connectors.settings,
                            identity=identity),
            SimpleNamespace(execution_schema=None),
        )

    def connect(self, instance_id, credentials, label, *, read_only=None):
        generation = self.connectors.instance(instance_id)["generation"]
        expected = self.connectors.connection_revision(instance_id)
        save_if_unchanged(
            self.store, self.security, instance_id, credentials, label, expected,
            expected_generation=generation, read_only=read_only,
        )

    def test_list_and_rename_do_not_select_or_overwrite_a_sibling(self):
        self.assertEqual(self.connectors.list(), [])
        first = self.draft("linear", "Europe")
        second = self.draft("linear", "Americas")
        another = self.draft("notion", "Europe")
        self.assertEqual(UUID(first).version, 4)
        self.assertEqual(len({first, second, another}), 3)
        self.assertIsNone(self.connectors.connection_revision(first))
        self.assertEqual(self.connectors.instance(first)["generation"], 1)
        self.assertFalse(self.connectors.instance(first)["connected"])
        with self.assertRaisesRegex(ConnectorError, "already uses that name"):
            self.draft("linear", " Europe ")
        with self.assertRaisesRegex(ConnectorError, "already uses that name"):
            self.connectors.rename_instance(first, "Americas")
        self.assertEqual(self.connectors.instance(first)["name"], "Europe")
        self.assertEqual(self.connectors.instance(second)["name"], "Americas")

        self.connect(first, {"kind": "personal"}, "Observed workspace")
        before = self.connectors.instance(first)
        revision = self.connectors.connection_revision(first)
        self.connectors.rename_instance(first, "Research")
        after = self.connectors.instance(first)
        self.assertEqual(after, {**before, "name": "Research"})
        self.assertTrue(self.connectors.connection_revision(first) == revision)
        listed = {row["id"]: row for row in self.connectors.list()}
        self.assertEqual(set(listed), {first, second, another})
        self.assertEqual((listed[first]["provider"], listed[first]["name"], listed[first]["label"]),
                         ("linear", "Research", "Observed workspace"))
        self.assertTrue(listed[first]["connected"])
        self.assertFalse(listed[second]["connected"])
        self.assertNotIn("encrypted", listed[first])
        self.assertNotIn("encrypted", after)

    async def test_provider_type_or_disconnected_instance_never_falls_back(self):
        first = self.draft("linear", "First")
        second = self.draft("linear", "Second")
        self.connect(first, {"workspace": "one"}, "Workspace one")
        for operation in (self.connectors.instance, self.connectors.policy, self.connectors.connection_revision):
            with self.assertRaises(ConnectorError) as rejected:
                operation("linear")
            self.assertEqual(rejected.exception.code, "connection_not_found")
        with self.assertRaises(ConnectorError) as rejected:
            await self.connectors.credentials(second)
        self.assertEqual(rejected.exception.code, "connection_disconnected")
        with self.assertRaises(ConnectorError) as rejected:
            await self.connectors.call("notion_search", {"query": "test"}, instance_id=first)
        self.assertFalse(rejected.exception.dispatched)
        self.assertEqual(rejected.exception.code, "connection_provider_mismatch")
        self.assertEqual((await self.connectors.credentials(first))["workspace"], "one")

    async def test_resolved_grant_does_not_remain_bound_after_reenrollment(self):
        service = self.product_service()
        first, second = (self.draft("linear", name) for name in ("First", "Second"))
        for instance_id in (first, second):
            self.connect(instance_id, {"kind": "personal"}, "Team")
        grants = dict(service._grant_pairs("", shared_session=True, surface="automation"))
        self.assertEqual(await service.instance_id_for_grant(grants[first]), first)
        self.connect(first, {"kind": "personal"}, "Team")
        for old in (grants[first], grants[first].id):
            with self.assertRaises(PermissionError):
                await service.instance_id_for_grant(old)
        self.assertEqual(await service.instance_id_for_grant(grants[second]), second)

    async def test_automation_lookup_contacts_only_its_selected_repository_account(self):
        from app.github import GitHub
        from fastapi import HTTPException

        service = self.product_service()
        first, second = (self.draft("github", name) for name in ("Reader", "Publisher"))
        credentials = {"kind": "github_app", "installation_id": 7, "account_id": 9, "repository_ids": [12]}
        for instance_id in (first, second):
            self.connect(instance_id, credentials, "Same repository")
            self.connectors.github.for_instance(instance_id).remember_repository(
                {"id": 12, "full_name": "owner/project", "owner": {"id": 9}}, credentials,
            )
        grants = dict(service._grant_pairs("", shared_session=True, surface="automation"))
        contacted = []
        async def refresh(github, repository_id, credentials, *, expected_revision):
            contacted.append((github.require_instance(), repository_id))

        service.public_repository = AsyncMock(side_effect=AssertionError("Unexpected anonymous lookup."))
        with patch.object(GitHub, "refresh_repository", refresh):
            async def lookup(ids, *, require_selected=True):
                return await service.resolve_repository(
                    object(), "owner/project", 12, connection_ids=ids, require_selected=require_selected,
                )
            result = await lookup([grants[second].id])
            self.assertEqual((result["connection_id"], result["repository_id"]), (grants[second].id, 12))
            for invalid in ([], [grants[first].id, grants[second].id]):
                with self.assertRaises(HTTPException):
                    await lookup(invalid)
            revoke(self.store, second)
            with self.assertRaises(HTTPException):
                await lookup([grants[second].id], require_selected=False)
        self.assertEqual(contacted, [(second, 12)])
        service.public_repository.assert_not_awaited()

    async def test_source_redaction_reads_an_expired_saved_account_without_refresh(self):
        from taskonaut.source_captures import SourceCaptures

        service = self.product_service()
        first, second = (self.draft("gitlab", name) for name in ("First", "Second"))
        for instance_id in (first, second):
            self.connect(instance_id, {"base_url": "https://git.example.test", "account_scope": "full",
                                       "token": f"fixture-{instance_id}", "refresh_token": f"expired-{instance_id}",
                                       "expires_at": 1, "kind": "personal"}, "GitLab")
        grants = dict(service._grant_pairs("", shared_session=True, surface="automation"))
        captures = SourceCaptures(service.database, None, service)
        with patch.object(service.execution, "call", side_effect=AssertionError("Unexpected provider callback")):
            expected = {f"fixture-{second}", f"expired-{second}"}
            self.assertEqual(set(await captures._local_secrets(grants[second])), expected)
            revoke(self.store, first)
            with self.assertRaises(PermissionError):
                await captures._local_secrets(grants[first])
            self.assertEqual(set(await captures._local_secrets(grants[second])), expected)

    async def test_anonymous_lookup_losing_authority_while_queued_sends_no_request(self):
        from app.github import GitHub

        service = self.product_service()
        lock = asyncio.Lock()
        service._public_repository_locks[12] = lock
        first_check = asyncio.Event()
        admitted = True
        async def authorize():
            first_check.set()
            if not admitted:
                raise PermissionError("The requester lost access.")

        response = {"id": 12, "private": False, "full_name": "owner/project"}
        with patch.object(GitHub, "request", AsyncMock(return_value=response)) as transport:
            async with lock:
                lookup = asyncio.create_task(service.public_repository(repository_id=12, authorize=authorize))
                await asyncio.wait_for(first_check.wait(), 3)
                admitted = False
            with self.assertRaises(PermissionError):
                await lookup
            transport.assert_not_awaited()
            admitted = True
            self.assertEqual(await service.public_repository(repository_id=12, authorize=authorize), response)
            transport.assert_awaited_once()
            admitted = False
            with self.assertRaises(PermissionError):
                await service.public_repository(repository_id=12, authorize=authorize)
            transport.assert_awaited_once()

    async def test_dispatch_refuses_a_reconnect_during_credential_acquisition(self):
        instance_id = self.draft("linear", "Team")
        self.connect(instance_id, {"access_token": "synthetic-before"}, "Before")
        acquire = self.connectors.credentials

        async def acquire_then_reconnect(selected):
            credential = await acquire(selected)
            self.connect(selected, {"access_token": "synthetic-after"}, "After")
            return credential

        async def unexpected_dispatch(*args, **kwargs):
            self.fail("The operation reached dispatch with a stale credential.")

        self.connectors.credentials = acquire_then_reconnect
        self.connectors.request = unexpected_dispatch
        with self.assertRaises(ConnectorError) as rejected:
            await self.connectors.call("linear_issue", {"issue_id": "DEMO-1"}, instance_id=instance_id)
        self.assertEqual(rejected.exception.code, "access_changed")
        self.assertFalse(rejected.exception.dispatched)

    async def test_rename_check_and_refresh_preserve_both_transferred_authority_forms(self):
        first = self.draft("linear", "First")
        second = self.draft("linear", "Second")
        for instance_id, source in ((first, {"workspace": "one"}), (second, {AUTHORITY: "stored-marker"})):
            encrypted = self.security.encrypt(json.dumps(source))
            self.store.execute("UPDATE connections SET encrypted=? WHERE instance_id=?", (encrypted, instance_id))
        self.store.execute(
            "INSERT INTO connection_audit(id,instance_id,action,actor,created_at) VALUES(?,?,?,?,?)",
            (17, first, "Connected", "Organization admin", now()),
        )
        audit_query = "SELECT MAX(id) AS revision FROM connection_audit WHERE instance_id=?"
        for instance_id, audit_id in ((first, 17), (second, None)):
            original = connection_row(self.store, instance_id)
            original_credentials = await self.connectors.credentials(instance_id)
            original_authority = authority(original_credentials, original["encrypted"])
            expected = (hashlib.sha256(original["encrypted"].encode()).hexdigest()
                        if instance_id == first else "stored-marker")
            self.assertTrue(original_authority == expected)
            self.connectors.rename_instance(instance_id, f"Renamed {audit_id}")
            self.connectors.record_check(instance_id, "healthy", expected_generation=original["generation"])
            self.assertTrue(self.connectors.connection_revision(instance_id) == original["encrypted"])
            fresh = refresh_connection(self.store, self.security, instance_id, original, {"workspace": "refreshed"})
            current = connection_row(self.store, instance_id)
            self.assertTrue(authority(fresh, current["encrypted"]) == original_authority)
            self.assertEqual(current["generation"], original["generation"])
            self.assertEqual(self.store.rows(audit_query, (instance_id,))[0]["revision"], audit_id)
            with self.assertRaisesRegex(ConnectorError, "The connection changed"):
                refresh_connection(self.store, self.security, instance_id, original, {"workspace": "stale"})
        self.connectors.audit(second, "Connected")
        self.assertEqual(self.store.rows(audit_query, (first,))[0]["revision"], 17)

    async def test_policy_and_revocation_fence_only_the_selected_generation(self):
        first = self.draft("linear", "First")
        second = self.draft("linear", "Second")
        self.connect(first, {"workspace": "one"}, "Workspace one")
        self.connect(second, {"workspace": "two"}, "Workspace two")
        old = connection_row(self.store, first)
        sibling = connection_row(self.store, second)
        with self.assertRaises(ConnectorError):
            refresh_connection(self.store, self.security, second, old, {"workspace": "incorrect"})

        self.assertTrue(set_policy(self.store, self.security, first, True, True, ["linear_search"]))
        self.assertFalse(set_policy(self.store, self.security, first, True, True, ["linear_search"]))
        self.assertEqual(self.connectors.instance(first)["generation"], old["generation"] + 1)
        self.assertTrue(self.connectors.connection_revision(first) != old["encrypted"])
        self.assertFalse(self.connectors.allowed("linear_search", instance_id=first))
        self.assertTrue(self.connectors.allowed("linear_search", instance_id=second))
        with self.assertRaises(ConnectorError) as rejected:
            self.connectors.guard("linear_issue", None, old["generation"], instance_id=first)
        self.assertFalse(rejected.exception.dispatched)
        self.connectors.guard("linear_issue", None, sibling["generation"], instance_id=second)
        with self.assertRaisesRegex(ConnectorError, "The connection changed"):
            self.connectors.record_check(first, "outdated", expected_generation=old["generation"])
        self.assertIsNone(self.connectors.policy(second)["checked_at"])
        revoke(self.store, first)
        self.assertIsNone(self.connectors.connection_revision(first))
        self.assertTrue(self.connectors.connection_revision(second) == sibling["encrypted"])
        self.assertEqual((await self.connectors.credentials(second))["workspace"], "two")
        self.assertFalse(self.connectors.allowed("linear_issue", instance_id=first))

    def test_a_revoked_draft_and_stale_ciphertext_cannot_complete_enrollment(self):
        draft = self.draft("linear", "Draft")
        generation = self.connectors.instance(draft)["generation"]
        revoke(self.store, draft)
        with self.assertRaisesRegex(ConnectorError, "The connection changed"):
            save_if_unchanged(self.store, self.security, draft, {"workspace": "stale"}, "Stale", None,
                              expected_generation=generation)
        self.assertIsNone(self.connectors.connection_revision(draft))
        self.connect(draft, {"workspace": "current"}, "Verified", read_only=True)
        old = connection_row(self.store, draft)
        refresh_connection(self.store, self.security, draft, old, {"workspace": "refreshed"})
        with self.assertRaisesRegex(ConnectorError, "The connection changed"):
            save_if_unchanged(self.store, self.security, draft, {"workspace": "stale"}, "Stale",
                              old["encrypted"], expected_generation=old["generation"], read_only=False)
        self.assertTrue(self.connectors.policy(draft)["read_only"])
        self.assertEqual(self.connectors.instance(draft)["label"], "Verified")
        invalidate_connection(self.store, self.security, draft, expected_generation=old["generation"])
        self.assertEqual(self.connectors.instance(draft)["generation"], old["generation"] + 1)
        with self.assertRaisesRegex(ConnectorError, "The connection changed"):
            invalidate_connection(self.store, self.security, draft, expected_generation=old["generation"])

    def test_revocation_invalidates_only_its_own_oauth_state(self):
        first = self.draft("linear", "First")
        second = self.draft("linear", "Second")
        for state, kind, instance, generation in (
            ("first-state", "linear", first, 1),
            ("second-state", "linear", second, 1),
            ("ordinary-state", "login", None, None),
        ):
            self.store.execute(
                "INSERT INTO oauth_states(state_hash,provider,session_id,expires,instance_id,expected_generation) "
                "VALUES(?,?,?,0,?,?)", (state, kind, "session-hash", instance, generation),
            )
        revoke(self.store, first)
        self.assertEqual(
            {row["state_hash"] for row in self.store.rows("SELECT state_hash FROM oauth_states")},
            {"second-state", "ordinary-state"},
        )
        self.assertEqual(self.connectors.instance(first)["generation"], 2)
        self.assertEqual(self.connectors.instance(second)["generation"], 1)

    async def test_slack_installation_and_bot_are_read_from_the_exact_instance(self):
        first = self.draft("slack", "First team")
        second = self.draft("slack", "Second team")
        self.connect(first, {"bot": {"access_token": "synthetic-bot-one", "team": {"id": "T0000001"}}}, "Team one")
        self.connect(second, {"bot": {"access_token": "synthetic-bot-two", "team": {"id": "T0000002"}}}, "Team two")
        self.assertEqual(self.connectors.slack_installation(first)["team_id"], "T0000001")
        self.assertEqual(self.connectors.slack_installation(second)["team_id"], "T0000002")
        self.assertTrue(await self.connectors.slack_bot_token(first) == "synthetic-bot-one")
        revoke(self.store, first)
        self.assertEqual(self.connectors.slack_installation(first), {})
        with self.assertRaisesRegex(ConnectorError, "install the workspace bot"):
            await self.connectors.slack_bot_token(first)
        self.assertTrue(await self.connectors.slack_bot_token(second) == "synthetic-bot-two")

    def test_slack_reconnect_only_retries_profiles_for_its_instance(self):
        first = self.draft("slack", "First team")
        second = self.draft("slack", "Second team")
        team, sender = "T0000001", "U0000001"
        first_actor = f"slack:{first}:{team}:{sender}"
        transferred_actor = f"slack:{team}:{sender}"
        stamp = now()
        for actor, instance_id in ((first_actor, first), (transferred_actor, second)):
            self.store.execute(
                """INSERT INTO users(id,kind,name,created_at,updated_at,slack_instance_id,slack_team_id,
                   slack_user_id,profile_next_check) VALUES(?,'slack','Test actor',?,?,?,?,?,300)""",
                (actor, stamp, stamp, instance_id, team, sender),
            )
        self.connect(first, {"bot": {"team": {"id": team}}}, "Workspace")
        self.assertEqual(
            {row["id"]: row["profile_next_check"] for row in self.store.rows("SELECT id,profile_next_check FROM users")},
            {first_actor: 0, transferred_actor: 300},
        )

    async def test_unselected_personal_slack_never_uses_an_organization_credential(self):
        organization = self.draft("slack", "Organization")
        self.connect(organization, {"access_token": "synthetic-shared"}, "Verified workspace")

        async def unexpected_dispatch(*args, **kwargs):
            self.fail("A missing personal grant reached organization dispatch.")

        self.connectors.request = unexpected_dispatch
        with self.assertRaises(ConnectorError) as rejected:
            await self.connectors.call("slack_search", {"query": "test"}, instance_id=organization,
                                       personal_owner="actor-without-private-grant")
        self.assertEqual(rejected.exception.code, "connection_provider_mismatch")
        self.assertFalse(rejected.exception.dispatched)

    async def test_slack_user_refresh_cannot_change_workspace_or_install_a_bot(self):
        instance_id = self.draft("slack", "Workspace")
        self.connect(instance_id, {
            "id": "U0000001", "team_id": "T0000001", "expires_at": 1,
            "access_token": "synthetic-before", "refresh_token": "synthetic-refresh",
        }, "Verified workspace")
        initial = connection_row(self.store, instance_id)

        async def rotated(provider, *, refresh_token):
            self.assertEqual(provider, "slack")
            self.assertTrue(refresh_token == "synthetic-refresh")
            return {
                "access_token": "synthetic-after", "refresh_token": "synthetic-refresh",
                "token_type": "user", "expires_at": 1,
                "bot": {"access_token": "synthetic-unselected-bot"},
            }

        self.connectors.exchange = rotated
        fresh = await self.connectors.credentials(instance_id)
        current = connection_row(self.store, instance_id)
        self.assertEqual((fresh["id"], fresh["team_id"]), ("U0000001", "T0000001"))
        self.assertNotIn("bot", fresh)
        self.assertEqual(current["generation"], initial["generation"])
        self.assertTrue(fresh[AUTHORITY] == json.loads(self.security.decrypt(initial["encrypted"]))[AUTHORITY])

        async def foreign_workspace(provider, *, refresh_token):
            return {**await rotated(provider, refresh_token=refresh_token), "team_id": "T0000002"}

        self.connectors.exchange = foreign_workspace
        with self.assertRaisesRegex(ConnectorError, "different account"):
            await self.connectors.credentials(instance_id)
        self.assertTrue(self.connectors.connection_revision(instance_id) == current["encrypted"])

    async def test_preloaded_row_keeps_expiry_refresh_and_generation_rechecks(self):
        instance_id = self.draft("linear", "Team")
        self.connect(instance_id, {
            "access_token": "synthetic-before", "refresh_token": "synthetic-refresh",
            "expires_at": 1,
        }, "Expiring")
        captured = connection_row(self.store, instance_id)
        exchanged = []

        async def rotated(provider, *, refresh_token, base_url=None):
            exchanged.append((provider, refresh_token))
            return {
                "access_token": "synthetic-after", "refresh_token": "synthetic-refresh-next",
                "expires_at": 1,
            }

        self.connectors.exchange = rotated
        fresh = await self.connectors.credentials(instance_id, row=captured)
        self.assertEqual(fresh["access_token"], "synthetic-after")
        self.assertEqual(exchanged, [("linear", "synthetic-refresh")])
        current = connection_row(self.store, instance_id)
        self.assertEqual(current["generation"], captured["generation"])
        self.assertNotEqual(current["encrypted"], captured["encrypted"])

        self.connect(instance_id, {
            "access_token": "synthetic-newer", "refresh_token": "synthetic-refresh-newer",
            "expires_at": 1,
        }, "Replaced")
        with self.assertRaises(ConnectorError) as rejected:
            await self.connectors.credentials(instance_id, row=current)
        self.assertEqual(rejected.exception.code, "access_changed")
        self.assertEqual(len(exchanged), 1)
