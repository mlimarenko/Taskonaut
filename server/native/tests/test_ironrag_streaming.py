"""IronRAG streamable-HTTP transport hands MCP bodies to the client unbuffered."""

import asyncio
import json
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
from app.connector_errors import ConnectorError
from app.integrations.catalog import PROVIDER_METERED
from app.integrations.ironrag import (
    MAX_RESPONSE_BYTES,
    MCP_OPERATION,
    PROTOCOL_VERSION,
    READS,
    SOURCE_KINDS,
    TOOLS,
    IronRAG,
    ironrag_connection,
)
from app.mcp_tools import (
    MAX_CATALOG_PAGES,
    MAX_CATALOG_TOOLS,
    MAX_CURSOR_LENGTH,
    MAX_TOOL_NAME_LENGTH,
    MCP_OPERATIONS,
    MCPToolArgs,
)
from mcp import types
from mcp.client import ClientSession
from opentelemetry.trace import NonRecordingSpan, SpanContext, TraceState, use_span

CREDENTIALS = {
    "base_url": "https://ironrag.example.test",
    "api_key": "synthetic-key",
    "library_refs": ["team/docs"],
}
MCP_KEY = "synthetic-mcp-key"
MCP_CREDENTIALS = {**CREDENTIALS, "api_key": MCP_KEY}
MCP_ENDPOINT = "https://ironrag.example.test/v1/mcp"
REMOTE_NAME = "ironrag.fixture.tool-not-registered-in-taskonaut"
TOOL_SCHEMA = {"type": "object", "properties": {"resource": {"type": "string"}}}


