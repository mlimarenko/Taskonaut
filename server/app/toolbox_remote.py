"""Streamable HTTP transport for an external Google MCP Toolbox server.

The transport owns one bounded, stateless MCP exchange per operation:
``initialize``, ``notifications/initialized``, paginated ``tools/list`` and an
admitted ``tools/call``. Redirects are never followed, only HTTPS URLs with a
safe prefix and toolset path are accepted, and the bearer token never appears in
errors or responses.
"""

import asyncio
import codecs
import json
import math
import re
import secrets
from collections.abc import Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any

import httpx2
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from .connector_errors import ConnectorError
from .mcp_tools import (
    MAX_CATALOG_PAGES,
    MAX_CATALOG_TOOLS,
    MAX_CURSOR_LENGTH,
    MAX_TOOL_NAME_LENGTH,
)
from .toolbox_models import RemoteSource, RemoteTool

TOOLBOX_ADMITTED_TOOL_REQUIRED = "Toolbox requires an admitted tool."
TOOLBOX_INVALID_SCHEMA = "Toolbox returned an invalid tool schema."
TOOLBOX_FINITE_JSON_REQUIRED = "Toolbox arguments must be finite JSON."
TOOLBOX_INVALID_CATALOG = "Toolbox returned an invalid tool catalog."
TOOLBOX_CREDENTIAL_MATERIAL = "Toolbox returned credential material."
TOOLBOX_TIMEOUT = "Toolbox did not answer within the allotted time."
TOOLBOX_INVALID_RESULT = "Toolbox returned an invalid tool result."

PROTOCOL_VERSION = "2025-11-25"
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_RESULT_BYTES = 512 * 1024
MAX_ARGUMENT_BYTES = 64 * 1024
MAX_RESULT_ITEMS = 1024
REQUEST_TIMEOUT_SECONDS = 20
OPERATION_TIMEOUT_SECONDS = 30
MAX_SCHEMA_DEPTH = 16
MAX_SCHEMA_NODES = 4096
SESSION_PATTERN = re.compile(r"^[A-Za-z0-9._~+/=-]{1,512}$")
RESULT_KEYS = frozenset({"content", "structuredContent", "isError", "_meta"})
CONTENT_KEYS = frozenset({"type", "text", "annotations", "_meta"})


@dataclass(frozen=True)
class _Connection:
    endpoint: str
    token: str = field(repr=False)


def _failure(message: str, *, code: str = "invalid_response", dispatched: bool = True,
             retryable: bool = False, status_code: int | None = None,
             retry_after: int | None = None, rejected: bool = False) -> ConnectorError:
    return ConnectorError(
        message, code=code, dispatched=dispatched, retryable=retryable,
        status_code=status_code, retry_after=retry_after, rejected=rejected,
    )


def _connection(source: RemoteSource) -> _Connection:
    if not isinstance(source, RemoteSource):
        raise _failure("Configure Google MCP Toolbox with a remote HTTPS source.",
                       code="invalid_configuration", dispatched=False)
    token = source.token.get_secret_value()
    if (not 1 <= len(token) <= 8192 or token.lower() == "oauth"
            or any(ord(char) <= 32 or ord(char) >= 127 for char in token)
            or token in source.base_url):
        raise _failure("Configure Google MCP Toolbox with a valid bearer token.",
                       code="invalid_configuration", dispatched=False)
    return _Connection(f"{source.base_url}/mcp/{source.toolset}", token)


def _reject_constant(_: str) -> None:
    raise ValueError("non-finite JSON number")


def _encode(value: Any, *, code: str = "invalid_response", dispatched: bool = True) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=False, allow_nan=False, separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise _failure("Toolbox data is not finite JSON.", code=code, dispatched=dispatched) from None


