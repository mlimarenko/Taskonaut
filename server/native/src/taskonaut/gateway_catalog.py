"""Bounded, read-only access to the public model catalog of the configured gateway."""

from __future__ import annotations

import asyncio
import json
from typing import TypeGuard
from urllib.parse import urlsplit, urlunsplit

import httpx
from pydantic import SecretStr

MODEL_PATH = "/models"
DEFAULT_TIMEOUT_SECONDS = 15.0
MAX_CATALOG_BYTES = 512 * 1024
MAX_CATALOG_MODELS = 512
MAX_IDENTIFIER_LENGTH = 200


class GatewayCatalogError(RuntimeError):
    """The configured gateway did not yield a safe public model catalog."""


def _catalog_url(base: str) -> str:
    message = (
        "The model gateway must be a complete HTTPS or explicit loopback test endpoint "
        "without credentials, query or fragment."
    )
    try:
        origin = urlsplit(base)
        port = origin.port  # Reject malformed or out-of-range ports before any request.
    except ValueError:
        raise GatewayCatalogError(message) from None
    valid = bool(origin.hostname) and port != 0 and not (
        origin.username or origin.password or origin.query or origin.fragment
        or any(ord(char) <= 32 or ord(char) == 127 for char in base)
    ) and (
        origin.scheme == "https"
        or (origin.scheme == "http" and origin.hostname in {"localhost", "127.0.0.1", "::1"})
    )
    if not valid:
        raise GatewayCatalogError(message)
    return urlunsplit((origin.scheme, origin.netloc, origin.path.rstrip("/") + MODEL_PATH, "", ""))


def _authorization(api_key: SecretStr) -> str:
    value = api_key.get_secret_value()
    if not value or not value.isascii() or any(ord(char) < 33 or ord(char) == 127 for char in value):
        raise GatewayCatalogError("Configure a gateway virtual key before reading the model catalog.")
    return "Bearer " + value


async def _read_catalog(response: httpx.Response, max_bytes: int) -> bytes:
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise GatewayCatalogError("The gateway returned an encoded model catalog; uncompressed JSON is required.")
    payload = bytearray()
    async for chunk in response.aiter_bytes():
        if len(chunk) > max_bytes - len(payload):
            raise GatewayCatalogError("The gateway model catalog exceeds the accepted size.")
        payload.extend(chunk)
    return bytes(payload)


def public_identifier(value: object) -> TypeGuard[str]:
    """A public alias is a configured model name, never arbitrary upstream metadata."""
    return (
        isinstance(value, str)
        and 1 <= len(value) <= MAX_IDENTIFIER_LENGTH
        and value.isascii()
        and all(33 <= ord(char) <= 126 for char in value)
    )


def _parse_catalog(payload: bytes, max_models: int) -> tuple[str, ...]:
    try:
        catalog = json.loads(payload)
    except (ValueError, RecursionError):
        raise GatewayCatalogError("The gateway did not return a JSON model catalog.") from None
    if not isinstance(catalog, dict) or not isinstance(catalog.get("data"), list):
        raise GatewayCatalogError("The gateway did not return an OpenAI-compatible model catalog.")
    entries = catalog["data"]
    # Bound the work before inspecting entries from an untrusted catalog.
    if len(entries) > max_models:
        raise GatewayCatalogError("The gateway returned more models than the catalog check accepts.")
    identifiers: list[str] = []
    seen: set[str] = set()
    for entry in entries:
        identifier = entry.get("id") if isinstance(entry, dict) else None
        if not public_identifier(identifier):
            raise GatewayCatalogError("The gateway returned a model without a valid public identifier.")
        if identifier not in seen:
            seen.add(identifier)
            identifiers.append(identifier)
    return tuple(identifiers)


async def fetch_gateway_models(
    base: str,
    api_key: SecretStr,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = MAX_CATALOG_BYTES,
    max_models: int = MAX_CATALOG_MODELS,
) -> tuple[str, ...]:
    """Read only the public alias IDs from the configured OpenAI-compatible gateway."""
    if timeout_seconds <= 0 or max_bytes <= 0 or max_models <= 0:
        raise ValueError("Gateway catalog limits must be positive.")
    url = _catalog_url(base)
    authorization = _authorization(api_key)
    timeout = httpx.Timeout(timeout_seconds, connect=min(5.0, timeout_seconds))
    try:
        async with (
            asyncio.timeout(timeout_seconds),
            httpx.AsyncClient(timeout=timeout, follow_redirects=False) as client,
            client.stream(
                "GET",
                url,
                headers={
                    "Authorization": authorization,
                    "Accept": "application/json",
                    "Accept-Encoding": "identity",
                },
            ) as response,
        ):
            if response.status_code != 200:
                rejected = response.status_code in {401, 403}
                raise GatewayCatalogError(
                    "The gateway refused the model catalog request."
                    if rejected
                    else "The gateway did not return a successful model catalog response."
                )
            payload = await _read_catalog(response, max_bytes)
    except GatewayCatalogError:
        raise
    except TimeoutError:
        raise GatewayCatalogError("The gateway did not answer the model catalog request in time.") from None
    except httpx.HTTPError:
        raise GatewayCatalogError("The gateway model catalog request failed.") from None
    identifiers = _parse_catalog(payload, max_models)
    if any(api_key.get_secret_value() in identifier for identifier in identifiers):
        raise GatewayCatalogError("The gateway returned credential material instead of a public model identifier.")
    return identifiers
