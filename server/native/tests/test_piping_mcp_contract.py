"""The selected Piping token is the tool and authorization boundary."""

import json
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx2
from app.connector_errors import ConnectorError
from app.mcp_tools import (
    MAX_CATALOG_PAGES,
    MAX_CATALOG_TOOLS,
    MAX_CURSOR_LENGTH,
    MAX_TOOL_NAME_LENGTH,
    MCP_OPERATIONS,
)
from app.piping_mcp import MCP_OPERATION, PROTOCOL_VERSION, PipingMCP
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from taskonaut.agent_graph_api import routes
from taskonaut.agent_graph_contracts import AgentNode, ConnectorToolRef
from taskonaut.connections import explicit_connector_selection
from taskonaut.contracts import Grant
from taskonaut.models import User
from taskonaut.product_connections import ProductConnections
from taskonaut.product_connector_execution import CanonicalConnectorExecution
from taskonaut.telemetry import tracer

ENDPOINT = "https://piping.example.test/api/v1/mcp"
FIXTURE_BEARER = "fixture-only-piping-mcp"
REMOTE_NAME = "piping.fixture.tool-not-registered-in-taskonaut"
TOOL_SCHEMA = {"type": "object", "properties": {"resource": {"type": "string"}}}
CATALOG = "/api/agent-graphs/connections/{}/mcp-tools"