def _canonical_schema(schema: dict[str, Any], *, dispatched: bool = False) -> bytes:
    try:
        return json.dumps(
            schema, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"),
        ).encode("utf-8")
    except (TypeError, ValueError, RecursionError):
        raise _failure("Toolbox tool schema is not finite JSON.", code="invalid_response",
                       dispatched=dispatched) from None


def _check_schema_keys(node: dict[str, Any], *, dispatched: bool) -> None:
    for key in node:
        if (not isinstance(key, str) or key.startswith("$")
                or key in {"pattern", "patternProperties"}):
            raise _failure("Toolbox returned an unsupported tool schema.", code="invalid_response",
                           dispatched=dispatched)


def _walk_schema_mappings(node: dict[str, Any], *, dispatched: bool, depth: int, budget: list[int]) -> None:
    for key in ("properties", "dependentSchemas"):
        if key not in node:
            continue
        mapping = node[key]
        if (not isinstance(mapping, dict)
                or any(not isinstance(name, str) or not isinstance(item, dict)
                       for name, item in mapping.items())):
            raise _failure(TOOLBOX_INVALID_SCHEMA, code="invalid_response",
                           dispatched=dispatched)
        for item in mapping.values():
            _walk_schema(item, dispatched=dispatched, depth=depth + 1, budget=budget)


def _walk_schema_singles(node: dict[str, Any], *, dispatched: bool, depth: int, budget: list[int]) -> None:
    for key in ("items", "additionalProperties", "contains", "propertyNames", "not", "if",
                "then", "else", "unevaluatedProperties", "unevaluatedItems", "contentSchema"):
        if key not in node:
            continue
        item = node[key]
        if key == "additionalProperties" and isinstance(item, bool):
            continue
        if not isinstance(item, dict):
            raise _failure(TOOLBOX_INVALID_SCHEMA, code="invalid_response",
                           dispatched=dispatched)
        _walk_schema(item, dispatched=dispatched, depth=depth + 1, budget=budget)


def _walk_schema_alternatives(node: dict[str, Any], *, dispatched: bool, depth: int, budget: list[int]) -> None:
    for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
        if key not in node:
            continue
        items = node[key]
        if (not isinstance(items, list) or not items
                or any(not isinstance(item, dict) for item in items)):
            raise _failure(TOOLBOX_INVALID_SCHEMA, code="invalid_response",
                           dispatched=dispatched)
        for item in items:
            _walk_schema(item, dispatched=dispatched, depth=depth + 1, budget=budget)


def _walk_schema(node: Any, *, dispatched: bool, depth: int, budget: list[int]) -> None:
    budget[0] += 1
    if budget[0] > MAX_SCHEMA_NODES or depth > MAX_SCHEMA_DEPTH or not isinstance(node, dict):
        raise _failure(TOOLBOX_INVALID_SCHEMA, code="invalid_response",
                       dispatched=dispatched)
    _check_schema_keys(node, dispatched=dispatched)
    _walk_schema_mappings(node, dispatched=dispatched, depth=depth, budget=budget)
    _walk_schema_singles(node, dispatched=dispatched, depth=depth, budget=budget)
    _walk_schema_alternatives(node, dispatched=dispatched, depth=depth, budget=budget)


def _closed_schema(node: Any) -> Any:
    if not isinstance(node, dict):
        return node
    result: dict[str, Any] = {}
    for key, value in node.items():
        if key in {"properties", "dependentSchemas"}:
            result[key] = {name: _closed_schema(item) for name, item in value.items()}
        elif key in {"items", "additionalProperties", "contains", "propertyNames", "not", "if",
                     "then", "else", "unevaluatedProperties", "unevaluatedItems", "contentSchema"}:
            result[key] = _closed_schema(value) if isinstance(value, dict) else value
        elif key in {"allOf", "anyOf", "oneOf", "prefixItems"}:
            result[key] = [_closed_schema(item) for item in value]
        else:
            result[key] = value
    kind = result.get("type")
    is_object = (kind == "object" or (isinstance(kind, list) and "object" in kind)
                 or "properties" in result)
    if is_object and "additionalProperties" not in result:
        result["additionalProperties"] = False
    return result


