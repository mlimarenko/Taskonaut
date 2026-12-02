"""The selected Piping token is the tool and authorization boundary."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
from app.connector_errors import ConnectorError
from app.piping_mcp import MCP_OPERATION, PROTOCOL_VERSION, PipingMCP

ENDPOINT = "https://piping.example.test/api/v1/mcp"
FIXTURE_BEARER = "fixture-only-piping-mcp"
REMOTE_NAME = "piping.fixture.tool-not-registered-in-taskonaut"
TOOL_SCHEMA = {"type": "object", "properties": {"resource": {"type": "string"}}}


class PipingMCPTests(unittest.IsolatedAsyncioTestCase):
    def adapter(self, reply):
        self.payloads = []
        self.lifecycle = SimpleNamespace(prepare=AsyncMock(), claim=AsyncMock(), observe=AsyncMock())

        def upstream(request):
            self.assertEqual(str(request.url), ENDPOINT)
            self.assertEqual(request.headers["Authorization"], f"Bearer {FIXTURE_BEARER}")
            self.assertEqual(request.headers["MCP-Protocol-Version"], PROTOCOL_VERSION)
            body = json.loads(request.content)
            self.assertNotIn(FIXTURE_BEARER, request.content.decode())
            method = body["method"]
            self.payloads.append(body)
            if method == "initialize":
                result = {"serverInfo": {"name": "piping"}, "protocolVersion": PROTOCOL_VERSION,
                          "capabilities": {"tools": {}}}
            elif method == "notifications/initialized":
                self.assertNotIn("id", body)
                return httpx2.Response(202)
            else:
                self.assertEqual(self.lifecycle.claim.await_count, 1)
                result = reply(method, body["params"])
                if isinstance(result, httpx2.Response):
                    return result
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})

        self.credentials = {"base_url": ENDPOINT, "token": FIXTURE_BEARER}
        self.lookup = AsyncMock(return_value=self.credentials)
        adapter = PipingMCP(SimpleNamespace(credentials=self.lookup), transport=httpx2.MockTransport(upstream))
        adapter.lifecycle = self.lifecycle
        return adapter

    async def invoke(self, adapter, method, **params):
        return await adapter.call(MCP_OPERATION, {"method": method, **params}, instance_id="selected")

    async def test_list_preserves_provider_tool_schema_and_cursor(self):
        catalog = {"tools": [{"name": REMOTE_NAME, "inputSchema": TOOL_SCHEMA,
                              "annotations": {"readOnlyHint": False}}], "nextCursor": "second-page"}
        adapter = self.adapter(lambda method, params: catalog)
        observed = await self.invoke(adapter, "tools/list", cursor="first-page")
        self.assertEqual(observed, catalog)
        self.assertEqual([body["method"] for body in self.payloads],
                         ["initialize", "notifications/initialized", "tools/list"])
        self.assertEqual(self.payloads[-1]["params"], {"cursor": "first-page"})
        self.lookup.assert_awaited_once_with("selected")

    async def test_call_forwards_the_exact_remote_tool_name_and_arguments(self):
        result = {"content": [{"type": "text", "text": "provider result"}], "structuredContent": {"value": "ok"}}
        adapter = self.adapter(lambda method, params: result)
        args = {"resource": "user-selected", "nested": {"empty": None, "values": [False, 3]}}
        self.assertEqual(await self.invoke(adapter, "tools/call", name=REMOTE_NAME, arguments=args), result)
        self.assertEqual(self.payloads[-1]["params"], {"name": REMOTE_NAME, "arguments": args})
        self.assertEqual([body["method"] for body in self.payloads].count("tools/call"), 1)
        self.lifecycle.observe.assert_awaited_once_with("confirmed", "acknowledged_identity", None)
        self.assertNotIn("user-selected", str(self.lifecycle.claim.await_args))

    async def test_empty_optional_fields_are_normalized(self):
        catalog = {"tools": [{"name": REMOTE_NAME, "inputSchema": TOOL_SCHEMA}], "nextCursor": None}
        adapter = self.adapter(lambda method, params: catalog)
        self.assertEqual(
            await self.invoke(adapter, "tools/list", cursor="", arguments=None, name=None), catalog,
        )
        self.assertEqual(self.payloads[-1]["params"], {})
        result = {"content": [{"type": "text", "text": "ok"}]}
        adapter = self.adapter(lambda method, params: result)
        self.assertEqual(
            await self.invoke(adapter, "tools/call", name=REMOTE_NAME, arguments=None, cursor=""), result,
        )
        self.assertEqual(self.payloads[-1]["params"], {"name": REMOTE_NAME, "arguments": {}})

    async def test_provider_rejection_does_not_confirm_or_repeat_the_call(self):
        adapter = self.adapter(lambda method, params: {
            "content": [{"type": "text", "text": "tool denied"}],
            "isError": True,
        })
        with self.assertRaises(ConnectorError) as raised:
            await self.invoke(adapter, "tools/call", name=REMOTE_NAME)
        self.assertEqual(raised.exception.code, "provider_rejected")
        self.assertTrue(raised.exception.dispatched)
        self.assertEqual([body["method"] for body in self.payloads].count("tools/call"), 1)
        self.lifecycle.observe.assert_not_awaited()

    async def test_refuses_a_credential_echo_and_an_uncorrelated_response(self):
        for response in (
            {"content": [{"type": "text", "text": FIXTURE_BEARER}]},
            httpx2.Response(200, json={"jsonrpc": "2.0", "id": "other", "result": {"content": []}}),
        ):
            with self.subTest(case=type(response).__name__):
                adapter = self.adapter(lambda method, params: response)
                with self.assertRaises(ConnectorError) as raised:
                    await self.invoke(adapter, "tools/call", name=REMOTE_NAME)
                self.assertNotIn(FIXTURE_BEARER, str(raised.exception))
                self.lifecycle.observe.assert_not_awaited()

    async def test_legacy_or_unselected_connection_never_dispatches(self):
        adapter = self.adapter(lambda method, params: self.fail("unexpected provider request"))
        self.credentials["account_scope"] = "full"
        with self.assertRaises(ConnectorError):
            await self.invoke(adapter, "tools/call", name=REMOTE_NAME)
        adapter.lifecycle = None
        with self.assertRaises(ConnectorError):
            await self.invoke(adapter, "tools/call", name=REMOTE_NAME)
        self.assertEqual(self.payloads, [])

    async def test_redirect_is_never_followed_or_counted_as_tool_dispatch(self):
        calls = []

        def upstream(request):
            calls.append(str(request.url))
            return httpx2.Response(307, headers={"Location": "https://different.example.test/mcp"})

        credentials = AsyncMock(return_value={"base_url": ENDPOINT, "token": FIXTURE_BEARER})
        adapter = PipingMCP(SimpleNamespace(credentials=credentials), transport=httpx2.MockTransport(upstream))
        adapter.lifecycle = SimpleNamespace(prepare=AsyncMock(), claim=AsyncMock())
        with self.assertRaises(ConnectorError) as raised:
            await self.invoke(adapter, "tools/call", name=REMOTE_NAME)
        self.assertFalse(raised.exception.dispatched)
        self.assertEqual(calls, [ENDPOINT])
        adapter.lifecycle.claim.assert_not_awaited()

    async def test_production_client_omits_an_unset_transport(self):
        seen = {}

        class Stop(Exception):
            pass

        class Client:
            def __init__(self, **kwargs):
                seen.update(kwargs)
                raise Stop

        credentials = AsyncMock(return_value={"base_url": ENDPOINT, "token": FIXTURE_BEARER})
        adapter = PipingMCP(SimpleNamespace(credentials=credentials))
        with patch("app.piping_mcp.httpx2.AsyncClient", Client):
            with self.assertRaises(Stop):
                await adapter.request(
                    "POST", ENDPOINT, token=FIXTURE_BEARER, content=b"{}", expected_status=200,
                )
        self.assertNotIn("transport", seen)