class PipingMCPTests(unittest.IsolatedAsyncioTestCase):
    def adapter(self, reply, *, claimed=True):
        self.payloads = []
        self.lifecycle = (
            SimpleNamespace(prepare=AsyncMock(), claim=AsyncMock(), observe=AsyncMock())
            if claimed else None
        )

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
                if self.lifecycle is not None:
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
                adapter = self.adapter(lambda method, params, response=response: response)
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
        with patch("app.piping_mcp.httpx2.AsyncClient", Client), self.assertRaises(Stop):
            await adapter.request(
                "POST", ENDPOINT, token=FIXTURE_BEARER, content=b"{}", expected_status=200,
            )
        self.assertNotIn("transport", seen)

    async def test_catalog_reads_every_page_and_returns_unique_exact_names(self):
        def reply(method, params):
            self.assertEqual(method, "tools/list")
            if params == {}:
                return {
                    "tools": [
                        {"name": "alpha", "inputSchema": TOOL_SCHEMA},
                        {"name": "shared", "inputSchema": TOOL_SCHEMA},
                    ],
                    "nextCursor": "second",
                }
            self.assertEqual(params, {"cursor": "second"})
            return {
                "tools": [
                    {"name": "shared", "inputSchema": TOOL_SCHEMA},
                    {"name": "beta", "inputSchema": TOOL_SCHEMA},
                ],
            }

        adapter = self.adapter(reply, claimed=False)
        self.assertEqual(await adapter.tool_names(self.credentials), ["alpha", "shared", "beta"])
        self.assertEqual(
            [body["method"] for body in self.payloads],
            ["initialize", "notifications/initialized", "tools/list", "tools/list"],
        )

    async def test_catalog_rechecks_authority_before_each_request(self):
        calls = []

        async def authorize():
            calls.append(True)

        adapter = self.adapter(
            lambda method, params: {"tools": [{"name": "alpha", "inputSchema": TOOL_SCHEMA}]},
            claimed=False,
        )
        self.assertEqual(
            await adapter.tool_names(self.credentials, before_send=authorize), ["alpha"],
        )
        self.assertEqual(len(calls), 3)

    async def test_catalog_refuses_a_repeating_cursor(self):
        def reply(method, params):
            return {"tools": [{"name": "alpha", "inputSchema": TOOL_SCHEMA}], "nextCursor": "same"}

        adapter = self.adapter(reply, claimed=False)
        with self.assertRaises(ConnectorError) as raised:
            await adapter.tool_names(self.credentials)
        self.assertEqual(raised.exception.code, "invalid_response")
        self.assertNotIn(FIXTURE_BEARER, str(raised.exception))
        self.assertEqual([body["method"] for body in self.payloads].count("tools/list"), 2)

    async def test_catalog_refuses_invalid_or_incomplete_pages(self):
        empty_name = {"tools": [{"name": "", "inputSchema": TOOL_SCHEMA}]}
        long_name = {"tools": [{"name": "x" * (MAX_TOOL_NAME_LENGTH + 1), "inputSchema": TOOL_SCHEMA}]}
        missing_schema = {"tools": [{"name": "alpha"}]}
        empty_cursor = {"tools": [], "nextCursor": ""}
        long_cursor = {"tools": [], "nextCursor": "c" * (MAX_CURSOR_LENGTH + 1)}
        wrong_tools = {"tools": "not-a-list"}
        for page in (empty_name, long_name, missing_schema, empty_cursor, long_cursor, wrong_tools):
            with self.subTest(page=page):
                adapter = self.adapter(lambda method, params, page=page: page, claimed=False)
                with self.assertRaises(ConnectorError) as raised:
                    await adapter.tool_names(self.credentials)
                self.assertEqual(raised.exception.code, "invalid_response")

    async def test_catalog_refuses_a_failed_later_page_without_a_partial_result(self):
        def reply(method, params):
            if params == {}:
                return {"tools": [{"name": "alpha", "inputSchema": TOOL_SCHEMA}], "nextCursor": "second"}
            return httpx2.Response(500)

        adapter = self.adapter(reply, claimed=False)
        with self.assertRaises(ConnectorError) as raised:
            await adapter.tool_names(self.credentials)
        self.assertEqual(raised.exception.code, "provider_rejected")
        self.assertEqual([body["method"] for body in self.payloads].count("tools/list"), 2)

    async def test_catalog_refuses_more_than_the_name_bound(self):
        def reply(method, params):
            return {
                "tools": [{"name": f"tool-{index}", "inputSchema": TOOL_SCHEMA}
                          for index in range(MAX_CATALOG_TOOLS + 1)],
            }

        adapter = self.adapter(reply, claimed=False)
        with self.assertRaises(ConnectorError) as raised:
            await adapter.tool_names(self.credentials)
        self.assertEqual(raised.exception.code, "invalid_response")

    async def test_catalog_refuses_unbounded_pagination(self):
        def reply(method, params):
            cursor = params.get("cursor")
            index = int(cursor[1:]) if cursor else 0
            return {"tools": [], "nextCursor": f"c{index + 1}"}

        adapter = self.adapter(reply, claimed=False)
        with self.assertRaises(ConnectorError) as raised:
            await adapter.tool_names(self.credentials)
        self.assertEqual(raised.exception.code, "invalid_response")
        self.assertEqual([body["method"] for body in self.payloads].count("tools/list"), MAX_CATALOG_PAGES)


class _GraphDatabase:
    def __init__(self, grants):
        self.tracer = tracer()
        self.grants = list(grants)
        self.resolved = []
        self.graphs = SimpleNamespace()

    def sessions(self):
        return nullcontext(SimpleNamespace())

    async def resolve_grants(self, db, actor_id, ids, *, shared_session=False, surface="web"):
        self.resolved.append((actor_id, list(ids), shared_session, surface))
        return [grant for grant in self.grants if grant.id in ids]


class _CatalogProduct:
    def __init__(self, names=(), error=None):
        self.names, self.error, self.calls = list(names), error, []

    async def mcp_tool_names(self, grant, *, authorize):
        self.calls.append(grant.id)
        await authorize()
        if self.error is not None:
            raise self.error
        return list(self.names)