def _schema_validator(schema: Any, *, dispatched: bool = True) -> Draft202012Validator:
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise _failure(TOOLBOX_INVALID_SCHEMA, code="invalid_response",
                       dispatched=dispatched)
    if len(_canonical_schema(schema, dispatched=dispatched)) > MAX_RESPONSE_BYTES:
        raise _failure(TOOLBOX_INVALID_SCHEMA, code="invalid_response",
                       dispatched=dispatched)
    _walk_schema(schema, dispatched=dispatched, depth=0, budget=[0])
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise _failure(TOOLBOX_INVALID_SCHEMA, code="invalid_response",
                       dispatched=dispatched) from None
    return Draft202012Validator(_closed_schema(schema))


def _check_json_list(value: list[Any], depth: int) -> None:
    if len(value) > MAX_RESULT_ITEMS * 16:
        raise _failure("Toolbox arguments are not bounded JSON.", code="invalid_arguments",
                       dispatched=False)
    for item in value:
        _check_json_value(item, depth=depth + 1)


def _check_json_dict(value: dict[Any, Any], depth: int) -> None:
    if len(value) > MAX_RESULT_ITEMS:
        raise _failure("Toolbox arguments are not bounded JSON.", code="invalid_arguments",
                       dispatched=False)
    if any(not isinstance(key, str) for key in value):
        raise _failure("Toolbox arguments must be a JSON object.", code="invalid_arguments",
                       dispatched=False)
    for item in value.values():
        _check_json_value(item, depth=depth + 1)


def _check_json_value(value: Any, *, depth: int = 0) -> None:
    if depth > 64:
        raise _failure(TOOLBOX_FINITE_JSON_REQUIRED, code="invalid_arguments",
                       dispatched=False)
    if value is None or type(value) is bool or isinstance(value, (str, int)):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise _failure(TOOLBOX_FINITE_JSON_REQUIRED, code="invalid_arguments",
                           dispatched=False)
        return
    if isinstance(value, list):
        _check_json_list(value, depth)
        return
    if isinstance(value, dict):
        _check_json_dict(value, depth)
        return
    raise _failure(TOOLBOX_FINITE_JSON_REQUIRED, code="invalid_arguments",
                   dispatched=False)


def _validate_arguments(arguments: Any, validator: Draft202012Validator) -> bytes:
    if not isinstance(arguments, dict) or any(not isinstance(key, str) for key in arguments):
        raise _failure("Toolbox tool arguments must be a JSON object.", code="invalid_arguments",
                       dispatched=False)
    _check_json_value(arguments)
    encoded = _encode(arguments, code="invalid_arguments", dispatched=False)
    if len(encoded) > MAX_ARGUMENT_BYTES:
        raise _failure("Toolbox arguments exceed the bounded limit.", code="invalid_arguments",
                       dispatched=False)
    if next(validator.iter_errors(arguments), None) is not None:
        raise _failure("Toolbox arguments do not match the admitted tool schema.",
                       code="invalid_arguments", dispatched=False)
    return encoded


def _parse_tool(item: Any) -> RemoteTool:
    if not isinstance(item, dict):
        raise _failure(TOOLBOX_INVALID_CATALOG)
    name = item.get("name")
    if not isinstance(name, str) or not 1 <= len(name) <= MAX_TOOL_NAME_LENGTH:
        raise _failure(TOOLBOX_INVALID_CATALOG)
    description = item.get("description", "")
    if not isinstance(description, str):
        raise _failure(TOOLBOX_INVALID_CATALOG)
    schema = item.get("inputSchema")
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise _failure(TOOLBOX_INVALID_CATALOG)
    _schema_validator(schema)
    annotations = item.get("annotations")
    if annotations is not None and not isinstance(annotations, dict):
        raise _failure(TOOLBOX_INVALID_CATALOG)
    # Neither the schema nor readOnlyHint proves what a remote tool executes.
    try:
        tool = RemoteTool(name=name, description=description, input_schema=schema, read_only=False)
    except ValueError:
        raise _failure(TOOLBOX_INVALID_CATALOG) from None
    return tool


