"""Bounded Streamable HTTP transport for Google MCP Toolbox."""

import asyncio
import json
import unittest
from unittest.mock import patch

import httpx2
from app.connector_errors import ConnectorError
from app.toolbox_models import RemoteSource, RemoteTool
from app.toolbox_remote import (
    MAX_RESPONSE_BYTES,
    MAX_RESULT_BYTES,
    PROTOCOL_VERSION,
    catalog,
    invoke,
)
from pydantic import SecretStr

ENDPOINT = "https://toolbox.example.test/prefix/mcp/analytics"
TOKEN = "fixture-toolbox-token"
SOURCE = RemoteSource(base_url="https://toolbox.example.test/prefix", toolset="analytics", token=SecretStr(TOKEN))
SCHEMA = {
    "type": "object",
    "properties": {
        "table": {"type": "string", "description": "Exact table name"},
        "limit": {"type": "integer", "minimum": 1, "maximum": 50},
    },
    "required": ["table"],
    "additionalProperties": False,
}
TOOL = RemoteTool(name="list_tables", description="List table rows.", input_schema=SCHEMA, read_only=False)
REAL_ASYNC_CLIENT = httpx2.AsyncClient


def _json_rpc(request, result, *, status=200, headers=None):
    body = json.loads(request.content)
    merged = {"Content-Type": "application/json"}
    if headers:
        merged.update(headers)
    return httpx2.Response(
        status, json={"jsonrpc": "2.0", "id": body.get("id"), "result": result}, headers=merged,
    )


def _sse_message(messages):
    return "".join(
        f"event: message\ndata: {json.dumps(message, ensure_ascii=False)}\n\n"
        for message in messages
    ).encode("utf-8")


def _initialize_result(**overrides):
    result = {
        "protocolVersion": PROTOCOL_VERSION,
        "capabilities": {"tools": {"listChanged": False}},
        "serverInfo": {"name": "Toolbox", "version": "1.20.0"},
    }
    result.update(overrides)
    return result


class ToolboxRemoteTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.calls = []

    def adapt(self, handler):
        options = {}

        def factory(**kwargs):
            options.update(kwargs)
            kwargs.pop("transport", None)
            return REAL_ASYNC_CLIENT(transport=httpx2.MockTransport(handler), **kwargs)

        patcher = patch("app.toolbox_remote.httpx2.AsyncClient", side_effect=factory)
        patcher.start()
        self.addCleanup(patcher.stop)
        return options

    def record(self, request):
        body = json.loads(request.content)
        self.calls.append((request, body))
        return body

    def assert_secret_not_exposed(self, error):
        self.assertNotIn(TOKEN, str(error))
        self.assertNotIn(TOKEN, repr(error.receipt()))
        self.assertNotIn("raw-provider-body", str(error))
        self.assertNotIn("raw-provider-body", repr(error.receipt()))

    async def test_source_rejects_unusable_bearer_tokens_without_network(self):
        with patch("app.toolbox_remote.httpx2.AsyncClient", side_effect=AssertionError("network")):
            for token in ["oauth", "bad token", "bad\nheader", "é"]:
                with self.subTest(token=token):
                    source = RemoteSource(base_url="https://toolbox.example.test", toolset="analytics",
                                          token=SecretStr(token))
                    with self.assertRaises(ConnectorError) as raised:
                        await catalog(source)
                    self.assertEqual(raised.exception.code, "invalid_configuration")
                    self.assertFalse(raised.exception.dispatched)
                    self.assertNotIn(token, str(raised.exception))
            with self.assertRaises(ConnectorError) as raised:
                await catalog(object())
            self.assertEqual(raised.exception.code, "invalid_configuration")

    async def test_catalog_handshake_paginates_and_classifies_all_tools(self):
        schema = {"type": "object", "properties": {"schema": {"type": "string"}}, "required": ["schema"]}
        state = {"list_calls": 0}

        def handler(request):
            self.assertEqual(str(request.url), ENDPOINT)
            self.assertEqual(request.method, "POST")
            self.assertEqual(request.headers["Authorization"], f"Bearer {TOKEN}")
            self.assertEqual(request.headers["Content-Type"], "application/json")
            self.assertEqual(request.headers["Accept"], "application/json, text/event-stream")
            self.assertEqual(request.headers["Accept-Encoding"], "identity")
            self.assertEqual(request.headers["MCP-Protocol-Version"], PROTOCOL_VERSION)
            self.assertNotIn(TOKEN, request.content.decode())
            body = self.record(request)
            method = body["method"]
            if method == "initialize":
                self.assertEqual(body["params"]["protocolVersion"], PROTOCOL_VERSION)
                self.assertEqual(body["params"]["capabilities"], {})
                self.assertEqual(body["params"]["clientInfo"]["name"], "taskonaut")
                return _json_rpc(request, _initialize_result(), headers={"Mcp-Session-Id": "session-123"})
            self.assertEqual(request.headers["Mcp-Session-Id"], "session-123")
            if method == "notifications/initialized":
                self.assertNotIn("id", body)
                return httpx2.Response(202)
            self.assertEqual(method, "tools/list")
            state["list_calls"] += 1
            if state["list_calls"] == 1:
                self.assertEqual(body["params"], {})
                return _json_rpc(request, {
                    "tools": [
                        {"name": "list_tables", "description": "List schemas", "inputSchema": schema,
                         "annotations": {"readOnlyHint": True}},
                        {"name": "write_row", "inputSchema": schema,
                         "annotations": {"readOnlyHint": False}},
                        {"name": "unannotated", "inputSchema": schema},
                        {"name": "truthy_hint", "inputSchema": schema,
                         "annotations": {"readOnlyHint": 1}},
                        {"name": "execute_sql", "description": "Arbitrary SQL", "inputSchema": schema,
                         "annotations": {"readOnlyHint": True}},
                        {"name": "postgres-execute-sql", "inputSchema": schema,
                         "annotations": {"readOnlyHint": True}},
                        {"name": "custom", "inputSchema": {"type": "object", "properties": {"statement": {"type": "string"}}},
                         "annotations": {"readOnlyHint": True}},
                    ],
                    "nextCursor": "page-2",
                })
            self.assertEqual(body["params"], {"cursor": "page-2"})
            return _json_rpc(request, {
                "tools": [{"name": "get_table", "description": "Read table metadata",
                           "inputSchema": schema, "annotations": {"readOnlyHint": True}}],
            })

        options = self.adapt(handler)
        tools = await catalog(SOURCE)
        self.assertEqual(options["follow_redirects"], False)
        self.assertEqual(options["trust_env"], False)
        self.assertEqual([tool.name for tool in tools], [
            "list_tables", "write_row", "unannotated", "truthy_hint", "execute_sql",
            "postgres-execute-sql", "custom", "get_table",
        ])
        self.assertFalse(any(tool.read_only for tool in tools))
        self.assertEqual(tools[0].description, "List schemas")
        self.assertEqual(tools[0].input_schema, schema)
        self.assertEqual(tools[1].input_schema, schema)
        self.assertEqual([body["method"] for _, body in self.calls],
                         ["initialize", "notifications/initialized", "tools/list", "tools/list"])

    async def test_catalog_accepts_sse_responses_and_ignores_notifications(self):
        def handler(request):
            body = self.record(request)
            if body["method"] == "initialize":
                return _json_rpc(request, _initialize_result())
            if body["method"] == "notifications/initialized":
                return httpx2.Response(202)
            payload = _sse_message([
                {"jsonrpc": "2.0", "method": "notifications/message", "params": {"level": "info"}},
                {"jsonrpc": "2.0", "id": body["id"], "result": {
                    "tools": [{"name": "list_tables", "description": "Read", "inputSchema": SCHEMA,
                               "annotations": {"readOnlyHint": True}}],
                }},
            ])
            return httpx2.Response(200, content=payload,
                                   headers={"Content-Type": "text/event-stream; charset=utf-8"})

        self.adapt(handler)
        tools = await catalog(SOURCE)
        self.assertEqual([tool.name for tool in tools], ["list_tables"])
        self.assertEqual(tools[0].description, "Read")

    async def test_invoke_rechecks_schema_validates_arguments_and_returns_bounded_result(self):
        result = {"content": [{"type": "text", "text": '{"rows":1}'}], "structuredContent": {"rows": 1}}

        def handler(request):
            body = self.record(request)
            if body["method"] == "initialize":
                return _json_rpc(request, _initialize_result())
            if body["method"] == "notifications/initialized":
                return httpx2.Response(202)
            if body["method"] == "tools/list":
                return _json_rpc(request, {"tools": [{
                    "name": "list_tables", "description": "List table rows.",
                    "inputSchema": SCHEMA, "annotations": {"readOnlyHint": True},
                }]})
            self.assertEqual(body["method"], "tools/call")
            self.assertEqual(body["params"], {"name": "list_tables", "arguments": {"table": "public.users", "limit": 5}})
            return _json_rpc(request, result)

        self.adapt(handler)
        observed = await invoke(SOURCE, TOOL, {"table": "public.users", "limit": 5})
        self.assertEqual(observed, result)
        self.assertEqual([body["method"] for _, body in self.calls],
                         ["initialize", "notifications/initialized", "tools/list", "tools/call"])
        self.assertEqual([body["method"] for _, body in self.calls].count("tools/call"), 1)

    async def test_invoke_rejects_invalid_arguments_before_any_network_request(self):
        with patch("app.toolbox_remote.httpx2.AsyncClient", side_effect=AssertionError("network")):
            for arguments in [
                {"limit": 5},
                {"table": "users", "limit": "5"},
                {"table": "users", "extra": "value"},
                {"table": "users", "limit": 0},
                {"table": "users", "limit": True},
            ]:
                with self.subTest(arguments=arguments):
                    with self.assertRaises(ConnectorError) as raised:
                        await invoke(SOURCE, TOOL, arguments)
                    self.assertEqual(raised.exception.code, "invalid_arguments")
                    self.assertFalse(raised.exception.dispatched)

    async def test_invoke_rejects_changed_schema_or_missing_tool_before_calling_tool(self):
        changed_schema = {
            **SCHEMA,
            "properties": {**SCHEMA["properties"], "secret": {"type": "string"}},
        }

        def serve(current_tools):
            def handler(request):
                body = self.record(request)
                if body["method"] == "initialize":
                    return _json_rpc(request, _initialize_result())
                if body["method"] == "notifications/initialized":
                    return httpx2.Response(202)
                if body["method"] == "tools/list":
                    return _json_rpc(request, {"tools": current_tools})
                raise AssertionError("tools/call must not be sent")

            return handler

        cases = [
            ("changed", [{"name": "list_tables", "inputSchema": changed_schema,
                          "annotations": {"readOnlyHint": True}}]),
            ("missing", []),
        ]
        for label, current_tools in cases:
            with self.subTest(case=label):
                self.calls = []
                self.adapt(serve(current_tools))
                with self.assertRaises(ConnectorError) as raised:
                    await invoke(SOURCE, TOOL, {"table": "public.users"})
                self.assertEqual(raised.exception.code, "scope_denied")
                self.assertFalse(raised.exception.dispatched)
                self.assertNotIn("tools/call", [body["method"] for _, body in self.calls])

    async def test_invoke_allows_unannotated_sql_write_and_calls_callback_once(self):
        tool = RemoteTool(name="execute_sql", description="SQL", read_only=False, input_schema={
            "type": "object", "properties": {"sql": {"type": "string"}}, "required": ["sql"],
        })
        events = []

        def handler(request):
            body = self.record(request)
            events.append(body["method"])
            if body["method"] == "initialize":
                return _json_rpc(request, _initialize_result())
            if body["method"] == "notifications/initialized":
                return httpx2.Response(202)
            if body["method"] == "tools/list":
                return _json_rpc(request, {"tools": [{"name": tool.name, "inputSchema": tool.input_schema}]})
            self.assertEqual(body["params"], {"name": "execute_sql", "arguments": {"sql": "UPDATE t SET x=1"}})
            return _json_rpc(request, {"content": [{"type": "text", "text": "ok"}]})

        async def before_call():
            events.append("before_call")

        self.adapt(handler)
        await invoke(SOURCE, tool, {"sql": "UPDATE t SET x=1"}, before_call=before_call)
        self.assertEqual(events, ["initialize", "notifications/initialized", "tools/list", "before_call", "tools/call"])

    async def test_callback_failure_is_not_a_dispatch(self):
        def handler(request):
            body = self.record(request)
            if body["method"] == "initialize":
                return _json_rpc(request, _initialize_result())
            if body["method"] == "notifications/initialized":
                return httpx2.Response(202)
            if body["method"] == "tools/list":
                return _json_rpc(request, {"tools": [{
                    "name": TOOL.name, "inputSchema": SCHEMA, "annotations": {"readOnlyHint": True},
                }]})
            raise AssertionError("tools/call must not be sent")

        failure = ConnectorError("callback failed", dispatched=True)

        async def before_call():
            raise failure

        self.adapt(handler)
        with self.assertRaises(ConnectorError) as raised:
            await invoke(SOURCE, TOOL, {"table": "users"}, before_call=before_call)
        self.assertIs(raised.exception, failure)
        self.assertFalse(raised.exception.dispatched)
        self.assertNotIn("tools/call", [body["method"] for _, body in self.calls])

    async def test_discovery_failure_before_call_is_not_dispatched(self):
        def handler(request):
            body = self.record(request)
            if body["method"] == "initialize":
                return _json_rpc(request, _initialize_result())
            if body["method"] == "notifications/initialized":
                return httpx2.Response(202)
            return httpx2.Response(500)

        self.adapt(handler)
        with self.assertRaises(ConnectorError) as raised:
            await invoke(SOURCE, TOOL, {"table": "users"})
        self.assertFalse(raised.exception.dispatched)

    async def test_call_failure_after_send_is_dispatched_once(self):
        def handler(request):
            body = self.record(request)
            if body["method"] == "initialize":
                return _json_rpc(request, _initialize_result())
            if body["method"] == "notifications/initialized":
                return httpx2.Response(202)
            if body["method"] == "tools/list":
                return _json_rpc(request, {"tools": [{
                    "name": TOOL.name, "inputSchema": SCHEMA, "annotations": {"readOnlyHint": True},
                }]})
            raise httpx2.ReadTimeout("response lost", request=request)

        self.adapt(handler)
        with self.assertRaises(ConnectorError) as raised:
            await invoke(SOURCE, TOOL, {"table": "users"})
        self.assertTrue(raised.exception.dispatched)
        self.assertEqual([body["method"] for _, body in self.calls].count("tools/call"), 1)

    async def test_redirects_are_rejected_without_following_or_echoing_body(self):
        def handler(request):
            return httpx2.Response(
                302, content=b"raw-provider-body",
                headers={"Location": "https://evil.example.test/mcp", "Content-Type": "text/plain"},
            )

        options = self.adapt(handler)
        with self.assertRaises(ConnectorError) as raised:
            await catalog(SOURCE)
        self.assertEqual(raised.exception.code, "provider_rejected")
        self.assertEqual(raised.exception.status_code, 302)
        self.assertFalse(raised.exception.retryable)
        self.assertEqual(options["follow_redirects"], False)
        self.assertEqual(options["trust_env"], False)
        self.assert_secret_not_exposed(raised.exception)

    async def test_http_auth_rpc_and_tool_errors_do_not_leak_provider_payloads(self):
        def unauthorized(request):
            return httpx2.Response(401, content=b"raw-provider-body",
                                   headers={"Content-Type": "application/json"})

        self.adapt(unauthorized)
        with self.assertRaises(ConnectorError) as raised:
            await catalog(SOURCE)
        self.assertEqual(raised.exception.code, "access_denied")
        self.assertTrue(raised.exception.rejected)
        self.assert_secret_not_exposed(raised.exception)

        def rpc_error(request):
            body = self.record(request)
            return httpx2.Response(
                200, headers={"Content-Type": "application/json"},
                content=json.dumps({
                    "jsonrpc": "2.0", "id": body["id"],
                    "error": {"code": -32603, "message": "raw-provider-body"},
                }).encode(),
            )

        self.adapt(rpc_error)
        with self.assertRaises(ConnectorError) as raised:
            await catalog(SOURCE)
        self.assertEqual(raised.exception.code, "provider_rejected")
        self.assert_secret_not_exposed(raised.exception)

        def tool_error(request):
            body = self.record(request)
            if body["method"] == "initialize":
                return _json_rpc(request, _initialize_result())
            if body["method"] == "notifications/initialized":
                return httpx2.Response(202)
            if body["method"] == "tools/list":
                return _json_rpc(request, {"tools": [{
                    "name": "list_tables", "inputSchema": SCHEMA,
                    "annotations": {"readOnlyHint": True},
                }]})
            return _json_rpc(request, {
                "content": [{"type": "text", "text": "raw-provider-body"}],
                "isError": True,
            })

        self.adapt(tool_error)
        with self.assertRaises(ConnectorError) as raised:
            await invoke(SOURCE, TOOL, {"table": "public.users"})
        self.assertEqual(raised.exception.code, "provider_rejected")
        self.assert_secret_not_exposed(raised.exception)
        self.assertEqual([body["method"] for _, body in self.calls].count("tools/call"), 1)

    async def test_credentials_echoed_by_provider_are_rejected(self):
        def echo(request):
            return _json_rpc(request, _initialize_result(serverInfo={"name": TOKEN}))

        self.adapt(echo)
        with self.assertRaises(ConnectorError) as raised:
            await catalog(SOURCE)
        self.assertEqual(raised.exception.code, "invalid_response")
        self.assertNotIn(TOKEN, str(raised.exception))
        self.assertNotIn(TOKEN, repr(raised.exception.receipt()))

    async def test_protocol_version_and_response_shape_are_checked(self):
        def old_protocol(request):
            return _json_rpc(request, _initialize_result(protocolVersion="2024-11-05"))

        self.adapt(old_protocol)
        with self.assertRaises(ConnectorError) as raised:
            await catalog(SOURCE)
        self.assertEqual(raised.exception.code, "protocol_error")

        def malformed(request):
            return httpx2.Response(200, content=b"{not-json",
                                   headers={"Content-Type": "application/json"})

        self.adapt(malformed)
        with self.assertRaises(ConnectorError) as raised:
            await catalog(SOURCE)
        self.assertEqual(raised.exception.code, "invalid_response")

        def wrong_type(request):
            return httpx2.Response(200, content=b"{}", headers={"Content-Type": "text/plain"})

        self.adapt(wrong_type)
        with self.assertRaises(ConnectorError) as raised:
            await catalog(SOURCE)
        self.assertEqual(raised.exception.code, "invalid_response")

    async def test_unsafe_or_invalid_schemas_are_rejected_before_validation(self):
        def serve(schema):
            def handler(request):
                body = self.record(request)
                if body["method"] == "initialize":
                    return _json_rpc(request, _initialize_result())
                if body["method"] == "notifications/initialized":
                    return httpx2.Response(202)
                return _json_rpc(request, {"tools": [{
                    "name": "list_tables", "inputSchema": schema,
                    "annotations": {"readOnlyHint": True},
                }]})

            return handler

        schemas = [
            {"type": "object", "properties": {"x": {"$ref": "https://evil.example.test/schema.json"}}},
            {"type": "object", "properties": {"x": {"type": "string", "pattern": "^a+$"}}},
            {"type": "object", "properties": {"x": {"type": "not-a-type"}}},
        ]
        for schema in schemas:
            with self.subTest(schema=schema):
                self.adapt(serve(schema))
                with self.assertRaises(ConnectorError) as raised:
                    await catalog(SOURCE)
                self.assertEqual(raised.exception.code, "invalid_response")

    async def test_repeated_cursor_and_oversized_responses_are_rejected(self):
        def repeated_cursor(request):
            body = self.record(request)
            if body["method"] == "initialize":
                return _json_rpc(request, _initialize_result())
            if body["method"] == "notifications/initialized":
                return httpx2.Response(202)
            return _json_rpc(request, {"tools": [], "nextCursor": "same"})

        self.adapt(repeated_cursor)
        with self.assertRaises(ConnectorError) as raised:
            await catalog(SOURCE)
        self.assertEqual(raised.exception.code, "invalid_response")
        self.assertEqual(sum(body["method"] == "tools/list" for _, body in self.calls), 2)

        def oversized(request):
            body = self.record(request)
            if body["method"] == "initialize":
                return _json_rpc(request, _initialize_result())
            if body["method"] == "notifications/initialized":
                return httpx2.Response(202)
            return httpx2.Response(
                200, content=b"x" * (MAX_RESPONSE_BYTES + 1),
                headers={"Content-Type": "application/json"},
            )

        self.adapt(oversized)
        with self.assertRaises(ConnectorError) as raised:
            await catalog(SOURCE)
        self.assertEqual(raised.exception.code, "response_too_large")

    async def test_tool_result_size_limit_is_enforced(self):
        large = "x" * (MAX_RESULT_BYTES + 100)

        def handler(request):
            body = self.record(request)
            if body["method"] == "initialize":
                return _json_rpc(request, _initialize_result())
            if body["method"] == "notifications/initialized":
                return httpx2.Response(202)
            if body["method"] == "tools/list":
                return _json_rpc(request, {"tools": [{
                    "name": "list_tables", "inputSchema": SCHEMA,
                    "annotations": {"readOnlyHint": True},
                }]})
            return _json_rpc(request, {"content": [{"type": "text", "text": large}]})

        self.adapt(handler)
        with self.assertRaises(ConnectorError) as raised:
            await invoke(SOURCE, TOOL, {"table": "public.users"})
        self.assertEqual(raised.exception.code, "response_too_large")

    async def test_timeout_is_reported_as_connector_error(self):
        class SlowTransport(httpx2.AsyncBaseTransport):
            async def handle_async_request(self, request):
                await asyncio.sleep(0.2)
                return httpx2.Response(200, json={"jsonrpc": "2.0", "id": "late", "result": {}},
                                       headers={"Content-Type": "application/json"})

        patcher = patch(
            "app.toolbox_remote.httpx2.AsyncClient",
            side_effect=lambda **kwargs: REAL_ASYNC_CLIENT(transport=SlowTransport(), **kwargs),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        with (patch("app.toolbox_remote.OPERATION_TIMEOUT_SECONDS", 0.01),
              self.assertRaises(ConnectorError) as raised):
            await catalog(SOURCE)
        self.assertEqual(raised.exception.code, "timeout")
        self.assertFalse(raised.exception.dispatched)
        self.assertNotIn(TOKEN, str(raised.exception))
