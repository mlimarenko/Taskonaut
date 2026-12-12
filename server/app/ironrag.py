"""IronRAG source access and explicitly selected, token-scoped MCP tools.

Typed source operations stay library-scoped. The dynamic MCP operation mirrors
the selected token's own catalog and never widens it.
Every wire request, including SDK handshake and cleanup, enters request().
"""

import asyncio
import hashlib
import json
import re
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit, urlunsplit

import httpx2
from mcp import types
from mcp.client import ClientSession
from mcp.client.streamable_http import streamable_http_client
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from pydantic import Field, model_validator

from .capabilities import CapabilityDescriptor
from .connector_errors import ConnectorError
from .connector_schemas import UUID, Args
from .mcp_tools import (
    MAX_CATALOG_PAGES,
    MAX_CURSOR_LENGTH,
    MAX_TOOL_NAME_LENGTH,
    MCP_OPERATIONS,
    MCPToolArgs,
    catalog_names,
)

MAX_RESPONSE_BYTES = 1024 * 1024
MAX_REQUESTS = 12
# Initialize, the initialized notification, every page and the DELETE cleanup.
MAX_CATALOG_REQUESTS = MAX_CATALOG_PAGES + 4
MCP_PATH = "/v1/mcp"
MAX_WINDOW_CHARS = 16_000
# Discovery traverses every visible library before a search can resolve its
# scope, so the whole operation owns one bound instead of a shorter per-message
# timeout that would preempt a healthy source.
OPERATION_TIMEOUT_SECONDS = 120
PROTOCOL_VERSION = "2025-11-25"
REF_PATTERN = r"[a-z0-9][a-z0-9_-]*/[a-z0-9][a-z0-9_-]*"
UUID_PATTERN = r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}"
EDITOR_MARKDOWN = "editor_markdown"
READ_TEXT_REVISION = "ironrag_read_text_revision"
LibraryRef = Annotated[str, Field(pattern=f"^{REF_PATTERN}$", max_length=256)]


def failure(message="IronRAG returned an invalid or incomplete source response.", *, code="invalid_response", dispatched=True):
    return ConnectorError(message, code=code, dispatched=dispatched)


@dataclass(frozen=True)
class IronRAGConnection:
    base_url: str
    library_refs: tuple[str, ...]
    api_key: str = field(repr=False)

    def narrowed(self, library_refs):
        """Validate a nonempty subset without changing endpoint or credential."""
        selected = ironrag_connection({"base_url": self.base_url, "api_key": self.api_key,
                                      "library_refs": library_refs})
        if not set(selected.library_refs) <= set(self.library_refs):
            raise failure("Select only configured IronRAG libraries.", code="scope_denied", dispatched=False)
        return replace(self, library_refs=selected.library_refs)


def ironrag_connection(credentials: Mapping[str, object]) -> IronRAGConnection:
    """Canonical onboarding/grant validation. No discovery, inference or OAuth."""
    message = "Configure an explicit HTTPS base URL, dedicated API key and allowed IronRAG library refs."
    if not isinstance(credentials, Mapping) or credentials.get("enabled") is False:
        raise failure(message, code="not_configured", dispatched=False)
    base, key, refs = (credentials.get(name) for name in ("base_url", "api_key", "library_refs"))
    if not isinstance(base, str) or base != base.strip():
        raise failure(message, code="invalid_configuration", dispatched=False)
    try:
        url = urlsplit(base)
        port = url.port
    except ValueError:
        raise failure(message, code="invalid_configuration", dispatched=False) from None
    path = url.path.rstrip("/")
    if (url.scheme != "https" or not url.hostname or url.username is not None or url.password is not None
            or url.query or url.fragment or port == 0 or "%" in base or "\\" in base
            or any(ord(char) <= 32 or ord(char) == 127 for char in base)
            or any(part in {".", ".."} for part in path.split("/")) or "//" in path
            or path.endswith("/v1/mcp")):
        raise failure(message, code="invalid_configuration", dispatched=False)
    if (not isinstance(key, str) or not key or len(key) > 4096 or key.lower() == "oauth"
            or any(ord(char) <= 32 or ord(char) >= 127 for char in key)
            or not isinstance(refs, list) or not 1 <= len(refs) <= 20
            or any(not isinstance(ref, str) or len(ref) > 256 or re.fullmatch(REF_PATTERN, ref) is None for ref in refs)
            or len(set(refs)) != len(refs)):
        raise failure(message, code="invalid_configuration", dispatched=False)
    return IronRAGConnection(urlunsplit((url.scheme, url.netloc.lower(), path, "", "")), tuple(sorted(refs)), key)