class _SseEventParser:
    def __init__(self, decode_rpc, *, token: str, request_id: str) -> None:
        self._decode_rpc = decode_rpc
        self.token = token
        self.request_id = request_id
        self.decoder = codecs.getincrementaldecoder("utf-8")("strict")
        self.buffer = ""
        self.event_name = ""
        self.data_lines: list[str] = []

    def _dispatch(self) -> dict[str, Any] | None:
        name, lines = self.event_name, self.data_lines
        self.event_name, self.data_lines = "", []
        if name not in {"", "message"} or not lines:
            return None
        payload = "\n".join(lines)
        if self.token in payload:
            raise _failure(TOOLBOX_CREDENTIAL_MATERIAL)
        try:
            message = json.loads(payload, parse_constant=_reject_constant)
        except (ValueError, RecursionError):
            raise _failure("Toolbox returned a malformed JSON-RPC response.") from None
        if (isinstance(message, dict) and message.get("jsonrpc") == "2.0"
                and "id" not in message and "method" in message):
            return None
        if not isinstance(message, dict) or message.get("id") != self.request_id:
            return None
        return self._decode_rpc(message, self.request_id)

    def _consume_line(self, line: str) -> dict[str, Any] | None:
        if line == "":
            return self._dispatch()
        if line.startswith(":"):
            return None
        field_name, separator, value = line.partition(":")
        if separator and value.startswith(" "):
            value = value[1:]
        if field_name == "event":
            self.event_name = value
        elif field_name == "data":
            self.data_lines.append(value)
        return None

    def feed(self, chunk: bytes) -> dict[str, Any] | None:
        try:
            self.buffer += self.decoder.decode(chunk)
        except UnicodeDecodeError:
            raise _failure("Toolbox returned a malformed event stream.") from None
        while "\n" in self.buffer:
            line, self.buffer = self.buffer.split("\n", 1)
            result = self._consume_line(line.removesuffix("\r"))
            if result is not None:
                return result
        return None

    def finish(self) -> dict[str, Any] | None:
        try:
            self.buffer += self.decoder.decode(b"", final=True)
        except UnicodeDecodeError:
            raise _failure("Toolbox returned a malformed event stream.") from None
        if self.buffer:
            result = self._consume_line(self.buffer.removesuffix("\r"))
            if result is not None:
                return result
        return self._dispatch()


