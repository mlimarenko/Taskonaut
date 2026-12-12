"""Stateless Streamable HTTP for a personal, read-only Taskonaut client."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from fastapi import HTTPException, Request, Response
from mcp import types
from mcp.server import Server, ServerRequestContext
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.types import Receive, Scope, Send

from . import product_mcp_tokens
from .product_mcp_tools import available_tools, call_tool
from .product_routes import Reader

if TYPE_CHECKING:
    from .runtime import Runtime


def _reader(context: ServerRequestContext[Any, Any]) -> Reader:
    if not isinstance(context.request, Request):
        raise HTTPException(401)
    return context.request.state.mcp_reader


def _error(message: str) -> types.CallToolResult:
    return types.CallToolResult(is_error=True, content=[types.TextContent(text=message)])


class PersonalMcp:
    path = "/mcp"

    def __init__(self, runtime: Runtime):
        self.runtime = runtime
        url = runtime.settings.public_url.rstrip("/")
        hosts = [urlsplit(url).netloc] if url else ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]:*"]
        server = Server("Taskonaut", on_list_tools=self.list_tools, on_call_tool=self.call)
        self.manager = StreamableHTTPSessionManager(
            server, stateless=True, json_response=True, max_request_body_size=64 * 1024,
            security_settings=TransportSecuritySettings(allowed_hosts=hosts, allowed_origins=[url] if url else []),
        )

    async def list_tools(
        self, context: ServerRequestContext[Any, Any], params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=available_tools(_reader(context)))

    async def call(
        self, context: ServerRequestContext[Any, Any], params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        try:
            result = await call_tool(self.runtime, _reader(context), params.name, params.arguments or {})
            text = json.dumps(result, ensure_ascii=False, allow_nan=False)
        except ValidationError:
            return _error("Check the tool arguments and try again.")
        except HTTPException as error:
            if error.status_code == 422:
                return _error("Check the tool arguments and try again.")
            if error.status_code in {401, 403, 404}:
                return _error("This tool or resource is not available to your account.")
            return _error("Taskonaut could not complete this read.")
        except (SQLAlchemyError, PermissionError, ValueError, TypeError):
            return _error("Taskonaut could not complete this read.")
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
        await self.manager.handle_request(scope, receive, send)

    @staticmethod
    def denied(status: int) -> Response:
        if status >= 500:
            return Response(status_code=503, headers={"Cache-Control": "no-store"})
        return Response(status_code=401, headers={"WWW-Authenticate": "Bearer", "Cache-Control": "no-store"})
