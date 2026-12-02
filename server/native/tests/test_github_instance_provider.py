"""Synthetic tests for instance-bound GitHub credentials and metadata."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.connector_errors import ConnectorError
from app.connectors import Connectors
from app.db import Store

A = "00000000-0000-4000-8000-000000000001"
B = "00000000-0000-4000-8000-000000000002"


class InstanceProviderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name), "synthetic-model")
        self.security = SimpleNamespace(encrypt=lambda value: value, decrypt=lambda value: value)
        self.settings = SimpleNamespace()
        credentials = {"kind": "github_app", "installation_id": 7, "account_id": 9, "repository_ids": [12]}
        for instance, name in ((A, "synthetic-a"), (B, "synthetic-b")):
            self.store.execute(
                "INSERT INTO connections(instance_id,provider,name,encrypted,label,generation,updated_at) "
                "VALUES(?, 'github', ?, ?, '', 1, '2026-01-01T00:00:00Z')",
                (instance, name, json.dumps(credentials)),
            )
        self.connectors = Connectors(self.store, self.security, self.settings)
        self.github = self.connectors.github
        self.first = self.github.for_instance(A)
        self.second = self.github.for_instance(B)

    def tearDown(self):
        self.tmp.cleanup()

    async def test_app_metadata_cache_and_generation_are_isolated(self):
        self.first.save_app({"id": 1, "pem": "synthetic-a", "owner_id": 9})
        self.second.save_app({"id": 1, "pem": "synthetic-b", "owner_id": 9})
        credentials = self.first.saved_credentials()
        self.first.remember_repository({"id": 12, "full_name": "org/first", "owner": {"id": 9}}, credentials)
        self.second.remember_repository({"id": 12, "full_name": "org/second", "owner": {"id": 9}}, credentials)
        self.assertEqual(self.first.target("org/first"), 12)
        with self.assertRaises(ConnectorError):
            self.first.target("org/second")
        self.assertEqual(self.second.repository_options(), [{"id": 12, "full_name": "org/second"}])
        self.assertNotEqual(self.first.connection_version(), self.second.connection_version())
        calls = []

        async def request(method, path, **kwargs):
            calls.append(kwargs["json"])
            return {"token": f"synthetic-{len(calls)}", "expires_at": "2999-01-01T00:00:00Z"}

        self.first.request = self.second.request = request
        self.first.app_jwt = self.second.app_jwt = lambda config: "synthetic-jwt"
        self.assertEqual(await self.first.installation_token(repository=12), "synthetic-1")
        self.assertEqual(await self.first.installation_token(repository=12), "synthetic-1")
        self.assertEqual(await self.second.installation_token(repository=12), "synthetic-2")
        stale = self.github.for_instance(A)
        self.first.save_app({"id": 2, "pem": "synthetic-next", "owner_id": 9})
        with self.assertRaises(ConnectorError):
            stale.remember_repository({"id": 12, "full_name": "org/wrong", "owner": {"id": 9}}, credentials)
        with self.assertRaises(ConnectorError):
            stale.save_app({"id": 3})
        self.assertEqual(self.second.app_config()["pem"], "synthetic-b")
        self.assertEqual(await self.second.installation_token(repository=12), "synthetic-2")
        self.assertEqual(await self.first.installation_token(repository=12), "synthetic-3")
        restarted = self.github.for_instance(B)
        restarted.tokens = {}
        restarted.request, restarted.app_jwt = request, lambda config: "synthetic-jwt"
        self.assertEqual(restarted.repository_options(), [{"id": 12, "full_name": "org/second"}])
        self.assertEqual(await restarted.installation_token(repository=12), "synthetic-4")

    async def test_token_is_discarded_if_generation_changes_during_request(self):
        self.first.save_app({"id": 1, "pem": "synthetic", "owner_id": 9})
        self.first.app_jwt = lambda config: "synthetic-jwt"

        async def request(method, path, **kwargs):
            self.store.execute("UPDATE connections SET generation=generation+1 WHERE instance_id=?", (A,))
            return {"token": "synthetic", "expires_at": "2999-01-01T00:00:00Z"}

        self.first.request = request
        with self.assertRaises(ConnectorError):
            await self.first.installation_token(repository=12)
        self.assertEqual(self.github.tokens, {})

    async def test_binding_rejects_invalid_and_wrong_provider(self):
        self.store.execute("UPDATE connections SET provider='slack' WHERE instance_id=?", (A,))
        with self.assertRaises(ConnectorError):
            self.github.for_instance(A)
        for value in (None, "github", "{" + A + "}", 1):
            with self.assertRaises(ValueError):
                self.github.for_instance(value)
        with self.assertRaises(ConnectorError):
            self.github.app_config()

    async def test_refresh_and_selected_target_keep_other_instance_unchanged(self):
        self.first.save_app({"id": 1, "pem": "synthetic-a", "owner_id": 9})
        credentials = self.first.saved_credentials()
        self.first.remember_repository({"id": 12, "full_name": "org/old", "owner": {"id": 9}}, credentials)
        self.second.remember_repository({"id": 12, "full_name": "other/repo", "owner": {"id": 9}}, credentials)

        async def installation(_credentials):
            return {"permissions": {"administration": "read"}}

        async def token(*args, **kwargs):
            return "synthetic"

        async def request(method, path, **kwargs):
            repo = {"id": 12, "full_name": "org/renamed", "owner": {"id": 9}}
            return {"repositories": [repo]} if path == "/installation/repositories" else repo

        self.first.installation = installation
        self.first.metadata_token = token
        self.first.installation_token = token
        self.first.request = request
        await self.first.refresh_connection()
        self.assertEqual(await self.first.selected_target({}, repository="org/old"), 12)
        self.assertEqual(self.first.repository_options(), [{"id": 12, "full_name": "org/renamed"}])
        self.assertEqual(self.first.target("org/old"), 12)
        self.assertEqual(self.second.repository_options(), [{"id": 12, "full_name": "other/repo"}])
        self.assertEqual(
            self.store.rows("SELECT instance_id,label FROM connections ORDER BY instance_id"),
            [{"instance_id": A, "label": "org/renamed"}, {"instance_id": B, "label": ""}],
        )
        self.assertEqual(
            self.store.rows("SELECT instance_id,check_status FROM connection_policies"),
            [{"instance_id": A, "check_status": "healthy"}],
        )

    async def test_refresh_rejects_reenrollment_before_any_metadata_write(self):
        self.first.save_app({"id": 1, "pem": "synthetic", "owner_id": 9})
        credentials = self.first.saved_credentials()
        self.first.remember_repository({"id": 12, "full_name": "org/old", "owner": {"id": 9}}, credentials)
        self.second.remember_repository({"id": 12, "full_name": "other/repo", "owner": {"id": 9}}, credentials)

        async def installation(_credentials):
            return {"permissions": {"administration": "read"}}

        async def token(*args, **kwargs):
            return "synthetic"

        async def request(method, path, **kwargs):
            self.store.execute(
                "UPDATE connections SET generation=generation+1, encrypted=? WHERE instance_id=?",
                ('{"revoked":true}', A),
            )
            return {"repositories": [{"id": 12, "full_name": "org/renamed", "owner": {"id": 9}}]}

        self.first.installation = installation
        self.first.metadata_token = token
        self.first.request = request
        with self.assertRaises(ConnectorError):
            await self.first.refresh_connection()
        self.assertEqual(self.first.repository_options(credentials), [{"id": 12, "full_name": "org/old"}])
        self.assertEqual(self.second.repository_options(), [{"id": 12, "full_name": "other/repo"}])
        self.assertEqual(
            self.store.rows("SELECT instance_id,label FROM connections ORDER BY instance_id"),
            [{"instance_id": A, "label": ""}, {"instance_id": B, "label": ""}],
        )
        self.assertEqual(self.store.rows("SELECT instance_id FROM connection_policies"), [])

    async def test_selected_target_rejects_changed_credential_before_rename(self):
        self.first.save_app({"id": 1, "pem": "synthetic", "owner_id": 9})
        credentials = self.first.saved_credentials()
        self.first.remember_repository({"id": 12, "full_name": "org/old", "owner": {"id": 9}}, credentials)

        async def token(*args, **kwargs):
            return "synthetic"

        async def request(method, path, **kwargs):
            self.store.execute("UPDATE connections SET encrypted=? WHERE instance_id=?", ('{"changed":true}', A))
            return {"id": 12, "full_name": "org/renamed", "owner": {"id": 9}}

        self.first.installation_token = token
        self.first.request = request
        with self.assertRaises(ConnectorError):
            await self.first.selected_target({}, repository_id=12)
        self.assertEqual(self.first.repository_options(credentials), [{"id": 12, "full_name": "org/old"}])

    async def test_authority_uses_selected_instance_and_its_policy(self):
        credentials = self.first.saved_credentials()
        for github, name in ((self.first, "org/first"), (self.second, "org/second")):
            github.remember_repository({"id": 12, "full_name": name, "owner": {"id": 9}}, credentials)
        self.store.execute("INSERT INTO connection_policies(instance_id,enabled) VALUES(?,0)", (B,))
        run = {"id": "run", "status": "running", "deleted_at": "", "plugins": [A],
               "token_hash": "synthetic", "active_message_id": 1}
        self.store.run = lambda identity: run if identity == "run" else None
        self.first.ensure_read_allowed(target=12, run=run)
        self.first.ensure_publish_allowed(run, self.first.connection_version())
        self.first.coding_authority(run, "github_issues", self.first.connection_version(), 12)
        self.first.settings.repository_context_enabled = True
        self.assertEqual(self.first.context_index.authority(run, 12)[2], 12)
        with self.assertRaises(ConnectorError):
            self.second.context_index.authority(run, 12)
        self.second.selected_target = AsyncMock()
        with self.assertRaises(ConnectorError):
            await self.second.coding_call(run, "github_issues", {"repository_id": 12})
        self.second.selected_target.assert_not_awaited()
        with self.assertRaises(ConnectorError):
            self.second.ensure_read_allowed(target=12, run=run)
        with self.assertRaises(ConnectorError):
            self.second.ensure_publish_allowed(run, self.second.connection_version())
        with self.assertRaises(ConnectorError):
            self.second.ensure_read_allowed(target=12)
        run["plugins"] = ["github"]
        with self.assertRaises(ConnectorError):
            self.first.ensure_publish_allowed(run, self.first.connection_version())

    async def test_repository_no_match_is_distinct_from_invalid_and_ambiguous(self):
        credentials = self.first.saved_credentials()
        with self.assertRaises(ConnectorError) as missing:
            self.first.target(13, credentials)
        self.assertEqual((missing.exception.code, missing.exception.dispatched), ("repository_not_selected", False))
        with self.assertRaises(ConnectorError) as invalid:
            self.first.target(13, {**credentials, "installation_id": 0})
        self.assertNotEqual(invalid.exception.code, "repository_not_selected")
        selected = {**credentials, "repository_ids": [12, 13]}
        for identity in (12, 13):
            self.first.remember_repository({"id": identity, "full_name": f"org/repo{identity}", "owner": {"id": 9}},
                                           selected, alias="org/ambiguous")
        with self.assertRaises(ConnectorError) as ambiguous:
            self.first.target("org/ambiguous", selected)
        self.assertNotEqual(ambiguous.exception.code, "repository_not_selected")
