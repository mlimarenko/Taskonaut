import asyncio
import ssl
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app.config import Settings
from app.connector_errors import ConnectorError
from app.wazuh import Wazuh


ORIGIN = "https://wazuh.example.test:55000"
CREDENTIALS = {"base_url": ORIGIN, "token": "reader:synthetic-password", "account_scope": "full"}


class WazuhTests(unittest.IsolatedAsyncioTestCase):
    def service(self, origin=ORIGIN):
        return Wazuh(SimpleNamespace(settings=SimpleNamespace(
            taskonaut_wazuh_origin=origin, taskonaut_wazuh_ca_file="/synthetic/ca.pem",
        )))

    async def test_fixed_reads_authenticate_and_project(self):
        requests = []
        def respond(request):
            requests.append(request)
            if request.url.path == "/security/user/authenticate":
                return httpx.Response(200, text="a.b.c")
            return httpx.Response(200, json={"error": 0, "data": {
                "affected_items": [{"id": "001", "name": "agent", "key": "never-return",
                                    "os": {"name": "Linux", "secret": "never-return"}}],
                "total_affected_items": 1, "total_failed_items": 0,
            }})
        original = httpx.AsyncClient
        def client(**kw):
            self.assertFalse(kw["follow_redirects"])
            self.assertFalse(kw["trust_env"])
            return original(transport=httpx.MockTransport(respond), **kw)
        with patch("app.wazuh.ssl.create_default_context", return_value=ssl.create_default_context()), \
             patch("app.wazuh.httpx.AsyncClient", side_effect=client):
            result = await self.service()._execute("agent", {"agent_id": "001"}, Wazuh.configuration(CREDENTIALS))
        self.assertEqual([r.method for r in requests], ["POST", "GET"])
        self.assertEqual(requests[0].url.params["raw"], "true")
        self.assertEqual(requests[1].url.params["agents_list"], "001")
        self.assertEqual(requests[1].headers["authorization"], "Bearer a.b.c")
        self.assertNotIn("never-return", str(result))
        self.assertNotIn("synthetic-password", str(result))

    async def test_origin_mismatch_fails_before_network(self):
        with patch("app.wazuh.httpx.AsyncClient") as client:
            with self.assertRaises(ConnectorError):
                await self.service("https://other.example.test")._execute("status", {}, Wazuh.configuration(CREDENTIALS))
            client.assert_not_called()

    async def test_summary_rejects_credentials_in_group_names(self):
        account = Wazuh.configuration(CREDENTIALS)
        for group in (account.secret, account.authorization.split(" ", 1)[1]):
            with self.subTest(credential_type="password" if group == account.secret else "basic"):
                service = self.service()

                async def request(method, url, **kwargs):
                    if method == "POST":
                        return "a.b.c"
                    return {"error": 0, "data": {"status": {}, "os": {}, "groups": {group: 1}}}

                service.request = request
                with patch("app.wazuh.ssl.create_default_context", return_value=ssl.create_default_context()):
                    with self.assertRaises(ConnectorError):
                        await service._execute("summary", {}, account)

    async def test_redirect_is_not_followed(self):
        original = httpx.AsyncClient
        def client(**kw):
            return original(transport=httpx.MockTransport(lambda request: httpx.Response(302, headers={"location": "https://other.example.test"})), **kw)
        with patch("app.wazuh.ssl.create_default_context", return_value=ssl.create_default_context()), \
             patch("app.wazuh.httpx.AsyncClient", side_effect=client):
            with self.assertRaises(ConnectorError):
                await self.service()._execute("status", {}, Wazuh.configuration(CREDENTIALS))

    async def test_invocation_authorizes_each_network_request(self):
        from app.connectors import SCOPED_ADAPTERS
        from taskonaut.product_connector_execution import _Invocation

        checks = []
        requests = []
        async def authorize():
            checks.append(True)
        class Adapter:
            async def request(self, *args, **kwargs):
                requests.append(args[0])
                return "a.b.c" if args[0] == "POST" else {"error": 0, "data": {"running": "yes"}}
        class Bound:
            pass
        connectors = Bound()
        connectors.settings = self.service().connectors.settings
        connectors.personal_slack = SimpleNamespace()
        for name in ("github", *SCOPED_ADAPTERS):
            setattr(connectors, name, Adapter())
        connectors.wazuh = self.service()
        async def request(*args, **kwargs):
            requests.append(args[0])
            return "a.b.c" if args[0] == "POST" else {"error": 0, "data": {"running": "yes"}}
        connectors.wazuh.request = request
        connectors.request = request
        invocation = _Invocation(connectors, authorize, recheck=True)
        with patch("app.wazuh.ssl.create_default_context", return_value=ssl.create_default_context()):
            result = await asyncio.to_thread(
                invocation.run, lambda bound: bound.wazuh._execute("status", {}, Wazuh.configuration(CREDENTIALS)),
            )
        self.assertEqual(result, {"running": "yes"})
        self.assertEqual(requests, ["POST", "GET"])
        self.assertEqual(len(checks), 4)

    def test_configuration_requires_exact_origin_and_ca(self):
        for origin, ca in (("https://host/path", "/ca"), ("https://host", ""), ("https://user@host", "/ca")):
            with self.subTest(origin=origin), self.assertRaises(ValueError):
                Settings(taskonaut_wazuh_origin=origin, taskonaut_wazuh_ca_file=ca)

    def test_only_read_tools(self):
        self.assertEqual(set(Wazuh.tools()), {"wazuh_status", "wazuh_summary", "wazuh_agents", "wazuh_agent"})
        with self.assertRaises(ConnectorError):
            Wazuh.configuration({**CREDENTIALS, "token": "password-only"})