class _Chunks(httpx2.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


class _Client:
    def __init__(self, response):
        self.response = response
        self.closed = False
        self.requests = []

    def build_request(self, method, url, **kwargs):
        request = SimpleNamespace(method=method, url=url, **kwargs)
        self.requests.append(request)
        return request

    async def send(self, request, stream=True):
        return self.response

    async def aclose(self):
        self.closed = True


class IronRAGStreamingTests(unittest.IsolatedAsyncioTestCase):
    async def test_mcp_response_is_streamed_and_bounded_on_read(self):
        stream = _Chunks([b"event: message\n", b"data: {}\n\n"])
        upstream = httpx2.Response(200, stream=stream)
        client = _Client(upstream)
        adapter = IronRAG(SimpleNamespace())

        with patch("app.integrations.ironrag.httpx2.AsyncClient", return_value=client):
            response = await adapter.request(
                "POST", "/v1/mcp", credentials=CREDENTIALS, content=b"{}",
            )

            self.assertEqual(response.status_code, 200)
            self.assertFalse(response.is_stream_consumed)
            self.assertEqual([chunk async for chunk in response.aiter_bytes()],
                             [b"event: message\n", b"data: {}\n\n"])
            self.assertTrue(stream.closed)
            await response.aclose()

        self.assertTrue(client.closed)

    async def test_mcp_stream_stops_at_the_source_ceiling(self):
        stream = _Chunks([b"x" * (MAX_RESPONSE_BYTES + 1)])
        upstream = httpx2.Response(200, stream=stream)
        client = _Client(upstream)
        adapter = IronRAG(SimpleNamespace())

        with patch("app.integrations.ironrag.httpx2.AsyncClient", return_value=client):
            response = await adapter.request(
                "POST", "/v1/mcp", credentials=CREDENTIALS, content=b"{}",
            )
            with self.assertRaises(ConnectorError) as error:
                async for _ in response.aiter_bytes():
                    pass
            self.assertEqual(error.exception.code, "response_too_large")
            await response.aclose()

        self.assertTrue(stream.closed)
        self.assertTrue(client.closed)

    async def test_rejected_mcp_response_closes_the_client(self):
        upstream = httpx2.Response(403, json={"error": "denied"})
        client = _Client(upstream)
        adapter = IronRAG(SimpleNamespace())

        with patch("app.integrations.ironrag.httpx2.AsyncClient", return_value=client):
            with self.assertRaises(ConnectorError) as error:
                await adapter.request(
                    "POST", "/v1/mcp", credentials=CREDENTIALS, content=b"{}",
                )
            self.assertEqual(error.exception.code, "provider_rejected")

        self.assertTrue(client.closed)


class IronRAGMCPTests(unittest.IsolatedAsyncioTestCase):
    """The selected IronRAG token is the tool and authorization boundary."""

    def adapter(self, reply, *, lifecycle=True, session_id=None, delete_status=204):
        self.payloads = []
        self.methods = []
        self.events = []

        async def prepare(before, receipt):
            self.events.append(("prepare", receipt["method"]))

        async def claim(method, path, payload):
            self.assertEqual((method, path), ("POST", MCP_ENDPOINT))
            self.events.append(("claim", payload["method"]))

        async def observe(outcome, basis, value):
            self.events.append(("observe", outcome))

        self.lifecycle = SimpleNamespace(
            prepare=AsyncMock(side_effect=prepare),
            claim=AsyncMock(side_effect=claim),
            observe=AsyncMock(side_effect=observe),
        )

        def upstream(request):
            self.methods.append(request.method)
            if request.method == "GET":
                return httpx2.Response(404)
            if request.method == "DELETE":
                return httpx2.Response(delete_status)
            body = json.loads(request.content)
            self.payloads.append(body)
            self.assertNotIn(MCP_KEY, request.content.decode())
            method = body["method"]
            if method == "initialize":
                result = {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}},
                          "serverInfo": {"name": "ironrag", "version": "1"}}
                headers = {} if session_id is None else {"Mcp-Session-Id": session_id}
            elif method == "notifications/initialized":
                self.assertNotIn("id", body)
                return httpx2.Response(202)
            else:
                self.events.append(("server", method))
                headers = {}
                result = reply(method, body.get("params", {}))
                if isinstance(result, httpx2.Response):
                    return result
            return httpx2.Response(200, headers=headers,
                                   json={"jsonrpc": "2.0", "id": body["id"], "result": result})

        original = httpx2.AsyncClient

        def factory(**kwargs):
            if "transport" in kwargs:
                return original(**kwargs)
            return original(transport=httpx2.MockTransport(upstream), **kwargs)

        self.client = patch("app.integrations.ironrag.httpx2.AsyncClient", side_effect=factory)
        self.client.start()
        self.addCleanup(self.client.stop)
        adapter = IronRAG(SimpleNamespace(credentials=AsyncMock(return_value=MCP_CREDENTIALS)))
        adapter.lifecycle = self.lifecycle if lifecycle else None
        return adapter

    async def invoke(self, adapter, method, **params):
        return await adapter.call(MCP_OPERATION, {"method": method, **params}, instance_id="selected")

    def fake_session(self, adapter, listings):
        calls = []

        class Session:
            async def list_tools(self, *, params=None):
                calls.append(None if params is None else params.cursor)
                return listings[len(calls) - 1]

            async def call_tool(self, name, arguments):
                raise AssertionError("Discovery must not call a tool.")

        @asynccontextmanager
        async def open_session(credentials, **kwargs):
            yield Session(), ironrag_connection(credentials)

        patcher = patch.object(adapter, "_session", open_session)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    async def test_discovery_reads_every_page_without_typed_names_or_tools_call(self):
        def reply(method, params):
            self.assertEqual(method, "tools/list")
            if params == {}:
                return {
                    "tools": [{"name": "alpha", "inputSchema": TOOL_SCHEMA},
                              {"name": "shared", "inputSchema": TOOL_SCHEMA}],
                    "nextCursor": "second",
                }
            self.assertEqual(params, {"cursor": "second"})
            return {"tools": [{"name": "shared", "inputSchema": TOOL_SCHEMA},
                              {"name": "beta", "inputSchema": TOOL_SCHEMA}]}

        adapter = self.adapter(reply)
        authorized = []

        async def authorize():
            authorized.append(True)

        self.assertEqual(
            await adapter.tool_names(MCP_CREDENTIALS, before_send=authorize),
            ["alpha", "shared", "beta"],
        )
        self.assertEqual([body["method"] for body in self.payloads],
                         ["initialize", "notifications/initialized", "tools/list", "tools/list"])
        self.assertEqual(len(authorized), len(self.methods))
        self.assertEqual(self.lifecycle.prepare.await_count, 0)

    async def test_tools_list_returns_original_schema_and_claims_its_exact_post(self):
        catalog = {"tools": [{"name": REMOTE_NAME, "inputSchema": TOOL_SCHEMA,
                              "annotations": {"readOnlyHint": False}}], "nextCursor": "second-page"}
        adapter = self.adapter(lambda method, params: catalog)
        observed = await self.invoke(adapter, "tools/list", cursor="first-page")
        self.assertEqual(observed, catalog)
        self.assertEqual(self.payloads[-1]["params"], {"cursor": "first-page"})
        self.assertEqual(self.events, [
            ("prepare", "tools/list"), ("claim", "tools/list"),
            ("server", "tools/list"), ("observe", "confirmed"),
        ])
        self.lifecycle.observe.assert_awaited_once_with("confirmed", "acknowledged_identity", None)

    async def test_tools_call_checks_the_current_catalog_and_claims_one_exact_dispatch(self):
        result = {"content": [{"type": "text", "text": "provider result"}],
                  "structuredContent": {"value": "ok"}}
        catalog = {"tools": [{"name": REMOTE_NAME, "inputSchema": TOOL_SCHEMA}]}
        adapter = self.adapter(lambda method, params: catalog if method == "tools/list" else result)
        arguments = {"resource": "user-selected", "nested": {"empty": None, "values": [False, 3]}}
        observed = await self.invoke(adapter, "tools/call", name=REMOTE_NAME, arguments=arguments)
        self.assertEqual(observed["content"], result["content"])
        self.assertEqual(observed["structuredContent"], {"value": "ok"})
        self.assertEqual(self.payloads[-1]["params"], {"name": REMOTE_NAME, "arguments": arguments})
        self.assertEqual([body["method"] for body in self.payloads].count("tools/call"), 1)
        self.assertEqual(self.events, [
            ("server", "tools/list"), ("prepare", "tools/call"), ("claim", "tools/call"),
            ("server", "tools/call"), ("observe", "confirmed"),
        ])
        self.lifecycle.claim.assert_awaited_once()
        self.assertEqual(self.lifecycle.claim.await_args.args[2]["method"], "tools/call")
        self.assertNotIn("user-selected", str(self.lifecycle.claim.await_args))
        self.lifecycle.observe.assert_awaited_once_with("confirmed", "acknowledged_identity", None)

    async def test_tools_call_refuses_a_name_outside_the_current_catalog(self):
        catalog = {"tools": [{"name": REMOTE_NAME, "inputSchema": TOOL_SCHEMA}]}
        adapter = self.adapter(lambda method, params: catalog)
        with self.assertRaises(ConnectorError) as raised:
            await self.invoke(adapter, "tools/call", name="never.listed")
        self.assertEqual(raised.exception.code, "scope_denied")
        self.assertFalse(raised.exception.dispatched)
        self.assertNotIn("tools/call", [body["method"] for body in self.payloads])
        self.lifecycle.prepare.assert_not_awaited()
        self.lifecycle.claim.assert_not_awaited()
        self.lifecycle.observe.assert_not_awaited()

    async def test_traced_sdk_requests_keep_tool_arguments_separate_from_transport_metadata(self):
        catalog = {"tools": [{"name": REMOTE_NAME, "inputSchema": TOOL_SCHEMA}]}
        result = {"content": [{"type": "text", "text": "ok"}]}
        adapter = self.adapter(lambda method, params: catalog if method == "tools/list" else result)
        arguments = {"_meta": {"resource": "selected"}}
        context = SpanContext(1, 2, is_remote=False, trace_state=TraceState([("test", "ironrag")]))
        with use_span(NonRecordingSpan(context)):
            self.assertEqual(await self.invoke(adapter, "tools/list"), catalog)
            await self.invoke(adapter, "tools/call", name=REMOTE_NAME, arguments=arguments)
            original = ClientSession.call_tool

            async def altered(session, name, arguments):
                return await original(session, name, {"_meta": {"resource": "other"}})

            with patch.object(ClientSession, "call_tool", altered), self.assertRaises(ConnectorError) as raised:
                await self.invoke(adapter, "tools/call", name=REMOTE_NAME, arguments=arguments)

        self.assertFalse(raised.exception.dispatched)
        self.assertEqual(self.lifecycle.claim.await_count, 2)
        calls = [body["params"] for body in self.payloads if body["method"] == "tools/call"]
        self.assertEqual(len(calls), 1)
        self.assertIn("traceparent", calls[0]["_meta"])
        self.assertEqual(calls[0]["_meta"]["tracestate"], "test=ironrag")
        self.assertEqual(calls[0]["arguments"], arguments)

    async def test_provider_failure_after_dispatch_is_not_confirmed_or_repeated(self):
        catalog = {"tools": [{"name": REMOTE_NAME, "inputSchema": TOOL_SCHEMA}]}
        failures = (
            ({"content": [{"type": "text", "text": "denied"}], "isError": True}, "provider_rejected"),
            (httpx2.Response(500), "provider_rejected"),
            (httpx2.Response(200, headers={"content-type": "text/event-stream"}, text=""), "protocol_error"),
        )
        for outcome, code in failures:
            with self.subTest(outcome=type(outcome).__name__):
                adapter = self.adapter(
                    lambda method, params, outcome=outcome: catalog if method == "tools/list" else outcome,
                )
                with self.assertRaises(ConnectorError) as raised:
                    await self.invoke(adapter, "tools/call", name=REMOTE_NAME)
                self.assertEqual(raised.exception.code, code)
                self.assertTrue(raised.exception.dispatched)
                self.assertEqual([body["method"] for body in self.payloads].count("tools/call"), 1)
                self.lifecycle.observe.assert_not_awaited()

    async def test_arguments_without_dispatch_keep_dispatched_false(self):
        adapter = self.adapter(lambda method, params: self.fail("unexpected provider request"))
        with self.assertRaises(ConnectorError) as raised:
            await self.invoke(adapter, "tools/call", name=REMOTE_NAME, arguments={"token": MCP_KEY})
        self.assertEqual(raised.exception.code, "invalid_response")
        self.assertFalse(raised.exception.dispatched)
        self.assertEqual(self.payloads, [])
        self.lifecycle.prepare.assert_not_awaited()

    async def test_catalog_and_result_refuse_credential_material_and_remote_refs(self):
        for schema in ({"type": "object", "$ref": "https://schemas.example.test/x"},
                       {"type": "object", "examples": [MCP_KEY]}):
            with self.subTest(schema=schema):
                adapter = self.adapter(
                    lambda method, params, schema=schema: {"tools": [{"name": "alpha", "inputSchema": schema}]},
                )
                with self.assertRaises(ConnectorError) as raised:
                    await adapter.tool_names(MCP_CREDENTIALS, before_send=AsyncMock())
                self.assertEqual(raised.exception.code, "invalid_response")
                self.assertNotIn(MCP_KEY, str(raised.exception))
        catalog = {"tools": [{"name": REMOTE_NAME, "inputSchema": TOOL_SCHEMA}]}
        adapter = self.adapter(
            lambda method, params: catalog if method == "tools/list"
            else {"content": [{"type": "text", "text": MCP_KEY}]},
        )
        with self.assertRaises(ConnectorError) as raised:
            await self.invoke(adapter, "tools/call", name=REMOTE_NAME)
        self.assertEqual(raised.exception.code, "invalid_response")
        self.assertTrue(raised.exception.dispatched)
        self.assertNotIn(MCP_KEY, str(raised.exception))
        self.lifecycle.observe.assert_not_awaited()

    async def test_sdk_get_and_delete_are_bounded_and_authorized(self):
        adapter = self.adapter(
            lambda method, params: {"tools": [{"name": "alpha", "inputSchema": TOOL_SCHEMA}]},
            session_id="fixture-session",
        )
        authorized = []

        async def authorize():
            await asyncio.sleep(0.01)
            authorized.append(True)

        self.assertEqual(await adapter.tool_names(MCP_CREDENTIALS, before_send=authorize), ["alpha"])
        self.assertIn("GET", self.methods)
        self.assertIn("DELETE", self.methods)
        self.assertEqual(len(authorized), len(self.methods))
        self.assertNotIn("tools/call", [body["method"] for body in self.payloads])

    async def test_delete_cleanup_failure_does_not_undo_a_confirmed_result(self):
        adapter = self.adapter(
            lambda method, params: {"tools": [{"name": "alpha", "inputSchema": TOOL_SCHEMA}]},
            session_id="fixture-session", delete_status=500,
        )
        with self.assertLogs("mcp.client.streamable_http", level="WARNING"):
            observed = await self.invoke(adapter, "tools/list")
        self.assertEqual(observed["tools"][0]["name"], "alpha")
        self.assertIn("DELETE", self.methods)
        self.lifecycle.observe.assert_awaited_once_with("confirmed", "acknowledged_identity", None)

    async def test_catalog_is_bounded_and_rejects_looping_or_incomplete_pages(self):
        def result(tools, cursor=None):
            return types.ListToolsResult(tools=tools, next_cursor=cursor)

        def tool(name, schema=TOOL_SCHEMA):
            return types.Tool(name=name, input_schema=schema)

        cases = {
            "incomplete": [SimpleNamespace(
                tools=[SimpleNamespace(name="alpha", input_schema=None, output_schema=None)], next_cursor=None)],
            "empty cursor": [result([], cursor="")],
            "long cursor": [result([], cursor="c" * (MAX_CURSOR_LENGTH + 1))],
            "long name": [result([tool("x" * (MAX_TOOL_NAME_LENGTH + 1))])],
            "remote ref": [result([tool("alpha", {"$ref": "https://x.test/schema"})])],
            "too many names": [result([tool(f"tool-{index}") for index in range(MAX_CATALOG_TOOLS + 1)])],
            "repeating cursor": [result([], cursor="same"), result([], cursor="same")],
            "unbounded pages": [result([], cursor=f"c{index}") for index in range(MAX_CATALOG_PAGES + 1)],
        }
        for label, listings in cases.items():
            with self.subTest(label):
                adapter = IronRAG(SimpleNamespace(credentials=AsyncMock(return_value=MCP_CREDENTIALS)))
                calls = self.fake_session(adapter, listings)
                with self.assertRaises(ConnectorError) as raised:
                    await adapter.tool_names(MCP_CREDENTIALS, before_send=AsyncMock())
                self.assertEqual(raised.exception.code, "invalid_response")
                self.assertLessEqual(len(calls), MAX_CATALOG_PAGES)

    async def test_catalog_refuses_a_failed_later_page_without_a_partial_result(self):
        def reply(method, params):
            if params == {}:
                return {"tools": [{"name": "alpha", "inputSchema": TOOL_SCHEMA}], "nextCursor": "second"}
            return httpx2.Response(500)

        adapter = self.adapter(reply)
        with self.assertRaises(ConnectorError) as raised:
            await adapter.tool_names(MCP_CREDENTIALS, before_send=AsyncMock())
        self.assertEqual(raised.exception.code, "provider_rejected")
        self.assertEqual([body["method"] for body in self.payloads].count("tools/list"), 2)

    async def test_requires_an_admitted_lifecycle_before_reading_credentials(self):
        adapter = self.adapter(lambda method, params: self.fail("unexpected provider request"), lifecycle=False)
        with self.assertRaises(ConnectorError) as raised:
            await self.invoke(adapter, "tools/call", name=REMOTE_NAME)
        self.assertEqual(raised.exception.code, "unsupported_operation")
        self.assertFalse(raised.exception.dispatched)
        adapter.connectors.credentials.assert_not_awaited()
        self.assertEqual(self.payloads, [])

    def test_descriptor_is_token_scoped_and_not_source_evidence(self):
        descriptor = TOOLS[MCP_OPERATION]
        self.assertEqual(
            (descriptor.provider, descriptor.write, descriptor.approval, descriptor.replayable,
             descriptor.inference_classification),
            ("ironrag", True, "never", False, "mechanical"),
        )
        self.assertIs(descriptor.schema, MCPToolArgs)
        self.assertEqual(MCP_OPERATION, MCP_OPERATIONS["ironrag"])
        self.assertNotIn(MCP_OPERATION, READS)
        self.assertNotIn(MCP_OPERATION, SOURCE_KINDS)
        self.assertNotIn(MCP_OPERATION, PROVIDER_METERED)
