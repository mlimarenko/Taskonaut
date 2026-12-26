"""Stateless Streamable HTTP for a personal Taskonaut client."""

import json
import logging
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from mcp import types
from mcp.server import Server, ServerRequestContext
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import ValidationError
from starlette.types import Receive, Scope, Send

from . import product_mcp_tokens
from .agent_graph_contracts import MAX_GRAPH_REQUEST_BYTES
from .product_mcp_portal import PortalTools
from .product_mcp_tools import available_tools, call_tool

if TYPE_CHECKING:
    from .runtime import Runtime


def _request(context: ServerRequestContext[Any, Any]) -> Request:
    if not isinstance(context.request, Request):
        raise HTTPException(401)
    return context.request


def _error(message: str) -> types.CallToolResult:
    return types.CallToolResult(is_error=True, content=[types.TextContent(text=message)])


def _validation_message(error: ValidationError | RequestValidationError) -> str:
    """Return bounded field paths and messages without echoing caller inputs."""
    raw_errors = (
        error.errors(include_url=False, include_context=False, include_input=False)
        if isinstance(error, ValidationError)
        else error.errors()
    )
    parts: list[str] = []
    for item in raw_errors[:3]:
        raw_loc = item.get("loc") or ()
        loc_parts = [str(part) for part in raw_loc if isinstance(part, (str, int))]
        if isinstance(error, RequestValidationError) and loc_parts and loc_parts[0] in {"body", "query"}:
            loc_parts = loc_parts[1:]
        loc = ".".join(loc_parts)[:64]
        msg = " ".join(str(item.get("msg") or "Invalid value").split())[:120]
        parts.append(f"{loc}: {msg}" if loc else msg)
    if not parts:
        return "Check the tool arguments and try again."
    text = "Invalid tool arguments: " + "; ".join(parts)
    if len(text) > 400:
        return text[:397] + "..."
    return text


class PersonalMcp:
    path = "/mcp"

    def __init__(self, runtime: Runtime, app: FastAPI, actor, prefetch):
        self.runtime = runtime
        self.portal = PortalTools(app, actor, prefetch)
        url = runtime.settings.public_url.rstrip("/")
        hosts = [urlsplit(url).netloc] if url else ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]:*"]
        server = Server("Taskonaut", on_list_tools=self.list_tools, on_call_tool=self.call)
        self.manager = StreamableHTTPSessionManager(
            server, stateless=True, json_response=True, max_request_body_size=MAX_GRAPH_REQUEST_BYTES,
            security_settings=TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=[url] if url else []),
        )

    async def list_tools(
        self, context: ServerRequestContext[Any, Any], params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        request = _request(context)
        reader = request.state.mcp_reader
        portal = product_mcp_tokens.has_portal_access(request.state.mcp_token_id)
        tools = available_tools(reader, portal=portal)
        if portal:
            tools.extend(self.portal.tools(reader))
        return types.ListToolsResult(tools=tools)

    async def call(
        self, context: ServerRequestContext[Any, Any], params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        try:
            request = _request(context)
            reader = request.state.mcp_reader
            portal = product_mcp_tokens.has_portal_access(request.state.mcp_token_id)
            if portal and self.portal.handles(params.name):
                result = await self.portal.call(request, reader, params.name, params.arguments or {})
            else:
                result = await call_tool(self.runtime, reader, params.name, params.arguments or {}, portal=portal)
            text = json.dumps(result, ensure_ascii=False, allow_nan=False)
        except (ValidationError, RequestValidationError) as error:
            return _error(_validation_message(error))
        except HTTPException as error:
            if error.status_code == 422:
                return _error("Check the tool arguments and try again.")
            if error.status_code in {401, 403, 404}:
                return _error("This tool or resource is not available to your account.")
            if error.status_code == 409:
                return _error("Conflict. Check the current version or original request before retrying.")
            return _error("Taskonaut could not complete this operation.")
        except Exception as error:  # noqa: BLE001 - never expose provider exceptions to MCP clients
            # The MCP SDK otherwise forwards exception text, including provider details.
            logging.getLogger(__name__).error("MCP operation failed: %s", type(error).__name__)
            return _error("Taskonaut could not complete this operation.")
        return types.CallToolResult(content=[types.TextContent(text=text)], structured_content=result)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope)
        if request.method != "POST":
            await Response(status_code=405, headers={"Allow": "POST"})(scope, receive, send)
            return
        try:
            reader, token_id = await product_mcp_tokens.authenticate(self.runtime, request)
        except HTTPException as error:
            await self.denied(error.status_code)(scope, receive, send)
            return
        request.state.mcp_reader = reader
        request.state.mcp_token_id = token_id
        if reader.principal is not None:
            request.state.product_principal = reader.principal
            request.state.product_identity_grant = reader.principal.grant
            cast(Any, reader.user).slack_read_cache = {}
        await self.manager.handle_request(scope, receive, send)

    @staticmethod
    def denied(status: int) -> Response:
        if status >= 500:
            return Response(status_code=503, headers={"Cache-Control": "no-store"})
        return Response(status_code=401, headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})
