"""Tools advertised by the selected Piping MCP server."""

import asyncio
import hashlib
import json
import re
import secrets
from collections.abc import Awaitable, Callable, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx2

from .capabilities import CapabilityDescriptor
from .connection_authority import AUTHORITY
from .connector_errors import ConnectorError
from .mcp_tools import (
    MAX_CURSOR_LENGTH,
    MAX_TOOL_NAME_LENGTH,
    MCP_OPERATIONS,
    MCPToolArgs,
    catalog_names,
)

TOOLS_LIST_METHOD = "tools/list"

PROVIDER = "piping"
MCP_OPERATION = MCP_OPERATIONS[PROVIDER]
PROTOCOL_VERSION = "2025-06-18"
MAX_RESPONSE_BYTES = 1024 * 1024
REQUEST_TIMEOUT_SECONDS = 20
OPERATION_TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class PipingMCPConnection:
    base_url: str
    token: str = field(repr=False)


def piping_mcp_connection(credentials: Mapping[str, object]) -> PipingMCPConnection:
    message = "Connect Piping with its HTTPS MCP endpoint and an API token issued by Piping."
    if (not isinstance(credentials, Mapping)
            or set(credentials) - {"base_url", "token", "kind", AUTHORITY}):
        raise ConnectorError(message, code="invalid_configuration", dispatched=False)
    base, token = credentials.get("base_url"), credentials.get("token")
    if not isinstance(base, str) or not isinstance(token, str):
        raise ConnectorError(message, code="invalid_configuration", dispatched=False)
    try:
        url = urlsplit(base)
        port = url.port
    except ValueError:
        raise ConnectorError(message, code="invalid_configuration", dispatched=False) from None
    path = url.path.rstrip("/")
    if (len(base) > 2048 or url.scheme != "https" or not url.hostname or url.username is not None
            or url.password is not None or token in base
            or port == 0 or any(char in base for char in "?#%\\")
            or any(ord(char) <= 32 or ord(char) == 127 for char in base)
            or any(part in {".", ".."} for part in path.split("/")) or "//" in path
            or not path.endswith("/api/v1/mcp")
            or len(token) > 4096 or token.lower() == "oauth"
            or re.fullmatch(r"[a-zA-Z0-9._~+/-]+=*", token) is None):
        raise ConnectorError(message, code="invalid_configuration", dispatched=False)
    return PipingMCPConnection(urlunsplit((url.scheme, url.netloc.lower(), path, "", "")), token)


TOOLS = {
    MCP_OPERATION: CapabilityDescriptor(
        PROVIDER, True, MCPToolArgs,
        "Use the selected Piping MCP connection. Call with method tools/list to get Piping's tool names and input "
        "schemas; if nextCursor is present, pass it as cursor for the next page. Call a tool with method tools/call, "
        "its exact name, and arguments matching its inputSchema. Piping authorizes every call with the selected "
        "connection's token.",
        operation=MCP_OPERATION, approval="never", replayable=False, remote_inference=False,
        timeout_seconds=OPERATION_TIMEOUT_SECONDS, max_bytes=MAX_RESPONSE_BYTES,
    ),
}


