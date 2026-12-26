"""Read-only GlitchTip error-group summaries through the native MCP server.

GlitchTip exposes one OAuth-protected MCP resource (``/mcp``) with the single
``mcp:errors:read`` scope and the single ``list_error_groups`` tool that returns
aggregate group fields. Taskonaut never falls back to the Sentry REST API, an
event payload, logs or a station credential: a changed server catalog fails
closed instead of exposing whatever else a server lists.
"""

import asyncio
import base64
import hashlib
import hmac
import re
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Annotated
from urllib.parse import urlsplit, urlunsplit

import httpx2
from mcp.client import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import Field

from .capabilities import CapabilityDescriptor
from .connector_errors import ConnectorError
from .connector_schemas import Args

PROVIDER = "glitchtip"
OPERATION = "glitchtip_error_groups"
READ_TOOL = "list_error_groups"
SCOPE = "mcp:errors:read"
PROTOCOL_VERSION = "2025-11-25"
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_REQUESTS = 48
OPERATION_TIMEOUT_SECONDS = 30
REF_PATTERN = r"[a-z0-9][a-z0-9_-]{0,199}/[a-z0-9][a-z0-9_-]{0,49}"
GROUP_ID_PATTERN = r"[1-9][0-9]{0,18}"
GROUP_FIELDS = frozenset({"id", "project", "level", "status", "count", "first_seen", "last_seen"})
TOOL_SCHEMA_FIELDS = frozenset({"organization_slug", "project_slug", "group_id", "limit"})
TOOL_SCHEMA_TYPES = {
    "organization_slug": frozenset({"string"}),
    "project_slug": frozenset({"string", "null"}),
    "group_id": frozenset({"string", "null"}),
    "limit": frozenset({"integer"}),
}
ProjectRef = Annotated[str, Field(pattern=f"^{REF_PATTERN}$", max_length=252)]


def failure(message="GlitchTip returned an invalid or incomplete source response.", *, code="invalid_response",
            dispatched=True, **kwargs):
    return ConnectorError(message, code=code, dispatched=dispatched, **kwargs)


def pkce_verifier(secret: str, state: str) -> str:
    """A per-state PKCE verifier derived from the server key; never stored.

    The value is unpredictable to the provider and the browser, but the callback
    recomputes it from the same one-time ``state`` row.
    """
    if not isinstance(secret, str) or not secret or not isinstance(state, str) or not state:
        raise failure("The GlitchTip OAuth state is unavailable.", code="invalid_configuration", dispatched=False)
    digest = hmac.digest(secret.encode(), b"taskonaut/glitchtip-pkce-v1:" + state.encode(), "sha256")
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def pkce_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


@dataclass(frozen=True)
class GlitchTipConnection:
    base_url: str
    project_refs: tuple[str, ...]
    token: str = field(repr=False)
    refresh_token: str | None = field(default=None, repr=False)
    expires_at: float | None = None
    kind: str = "oauth"

    def narrowed(self, project_refs):
        """Validate one explicit project subset without changing endpoint or token."""
        selected = glitchtip_connection({"base_url": self.base_url, "token": self.token,
                                         "project_refs": project_refs, "kind": self.kind})
        if not set(selected.project_refs) <= set(self.project_refs):
            raise failure("Select only configured GlitchTip projects.", code="scope_denied", dispatched=False)
        return replace(self, project_refs=selected.project_refs)


def _glitchtip_base_url(base: object, message: str) -> str:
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
            or path != "/mcp"):
        raise failure(message, code="invalid_configuration", dispatched=False)
    return urlunsplit((url.scheme, url.netloc.lower(), path, "", ""))