class SearchDocuments(Args):
    library: LibraryRef
    query: str = Field(min_length=1, max_length=4000)
    limit: int = Field(default=5, ge=1, le=10, strict=True)


class ReadDocument(Args):
    library: LibraryRef
    document_id: UUID
    mode: Literal["full", "excerpt"] = "full"
    start_offset: int = Field(default=0, ge=0, strict=True)
    length: int = Field(default=8000, ge=1, le=MAX_WINDOW_CHARS, strict=True)
    continuation_token: str | None = Field(default=None, min_length=1, max_length=8192)
    expected_library_ref: LibraryRef | None = None
    expected_library_id: UUID | None = None
    expected_workspace_id: UUID | None = None
    expected_document_id: UUID | None = None
    expected_revision_id: UUID | None = None
    expected_start_offset: int | None = Field(default=None, ge=0, strict=True)
    expected_total_length: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode="after")
    def continuation(self):
        pins = (self.expected_library_ref, self.expected_library_id, self.expected_workspace_id,
                self.expected_document_id, self.expected_revision_id, self.expected_start_offset)
        if self.continuation_token is None:
            if any(pin is not None for pin in pins) or self.expected_total_length is not None:
                raise ValueError("Window expectations require a continuation token.")
        elif (self.start_offset or any(pin is None for pin in pins)
              or "expected_total_length" not in self.model_fields_set
              or self.expected_library_ref != self.library or self.expected_document_id != self.document_id
              or (self.expected_total_length is not None
                  and self.expected_start_offset >= self.expected_total_length)):
            raise ValueError("Continuation must preserve the library, document, revision and next window.")
        return self


class ReadTextRevision(Args):
    library: LibraryRef
    document_id: UUID
    revision_id: UUID
    length: int = Field(ge=1, le=MAX_WINDOW_CHARS, strict=True)


MCP_OPERATION = MCP_OPERATIONS["ironrag"]
TOOLS = {
    "ironrag_search_documents": CapabilityDescriptor(
        "ironrag", False, SearchDocuments,
        "Find source candidates in one allowed library. Hits are not complete body evidence or an exhaustive inventory.",
        operation="ironrag_search_documents", remote_inference=True,
    ),
    "ironrag_read_document": CapabilityDescriptor(
        "ironrag", False, ReadDocument,
        "Read one revision-pinned source window. Follow next_arguments while has_more; full mode may still be partial.",
        operation="ironrag_read_document", remote_inference=True,
    ),
    READ_TEXT_REVISION: CapabilityDescriptor(
        "ironrag", False, ReadTextRevision,
        "Read up to length characters of stored Markdown from the start of an exact, currently readable revision. "
        "No inference or continuation. Fails if the revision changed or the stored response is too large.",
        operation=READ_TEXT_REVISION, remote_inference=False, timeout_seconds=OPERATION_TIMEOUT_SECONDS,
    ),
    MCP_OPERATION: CapabilityDescriptor(
        "ironrag", True, MCPToolArgs,
        "Use the selected IronRAG MCP connection. Call with method tools/list to get IronRAG's tool names and input "
        "schemas; if nextCursor is present, pass it as cursor for the next page. Call a tool with method tools/call, "
        "its exact name, and arguments matching its inputSchema. IronRAG authorizes every call with the selected "
        "connection's token and accounts for its own consumption.",
        operation=MCP_OPERATION, approval="never", replayable=False, remote_inference=False,
        timeout_seconds=OPERATION_TIMEOUT_SECONDS, max_bytes=MAX_RESPONSE_BYTES,
    ),
}
# IronRAG reserves and settles its own query embedding and document vision calls.
PROVIDER_METERED = frozenset(name for name, tool in TOOLS.items() if tool.inference_classification == "inference")
# Only the typed source operations retain captures; the dynamic catalog is a
# token-scoped transport, not source evidence.
READS = frozenset(TOOLS) - {MCP_OPERATION}
SOURCE_KINDS = {"ironrag_search_documents": "search", "ironrag_read_document": "read", READ_TEXT_REVISION: "read"}