def _encode(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _invalid(message: str, *, dispatched: bool = True) -> ConnectorError:
    return ConnectorError(message, code="invalid_response", dispatched=dispatched)


class PipingMCP:
    def __init__(self, connectors, *, transport=None):
        self.connectors = connectors
        self.transport = transport
        self.lifecycle = None

    async def request(self, method, url, *, token, content: bytes, expected_status: int,
                      before_send: Callable[[], Awaitable[None]] | None = None) -> bytes:
        headers = {
            "Authorization": f"Bearer {token}", "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream", "Accept-Encoding": "identity",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        options: dict[str, object] = {
            "timeout": REQUEST_TIMEOUT_SECONDS, "follow_redirects": False, "trust_env": False,
        }
        if self.transport is not None:
            options["transport"] = self.transport
        try:
            async with httpx2.AsyncClient(**options) as client:
                request = client.build_request(method, url, headers=headers, content=content)
                if before_send is not None:
                    await before_send()
                response = await client.send(request, stream=True)
                async with aclosing(response):
                    if response.status_code != expected_status:
                        raise ConnectorError(
                            "Piping MCP rejected the request.", code="provider_rejected",
                            dispatched=True, status_code=response.status_code,
                        )
                    if response.headers.get("content-encoding", "identity").lower() != "identity":
                        raise _invalid("Piping MCP returned unsupported response encoding.")
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                            raise _invalid("Piping MCP response exceeds the bounded limit.")
                        raw.extend(chunk)
                    return bytes(raw)
        except (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout):
            raise ConnectorError(
                "Piping MCP is unreachable.", code="connection_unavailable", dispatched=False,
            ) from None
        except httpx2.HTTPError:
            raise ConnectorError("Piping MCP transport failed.", code="transport_error", dispatched=True) from None

    async def _rpc(self, config: PipingMCPConnection, method: str, params: dict,
                   *, before_send: Callable[[], Awaitable[None]] | None = None) -> dict:
        request_id = secrets.token_hex(16)
        payload = _encode({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        raw = await self.request(
            "POST", config.base_url, token=config.token, content=payload,
            expected_status=200, before_send=before_send,
        )
        try:
            data = json.loads(raw)
            encoded = _encode(data)
        except (ValueError, RecursionError):
            raise _invalid("Piping MCP returned a malformed JSON-RPC response.") from None
        if (not isinstance(data, dict) or data.get("jsonrpc") != "2.0"
                or data.get("id") != request_id or ("result" in data) == ("error" in data)):
            raise _invalid("Piping MCP returned an uncorrelated JSON-RPC response.")
        if config.token.encode() in encoded:
            raise _invalid("Piping MCP returned credential material.")
        if "error" in data:
            raise ConnectorError("Piping MCP rejected the request.", code="provider_rejected", dispatched=True)
        if not isinstance(data["result"], dict):
            raise _invalid("Piping MCP returned an invalid result.")
        return data["result"]

    async def _initialize(
        self, config: PipingMCPConnection, *,
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        initialized = await self._rpc(config, "initialize", {
            "protocolVersion": PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "taskonaut", "version": "1"},
        }, before_send=before_send)
        server = initialized.get("serverInfo")
        capabilities = initialized.get("capabilities")
        if (initialized.get("protocolVersion") != PROTOCOL_VERSION
                or not isinstance(server, dict) or server.get("name") != PROVIDER
                or not isinstance(capabilities, dict) or not isinstance(capabilities.get("tools"), dict)):
            raise _invalid("The endpoint did not identify itself as the Piping MCP tool server.")
        await self.request(
            "POST", config.base_url, token=config.token, expected_status=202,
            content=_encode({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            before_send=before_send,
        )

    @staticmethod
    def _names_and_cursor(result: Mapping[str, Any]) -> tuple[list[str], str | None]:
        tools, cursor = result.get("tools"), result.get("nextCursor")
        if (not isinstance(tools, list)
                or (cursor is not None and (not isinstance(cursor, str) or not 1 <= len(cursor) <= MAX_CURSOR_LENGTH))):
            raise _invalid("Piping MCP returned an invalid tool catalog.")
        names: list[str] = []
        for tool in tools:
            name = tool.get("name") if isinstance(tool, dict) else None
            if (not isinstance(tool, dict) or not isinstance(name, str)
                    or not isinstance(tool.get("inputSchema"), dict)
                    or not 1 <= len(name) <= MAX_TOOL_NAME_LENGTH):
                raise _invalid("Piping MCP returned an invalid tool catalog.")
            names.append(name)
        return names, cursor

    async def tool_names(
        self, credentials: Mapping[str, object], *,
        before_send: Callable[[], Awaitable[None]] | None = None,
    ) -> list[str]:
        """Every exact tool name the selected token may call, across bounded pages."""
        config = piping_mcp_connection(credentials)
        try:
            async with asyncio.timeout(OPERATION_TIMEOUT_SECONDS):
                await self._initialize(config, before_send=before_send)

                async def page(cursor: str | None) -> tuple[list[str], str | None]:
                    result = await self._rpc(
                        config, TOOLS_LIST_METHOD, {} if cursor is None else {"cursor": cursor},
                        before_send=before_send,
                    )
                    return self._names_and_cursor(result)

                return await catalog_names(page)
        except TimeoutError:
            raise ConnectorError(
                "Piping MCP did not answer within the allotted time.", code="timeout", dispatched=False,
            ) from None

    async def _run(self, config: PipingMCPConnection, method: str, params: dict, *,
                   before_send: Callable[[], Awaitable[None]] | None = None) -> dict:
        sent = False

        async def claim():
            nonlocal sent
            if before_send is not None:
                await before_send()
            sent = True

        try:
            async with asyncio.timeout(OPERATION_TIMEOUT_SECONDS):
                await self._initialize(config)
                result = await self._rpc(config, method, params, before_send=claim)
                if method == TOOLS_LIST_METHOD:
                    self._names_and_cursor(result)
                elif result.get("isError") is True:
                    raise ConnectorError(
                        "Piping MCP did not confirm the action. Inspect its state in Piping before repeating it.",
                        code="provider_rejected", dispatched=True,
                    )
                elif not isinstance(result.get("content"), list) or result.get("isError", False) is not False:
                    raise _invalid("Piping MCP returned an invalid tool result.")
                return result
        except TimeoutError:
            raise ConnectorError(
                "Piping MCP did not answer within the allotted time.", code="timeout", dispatched=sent,
            ) from None
        except ConnectorError as error:
            error.dispatched = sent
            raise

    async def verify(self, credentials) -> str:
        config = piping_mcp_connection(credentials)
        await self._run(config, TOOLS_LIST_METHOD, {})
        return "Piping · token permissions"

    async def call(self, name, arguments, *, instance_id: str, run=None) -> dict:
        if name != MCP_OPERATION or self.lifecycle is None:
            raise ConnectorError("Piping MCP requires an admitted tool call.", dispatched=False)
        request = MCPToolArgs.model_validate(arguments)
        config = piping_mcp_connection(await self.connectors.credentials(instance_id))
        if request.method == TOOLS_LIST_METHOD:
            params = {} if request.cursor is None else {"cursor": request.cursor}
        else:
            params = {"name": request.name, "arguments": request.arguments or {}}
        try:
            encoded = _encode(params)
        except (ValueError, RecursionError):
            raise _invalid("Piping MCP arguments are not finite JSON.", dispatched=False) from None
        if len(encoded) > MAX_RESPONSE_BYTES or config.token.encode() in encoded:
            raise _invalid("Piping MCP arguments are too large or contain credential material.", dispatched=False)
        receipt = {"method": request.method, "parameters_sha256": hashlib.sha256(encoded).hexdigest()}
        lifecycle = self.lifecycle
        await lifecycle.prepare(None, receipt)

        async def claim() -> None:
            await lifecycle.claim("POST", config.base_url, receipt)

        result = await self._run(config, request.method, params, before_send=claim)
        await lifecycle.observe("confirmed", "acknowledged_identity", None)
        return result