def _glitchtip_token_scope(
    token: object, refs: object, refresh: object, expires: object, kind: object, message: str,
) -> tuple[str, tuple[str, ...], str | None, float | None, str]:
    if (not isinstance(token, str) or not 1 <= len(token) <= 4096 or token.lower() == "oauth"
            or any(ord(char) <= 32 or ord(char) >= 127 for char in token)
            or not isinstance(refs, list) or len(refs) > 20
            or any(not isinstance(ref, str) or re.fullmatch(REF_PATTERN, ref) is None for ref in refs)
            or len(set(refs)) != len(refs)
            or (refresh is not None and (not isinstance(refresh, str) or not 1 <= len(refresh) <= 4096))
            or (expires is not None and (type(expires) is not float or expires <= 0))
            or kind != "oauth"):
        raise failure(message, code="invalid_configuration", dispatched=False)
    return (token, tuple(sorted(refs)), refresh if isinstance(refresh, str) else None,
            expires if isinstance(expires, float) else None, kind)


def glitchtip_connection(credentials: Mapping[str, object]) -> GlitchTipConnection:
    """Canonical onboarding/grant validation; no DCR, discovery or REST fallback."""
    message = "Connect GlitchTip with its HTTPS MCP endpoint, a read-only OAuth token and exact projects."
    if not isinstance(credentials, Mapping) or credentials.get("enabled") is False:
        raise failure(message, code="not_configured", dispatched=False)
    base_url = _glitchtip_base_url(credentials.get("base_url"), message)
    token, refs, refresh, expires, kind = _glitchtip_token_scope(
        credentials.get("token"), credentials.get("project_refs", []),
        credentials.get("refresh_token"), credentials.get("expires_at"),
        credentials.get("kind", "oauth"), message,
    )
    return GlitchTipConnection(base_url, refs, token, refresh, expires, kind)


class ErrorGroups(Args):
    group_id: str | None = Field(default=None, pattern=f"^{GROUP_ID_PATTERN}$",
                                description="Read one exact error group inside the grant's project.")
    limit: int = Field(default=20, ge=1, le=50, strict=True,
                       description="Bounded page size for recent groups; not an exhaustive inventory.")


TOOLS = {
    OPERATION: CapabilityDescriptor(
        PROVIDER, False, ErrorGroups,
        ("List recent error and fatal groups for the project pinned by the selected GlitchTip grant. "
         "Returns aggregate id, project, level, status, count and first/last seen only; never event "
         "payloads, logs, traces or writes. A limit-bounded list is not an exhaustive inventory."),
        operation=OPERATION, remote_inference=False, timeout_seconds=OPERATION_TIMEOUT_SECONDS,
        max_bytes=MAX_RESPONSE_BYTES,
    ),
}
READS = frozenset(TOOLS)
SOURCE_KINDS = {OPERATION: "search"}


def redact(value, token):
    if isinstance(value, str):
        return value.replace(token, "[redacted]") if token else value
    if isinstance(value, list):
        return [redact(item, token) for item in value]
    if isinstance(value, dict):
        return {redact(name, token) if isinstance(name, str) else name: redact(item, token)
                for name, item in value.items()}
    return value


def _any_of_types(options) -> frozenset[str] | None:
    if not isinstance(options, list) or not options:
        return None
    types = set()
    for option in options:
        if not isinstance(option, dict) or "$ref" in option or option.get("type") is None:
            return None
        declared = option["type"]
        if not isinstance(declared, str):
            return None
        types.add(declared)
    return frozenset(types)


def _declared_types(property_schema) -> frozenset[str] | None:
    """Read a closed scalar type set; refuse refs, unions of objects or unknown forms."""
    if not isinstance(property_schema, dict) or any(
        key in property_schema for key in ("$ref", "allOf", "oneOf", "not")
    ):
        return None
    if "anyOf" in property_schema:
        return _any_of_types(property_schema["anyOf"])
    declared = property_schema.get("type")
    return frozenset({declared}) if isinstance(declared, str) else None


def source_capture(name, value):
    """Project aggregate group references; never claim an event or a full inventory."""
    data = value.get("data", {}) if isinstance(value, dict) else {}
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        groups = []
    scope = [{"project": item.get("project"), "group_id": item.get("id")}
             for item in groups if isinstance(item, dict)]
    seen = [item["last_seen"] for item in groups
            if isinstance(item, dict) and isinstance(item.get("last_seen"), str)]
    return value, {
        "observed_scope": {"project": data.get("project"), "groups": scope},
        "source_revision": max(seen) if seen else None,
        "source_coordinates": {},
        "readability": "readable",
        "source_completeness": "unknown",
    }