class _Client:
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection
        self.session_id: str | None = None
        self.call_started = False
        self.in_callback = False

    def _headers(self) -> dict[str, str]:
        headers = {
            "Authorization": f"Bearer {self.connection.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Accept-Encoding": "identity",
            "MCP-Protocol-Version": PROTOCOL_VERSION,
        }
        if self.session_id is not None:
            headers["Mcp-Session-Id"] = self.session_id
        return headers

    def _capture_session(self, response: httpx2.Response) -> None:
        value = response.headers.get("mcp-session-id")
        if value is None:
            return
        if (SESSION_PATTERN.fullmatch(value) is None
                or self.connection.token in value):
            raise _failure("Toolbox returned an invalid session header.")
        self.session_id = value

    def _decode_rpc(self, message: Any, request_id: str) -> dict[str, Any]:
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or message.get("id") != request_id
                or ("result" in message) == ("error" in message)):
            raise _failure("Toolbox returned an uncorrelated JSON-RPC response.")
        encoded = _encode(message)
        if self.connection.token.encode() in encoded:
            raise _failure(TOOLBOX_CREDENTIAL_MATERIAL)
        if "error" in message:
            raise _failure("Toolbox rejected the request.", code="provider_rejected")
        result = message["result"]
        if not isinstance(result, dict):
            raise _failure("Toolbox returned an invalid result.")
        return result

    async def _read_json(self, response: httpx2.Response, request_id: str) -> dict[str, Any]:
        raw = bytearray()
        async for chunk in response.aiter_bytes():
            if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                raise _failure("Toolbox response exceeds the bounded limit.", code="response_too_large")
            raw.extend(chunk)
        if self.connection.token.encode() in raw:
            raise _failure(TOOLBOX_CREDENTIAL_MATERIAL)
        try:
            data = json.loads(bytes(raw).decode("utf-8"), parse_constant=_reject_constant)
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise _failure("Toolbox returned a malformed JSON-RPC response.") from None
        return self._decode_rpc(data, request_id)

    async def _read_sse(self, response: httpx2.Response, request_id: str) -> dict[str, Any]:
        parser = _SseEventParser(self._decode_rpc, token=self.connection.token, request_id=request_id)
        total = 0
        async for chunk in response.aiter_bytes():
            total += len(chunk)
            if total > MAX_RESPONSE_BYTES:
                raise _failure("Toolbox response exceeds the bounded limit.", code="response_too_large")
            result = parser.feed(chunk)
            if result is not None:
                return result
        result = parser.finish()
        if result is not None:
            return result
        raise _failure("Toolbox returned an incomplete event stream.")

    @staticmethod
    def _raise_status(status_code: int) -> None:
        if status_code in {401, 403}:
            raise _failure("Toolbox denied the request.", code="access_denied", status_code=status_code,
                           rejected=True)
        if 300 <= status_code < 400:
            raise _failure("Toolbox redirected the request; redirects are not followed.",
                           code="provider_rejected", status_code=status_code)
        raise _failure("Toolbox rejected the request.", code="provider_rejected",
                       status_code=status_code, retryable=status_code in {408, 429} or status_code >= 500)

    async def _before_tool_call(
        self, tool_call: bool, before_call: Callable[[], Awaitable[None]] | None,
    ) -> None:
        if not tool_call:
            return
        if before_call is not None:
            self.in_callback = True
            await before_call()
            self.in_callback = False
        self.call_started = True

    async def _consume_response(
        self, response: httpx2.Response, *, request_id: str | None, notification: bool,
    ) -> dict[str, Any] | None:
        if notification:
            if not 200 <= response.status_code < 300:
                self._raise_status(response.status_code)
            self._capture_session(response)
            return None
        if response.status_code != 200:
            self._raise_status(response.status_code)
        self._capture_session(response)
        if response.headers.get("content-encoding", "identity").strip().lower() != "identity":
            raise _failure("Toolbox returned an unsupported response encoding.")
        media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if media_type == "application/json":
            return await self._read_json(response, request_id or "")
        if media_type == "text/event-stream":
            return await self._read_sse(response, request_id or "")
        raise _failure("Toolbox returned an unsupported response type.")

    async def _post(self, payload: bytes, *, request_id: str | None, notification: bool,
                    tool_call: bool = False,
                    before_call: Callable[[], Awaitable[None]] | None = None) -> dict[str, Any] | None:
        options: dict[str, Any] = {
            "timeout": REQUEST_TIMEOUT_SECONDS, "follow_redirects": False, "trust_env": False,
        }
        sent = False
        try:
            async with httpx2.AsyncClient(**options) as client:
                request = client.build_request(
                    "POST", self.connection.endpoint, headers=self._headers(), content=payload,
                )
                await self._before_tool_call(tool_call, before_call)
                sent = True
                response = await client.send(request, stream=True)
                async with aclosing(response):
                    return await self._consume_response(
                        response, request_id=request_id, notification=notification,
                    )
        except (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout):
            if self.in_callback:
                raise
            raise _failure("Toolbox is unreachable.", code="connection_unavailable",
                           dispatched=False) from None
        except httpx2.TimeoutException:
            if self.in_callback:
                raise
            raise _failure(TOOLBOX_TIMEOUT, code="timeout",
                           dispatched=sent) from None
        except httpx2.HTTPError:
            if self.in_callback:
                raise
            raise _failure("Toolbox transport failed.", code="transport_error",
                           dispatched=sent) from None

    async def _rpc(self, method: str, params: dict[str, Any], *,
                   before_call: Callable[[], Awaitable[None]] | None = None) -> dict[str, Any]:
        request_id = secrets.token_hex(16)
        payload = _encode({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        result = await self._post(payload, request_id=request_id, notification=False,
                                  tool_call=method == "tools/call", before_call=before_call)
        assert result is not None
        return result

    async def initialize(self) -> None:
        result = await self._rpc("initialize", {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "taskonaut", "version": "1"},
        })
        capabilities = result.get("capabilities")
        server = result.get("serverInfo")
        if result.get("protocolVersion") != PROTOCOL_VERSION:
            raise _failure("Toolbox negotiated an unsupported MCP protocol.", code="protocol_error")
        if not isinstance(capabilities, dict) or not isinstance(capabilities.get("tools"), dict):
            raise _failure("Toolbox did not advertise the tools capability.")
        if not isinstance(server, dict) or not isinstance(server.get("name"), str) or not server["name"]:
            raise _failure("Toolbox returned an invalid server identity.")
        payload = _encode({"jsonrpc": "2.0", "method": "notifications/initialized"})
        await self._post(payload, request_id=None, notification=True)

    @staticmethod
    def _append_catalog_tools(
        tools: list[RemoteTool], names: set[str], listed: int, page_tools: list[Any],
    ) -> int:
        for item in page_tools:
            listed += 1
            if listed > MAX_CATALOG_TOOLS:
                raise _failure("Toolbox tool catalog exceeds the tool limit.")
            tool = _parse_tool(item)
            if tool.name in names:
                raise _failure("Toolbox returned a duplicate tool name.")
            names.add(tool.name)
            tools.append(tool)
        return listed

    async def list_tools(self) -> list[RemoteTool]:
        tools: list[RemoteTool] = []
        names: set[str] = set()
        cursors: set[str] = set()
        cursor: str | None = None
        listed = 0
        for _ in range(MAX_CATALOG_PAGES):
            params = {} if cursor is None else {"cursor": cursor}
            result = await self._rpc("tools/list", params)
            page_tools = result.get("tools")
            next_cursor = result.get("nextCursor")
            if not isinstance(page_tools, list):
                raise _failure(TOOLBOX_INVALID_CATALOG)
            if next_cursor is not None and (
                not isinstance(next_cursor, str) or not 1 <= len(next_cursor) <= MAX_CURSOR_LENGTH
            ):
                raise _failure(TOOLBOX_INVALID_CATALOG)
            listed = self._append_catalog_tools(tools, names, listed, page_tools)
            if next_cursor is None:
                return tools
            if next_cursor in cursors:
                raise _failure("Toolbox tool catalog repeated a cursor.")
            cursors.add(next_cursor)
            cursor = next_cursor
        raise _failure("Toolbox tool catalog exceeds the page limit.")

    async def call_tool(self, name: str, arguments: dict[str, Any], *,
                        before_call: Callable[[], Awaitable[None]] | None = None) -> dict[str, Any]:
        return await self._rpc("tools/call", {"name": name, "arguments": arguments}, before_call=before_call)


def _validate_result_content(content: Any) -> None:
    if not isinstance(content, list) or len(content) > MAX_RESULT_ITEMS:
        raise _failure(TOOLBOX_INVALID_RESULT)
    for item in content:
        if (not isinstance(item, dict) or set(item) - CONTENT_KEYS
                or item.get("type") != "text" or not isinstance(item.get("text"), str)):
            raise _failure(TOOLBOX_INVALID_RESULT)


def _validate_result(result: Any, token: str) -> dict[str, Any]:
    if not isinstance(result, dict) or set(result) - RESULT_KEYS:
        raise _failure(TOOLBOX_INVALID_RESULT)
    is_error = result.get("isError")
    if is_error is not None and type(is_error) is not bool:
        raise _failure(TOOLBOX_INVALID_RESULT)
    if is_error is True:
        raise _failure("Toolbox did not complete the tool call.", code="provider_rejected")
    content = result.get("content")
    structured = result.get("structuredContent")
    if content is not None:
        _validate_result_content(content)
    elif structured is None:
        raise _failure(TOOLBOX_INVALID_RESULT)
    if structured is not None and not isinstance(structured, dict):
        raise _failure(TOOLBOX_INVALID_RESULT)
    encoded = _encode(result)
    if len(encoded) > MAX_RESULT_BYTES:
        raise _failure("Toolbox result exceeds the bounded limit.", code="response_too_large")
    if token.encode() in encoded:
        raise _failure(TOOLBOX_CREDENTIAL_MATERIAL)
    return result


async def catalog(source: RemoteSource) -> list[RemoteTool]:
    """Return available tools from the selected Toolbox toolset."""
    connection = _connection(source)
    client = _Client(connection)
    try:
        async with asyncio.timeout(OPERATION_TIMEOUT_SECONDS):
            await client.initialize()
            return await client.list_tools()
    except TimeoutError:
        raise _failure(TOOLBOX_TIMEOUT, code="timeout",
                       dispatched=False) from None


async def invoke(source: RemoteSource, tool: RemoteTool, arguments: dict[str, object], *,
                 before_call: Callable[[], Awaitable[None]] | None = None) -> dict[str, object]:
    """Re-check the admitted tool and schema, then return its bounded MCP result."""
    connection = _connection(source)
    if not isinstance(tool, RemoteTool):
        raise _failure(TOOLBOX_ADMITTED_TOOL_REQUIRED, code="scope_denied",
                       dispatched=False)
    name = tool.name
    admitted_schema = tool.input_schema
    if not isinstance(name, str) or not 1 <= len(name) <= MAX_TOOL_NAME_LENGTH:
        raise _failure(TOOLBOX_ADMITTED_TOOL_REQUIRED, code="scope_denied",
                       dispatched=False)
    if not isinstance(admitted_schema, dict) or admitted_schema.get("type") != "object":
        raise _failure(TOOLBOX_ADMITTED_TOOL_REQUIRED, code="scope_denied",
                       dispatched=False)
    validator = _schema_validator(admitted_schema, dispatched=False)
    encoded = _validate_arguments(arguments, validator)
    if connection.token.encode() in encoded:
        raise _failure("Toolbox arguments contain credential material.", code="invalid_arguments",
                       dispatched=False)
    client = _Client(connection)
    try:
        async with asyncio.timeout(OPERATION_TIMEOUT_SECONDS):
            await client.initialize()
            current = next((item for item in await client.list_tools() if item.name == name), None)
            if current is None:
                raise _failure("Toolbox tool is no longer available.", code="scope_denied",
                               dispatched=False)
            if _canonical_schema(current.input_schema) != _canonical_schema(admitted_schema):
                raise _failure("Toolbox tool schema changed after admission.", code="scope_denied",
                               dispatched=False)
            _validate_arguments(arguments, _schema_validator(current.input_schema, dispatched=False))
            result = await client.call_tool(name, arguments, before_call=before_call)
            return _validate_result(result, connection.token)
    except ConnectorError as error:
        if not client.call_started:
            error.dispatched = False
        raise
    except TimeoutError:
        if client.in_callback:
            raise
        raise _failure(TOOLBOX_TIMEOUT, code="timeout",
                       dispatched=client.call_started) from None
