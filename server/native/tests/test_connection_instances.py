"""Canonical named connection instances in the native product runtime.

A grant identity is the historical hashed authority of one credential, never a
provider type and never the instance UUID. These cases seed real source rows in
a temporary Store and prove that two instances of one provider keep distinct
exact grants, a rename keeps grant identity, a duplicate authority fails closed,
a missing audit stays ``None`` in the preimage, the Grant shape keeps no
instance locator, instance lookup is trusted and current, a Slack installation
is read from one exact instance, and an OAuth state binds the exact instance
generation.
"""

import copy
import hashlib
import inspect
import json
import tempfile
import time
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import NAMESPACE_URL, uuid5

import httpx
from app.connection_authority import AUTHORITY, authority, save_if_unchanged
from app.connector_errors import ConnectorError
from app.db import Store, now
from app.schema_initializers import initialize_authentication_policy
from app.security import digest as state_digest
from app.slack_origin import installation_authority
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from taskonaut.contracts import Grant
from taskonaut.product_connections import ProductConnections, routes
from taskonaut.security import Security

GITLAB_BASE = "https://git.example.test/installation"
SESSION_ID = "session-operator"

GITLAB_FIRST = "1a111111-1111-4111-8111-111111111111"
GITLAB_SECOND = "2b222222-2222-4222-8222-222222222222"
GITLAB_SOLO = "3c333333-3333-4333-8333-333333333333"
GITLAB_SHARED_FIRST = "4d444444-4444-4444-8444-444444444444"
GITLAB_SHARED_SECOND = "5e555555-5555-4555-8555-555555555555"
SLACK_ORG = "6f666666-6666-4666-8666-666666666666"
SLACK_USER_ONLY = "70777777-7777-4777-8777-777777777777"
PERSONAL_A = "8a888888-8888-4888-8888-888888888888"
PERSONAL_B = "9b999999-9999-4999-8999-999999999999"
LINEAR_ROUTE = "acaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"


class ConnectionInstanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="connection-instances-")
        self.addCleanup(directory.cleanup)
        self.security = Security(Fernet.generate_key())
        self.store = Store(Path(directory.name))

        def require(_request, *, mutation=False, admin=False):
            return SESSION_ID

        self.source_security = SimpleNamespace(
            encrypt=self.security.seal,
            decrypt=lambda value: self.security.unseal(value).decode(),
            require=require,
        )
        settings_values = {
            "public_url": "https://taskonaut.example.test",
            "cloudflare_access_login": False,
            "organization_identity_allowed": lambda email: bool(email),
        }
        for provider in ("linear", "notion", "slack"):
            for field in ("client_id", "client_secret"):
                settings_values[f"{provider}_{field}"] = ""
        settings_values.update(
            linear_client_id="synthetic-linear-client",
            linear_client_secret="synthetic-linear-secret",
        )
        self.settings = SimpleNamespace(**settings_values)
        self.identity = SimpleNamespace(
            schema=None,
            authenticate=AsyncMock(),
            require_request_current=AsyncMock(),
        )
        self.service = ProductConnections(
            SimpleNamespace(
                store_proxy=self.store,
                security=self.source_security,
                settings=self.settings,
                identity=self.identity,
            ),
            SimpleNamespace(execution_schema=None),
        )
        initialize_authentication_policy(self.store)
        self.store.execute(
            "INSERT OR REPLACE INTO authentication_policy(id,login_policy,revision,updated_by,updated_at) "
            "VALUES(1,'both',1,'test',?)",
            (now(),),
        )

    def seed_connection(self, instance_id, provider, name, credentials=None, *, label="", generation=1):
        encrypted = self.security.seal(json.dumps(credentials)) if credentials is not None else None
        self.store.execute(
            "INSERT INTO connections(instance_id,provider,name,encrypted,label,generation,updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (instance_id, provider, name, encrypted, label, generation, now()),
        )
        return encrypted

    def gitlab_credentials(self, token, marker):
        return {
            "base_url": GITLAB_BASE,
            "token": token,
            "account_scope": "full",
            "kind": "personal",
            AUTHORITY: marker,
        }

    def seed_gitlab(self, instance_id, name, token, *, marker):
        credentials = self.gitlab_credentials(token, marker)
        return credentials, self.seed_connection(instance_id, "gitlab", name, credentials, label=name)

    def seed_user(self, user_id, email):
        self.store.execute(
            "INSERT INTO users(id,kind,email,name,created_at,updated_at) VALUES(?,?,?,?,?,?)",
            (user_id, "google", email, user_id, now(), now()),
        )

    def seed_personal(self, instance_id, owner, name, token):
        credentials = {
            "access_token": token,
            "team_id": "T0SYNTHETIC",
            AUTHORITY: f"synthetic-personal-{instance_id}",
        }
        encrypted = self.security.seal(json.dumps(credentials))
        self.store.execute(
            "INSERT INTO personal_slack_grants(owner_id,instance_id,name,revision,encrypted,label,health,"
            "enabled,read_only,excluded_tools,policy_audit,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,'healthy',1,1,'[]',NULL,?,?)",
            (owner, instance_id, name, f"revision-{instance_id}", encrypted, name, now(), now()),
        )
        return credentials, encrypted

    def pairs(self, actor="actor", *, shared_session=True, surface="automation"):
        return self.service._grant_pairs(
            actor, shared_session=shared_session, surface=surface,
        )

    def client(self):
        app = FastAPI()
        app.include_router(routes(self.service))
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://taskonaut.example.test",
        )

    def gitlab_reference(self, credentials, encrypted, *, policy_audit=None):
        return {
            "provider": "gitlab",
            "personal_owner": None,
            "repository_id": None,
            "access": "organization",
            "policy_audit": policy_audit,
            "epoch": authority(credentials, encrypted),
            "read_only": False,
            "excluded_tools": [],
            "account_scope": "full",
            "base_url": GITLAB_BASE,
        }

    @staticmethod
    def canonical_identity(reference):
        digest_hex = hashlib.sha256(json.dumps(reference, sort_keys=True).encode()).hexdigest()
        return str(uuid5(NAMESPACE_URL, "taskonaut/canonical-connection/" + digest_hex)), digest_hex

    def kubernetes_grants(self, instance_id):
        grants = [grant for pair_instance, grant in self.pairs() if pair_instance == instance_id]
        indexed = {grant.policy["product"]["kubernetes_namespace"]: grant for grant in grants}
        self.assertEqual(len(indexed), len(grants))
        return indexed

    def stored_connection(self, instance_id):
        return self.store.rows(
            "SELECT encrypted,generation FROM connections WHERE instance_id=?", (instance_id,),
        )[0]

    def audit_actions(self, instance_id):
        return [
            row["action"] for row in self.store.rows(
                "SELECT action FROM connection_audit WHERE instance_id=? ORDER BY id", (instance_id,),
            )
        ]

    async def test_disconnect_only_revokes_the_confirmed_generation(self):
        from connection_instances import connect

        self.seed_connection(LINEAR_ROUTE, "linear", "Example", {}, label="First")
        path = f"/api/product/connections/{LINEAR_ROUTE}"
        accounts = self.service.accounts

        async def replace_after_read():
            rows = await accounts()
            connect(self.store, self.source_security, LINEAR_ROUTE, {}, "Replacement")
            return rows

        async with self.client() as client:
            with patch.object(self.service, "accounts", replace_after_read):
                response = await client.get("/api/product/connections")
            self.assertEqual(response.status_code, 200)
            shown = response.json()[0]
            self.assertEqual((shown["label"], shown["generation"]), ("First", 1))
            current = self.service.connectors.instance(LINEAR_ROUTE)
            self.assertEqual((current["label"], current["generation"]), ("Replacement", 2))
            self.service.connectors.record_check(LINEAR_ROUTE, "healthy", expected_generation=current["generation"])
            self.store.execute(
                "INSERT INTO oauth_states(state_hash,provider,session_id,expires,instance_id,expected_generation) "
                "VALUES(?,?,?,0,?,?)", ("replacement-state", "linear", "session", LINEAR_ROUTE, current["generation"]),
            )
            health = self.service.connectors.policy(LINEAR_ROUTE)
            for params, status in (({}, 422), ({"expected_generation": 0}, 422),
                                   ({"expected_generation": shown["generation"]}, 409)):
                response = await client.delete(path, params=params)
                self.assertEqual(response.status_code, status)
                self.assertEqual(self.service.connectors.instance(LINEAR_ROUTE), current)
            self.assertEqual(self.service.connectors.policy(LINEAR_ROUTE), health)
            self.assertTrue(self.store.rows("SELECT 1 FROM oauth_states WHERE instance_id=?", (LINEAR_ROUTE,)))
            refreshed = (await client.get("/api/product/connections")).json()[0]
            params = {"expected_generation": refreshed["generation"]}
            response = await client.delete(path, params=params)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(self.service.connectors.instance(LINEAR_ROUTE)["connected"])
            self.assertIsNone(self.service.connectors.policy(LINEAR_ROUTE)["checked_at"])
            self.assertFalse(self.store.rows("SELECT 1 FROM oauth_states WHERE instance_id=?", (LINEAR_ROUTE,)))
            self.assertEqual((await client.delete(path, params=params)).status_code, 409)
        self.assertEqual(len(self.store.rows(
            "SELECT id FROM connection_audit WHERE instance_id=?", (LINEAR_ROUTE,),
        )), 1)

    async def test_two_same_provider_instances_keep_distinct_exact_grant_ids(self):
        first, first_encrypted = self.seed_gitlab(
            GITLAB_FIRST, "GitLab First", "synthetic-gitlab-token-first",
            marker="synthetic-authority-first",
        )
        second, second_encrypted = self.seed_gitlab(
            GITLAB_SECOND, "GitLab Second", "synthetic-gitlab-token-second",
            marker="synthetic-authority-second",
        )
        by_instance = dict(self.pairs())
        self.assertEqual(set(by_instance), {GITLAB_FIRST, GITLAB_SECOND})
        first_grant, second_grant = by_instance[GITLAB_FIRST], by_instance[GITLAB_SECOND]
        self.assertNotEqual(first_grant.id, second_grant.id)
        self.assertEqual(first_grant.kind, "gitlab")
        self.assertEqual(second_grant.kind, "gitlab")
        for grant, credentials, encrypted in (
            (first_grant, first, first_encrypted),
            (second_grant, second, second_encrypted),
        ):
            expected_id, digest_hex = self.canonical_identity(
                self.gitlab_reference(credentials, encrypted),
            )
            self.assertEqual(grant.id, expected_id)
            self.assertEqual(grant.revision, int(digest_hex[:7], 16) + 1)
            resolved = await self.service.resolve_grants("actor", [grant.id])
            self.assertEqual(len(resolved), 1)
            self.assertEqual(resolved[0], grant)
            self.assertEqual(resolved[0].policy, grant.policy)
        with self.assertRaises(HTTPException) as rejected:
            await self.service.resolve_grants("actor", ["gitlab"])
        self.assertEqual(rejected.exception.status_code, 403)

    async def test_rename_keeps_grant_ids_revisions_and_policies_byte_identical(self):
        self.seed_gitlab(
            GITLAB_FIRST, "GitLab First", "synthetic-gitlab-token-first",
            marker="synthetic-authority-first",
        )
        self.seed_gitlab(
            GITLAB_SECOND, "GitLab Second", "synthetic-gitlab-token-second",
            marker="synthetic-authority-second",
        )
        before = dict(self.pairs())
        names_before = {
            row["instance_id"]: row["name"] for row in await self.service.catalog("actor")
        }
        self.service.connectors.rename_instance(GITLAB_FIRST, "GitLab Renamed")
        after = dict(self.pairs())
        self.assertEqual(set(after), set(before))
        for instance_id in (GITLAB_FIRST, GITLAB_SECOND):
            self.assertEqual(asdict(after[instance_id]), asdict(before[instance_id]))
            self.assertEqual(after[instance_id].id, before[instance_id].id)
            self.assertEqual(after[instance_id].revision, before[instance_id].revision)
            self.assertEqual(after[instance_id].policy, before[instance_id].policy)
        names_after = {
            row["instance_id"]: row["name"] for row in await self.service.catalog("actor")
        }
        self.assertEqual(set(names_after), set(names_before))
        self.assertEqual(names_after[GITLAB_FIRST], "GitLab Renamed")
        self.assertEqual(names_after[GITLAB_SECOND], names_before[GITLAB_SECOND])

    async def test_gitlab_read_projection_is_bound_and_revoked_with_writer(self):
        credentials, encrypted = self.seed_gitlab(
            GITLAB_FIRST, "GitLab", "synthetic-secret", marker="synthetic-authority",
        )
        writer = dict(self.pairs())[GITLAB_FIRST]
        normal = await self.service.catalog("actor")
        readonly = await self.service.catalog("actor", read_only=True)
        self.assertEqual([row["id"] for row in normal], [writer.id])
        self.assertEqual(len(readonly), 1)
        view = readonly[0]
        self.assertNotEqual(view["id"], writer.id)
        self.assertTrue(view["read_only"])
        self.assertNotIn(credentials["token"], json.dumps(normal + readonly))
        grant, = await self.service.resolve_grants("actor", [view["id"]])
        self.assertEqual(grant.credential, "")
        self.assertEqual(await self.service.instance_id_for_grant(grant), GITLAB_FIRST)
        with self.assertRaises(PermissionError):
            await self.service.credentials_for_grant(grant, authorize=AsyncMock(), write=True)
        from pydantic_ai.exceptions import ToolFailed
        from pydantic_ai.tools import ToolDefinition

        from taskonaut.connections import canonical_connection_operation, scoped_operation_name

        operation = "gitlab_create_merge_request"
        name = scoped_operation_name("gitlab", grant.id, operation)
        definition = ToolDefinition(name=name, parameters_json_schema={"type": "object"}, metadata={
            "taskonaut_connection": {"operation": operation, "grant_id": grant.id},
        })
        with self.assertRaisesRegex(ToolFailed, "read-only"):
            canonical_connection_operation(SimpleNamespace(grants=[grant], goal_contract=None), name, definition)
        self.assertEqual(dict(self.pairs())[GITLAB_FIRST], writer)
        self.assertEqual(self.store.rows("SELECT encrypted FROM connections WHERE instance_id=?", (GITLAB_FIRST,))[0]["encrypted"], encrypted)
        engine = create_async_engine(f"sqlite+aiosqlite:///{self.store.path}")
        try:
            async with async_sessionmaker(engine)() as db, db.begin():
                self.assertEqual(await self.service.resolve_grants("actor", [grant.id], db=db), [grant])
                self.assertEqual(await self.service.instance_id_for_grant(grant, db=db), GITLAB_FIRST)
                selected = await self.service.selected_catalog(
                    "actor", [grant.id], shared_session=False, surface="web", db=db,
                )
                self.assertEqual([(row["id"], row["instance_id"]) for row in selected], [(grant.id, GITLAB_FIRST)])
        finally:
            await engine.dispose()
        self.store.execute(
            "INSERT INTO connection_policies(instance_id,enabled,read_only,excluded_tools) VALUES(?,1,1,'[]')",
            (GITLAB_FIRST,),
        )
        current = await self.service.catalog("actor", read_only=True)
        self.assertEqual(len(current), 1)
        self.assertNotEqual(current[0]["id"], grant.id)
        self.assertEqual((await self.service.catalog("actor"))[0]["id"], current[0]["id"])
        with self.assertRaises(PermissionError):
            await self.service.instance_id_for_grant(grant)
        self.store.execute("UPDATE connections SET encrypted=NULL WHERE instance_id=?", (GITLAB_FIRST,))
        with self.assertRaises(HTTPException):
            await self.service.resolve_grants("actor", [grant.id])
        with self.assertRaises(PermissionError):
            await self.service.instance_id_for_grant(grant)

    async def test_read_only_api_catalog(self):
        from taskonaut.api import COOKIE, create_app
        from taskonaut.models import Base, User
        from taskonaut.runtime import Runtime
        from taskonaut.settings import Settings

        self.seed_gitlab(GITLAB_FIRST, "GitLab", "synthetic-secret", marker="synthetic-authority")
        runtime = Runtime(Settings(
            _env_file=None, data_dir=Path(self.store.path).parent,
            database_url="sqlite+aiosqlite:///:memory:", product_mode="standalone",
            database_schema="", default_model="test", runner_bindings=[], runner_capacity=[],
        ))
        try:
            async with runtime.database.engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            async with runtime.database.sessions.begin() as db:
                user = User(id="actor", username="actor", display_name="Actor", password="unused", role="admin")
                db.add(user)
                await db.flush()
                cookie, _ = runtime.security.issue_session(user.id, user.auth_version)
            runtime.product_connections = self.service
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=create_app(runtime, run_dispatcher=False)),
                base_url="http://test", cookies={COOKIE: cookie},
            ) as client:
                normal = await client.get("/api/connections")
                readonly = await client.get("/api/connections?read_only=true")
                shared = await client.get("/api/connections?shared=true")
                shared_readonly = await client.get("/api/connections?shared=true&read_only=true")
                self.assertEqual(normal.status_code, 200, normal.text)
                self.assertEqual(readonly.status_code, 200, readonly.text)
                self.assertEqual(shared.status_code, 200, shared.text)
                self.assertEqual(shared_readonly.status_code, 200, shared_readonly.text)
                self.assertEqual(shared.json(), normal.json())
                self.assertEqual(shared_readonly.json(), readonly.json())
                self.assertFalse(normal.json()[0]["read_only"])
                self.assertTrue(readonly.json()[0]["read_only"])
                self.assertNotEqual(normal.json()[0]["id"], readonly.json()[0]["id"])
                self.assertNotIn("synthetic-secret", normal.text + readonly.text)
        finally:
            runtime.product_connections = None
            await runtime.close()

    async def test_named_picker_disambiguates_shared_repository_and_private_workspace(self):
        self.seed_user("owner", "owner@example.test")
        github_ids = []
        for index, personal_id in enumerate((PERSONAL_A, PERSONAL_B)):
            self.seed_personal(personal_id, "owner", f"Private {index}", f"synthetic-{index}")
            instance = self.service.connectors.create_instance("github", f"GitHub {index}")["instance_id"]
            github_ids.append(instance)
            credentials = {"kind": "github_app", "installation_id": 7, "account_id": 9, "repository_ids": [12]}
            row = self.store.rows(
                "SELECT encrypted,generation FROM connections WHERE instance_id=?", (instance,),
            )[0]
            save_if_unchanged(
                self.store, self.source_security, instance, credentials, "org/repo",
                row["encrypted"], expected_generation=row["generation"],
            )
            self.service.connectors.github.for_instance(instance).remember_repository(
                {"id": 12, "full_name": "org/repo", "owner": {"id": 9}}, credentials,
            )
        self.store.execute("UPDATE personal_slack_grants SET label=? WHERE owner_id=?", ("Same workspace", "owner"))
        before = {row["instance_id"]: row for row in await self.service.catalog("owner")}
        self.assertEqual([before[key]["name"] for key in github_ids], ["GitHub 0 · org/repo", "GitHub 1 · org/repo"])
        self.assertEqual([before[key]["name"] for key in (PERSONAL_A, PERSONAL_B)], ["Private 0", "Private 1"])
        engine = create_async_engine(f"sqlite+aiosqlite:///{self.store.path}", pool_size=1, max_overflow=0)
        try:
            async with async_sessionmaker(engine)() as db, db.begin():
                ids = [row["id"] for row in before.values()]
                with patch("taskonaut.product_connections.source_database", side_effect=AssertionError("external checkout")):
                    selected = await self.service.selected_catalog(
                        "owner", ids + ["missing"], shared_session=False, surface="web", db=db,
                    )
                    shared = await self.service.selected_catalog(
                        "owner", ids, shared_session=True, surface="web", db=db,
                    )
                    other = await self.service.selected_catalog(
                        "other", ids, shared_session=False, surface="web", db=db,
                    )
                fields = ("id", "instance_id", "name", "kind", "read_only", "policy")
                self.assertEqual(
                    {row["instance_id"]: row for row in selected},
                    {key: {field: row[field] for field in fields} for key, row in before.items()},
                )
                self.assertEqual({row["instance_id"] for row in shared}, set(github_ids))
                self.assertEqual({row["instance_id"] for row in other}, set(github_ids))
        finally:
            await engine.dispose()
        self.service.connectors.personal_slack.rename("owner", PERSONAL_A, "Renamed personal")
        self.service.connectors.rename_instance(github_ids[1], "Renamed GitHub")
        after = {row["instance_id"]: row for row in await self.service.catalog("owner")}
        self.assertEqual(after[PERSONAL_A]["name"], "Renamed personal")
        self.assertEqual(after[github_ids[1]]["name"], "Renamed GitHub · org/repo")
        self.assertEqual({key: row["id"] for key, row in before.items()}, {key: row["id"] for key, row in after.items()})
        self.assertEqual({row["instance_id"] for row in await self.service.catalog("owner", shared_session=True)},
                         set(github_ids))

    async def test_duplicate_canonical_authority_fails_closed(self):
        credentials = self.gitlab_credentials(
            "synthetic-gitlab-token-shared", "synthetic-authority-shared",
        )
        self.seed_connection(GITLAB_SHARED_FIRST, "gitlab", "Shared First", credentials)
        self.seed_connection(GITLAB_SHARED_SECOND, "gitlab", "Shared Second", credentials)
        self.assertEqual(len(self.store.rows("SELECT * FROM connections")), 2)
        with self.assertRaises(PermissionError) as rejected:
            self.pairs()
        message = str(rejected.exception)
        self.assertIn("same canonical authority", message)
        self.assertIn("duplicate", message.lower())

    async def test_missing_audit_history_keeps_none_in_the_preimage(self):
        credentials, encrypted = self.seed_gitlab(
            GITLAB_SOLO, "GitLab Solo", "synthetic-gitlab-token-solo",
            marker="synthetic-authority-solo",
        )
        self.assertEqual(self.store.rows("SELECT * FROM connection_audit"), [])
        pairs = self.pairs()
        self.assertEqual(len(pairs), 1)
        instance_id, grant = pairs[0]
        self.assertEqual(instance_id, GITLAB_SOLO)
        reference = {
            "provider": "gitlab",
            "personal_owner": None,
            "repository_id": None,
            "access": "organization",
            "policy_audit": None,
            "epoch": authority(credentials, encrypted),
            "read_only": False,
            "excluded_tools": [],
            "account_scope": "full",
            "base_url": GITLAB_BASE,
        }
        self.assertEqual(reference["epoch"], "synthetic-authority-solo")
        digest_hex = hashlib.sha256(json.dumps(reference, sort_keys=True).encode()).hexdigest()
        self.assertEqual(
            grant.id, str(uuid5(NAMESPACE_URL, "taskonaut/canonical-connection/" + digest_hex)),
        )
        self.assertEqual(grant.revision, int(digest_hex[:7], 16) + 1)
        zeroed = {**reference, "policy_audit": 0}
        zero_digest = hashlib.sha256(json.dumps(zeroed, sort_keys=True).encode()).hexdigest()
        self.assertNotEqual(
            grant.id, str(uuid5(NAMESPACE_URL, "taskonaut/canonical-connection/" + zero_digest)),
        )

    async def test_grant_payload_keeps_the_historical_key_set_only(self):
        self.seed_gitlab(
            GITLAB_SOLO, "GitLab Solo", "synthetic-gitlab-token-solo",
            marker="synthetic-authority-solo",
        )
        instance_id, grant = self.pairs()[0]
        self.assertEqual(instance_id, GITLAB_SOLO)
        payload = asdict(grant)
        self.assertEqual(
            set(payload), {"id", "kind", "revision", "credential", "read_only", "policy"},
        )
        self.assertNotIn("instance_id", payload)
        self.assertNotIn("instance", payload)
        self.assertEqual(grant.credential, "")
        self.assertNotIn(GITLAB_SOLO, json.dumps(payload))
        self.assertEqual(Grant(**copy.deepcopy(payload)), grant)
        persisted = json.loads(json.dumps(payload))
        self.assertEqual(Grant(**persisted), grant)
        old_format = {
            "id": payload["id"],
            "kind": payload["kind"],
            "revision": payload["revision"],
            "credential": "",
            "read_only": grant.read_only,
            "policy": copy.deepcopy(payload["policy"]),
        }
        self.assertEqual(Grant(**old_format), grant)

    async def test_standalone_grant_lookup_uses_one_checkout_and_observes_revocation(self):
        for instance in (GITLAB_FIRST, GITLAB_SECOND, GITLAB_SOLO):
            self.seed_gitlab(instance, instance, "fixture", marker=instance)
        grant = dict(self.pairs())[GITLAB_FIRST]
        with patch.object(self.store, "connect", wraps=self.store.connect) as checkout:
            self.assertEqual(await self.service.instance_id_for_grant(grant), GITLAB_FIRST)
            checkout.assert_called_once()
        self.store.execute("UPDATE connections SET encrypted=NULL WHERE instance_id=?", (GITLAB_FIRST,))
        with self.assertRaises(PermissionError):
            await self.service.instance_id_for_grant(grant)
        with self.assertRaises(HTTPException) as denied:
            await self.service.resolve_grants("actor", [grant.id])
        self.assertEqual(denied.exception.status_code, 403)

    async def test_linked_slack_actor_resolves_with_the_current_snapshot_policy(self):
        self.seed_user("owner", "owner@example.test")
        self.seed_personal(PERSONAL_A, "owner", "Personal", "fixture")
        self.store.execute(
            "INSERT INTO users(id,kind,email,name,profile_eligible,profile_checked_at,created_at,updated_at) "
            "VALUES(?,?,?,?,1,?,?,?)",
            ("sender", "slack", "owner@example.test", "Sender", now(), now(), now()),
        )
        self.seed_gitlab(GITLAB_FIRST, "GitLab", "fixture", marker=GITLAB_FIRST)
        pairs = dict(self.pairs("owner", shared_session=False, surface="web"))
        grant, personal = pairs[GITLAB_FIRST], pairs[PERSONAL_A]
        engine = create_async_engine(f"sqlite+aiosqlite:///{self.store.path}")
        self.addAsyncCleanup(engine.dispose)
        for allowed in (True, False):
            if not allowed:
                self.store.execute("UPDATE authentication_policy SET login_policy='local',revision=2 WHERE id=1")
            async with async_sessionmaker(engine)() as db, db.begin():
                for session in (None, db):
                    with patch.object(self.store, "connect", wraps=self.store.connect) as checkout:
                        if allowed:
                            self.assertEqual(await self.service.resolve_grants("sender", [grant.id], db=session), [grant])
                        else:
                            with self.assertRaisesRegex(ConnectorError, "Sign in again"):
                                await self.service.resolve_grants("sender", [grant.id], db=session)
                        self.assertEqual(checkout.call_count, int(session is None))
                    if allowed:
                        with self.assertRaises(HTTPException) as denied:
                            await self.service.resolve_grants("sender", [personal.id], db=session)
                        self.assertEqual(denied.exception.status_code, 403)

    async def test_instance_lookup_is_async_current_and_never_borrows_another_slot(self):
        self.seed_gitlab(
            GITLAB_FIRST, "GitLab First", "synthetic-gitlab-token-first",
            marker="synthetic-authority-first",
        )
        self.seed_gitlab(
            GITLAB_SECOND, "GitLab Second", "synthetic-gitlab-token-second",
            marker="synthetic-authority-second",
        )
        self.seed_user("owner-a", "owner-a@example.test")
        self.seed_user("owner-b", "owner-b@example.test")
        personal_a, encrypted_a = self.seed_personal(
            PERSONAL_A, "owner-a", "Personal A", "synthetic-personal-token-a",
        )
        self.seed_personal(PERSONAL_B, "owner-b", "Personal B", "synthetic-personal-token-b")

        self.assertTrue(inspect.iscoroutinefunction(ProductConnections.instance_id_for_grant))
        self.assertEqual(
            set(inspect.signature(ProductConnections.instance_id_for_grant).parameters),
            {"self", "grant", "db"},
        )

        by_instance = dict(self.pairs())
        self.assertEqual(
            await self.service.instance_id_for_grant(by_instance[GITLAB_FIRST]), GITLAB_FIRST,
        )
        self.assertEqual(
            await self.service.instance_id_for_grant(by_instance[GITLAB_FIRST].id), GITLAB_FIRST,
        )
        self.assertEqual(
            await self.service.instance_id_for_grant(by_instance[GITLAB_SECOND]), GITLAB_SECOND,
        )
        self.assertEqual(
            await self.service.instance_id_for_grant(by_instance[GITLAB_SECOND].id), GITLAB_SECOND,
        )
        tampered = copy.deepcopy(by_instance[GITLAB_FIRST].policy)
        tampered["require_approval"] = True
        with self.assertRaises(PermissionError):
            await self.service.instance_id_for_grant(
                replace(by_instance[GITLAB_FIRST], policy=tampered),
            )
        with self.assertRaises(PermissionError):
            await self.service.instance_id_for_grant(
                str(uuid5(NAMESPACE_URL, "taskonaut/absent-grant")),
            )

        # A private Slack grant is owner-scoped: its id alone carries no web
        # context, so it never selects the original owner's or a sibling's slot.
        private_reference = {
            "provider": "slack",
            "personal_owner": "owner-a",
            "repository_id": None,
            "access": "personal_reads",
            "policy_audit": None,
            "epoch": authority(personal_a, encrypted_a),
            "read_only": True,
            "excluded_tools": [],
        }
        private_id, private_digest = self.canonical_identity(private_reference)
        with self.assertRaises(PermissionError):
            await self.service.instance_id_for_grant(private_id)
        forged = Grant(
            id=private_id, kind="slack", revision=int(private_digest[:7], 16) + 1,
            credential="", read_only=True,
            policy={
                "require_approval": False, "excluded_tools": [], "product": {
                    "provider": "slack", "personal_owner": "owner-b",
                    "access": "personal_reads", "repository_id": None,
                    "authority": private_digest,
                },
            },
        )
        with self.assertRaises(PermissionError):
            await self.service.instance_id_for_grant(forged)

    async def test_captured_binding_is_exact_short_lived_and_provides_the_credential_row(self):
        from taskonaut.product_connections import instance_binding_for_grant, reuse_grant_binding

        self.seed_gitlab(
            GITLAB_FIRST, "GitLab First", "synthetic-token", marker="synthetic-authority-first",
        )
        grant = dict(self.pairs())[GITLAB_FIRST]
        instance_id, binding = await instance_binding_for_grant(self.service, grant)
        self.assertEqual(instance_id, GITLAB_FIRST)
        self.assertIsNotNone(binding)
        with reuse_grant_binding(binding), \
                patch.object(self.store, "connect", wraps=self.store.connect) as checkout:
            credentials = await self.service.credentials_for_grant(grant, authorize=AsyncMock())
        self.assertEqual(credentials["token"], "synthetic-token")
        self.assertEqual(checkout.call_count, 0)

        tampered = replace(grant, policy={**grant.policy, "require_approval": True})
        with reuse_grant_binding(binding), self.assertRaises(PermissionError):
            await self.service.credentials_for_grant(tampered, authorize=AsyncMock())

        with patch.object(self.store, "connect", wraps=self.store.connect) as checkout:
            self.assertEqual(
                (await self.service.credentials_for_grant(grant, authorize=AsyncMock()))["token"],
                "synthetic-token",
            )
        self.assertEqual(checkout.call_count, 1)

        self.store.execute(
            "UPDATE connections SET encrypted=NULL,generation=generation+1 WHERE instance_id=?",
            (GITLAB_FIRST,),
        )
        with self.assertRaises(PermissionError):
            await self.service.credentials_for_grant(grant, authorize=AsyncMock())

    async def test_slack_installation_returns_one_exact_team_and_authority(self):
        bot = {
            "access_token": "synthetic-slack-bot-token",
            "team": {"id": "T0SYNTHETIC"},
            "bot_user_id": "U0SYNTHETIC",
            "bot_id": "B0SYNTHETIC",
            "app_id": "A0SYNTHETIC",
            "scope": "chat:write",
        }
        credentials = {
            "access_token": "synthetic-slack-user-token",
            "team_id": "T0SYNTHETIC",
            "bot": bot,
            AUTHORITY: "synthetic-authority-slack",
        }
        encrypted = self.seed_connection(
            SLACK_ORG, "slack", "Slack Organization", credentials, label="Slack Organization",
        )
        bot_grants = [
            (instance_id, grant) for instance_id, grant in self.pairs()
            if instance_id == SLACK_ORG and grant.policy["product"]["access"] == "bot"
        ]
        self.assertEqual(len(bot_grants), 1)
        grant = bot_grants[0][1]
        epoch = authority(credentials, encrypted)
        self.assertEqual(epoch, "synthetic-authority-slack")
        installed = await self.service.slack_installation_for_grant(grant.id)
        self.assertEqual(set(installed), {"team_id", "authority"})
        self.assertEqual(installed["team_id"], "T0SYNTHETIC")
        self.assertEqual(
            installed["authority"],
            installation_authority(epoch, "T0SYNTHETIC", "U0SYNTHETIC"),
        )
        self.assertEqual(set(grant.policy), {"require_approval", "excluded_tools", "product"})
        for key in ("team_id", "instance_id", "name"):
            self.assertNotIn(key, grant.policy)
            self.assertNotIn(key, grant.policy["product"])

        user_only = {
            "access_token": "synthetic-slack-user-token",
            "team_id": "T0USERONLY",
            AUTHORITY: "synthetic-authority-slack-user-only",
        }
        self.seed_connection(SLACK_USER_ONLY, "slack", "Slack User Only", user_only)
        user_only_grants = [
            grant for instance_id, grant in self.pairs() if instance_id == SLACK_USER_ONLY
        ]
        self.assertEqual(
            [grant.policy["product"]["access"] for grant in user_only_grants], ["organization"],
        )
        with self.assertRaises(HTTPException) as rejected:
            await self.service.slack_installation_for_grant(user_only_grants[0])
        self.assertEqual(rejected.exception.status_code, 503)

        self.store.execute(
            "UPDATE connections SET encrypted=NULL,generation=generation+1 WHERE instance_id=?",
            (SLACK_ORG,),
        )
        with self.assertRaises(PermissionError):
            await self.service.slack_installation_for_grant(grant.id)
        self.store.execute("DELETE FROM connections WHERE instance_id=?", (SLACK_USER_ONLY,))
        with self.assertRaises(PermissionError):
            await self.service.slack_installation_for_grant(user_only_grants[0].id)

    async def test_oauth_state_binds_the_instance_generation(self):
        credentials = {
            "kind": "oauth",
            "access_token": "synthetic-linear-token",
            "workspace": "synthetic-workspace",
        }
        encrypted = self.seed_connection(
            LINEAR_ROUTE, "linear", "Linear Organization", credentials, label="Linear Organization",
        )
        app = FastAPI()
        app.include_router(routes(self.service))
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://taskonaut.example.test",
        ) as client:
            started = await client.post(f"/api/product/connections/{LINEAR_ROUTE}/oauth")
            self.assertEqual(started.status_code, 200, started.text)
            state = parse_qs(urlsplit(started.json()["url"]).query)["state"][0]
            rows = self.store.rows(
                "SELECT * FROM oauth_states WHERE state_hash=?", (state_digest(state),),
            )
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["provider"], "linear")
            self.assertEqual(rows[0]["instance_id"], LINEAR_ROUTE)
            self.assertEqual(rows[0]["expected_generation"], 1)
            self.assertEqual(rows[0]["session_id"], state_digest(SESSION_ID))

            # A callback whose stored generation is older than the connection
            # is rejected before any credential write.
            self.store.execute(
                "UPDATE connections SET generation=2 WHERE instance_id=?", (LINEAR_ROUTE,),
            )
            stale_state = "synthetic-stale-oauth-state"
            self.store.execute(
                "INSERT INTO oauth_states(state_hash,provider,session_id,expires,instance_id,"
                "expected_generation) VALUES(?,?,?,?,?,?)",
                (
                    state_digest(stale_state), "linear", state_digest(SESSION_ID),
                    time.time() + 600, LINEAR_ROUTE, 1,
                ),
            )
            callback = await client.get(
                "/oauth/linear/callback",
                params={"state": stale_state, "code": "synthetic-code"},
            )
            self.assertEqual(callback.status_code, 409, callback.text)
        self.assertEqual(
            self.store.rows(
                "SELECT encrypted FROM connections WHERE instance_id=?", (LINEAR_ROUTE,),
            )[0]["encrypted"],
            encrypted,
        )
        self.assertEqual(
            self.store.rows(
                "SELECT * FROM oauth_states WHERE state_hash=?", (state_digest(stale_state),),
            ),
            [],
        )

        # The provider exchange needs its real network; the same generation
        # compare-and-set is proven on its owning authority helper.
        with self.assertRaises(ConnectorError):
            save_if_unchanged(
                self.store, self.source_security, LINEAR_ROUTE,
                {"access_token": "synthetic-replacement-token"}, "Replaced", encrypted,
                expected_generation=1,
            )
        self.assertEqual(
            self.store.rows(
                "SELECT encrypted FROM connections WHERE instance_id=?", (LINEAR_ROUTE,),
            )[0]["encrypted"],
            encrypted,
        )

    async def test_noop_policy_patch_keeps_grant_and_appends_no_audit(self):
        self.seed_gitlab(
            GITLAB_SOLO, "GitLab Solo", "synthetic-gitlab-noop", marker="synthetic-noop-authority",
        )
        self.store.execute(
            "INSERT INTO connection_policies(instance_id,enabled,read_only,excluded_tools) "
            "VALUES(?,1,0,'[]')", (GITLAB_SOLO,),
        )
        self.store.execute(
            "INSERT INTO connection_audit(instance_id,action,actor,created_at) VALUES(?,?,?,?)",
            (GITLAB_SOLO, "Connected for the organization", "Organization admin", now()),
        )
        before = self.pairs(shared_session=False, surface="web")[0][1]
        audits_before = self.store.rows(
            "SELECT COUNT(*) AS n FROM connection_audit WHERE instance_id=?", (GITLAB_SOLO,),
        )[0]["n"]
        generation_before = self.store.rows(
            "SELECT generation FROM connections WHERE instance_id=?", (GITLAB_SOLO,),
        )[0]["generation"]

        async with self.client() as client:
            response = await client.patch(
                f"/api/product/connections/{GITLAB_SOLO}/policy",
                json={"enabled": True, "read_only": False, "excluded_tools": []},
            )
        self.assertEqual(response.status_code, 200, response.text)
        after = self.pairs(shared_session=False, surface="web")[0][1]
        self.assertEqual(asdict(after), asdict(before))
        self.assertEqual(
            self.store.rows(
                "SELECT COUNT(*) AS n FROM connection_audit WHERE instance_id=?", (GITLAB_SOLO,),
            )[0]["n"],
            audits_before,
        )
        self.assertEqual(
            self.store.rows(
                "SELECT generation FROM connections WHERE instance_id=?", (GITLAB_SOLO,),
            )[0]["generation"],
            generation_before,
        )

    async def test_stale_check_never_marks_a_replacement_instance_healthy(self):
        self.seed_gitlab(
            GITLAB_SOLO, "GitLab Solo", "synthetic-gitlab-check", marker="synthetic-check-authority",
        )
        self.store.execute(
            "INSERT INTO connection_policies(instance_id,enabled,read_only,excluded_tools,checked_at,check_status) "
            "VALUES(?,1,0,'[]',NULL,'needs_attention')", (GITLAB_SOLO,),
        )
        captured = self.store.rows(
            "SELECT generation FROM connections WHERE instance_id=?", (GITLAB_SOLO,),
        )[0]["generation"]

        async def replace_then_verify(provider, credentials):
            replacement = self.security.seal(json.dumps(
                self.gitlab_credentials("synthetic-replacement", "synthetic-replacement-authority"),
            ))
            with self.store.connect() as conn:
                conn.begin_write()
                conn.execute(
                    "UPDATE connections SET encrypted=?,generation=generation+1,updated_at=? "
                    "WHERE instance_id=?", (replacement, now(), GITLAB_SOLO),
                )
            return "Synthetic provider"

        with patch.object(self.service.connectors, "verify", new=replace_then_verify):
            async with self.client() as client:
                response = await client.post(f"/api/product/connections/{GITLAB_SOLO}/check")
        self.assertEqual(response.status_code, 409, response.text)
        policy = self.store.rows(
            "SELECT checked_at,check_status FROM connection_policies WHERE instance_id=?", (GITLAB_SOLO,),
        )[0]
        self.assertIsNone(policy["checked_at"])
        self.assertEqual(policy["check_status"], "needs_attention")
        self.assertEqual(
            self.store.rows(
                "SELECT generation FROM connections WHERE instance_id=?", (GITLAB_SOLO,),
            )[0]["generation"],
            captured + 1,
        )

    async def test_toolbox_publication_binds_queries_and_revokes_previous_grant(self):
        from app.toolbox_models import Relation
        from connection_instances import create_instance

        from taskonaut.agent_graph_contracts import AgentNode
        from taskonaut.connections import explicit_connector_selection

        source = {"kind": "postgres", "host": "db.example.com", "database": "reporting",
                  "username": "reports", "password": "synthetic-password"}
        query = {"schema_name": "public", "table": "orders", "name": "order_status",
                 "description": "Order status", "columns": ["status"],
                 "parameters": [{"name": "order_id", "column": "id", "type": "integer"}]}
        relation = Relation(schema_name="public", table="orders", columns=["id", "status"])
        body = {"source": source, "queries": [query], "generation": 1}
        with (patch("app.toolbox.relations", AsyncMock(return_value=[relation])),
              patch("app.toolbox_managed.relations", AsyncMock(return_value=[relation])),
              patch("app.toolbox_managed._run", AsyncMock(return_value=[{"status": "sent"}])) as execute):
            async with self.client() as client:
                instance = await create_instance(client, "toolbox", "Warehouse")
                key = instance["id"]
                path = f"/api/product/connections/{key}/toolbox"
                response = await client.post(path + "/discover", json={"source": source})
                self.assertEqual(response.json()["relations"], [relation.model_dump()])
                [sql] = response.json()["tools"]
                self.assertEqual((sql["name"], sql["read_only"]), ("execute_sql", False))
                command = {"source": source, "query": "execute_sql", "arguments": {"sql": "SELECT 1"}}
                self.assertEqual((await client.post(path + "/preview", json=command)).status_code, 422)
                forged = {**body, "tools": [{**sql, "read_only": True}]}
                self.assertEqual((await client.post(path + "/publish", json=forged)).status_code, 422)
                preview = {"source": source, "query": query, "arguments": {"order_id": 7}}
                response = await client.post(path + "/preview", json=preview)
                self.assertEqual(response.json(), {"rows": [{"status": "sent"}]})
                response = await client.post(path + "/publish", json=body)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual((await client.post(path + "/publish", json=body)).status_code, 409)
                editor = await client.get(path)
                self.assertNotIn("password", editor.text)
                self.assertNotIn(source["password"], (await client.get("/api/product/connections")).text)
                [(_, grant)] = self.pairs()
                self.assertTrue(grant.read_only)
                self.assertNotIn(source["password"], repr(grant))
                node = AgentNode.model_validate({
                    "id": "reader", "label": "Read", "selection": {"model": "test"}, "outcomes": ["done"],
                    "tools": [{"kind": "connector", "operation": "toolbox_mcp",
                               "grant_id": grant.id, "mcp_tools": ["order_status"]}],
                })
                call = {"method": "tools/call", "name": "order_status", "arguments": {"order_id": 7}}
                self.assertEqual(explicit_connector_selection(node, grant.id, "toolbox_mcp", call), {"order_status"})
                with self.assertRaises(PermissionError):
                    explicit_connector_selection(node, grant.id, "toolbox_mcp", {**call, "name": "unselected"})
                result = await self.service.execution.call(
                    lambda c: c.call("toolbox_mcp", call, instance_id=key),
                )
                self.assertEqual(result["structuredContent"]["rows"], [{"status": "sent"}])
                for invalid in ({"name": "unpublished"}, {"arguments": {"order_id": True}}):
                    with self.assertRaises(ConnectorError):
                        await self.service.execution.call(
                            lambda c, invalid=invalid: c.call("toolbox_mcp", {**call, **invalid}, instance_id=key),
                        )
                self.assertEqual(execute.await_count, 2)
                saved = editor.json()["source"]
                moved = {"source": {**saved, "host": "other.example.com"}}
                self.assertEqual((await client.post(path + "/discover", json=moved)).status_code, 502)
                body.update(source=saved, generation=2)
                query["columns"] = ["missing"]
                self.assertEqual((await client.post(path + "/publish", json=body)).status_code, 502)
                self.assertEqual(self.pairs()[0][1].id, grant.id)
                query["columns"] = ["id"]
                body["tools"] = [sql]
                self.assertEqual((await client.post(path + "/publish", json=body)).status_code, 200)
                replacement = self.pairs()[0][1]
                self.assertNotEqual(replacement.id, grant.id)
                self.assertFalse(replacement.read_only)
                self.assertEqual(await self.service.connectors.toolbox.tool_names(
                    await self.service.connectors.credentials(key)), ["execute_sql", "order_status"])
                with self.assertRaises(ConnectorError):
                    await self.service.execution.call(
                        lambda c: c.call("toolbox_mcp", {**call, "name": "execute_sql"}, instance_id=key),
                    )

    async def test_toolbox_admin_only_and_no_unverified_remote_tools(self):
        from app.toolbox_models import RemoteTool
        from connection_instances import create_instance

        source = {"kind": "remote", "base_url": "https://data.example.com", "toolset": "support",
                  "token": "synthetic-remote-credential"}
        tool = RemoteTool(name="orders", description="Orders", input_schema={"type": "object"})
        async with self.client() as client:
            instance = await create_instance(client, "toolbox", "Remote")
            path = f"/api/product/connections/{instance['id']}/toolbox"
            body = {"source": source, "tools": [tool.model_dump()], "generation": 1}

            def forbid(request, *, mutation=False, admin=False):
                if admin:
                    raise HTTPException(403)

            with patch.object(self.source_security, "require", forbid):
                self.assertEqual((await client.get(path)).status_code, 403)
                self.assertEqual((await client.get("/api/product/toolbox/profiles")).status_code, 403)
                self.assertEqual((await client.post(path + "/publish", json=body)).status_code, 403)
            with patch("app.toolbox_remote.catalog", AsyncMock(return_value=[tool])):
                forged = {**body, "tools": [{**tool.model_dump(), "input_schema": {"type": "string"}}]}
                self.assertEqual((await client.post(path + "/publish", json=forged)).status_code, 502)
                self.assertEqual((await client.post(path + "/publish", json=body)).status_code, 200)
            self.assertNotIn(source["token"], (await client.get(path)).text)
            (_, grant), = self.pairs()
            self.assertTrue(grant.read_only)
            self.assertEqual(await self.service.connectors.toolbox.tool_names(
                await self.service.connectors.credentials(instance["id"]),
            ), ["orders"])
            changed = tool.model_copy(update={"read_only": False})
            body["generation"] = 2
            with patch("app.toolbox_remote.catalog", AsyncMock(return_value=[changed])):
                self.assertEqual((await client.post(path + "/publish", json=body)).status_code, 502)
                self.assertEqual(self.pairs()[0][1].id, grant.id)
                body["tools"] = [changed.model_dump()]
                self.assertEqual((await client.post(path + "/publish", json=body)).status_code, 200)
            [row] = (await client.get("/api/product/connections")).json()
            self.assertFalse(row["read_only_enforced"])
            self.assertFalse(row["read_only"])
            self.assertEqual([item["name"] for item in row["tools"]], ["toolbox_execute_mcp"])
            self.assertNotEqual(self.pairs()[0][1].id, grant.id)
            policy_path = f"/api/product/connections/{instance['id']}/policy"
            policy = {"enabled": False, "read_only": True, "excluded_tools": []}
            self.assertEqual((await client.patch(policy_path, json=policy)).status_code, 422)
            policy["read_only"] = False
            self.assertEqual((await client.patch(policy_path, json=policy)).status_code, 200)
            self.assertFalse(self.pairs())

    async def test_managed_toolbox_binds_the_resource_to_its_saved_credential(self):
        from connection_instances import create_instance

        profiles = "/api/product/toolbox/profiles"
        options = {"host": "cache.example.com", "key": "orders:latest"}
        source = {"kind": "managed", "engine": "redis", "options": options, "credential": "synthetic-cache-key"}
        async with self.client() as client:
            with patch("app.toolbox.binary_path", return_value=None):
                self.assertEqual((await client.get(profiles)).json(), [])
            with patch("app.toolbox.binary_path", return_value="/usr/bin/toolbox"):
                catalog = (await client.get(profiles)).json()
            engines = {p["engine"] for p in catalog}
            self.assertTrue({"redis", "mysql", "postgres", "cloud_sql_mysql", "bigquery"} <= engines)
            self.assertEqual(len(engines), len(catalog))
            instance = await create_instance(client, "toolbox", "Cache")
            path = f"/api/product/connections/{instance['id']}/toolbox"
            for change in ({"engine": "unknown"}, {"options": {**options, "commands": "PING"}},
                           {"options": {**options, "database": "invalid"}}):
                response = await client.post(path + "/discover", json={"source": {**source, **change}})
                self.assertEqual(response.status_code, 422)
                self.assertNotIn(source["credential"], response.text)
            with patch("app.toolbox_managed._execute", AsyncMock(return_value=[{"value": "ok"}])) as execute:
                tools = (await client.post(path + "/discover", json={"source": source})).json()["tools"]
                self.assertEqual([t["name"] for t in tools], ["get_value"])
                publish = {"source": source, "tools": tools, "generation": 1}
                forged = {**publish, "tools": [{**tools[0], "name": "ping"}]}
                self.assertEqual((await client.post(path + "/publish", json=forged)).status_code, 502)
                self.assertEqual((await client.post(path + "/publish", json=publish)).status_code, 200)
                saved = await client.get(path)
                self.assertNotIn(source["credential"], saved.text)
                preview = {"source": saved.json()["source"], "query": "get_value", "arguments": {}}
                self.assertEqual((await client.post(path + "/preview", json=preview)).json()["rows"], [{"value": "ok"}])
                self.assertEqual(execute.await_args.args[1]["commands"], [["GET", options["key"]]])
                execute.reset_mock()
                for change in ({"query": "ping"}, {"arguments": {"key": "other"}},
                               {"source": {**preview["source"], "options": {**options, "key": "other"}}}):
                    self.assertEqual((await client.post(path + "/preview", json={**preview, **change})).status_code, 502)
                execute.assert_not_awaited()

    async def test_enrollment_health_and_audit_commit_with_the_credential(self):
        self.seed_connection(GITLAB_SOLO, "gitlab", "GitLab Solo")

        async def verified(provider, credentials):
            return "GitLab account"

        with patch.object(self.service.connectors, "verify", new=verified):
            async with self.client() as client:
                response = await client.put(
                    f"/api/product/connections/{GITLAB_SOLO}/credentials",
                    json={"base_url": GITLAB_BASE, "token": "synthetic-token", "account_scope": "full"},
                )
        self.assertEqual(response.status_code, 200, response.text)
        rows = self.store.rows(
            "SELECT action FROM connection_audit WHERE instance_id=?", (GITLAB_SOLO,),
        )
        self.assertEqual([row["action"] for row in rows], ["Connected for the organization"])
        policy = self.store.rows(
            "SELECT checked_at,check_status FROM connection_policies WHERE instance_id=?", (GITLAB_SOLO,),
        )[0]
        self.assertEqual(policy["check_status"], "healthy")
        self.assertIsNotNone(policy["checked_at"])
        self.assertEqual(
            self.store.rows(
                "SELECT generation FROM connections WHERE instance_id=?", (GITLAB_SOLO,),
            )[0]["generation"],
            2,
        )

    async def test_ironrag_settings_edit_keeps_the_saved_key(self):
        instance_id = "c1cccccc-cccc-4ccc-8ccc-cccccccccccc"
        other_id = "c2cccccc-cccc-4ccc-8ccc-cccccccccccc"
        credentials = {
            "base_url": "https://ironrag.example.test",
            "library_refs": ["space/one"],
            "api_key": "synthetic-ironrag-key",
            "kind": "personal",
            AUTHORITY: "synthetic-ironrag-authority",
        }
        self.seed_connection(instance_id, "ironrag", "IronRAG", credentials, label="IronRAG")
        other = self.seed_connection(other_id, "ironrag", "Other", credentials, label="Other")

        verified = AsyncMock(return_value="IronRAG libraries: space/two")
        with patch.object(self.service.connectors, "verify", new=verified):
            async with self.client() as client:
                rejected = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"base_url": "https://ironrag-new.example.test", "library_refs": ["space/two"]},
                )
                self.assertEqual(rejected.status_code, 422, rejected.text)
                verified.assert_not_awaited()
                rejected = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"base_url": "https://ironrag-new.example.test", "token": " synthetic-ironrag-key "},
                )
                self.assertEqual(rejected.status_code, 422, rejected.text)
                verified.assert_not_awaited()
                rejected = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"base_url": "https://ironrag-new.example.test", "token": "synthetic-ironrag-key"},
                )
                self.assertEqual(rejected.status_code, 422, rejected.text)
                verified.assert_not_awaited()
                response = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"library_refs": ["space/two"]},
                )
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(verified.await_args.args[1]["api_key"], "synthetic-ironrag-key")
                response = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"base_url": "https://ironrag-new.example.test", "token": "synthetic-new-key"},
                )
                self.assertEqual(response.status_code, 200, response.text)
                rows = (await client.get("/api/product/connections")).json()
        row = self.store.rows(
            "SELECT encrypted,generation FROM connections WHERE instance_id=?", (instance_id,),
        )[0]
        saved = json.loads(self.security.unseal(row["encrypted"]))
        self.assertEqual(saved["api_key"], "synthetic-new-key")
        self.assertEqual(saved["base_url"], "https://ironrag-new.example.test")
        self.assertEqual(saved["library_refs"], ["space/two"])
        self.assertEqual(row["generation"], 3)
        self.assertEqual(next(row for row in rows if row["id"] == instance_id)["settings"]["library_refs"], ["space/two"])
        self.assertEqual(self.store.rows("SELECT encrypted FROM connections WHERE instance_id=?", (other_id,))[0]["encrypted"], other)
        self.assertEqual(
            [item["action"] for item in self.store.rows(
                "SELECT action FROM connection_audit WHERE instance_id=?", (instance_id,),
            )],
            ["Updated organization connection settings", "Updated organization connection settings"],
        )

        async with self.client() as client:
            rejected = await client.put(
                f"/api/product/connections/{instance_id}/settings",
                json={"host": "not-an-ironrag-field.example.test"},
            )
        self.assertEqual(rejected.status_code, 422, rejected.text)

    async def test_changed_destinations_never_reuse_credentials(self):
        from app.infrastructure_connections import CONNECTIONS
        from native.tests.test_scoped_connection_enrollment import api_body, kubernetes_body, ssh_body

        token = "synthetic-token"
        cases = [
            ("gitlab", {"base_url": GITLAB_BASE, "token": token, "account_scope": "full"}, {"base_url": "https://git.example.test/other"}),
            ("sonarqube", {"base_url": GITLAB_BASE, "token": token, "account_scope": "full"}, {"base_url": "https://other.example.test"}),
            ("youtrack", {"base_url": GITLAB_BASE, "token": token, "account_scope": "full"}, {"base_url": "https://other.example.test"}),
            ("youtrack", {"base_url": GITLAB_BASE, "token": token, "project_ids": ["0-1"]}, {"base_url": "https://other.example.test"}),
            ("piping", {"base_url": "https://piping.example.test/api/v1/mcp", "token": token}, {"base_url": "https://other.example.test/api/v1/mcp"}),
            ("piping", {"base_url": "https://piping.example.test/api/v1/mcp", "token": token, "verification_device_id": "device-a"}, {"verification_device_id": "device-b"}),
            ("planfix", {"base_url": "https://acme.planfix.com/rest", "token": token, "project_numbers": [7], "kind": "personal"}, {"base_url": "https://other.planfix.com/rest"}),
            ("ssh", CONNECTIONS["ssh"](ssh_body()).as_credentials(), {"username": "other"}),
            ("ssh", CONNECTIONS["ssh"](ssh_body()).as_credentials(), {"known_hosts": ssh_body("other.example")["hosts"][0]["known_hosts"]}),
            ("kubernetes", CONNECTIONS["kubernetes"](kubernetes_body()).as_credentials(), {"api_server": "https://other.example.test"}),
            ("kubernetes", CONNECTIONS["kubernetes"](kubernetes_body()).as_credentials(), {"ca_pem": "-----BEGIN CERTIFICATE-----\nsynthetic\n-----END CERTIFICATE-----"}),
            ("api", CONNECTIONS["api"](api_body()).as_credentials(), {"path_prefix": "/v2/status"}),
        ]
        for index, (provider, credentials, change) in enumerate(cases):
            with self.subTest(provider=provider, change=change):
                instance_id = str(uuid5(NAMESPACE_URL, f"synthetic-destination-{index}"))
                self.seed_connection(instance_id, provider, f"{provider}-{index}", credentials, label=provider)
                verify = AsyncMock(return_value="verified")
                with patch.object(self.service.connectors, "verify", new=verify):
                    async with self.client() as client:
                        response = await client.put(f"/api/product/connections/{instance_id}/settings", json=change)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn("new credential", response.text)
                verify.assert_not_awaited()

    async def test_planfix_settings_keep_or_replace_the_token_by_destination(self):
        instance_id = str(uuid5(NAMESPACE_URL, "synthetic-planfix-settings"))
        original = {
            "base_url": "https://acme.planfix.com/rest", "token": "synthetic-planfix-token",
            "project_numbers": [7], "kind": "personal",
        }
        self.seed_connection(instance_id, "planfix", "Planfix", original, label="Planfix")
        verify = AsyncMock(return_value="Planfix: 7")
        with patch.object(self.service.connectors, "verify", new=verify):
            async with self.client() as client:
                unchanged = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"project_numbers": [8]},
                )
                self.assertEqual(unchanged.status_code, 200, unchanged.text)
                self.assertEqual(verify.await_args.args[1]["token"], "synthetic-planfix-token")
                verify.reset_mock()
                changed = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"base_url": "https://other.planfix.com/rest"},
                )
                self.assertEqual(changed.status_code, 422, changed.text)
                self.assertIn("new credential", changed.text)
                verify.assert_not_awaited()
                replaced = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"base_url": "https://other.planfix.com/rest",
                          "token": "synthetic-new-planfix", "project_numbers": [7]},
                )
                self.assertEqual(replaced.status_code, 200, replaced.text)
                self.assertEqual(verify.await_args.args[1]["token"], "synthetic-new-planfix")
        row = self.store.rows("SELECT encrypted FROM connections WHERE instance_id=?", (instance_id,))[0]
        saved = json.loads(self.security.unseal(row["encrypted"]))
        self.assertEqual(saved["base_url"], "https://other.planfix.com/rest")
        self.assertEqual(saved["token"], "synthetic-new-planfix")
        self.assertEqual(saved["project_numbers"], [7])
        self.assertTrue(self.service.connectors.policy(instance_id)["read_only"])

    async def test_planfix_policy_is_forced_and_presented_read_only(self):
        instance_id = str(uuid5(NAMESPACE_URL, "synthetic-planfix-policy"))
        credentials = {
            "base_url": "https://acme.planfix.com/rest", "token": "synthetic-planfix-token",
            "project_numbers": [7], "kind": "personal",
        }
        self.seed_connection(instance_id, "planfix", "Planfix", credentials, label="Planfix")
        policy = self.service.connectors.policy(instance_id)
        self.assertTrue(policy["read_only"])
        self.assertTrue(policy["read_only_enforced"])
        async with self.client() as client:
            refused = await client.patch(
                f"/api/product/connections/{instance_id}/policy",
                json={"enabled": True, "read_only": False, "excluded_tools": []},
            )
            self.assertEqual(refused.status_code, 422, refused.text)
            self.assertIn("only supports read access", refused.text)
            allowed = await client.patch(
                f"/api/product/connections/{instance_id}/policy",
                json={"enabled": True, "read_only": True, "excluded_tools": []},
            )
            self.assertEqual(allowed.status_code, 200, allowed.text)
            self.assertTrue(allowed.json()["read_only"])
            self.assertTrue(allowed.json()["read_only_enforced"])
            rows = (await client.get("/api/product/connections")).json()
        row = next(item for item in rows if item["id"] == instance_id)
        self.assertTrue(row["read_only"])
        self.assertTrue(row["read_only_enforced"])
        # A draft Planfix instance still presents the shared read-only policy.
        draft_id = str(uuid5(NAMESPACE_URL, "synthetic-planfix-draft"))
        self.seed_connection(draft_id, "planfix", "Planfix draft", None)
        draft = self.service.connectors.policy(draft_id)
        self.assertTrue(draft["read_only"])
        self.assertTrue(draft["read_only_enforced"])

    async def test_scoped_settings_preserve_write_fields_and_reject_multiple_targets(self):
        from app.infrastructure_connections import CONNECTIONS
        from native.tests.test_scoped_connection_enrollment import api_body, ssh_body

        one = CONNECTIONS["ssh"](ssh_body()).as_credentials()
        instance_id = str(uuid5(NAMESPACE_URL, "synthetic-ssh-write"))
        self.seed_connection(instance_id, "ssh", "ssh-write", one, label="SSH")
        verify = AsyncMock(return_value="verified")
        with patch.object(self.service.connectors, "verify", new=verify):
            async with self.client() as client:
                rejected = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"host": "other.example", "token": one["hosts"][0]["private_key"].strip()},
                )
                self.assertEqual(rejected.status_code, 422, rejected.text)
                self.assertIn("new credential", rejected.text)
                verify.assert_not_awaited()
                response = await client.put(f"/api/product/connections/{instance_id}/settings", json={})
        self.assertEqual(response.status_code, 200, response.text)
        row = self.store.rows("SELECT encrypted FROM connections WHERE instance_id=?", (instance_id,))[0]
        saved = json.loads(self.security.unseal(row["encrypted"]))
        self.assertEqual(saved["hosts"][0]["write_units"], one["hosts"][0]["write_units"])
        self.assertEqual(saved["hosts"][0]["write_paths"], one["hosts"][0]["write_paths"])
        self.assertEqual(verify.await_args.args[1]["hosts"][0]["write_paths"], one["hosts"][0]["write_paths"])

        ssh = ssh_body()
        ssh["hosts"].extend(ssh_body("host-b.example")["hosts"])
        api = api_body()
        api["paths"].append("/v1/other")
        for provider, raw in (("ssh", ssh), ("api", api)):
            with self.subTest(provider=provider):
                instance_id = str(uuid5(NAMESPACE_URL, f"synthetic-multi-{provider}"))
                original = self.seed_connection(instance_id, provider, f"multi-{provider}", CONNECTIONS[provider](raw).as_credentials())
                verify = AsyncMock(return_value="verified")
                with patch.object(self.service.connectors, "verify", new=verify):
                    async with self.client() as client:
                        response = await client.put(f"/api/product/connections/{instance_id}/settings", json={})
                self.assertEqual(response.status_code, 422, response.text)
                self.assertIn("reconnect", response.text)
                verify.assert_not_awaited()
                row = self.store.rows("SELECT encrypted,generation FROM connections WHERE instance_id=?", (instance_id,))[0]
                self.assertEqual(row["encrypted"], original)
                self.assertEqual(row["generation"], 1)

    async def test_kubernetes_additive_namespaces_preserve_exact_prior_scope_and_add_grant(self):
        from app.connection_authority import ADDITIVE_NAMESPACE_AUDIT_ACTION
        from app.infrastructure_connections import CONNECTIONS, target_fingerprint
        from native.tests.test_scoped_connection_enrollment import kubernetes_body

        instance_id = str(uuid5(NAMESPACE_URL, "synthetic-kubernetes-add"))
        self.seed_connection(instance_id, "kubernetes", "Kubernetes", None)
        verify = AsyncMock(return_value="Kubernetes")
        with patch.object(self.service.connectors, "verify", new=verify):
            async with self.client() as client:
                enrolled = await client.put(
                    f"/api/product/connections/{instance_id}/credentials", json=kubernetes_body(),
                )
                self.assertEqual(enrolled.status_code, 200, enrolled.text)
                before_row = self.stored_connection(instance_id)
                before_grant = self.kubernetes_grants(instance_id)["team-a"]

                added = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"namespaces": ["team-a", "team-b"]},
                )
                self.assertEqual(added.status_code, 200, added.text)
                listed = next(
                    row for row in (await client.get("/api/product/connections")).json()
                    if row["id"] == instance_id
                )
        row = self.stored_connection(instance_id)
        self.assertEqual(row["generation"], before_row["generation"] + 1)
        self.assertNotEqual(row["encrypted"], before_row["encrypted"])
        before_credentials = json.loads(self.security.unseal(before_row["encrypted"]))
        saved = json.loads(self.security.unseal(row["encrypted"]))
        self.assertEqual(saved["namespaces"], ["team-a", "team-b"])
        self.assertEqual(saved[AUTHORITY], before_credentials[AUTHORITY])
        self.assertEqual(
            authority(saved, row["encrypted"]),
            authority(before_credentials, before_row["encrypted"]),
        )
        self.assertEqual(
            self.audit_actions(instance_id),
            ["Connected for the organization", ADDITIVE_NAMESPACE_AUDIT_ACTION],
        )
        self.assertTrue(self.service.connectors.policy(instance_id)["read_only"])
        self.assertEqual(listed["settings"]["namespaces"], ["team-a", "team-b"])
        self.assertNotIn("namespace", listed["settings"])
        self.assertTrue(listed["read_only"])

        after_grants = self.kubernetes_grants(instance_id)
        self.assertEqual(set(after_grants), {"team-a", "team-b"})
        self.assertEqual(after_grants["team-a"], before_grant)
        self.assertEqual(after_grants["team-a"].id, before_grant.id)
        self.assertEqual(after_grants["team-a"].revision, before_grant.revision)
        self.assertEqual(
            await self.service.resolve_grants(
                "actor", [before_grant.id], shared_session=True, surface="automation",
            ),
            [before_grant],
        )
        connection = CONNECTIONS["kubernetes"](saved)
        reference = {
            "provider": "kubernetes", "personal_owner": None, "repository_id": None,
            "access": "organization", "policy_audit": 1,
            "epoch": authority(saved, row["encrypted"]), "read_only": True,
            "excluded_tools": [], "kubernetes_namespace": "team-a",
            "target_sha256": target_fingerprint(connection, "team-a"),
        }
        expected_id, _ = self.canonical_identity(reference)
        self.assertEqual(after_grants["team-a"].id, expected_id)
        expected_new_id, _ = self.canonical_identity({
            **reference, "kubernetes_namespace": "team-b",
            "target_sha256": target_fingerprint(connection, "team-b"),
        })
        self.assertEqual(after_grants["team-b"].id, expected_new_id)
        self.assertNotEqual(after_grants["team-b"].id, before_grant.id)
        self.assertEqual(after_grants["team-a"].policy["product"]["kubernetes_namespace"], "team-a")
        self.assertEqual(after_grants["team-b"].policy["product"]["kubernetes_namespace"], "team-b")

        async def allow():
            return None
        old_scope = await self.service.credentials_for_grant(after_grants["team-a"], authorize=allow)
        new_scope = await self.service.credentials_for_grant(after_grants["team-b"], authorize=allow)
        self.assertEqual(old_scope["namespaces"], ["team-a"])
        self.assertEqual(new_scope["namespaces"], ["team-b"])

    async def test_kubernetes_namespace_removal_and_readd_do_not_restore_old_grants(self):
        from app.connection_authority import ADDITIVE_NAMESPACE_AUDIT_ACTION
        from native.tests.test_scoped_connection_enrollment import kubernetes_body

        instance_id = str(uuid5(NAMESPACE_URL, "synthetic-kubernetes-remove"))
        self.seed_connection(instance_id, "kubernetes", "Kubernetes", None)
        verify = AsyncMock(return_value="Kubernetes")
        with patch.object(self.service.connectors, "verify", new=verify):
            async with self.client() as client:
                enrolled = await client.put(
                    f"/api/product/connections/{instance_id}/credentials", json=kubernetes_body(),
                )
                self.assertEqual(enrolled.status_code, 200, enrolled.text)
                initial = self.kubernetes_grants(instance_id)["team-a"]

                added = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"namespaces": ["team-a", "team-b"]},
                )
                self.assertEqual(added.status_code, 200, added.text)
                added_grants = self.kubernetes_grants(instance_id)
                self.assertEqual(added_grants["team-a"], initial)
                removed_target = added_grants["team-b"]

                removed = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"namespaces": ["team-a"]},
                )
                self.assertEqual(removed.status_code, 200, removed.text)
                after_removal = self.kubernetes_grants(instance_id)
                self.assertEqual(set(after_removal), {"team-a"})
                self.assertNotEqual(after_removal["team-a"].id, initial.id)
                for stale in (initial.id, removed_target.id):
                    with self.assertRaises(HTTPException) as refused:
                        await self.service.resolve_grants(
                            "actor", [stale], shared_session=True, surface="automation",
                        )
                    self.assertEqual(refused.exception.status_code, 403)

                readded = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"namespaces": ["team-a", "team-b"]},
                )
                self.assertEqual(readded.status_code, 200, readded.text)
                after_readd = self.kubernetes_grants(instance_id)
                self.assertEqual(set(after_readd), {"team-a", "team-b"})
                self.assertEqual(after_readd["team-a"], after_removal["team-a"])
                self.assertNotEqual(after_readd["team-b"].id, removed_target.id)
                for stale in (initial.id, removed_target.id):
                    with self.assertRaises(HTTPException) as refused:
                        await self.service.resolve_grants(
                            "actor", [stale], shared_session=True, surface="automation",
                        )
                    self.assertEqual(refused.exception.status_code, 403)
        self.assertEqual(
            self.audit_actions(instance_id),
            [
                "Connected for the organization",
                ADDITIVE_NAMESPACE_AUDIT_ACTION,
                "Updated organization connection settings",
                ADDITIVE_NAMESPACE_AUDIT_ACTION,
            ],
        )
        self.assertEqual(self.stored_connection(instance_id)["generation"], 5)

    async def test_kubernetes_namespace_settings_refuse_nonadmin_without_rotation(self):
        from native.tests.test_scoped_connection_enrollment import kubernetes_body

        instance_id = str(uuid5(NAMESPACE_URL, "synthetic-kubernetes-nonadmin"))
        self.seed_connection(instance_id, "kubernetes", "Kubernetes", None)
        with patch.object(self.service.connectors, "verify", new=AsyncMock(return_value="Kubernetes")):
            async with self.client() as client:
                enrolled = await client.put(
                    f"/api/product/connections/{instance_id}/credentials", json=kubernetes_body(),
                )
                self.assertEqual(enrolled.status_code, 200, enrolled.text)

        before_row = self.stored_connection(instance_id)
        before_grant = self.kubernetes_grants(instance_id)["team-a"]
        original_require = self.source_security.require

        def deny(_request, *, mutation=False, admin=False):
            raise HTTPException(403, "An organization administrator must perform this action.")

        self.source_security.require = deny
        verify = AsyncMock(return_value="Kubernetes")
        try:
            with patch.object(self.service.connectors, "verify", new=verify):
                async with self.client() as client:
                    response = await client.put(
                        f"/api/product/connections/{instance_id}/settings",
                        json={"namespaces": ["team-a", "team-b"]},
                    )
        finally:
            self.source_security.require = original_require
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(self.stored_connection(instance_id), before_row)
        self.assertEqual(self.audit_actions(instance_id), ["Connected for the organization"])
        self.assertEqual(self.kubernetes_grants(instance_id)["team-a"], before_grant)
        verify.assert_not_awaited()

    async def test_kubernetes_kind_and_supplied_token_changes_rotate_grants(self):
        from native.tests.test_scoped_connection_enrollment import kubernetes_body

        instance_id = str(uuid5(NAMESPACE_URL, "synthetic-kubernetes-rotate"))
        self.seed_connection(instance_id, "kubernetes", "Kubernetes", None)
        body = kubernetes_body()
        verify = AsyncMock(return_value="Kubernetes")
        with patch.object(self.service.connectors, "verify", new=verify):
            async with self.client() as client:
                enrolled = await client.put(
                    f"/api/product/connections/{instance_id}/credentials", json=body,
                )
                self.assertEqual(enrolled.status_code, 200, enrolled.text)
                initial = self.kubernetes_grants(instance_id)["team-a"]

                changed_kinds = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"kinds": ["deployment", "pod"]},
                )
                self.assertEqual(changed_kinds.status_code, 200, changed_kinds.text)
                after_kinds = self.kubernetes_grants(instance_id)["team-a"]
                self.assertNotEqual(after_kinds.id, initial.id)
                with self.assertRaises(HTTPException) as refused:
                    await self.service.resolve_grants(
                        "actor", [initial.id], shared_session=True, surface="automation",
                    )
                self.assertEqual(refused.exception.status_code, 403)

                supplied_token = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"namespaces": ["team-a", "team-b"], "token": body["token"]},
                )
                self.assertEqual(supplied_token.status_code, 200, supplied_token.text)
        self.assertEqual(
            self.audit_actions(instance_id),
            [
                "Connected for the organization",
                "Updated organization connection settings",
                "Updated organization connection settings",
            ],
        )
        after_token = self.kubernetes_grants(instance_id)
        self.assertEqual(set(after_token), {"team-a", "team-b"})
        self.assertNotEqual(after_token["team-a"].id, after_kinds.id)
        self.assertNotEqual(after_token["team-a"].id, initial.id)

    async def test_kubernetes_namespace_addition_rotates_when_policy_is_not_read_only(self):
        from native.tests.test_scoped_connection_enrollment import kubernetes_body

        instance_id = str(uuid5(NAMESPACE_URL, "synthetic-kubernetes-policy-write"))
        self.seed_connection(instance_id, "kubernetes", "Kubernetes", None)
        verify = AsyncMock(return_value="Kubernetes")
        with patch.object(self.service.connectors, "verify", new=verify):
            async with self.client() as client:
                enrolled = await client.put(
                    f"/api/product/connections/{instance_id}/credentials", json=kubernetes_body(),
                )
                self.assertEqual(enrolled.status_code, 200, enrolled.text)
                policy_change = await client.patch(
                    f"/api/product/connections/{instance_id}/policy",
                    json={"enabled": True, "read_only": False, "excluded_tools": []},
                )
                self.assertEqual(policy_change.status_code, 200, policy_change.text)
                before_grant = self.kubernetes_grants(instance_id)["team-a"]

                added = await client.put(
                    f"/api/product/connections/{instance_id}/settings",
                    json={"namespaces": ["team-a", "team-b"]},
                )
                self.assertEqual(added.status_code, 200, added.text)
        self.assertFalse(self.service.connectors.policy(instance_id)["read_only"])
        after_grant = self.kubernetes_grants(instance_id)["team-a"]
        self.assertNotEqual(after_grant.id, before_grant.id)
        with self.assertRaises(HTTPException) as refused:
            await self.service.resolve_grants(
                "actor", [before_grant.id], shared_session=True, surface="automation",
            )
        self.assertEqual(refused.exception.status_code, 403)
        self.assertEqual(
            self.audit_actions(instance_id),
            [
                "Connected for the organization",
                "Updated organization connection policy",
                "Updated organization connection settings",
            ],
        )

    async def test_account_settings_bodies_accept_new_credentials(self):
        for provider in ("gitlab", "sonarqube"):
            instance_id = str(uuid5(NAMESPACE_URL, f"synthetic-account-{provider}"))
            self.seed_connection(instance_id, provider, provider, {
                "base_url": GITLAB_BASE, "token": "synthetic-old", "account_scope": "full",
            })
            body = {"base_url": "https://other.example.test", "token": "synthetic-new"}
            if provider == "sonarqube":
                body["write"] = False
            verify = AsyncMock(return_value="verified")
            with patch.object(self.service.connectors, "verify", new=verify):
                async with self.client() as client:
                    response = await client.put(f"/api/product/connections/{instance_id}/settings", json=body)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(verify.await_args.args[1]["token"], "synthetic-new")

    async def test_check_does_not_contact_a_replacement_after_worker_handoff(self):
        self.seed_gitlab(
            GITLAB_SOLO, "GitLab Solo", "synthetic-gitlab-handoff", marker="synthetic-handoff-authority",
        )
        self.store.execute(
            "INSERT INTO connection_policies(instance_id,enabled,read_only,excluded_tools,checked_at,check_status) "
            "VALUES(?,1,0,'[]',NULL,'needs_attention')", (GITLAB_SOLO,),
        )
        original_call = self.service.execution.call

        async def handoff(operation, **kwargs):
            replacement = self.security.seal(json.dumps(
                self.gitlab_credentials("synthetic-replacement", "synthetic-replacement-authority"),
            ))
            with self.store.connect() as conn:
                conn.begin_write()
                conn.execute(
                    "UPDATE connections SET encrypted=?,generation=generation+1,updated_at=? "
                    "WHERE instance_id=?", (replacement, now(), GITLAB_SOLO),
                )
            return await original_call(operation, **kwargs)

        provider_request = AsyncMock()
        with patch.object(self.service.execution, "call", new=handoff), \
                patch.object(self.service.connectors.gitlab, "request", new=provider_request):
            async with self.client() as client:
                response = await client.post(f"/api/product/connections/{GITLAB_SOLO}/check")
        self.assertEqual(response.status_code, 409, response.text)
        provider_request.assert_not_awaited()
        policy = self.store.rows(
            "SELECT checked_at,check_status FROM connection_policies WHERE instance_id=?", (GITLAB_SOLO,),
        )[0]
        self.assertIsNone(policy["checked_at"])
        self.assertEqual(policy["check_status"], "needs_attention")

    async def test_check_refreshes_a_rotating_slack_token_under_its_own_fence(self):
        credentials = {
            "kind": "oauth", "access_token": "stale-user", "expires_at": 1,
            "refresh_token": "stale-refresh", "team_id": "T0SYNTHETIC", "id": "U0SYNTHETIC",
            "bot": {"access_token": "stale-bot", "expires_at": 1, "refresh_token": "bot-refresh",
                    "app_id": "A0SYNTHETIC", "bot_user_id": "U0SYNTHETIC",
                    "team": {"id": "T0SYNTHETIC"}, "scope": "chat:write"},
            AUTHORITY: "synthetic-slack-authority",
        }
        self.seed_connection(
            SLACK_ORG, "slack", "Slack Organization", credentials, label="Slack Organization",
        )
        self.store.execute(
            "INSERT INTO connection_policies(instance_id,enabled,read_only,excluded_tools,checked_at,check_status) "
            "VALUES(?,1,0,'[]',NULL,'needs_attention')", (SLACK_ORG,),
        )
        seen = []

        async def request(method, url, **kwargs):
            seen.append(url)
            if url.endswith("/oauth.v2.access"):
                self.assertEqual(kwargs["data"]["refresh_token"], "stale-refresh")
                return {"ok": True, "access_token": "fresh-user", "refresh_token": "fresh-refresh",
                        "expires_in": 3600, "token_type": "user"}
            return {"ok": True, "team_id": "T0SYNTHETIC", "user_id": "U0SYNTHETIC",
                    "bot_id": "B0SYNTHETIC", "team": "Synthetic Team"}

        with patch.object(self.service.connectors, "request", new=request):
            async with self.client() as client:
                response = await client.post(f"/api/product/connections/{SLACK_ORG}/check")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(seen[0], "https://slack.com/api/oauth.v2.access")
        stored = json.loads(self.security.unseal(self.store.rows(
            "SELECT encrypted FROM connections WHERE instance_id=?", (SLACK_ORG,),
        )[0]["encrypted"]))
        self.assertEqual(stored["access_token"], "fresh-user")
        self.assertEqual(stored["bot"]["access_token"], "stale-bot")
        self.assertEqual(
            self.store.rows(
                "SELECT check_status FROM connection_policies WHERE instance_id=?", (SLACK_ORG,),
            )[0]["check_status"],
            "healthy",
        )

    async def test_fenced_slack_refresh_keeps_the_generation_and_epoch_checks(self):
        from app.slack_token_refresh import refresh_slack_token

        credentials = {
            "kind": "oauth", "access_token": "stale-user", "expires_at": 1,
            "refresh_token": "stale-refresh", "team_id": "T0SYNTHETIC",
            "bot": {"access_token": "stale-bot", "expires_at": 1, "refresh_token": "bot-refresh",
                    "app_id": "A0SYNTHETIC", "bot_user_id": "U0SYNTHETIC", "team": {"id": "T0SYNTHETIC"}},
            AUTHORITY: "synthetic-slack-authority",
        }
        self.seed_connection(SLACK_ORG, "slack", "Slack Organization", credentials)
        captured = self.store.rows("SELECT * FROM connections WHERE instance_id=?", (SLACK_ORG,))[0]
        request = AsyncMock()
        with patch.object(self.service.connectors, "request", new=request):
            replacement = self.security.seal(json.dumps({**credentials, AUTHORITY: "synthetic-replacement"}))
            self.store.execute(
                "UPDATE connections SET encrypted=? WHERE instance_id=?", (replacement, SLACK_ORG),
            )
            with self.assertRaises(ConnectorError) as error:
                refresh_slack_token(self.service.connectors, SLACK_ORG, captured, bot=True)
            self.assertEqual(error.exception.code, "access_changed")
            self.store.execute(
                "UPDATE connections SET encrypted=?,generation=generation+1 WHERE instance_id=?",
                (captured["encrypted"], SLACK_ORG),
            )
            with self.assertRaises(ConnectorError):
                refresh_slack_token(self.service.connectors, SLACK_ORG, captured, bot=True)
        request.assert_not_awaited()

    async def test_oauth_success_after_revocation_sends_no_verify_request(self):
        self.seed_connection(LINEAR_ROUTE, "linear", "Linear", {"api_key": "synthetic-linear-key"})

        async def revoke_during_exchange(provider, *, code=None, refresh_token=None):
            with self.store.connect() as conn:
                conn.begin_write()
                conn.execute(
                    "UPDATE connections SET encrypted=NULL,generation=generation+1,updated_at=? "
                    "WHERE instance_id=?", (now(), LINEAR_ROUTE),
                )
            return {"access_token": "synthetic-token", "kind": "oauth"}

        verify = AsyncMock(return_value="Linear")
        with patch.object(self.service.connectors, "exchange", new=revoke_during_exchange), \
                patch.object(self.service.connectors, "verify", new=verify):
            async with self.client() as client:
                started = await client.post(f"/api/product/connections/{LINEAR_ROUTE}/oauth")
                self.assertEqual(started.status_code, 200, started.text)
                state = parse_qs(urlsplit(started.json()["url"]).query)["state"][0]
                response = await client.get(
                    "/oauth/linear/callback", params={"state": state, "code": "synthetic-code"},
                )
        self.assertEqual(response.status_code, 409, response.text)
        verify.assert_not_awaited()
        self.assertIsNone(self.store.rows(
            "SELECT encrypted FROM connections WHERE instance_id=?", (LINEAR_ROUTE,),
        )[0]["encrypted"])
        self.assertEqual(self.store.rows(
            "SELECT * FROM connection_policies WHERE instance_id=? AND check_status='healthy'", (LINEAR_ROUTE,),
        ), [])

    async def test_github_check_never_uses_a_replacement_or_records_its_health(self):
        self.seed_connection(
            "bdbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "github", "GitHub",
            {"kind": "github_app", "installation_id": 7, "repository_ids": [12]},
        )
        instance_id = "bdbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        self.store.execute(
            "INSERT INTO connection_policies(instance_id,enabled,read_only,excluded_tools,checked_at,check_status) "
            "VALUES(?,1,0,'[]',NULL,'needs_attention')", (instance_id,),
        )
        original_call = self.service.execution.call

        async def handoff(operation, **kwargs):
            replacement = self.security.seal(json.dumps(
                {"kind": "github_app", "installation_id": 8, "repository_ids": [12]},
            ))
            with self.store.connect() as conn:
                conn.begin_write()
                conn.execute(
                    "UPDATE connections SET encrypted=?,generation=generation+1,updated_at=? "
                    "WHERE instance_id=?", (replacement, now(), instance_id),
                )
            return await original_call(operation, **kwargs)

        provider_request = AsyncMock()
        with patch.object(self.service.execution, "call", new=handoff), \
                patch.object(self.service.connectors.github, "request", new=provider_request):
            async with self.client() as client:
                response = await client.post(f"/api/product/connections/{instance_id}/check")
        self.assertEqual(response.status_code, 409, response.text)
        provider_request.assert_not_awaited()
        policy = self.store.rows(
            "SELECT checked_at,check_status FROM connection_policies WHERE instance_id=?", (instance_id,),
        )[0]
        self.assertIsNone(policy["checked_at"])
        self.assertEqual(policy["check_status"], "needs_attention")

    async def test_connection_snapshot_reuses_rows_within_snapshot(self):
        from sqlalchemy import create_engine, event, text

        self.seed_gitlab(GITLAB_FIRST, "GitLab First", "synthetic-token", marker="synthetic-authority-first")
        self.seed_gitlab(GITLAB_SECOND, "GitLab Second", "synthetic-token", marker="synthetic-authority-second")

        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        with engine.connect() as connection:
            connection.execute(text(
                "CREATE TABLE connections (instance_id TEXT PRIMARY KEY, provider TEXT, name TEXT, "
                "encrypted TEXT, label TEXT, generation INTEGER, updated_at TEXT)"
            ))
            for row in self.store.rows("SELECT * FROM connections"):
                columns = ("instance_id", "provider", "name", "encrypted", "label", "generation", "updated_at")
                connection.execute(text(
                    "INSERT INTO connections VALUES (" + ",".join(":" + name for name in columns) + ")"
                ), {name: row[name] for name in columns})
            calls = []
            def count_sql(_conn, _cursor, statement, parameters, _context, _many):
                calls.append((statement, repr(parameters)))
            event.listen(engine, "before_cursor_execute", count_sql)
            from taskonaut.product_connection_store import GITHUB_CONNECTION, ConnectionSnapshot
            snap = ConnectionSnapshot(connection, None, reuse_connection_rows=True)
            query = "SELECT * FROM connections WHERE instance_id=?"
            for _ in range(3):
                row, = snap.rows(query, (GITLAB_FIRST,))
                self.assertEqual(row["provider"], "gitlab")
                row["provider"] = "changed"
            self.assertEqual(snap.rows(query, (GITLAB_SECOND,))[0]["instance_id"], GITLAB_SECOND)
            self.assertEqual(snap.rows(GITHUB_CONNECTION, (GITLAB_FIRST,)), [])
            self.assertEqual(snap.rows(query, (GITLAB_SOLO,)), [])
            ids = {row["instance_id"] for row in snap.rows("SELECT * FROM connections")}
            self.assertTrue({GITLAB_FIRST, GITLAB_SECOND} <= ids)
            self.assertEqual(len(calls), 1, calls)
            # A fresh snapshot re-reads: the cache dies with the snapshot, so a
            # revocation is observed on the very next grant check and nothing
            # is persisted across grant checks.
            snap2 = ConnectionSnapshot(connection, None, reuse_connection_rows=True)
            snap2.rows("SELECT * FROM connections WHERE instance_id=?", (GITLAB_FIRST,))
            self.assertEqual(len(calls), 2, calls)

    async def test_resolve_grants_reuses_rows_and_observes_next_call_revocation(self):
        from types import SimpleNamespace

        from fastapi import HTTPException
        from sqlalchemy import create_engine, event, text

        for instance_id in (GITLAB_FIRST, GITLAB_SECOND, GITLAB_SOLO):
            self.seed_gitlab(instance_id, instance_id, "synthetic-token", marker=instance_id)
        expected = sorted((grant for _, grant in self.pairs(surface="slack")), key=lambda grant: grant.id)
        selections = [grant.id for grant in expected]
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        calls = []
        with engine.connect() as connection:
            connection.execute(text(
                "CREATE TABLE connections (instance_id TEXT PRIMARY KEY, provider TEXT, name TEXT, "
                "encrypted TEXT, label TEXT, generation INTEGER, updated_at TEXT)"
            ))
            connection.execute(text(
                "CREATE TABLE connection_policies (instance_id TEXT PRIMARY KEY, enabled INTEGER, "
                "read_only INTEGER, checked_at TEXT, check_status TEXT, excluded_tools TEXT)"
            ))
            connection.execute(text("CREATE TABLE connection_audit (id INTEGER, instance_id TEXT, action TEXT)"))
            for row in self.store.rows("SELECT * FROM connections"):
                columns = ("instance_id", "provider", "name", "encrypted", "label", "generation", "updated_at")
                connection.execute(text(
                    "INSERT INTO connections VALUES (" + ",".join(":" + name for name in columns) + ")"
                ), {name: row[name] for name in columns})
                connection.execute(text(
                    "INSERT INTO connection_policies VALUES (:id,1,0,NULL,NULL,'[]')"
                ), {"id": row["instance_id"]})

            def count_sql(_conn, _cursor, statement, parameters, _context, _many):
                calls.append((statement, repr(parameters)))
            event.listen(engine, "before_cursor_execute", count_sql)

            async def run_sync(callback):
                return callback(connection)
            db = SimpleNamespace(run_sync=run_sync)

            def assert_snapshot(queries):
                for table in ("connections", "connection_policies", "connection_audit"):
                    self.assertEqual(sum(f'FROM "{table}"' in sql for sql, _ in queries), 1, queries)

            resolved = await self.service.resolve_grants(
                "actor", selections, shared_session=True, surface="slack", db=db,
            )
            self.assertEqual(resolved, expected)
            assert_snapshot(calls)

            # Revoke the second instance: the very next grant check refuses it
            # and re-reads (no persistent permission cache).
            connection.execute(text(
                "UPDATE connection_policies SET enabled=0 WHERE instance_id=:id"
            ), {"id": GITLAB_SECOND})
            before_count = len(calls)
            with self.assertRaises(HTTPException) as refused:
                await self.service.resolve_grants(
                    "actor", selections, shared_session=True, surface="slack", db=db,
                )
            self.assertEqual(refused.exception.status_code, 403)
            assert_snapshot(calls[before_count:])