def preserved_failure(error):
    if isinstance(error, (ConnectorError, PermissionError, asyncio.CancelledError)):
        return error
    if isinstance(error, BaseExceptionGroup):
        for child in error.exceptions:
            found = preserved_failure(child)
            if found is not None:
                return found
    return None


def _projects(credentials) -> GlitchTipConnection:
    return glitchtip_connection(credentials)


async def _operation_response(response: httpx2.Response) -> httpx2.Response:
    if response.status_code in {401, 403}:
        raise failure("GlitchTip denied the read-only OAuth grant.", code="access_denied",
                      dispatched=True, status_code=response.status_code, rejected=True)
    if not 200 <= response.status_code < 300:
        raise failure("GlitchTip rejected the source request.", code="provider_rejected",
                      dispatched=True, status_code=response.status_code,
                      retryable=response.status_code == 429 or response.status_code >= 500)
    raw = bytearray()
    async for chunk in response.aiter_bytes():
        if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
            raise failure("GlitchTip response exceeds the bounded source limit.",
                          code="response_too_large")
        raw.extend(chunk)
    response_headers = {key: value for key, value in response.headers.items()
                        if key not in {"content-encoding", "content-length"}}
    return httpx2.Response(response.status_code, headers=response_headers, content=bytes(raw))


async def _validate_session(session) -> None:
    initialized = await session.initialize()
    if initialized.protocol_version != PROTOCOL_VERSION:
        raise failure("GlitchTip negotiated an unsupported MCP protocol.", code="protocol_error")
    listing = await session.list_tools()
    tools = list(listing.tools)
    if listing.next_cursor is not None or [tool.name for tool in tools] != [READ_TOOL]:
        raise failure("GlitchTip OAuth grant lacks the single read-only tool catalog.",
                      code="scope_denied")
    tool = tools[0]
    annotations = tool.annotations
    if annotations is None or annotations.read_only_hint is not True:
        raise failure("GlitchTip advertised a non-read-only tool.", code="scope_denied")
    schema = tool.input_schema if isinstance(tool.input_schema, dict) else {}
    properties = schema.get("properties")
    required = schema.get("required", [])
    if (schema.get("type") != "object" or schema.get("additionalProperties") not in (None, False)
            or not isinstance(properties, dict) or set(properties) != TOOL_SCHEMA_FIELDS
            or not isinstance(required, list) or not set(required) <= TOOL_SCHEMA_FIELDS
            or any(_declared_types(properties[name]) != TOOL_SCHEMA_TYPES[name]
                   for name in TOOL_SCHEMA_FIELDS)):
        raise failure("GlitchTip read tool contract changed.", code="protocol_error")