def source_capture(name, value):
    """Keep validated original provider coordinates even after redaction changes length."""
    data = value.get("data", {})
    if not isinstance(data, dict):
        data = {}
    start, end, total = (data.get(key) for key in ("sliceStartOffset", "sliceEndOffset", "totalContentLength"))
    is_read = SOURCE_KINDS.get(name) == "read"
    complete = (is_read and data.get("readabilityState") == "readable"
                and start == 0 and total is not None and end == total and data.get("hasMore") is False)
    return value, {
        "observed_scope": {key: data[key] for key in
                           ("documentId", "libraryId", "workspaceId", "sourceUri", "representation") if key in data},
        "source_revision": data.get("latestRevisionId"),
        "source_coordinates": ({"unit": "chars", "start": start, "end": end, "total": total,
                                "has_more": data.get("hasMore")} if is_read else {}),
        "readability": data.get("readabilityState", "unknown"),
        "source_completeness": ("complete" if complete else "partial"
                                if is_read and data.get("content") is not None else "unknown"),
    }
RETRY_SAFE_READS = READS


def identity(value):
    return isinstance(value, str) and re.fullmatch(UUID_PATTERN, value)


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _is_trace_context(meta):
    """Only ignore metadata the SDK's W3C propagator can reproduce exactly."""
    if not isinstance(meta, dict) or not meta or not all(isinstance(value, str) for value in meta.values()):
        return False
    propagator = TraceContextTextMapPropagator()
    canonical = {}
    propagator.inject(canonical, context=propagator.extract(meta))
    return canonical == meta


