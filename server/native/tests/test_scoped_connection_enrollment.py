"""First typed infrastructure enrollment: one read-only credential transaction.

The admin route that enrolls an SSH, Kubernetes or API connection must persist
the credential compare-and-set and ``read_only=true`` in the same source Store
transaction, must keep the provider's existing enabled/excluded settings and
must leave every other provider's policy alone. A reader may never pair a newly
enrolled credential with an earlier permissive policy row.
"""

import base64
import json
import secrets
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import httpx2
from app.api_operations import APIResult
from app.connector_errors import ConnectorError
from app.db import Store, now
from app.kubernetes_operations import KubernetesResult
from app.ssh_operations import SSHResult
from cryptography.fernet import Fernet
from fastapi import FastAPI, HTTPException
from native.tests.connection_instances import catalog_grants, connect, create_instance, enroll, seed_instance

from taskonaut.product_connections import ProductConnections, routes
from taskonaut.security import Security

TOKEN = "synthetic-connection-token-0001"
PRIVATE_KEY = (
    "-----BEGIN FIXTURE KEY-----\n"
    "synthetic-fixture-key-material\n"
    "-----END FIXTURE KEY-----\n"
)
HOST_KEY = base64.b64encode(b"synthetic-host-key").decode()
SSH = "20000000-0000-4000-8000-000000000001"
KUBERNETES = "20000000-0000-4000-8000-000000000002"
API = "20000000-0000-4000-8000-000000000003"
PIPING = "20000000-0000-4000-8000-000000000004"
GITLAB = "20000000-0000-4000-8000-000000000005"
NOTION = "20000000-0000-4000-8000-000000000006"
YOUTRACK = "20000000-0000-4000-8000-000000000007"
SONARQUBE = "20000000-0000-4000-8000-000000000008"
FIXED = {"ssh": SSH, "kubernetes": KUBERNETES, "api": API, "piping": PIPING,
         "gitlab": GITLAB, "notion": NOTION, "youtrack": YOUTRACK, "sonarqube": SONARQUBE}


def ssh_body(host="host-a.example"):
    return {"hosts": [{
        "host": host, "port": 22, "username": "deploy",
        "private_key": PRIVATE_KEY,
        "known_hosts": f"{host} ssh-ed25519 {HOST_KEY}",
        "read_units": ["taskonaut.service"],
        "write_units": ["taskonaut.service"],
        "write_paths": ["/etc/taskonaut/config.env"],
    }]}


def kubernetes_body():
    return {
        "api_server": "https://k8s.example.test", "token": TOKEN, "ca_pem": "",
        "namespaces": ["team-a"], "kinds": ["deployment"],
    }


def api_body():
    return {"base_url": "https://api.example.test", "token": TOKEN, "paths": ["/v1/status"]}


class SSHTransport:
    def __init__(self, results=()):
        self.calls, self.results = [], list(results)

    async def run(self, target, argv, *, stdin, timeout, max_bytes):
        self.calls.append((target.host, argv, stdin))
        item = self.results.pop(0) if self.results else SSHResult(0, b"host-a.example\n", b"")
        if isinstance(item, Exception):
            raise item
        return item


class KubernetesTransport:
    def __init__(self, results=()):
        self.calls, self.results = [], list(results)

    async def request(self, connection, method, path, *, params, body, content_type, timeout, max_bytes):
        self.calls.append((method, path, body))
        item = self.results.pop(0) if self.results else KubernetesResult(200, b"{}")
        if isinstance(item, Exception):
            raise item
        return item


class APITransport:
    def __init__(self, results=()):
        self.calls, self.results = [], list(results)

    async def request(self, connection, method, path, *, body, content_type, timeout, max_bytes):
        self.calls.append((method, path, body))
        item = self.results.pop(0) if self.results else APIResult(200, {}, b"{}")
        if isinstance(item, Exception):
            raise item
        return item


class ScopedEnrollmentTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory(prefix="scoped-enrollment-")
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        security = Security(Fernet.generate_key())
        self.store = Store(self.directory)

        def require(_request, *, mutation=False, admin=False):
            return {"id": "operator", "role": "admin"}

        self.require = require
        source_security = SimpleNamespace(
            encrypt=security.seal, decrypt=lambda value: security.unseal(value).decode(),
            require=lambda request, **flags: self.require(request, **flags),
        )
        source_settings = SimpleNamespace(
            public_url="https://taskonaut.example.test",
            **{f"{provider}_{field}": "" for provider in ("linear", "notion", "slack")
               for field in ("client_id", "client_secret")},
        )
        identity = SimpleNamespace(
            schema=None, authenticate=AsyncMock(), require_request_current=AsyncMock(),
        )
        product = SimpleNamespace(store_proxy=self.store, security=source_security,
                                  settings=source_settings, identity=identity)
        self.service = ProductConnections(product, SimpleNamespace(execution_schema=None))
        self.security = source_security
        self.ssh_transport = SSHTransport()
        self.kubernetes_transport = KubernetesTransport()
        self.api_transport = APITransport()
        for target, transport in (
            ("app.ssh_operations._TRANSPORT", self.ssh_transport),
            ("app.kubernetes_operations._TRANSPORT", self.kubernetes_transport),
            ("app.api_operations._TRANSPORT", self.api_transport),
        ):
            patcher = patch(target, transport)
            patcher.start()
            self.addCleanup(patcher.stop)

    def clear(self):
        for table in ("connection_audit", "connection_policies", "connections"):
            self.store.execute(f"DELETE FROM {table}")

    def draft(self, provider):
        """The one fixed instance this case enrolls into."""
        return seed_instance(self.store, provider, FIXED[provider], f"{provider} connection")

    def connection(self, instance_id):
        rows = self.store.rows("SELECT * FROM connections WHERE instance_id=?", (instance_id,))
        return rows[0] if rows else None

    def saved(self, instance_id):
        row = self.connection(instance_id)
        return json.loads(self.security.decrypt(row["encrypted"])) if row and row["encrypted"] else None

    def policy(self, instance_id):
        rows = self.store.rows("SELECT * FROM connection_policies WHERE instance_id=?", (instance_id,))
        return rows[0] if rows else None

    def seed_policy(self, instance_id, *, enabled=1, read_only=0, excluded="[]"):
        self.store.execute(
            "INSERT INTO connection_policies(instance_id,enabled,read_only,excluded_tools) VALUES(?,?,?,?)",
            (instance_id, enabled, read_only, excluded),
        )

    def client(self):
        app = FastAPI()
        app.include_router(routes(self.service))
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="https://taskonaut.example.test")

    async def test_service_accounts_remain_read_only_across_enrollment_settings_and_revocation(self):
        from app.connectors import READ_SERVICES
        from app.service_reads import ReadService

        root = "/api/product/connections"
        async with self.client() as client:
            catalog = {row["provider"]: row for row in (await client.get("/api/product/connection-types")).json()}
            for provider, adapter in READ_SERVICES.items():
                with self.subTest(provider=provider):
                    self.assertTrue(catalog[provider]["token"] and not catalog[provider]["write_consent"])
                    self.assertEqual(catalog[provider]["account_scope"], "full")
                    instance = (await create_instance(client, provider, f"QA {provider}"))["id"]
                    path = f"{root}/{instance}"
                    secret = secrets.token_urlsafe(24)
                    token = f"reader:{secret}" if provider in {"bookstack", "wazuh"} else secret
                    body = {"base_url": f"https://{provider}.example.test", "token": token}
                    with patch.object(ReadService, "_execute", new_callable=AsyncMock) as read:
                        self.assertEqual((await enroll(client, instance, body)).status_code, 422)
                        body["account_scope"] = "full"
                        self.assertEqual((await enroll(client, instance, {**body, "write": True})).status_code, 422)
                        read.assert_not_awaited()
                        read.side_effect = ConnectorError("Connection unavailable.")
                        self.assertEqual((await enroll(client, instance, body)).status_code, 502)
                        self.assertIsNone(self.saved(instance))
                        read.side_effect = None
                        saved = await enroll(client, instance, body)
                        self.assertEqual(saved.status_code, 200)
                        self.assertNotIn(secret, saved.text)
                        self.assertTrue(self.policy(instance)["read_only"])
                        grant, = await catalog_grants(self.service, "actor", instance)
                        self.assertTrue(grant.read_only)
                        self.assertEqual(grant.kind, provider)
                        self.assertEqual(grant.policy["product"]["base_url"], body["base_url"])
                        self.assertTrue((await client.post(f"{path}/check")).json()["healthy"])
                        accounts = await client.get(root)
                        self.assertNotIn(secret, accounts.text)
                        entry = next(row for row in accounts.json() if row["id"] == instance)
                        self.assertTrue(entry["read_only_enforced"])
                        self.assertEqual(entry["settings"]["base_url"], body["base_url"])
                        self.assertEqual({row["name"] for row in entry["tools"]}, set(adapter.tools()))
                        self.assertTrue(all(not row["write"] for row in entry["tools"]))
                        read.reset_mock()
                        for change in ({"write": True}, {"base_url": "https://changed.example.test"},
                                       {"base_url": "https://changed.example.test", "token": token}):
                            self.assertEqual((await client.put(f"{path}/settings", json=change)).status_code, 422)
                        replacement = {**body, "base_url": "https://changed.example.test"}
                        if provider == "bookstack":
                            replacement["token"] = f"other:{secret}"
                        self.assertEqual((await enroll(client, instance, replacement)).status_code, 422)
                        policy = {"enabled": True, "read_only": False, "excluded_tools": []}
                        self.assertEqual((await client.patch(f"{path}/policy", json=policy)).status_code, 422)
                        excluded = [next(iter(adapter.tools()))]
                        policy.update(read_only=True, excluded_tools=excluded)
                        self.assertEqual((await client.patch(f"{path}/policy", json=policy)).status_code, 200)
                        with self.assertRaises(HTTPException) as stale:
                            await self.service.resolve_grants("actor", [grant.id])
                        self.assertEqual(stale.exception.status_code, 403)
                        read.assert_not_awaited()
                        self.assertEqual((await client.put(f"{path}/settings", json={
                            "base_url": "https://changed.example.test", "token": token + "-next",
                        })).status_code, 200)
                        read.assert_awaited_once()
                        current, = await catalog_grants(self.service, "actor", instance)
                        self.assertNotEqual(current.id, grant.id)
                        self.assertTrue(current.read_only)
                        self.assertEqual(current.policy["excluded_tools"], excluded)
                        for operation in adapter.tools():
                            self.assertEqual(self.service.connectors.allowed(operation, instance_id=instance),
                                             operation not in excluded)
                        stale_revoke = await client.delete(path, params={"expected_generation": entry["generation"]})
                        self.assertEqual(stale_revoke.status_code, 409)
                        refreshed = next(row for row in (await client.get(root)).json() if row["id"] == instance)
                        self.assertTrue(refreshed["connected"])
                        response = await client.delete(path, params={"expected_generation": refreshed["generation"]})
                        self.assertEqual(response.status_code, 200)
                        self.assertFalse(await catalog_grants(self.service, "actor", instance))
                        with self.assertRaises(HTTPException) as revoked:
                            await self.service.resolve_grants("actor", [current.id])
                        self.assertEqual(revoked.exception.status_code, 403)

    async def test_first_typed_enrollment_persists_read_only_policy_with_the_credential(self):
        for provider, body in (("ssh", ssh_body()), ("kubernetes", kubernetes_body()), ("api", api_body())):
            with self.subTest(provider=provider):
                self.clear()
                instance = self.draft(provider)
                async with self.client() as client:
                    response = await enroll(client, instance, body)
                self.assertEqual(response.status_code, 200, response.text)
                policy = self.policy(instance)
                self.assertIsNotNone(policy)
                self.assertEqual(bool(policy["read_only"]), True)
                self.assertEqual(bool(policy["enabled"]), True)
                stored = self.saved(instance)
                if provider == "ssh":
                    self.assertEqual(stored["hosts"][0]["host"], "host-a.example")
                elif provider == "kubernetes":
                    self.assertEqual(stored["namespaces"], ["team-a"])
                else:
                    self.assertEqual(stored["paths"], ["/v1/status"])
                grants = await catalog_grants(self.service, "actor", instance)
                self.assertEqual(len(grants), 1)
                self.assertTrue(grants[0].read_only)
                listed = next(row for row in self.service.connectors.list() if row["id"] == instance)
                self.assertTrue(listed["read_only"])

    async def test_stale_permissive_policy_of_a_disconnected_provider_becomes_read_only(self):
        instance = self.draft("ssh")
        self.seed_policy(instance, enabled=1, read_only=0, excluded='["ssh_file_write"]')
        self.assertIsNone(self.saved(instance))
        async with self.client() as client:
            response = await enroll(client, instance, ssh_body())
        self.assertEqual(response.status_code, 200, response.text)
        policy = self.policy(instance)
        self.assertEqual(bool(policy["read_only"]), True)
        self.assertEqual(bool(policy["enabled"]), True)
        self.assertEqual(json.loads(policy["excluded_tools"]), ["ssh_file_write"])
        grants = await catalog_grants(self.service, "actor", instance)
        self.assertTrue(all(grant.read_only for grant in grants))

    async def test_piping_enrollment_checks_catalog_and_delegates_the_token_scope(self):
        calls = []

        def upstream(request):
            self.assertEqual(request.headers["Authorization"], f"Bearer {TOKEN}")
            payload = json.loads(request.content)
            calls.append(payload["method"])
            if payload["method"] == "initialize":
                result = {"protocolVersion": "2025-06-18", "serverInfo": {"name": "piping"},
                          "capabilities": {"tools": {}}}
            elif payload["method"] == "notifications/initialized":
                return httpx2.Response(202)
            elif payload["method"] == "tools/list":
                result = {"tools": [{"name": "piping.fixture.tool", "inputSchema": {"type": "object"}}]}
            else:
                self.fail("enrollment must not call a tool")
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": payload["id"], "result": result})

        self.service.connectors.piping.transport = httpx2.MockTransport(upstream)
        instance = self.draft("piping")
        body = {"base_url": "https://app.example.test/api/v1/mcp", "token": TOKEN}
        connect(self.store, self.security, instance, {**body, "account_scope": "full"},
                "Old inventory credential", read_only=True)
        self.assertEqual(await catalog_grants(self.service, "actor", instance), [])
        async with self.client() as client:
            response = await enroll(client, instance, {**body, "account_scope": "full"})
            self.assertEqual(response.status_code, 422)
            self.assertEqual(calls, [])
            response = await enroll(client, instance, body)
            self.assertEqual(response.status_code, 200)
            checked = await client.post(f"/api/product/connections/{instance}/check")
            self.assertEqual(checked.status_code, 200)
            local_policy = {"enabled": True, "read_only": False, "excluded_tools": ["piping_mcp"]}
            refused = await client.patch(f"/api/product/connections/{instance}/policy", json=local_policy)
            self.assertEqual(refused.status_code, 422)
        self.assertEqual(calls, ["initialize", "notifications/initialized", "tools/list"] * 2)
        self.assertEqual(self.policy(instance)["read_only"], 0)
        [grant] = await catalog_grants(self.service, "actor", instance)
        self.assertEqual(grant.kind, "piping")
        self.assertEqual(grant.credential, "")
        self.assertNotIn(TOKEN, str(grant.policy))
        self.assertEqual(await self.service.instance_id_for_grant(grant), instance)
        with self.assertRaises(HTTPException) as raised:
            await self.service.resolve_grants("actor", [instance])
        self.assertEqual(raised.exception.status_code, 403)

    async def test_piping_provider_refusal_does_not_save_credentials(self):
        calls = []

        def upstream(request):
            calls.append(json.loads(request.content)["method"])
            return httpx2.Response(403)

        self.service.connectors.piping.transport = httpx2.MockTransport(upstream)
        instance = self.draft("piping")
        async with self.client() as client:
            response = await enroll(client, instance, {"base_url": "https://app.example.test/api/v1/mcp",
                                                       "token": TOKEN})
        self.assertEqual(response.status_code, 502)
        self.assertNotIn(TOKEN, response.text)
        self.assertEqual(calls, ["initialize"])
        self.assertIsNone(self.saved(instance))
        self.assertEqual(await catalog_grants(self.service, "actor", instance), [])


    async def test_kubernetes_namespaces_share_the_64_limit_in_validation_enrollment_and_settings(self):
        from app.infrastructure_connections import MAX_KUBERNETES_NAMESPACES, kubernetes_connection
        from pydantic import ValidationError

        from taskonaut.product_connections import KubernetesConnectionBody

        self.assertEqual(MAX_KUBERNETES_NAMESPACES, 64)
        names = [f"team-{index}" for index in range(MAX_KUBERNETES_NAMESPACES)]
        body = {**kubernetes_body(), "namespaces": names}
        self.assertEqual(KubernetesConnectionBody.model_validate(body).namespaces, names)
        self.assertEqual(list(kubernetes_connection(body).namespaces), names)
        too_many = {**kubernetes_body(), "namespaces": names + ["team-extra"]}
        with self.assertRaises(ValidationError):
            KubernetesConnectionBody.model_validate(too_many)
        with self.assertRaises(ConnectorError):
            kubernetes_connection(too_many)

        instance = self.draft("kubernetes")
        async with self.client() as client:
            response = await enroll(client, instance, body)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(self.saved(instance)["namespaces"], names)
            listed = next(
                row for row in (await client.get("/api/product/connections")).json()
                if row["id"] == instance
            )
            self.assertEqual(listed["settings"]["namespaces"], names)
            self.assertNotIn("namespace", listed["settings"])
            calls = len(self.kubernetes_transport.calls)
            rejected = await enroll(client, instance, too_many)
            self.assertEqual(rejected.status_code, 422, rejected.text)
            self.assertEqual(self.saved(instance)["namespaces"], names)
            self.assertEqual(len(self.kubernetes_transport.calls), calls)
            rejected_settings = await client.put(
                f"/api/product/connections/{instance}/settings",
                json={"namespaces": too_many["namespaces"]},
            )
            self.assertEqual(rejected_settings.status_code, 422, rejected_settings.text)
            self.assertEqual(self.saved(instance)["namespaces"], names)
            self.assertEqual(len(self.kubernetes_transport.calls), calls)

    async def test_identity_only_ssh_enrollment_needs_no_service_units(self):
        instance = self.draft("ssh")
        body = {**ssh_body(), "hosts": [ssh_body()["hosts"][0] | {
            "read_units": [], "write_units": [], "write_paths": [],
        }]}
        async with self.client() as client:
            response = await enroll(client, instance, body)
        self.assertEqual(response.status_code, 200, response.text)
        stored = self.saved(instance)
        self.assertEqual(stored["hosts"][0]["read_units"], [])
        self.assertEqual(stored["hosts"][0]["write_units"], [])
        self.assertEqual(self.policy(instance)["read_only"], 1)
        grants = await catalog_grants(self.service, "actor", instance)
        self.assertEqual(len(grants), 1)
        self.assertTrue(grants[0].read_only)
        identity = await self.service.connectors.ssh.call(
            "ssh_identity", {"host": "host-a.example"}, instance_id=instance,
        )
        self.assertEqual(identity["hostname"], "host-a.example")
        dispatched = len(self.ssh_transport.calls)
        with self.assertRaises(ConnectorError) as caught:
            await self.service.connectors.ssh.call(
                "ssh_journal", {"host": "host-a.example", "unit": "taskonaut.service", "lines": 20},
                instance_id=instance,
            )
        self.assertIn("not configured", str(caught.exception))
        self.assertEqual(len(self.ssh_transport.calls), dispatched)

    async def test_other_scopes_still_require_at_least_one_entry(self):
        cases = (
            ("kubernetes", {**kubernetes_body(), "namespaces": []}),
            ("api", {**api_body(), "paths": []}),
            ("ssh", {**ssh_body(), "hosts": [ssh_body()["hosts"][0] | {
                "read_units": [], "write_units": ["taskonaut.service"],
            }]}),
        )
        for provider, body in cases:
            with self.subTest(provider=provider):
                self.clear()
                instance = self.draft(provider)
                async with self.client() as client:
                    response = await enroll(client, instance, body)
                self.assertEqual(response.status_code, 422, response.text)
                self.assertNotIn(TOKEN, response.text)
                self.assertNotIn(PRIVATE_KEY, response.text)
                self.assertIsNone(self.saved(instance))
                self.assertIsNone(self.policy(instance))

    async def test_replacement_preserves_enabled_and_excluded_and_other_providers(self):
        ssh = self.draft("ssh")
        connect(self.store, self.security, ssh,
                ssh_body()["hosts"][0] | {"kind": "personal"}, "Earlier targets")
        self.seed_policy(ssh, enabled=0, read_only=0, excluded='["ssh_file_write"]')
        self.store.execute(
            "UPDATE connection_policies SET checked_at='earlier', check_status='needs_attention' WHERE instance_id=?",
            (ssh,),
        )
        notion = self.draft("notion")
        connect(self.store, self.security, notion, {"access_token": TOKEN, "kind": "personal"}, "Notion")
        self.seed_policy(notion, enabled=1, read_only=0, excluded='["notion_create_page"]')

        async with self.client() as client:
            response = await enroll(client, ssh, ssh_body("host-b.example"))
        self.assertEqual(response.status_code, 200, response.text)
        policy = self.policy(ssh)
        self.assertEqual(bool(policy["enabled"]), False)
        self.assertEqual(bool(policy["read_only"]), True)
        self.assertEqual(json.loads(policy["excluded_tools"]), ["ssh_file_write"])
        # The existing health check refreshes only check metadata.
        self.assertEqual(policy["check_status"], "healthy")
        self.assertNotEqual(policy["checked_at"], "earlier")
        with self.assertRaises(HTTPException) as caught:
            await self.service.resolve_grants("actor", ["ssh"])
        self.assertEqual(caught.exception.status_code, 403)
        self.assertEqual(await catalog_grants(self.service, "actor", ssh), [])
        other = self.policy(notion)
        self.assertEqual(bool(other["enabled"]), True)
        self.assertEqual(bool(other["read_only"]), False)
        self.assertEqual(json.loads(other["excluded_tools"]), ["notion_create_page"])

    async def test_reader_never_pairs_a_new_credential_with_the_earlier_permissive_policy(self):
        ssh = self.draft("ssh")
        self.seed_policy(ssh, enabled=1, read_only=0, excluded="[]")
        encrypted = self.security.encrypt(json.dumps({
            "kind": "personal", "hosts": ssh_body()["hosts"],
        }))

        def enroll_concurrently():
            # A concurrent admin enrollment commits the credential and its
            # read-only policy in one transaction, exactly once.
            with self.store.connect() as conn:
                conn.begin_write()
                conn.execute(
                    """UPDATE connections SET encrypted=?,label='Concurrent enrollment',
                       generation=generation+1,updated_at=? WHERE instance_id=?""",
                    (encrypted, now(), ssh),
                )
                conn.execute(
                    """INSERT INTO connection_policies(instance_id,enabled,read_only,excluded_tools)
                       VALUES(?,1,1,'[]') ON CONFLICT(instance_id) DO UPDATE SET read_only=1""",
                    (ssh,),
                )

        store = self.store

        class EnrollingStore:
            armed = True

            def rows(self, sql, params=(), *, connection=None):
                if self.armed and sql == "SELECT * FROM connections":
                    self.armed = False
                    enroll_concurrently()
                return store.rows(sql, params, connection=connection)

            def __getattr__(self, name):
                return getattr(store, name)

        self.service.store = EnrollingStore()
        pairs = self.service._grant_pairs("actor", shared_session=False, surface="web")
        self.assertEqual(self.policy(ssh)["read_only"], 1)
        ssh_grants = [grant for instance_id, grant in pairs if instance_id == ssh]
        self.assertTrue(ssh_grants)
        self.assertTrue(all(grant.read_only for grant in ssh_grants))

    async def test_concurrent_change_keeps_the_policy_row_untouched(self):
        ssh = self.draft("ssh")
        self.seed_policy(ssh, enabled=1, read_only=0, excluded="[]")
        concurrent = self.security.encrypt(json.dumps({"kind": "personal", "hosts": ssh_body("host-c.example")["hosts"]}))

        async def replace_during_verification(provider, credentials):
            with self.store.connect() as conn:
                conn.begin_write()
                conn.execute(
                    """UPDATE connections SET encrypted=?,label='Concurrent enrollment',
                       generation=generation+1,updated_at=? WHERE instance_id=?""",
                    (concurrent, now(), ssh),
                )
            return "Synthetic provider"

        with patch.object(self.service.connectors, "verify", new=replace_during_verification):
            async with self.client() as client:
                response = await enroll(client, ssh, ssh_body())
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(self.connection(ssh)["label"], "Concurrent enrollment")
        self.assertEqual(self.policy(ssh)["read_only"], 0)

    async def test_unauthorized_admin_request_writes_nothing(self):
        def deny(_request, *, mutation=False, admin=False):
            raise HTTPException(403, "Administrator access is required.")

        instance = self.draft("kubernetes")
        self.require = deny
        async with self.client() as client:
            response = await enroll(client, instance, kubernetes_body())
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.saved(instance))
        self.assertIsNone(self.policy(instance))

    async def test_failed_verification_writes_nothing(self):
        instance = self.draft("ssh")
        self.seed_policy(instance, enabled=1, read_only=0, excluded="[]")
        self.ssh_transport.results.append(SSHResult(255, b"", b"denied"))
        async with self.client() as client:
            response = await enroll(client, instance, ssh_body())
        self.assertEqual(response.status_code, 502, response.text)
        self.assertIsNone(self.saved(instance))
        self.assertEqual(self.policy(instance)["read_only"], 0)

    async def test_api_verification_rejects_non_success_status(self):
        for status in (302, 404):
            with self.subTest(status=status):
                self.clear()
                instance = self.draft("api")
                self.api_transport.results.append(APIResult(
                    status, {}, f'{{"error":"denied for {TOKEN}"}}'.encode(),
                ))
                async with self.client() as client:
                    response = await enroll(client, instance, api_body())
                self.assertEqual(response.status_code, 502, response.text)
                self.assertIsNone(self.saved(instance))
                self.assertIsNone(self.policy(instance))
                self.assertNotIn(TOKEN, response.text)
                self.assertNotIn("denied for", response.text)

    async def test_wrong_body_gets_provider_specific_feedback(self):
        for provider in ("ssh", "kubernetes", "api"):
            with self.subTest(provider=provider):
                self.clear()
                instance = self.draft(provider)
                async with self.client() as client:
                    response = await enroll(client, instance, {"token": TOKEN})
                self.assertEqual(response.status_code, 422, response.text)
                detail = response.json()["detail"]
                self.assertIn(provider.upper(), detail.upper())
                self.assertNotIn("gitlab", detail.lower())
                self.assertNotIn(TOKEN, response.text)
                self.assertIsNone(self.saved(instance))
                self.assertIsNone(self.policy(instance))