class GlitchTip:
    def __init__(self, connectors):
        self.connectors = connectors

    async def request(self, method, *, credentials, headers=None, content=None):
        """The only network owner; CanonicalConnectorExecution must guard it."""
        config = _projects(credentials)
        if method not in {"POST", "GET", "DELETE"}:
            raise failure("Invalid internal GlitchTip request.", code="invalid_configuration", dispatched=False)
        selected = {key: value for key, value in (headers or {}).items()
                    if key.lower() not in {"authorization", "cookie", "origin", "host"}}
        selected["Authorization"] = f"Bearer {config.token}"
        selected["Accept"] = "application/json, text/event-stream"
        selected["Accept-Encoding"] = "identity"
        try:
            async with (
                httpx2.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client,
                client.stream(method, config.base_url, headers=selected, content=content) as response,
            ):
                return await _operation_response(response)
        except httpx2.HTTPError:
            raise failure("GlitchTip source transport failed.", code="transport_error", retryable=True) from None

    async def _send_request(self, request, credentials, config, state) -> httpx2.Response:
        if state["denied"] is not None:
            raise state["denied"]
        try:
            state["requests"] += 1
            if state["requests"] > MAX_REQUESTS:
                raise failure("GlitchTip request budget exceeded.", code="request_limit")
            if str(request.url) != config.base_url:
                raise failure("GlitchTip transport attempted an unexpected endpoint.",
                              code="scope_denied", dispatched=False)
            return await self.request(request.method, credentials=credentials,
                                      headers=request.headers, content=await request.aread())
        except Exception as error:
            state["denied"] = error
            raise

    async def _operation(self, credentials, operation):
        config = _projects(credentials)
        state = {"requests": 0, "denied": None}

        async def send(request):
            return await self._send_request(request, credentials, config, state)

        try:
            async with (
                asyncio.timeout(OPERATION_TIMEOUT_SECONDS),
                httpx2.AsyncClient(transport=httpx2.MockTransport(send), timeout=15) as client,
                streamable_http_client(config.base_url, http_client=client,
                                       max_sse_event_size=MAX_RESPONSE_BYTES) as streams,
                ClientSession(*streams, read_timeout_seconds=20) as session,
            ):
                await _validate_session(session)
                result = await operation(session, config)
                if state["denied"] is not None:
                    raise state["denied"]
                return result
        except BaseException as error:
            denied = state["denied"]
            if denied is not None:
                raise denied from None
            known = preserved_failure(error)
            if known is not None:
                raise known from None
            if not isinstance(error, Exception):
                raise
            raise failure("GlitchTip source protocol failed.", code="protocol_error") from None

    async def _tool(self, session, arguments):
        result = await session.call_tool(READ_TOOL, arguments)
        if result.is_error or not isinstance(result.structured_content, dict):
            raise failure("GlitchTip could not return the requested groups.", code="source_unavailable")
        payload = result.structured_content
        groups = payload.get("result")
        if groups is None:
            groups = payload.get("groups")
        return groups

    @staticmethod
    def _args(project_ref: str, arguments: dict) -> dict:
        organization, project = project_ref.split("/", 1)
        arguments = dict(arguments)
        arguments.update(organization_slug=organization, project_slug=project)
        return arguments

    async def verify(self, credentials):
        _projects(credentials)

        async def verify(session, config):
            for ref in config.project_refs:
                groups = await self._tool(session, self._args(ref, {"limit": 1}))
                if not isinstance(groups, list):
                    raise failure("GlitchTip did not return a group list.", code="invalid_response")
            return ("GlitchTip error groups: " + ", ".join(config.project_refs)
                    if config.project_refs else "GlitchTip MCP · read-only error groups")
        return await self._operation(credentials, verify)

    async def call(self, name, arguments, *, instance_id: str, run=None):
        if name not in TOOLS:
            raise failure("Unsupported GlitchTip source operation.", code="unsupported_operation", dispatched=False)
        args = TOOLS[name][2].model_validate(arguments)
        credentials = await self.connectors.credentials(instance_id)
        config = _projects(credentials)
        if len(config.project_refs) != 1:
            raise failure("Select exactly one GlitchTip project grant.", code="scope_denied", dispatched=False)
        ref = config.project_refs[0]
        requested = {"limit": args.limit}
        if args.group_id is not None:
            requested["group_id"] = args.group_id

        async def read(session, config):
            groups = await self._tool(session, self._args(ref, requested))
            if not isinstance(groups, list) or len(groups) > args.limit:
                raise failure("GlitchTip returned an invalid group list.", code="invalid_response")
            for group in groups:
                if (not isinstance(group, dict) or set(group) != GROUP_FIELDS
                        or not isinstance(group["id"], str)
                        or re.fullmatch(GROUP_ID_PATTERN, group["id"]) is None
                        or group["project"] != ref.split("/", 1)[1]
                        or type(group["count"]) is not int
                        or not all(isinstance(group[key], str) for key in ("level", "status", "first_seen", "last_seen"))):
                    raise failure("GlitchTip returned an unexpected group contract.", code="invalid_response")
                for key in ("first_seen", "last_seen"):
                    datetime.fromisoformat(group[key])
            return {"data": {"project": ref, "groups": groups}, "scope": {"project": ref},
                    "coverage": {"has_more": None,
                                 "warning": "A limit-bounded recent list is not an exhaustive inventory.",
                                 "scope": [READ_TOOL]},
                    "next_arguments": None}

        result = await self._operation(credentials, read)
        return redact(result, config.token)