def local_schema(value):
    """Refuse provider schemas whose refs would resolve outside the document."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            for key, nested in item.items():
                if key in {"$ref", "$dynamicRef", "$recursiveRef"} and (
                        not isinstance(nested, str) or not nested.startswith("#")):
                    return False
                stack.append(nested)
        elif isinstance(item, list):
            stack.extend(item)
    return True


def scoped(value, library, *, document_id=None):
    if (not isinstance(value, dict) or value.get("libraryId") != library["libraryId"]
            or value.get("workspaceId") != library["workspaceId"]
            or not identity(value.get("documentId"))
            or (document_id is not None and value["documentId"] != document_id)):
        raise failure("IronRAG source identity is outside the selected library.", code="scope_denied")


def preserved_failure(error):
    if isinstance(error, (ConnectorError, PermissionError, asyncio.CancelledError)):
        return error
    if isinstance(error, BaseExceptionGroup):
        for child in error.exceptions:
            found = preserved_failure(child)
            if found is not None:
                return found
    return None


def source_projection(result, api_key):
    """Redact only after raw scope/window validation; coordinates stay original.

    Opaque navigation and provenance values cannot be rewritten safely. Reject
    a pathological credential collision there instead of leaking or corrupting it.
    """
    applied = False
    protected = {"documentId", "libraryId", "workspaceId", "latestRevisionId", "continuationToken",
                 "continuation_token", "revisionId", "chunkId", "entityId", "relationId", "library",
                 "document_id", "mode", "expected_library_ref", "expected_library_id", "expected_workspace_id",
                 "expected_document_id", "expected_revision_id", "sourceUri", "next_arguments", "coverage",
                 "sliceStartOffset", "sliceEndOffset", "totalContentLength", "hasMore", "start_offset", "length",
                 "expected_start_offset", "expected_total_length", "representation"}

    def sanitize(value, key=None, navigation=False):
        nonlocal applied
        navigation = navigation or key == "next_arguments"
        if isinstance(value, str):
            if api_key not in value:
                return value
            if navigation or key in protected:
                raise failure("IronRAG source navigation conflicts with credential redaction.", code="source_unavailable")
            applied = True
            return value.replace(api_key, "[redacted]")
        if isinstance(value, list):
            return [sanitize(item, navigation=navigation) for item in value]
        if isinstance(value, dict):
            if any(isinstance(name, str) and (navigation or name in protected) and api_key in name for name in value):
                raise failure("IronRAG source navigation conflicts with credential redaction.", code="source_unavailable")
            return {sanitize(name): sanitize(item, name, navigation) for name, item in value.items()}
        return value

    projected = sanitize(result)
    projected["redaction"] = {"applied": applied, "source_offsets": "original",
                              "visible_text_is_source_identical": not applied}
    return projected


class _BoundedStream(httpx2.AsyncByteStream):
    """Stream one MCP response while enforcing the source byte ceiling."""

    def __init__(self, response, client):
        self.response = response
        self.client = client
        self.bytes = 0

    async def __aiter__(self):
        async for chunk in self.response.aiter_bytes():
            self.bytes += len(chunk)
            if self.bytes > MAX_RESPONSE_BYTES:
                raise failure("IronRAG response exceeds the bounded source limit.", code="response_too_large")
            yield chunk

    async def aclose(self):
        try:
            await self.response.aclose()
        finally:
            await self.client.aclose()


class IronRAG:
    def __init__(self, connectors):
        self.connectors = connectors
        # Duck-typed ConnectorEffect installed for the selected admission.
        self.lifecycle: Any = None

    async def request(self, method, path, *, credentials, headers=None, content=None, params=None):
        """Only network owner; CanonicalConnectorExecution must guard this method.

        MCP responses are streamed to the client because IronRAG completes a
        tool call on the open streamable-HTTP response. Non-MCP reads keep one
        bounded buffered response; redirects are never followed.
        """
        config = ironrag_connection(credentials)
        mcp = path == MCP_PATH and method in {"POST", "GET", "DELETE"}
        membership = method == "GET" and re.fullmatch(r"/v1/content/libraries/[a-f0-9-]{36}/documents", path)
        stored_text = (method == "GET" and re.fullmatch(rf"/v1/content/documents/{UUID_PATTERN}/source", path)
                       and isinstance(params, dict) and set(params) == {"revisionId", "representation"}
                       and identity(params["revisionId"]) and params["representation"] == EDITOR_MARKDOWN)
        if not (mcp or membership or stored_text):
            raise failure("Invalid internal IronRAG request.", dispatched=False)
        selected_headers = {key: value for key, value in (headers or {}).items()
                            if key.lower() not in {"authorization", "cookie", "origin", "host"}}
        selected_headers["Authorization"] = f"Bearer {config.api_key}"
        client = httpx2.AsyncClient(timeout=15, follow_redirects=False, trust_env=False)
        streamed = False
        try:
            if mcp:
                built = client.build_request(
                    method, config.base_url + path, headers=selected_headers,
                    content=content, params=params,
                )
                response = await client.send(built, stream=True)
                if not 200 <= response.status_code < 300:
                    raise ConnectorError("IronRAG rejected the source request.", code="provider_rejected",
                                         dispatched=True, status_code=response.status_code)
                response_headers = {key: value for key, value in response.headers.items()
                                    if key not in {"content-encoding", "content-length"}}
                streamed = True
                return httpx2.Response(response.status_code, headers=response_headers,
                                       stream=_BoundedStream(response, client),
                                       request=built)
            async with client.stream(method, config.base_url + path, headers=selected_headers,
                                     content=content, params=params) as response:
                if not 200 <= response.status_code < 300:
                    raise ConnectorError("IronRAG rejected the source request.", code="provider_rejected",
                                         dispatched=True, status_code=response.status_code)
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                        raise failure("IronRAG response exceeds the bounded source limit.", code="response_too_large")
                    raw.extend(chunk)
                # aiter_bytes decoded the body; do not make the SDK decode it twice.
                response_headers = {key: value for key, value in response.headers.items()
                                    if key not in {"content-encoding", "content-length"}}
                return httpx2.Response(response.status_code, headers=response_headers, content=bytes(raw))
        except httpx2.HTTPError:
            raise failure("IronRAG source transport failed.", code="transport_error") from None
        finally:
            if not streamed:
                await client.aclose()

    @asynccontextmanager
    async def _session(self, credentials, *, limit=MAX_REQUESTS, before_send=None, guard=None):
        """Open one bounded MCP session; the SDK never bypasses request()."""
        config = ironrag_connection(credentials)
        endpoint = config.base_url + MCP_PATH
        requests = 0
        denied = None

        async def send(request):
            nonlocal requests, denied
            if denied is not None:
                raise denied
            # The SDK's server-initiated GET stream and DELETE cleanup are
            # auxiliary: their failures must not consume a tool-call denial or
            # invalidate a payload that its own POST already returned.
            auxiliary = request.method in {"GET", "DELETE"}
            try:
                # GET retries are unbounded by the tool budget; the DELETE
                # cleanup is bounded like every other non-GET request.
                if request.method != "GET":
                    requests += 1
                    if requests > limit:
                        raise failure("IronRAG request budget exceeded.", code="request_limit")
                if str(request.url) != endpoint:
                    raise failure("IronRAG transport attempted an unexpected endpoint.", code="scope_denied", dispatched=False)
                if before_send is not None:
                    await before_send()
                content = await request.aread()
                if guard is not None:
                    await guard(request.method, content)
                return await self.request(request.method, MCP_PATH, credentials=credentials,
                                          headers=request.headers, content=content)
            except Exception as error:
                # The SDK can consume background GET/cleanup errors. Preserve
                # authority denial and never return a payload after that denial.
                if not auxiliary:
                    denied = error
                raise

        try:
            async with (
                asyncio.timeout(OPERATION_TIMEOUT_SECONDS),
                httpx2.AsyncClient(transport=httpx2.MockTransport(send), timeout=15) as client,
                streamable_http_client(endpoint, http_client=client,
                                       max_sse_event_size=MAX_RESPONSE_BYTES) as streams,
                ClientSession(*streams, read_timeout_seconds=OPERATION_TIMEOUT_SECONDS) as session,
            ):
                initialized = await session.initialize()
                if initialized.protocol_version != PROTOCOL_VERSION:
                    raise failure("IronRAG negotiated an unsupported protocol.", code="protocol_error")
                yield session, config
                if denied is not None:
                    raise denied
        except BaseException as error:
            if denied is not None:
                raise denied from None
            known = preserved_failure(error)
            if known is not None:
                raise known from None
            if isinstance(error, TimeoutError):
                raise failure("IronRAG did not answer within the allotted time.", code="timeout", dispatched=False) from None
            if not isinstance(error, Exception):
                raise
            raise failure("IronRAG source protocol failed.", code="protocol_error") from None

    async def _operation(self, credentials, operation):
        async with self._session(credentials) as (session, config):
            # The typed source contract stays strict: a changed catalog needs
            # explicit review rather than silent reinterpretation.
            listing = await session.list_tools()
            names = {tool.name for tool in listing.tools}
            required = {"list_libraries", "search_documents", "read_document"}
            if not required <= names or listing.next_cursor is not None:
                raise failure("IronRAG key lacks a finite source tool catalog.", code="scope_denied")
            # The current canonical descriptors have no outputSchema. Do not
            # let an untrusted schema cause the SDK's validator to fetch $refs
            # outside request(). A changed contract needs explicit review.
            if any(tool.output_schema is not None for tool in listing.tools if tool.name in required):
                raise failure("IronRAG source output contract changed.", code="protocol_error")
            return await operation(session, config)

    @staticmethod
    def _catalog_page(listing, api_key):
        """Raw provider names and input schemas from one bounded tools/list page."""
        cursor = listing.next_cursor
        if cursor is not None and (not isinstance(cursor, str) or not 1 <= len(cursor) <= MAX_CURSOR_LENGTH):
            raise failure("IronRAG returned an invalid tool catalog cursor.", code="invalid_response")
        page = []
        for tool in listing.tools:
            if (not isinstance(tool.name, str) or not 1 <= len(tool.name) <= MAX_TOOL_NAME_LENGTH
                    or not isinstance(tool.input_schema, dict) or not local_schema(tool.input_schema)
                    or (tool.output_schema is not None and not local_schema(tool.output_schema))):
                raise failure("IronRAG returned an invalid tool catalog.", code="invalid_response")
            page.append(tool.model_dump(by_alias=True, exclude_none=True))
        if api_key.encode() in encode({"tools": page, "nextCursor": cursor}):
            raise failure("IronRAG returned credential material.", code="invalid_response")
        return page, cursor

    async def _validated_page(self, session, cursor, config):
        listing = await session.list_tools(
            params=None if cursor is None else types.PaginatedRequestParams(cursor=cursor),
        )
        return self._catalog_page(listing, config.api_key)

    async def _catalog(self, session, config):
        """Current token catalog names; pages stay the shared helper's concern."""
        async def page(cursor):
            tools, cursor = await self._validated_page(session, cursor, config)
            return [tool["name"] for tool in tools], cursor

        return await catalog_names(page)

    async def _tool(self, session, name, arguments):
        result = await session.call_tool(name, arguments)
        if result.is_error or not isinstance(result.structured_content, dict):
            raise failure("IronRAG could not return the requested source.", code="source_unavailable")
        return result.structured_content

    async def _libraries(self, session, config):
        # Discovery is not exposed to the model and never widens configured refs.
        payload = await self._tool(session, "list_libraries", {})
        rows = payload.get("libraries")
        if not isinstance(rows, list):
            raise failure()
        found = {}
        for row in rows:
            if not isinstance(row, dict):
                raise failure()
            ref = row.get("ref")
            if ref in config.library_refs:
                if (ref in found or not identity(row.get("libraryId")) or not identity(row.get("workspaceId"))
                        or row.get("supportsRead") is not True or row.get("supportsSearch") is not True):
                    raise failure()
                found[ref] = row
        if set(found) != set(config.library_refs):
            raise failure("IronRAG key cannot discover the configured libraries.", code="scope_denied")
        return found

    async def _document_member(self, credentials, library, document_id):
        response = await self.request(
            "GET", f"/v1/content/libraries/{library['libraryId']}/documents", credentials=credentials,
            params={"ids": document_id, "limit": 1},
        )
        membership = response.json()
        items = membership.get("items") if isinstance(membership, dict) else None
        if (not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict)
                or items[0].get("id") != document_id
                or items[0].get("libraryId") != library["libraryId"]
                or items[0].get("workspaceId") != library["workspaceId"]):
            raise failure("Document is not a member of the selected IronRAG library.", code="scope_denied")
        return items[0]

    async def _read_text_revision(self, session, config, credentials, library, args):
        member = await self._document_member(credentials, library, args.document_id)
        if member.get("readableRevisionId") != args.revision_id:
            raise failure("The requested IronRAG revision is not currently readable.", code="source_changed")
        response = await self.request(
            "GET", f"/v1/content/documents/{args.document_id}/source", credentials=credentials,
            headers={"Accept": "text/markdown"},
            params={"revisionId": args.revision_id, "representation": EDITOR_MARKDOWN},
        )
        if (response.status_code != 200
                or response.headers.get("content-type", "").partition(";")[0].strip().lower() != "text/markdown"):
            raise failure()
        try:
            text = response.content.decode("utf-8")
        except UnicodeDecodeError:
            raise failure() from None
        if not text.strip():
            raise failure("IronRAG has no readable stored text for this revision.", code="source_unavailable")

        # A library ref can be renamed or rebound without changing its documents.
        selected = (await self._libraries(session, config))[args.library]
        if (selected["libraryId"], selected["workspaceId"]) != (library["libraryId"], library["workspaceId"]):
            raise failure("The selected IronRAG library changed during the read.", code="scope_denied")
        current = await self._document_member(credentials, selected, args.document_id)
        if (current.get("readableRevisionId") != args.revision_id
                or current.get("visibilityIntentId") != member.get("visibilityIntentId")):
            raise failure("The requested IronRAG revision changed during the read.", code="source_changed")
        content = text[:args.length]
        key = credentials["api_key"]
        if 0 <= text.find(key, max(0, len(content) - len(key) + 1)) < len(content):
            raise failure("The IronRAG text window splits a redacted credential.", code="source_unavailable")
        more = len(content) < len(text)
        return {"data": {
            "documentId": current["id"], "libraryId": current["libraryId"], "workspaceId": current["workspaceId"],
            "latestRevisionId": current["readableRevisionId"], "representation": EDITOR_MARKDOWN,
            "content": content, "readabilityState": "readable", "sliceStartOffset": 0,
            "sliceEndOffset": len(content), "totalContentLength": len(text), "hasMore": more,
        }, "scope": {"library": args.library}, "coverage": {"has_more": more}, "next_arguments": None}

    async def tool_names(self, credentials, *, before_send):
        """Every exact tool name the selected token may call, across bounded pages."""
        async with self._session(credentials, limit=MAX_CATALOG_REQUESTS, before_send=before_send) as (session, config):
            return await self._catalog(session, config)

    @staticmethod
    def _mcp_result(result, api_key):
        if result.is_error is True:
            raise ConnectorError(
                "IronRAG MCP did not confirm the tool call. Inspect its state in IronRAG before repeating it.",
                code="provider_rejected", dispatched=True,
            )
        payload = result.model_dump(by_alias=True, exclude_none=True)
        payload.pop("resultType", None)
        if not isinstance(payload.get("content"), list) or api_key.encode() in encode(payload):
            raise failure("IronRAG MCP returned an invalid tool result.", code="invalid_response")
        return payload

    async def _mcp_page(self, session, request, config):
        page, cursor = await self._validated_page(session, request.cursor, config)
        return {"tools": page, **({"nextCursor": cursor} if cursor is not None else {})}

    async def _mcp(self, credentials, request, lifecycle):
        """One admitted MCP command: prepare, claim the exact POST, then observe."""
        config = ironrag_connection(credentials)
        if request.method == "tools/list":
            params = {} if request.cursor is None else {"cursor": request.cursor}
        else:
            params = {"name": request.name, "arguments": request.arguments or {}}
        try:
            encoded = encode(params)
        except (TypeError, ValueError):
            raise failure("IronRAG MCP arguments are not finite JSON.", code="invalid_response", dispatched=False) from None
        if len(encoded) > MAX_RESPONSE_BYTES or config.api_key.encode() in encoded:
            raise failure("IronRAG MCP arguments are too large or contain credential material.",
                          code="invalid_response", dispatched=False)
        receipt = {"method": request.method, "parameters_sha256": hashlib.sha256(encoded).hexdigest()}
        sent = False

        async def claim(method, content):
            nonlocal sent
            if method != "POST":
                return
            try:
                message = json.loads(content)
            except ValueError:
                raise failure("IronRAG MCP request is not valid JSON.", code="protocol_error",
                              dispatched=False) from None
            if not isinstance(message, dict) or message.get("method") != request.method:
                return
            remote = message.get("params", {})
            if isinstance(remote, dict) and _is_trace_context(remote.get("_meta")):
                del remote["_meta"]
            if sent or remote != params:
                raise failure("IronRAG MCP would dispatch an unexpected request.", code="protocol_error",
                              dispatched=False)
            await lifecycle.claim("POST", config.base_url + MCP_PATH, receipt)
            sent = True

        try:
            async with self._session(credentials, limit=MAX_CATALOG_REQUESTS, guard=claim) as (session, config):
                if request.method == "tools/list":
                    await lifecycle.prepare(None, receipt)
                    payload = await self._mcp_page(session, request, config)
                else:
                    # Name admission is the token's current catalog in this session,
                    # never a cached or previously granted list.
                    names = await self._catalog(session, config)
                    if request.name not in names:
                        raise failure("IronRAG MCP tool is not in the token's current catalog.",
                                      code="scope_denied", dispatched=False)
                    await lifecycle.prepare(None, receipt)
                    result = await session.call_tool(request.name, request.arguments or {})
                    payload = self._mcp_result(result, config.api_key)
            if not sent:
                raise failure("IronRAG MCP did not dispatch the selected request.", code="protocol_error", dispatched=False)
            await lifecycle.observe("confirmed", "acknowledged_identity", None)
            return payload
        except ConnectorError as error:
            error.dispatched = sent
            raise

    async def verify(self, credentials):
        async def verify(session, config):
            await self._libraries(session, config)
            return "IronRAG libraries: " + ", ".join(config.library_refs)
        return await self._operation(credentials, verify)

    async def call(self, name, arguments, *, instance_id: str, run=None):
        if name == MCP_OPERATION:
            if self.lifecycle is None:
                raise failure("IronRAG MCP requires an admitted tool call.",
                              code="unsupported_operation", dispatched=False)
            lifecycle = self.lifecycle
            request = MCPToolArgs.model_validate(arguments)
            return await self._mcp(await self.connectors.credentials(instance_id), request, lifecycle)
        if name not in TOOLS:
            raise failure("Unsupported IronRAG source operation.", code="unsupported_operation", dispatched=False)
        args = TOOLS[name][2].model_validate(arguments)
        credentials = await self.connectors.credentials(instance_id)
        config = ironrag_connection(credentials)
        if args.library not in config.library_refs:
            raise failure("Select only configured IronRAG libraries.", code="scope_denied", dispatched=False)

        async def read(session, config):
            library = (await self._libraries(session, config))[args.library]
            if isinstance(args, ReadDocument) and args.continuation_token is not None and (
                library["libraryId"].lower() != args.expected_library_id
                or library["workspaceId"].lower() != args.expected_workspace_id
            ):
                raise failure("IronRAG continuation library identity changed.", code="source_changed")
            if isinstance(args, SearchDocuments):
                payload = await self._tool(session, "search_documents", {
                    "libraries": [args.library], "query": args.query, "limit": args.limit,
                    "includeReferences": True, "includeUnreadable": False,
                })
                hits = payload.get("hits")
                if (payload.get("query") != args.query or payload.get("libraries") != [args.library]
                        or not isinstance(hits, list) or len(hits) > args.limit):
                    raise failure()
                for hit in hits:
                    scoped(hit, library)
                return {"data": payload, "scope": {"library": args.library},
                        "coverage": {"has_more": None}, "next_arguments": None}
            if isinstance(args, ReadTextRevision):
                return await self._read_text_revision(session, config, credentials, library, args)
            await self._document_member(credentials, library, args.document_id)
            remote = {"documentId": args.document_id, "includeReferences": True}
            if args.continuation_token:
                remote["continuationToken"] = args.continuation_token
            else:
                remote.update(mode=args.mode, startOffset=args.start_offset, length=args.length)
            payload = await self._tool(session, "read_document", remote)
            scoped(payload, library, document_id=args.document_id)
            start, end, total = (payload.get(key) for key in ("sliceStartOffset", "sliceEndOffset", "totalContentLength"))
            more, token, content = (payload.get(key) for key in ("hasMore", "continuationToken", "content"))
            if (type(more) is not bool or type(start) is not int or type(end) is not int or not 0 <= start <= end
                    or payload.get("readabilityState") not in {"readable", "processing", "failed", "unavailable"}
                    or (content is not None and (not isinstance(content, str) or len(content) != end - start
                                                or len(content) > MAX_WINDOW_CHARS
                                                or (not args.continuation_token and len(content) > args.length)))
                    or (payload.get("readabilityState") == "readable" and content is None)
                    or (total is not None and (type(total) is not int or not end <= total
                                              or (content is not None and more != (end < total))))
                    or (more and (not isinstance(token, str) or not 1 <= len(token) <= 8192
                                  or token == args.continuation_token or content is None or end <= start))
                    or (content is not None and not identity(payload.get("latestRevisionId")))):
                raise failure()
            expected_start = args.expected_start_offset if args.continuation_token else args.start_offset
            if (start != expected_start or (args.continuation_token and (
                not identity(payload.get("latestRevisionId"))
                or payload["latestRevisionId"].lower() != args.expected_revision_id
                or (args.expected_total_length is not None and total != args.expected_total_length)
            ))):
                raise failure("IronRAG source revision or window changed; restart the read.", code="source_changed")
            next_args = ({**args.model_dump(), "start_offset": 0, "continuation_token": token,
                          "expected_library_ref": args.library, "expected_library_id": library["libraryId"],
                          "expected_workspace_id": library["workspaceId"], "expected_document_id": args.document_id,
                          "expected_revision_id": payload["latestRevisionId"], "expected_start_offset": end,
                          "expected_total_length": total} if more else None)
            return {"data": payload, "scope": {"library": args.library},
                    "coverage": {"has_more": more}, "next_arguments": next_args}

        return source_projection(await self._operation(credentials, read), config.api_key)