class AgentGraphMcpToolsRouteTests(unittest.IsolatedAsyncioTestCase):
    def user(self, *, role="admin", enabled=True):
        return User(
            id="actor", username="actor", display_name="Actor", password="unused",
            role=role, enabled=enabled,
        )

    def grant(self, grant_id="piping-grant", *, kind="piping", personal_owner=None, access="organization"):
        return Grant(
            id=grant_id, kind=kind, revision=1, credential="", read_only=False, policy={
                "require_approval": False, "excluded_tools": [],
                "product": {"provider": kind, "personal_owner": personal_owner,
                            "access": access, "account_scope": "full"},
            },
        )

    def client(self, user, database, product):
        async def actor():
            return user

        app = FastAPI()
        app.include_router(routes(
            SimpleNamespace(database=database, product_connections=product), actor,
        ))
        return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")

    async def test_resolves_the_shared_connection_for_a_member(self):
        # Authoring is not administrator-only: the catalog is read with the
        # member's own shared grant and only for the requested connection.
        grant = self.grant()
        database, product = _GraphDatabase([grant]), _CatalogProduct(["alpha"])
        async with self.client(self.user(role="member"), database, product) as client:
            response = await client.get(CATALOG.format(grant.id))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), ["alpha"])
        # Every catalog re-read, including the authorization fence after the
        # provider call, resolves the member's own exact grant.
        self.assertTrue(database.resolved)
        self.assertEqual(
            {(actor_id, tuple(ids)) for actor_id, ids, _shared, _surface in database.resolved},
            {("actor", (grant.id,))},
        )
        self.assertEqual(product.calls, [grant.id])

    async def test_lists_all_names_for_the_current_shared_piping_grant(self):
        grant = self.grant()
        database, product = _GraphDatabase([grant]), _CatalogProduct(["alpha", "beta"])
        async with self.client(self.user(), database, product) as client:
            response = await client.get(CATALOG.format(grant.id))
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), ["alpha", "beta"])
        self.assertTrue(database.resolved)
        for actor_id, ids, shared, surface in database.resolved:
            self.assertEqual((actor_id, ids, shared, surface), ("actor", [grant.id], True, "web"))
        self.assertEqual(product.calls, [grant.id])

    async def test_refuses_a_missing_personal_or_non_mcp_grant(self):
        excluded = self.grant("excluded")
        excluded.policy["excluded_tools"] = [MCP_OPERATION]
        library = self.grant("library", kind="ironrag")
        library.policy["product"].pop("account_scope")
        library.policy["product"]["library_ref"] = "team/docs"
        for grant in (
            excluded, library,
            self.grant("personal", personal_owner="owner"),
            self.grant("gitlab", kind="gitlab"),
            self.grant("project", kind="piping", access="project"),
        ):
            with self.subTest(grant=grant.id):
                database, product = _GraphDatabase([grant]), _CatalogProduct(["alpha"])
                async with self.client(self.user(), database, product) as client:
                    response = await client.get(CATALOG.format(grant.id))
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(product.calls, [])
        database, product = _GraphDatabase([]), _CatalogProduct(["alpha"])
        async with self.client(self.user(), database, product) as client:
            response = await client.get(CATALOG.format("missing"))
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(product.calls, [])

    async def test_dispatch_checks_the_active_node_and_exact_remote_name_before_provider_io(self):
        first, second = self.grant("first"), self.grant("second")
        token = self.grant("token", kind="ironrag")
        database = _GraphDatabase([first, second, token])
        node = AgentNode.model_validate({
            "id": "agent", "label": "Agent", "selection": {"model": "test"}, "outcomes": ["done"],
            "tools": [
                {"kind": "connector", "operation": MCP_OPERATION, "grant_id": "first", "mcp_tools": ["list"]},
                {"kind": "connector", "operation": MCP_OPERATION, "grant_id": "second", "mcp_tools": ["run"]},
                {"kind": "connector", "operation": "ironrag_mcp", "grant_id": "token", "mcp_tools": ["added_by_server"]},
            ],
        })
        database.graphs.authorize = AsyncMock(return_value=AgentNode.model_validate_json(node.model_dump_json()))
        connections = SimpleNamespace(database=database, credentials=AsyncMock())
        execution = CanonicalConnectorExecution(connections)
        scope = SimpleNamespace(graph=object(), authority_id="selected")
        ctx = SimpleNamespace(deps=scope, run_id="run", tool_call_id="call", metadata={"taskonaut_input_id": "turn"})
        for grant, allowed in ((first, "list"), (second, "run"), (token, "added_by_server")):
            with self.subTest(grant=grant.id):
                self.assertEqual(explicit_connector_selection(
                    node, grant.id, MCP_OPERATIONS[grant.kind], {"method": "tools/list"},
                ), {allowed})
                self.assertEqual(explicit_connector_selection(
                    node, grant.id, MCP_OPERATIONS[grant.kind], {"method": "tools/call", "name": allowed},
                ), {allowed})
        with patch.object(execution, "_authorize", AsyncMock()):
            for grant, name in ((first, "run"), (second, "list"), (first, "List"),
                                (self.grant("other"), "list"), (token, "run")):
                with self.subTest(grant=grant.id, name=name), self.assertRaises(PermissionError):
                    await execution.tool(scope, grant, MCP_OPERATIONS[grant.kind], {"method": "tools/call", "name": name}, ctx=ctx)
        connections.credentials.assert_not_awaited()

    def test_scoped_mcp_selection_rejects_empty_ambiguous_or_misplaced_lists(self):
        ref = {"operation": MCP_OPERATION, "grant_id": "chosen", "mcp_tools": ["list"]}
        for change in ({"mcp_tools": []}, {"mcp_tools": None}, {"mcp_tools": ["list", "list"]},
                       {"mcp_tools": [""]}, {"grant_id": None}, {"operation": "gitlab_projects"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                ConnectorToolRef.model_validate({**ref, **change})

    async def test_refuses_a_grant_revoked_while_the_catalog_is_in_flight(self):
        grant = self.grant()
        database = _GraphDatabase([grant])

        class Revoking(_CatalogProduct):
            async def mcp_tool_names(self, grant, *, authorize):
                await authorize()
                database.grants = []
                return ["unexpected"]

        async with self.client(self.user(), database, Revoking()) as client:
            response = await client.get(CATALOG.format(grant.id))
        self.assertEqual(response.status_code, 403, response.text)
        self.assertNotIn("unexpected", response.text)

    async def test_provider_failure_returns_no_raw_detail_or_token(self):
        grant = self.grant()
        product = _CatalogProduct(
            error=ConnectorError(f"raw provider detail {FIXTURE_BEARER}", code="invalid_response"),
        )
        async with self.client(self.user(), _GraphDatabase([grant]), product) as client:
            response = await client.get(CATALOG.format(grant.id))
        self.assertEqual(response.status_code, 502, response.text)
        self.assertEqual(
            response.json(), {"detail": "The MCP connection did not return a complete tool catalog."},
        )
        self.assertNotIn(FIXTURE_BEARER, response.text)

class PipingMcpToolNamesTests(unittest.IsolatedAsyncioTestCase):
    def service(self, *, names=()):
        service = ProductConnections.__new__(ProductConnections)
        service.connectors = SimpleNamespace(
            piping=SimpleNamespace(tool_names=AsyncMock(return_value=list(names))),
        )
        service.credentials_for_grant = AsyncMock(
            return_value={"base_url": ENDPOINT, "token": FIXTURE_BEARER},
        )
        return service

    async def test_reads_through_grant_credentials_and_returns_exact_names(self):
        service = self.service(names=["alpha", "beta"])
        grant = Grant(id="grant", kind="piping", revision=1, credential="")
        authorize = AsyncMock()
        self.assertEqual(await service.mcp_tool_names(grant, authorize=authorize), ["alpha", "beta"])
        service.credentials_for_grant.assert_awaited_once_with(grant, authorize=authorize)
        service.connectors.piping.tool_names.assert_awaited_once_with(
            {"base_url": ENDPOINT, "token": FIXTURE_BEARER}, before_send=authorize,
        )

    async def test_refuses_a_non_mcp_grant_before_reading_credentials(self):
        service = self.service()
        with self.assertRaises(PermissionError):
            await service.mcp_tool_names(
                Grant(id="grant", kind="gitlab", revision=1, credential=""), authorize=AsyncMock(),
            )
        service.credentials_for_grant.assert_not_awaited()
        service.connectors.piping.tool_names.assert_not_awaited()
