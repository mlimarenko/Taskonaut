"""GlitchTip provider contract at its onboarding, MCP, capture and PKCE boundaries."""

import base64
import hashlib
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit

import httpx2
from app import glitchtip
from app.connector_errors import ConnectorError
from app.connectors import Connectors
from app.glitchtip import (
    OPERATION,
    PROTOCOL_VERSION,
    READ_TOOL,
    GlitchTip,
    glitchtip_connection,
    pkce_challenge,
    pkce_verifier,
    source_capture,
)

BASE = "https://glitchtip.example.test/mcp"
SECRET = "synthetic-hmac-key"
TOKEN = "synthetic-read-grant"
INSTANCE = "synthetic-instance"


def credentials(**overrides):
    value = {"base_url": BASE, "token": TOKEN, "project_refs": ["acme/web"]}
    value.update(overrides)
    return value


def group(**overrides):
    value = {
        "id": "42",
        "project": "web",
        "level": "error",
        "status": "unresolved",
        "count": 3,
        "first_seen": "2026-01-01T00:00:00Z",
        "last_seen": "2026-01-02T00:00:00Z",
    }
    value.update(overrides)
    return value


DEFAULT_PROPERTIES = {
    "organization_slug": {"type": "string"},
    "project_slug": {"anyOf": [{"type": "string"}, {"type": "null"}]},
    "group_id": {"anyOf": [{"type": "string"}, {"type": "null"}]},
    "limit": {"type": "integer"},
}


def mcp_tool(*, name=READ_TOOL, read_only=True, properties=None, schema=None):
    annotations = None if read_only is None else SimpleNamespace(read_only_hint=read_only)
    if properties is None:
        props = dict(DEFAULT_PROPERTIES)
    elif isinstance(properties, dict):
        props = dict(properties)
    else:
        props = {key: DEFAULT_PROPERTIES.get(key, {"type": "string"}) for key in properties}
    value = {"type": "object", "properties": props, "required": ["organization_slug"],
             "additionalProperties": False}
    if schema:
        value.update(schema)
    return SimpleNamespace(name=name, annotations=annotations, input_schema=value)


class GlitchTipConnectionTests(unittest.TestCase):
    def test_rejects_non_https_non_mcp_query_fragment_and_credentials(self):
        rejected = [
            credentials(base_url="http://glitchtip.example.test/mcp"),
            credentials(base_url="https://glitchtip.example.test/api"),
            credentials(base_url="https://glitchtip.example.test/mcp?tenant=acme"),
            credentials(base_url="https://glitchtip.example.test/mcp#frag"),
            credentials(project_refs=["acme"]),
            credentials(project_refs=["acme/web/extra"]),
            credentials(project_refs=["Acme/Web"]),
            credentials(project_refs=["acme/web", "acme/web"]),
            credentials(token="read grant"),
            credentials(token="read\tgrant"),
        ]
        for value in rejected:
            with self.subTest(value=value):
                with self.assertRaises(ConnectorError) as caught:
                    glitchtip_connection(value)
                self.assertEqual(caught.exception.code, "invalid_configuration")
                self.assertIs(caught.exception.dispatched, False)

    def test_accepts_one_mcp_endpoint_with_zero_or_more_projects(self):
        empty = glitchtip_connection(credentials(project_refs=[]))
        self.assertEqual((empty.base_url, empty.project_refs),
                         ("https://glitchtip.example.test/mcp", ()))
        selected = glitchtip_connection(credentials(project_refs=["acme/web", "acme/api"]))
        self.assertEqual(selected.base_url, BASE)
        self.assertEqual(selected.project_refs, ("acme/api", "acme/web"))
        self.assertEqual(selected.token, TOKEN)
        self.assertEqual(selected.kind, "oauth")

    def test_narrowed_refuses_a_project_outside_the_configured_set(self):
        connection = glitchtip_connection(credentials(project_refs=["acme/api", "acme/web"]))
        narrowed = connection.narrowed(["acme/web"])
        self.assertEqual(narrowed.project_refs, ("acme/web",))
        with self.assertRaises(ConnectorError) as caught:
            connection.narrowed(["other/site"])
        self.assertEqual(caught.exception.code, "scope_denied")
        self.assertIs(caught.exception.dispatched, False)


class GlitchTipMcpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tools = [mcp_tool()]
        self.payload = {"result": [group()]}
        self.calls = []
        self.credentials = credentials()

        async def initialize():
            return SimpleNamespace(protocol_version=PROTOCOL_VERSION)

        async def list_tools():
            return SimpleNamespace(tools=list(self.tools), next_cursor=None)

        async def call_tool(name, arguments):
            self.calls.append((name, dict(arguments)))
            return SimpleNamespace(is_error=False, structured_content=self.payload)

        session = SimpleNamespace(initialize=initialize, list_tools=list_tools, call_tool=call_tool)
        self.session = session

        class SessionContext:
            async def __aenter__(_):
                return session

            async def __aexit__(_, *exc):
                return False

        class StreamContext:
            async def __aenter__(self):
                return (object(), object(), object())

            async def __aexit__(self, *exc):
                return False

        for name, target in (("streamable_http_client", lambda *args, **kwargs: StreamContext()),
                             ("ClientSession", lambda *args, **kwargs: SessionContext())):
            patcher = patch.object(glitchtip, name, target)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.adapter = GlitchTip(SimpleNamespace(credentials=AsyncMock(return_value=self.credentials)))

    async def test_verify_requires_the_single_read_only_tool_catalog(self):
        self.credentials = credentials(project_refs=["acme/api", "acme/web"])
        label = await self.adapter.verify(self.credentials)
        self.assertEqual(label, "GlitchTip error groups: acme/api, acme/web")
        self.assertEqual(self.calls, [
            (READ_TOOL, {"limit": 1, "organization_slug": "acme", "project_slug": "api"}),
            (READ_TOOL, {"limit": 1, "organization_slug": "acme", "project_slug": "web"}),
        ])

    async def test_verify_fails_closed_on_a_changed_tool_catalog(self):
        cases = [
            ("second tool", [mcp_tool(), mcp_tool(name="list_events")], "scope_denied"),
            ("missing readOnlyHint", [mcp_tool(read_only=None)], "scope_denied"),
            ("missing readOnlyHint false", [mcp_tool(read_only=False)], "scope_denied"),
            ("extra input property",
             [mcp_tool(properties=("organization_slug", "project_slug", "group_id", "limit", "query"))],
             "protocol_error"),
            ("changed property type",
             [mcp_tool(properties={**DEFAULT_PROPERTIES,
                                   "organization_slug": {"type": "array"},
                                   "limit": {"type": "string"}})],
             "protocol_error"),
            ("open object schema",
             [mcp_tool(schema={"additionalProperties": True})],
             "protocol_error"),
            ("ref indirection",
             [mcp_tool(properties={**DEFAULT_PROPERTIES,
                                   "organization_slug": {"$ref": "#/definitions/slug"}})],
             "protocol_error"),
        ]
        for label, tools, code in cases:
            with self.subTest(label):
                self.tools = tools
                self.calls = []
                with self.assertRaises(ConnectorError) as caught:
                    await self.adapter.verify(self.credentials)
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(self.calls, [])

    async def test_call_pins_the_grant_project_and_returns_aggregate_groups(self):
        result = await self.adapter.call(OPERATION, {"limit": 5, "group_id": "42"}, instance_id=INSTANCE)
        self.assertEqual(self.calls, [
            (READ_TOOL, {"limit": 5, "group_id": "42", "organization_slug": "acme", "project_slug": "web"}),
        ])
        self.assertEqual(result["data"]["groups"], [group()])
        self.assertEqual(result["data"]["project"], "acme/web")
        self.assertEqual(result["scope"]["project"], "acme/web")
        self.assertIsNone(result["coverage"]["has_more"])
        self.assertNotIn(TOKEN, repr(result))

    async def test_call_fails_closed_on_an_unexpected_group_contract(self):
        cases = [
            ("extra field", {**group(), "message": "synthetic event text"}),
            ("wrong project", group(project="api")),
            ("bad id", group(id="abc")),
            ("zero id", group(id="0")),
        ]
        for label, value in cases:
            with self.subTest(label):
                self.payload = {"result": [value]}
                with self.assertRaises(ConnectorError) as caught:
                    await self.adapter.call(OPERATION, {"limit": 5}, instance_id=INSTANCE)
                self.assertEqual(caught.exception.code, "invalid_response")

    async def test_source_capture_exposes_only_aggregate_scope(self):
        self.payload = {"result": [group(), group(id="43", last_seen="2026-01-03T00:00:00Z")]}
        result = await self.adapter.call(OPERATION, {"limit": 5}, instance_id=INSTANCE)
        _, description = source_capture(OPERATION, result)
        self.assertEqual(description["observed_scope"], {
            "project": "acme/web",
            "groups": [{"project": "web", "group_id": "42"}, {"project": "web", "group_id": "43"}],
        })
        self.assertEqual(set(description["observed_scope"]["groups"][0]), {"project", "group_id"})
        self.assertEqual(description["source_completeness"], "unknown")
        self.assertEqual(description["source_revision"], "2026-01-03T00:00:00Z")
        self.assertEqual(description["source_coordinates"], {})
        self.assertEqual(set(description), {"observed_scope", "source_revision", "source_coordinates",
                                            "readability", "source_completeness"})
        for field in ("message", "event_id", "culprit", "metadata", "tags", "entries", "breadcrumbs"):
            self.assertNotIn(field, description)


