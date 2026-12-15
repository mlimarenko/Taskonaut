"""Account-scoped HTTPS reads for monitoring services and knowledge bases."""

from __future__ import annotations

import asyncio
import base64
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, ClassVar
from urllib.parse import unquote

import httpx

from .capabilities import CapabilityDescriptor
from .connector_errors import ConnectorError
from .connector_schemas import Args
from .project_connections import installation_endpoint

MAX_RESPONSE_BYTES = 2 * 1024 * 1024
TIMEOUT_SECONDS = 20


def invalid_response() -> ConnectorError:
    return ConnectorError("The service returned an invalid response.", code="invalid_response", dispatched=True)


@dataclass(frozen=True)
class ReadAccount:
    base_url: str
    token: str = field(repr=False)
    authorization: str = field(repr=False)

    @property
    def secret(self) -> str:
        if self.authorization.startswith(("Basic ", "Token ")):
            return self.token.partition(":")[2]
        return self.token

    def check_output(self, value: Any) -> None:
        if isinstance(value, dict):
            for item in value.values():
                self.check_output(item)
        elif isinstance(value, list):
            for item in value:
                self.check_output(item)
        elif isinstance(value, str):
            decoded = unquote(value)
            for protected in (self.secret, self.authorization.split(" ", 1)[1]):
                if protected in value or protected in decoded:
                    raise invalid_response()


@dataclass(frozen=True)
class ReadResponse:
    data: Any
    headers: httpx.Headers


class ReadService:
    provider: ClassVar[str]
    title: ClassVar[str]
    operations: ClassVar[dict[str, tuple[type[Args], str]]]
    probe: ClassVar[tuple[str, dict[str, Any]]]

    def __init__(self, connectors):
        self.connectors = connectors

    @classmethod
    def tools(cls) -> dict[str, CapabilityDescriptor]:
        return {
            f"{cls.provider}_{suffix}": CapabilityDescriptor(
                cls.provider, False, schema, description, operation=f"{cls.provider}_{suffix}", remote_inference=False,
            )
            for suffix, (schema, description) in cls.operations.items()
        }

    @classmethod
    def configuration(cls, credentials: Mapping[str, object]) -> ReadAccount:
        if (credentials.get("account_scope") != "full" or credentials.get("write", False) is not False
                or any(key in credentials for key in ("project_id", "project_ids", "library_refs", "project_refs"))):
            raise ConnectorError("Connect a read-only service account with explicit scope.", dispatched=False)
        base_url, token = installation_endpoint(cls.provider, credentials)
        if (len(token) > 8192 or not token.isascii() or any(c in str(credentials["base_url"]) for c in "?#\\%")
                or not re.fullmatch(r"https://[^/]+(?:/[A-Za-z0-9._~-]+)*", base_url)
                or re.search(r"/(?:api(?:/.*)?|api_jsonrpc\.php)$", base_url, re.IGNORECASE)):
            raise ConnectorError("Check the installation URL and access token.", dispatched=False)
        user, separator, secret = token.partition(":")
        if cls.provider == "bookstack":
            if not user or not secret or ":" in secret:
                raise ConnectorError("Use the BookStack token ID and secret separated by a colon.", dispatched=False)
            authorization = f"Token {token}"
        elif separator and cls.provider in {"confluence", "prometheus", "victoriametrics"}:
            if not user or not secret:
                raise ConnectorError("Supply both parts of the service credential.", dispatched=False)
            authorization = "Basic " + base64.b64encode(token.encode()).decode()
        else:
            authorization = f"Bearer {token}"
        return ReadAccount(base_url, token, authorization)

    async def request(self, method: str, path: str, *, account: ReadAccount, params=None, json_body=None) -> ReadResponse:
        rpc = self.provider == "zabbix" and method == "POST" and path == "/api_jsonrpc.php"
        if ((not rpc and (method != "GET" or json_body is not None)) or not path.startswith("/")
                or any(c in path for c in "?#\\%") or any(p in {"", ".", ".."} for p in path[1:].rstrip("/").split("/"))):
            raise ConnectorError("Invalid service request.", dispatched=False)
        headers = {"Authorization": account.authorization, "Accept": "application/json", "Accept-Encoding": "identity"}
        try:
            async with (
                asyncio.timeout(TIMEOUT_SECONDS),
                httpx.AsyncClient(timeout=TIMEOUT_SECONDS, follow_redirects=False, trust_env=False) as client,
                client.stream(method, account.base_url + path, params=params, json=json_body, headers=headers) as response,
            ):
                if response.status_code != 200:
                    status = response.status_code
                    raise ConnectorError(
                        f"{self.title} did not confirm the read ({status}).", code="provider_http_error",
                        status_code=status, dispatched=True, rejected=400 <= status < 500,
                        retryable=status in {429, 502, 503, 504},
                    )
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise invalid_response()
                content = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=65536):
                    if len(chunk) > MAX_RESPONSE_BYTES - len(content):
                        raise ConnectorError("Service response exceeds the read limit.",
                                             code="response_too_large", dispatched=True)
                    content.extend(chunk)
                return ReadResponse(json.loads(content), response.headers)
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError):
            raise ConnectorError("The service did not respond.", code="response_unavailable", dispatched=True) from None
        except (ValueError, RecursionError):
            raise invalid_response() from None

    async def read(self, operation: str, args: dict, account: ReadAccount) -> dict:
        raise NotImplementedError

    def check_result(self, result: dict, account: ReadAccount) -> None:
        account.check_output(result)

    async def _execute(self, operation: str, arguments: dict, account: ReadAccount) -> dict:
        schema, _ = self.operations[operation]
        args = schema.model_validate(arguments).model_dump()
        try:
            result = await self.read(operation, args, account)
            self.check_result(result, account)
            return result
        except (KeyError, IndexError, TypeError, ValueError, OverflowError, RecursionError):
            raise invalid_response() from None

    async def verify(self, credentials):
        await self._execute(*self.probe, self.configuration(credentials))
        return f"{self.title} · read only"

    async def call(self, name, arguments, *, instance_id: str, run=None):
        provider, _, operation = name.partition("_")
        if provider != self.provider or operation not in self.operations:
            raise ConnectorError("Unsupported service operation.", dispatched=False)
        account = self.configuration(await self.connectors.credentials(instance_id))
        return await self._execute(operation, arguments, account)