class GlitchTipOAuthTests(unittest.IsolatedAsyncioTestCase):
    async def test_verification_uses_the_exact_oauth_resource(self):
        requests = []
        client = httpx2.AsyncClient

        def provider(request):
            requests.append((request.method, str(request.url)))
            if str(request.url) != BASE:
                return httpx2.Response(404)
            message = json.loads(request.content)
            if message["method"] == "notifications/initialized":
                return httpx2.Response(202)
            result = {
                "initialize": {
                    "protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}},
                    "serverInfo": {"name": "glitchtip", "version": "test"},
                },
                "tools/list": {"tools": [{
                    "name": READ_TOOL, "inputSchema": mcp_tool().input_schema, "annotations": {"readOnlyHint": True},
                }]},
            }[message["method"]]
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

        def mock_egress(*, transport=None, **kwargs):
            return client(transport=transport if transport is not None else httpx2.MockTransport(provider), **kwargs)

        try:
            with patch.object(httpx2, "AsyncClient", mock_egress):
                label = await GlitchTip(None).verify(credentials(project_refs=[]))
        except ConnectorError as error:
            self.fail(f"MCP verification failed after requests {requests}: {error}")
        self.assertEqual(label, "GlitchTip MCP · read-only error groups")
        self.assertEqual(requests, [("POST", BASE)] * 3)

    def connectors(self):
        instance = object.__new__(Connectors)
        instance.settings = SimpleNamespace(glitchtip_client_id="taskonaut-client",
                                            glitchtip_mcp_url=BASE,
                                            public_url="http://localhost:8000")
        instance.security = SimpleNamespace(secret=SECRET)
        return instance

    def test_pkce_verifier_is_deterministic_and_challenge_is_s256(self):
        first = pkce_verifier(SECRET, "state-a")
        self.assertEqual(first, pkce_verifier(SECRET, "state-a"))
        self.assertNotEqual(first, pkce_verifier(SECRET, "state-b"))
        self.assertNotEqual(first, pkce_verifier("other-key", "state-a"))
        self.assertNotIn("=", first)
        expected = base64.urlsafe_b64encode(hashlib.sha256(first.encode()).digest()).decode().rstrip("=")
        self.assertEqual(pkce_challenge(first), expected)

    def test_authorization_url_carries_challenge_but_never_the_verifier(self):
        url = self.connectors().authorization_url("glitchtip", "state-a")
        parsed = urlsplit(url)
        self.assertEqual(f"{parsed.scheme}://{parsed.netloc}{parsed.path}",
                         "https://glitchtip.example.test/mcp/authorize")
        params = parse_qs(parsed.query)
        verifier = pkce_verifier(SECRET, "state-a")
        self.assertEqual(params["code_challenge"], [pkce_challenge(verifier)])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertEqual(params["resource"], [BASE])
        self.assertEqual(params["scope"], ["mcp:errors:read"])
        self.assertEqual(params["state"], ["state-a"])
        self.assertNotIn(verifier, url)
        self.assertNotIn("code_verifier", url)

    async def test_exchange_posts_the_verifier_only_to_the_token_endpoint(self):
        grant = {"token_type": "Bearer", "access_token": "synthetic-access",
                 "expires_in": 3600, "scope": "mcp:errors:read"}
        request = AsyncMock(return_value=grant)
        with patch.object(Connectors, "request", new=request):
            result = await self.connectors().exchange("glitchtip", code="code-1", state="state-a")
        request.assert_awaited_once()
        method, url = request.await_args.args
        self.assertEqual((method, url), ("POST", "https://glitchtip.example.test/mcp/token"))
        data = request.await_args.kwargs["data"]
        self.assertEqual(data["grant_type"], "authorization_code")
        self.assertEqual(data["code"], "code-1")
        self.assertEqual(data["code_verifier"], pkce_verifier(SECRET, "state-a"))
        self.assertNotIn(pkce_verifier(SECRET, "state-a"), url)
        self.assertEqual(result, {"base_url": BASE, "token": "synthetic-access", "refresh_token": None,
                                  "expires_at": result["expires_at"], "kind": "oauth"})
        self.assertIsInstance(result["expires_at"], float)


if __name__ == "__main__":
    unittest.main()
